"""Compaction: the lossy step behind a threshold (step 3 of docs/context-management.md).

When the previous request used `compact_at` of the budget (the model's context window, or the
manifest's `budget_tokens`), the history is split into the head (the first user message), the tail
(the most recent whole turns that fit in `tail_share` of the budget) and the middle. One call to a
cheaper model turns the middle into a typed summary; the history becomes the head, the summary as a
second user message in the head, and the tail, verbatim. The latest accepted artifact source is
carried along when its `write_file` call is not in the tail, and so is the latest value of every
`pin` field. Compaction defers when the last tool call is the first of a `sequences` pair or a retry
is pending, never fires twice without two new turns in between, and on a compactor error leaves the
history alone and tries again next turn (twice at most). Every compaction is recorded in the run
folder as `context/compaction-NN.json` next to the text the compactor saw.
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, create_model
from pydantic_ai import Agent, BinaryContent, ToolOutput
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings

from .context import CHARS_PER_TOKEN, FETCH_TOOL, image_size, is_cache_marker, place_cache_point, version_key
from .contract import CompactionFinishedEvent, CompactionRecord, CompactionStartedEvent
from .models import MODELS, ModelSpec, make_model
from .transcript import strip_images

if TYPE_CHECKING:
    from .tools import RunState

COMPACTION_PREFIX = "context"
SUMMARY_HEADING = "# Earlier in this run (compacted)"
IMAGE_LONG_SIDE = 1568  # the provider scales the long side down to this before counting
IMAGE_TOKEN_DIVISOR = 750  # tokens = width x height / 750 after scaling
DEFAULT_IMAGE_TOKENS = 1500
RENDER_SOURCE_LINES = 40  # of an artifact source, in what the compactor reads
RENDER_THINKING_CHARS = 2000
MAX_COMPACTOR_ERRORS = 2
COMPACTOR_SETTINGS = ModelSettings(max_tokens=8000, timeout=300)

COMPACTOR_INSTRUCTIONS = """
You compress the middle of an agent's run into a structured summary for that same agent, which will
keep working from your summary plus its most recent turns. Once you are done the agent cannot see
what you see, so be exact: keep every name, number, file key, setting and decision the next steps
depend on; record what failed and why so it is not tried again; say what state the work is in and
what the agent was about to do next. Store keys like `rounds/02/figure.png` or `writes/01/figure.js`
are handles the agent can fetch back; cite one wherever a claim rests on it. After the turns to
summarise come the turns the agent keeps in full: read them so that your current_state and next_action
agree with what actually happened next, but do not summarise them. next_action is what the agent
itself did or set out to do right after the folded turns, taken from its own calls and words. Do not
advise on pace or on whether to finish: the service tells the agent its budget separately. Write for
the agent, in the second person, and do not pad.
""".strip()

SONNET_CLASS = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-6.1-sol"}


# --- the summary schema ---


class Established(BaseModel):
    claim: str = Field(description="Something now known to be true about the task or the work so far.")
    handle: str | None = Field(default=None, description="A store key from the history that shows it, if one does.")


class DeadEnd(BaseModel):
    approach: str = Field(description="What was tried.")
    why_failed: str = Field(description="Why it did not work, specifically enough not to try it again.")


def summary_model(state: RunState) -> type[BaseModel]:
    """The base schema plus the manifest's `summary_extra` fields."""
    fields: dict[str, Any] = {
        "established": (list[Established], Field(default_factory=list, description="Facts settled so far, each with the key that shows it when one does.")),
        "identifiers": (list[str], Field(default_factory=list, description="Exact names, numbers, labels, settings and keys that must not drift; not tool names or anything in the agent's own instructions.")),
        "dead_ends": (list[DeadEnd], Field(default_factory=list, description="Approaches tried and abandoned, with the reason.")),
        "open_questions": (list[str], Field(default_factory=list, description="What is still undecided or unchecked.")),
        "current_state": (str, Field(description="Where the work stood at the end of the folded turns: what existed, what passed, what was wrong. The kept turns continue from there.")),
        "next_action": (str, Field(description="What the agent did or set out to do right after the folded turns, from its own calls and words.")),
    }
    for name, extra in state.context_spec.summary_extra.items():
        if extra.type == "list":
            fields[name] = (list[str], Field(default_factory=list, description=extra.description))
        else:
            fields[name] = (str | None, Field(default=None, description=extra.description))
    model = create_model("Summary", **fields)
    model.__doc__ = "The structured summary of the folded turns."
    return model


# --- measuring ---


def image_tokens(data: bytes) -> int:
    size = image_size(data)
    if not size:
        return DEFAULT_IMAGE_TOKENS
    width, height = (int(v) for v in size.split("x"))
    long_side = max(width, height)
    if long_side > IMAGE_LONG_SIDE:
        scale = IMAGE_LONG_SIDE / long_side
        width, height = width * scale, height * scale
    return int(width * height / IMAGE_TOKEN_DIVISOR)


def _text_tokens(value: Any) -> int:
    if isinstance(value, str):
        return len(value) // CHARS_PER_TOKEN
    if isinstance(value, BinaryContent):
        return image_tokens(value.data) if value.is_image else len(value.data) // CHARS_PER_TOKEN
    if isinstance(value, (list, tuple)):
        return sum(_text_tokens(v) for v in value)
    if isinstance(value, dict):
        return len(json.dumps(value)) // CHARS_PER_TOKEN
    return len(str(value)) // CHARS_PER_TOKEN if value is not None else 0


def estimate_tokens(messages: list[ModelMessage]) -> int:
    """A rough count of what a list of messages costs as input: characters / 4, images by the provider's rule."""
    total = 0
    for message in messages:
        for part in message.parts:
            if isinstance(part, (UserPromptPart, ToolReturnPart)):
                total += _text_tokens(part.content)
            elif isinstance(part, (RetryPromptPart, RetryFeedbackPart)):
                total += _text_tokens(part.content)
            elif isinstance(part, (TextPart, ThinkingPart)):
                total += _text_tokens(part.content)
            elif isinstance(part, ToolCallPart):
                total += _text_tokens(part.args_as_dict()) + 10
    return total


def tokens_used(messages: list[ModelMessage]) -> int:
    """What the next request will carry, at least: the previous request as the provider reported it
    (its input, fresh plus cached, plus its output) and an estimate of the tool results added since.
    Falls back to an estimate of everything when nothing was reported."""
    index = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], ModelResponse)), None)
    if index is None:
        return estimate_tokens(messages)
    last = messages[index]
    assert isinstance(last, ModelResponse)
    reported = last.usage.input_tokens + last.usage.output_tokens
    return (reported or estimate_tokens(messages[: index + 1])) + estimate_tokens(messages[index + 1 :])


# --- partitioning ---


def turns_of(messages: list[ModelMessage]) -> list[list[ModelMessage]]:
    """The messages after the first request, grouped as one model response plus the requests it caused."""
    turns: list[list[ModelMessage]] = []
    for message in messages[1:]:
        if isinstance(message, ModelResponse) or not turns:
            turns.append([message])
        else:
            turns[-1].append(message)
    return turns


def _tool_calls(turn: list[ModelMessage]) -> list[ToolCallPart]:
    return [p for m in turn if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, ToolCallPart)]


def compaction_due(messages: list[ModelMessage], state: RunState) -> tuple[bool, str]:
    """Whether to compact before this request, and why not when not."""
    spec = state.context_spec
    budget = state.budget_tokens
    if budget is None:
        return False, "no budget: the model has no known context window and budget_tokens is not set"
    if state.compaction_errors >= MAX_COMPACTOR_ERRORS:
        return False, "the compactor failed twice; not trying again"
    used = tokens_used(messages)
    if used < spec.compact_at * budget:
        return False, f"{used} of {budget} tokens used, below {spec.compact_at:.0%}"
    turns = turns_of(messages)
    if len(turns) < state.turns_after_compaction + 2:
        return False, "fewer than two new turns since the last compaction"
    last = messages[-1]
    if isinstance(last, ModelRequest) and any(isinstance(p, (RetryPromptPart, RetryFeedbackPart)) for p in last.parts):
        return False, "a retry is pending"
    if turns and _opens_sequence([c.tool_name for c in _tool_calls(turns[-1])], spec.sequences):
        return False, "the last call opened a sequence"
    middle, _ = partition(messages, state)
    if len(middle) < 2:
        return False, "nothing to fold yet: the tail is all there is"
    return True, ""


def _opens_sequence(calls: list[str], sequences: list[list[str]]) -> bool:
    """Whether the turn's calls, in order, end with the first tool of a pair and not its second: the
    second is expected next and a compaction must not come between them. A turn that calls both,
    first then second, is closed."""
    for first, second in sequences:
        if first in calls:
            opened = max(i for i, name in enumerate(calls) if name == first)
            if second not in calls[opened + 1 :]:
                return True
    return False


def partition(messages: list[ModelMessage], state: RunState) -> tuple[list[list[ModelMessage]], list[list[ModelMessage]]]:
    """(middle, tail): the tail is the most recent whole turns within `tail_share` of the budget, at least one."""
    turns = turns_of(messages)
    budget = state.budget_tokens or 0
    allowance = state.context_spec.tail_share * budget
    tail: list[list[ModelMessage]] = []
    spent = 0
    for turn in reversed(turns):
        cost = estimate_tokens(turn)
        if tail and spent + cost > allowance:
            break
        tail.insert(0, turn)
        spent += cost
    middle = turns[: len(turns) - len(tail)]
    return middle, tail


# --- what the compactor reads ---


def _short_source(source: str) -> str:
    lines = source.splitlines()
    if len(lines) <= RENDER_SOURCE_LINES:
        return source
    return "\n".join(lines[:RENDER_SOURCE_LINES]) + f"\n... ({len(lines) - RENDER_SOURCE_LINES} more lines)"


def render_turns(turns: list[list[ModelMessage]], first_turn: int, artifact: str, versions: dict[str, int] | None = None) -> str:
    """The folded turns as text: the model's thinking and prose, its tool calls (a full artifact source
    labelled with its version and cut to its first lines), the results with images named by key."""
    versions = versions or {}
    out: list[str] = []
    for i, turn in enumerate(turns, start=first_turn):
        out.append(f"## Turn {i}")
        for message in turn:
            for part in message.parts:
                if isinstance(part, ThinkingPart) and part.content.strip():
                    text = part.content.strip()
                    out.append("Thinking: " + (text[:RENDER_THINKING_CHARS] + " ..." if len(text) > RENDER_THINKING_CHARS else text))
                elif isinstance(part, TextPart) and part.content.strip():
                    out.append("Said: " + part.content.strip())
                elif isinstance(part, ToolCallPart):
                    args = part.args_as_dict()
                    shown = dict(args)
                    source = args.get("source")
                    if isinstance(source, str) and not source.startswith("[write_file "):
                        number = versions.get(part.tool_call_id)
                        label = f"version {number} of {artifact}" if number else f"{artifact}, not accepted"
                        shown["source"] = f"<{label}, {len(source):,} chars>\n{_short_source(source)}"
                    out.append(f"Called {part.tool_name}({json.dumps(shown, ensure_ascii=False)})")
                elif isinstance(part, ToolReturnPart):
                    items = part.content if isinstance(part.content, list) else [part.content]
                    text = " ".join(f"[image {c.identifier}]" if isinstance(c, BinaryContent) else str(c) for c in items)
                    status = " (retried)" if part.outcome == "retried" else ""
                    out.append(f"Result of {part.tool_name}{status}: {text}")
                elif isinstance(part, RetryPromptPart):
                    out.append(f"Retry asked: {part.model_response()}")
                elif isinstance(part, RetryFeedbackPart):
                    out.append(f"The service answered: {part.content}")
                elif isinstance(part, UserPromptPart) and not is_cache_marker(part):
                    items = part.content if isinstance(part.content, list) else [part.content]
                    out.append("User: " + " ".join(str(c) for c in items if isinstance(c, str)))
        out.append("")
    return "\n".join(out).strip()


# --- what the model gets back ---


def _bullets(items: list[Any], line: Any) -> str:
    return "\n".join(f"- {line(item)}" for item in items) if items else "- none"


def summary_text(summary: BaseModel, state: RunState, folded: int, source_info: tuple[int, str] | None, pins: dict[str, str], keys: list[str]) -> str:
    data = summary.model_dump()
    artifact = state.skill.manifest.artifact.name
    parts = [
        SUMMARY_HEADING,
        f"The service folded your first {folded} turns into this summary to keep the run within its context window; "
        "the turns after it are complete. Treat the summary as what happened. It changes nothing about your task or "
        f"budget: {state.runs} of {state.request.budget.runs} runs used, {int(time.monotonic() - state.started)} s of "
        f"{state.request.budget.seconds} s elapsed.",
        "## Established\n" + _bullets(data.pop("established"), lambda e: e["claim"] + (f" (see {e['handle']})" if e.get("handle") else "")),
        "## Exact identifiers\n" + _bullets(data.pop("identifiers"), str),
        "## Dead ends\n" + _bullets(data.pop("dead_ends"), lambda d: f"{d['approach']}: {d['why_failed']}"),
        "## Open questions\n" + _bullets(data.pop("open_questions"), str),
        "## Current state\n" + str(data.pop("current_state")),
        "## Next action\n" + str(data.pop("next_action")),
    ]
    for name, value in data.items():
        if value:
            parts.append(f"## {name.replace('_', ' ').capitalize()}\n" + (_bullets(value, str) if isinstance(value, list) else str(value)))
    for name, value in pins.items():
        parts.append(f"## Your {name}\n{value}")
    if keys:
        parts.append("## Stored results from these turns\n" + ", ".join(f"`{k}`" for k in keys) + f"; `{FETCH_TOOL}(key)` brings any of them back.")
    if source_info is not None:
        number, source = source_info
        parts.append(f"## Current `{artifact}` (version {number}, as you last wrote it; a `write_file` call still replaces the whole file)\n```\n{source}\n```")
    return "\n\n".join(parts)


def _latest_pins(messages: list[ModelMessage], names: list[str]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for name in names:
        tool, field = name.split(".", 1)
        for message in reversed(messages):
            if isinstance(message, ModelResponse):
                found = next((p.args_as_dict().get(field) for p in message.parts if isinstance(p, ToolCallPart) and p.tool_name == tool and p.args_as_dict().get(field)), None)
                if isinstance(found, str) and not found.startswith("[write_file "):
                    pins[name] = found
                    break
    return pins


def _keys_in(turns: list[list[ModelMessage]], state: RunState) -> list[str]:
    """Store keys the folded turns referred to: images (as content or stubs) and artifact versions."""
    keys: list[str] = []
    artifact = state.skill.manifest.artifact.name
    for turn in turns:
        for message in turn:
            for part in message.parts:
                if isinstance(part, ToolReturnPart) and isinstance(part.content, list):
                    for item in part.content:
                        if isinstance(item, BinaryContent) and item.identifier:
                            keys.append(item.identifier)
                        elif isinstance(item, str) and item.startswith("[rounds/"):
                            keys.append(item[1:].split(" | ")[0])
                elif isinstance(part, ToolCallPart) and part.tool_name == "write_file":
                    number = state.write_ids.get(part.tool_call_id)
                    if number is not None:
                        keys.append(version_key(number, artifact))
    seen: dict[str, None] = {}
    for key in keys:
        seen.setdefault(key, None)
    return list(seen)


def _source_outside_tail(tail: list[list[ModelMessage]], state: RunState) -> tuple[int, str] | None:
    """The latest accepted source, when the write_file call that produced it is not in the tail."""
    if state.source is None or not state.write_ids:
        return None
    latest = max(state.write_ids.values())
    for turn in tail:
        for call in _tool_calls(turn):
            if call.tool_name == "write_file" and state.write_ids.get(call.tool_call_id) == latest:
                return None
    return latest, state.source


# --- the step ---


def compactor_for(state: RunState) -> tuple[Model, ModelSpec]:
    name = state.context_spec.compactor_model or SONNET_CLASS[state.spec.provider]
    spec = MODELS.get(name) or state.spec
    return (state.compactor or make_model(spec)), spec


async def compact(messages: list[ModelMessage], state: RunState) -> list[ModelMessage]:
    """Fold the middle of the history into a summary. Returns the rebuilt list, or the same list on error."""
    middle, tail = partition(messages, state)
    if len(middle) < 2:
        return messages
    budget = state.budget_tokens or 0
    tokens_before = tokens_used(messages)
    number = len(state.context.compactions) + 1
    state.emit(CompactionStartedEvent(round=state.rounds, tokens_before=tokens_before, budget_tokens=budget))
    started = time.monotonic()
    artifact = state.skill.manifest.artifact.name
    head = messages[0]
    assert isinstance(head, ModelRequest)
    earlier = [p for p in head.parts if _is_summary(p)]  # a previous compaction's summary is folded again
    rendered = render_turns(middle, 1, artifact, state.write_ids)
    if earlier:
        rendered = f"## Summary of turns folded earlier\n\n{earlier[-1].content}\n\n{rendered}"
    rendered = (
        f"The agent's task, as the user put it:\n\n{state.request.prompt}\n\nThe turns to summarise:\n\n{rendered}\n\n"
        f"The turns after them, which the agent keeps in full; read them for context and do not summarise them:\n\n"
        f"{render_turns(tail, len(middle) + 1, artifact, state.write_ids)}"
    )
    model, spec = compactor_for(state)
    agent: Agent[None, BaseModel] = Agent(
        model,
        instructions=COMPACTOR_INSTRUCTIONS,
        output_type=[ToolOutput(summary_model(state), name="summary", description="The structured summary of the folded turns.")],
        retries=2,
    )
    try:
        result = await agent.run(rendered, model_settings=COMPACTOR_SETTINGS)
    except Exception as error:  # noqa: BLE001 - a failed compaction must not end the run
        state.compaction_errors += 1
        traceback.print_exc(file=sys.stderr)
        state.emit(
            CompactionFinishedEvent(
                round=state.rounds,
                tokens_before=tokens_before,
                tokens_after=tokens_before,
                turns_folded=0,
                seconds=round(time.monotonic() - started, 1),
                cost_usd=0.0,
                key=None,
                error=f"{type(error).__name__}: {str(error).strip().splitlines()[0][:240] if str(error).strip() else ''}".rstrip(": "),
            )
        )
        return messages
    usage = result.usage
    cost = spec.cost_usd(
        input_tokens=usage.input_tokens, cache_read=usage.cache_read_tokens, cache_write=usage.cache_write_tokens, output_tokens=usage.output_tokens
    )
    state.extra_cost += cost

    keys = _keys_in(middle, state)
    state.fetchable.update(keys)
    pins = _latest_pins([m for turn in middle for m in turn], state.context_spec.pin)
    source_info = _source_outside_tail(tail, state)
    text = summary_text(result.output, state, len(middle), source_info, pins, keys)

    estimate_before = estimate_tokens(messages)
    head.parts = [p for p in head.parts if not is_cache_marker(p) and not _is_summary(p)] + [UserPromptPart(content=text)]
    rebuilt: list[ModelMessage] = [head, *(m for turn in tail for m in turn)]
    tokens_after = _tokens_after(tokens_before, estimate_before, estimate_tokens(rebuilt), state.base_tokens)
    seconds = round(time.monotonic() - started, 1)

    key = f"{COMPACTION_PREFIX}/compaction-{number:02d}.json"
    record = CompactionRecord(
        round=state.rounds,
        turns_folded=len(middle),
        turns_kept=len(tail),
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        seconds=seconds,
        cost_usd=round(cost, 4),
        compactor_model=spec.id,
        key=key,
    )
    state.context.compactions.append(record)
    state.turns_after_compaction = len(tail)
    await state.store.put(state.run_id, f"{COMPACTION_PREFIX}/compaction-{number:02d}-input.txt", rendered.encode("utf-8"))
    folded_messages = [m for turn in middle for m in turn]
    await state.store.put(
        state.run_id,
        f"{COMPACTION_PREFIX}/compaction-{number:02d}-folded.json",
        json.dumps(strip_images(folded_messages), indent=1).encode("utf-8"),
    )
    await state.store.put(
        state.run_id,
        key,
        json.dumps(
            {
                **record.model_dump(),
                "budget_tokens": budget,
                "compactor_usage": {
                    "input_tokens": usage.input_tokens,
                    "cache_read_tokens": usage.cache_read_tokens,
                    "cache_write_tokens": usage.cache_write_tokens,
                    "output_tokens": usage.output_tokens,
                },
                "summary": result.output.model_dump(),
                "pins": pins,
                "keys": keys,
                "source_carried": source_info is not None,
                "message": text,
            },
            indent=1,
            ensure_ascii=False,
        ).encode("utf-8"),
    )
    state.emit(
        CompactionFinishedEvent(
            round=state.rounds,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            turns_folded=len(middle),
            seconds=seconds,
            cost_usd=round(cost, 4),
            key=key,
        )
    )
    place_cache_point(rebuilt)
    return rebuilt


def _tokens_after(before: int, estimate_before: int, estimate_after: int, base: int | None) -> int:
    """What the next request should carry. The estimate miscounts by some factor (characters / 4 is
    rough, and the provider counts thinking its own way), so it is used as a ratio: the part of the
    reported count above the fixed base (instructions and tools, the first request's input) shrinks in
    proportion to the estimated history. Without a base, the plain difference."""
    if base and estimate_before > 0 and before > base:
        return int(base + (before - base) * min(1.0, estimate_after / estimate_before))
    return max(0, before - estimate_before + estimate_after)


def _is_summary(part: Any) -> bool:
    return isinstance(part, UserPromptPart) and isinstance(part.content, str) and part.content.startswith(SUMMARY_HEADING)
