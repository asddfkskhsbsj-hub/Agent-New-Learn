"""Can git run something from this repository's own files?

A repository's ``.git/config`` and ``.git/hooks`` are not part of what ``git clone`` copies, so a cloned
project can't set them. A project directory that arrives some other way (an archive, a shared folder)
can: ``core.fsmonitor`` runs a program on ``git status``, a filter or textconv driver on ``git diff``, a
``post-index-change`` hook whenever ``git status`` refreshes the index, and ``blame.ignoreRevsFile``
echoes the lines of any file. Git itself treats such repositories as unsafe to work in.

The shell classifier auto-approves read-only git commands, so before it does, :func:`repository_ok`
reads the configuration git would use: the repository's, and that of every checked-out submodule
(``git status`` recurses into them). Anything it can't read with certainty counts as unsafe; the command
then simply asks.
"""

from __future__ import annotations

import os
import re
import struct
from collections.abc import Iterator
from pathlib import Path

from rein.paths import expand_user, is_within

_SECTION = re.compile(r"[A-Za-z0-9.-]+")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_MAX_CONFIG = 1 << 20  # a config file larger than this isn't plausible
_MAX_REPOS = 64  # repository plus submodules examined per check
_MAX_DEPTH = 4  # submodules of submodules ...
_GITLINK = b"\x00\x00\xe0\x00"  # an index entry's mode field for a submodule (0o160000)

# Git LFS writes these exact filter commands; anything else in [filter] runs an arbitrary program.
_LFS = {
    ("filter.lfs.clean", "git-lfs clean -- %f"),
    ("filter.lfs.smudge", "git-lfs smudge -- %f"),
    ("filter.lfs.process", "git-lfs filter-process"),
    ("filter.lfs.required", "true"),
}


class Unsafe(Exception):
    """Something git would use can't be shown to be inert."""


def parse_config(text: str, *, legacy: bool = False) -> list[tuple[str, str]] | None:
    """``(name, value)`` pairs of a git config file, or None where git's parser would disagree or fail.

    Names are spelled as git looks them up: ``section.key`` or ``section.subsection.key``, with the
    section and key lowercased. This follows git's own parser (``config.c``), including keys on the
    same line as their section header, quoted values, escapes and line continuations. Whitespace inside
    an unquoted value is kept as written (newer git); with ``legacy`` each such character becomes a
    space, as git 2.43 reads it. Versions differ here, so callers check both readings.
    """
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    out: list[tuple[str, str]] = []
    section: str | None = None
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\n\r":
            i += 1
        elif c in "#;":
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
        elif c == "[":
            m = _SECTION.match(text, i + 1)
            if m is None:
                return None
            name, j = m.group(0).lower(), m.end()
            if j < n and text[j] == "]":
                section, i = name, j + 1
                continue
            k = j
            while j < n and text[j] in " \t\r":
                j += 1
            if "." in name or j == k or j >= n or text[j] != '"':
                return None  # (git accepts [a.b "c"]; nobody writes it, so it counts as unreadable)
            j += 1
            sub: list[str] = []
            while j < n and text[j] not in '"\n':
                if text[j] == "\\":
                    j += 1
                    if j >= n or text[j] == "\n":
                        return None
                sub.append(text[j])
                j += 1
            if j + 1 >= n or text[j] != '"' or text[j + 1] != "]":
                return None
            section, i = f"{name}.{''.join(sub)}", j + 2
        elif m := _KEY.match(text, i):
            if section is None:
                return None
            key, j = m.group(0).lower(), m.end()
            while j < n and text[j] in " \t":
                j += 1
            value = ""
            if j < n and text[j] == "=":
                parsed = _parse_value(text, j + 1, legacy)
                if parsed is None:
                    return None
                value, j = parsed
            elif j < n and text[j] != "\n":
                return None
            out.append((f"{section}.{key}", value))
            i = j
        else:
            return None
    return out


def _parse_value(text: str, j: int, legacy: bool) -> tuple[str, int] | None:
    """A value starting at ``j`` and the index of the newline that ends it (git's ``parse_value``)."""
    n = len(text)
    buf: list[str] = []
    quote = comment = False
    trim: int | None = None  # where trailing unquoted whitespace starts
    while j < n and text[j] != "\n":
        c = text[j]
        j += 1
        if comment:
            continue
        if c in " \t\r" and not quote:
            if trim is None:
                trim = len(buf)
            if buf:
                buf.append(" " if legacy else c)
            continue
        if not quote and c in "#;":
            comment = True
            continue
        trim = None
        if c == "\\":
            if j >= n:
                return None
            c = text[j]
            j += 1
            if c == "\n":
                continue  # a continuation line
            c = {"t": "\t", "b": "\b", "n": "\n", '"': '"', "\\": "\\"}.get(c, "")
            if not c:
                return None  # git rejects unknown escapes
            buf.append(c)
        elif c == '"':
            quote = not quote
        else:
            buf.append(c)
    if quote:
        return None
    if trim is not None:
        del buf[trim:]
    return "".join(buf), j


def _entries(text: str) -> list[tuple[str, set[str]]] | None:
    """Each entry with its value in both readings git versions use: a check on a value must hold for both."""
    new, old = parse_config(text), parse_config(text, legacy=True)
    if new is None or old is None or [n for n, _ in new] != [n for n, _ in old]:
        return None
    return [(name, {a, b}) for (name, a), (_, b) in zip(new, old, strict=True)]


def _entry_ok(name: str, readings: set[str], top: Path, config_dir: Path) -> bool:
    section, _, key = name.rpartition(".")
    base = section.split(".", 1)[0]
    if base in ("include", "includeif", "gpg"):
        return False  # other config files; programs that verify signatures (log --show-signature)
    if base == "filter":
        return all((name, v) in _LFS for v in readings)  # clean/smudge/process run on status and diff
    if base == "lfs" and name.startswith(("lfs.extension.", "lfs.customtransfer.", "lfs.standalonetransfer")):
        return False  # programs git-lfs runs from its filters
    if base == "diff" and (key in ("textconv", "command") or name in ("diff.external", "diff.orderfile")):
        return False
    if name == "core.fsmonitor":
        return all(v.lower() in ("false", "no", "off", "0") for v in readings)
    if name == "blame.ignorerevsfile":
        return False  # any file, whose lines blame echoes in its error messages
    # A pager is a program too. git only pages to a terminal (and rein sets GIT_PAGER=cat), but a
    # repository has no business choosing one; pager.<cmd> = true/false only switches paging.
    if name == "core.pager" or (base == "pager" and not all(_boolean(v) for v in readings)):
        return False
    if name == "core.worktree":  # a work tree elsewhere: git diff would print files outside the project
        for v in readings:
            p = expand_user(v)
            if p is None or not is_within((p if p.is_absolute() else config_dir / p).resolve(), top):
                return False
    return True


def _boolean(value: str) -> bool:
    return value.lower() in ("", "true", "false", "yes", "no", "on", "off", "1", "0")


def _gitdir_of(work: Path) -> Path | None:
    """The git directory a ``.git`` directory or ``gitdir:`` file in ``work`` names (None: neither)."""
    dot = work / ".git"
    if dot.is_dir():
        return dot
    if not dot.is_file():
        return None
    with open(dot, "rb") as f:
        data = f.read(4097)
    m = re.fullmatch(rb"gitdir: (.+?)[\r\n]*", data)
    if m is None or len(data) > 4096:
        raise Unsafe(f"{dot}: not a gitdir file")
    p = Path(os.fsdecode(m.group(1)))
    return p if p.is_absolute() else work / p


def _common_dir(gitdir: Path) -> Path:
    f = gitdir / "commondir"  # a linked worktree's: the main repository's git directory
    if not f.is_file():
        return gitdir
    p = Path(f.read_text(encoding="utf-8", errors="surrogateescape").strip())
    return p if p.is_absolute() else gitdir / p


def _check_repo(work: Path, gitdir: Path, top: Path) -> None:
    common = _common_dir(gitdir)
    # Every hooks directory any file names is checked: which value wins depends on precedence and on
    # extensions.worktreeConfig (config.worktree is ignored without it), and it needn't be guessed.
    hooks = [common / "hooks"]
    for cfg in dict.fromkeys([common / "config", common / "config.worktree", gitdir / "config.worktree"]):
        if not cfg.is_file():
            continue
        if cfg.stat().st_size > _MAX_CONFIG:
            raise Unsafe(f"{cfg}: too large")
        entries = _entries(cfg.read_bytes().decode("utf-8", "surrogateescape"))
        if entries is None:
            raise Unsafe(f"{cfg}: can't be read with certainty")
        for name, readings in entries:
            if not _entry_ok(name, readings, top, cfg.parent):
                raise Unsafe(f"{cfg}: {name}")
            if name == "core.hookspath":
                for v in readings:
                    p = expand_user(v)
                    if p is None:
                        raise Unsafe(f"{cfg}: {name}")
                    hooks.append(p if p.is_absolute() else work / p)
    # git status rewrites the index when it refreshes it, and every index write runs this hook
    for d in hooks:
        if (d / "post-index-change").exists():
            raise Unsafe(f"{d}: post-index-change hook")
    if (common / "objects" / "info" / "alternates").exists():
        raise Unsafe(f"{common}: borrows objects from another repository")


_LINKS_CACHE: dict[tuple[str, int, int, int], tuple[str, ...]] = {}


def _gitlinks(gitdir: Path) -> tuple[str, ...]:
    """Paths of the submodules (gitlink entries) recorded in a work tree's index."""
    index = gitdir / "index"  # per work tree: a linked worktree has its own
    for d in dict.fromkeys([gitdir, _common_dir(gitdir)]):
        for shared in d.glob("sharedindex.*"):  # a split index keeps most entries here
            if shared.read_bytes().find(_GITLINK, 12) != -1:
                raise Unsafe(f"{shared}: split index with submodules")
    try:
        st = index.stat()
    except FileNotFoundError:
        return ()
    key = (str(index), st.st_mtime_ns, st.st_size, st.st_ino)
    if key not in _LINKS_CACHE:  # an index can be tens of megabytes: read it once per change
        if len(_LINKS_CACHE) > 32:
            _LINKS_CACHE.clear()
        _LINKS_CACHE[key] = tuple(_parse_index(index.read_bytes(), index))
    return _LINKS_CACHE[key]


def _parse_index(data: bytes, index: Path) -> Iterator[str]:
    if len(data) < 12 or data[:4] != b"DIRC":
        raise Unsafe(f"{index}: not an index")
    if data.find(_GITLINK, 12) == -1:
        return  # no entry can have a submodule's mode: the common case, decided without parsing
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3, 4):
        raise Unsafe(f"{index}: index version {version}")
    pos, prev = 12, b""
    try:
        for _ in range(count):
            (mode,) = struct.unpack(">I", data[pos + 24 : pos + 28])
            (flags,) = struct.unpack(">H", data[pos + 60 : pos + 62])
            start = pos + (64 if version >= 3 and flags & 0x4000 else 62)
            if version == 4:  # the path is prefix-compressed against the previous entry's
                byte = data[start]
                strip, k = byte & 0x7F, start + 1
                while byte & 0x80:
                    byte = data[k]
                    strip, k = ((strip + 1) << 7) | (byte & 0x7F), k + 1
                end = data.index(b"\0", k)
                path = prev[: len(prev) - strip] + data[k:end]
                pos = end + 1
            else:
                end = data.index(b"\0", start)
                path = data[start:end]
                pos += (end - pos + 8) & ~7  # NUL-padded to a multiple of eight
            prev = path
            if mode & 0o170000 == 0o160000:
                yield os.fsdecode(path)
    except (struct.error, IndexError, ValueError) as e:
        raise Unsafe(f"{index}: malformed") from e


def _walk(work: Path, gitdir: Path, top: Path, depth: int, seen: list[Path]) -> None:
    seen.append(gitdir)
    if len(seen) > _MAX_REPOS or depth > _MAX_DEPTH:
        raise Unsafe("too many nested repositories")
    _check_repo(work, gitdir, top)
    for rel in _gitlinks(gitdir):
        parts = rel.split("/")
        if os.path.isabs(rel) or any(p in ("", ".", "..") for p in parts):
            raise Unsafe(f"submodule path {rel!r}")
        sub = work.joinpath(*parts)
        sub_gitdir = _gitdir_of(sub)
        if sub_gitdir is not None:  # checked out: git status runs git inside it
            _walk(sub, sub_gitdir, top, depth + 1, seen)


def harden_env(env: dict[str, str]) -> dict[str, str]:
    """Make git ignore bare repositories it merely finds (a cloned repo can ship one whose config runs
    programs on `git status`); explicit --git-dir still works. Git's GIT_CONFIG_COUNT protocol."""
    try:
        n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        n = 0
    env[f"GIT_CONFIG_KEY_{n}"] = "safe.bareRepository"
    env[f"GIT_CONFIG_VALUE_{n}"] = "explicit"
    env["GIT_CONFIG_COUNT"] = str(n + 1)
    return env


def repository_ok(cwd: Path) -> bool:
    """Whether git commands run in ``cwd`` use only configuration that runs nothing and reads nothing
    outside the work tree (True outside a repository, where git has none to use)."""
    try:
        if env_dir := os.environ.get("GIT_DIR"):  # set in rein's environment: git uses it, no discovery
            work = Path(os.environ.get("GIT_WORK_TREE") or cwd)
            _walk(work, Path(env_dir) if os.path.isabs(env_dir) else cwd / env_dir, work, 0, [])
            return True
        for work in (cwd, *cwd.parents):
            found = _gitdir_of(work)
            if found is not None:
                _walk(work, found, work, 0, [])
                return True
        return True
    except (Unsafe, OSError, UnicodeError, ValueError):
        return False
