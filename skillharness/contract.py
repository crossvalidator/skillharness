"""The run contract: what goes in, the events that come out while it runs, and the result.

A consumer talks to a `Runner`, never to a model. The Pydantic AI runner is the implementation here;
a runner on another agent framework would translate its stream into these same events.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, Field

Effort = Literal["low", "medium", "high", "xhigh", "max"]
StopReason = Literal["model", "run_cap", "time_limit", "cost_limit", "turn_limit"]


class Budget(BaseModel):
    """Hard limits the harness enforces, whatever the model does."""

    runs: int  # command runs that count toward the budget
    seconds: int  # wall time for the whole run
    dollars: float  # model cost cap
    options: set[str] = set()  # command options the model may use; others are ignored and logged
    effort: Effort = "high"  # reasoning effort, the same word on both providers
    request_limit: int  # backstop on model turns


class SkillRef(BaseModel):
    name: str
    git_hash: str


class RunRequest(BaseModel):
    run_id: str
    prompt: str
    skill: SkillRef
    profile: str
    model: str
    vars: dict[str, str] = {}  # filled into the manifest's per-run prompt lines
    budget: Budget
    workdir: Path


class UsageTotals(BaseModel):
    requests: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class InfraTotals(BaseModel):
    """What the run cost beyond the model. Filled in by a consumer that measures it; absent locally."""

    sandbox_seconds: float = 0.0
    function_seconds: float = 0.0
    compute_cost_usd: float = 0.0
    store_writes: int = 0
    store_reads: int = 0
    store_cost_usd: float = 0.0


class CompactionRecord(BaseModel):
    """One compaction: the middle of the history folded into a summary by a cheaper model."""

    round: int  # command rounds done when it happened
    turns_folded: int
    turns_kept: int  # the verbatim tail
    tokens_before: int  # what the previous request used, as reported
    tokens_after: int  # estimated for the next request
    seconds: float
    cost_usd: float  # the compactor's call; counted in the run's cost
    compactor_model: str
    key: str  # context/compaction-NN.json in the run folder


class ContextTotals(BaseModel):
    """What context management did to the model's history during the run (docs/context-management.md)."""

    elided_images: int = 0  # images replaced by a stub in older command results
    elided_versions: int = 0  # earlier artifact versions replaced by a stub in write_file arguments
    stored_text_results: int = 0  # long text results written to the store and shown as a head plus a stub
    fetches: int = 0  # fetch_result calls the model made
    compactions: list[CompactionRecord] = []


# --- events ---


class PlanEvent(BaseModel):
    """The plan the model gave with its first write."""

    type: Literal["plan"] = "plan"
    text: str


class ArtifactWrittenEvent(BaseModel):
    type: Literal["artifact_written"] = "artifact_written"
    key: str
    bytes: int


class CommandStartedEvent(BaseModel):
    type: Literal["command_started"] = "command_started"
    command: str
    round: int
    max_rounds: int
    argv: list[str]


class CommandFinishedEvent(BaseModel):
    type: Literal["command_finished"] = "command_finished"
    command: str
    round: int
    ok: bool
    log: str
    outputs: dict[str, str] = {}  # output name -> store key, when the command succeeded
    images: list[str] = []  # store keys, in the order the model saw them
    seconds: float


class NoteEvent(BaseModel):
    """Text the model wrote between tool calls. Progress for a run page, not part of the result."""

    type: Literal["note"] = "note"
    text: str


class CompactionStartedEvent(BaseModel):
    """The history is being folded; the next model request waits for it."""

    type: Literal["compaction_started"] = "compaction_started"
    round: int
    tokens_before: int
    budget_tokens: int


class CompactionFinishedEvent(BaseModel):
    type: Literal["compaction_finished"] = "compaction_finished"
    round: int
    tokens_before: int
    tokens_after: int
    turns_folded: int
    seconds: float
    cost_usd: float
    key: str | None  # context/compaction-NN.json, or None when the compactor failed
    error: str | None = None  # set when the compactor failed; the history was left alone


class FinishedEvent(BaseModel):
    type: Literal["finished"] = "finished"
    summary: str
    extra: dict[str, Any] = {}  # the manifest's extra finish fields
    artifact_key: str
    outputs: dict[str, str] = {}  # output name -> store key of the last successful result
    transcript_key: str
    rounds: int
    seconds: float
    usage: UsageTotals
    stopped_by: StopReason
    context: ContextTotals = Field(default_factory=ContextTotals)
    infra: InfraTotals | None = None


class FailedEvent(BaseModel):
    type: Literal["failed"] = "failed"
    reason: str
    transcript_key: str | None
    rounds: int
    seconds: float
    usage: UsageTotals
    context: ContextTotals = Field(default_factory=ContextTotals)
    infra: InfraTotals | None = None


Event = Annotated[
    PlanEvent
    | ArtifactWrittenEvent
    | CommandStartedEvent
    | CommandFinishedEvent
    | NoteEvent
    | CompactionStartedEvent
    | CompactionFinishedEvent
    | FinishedEvent
    | FailedEvent,
    Field(discriminator="type"),
]
TerminalEvent = FinishedEvent | FailedEvent


class Runner(Protocol):
    def run(self, request: RunRequest) -> AsyncIterator[Event]:
        """Yield events as they happen. The last event is always `finished` or `failed`."""
        ...
