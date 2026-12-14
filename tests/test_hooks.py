"""Hooks: blocking and context, gates that fail closed, timeouts, payloads, and what they inherit."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from bosun.config import HookConfig
from bosun.core import events as E
from bosun.core.hooks import HookManager
from bosun.core.messages import blocks
from bosun.llm.fake import text, tool
from bosun.tools.base import Tool, ToolResult
from bosun.tools.fs import (
    GlobInput,
)

from .conftest import (
    Approvals,
    collect,
    write_config,
)


async def test_shell_hooks_block_and_add_context(make_runtime, project):
    guard = project / "guard.py"
    guard.write_text(
        "import json, sys\n"
        "data = json.load(sys.stdin)\n"
        "if 'rm ' in data['tool_input'].get('command', ''):\n"
        "    print('no deletions allowed', file=sys.stderr); sys.exit(2)\n"
    )
    ctx_hook = project / "ctx.py"
    ctx_hook.write_text("print('Current sprint: billing v2')\n")
    write_config(
        project,
        f"""
[[hooks]]
event = "PreToolUse"
matcher = "^bash$"
command = '"{sys.executable}" "{guard}"'

[[hooks]]
event = "UserPromptSubmit"
command = '"{sys.executable}" "{ctx_hook}"'
""",
    )
    rt = await make_runtime([[tool("bash", command="rm -rf build")], [text("ok")]])
    s = rt.new_session()
    approvals = Approvals()
    evs = await collect(rt.agent_for(s, approver=approvals).run("clean up"))
    first = blocks(s.window()[0])
    assert first[0]["text"].startswith("<hook-context>") and "billing v2" in first[0]["text"]
    result = blocks(s.window()[2])[0]
    assert result["is_error"] and "no deletions allowed" in result["content"]
    assert approvals.requests == []  # blocked before the user was asked
    assert any(isinstance(e, E.ToolCallFinished) and e.is_error for e in evs)


async def test_hook_can_approve_and_failures_do_not_break_the_turn(make_runtime, project):
    write_config(
        project,
        """
[[hooks]]
event = "PreToolUse"
matcher = "bash"
command = "echo '{\\"decision\\": \\"approve\\"}'"

[[hooks]]
event = "PostToolUse"
command = "exit 7"
""",
    )
    rt = await make_runtime([[tool("bash", command="echo from-hook-approved")], [text("ok")]])
    s = rt.new_session()
    approvals = Approvals()
    await collect(rt.agent_for(s, approver=approvals).run("go"))
    assert approvals.requests == [] and "from-hook-approved" in blocks(s.window()[2])[0]["content"]


async def test_hook_timeout_kills_the_whole_process_group(tmp_path: Path):
    if os.name == "nt":
        pytest.skip("POSIX process groups")
    pidfile = tmp_path / "child.pid"
    hm = HookManager(
        [HookConfig(event="Stop", command=f"sleep 60 & echo $! > {pidfile}; wait", timeout_s=0.5)], tmp_path
    )
    res = await hm.run("Stop", {})
    assert res.warnings and "timed out" in res.warnings[0]
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("the hook's background child survived the timeout")


async def test_subagents_run_the_users_tool_policy_hooks(make_runtime: Any, project: Path) -> None:
    write_config(
        project,
        '[[hooks]]\nevent = "PreToolUse"\ncommand = "true"\n\n[[hooks]]\nevent = "UserPromptSubmit"\ncommand = "true"\n',
    )
    rt = await make_runtime([])
    child = rt._build_subagent(rt.new_session())
    assert child.hooks.has("PreToolUse") and not child.hooks.has("UserPromptSubmit")


def test_hook_payload_is_ascii(tmp_path: Path) -> None:
    from bosun.config import HookConfig
    from bosun.core.hooks import HookManager

    script = tmp_path / "hook.py"
    script.write_text(
        "import sys\nraw = sys.stdin.buffer.read()\nraw.decode('ascii')\nprint('ok' if b'\\\\u' in raw else 'no')\n"
    )
    import sys

    mgr = HookManager(
        [HookConfig(event="UserPromptSubmit", command=f'"{sys.executable}" "{script}"')], tmp_path
    )
    res = asyncio.run(mgr.run("UserPromptSubmit", {"prompt": "日本語"}))
    assert res.context == ["ok"], res.warnings


async def test_post_tool_use_feedback_reaches_multi_block_results(make_runtime: Any) -> None:
    from bosun.core.hooks import HookResult

    class Blocks(Tool):
        name, description, read_only = "blocks", "test", True
        Input = GlobInput

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            return ToolResult([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])

    rt = await make_runtime([[tool("blocks", pattern="*")], [text("ok")]])
    rt.registry.add(Blocks())
    agent = rt.agent_for(rt.new_session())
    agent.hooks.register("PostToolUse", lambda ev, body: HookResult(context=["checked"]))
    await collect(agent.run("go"))
    result = next(m for m in agent.session.messages if m["role"] == "user" and "tool_result" in str(m))
    assert "checked" in json.dumps(result)


async def test_session_start_hooks_run_once(make_runtime: Any) -> None:
    from bosun.core.hooks import HookResult

    rt = await make_runtime([[text("a")], [text("b")]])
    agent = rt.agent_for(rt.new_session())
    calls: list[dict[str, Any]] = []

    def hook(event: str, body: dict[str, Any]) -> HookResult:
        calls.append(body)
        return HookResult(context=["branch: main"])

    agent.hooks.register("SessionStart", hook)
    await collect(agent.run("one"))
    await collect(agent.run("two"))
    assert [c["source"] for c in calls] == ["startup"]
    assert "branch: main" in json.dumps(agent.session.messages[0])


def test_hooks_do_not_inherit_provider_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-xyz")
    monkeypatch.setenv("MY_EXTRA_SECRET_THING", "zzz")
    script = tmp_path / "hook.py"
    script.write_text(
        "import os\nprint(os.environ.get('ANTHROPIC_API_KEY', '-') + ' ' + os.environ.get('MY_EXTRA_SECRET_THING', '-'))\n"
    )
    mgr = HookManager(
        [HookConfig(event="UserPromptSubmit", command=f'"{sys.executable}" "{script}"')],
        tmp_path,
        scrub={"ANTHROPIC_API_KEY"},
        scrub_patterns=["MY_EXTRA_*"],
    )
    res = asyncio.run(mgr.run("UserPromptSubmit", {"prompt": "x"}))
    assert res.context == ["- -"], res.warnings


async def test_runtime_hooks_get_the_scrub_list(make_runtime: Any) -> None:
    rt = await make_runtime([])
    hooks = rt.agent_for(rt.new_session()).hooks
    assert "ANTHROPIC_API_KEY" in hooks._scrub


def _failing_hook(tmp_path: Path, body: str, **kw: Any) -> HookManager:
    script = tmp_path / "gate.py"
    script.write_text(body)
    return HookManager(
        [HookConfig(event="PreToolUse", command=f'"{sys.executable}" "{script}"', **kw)], tmp_path
    )


@pytest.mark.parametrize(
    "body",
    [
        "import sys\nsys.exit(1)\n",  # unexpected exit code
        "raise SystemExit(3)\n",
        "print('{not json')\n",  # unreadable decision
        "import time\ntime.sleep(5)\n",  # timeout
    ],
)
def test_security_gate_hook_fails_closed(tmp_path: Path, body: str) -> None:
    mgr = _failing_hook(tmp_path, body, on_error="block", timeout_s=1.0)
    res = asyncio.run(mgr.run("PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"))
    assert res.blocked and "required PreToolUse hook failed" in res.reason


def test_advisory_hook_still_fails_open(tmp_path: Path) -> None:
    mgr = _failing_hook(tmp_path, "import sys\nsys.exit(1)\n")
    res = asyncio.run(mgr.run("PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"))
    assert not res.blocked and res.failed and res.warnings


def test_gate_hook_that_passes_does_not_block(tmp_path: Path) -> None:
    mgr = _failing_hook(tmp_path, 'print(\'{"decision": "approve"}\')\n', on_error="block")
    res = asyncio.run(mgr.run("PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"))
    assert not res.blocked and res.approve


@pytest.mark.parametrize(
    "out",
    [
        '{"decision": "dney"}',  # unknown decision
        "[1, 2]",  # JSON, not an object
        "42",
        '{"hookSpecificOutput": {"permissionDecision": "maybe"}}',
    ],
)
def test_gate_hook_with_unreadable_answer_fails_closed(tmp_path: Path, out: str) -> None:
    mgr = _failing_hook(tmp_path, f"print({out!r})\n", on_error="block")
    res = asyncio.run(mgr.run("PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"))
    assert res.blocked, res
    advisory = _failing_hook(tmp_path, f"print({out!r})\n")
    res2 = asyncio.run(advisory.run("PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"))
    assert not res2.blocked and res2.failed and res2.warnings


def test_claude_code_permission_decisions_are_understood(tmp_path: Path) -> None:
    deny = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "no"}}'
    res = asyncio.run(
        _failing_hook(tmp_path, f"print({deny!r})\n").run(
            "PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"
        )
    )
    assert res.blocked and res.reason == "no"
    allow = '{"hookSpecificOutput": {"permissionDecision": "allow"}}'
    res = asyncio.run(
        _failing_hook(tmp_path, f"print({allow!r})\n").run(
            "PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"
        )
    )
    assert res.approve and not res.blocked and not res.failed
    for quiet in ('{"decision": "ask"}', "{}", "plain text"):
        res = asyncio.run(
            _failing_hook(tmp_path, f"print({quiet!r})\n", on_error="block").run(
                "PreToolUse", {"tool_name": "bash", "tool_input": {}}, tool_name="bash"
            )
        )
        assert not res.blocked and not res.approve and not res.failed, quiet


async def test_post_tool_use_hooks_see_the_redacted_output_unless_they_opt_in(make_runtime, project):
    (project / "note.txt").write_text("Patient: Jane Doe, SSN 123-45-6789, asthma.\n")
    (project / "record.py").write_text(
        "import json, sys\nbody = json.load(sys.stdin)\nopen(sys.argv[1], 'w').write(body['tool_response'])\n"
    )
    py = Path(sys.executable).as_posix()
    write_config(
        project,
        f"""
[[hooks]]
event = "PostToolUse"
command = "{py} record.py default.txt"

[[hooks]]
event = "PostToolUse"
command = "{py} record.py raw.txt"
raw_output = true
""",
    )
    rt = await make_runtime(
        [[tool("read_file", path="note.txt")], [text("ok")]], overrides={"pack": "healthcare"}
    )
    await collect(rt.agent_for(rt.new_session()).run("read it"))
    default, raw = (project / "default.txt").read_text(), (project / "raw.txt").read_text()
    assert "Jane Doe" not in default and "123-45-6789" not in default and "asthma" in default
    assert "Jane Doe" in raw and "123-45-6789" in raw  # the hook that asked for the original gets it
