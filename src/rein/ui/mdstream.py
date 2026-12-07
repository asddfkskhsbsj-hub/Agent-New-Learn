"""Streaming Markdown rendering.

Re-rendering the whole message on every token is O(n^2) and makes long answers
flicker once they outgrow the terminal. Instead, text is split at the last
block boundary (a blank line outside a code fence): everything before it is
complete Markdown, printed once and never touched again; only the block still
being written lives in the live region.

Each delta is scanned once: the stream remembers where its last complete line
ended and whether a fence is open there, so a long answer costs O(n) overall.
Only complete lines are judged, so a line that is still arriving (``"   "``
before ``"- nested item"``) is never mistaken for a blank one.
"""

from __future__ import annotations

from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.segment import Segment, Segments
from rich.table import Table
from rich.text import Text

from rein.ui.theme import BULLET

_FENCES = ("```", "~~~")


class MarkdownStream:
    def __init__(
        self, console: Console, code_theme: str = "monokai", bullet: str = BULLET, bullet_style: str = "white"
    ) -> None:
        self.console = console
        self.code_theme = code_theme
        self.bullet = bullet
        self.bullet_style = bullet_style
        self.tail = ""  # text not printed permanently yet
        self._scan = 0  # offset in tail after the last complete line already judged
        self._fence = False  # a code fence is open at _scan
        self._first = True
        self._live_key: tuple[str, int, bool] | None = None
        self._live: RenderableType | None = None

    def _row(self, md: str) -> Table:
        grid = Table.grid(padding=(0, 1), expand=False)
        grid.add_column(width=1, no_wrap=True)
        grid.add_column()
        mark = Text(self.bullet if self._first else " ", style=self.bullet_style)
        grid.add_row(mark, Markdown(md, code_theme=self.code_theme, hyperlinks=True))
        return grid

    def _emit(self, chunk: str) -> None:
        if not chunk.strip():
            return
        lines = self.console.render_lines(self._row(chunk.strip("\n")), self.console.options, pad=False)
        while lines and not "".join(s.text for s in lines[0]).strip():
            lines.pop(0)  # Markdown adds its own top/bottom margins; we space blocks ourselves
        while lines and not "".join(s.text for s in lines[-1]).strip():
            lines.pop()
        if not self._first:
            self.console.print()
        self.console.print(Segments(seg for line in lines for seg in (*line, Segment.line())), end="")
        self._first = False

    def append(self, delta: str) -> None:
        self.tail += delta
        text, pos, cut = self.tail, self._scan, 0
        while (nl := text.find("\n", pos)) != -1:
            stripped = text[pos:nl].strip()
            if stripped.startswith(_FENCES):
                self._fence = not self._fence
            pos = nl + 1
            if not stripped and not self._fence:
                cut = pos
        self._scan = pos
        if cut:
            # Cut the tail *before* printing: printing re-renders the live
            # region, which must not include the block being printed.
            chunk, self.tail, self._scan = text[:cut], text[cut:], pos - cut
            self._emit(chunk)

    def live(self, max_lines: int = 12) -> RenderableType | None:
        """The in-progress tail, cropped to the last ``max_lines`` source lines (cached while unchanged)."""
        key = (self.tail, max_lines, self._first)
        if key != self._live_key:
            self._live_key, self._live = key, self._render_live(max_lines)
        return self._live

    def _render_live(self, max_lines: int) -> RenderableType | None:
        if not self.tail.strip():
            return None
        lines = self.tail.splitlines()
        if len(lines) > max_lines:
            fence_open = sum(1 for ln in lines[:-max_lines] if ln.strip().startswith(_FENCES)) % 2 == 1
            lines = (["```"] if fence_open else []) + lines[-max_lines:]
        row = self._row("\n".join(lines))
        return row if self._first else Group(Text(""), row)

    def finish(self) -> None:
        tail, self.tail, self._scan, self._fence = self.tail, "", 0, False
        if tail.strip():
            self._emit(tail)

    def discard(self) -> None:
        """Drop the unprinted tail (a retry is about to re-stream the response)."""
        self.tail, self._scan, self._fence = "", 0, False

    @property
    def started(self) -> bool:
        return not self._first or bool(self.tail.strip())
