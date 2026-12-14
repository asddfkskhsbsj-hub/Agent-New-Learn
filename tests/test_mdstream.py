"""Streaming Markdown: blocks are printed once, at blank lines outside code fences."""

from __future__ import annotations

import io

from rich.console import Console

from bosun.ui.mdstream import MarkdownStream
from bosun.ui.theme import THEME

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


def test_the_other_fence_character_inside_a_block_is_content() -> None:
    doc = "```md\nExample:\n~~~\n\nstill code\n```\n\nafter\n\n"
    emitted, _ = _stream(list(doc))
    assert emitted == ["```md\nExample:\n~~~\n\nstill code\n```\n\n", "after\n\n"]
    emitted, _ = _stream(list("~~~\n```\n\nstill code\n~~~\n\n"))
    assert emitted == ["~~~\n```\n\nstill code\n~~~\n\n"]


def test_only_a_bare_fence_at_least_as_long_closes_it() -> None:
    doc = "````\n```\n\ninner fence is content\n```python\n````\n\nafter\n\n"
    emitted, _ = _stream(list(doc))
    assert emitted == ["````\n```\n\ninner fence is content\n```python\n````\n\n", "after\n\n"]
    longer = "```\ncode\n\n`````\n\nafter\n\n"  # a longer bare run closes too
    assert _stream(list(longer))[0] == ["```\ncode\n\n`````\n\n", "after\n\n"]


def test_fence_after_follows_commonmark() -> None:
    from bosun.ui.mdstream import fence_after

    assert fence_after(None, "```python") == "```"
    assert fence_after(None, "  ~~~~ text") == "~~~~"
    assert fence_after(None, "``` a`b") is None  # a backtick opener's info string can't hold a backtick
    assert fence_after(None, "``not a fence") is None
    assert fence_after("```", "~~~") == "```"  # the other character is content
    assert fence_after("````", "```") == "````"  # shorter: content
    assert fence_after("```", "``` python") == "```"  # an info string: content, not a close
    assert fence_after("```", "  ````  ") is None


def test_the_live_crop_reopens_the_fence_it_cut_with_the_same_delimiter() -> None:
    md = MarkdownStream(Console(file=io.StringIO(), width=80))
    md.append("~~~~\n```\n" + "".join(f"line {i}\n" for i in range(30)))
    assert md.live_source(5) == "~~~~\n" + "\n".join(f"line {i}" for i in range(25, 30))
    md.append("~~~~\n" + "".join(f"after {i}\n" for i in range(10)))  # closed above the crop now
    assert md.live_source(5) == "\n".join(f"after {i}" for i in range(5, 10))
    out = io.StringIO()
    Console(file=out, width=80).print(md.live(5))
    assert "after 9" in out.getvalue()


def test_discard_drops_the_tail_and_resets_fence_state() -> None:
    md = MarkdownStream(Console(file=io.StringIO(), width=80))
    md.append("done\n\n```\nopen fence")
    md.discard()
    assert md.tail == "" and md._fence is None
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
