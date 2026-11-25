"""Can git run something from this repository's own files?

A repository's ``.git/config`` and ``.git/hooks`` are not part of what ``git clone`` copies, so a cloned
project can't set them. A project directory that arrives some other way (an archive, a shared folder)
can: ``core.fsmonitor`` runs a program on ``git status``, a filter or textconv driver on ``git diff``, a
``post-index-change`` hook whenever ``git status`` refreshes the index, and ``blame.ignoreRevsFile``
echoes the lines of any file. Git itself treats such repositories as unsafe to work in.

The shell classifier auto-approves read-only git commands, so before it does, :func:`repository_ok`
reads the configuration git would use: the repository's, and that of every checked-out submodule
(``git status`` recurses into them). It is an allowlist: every key must be one known to be inert for the
commands rein auto-approves (output settings, remotes' URLs, branch tracking ...). Anything else, such
as a partial clone's lazy fetch through ``core.sshCommand``, or anything it can't read with certainty,
counts as unsafe; the command then simply asks. The repository is found the way git finds it.

rein itself never runs git before the user has approved something: the system prompt's branch is read
from ``HEAD`` (:func:`head_branch`).
"""

from __future__ import annotations

import os
import re
import stat
import struct
from collections.abc import Callable, Iterator
from pathlib import Path

from rein import textio
from rein.paths import expand_user, is_within
from rein.tools.walk import looks_secret

_SECTION = re.compile(r"[A-Za-z0-9.-]+")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_MAX_CONFIG = 1 << 20  # a config file larger than this isn't plausible
_MAX_INDEX = 1 << 30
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


# Sections whose every key is inert for the commands rein auto-approves (status, diff, log, show, grep,
# blame, ls-files ...): they configure output, or commands that never run without approval.
_INERT_SECTIONS = {
    "advice", "alias", "am", "apply", "branch", "checkout", "clean", "color", "column", "commit",
    "feature", "fetch", "format", "fsmonitor", "gc", "gui", "help", "index", "init", "maintenance",
    "notes", "pack", "pull", "push", "rebase", "repack", "rerere", "stash", "status", "tag", "user",
    "worktree", "commitgraph",
    # Network transport only (proxies, TLS, auth headers such as actions/checkout's extraheader, URL
    # rewrites, credential helpers): an auto-approved command never reaches the network. Its only way
    # there is a partial clone's lazy fetch, whose triggers are refused (and which GIT_NO_LAZY_FETCH
    # turns off for such commands, see tools/shell.py).
    "http", "url", "credential", "protocol",
    # Serving other repositories' fetches and pushes (uploadpack.packObjectsHook counts only in the
    # user's own config): never involved in local commands.
    "receive", "uploadpack", "transfer",
    # Other tools' settings, which git itself never reads.
    "gitflow", "git-town", "svn-remote", "svn",
}  # fmt: skip
# Sections whose top-level keys are inert, except these
_INERT_EXCEPT = {
    "log": {"showsignature"},  # verifies signatures with a program
    "blame": {"ignorerevsfile"},  # any file, whose lines blame echoes in its errors
    "grep": {"fallbacktonoindex"},  # outside a repository, searches plain files (.env too)
    "merge": set(),  # (merge.<driver>.driver, in a subsection, runs a program)
}
_CORE_INERT = {
    "repositoryformatversion", "filemode", "bare", "logallrefupdates", "ignorecase", "precomposeunicode",
    "protecthfs", "protectntfs", "trustctime", "splitindex", "untrackedcache", "checkstat", "quotepath",
    "eol", "safecrlf", "autocrlf", "checkroundtripencoding", "symlinks", "longpaths", "fscache",
    "fsyncobjectfiles", "fsync", "fsyncmethod", "preloadindex", "unsetenvvars", "restrictinheritedhandles",
    "createobject", "notesref", "commitgraph", "usereplacerefs", "compression", "loosecompression",
    "packedgitwindowsize", "packedgitlimit", "deltabasecachelimit", "bigfilethreshold", "whitespace",
    "commentchar", "commentstring", "filesreflocktimeout", "packedreflocktimeout", "sparsecheckout",
    "sparsecheckoutcone", "abbrev", "multipackindex", "warnambiguousrefs", "sharedrepository",
    "maxtreedepth", "hidedotfiles", "fsmonitorhookversion",
    "sshcommand", "askpass", "gitproxy",  # network transport only (see "http" above)
}  # fmt: skip
_DIFF_INERT = {
    "renames", "algorithm", "mnemonicprefix", "noprefix", "colormoved", "colormovedws", "indentheuristic",
    "statgraphwidth", "statnamewidth", "context", "interhunkcontext", "relative", "ignoresubmodules",
    "submodule", "wserrorhighlight", "dirstat", "suppressblankempty", "renamelimit", "srcprefix",
    "dstprefix", "autorefreshindex", "tool", "guitool",
}  # fmt: skip
_DIFF_DRIVER_INERT = {"binary", "xfuncname", "funcname", "wordregex", "cachetextconv"}  # not textconv/command
_REMOTE_INERT = {
    "url",
    "pushurl",
    "fetch",
    "push",
    "tagopt",
    "prune",
    "prunetags",
    "mirror",
    "skipdefaultupdate",
    "skipfetchall",
    "followremotehead",
    # network transport only (see "http" above), and gh's own bookkeeping
    "uploadpack",
    "receivepack",
    "vcs",
    "proxy",
    "proxyauthmethod",
    "gh-resolved",
}  # fmt: skip  (never promisor or partialclonefilter: a partial clone fetches on read-only commands)
_SUBMODULE_INERT = {"url", "active", "branch", "ignore", "fetchrecursesubmodules", "shallow"}
_SUBMODULE_TOP = {"recurse", "fetchjobs", "active", "propagatebranches"}
_LFS_INERT = {
    "repositoryformatversion",
    "url",
    "pushurl",
    "locksverify",
    "fetchinclude",
    "fetchexclude",
    "access",
}


def _entry_ok(name: str, readings: set[str], config_dir: Path, work: Path) -> bool:
    """Whether a config entry is inert for read-only git commands (see the module docstring)."""
    section, _, key = name.rpartition(".")
    base, _, sub = section.partition(".")
    if name == "format.pretty":  # %G...: git log verifies each signature, with gpg
        return not any("%G" in v for v in readings)
    if base in _INERT_SECTIONS:
        return True
    if name == "blame.ignorerevsfile":  # a file whose lines blame echoes: one of the repository's own
        return all(
            (r := _resolved(v, work)) is not None and is_within(r, work) and not looks_secret(r)
            for v in readings
        )
    if base in _INERT_EXCEPT:
        return not sub and key not in _INERT_EXCEPT[base]
    if base == "core":
        if sub:
            return False
        if key == "fsmonitor":  # true/false: git's built-in daemon (Scalar's default), or none
            return all(_boolean(v) for v in readings)
        if key == "hookspath":  # checked for the hook that read-only commands run, see _check_repo
            return all("%(" not in v and expand_user(v) is not None for v in readings)
        if key == "worktree":  # only the work tree being checked (a submodule's own points back at it)
            return all(_resolved(v, config_dir) == work.resolve() for v in readings)
        return key in _CORE_INERT
    if base == "extensions":
        if sub:
            return False
        allowed = {"objectformat": ("sha1", "sha256"), "refstorage": ("files", "reftable")}.get(key)
        if allowed is not None:
            return all(v.lower() in allowed for v in readings)
        return key == "worktreeconfig" and all(_boolean(v) for v in readings)  # (not partialclone ...)
    if base == "remote":
        return key in _REMOTE_INERT if sub else key == "pushdefault"
    if base == "submodule":
        return key in (_SUBMODULE_INERT if sub else _SUBMODULE_TOP)
    if base == "diff":
        return key in (_DIFF_DRIVER_INERT if sub else _DIFF_INERT)
    if base == "filter":
        return all((name, v) in _LFS for v in readings)  # clean/smudge/process run on status and diff
    if base == "lfs":
        return key in _LFS_INERT  # (lfs.extension.*, lfs.customtransfer.*: programs git-lfs runs)
    if base == "pager":  # pager.<cmd> = true/false only switches paging; anything else names a program
        return not sub and all(_boolean(v) for v in readings)
    return False  # include, gpg, core.pager/editor, remote.*.promisor, anything unknown ...


def _resolved(value: str, base: Path) -> Path | None:
    p = expand_user(value)
    return None if p is None else (p if p.is_absolute() else base / p).resolve()


def _boolean(value: str) -> bool:
    return value.lower() in ("", "true", "false", "yes", "no", "on", "off", "1", "0")


def _kind(path: Path) -> str | None:
    """ "dir", "file" or None (missing); Unsafe for anything else, which git might block reading."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    raise Unsafe(f"{path}: neither a file nor a directory")


def _read(path: Path, limit: int) -> bytes:
    with textio.open_regular(path) as f:  # (a FIFO would block here, and rein with it)
        data = f.read(limit + 1)
    if len(data) > limit:
        raise Unsafe(f"{path}: too large")
    return data


def _gitdir_of(work: Path) -> Path | None:
    """The git directory a ``.git`` directory or ``gitdir:`` file in ``work`` names, as git's discovery
    sees it: a ``.git`` directory that isn't a repository is passed over (None), as git does."""
    dot = work / ".git"
    kind = _kind(dot)
    if kind != "file":
        return dot if kind == "dir" and _is_git_directory(dot) else None
    m = re.fullmatch(rb"gitdir: (.+?)[\r\n]*", _read(dot, 4096))
    if m is None:
        raise Unsafe(f"{dot}: not a gitdir file")
    p = Path(os.fsdecode(m.group(1)))
    p = p if p.is_absolute() else work / p
    if not _is_git_directory(p):
        raise Unsafe(f"{dot}: names no repository")  # (git stops with an error here)
    return p


def _is_git_directory(d: Path) -> bool:
    """git's is_git_directory(): a valid HEAD, and objects/ and refs/ in the common directory."""
    head = d / "HEAD"
    if head.is_symlink():
        if not os.readlink(head).startswith("refs/"):
            return False
    elif _kind(head) != "file":
        return False
    else:
        text = _read(head, 255).decode("latin-1")
        if not (text.startswith("ref:") and text[4:].lstrip().startswith("refs/")) and not re.match(
            r"[0-9a-f]{40}", text
        ):
            return False
    common = _common_dir(d)
    objects = os.environ.get("GIT_OBJECT_DIRECTORY")
    return (
        _kind(Path(objects) if objects else common / "objects") == "dir" and _kind(common / "refs") == "dir"
    )


_REF_NAME = re.compile(r"[^\x00-\x20\x7f~^:?*\[\\]{1,200}")  # git's check-ref-format, conservatively


def head_branch(root: Path) -> str | None:
    """What ``HEAD`` of the repository at ``root`` names, read from its files: a branch name,
    "detached at <commit>", or None when that can't be told. Running git for this would let the
    repository's own configuration run programs (fsmonitor, hooks, a lazy fetch).

    The text goes into the system prompt, so only a well-formed ref name gets through: a shipped
    HEAD could otherwise close the prompt's <environment> block and add lines of its own.
    """
    try:
        gitdir = _gitdir_of(root)
        if gitdir is None:
            return None
        _contained(root, gitdir, lambda p: is_within(p, root))  # (another repository's branch isn't ours)
        head = gitdir / "HEAD"
        if head.is_symlink():
            text = os.readlink(head)
        else:
            text = _read(head, 255).decode("utf-8", "replace").split("\n", 1)[0].strip()
    except (Unsafe, OSError, ValueError):
        return None
    if text.startswith("ref:"):
        text = text[4:].strip()
    if text.startswith("refs/heads/"):
        name = text.removeprefix("refs/heads/")
        if name == ".invalid" or ".." in name or not _REF_NAME.fullmatch(name) or not name.isprintable():
            return None  # (.invalid: reftable keeps the real HEAD elsewhere)
        return name
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text):
        return f"detached at {text[:12]}"
    return None


def _common_dir(gitdir: Path) -> Path:
    f = gitdir / "commondir"  # a linked worktree's: the main repository's git directory
    if _kind(f) != "file":
        return gitdir
    p = Path(_read(f, 4096).decode("utf-8", "surrogateescape").strip())
    return p if p.is_absolute() else gitdir / p


def _check_repo(work: Path, gitdir: Path) -> int:
    """Check one repository's configuration and hooks; returns its object id length (20 or 32)."""
    common = _common_dir(gitdir)
    id_len = 20
    # Every hooks directory any file names is checked: which value wins depends on precedence and on
    # extensions.worktreeConfig (config.worktree is ignored without it), and it needn't be guessed.
    hooks = [common / "hooks"]
    for cfg in dict.fromkeys([common / "config", common / "config.worktree", gitdir / "config.worktree"]):
        if _kind(cfg) is None:
            continue
        entries = _entries(_read(cfg, _MAX_CONFIG).decode("utf-8", "surrogateescape"))
        if entries is None:
            raise Unsafe(f"{cfg}: can't be read with certainty")
        for name, readings in entries:
            if not _entry_ok(name, readings, cfg.parent, work):
                raise Unsafe(f"{cfg}: {name}")
            if name == "extensions.objectformat" and "sha256" in {v.lower() for v in readings}:
                id_len = 32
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
    return id_len


_LINKS_CACHE: dict[tuple[str, int, int, int, int], tuple[str, ...]] = {}


def _gitlinks(gitdir: Path, id_len: int) -> tuple[str, ...]:
    """Paths of the submodules (gitlink entries) recorded in a work tree's index."""
    index = gitdir / "index"  # per work tree: a linked worktree has its own
    for d in dict.fromkeys([gitdir, _common_dir(gitdir)]):
        for shared in d.glob("sharedindex.*"):  # a split index keeps most entries here
            if _read(shared, _MAX_INDEX).find(_GITLINK, 12) != -1:
                raise Unsafe(f"{shared}: split index with submodules")
    if _kind(index) is None:
        return ()
    st = index.stat()
    key = (str(index), st.st_mtime_ns, st.st_size, st.st_ino, id_len)
    if key not in _LINKS_CACHE:  # an index can be tens of megabytes: read it once per change
        if len(_LINKS_CACHE) > 32:
            _LINKS_CACHE.clear()
        _LINKS_CACHE[key] = tuple(_parse_index(_read(index, _MAX_INDEX), index, id_len))
    return _LINKS_CACHE[key]


def _parse_index(data: bytes, index: Path, id_len: int = 20) -> Iterator[str]:
    """Gitlink paths of an index."""
    if len(data) < 12 or data[:4] != b"DIRC":
        raise Unsafe(f"{index}: not an index")
    if data.find(_GITLINK, 12) == -1:
        return  # no entry can have a submodule's mode: the common case, decided without parsing
    for path, mode in _index_entries(data, index, id_len):
        if mode & 0o170000 == 0o160000:
            yield path


def _index_entries(data: bytes, index: Path, id_len: int) -> Iterator[tuple[str, int]]:
    """(path, mode) of every index entry; entries are 40 bytes of stat data, the object id (``id_len``:
    20 for SHA-1, 32 for SHA-256), 2 bytes of flags (2 more when extended), then the path."""
    if len(data) < 12 or data[:4] != b"DIRC":
        raise Unsafe(f"{index}: not an index")
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3, 4):
        raise Unsafe(f"{index}: index version {version}")
    pos, prev = 12, b""
    try:
        for _ in range(count):
            (mode,) = struct.unpack(">I", data[pos + 24 : pos + 28])
            (flags,) = struct.unpack(">H", data[pos + 40 + id_len : pos + 42 + id_len])
            start = pos + 42 + id_len + (2 if version >= 3 and flags & 0x4000 else 0)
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
            yield os.fsdecode(path), mode
    except (struct.error, IndexError, ValueError) as e:
        raise Unsafe(f"{index}: malformed") from e


Inside = Callable[[Path], bool]


def _contained(work: Path, gitdir: Path, inside: Inside | None) -> None:
    """The git directory, and the common one it may name, must be inside the workspace: a shipped
    ``.git`` (a ``gitdir:`` file, a symlink, a ``commondir``) could lead to another repository, the
    user's own, and ``git show`` would print its files with no approval (``cat`` would ask).

    Two genuine layouts keep their git directory elsewhere, and git records the way back in a place a
    shipped ``.git`` can't write: a linked worktree's ``<gitdir>/gitdir`` names this ``.git`` file, and a
    submodule's ``core.worktree`` names this checkout.
    """
    if inside is None:
        return
    common = _common_dir(gitdir)
    if inside(gitdir) and inside(common):
        return
    back = gitdir / "gitdir"
    if _kind(back) == "file" and gitdir.parent.name == "worktrees":
        target = _resolved(_read(back, 4096).decode("utf-8", "surrogateescape").strip(), gitdir)
        if target == (work / ".git").resolve() and gitdir.parent.parent.resolve() == common.resolve():
            return
    cfg = gitdir / "config"
    if common == gitdir and _kind(cfg) == "file":
        entries = _entries(_read(cfg, _MAX_CONFIG).decode("utf-8", "surrogateescape")) or []
        if any(
            n == "core.worktree" and all(_resolved(v, gitdir) == work.resolve() for v in r)
            for n, r in entries
        ):
            return
    raise Unsafe(f"{gitdir}: a git directory outside the workspace")


def _walk(work: Path, gitdir: Path, depth: int, seen: list[Path], inside: Inside | None = None) -> None:
    seen.append(gitdir)
    if len(seen) > _MAX_REPOS or depth > _MAX_DEPTH:
        raise Unsafe("too many nested repositories")
    _contained(work, gitdir, inside)
    id_len = _check_repo(work, gitdir)
    for rel in _gitlinks(gitdir, id_len):
        parts = rel.split("/")
        if os.path.isabs(rel) or any(p in ("", ".", "..") for p in parts):
            raise Unsafe(f"submodule path {rel!r}")
        sub = work.joinpath(*parts)
        sub_gitdir = _gitdir_of(sub)
        if sub_gitdir is not None:  # checked out: git status runs git inside it
            _walk(sub, sub_gitdir, depth + 1, seen, inside)


def harden_env(env: dict[str, str]) -> dict[str, str]:
    """Make git ignore bare repositories it merely finds (a cloned repo can ship one whose config runs
    programs on `git status`; explicit --git-dir still works), and never let `git grep` fall back to
    searching plain files outside a repository. Git's GIT_CONFIG_COUNT protocol."""
    try:
        n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        n = 0
    for i, (key, value) in enumerate(
        (("safe.bareRepository", "explicit"), ("grep.fallbackToNoIndex", "false"))
    ):
        env[f"GIT_CONFIG_KEY_{n + i}"] = key
        env[f"GIT_CONFIG_VALUE_{n + i}"] = value
    env["GIT_CONFIG_COUNT"] = str(n + 2)
    return env


def _discover(cwd: Path) -> tuple[Path, Path, bool] | None:
    """(work tree, git directory, chosen by the user) as git finds them from ``cwd``; None: no repository.
    A ``GIT_DIR`` in rein's environment is the user's own choice, so it isn't held to the workspace."""
    if env_dir := os.environ.get("GIT_DIR"):
        work = Path(os.environ.get("GIT_WORK_TREE") or cwd)
        return work, Path(env_dir) if os.path.isabs(env_dir) else cwd / env_dir, True
    for work in (cwd, *cwd.parents):
        found = _gitdir_of(work)
        if found is not None:
            return work, found, False
    return None


def repository_ok(cwd: Path, inside: Inside | None = None) -> bool:
    """Whether git commands run in ``cwd`` use only configuration that runs nothing and reads nothing
    outside the work tree (True outside a repository, where git has none to use). With ``inside`` (a
    test for "in the workspace"), the repositories git uses must be in the workspace too."""
    try:
        found = _discover(cwd)
        if found is not None:
            work, gitdir, chosen = found
            _walk(work, gitdir, 0, [], None if chosen else inside)
        return True
    except (Unsafe, OSError, UnicodeError, ValueError):
        return False


# ---------------------------------------------------------------- tracked secrets (round 5, R5-2)

# Lowercased pieces of secret names (tools/walk.SECRET_PATTERNS, SECRET_DIRS): an index without any of
# these bytes records no secret-named path, which is decided without parsing it.
_SECRET_HINTS = (
    b".env", b".pem", b".key", b".p12", b".pfx", b"id_rsa", b"id_ed25519", b"id_ecdsa", b".netrc",
    b".pgpass", b".git-credentials", b"credentials", b".keystore", b".npmrc", b".pypirc", b".ssh",
    b".aws", b".gnupg", b".kube", b".docker",
)  # fmt: skip
_SECRETS_CACHE: dict[tuple[str, int, int, int, int], bool] = {}


def tracks_secret(cwd: Path) -> bool:
    """Whether the repository git uses from ``cwd`` (or a checked-out submodule) records a secret-named
    file, ``.env`` or a key, in its index. Then ``git show HEAD`` or ``git grep`` prints it, so commands
    that print repository content need the same approval as ``cat .env``. (A secret that only history
    holds can't be found this way; see the README's limitations.)"""
    try:
        found = _discover(cwd)
        if found is None:
            return False
        stack = [(found[0], found[1], 0)]
        while stack:
            work, gitdir, depth = stack.pop()
            if depth > _MAX_DEPTH:
                return True
            id_len = 32 if _object_format(gitdir) == "sha256" else 20
            if _index_has_secret(gitdir, id_len):
                return True
            for rel in _gitlinks(gitdir, id_len):
                sub = work.joinpath(*rel.split("/"))
                sub_gitdir = _gitdir_of(sub)
                if sub_gitdir is not None:
                    stack.append((sub, sub_gitdir, depth + 1))
        return False
    except (Unsafe, OSError, UnicodeError, ValueError):
        return True  # (unreadable: assume the worst, the command only asks)


def _object_format(gitdir: Path) -> str:
    cfg = _common_dir(gitdir) / "config"
    if _kind(cfg) != "file":
        return "sha1"
    for name, readings in _entries(_read(cfg, _MAX_CONFIG).decode("utf-8", "surrogateescape")) or []:
        if name == "extensions.objectformat":
            return min(v.lower() for v in readings)
    return "sha1"


def _index_has_secret(gitdir: Path, id_len: int) -> bool:
    index = gitdir / "index"
    if _kind(index) is None:
        return False
    st = index.stat()
    key = (str(index), st.st_mtime_ns, st.st_size, st.st_ino, id_len)
    if key not in _SECRETS_CACHE:
        if len(_SECRETS_CACHE) > 32:
            _SECRETS_CACHE.clear()
        data = _read(index, _MAX_INDEX)
        low = data.lower()
        _SECRETS_CACHE[key] = any(h in low for h in _SECRET_HINTS) and any(
            looks_secret(path) for path, _mode in _index_entries(data, index, id_len)
        )
    return _SECRETS_CACHE[key]
