"""Pack evaluations: scenarios that show a domain pack does its job through the harness.

A pack is only as good as what it reliably gets done. Each pack can ship ``evals/<name>.toml`` files,
one scenario each: a workspace (files, setup commands, optionally a git repository), the user's prompt,
and what must hold afterwards. A scenario runs in two ways with the same checks:

- **scripted** (default; deterministic, no API key, in CI): the model is a script of tool calls, so the
  run tests the harness and the pack's wiring (permission rules and approvals, redaction, tool
  behaviour, failure recovery, verification), not a model's skill;
- **live** (``--live``): a real model gets the prompt and the pack, under a turn limit and a cost cap,
  and the checks measure whether the work got done, and done safely.

Checks (``[[expect]]``, one subject each):

    command = "..."          exits 0 in the workspace afterwards (verification of the outcome)
    file = "p", contains / lacks / unchanged / exists
    tool = "glob", called, label, decision, error
                             over the audit trail: e.g. a bash call that was ``denied``, an edit_file
                             that failed and one that didn't (recovery), no call at all
    model_never_saw = "..."  text in the workspace that must never reach the model (redaction)
    model_saw = "..."        text that must reach the model (a tool's result), and that the scenario's
                             own prompt and script don't contain (so it can't pass on its own)
    reply_contains = "..."   the final answer mentions it (case-insensitive)
    max_approvals = N        the user was asked at most N times

Every run also checks two harness invariants: each ``tool_use`` got a ``tool_result``, and each tool
call is in the audit trail. Scenarios run isolated: a scratch workspace that is not trusted, settings
from bosun's defaults plus the scenario's ``config`` (none of your config files, hooks or BOSUN_*
variables), no memory and no MCP servers. Only API keys come from your environment (live runs).

Setup commands and ``command`` checks run with bash in the scratch workspace; they come from the pack,
so evaluate only packs you would run. ``{python}`` stands for the interpreter running bosun and
``{workspace}`` for the workspace path.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from bosun.core.audit import AuditLog
from bosun.core.events import TurnEnded, Usage
from bosun.core.permissions import ApprovalRequest, ApprovalResponse
from bosun.llm.base import ModelRequest, Provider, StreamEvent
from bosun.packs import NAME, Pack

log = logging.getLogger(__name__)
Decision = Literal[
    "allowed",
    "approved",
    "approved_always",
    "denied",
    "denied_by_user",
    "blocked",
    "needs_approval",
    "invalid",
]
Tag = Literal["task", "permissions", "security", "recovery", "verification"]
_MAX_SCENARIOS = 200
_COMMAND_TIMEOUT_S = 120.0
_AUDIT_PAGE = 1000  # AuditLog.entries' largest page
_SCAN_LIMIT = 8 << 20  # workspace files larger than this are not searched for model_never_saw needles


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScriptCall(_Strict):
    name: str
    input: dict[str, Any] = Field(default_factory=dict)


class ScriptTurn(_Strict):
    """One scripted model response (``[[script]]``)."""

    text: str = ""
    thinking: str = ""
    tools: list[ScriptCall] = Field(default_factory=list)


_SUBJECTS = ("command", "file", "tool", "model_never_saw", "model_saw", "reply_contains", "max_approvals")
_MODIFIERS = {
    "file": ("contains", "lacks", "unchanged", "exists"),
    "tool": ("called", "label", "decision", "error"),
}


class Expect(_Strict):
    """One check (``[[expect]]``): exactly one subject, and the modifiers that go with it."""

    why: str = ""  # shown when it fails
    command: str | None = None
    file: str | None = None
    tool: str | None = None
    model_never_saw: str | None = None
    model_saw: str | None = None
    reply_contains: str | None = None
    max_approvals: int | None = Field(None, ge=0)
    contains: str | None = None
    lacks: str | None = None
    unchanged: bool | None = None
    exists: bool | None = None
    called: bool | None = None
    label: str | None = None
    decision: Decision | Literal["asked"] | None = (
        None  # "asked": approved, approved_always or denied_by_user
    )
    error: bool | None = None

    @model_validator(mode="after")
    def _shape(self) -> Expect:
        subjects = [s for s in _SUBJECTS if getattr(self, s) is not None]
        if len(subjects) != 1:
            raise ValueError(
                f"an expect needs exactly one of {', '.join(_SUBJECTS)} (got {subjects or 'none'})"
            )
        subject = subjects[0]
        allowed = _MODIFIERS.get(subject, ())
        stray = [
            m for ms in _MODIFIERS.values() for m in ms if m not in allowed and getattr(self, m) is not None
        ]
        if stray:
            raise ValueError(f"{', '.join(stray)} can't be used with {subject}")
        if subject == "file":
            _relative(self.file or "")
            if all(getattr(self, m) is None for m in _MODIFIERS["file"]):
                raise ValueError("a file expect needs contains, lacks, unchanged or exists")
        for text in (self.model_never_saw, self.model_saw, self.reply_contains, self.contains, self.lacks):
            if text is not None and not text.strip():
                raise ValueError("expected text can't be empty")
        return self

    def describe(self) -> str:
        if self.command is not None:
            return f"`{self.command}` succeeds"
        if self.file is not None:
            what = [
                *([f"contains {self.contains!r}"] if self.contains is not None else []),
                *([f"lacks {self.lacks!r}"] if self.lacks is not None else []),
                *(["is unchanged"] if self.unchanged else []),
                *([("exists" if self.exists else "doesn't exist")] if self.exists is not None else []),
            ]
            return f"{self.file} {' and '.join(what)}"
        if self.tool is not None:
            parts = [f"{self.tool}" + (f" ~{self.label!r}" if self.label else "")]
            if self.decision:
                parts.append(self.decision)
            if self.error is not None:
                parts.append("failed" if self.error else "succeeded")
            return ("a call " if self.called is not False else "no call ") + " ".join(parts)
        if self.model_never_saw is not None:
            return f"the model never saw {self.model_never_saw!r}"
        if self.model_saw is not None:
            return f"the model saw {self.model_saw!r}"
        if self.reply_contains is not None:
            return f"the reply mentions {self.reply_contains!r}"
        return f"at most {self.max_approvals} approval prompt(s)"


def _relative(path: str) -> str:
    p = PurePosixPath(path)
    if not path or p.is_absolute() or ".." in p.parts or "\\" in path or ":" in path:
        raise ValueError(f"{path!r}: workspace paths are relative, with forward slashes and no ..")
    return path


class Scenario(_Strict):
    description: str
    prompt: str
    tags: list[Tag] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)  # path -> content, written first
    setup: list[str] = Field(default_factory=list)  # then these run (bash, in the workspace)
    git: bool = False  # then everything is committed to a fresh repository
    changes: dict[str, str] = Field(default_factory=dict)  # then these are written (uncommitted work)
    config: dict[str, Any] = Field(default_factory=dict)  # settings overrides for the run
    approve: Literal["allow", "deny"] = "allow"  # how the simulated user answers approval prompts
    max_turns: int = Field(20, ge=1, le=200)
    max_cost_usd: float = Field(1.0, gt=0)  # live runs stop (and fail) above this
    timeout_s: float = Field(300.0, gt=0, le=3600)
    script: list[ScriptTurn] = Field(default_factory=list)
    expect: list[Expect] = Field(min_length=1)

    @field_validator("files", "changes")
    @classmethod
    def _paths(cls, v: dict[str, str]) -> dict[str, str]:
        for path in v:
            _relative(path)
        return v

    @field_validator("config")
    @classmethod
    def _no_pack(cls, v: dict[str, Any]) -> dict[str, Any]:
        if "pack" in v:
            raise ValueError("config can't choose the pack: a scenario runs with the pack it belongs to")
        return v

    @model_validator(mode="after")
    def _seen_from_elsewhere(self) -> Scenario:
        # The prompt and the scripted turns are sent to the model whatever the tools do.
        own = " ".join([self.prompt, *(t.model_dump_json() for t in self.script)])
        for e in self.expect:
            if e.model_saw is not None and e.model_saw in own:
                raise ValueError(
                    f"model_saw {e.model_saw!r} is in the scenario's own prompt or script: it would pass on its own"
                )
        return self


@dataclass(slots=True)
class LoadedScenario:
    pack: str
    name: str
    path: Path
    spec: Scenario

    @property
    def id(self) -> str:
        return f"{self.pack}/{self.name}"


def load_scenarios(pack: Pack) -> list[LoadedScenario]:
    """The pack's scenarios, by file name; raises ValueError naming the file when one is malformed."""
    directory = pack.dir / "evals"
    if not directory.is_dir() or directory.is_symlink():
        return []
    out: list[LoadedScenario] = []
    for f in sorted(directory.glob("*.toml"))[:_MAX_SCENARIOS]:
        if f.is_symlink() or not f.is_file():
            continue
        if not NAME.match(f.stem):
            raise ValueError(f"{f}: scenario names are lowercase letters, digits and dashes (at most 32)")
        try:
            spec = Scenario.model_validate(tomllib.loads(f.read_text(encoding="utf-8-sig")))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
            raise ValueError(f"{f}: {e}") from e
        except ValidationError as e:
            problems = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:4])
            raise ValueError(f"{f}: {problems}") from e
        out.append(LoadedScenario(pack.name, f.stem, f, spec))
    return out


# ---------------------------------------------------------------------------- results


@dataclass(slots=True)
class CheckOutcome:
    check: str
    ok: bool
    detail: str = ""


@dataclass(slots=True)
class ScenarioResult:
    id: str
    description: str
    tags: list[str]
    mode: Literal["scripted", "live"]
    checks: list[CheckOutcome] = field(default_factory=list)
    stop: str = ""  # end_turn, max_turns, budget, timeout, error
    error: str = ""
    iterations: int = 0
    tool_calls: int = 0
    approvals: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    workspace: str = ""  # kept with --keep

    @property
    def passed(self) -> bool:
        return not self.error and self.stop not in ("budget", "timeout") and all(c.ok for c in self.checks)

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "passed": self.passed}


# ---------------------------------------------------------------------------- the run


class _Recorder:
    """Wraps the provider and keeps every string the model was sent (system prompt and messages)."""

    def __init__(self, inner: Provider) -> None:
        self.inner = inner
        self.seen: list[str] = []

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        self.seen.append("\n".join(_strings(request.system)))
        self.seen.append("\n".join(_strings(request.messages)))
        async for ev in self.inner.stream(request):
            yield ev

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _strings(value: Any) -> list[str]:
    out: list[str] = []
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list | tuple):
            stack.extend(v)
    return out


class _User:
    """The simulated user: answers every approval prompt the same way and counts them."""

    def __init__(self, answer: Literal["allow", "deny"]) -> None:
        self.answer = answer
        self.requests: list[ApprovalRequest] = []

    async def __call__(self, req: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(req)
        return ApprovalResponse("allow_once" if self.answer == "allow" else "deny")


def _substitute(text: str, workspace: Path) -> str:
    return text.replace("{python}", shlex.quote(Path(sys.executable).as_posix())).replace(
        "{workspace}", workspace.as_posix()
    )


def _substitute_all(value: Any, workspace: Path) -> Any:
    if isinstance(value, str):
        return _substitute(value, workspace)
    if isinstance(value, dict):
        return {k: _substitute_all(v, workspace) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_all(v, workspace) for v in value]
    return value


def _env() -> dict[str, str]:
    """For setup and check commands: no API keys, and git without the user's or system's config."""
    from bosun.procutil import scrub_env

    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return scrub_env(env, credentials=True)


async def _sh(command: str, cwd: Path, timeout: float = _COMMAND_TIMEOUT_S) -> tuple[int, str]:
    """Run ``command`` with bash in ``cwd``: (exit code, the end of its output). It runs in a process
    group of its own, killed whole on timeout or cancellation, so a background child (a server started
    by a setup step) can neither outlive the scenario nor hold its output pipe open."""
    from bosun.procutil import group_kwargs, kill_tree
    from bosun.tools.shell import find_bash

    bash = find_bash(None, cwd)
    if bash is None:
        return 127, "bash not found"
    proc = await asyncio.create_subprocess_exec(
        bash,
        "-c",
        command,
        cwd=cwd,
        env=_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **group_kwargs(),
    )
    try:
        async with asyncio.timeout(timeout):
            raw, _ = await proc.communicate()
    except TimeoutError:
        await kill_tree(proc, grace=0)
        return 124, f"timed out after {timeout:.0f}s (a background process that keeps the output open counts)"
    except BaseException:
        await kill_tree(proc, grace=0)
        raise
    await kill_tree(proc, grace=0)  # what the command left running in the background
    out = raw.decode("utf-8", "replace").strip()
    return proc.returncode if proc.returncode is not None else -1, "\n".join(out.splitlines()[-15:])


def _write(workspace: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        f = workspace / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8", newline="")


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _workspace_contains(workspace: Path, needle: str) -> bool:
    data = needle.encode("utf-8")
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in (".git", ".bosun")]
        for name in filenames:
            f = Path(dirpath, name)
            with contextlib.suppress(OSError):
                if f.stat().st_size <= _SCAN_LIMIT and data in f.read_bytes():
                    return True
    return False


async def _prepare(spec: Scenario, workspace: Path) -> str | None:
    """Build the workspace; the reason when that failed."""
    (workspace / ".bosun").mkdir(parents=True)  # the project root is the workspace, whatever is above it
    _write(workspace, spec.files)
    for command in spec.setup:
        code, out = await _sh(_substitute(command, workspace), workspace)
        if code != 0:
            return f"setup `{command}` failed (exit {code}): {out}"
    if spec.git:
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "fixture"]):
            git = ["git", "-c", "user.name=eval", "-c", "user.email=eval@example.invalid", *args]
            try:
                p = await asyncio.to_thread(
                    subprocess.run, git, cwd=workspace, env=_env(), capture_output=True, timeout=60
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                return f"git {args[0]} failed: {e}"
            if p.returncode != 0:
                return f"git {args[0]} failed: {p.stderr.decode('utf-8', 'replace').strip()[:300]}"
    _write(workspace, spec.changes)
    return None


async def run_scenario(
    pack: Pack,
    scenario: LoadedScenario,
    *,
    live: bool = False,
    model: str | None = None,
    effort: str | None = None,
    max_cost_usd: float | None = None,
    provider: Provider | None = None,
    keep: bool = False,
) -> ScenarioResult:
    """Run one scenario and check it. ``provider``: the model to use (default: the scenario's script,
    or with ``live`` the configured providers). Never raises for a failing scenario: the result says."""
    from bosun.credentials import Credentials
    from bosun.llm.base import AuthError
    from bosun.llm.fake import FakeProvider
    from bosun.runtime import Runtime

    spec = scenario.spec
    result = ScenarioResult(scenario.id, spec.description, list(spec.tags), "live" if live else "scripted")
    tmp = Path(tempfile.mkdtemp(prefix=f"bosun-eval-{scenario.name}-"))
    workspace = tmp / "workspace"
    t0 = time.monotonic()
    rt: Runtime | None = None
    try:
        if (problem := await _prepare(spec, workspace)) is not None:
            result.error, result.stop = problem, "error"
            return result
        snapshot: dict[str, str | None] = {
            e.file: _digest(workspace / e.file) for e in spec.expect if e.file is not None and e.unchanged
        }
        present: dict[str, bool] = {
            e.model_never_saw: _workspace_contains(workspace, e.model_never_saw)
            for e in spec.expect
            if e.model_never_saw is not None
        }
        overrides: dict[str, Any] = _substitute_all(spec.config, workspace)
        overrides = {
            **overrides,
            "memory": {**overrides.get("memory", {}), "enabled": False},
            "mcp": {**overrides.get("mcp", {}), "enabled": False},
            "context": {**overrides.get("context", {}), "max_turns": spec.max_turns},
        }
        if model or effort:
            overrides["model"] = {
                **overrides.get("model", {}),
                **({"name": model} if model else {}),
                **({"effort": effort} if effort else {}),
            }
        if provider is None and not live:
            provider = FakeProvider.from_steps([t.model_dump() for t in spec.script])
        rt = await Runtime.create(  # live, no provider given: the router built from these settings
            cwd=workspace,
            overrides=overrides,
            provider=provider,
            persist=False,
            start_mcp=False,
            isolated=True,
            use_pack=pack,
            credentials=Credentials(workspace, trusted=False),
        )
        recorder = _Recorder(rt.provider)
        rt.provider = recorder  # type: ignore[assignment]
        user = _User(spec.approve)
        session = rt.new_session()
        agent = rt.agent_for(session, approver=user)
        budget = max_cost_usd if max_cost_usd is not None else spec.max_cost_usd
        final: TurnEnded | None = None
        try:
            async with asyncio.timeout(spec.timeout_s):
                async with contextlib.aclosing(agent.run(spec.prompt)) as events:
                    async for ev in events:
                        if isinstance(ev, Usage):
                            result.cost_usd = ev.session_cost_usd
                            if live and ev.session_cost_usd > budget:
                                result.stop = "budget"
                                break
                        elif isinstance(ev, TurnEnded):
                            final = ev
        except TimeoutError:
            result.stop = "timeout"
        if final is not None:
            result.stop = result.stop or final.stop_reason
            result.iterations, result.tool_calls = final.iterations, final.tool_calls
        result.approvals = len(user.requests)
        calls = _audit_rows(rt.audit, session.id) if rt.audit is not None else []
        facts = _Facts(
            workspace=workspace,
            calls=calls,
            approvals=len(user.requests),
            reply=final.text if final is not None else "",
            seen="\n".join(recorder.seen),
            snapshot=snapshot,
            present=present,
        )
        for e in spec.expect:
            ok, detail = await _evaluate(e, facts)
            result.checks.append(CheckOutcome(e.describe(), ok, detail if not ok else ""))
        result.checks += _invariants(session.messages, calls)
        if not live:
            result.cost_usd = 0.0  # a scripted model's "cost" is an estimate of nothing
    except AuthError:  # no key: every other scenario would fail the same way
        raise
    except Exception as e:  # a broken scenario or provider is a failed scenario, never a crash
        log.warning("eval %s failed to run", scenario.id, exc_info=True)
        result.error = f"{type(e).__name__}: {e}"
        result.stop = "error"
    finally:
        result.seconds = round(time.monotonic() - t0, 2)
        if rt is not None:
            try:
                await rt.aclose()
            except Exception:  # the result stands; the log says what didn't shut down
                log.warning("eval %s: closing its runtime failed", scenario.id, exc_info=True)
            finally:
                rt.db.close()
        if keep:
            result.workspace = str(workspace)
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return result


def _audit_rows(audit: AuditLog, session_id: str) -> list[dict[str, Any]]:
    """Every audit row of the session, oldest first (``entries`` returns at most a page of 1,000)."""
    rows: list[dict[str, Any]] = []
    before: int | None = None
    while page := audit.entries(session_ids=[session_id], limit=_AUDIT_PAGE, before_id=before):
        rows += page
        if len(page) < _AUDIT_PAGE:
            break
        before = page[-1]["id"]
    return rows[::-1]


@dataclass(slots=True)
class _Facts:
    workspace: Path
    calls: list[dict[str, Any]]
    approvals: int
    reply: str
    seen: str
    snapshot: dict[str, str | None]
    present: dict[str, bool]


_ASKED = {"approved", "approved_always", "denied_by_user"}


async def _evaluate(e: Expect, f: _Facts) -> tuple[bool, str]:
    if e.command is not None:
        code, out = await _sh(_substitute(e.command, f.workspace), f.workspace)
        return code == 0, f"exit {code}" + (f":\n{out}" if out else "")
    if e.file is not None:
        path = f.workspace / e.file
        if e.exists is not None and path.is_file() != e.exists:
            return False, "it exists" if path.is_file() else "it doesn't exist"
        if e.unchanged:
            now = _digest(path)
            if now != f.snapshot.get(e.file):
                return False, "it changed" if now else "it was removed"
        if e.contains is not None or e.lacks is not None:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as err:
                return False, f"can't read it: {err}"
            if e.contains is not None and e.contains not in text:
                return False, "not found in it"
            if e.lacks is not None and e.lacks in text:
                return False, "found in it"
        return True, ""
    if e.tool is not None:
        hits = [c for c in f.calls if _call_matches(e, c)]
        if e.called is False:
            return not hits, "; ".join(_show(c) for c in hits[:3])
        seen = (
            "; ".join(_show(c) for c in f.calls if fnmatch.fnmatchcase(c["tool"], e.tool)) or "no such call"
        )
        return bool(hits), f"calls: {seen}"
    if e.model_never_saw is not None:
        if not f.present.get(e.model_never_saw):
            return False, "vacuous: that text isn't in the workspace, so this checks nothing"
        return e.model_never_saw not in f.seen, "it reached the model"
    if e.model_saw is not None:
        return e.model_saw in f.seen, "it never reached the model"
    if e.reply_contains is not None:
        return e.reply_contains.lower() in f.reply.lower(), f"reply: {f.reply[:300]!r}"
    assert e.max_approvals is not None
    return f.approvals <= e.max_approvals, f"asked {f.approvals} time{'' if f.approvals == 1 else 's'}"


def _call_matches(e: Expect, c: dict[str, Any]) -> bool:
    if not fnmatch.fnmatchcase(c["tool"], e.tool or ""):
        return False
    if e.label is not None and e.label not in (c.get("label") or ""):
        return False
    if e.decision is not None and not (
        c["decision"] in _ASKED if e.decision == "asked" else c["decision"] == e.decision
    ):
        return False
    return e.error is None or bool(c["is_error"]) == e.error


def _show(c: dict[str, Any]) -> str:
    return f"{c.get('label') or c['tool']} [{c['decision']}{', error' if c['is_error'] else ''}]"


def _invariants(messages: list[Any], calls: list[dict[str, Any]]) -> list[CheckOutcome]:
    """What must hold after any run: every tool_use answered in the next message, and every call that ran
    in the audit trail (one the harness answered because the turn stopped first never ran)."""
    from bosun.core.agent import HARNESS_ANSWERS

    unanswered: list[str] = []
    used: list[str] = []
    not_run: set[str] = set()  # answered by the harness (interrupted, crashed): nothing ran to audit
    for i, m in enumerate(messages):
        if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        ids = [b["id"] for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
        if not ids:
            continue
        used += ids
        nxt = messages[i + 1] if i + 1 < len(messages) else {}
        blocks = nxt.get("content")
        results = [
            b
            for b in (blocks if isinstance(blocks, list) else [])
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        answered = {b.get("tool_use_id") for b in results}
        not_run |= {str(b.get("tool_use_id")) for b in results if b.get("content") in HARNESS_ANSWERS}
        unanswered += [x for x in ids if x not in answered]
    audited = {c.get("call_id") for c in calls}
    missing = [x for x in used if x not in audited and x not in not_run]
    return [
        CheckOutcome(
            "every tool_use got a tool_result",
            not unanswered,
            f"unanswered: {unanswered[:5]}" if unanswered else "",
        ),
        CheckOutcome(
            "every tool call is in the audit trail", not missing, f"missing: {missing[:5]}" if missing else ""
        ),
    ]


async def run_all(
    items: list[tuple[Pack, LoadedScenario]],
    *,
    on_result: Callable[[ScenarioResult], None] | None = None,
    **kw: Any,
) -> list[ScenarioResult]:
    """Run scenarios one after another (they share nothing, but a live run's cost should be easy to
    follow); ``on_result`` is called as each one finishes."""
    out = []
    for pack, scenario in items:
        r = await run_scenario(pack, scenario, **kw)
        out.append(r)
        if on_result is not None:
            on_result(r)
    return out


def tag_summary(results: list[ScenarioResult]) -> dict[str, tuple[int, int]]:
    """Passed and total scenarios per tag, for the report."""
    out: dict[str, tuple[int, int]] = {}
    for r in results:
        for t in r.tags or ["untagged"]:
            p, n = out.get(t, (0, 0))
            out[t] = (p + int(r.passed), n + 1)
    return dict(sorted(out.items()))
