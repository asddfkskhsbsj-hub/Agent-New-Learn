"""Typed events emitted by the agent loop.

The loop never prints: every observable step is an event consumed by a
frontend (TUI renderer, headless JSON stream, tests). Two-way interactions
(permission prompts) go through an injected ``Approver`` callback instead.
"""

from __future__ import annotations

from dataclasses import dataclass, field, is_dataclass
from typing import Any


@dataclass(slots=True)
class Event:
    """Base class; serialize with :func:`event_to_json`."""


@dataclass(slots=True)
class TurnStarted(Event):
    iteration: int  # model call index within this user turn
    model: str


@dataclass(slots=True)
class TextDelta(Event):
    text: str


@dataclass(slots=True)
class ThinkingStarted(Event):
    pass


@dataclass(slots=True)
class ThinkingDelta(Event):
    text: str


@dataclass(slots=True)
class ThinkingEnded(Event):
    text: str  # non-empty under display="updates" => a progress update
    seconds: float
    # "thinking": Claude thinking (progress notes under display="updates");
    # "reasoning": raw chain of thought from an OpenAI-compatible model (shown collapsed).
    kind: str = "thinking"


@dataclass(slots=True)
class ToolCallStreaming(Event):
    """A tool_use block started streaming (input still arriving)."""

    id: str
    name: str


@dataclass(slots=True)
class ToolCallReady(Event):
    id: str
    name: str
    label: str  # short human-readable form, e.g. "bash(pytest -q)"
    input: dict[str, Any]


@dataclass(slots=True)
class ToolProgress(Event):
    id: str
    text: str  # e.g. latest output line of a running command


@dataclass(slots=True)
class ToolCallFinished(Event):
    id: str
    name: str
    is_error: bool
    summary: str
    preview: str = ""
    display: dict[str, Any] | None = None  # e.g. {"kind": "diff", "diff": "..."}
    seconds: float = 0.0
    redacted: dict[str, int] = field(default_factory=dict)  # kind -> values removed from this result


@dataclass(slots=True)
class Citation(Event):
    source: str
    title: str | None
    cited_text: str


@dataclass(slots=True)
class ServerToolUse(Event):
    name: str  # web_search / web_fetch
    detail: str


@dataclass(slots=True)
class Usage(Event):
    input_tokens: int
    output_tokens: int
    cache_read: int
    cache_write: int
    cost_usd: float
    context_tokens: int
    context_budget: int
    session_cost_usd: float


@dataclass(slots=True)
class Notice(Event):
    level: str  # info | warning | error
    text: str


@dataclass(slots=True)
class StreamReset(Event):
    """A retry discarded partially streamed output; frontends should drop it."""

    reason: str


@dataclass(slots=True)
class CompactionStarted(Event):
    mode: str
    tokens_before: int


@dataclass(slots=True)
class CompactionFinished(Event):
    mode: str
    tokens_before: int
    summary_chars: int
    ok: bool


@dataclass(slots=True)
class TodosUpdated(Event):
    todos: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class ModeChanged(Event):
    mode: str


@dataclass(slots=True)
class MemoryRecalled(Event):
    count: int
    items: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Refusal(Event):
    category: str | None
    explanation: str | None


@dataclass(slots=True)
class SubagentEvent(Event):
    parent_id: str
    description: str
    event: Event


@dataclass(slots=True)
class SubagentStarted(Event):
    """A sub-agent began working for the ``task`` call ``parent_id``, in session ``session_id``."""

    parent_id: str
    description: str
    session_id: str


@dataclass(slots=True)
class IncidentUpdated(Event):
    """The incident board changed (ops pack): the whole board, so a frontend can redraw it."""

    incident: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TurnEnded(Event):
    stop_reason: str
    text: str
    iterations: int
    tool_calls: int
    cost_usd: float
    seconds: float


def event_to_json(ev: Event) -> dict[str, Any]:
    d: dict[str, Any] = {"type": type(ev).__name__}
    for k in getattr(ev, "__dataclass_fields__", {}):
        v = getattr(ev, k)
        d[k] = event_to_json(v) if is_dataclass(v) and isinstance(v, Event) else v
    return d
