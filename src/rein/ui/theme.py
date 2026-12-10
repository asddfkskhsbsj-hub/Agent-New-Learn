"""Colors and glyphs shared by the renderer and the prompt.

The palette follows the web UI's (terracotta accent, warm neutrals). A terminal's background can be
light or dark and rich can't tell which, so every color here reads on both: mid-tone foregrounds, and
the one background (the echoed user turn) sets its own foreground too.
"""

from __future__ import annotations

from rich.theme import Theme

ACCENT = "#D97757"  # terracotta
RED = "#E5484D"  # errors and deletions: clearly redder than the accent
GREEN = "#5FA05A"
BLUE = "#6A9BCC"
VIOLET = "#A48BD6"

THEME = Theme(
    {
        "accent": ACCENT,
        "dim": "#7F7C74",
        "muted": "#8F8B82",
        "tool": "bold",
        "ok": GREEN,
        "err": RED,
        "warn": "#D39A3A",
        "info": BLUE,
        "user": "#F4F2EA on #34332F",
        "diff.add": GREEN,
        "diff.del": RED,
        "diff.hunk": BLUE,
        "mode.plan": BLUE,
        "mode.accept-edits": VIOLET,
        "mode.bypass": RED,
        # A style string can't mix attributes with theme names ("bold accent" silently renders plain):
        # combinations get names of their own.
        "todo.active": f"bold {ACCENT}",
        "todo.done": "#7F7C74 strike",
        "markdown.code": f"bold {BLUE}",  # rich's default, bold cyan on black, is a black block on light terminals
    }
)

BULLET = "⏺"
ELBOW = "⎿"
TODO_GLYPH = {"pending": "☐", "in_progress": "◐", "completed": "☑"}
MODE_LABEL = {
    "default": "",
    "plan": "⏸ plan mode",
    "accept-edits": "⏵⏵ accept edits",
    "bypass": "⚠ bypass permissions",
}
MODE_CYCLE = ["default", "accept-edits", "plan"]
