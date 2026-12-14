"""run_checks: the project's own verification commands, run through bash's gate and digested.

A claim that a change works is only as good as the check behind it. This tool knows the project's checks
(``[checks]`` in the configuration, else detected from a Makefile, pyproject.toml, package.json,
Cargo.toml or go.mod), runs one exactly as the bash tool would, and returns a digest instead of the log:
passed or failed, the counts, the failing tests and error locations, and the end of the output. A passing
check costs one line of context; a failing one shows what to fix first.

Running a check runs the project's code (a test suite imports it, a Makefile runs anything), so it is
gated like bash: the permission check is bash's on the resolved command, ``bash(...)`` allow and deny
rules apply to it (``rule_name``), hooks that guard bash see it with its ``command``, and execution is
:meth:`Bash.execute` (same environment scrubbing, timeout, process-group kill and output capture).
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr

from bosun.core.permissions import Decision, PermissionCheck
from bosun.tools.base import Tool, ToolContext, ToolResult, error
from bosun.tools.shell import Bash, BashInput, Execution, refused_note, sandbox_note

_MANIFEST_LIMIT = 1 << 20  # manifests larger than this are not read (they are not manifests)
_MAX_FAILURES = 25
_TAIL_LINES, _TAIL_CHARS = 40, 6_000
_LINE = 400  # lines are cut to this before any pattern sees them (bounded work per line)


@dataclass(frozen=True, slots=True)
class CheckCommand:
    name: str
    command: str
    source: str  # where it came from: "config", "Makefile", "pyproject.toml", ...


def project_checks(root: Path, configured: dict[str, str] | None = None) -> list[CheckCommand]:
    """The checks for ``root``: configured ones, then Makefile targets, then what each ecosystem's
    manifest implies. A name taken by an earlier layer is not offered again; when two ecosystems of one
    repository both have a ``test``, the second is offered as ``<ecosystem>-test``."""
    found: dict[str, CheckCommand] = {}
    for name, command in (configured or {}).items():
        found[name] = CheckCommand(name, command.strip(), "config")
    for name, command in _makefile(root):
        found.setdefault(name, CheckCommand(name, command, "Makefile"))
    shadowed = set(found)  # names claimed by config or the Makefile: no ecosystem gets them
    for eco, source, checks in (
        ("python", "pyproject.toml", _python(root)),
        ("node", "package.json", _node(root)),
        ("rust", "Cargo.toml", _cargo(root)),
        ("go", "go.mod", _go(root)),
    ):
        for name, command in checks:
            if name in shadowed:
                continue
            key = name if name not in found else f"{eco}-{name}"
            found.setdefault(key, CheckCommand(key, command, source))
    return list(found.values())


def _read(path: Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > _MANIFEST_LIMIT:
            return None
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _toml(path: Path) -> dict[str, Any]:
    text = _read(path)
    if text is None:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


_TARGET = re.compile(r"^([A-Za-z][A-Za-z0-9_-]{0,40})[ \t]*:(?!=)")
_MAKE_CHECKS = ("test", "lint", "typecheck", "check", "build")


def _makefile(root: Path) -> list[tuple[str, str]]:
    text = _read(root / "Makefile") or _read(root / "makefile")
    if text is None:
        return []
    targets = {m.group(1) for line in text.splitlines() if (m := _TARGET.match(line))}
    return [(t, f"make {t}") for t in _MAKE_CHECKS if t in targets]


def _python(root: Path) -> list[tuple[str, str]]:
    pyproject = _toml(root / "pyproject.toml")
    has_manifest = bool(pyproject) or any(
        (root / f).is_file() for f in ("setup.py", "setup.cfg", "pytest.ini", "tox.ini")
    )
    if not has_manifest:
        return []
    # The project's own virtual environment has its dependencies; a bare interpreter rarely does.
    if (root / ".venv" / "bin" / "python").exists():
        py = ".venv/bin/python"
    elif (root / ".venv" / "Scripts" / "python.exe").exists():
        py = ".venv/Scripts/python.exe"
    else:
        py = "python" if os.name == "nt" else "python3"
    tool = pyproject.get("tool", {}) if isinstance(pyproject.get("tool"), dict) else {}
    deps = str(pyproject.get("project", {})) + str(pyproject.get("dependency-groups", {}))
    out: list[tuple[str, str]] = []
    if (
        "pytest" in tool
        or (root / "pytest.ini").is_file()
        or (root / "conftest.py").is_file()
        or "pytest" in deps
        or (root / "tests").is_dir()
    ):
        out.append(("test", f"{py} -m pytest -q"))
    if "ruff" in tool or (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file():
        out.append(("lint", f"{py} -m ruff check ."))
    mypy = tool.get("mypy")
    if isinstance(mypy, dict) or (root / "mypy.ini").is_file():
        has_files = isinstance(mypy, dict) and bool(mypy.get("files"))
        out.append(("typecheck", f"{py} -m mypy" if has_files else f"{py} -m mypy ."))
    return out


_NODE_SCRIPTS = {
    "test": "test",
    "lint": "lint",
    "typecheck": "typecheck",
    "type-check": "typecheck",
    "check-types": "typecheck",
    "tsc": "typecheck",
    "build": "build",
}


def _node(root: Path) -> list[tuple[str, str]]:
    text = _read(root / "package.json")
    if text is None:
        return []
    try:
        scripts = json.loads(text).get("scripts") or {}
    except (ValueError, AttributeError):
        return []
    if not isinstance(scripts, dict):
        return []
    if (root / "pnpm-lock.yaml").is_file():
        pm = "pnpm"
    elif (root / "yarn.lock").is_file():
        pm = "yarn"
    elif (root / "bun.lockb").is_file() or (root / "bun.lock").is_file():
        pm = "bun"
    else:
        pm = "npm"
    out: list[tuple[str, str]] = []
    taken: set[str] = set()
    for script, name in _NODE_SCRIPTS.items():
        body = scripts.get(script)
        if not isinstance(body, str) or name in taken or "no test specified" in body:
            continue
        taken.add(name)
        out.append((name, f"{pm} run {script}"))
    return out


def _cargo(root: Path) -> list[tuple[str, str]]:
    if not (root / "Cargo.toml").is_file():
        return []
    return [("test", "cargo test"), ("lint", "cargo clippy --all-targets"), ("build", "cargo build")]


def _go(root: Path) -> list[tuple[str, str]]:
    if not (root / "go.mod").is_file():
        return []
    return [("test", "go test ./..."), ("lint", "go vet ./..."), ("build", "go build ./...")]


# ---------------------------------------------------------------------------- digest

# Every pattern is anchored at the start of a line of at most _LINE characters, with bounded
# repetitions: the work per line is bounded, whatever a test suite prints.
_PATH = r"[\w./\\@~+-]{1,240}\.[A-Za-z0-9]{1,8}"
_FAILURE_PATTERNS = [
    re.compile(r"^(?:FAILED|ERROR) \S{1,300}(?: - .{0,200})?"),  # pytest short summary
    re.compile(
        rf"^\s{{0,8}}(?:-->\s)?\.?/?{_PATH}:\d{{1,7}}(?::\d{{1,5}})?:?(?:\s.{{0,240}})?$"
    ),  # file:line[:col]
    re.compile(rf"^{_PATH}\(\d{{1,7}},\d{{1,5}}\): .{{0,240}}"),  # tsc
    re.compile(r"^--- FAIL: \S{1,200}"),  # go test
    re.compile(r"^test \S{1,200} \.\.\. FAILED"),  # cargo test
    re.compile(r"^error(?:\[E\d{1,5}\])?: .{1,240}"),  # rustc, and tools that print `error: ...`
    re.compile(r"^\s{0,4}● .{1,240}"),  # jest / vitest
    re.compile(r"^(?:FAIL|ERROR): \S{1,200} \(.{1,200}\)"),  # unittest
]
_SUMMARY_PATTERNS = [
    re.compile(
        r"^=*\s?(\d{1,7} (?:failed|passed|errors?|skipped|xfailed|xpassed|deselected)\b.{0,200}?) in \d"
    ),
    re.compile(r"^(Tests?:\s.{1,200})"),  # jest / vitest
    re.compile(r"^(test result: .{1,200})"),  # cargo
    re.compile(r"^(Found \d{1,7} errors?.{0,200})"),  # mypy, ruff, tsc
    re.compile(r"^(Success: .{1,200})"),  # mypy
    re.compile(r"^(All checks passed!)"),  # ruff
    re.compile(r"^((?:FAIL|ok)\s+\S{1,200}.{0,60})"),  # go test, per package
    re.compile(r"^(Ran \d{1,7} tests? in .{1,40})"),  # unittest
    re.compile(r"^(FAILED \(.{1,100}\)|OK(?: \(.{1,100}\))?)$"),  # unittest
]


@dataclass(slots=True)
class Digest:
    failures: list[str]
    summary: list[str]
    tail: str


def digest(output: str) -> Digest:
    """The failing tests and error locations, the tools' own summary lines, and the end of ``output``."""
    failures: list[str] = []
    seen: set[str] = set()
    summary: list[str] = []
    lines = output.splitlines()
    for raw in lines:
        line = raw.rstrip()[:_LINE]
        if not line.strip():
            continue
        for p in _SUMMARY_PATTERNS:
            if m := p.match(line):
                summary.append(m.group(1).strip())
                break
        if len(failures) < _MAX_FAILURES and any(p.match(line) for p in _FAILURE_PATTERNS):
            key = line.strip()
            if key not in seen:
                seen.add(key)
                failures.append(key)
    tail = "\n".join(ln[:_LINE] for ln in lines[-_TAIL_LINES:])
    if len(tail) > _TAIL_CHARS:
        tail = "…" + tail[-_TAIL_CHARS:]
    return Digest(failures, summary[-4:], tail)


def render(check: CheckCommand, command: str, ran: Execution) -> ToolResult:
    """The result the model gets (a line when it passed, the digest and the output's end when not) and the
    UI's view of the same values (``display`` kind ``checks``), built side by side from the digest: the view
    is never read back out of the text. The executor keeps the view for replay (core.views)."""
    passed = not ran.timed_out and ran.code == 0
    d = digest(ran.output)
    if ran.timed_out:
        status, state = f"timed out after {ran.timeout:.0f}s", "timed_out"
    elif passed:
        status, state = "passed", "passed"
    else:
        status, state = f"FAILED (exit {ran.code})", "failed"
    log = (
        next((ln for ln in ran.output.splitlines() if ln.startswith("[... ") and "omitted" in ln), None)
        if "bytes of output omitted" in ran.output
        else None
    )  # bash spilled it: where the full log is
    capped = len(d.failures) == _MAX_FAILURES
    view: dict[str, Any] = {
        "kind": "checks",
        "check": check.name,
        "status": state,
        "exit_code": ran.code if not ran.timed_out else None,
        "seconds": round(ran.seconds, 1),
        "command": command,
        "summary": d.summary,
        "failures": d.failures,
        "failures_capped": capped,
        "log": log,
        "tail": None if passed else (d.tail or "(no output)"),
    }
    head = f"check {check.name} {status} in {ran.seconds:.1f}s: {command}"
    counts = "; ".join(d.summary)
    if passed:
        return ToolResult(
            head + (f"\n{counts}" if counts else ""),
            summary=f"{check.name} passed" + (f" · {d.summary[-1][:80]}" if d.summary else ""),
            display=view,
        )
    parts = [head]
    if counts:
        parts.append(counts)
    if d.failures:
        parts.append("Failures and error locations:\n" + "\n".join(f"  {f}" for f in d.failures))
        if capped:
            parts.append(f"  (first {_MAX_FAILURES} shown)")
    if log:
        parts.append(log)
    parts.append("End of the output:\n" + (d.tail or "(no output)"))
    return ToolResult(
        "\n\n".join(parts),
        is_error=True,
        summary=f"{check.name} {status}" + (f" · {d.summary[-1][:80]}" if d.summary else ""),
        display=view,
    )


# ---------------------------------------------------------------------------- the tool


class RunChecksInput(BaseModel):
    check: str = Field(description="Name of the check to run, e.g. test, lint, typecheck, build.")
    args: str | None = Field(
        None,
        description="Extra arguments appended to the check's command, e.g. a test file or `-k name`, to "
        "run part of a suite while iterating. Run the whole check before you call the work done.",
    )
    timeout: float | None = Field(None, description="Timeout in seconds (default 300, max 600).")
    # What this call resolved to, the first time it was asked: the command the user approves is the one
    # that runs, even if the project's files change while the approval is pending.
    _resolved: tuple[CheckCommand, str] | str | None = PrivateAttr(None)


class RunChecks(Tool):
    name = "run_checks"
    description = (
        "Run one of the project's verification commands (tests, lint, type check, build; the system prompt "
        "lists them) and get a digest: passed or failed, counts, failing tests and error locations, the end "
        "of the output. Use it to reproduce a failure before fixing it and to verify a change before saying "
        "it works; prefer it over bash for these commands. It runs the project's code, so like bash it may "
        "need the user's approval."
    )
    Input = RunChecksInput
    rule_kind = "command"
    rule_name = "bash"  # bash's allow and deny rules govern the commands it runs

    def __init__(self) -> None:
        self._bash = Bash()

    def resolve(self, args: RunChecksInput, ctx: ToolContext) -> tuple[CheckCommand, str] | str:
        """(the check, the command line) or why there is none; worked out once per call."""
        if args._resolved is None:
            args._resolved = self._resolve(args, ctx)
        return args._resolved

    def _resolve(self, args: RunChecksInput, ctx: ToolContext) -> tuple[CheckCommand, str] | str:
        checks = project_checks(ctx.root, ctx.settings.checks)
        by_name = {c.name: c for c in checks}
        chosen = by_name.get(args.check.strip())
        if chosen is None:
            known = ", ".join(f"{c.name} ({c.command})" for c in checks)
            if not known:
                return (
                    "This project has no checks bosun can detect. Ask the user for the test command, or add "
                    '[checks] to .bosun/config.toml (test = "pytest -q").'
                )
            return f"Unknown check {args.check!r}. Available: {known}."
        extra = (args.args or "").strip()
        return chosen, f"{chosen.command} {extra}" if extra else chosen.command

    def _bash_input(self, command: str, check: str, timeout: float | None) -> BashInput:
        return BashInput(
            command=command,
            description=f"Run the {check} check",
            timeout=timeout or 300,
            outside_sandbox=False,
        )

    def permission(self, args: RunChecksInput, ctx: ToolContext) -> PermissionCheck:
        resolved = self.resolve(args, ctx)
        if isinstance(resolved, str):  # nothing will run: let run() explain
            return PermissionCheck(Decision.ALLOW, read_only=True)
        check, command = resolved
        return self._bash.permission(self._bash_input(command, check.name, args.timeout), ctx)

    def hook_input(self, args: RunChecksInput, raw: Any, ctx: ToolContext) -> Any:
        resolved = self.resolve(args, ctx)
        base = raw if isinstance(raw, dict) else {}
        return base if isinstance(resolved, str) else {**base, "command": resolved[1]}

    def label(self, args: RunChecksInput) -> str:
        extra = " ".join((args.args or "").split())
        return f"run_checks({args.check}{' ' + extra[:80] if extra else ''})"

    async def run(self, args: RunChecksInput, ctx: ToolContext) -> ToolResult:
        resolved = self.resolve(args, ctx)
        if isinstance(resolved, str):
            return error(resolved, summary="no such check")
        check, command = resolved
        ran = await self._bash.execute(self._bash_input(command, check.name, args.timeout), ctx)
        if isinstance(ran, ToolResult):  # the shell could not start
            return ran
        res = render(check, command, ran)
        if ran.refused_hosts and isinstance(res.content, str):
            res.content += "\n\n" + refused_note(ran.refused_hosts)
        if ran.sandboxed and (ran.timed_out or ran.code != 0) and isinstance(res.content, str):
            again = f"run `{command}` with bash and outside_sandbox: true"
            res.content += "\n\n" + sandbox_note(ctx, again)
        return res


def describe_checks(root: Path, configured: dict[str, str]) -> list[str]:
    """The system prompt's line about the project's checks (empty when there are none)."""
    checks = project_checks(root, configured)
    if not checks:
        return ["Project checks: none detected (ask the user how to test, or use bash)."]
    listed = "; ".join(f"{c.name}: `{c.command}`" for c in checks[:12])
    return [f"Project checks (run with run_checks): {listed}."]
