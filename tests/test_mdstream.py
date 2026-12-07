"""Streaming Markdown: blocks are printed once, at blank lines outside code fences."""

from __future__ import annotations

import io

from rich.console import Console

from rein.ui.mdstream import MarkdownStream
from rein.ui.theme import THEME

DOC = (
    "Intro paragraph with **bold**.\n\n"
    "1. first\n   - nested\n\n"
    "```python\ndef f():\n\n    return 1\n```\n\n"
    "~~~\nraw\n\nstill raw\n~~~\n\n"
    "Last line without newline"
)


def _stream(chunks: list[str]) -> tuple[list[str], str]:
    out = io.StringIO()
    md = MarkdownStream(Console(file=out, theme=THEME, width=80, force_terminal=False))
    emitted: list[str] = []
    original = md._emit
    md._emit = lambda chunk: (emitted.append(chunk), original(chunk))  # type: ignore[method-assign]
    for c in chunks:
        md.append(c)
    md.finish()
    return emitted, out.getvalue()


def test_cuts_only_at_blank_lines_outside_fences() -> None:
    emitted, _ = _stream(list(DOC))
    assert emitted == [
        "Intro paragraph with **bold**.\n\n",
        "1. first\n   - nested\n\n",
        "```python\ndef f():\n\n    return 1\n```\n\n",
        "~~~\nraw\n\nstill raw\n~~~\n\n",
        "Last line without newline",
    ]


def test_output_does_not_depend_on_delta_size() -> None:
    by_char = _stream(list(DOC))
    by_line = _stream(DOC.splitlines(keepends=True))
    assert by_char == by_line


def test_half_received_indentation_is_not_a_blank_line() -> None:
    emitted, _ = _stream(["1. item\n", "   ", "- nested\n", "\n"])
    assert emitted == ["1. item\n   - nested\n\n"]


def test_discard_drops_the_tail_and_resets_fence_state() -> None:
    md = MarkdownStream(Console(file=io.StringIO(), width=80))
    md.append("done\n\n```\nopen fence")
    md.discard()
    assert md.tail == "" and not md._fence
    md.append("fresh\n\n")
    assert md.tail == ""  # the blank line cut normally: no stale open fence


def test_live_region_is_cached_while_unchanged() -> None:
    md = MarkdownStream(Console(file=io.StringIO(), width=80))
    md.append("partial **text")
    first = md.live(10)
    assert first is not None and md.live(10) is first
    md.append(" more")
    assert md.live(10) is not first


def test_long_stream_keeps_only_the_unprinted_tail() -> None:
    md = MarkdownStream(Console(file=io.StringIO(), width=80))
    for i in range(2000):
        md.append(f"paragraph {i}\n\n")
    assert md.tail == "" and md._scan == 0
