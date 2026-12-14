"""The terminal UI's colors: readable on light and dark terminals, code without a block behind it, and an
approval box that shows exactly what is asked (bosun.ui.theme, bosun.ui.app, bosun.ui.render)."""

from __future__ import annotations

from rich.console import Console
from rich.markdown import Markdown
from rich.style import Style
from rich.syntax import Syntax

from bosun.config import Settings
from bosun.core import events as E
from bosun.core.permissions import ApprovalRequest
from bosun.ui.app import _approval_title
from bosun.ui.render import TurnRenderer
from bosun.ui.theme import THEME, code_theme


def _lum(r: int, g: int, b: int) -> float:
    def ch(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _contrast(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    a, b = sorted((_lum(*fg), _lum(*bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


WHITE, BLACK = (255, 255, 255), (0, 0, 0)


def _readable_everywhere(style: Style | None) -> bool:
    """No color of its own (the terminal's foreground), or one that keeps 3:1 on white and on black."""
    if style is None or style.color is None or style.color.triplet is None:
        return True
    if style.bgcolor is not None and style.bgcolor.triplet is not None:  # it brings its own background
        return _contrast(tuple(style.color.triplet), tuple(style.bgcolor.triplet)) >= 4.5
    rgb = tuple(style.color.triplet)
    return _contrast(rgb, WHITE) >= 3 and _contrast(rgb, BLACK) >= 3


def _segments(renderable: object) -> list:
    console = Console(theme=THEME, width=80, color_system="truecolor", force_terminal=True)
    return [s for s in console.render(renderable) if s.text.strip()]


def test_the_default_code_theme_reads_on_any_background() -> None:
    assert Settings().ui.code_theme == "bosun"


def test_an_approved_command_is_readable_on_a_light_terminal() -> None:
    # As the approval box draws it: the terminal's background, the theme's colors on top.
    shown = Syntax("python -m pytest -q", "bash", theme=code_theme("bosun"), background_color="default")
    segs = _segments(shown)
    assert "".join(s.text for s in segs).replace(" ", "") == "python-mpytest-q"
    assert all(_readable_everywhere(s.style) for s in segs)
    # what it used to be: Monokai's near-white plain text with its background taken away
    old = Syntax("python -m pytest -q", "bash", theme="monokai", background_color="default")
    assert not all(_readable_everywhere(s.style) for s in _segments(old))


def test_code_blocks_have_no_block_behind_them() -> None:
    md = Markdown("```python\ndef add(a, b):\n    return a + b  # sum\n```", code_theme=code_theme("bosun"))  # type: ignore[arg-type]
    segs = _segments(md)
    assert all(s.style is None or s.style.bgcolor is None for s in segs)
    assert all(_readable_everywhere(s.style) for s in segs)


def test_every_theme_color_reads_on_light_and_dark() -> None:
    bad = [name for name, style in THEME.styles.items() if not _readable_everywhere(style)]
    assert bad == []


def test_the_approval_title_says_what_and_where() -> None:
    req = ApprovalRequest("bash", "bash(python -m pytest -q)", "Run the test suite (in the sandbox)")
    title = _approval_title(req).plain
    assert "Command" in title and "Run the test suite" in title and "sandboxed" in title
    assert "(in the sandbox)" not in title
    edit = ApprovalRequest(
        "edit_file", "edit_file(a.py)", "Edit a.py", display={"kind": "diff", "diff": "-a\n+b"}
    )
    assert _approval_title(edit).plain.strip() == "Edit a.py"  # (its own title says what it is)


def test_an_approved_diff_is_not_printed_twice() -> None:
    console = Console(theme=THEME, width=80, record=True, color_system=None)
    r = TurnRenderer(console, Settings())
    diff = "@@ -1 +1 @@\n-return a - b\n+return a + b"
    r.approved_diffs.add(diff)  # the approval box showed it
    r.handle(
        E.ToolCallFinished(
            "t1", "edit_file", False, "Updated a.py (+1 -1)", display={"kind": "diff", "diff": diff}
        )
    )
    shown = console.export_text()
    assert "Updated a.py" in shown and "return a + b" not in shown
    # an edit nobody was asked about (accept-edits mode) still shows what changed
    r.handle(
        E.ToolCallFinished(
            "t2", "edit_file", False, "Updated a.py (+1 -1)", display={"kind": "diff", "diff": diff}
        )
    )
    assert "return a + b" in console.export_text()
