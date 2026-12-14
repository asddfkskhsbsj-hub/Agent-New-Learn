"""Lifecycle hooks: user-configured shell commands (and in-process callables).

Semantics follow the widely used Claude Code hook contract so existing hook
scripts port over: the event payload arrives as JSON on stdin; exit code 2
blocks the action (stderr is the reason fed back to the model); exit code 0
may print JSON ``{"decision": "block"|"approve", "reason": ..., "additional_context": ...}`` (or Claude
Code's ``{"hookSpecificOutput": {"permissionDecision": "deny"|"allow"|"ask", ...}}``)
or, for prompt/session events, plain text that is added as context. Any other
exit code is a non-blocking error, unless the hook sets ``on_error = "block"``: then a crash, a
timeout, an unexpected exit code or an answer that can't be read (invalid JSON, JSON that isn't an
object, an unknown decision) blocks the action (a security gate fails closed).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bosun import textio
from bosun.config import HookConfig
from bosun.procutil import group_kwargs, kill_tree, scrub_env

log = logging.getLogger(__name__)

_TEXT_CONTEXT_EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse"}
_GATE_EVENTS = {"PreToolUse", "UserPromptSubmit"}  # events whose hooks can fail closed (on_error = "block")


@dataclass(slots=True)
class HookResult:
    blocked: bool = False
    reason: str = ""
    approve: bool = False
    context: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failed: bool = False  # the hook itself failed (crash, timeout, unexpected exit code)

    def merge(self, other: HookResult) -> None:
        self.approve = self.approve or other.approve
        self.failed = self.failed or other.failed
        self.context.extend(other.context)
        self.warnings.extend(other.warnings)
        if other.blocked:
            self.blocked, self.reason = True, other.reason


PyHook = Callable[[str, dict[str, Any]], "HookResult | Awaitable[HookResult | None] | None"]


@dataclass(slots=True)
class _Registered:
    event: str
    matcher: re.Pattern[str] | None
    command: str | None = None
    fn: PyHook | None = None
    timeout_s: float = 30.0
    on_error: str = "warn"
    raw_output: bool = False


class HookManager:
    def __init__(
        self,
        hooks: list[HookConfig],
        root: Path,
        session_id: str = "",
        *,
        scrub: Iterable[str] = (),
        scrub_patterns: Iterable[str] = (),
    ) -> None:
        self.root = root
        self.session_id = session_id
        self._scrub = set(scrub)  # provider API keys: hooks are given payloads, not bosun's credentials
        self._scrub_patterns = list(scrub_patterns)
        self._hooks: list[_Registered] = [
            _Registered(
                h.event,
                re.compile(h.matcher) if h.matcher else None,
                command=h.command,
                timeout_s=h.timeout_s,
                on_error=h.on_error,
                raw_output=h.raw_output,
            )
            for h in hooks
        ]

    def register(self, event: str, fn: PyHook, matcher: str = "") -> None:
        self._hooks.append(_Registered(event, re.compile(matcher) if matcher else None, fn=fn))

    def has(self, event: str) -> bool:
        return any(h.event == event for h in self._hooks)

    async def run(
        self,
        event: str,
        payload: dict[str, Any],
        tool_name: str | None = None,
        *,
        also_matches: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> HookResult:
        """``also_matches``: a second name the matcher is tried on (a tool's ``rule_name``: a hook that
        guards ``bash`` also sees the commands run_checks runs). ``raw``: values that replace ``payload``'s
        for a hook configured with ``raw_output`` (the output before redaction)."""
        result = HookResult()
        names = [n for n in (tool_name, also_matches) if n]
        for h in self._hooks:
            if h.event != event:
                continue
            if h.matcher is not None and not any(h.matcher.search(n) for n in names):
                continue
            body = {"hook_event_name": event, "session_id": self.session_id, "cwd": str(self.root), **payload}
            if raw and h.raw_output:
                body.update(raw)
            try:
                r = await (self._run_fn(h, event, body) if h.fn else self._run_command(h, event, body))
            except Exception as e:  # a broken hook must never take the agent down
                log.exception("hook failed")
                r = HookResult(warnings=[f"hook error ({event}): {e}"], failed=True)
            if r.failed and h.on_error == "block" and event in _GATE_EVENTS and not r.blocked:
                # A security gate that can't give its verdict fails closed.
                r.blocked, r.reason = True, f"a required {event} hook failed: {'; '.join(r.warnings)[:300]}"
            result.merge(r)
            if result.blocked:
                break
        return result

    async def _run_fn(self, h: _Registered, event: str, body: dict[str, Any]) -> HookResult:
        assert h.fn is not None
        out = h.fn(event, body)
        if inspect.isawaitable(out):
            out = await out
        return out or HookResult()

    async def _run_command(self, h: _Registered, event: str, body: dict[str, Any]) -> HookResult:
        assert h.command is not None
        env = {
            **os.environ,
            "BOSUN_PROJECT_DIR": str(self.root),
            "BOSUN_SESSION_ID": self.session_id,
            "BOSUN_HOOK_EVENT": event,
        }
        scrub_env(env, self._scrub, self._scrub_patterns)
        if os.name == "nt":  # Python hooks print UTF-8 to the pipe instead of the ANSI code page
            env.setdefault("PYTHONIOENCODING", "utf-8")
            # cmd.exe looks for the hook's program in the current directory (the project) before PATH
            env["NoDefaultCurrentDirectoryInExePath"] = "1"
        proc = await asyncio.create_subprocess_shell(
            h.command,
            cwd=self.root,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **group_kwargs(),
        )
        try:
            # ASCII JSON: a hook that reads stdin with its locale codec (Windows) still parses it.
            out, err = await asyncio.wait_for(
                proc.communicate(json.dumps(body).encode()), timeout=h.timeout_s
            )
        except TimeoutError:
            await _kill_group(proc)
            return HookResult(warnings=[f"hook timed out after {h.timeout_s:.0f}s: {h.command}"], failed=True)
        except BaseException:  # cancelled (user interrupt): don't leave the hook running
            await _kill_group(proc)
            raise
        stdout, stderr = textio.decode_output(out).strip(), textio.decode_output(err).strip()
        if proc.returncode == 2:
            return HookResult(blocked=True, reason=stderr or stdout or f"blocked by hook: {h.command}")
        if proc.returncode != 0:
            return HookResult(warnings=[f"hook exited {proc.returncode}: {stderr[:300]}"], failed=True)
        if not stdout:
            return HookResult()
        try:
            data = json.loads(stdout)
        except ValueError:
            data = None
            if stdout.startswith("{"):  # meant as a decision, but unreadable
                return HookResult(warnings=[f"hook printed invalid JSON: {stdout[:200]}"], failed=True)
        if isinstance(data, dict):
            return _decision(data)
        if data is not None:  # JSON, but not an object: a list, a number, a quoted string
            return HookResult(
                warnings=[f"hook printed JSON that isn't an object: {stdout[:200]}"], failed=True
            )
        return HookResult(context=[stdout] if event in _TEXT_CONTEXT_EVENTS else [])


_BLOCK = {"block", "deny"}
_APPROVE = {"approve", "allow"}


def _decision(data: dict[str, Any]) -> HookResult:
    """A hook's JSON answer. Both the legacy top-level ``decision`` (``block``/``approve``) and Claude
    Code's ``hookSpecificOutput.permissionDecision`` (``deny``/``allow``/``ask``) are understood. A value
    that is neither is a failed hook, not silence: a gate's "dney" must not let the call through."""
    r = HookResult()
    specific = data.get("hookSpecificOutput")
    specific = specific if isinstance(specific, dict) else {}
    raw = data.get("decision", specific.get("permissionDecision", ""))
    decision = str(raw or "").strip().lower()
    reason = data.get("reason") or specific.get("permissionDecisionReason")
    if decision in _BLOCK:
        r.blocked, r.reason = True, str(reason or "blocked by hook")
    elif decision in _APPROVE:
        r.approve = True
    elif decision not in ("", "ask"):
        r.failed = True
        r.warnings.append(f"hook returned an unknown decision {raw!r}")
    ctx = data.get("additional_context") or data.get("additionalContext") or specific.get("additionalContext")
    if ctx:
        r.context.append(str(ctx))
    return r


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the hook's whole process tree, not just the shell that started it."""
    await kill_tree(proc, grace=0)
