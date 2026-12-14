"""The input prompt: history, completion, key bindings and the status toolbar."""

from __future__ import annotations

import re
import shutil
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from prompt_toolkit import PromptSession
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style

from bosun.paths import bosun_home
from bosun.tools.walk import walk_files
from bosun.ui.theme import ACCENT, BLUE, MODE_LABEL, RED, VIOLET

if TYPE_CHECKING:
    from bosun.ui.app import BosunApp
    from bosun.ui.commands import Command

_STYLE = Style.from_dict(
    {
        "rule": "#5a5853",
        "status": "#8f8b82",
        "prompt": f"{ACCENT} bold",
        "toolbar.mode.plan": BLUE,
        "toolbar.mode.accept-edits": VIOLET,
        "toolbar.mode.bypass": f"{RED} bold",
        "toolbar.warn": "#d39a3a",
        "completion-menu.completion": "bg:#262626 #d0d0d0",
        "completion-menu.completion.current": f"bg:{ACCENT} #141413",
        "completion-menu.meta.completion": "bg:#262626 #808080",
        "completion-menu.meta.completion.current": f"bg:{ACCENT} #303030",
        "auto-suggestion": "#5f5f5f",
    }
)


class FileIndex:
    """Cached list of project files for @-mention completion."""

    def __init__(self, root: Path, ttl: float = 30.0, limit: int = 20_000) -> None:
        self.root, self.ttl, self.limit = root, ttl, limit
        self._files: list[str] = []
        self._at = 0.0

    def files(self) -> list[str]:
        if time.monotonic() - self._at > self.ttl:
            out = []
            for i, p in enumerate(walk_files(self.root)):
                if i >= self.limit:
                    break
                out.append(p.relative_to(self.root).as_posix())
            self._files, self._at = out, time.monotonic()
        return self._files

    def match(self, frag: str, n: int = 20) -> list[str]:
        frag_l = frag.lower()
        scored: list[tuple[int, int, str]] = []
        for f in self.files():
            fl = f.lower()
            base = fl.rsplit("/", 1)[-1]
            if not frag:
                score = 3
            elif base.startswith(frag_l):
                score = 0
            elif frag_l in fl:
                score = 1
            elif _subsequence(frag_l, fl):
                score = 2
            else:
                continue
            scored.append((score, len(f), f))
        scored.sort()
        return [f for _, _, f in scored[:n]]


def _subsequence(needle: str, hay: str) -> bool:
    it = iter(hay)
    return all(c in it for c in needle)


class BosunCompleter(Completer):
    def __init__(self, app: BosunApp) -> None:
        self.app = app
        self.files = FileIndex(app.rt.root)

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        text = document.text_before_cursor
        if text.startswith("/") and "\n" not in text:
            if " " not in text:
                for name, cmd in sorted(self.app.commands.items()):
                    if name.startswith(text[1:]) and not cmd.hidden:
                        yield Completion(
                            "/" + name,
                            start_position=-len(text),
                            display="/" + name,
                            display_meta=cmd.description,
                        )
                return
            name, _, arg = text[1:].partition(" ")
            command = self.app.commands.get(name)
            if command is not None and command.complete is not None:
                for value, meta in command.complete(self.app, arg):
                    if value.startswith(arg):
                        yield Completion(value, start_position=-len(arg), display_meta=meta)
            return
        m = re.search(r"(?:^|\s)@([^\s@]*)$", text)
        if m:
            frag = m.group(1)
            for path in self.files.match(frag):
                yield Completion("@" + path, start_position=-(len(frag) + 1), display=path)


class PromptUI:
    def __init__(self, app: BosunApp) -> None:
        self.app = app
        self._ctrl_c_at = 0.0
        self.session: PromptSession[str] = PromptSession(
            history=FileHistory(str(bosun_home() / "history")),
            completer=BosunCompleter(app),
            complete_while_typing=True,
            complete_in_thread=True,
            auto_suggest=AutoSuggestFromHistory(),
            key_bindings=self._bindings(),
            multiline=True,
            prompt_continuation=lambda width, line_no, wrap: " " * 2,
            erase_when_done=True,
            style=_STYLE,
            enable_history_search=False,
            reserve_space_for_menu=6,
        )

    def _message(self) -> FormattedText:
        """The rule above the input doubles as the status line (re-rendered on every keystroke)."""
        width = shutil.get_terminal_size((100, 24)).columns
        mode = self.app.agent.mode
        if time.monotonic() - self._ctrl_c_at < 2.0:
            left: list[tuple[str, str]] = [("class:toolbar.warn", " Press Ctrl+C again to exit ")]
        elif MODE_LABEL.get(mode):
            left = [
                (f"class:toolbar.mode.{mode}", f" {MODE_LABEL[mode]} "),
                ("class:rule", "(shift+tab to cycle) "),
            ]
        else:
            left = []
        right = f" {self.app.status_line()} "
        used = 2 + sum(len(t) for _, t in left) + len(right)
        frags = [
            ("class:rule", "──"),
            *left,
            ("class:rule", "─" * max(2, width - used - 2)),
            ("class:status", right),
            ("class:rule", "──\n"),
            ("class:prompt", "> "),
        ]
        return FormattedText(frags)

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("enter")
        def _enter(event) -> None:  # type: ignore[no-untyped-def]
            b = event.current_buffer
            state = b.complete_state
            if state is not None:
                comp = state.current_completion or next(iter(state.completions), None)
                if comp is not None:
                    b.apply_completion(comp)
                    txt = b.text.strip()
                    if not (txt.startswith("/") and " " not in txt):
                        return  # e.g. an @file completion: keep editing
                    cmd: Command | None = self.app.commands.get(txt[1:])
                    if cmd is not None and cmd.complete is not None:
                        b.insert_text(" ")  # the command takes an argument
                        return
                    # a complete argument-less command: fall through and submit it
            if b.document.text_before_cursor.endswith("\\"):
                b.delete_before_cursor(1)
                b.insert_text("\n")
                return
            b.validate_and_handle()

        @kb.add("escape", "enter")
        @kb.add("c-j")
        def _newline(event) -> None:  # type: ignore[no-untyped-def]
            event.current_buffer.insert_text("\n")

        @kb.add("s-tab")
        def _cycle(event) -> None:  # type: ignore[no-untyped-def]
            self.app.cycle_mode()
            event.app.invalidate()

        @kb.add("c-c")
        def _ctrl_c(event) -> None:  # type: ignore[no-untyped-def]
            b = event.current_buffer
            if b.text:
                b.reset()
                return
            now = time.monotonic()
            if now - self._ctrl_c_at < 2.0:
                event.app.exit(exception=EOFError())
            else:
                self._ctrl_c_at = now
                event.app.invalidate()
                # Redraw again once the hint expires so the status line comes back.
                event.app.create_background_task(self._expire_hint(event.app))

        @kb.add("c-d")
        def _ctrl_d(event) -> None:  # type: ignore[no-untyped-def]
            if not event.current_buffer.text:
                event.app.exit(exception=EOFError())

        return kb

    async def _expire_hint(self, app) -> None:  # type: ignore[no-untyped-def]
        import asyncio

        await asyncio.sleep(2.05)
        app.invalidate()

    async def read(self, default: str = "") -> str | None:
        try:
            return await self.session.prompt_async(self._message, default=default)
        except EOFError:
            return None
