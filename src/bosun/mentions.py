"""``@path`` mentions in a prompt: attach files, images and directory listings (any frontend)."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bosun import textio
from bosun.config import DEFAULT_REDACT, Settings
from bosun.core.messages import Block, text_block
from bosun.paths import display_path, expand_user, is_within
from bosun.redact import Redactor, describe
from bosun.tools.base import FileTracker
from bosun.tools.fs import IMAGE_TYPES, workspace_roots
from bosun.tools.walk import looks_secret

# @path, or @"a path with spaces" (what the web UI inserts for such a file)
MENTION = re.compile(r"(?:^|(?<=\s))@(?:\"([^\"\n]{1,1000})\"|([^\s]+))")
MAX_BYTES = 400_000  # enough for the 100,000 characters attached, in any encoding
MAX_CHARS = 100_000


@dataclass(slots=True)
class Note:
    level: Literal["ok", "warn"]
    text: str


def expand_mentions(
    text: str,
    *,
    root: Path,
    cwd: Path,
    settings: Settings,
    files: FileTracker,
    checked: bool = False,
    redactor: Redactor | None = None,
) -> tuple[list[Block], list[Note]]:
    """The prompt's content blocks (attachments first, then ``text``) and one note per attachment.

    ``checked``: the text isn't the user's own (a project's prompt template), so its mentions attach
    only what read_file could read without asking. A path that can't be read is reported, never
    raised: one bad mention must not lose the whole prompt. ``redactor`` cleans attached text (the
    domain pack's redaction); the user's own words are sent as typed.
    """
    attached: list[Block] = []
    notes: list[Note] = []
    roots = workspace_roots(root, settings)
    for m in MENTION.finditer(text):
        raw = m.group(1) if m.group(1) is not None else m.group(2).rstrip(".,;:!?)")
        try:
            block, note = _attach(raw, root, cwd, settings, files, roots, checked)
        except (OSError, RuntimeError, ValueError) as e:  # unreadable, name too long, symlink loop...
            block, note = None, Note("warn", f"not attached: {raw} ({type(e).__name__})")
        if block is not None and redactor is not None and (kind := redactor.withholds(block)) is not None:
            block, note = (
                None,
                Note("warn", f"not attached: {raw} (the pack withholds {kind}s from the model)"),
            )
        elif block is not None and redactor is not None and block.get("type") == "text":
            cleaned, counts = redactor.text(block["text"])
            if counts:
                block = {**block, "text": cleaned}
                if note is not None:
                    note = Note(note.level, f"{note.text} · redacted {describe(counts)}")
        elif (
            block is not None
            and redactor
            and block.get("type") in ("image", "document")
            and set(redactor.names) - set(DEFAULT_REDACT)
        ):
            # sent as is (the pack keeps images): say so rather than imply the pack's redaction covered it.
            # (Not for the default credential patterns alone: every image would carry the note.)
            note = Note(
                "warn", f"{note.text if note else raw} · not redacted: images and PDFs can't be checked"
            )
        if block is not None:
            attached.append(block)
        if note is not None:
            notes.append(note)
    return [*attached, text_block(text)], notes


def _attach(
    raw: str,
    root: Path,
    cwd: Path,
    settings: Settings,
    files: FileTracker,
    roots: list[Path],
    checked: bool,
) -> tuple[Block | None, Note | None]:
    q = expand_user(raw)  # before joining: `@~/notes.md` is in the home directory
    if q is None:
        return None, None
    p = (q if q.is_absolute() else cwd / q).resolve()
    if not p.exists():
        return None, None  # a plain "@word", not a path
    rel = display_path(p, root)
    if checked and (
        (settings.permissions.protect_secrets and looks_secret(p)) or not any(is_within(p, r) for r in roots)
    ):
        return None, Note("warn", f"not attached: {rel} (outside the project, or a secret)")
    if p.is_dir():
        names = sorted(c.name + ("/" if c.is_dir() else "") for c in p.iterdir())[:300]
        listing = f'<directory path="{rel}">\n' + "\n".join(names) + "\n</directory>"
        return text_block(listing), Note("ok", f"listed {rel}/")
    if not p.is_file():
        return None, Note("warn", f"not attached: {rel} is not a regular file")
    if p.suffix.lower() in IMAGE_TYPES and p.stat().st_size < 5_000_000:
        data = base64.standard_b64encode(p.read_bytes()).decode()
        image = {
            "type": "image",
            "source": {"type": "base64", "media_type": IMAGE_TYPES[p.suffix.lower()], "data": data},
        }
        return image, Note("ok", f"attached image {rel}")
    with textio.open_regular(p) as f:
        if textio.looks_binary(f.read(8192)):
            return None, Note("warn", f"not attached: {rel} is a binary file")
    # Bounded read: a multi-gigabyte log must not be loaded to show 100,000 characters.
    content = textio.printable(textio.read_text(p, limit=MAX_BYTES).text)
    clipped = content[:MAX_CHARS]
    truncated = len(content) > len(clipped) or p.stat().st_size > MAX_BYTES
    block = text_block(
        f'<file path="{rel}">\n{clipped}\n</file>'
        + ("\n(file truncated at 100,000 characters)" if truncated else "")
    )
    if not truncated:
        files.record(p)  # counts as read: edits can follow immediately
    return block, Note("ok", f"attached {rel} ({clipped.count(chr(10)) + 1} lines)")
