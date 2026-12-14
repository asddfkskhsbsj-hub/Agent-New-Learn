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
import dataclasses
import os
import re
import shlex
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import BaseModel, Field

from bosun import netproxy, sandbox, textio
from bosun.core.events import ToolProgress
from bosun.core.permissions import Decision, PermissionCheck
from bosun.paths import create_new, expand_user, is_within, open_for_write, outputs_dir
from bosun.procutil import group_kwargs, kill_tree, scrub_env, which
from bosun.providers import all_key_envs
from bosun.tools.base import Tool, ToolContext, ToolResult, error
from bosun.tools.gitcheck import harden_env, offline_env
from bosun.tools.shell_policy import (
    Simple,
    danger,
    fragments,
    is_read_only,
    lex,
    push_forms,
    split_command,
    suggest_rule,
    unsafe_parts,
)

# Git Bash parses its command line with Cygwin's rules, which turn \\ into \ inside quotes (Python quotes
# for the MSVC rules): the command would differ from the one approved. A script file passes it unchanged.
SCRIPT_FILE = os.name == "nt"

SANDBOX_ALLOWED = "sandbox (auto_allow)"  # why a command ran without asking: the sandbox contains it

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


@dataclass(slots=True)
class Execution:
    """What running a command produced (see :meth:`Bash.execute`)."""

    output: str  # head and tail of stdout+stderr, with a pointer to the full log when it was cut
    code: int | None
    timed_out: bool
    timeout: float
    seconds: float
    cwd: Path  # the working directory it started in
    sandboxed: bool = False  # it ran in the OS sandbox (bosun.sandbox)
    own_pids: bool = False  # ...with a process table of its own (bubblewrap): ps sees only its processes
    refused_hosts: list[str] = dataclasses.field(default_factory=list)  # the allowlist kept it from these


class BashInput(BaseModel):
    command: str = Field(description="The shell command to run.")
    description: str | None = Field(
        None, description="5-10 word description of what the command does, for the user."
    )
    timeout: float | None = Field(None, description="Timeout in seconds (default 120, max 600).")
    outside_sandbox: bool = Field(
        False,
        description="Run outside the sandbox (always asks the user). Only after a command failed because of "
        "the sandbox: it needed the network, to write outside the project, or a credential.",
    )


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

    def __init__(self, *, sandbox_field: bool = False, for_user: bool = False) -> None:
        # sandbox_field: offer the model `outside_sandbox` (only when [sandbox] is configured, so the tool
        # list stays as it was otherwise). for_user: the user's own `!` commands, which never run sandboxed.
        self.sandbox_field = sandbox_field
        self.for_user = for_user

    def definition(self) -> dict[str, Any]:
        d = super().definition()
        if not self.sandbox_field:
            d["input_schema"].get("properties", {}).pop("outside_sandbox", None)
        return d

    def permission(self, args: BashInput, ctx: ToolContext) -> PermissionCheck:
        check = self._classify(args, ctx)
        if self.for_user or check.decision is Decision.DENY:
            return check
        return _sandbox_verdict(check, args, ctx)

    def _classify(self, args: BashInput, ctx: ToolContext) -> PermissionCheck:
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
        deny_subjects += [f for p in parts for f in push_forms(list(p.texts))]  # (quotes removed by lex)
        if not unsafe and warning is None:
            return PermissionCheck(
                Decision.ALLOW, subjects=subjects, deny_subjects=[*subjects, *deny_subjects], read_only=True
            )
        if any(p.writes or p.redirect_first for p in parts):
            # Rule subjects leave redirections out, so `bash(git diff:*)` would also cover
            # `git diff >> .git/hooks/pre-commit`: a command that writes a file through a redirection
            # matches no patterned allow rule (only a bare `bash` grant) and offers none.
            return PermissionCheck(
                Decision.ASK,
                subjects=[],
                deny_subjects=[*subjects, *deny_subjects],
                title=title,
                detail=cmd,
                warning=warning,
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
        ran = await self.execute(args, ctx)
        if isinstance(ran, ToolResult):  # it could not start
            return ran
        output, code, timeout = ran.output, ran.code, ran.timeout
        parts = [output if output.strip() else "(no output)"]
        if ran.timed_out:
            parts.append(f"[Command timed out after {timeout:.0f}s and was terminated.]")
        elif code not in (0, None):
            parts.append(f"Exit code: {code}")
        if ctx.cwd != ran.cwd:
            parts.append(f"[Working directory is now {ctx.cwd}]")
        if ran.refused_hosts:
            parts.append(refused_note(ran.refused_hosts))
        if ran.own_pids and _lists_processes(args.command):
            parts.append(_own_pids_note(ctx))
        if ran.sandboxed and (ran.timed_out or code not in (0, None)):
            parts.append(sandbox_note(ctx))
        last = [ln for ln in output.strip().splitlines() if ln.strip()]
        if ran.timed_out:
            summary = f"timed out after {timeout:.0f}s"
        elif code:
            summary = f"exit {code}" + (f" · {last[-1][:80]}" if last else "")
        else:
            summary = f"{len(last)} line{'s' if len(last) != 1 else ''} of output · {ran.seconds:.1f}s"
        return ToolResult(
            "\n".join(parts), is_error=ran.timed_out, summary=summary, preview="\n".join(last[-5:])
        )

    async def execute(self, args: BashInput, ctx: ToolContext) -> Execution | ToolResult:
        """Run the command (no permission check: the executor did that): its captured output and exit
        status, or an error result when it could not start."""
        cfg = ctx.settings.shell
        timeout = min(args.timeout or cfg.timeout_s, cfg.max_timeout_s)
        cwd = ctx.cwd if ctx.cwd.is_dir() else ctx.root
        env = {
            **os.environ,
            "BOSUN": "1",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "TERM": os.environ.get("TERM", "dumb") if os.name != "nt" else "dumb",
            "PYTHONUNBUFFERED": "1",
        }
        verdict = self.permission(args, ctx)
        read_only = verdict.read_only
        # The harness's own API keys are none of the command's business; a command that runs without
        # approval (read-only, or contained by the sandbox) needs no credentials at all (GH_TOKEN, AWS_*,
        # the ssh agent, ...).
        scrub_env(
            env,
            all_key_envs(ctx.settings) if cfg.scrub_env else (),
            cfg.scrub_env_extra,
            credentials=read_only or verdict.reason == SANDBOX_ALLOWED,
        )
        if os.name == "nt":  # Python children print UTF-8 to the pipe instead of the ANSI code page
            env.setdefault("PYTHONIOENCODING", "utf-8")
        harden_env(env)
        if read_only:
            offline_env(env)  # (git: no fetch, no LFS download, no credential helper, for what was missed)
        shell = find_bash(cfg.shell, ctx.root)
        if shell is None:
            return error(NO_BASH_HELP, summary="bash not found")
        box = None if self.for_user else sandbox.status(ctx.settings, exclude=[ctx.root])
        if box is not None and box.broken and box.mode == "required":
            return error(
                f'The sandbox is required (sandbox.mode = "required") and unavailable: {box.detail}.',
                summary="no sandbox",
            )
        # (outside_sandbox in required mode never gets here: permission() refuses it; this holds regardless)
        boxed = box is not None and box.active and (box.mode == "required" or not args.outside_sandbox)
        pol: sandbox.Policy | None = None
        if boxed:
            assert box is not None and box.backend is not None
            try:
                pol = await asyncio.to_thread(sandbox.policy, ctx.settings, ctx.root, backend=box.backend)
            except Exception as e:  # never run it unsandboxed instead
                return error(f"Could not prepare the sandbox: {e}", summary="sandbox failed")
        scratch: Path | None = None
        proxy: netproxy.FilterProxy | None = None
        if boxed:  # the marker goes in a directory the sandbox lets the command write
            scratch = Path(tempfile.mkdtemp(prefix="bosun-sbx-"))
            marker = str(scratch / "cwd")
        else:
            fd, marker = tempfile.mkstemp(prefix="bosun-cwd-")
            os.close(fd)
        script = wrap_command(args.command, marker)
        script_file: str | None = None
        t0 = time.monotonic()
        try:
            if SCRIPT_FILE:
                sfd, script_file = tempfile.mkstemp(prefix="bosun-cmd-", suffix=".sh")
                with os.fdopen(sfd, "wb") as f:
                    f.write(script.encode("utf-8"))
                argv = [shell, script_file.replace("\\", "/")]
            else:
                argv = [shell, "-c", script]
            if boxed:
                assert box is not None and box.backend is not None and scratch is not None and pol is not None
                where: Path | int | None = None
                if pol.proxied:  # the allowlist: a filtering proxy for this command's lifetime
                    proxy = netproxy.FilterProxy(netproxy.AllowList.parse(pol.allowed_hosts))
                    if box.backend == "bwrap":
                        where = scratch / "proxy.sock"
                        await proxy.listen_unix(where)
                        port = netproxy.BRIDGE_PORT
                    else:
                        where = port = await proxy.listen_tcp()
                    netproxy.proxy_env(env, f"http://{proxy.credentials}@127.0.0.1:{port}")
                wrapped = sandbox.wrap(
                    box.backend, box.detail, pol, argv, cwd=cwd, scratch=scratch, proxy=where
                )
                argv = wrapped.argv
                env.update(wrapped.env)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **group_kwargs(),
            )
        except BaseException as e:  # nothing it set up may outlive it: the marker, a listening proxy, scratch
            _read_marker(marker)  # removes it
            _remove(script_file)
            if proxy is not None:
                await proxy.close()
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
            if not isinstance(e, OSError | ValueError):  # ValueError: a NUL byte or an unencodable character
                raise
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
            capture.close()
            _remove(script_file)
            new_cwd = _read_marker(marker)
            if proxy is not None:
                await proxy.close()
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
        if new_cwd and new_cwd.is_dir():
            ctx.cwd = new_cwd
        return Execution(
            capture.render(),
            proc.returncode,
            timed_out,
            timeout,
            time.monotonic() - t0,
            cwd,
            sandboxed=boxed,
            own_pids=boxed and box is not None and box.backend == "bwrap",
            refused_hosts=list(proxy.refused) if proxy is not None else [],
        )


# Programs whose answer depends on which processes they can see: in a bubblewrap sandbox that is only the
# command's own, so their result must not pass for the host's.
_PROCESS_PROGRAMS = {
    "ps",
    "pgrep",
    "pidof",
    "pstree",
    "top",
    "htop",
    "lsof",
    "fuser",
    "pkill",
    "kill",
    "killall",
}


def _lists_processes(command: str) -> bool:
    parts = lex(command.strip())
    if parts is None:  # (opaque: say it if one of the names appears at all)
        return any(re.search(rf"(^|[\s;&|/(]){re.escape(p)}(\s|$)", command) for p in _PROCESS_PROGRAMS)
    return any(p.texts and os.path.basename(p.texts[0]) in _PROCESS_PROGRAMS for p in parts)


def _own_pids_note(ctx: ToolContext) -> str:
    pack = ctx.services.pack
    if pack is not None and "probe" in pack.spec.tools:
        how = "use the probe tool (processes; state D for processes waiting on I/O) for the host's"
    elif ctx.settings.sandbox.mode == "required":
        how = "the sandbox is required here, so ask the user to check the host"
    else:
        how = "run it again with outside_sandbox: true for the host's, which asks the user"
    return f"[In the sandbox this command saw only its own processes, not the host's: {how}.]"


def refused_note(hosts: list[str]) -> str:
    """What the model is told when the allowlist kept a command from hosts it asked for."""
    return (
        f"[Network: the sandbox refused {', '.join(hosts)}: not in sandbox.allowed_hosts. If the command "
        "needs it, tell the user which host to allow.]"
    )


def sandbox_note(ctx: ToolContext, again: str = "run it again with outside_sandbox: true") -> str:
    """What the model is told after a sandboxed command failed (the sandbox may be why)."""
    cfg = ctx.settings.sandbox
    note = sandbox.FAILED_NOTE.format(limits=sandbox.limits(cfg.network, cfg.allowed_hosts), again=again)
    if ctx.settings.sandbox.mode == "required":
        note = note.split(" If it failed", 1)[0] + " Commands can't run outside it here.]"
    return note


def _sandbox_verdict(check: PermissionCheck, args: BashInput, ctx: ToolContext) -> PermissionCheck:
    """The classifier's verdict, adjusted for the sandbox: refused outside it when it is required, and
    allowed without asking when it contains the command (``auto_allow``, network off, a command the
    classifier can read and gave no danger warning). Deny rules and plan mode still come first (the engine
    checks them before an allow), and read-only verdicts stay as they are."""
    box = sandbox.status(ctx.settings, exclude=[ctx.root])
    if box.mode == "off":
        return check
    if box.mode == "required" and (args.outside_sandbox or box.broken):
        why = (
            "commands can't run outside it"
            if args.outside_sandbox
            else f"it is unavailable here ({box.detail}), so no command can run"
        )
        return PermissionCheck(
            Decision.DENY, reason=f'The sandbox is required (sandbox.mode = "required"): {why}.'
        )
    if check.decision is not Decision.ASK:
        return check
    if args.outside_sandbox and box.active:
        # Leaving the sandbox is asked every time: an allow rule for the command, bypass mode or a hook's
        # approval was given for it contained, not for it running with all of the user's privileges.
        check.title = f"{check.title} (outside the sandbox)"
        check.always_ask = True
        check.suggest = None
        return check
    if box.broken:
        return check
    if box.auto_allows and check.warning is None and lex(args.command.strip()) is not None:
        return PermissionCheck(
            Decision.ALLOW,
            subjects=check.subjects,
            deny_subjects=check.deny_subjects,
            reason=SANDBOX_ALLOWED,
        )
    check.title = f"{check.title} (in the sandbox)"
    return check


def _redact_file(path: Path, redactor: Any) -> None:
    """Rewrite a saved log with its sensitive values redacted, a megabyte of whole lines at a time."""
    tmp = path.with_name(path.name + ".redacting")
    try:
        with path.open("rb") as src, os.fdopen(create_new(tmp), "wb") as dst:  # (never through a link)
            while block := src.read(1 << 20):
                block += src.readline()  # end on a line boundary
                dst.write(redactor.text(block.decode("utf-8", "replace"))[0].encode("utf-8"))
        tmp.replace(path)
    except OSError:  # can't rewrite it: don't leave the original readable through tools either
        with contextlib.suppress(OSError):
            tmp.unlink()
        with contextlib.suppress(OSError):
            path.unlink()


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
        self.log_error: str | None = None  # the full log couldn't be written (read-only checkout, disk full)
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
            if self._log is None and self.log_error is None and self.total > self.HEAD + self.TAIL:
                self._open_log()
            elif self._log is not None and rest:
                self._write(rest)
            while self.tail and self.tail_len - len(self.tail[0]) > self.TAIL:
                self.tail_len -= len(self.tail.popleft())
            now = time.monotonic()
            if now - self._last_emit > 0.25:
                self._last_emit = now
                recent = (self.tail[-1] if self.tail else bytes(self.head)).decode(errors="replace")
                last = [ln for ln in recent.splitlines() if ln.strip()]
                if last:
                    line = last[-1][:200]
                    if (r := self.ctx.services.redactor) is not None:  # the live line is shown in the UI
                        line = r.text(line)[0]
                    self.ctx.emit(ToolProgress(self.ctx.tool_use_id, line))
        self.close()
        if self.log_path is not None and (r := self.ctx.services.redactor) is not None:
            # The full log is read back by tools (and shown in bosun web): keep it redacted on disk too.
            await asyncio.to_thread(_redact_file, self.log_path, r)

    def close(self) -> None:
        if self._log is not None:
            with contextlib.suppress(OSError):
                self._log.close()
            self._log = None

    def _open_log(self) -> None:
        try:
            path = outputs_dir(self.ctx.root) / f"bash-{self.ctx.tool_use_id[-10:] or int(time.time())}.log"
            self._log = os.fdopen(open_for_write(path), "wb")
        except OSError as e:  # the head and tail are still kept: the command runs on
            self.log_error = str(e)
            return
        self.log_path = path
        self._write(bytes(self.head))
        for c in self.tail:
            self._write(c)

    def _write(self, data: bytes) -> None:
        assert self._log is not None
        try:
            self._log.write(data)
        except OSError as e:
            self.log_error = f"{self.log_path}: {e}"
            self.log_path = None
            self.close()

    def render(self) -> str:
        tail = b"".join(self.tail)
        if self.total <= self.HEAD + self.TAIL:
            return textio.decode_output(bytes(self.head) + tail)
        head = bytes(self.head)
        tail = tail[-self.TAIL :]  # the deque may hold up to one extra read chunk
        enc = textio.output_codec(head, tail, cut=True)  # one codec for both: a character may be split
        omitted = self.total - len(head) - len(tail)
        if self.log_path:
            where = f" Full log: {self.log_path} (page it with read_file offset/limit or grep)."
        elif self.log_error:
            where = f" (The full log couldn't be saved: {self.log_error}.)"
        else:
            where = ""
        return (
            f"{head.decode(enc, 'replace')}\n\n[... {omitted:,} bytes of output omitted.{where} ...]\n\n"
            f"{tail.decode(enc, 'replace')}"
        )


def _unsafe_parts(parts: list[Simple], ctx: ToolContext) -> list[list[str]]:
    """Simple commands that need approval (see :func:`bosun.tools.shell_policy.unsafe_parts`)."""
    from bosun.tools.fs import allowed_roots

    bash = find_bash(ctx.settings.shell.shell, ctx.root)
    if bash is None or not is_bash(bash):
        return [p.texts for p in parts]  # the classifier models bash: in another shell nothing is read-only
    extra: list[Path] = []
    if os.name == "nt":
        root = Path(bash).parent.parent  # Git Bash puts its own tools first on PATH
        extra = [root / "usr" / "bin", root / "mingw64" / "bin"]
    return unsafe_parts(
        parts,
        ctx.cwd if ctx.cwd.is_dir() else ctx.root,  # as run() does: a deleted cwd falls back to the root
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


NO_BASH_HELP = (
    "The bash tool needs a bash shell. On Windows, install Git for Windows (it provides Git Bash) or set "
    'shell.shell = "C:/path/to/bash.exe" in .bosun/config.toml; WSL users can run bosun inside WSL.'
)


def is_bash(shell: str) -> bool:
    return Path(shell).name.lower() in ("bash", "bash.exe")


def _default_shell(root: Path | None = None) -> str:
    """bash: $SHELL when it is bash, else bash on PATH or /bin/bash, and /bin/sh only as a last resort.

    Never zsh, although it is macOS's login shell: the read-only classifier models bash, and zsh reads
    the same text differently (``**/`` recurses into every directory, ``=cmd`` expands to a path). Never
    a bash inside the workspace either (``root``): the agent can rewrite files there, and every command,
    the auto-approved ones included, would run through it.
    """
    outside = [root] if root is not None else []
    sh = os.environ.get("SHELL", "")
    if is_bash(sh) and Path(sh).is_file() and not any(is_within(Path(sh), r) for r in outside):
        return sh
    if found := which("bash", exclude=outside):
        return found
    return "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"


def find_bash(configured: str | None = None, root: Path | None = None) -> str | None:
    """The shell for the bash tool: ``shell.shell``, else bash (see :func:`_default_shell`), else Git
    Bash on Windows; never one found inside ``root``. With a configured shell that isn't bash, no
    command counts as read-only."""
    if configured:
        p = expand_user(configured)
        if p is not None and p.is_file():
            return str(p)
        return which(configured, exclude=[root] if root is not None else [])
    if os.name != "nt":
        return _default_shell(root)
    return _git_bash(root)


def _git_bash(root: Path | None = None) -> str | None:
    """Git for Windows' bash (never the WSL launcher in System32, which runs a different system)."""
    candidates: list[Path] = []
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if base := os.environ.get(var):
            candidates.append(Path(base) / "Git" / "bin" / "bash.exe")
    if local := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(local) / "Programs" / "Git" / "bin" / "bash.exe")
    outside = [root] if root is not None else []
    if git := which("git", exclude=outside):  # <git>/cmd/git.exe or <git>/mingw64/bin/git.exe
        candidates += [up / "bin" / "bash.exe" for up in Path(git).resolve().parents[:3]]
    if found := which("bash", exclude=outside):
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
        f"__bosun_exit() {{ __bosun_ec=$?; {pwd} > {where} 2>/dev/null; exit $__bosun_ec; }}\n"
        f"trap __bosun_exit EXIT\n{command}\n"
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


def _remove(path: str | None) -> None:
    if path:
        with contextlib.suppress(OSError):
            os.unlink(path)
