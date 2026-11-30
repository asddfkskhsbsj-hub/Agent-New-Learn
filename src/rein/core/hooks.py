"""Lifecycle hooks: user-configured shell commands (and in-process callables).

Semantics follow the widely used Claude Code hook contract so existing hook
scripts port over: the event payload arrives as JSON on stdin; exit code 2
blocks the action (stderr is the reason fed back to the model); exit code 0
may print JSON ``{"decision": "block"|"approve", "reason": ..., "additional_context": ...}``
or, for prompt/session events, plain text that is added as context. Any other
exit code is a non-blocking error, unless the hook sets ``on_error = "block"``: then a crash, a
timeout or an unexpected exit code blocks the action (a security gate fails closed).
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

from rein import textio
from rein.config import HookConfig
from rein.procutil import group_kwargs, kill_tree, scrub_env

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
        self._scrub = set(scrub)  # provider API keys: hooks are given payloads, not rein's credentials
        self._scrub_patterns = list(scrub_patterns)
        self._hooks: list[_Registered] = [
            _Registered(
                h.event,
                re.compile(h.matcher) if h.matcher else None,
                command=h.command,
                timeout_s=h.timeout_s,
                on_error=h.on_error,
            )
            for h in hooks
        ]

    def register(self, event: str, fn: PyHook, matcher: str = "") -> None:
        self._hooks.append(_Registered(event, re.compile(matcher) if matcher else None, fn=fn))

    def has(self, event: str) -> bool:
        return any(h.event == event for h in self._hooks)

    async def run(self, event: str, payload: dict[str, Any], tool_name: str | None = None) -> HookResult:
        result = HookResult()
        for h in self._hooks:
            if h.event != event:
                continue
            if h.matcher is not None and not (tool_name and h.matcher.search(tool_name)):
                continue
            body = {"hook_event_name": event, "session_id": self.session_id, "cwd": str(self.root), **payload}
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
            "REIN_PROJECT_DIR": str(self.root),
            "REIN_SESSION_ID": self.session_id,
            "REIN_HOOK_EVENT": event,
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
            r = HookResult()
            decision = str(data.get("decision", "")).lower()
            if decision == "block":
                r.blocked, r.reason = True, str(data.get("reason") or "blocked by hook")
            elif decision == "approve":
                r.approve = True
            if ctx := data.get("additional_context") or data.get("additionalContext"):
                r.context.append(str(ctx))
            return r
        return HookResult(context=[stdout] if event in _TEXT_CONTEXT_EVENTS else [])


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the hook's whole process tree, not just the shell that started it."""
    await kill_tree(proc, grace=0)
