"""The bash tool.

Permission model: the command is read by a strict lexer (``shell_policy.lex``)
that accepts only an unambiguous subset of bash, and split into simple commands
at ``&&``, ``||``, ``;`` and ``|``. Commands that are provably read-only (``ls``,
``git status``, ``grep`` ...) run without asking; every other simple command
must be covered by an allow rule such as ``bash(npm test:*)`` or be approved.
Anything outside the subset (substitutions, heredocs, comments, braces ...) is
opaque: it always asks and never matches a rule with a pattern. Output
redirection counts as not-read-only. Dangerous patterns get a warning and no
"always allow" offer.

"Read-only" is judged conservatively, because it bypasses approval even in plan
mode and in sub-agents: options of otherwise-safe tools that execute programs
or write files (``rg --pre``, ``sed`` ``e``/``w``, ``sort --compress-program``,
``git -c...``) disqualify a command, and commands that print file contents get
the same rules as ``read_file``: secret files and paths outside the workspace
need approval. This classifier is a convenience, not a sandbox.

Execution: a fresh shell per call (no hidden state between calls) with the
working directory carried over, stdin closed, a process group per command so a
timeout or Ctrl+C kills the whole tree, and head/tail output capture with the
full log spilled to disk when it is large.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import re
import shlex
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, Field

from rein import textio
from rein.core.events import ToolProgress
from rein.core.permissions import Decision, PermissionCheck
from rein.paths import expand_user, outputs_dir
from rein.procutil import group_kwargs, kill_tree, which
from rein.providers import all_key_envs
from rein.tools.base import Tool, ToolContext, ToolResult, error
from rein.tools.shell_policy import (
    Simple,
    danger,
    fragments,
    is_read_only,
    lex,
    split_command,
    suggest_rule,
    unsafe_parts,
)

# The classifier lives in shell_policy; these names stay importable from here.
__all__ = [
    "Bash",
    "BashInput",
    "danger",
    "find_bash",
    "is_read_only",
    "split_command",
    "suggest_rule",
    "wrap_command",
]


class BashInput(BaseModel):
    command: str = Field(description="The shell command to run.")
    description: str | None = Field(
        None, description="5-10 word description of what the command does, for the user."
    )
    timeout: float | None = Field(None, description="Timeout in seconds (default 120, max 600).")


class Bash(Tool):
    name = "bash"
    description = (
        "Run a shell command in a fresh shell. The working directory persists between calls (cd works); "
        "environment changes do not. Use it for builds, tests, git, package managers and other CLI tools. Don't "
        "use it to read, search or edit files: use read_file, grep, glob and edit_file instead. Commands can't "
        "read from stdin, so pass flags for non-interactive use (e.g. --yes). Quote paths containing spaces. "
        "Prefer one command with && over several calls when the steps depend on each other."
    )
    Input = BashInput
    rule_kind = "command"

    def permission(self, args: BashInput, ctx: ToolContext) -> PermissionCheck:
        cmd = args.command.strip()
        title = args.description or "Run shell command"
        warning = danger(cmd)
        deny_subjects = fragments(cmd)  # deny rules apply wherever a command could start
        parts = lex(cmd)
        if parts is None:
            # Outside the subset of bash the classifier models exactly (substitutions, heredocs, comments,
            # control characters...): never read-only, no allow rule with a pattern may match the raw text
            # (`npm test && evil #$(` starts with "npm test"), and no standing rule is offered.
            return PermissionCheck(
                Decision.ASK,
                subjects=[],
                deny_subjects=deny_subjects,
                title=title,
                detail=cmd,
                warning=warning,
            )
        unsafe = _unsafe_parts(parts, ctx)
        subjects = [" ".join(p.texts) for p in parts]
        if not unsafe and warning is None:
            return PermissionCheck(
                Decision.ALLOW, subjects=subjects, deny_subjects=[*subjects, *deny_subjects], read_only=True
            )
        return PermissionCheck(
            Decision.ASK,
            subjects=[" ".join(p) for p in unsafe],
            deny_subjects=[*subjects, *deny_subjects],
            title=title,
            detail=cmd,
            warning=warning,
            suggest=None if warning else suggest_rule(unsafe[0]),
        )

    def label(self, args: BashInput) -> str:
        c = " ".join(args.command.split())
        return f"bash({c[:100] + '…' if len(c) > 100 else c})"

    async def run(self, args: BashInput, ctx: ToolContext) -> ToolResult:
        cfg = ctx.settings.shell
        timeout = min(args.timeout or cfg.timeout_s, cfg.max_timeout_s)
        cwd = ctx.cwd if ctx.cwd.is_dir() else ctx.root
        env = {
            **os.environ,
            "REIN": "1",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "TERM": os.environ.get("TERM", "dumb") if os.name != "nt" else "dumb",
            "PYTHONUNBUFFERED": "1",
        }
        if cfg.scrub_env:  # the harness's own API keys are none of the command's business
            for name in all_key_envs(ctx.settings):
                env.pop(name, None)
        if os.name == "nt":  # Python children print UTF-8 to the pipe instead of the ANSI code page
            env.setdefault("PYTHONIOENCODING", "utf-8")
        _harden_git(env)
        shell = find_bash(cfg.shell)
        if shell is None:
            return error(NO_BASH_HELP, summary="bash not found")
        fd, marker = tempfile.mkstemp(prefix="rein-cwd-")
        os.close(fd)
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                shell,
                "-c",
                wrap_command(args.command, marker),
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **group_kwargs(),
            )
        except OSError as e:
            _read_marker(marker)  # removes it
            return error(f"Could not start {shell}: {e}. {NO_BASH_HELP}", summary="shell failed to start")
        capture = _Capture(ctx, args)
        timed_out = False
        try:
            try:
                await asyncio.wait_for(capture.pump(proc), timeout=timeout)
                # The output may close early (`exec >/dev/null; sleep 600`): the deadline still holds.
                await asyncio.wait_for(proc.wait(), timeout=max(0.05, t0 + timeout - time.monotonic()))
            except TimeoutError:
                timed_out = True
                await _kill_tree(proc)
        except BaseException:  # Ctrl+C / cancellation: never leave orphans behind
            await _kill_tree(proc)
            raise
        finally:
            new_cwd = _read_marker(marker)
        if new_cwd and new_cwd.is_dir():
            ctx.cwd = new_cwd
        output = capture.render()
        code = proc.returncode
        parts = [output if output.strip() else "(no output)"]
        if timed_out:
            parts.append(f"[Command timed out after {timeout:.0f}s and was terminated.]")
        elif code not in (0, None):
            parts.append(f"Exit code: {code}")
        if ctx.cwd != cwd:
            parts.append(f"[Working directory is now {ctx.cwd}]")
        last = [ln for ln in output.strip().splitlines() if ln.strip()]
        if timed_out:
            summary = f"timed out after {timeout:.0f}s"
        elif code:
            summary = f"exit {code}" + (f" · {last[-1][:80]}" if last else "")
        else:
            summary = (
                f"{len(last)} line{'s' if len(last) != 1 else ''} of output · {time.monotonic() - t0:.1f}s"
            )
        return ToolResult("\n".join(parts), is_error=timed_out, summary=summary, preview="\n".join(last[-5:]))


class _Capture:
    """Keep the first and last chunks of output; spill everything to a log when large."""

    HEAD, TAIL = 24_000, 12_000

    def __init__(self, ctx: ToolContext, args: BashInput) -> None:
        self.ctx = ctx
        self.head = bytearray()
        self.tail: collections.deque[bytes] = collections.deque()
        self.tail_len = 0
        self.total = 0
        self.log_path: Path | None = None
        self._log: BinaryIO | None = None
        self._last_emit = 0.0

    async def pump(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(8192):
            self.total += len(chunk)
            rest = chunk
            if len(self.head) < self.HEAD:
                take = self.HEAD - len(self.head)
                self.head += rest[:take]
                rest = rest[take:]
            if rest:
                self.tail.append(rest)
                self.tail_len += len(rest)
            # Open the full log *before* trimming the tail, so no chunk is ever lost.
            if self._log is None and self.total > self.HEAD + self.TAIL:
                self._open_log()
            elif self._log is not None and rest:
                self._log.write(rest)
            while self.tail and self.tail_len - len(self.tail[0]) > self.TAIL:
                self.tail_len -= len(self.tail.popleft())
            now = time.monotonic()
            if now - self._last_emit > 0.25:
                self._last_emit = now
                recent = (self.tail[-1] if self.tail else bytes(self.head)).decode(errors="replace")
                last = [ln for ln in recent.splitlines() if ln.strip()]
                if last:
                    self.ctx.emit(ToolProgress(self.ctx.tool_use_id, last[-1][:200]))
        if self._log:
            self._log.close()

    def _open_log(self) -> None:
        self.log_path = (
            outputs_dir(self.ctx.root) / f"bash-{self.ctx.tool_use_id[-10:] or int(time.time())}.log"
        )
        log = self._log = open(self.log_path, "wb")
        log.write(bytes(self.head))
        for c in self.tail:
            log.write(c)

    def render(self) -> str:
        tail = b"".join(self.tail)
        if self.total <= self.HEAD + self.TAIL:
            return textio.decode_output(bytes(self.head) + tail)
        head = textio.decode_output(bytes(self.head))
        tail = tail[-self.TAIL :]  # the deque may hold up to one extra read chunk
        omitted = self.total - len(self.head) - len(tail)
        where = (
            f" Full log: {self.log_path} (page it with read_file offset/limit or grep)."
            if self.log_path
            else ""
        )
        return (
            f"{head}\n\n[... {omitted:,} bytes of output omitted.{where} ...]\n\n{textio.decode_output(tail)}"
        )


def _unsafe_parts(parts: list[Simple], ctx: ToolContext) -> list[list[str]]:
    """Simple commands that need approval (see :func:`rein.tools.shell_policy.unsafe_parts`)."""
    from rein.tools.fs import allowed_roots

    extra: list[Path] = []
    if os.name == "nt" and (bash := find_bash(ctx.settings.shell.shell)) is not None:
        root = Path(bash).parent.parent  # Git Bash puts its own tools first on PATH
        extra = [root / "usr" / "bin", root / "mingw64" / "bin"]
    return unsafe_parts(
        parts,
        ctx.cwd,
        allowed_roots(ctx),
        extra_dirs=extra,
        to_native=_msys_to_native if os.name == "nt" else str,
    )


def _msys_to_native(raw: str) -> str:
    """Git Bash spells C:\\Users as /c/Users, and expands ~ from $HOME (which may differ from the
    Windows profile Python uses); judge such paths as the Windows paths bash will open."""
    if m := re.match(r"^/([A-Za-z])(/|$)", raw):
        return f"{m.group(1).upper()}:/{raw[3:]}"
    home = os.environ.get("HOME")
    if home and (raw == "~" or raw.startswith(("~/", "~\\"))):
        return _msys_to_native(home.replace("\\", "/")) + raw[1:]
    return raw


def _harden_git(env: dict[str, str]) -> None:
    """Make git ignore bare repositories it merely finds (a cloned repo can ship one whose config runs
    programs on `git status`); explicit --git-dir still works. Git's GIT_CONFIG_COUNT protocol."""
    try:
        n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        n = 0
    env[f"GIT_CONFIG_KEY_{n}"] = "safe.bareRepository"
    env[f"GIT_CONFIG_VALUE_{n}"] = "explicit"
    env["GIT_CONFIG_COUNT"] = str(n + 1)


NO_BASH_HELP = (
    "The bash tool needs a bash shell. On Windows, install Git for Windows (it provides Git Bash) or set "
    'shell.shell = "C:/path/to/bash.exe" in .rein/config.toml; WSL users can run rein inside WSL.'
)


def _default_shell() -> str:
    sh = os.environ.get("SHELL", "")
    if sh.endswith(("bash", "zsh")) and Path(sh).exists():
        return sh
    return "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"


def find_bash(configured: str | None = None) -> str | None:
    """The shell for the bash tool: ``shell.shell``, else $SHELL or /bin/bash, else Git Bash on Windows."""
    if configured:
        p = expand_user(configured)
        if p is not None and p.is_file():
            return str(p)
        return which(configured)
    if os.name != "nt":
        return _default_shell()
    return _git_bash()


def _git_bash() -> str | None:
    """Git for Windows' bash (never the WSL launcher in System32, which runs a different system)."""
    candidates: list[Path] = []
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if base := os.environ.get(var):
            candidates.append(Path(base) / "Git" / "bin" / "bash.exe")
    if local := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(local) / "Programs" / "Git" / "bin" / "bash.exe")
    if git := which("git"):  # <git>/cmd/git.exe or <git>/mingw64/bin/git.exe
        candidates += [up / "bin" / "bash.exe" for up in Path(git).resolve().parents[:3]]
    if found := which("bash"):
        low = found.lower().replace("/", "\\")
        if "\\windows\\system32\\" not in low and "\\windowsapps\\" not in low:
            candidates.append(Path(found))
    return next((str(c) for c in candidates if c.is_file()), None)


def wrap_command(command: str, marker: str) -> str:
    """The script the shell runs: the command, plus an EXIT trap that records the final directory.

    A trap still fires after ``exit N``, ``set -e`` or a trailing backslash in the command, and keeps
    the command's exit status. Git Bash's ``pwd -W`` prints a Windows path (``C:/...``).
    """
    where = shlex.quote(marker.replace("\\", "/"))
    pwd = "{ pwd -W 2>/dev/null || pwd -P; }" if os.name == "nt" else "pwd -P"
    return (
        f"__rein_exit() {{ __rein_ec=$?; {pwd} > {where} 2>/dev/null; exit $__rein_ec; }}\n"
        f"trap __rein_exit EXIT\n{command}\n"
    )


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    await kill_tree(proc, grace=2.0)


def _read_marker(marker: str) -> Path | None:
    try:
        text = textio.decode(Path(marker).read_bytes()).text.strip()
        return Path(text) if text else None
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(marker)


def bash_error(msg: str) -> ToolResult:  # small helper for callers that pre-validate commands
    return error(msg)
