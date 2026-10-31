"""Compaction, end to end with a scripted model and a scripted compactor, against a tiny token budget."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

from pydantic_ai import BinaryContent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryInfo,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from skillharness.compact import SUMMARY_HEADING, _tokens_after, compaction_due, estimate_tokens, image_tokens, partition, render_turns, turns_of
from skillharness.context import is_cache_marker
from skillharness.contract import CompactionFinishedEvent, CompactionStartedEvent, FinishedEvent
from skillharness.manifest import ContextSpec
from skillharness.skill import Skill, load_skill

from .conftest import CHART, EXAMPLE, collect, request_for, runner_for

SUMMARY = {
    "established": [{"claim": "The chart renders and passes the checks", "handle": "rounds/01/chart.png"}],
    "identifiers": ["Monthly rain", "November"],
    "dead_ends": [{"approach": "a bar chart", "why_failed": "the reader asked for a line"}],
    "open_questions": ["whether the title should name the year"],
    "current_state": "Version 3 is written and rendered.",
    "next_action": "Polish the labels and finish.",
}


def with_context(chart: Skill, **overrides) -> Skill:
    context = chart.manifest.context.model_copy(update={"sequences": [["write_file", "render"]], "pin": ["write_file.plan"], **overrides})
    return load_skill(CHART, chart.manifest.model_copy(update={"context": context}))


def summary_parts(messages: list[ModelMessage]) -> list[str]:
    head = messages[0]
    assert isinstance(head, ModelRequest)
    return [p.content for p in head.parts if isinstance(p, UserPromptPart) and isinstance(p.content, str) and p.content.startswith(SUMMARY_HEADING)]


def scripted_compactor(prompts: list[str]) -> FunctionModel:
    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        (request,) = [m for m in messages if isinstance(m, ModelRequest)]
        prompts.append(str(request.parts[-1].content))
        return ModelResponse(parts=[ToolCallPart("summary", SUMMARY)])

    return FunctionModel(model)


async def test_compaction_folds_the_middle_and_the_run_goes_on(chart: Skill, tmp_path: Path):
    skill = with_context(chart, budget_tokens=1200)
    source = EXAMPLE.read_text()
    versions = [source.replace("Monthly rain", f"Monthly rain v{i}") for i in range(1, 5)]
    seen: dict[int, list[ModelMessage]] = {}
    turn = {"n": 0}

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        turn["n"] += 1
        seen[turn["n"]] = copy.deepcopy(messages)
        script: dict[int, ToolCallPart] = {}
        for i, v in enumerate(versions):
            script[2 * i + 1] = ToolCallPart("write_file", {"source": v, "plan": "line chart, November highlighted"} if i == 0 else {"source": v})
            script[2 * i + 2] = ToolCallPart("render", {})
        script[9] = ToolCallPart("fetch_result", {"key": "rounds/01/chart.png"})
        return ModelResponse(parts=[script.get(turn["n"], ToolCallPart("finish", {"summary": "ok"}))])

    prompts: list[str] = []
    runner, store = runner_for(skill, tmp_path, FunctionModel(model))
    runner.compactor_override = scripted_compactor(prompts)
    events = await collect(runner, request_for(skill, tmp_path, profile="standard"))
    done = events[-1]
    assert isinstance(done, FinishedEvent), getattr(done, "reason", None)

    started = [e for e in events if isinstance(e, CompactionStartedEvent)]
    finished = [e for e in events if isinstance(e, CompactionFinishedEvent)]
    assert len(started) == len(finished) >= 1
    assert started[0].budget_tokens == 1200 and started[0].tokens_before >= 900

    # The first compaction happened right after a render, never between a write and its render (the sequence rule):
    # turn k sees the history after turn k-1's tool result, writes are odd turns, renders even.
    first = min(k for k, msgs in seen.items() if summary_parts(msgs))
    assert first % 2 == 1 and first > 3
    before = seen[first - 1]
    assert not summary_parts(before)
    history = seen[first]
    (text,) = summary_parts(history)
    assert "The chart renders and passes the checks (see rounds/01/chart.png)" in text
    assert "## Dead ends\n- a bar chart: the reader asked for a line" in text and "## Next action\nPolish the labels and finish." in text
    assert " runs used, " in text and " s elapsed." in text  # the service states the budget position; the compactor must not
    assert "## Your write_file.plan\nline chart, November highlighted" in text
    assert "`rounds/01/chart.png`" in text and "`writes/01/chart.py`" in text
    # The head keeps the original prompt first; the tail starts with a model response and ends with the render result.
    head = history[0]
    assert isinstance(head, ModelRequest) and isinstance(head.parts[0], UserPromptPart) and head.parts[0].content == "Monthly rain in Lisbon"
    assert isinstance(history[1], ModelResponse)
    last = history[-1]
    assert isinstance(last, ModelRequest) and any(isinstance(p, ToolReturnPart) and p.tool_name == "render" for p in last.parts)
    assert len(history) < len(before)
    # The latest source is in the history exactly once: in the tail's write_file call, or carried in the summary.
    in_tail = any(isinstance(p, ToolCallPart) and p.tool_name == "write_file" and p.args_as_dict().get("source") == versions[(first - 1) // 2 - 1] for m in history[1:] if isinstance(m, ModelResponse) for p in m.parts)
    assert ("## Current `chart.py`" in text) == (not in_tail)
    if not in_tail:
        assert versions[(first - 1) // 2 - 1] in text

    # What the compactor read: the task, every folded turn, calls and results, images by key.
    assert prompts[0].startswith("The agent's task, as the user put it:\n\nMonthly rain in Lisbon")
    assert "## Turn 1" in prompts[0] and "Called write_file(" in prompts[0] and "rounds/01/chart.png" in prompts[0]  # the image was already a stub
    folded_part, kept_part = prompts[0].split("The turns after them, which the agent keeps in full; read them for context and do not summarise them:")
    folded_turns = folded_part.count("## Turn ")
    assert "## Turn 1" in folded_part and kept_part.count("## Turn ") == 1 and f"## Turn {folded_turns + 1}" in kept_part  # the tail is shown too, numbered on

    # Not again until two new turns have gone by.
    for a, b in zip(finished, finished[1:], strict=False):
        assert b.round >= a.round + 1
    if len(prompts) > 1:
        assert "## Summary of turns folded earlier" in prompts[1]

    # A key from the folded turns can still be fetched.
    (fetched,) = [p for m in seen[10] if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart) and p.tool_name == "fetch_result"]
    assert any(isinstance(c, BinaryContent) for c in fetched.content)

    # The record, the folder and the cost.
    records = done.context.compactions
    assert len(records) == len(finished) and records[0].compactor_model == "claude-sonnet-5-5" and records[0].turns_folded >= 2
    assert records[0].tokens_before >= 900 and records[0].tokens_after > 0 and records[0].key == "context/compaction-01.json"
    stored = json.loads(await store.get("t1", "context/compaction-01.json"))
    assert stored["summary"]["next_action"] == "Polish the labels and finish." and stored["message"].startswith(SUMMARY_HEADING)
    compactor_input = (await store.get("t1", "context/compaction-01-input.txt")).decode()
    assert "## Turn 1" in compactor_input and "<version 2 of chart.py, " in compactor_input  # version 1 was already a stub
    folded = json.loads(await store.get("t1", "context/compaction-01-folded.json"))
    assert len(folded) == len(before) + 2 - len(history) and folded[0]["kind"] == "response"  # before + the turn that followed it, minus the tail
    assert len(json.loads(await store.get("t1", "transcript.json"))["per_request_usage"]) == 10  # every request, folded ones included
    assert done.usage.cost_usd >= sum(r.cost_usd for r in records) > 0
    assert done.context.fetches == 1
    result = json.loads(await store.get("t1", "result.json"))
    assert result["context"]["compactions"][0]["key"] == "context/compaction-01.json"
    transcript = json.dumps(json.loads(await store.get("t1", "transcript.json")))
    assert SUMMARY_HEADING in transcript
    assert sum(1 for m in history if isinstance(m, ModelRequest) and any(is_cache_marker(p) for p in m.parts)) <= 1


async def test_compactor_failure_leaves_the_history_alone(chart: Skill, tmp_path: Path):
    skill = with_context(chart, budget_tokens=1200)
    source = EXAMPLE.read_text()
    seen: dict[int, list[ModelMessage]] = {}
    turn = {"n": 0}

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        turn["n"] += 1
        seen[turn["n"]] = copy.deepcopy(messages)
        script = {1: ToolCallPart("write_file", {"source": source, "plan": "p"})}
        for k in (2, 3, 4):
            script[k] = ToolCallPart("render", {})
        return ModelResponse(parts=[script.get(turn["n"], ToolCallPart("finish", {"summary": "ok"}))])

    attempts = {"n": 0}

    def broken(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        attempts["n"] += 1
        raise RuntimeError("compactor down")

    runner, _ = runner_for(skill, tmp_path, FunctionModel(model))
    runner.compactor_override = FunctionModel(broken)
    events = await collect(runner, request_for(skill, tmp_path, profile="standard"))
    done = events[-1]
    assert isinstance(done, FinishedEvent) and done.context.compactions == []
    failed = [e for e in events if isinstance(e, CompactionFinishedEvent)]
    assert len([e for e in events if isinstance(e, CompactionStartedEvent)]) == len(failed) == 2  # tried twice, then gave up for the run
    assert all(e.error == "RuntimeError: compactor down" and e.key is None and e.turns_folded == 0 for e in failed)
    assert attempts["n"] == 2
    assert not any(summary_parts(m) for m in seen.values())


def test_due_rules():
    def state(**kw):
        base = dict(context_spec=ContextSpec(sequences=[["write_file", "render"]]), budget_tokens=1000, compaction_errors=0, turns_after_compaction=0)
        return SimpleNamespace(**{**base, **kw})

    prompt = ModelRequest(parts=[UserPromptPart(content="go")])
    big = "x" * 4000  # about 1000 tokens by the estimate
    write = [ModelResponse(parts=[ToolCallPart("write_file", {"source": big}, tool_call_id="w")]), ModelRequest(parts=[ToolReturnPart("write_file", "ok", tool_call_id="w")])]
    render = [ModelResponse(parts=[ToolCallPart("render", {}, tool_call_id="r")]), ModelRequest(parts=[ToolReturnPart("render", "passed", tool_call_id="r")])]
    retry = [ModelResponse(parts=[ToolCallPart("finish", {}, tool_call_id="f")]), ModelRequest(parts=[RetryPromptPart("not yet", tool_name="finish", tool_call_id="f")])]

    messages = [prompt, *write, *render, *write, *render]
    assert compaction_due(messages, state()) == (True, "")
    assert compaction_due(messages, state(budget_tokens=None)) == (False, "no budget: the model has no known context window and budget_tokens is not set")
    assert compaction_due(messages, state(budget_tokens=10_000))[1].endswith("below 75%")
    assert compaction_due([*messages, *write], state())[1] == "the last call opened a sequence"
    both = [
        ModelResponse(parts=[ToolCallPart("write_file", {"source": big}, tool_call_id="w2"), ToolCallPart("render", {}, tool_call_id="r2")]),
        ModelRequest(parts=[ToolReturnPart("write_file", "ok", tool_call_id="w2"), ToolReturnPart("render", "passed", tool_call_id="r2")]),
    ]
    assert compaction_due([*messages, *both], state()) == (True, "")  # write then render in one response: the pair is closed
    assert compaction_due([*messages, *retry], state())[1] == "a retry is pending"
    feedback = [ModelResponse(parts=[TextPart("done, I think")]), ModelRequest(parts=[RetryFeedbackPart(content="call a tool", retry=RetryInfo("no_output"))])]
    assert compaction_due([*messages, *feedback], state())[1] == "a retry is pending"
    assert compaction_due(messages, state(turns_after_compaction=3))[1] == "fewer than two new turns since the last compaction"
    assert compaction_due(messages, state(compaction_errors=2))[1] == "the compactor failed twice; not trying again"
    assert compaction_due([prompt, *write, *render], state())[1] == "nothing to fold yet: the tail is all there is"

    # Partition: the tail is the most recent whole turns within tail_share of the budget, at least one.
    assert len(turns_of(messages)) == 4
    middle, tail = partition(messages, state(budget_tokens=1000))
    assert len(tail) == 1 and len(middle) == 3  # the render turn fits in 200 tokens, the write turn before it does not
    middle, tail = partition(messages, state(budget_tokens=100_000))
    assert len(tail) == 4 and middle == []
    text = render_turns(middle or turns_of(messages)[:2], 1, "chart.py")
    assert text.startswith("## Turn 1\nCalled write_file(") and "... (" not in text  # one long line is not cut
    assert "Result of render: passed" in text


def test_estimates():
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (1158).to_bytes(4, "big") + (2003).to_bytes(4, "big")
    assert image_tokens(png) == 1895  # scaled to 1568 on the long side
    assert image_tokens(b"not a png") == 1500
    message = ModelRequest(parts=[UserPromptPart(content=["x" * 400, BinaryContent(data=png, media_type="image/png")])])
    assert estimate_tokens([message]) == 100 + 1895
    assert estimate_tokens([ModelResponse(parts=[TextPart("a" * 40), ToolCallPart("render", {"dark": True})])]) == 10 + len('{"dark": true}') // 4 + 10
    # The measured case (2026-10-31): reported 39,458 before with an 11k base; the estimate shrank 4:1 -> about 18k, the real next request was 17k.
    assert _tokens_after(39_458, 16_000, 4_000, 11_000) == 18_114
    assert _tokens_after(39_458, 16_000, 4_000, None) == 27_458
    assert _tokens_after(39_458, 16_000, 20_000, 11_000) == 39_458  # never above what was there
