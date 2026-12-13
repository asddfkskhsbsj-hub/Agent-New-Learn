"""The browser frontend's state: one active session, its turn, approvals and every open tab.

Tabs receive JSON events over Server-Sent Events: the agent's own events (``event_to_json``) plus a
few of the web frontend's (``Hello``, ``State``, ``User``, ``Approval``, ``ApprovalDone``,
``Interrupted``). A tab that connects, or reconnects, gets a ``Hello`` holding the transcript replayed
as those same events, so the browser has a single rendering path for live and stored turns.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import asdict
from typing import Any
from urllib.parse import urlsplit

from rein import residency
from rein.config import ConfigError
from rein.core import events as E
from rein.core.messages import blocks
from rein.core.permissions import ApprovalRequest, ApprovalResponse, describe_rule
from rein.core.session import Session, SessionConflict, SessionNotFound
from rein.llm.anthropic_provider import server_tool_definitions
from rein.mentions import expand_mentions
from rein.models import CATALOG, get_model
from rein.providers import route
from rein.runtime import Runtime
from rein.templates import prompt_templates

log = logging.getLogger(__name__)

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODES = ("default", "accept-edits", "plan", "bypass")
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_QUEUE = 20_000  # events buffered for one tab; a tab that falls this far behind is dropped
PAGE_TURNS = 20  # turns sent when a tab connects; earlier ones are fetched a page at a time
# Wrappers rein itself puts around text in user turns; anything else is what the user typed.
_WRAPPED = re.compile(
    r"^<(system-reminder|file|directory|stdin|user-shell-command|recalled-memories|hook-context|"
    r"hook-feedback|stop-hook-feedback|conversation-summary|workspace)[\s>]"
)
_HELP = (
    "Commands here: /new, /compact [focus], /model [id], /effort [level], /mode [mode], and your prompt "
    "templates (type / to see them). Settings, memory, usage, permissions and the audit trail are in the "
    "menus; !shell and #memory are in the terminal UI."
)


class Busy(Exception):
    """A turn is running; the request has to wait for it (or interrupt it)."""


class Tab:
    """One connected browser tab: a queue its SSE response drains."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    def send(self, ev: dict[str, Any]) -> bool:
        if self.queue.qsize() >= MAX_QUEUE:
            self.queue.put_nowait(None)  # the reader closes the stream; the browser reconnects fresh
            return False
        self.queue.put_nowait(ev)
        return True


class WebController:
    def __init__(self, rt: Runtime, session: Session | None = None) -> None:
        self.rt = rt
        self.tabs: set[Tab] = set()
        self.task: asyncio.Task[None] | None = None
        self.turn_log: list[dict[str, Any]] = []  # events of the running turn, for tabs that join late
        self.turn_from = 0  # messages before the running turn (stored by then, replayed by the log)
        self.approvals: dict[str, asyncio.Future[ApprovalResponse]] = {}
        self.interrupted = False
        self.notes: list[dict[str, Any]] = []
        self.bench: Any = None  # the Workbench serving several projects, if any
        self.use_session(session or rt.new_session())
        self.notes = [{"type": "Notice", "level": "warning", "text": w} for w in self.warnings()]

    # ------------------------------------------------------------------ tabs

    def connect(self) -> Tab:
        tab = Tab()
        self.tabs.add(tab)
        tab.send(self.hello())
        return tab

    def disconnect(self, tab: Tab) -> None:
        self.tabs.discard(tab)

    def broadcast(self, ev: dict[str, Any]) -> None:
        if self.busy and ev["type"] != "State":
            log = self.turn_log
            if ev["type"] == "TextDelta" and log and log[-1]["type"] == "TextDelta":
                # One event per run of text, not per token. A new dict: the old one may still be queued.
                log[-1] = {"type": "TextDelta", "text": log[-1]["text"] + ev["text"]}
            else:
                log.append(ev)
        for tab in list(self.tabs):
            if not tab.send(ev):
                self.tabs.discard(tab)

    def hello(self) -> dict[str, Any]:
        """Everything a tab needs: state, the last PAGE_TURNS stored turns, the running turn so far.

        ``before`` is the message index the replay starts at (0: nothing earlier); ``history`` pages
        back from it."""
        upto = self.turn_from if self.busy else len(self.session.messages)
        start = page_start(self.session, upto)
        return {
            "type": "Hello",
            "state": self.state(),
            "models": sorted(CATALOG),
            "templates": [
                {"name": n, "description": t.description, "origin": t.origin}
                for n, t in sorted(prompt_templates(self.rt.root, self.rt.pack).items())
            ],
            "before": start,
            "events": [*self.notes, *transcript_events(self.session, self.rt, start, upto), *self.turn_log],
        }

    def history(self, session_id: str, before: Any) -> dict[str, Any]:
        """The page of stored turns that ends at message index ``before`` (a turn start this session
        sent). Turns are appended, never edited, so each page ends exactly where the previous began."""
        if session_id != self.session.id:
            raise SessionNotFound("that chat is no longer open here; reload the page")
        if isinstance(before, bool) or not isinstance(before, int) or before not in turn_starts(self.session):
            raise ValueError("before must be a turn start this chat sent")
        start = page_start(self.session, before)
        return {"events": transcript_events(self.session, self.rt, start, before), "before": start}

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    def state(self) -> dict[str, Any]:
        ctx = self.agent.context
        spec = get_model(self.session.model)
        sessions = self.rt.store.list(str(self.rt.root), limit=40)
        return {
            "type": "State",
            "session": self.session.id,
            "title": self.session.title or "New chat",
            "model": self.session.model,
            "provider": route(self.session.model, self.rt.settings).provider.label,
            "effort": self.agent.current_effort,
            "efforts": list(EFFORTS),
            "mode": self.agent.mode,
            "modes": list(MODES[:-1]) + (["bypass"] if self.agent.mode == "bypass" else []),
            "context": round(ctx.estimated_tokens() / max(1, ctx.budget()), 3),
            "cost": round(self.session.totals().cost_usd, 4),
            "priced": spec.priced,
            "busy": self.busy,
            "project": str(self.rt.root),
            "sessions": [
                {"id": r["id"], "title": r["title"], "updated": r["updated_at"], "messages": r["messages"]}
                for r in sessions
            ],
            "pack": (
                {
                    "name": self.rt.pack.name,
                    "title": self.rt.pack.spec.title,
                    "starters": self.rt.pack.spec.starters,
                    "tools": list(self.rt.pack.spec.tools),
                }
                if self.rt.pack
                else None
            ),
            "workspaces": [self.rt.pack.spec.workspace]
            if self.rt.pack and self.rt.pack.spec.workspace
            else [],
            "redaction": self.rt.redactor.names,
            "destination": self._destination(),
            "incident": _incident_brief(self.session.state.get("incident")),
            "projects": self.bench.projects_state() if self.bench is not None else [],
        }

    def _destination(self) -> dict[str, Any]:
        """Where this chat's model runs: the UI states it next to what redaction removed."""
        endpoint = residency.model_endpoint(self.session.model, self.rt.settings)
        where = residency.where(self.rt.pack, endpoint)
        return {
            "host": urlsplit(endpoint).hostname or endpoint or "an unknown host",
            "where": where,  # machine | listed (a server you named for this pack) | remote
            "local": where == "machine",
            "local_only": residency.local_only(self.rt.pack),
        }

    def push_state(self) -> None:
        self.broadcast(self.state())

    def warnings(self) -> list[str]:
        out = []
        with contextlib.suppress(Exception):  # a broken key store must not keep the page from loading
            out += self.rt.key_warnings(self.session.model)
        out += self.rt.residency_notes
        if self.rt.ignored_config:
            out.append("Ignoring this project's own rein config until you trust it (`rein trust`).")
        return out

    # ------------------------------------------------------------------ sessions

    def use_session(self, session: Session) -> None:
        self.session = session
        self.agent = self.rt.agent_for(session, approver=self.approve, replacing=self.__dict__.get("agent"))
        self.turn_log, self.turn_from = [], 0
        for tab in list(self.tabs):
            tab.send(self.hello())

    def _idle(self) -> None:
        if self.busy:
            raise Busy("A turn is running: stop it first.")

    def new_session(self) -> None:
        self._idle()
        self._save()
        self.rt._spawn(self.rt.extract_memories(self.session))
        self.use_session(self.rt.new_session(self.session.model))

    def open_session(self, ref: str) -> None:
        self._idle()
        if ref == self.session.id:
            return
        if not _SESSION_ID.match(ref):
            raise SessionNotFound(f"no session {ref!r}")
        session = self.rt.store.load(ref)  # exact ids only: no "latest", no prefix guessing
        if session.project != str(self.rt.root) or session.parent_id is not None:
            raise SessionNotFound(f"no session {ref!r} in this project")
        self._save()
        self.use_session(session)

    def _save(self) -> None:
        try:
            self.rt.store.save_state(self.session)
        except SessionConflict as e:  # continued in another process meanwhile: its state wins
            log.warning("%s", e)

    # ------------------------------------------------------------------ settings

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        self.agent.set_mode(mode)  # ModeChanged reaches the tabs through the agent's events
        self.push_state()

    def set_effort(self, level: str) -> None:
        if level not in EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
        self.agent.set_effort(level)
        self.push_state()

    def set_model(self, model: str) -> None:
        self._idle()
        model = model.strip()
        if not model or len(model) > 200 or any(c.isspace() for c in model):
            raise ValueError("model must be a single model id")
        if (refusal := self.rt.model_refusal(model)) is not None:
            raise ConfigError(refusal)
        self.agent.set_model(model, server_tools=server_tool_definitions(self.rt.settings, get_model(model)))
        for w in [
            *self.rt.key_warnings(model)[:1],
            *(
                []
                if get_model(model).known
                else [f"{model} isn't in the model catalog: conservative defaults, no cost tracking."]
            ),
        ]:
            self.broadcast({"type": "Notice", "level": "warning", "text": w})
        self.rt.prewarm(model)
        self.push_state()

    # ------------------------------------------------------------------ turns

    async def prompt(self, text: str, context: tuple[str, str] | None = None) -> None:
        """Start a turn with ``text``. ``context``: what a workspace has selected, as (the text the model
        gets before the prompt, a label shown with it); a slash command ignores it."""
        self._idle()
        text = text.strip("\n")
        if not text.strip():
            raise ValueError("empty message")
        stripped = text.strip()
        if stripped.startswith("/") and not stripped.startswith("//"):
            await self.command(stripped)
            return
        content, notes = expand_mentions(
            text,
            root=self.rt.root,
            cwd=self.agent.shared.get("cwd", self.rt.root),
            settings=self.rt.settings,
            files=self.agent.files,
            redactor=self.rt.attachment_redactor,
        )
        shown = [asdict(n) for n in notes]
        if context is not None:
            content.insert(
                len(content) - 1, {"type": "text", "text": context[0]}
            )  # (the last block is the prompt)
            shown.append({"level": "ok", "text": f"With the workspace: {context[1]}"})
        self._start(self.agent.run(content), {"type": "User", "text": text, "notes": shown}, True)

    async def command(self, line: str) -> None:
        name, _, arg = line[1:].partition(" ")
        arg = arg.strip()
        if name in ("new", "clear"):
            self.new_session()
        elif name == "compact":
            self._start(self.agent.compact(arg or None), {"type": "User", "text": line, "notes": []}, False)
        elif name == "model" and arg:
            self.set_model(arg)
        elif name == "effort" and arg:
            self.set_effort(arg)
        elif name == "mode" and arg:
            self.set_mode(arg)
        elif (t := prompt_templates(self.rt.root, self.rt.pack).get(name)) is not None:
            content, notes = expand_mentions(
                t.fill(arg),
                root=self.rt.root,
                cwd=self.agent.shared.get("cwd", self.rt.root),
                settings=self.rt.settings,
                files=self.agent.files,
                checked=t.checked,  # a repository's template attaches only what read_file may read
                redactor=self.rt.attachment_redactor,
            )
            self._start(
                self.agent.run(content),
                {"type": "User", "text": line, "notes": [asdict(n) for n in notes]},
                True,
            )
        else:
            self.broadcast({"type": "Notice", "level": "info", "text": _HELP})

    def _start(self, events: AsyncIterator[E.Event], echo: dict[str, Any], user_turn: bool) -> None:
        self.turn_from, self.turn_log, self.interrupted = len(self.session.messages), [], False
        self.task = asyncio.create_task(self._consume(events, user_turn))
        self.broadcast(echo)
        self.push_state()

    async def _consume(self, events: AsyncIterator[E.Event], user_turn: bool) -> None:
        try:
            async with contextlib.aclosing(events) as evs:  # type: ignore[type-var]
                first = True
                async for ev in evs:
                    self.broadcast(E.event_to_json(ev))
                    if first:  # the prompt is stored (and titles the chat) by now: list it
                        first = False
                        self.push_state()
        except asyncio.CancelledError:
            if not self.interrupted:
                raise
            self.broadcast({"type": "Interrupted"})
        except Exception as e:  # keep serving no matter what a turn does
            log.exception("turn failed")
            self.broadcast({"type": "Notice", "level": "error", "text": f"{type(e).__name__}: {e}"})
        finally:
            for fut in self.approvals.values():
                fut.cancel()
            if user_turn:
                self.rt.after_turn(self.agent)
            self.task = None
            self.turn_log = []
            self.push_state()

    def interrupt(self) -> bool:
        if not self.busy:
            return False
        assert self.task is not None
        self.interrupted = True
        self.task.cancel()
        return True

    # ------------------------------------------------------------------ approvals

    async def approve(self, req: ApprovalRequest) -> ApprovalResponse:
        aid = secrets.token_hex(8)
        fut: asyncio.Future[ApprovalResponse] = asyncio.get_running_loop().create_future()
        self.approvals[aid] = fut
        self.broadcast(
            {
                "type": "Approval",
                "id": aid,
                "kind": req.kind,
                "tool": req.tool_name,
                "title": req.title,
                "label": req.label,
                "detail": req.detail[:20_000],
                "diff": (req.display or {}).get("diff")
                if (req.display or {}).get("kind") == "diff"
                else None,
                "warning": req.warning,
                "always": (
                    f"Always allow {describe_rule(req.suggest, self.rt.permissions.persist)}"
                    if req.suggest
                    else None
                ),
            }
        )
        try:
            return await fut
        finally:
            self.approvals.pop(aid, None)
            self.broadcast({"type": "ApprovalDone", "id": aid})

    def answer(self, aid: str, choice: str, feedback: str | None = None) -> None:
        fut = self.approvals.get(aid)
        if fut is None or fut.done():
            raise KeyError("This request was already answered.")
        feedback = (feedback or "").strip()[:4000] or None
        responses = {
            "allow": ApprovalResponse("allow_once"),
            "always": ApprovalResponse("allow_always"),
            "deny": ApprovalResponse("deny", feedback=feedback),
            # plan approval: switch modes and start
            "plan-auto": ApprovalResponse("allow_once", mode="accept-edits"),
            "plan-manual": ApprovalResponse("allow_once", mode="default"),
        }
        if choice not in responses:
            raise ValueError(f"unknown choice {choice!r}")
        fut.set_result(responses[choice])

    async def aclose(self) -> None:
        if self.interrupt() and self.task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        for tab in list(self.tabs):
            tab.queue.put_nowait(None)
        self._save()


def _incident_brief(inc: dict[str, Any] | None) -> dict[str, Any] | None:
    if not inc:
        return None
    return {
        "id": inc.get("id"),
        "title": inc.get("title"),
        "severity": inc.get("severity"),
        "status": inc.get("status"),
    }


# ---------------------------------------------------------------------------- replay


def _typed(m: dict[str, Any]) -> list[str]:
    """What the user typed in a stored user message (rein's own wrapped additions left out)."""
    return [b["text"] for b in blocks(m) if b.get("type") == "text" and not _WRAPPED.match(b["text"])]


def turn_starts(session: Session, upto: int | None = None) -> list[int]:
    """Indexes of the messages that start a turn: a user message with typed text."""
    end = len(session.messages) if upto is None else upto
    return [
        i
        for i, (m, kind) in enumerate(zip(session.messages[:end], session.kinds, strict=False))
        if m.get("role") == "user" and kind == "message" and _typed(m)
    ]


def page_start(session: Session, end: int, turns: int = PAGE_TURNS) -> int:
    """Where the page of the ``turns`` turns before message index ``end`` starts (0: the beginning)."""
    starts = turn_starts(session, end)
    return starts[-turns] if len(starts) > turns else 0


def transcript_events(
    session: Session, rt: Runtime, start: int = 0, upto: int | None = None
) -> list[dict[str, Any]]:
    """Messages ``start:upto`` as the events a live turn would have sent (text, tools, thinking).

    ``start`` should be a turn start, so that no tool call is cut off from its result."""
    out: list[dict[str, Any]] = []
    results: dict[str, dict[str, Any]] = {}
    store = getattr(rt, "views", None)
    views = store.for_session(session.id) if store is not None else {}
    end = len(session.messages) if upto is None else upto
    msgs, kinds = session.messages[start:end], session.kinds[start:end]
    for m in msgs:  # tool results first, so each call can be shown with its outcome
        for b in blocks(m):
            if b.get("type") == "tool_result":
                results[str(b.get("tool_use_id"))] = b
    for m, kind in zip(msgs, kinds, strict=False):
        role = m.get("role")
        if kind in ("compaction", "summary"):
            out.append({"type": "Compacted"})
            continue
        if role == "system" or kind == "meta":
            continue
        if role == "user":
            typed = _typed(m) if kind == "message" else []
            attached = sum(
                1
                for b in blocks(m)
                if b.get("type") in ("image",)
                or (b.get("type") == "text" and b["text"].startswith(("<file ", "<directory ")))
            )
            with_workspace = any(
                b.get("type") == "text" and b["text"].startswith("<workspace ") for b in blocks(m)
            )
            if typed:
                if out:
                    out.append({"type": "TurnEnded", "replay": True})
                notes = (
                    [{"level": "ok", "text": f"{attached} attachment{'s' * (attached != 1)}"}]
                    if attached
                    else []
                )
                if with_workspace:
                    notes.append({"level": "ok", "text": "With the workspace selection"})
                out.append({"type": "User", "text": "\n".join(typed), "notes": notes})
            continue
        for b in blocks(m):
            t = b.get("type")
            if t == "text" and b.get("text"):
                # Consecutive text blocks (split around citations) streamed as one run: replay them so.
                out.append({"type": "TextDelta", "text": b["text"]})
                for c in b.get("citations") or []:
                    src = c.get("source") or c.get("url") or c.get("document_title") or "document"
                    out.append(
                        {
                            "type": "Citation",
                            "source": str(src),
                            "title": c.get("title") or c.get("document_title"),
                        }
                    )
            elif t in ("thinking", "reasoning") and (b.get("thinking") or b.get("text")):
                out.append(
                    {
                        "type": "ThinkingEnded",
                        "text": b.get("thinking") or b.get("text"),
                        "seconds": 0,
                        "kind": "thinking" if t == "thinking" else "reasoning",
                    }
                )
            elif t == "tool_use":
                tid = str(b.get("id"))
                out.append(
                    {
                        "type": "ToolCallReady",
                        "id": tid,
                        "name": b.get("name"),
                        "label": _label(rt, b),
                        "input": b.get("input") or {},
                    }
                )
                r = results.get(tid)
                if r is not None:
                    text = _result_text(r.get("content"))
                    first = next((ln for ln in text.splitlines() if ln.strip()), "")
                    shown = _replayed_display(rt, b.get("name"), text, views.get(tid))
                    out.append(
                        {
                            "type": "ToolCallFinished",
                            "id": tid,
                            "name": b.get("name"),
                            "is_error": bool(r.get("is_error")),
                            "summary": first[:160] or "done",
                            "preview": "" if shown else text[:4000],
                            "display": shown,
                            "seconds": 0,
                            # What the model got carries a marker for each value removed: exact counts.
                            "redacted": dict(Counter(_MARKER.findall(text)).most_common()),
                            "replay": True,
                        }
                    )
            elif t == "server_tool_use":
                out.append(
                    {
                        "type": "ServerToolUse",
                        "name": b.get("name"),
                        "detail": str(
                            (b.get("input") or {}).get("query") or (b.get("input") or {}).get("url") or ""
                        ),
                    }
                )
        if out and out[-1]["type"] in ("TextDelta", "Citation"):
            out.append({"type": "TextEnd"})  # the next message starts a new block of text
    if out:
        out.append({"type": "TurnEnded", "replay": True})
    return out


def _label(rt: Runtime, b: dict[str, Any]) -> str:
    tool = rt.registry.get(str(b.get("name")))
    if tool is not None:
        with contextlib.suppress(Exception):
            return tool.label(tool.validate(b.get("input")))
    return f"{b.get('name')}(…)"


_MARKER = re.compile(r"\[redacted:([a-z][a-z0-9_-]{0,31})\]")
_REPORT = re.compile(r"^Report: (\.rein/reconciliations/[^\s/]+\.json)$", re.MULTILINE)


def _replayed_display(
    rt: Runtime, tool: Any, text: str, kept: dict[str, Any] | None
) -> dict[str, Any] | None:
    """A reloaded chat's structured view of a call: the view kept when it ran (core.views); for a
    reconciliation, its saved report as it is now (with the matches made by hand since), if still there."""
    if tool != "reconcile" or (m := _REPORT.search(text)) is None:
        return kept
    from rein.tools.reconcile import saved_display

    return saved_display(rt.root, m.group(1)) or kept


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for c in content or []:
        if isinstance(c, dict):
            if c.get("type") == "text":
                parts.append(str(c.get("text", "")))
            elif c.get("type") == "image":
                parts.append("[image]")
            elif c.get("type") == "search_result":
                parts.append(f"[{c.get('title') or c.get('source')}]")
    return "\n".join(parts)
