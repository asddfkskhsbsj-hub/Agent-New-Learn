"""Deterministic scripted provider for tests, demos and TUI smoke tests.

A script is a list of turns; each turn is a list of content blocks (or a
callable that builds them from the request). Text and thinking are streamed in
small chunks so frontends exercise their incremental rendering paths.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bosun.core.messages import Block, estimate_tokens
from bosun.llm.base import ModelRequest, ModelResponse, StreamEvent, TokenUsage

_ids = itertools.count(1)


def text(t: str) -> Block:
    return {"type": "text", "text": t}


def thinking(t: str) -> Block:
    return {"type": "thinking", "thinking": t, "signature": "fake-signature"}


def tool(name: str, **input: Any) -> Block:
    return {"type": "tool_use", "id": f"toolu_fake_{next(_ids):04d}", "name": name, "input": input}


@dataclass
class FakeTurn:
    blocks: list[Block]
    stop_reason: str | None = None
    error: Exception | None = None
    delay: float = 0.0
    stop_details: dict[str, Any] | None = None


Step = FakeTurn | list[Block] | Callable[[ModelRequest], "FakeTurn | list[Block]"]


@dataclass
class FakeProvider:
    script: list[Step] = field(default_factory=list)
    default_text: str = "Done."
    chunk: int = 16
    delay: float = 0.0
    requests: list[ModelRequest] = field(default_factory=list)
    model_name: str | None = None

    def __post_init__(self) -> None:
        self._queue = list(self.script)

    def push(self, *steps: Step) -> None:
        self._queue.extend(steps)

    @classmethod
    def from_json(cls, path: str | Path, **kw: Any) -> FakeProvider:
        """``[{"text": "...", "thinking": "...", "tools": [{"name": n, "input": {...}}], "delay": 0.02}]``"""
        return cls.from_steps(json.loads(Path(path).read_text(encoding="utf-8")), **kw)

    @classmethod
    def from_steps(cls, turns: list[dict[str, Any]], **kw: Any) -> FakeProvider:
        """The turns of :meth:`from_json`, already parsed (pack evaluations write them in TOML)."""
        steps: list[Step] = []
        for t in turns:
            bl: list[Block] = []
            if t.get("thinking"):
                bl.append(thinking(t["thinking"]))
            if t.get("text"):
                bl.append(text(t["text"]))
            for tu in t.get("tools", []):
                bl.append(tool(tu["name"], **tu.get("input", {})))
            steps.append(FakeTurn(bl, delay=float(t.get("delay", 0.0))))
        return cls(script=steps, **kw)

    def _next(self, req: ModelRequest) -> FakeTurn:
        if req.compaction is not None and (not self._queue or not _is_compaction_step(self._queue[0])):
            summary = f"Summary of {len(req.messages)} earlier messages (fake)."
            return FakeTurn(
                [{"type": "compaction", "content": summary, "signature": "fake-sig"}], "compaction"
            )
        if not self._queue:
            return FakeTurn([text(self.default_text)])
        step = self._queue.pop(0)
        if callable(step) and not isinstance(step, FakeTurn):
            step = step(req)
        if isinstance(step, list):
            step = FakeTurn(step)
        return step

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        self.requests.append(copy.deepcopy(request))
        turn = self._next(request)
        if turn.error is not None:
            raise turn.error
        delay = turn.delay or self.delay
        out_blocks: list[Block] = []
        for i, b in enumerate(turn.blocks):
            b = copy.deepcopy(b)
            t = b.get("type")
            if t == "text":
                for j in range(0, len(b["text"]), self.chunk):
                    yield StreamEvent("text", text=b["text"][j : j + self.chunk], index=i)
                    if delay:
                        await asyncio.sleep(delay)
            elif t == "thinking":
                yield StreamEvent("thinking_start", index=i)
                for j in range(0, len(b["thinking"]), self.chunk):
                    yield StreamEvent("thinking", text=b["thinking"][j : j + self.chunk], index=i)
                    if delay:
                        await asyncio.sleep(delay)
            elif t == "tool_use":
                yield StreamEvent("tool_start", index=i, block={"id": b["id"], "name": b["name"]})
                if delay:
                    await asyncio.sleep(delay)
            elif t == "fallback":
                yield StreamEvent("fallback", index=i, block=b)
            yield StreamEvent("block_stop", index=i, block=b)
            out_blocks.append(b)
        stop = turn.stop_reason or (
            "tool_use" if any(b.get("type") == "tool_use" for b in out_blocks) else "end_turn"
        )
        prompt = (
            estimate_tokens(request.system)
            + estimate_tokens(request.messages)
            + estimate_tokens(request.tools)
        )
        usage = TokenUsage(input_tokens=prompt, output_tokens=estimate_tokens(out_blocks))
        if stop == "compaction":
            usage = TokenUsage(input_tokens=prompt, output_tokens=0)
        resp = ModelResponse(
            content=out_blocks,
            stop_reason=stop,
            model=self.model_name or request.model,
            usage=usage,
            context=usage,
            stop_details=turn.stop_details,
        )
        yield StreamEvent("done", response=resp)

    async def count_tokens(self, request: ModelRequest) -> int | None:
        return (
            estimate_tokens(request.system)
            + estimate_tokens(request.messages)
            + estimate_tokens(request.tools)
        )

    async def close(self) -> None:
        return None


def _is_compaction_step(step: Step) -> bool:
    if isinstance(step, FakeTurn):
        return any(b.get("type") == "compaction" for b in step.blocks)
    if isinstance(step, list):
        return any(b.get("type") == "compaction" for b in step)
    return False
