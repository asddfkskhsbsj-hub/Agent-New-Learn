"""File tools: read_file, write_file, edit_file, glob, grep."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import difflib
import os
import re
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from bosun import textio
from bosun.core.permissions import Decision, PermissionCheck
from bosun.paths import display_path, expand_user, is_within
from bosun.procutil import which
from bosun.tools.base import Tool, ToolContext, ToolResult, error
from bosun.tools.walk import SECRET_DIRS, SECRET_PATTERNS, glob_match, looks_secret, walk_files, windows_names

if TYPE_CHECKING:
    from bosun.config import Settings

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
STREAM_LINE_CHARS = 64 * 1024  # a streamed line longer than this is cut (a minified file, a dump)
# Files up to this size are read whole; larger ones are streamed line by line (offset/limit).
WHOLE_READ_BYTES = 16 * 1024 * 1024
GREP_PY_MAX_FILE_BYTES = 8 * 1024 * 1024  # the Python fallback skips bigger files (logs, dumps)
GREP_TIMEOUT_S = 60.0
# Writing these can run code or change bosun's own permissions (git config such as core.fsmonitor
# runs programs on `git status`; .bosun/ holds config, hooks and grants; .mcp.json starts servers).
# Edits to them always ask, even in accept-edits mode.
PROTECTED_DIRS = {".git", ".bosun"}
PROTECTED_FILES = {".mcp.json"}


def find_rg(root: Path) -> str | None:
    """ripgrep, never one shipped in the project. On Windows only a real executable: Python runs a
    .cmd/.bat shim through cmd.exe, which would parse the (model-written) search pattern."""
    rg = which("rg", exclude=[root])
    if rg and os.name == "nt" and rg.lower().endswith((".bat", ".cmd")):
        return None
    return rg


def workspace_roots(root: Path, settings: Settings) -> list[Path]:
    """The project and ``permissions.additional_dirs``: where file tools may read without asking."""
    roots = [root]
    for d in settings.permissions.additional_dirs:
        if (p := expand_user(d)) is not None:
            roots.append(p.resolve())
    return roots


def allowed_roots(ctx: ToolContext) -> list[Path]:
    return workspace_roots(ctx.root, ctx.settings)


_allowed_roots = allowed_roots


def _inside_workspace(p: Path, ctx: ToolContext) -> bool:
    return any(is_within(p, r) for r in _allowed_roots(ctx))


def _read_check(p: Path, ctx: ToolContext, verb: str = "Read", tool: str = "read_file") -> PermissionCheck:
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
        suggest=f"{tool}({(p if p.is_dir() else p.parent).as_posix()}/**)",
        warning="Outside the project directory.",
    )


def _is_binary(sample: bytes) -> bool:
    return textio.looks_binary(sample)


def read_decoded(p: Path) -> textio.Decoded:
    """A file's text in its own encoding, without newline translation (CRLF files stay CRLF)."""
    return textio.read_text(p)


def read_exact(p: Path) -> str:
    """Read text without newline translation, so CRLF files stay CRLF when edited."""
    return textio.printable(read_decoded(p).text)


def _numbered(lines: list[str], start: int) -> str:
    out = []
    for i, line in enumerate(lines, start=start):
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + " … [line truncated]"
        out.append(f"{i:>6}\t{line}")
    return "\n".join(out)


def _read_umask() -> int:
    if os.name == "nt":
        return 0
    old = os.umask(0)  # reading the umask means setting it: done once, at import, before any threads
    os.umask(old)
    return old


_UMASK = _read_umask()


def _write_problem(p: Path) -> str | None:
    """Why ``p`` can't be replaced (None: it can, or it doesn't exist yet)."""
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"Can't access {p}: {e}"
    if not stat.S_ISREG(st.st_mode):
        return f"{p} is not a regular file (a FIFO, device or socket); not writing it."
    if not st.st_mode & stat.S_IWUSR:
        return f"{p} is read-only. If it should change, make it writable first (chmod u+w / attrib -r)."
    return None


def _windows_owner_only(path: str) -> None:
    """Give ``path`` exactly this protected DACL: full control for the current user and SYSTEM, and
    nothing else (no inherited entries, none of the explicit ones the folder or Python put there).

    On Windows ``os.chmod`` only toggles the read-only flag, and a file otherwise inherits its folder's
    ACL (outside the profile often ``Authenticated Users: Modify``). The user's SID comes from
    whoami.exe, taken from System32 by absolute path (never PATH or the project). Raises OSError when
    the DACL can't be set.
    """
    import ctypes
    import subprocess

    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    try:
        who = subprocess.run(
            [str(system32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        raise OSError(f"could not restrict {path} to its owner: {e}") from e
    sid = who.stdout.strip().rsplit(",", 1)[-1].strip().strip('"')
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise OSError(
            f"could not restrict {path} to its owner: unexpected whoami output {who.stdout[:100]!r}"
        )
    # (WinDLL and get_last_error exist only on Windows, so the type stubs of other platforms lack them)
    windll = getattr(ctypes, "WinDLL")  # noqa: B009
    last_error = getattr(ctypes, "get_last_error")  # noqa: B009
    advapi32 = windll("advapi32", use_last_error=True)
    kernel32 = windll("kernel32", use_last_error=True)
    vp, u32, i32 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p,
        u32,
        ctypes.POINTER(vp),
        vp,
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = i32
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        vp,
        ctypes.POINTER(i32),
        ctypes.POINTER(vp),
        ctypes.POINTER(i32),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = i32
    advapi32.SetNamedSecurityInfoW.argtypes = [ctypes.c_wchar_p, i32, u32, vp, vp, vp, vp]
    advapi32.SetNamedSecurityInfoW.restype = u32
    kernel32.LocalFree.argtypes = [vp]
    kernel32.LocalFree.restype = vp
    sd = vp()
    # P: protected (no inheritance); FA: file all access; SY: LocalSystem.
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)", 1, ctypes.byref(sd), None
    ):
        raise OSError(f"could not restrict {path} to its owner: error {last_error()}")
    try:
        present, defaulted, dacl = i32(), i32(), vp()
        if not advapi32.GetSecurityDescriptorDacl(
            sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ):
            raise OSError(f"could not restrict {path} to its owner: error {last_error()}")
        dacl_info, protected = 0x4, 0x80000000  # DACL_SECURITY_INFORMATION | PROTECTED_DACL_...
        rc = advapi32.SetNamedSecurityInfoW(
            path, 1, dacl_info | protected, None, None, dacl, None
        )  # SE_FILE_OBJECT
        if rc != 0:
            raise OSError(f"could not restrict {path} to its owner: error {rc}")
    finally:
        kernel32.LocalFree(sd)


def _atomic_write(p: Path, data: str | bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    # Existing files keep their mode; new ones get the usual 0666 & ~umask (mkstemp would make them 0600).
    # A new credentials file (.env, a key, credentials.json) is owner-only, as ssh and cloud CLIs expect.
    secret = looks_secret(p)
    mode = p.stat().st_mode if p.exists() else (0o600 if secret else 0o666) & ~_UMASK
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            if secret and os.name == "nt":
                # Before any content is written; the replace below carries this DACL over to the file
                # (which also keeps an existing credentials file from falling back to its folder's ACL).
                _windows_owner_only(tmp)
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.chmod(tmp, stat.S_IREAD | stat.S_IWRITE)  # Windows can't delete a read-only file
            Path(tmp).unlink(missing_ok=True)
        raise


def _diff(old: str, new: str, name: str, limit: int = 120) -> tuple[str, int, int]:
    old, new = textio.printable(old), textio.printable(new)  # undecodable bytes: show U+FFFD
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
        if not p.is_file():
            return error(f"{p} is not a regular file (a FIFO, device or socket); not reading it.")
        suffix = p.suffix.lower()
        if suffix in IMAGE_TYPES:
            size = p.stat().st_size
            if size > MAX_IMAGE_BYTES:
                return error(f"Image is {size / 1e6:.1f} MB; the limit is 5 MB.")
            data = p.read_bytes()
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
        with textio.open_regular(p) as f:
            if _is_binary(f.read(8192)):
                return error(f"{p.name} looks like a binary file; not reading it as text.")
        start = max(1, args.offset or 1)
        limit = max(1, args.limit or MAX_LINES)
        size = p.stat().st_size
        total: int | None
        if size <= WHOLE_READ_BYTES:
            dec = await asyncio.to_thread(read_decoded, p)
            lines = textio.printable(dec.text).splitlines()
            total, chunk = len(lines), lines[start - 1 : start - 1 + limit]
        else:  # stream: never hold a multi-gigabyte log in memory
            dec, chunk, total = await asyncio.to_thread(_stream_lines, p, start, limit)
        ctx.files.record(p)
        if total == 0:
            return ToolResult(f"(File {p.name} is empty.)", summary="Read 0 lines")
        if not chunk:
            where = f"({total} lines)" if total is not None else ""
            return error(f"offset {start} is past the end of the file {where}".rstrip() + ".")
        body = _numbered(chunk, start)
        end = start + len(chunk) - 1
        if total is None:
            body += (
                f"\n\n[Showing lines {start}-{end} of a large file ({size / 1e6:,.0f} MB). "
                "Use offset/limit to read other parts.]"
            )
        elif end < total or start > 1:
            body += f"\n\n[Showing lines {start}-{end} of {total}. Use offset/limit to read other parts.]"
        if not dec.exact or dec.encoding not in ("utf-8", "ascii"):
            body += f"\n[File encoding: {dec.label}. " + (
                "Edits keep this encoding.]"
                if dec.exact
                else "Undecodable bytes are shown as \ufffd; only ASCII-only edits are possible.]"
            )
        return ToolResult(body, summary=f"Read {len(chunk)} line{'s' if len(chunk) != 1 else ''}")

    def _pdf(self, p: Path) -> ToolResult:
        try:
            from pypdf import PdfReader
        except ImportError:
            return error("Reading PDFs needs the optional dependency: pip install 'bosun-agent[pdf]'")
        reader = PdfReader(str(p))
        pages = [
            f"--- page {i + 1} ---\n{(pg.extract_text() or '').strip()}"
            for i, pg in enumerate(reader.pages[:100])
        ]
        return ToolResult("\n\n".join(pages), summary=f"Read PDF ({len(reader.pages)} pages)")


def _stream_lines(p: Path, start: int, limit: int) -> tuple[textio.Decoded, list[str], int | None]:
    """Lines ``start``..``start+limit-1`` of a large file; the total is None when not read to the end."""
    sample = textio.read_text(p, limit=64 * 1024)
    enc = textio.stream_codec(sample) if sample.exact else "utf-8"
    chunk: list[str] = []
    n = 0
    with open(p, encoding=enc, errors="replace", newline="") as f:
        while line := f.readline(STREAM_LINE_CHARS):
            if not line.endswith(("\n", "\r")) and len(line) == STREAM_LINE_CHARS:
                while (rest := f.readline(STREAM_LINE_CHARS)) and not rest.endswith(("\n", "\r")):
                    pass  # skip the rest of an over-long line instead of holding it in memory
                line += " … [line truncated]"
            n += 1
            if n < start:
                continue
            if len(chunk) >= limit:
                return sample, chunk, None
            chunk.append(line.rstrip("\r\n"))
    return sample, chunk, n


# ---------------------------------------------------------------- write/edit


class WriteFileInput(BaseModel):
    path: str = Field(description="File path, absolute or relative to the working directory.")
    content: str = Field(description="The complete new contents of the file.")


def is_protected(p: Path, ctx: ToolContext) -> bool:
    """Inside git internals or bosun's own configuration (see PROTECTED_DIRS)."""
    for r in allowed_roots(ctx):
        try:
            # every spelling Windows opens as the same file: `.mcp.json.`, `.bosun ` and `.git::$DATA` too
            parts = [windows_names(x) for x in p.resolve().relative_to(r.resolve()).parts]
        except ValueError:
            continue
        if any(names & PROTECTED_DIRS for names in parts) or (parts and parts[-1] & PROTECTED_FILES):
            return True
    return False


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
    if is_protected(p, ctx):
        return PermissionCheck(
            Decision.ASK,
            subjects=[str(p)],
            title=title,
            detail=detail,
            display=display,
            warning="Changes git internals or bosun's configuration (hooks, permissions, MCP servers), "
            "which can make programs run later.",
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
        if (p.is_file() and ctx.files.check_fresh(p)) or (p.exists() and _write_problem(p)):
            return PermissionCheck(Decision.ALLOW)  # run() refuses it without side effects
        old = read_exact(p) if p.is_file() else ""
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
        if problem := _write_problem(p):
            return error(problem, summary="write failed")
        old, data = "", args.content.encode("utf-8")
        if p.exists():
            if msg := ctx.files.check_fresh(p):
                return error(msg)
            dec = read_decoded(p)
            old = textio.printable(dec.text)
            encoded = _encode_like(args.content, dec, p.name, whole_file=True)
            if isinstance(encoded, str):
                return error(encoded, summary="write failed")
            data = encoded
        await asyncio.to_thread(_atomic_write, p, data)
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

    def _apply(self, args: EditFileInput, p: Path) -> tuple[str, str, int, bytes] | str:
        """(old_text, new_text, offset of the first change, bytes to write) or an error message."""
        if args.old_string == args.new_string:
            return "old_string and new_string are identical; nothing to change."
        if not p.exists():
            if args.old_string != "":
                return f"File not found: {p}"
            return "", args.new_string, 0, args.new_string.encode("utf-8")
        if problem := _write_problem(p):
            return problem
        raw = p.read_bytes()
        dec = textio.decode(raw)
        text = dec.text
        old, new = args.old_string, args.new_string
        if old == "":
            return "old_string is empty but the file exists; provide the exact text to replace."
        if not dec.exact and not (old.isascii() and new.isascii()):
            return (
                f"{p.name} is not valid UTF-8 (nor in the system's legacy encoding), so edit_file can only "
                "make ASCII-only changes to it: non-ASCII text can't be matched or written without "
                "corrupting the file. Use a script that edits the raw bytes instead."
            )
        count = text.count(old)
        if count == 0 and "\r\n" in text and "\r\n" not in old:  # CRLF file, LF arguments
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
            count = text.count(old)
        if count == 0:
            return _not_found_hint(textio.printable(text), args.old_string, p.name)
        if count > 1 and not args.replace_all:
            return (
                f"old_string occurs {count} times in {p.name}. Include more surrounding context to make it "
                "unique, or set replace_all to true to change every occurrence."
            )
        new_text = text.replace(old, new) if args.replace_all else text.replace(old, new, 1)
        if dec.roundtrip:
            encoded = _encode_like(new_text, dec, p.name)
        else:  # re-encoding would rewrite bytes outside the edit: replace only the matched bytes
            encoded = _splice(raw, text, old, new, dec, args.replace_all, p.name)
        if isinstance(encoded, str):
            return encoded
        return text, new_text, text.find(old), encoded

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
        old_text, new_text, start, data = res
        await asyncio.to_thread(_atomic_write, p, data)
        ctx.files.record(p)
        rel = display_path(p, ctx.root)
        diff, a, r = _diff(old_text, new_text, rel)
        # Show the edited region with line numbers so the model can verify it. The text before
        # the first replacement is unchanged, so its offset is valid in the new text too.
        first = new_text.count("\n", 0, start) + 1
        lines = textio.printable(new_text).splitlines()
        lo, hi = max(1, first - 3), min(len(lines), first + args.new_string.count("\n") + 3)
        snippet = _numbered(lines[lo - 1 : hi], lo)
        created = not old_text
        summary = f"Created {rel}" if created else f"Updated {rel} (+{a} -{r})"
        return ToolResult(
            f"{summary}. Edited region:\n{snippet}", summary=summary, display={"kind": "diff", "diff": diff}
        )


def _splice(
    raw: bytes, text: str, old: str, new: str, like: textio.Decoded, replace_all: bool, name: str
) -> bytes | str:
    """Replace ``old`` by ``new`` in the file's bytes, leaving every other byte as it was.

    For codecs with duplicate codes (cp932's NEC and IBM extensions) every character still encodes
    to as many bytes as it was read from, so byte offsets follow from the text; each match is
    checked against the original bytes before it is replaced.
    """
    enc = like.encoding
    try:
        new_b = new.encode(enc)
    except UnicodeEncodeError as e:
        return (
            f"{name} is encoded as {enc}, which can't represent {new[e.start : e.end]!r} in the new text. Use "
            f"characters {enc} supports, or convert the file to UTF-8 first."
        )
    out: list[bytes] = []
    pos, t, b = text.find(old), 0, len(like.bom)
    last = 0
    while pos != -1:
        b += len(text[t:pos].encode(enc))
        size = len(old.encode(enc))
        if raw[b : b + size].decode(enc, "replace") != old:
            return f"{name}: can't map this edit onto the file's {enc} bytes exactly; edit it with a script."
        out += [raw[last:b], new_b]
        b += size
        t, last = pos + len(old), b
        pos = text.find(old, t) if replace_all else -1
    out.append(raw[last:])
    return b"".join(out)


def _encode_like(text: str, like: textio.Decoded, name: str, *, whole_file: bool = False) -> bytes | str:
    """``text`` encoded the way the existing file is, or an error message (never a lossy write)."""
    if not like.exact and whole_file and "\ufffd" in text:
        return (
            f"{name} is not valid UTF-8, and the new content contains U+FFFD replacement characters (how "
            "read_file shows undecodable bytes). Writing them would destroy the original bytes. Edit the "
            "file with ASCII-only edit_file changes, or convert it with a script."
        )
    if not like.exact and whole_file:
        return text.encode("utf-8")  # a complete rewrite in valid text: plain UTF-8
    try:
        return textio.encode(text, like)
    except UnicodeEncodeError as e:
        bad = text[e.start : e.end]
        return (
            f"{name} is encoded as {like.encoding}, which can't represent {bad!r} in the new text. Use "
            f"characters {like.encoding} supports, or convert the file to UTF-8 first."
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
        return _read_check(ctx.resolve(args.path or "."), ctx, verb="Search", tool=self.name)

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
        return _read_check(ctx.resolve(args.path or "."), ctx, verb="Search", tool=self.name)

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
            if find_rg(ctx.root) is None:
                return error(f"Invalid regular expression: {e}")
        cap = max(1, args.max_results)
        if rg := find_rg(ctx.root):
            res = await self._rg(args, base, ctx, keep=cap * 4, rg=rg)
        else:
            stop = threading.Event()  # the thread can't be cancelled; tell it to stop instead
            try:
                res = await asyncio.to_thread(self._py, args, base, ctx, stop)
            finally:
                stop.set()
        if isinstance(res, ToolResult):
            return res
        lines, stopped = res
        if not lines:
            note = " (the search stopped early; narrow the path)" if stopped else ""
            return ToolResult(f"No matches for {args.pattern!r}{note}.", summary="No matches")
        body = "\n".join(lines[:cap])
        if len(lines) > cap or stopped:
            more = f"{len(lines) - cap} more" if len(lines) > cap else "possibly more"
            body += f"\n… {more}{' (search stopped early)' if stopped else ''} (refine the pattern or path)"
        unit = {"files_with_matches": "file", "content": "line", "count": "file"}[args.output_mode]
        plus = "+" if stopped else ""
        return ToolResult(body, summary=f"Found {len(lines)}{plus} {unit}{'s' if len(lines) != 1 else ''}")

    async def _rg(
        self, args: GrepInput, base: Path, ctx: ToolContext, keep: int, rg: str = "rg"
    ) -> tuple[list[str], bool] | ToolResult:
        cmd = [rg, "--color=never", "--no-messages", "--no-config", "--hidden"]
        if os.name == "nt":
            cmd += ["--path-separator", "/"]  # the spelling display_path uses everywhere
        if args.glob:
            cmd += ["--glob", args.glob]
        # Exclusions come after the user's glob: in ripgrep the later glob wins, so `glob=".env"`
        # can't re-include what they exclude. Case-insensitive, like the file systems on Windows/macOS.
        cmd += ["--glob", "!.git", "--glob", "!.bosun/"]
        if ctx.settings.permissions.protect_secrets and not base.is_file():
            for pat in SECRET_PATTERNS:  # --hidden would otherwise search .env and keys
                cmd += ["--iglob", f"!{pat}"]
            for d in sorted(SECRET_DIRS):
                cmd += ["--iglob", f"!{d}/"]
        if args.case_insensitive:
            cmd.append("-i")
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
            *cmd,
            cwd=ctx.cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1 << 20,
        )
        lines: list[str] = []
        stopped = False

        async def read() -> None:
            nonlocal stopped
            assert proc.stdout is not None
            while raw := await proc.stdout.readline():
                if len(lines) >= keep:  # enough to show: don't buffer a huge result in memory
                    stopped = True
                    return
                lines.append(raw.decode(errors="replace").rstrip("\r\n"))

        try:
            await asyncio.wait_for(read(), timeout=GREP_TIMEOUT_S)
        except TimeoutError:
            await _kill(proc)
            return error(f"grep timed out after {GREP_TIMEOUT_S:.0f}s; narrow the path or pattern.")
        except BaseException:
            await _kill(proc)
            raise
        if stopped:
            await _kill(proc)
        err = b""
        if proc.stderr is not None and not stopped:
            with contextlib.suppress(Exception):
                err = await asyncio.wait_for(proc.stderr.read(), timeout=5)
        await proc.wait()
        if proc.returncode == 2 and err and not lines:
            return error(f"ripgrep error: {err.decode(errors='replace').strip()[:500]}")
        root = (ctx.root.as_posix() if os.name == "nt" else str(ctx.root)).rstrip("/") + "/"
        return [ln.replace(root, "", 1) for ln in lines], stopped

    def _py(
        self, args: GrepInput, base: Path, ctx: ToolContext, stop: threading.Event | None = None
    ) -> tuple[list[str], bool] | ToolResult:
        try:
            rx = re.compile(args.pattern, re.IGNORECASE if args.case_insensitive else 0)
        except re.error as e:
            return error(f"Invalid regular expression: {e}")
        deadline = time.monotonic() + GREP_TIMEOUT_S
        roots = allowed_roots(ctx)
        if base.is_file():
            files = iter([base])
        else:
            skip = ctx.settings.permissions.protect_secrets
            files = (f for f in walk_files(base) if not (skip and looks_secret(f)))
        out: list[str] = []
        for f in files:
            if (stop is not None and stop.is_set()) or time.monotonic() > deadline:
                return out, True
            if f != base and f.is_symlink():  # a link out of the project is a read outside it
                target = f.resolve()
                if not any(is_within(target, r) for r in roots) or looks_secret(target):
                    continue
            if args.glob and not glob_match(
                args.glob, f.relative_to(base).as_posix() if f != base else f.name, basename_anywhere=True
            ):
                continue
            try:
                st = f.stat()
                if not stat.S_ISREG(st.st_mode) or (f != base and st.st_size > GREP_PY_MAX_FILE_BYTES):
                    continue  # (a FIFO would block the search until someone writes to it)
                with textio.open_regular(f) as fh:
                    if _is_binary(fh.read(4096)):
                        continue
                text = textio.printable(textio.read_text(f).text).splitlines()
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
                return out, True
        return out, False


async def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5)
