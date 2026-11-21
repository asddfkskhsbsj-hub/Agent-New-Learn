"""Tool execution pipeline.

validate -> permission (rules, mode, PreToolUse hooks, user approval)
-> run (crash-isolated) -> PostToolUse hooks -> truncate/spill -> tool_result

Consecutive concurrency-safe calls (reads, searches, sub-agents) run in
parallel; anything with side effects runs alone, in the order the model
issued it. Approval prompts are serialized so only one is ever on screen.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from rein.core.events import Event, ToolCallFinished, ToolCallReady
from rein.core.hooks import HookManager
from rein.core.messages import Block, tool_result_block
from rein.core.permissions import ApprovalRequest, Decision, PermissionEngine
from rein.paths import outputs_dir
from rein.tools.base import Tool, ToolContext, ToolRegistry, ToolResult, error, format_validation_error

log = logging.getLogger(__name__)


class ToolExecutor:
    def __init__(
        self,
        tools: ToolRegistry,
        permissions: PermissionEngine,
        hooks: HookManager,
        make_ctx: Callable[[str], ToolContext],
        *,
        max_result_chars: int = 40_000,
    ) -> None:
        self.tools = tools
        self.permissions = permissions
        self.hooks = hooks
        self.make_ctx = make_ctx
        self.max_result_chars = max_result_chars
        self._approval_lock = asyncio.Lock()

    def _safe(self, call: Block) -> bool:
        tool = self.tools.get(call.get("name", ""))
        if tool is None:
            return False
        try:
            return bool(tool.call_is_concurrency_safe(call.get("input")))
        except Exception:  # a classifier bug must not break the round
            return False

    def _batches(self, calls: list[Block]) -> list[list[Block]]:
        batches: list[list[Block]] = []
        for c in calls:
            if self._safe(c) and batches and batches[-1] and all(self._safe(x) for x in batches[-1]):
                batches[-1].append(c)
            else:
                batches.append([c])
        return batches

    async def run_all(self, calls: list[Block], emit: Callable[[Event], None]) -> list[Block]:
        results: dict[str, Block] = {}
        for batch in self._batches(calls):
            if len(batch) == 1:
                results[batch[0]["id"]] = await self.run_one(batch[0], emit)
            else:
                outs = await asyncio.gather(*(self.run_one(c, emit) for c in batch))
                for c, r in zip(batch, outs, strict=True):
                    results[c["id"]] = r
        return [results[c["id"]] for c in calls]

    async def run_one(self, call: Block, emit: Callable[[Event], None]) -> Block:
        """Run one call; never raises (except cancellation): every failure becomes an error result.

        A call that raises would leave its ``tool_use`` without a ``tool_result``, and the API
        rejects every later request in the session until that is repaired.
        """
        try:
            return await self._run_one(call, emit)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            name = call.get("name", "")
            log.exception("tool call %s failed outside the tool", name)
            res = error(f"Tool {name} could not be run: {type(e).__name__}: {e}")
            return self._finish(call["id"], name, res, emit, 0.0)

    async def _run_one(self, call: Block, emit: Callable[[Event], None]) -> Block:
        call_id, name, raw = call["id"], call.get("name", ""), call.get("input", {})
        tool = self.tools.get(name)
        if tool is None:
            emit(ToolCallReady(call_id, name, f"{name}(…)", raw if isinstance(raw, dict) else {}))
            res = error(f"Unknown tool {name!r}. Available tools: {', '.join(self.tools.names())}.")
            return self._finish(call_id, name, res, emit, 0.0)
        try:
            args = tool.validate(raw)
        except (ValidationError, ValueError, TypeError) as e:
            emit(ToolCallReady(call_id, name, f"{name}(…)", raw if isinstance(raw, dict) else {}))
            received = json.dumps(raw, ensure_ascii=False, default=str)[:2000]
            problem = (
                format_validation_error(e) if isinstance(e, ValidationError) else f"Invalid tool input: {e}"
            )
            res = error(
                f"{problem}\nReceived input: {received}\nFix the input and call again.",
                summary="invalid input",
            )
            return self._finish(call_id, name, res, emit, 0.0)

        emit(ToolCallReady(call_id, name, tool.label(args), args.model_dump(mode="json", exclude_none=True)))
        ctx = self.make_ctx(call_id)
        denial = await self._authorize(tool, args, ctx, call_id, raw)
        if denial is not None:
            return self._finish(call_id, name, denial, emit, 0.0)

        t0 = time.monotonic()
        try:
            res = await tool.run(args, ctx)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # tools must never crash the loop
            log.exception("tool %s crashed", name)
            res = error(f"Tool {name} failed: {type(e).__name__}: {e}")
        elapsed = time.monotonic() - t0

        if self.hooks.has("PostToolUse"):
            hr = await self.hooks.run(
                "PostToolUse",
                {
                    "tool_name": name,
                    "tool_input": raw,
                    "tool_response": _as_text(res.content)[:20_000],
                    "is_error": res.is_error,
                },
                tool_name=name,
            )
            extra = [*hr.context, *([f"[hook] {hr.reason}"] if hr.blocked else [])]
            feedback = "\n".join(f"<hook-feedback>{x}</hook-feedback>" for x in extra)
            if extra and isinstance(res.content, str):
                res.content += "\n\n" + feedback
            elif extra and not any(
                isinstance(b, dict) and b.get("type") == "search_result" for b in res.content
            ):
                res.content = [*res.content, {"type": "text", "text": feedback}]  # search results stay pure
        return self._finish(call_id, name, res, emit, elapsed)

    async def _authorize(
        self, tool: Tool, args: Any, ctx: ToolContext, call_id: str, raw: Any
    ) -> ToolResult | None:
        check = self.permissions.evaluate(tool, args, ctx)
        if check.decision is Decision.DENY:
            return error(check.reason or "Not permitted.", summary="denied")
        if self.hooks.has("PreToolUse"):
            hr = await self.hooks.run(
                "PreToolUse", {"tool_name": tool.name, "tool_input": raw}, tool_name=tool.name
            )
            if hr.blocked:
                return error(f"Blocked by a PreToolUse hook: {hr.reason}", summary="blocked by hook")
            if hr.approve:
                return None
        if check.decision is Decision.ALLOW:
            return None
        if ctx.approve is None:
            return error(
                f"{tool.name} requires user approval, which isn't available in this run "
                "(non-interactive, or a sub-agent). Use a different approach or ask the user.",
                summary="needs approval",
            )
        req = ApprovalRequest(
            tool_name=tool.name,
            label=tool.label(args),
            title=check.title or tool.name,
            detail=check.detail,
            display=check.display,
            warning=check.warning,
            suggest=check.suggest,
        )
        async with self._approval_lock:
            resp = await ctx.approve(req)
        if resp.choice == "deny":
            msg = "The user denied this tool call."
            if resp.feedback:
                msg += f" Their instructions: {resp.feedback}"
            else:
                msg += " Don't retry it; adjust your approach or ask the user how to proceed."
            return error(msg, summary="denied by user")
        if resp.choice == "allow_always" and check.suggest:
            self.permissions.grant(check.suggest)
        return None

    def _finish(
        self, call_id: str, name: str, res: ToolResult, emit: Callable[[Event], None], elapsed: float
    ) -> Block:
        content = res.content
        if isinstance(content, str) and len(content) > self.max_result_chars:
            content = self._spill(call_id, name, content)
        elif isinstance(content, list):
            content = self._bound_blocks(call_id, name, content)
        emit(
            ToolCallFinished(
                call_id,
                name,
                res.is_error,
                res.summary or ("error" if res.is_error else "done"),
                res.preview,
                res.display,
                elapsed,
            )
        )
        return tool_result_block(call_id, content, is_error=res.is_error)

    def _bound_blocks(self, call_id: str, name: str, content: list[Block]) -> list[Block]:
        """Multi-block results (MCP, images) get the same text budget as plain ones."""
        total = sum(
            len(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
        if total <= self.max_result_chars:
            return content
        joined = "\n\n".join(b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text")
        others = [b for b in content if not (isinstance(b, dict) and b.get("type") == "text")]
        return [{"type": "text", "text": self._spill(call_id, name, joined)}, *others]

    def _spill(self, call_id: str, name: str, text: str) -> str:
        """Keep head and tail in context; save the full output for paging."""
        try:
            root = self.make_ctx(call_id).root
            path = outputs_dir(root) / f"{name}-{call_id[-10:]}.txt"
            path.write_text(text, encoding="utf-8")
            where = f"The full output ({len(text):,} chars) was saved to {path}; page through it with read_file (offset/limit) or grep."
        except OSError:
            where = f"The full output was {len(text):,} chars."
        head, tail = int(self.max_result_chars * 0.7), int(self.max_result_chars * 0.25)
        return f"{text[:head]}\n\n[... output truncated. {where} ...]\n\n{text[-tail:]}"


def _as_text(content: str | list[Block]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
