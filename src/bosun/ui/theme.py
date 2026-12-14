"""Colors, styles and glyphs shared by the renderer and the prompt.

The palette follows the web UI's (one teal accent, cool neutrals). A terminal's background can be light
or dark and rich can't tell which, so every color here is a mid-tone that keeps at least 3:1 contrast on
white, Solarized light, near-black, black and Solarized dark; the one background (the echoed user turn)
sets its own foreground too. Plain text is never given a color: the terminal's own foreground is the
only one guaranteed to read on its background. That is also why code is drawn with ``SYNTAX``, not a
Pygments theme: Monokai's plain text is near-white, invisible once its dark background is dropped.
"""

from __future__ import annotations

from pygments.token import (
    Comment,
    Error,
    Generic,
    Keyword,
    Name,
    Number,
    Operator,
    String,
    Token,
)
from rich.style import Style
from rich.syntax import ANSISyntaxTheme, SyntaxTheme
from rich.theme import Theme

ACCENT = "#16958A"  # bosun teal (web: #0f766e / #2bb3a3)
RED = "#E5484D"  # errors and deletions
GREEN = "#46974B"  # success and additions
BLUE = "#4A8BCF"
VIOLET = "#9B7FD4"
WARN = "#B07D18"
DIM = "#7F8784"
MUTED = "#818A86"

THEME = Theme(
    {
        "accent": ACCENT,
        "dim": DIM,
        "muted": MUTED,
        "tool": "bold",
        "ok": GREEN,
        "err": RED,
        "warn": WARN,
        "info": BLUE,
        "user": "#ECEFEE on #2F3533",
        "diff.add": GREEN,
        "diff.del": RED,
        "diff.hunk": BLUE,
        "mode.plan": BLUE,
        "mode.accept-edits": VIOLET,
        "mode.bypass": RED,
        # A style string can't mix attributes with theme names ("bold accent" silently renders plain):
        # combinations get names of their own.
        "todo.active": f"bold {ACCENT}",
        "todo.done": f"{DIM} strike",
        "brand": f"bold {ACCENT}",
        # Markdown: rich's defaults (magenta headings, cyan numbers, code on black) ignore the palette and
        # put black blocks on light terminals.
        "markdown.h1": "bold",
        "markdown.h1.border": DIM,
        "markdown.h2": "bold",
        "markdown.h3": "bold",
        "markdown.h4": f"bold {MUTED}",
        "markdown.h5": "italic",
        "markdown.h6": f"italic {MUTED}",
        "markdown.code": f"bold {BLUE}",  # (rich's default, bold cyan on black, is a black block on light terminals)
        "markdown.code_block": "none",
        "markdown.block_quote": f"italic {MUTED}",
        "markdown.list": "none",
        "markdown.item.bullet": f"bold {ACCENT}",
        "markdown.item.number": f"bold {ACCENT}",
        "markdown.hr": DIM,
        "markdown.link": f"underline {BLUE}",
        "markdown.link_url": f"underline {BLUE}",
        "markdown.table.border": DIM,
        "markdown.table.header": "bold",
        "markdown.kbd": "bold",
    }
)

# Code in bosun's palette, readable on any background: plain text in the terminal's own color, no
# background (so no block), and the token colors above.
SYNTAX: SyntaxTheme = ANSISyntaxTheme(
    {
        Token: Style(),
        Comment: Style(color=DIM, italic=True),
        Keyword: Style(color=VIOLET, bold=True),
        Keyword.Constant: Style(color=BLUE),
        Name.Builtin: Style(color=BLUE),
        Name.Function: Style(color=ACCENT),
        Name.Class: Style(color=ACCENT, bold=True),
        Name.Decorator: Style(color=VIOLET),
        Name.Tag: Style(color=ACCENT),
        Name.Attribute: Style(color=BLUE),
        Name.Variable: Style(),
        String: Style(color=GREEN),
        String.Escape: Style(color=WARN),
        Number: Style(color=BLUE),
        Operator.Word: Style(color=VIOLET, bold=True),
        Generic.Inserted: Style(color=GREEN),
        Generic.Deleted: Style(color=RED),
        Generic.Heading: Style(bold=True),
        Generic.Subheading: Style(color=BLUE),
        Generic.Prompt: Style(color=MUTED),
        Error: Style(color=RED),
    }
)


def code_theme(name: str) -> str | SyntaxTheme:
    """The syntax theme for ``ui.code_theme``: "bosun" (the default) is ``SYNTAX``; anything else is a
    Pygments theme name, used as given (a dark one may be unreadable on a light terminal)."""
    return SYNTAX if name == "bosun" else name


BULLET = "⏺"
ELBOW = "⎿"
BAR = "▍"  # the welcome header's margin
TODO_GLYPH = {"pending": "☐", "in_progress": "◐", "completed": "☑"}
MODE_LABEL = {
    "default": "",
    "plan": "⏸ plan mode",
    "accept-edits": "⏵⏵ accept edits",
    "bypass": "⚠ bypass permissions",
}
MODE_CYCLE = ["default", "accept-edits", "plan"]
