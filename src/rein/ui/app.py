"""Interactive terminal UI (an inline REPL, like Claude Code: scrollback stays yours)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path

from rich.console import Console, Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

import rein
from rein import textio
from rein.config import Settings
from rein.core import events as E
from rein.core.messages import Block, blocks, text_block
from rein.core.permissions import ApprovalRequest, ApprovalResponse
from rein.core.session import Session, SessionConflict
from rein.models import get_model
from rein.paths import display_path, expand_user, is_within
from rein.providers import route
from rein.runtime import Runtime
from rein.tools.fs import IMAGE_TYPES, workspace_roots
from rein.tools.shell import Bash, BashInput
from rein.tools.walk import looks_secret
from rein.ui.commands import Command, all_commands
from rein.ui.keys import KeyWatcher
from rein.ui.prompt import PromptUI
from rein.ui.render import TurnRenderer, fmt_tokens, render_diff
from rein.ui.select import ask_text, select
from rein.ui.theme import ELBOW, MODE_CYCLE, THEME

log = logging.getLogger(__name__)
_MENTION = re.compile(r"(?:^|(?<=\s))@([^\s]+)")
_MENTION_MAX_BYTES = 400_000  # enough for the 100,000 characters attached, in any encoding


def provider_label(model: str, settings: Settings) -> str:
    return route(model, settings).provider.label


def key_warnings(rt: Runtime, model: str) -> list[str]:
    """Problems with the API key setup for ``model`` (empty for test providers)."""
    status = rt.key_status(model)
    if status is None:
        return []
    out: list[str] = []
    p = status.profile
    if not status.ok:
        hint = (
            f"`rein keys set {p.name}`"
            if p.name in ("anthropic", "openai", "gemini", "deepseek", "openrouter")
            else f"set {' or '.join(p.key_envs)}"
        )
        msg = f"No API key for {p.label} ({' or '.join(p.key_envs)}): {hint}, or add it to .env."
        if p.name == "anthropic":
            msg += " (An `ant auth login` profile also works.)"
        others = [s for s in rt.provider.all_key_status() if s.ok and s.profile.needs_key]  # type: ignore[attr-defined]
        if others:
            names = ", ".join(f"{s.profile.name} ({s.env})" for s in others)
            example = others[0].profile.default_model
            msg += f" Keys found for: {names}" + (f"; try `rein -m {example}`." if example else ".")
        out.append(msg)
    creds = rt.credentials
    for path in creds.insecure_files():
        out.append(f"{path} is readable by other users: run chmod 600 {path}")
    from rein.credentials import git_ignores

    env_file = rt.root / ".env"
    if env_file.is_file() and git_ignores(rt.root, ".env") is False:
        out.append(f"{display_path(env_file, rt.root)} is not git-ignored: add .env to .gitignore")
    return out


def describe_rule(rule: str) -> str:
    if rule == "mode:accept-edits":
        return "edits for the rest of this session"
    m = re.match(r"bash\((.*?)(:\*)?\)$", rule)
    if m:
        return f"`{m.group(1)}` commands in this project"
    return f"`{rule}` in this project"


class ReinApp:
    def __init__(
        self, rt: Runtime, session: Session | None = None, *, console: Console | None = None
    ) -> None:
        self.rt = rt
        self.console = console or Console(theme=THEME, highlight=False, soft_wrap=False)
        self.verbose = rt.settings.ui.verbose
        self.commands: dict[str, Command] = all_commands(rt.root)
        self.renderer: TurnRenderer | None = None
        self.watcher: KeyWatcher | None = None
        self.last_usage: E.Usage | None = None
        self.prefill = ""
        self.use_session(session or rt.new_session())
        self.prompt = PromptUI(self)

    # ------------------------------------------------------------------ session

    def use_session(self, session: Session) -> None:
        old = self.__dict__.get("agent")
        if old is not None:
            old.detach()  # the old agent must not save later mode changes into its session
        self.session = session
        self.agent = self.rt.agent_for(session, approver=self.approve)
        self.last_usage = None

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
        return f"{model} · {self.agent.current_effort} · ctx {pct:.0%} · ${cost:.2f}"

    # ------------------------------------------------------------------ main loop

    async def run(self, initial_prompt: str | None = None) -> int:
        self.banner()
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
        body = Text("> ", style="muted") + Text(text)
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
        attached: list[Block] = []
        roots = workspace_roots(self.rt.root, self.rt.settings)
        for m in _MENTION.finditer(text):
            raw = m.group(1).rstrip(".,;:!?)")
            q = expand_user(raw)  # before joining: `@~/notes.md` is in the home directory
            if q is None:
                continue
            p = (q if q.is_absolute() else self.agent.shared.get("cwd", self.rt.root) / q).resolve()
            if not p.exists():
                continue
            rel = display_path(p, self.rt.root)
            if checked and (
                (self.rt.settings.permissions.protect_secrets and looks_secret(p))
                or not any(is_within(p, r) for r in roots)
            ):
                self.console.print(
                    Text(f"  {ELBOW}  not attached: {rel} (outside the project, or a secret)", style="warn")
                )
                continue
            if p.is_dir():
                names = sorted(c.name + ("/" if c.is_dir() else "") for c in p.iterdir())[:300]
                attached.append(
                    text_block(f'<directory path="{rel}">\n' + "\n".join(names) + "\n</directory>")
                )
                self.console.print(Text(f"  {ELBOW}  listed {rel}/", style="dim"))
            elif not p.is_file():
                self.console.print(
                    Text(f"  {ELBOW}  not attached: {rel} is not a regular file", style="warn")
                )
            elif p.suffix.lower() in IMAGE_TYPES and p.stat().st_size < 5_000_000:
                attached.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": IMAGE_TYPES[p.suffix.lower()],
                            "data": base64.standard_b64encode(p.read_bytes()).decode(),
                        },
                    }
                )
                self.console.print(Text(f"  {ELBOW}  attached image {rel}", style="dim"))
            else:
                with textio.open_regular(p) as f:
                    if textio.looks_binary(f.read(8192)):
                        self.console.print(
                            Text(f"  {ELBOW}  not attached: {rel} is a binary file", style="warn")
                        )
                        continue
                # Bounded read: a multi-gigabyte log must not be loaded to show 100,000 characters.
                content = textio.printable(textio.read_text(p, limit=_MENTION_MAX_BYTES).text)
                clipped = content[:100_000]
                truncated = len(content) > len(clipped) or p.stat().st_size > _MENTION_MAX_BYTES
                attached.append(
                    text_block(
                        f'<file path="{rel}">\n{clipped}\n</file>'
                        + ("\n(file truncated at 100,000 characters)" if truncated else "")
                    )
                )
                if not truncated:
                    self.agent.files.record(p)  # counts as read: edits can follow immediately
                self.console.print(
                    Text(f"  {ELBOW}  attached {rel} ({clipped.count(chr(10)) + 1} lines)", style="dim")
                )
        return [*attached, text_block(text)]

    async def run_turn(self, events: AsyncIterator[E.Event]) -> None:
        r = TurnRenderer(self.console, self.rt.settings, verbose=self.verbose)
        interrupted = False

        async def consume() -> None:
            async with contextlib.aclosing(events) as evs:  # type: ignore[type-var]
                async for ev in evs:
                    r.handle(ev)
                    if isinstance(ev, E.Usage):
                        self.last_usage = ev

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
        if req.tool_name == "bash":
            parts.append(
                Syntax(
                    req.detail,
                    "bash",
                    theme=self.rt.settings.ui.code_theme,
                    word_wrap=True,
                    background_color="default",
                )
            )
        elif req.display and req.display.get("kind") == "diff":
            parts.append(render_diff(req.display["diff"], 40))
        elif req.detail:
            parts.append(Text(req.detail[:3000]))
        if req.warning:
            parts.append(Text(f"⚠ {req.warning}", style="warn"))
        self.console.print(
            Panel(
                Group(*parts) if parts else Text(req.label),
                title=Text(req.title, style="bold"),
                title_align="left",
                border_style="warn" if req.warning else "accent",
                padding=(0, 1),
            )
        )
        options = ["Yes"]
        if req.suggest:
            scope = "" if self.rt.permissions.persist else " in this session"
            options.append(f"Yes, and don't ask again for {describe_rule(req.suggest)}{scope}")
        options.append("No, and tell Rein what to do differently")
        choice = await select(options, hint="enter to confirm · esc to decline")
        if choice is None:
            self.console.print(Text(f"  {ELBOW}  Declined", style="warn"))
            return ApprovalResponse("deny")
        if choice == len(options) - 1:
            feedback = await ask_text("  What should Rein do instead? ")
            self.console.print(
                Text(f"  {ELBOW}  Declined" + (f": {feedback}" if feedback else ""), style="warn")
            )
            return ApprovalResponse("deny", feedback=feedback or None)
        always = choice == 1 and req.suggest is not None
        return ApprovalResponse("allow_always" if always else "allow_once")

    async def _approve_plan(self, req: ApprovalRequest) -> ApprovalResponse:
        self.console.print(
            Panel(
                Markdown(req.detail, code_theme=self.rt.settings.ui.code_theme),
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
        bash = Bash()
        ctx = self.agent._make_ctx("user-shell")
        with self.console.status(f"Running {command[:60]}…"):
            res = await bash.run(BashInput(command=command, description=None, timeout=None), ctx)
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
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="muted")
        grid.add_column()
        grid.add_row(
            "model",
            f"{self.session.model} ({provider_label(self.session.model, rt.settings)}) · effort "
            f"{self.agent.current_effort} · {fmt_tokens(self.agent.context.budget())} context budget",
        )
        grid.add_row("project", str(rt.root).replace(str(Path.home()), "~", 1))
        extras = []
        if rt.services.knowledge is not None:
            st = rt.services.knowledge.stats()
            extras.append(f"knowledge {st['documents']} docs")
        if rt.services.sql is not None:
            extras.append("sql " + ", ".join(rt.services.sql.names()))
        if rt.services.mcp is not None:
            ok = [s for s in rt.services.mcp.status() if s["state"] == "connected"]
            extras.append(f"mcp {len(ok)}/{len(rt.services.mcp.status())}")
        if rt.services.memory is not None:
            extras.append(f"memory {len(rt.services.memory.list(limit=1000))}")
        if extras:
            grid.add_row("resources", " · ".join(extras))
        title = Text.assemble(
            ("✻ ", "accent"),
            ("rein", "bold"),
            (f" {rein.__version__}", "dim"),
            ("  mini agent harness", "muted"),
        )
        self.console.print(
            Panel(Group(title, Text(""), grid), border_style="accent", expand=False, padding=(0, 2))
        )
        for warning in key_warnings(rt, self.session.model):
            self.console.print(Text(f"  ⚠ {warning}", style="warn"))
        if rt.ignored_config:
            names = ", ".join(str(display_path(f, rt.root)) for f in rt.ignored_config)
            self.console.print(
                Text(f"  ⚠ Ignoring this project's {names} until you trust it (`rein trust`).", style="warn")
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
        self.console.print(
            Text(
                "  /help for commands · @ to attach files · ! for shell · # to remember · "
                "shift+tab for modes",
                style="dim",
            )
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
                    who = "you" if m.get("role") == "user" else "rein"
                    txt = " ".join(b["text"].split())
                    self.console.print(
                        Text(f"  {who}: ", style="muted")
                        + Text(txt[:200] + ("…" if len(txt) > 200 else ""), style="dim")
                    )
                    shown += 1
                    break

    async def shutdown(self) -> None:
        st = self.session.state
        mem = self.rt.services.memory
        if (
            mem is not None
            and self.rt.settings.memory.auto_extract
            and len(self.session.messages) > int(st.get("memory_cursor", 0)) + 1
        ):
            with self.console.status("Saving memories…"):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.rt.extract_memories(self.session), timeout=20)
        try:
            self.rt.store.save_state(self.session)
        except SessionConflict as e:  # continued in another process meanwhile: don't overwrite it
            self.console.print(Text(str(e), style="yellow"))
            return
        self.console.print(
            Text(
                f"Session {self.session.id} saved · resume with: rein --resume {self.session.id}", style="dim"
            )
        )
