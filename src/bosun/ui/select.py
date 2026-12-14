"""Small inline dialogs built on prompt_toolkit (no full-screen takeover)."""

from __future__ import annotations

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

from bosun.ui.theme import ACCENT

_STYLE = Style.from_dict({"sel": f"{ACCENT} bold", "opt": "", "hint": "#808080"})


async def select(
    options: list[str], *, default: int = 0, hint: str = "↑/↓ to move · enter to select · esc to cancel"
) -> int | None:
    """Arrow-key menu; returns the chosen index, or None on Esc / Ctrl+C."""
    idx = [max(0, min(default, len(options) - 1))]
    kb = KeyBindings()

    @kb.add("up")
    @kb.add("k")
    @kb.add("s-tab")
    def _up(event) -> None:  # type: ignore[no-untyped-def]
        idx[0] = (idx[0] - 1) % len(options)

    @kb.add("down")
    @kb.add("j")
    @kb.add("tab")
    def _down(event) -> None:  # type: ignore[no-untyped-def]
        idx[0] = (idx[0] + 1) % len(options)

    for n in range(min(9, len(options))):

        @kb.add(str(n + 1))
        def _num(event, n: int = n) -> None:  # type: ignore[no-untyped-def]
            event.app.exit(result=n)

    @kb.add("enter")
    def _enter(event) -> None:  # type: ignore[no-untyped-def]
        event.app.exit(result=idx[0])

    @kb.add("escape", eager=True)
    @kb.add("c-c")
    def _cancel(event) -> None:  # type: ignore[no-untyped-def]
        event.app.exit(result=None)

    def fragments() -> FormattedText:
        out: list[tuple[str, str]] = []
        for i, opt in enumerate(options):
            if i == idx[0]:
                out.append(("class:sel", f" ❯ {i + 1}. {opt}\n"))
            else:
                out.append(("class:opt", f"   {i + 1}. {opt}\n"))
        out.append(("class:hint", f"   {hint}"))
        return FormattedText(out)

    app: Application[int | None] = Application(
        layout=Layout(
            Window(
                FormattedTextControl(fragments, focusable=True, show_cursor=False),
                height=len(options) + 1,
                always_hide_cursor=True,
            )
        ),
        key_bindings=kb,
        style=_STYLE,
        full_screen=False,
        erase_when_done=True,
        mouse_support=False,
    )
    return await app.run_async()


async def ask_text(message: str, default: str = "") -> str:
    session: PromptSession[str] = PromptSession()
    try:
        return (await session.prompt_async(message, default=default)).strip()
    except (EOFError, KeyboardInterrupt):
        return ""
