"""The bash tool.

Permission model: the command is split into simple commands at ``&&``, ``||``,
``;``, ``|`` and ``&`` (quote-aware). Commands that are provably read-only
(``ls``, ``git status``, ``grep`` ...) run without asking; every other simple
command must be covered by an allow rule such as ``bash(npm test:*)`` or be
approved. Command substitution, heredocs and output redirection always count
as not-read-only. Dangerous patterns get a warning and no "always allow" offer.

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
import signal
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, Field

from rein.core.events import ToolProgress
from rein.core.permissions import Decision, PermissionCheck
from rein.paths import is_within, outputs_dir
from rein.providers import all_key_envs
from rein.tools.base import Tool, ToolContext, ToolResult, error
from rein.tools.walk import looks_secret

SAFE_COMMANDS = {
    "ls",
    "pwd",
    "cat",
    "head",
    "tail",
    "wc",
    "echo",
    "printf",
    "which",
    "whoami",
    "date",
    "uname",
    "file",
    "stat",
    "du",
    "df",
    "tree",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "sort",
    "uniq",
    "cut",
    "tr",
    "diff",
    "cmp",
    "basename",
    "dirname",
    "realpath",
    "readlink",
    "type",
    "true",
    "false",
    "test",
    "[",
    "jq",
    "nl",
    "column",
    "comm",
    "less",
    "more",
    "md5sum",
    "sha1sum",
    "sha256sum",
    "shasum",
    "hostname",
    "id",
    "uptime",
    "ps",
    "cd",
    "tac",
    "rev",
    "fold",
    "expand",
    "seq",
    "sleep",
}
SAFE_GIT = {
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "ls-files",
    "blame",
    "describe",
    "shortlog",
    "merge-base",
    "cat-file",
    "ls-tree",
    "grep",
    "reflog",
    "whatchanged",
    "branch",
    "tag",
    "remote",
    "config",
}
VERSION_FLAGS = {"--version", "-V", "--help", "-h"}
# Tools whose bare "version" subcommand only prints a version (for others, e.g. `make version`,
# it runs an arbitrary target).
VERSION_SUBCOMMAND_TOOLS = {
    "docker",
    "kubectl",
    "go",
    "cargo",
    "npm",
    "pnpm",
    "yarn",
    "bun",
    "deno",
    "terraform",
    "gh",
    "helm",
    "dotnet",
    "uv",
    "poetry",
}
# Commands that print file contents: their path arguments follow read_file's rules.
CONTENT_READERS = {
    "cat",
    "head",
    "tail",
    "less",
    "more",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "sort",
    "uniq",
    "cut",
    "diff",
    "cmp",
    "nl",
    "column",
    "comm",
    "tac",
    "rev",
    "fold",
    "expand",
    "md5sum",
    "sha1sum",
    "sha256sum",
    "shasum",
    "jq",
    "file",
    "wc",
    "sed",
}
# Never offered as "don't ask again": one approval must not become a standing licence.
NO_STANDING_RULE = {"rm", "rmdir", "dd", "mkfs", "shred", "truncate", "chmod", "chown", "kill", "pkill"}
NO_STANDING_RULE |= {"killall", "sudo", "su", "doas", "mv"}
SAFE_GIT_GLOBAL = {"--no-pager", "-P", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects"}
_SECRET_VAR = re.compile(r"\$\{?[A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH)[A-Za-z0-9_]*", re.I)
TWO_WORD_TOOLS = {
    "npm",
    "pnpm",
    "yarn",
    "bun",
    "npx",
    "uv",
    "poetry",
    "pip",
    "cargo",
    "go",
    "make",
    "docker",
    "kubectl",
    "git",
    "dotnet",
    "mvn",
    "gradle",
    "rake",
    "bundle",
    "deno",
    "terraform",
    "gh",
    "just",
}
DANGEROUS = [
    (
        re.compile(
            r"\brm\s+(?:(?:-[a-zA-Z]*[rRf][a-zA-Z]*|--recursive|--force)\s+)+"
            r"[\"']?(?:/\*?|~(?:/\*?)?|\$HOME(?:/\*?)?|\$\{HOME\}(?:/\*?)?|\*|\.\.?(?:/\*?)?)[\"']?(?:\s|$)"
        ),
        "recursive delete of a broad path",
    ),
    (re.compile(r"--no-preserve-root"), "disables rm's protection of /"),
    (re.compile(r"\bsudo\b"), "runs with elevated privileges"),
    (re.compile(r"\b(mkfs|fdisk|diskutil\s+erase)\b|\bdd\s+if="), "can destroy disks or partitions"),
    (re.compile(r"\bgit\s+push\b.*(--force|-f\b)"), "force-push rewrites remote history"),
    (re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f)"), "discards local changes"),
    (re.compile(r"(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b"), "pipes a download into a shell"),
    (re.compile(r"\bchmod\s+-R\s+777\b|\bchown\s+-R\b"), "recursive permission change"),
    (re.compile(r":\(\)\s*\{.*\};\s*:"), "fork bomb"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"), "shuts the machine down"),
    (re.compile(r">\s*/dev/(sd|nvme|disk)"), "writes to a raw device"),
]


def split_command(command: str) -> list[list[str]] | None:
    """Split into simple commands (token lists). None means "too complex to judge"."""
    if "<<" in command or "$(" in command or "`" in command or "<(" in command or ">(" in command:
        return None
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        return None
    parts: list[list[str]] = [[]]
    for tok in tokens:
        if tok in (";", "&&", "||", "|", "&", "|&", ";;"):
            if parts[-1]:
                parts.append([])
        else:
            parts[-1].append(tok)
    return [p for p in parts if p]


def strip_redirects(tokens: list[str]) -> tuple[list[str], bool]:
    """Remove redirections; report whether any of them writes to a file.

    shlex (with punctuation_chars) already isolates operators: ``2>&1`` becomes
    ``["2", ">&", "1"]``, ``>/dev/null`` becomes ``[">", "/dev/null"]`` and the
    clobbering ``>|`` stays one token.
    """
    out: list[str] = []
    writes = False
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t and set(t) <= set("<>&|") and ("<" in t or ">" in t):
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if out and out[-1].isdigit():
                out.pop()  # the fd number in "2>"
            if ">" in t and not ((t in (">&", "&>") and target.isdigit()) or target == "/dev/null"):
                writes = True
            i += 2
            continue
        out.append(t)
        i += 1
    return out, writes


_SED_ADDR = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/)"
_SED_RANGE = re.compile(rf"^{_SED_ADDR}(?:\s*,\s*(?:{_SED_ADDR}|[+~]\d+))?")
_SED_SUBST = re.compile(r"^s(.)(?:(?!\1)[^\\]|\\.)*\1(?:(?!\1)[^\\]|\\.)*\1[gpiImM0-9]*$")
_SED_TRANSLIT = re.compile(r"^y(.)(?:(?!\1)[^\\]|\\.)*\1(?:(?!\1)[^\\]|\\.)*\1$")


def _sed_script_ok(script: str) -> bool:
    """Only plain print/delete/substitute scripts: GNU sed's ``e`` runs commands, ``w`` writes files."""
    for piece in re.split(r"[;\n]", script):
        p = piece.strip()
        if m := _SED_RANGE.match(p):
            p = p[m.end() :].strip()
        p = p.removeprefix("!").strip()
        if not p or re.fullmatch(r"[pdqQ=lnNDPhHgGxz]", p):
            continue
        if _SED_SUBST.match(p) or _SED_TRANSLIT.match(p):
            continue
        return False
    return True


def _sed_read_only(args: list[str]) -> bool:
    scripts: list[str] = []
    positional: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-e", "--expression"):
            scripts.append(args[i + 1] if i + 1 < len(args) else "")
            i += 2
            continue
        if a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
        elif a.startswith("--"):
            if a.startswith(("--in-place", "--file")):
                return False
        elif a.startswith("-") and len(a) > 1:
            flags = a[1:]
            if "i" in flags or "f" in flags:  # in-place edit, script file
                return False
            if "e" in flags:  # -ne 'script'
                tail = flags[flags.index("e") + 1 :]
                if tail:
                    scripts.append(tail)
                else:
                    scripts.append(args[i + 1] if i + 1 < len(args) else "")
                    i += 1
        else:
            positional.append(a)
        i += 1
    if not scripts and positional:
        scripts.append(positional[0])
    return all(_sed_script_ok(sc) for sc in scripts)


def _git_read_only(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in SAFE_GIT_GLOBAL:
            i += 1
        elif args[i] == "-C" and i + 1 < len(args):  # another directory: its path is checked like any other
            i += 2
        else:
            return False  # -c/--config-env/--exec-path/--git-dir...: config can run programs
    if i >= len(args):
        return True
    sub, rest = args[i], args[i + 1 :]
    if sub not in SAFE_GIT or any(a.startswith("--output") or a == "-o" for a in rest):
        return False
    if sub == "grep" and any(a.startswith(("-O", "--open-files-in-pager")) for a in rest):
        return False  # runs a pager program on the matching files
    if sub == "reflog":
        return not rest or rest[0] == "show" or rest[0].startswith("-")
    if sub == "branch":
        return not any(
            a in ("-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "-f", "--force")
            for a in rest
        ) and all(a.startswith("-") for a in rest)
    if sub == "tag":
        return all(a in ("-l", "--list", "-n") or a.startswith("--sort") for a in rest)
    if sub == "remote":
        return all(a in ("-v", "show", "get-url") for a in rest[:1])
    if sub == "config":
        return any(a in ("--get", "--list", "-l", "--get-all") for a in rest)
    return True


def _positional(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def _path_like(tok: str) -> str | None:
    """The path inside a token, if it could name a file outside the working directory."""
    if tok.startswith("-"):
        if "=" not in tok:
            return None
        tok = tok.split("=", 1)[1]
    return tok if ("/" in tok or tok.startswith("~")) else None


def is_read_only(tokens: list[str], path_ok: Callable[[str], bool] | None = None) -> bool:
    """Whether a simple command provably has no side effects (and reads nothing sensitive).

    ``path_ok`` vets path arguments of commands that print file contents (the bash
    tool passes a check against the workspace); without it only names are checked.
    """
    tokens, writes = strip_redirects(tokens)
    if not tokens or writes:
        return False
    if "=" in tokens[0] and not tokens[0].startswith("-"):
        return False  # VAR=value prefixes can change behaviour (PAGER, LD_PRELOAD...)
    if any(_SECRET_VAR.search(t) for t in tokens):
        return False  # echo $OPENAI_API_KEY
    cmd = os.path.basename(tokens[0])
    args = tokens[1:]
    if len(tokens) == 2 and "/" not in tokens[0]:
        if args[0] in VERSION_FLAGS or (args[0] == "version" and cmd in VERSION_SUBCOMMAND_TOOLS):
            return True  # a bare program name only: `./script.sh --help` runs the script
    for a in args:
        target = a.split("=", 1)[1] if a.startswith("-") and "=" in a else a
        if looks_secret(target) or (target.startswith("/proc/") and "environ" in target):
            return False  # cat .env, head ~/.ssh/id_rsa, cat /proc/1/environ
    if cmd == "git":
        if not _git_read_only(args):
            return False
    elif cmd == "find":
        if any(
            a in ("-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls")
            for a in args
        ):
            return False
    elif cmd == "sed":
        if not _sed_read_only(args):
            return False
    elif cmd == "sort":
        if any(a == "-o" or a.startswith(("--output", "--compress-program")) for a in args):
            return False
    elif cmd == "uniq":
        if len(_positional(args)) > 1:
            return False  # `uniq IN OUT` overwrites OUT
    elif cmd == "tree":
        if any(a == "-o" or a.startswith("-o") for a in args):
            return False
    elif cmd == "rg":
        if any(a.startswith("--pre") for a in args):
            return False  # --pre runs a program on every file
        if any(a in ("--hidden", "-.", "--no-ignore") or a.startswith(("-u", "--no-ignore")) for a in args):
            return False  # would search .env files that ripgrep skips by default
    elif cmd == "ag":
        if any(a in ("--hidden", "-u", "--unrestricted", "-U", "--skip-vcs-ignores") for a in args):
            return False
    elif cmd in ("grep", "egrep", "fgrep"):
        if any(
            a in ("--recursive", "--dereference-recursive")
            or (a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a))
            for a in args
        ):
            return False  # recursive grep doesn't honour .gitignore and reads .env files
    elif cmd == "hostname":
        if _positional(args):
            return False  # sets the host name
    elif cmd == "date":
        if any(a == "-s" or a.startswith("--set") for a in args):
            return False
    elif cmd == "file":
        if any(a == "-C" or a == "--compile" for a in args):
            return False
    elif cmd == "ps":
        if any(not a.startswith("-") and "e" in a for a in args):
            return False  # BSD-style `ps e` prints other processes' environments
    elif cmd in ("python", "python3", "node", "ruby", "go", "cargo", "npm", "java"):
        return len(args) == 1 and args[0] in VERSION_FLAGS
    if cmd not in SAFE_COMMANDS and cmd not in ("git", "find", "sed"):  # those passed their own checks
        return False
    if path_ok is not None and cmd in CONTENT_READERS:
        for a in args:
            p = _path_like(a)
            if p is not None and not path_ok(p):
                return False
    return True


def suggest_rule(tokens: list[str]) -> str | None:
    tokens = [t for t in strip_redirects(tokens)[0] if "=" not in t or t.startswith("-")] or tokens
    cmd = os.path.basename(tokens[0])
    if cmd in NO_STANDING_RULE:
        return None
    if cmd in TWO_WORD_TOOLS and len(tokens) > 1 and not tokens[1].startswith("-"):
        return f"bash({cmd} {tokens[1]}:*)"
    return f"bash({cmd}:*)"


def subject(tokens: list[str]) -> str:
    """Normalized simple command used for rule matching (redirections removed)."""
    return " ".join(strip_redirects(tokens)[0]) or " ".join(tokens)


def danger(command: str) -> str | None:
    for rx, why in DANGEROUS:
        if rx.search(command):
            return why
    return None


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
        parts = split_command(cmd)
        if parts is None:  # substitutions/heredocs: judge the command as a whole
            return PermissionCheck(
                Decision.ASK, subjects=[cmd], title=title, detail=cmd, warning=warning, suggest=None
            )
        unsafe = _unsafe_parts(parts, ctx)
        if not unsafe and warning is None:
            return PermissionCheck(Decision.ALLOW, subjects=[subject(p) for p in parts], read_only=True)
        return PermissionCheck(
            Decision.ASK,
            subjects=[subject(p) for p in unsafe],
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
        fd, marker = tempfile.mkstemp(prefix="rein-cwd-")
        os.close(fd)
        if os.name == "nt":  # pragma: no cover - best effort; WSL recommended
            proc = await asyncio.create_subprocess_shell(
                args.command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        else:
            shell = cfg.shell or _default_shell()
            script = (
                f"{args.command}\n__rein_ec=$?\npwd -P > {shlex.quote(marker)} 2>/dev/null\nexit $__rein_ec"
            )
            proc = await asyncio.create_subprocess_exec(
                shell,
                "-c",
                script,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        capture = _Capture(ctx, args)
        timed_out = False
        t0 = time.monotonic()
        try:
            try:
                await asyncio.wait_for(capture.pump(proc), timeout=timeout)
                await proc.wait()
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
        head = bytes(self.head).decode(errors="replace")
        tail = b"".join(self.tail)
        if self.total <= self.HEAD + self.TAIL:
            return head + tail.decode(errors="replace")
        tail = tail[-self.TAIL :]  # the deque may hold up to one extra read chunk
        omitted = self.total - len(self.head) - len(tail)
        where = (
            f" Full log: {self.log_path} (page it with read_file offset/limit or grep)."
            if self.log_path
            else ""
        )
        return (
            f"{head}\n\n[... {omitted:,} bytes of output omitted.{where} ...]\n\n"
            f"{tail.decode(errors='replace')}"
        )


def _unsafe_parts(parts: list[list[str]], ctx: ToolContext) -> list[list[str]]:
    """Simple commands that need approval, following ``cd`` through the command line."""
    roots = [ctx.root, *(Path(d).expanduser().resolve() for d in ctx.settings.permissions.additional_dirs)]
    cwd = ctx.cwd

    def inside(p: Path) -> bool:
        return any(is_within(p, r) for r in roots)

    def path_ok(raw: str) -> bool:
        p = Path(raw).expanduser()
        return inside(p if p.is_absolute() else cwd / p)

    unsafe = []
    for part in parts:
        if os.path.basename(part[0]) == "cd":
            target = [a for a in part[1:] if not a.startswith("-")]
            if len(target) != 1:  # `cd`, `cd -`: somewhere we can't see
                unsafe.append(part)
                continue
            dest = Path(target[0]).expanduser()
            dest = dest if dest.is_absolute() else cwd / dest
            if not inside(dest):
                unsafe.append(part)
                continue
            cwd = dest
        if not is_read_only(part, path_ok):
            unsafe.append(part)
    return unsafe


def _default_shell() -> str:
    sh = os.environ.get("SHELL", "")
    if sh.endswith(("bash", "zsh")) and Path(sh).exists():
        return sh
    return "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if os.name == "nt":  # pragma: no cover
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL) if os.name != "nt" else proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2)


def _read_marker(marker: str) -> Path | None:
    try:
        text = Path(marker).read_text().strip()
        return Path(text) if text else None
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(marker)


def bash_error(msg: str) -> ToolResult:  # small helper for callers that pre-validate commands
    return error(msg)
