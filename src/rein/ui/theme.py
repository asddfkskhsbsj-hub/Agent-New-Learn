"""Colors and glyphs shared by the renderer and the prompt."""

from __future__ import annotations

from rich.theme import Theme

ACCENT = "#E8A15A"

THEME = Theme(
    {
        "accent": ACCENT,
        "dim": "grey50",
        "muted": "grey62",
        "tool": "bold",
        "ok": "green3",
        "err": "red3",
        "warn": "dark_orange",
        "info": "steel_blue1",
        "user": "on grey15",
        "diff.add": "green3",
        "diff.del": "red3",
        "diff.hunk": "steel_blue1",
        "mode.plan": "steel_blue1",
        "mode.accept-edits": "medium_purple1",
        "mode.bypass": "red3",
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
