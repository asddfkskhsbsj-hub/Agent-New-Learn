"""Streaming Markdown rendering.

Re-rendering the whole message on every token is O(n^2) and makes long answers
flicker once they outgrow the terminal. Instead, text is split at the last
block boundary (a blank line outside a code fence): everything before it is
complete Markdown, printed once and never touched again; only the block still
being written lives in the live region.
"""

from __future__ import annotations

from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.segment import Segment, Segments
from rich.table import Table
from rich.text import Text

from rein.ui.theme import BULLET


def _split_point(text: str) -> int:
    """Index after the last blank line that is outside a code fence (0 if none)."""
    pos, cut, in_fence = 0, 0, False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        pos += len(line)
        if not stripped and not in_fence:
            cut = pos
    return cut


class MarkdownStream:
    def __init__(
        self, console: Console, code_theme: str = "monokai", bullet: str = BULLET, bullet_style: str = "white"
    ) -> None:
        self.console = console
        self.code_theme = code_theme
        self.bullet = bullet
        self.bullet_style = bullet_style
        self.text = ""
        self.printed = 0  # chars of self.text already printed permanently
        self._first = True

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
        self.text += delta
        cut = _split_point(self.text)
        if cut > self.printed:
            # Advance the offset *before* printing: printing re-renders the live
            # region, which must not include the block being printed.
            chunk, self.printed = self.text[self.printed : cut], cut
            self._emit(chunk)

    def live(self, max_lines: int = 12) -> RenderableType | None:
        """The in-progress tail, cropped to the last ``max_lines`` source lines."""
        tail = self.text[self.printed :]
        if not tail.strip():
            return None
        lines = tail.splitlines()
        if len(lines) > max_lines:
            fence_open = sum(1 for ln in lines[:-max_lines] if ln.strip().startswith(("```", "~~~"))) % 2 == 1
            lines = (["```"] if fence_open else []) + lines[-max_lines:]
        return (
            Group(Text(""), self._row("\n".join(lines))) if not self._first else self._row("\n".join(lines))
        )

    def finish(self) -> None:
        tail, self.printed = self.text[self.printed :], len(self.text)
        if tail.strip():
            self._emit(tail)

    def discard(self) -> None:
        """Drop the unprinted tail (a retry is about to re-stream the response)."""
        self.text = self.text[: self.printed]

    @property
    def started(self) -> bool:
        return bool(self.text.strip())
