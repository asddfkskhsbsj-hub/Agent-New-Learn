"""Provider-neutral request/response types and the streaming protocol.

The agent loop talks to a :class:`Provider`; the Anthropic implementation maps
these onto the Messages API, and :mod:`bosun.llm.fake` replays scripted turns for
tests. Content blocks keep the Messages API wire format.
"""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from bosun.core.messages import Block, Message


@dataclass(slots=True)
class ModelRequest:
    model: str
    system: list[Block]
    messages: list[Message]
    tools: list[dict[str, Any]] = field(default_factory=list)  # client tool definitions
    server_tools: list[dict[str, Any]] = field(default_factory=list)  # e.g. web_search
    max_tokens: int = 16_000
    effort: str | None = None
    thinking_display: Literal["updates", "summarized", "omitted"] = "omitted"
    compaction: dict[str, Any] | None = None  # on-demand compaction request
    context_editing: dict[str, Any] | None = None  # context_management config
    output_schema: dict[str, Any] | None = None  # structured outputs (JSON schema)
    cache: bool = True  # top-level automatic caching of the conversation tail
    allow_fallbacks: bool = True
    purpose: str = "main"  # main | subagent | compaction | utility (for usage accounting)


@dataclass(slots=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cost_usd: float = 0.0

    @property
    def cache_write(self) -> int:
        return self.cache_write_5m + self.cache_write_1h

    @property
    def prompt_tokens(self) -> int:
        """Total prompt size: ``input_tokens`` alone is only the uncached remainder."""
        return self.input_tokens + self.cache_read + self.cache_write

    def __add__(self, o: TokenUsage) -> TokenUsage:
        return TokenUsage(
            self.input_tokens + o.input_tokens,
            self.output_tokens + o.output_tokens,
            self.cache_read + o.cache_read,
            self.cache_write_5m + o.cache_write_5m,
            self.cache_write_1h + o.cache_write_1h,
            self.cost_usd + o.cost_usd,
        )


@dataclass(slots=True)
class ModelResponse:
    content: list[Block]
    stop_reason: str | None
    model: str
    usage: TokenUsage  # billed usage, summed over every iteration (fallback / compaction hops)
    context: TokenUsage  # usage of the attempt that produced the message (= context size)
    stop_details: dict[str, Any] | None = None
    request_id: str | None = None
    fallback_served: bool = False
    input_transformations: list[dict[str, Any]] = field(default_factory=list)
    applied_edits: list[dict[str, Any]] = field(default_factory=list)
    latency_s: float = 0.0


StreamKind = Literal[
    "text",
    "thinking_start",
    "thinking",
    "tool_start",
    "block_stop",
    "citation",
    "fallback",
    "retry",
    "reset",
    "done",
]


@dataclass(slots=True)
class StreamEvent:
    kind: StreamKind
    text: str = ""
    index: int = -1
    block: dict[str, Any] | None = None
    response: ModelResponse | None = None
    delay: float = 0.0


class Switches:
    """Mixin for a provider's feature switches: each can be turned off once (after a 400 names it)."""

    disabled: dict[str, str]

    def disable(self, name: str, reason: str) -> bool:
        if not getattr(self, name, False):
            return False
        setattr(self, name, False)
        self.disabled[name] = reason
        return True


class ProviderError(Exception):
    """A failure the user should see in plain words."""

    def __init__(self, message: str, *, retryable: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class AuthError(ProviderError):
    pass


class ContextOverflowError(ProviderError):
    """The prompt no longer fits; the caller should compact and retry."""


class Provider(Protocol):
    def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]: ...

    async def count_tokens(self, request: ModelRequest) -> int | None: ...

    async def close(self) -> None: ...


def backoff_delay(attempt: int, retry_after: float | None) -> float:
    """Jittered exponential backoff; a server-provided ``retry-after`` wins (bounded)."""
    if retry_after is not None:
        return min(max(retry_after, 0.5), 120.0)
    return min(60.0, 2 ** (attempt - 1)) * (0.75 + random.random() * 0.5)


def parse_retry_after(headers: Any) -> float | None:
    """``retry-after-ms`` / ``retry-after`` (seconds) from response headers, if present and numeric."""
    if headers is None:
        return None
    try:
        if ms := headers.get("retry-after-ms"):
            return float(ms) / 1000
        if s := headers.get("retry-after"):
            return float(s)
    except (TypeError, ValueError):
        return None
    return None


async def complete(provider: Provider, request: ModelRequest) -> ModelResponse:
    """Run a request to completion (streaming under the hood, for timeout safety)."""
    final: ModelResponse | None = None
    async for ev in provider.stream(request):
        if ev.kind == "done":
            final = ev.response
    if final is None:  # pragma: no cover - providers always end with "done"
        raise ProviderError("model stream ended without a final message")
    return final
