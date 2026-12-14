"""The agent loop.

One call to :meth:`Agent.run` handles one user message: it may make many model
calls (tool rounds, pause_turn resumptions, output-limit continuations, Stop
hook re-entries) and yields typed events throughout.

Correctness properties this loop maintains:

* The transcript is append-only. Mode changes, date changes and effort changes
  are *appended* as mid-conversation system messages; reminders are text
  blocks after tool results; nothing earlier is ever rewritten.
* Every ``tool_use`` gets a ``tool_result`` in the very next user message, even
  when a call is unknown, invalid, denied, truncated by the output limit, or
  interrupted by the user (repair happens by appending, on cancellation too).
* Tools are never executed for a refused turn, for ``tool_use`` blocks emitted
  before a fallback boundary, or for inputs truncated by ``max_tokens``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bosun.config import Settings
from bosun.core.audit import AuditLog
from bosun.core.context import ContextManager
from bosun.core.events import (
    Citation,
    CompactionFinished,
    CompactionStarted,
    Event,
    MemoryRecalled,
    ModeChanged,
    Notice,
    Refusal,
    ServerToolUse,
    StreamReset,
    TextDelta,
    ThinkingDelta,
    ThinkingEnded,
    ThinkingStarted,
    ToolCallStreaming,
    TurnEnded,
    TurnStarted,
    Usage,
)
from bosun.core.executor import ToolExecutor
from bosun.core.hooks import HookManager
from bosun.core.messages import (
    Block,
    Message,
    assistant_text,
    estimate_tokens,
    pending_tool_use_ids,
    runnable_tool_uses,
    sanitize_assistant_content,
    text_block,
    tool_result_block,
    user_message,
)
from bosun.core.permissions import ApprovalRequest, ApprovalResponse, PermissionEngine
from bosun.core.session import LEASE_TTL_S, Session, SessionConflict, SessionStore
from bosun.core.views import ToolViews
from bosun.llm.base import ContextOverflowError, ModelRequest, ModelResponse, Provider, ProviderError
from bosun.models import get_model, normalize_effort
from bosun.redact import Redactor
from bosun.spend import SpendCeiling
from bosun.tools.base import FileTracker, Services, ToolContext, ToolRegistry

log = logging.getLogger(__name__)

Approver = Callable[[ApprovalRequest], Awaitable[ApprovalResponse]]
Recall = Callable[[str], Awaitable[list[str]]]

TRUNCATED_CALL = (
    "This tool call was not run: your response hit the output token limit while writing it, so its input was "
    "truncated. Re-issue it with less content per call (for example, split a large file into several edits)."
)
# The results the harness gives tool calls that never got one of their own (the turn was interrupted,
# crashed or died with its process). A call answered with one of these did not run, or not to the end.
UNFINISHED_CALL = "This tool call did not finish: the previous turn ended unexpectedly."
FAILED_TURN_CALL = "This tool call failed: the turn ended with an internal error."
INTERRUPTED_CALL = "Interrupted by the user before this tool call finished."
HARNESS_ANSWERS = (UNFINISHED_CALL, FAILED_TURN_CALL, INTERRUPTED_CALL)
CONTINUE_AFTER_LIMIT = (
    "Your previous response was cut off by the output token limit. Continue exactly where you left off."
)
CONTINUE_AFTER_COMPACTION = (
    "The conversation was compacted to free up context; the summary above covers the earlier work. "
    "Continue the task from where you left off."
)

MODE_NOTES = {
    "plan": "Plan mode is now active: only read-only tools may run. Research the task, then call exit_plan_mode "
    "with a concrete plan and wait for the user's approval before changing anything.",
    "accept-edits": "The user enabled accept-edits mode: file edits inside the project are applied without "
    "asking. Other side effects still need approval.",
    "bypass": "The user enabled bypass mode: tool calls run without approval prompts. Be especially careful with "
    "destructive or irreversible actions.",
    "default": "The user returned to the default permission mode: actions with side effects need approval.",
}


@dataclass
class _Done:
    response: ModelResponse


@dataclass
class _ApprovalMarker:
    """An approval request travelling through the event queue (see ``_approve_in_band``)."""

    request: ApprovalRequest
    future: asyncio.Future[ApprovalResponse]


@dataclass
class _TurnStats:
    started: float
    cost_start: float
    iterations: int = 0
    tool_calls: int = 0
    final_text: str = ""


class Agent:
    def __init__(
        self,
        *,
        settings: Settings,
        provider: Provider,
        session: Session,
        store: SessionStore,
        tools: ToolRegistry,
        permissions: PermissionEngine,
        hooks: HookManager,
        services: Services,
        root: Path,
        system: list[Block],
        server_tools: list[dict[str, Any]] | None = None,
        approver: Approver | None = None,
        recall: Recall | None = None,
        on_compacted: Callable[[str], object] | None = None,
        depth: int = 0,
        effort: str | None = None,
        purpose: str = "main",
        redactor: Redactor | None = None,
        audit: AuditLog | None = None,
        views: ToolViews | None = None,
        spend: SpendCeiling | None = None,
    ) -> None:
        self.settings = settings
        self.spend = spend  # checked before each model call (bosun.spend)
        self.provider = provider
        self.session = session
        self.store = store
        self.tools = tools
        self.permissions = permissions
        self.hooks = hooks
        self.services = services
        self.root = root
        self.approver = approver
        self.recall = recall
        self.on_compacted = on_compacted
        self.depth = depth
        self.purpose = purpose
        self.files = FileTracker()
        self.shared: dict[str, Any] = {"cwd": root}
        self.context = ContextManager(settings, session, store, provider)
        self.tool_defs = tools.definitions()
        self.server_tools = list(server_tools or [])
        self._freeze_prompt(system)
        self.context.overhead_tokens = estimate_tokens(self.system) + estimate_tokens(self.tool_defs)
        st = session.state
        self.effort: str = st.setdefault("effort", effort or settings.model.effort)
        st.setdefault("permission_mode", permissions.mode)
        permissions.mode = st["permission_mode"]
        permissions.subscribe(self._on_mode_change)
        self._pending: dict[str, Message] = {}
        self._compaction_ok = False
        self._auto_compact_blocked = False  # an automatic compaction failed this turn: don't retry each round
        self._session_hooks_done = False
        self._interrupted_partial: str | None = None
        self._partial: list[str] = []
        self._emit_queue: asyncio.Queue[Event] | None = None
        self.redactor = redactor
        self.executor = ToolExecutor(
            tools,
            permissions,
            hooks,
            self._make_ctx,
            max_result_chars=settings.context.tool_result_max_chars,
            redactor=redactor,
            audit=(lambda entry: audit.record(session.id, entry)) if audit is not None else None,
            record_view=(lambda call_id, d: views.save(session.id, call_id, d))
            if views is not None
            else None,
        )

    # ------------------------------------------------------------------ setup

    def _freeze_prompt(self, system: list[Block]) -> None:
        """The first request fixes system + tools for the session; resumes reuse them."""
        defs = json.dumps(self.tool_defs, sort_keys=True, ensure_ascii=False)
        if self.session.system is None:
            self.store.freeze_prompt(self.session, system, self.tool_defs)
        elif self.session.tools_json and self.session.tools_json != defs:
            log.info(
                "tool set changed since session %s started; thinking from earlier turns may be dropped",
                self.session.id,
            )
            self.store.freeze_prompt(self.session, self.session.system, self.tool_defs)
        self.system: list[Block] = self.session.system or system

    def _make_ctx(self, call_id: str) -> ToolContext:
        return ToolContext(
            root=self.root,
            settings=self.settings,
            session=self.session,
            files=self.files,
            services=self.services,
            permissions=self.permissions,
            emit=self._emit,
            approve=self._approve_in_band if self.approver is not None else None,
            shared=self.shared,
            tool_use_id=call_id,
            depth=self.depth,
        )

    def _emit(self, ev: Event) -> None:
        if self._emit_queue is not None:
            self._emit_queue.put_nowait(ev)

    async def _approve_in_band(self, req: ApprovalRequest) -> ApprovalResponse:
        """Route an approval through the event queue instead of calling the approver directly.

        Tools run in a separate task from the event consumer. Calling the approver
        from the tool's task would let it open a dialog while earlier events are
        still queued (wrong order) and while new ones get printed over the dialog.
        Queued in-band, the pump resolves it only after every earlier event has
        been delivered, and delivers nothing else until the user has answered.
        """
        assert self.approver is not None
        if self._emit_queue is None:  # not inside a tool round (e.g. a user `!` command)
            return await self.approver(req)
        fut: asyncio.Future[ApprovalResponse] = asyncio.get_running_loop().create_future()
        self._emit_queue.put_nowait(_ApprovalMarker(req, fut))  # type: ignore[arg-type]
        return await fut

    # ------------------------------------------------------------------ controls

    @property
    def mode(self) -> str:
        return self.permissions.mode

    def set_mode(self, mode: str) -> None:
        """User-driven mode change; announced to the model with the next user turn."""
        if mode == self.permissions.mode:
            return
        self._pending["mode"] = {"role": "system", "content": MODE_NOTES[mode]}
        self.permissions.set_mode(mode)  # type: ignore[arg-type]

    def detach(self) -> None:
        """Stop following the shared permission engine (call when this agent is replaced)."""
        self.permissions.unsubscribe(self._on_mode_change)

    def _on_mode_change(self, mode: str) -> None:
        # Fires for user-driven changes and for tool-driven ones (plan approval,
        # "accept all edits"); the latter are already visible to the model in a tool result.
        self.session.state["permission_mode"] = mode
        self.store.save_state(self.session)
        self._emit(ModeChanged(mode))

    def _message_effort_ok(self) -> bool:
        """Whether a per-message effort marker reaches the current model (the same condition the
        Anthropic provider applies when it builds the request; other providers never take one)."""
        spec = get_model(self.session.model)
        features = getattr(self.provider, "features", None)
        return bool(
            spec.system_messages
            and spec.thinking != "budget"
            and features is not None
            and getattr(features, "message_effort", False)
            and getattr(features, "system_messages", False)
        )

    def set_effort(self, level: str) -> str:
        """Change effort without a cache reset when the model supports per-message effort."""
        spec = get_model(self.session.model)
        eff = normalize_effort(spec, level) or level
        # A marker is appended either way: markers apply from their position on, so a later one must
        # override an earlier one after switching back to a model that takes them (others drop it).
        self._pending["effort"] = {"role": "system", "content": [], "output_config": {"effort": eff}}
        if self._message_effort_ok():
            self.session.state["effort_current"] = eff
        else:
            self.effort = eff
            self.session.state["effort"] = eff
            self.session.state.pop("effort_current", None)
        self.store.save_state(self.session)
        return eff

    @property
    def current_effort(self) -> str:
        return str(self.session.state.get("effort_current") or self.effort)

    def set_model(self, model: str, server_tools: list[dict[str, Any]] | None = None) -> None:
        """Switch models; ``server_tools`` are the new model's server-side tools (its versions)."""
        self.session.model = model
        if server_tools is not None:
            self.server_tools = list(server_tools)
        self.store.save_state(self.session)

    def _append(self, msg: Message, kind: str = "message") -> None:
        window = self.session.window()
        if msg.get("role") == "user" and window and window[-1].get("role") == "system":
            # A system message must be last or followed by an assistant turn. When a
            # turn produced no reply (refusal, error, interrupt) we can't delete it,
            # so we append a placeholder reply instead.
            self.store.append(
                self.session, {"role": "assistant", "content": [text_block("(no response)")]}, "meta"
            )
        self.store.append(self.session, msg, kind)

    def request(self) -> ModelRequest:
        return ModelRequest(
            model=self.session.model,
            system=self.system,
            messages=self.session.window(),
            tools=self.tool_defs,
            server_tools=self.server_tools,
            max_tokens=self.settings.model.max_tokens,
            # A per-message effort marker only works where the model and API take it; elsewhere
            # (another provider after /model, or the marker negotiated off) the effort travels top-level.
            effort=self.effort if self._message_effort_ok() else self.current_effort,
            thinking_display=self.settings.model.thinking_display,
            context_editing=self.context.editing_config(),
            purpose=self.purpose,
        )

    # ------------------------------------------------------------------ run

    async def run(self, prompt: str | list[Block]) -> AsyncGenerator[Event, None]:
        """One user turn. The session's lease is held for all of it, so a second bosun process on the
        same session is refused before it runs anything (see :meth:`SessionStore.acquire`)."""
        self.store.acquire(self.session)
        heartbeat = asyncio.create_task(self._keep_lease())
        try:
            # aclosing: when the consumer stops early (closes this generator), the turn's own cleanup
            # (answering tool calls left without a result) runs now, inside the lease, not whenever the
            # garbage collector finalizes the inner generator (after the lease, or the database, is gone).
            async with contextlib.aclosing(self._run_turn(prompt)) as turn:
                async for ev in turn:
                    yield ev
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat
            try:
                self.store.release(self.session)
            except Exception:  # (closing database, ...): the lease lapses by itself
                log.warning("could not release the session lease", exc_info=True)

    async def _keep_lease(self) -> None:
        while True:
            await asyncio.sleep(LEASE_TTL_S / 3)
            try:
                if not self.store.renew(self.session):
                    log.warning("lost the lease on session %s", self.session.id)
                    return  # (the next write then fails with a conflict)
            except Exception:
                log.warning("renewing the session lease failed", exc_info=True)

    async def _run_turn(self, prompt: str | list[Block]) -> AsyncGenerator[Event, None]:
        stats = _TurnStats(started=time.monotonic(), cost_start=self.session.totals().cost_usd)
        content = [text_block(prompt)] if isinstance(prompt, str) else list(prompt)
        text = assistant_text(content)
        hook_context: list[str] = []
        if not self._session_hooks_done:
            self._session_hooks_done = True
            if self.hooks.has("SessionStart"):
                hr = await self.hooks.run(
                    "SessionStart", {"source": "resume" if self.session.messages else "startup"}
                )
                for w in hr.warnings:
                    yield Notice("warning", w)
                hook_context += hr.context
        if self.hooks.has("UserPromptSubmit"):
            hr = await self.hooks.run("UserPromptSubmit", {"prompt": text})
            for w in hr.warnings:
                yield Notice("warning", w)
            if hr.blocked:
                yield Notice("warning", f"Prompt blocked by hook: {hr.reason}")
                yield TurnEnded("blocked", "", 0, 0, 0.0, 0.0)
                return
            hook_context += hr.context

        self._auto_compact_blocked = False
        if self.context.should_compact():
            async for ev in self._compact():
                yield ev
            self._auto_compact_blocked = not self._compaction_ok

        preamble: list[Block] = []
        if self._interrupted_partial is not None:
            note = "[The user interrupted your previous response."
            if self._interrupted_partial:
                note += f" Your partial response was: {self._interrupted_partial[:1500]!r}"
            preamble.append(text_block(note + "]"))
            self._interrupted_partial = None
        if self.recall is not None and text.strip():
            try:
                memories = await self.recall(text)
            except Exception:  # memory is an optimisation; never fail the turn on it
                log.exception("memory recall failed")
                memories = []
            if memories:
                body = "\n".join(f"- {m}" for m in memories)
                preamble.append(text_block(f"<recalled-memories>\n{body}\n</recalled-memories>"))
                yield MemoryRecalled(len(memories), memories)
        for c in hook_context:
            preamble.append(text_block(f"<hook-context>\n{c}\n</hook-context>"))

        # A previous turn that died mid tool round (crash, killed process, a bug) left calls
        # without results; the API rejects every later request until they are answered.
        self._answer_dangling(UNFINISHED_CALL)

        today = time.strftime("%Y-%m-%d")
        if self.session.state.setdefault("date", today) != today:
            self.session.state["date"] = today
            self._pending["date"] = {"role": "system", "content": f"The current date is now {today}."}

        self._append(user_message(*preamble, *content))
        self._flush_pending()
        try:
            async for ev in self._loop(stats):
                yield ev
        except (asyncio.CancelledError, GeneratorExit):
            self._repair_after_interrupt()
            raise
        except SessionConflict:
            raise  # another process owns the session now: write nothing more to it
        except BaseException:
            # Unexpected failure: keep the transcript valid for the next turn, then surface it.
            self._answer_dangling(FAILED_TURN_CALL)
            self.store.save_state(self.session)
            raise

    def _flush_pending(self) -> None:
        """Operator-level changes ride as mid-conversation system messages right after a user
        turn (the provider turns them into reminders on models without them)."""
        for key in ("date", "mode", "effort"):
            if key in self._pending:
                self._append(self._pending.pop(key), kind="meta")

    def _continue_after_compaction(self) -> None:
        self._append(user_message(CONTINUE_AFTER_COMPACTION))
        self._flush_pending()  # e.g. the permission-mode note scheduled by the compaction

    def _answer_dangling(self, reason: str) -> None:
        pending = pending_tool_use_ids(self.session.window())
        if pending:
            self._append(user_message(*[tool_result_block(i, reason, is_error=True) for i in pending]))

    def _repair_after_interrupt(self) -> None:
        self._answer_dangling(INTERRUPTED_CALL)
        self._interrupted_partial = "".join(self._partial).strip()
        self.store.save_state(self.session)

    async def _loop(self, stats: _TurnStats) -> AsyncIterator[Event]:
        limit_continuations = 0
        stop_hook_rounds = 0
        overflow_retries = 0
        final_stop = "end_turn"
        while True:
            if stats.iterations >= self.settings.context.max_turns:
                yield Notice("warning", f"Stopped after {stats.iterations} model calls (context.max_turns).")
                final_stop = "max_turns"
                break
            if self.spend is not None:  # (before compaction too: that is a model call)
                verdict = self.spend.check(self.session)
                if verdict.stop:
                    yield Notice("warning", verdict.stop)
                    final_stop = "spend_limit"
                    break
                if verdict.warning:
                    yield Notice("info", verdict.warning)
            if stats.iterations > 0 and not self._auto_compact_blocked and self.context.should_compact():
                async for ev in self._compact():
                    yield ev
                if self._compaction_ok:
                    self._continue_after_compaction()
                else:
                    self._auto_compact_blocked = True  # retry at the next turn, not every round

            stats.iterations += 1
            req = self.request()
            yield TurnStarted(stats.iterations, req.model)
            resp: ModelResponse | None = None
            try:
                # aclosing: if our consumer stops early, close the HTTP stream now, not at GC time.
                async with contextlib.aclosing(self._stream(req)) as stream:
                    async for item in stream:
                        if isinstance(item, _Done):
                            resp = item.response
                        else:
                            yield item
            except ContextOverflowError as e:
                if overflow_retries < 1 and self.context.mode() != "off":
                    overflow_retries += 1
                    yield Notice(
                        "warning",
                        "The conversation no longer fits the context window; compacting and retrying.",
                    )
                    async for ev in self._compact():
                        yield ev
                    if self._compaction_ok:
                        self._continue_after_compaction()
                        continue
                yield Notice("error", str(e))
                final_stop = "error"
                break
            except ProviderError as e:
                yield Notice("error", str(e))
                final_stop = "error"
                break
            assert resp is not None

            if resp.stop_reason == "refusal":
                yield self._account(resp)
                d = resp.stop_details or {}
                yield Refusal(d.get("category"), d.get("explanation"))
                final_stop = "refusal"  # partial output is discarded, nothing is appended
                break

            content = sanitize_assistant_content(resp.content)
            if resp.fallback_served:
                yield Notice("info", f"Served by fallback model {resp.model} after a refusal.")
            if not content:
                yield self._account(resp)
                final_stop = resp.stop_reason or "end_turn"
                break
            self._append({"role": "assistant", "content": content})
            self._partial = []  # stored complete: an interrupt from here on has nothing partial to quote
            self.context.record(resp)
            yield self._account(resp)

            stop = resp.stop_reason or "end_turn"
            calls = runnable_tool_uses(content)
            if stop == "pause_turn":
                continue  # server-side tool loop paused; resend as-is to resume
            if stop in ("max_tokens", "model_context_window_exceeded"):
                if calls:  # never run a call whose input may be truncated
                    self._append(
                        user_message(
                            *[tool_result_block(c["id"], TRUNCATED_CALL, is_error=True) for c in calls]
                        )
                    )
                limit_continuations += 1
                if limit_continuations > 3:
                    yield Notice("warning", "Hit the output limit repeatedly; stopping this turn.")
                    final_stop = stop
                    break
                if stop == "model_context_window_exceeded":
                    async for ev in self._compact():
                        yield ev
                    if self._compaction_ok:
                        self._continue_after_compaction()
                        continue
                if not calls:
                    self._append(user_message(CONTINUE_AFTER_LIMIT))
                continue
            if calls:
                results: list[Block] = []
                async with contextlib.aclosing(self._run_tools(calls, results)) as tool_events:
                    async for ev in tool_events:
                        yield ev
                stats.tool_calls += len(calls)
                self._append(user_message(*results, *self._reminders()))
                continue

            if self.hooks.has("Stop") and stop_hook_rounds < 3:
                hr = await self.hooks.run(
                    "Stop",
                    {
                        "stop_hook_active": stop_hook_rounds > 0,
                        "last_assistant_message": assistant_text(content),
                    },
                )
                if hr.blocked:
                    stop_hook_rounds += 1
                    yield Notice("info", f"Stop hook asked to continue: {hr.reason}")
                    self._append(user_message(f"<stop-hook-feedback>\n{hr.reason}\n</stop-hook-feedback>"))
                    continue
            final_stop = stop
            stats.final_text = assistant_text(content)
            break

        self.store.save_state(self.session)
        cost = self.session.totals().cost_usd - stats.cost_start
        yield TurnEnded(
            final_stop,
            stats.final_text,
            stats.iterations,
            stats.tool_calls,
            cost,
            time.monotonic() - stats.started,
        )

    # ------------------------------------------------------------------ pieces

    async def _stream(self, req: ModelRequest) -> AsyncGenerator[Event | _Done]:
        thinking_started = 0.0
        self._partial = []
        async with contextlib.aclosing(self.provider.stream(req)) as provider_stream:  # type: ignore[type-var]
            async for se in provider_stream:
                k = se.kind
                if k == "text":
                    self._partial.append(se.text)
                    yield TextDelta(se.text)
                elif k == "thinking_start":
                    thinking_started = time.monotonic()
                    yield ThinkingStarted()
                elif k == "thinking":
                    yield ThinkingDelta(se.text)
                elif k == "block_stop" and se.block:
                    b = se.block
                    t = b.get("type")
                    if t in ("thinking", "redacted_thinking"):
                        elapsed = time.monotonic() - (thinking_started or time.monotonic())
                        yield ThinkingEnded(str(b.get("thinking") or ""), elapsed)
                    elif t == "reasoning":
                        elapsed = time.monotonic() - (thinking_started or time.monotonic())
                        yield ThinkingEnded(str(b.get("text") or ""), elapsed, kind="reasoning")
                    elif t == "server_tool_use":
                        inp = b.get("input") or {}
                        yield ServerToolUse(str(b.get("name")), str(inp.get("query") or inp.get("url") or ""))
                elif k == "tool_start" and se.block:
                    yield ToolCallStreaming(se.block["id"], se.block["name"])
                elif k == "citation" and se.block:
                    c = se.block
                    src = c.get("source") or c.get("url") or c.get("document_title") or "document"
                    title = c.get("title") or c.get("document_title")
                    yield Citation(str(src), title, str(c.get("cited_text", ""))[:500])
                elif k == "fallback" and se.block:
                    frm = (se.block.get("from") or {}).get("model")
                    to = (se.block.get("to") or {}).get("model")
                    yield Notice("info", f"{frm} declined; {to} is continuing the response.")
                elif k == "reset":
                    self._partial = []
                    yield StreamReset(se.text)
                elif k == "retry":
                    yield Notice(
                        "warning", se.text + (f" (waiting {se.delay:.0f}s)" if se.delay >= 1 else "")
                    )
                elif k == "done" and se.response is not None:
                    yield _Done(se.response)

    async def _run_tools(self, calls: list[Block], out: list[Block]) -> AsyncGenerator[Event]:
        """Run tool calls while forwarding the events they emit (progress, sub-agents)."""
        queue: asyncio.Queue[Event] = asyncio.Queue()
        self._emit_queue = queue
        task = asyncio.create_task(self.executor.run_all(calls, queue.put_nowait))

        async def deliver(item: Any) -> Event | None:
            if not isinstance(item, _ApprovalMarker):
                return item
            # Everything queued before this request has already been yielded (and
            # rendered); nothing else is yielded until the approver returns.
            try:
                item.future.set_result(await self.approver(item.request))  # type: ignore[misc]
            except asyncio.CancelledError:
                item.future.cancel()
                raise
            except BaseException as e:
                if not item.future.done():
                    item.future.set_exception(e)
                raise
            return None

        getter: asyncio.Task[Any] | None = None
        try:
            while True:
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({task, getter}, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    if (ev := await deliver(getter.result())) is not None:
                        yield ev
                else:
                    getter.cancel()
                if task in done:
                    while not queue.empty():
                        if (ev := await deliver(queue.get_nowait())) is not None:
                            yield ev
                    break
            out.extend(task.result())
        finally:
            self._emit_queue = None
            if getter is not None and not getter.done():
                getter.cancel()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _compact(self, instructions: str | None = None) -> AsyncIterator[Event]:
        before = self.context.estimated_tokens()
        mode = self.context.mode()
        yield CompactionStarted(mode, before)
        res = await self.context.compact(self.request(), instructions)
        self._compaction_ok = res.ok
        if res.response is not None:
            yield self._account(res.response, purpose="compaction")
        if res.ok:
            self._auto_compact_blocked = False
            if self.on_compacted is not None:
                try:
                    self.on_compacted(res.summary)
                except Exception:
                    log.exception("on_compacted callback failed")
            # System messages inside the summarized range stop applying: re-announce the mode (not to a
            # sub-agent, whose plan mode is a fixed sandbox) and make the per-message effort top-level.
            if self.mode != "default" and self.depth == 0:
                self._pending["mode"] = {"role": "system", "content": MODE_NOTES[self.mode]}
            if (current := self.session.state.pop("effort_current", None)) is not None:
                self.effort = self.session.state["effort"] = str(current)
                self.store.save_state(self.session)
        else:
            yield Notice("warning", f"Compaction failed: {res.error}")
        yield CompactionFinished(res.mode, before, len(res.summary), res.ok)

    async def compact(self, instructions: str | None = None) -> AsyncIterator[Event]:
        """Manual compaction (``/compact``)."""
        async for ev in self._compact(instructions):
            yield ev

    def _reminders(self) -> list[Block]:
        todos = self.session.state.get("todos") or []
        open_items = [t for t in todos if t.get("status") != "completed"]
        last = self.session.state.get("todo_iter", 0)
        n = self.session.state["iter_count"] = self.session.state.get("iter_count", 0) + 1
        if open_items and n - last >= 10:
            self.session.state["todo_iter"] = n
            lines = "\n".join(f"- [{t.get('status')}] {t.get('content')}" for t in todos)
            return [
                text_block(
                    f"<system-reminder>\nYour todo list (keep it current with todo_write):\n{lines}\n</system-reminder>"
                )
            ]
        return []

    def _account(self, resp: ModelResponse, purpose: str | None = None) -> Usage:
        self.session.add_usage(resp.usage)
        self.store.log_usage(
            self.session.id,
            model=resp.model,
            purpose=purpose or (self.purpose if resp.stop_reason != "compaction" else "compaction"),
            usage=resp.usage,
            stop_reason=resp.stop_reason,
            request_id=resp.request_id,
            latency_s=resp.latency_s,
        )
        u = resp.usage
        return Usage(
            u.input_tokens,
            u.output_tokens,
            u.cache_read,
            u.cache_write,
            u.cost_usd,
            self.context.estimated_tokens(),
            self.context.budget(),
            self.session.totals().cost_usd,
        )

    async def add_bash_output(self, command: str, output: str) -> None:
        """Record a user-run shell command (``!cmd`` in the TUI) so the agent can see it."""
        # A resumed session may end in an unanswered tool round (the process was killed mid-round).
        self._answer_dangling(UNFINISHED_CALL)
        self._append(
            user_message(
                f"<user-shell-command>\n$ {command}\n{output[-8000:]}\n</user-shell-command>\n"
                "(The user ran this command themselves; no response is needed unless asked.)"
            )
        )
