"""File tools: read_file, write_file, edit_file, glob, grep."""

from __future__ import annotations

import asyncio
import base64
import difflib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from rein.core.permissions import Decision, PermissionCheck
from rein.paths import display_path, is_within
from rein.tools.base import Tool, ToolContext, ToolResult, error
from rein.tools.walk import SECRET_PATTERNS, glob_match, looks_secret, walk_files

MAX_LINES = 2000
MAX_LINE_CHARS = 2000
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def _allowed_roots(ctx: ToolContext) -> list[Path]:
    return [ctx.root, *(Path(d).expanduser().resolve() for d in ctx.settings.permissions.additional_dirs)]


def _inside_workspace(p: Path, ctx: ToolContext) -> bool:
    return any(is_within(p, r) for r in _allowed_roots(ctx))


def _read_check(p: Path, ctx: ToolContext, verb: str = "Read") -> PermissionCheck:
    if ctx.settings.permissions.protect_secrets and looks_secret(p):
        return PermissionCheck(
            Decision.ASK,
            subjects=[str(p)],
            title=f"{verb} sensitive file",
            detail=str(p),
            warning="This file may contain secrets.",
        )
    if _inside_workspace(p, ctx):
        return PermissionCheck(Decision.ALLOW, subjects=[str(p)])
    return PermissionCheck(
        Decision.ASK,
        subjects=[str(p)],
        title=f"{verb} outside the project",
        detail=str(p),
        suggest=f"{'read_file' if verb == 'Read' else 'grep'}({p.parent}/**)",
        warning="Outside the project directory.",
    )


def _is_binary(sample: bytes) -> bool:
    return b"\x00" in sample


def read_exact(p: Path) -> str:
    """Read text without newline translation, so CRLF files stay CRLF when edited."""
    with open(p, encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


def _numbered(lines: list[str], start: int) -> str:
    out = []
    for i, line in enumerate(lines, start=start):
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + " … [line truncated]"
        out.append(f"{i:>6}\t{line}")
    return "\n".join(out)


def _atomic_write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = p.stat().st_mode if p.exists() else None
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _diff(old: str, new: str, name: str, limit: int = 120) -> tuple[str, int, int]:
    lines = list(
        difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{name}", f"b/{name}", lineterm="", n=3)
    )
    added = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
    removed = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
    if len(lines) > limit:
        lines = [*lines[:limit], f"… ({len(lines) - limit} more diff lines)"]
    return "\n".join(lines), added, removed


# ---------------------------------------------------------------- read_file


class ReadFileInput(BaseModel):
    path: str = Field(description="File path, absolute or relative to the working directory.")
    offset: int | None = Field(None, description="1-based line to start from (for large files).")
    limit: int | None = Field(None, description=f"Maximum lines to return (default {MAX_LINES}).")


class ReadFile(Tool):
    name = "read_file"
    description = (
        "Read a text file and return it with line numbers (cat -n format), or view an image (png/jpg/gif/webp) "
        "or PDF. Call this before editing a file, and whenever you need a file's exact contents. For large files "
        "read the relevant range with offset/limit. Reading a directory lists its entries."
    )
    Input = ReadFileInput
    read_only = True
    rule_kind = "path"

    def permission(self, args: ReadFileInput, ctx: ToolContext) -> PermissionCheck:
        return _read_check(ctx.resolve(args.path), ctx)

    def label(self, args: ReadFileInput) -> str:
        rng = f":{args.offset}" if args.offset else ""
        return f"read_file({args.path}{rng})"

    async def run(self, args: ReadFileInput, ctx: ToolContext) -> ToolResult:
        p = ctx.resolve(args.path)
        if not p.exists():
            hint = ""
            if p.parent.is_dir():
                close = difflib.get_close_matches(p.name, [c.name for c in p.parent.iterdir()], n=3)
                hint = f" Did you mean: {', '.join(close)}?" if close else ""
            return error(f"File not found: {p}.{hint}")
        if p.is_dir():
            entries = sorted(p.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower()))
            listing = "\n".join(f"{c.name}/" if c.is_dir() else c.name for c in entries[:500])
            more = f"\n… {len(entries) - 500} more" if len(entries) > 500 else ""
            return ToolResult(
                f"{p} is a directory:\n{listing}{more}", summary=f"Listed {len(entries)} entries"
            )
        suffix = p.suffix.lower()
        if suffix in IMAGE_TYPES:
            data = p.read_bytes()
            if len(data) > MAX_IMAGE_BYTES:
                return error(f"Image is {len(data) / 1e6:.1f} MB; the limit is 5 MB.")
            ctx.files.record(p)
            return ToolResult(
                [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": IMAGE_TYPES[suffix],
                            "data": base64.standard_b64encode(data).decode(),
                        },
                    }
                ],
                summary=f"Read image ({len(data) // 1024} KB)",
            )
        if suffix == ".pdf":
            return await asyncio.to_thread(self._pdf, p)
        with open(p, "rb") as f:
            if _is_binary(f.read(8192)):
                return error(f"{p.name} looks like a binary file; not reading it as text.")
        text = await asyncio.to_thread(p.read_text, "utf-8", "replace")
        ctx.files.record(p)
        lines = text.splitlines()
        start = max(1, args.offset or 1)
        limit = args.limit or MAX_LINES
        chunk = lines[start - 1 : start - 1 + limit]
        if not lines:
            return ToolResult(f"(File {p.name} is empty.)", summary="Read 0 lines")
        if not chunk:
            return error(f"offset {start} is past the end of the file ({len(lines)} lines).")
        body = _numbered(chunk, start)
        end = start + len(chunk) - 1
        if end < len(lines) or start > 1:
            body += (
                f"\n\n[Showing lines {start}-{end} of {len(lines)}. Use offset/limit to read other parts.]"
            )
        return ToolResult(body, summary=f"Read {len(chunk)} line{'s' if len(chunk) != 1 else ''}")

    def _pdf(self, p: Path) -> ToolResult:
        try:
            from pypdf import PdfReader
        except ImportError:
            return error("Reading PDFs needs the optional dependency: pip install 'rein-agent[pdf]'")
        reader = PdfReader(str(p))
        pages = [
            f"--- page {i + 1} ---\n{(pg.extract_text() or '').strip()}"
            for i, pg in enumerate(reader.pages[:100])
        ]
        return ToolResult("\n\n".join(pages), summary=f"Read PDF ({len(reader.pages)} pages)")


# ---------------------------------------------------------------- write/edit


class WriteFileInput(BaseModel):
    path: str = Field(description="File path, absolute or relative to the working directory.")
    content: str = Field(description="The complete new contents of the file.")


def _edit_check(p: Path, ctx: ToolContext, title: str, display: dict | None, detail: str) -> PermissionCheck:
    if not _inside_workspace(p, ctx):
        return PermissionCheck(
            Decision.ASK,
            subjects=[str(p)],
            title=title,
            detail=detail,
            display=display,
            warning="Outside the project directory.",
        )
    if ctx.settings.permissions.protect_secrets and looks_secret(p):
        return PermissionCheck(
            Decision.ASK,
            subjects=[str(p)],
            title=title,
            detail=detail,
            display=display,
            warning="This file may contain secrets.",
        )
    return PermissionCheck(
        Decision.ASK,
        subjects=[str(p)],
        title=title,
        detail=detail,
        display=display,
        suggest="mode:accept-edits",
    )


class WriteFile(Tool):
    name = "write_file"
    description = (
        "Create a new file, or completely replace an existing one, with the given content. Prefer edit_file for "
        "changing part of an existing file. An existing file must have been read with read_file first."
    )
    Input = WriteFileInput
    rule_kind = "path"
    edits_files = True

    def permission(self, args: WriteFileInput, ctx: ToolContext) -> PermissionCheck:
        p = ctx.resolve(args.path)
        old = read_exact(p) if p.is_file() else ""
        if p.is_file() and ctx.files.check_fresh(p):
            return PermissionCheck(Decision.ALLOW)  # will fail the freshness check without side effects
        diff, a, r = _diff(old, args.content, display_path(p, ctx.root))
        verb = "Overwrite" if p.exists() else "Create"
        return _edit_check(
            p, ctx, f"{verb} {display_path(p, ctx.root)}", {"kind": "diff", "diff": diff}, f"+{a} -{r}"
        )

    def label(self, args: WriteFileInput) -> str:
        return f"write_file({args.path})"

    async def run(self, args: WriteFileInput, ctx: ToolContext) -> ToolResult:
        p = ctx.resolve(args.path)
        if p.is_dir():
            return error(f"{p} is a directory.")
        old = ""
        if p.exists():
            if msg := ctx.files.check_fresh(p):
                return error(msg)
            old = read_exact(p)
        await asyncio.to_thread(_atomic_write, p, args.content)
        ctx.files.record(p)
        rel = display_path(p, ctx.root)
        diff, a, r = _diff(old, args.content, rel)
        n = args.content.count("\n") + (0 if args.content.endswith("\n") or not args.content else 1)
        summary = f"Updated {rel} (+{a} -{r})" if old else f"Created {rel} ({n} lines)"
        return ToolResult(f"{summary}.", summary=summary, display={"kind": "diff", "diff": diff})


class EditFileInput(BaseModel):
    path: str = Field(description="File path, absolute or relative to the working directory.")
    old_string: str = Field(
        description="Exact text to replace, including whitespace and indentation. Empty string "
        "creates a new file containing new_string."
    )
    new_string: str = Field(description="Replacement text (must differ from old_string).")
    replace_all: bool = Field(
        False, description="Replace every occurrence instead of requiring a unique match."
    )


class EditFile(Tool):
    name = "edit_file"
    description = (
        "Replace an exact string in a file. old_string must match the file exactly (copy it from read_file output "
        "without the line-number prefix) and must be unique unless replace_all is true; include a few surrounding "
        "lines to make it unique. The file must have been read with read_file first. Use this for all partial "
        "changes to existing files."
    )
    Input = EditFileInput
    rule_kind = "path"
    edits_files = True

    def _apply(self, args: EditFileInput, p: Path) -> tuple[str, str, int] | str:
        """(old_text, new_text, offset of the first change) or an error message."""
        if args.old_string == args.new_string:
            return "old_string and new_string are identical; nothing to change."
        if not p.exists():
            return ("", args.new_string, 0) if args.old_string == "" else f"File not found: {p}"
        text = read_exact(p)
        old, new = args.old_string, args.new_string
        if old == "":
            return "old_string is empty but the file exists; provide the exact text to replace."
        count = text.count(old)
        if count == 0 and "\r\n" in text and "\r\n" not in old:  # CRLF file, LF arguments
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
            count = text.count(old)
        if count == 0:
            return _not_found_hint(text, args.old_string, p.name)
        if count > 1 and not args.replace_all:
            return (
                f"old_string occurs {count} times in {p.name}. Include more surrounding context to make it "
                "unique, or set replace_all to true to change every occurrence."
            )
        new_text = text.replace(old, new) if args.replace_all else text.replace(old, new, 1)
        return text, new_text, text.find(old)

    def permission(self, args: EditFileInput, ctx: ToolContext) -> PermissionCheck:
        p = ctx.resolve(args.path)
        if p.exists() and ctx.files.check_fresh(p):
            return PermissionCheck(Decision.ALLOW)  # fails in run() without touching the file
        res = self._apply(args, p)
        if isinstance(res, str):
            return PermissionCheck(Decision.ALLOW)  # the edit can't apply; let run() report why
        diff, a, r = _diff(res[0], res[1], display_path(p, ctx.root))
        return _edit_check(
            p, ctx, f"Edit {display_path(p, ctx.root)}", {"kind": "diff", "diff": diff}, f"+{a} -{r}"
        )

    def label(self, args: EditFileInput) -> str:
        return f"edit_file({args.path})"

    async def run(self, args: EditFileInput, ctx: ToolContext) -> ToolResult:
        p = ctx.resolve(args.path)
        if p.exists() and (msg := ctx.files.check_fresh(p)):
            return error(msg)
        res = self._apply(args, p)
        if isinstance(res, str):
            return error(res, summary="edit failed")
        old_text, new_text, start = res
        await asyncio.to_thread(_atomic_write, p, new_text)
        ctx.files.record(p)
        rel = display_path(p, ctx.root)
        diff, a, r = _diff(old_text, new_text, rel)
        # Show the edited region with line numbers so the model can verify it. The text before
        # the first replacement is unchanged, so its offset is valid in the new text too.
        first = new_text.count("\n", 0, start) + 1
        lines = new_text.splitlines()
        lo, hi = max(1, first - 3), min(len(lines), first + args.new_string.count("\n") + 3)
        snippet = _numbered(lines[lo - 1 : hi], lo)
        created = not old_text
        summary = f"Created {rel}" if created else f"Updated {rel} (+{a} -{r})"
        return ToolResult(
            f"{summary}. Edited region:\n{snippet}", summary=summary, display={"kind": "diff", "diff": diff}
        )


def _not_found_hint(text: str, old: str, name: str) -> str:
    msg = f"old_string was not found in {name}."
    norm = lambda s: re.sub(r"\s+", " ", s).strip()  # noqa: E731
    if norm(old) and norm(old) in norm(text):
        return (
            msg + " A whitespace-insensitive match exists: check indentation, tabs vs spaces and line breaks."
        )
    first = next((ln.strip() for ln in old.splitlines() if ln.strip()), "")
    lines = text.splitlines()
    stripped = [ln.strip() for ln in lines]
    if first in stripped:  # usually an indentation mismatch
        best: list[str] = [first]
    else:
        best = difflib.get_close_matches(first, stripped, n=1, cutoff=0.6)
    if best:
        i = stripped.index(best[0])
        snippet = _numbered(lines[max(0, i - 2) : i + 3], max(1, i - 1))
        msg += f" The closest line is {i + 1}:\n{snippet}\nRe-read the file and copy the text exactly."
    else:
        msg += " Re-read the file; it may have changed."
    return msg


# ---------------------------------------------------------------- glob / grep


class GlobInput(BaseModel):
    pattern: str = Field(description='Glob pattern such as "**/*.py" or "src/**/test_*.ts".')
    path: str | None = Field(None, description="Directory to search (default: working directory).")


class Glob(Tool):
    name = "glob"
    description = (
        "Find files by name pattern (supports **, *, ?, [abc], {a,b}). Respects .gitignore. Returns paths sorted "
        "by modification time, newest first. Use this to locate files before reading them."
    )
    Input = GlobInput
    read_only = True
    rule_kind = "path"

    def permission(self, args: GlobInput, ctx: ToolContext) -> PermissionCheck:
        return _read_check(ctx.resolve(args.path or "."), ctx, verb="Search")

    def label(self, args: GlobInput) -> str:
        return f"glob({args.pattern}{', ' + args.path if args.path else ''})"

    async def run(self, args: GlobInput, ctx: ToolContext) -> ToolResult:
        base = ctx.resolve(args.path or ".")
        if not base.is_dir():
            return error(f"Not a directory: {base}")
        pattern = args.pattern.removeprefix("./")

        def search() -> list[Path]:
            hits = [p for p in walk_files(base) if glob_match(pattern, p.relative_to(base).as_posix())]
            hits.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
            return hits

        hits = await asyncio.to_thread(search)
        if not hits:
            return ToolResult(
                f"No files match {args.pattern!r} under {display_path(base, ctx.root)}.", summary="No matches"
            )
        shown = hits[:250]
        body = "\n".join(display_path(p, ctx.root) for p in shown)
        if len(hits) > len(shown):
            body += f"\n… {len(hits) - len(shown)} more (narrow the pattern)"
        return ToolResult(body, summary=f"Found {len(hits)} file{'s' if len(hits) != 1 else ''}")


class GrepInput(BaseModel):
    pattern: str = Field(description="Regular expression to search for (Rust/ripgrep syntax).")
    path: str | None = Field(None, description="File or directory to search (default: working directory).")
    glob: str | None = Field(
        None, description='Only search files matching this glob, e.g. "*.py" or "src/**/*.ts".'
    )
    output_mode: Literal["files_with_matches", "content", "count"] = Field(
        "files_with_matches", description="files_with_matches (default), content (matching lines), or count."
    )
    case_insensitive: bool = False
    context_lines: int = Field(0, description="Lines of context around each match (content mode).")
    max_results: int = Field(200, description="Cap on returned lines/files.")


class Grep(Tool):
    name = "grep"
    description = (
        "Search file contents with a regular expression (ripgrep). Respects .gitignore. Use output_mode=content "
        "with context_lines to see matches in place; files_with_matches to find where something is defined or used."
    )
    Input = GrepInput
    read_only = True
    rule_kind = "path"

    def permission(self, args: GrepInput, ctx: ToolContext) -> PermissionCheck:
        return _read_check(ctx.resolve(args.path or "."), ctx, verb="Search")

    def label(self, args: GrepInput) -> str:
        where = f", {args.glob}" if args.glob else (f", {args.path}" if args.path else "")
        return f"grep({args.pattern}{where})"

    async def run(self, args: GrepInput, ctx: ToolContext) -> ToolResult:
        base = ctx.resolve(args.path or ".")
        if not base.exists():
            return error(f"Path not found: {base}")
        try:
            re.compile(args.pattern)
        except re.error as e:
            # ripgrep syntax is close to Python's; reject clearly broken patterns early.
            if shutil.which("rg") is None:
                return error(f"Invalid regular expression: {e}")
        lines = await (
            self._rg(args, base, ctx) if shutil.which("rg") else asyncio.to_thread(self._py, args, base, ctx)
        )
        if isinstance(lines, ToolResult):
            return lines
        if not lines:
            return ToolResult(f"No matches for {args.pattern!r}.", summary="No matches")
        cap = max(1, args.max_results)
        body = "\n".join(lines[:cap])
        if len(lines) > cap:
            body += f"\n… {len(lines) - cap} more (refine the pattern or path)"
        unit = {"files_with_matches": "file", "content": "line", "count": "file"}[args.output_mode]
        return ToolResult(body, summary=f"Found {len(lines)} {unit}{'s' if len(lines) != 1 else ''}")

    async def _rg(self, args: GrepInput, base: Path, ctx: ToolContext) -> list[str] | ToolResult:
        cmd = ["rg", "--color=never", "--no-messages", "--hidden", "--glob", "!.git"]
        if ctx.settings.permissions.protect_secrets and not base.is_file():
            for pat in SECRET_PATTERNS:  # --hidden would otherwise search .env and keys
                cmd += ["--glob", f"!{pat}"]
            for d in (".ssh", ".aws", ".gnupg"):
                cmd += ["--glob", f"!{d}/"]
        if args.case_insensitive:
            cmd.append("-i")
        if args.glob:
            cmd += ["--glob", args.glob]
        if args.output_mode == "files_with_matches":
            cmd += ["-l", "--sortr", "modified"]
        elif args.output_mode == "count":
            cmd.append("-c")
        else:
            cmd += ["-n", "--no-heading", "--max-columns", "400"]
            if args.context_lines:
                cmd += ["-C", str(min(args.context_lines, 20))]
        cmd += ["-e", args.pattern, str(base)]
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=ctx.cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return error("grep timed out after 60s; narrow the path or pattern.")
        if proc.returncode == 2 and err:
            return error(f"ripgrep error: {err.decode(errors='replace').strip()[:500]}")
        root = str(ctx.root) + os.sep
        return [ln.replace(root, "", 1) for ln in out.decode(errors="replace").splitlines()]

    def _py(self, args: GrepInput, base: Path, ctx: ToolContext) -> list[str] | ToolResult:
        try:
            rx = re.compile(args.pattern, re.IGNORECASE if args.case_insensitive else 0)
        except re.error as e:
            return error(f"Invalid regular expression: {e}")
        if base.is_file():
            files = [base]
        else:
            skip = ctx.settings.permissions.protect_secrets
            files = [f for f in walk_files(base) if not (skip and looks_secret(f))]
        out: list[str] = []
        for f in files:
            if args.glob and not glob_match(
                args.glob, f.relative_to(base).as_posix() if f != base else f.name, basename_anywhere=True
            ):
                continue
            try:
                with open(f, "rb") as fh:
                    if _is_binary(fh.read(4096)):
                        continue
                text = f.read_text("utf-8", "replace").splitlines()
            except OSError:
                continue
            hits = [i for i, ln in enumerate(text) if rx.search(ln)]
            if not hits:
                continue
            rel = display_path(f, ctx.root)
            if args.output_mode == "files_with_matches":
                out.append(rel)
            elif args.output_mode == "count":
                out.append(f"{rel}:{len(hits)}")
            else:
                c = min(args.context_lines, 20)
                shown: set[int] = set()
                for i in hits:
                    for j in range(max(0, i - c), min(len(text), i + c + 1)):
                        if j not in shown:
                            shown.add(j)
                            sep = ":" if j == i or j in hits else "-"
                            out.append(f"{rel}{sep}{j + 1}{sep}{text[j][:400]}")
            if len(out) > args.max_results * 4:
                break
        return out
