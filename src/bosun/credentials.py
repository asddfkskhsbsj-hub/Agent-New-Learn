"""API keys and other settings from the environment and ``.env`` files.

Lookup order for a variable (first hit wins):

1. the process environment (an exported variable always wins);
2. ``<project>/.env`` (project-specific; keep it git-ignored);
3. ``~/.bosun/.env`` (user-wide; ``bosun keys set`` writes here with mode 0600).

Values read from ``.env`` files are deliberately **not** copied into
``os.environ``: they are handed to the provider clients explicitly, so they
never reach the subprocesses the agent starts (bash tool, hooks, MCP servers),
and a model that runs ``printenv`` can't see them.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from bosun import textio
from bosun.paths import bosun_home

log = logging.getLogger(__name__)

Lookup = Callable[[str], "str | None"]

DOTENV_NAME = ".env"
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]*$")
_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_DQ_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "$": "$"}


@dataclass(frozen=True, slots=True)
class DotenvIssue:
    path: Path
    line: int
    message: str


def parse_dotenv(
    text: str, *, lookup: Lookup | None = None, path: Path | None = None
) -> tuple[dict[str, str], list[DotenvIssue]]:
    """Parse ``.env`` syntax (the common subset shared by python-dotenv and docker compose).

    ``KEY=value``, optional ``export`` prefix, ``#`` comments, single quotes
    (literal), double quotes (escapes, may span lines), unquoted values with
    `` #`` inline comments, and ``${VAR}`` / ``${VAR:-default}`` expansion in
    unquoted and double-quoted values (environment first, then earlier keys).
    """
    values: dict[str, str] = {}
    issues: list[DotenvIssue] = []
    where = path or Path(DOTENV_NAME)

    def expand(raw: str) -> str:
        def sub(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            found = (lookup(name) if lookup else None) or values.get(name)
            return found if found is not None else (default or "")

        return _REF.sub(sub, raw)

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    i = 0
    while i < len(lines):
        lineno, line = i + 1, lines[i]
        i += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        key, sep, rest = stripped.partition("=")
        key = key.strip()
        if not sep or not _KEY.match(key):
            issues.append(DotenvIssue(where, lineno, "expected KEY=value"))
            continue
        rest = rest.lstrip()
        if rest[:1] in ("'", '"'):
            quote, body = rest[0], rest[1:]
            buf: list[str] = []
            closed = False
            while True:
                j = 0
                while j < len(body):
                    ch = body[j]
                    if quote == '"' and ch == "\\" and j + 1 < len(body):
                        nxt = body[j + 1]
                        buf.append(_DQ_ESCAPES.get(nxt, "\\" + nxt))
                        j += 2
                        continue
                    if ch == quote:
                        closed = True
                        break
                    buf.append(ch)
                    j += 1
                if closed:
                    trailing = body[j + 1 :].strip()
                    if trailing and not trailing.startswith("#"):
                        issues.append(DotenvIssue(where, lineno, "unexpected text after closing quote"))
                    break
                if i >= len(lines):  # unterminated quote: keep what we have, but say so
                    issues.append(DotenvIssue(where, lineno, f"unterminated {quote} quote"))
                    break
                buf.append("\n")
                body = lines[i]
                i += 1
            value = "".join(buf)
            values[key] = expand(value) if quote == '"' else value
        else:
            value = re.split(r"\s+#", rest, maxsplit=1)[0].strip()
            values[key] = expand(value)
    return values, issues


def mask(value: str | None) -> str:
    """Enough of a secret to recognise it, never enough to use it."""
    if not value:
        return "(empty)"
    if len(value) < 12:
        return "•" * 4
    return f"{value[:3]}…{value[-4:]}"


@dataclass
class DotenvFile:
    path: Path
    values: dict[str, str] = field(default_factory=dict)
    issues: list[DotenvIssue] = field(default_factory=list)
    insecure: bool = False  # readable by group/others (POSIX)


def _load_file(path: Path, lookup: Lookup) -> DotenvFile | None:
    try:
        if not path.is_file():
            return None
        # A BOM (Notepad) or UTF-16 (PowerShell 5's `>`) would otherwise hide every key, or the first.
        text = textio.printable(textio.decode(path.read_bytes()).text)
        insecure = os.name != "nt" and bool(path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))
    except OSError as e:
        log.warning("cannot read %s: %s", path, e)
        return None
    values, issues = parse_dotenv(text, lookup=lookup, path=path)
    for issue in issues:
        log.warning("%s:%d: %s", issue.path, issue.line, issue.message)
    return DotenvFile(path, values, issues, insecure)


def user_env_file() -> Path:
    return bosun_home() / DOTENV_NAME


class Credentials:
    """Read-only view over the environment plus ``.env`` files."""

    def __init__(
        self,
        project_root: Path | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        files: Iterable[Path] | None = None,
        trusted: bool | None = None,
    ) -> None:
        self.environ: Mapping[str, str] = os.environ if environ is None else environ
        if files is None:
            from bosun import trust

            # A cloned repository's .env could point ANTHROPIC_BASE_URL elsewhere or set BOSUN_* modes:
            # it counts only in a trusted project.
            use_project = project_root is not None and (
                trust.is_trusted(project_root) if trusted is None else trusted
            )
            files = [
                p
                for p in (
                    (project_root / DOTENV_NAME) if use_project and project_root else None,
                    user_env_file(),
                )
                if p
            ]
        self.files: list[DotenvFile] = []
        seen: set[Path] = set()
        for f in files:
            key = f.expanduser().resolve()
            if key in seen:
                continue
            seen.add(key)
            loaded = _load_file(key, self._env_get)
            if loaded is not None:
                self.files.append(loaded)

    def _env_get(self, name: str) -> str | None:
        v = self.environ.get(name)
        return v if v else None

    def get(self, name: str) -> str | None:
        """Value of ``name``: environment first, then the ``.env`` files in priority order."""
        if (v := self._env_get(name)) is not None:
            return v
        for f in self.files:
            v = f.values.get(name)
            if v:
                return v
        return None

    def first(self, names: Iterable[str]) -> tuple[str, str] | None:
        """The first of ``names`` that has a value, as (name, value)."""
        for n in names:
            if (v := self.get(n)) is not None:
                return n, v
        return None

    def source(self, name: str) -> str | None:
        """Where ``name`` comes from: ``"environment"``, a file path, or None."""
        if self._env_get(name) is not None:
            return "environment"
        for f in self.files:
            if f.values.get(name):
                return str(f.path)
        return None

    def secret_values(self, names: Iterable[str] = ()) -> set[str]:
        """The values of the variables that hold secrets, from the environment and the ``.env`` files:
        ``names`` (the provider keys) and every variable whose name says so (``*_TOKEN``, ``*PASSWORD``...)."""
        from bosun.redact import is_secret_name

        wanted = set(names)
        sources = [self.environ, *(f.values for f in self.files)]
        return {v for src in sources for k, v in src.items() if v and (k in wanted or is_secret_name(k))}

    def insecure_files(self) -> list[Path]:
        return [f.path for f in self.files if f.insecure and f.values]


def git_ignores(root: Path, rel: str) -> bool | None:
    """Whether the project's top-level ignore rules cover ``rel`` (None: not a git repository)."""
    if not (root / ".git").exists():
        return None
    import pathspec

    lines: list[str] = []
    for f in (root / ".gitignore", root / ".git" / "info" / "exclude"):
        try:
            if f.is_file():
                lines += f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
    return pathspec.GitIgnoreSpec.from_lines(lines).match_file(rel)


# ----------------------------------------------------------------------------- writing


def _quote(value: str) -> str:
    if "'" not in value and "\n" not in value:
        return f"'{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("$", "\\$")
    return f'"{escaped}"'


def _rewrite(path: Path, name: str, value: str | None) -> bool:
    """Set (value) or remove (None) ``name`` in a dotenv file, keeping every other line, the file's
    encoding (a BOM, UTF-16 from PowerShell's ``>``, a legacy code page) and its line endings."""
    try:
        dec: textio.Decoded | None = textio.read_text(path) if path.is_file() else None
    except OSError:
        dec = None
    old = dec.text.splitlines() if dec is not None else []
    newline = "\r\n" if dec is not None and "\r\n" in dec.text else "\n"
    pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=")
    out, found = [], False
    for line in old:
        if pat.match(line):
            found = True
            if value is not None:
                out.append(f"{name}={_quote(value)}")
            continue
        out.append(line)
    if value is not None and not found:
        out.append(f"{name}={_quote(value)}")
    if value is None and not found:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create the temp file with 0600 from the start: the secret is never world-readable.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".tmp")
    try:
        os.chmod(tmp, 0o600)
        text = newline.join(out) + (newline if out else "")
        try:
            data = textio.encode(text, dec) if dec is not None else text.encode("utf-8")
        except UnicodeEncodeError:  # a value the file's code page can't hold: UTF-8 can
            data = text.encode("utf-8")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def save_user_key(name: str, value: str) -> Path:
    if not _KEY.match(name):
        raise ValueError(f"invalid variable name: {name!r}")
    value = value.strip()
    if not value:
        raise ValueError("empty value")
    path = user_env_file()
    _rewrite(path, name, value)
    return path


def remove_user_key(name: str) -> bool:
    return _rewrite(user_env_file(), name, None)
