"""Structure-aware chunking.

* Markdown/prose: split by headings, keep the heading path ("Guide > Install >
  Linux") as chunk context, then pack paragraphs up to the target size.
* Code: split at top-level definitions so a chunk tends to hold whole
  functions/classes, then pack.
* Everything else: line windows with overlap.

Every chunk records 1-based line ranges so citations can point at
``path#L10-L42``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

PROSE_EXT = {".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc", ".org", ""}
CODE_EXT = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".scala",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cs",
    ".rb",
    ".php",
    ".swift",
    ".m",
    ".sh",
    ".bash",
    ".zsh",
    ".sql",
    ".lua",
    ".r",
    ".jl",
    ".ex",
    ".exs",
    ".dart",
}
TEXT_EXT = (
    PROSE_EXT
    | CODE_EXT
    | {
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".tsv",
        ".html",
        ".xml",
        ".css",
        ".scss",
        ".proto",
        ".graphql",
        ".tf",
        ".dockerfile",
        ".env.example",
        ".pdf",
    }
)

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_CODE_BOUNDARY = re.compile(
    r"^(?:async\s+def|def|class|function|export|const|let|var|public|private|protected|internal|static|func|fn|"
    r"impl|struct|enum|interface|type|module|package|trait|object|@[\w.]+|#\s*region|CREATE\s|ALTER\s)\b",
    re.I,
)


@dataclass(slots=True)
class Chunk:
    text: str
    start_line: int
    end_line: int
    heading: str = ""


def approx_tokens(s: str) -> int:
    return max(1, len(s) // 4)


def chunk_document(path: Path, text: str, target_tokens: int = 450, overlap_tokens: int = 60) -> list[Chunk]:
    ext = path.suffix.lower()
    if ext in {".md", ".mdx", ".markdown"}:
        return _chunk_markdown(text, target_tokens)
    if ext in PROSE_EXT:
        return _pack(_paragraph_blocks(text.splitlines(), 1), target_tokens, "")
    if ext in CODE_EXT:
        return _chunk_code(text, target_tokens, overlap_tokens)
    return _line_windows(text.splitlines(), 1, target_tokens, overlap_tokens, "")


def _paragraph_blocks(lines: list[str], first_line: int) -> list[tuple[int, int, str]]:
    blocks: list[tuple[int, int, str]] = []
    start: int | None = None
    buf: list[str] = []
    in_fence = False
    for i, line in enumerate(lines, start=first_line):
        if line.strip().startswith("```"):
            in_fence = not in_fence
        if not line.strip() and not in_fence:
            if buf:
                blocks.append((start or i, i - 1, "\n".join(buf)))
                buf, start = [], None
            continue
        if start is None:
            start = i
        buf.append(line)
    if buf:
        blocks.append((start or first_line, first_line + len(lines) - 1, "\n".join(buf)))
    return blocks


def _pack(blocks: list[tuple[int, int, str]], target: int, heading: str) -> list[Chunk]:
    """Greedily pack consecutive blocks; split any block that is itself too big."""
    chunks: list[Chunk] = []
    cur: list[tuple[int, int, str]] = []
    size = 0
    for b in blocks:
        n = approx_tokens(b[2])
        if n > target * 1.5:
            if cur:
                chunks.append(_join(cur, heading))
                cur, size = [], 0
            lines = b[2].splitlines()
            chunks += _line_windows(lines, b[0], target, target // 8, heading)
            continue
        if cur and size + n > target:
            chunks.append(_join(cur, heading))
            cur, size = [], 0
        cur.append(b)
        size += n
    if cur:
        chunks.append(_join(cur, heading))
    return chunks


def _join(blocks: list[tuple[int, int, str]], heading: str) -> Chunk:
    return Chunk("\n\n".join(b[2] for b in blocks), blocks[0][0], blocks[-1][1], heading)


def _chunk_markdown(text: str, target: int) -> list[Chunk]:
    lines = text.splitlines()
    sections: list[tuple[int, int, list[str]]] = []  # (start_line, end_line, heading_path)
    path: list[str] = []
    start = 1
    in_fence = False
    for i, line in enumerate(lines, start=1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else _HEADING.match(line)
        if m:
            if i > start:
                sections.append((start, i - 1, list(path)))
            level = len(m.group(1))
            path = [*path[: level - 1], m.group(2).strip()]
            start = i
    sections.append((start, len(lines), list(path)))
    out: list[Chunk] = []
    for s, e, hp in sections:
        body = lines[s - 1 : e]
        if not any(x.strip() for x in body):
            continue
        out += _pack(_paragraph_blocks(body, s), target, " > ".join(hp))
    return out


def _chunk_code(text: str, target: int, overlap: int) -> list[Chunk]:
    lines = text.splitlines()
    blocks: list[tuple[int, int, str]] = []
    start = 1
    for i, line in enumerate(lines, start=1):
        if i > start and line and not line[0].isspace() and _CODE_BOUNDARY.match(line):
            # Attach decorators/comments directly above the definition to it.
            j = i - 1
            while j > start and lines[j - 2].strip().startswith(("@", "#", "//", "/*", "*")):
                j -= 1
            if j > start:
                blocks.append((start, j - 1, "\n".join(lines[start - 1 : j - 1])))
                start = j
    blocks.append((start, len(lines), "\n".join(lines[start - 1 :])))
    blocks = [b for b in blocks if b[2].strip()]
    chunks: list[Chunk] = []
    for c in _pack(blocks, target, ""):
        first = next((ln.strip() for ln in c.text.splitlines() if _CODE_BOUNDARY.match(ln.strip())), "")
        c.heading = first[:80]
        chunks.append(c)
    return chunks


def _line_windows(lines: list[str], first_line: int, target: int, overlap: int, heading: str) -> list[Chunk]:
    chunks: list[Chunk] = []
    i = 0
    while i < len(lines):
        size, j = 0, i
        while j < len(lines) and (size < target or j == i):
            size += approx_tokens(lines[j]) + 1
            j += 1
        text = "\n".join(lines[i:j])
        if text.strip():
            chunks.append(Chunk(text, first_line + i, first_line + j - 1, heading))
        if j >= len(lines):
            break
        back, k = 0, j
        while k > i + 1 and back < overlap:
            k -= 1
            back += approx_tokens(lines[k]) + 1
        i = max(k, i + 1)
    return chunks
