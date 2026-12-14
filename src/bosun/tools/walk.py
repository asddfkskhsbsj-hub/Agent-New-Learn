"""Gitignore-aware directory walking and glob matching (shared by tools and RAG)."""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path, PurePath

import pathspec

# Files whose contents are credentials. Reading them needs approval, grep skips them while
# walking, the shell classifier never treats a command touching them as read-only, and the
# knowledge base never indexes them.
SECRET_PATTERNS = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".pgpass",
    ".git-credentials",
    "credentials",
    "credentials.*",
    "*.keystore",
    ".npmrc",
    ".pypirc",
]
SECRET_ALLOW = {".env.example", ".env.sample", ".env.template"}
SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".kube", ".docker"}


def windows_names(part: str) -> set[str]:
    """``part`` (lowercased) and the name Windows opens for it: trailing dots and spaces are dropped,
    and ``name:stream`` is an NTFS stream of ``name`` (``.env::$DATA`` is .env itself)."""
    low = part.lower()
    return {low, low.split(":", 1)[0].rstrip(" .") or low}


def _secret_name(name: str) -> bool:
    return name not in SECRET_ALLOW and any(fnmatch.fnmatchcase(name, pat) for pat in SECRET_PATTERNS)


def looks_secret(p: PurePath | str) -> bool:
    """Whether a path names a credentials file. Case-insensitive (``.ENV`` is ``.env`` on Windows and
    macOS), and every spelling Windows resolves to the same file counts (``.env.``, ``.env ``)."""
    path = PurePath(p)
    if any(_secret_name(n) for n in windows_names(path.name)):
        return True
    return bool(SECRET_DIRS & {n for part in path.parts for n in windows_names(part)})


ALWAYS_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".idea",
    ".vscode",
    ".bosun",
    ".next",
    ".turbo",
    ".gradle",
    "target",
    "dist",
    "build",
}
SKIP_FILES = {".DS_Store"}


def _load_spec(d: Path) -> pathspec.PathSpec | None:
    lines: list[str] = []
    for name in (".gitignore", ".ignore", ".bosunignore"):
        f = d / name
        if f.is_file():
            try:
                lines += f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                pass
    git_exclude = d / ".git" / "info" / "exclude"
    if git_exclude.is_file():
        try:
            lines += git_exclude.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            pass
    return pathspec.GitIgnoreSpec.from_lines(lines) if lines else None


def walk_files(
    base: Path, *, respect_gitignore: bool = True, extra_excludes: list[str] | None = None
) -> Iterator[Path]:
    """Yield files under ``base``, honouring nested ignore files like git does."""
    base = base.resolve()
    extra = pathspec.GitIgnoreSpec.from_lines(extra_excludes) if extra_excludes else None
    specs: list[tuple[Path, pathspec.PathSpec]] = []

    def ignored(p: Path, is_dir: bool) -> bool:
        for d, spec in specs:
            try:
                rel = p.relative_to(d).as_posix()
            except ValueError:
                continue
            if spec.match_file(rel + ("/" if is_dir else "")):
                return True
        if extra is not None:
            rel = p.relative_to(base).as_posix()
            return extra.match_file(rel + ("/" if is_dir else ""))
        return False

    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        d = Path(dirpath)
        if respect_gitignore:
            specs[:] = [(sd, s) for sd, s in specs if d == sd or sd in d.parents]
            if (s := _load_spec(d)) is not None:
                specs.append((d, s))
        dirnames[:] = sorted(
            n
            for n in dirnames
            if n not in ALWAYS_SKIP_DIRS and not (respect_gitignore and ignored(d / n, True))
        )
        for n in sorted(filenames):
            if n in SKIP_FILES:
                continue
            p = d / n
            if respect_gitignore and ignored(p, False):
                continue
            yield p


@lru_cache(maxsize=256)
def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob with ``**``, ``*``, ``?``, ``[...]`` and ``{a,b}`` to a regex."""
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pattern[i + 1 : j].replace("\\", "\\\\")
                out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
                i = j + 1
        elif c == "{":
            j = pattern.find("}", i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                alts = pattern[i + 1 : j].split(",")
                out.append("(?:" + "|".join(glob_to_regex(a).pattern[:-2] for a in alts) + ")")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def glob_match(pattern: str, rel_posix: str, *, basename_anywhere: bool = False) -> bool:
    """Anchored glob match; with ``basename_anywhere`` a slash-free pattern such as
    ``*.py`` matches file names at any depth (ripgrep ``--glob`` semantics)."""
    if basename_anywhere and "/" not in pattern:
        return bool(glob_to_regex(pattern).match(rel_posix.rsplit("/", 1)[-1]))
    return bool(glob_to_regex(pattern).match(rel_posix))
