"""Interactive terminal UI (an inline REPL, like Claude Code: scrollback stays yours)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

from rich.console import Console, Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

import bosun
from bosun.core import events as E
from bosun.core.messages import Block, blocks
from bosun.core.permissions import ApprovalRequest, ApprovalResponse, describe_rule
from bosun.core.session import Session, SessionConflict
from bosun.mentions import expand_mentions
from bosun.models import get_model
from bosun.paths import display_path
from bosun.providers import route
from bosun.runtime import Runtime
from bosun.tools.shell import Bash, BashInput
from bosun.ui.commands import Command, all_commands
from bosun.ui.keys import KeyWatcher
from bosun.ui.prompt import PromptUI
from bosun.ui.render import TurnRenderer, fmt_tokens, render_diff
from bosun.ui.select import ask_text, select
from bosun.ui.theme import BAR, ELBOW, MODE_CYCLE, THEME, code_theme

log = logging.getLogger(__name__)


class BosunApp:
    def __init__(
        self, rt: Runtime, session: Session | None = None, *, console: Console | None = None
    ) -> None:
        self.rt = rt
        self.console = console or Console(theme=THEME, highlight=False, soft_wrap=False)
        self.verbose = rt.settings.ui.verbose
        self.commands: dict[str, Command] = all_commands(rt.root, rt.pack)
        self.renderer: TurnRenderer | None = None
        self.watcher: KeyWatcher | None = None
        self.prefill = ""
        self.use_session(session or rt.new_session())
        self.prompt = PromptUI(self)

    # ------------------------------------------------------------------ session

    def use_session(self, session: Session) -> None:
        self.session = session
        self.agent = self.rt.agent_for(session, approver=self.approve, replacing=self.__dict__.get("agent"))

    def new_session(self) -> None:
        self.use_session(self.rt.new_session(self.session.model if hasattr(self, "session") else None))

    def cycle_mode(self) -> None:
        cur = self.agent.mode
        nxt = MODE_CYCLE[(MODE_CYCLE.index(cur) + 1) % len(MODE_CYCLE)] if cur in MODE_CYCLE else "default"
        self.agent.set_mode(nxt)

    def status_line(self) -> str:
        ctx = self.agent.context
        pct = ctx.estimated_tokens() / max(1, ctx.budget())
        cost = self.session.totals().cost_usd
        model = self.session.model.removeprefix("claude-")
        cap = self.rt.settings.spend.session_usd
        money = f"${cost:.2f}" + (f"/${cap:.2f}" if cap is not None else "")
        return f"{model} · {self.agent.current_effort} · ctx {pct:.0%} · {money}"

    # ------------------------------------------------------------------ main loop

    async def run(self, initial_prompt: str | None = None) -> int:
        self.banner()
        self.rt.prewarm(self.session.model)
        if initial_prompt:
            await self.dispatch(initial_prompt)
        while True:
            try:
                text = await self.prompt.read(default=self.prefill)
            except KeyboardInterrupt:
                continue
            self.prefill = ""
            if text is None:
                break
            text = text.strip("\n")
            if not text.strip():
                continue
            try:
                if await self.dispatch(text):
                    break
            except Exception as e:  # keep the REPL alive no matter what
                log.exception("command failed")
                self.console.print(Text(f"✖ {type(e).__name__}: {e}", style="err"))
        await self.shutdown()
        return 0

    async def dispatch(self, text: str) -> bool:
        stripped = text.strip()
        if stripped.startswith("/") and not stripped.startswith("//"):
            name, _, arg = stripped[1:].partition(" ")
            cmd = self.commands.get(name)
            if cmd is None:
                self.console.print(Text(f"Unknown command /{name}. Type /help.", style="warn"))
                return False
            self.echo_user(stripped)
            return bool(await cmd.handler(self, arg.strip()))
        if stripped.startswith("!"):
            await self.shell(stripped[1:].strip())
            return False
        if stripped.startswith("#") and not stripped.startswith("##"):
            await self.remember(stripped[1:].strip())
            return False
        await self.submit(text)
        return False

    # ------------------------------------------------------------------ turns

    def echo_user(self, text: str) -> None:
        body = Text.assemble(("> ", "muted"), text)  # (Text + Text would make all of it muted)
        self.console.print(Padding(body, (0, 1), style="user", expand=True))

    async def submit(self, text: str, *, display: bool = True, check_mentions: bool = False) -> None:
        """Send a user message. ``check_mentions``: the text isn't the user's own (a project's prompt
        template), so its @mentions attach only what read_file could read without asking."""
        if display:
            self.echo_user(text)
        content = self.expand_mentions(text, checked=check_mentions)
        await self.run_turn(self.agent.run(content))
        self.rt.after_turn(self.agent)

    def expand_mentions(self, text: str, *, checked: bool = False) -> list[Block]:
        content, notes = expand_mentions(
            text,
            root=self.rt.root,
            cwd=self.agent.shared.get("cwd", self.rt.root),
            settings=self.rt.settings,
            files=self.agent.files,
            checked=checked,
            redactor=self.rt.attachment_redactor,
        )
        for n in notes:
            self.console.print(Text(f"  {ELBOW}  {n.text}", style="dim" if n.level == "ok" else "warn"))
        return content

    async def run_turn(self, events: AsyncIterator[E.Event]) -> None:
        r = TurnRenderer(self.console, self.rt.settings, verbose=self.verbose)
        interrupted = False

        async def consume() -> None:
            async with contextlib.aclosing(events) as evs:  # type: ignore[type-var]
                async for ev in evs:
                    r.handle(ev)

        task = asyncio.create_task(consume())

        def interrupt() -> None:
            nonlocal interrupted
            if not interrupted:
                interrupted = True
                task.cancel()

        watcher = KeyWatcher(on_interrupt=interrupt, on_typed=lambda s: setattr(r, "queued", s))
        self.renderer, self.watcher = r, watcher
        r.start()
        watcher.start()
        try:
            await task
        except asyncio.CancelledError:
            if not interrupted:
                raise
            r.stop()
            r.interrupted_notice()
        except Exception as e:
            log.exception("turn failed")
            r.stop()
            r.print(Text(f"✖ {type(e).__name__}: {e}", style="err"))
        finally:
            watcher.stop()
            r.stop()
            self.renderer = self.watcher = None
            if watcher.buffer.strip():
                self.prefill = watcher.buffer

    # ------------------------------------------------------------------ approvals

    async def approve(self, req: ApprovalRequest) -> ApprovalResponse:
        r, w = self.renderer, self.watcher
        if w is not None:
            w.pause()
        if r is not None:
            r.flush_text()
            r.pause()
        try:
            return await (self._approve_plan(req) if req.kind == "plan" else self._approve_tool(req))
        finally:
            if r is not None:
                r.resume()
            if w is not None:
                w.resume()

    async def _approve_tool(self, req: ApprovalRequest) -> ApprovalResponse:
        parts: list = []
        if req.tool_name in ("bash", "run_checks"):
            parts.append(
                Syntax(
                    req.detail,
                    "bash",
                    theme=code_theme(self.rt.settings.ui.code_theme),
                    word_wrap=True,
                    background_color="default",
                )
            )
        elif req.display and req.display.get("kind") == "diff":
            parts.append(render_diff(req.display["diff"], 40))
            if self.renderer is not None:
                self.renderer.approved_diffs.add(req.display["diff"])
        elif req.detail:
            parts.append(Text(req.detail[:3000]))
        if req.warning:
            parts.append(Text(f"⚠ {req.warning}", style="warn"))
        self.console.print(
            Panel(
                Group(*parts) if parts else Text(req.label),
                title=_approval_title(req),
                title_align="left",
                border_style="warn" if req.warning else "accent",
                padding=(0, 1),
            )
        )
        options = ["Yes"]
        if req.suggest:
            rule = describe_rule(req.suggest, self.rt.permissions.persist)
            options.append(f"Yes, and don't ask again for {rule}")
        options.append("No, and tell Bosun what to do differently")
        choice = await select(options, hint="enter to confirm · esc to decline")
        if choice is None:
            self.console.print(Text(f"  {ELBOW}  Declined", style="warn"))
            return ApprovalResponse("deny")
        if choice == len(options) - 1:
            feedback = await ask_text("  What should Bosun do instead? ")
            self.console.print(
                Text(f"  {ELBOW}  Declined" + (f": {feedback}" if feedback else ""), style="warn")
            )
            return ApprovalResponse("deny", feedback=feedback or None)
        always = choice == 1 and req.suggest is not None
        return ApprovalResponse("allow_always" if always else "allow_once")

    async def _approve_plan(self, req: ApprovalRequest) -> ApprovalResponse:
        self.console.print(
            Panel(
                Markdown(req.detail, code_theme=cast(str, code_theme(self.rt.settings.ui.code_theme))),
                title=Text("Plan", style="bold"),
                title_align="left",
                border_style="mode.plan",
            )
        )
        choice = await select(
            ["Yes, and auto-accept edits", "Yes, and approve each edit", "No, keep planning"],
            hint="enter to confirm · esc to keep planning",
        )
        if choice == 0:
            return ApprovalResponse("allow_once", mode="accept-edits")
        if choice == 1:
            return ApprovalResponse("allow_once", mode="default")
        feedback = await ask_text("  What should change in the plan? ")
        return ApprovalResponse("deny", feedback=feedback or None)

    # ------------------------------------------------------------------ prefixes

    async def shell(self, command: str) -> None:
        if not command:
            return
        self.echo_user("!" + command)
        bash = Bash(for_user=True)  # (your own command: never sandboxed)
        ctx = self.agent._make_ctx("user-shell")
        with self.console.status(f"Running {command[:60]}…"):
            res = await bash.run(
                BashInput(command=command, description=None, timeout=None, outside_sandbox=False), ctx
            )
        out = res.content if isinstance(res.content, str) else ""
        self.console.print(Text(out.rstrip()[-6000:] or "(no output)", style="dim"))
        await self.agent.add_bash_output(command, out)

    async def remember(self, note: str) -> None:
        mem = self.rt.services.memory
        if not note:
            return
        if mem is None:
            self.console.print(Text("Long-term memory is disabled.", style="muted"))
            return
        self.echo_user("#" + note)
        choice = await select(
            ["Project memory (this project only)", "User memory (all projects)"],
            hint="enter to save · esc to cancel",
        )
        if choice is None:
            return
        try:
            mid, created = await mem.add(
                note,
                kind="preference" if choice == 1 else "fact",
                scope="user" if choice == 1 else "project",
                importance=4,
            )
        except ValueError as e:
            self.console.print(Text(f"Not saved: {e}", style="err"))
            return
        self.console.print(
            Text(
                f"  {ELBOW}  {'Saved' if created else 'Merged into'} memory #{mid} (recalled when relevant)",
                style="dim",
            )
        )

    # ------------------------------------------------------------------ chrome

    def banner(self) -> None:
        rt = self.rt
        spec = get_model(self.session.model)
        lines = [
            Text.assemble(
                ("bosun", "brand"),
                (f" {bosun.__version__}", "dim"),
                ("  ·  ", "dim"),
                (rt.root.name or str(rt.root), "bold"),
                (f"  {str(rt.root.parent).replace(str(Path.home()), '~', 1)}", "dim"),
            ),
            Text.assemble(
                (self.session.model, ""),
                (f" ({route(self.session.model, rt.settings).provider.label})", "muted"),
                (
                    f" · {self.agent.current_effort} effort · {fmt_tokens(self.agent.context.budget())} context",
                    "muted",
                ),
            ),
        ]
        state: list[tuple[str, str]] = []
        if rt.pack is not None:
            state.append((f"{rt.pack.spec.title} pack", "accent"))
        box = rt.sandbox_status()
        if box.mode != "off":
            state.append((f"sandbox: {box.describe()}", "ok" if box.active else "warn"))
        if rt.spend.active:
            caps = [
                f"${v:.2f} {k}"
                for k, v in (
                    ("a session", rt.settings.spend.session_usd),
                    ("a day", rt.settings.spend.daily_usd),
                    ("a month", rt.settings.spend.monthly_usd),
                )
                if v is not None
            ]
            state.append(("spend ceiling " + ", ".join(caps), "muted"))
        extras = []
        if rt.services.knowledge is not None:
            st = rt.services.knowledge.stats()
            extras.append(f"knowledge {st['documents']} docs")
        if rt.services.sql is not None:
            extras.append("sql " + ", ".join(rt.services.sql.names()))
        if rt.services.mcp is not None:
            ok = [s for s in rt.services.mcp.status() if s["state"] == "connected"]
            extras.append(f"mcp {len(ok)}/{len(rt.services.mcp.status())}")
        if rt.services.memory is not None and (n := len(rt.services.memory.list(limit=1000))):
            extras.append(f"memory {n}")
        if state:  # the pack and the policies, then what the project brings: a line each, never wrapped
            row = Text()
            for i, (text, style) in enumerate(state):
                row.append(("  ·  " if i else ""), style="dim")
                row.append(text, style=style)
            lines.append(row)
        if extras:
            lines.append(Text(" · ".join(extras), style="muted"))
        if rt.pack is not None and rt.pack.spec.prompts:  # the pack's playbooks, as it names them
            books = Text("playbooks ", style="muted")
            for i, p in enumerate(rt.pack.spec.prompts[:6]):
                books.append(("  " if i else "") + f"/{p.name}", style="accent")
            lines.append(books)
        self.console.print()
        for line in lines:
            self.console.print(Text(f" {BAR} ", style="accent") + line, no_wrap=True, overflow="ellipsis")
        for warning in rt.key_warnings(self.session.model):
            self.console.print(Text(f"  ⚠ {warning}", style="warn"))
        for note in rt.startup_notes():
            self.console.print(Text(f"  ⚠ {note}", style="warn"))
        if rt.ignored_config:
            names = ", ".join(str(display_path(f, rt.root)) for f in rt.ignored_config)
            self.console.print(
                Text(f"  ⚠ Ignoring this project's {names} until you trust it (`bosun trust`).", style="warn")
            )
        if not spec.known:
            self.console.print(
                Text(
                    f"  ⚠ {self.session.model} isn't in the model catalog: conservative defaults "
                    f"({fmt_tokens(spec.context_window)} context) and no cost tracking. Add it under "
                    f'[models."{self.session.model}"] to set limits and prices.',
                    style="warn",
                )
            )
        elif not spec.priced:
            self.console.print(
                Text(f"  ⚠ No price known for {self.session.model}; costs show as $0.", style="warn")
            )
        mcp = rt.services.mcp
        if mcp is not None:
            for s in mcp.status():
                if s["state"] == "failed":
                    self.console.print(
                        Text(f"  ⚠ MCP server '{s['name']}' failed: {s['error']}", style="warn")
                    )
        self.console.print()
        self.console.print(
            Text("   /help commands · @ attach files · ! shell · # remember · shift+tab modes", style="dim"),
            no_wrap=True,
            overflow="ellipsis",
        )
        self.console.print()

    def replay_tail(self, n: int = 6) -> None:
        """Show the last few exchanges of a resumed session."""
        shown = 0
        for m in reversed(self.session.window()):
            if shown >= n:
                break
            for b in blocks(m):
                if b.get("type") == "text" and not b["text"].startswith("<"):
                    who = "you" if m.get("role") == "user" else "bosun"
                    txt = " ".join(b["text"].split())
                    self.console.print(
                        Text(f"  {who}: ", style="muted")
                        + Text(txt[:200] + ("…" if len(txt) > 200 else ""), style="dim")
                    )
                    shown += 1
                    break

    async def shutdown(self) -> None:
        if self.rt.memories_pending(self.session):
            with self.console.status("Saving memories…"):
                await self.rt.save_memories(self.session)
        try:
            self.rt.store.save_state(self.session)
        except SessionConflict as e:  # continued in another process meanwhile: don't overwrite it
            self.console.print(Text(str(e), style="warn"))
            return
        self.console.print(
            Text(
                f"Session {self.session.id} saved · resume with: bosun --resume {self.session.id}",
                style="dim",
            )
        )


def _approval_title(req: ApprovalRequest) -> Text:
    """The approval box's title: what kind of action, the tool's own title, and where it would run (the
    sandbox marks it), each styled on its own."""
    title = req.title or req.label
    where = None
    for suffix, label in (
        (" (in the sandbox)", "sandboxed"),
        (" (outside the sandbox)", "outside the sandbox"),
    ):
        if title.endswith(suffix):
            title, where = title[: -len(suffix)], label
    # A command's title says what it is for ("Run the test suite"), so it gets a kind; an edit's title says
    # what it is already ("Edit src/calc.py").
    kind = "Command" if req.tool_name in ("bash", "run_checks") else None
    out = Text.assemble((f" {kind} " if kind else " ", "muted"), (title, "bold"))
    if where is not None:
        out.append(f" · {where} ", style="ok" if where == "sandboxed" else "warn")
    else:
        out.append(" ")
    return out
