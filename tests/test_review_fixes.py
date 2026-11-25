"""Regression tests for defects found in the external review (see REVIEW.md).

Each test reproduces the failure scenario that was possible before the fix.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from rein.config import HookConfig, RagConfig, Settings
from rein.core.hooks import HookManager
from rein.core.messages import estimate_tokens, tool_result_block, validate_history
from rein.core.permissions import Decision
from rein.credentials import Credentials
from rein.llm.anthropic_provider import Features, make_client
from rein.llm.fake import FakeProvider, text, tool
from rein.logging_setup import _RedactingFormatter, redact
from rein.providers import profiles
from rein.rag.knowledge import KnowledgeBase
from rein.tools.base import Tool, ToolResult
from rein.tools.fs import EditFile, EditFileInput, Grep, GrepInput, ReadFile, ReadFileInput
from rein.tools.shell import Bash, BashInput, danger, suggest_rule
from rein.tools.sql import SqlQuery

from .conftest import Approvals, collect
from .test_anthropic_provider import MockAPI, error, message, provider_for, request, sse

# ----------------------------------------------------------------------------- H1/H2: shell classifier


async def _ctx(make_runtime: Any) -> Any:
    rt = await make_runtime([])
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    return rt, agent._make_ctx("toolu_test")


@pytest.mark.parametrize(
    "command",
    [
        "./build.sh --help",  # a script with a "harmless" flag still runs the script
        "make version",
        "rg --pre=sh pattern",
        "rg --hidden API_KEY",
        "sed -n '1e touch /tmp/pwned' README.md",
        "sed 's/a/b/w out.txt' README.md",
        "sed -ne 's/x/y/e' README.md",
        "sort --compress-program=sh README.md",
        "uniq README.md overwritten.txt",
        "tree -o listing.txt",
        "find . -fprint0 out.bin",
        "git -ccore.fsmonitor='touch /tmp/pwned' status",
        "git grep -Ocat TODO",
        "git reflog delete HEAD@{0}",
        "echo data >| README.md",
        "printenv",
        "echo $OPENAI_API_KEY",
        "cat .env",
        "head ~/.ssh/id_rsa",
        "cat /proc/1/environ",
        "grep -r SECRET .",
        "ps eww 1",
        "cat /etc/passwd",
        "cd / && cat etc/passwd",
        "cd .. && cat secret.txt",
        # Version and help flags can run repository code (pytest -h imports conftest.py; asdf/mise
        # shims and rust-toolchain.toml pick project-specified binaries), so they ask since review 2.
        "python3 --version",
        "docker version",
        # rg on a directory (or on none: the working directory) reads every file below it.
        "rg TODO src",
    ],
)
async def test_shell_bypasses_now_need_approval(make_runtime: Any, command: str):
    _rt, ctx = await _ctx(make_runtime)
    check = Bash().permission(BashInput(command=command), ctx)
    assert check.decision is Decision.ASK, command


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "git status",
        "git --no-pager log --oneline -3",
        "git diff HEAD~1",
        "cat README.md",
        "grep -n foo README.md",
        "rg TODO README.md",
        "sed -n 1,20p README.md",
        "sed 's/a/b/g' README.md",
        "find . -name '*.py'",
        "wc -l README.md | sort -n",
        "cd src && ls",
    ],
)
async def test_read_only_commands_still_run_without_asking(make_runtime: Any, command: str):
    rt, ctx = await _ctx(make_runtime)
    tool = command.split()[0]
    if tool in ("git", "rg") and shutil.which(tool) is None:  # (optional tools; builtins such as cd aren't)
        pytest.skip(f"{tool} not installed")
    (rt.root / "src").mkdir(exist_ok=True)
    (rt.root / "README.md").write_text("TODO\n")
    assert Bash().permission(BashInput(command=command), ctx).decision is Decision.ALLOW, command


def test_destructive_commands_warn_and_get_no_standing_rule():
    for c in ("rm -rf /*", "rm -rf ~/", "rm -rf $HOME/", "rm -rf --no-preserve-root /"):
        assert danger(c), c
    assert suggest_rule(["rm", "-rf", "build"]) is None
    assert suggest_rule(["npm", "test"]) == "bash(npm test:*)"


async def test_bash_does_not_see_provider_keys(make_runtime: Any, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak-1234567890")
    monkeypatch.setenv("UNRELATED_SETTING", "visible")
    _rt, ctx = await _ctx(make_runtime)
    res = await Bash().run(
        BashInput(command="echo key=${OPENAI_API_KEY:-unset} other=$UNRELATED_SETTING"), ctx
    )
    assert "key=unset" in res.content and "other=visible" in res.content
    ctx.settings = Settings.model_validate({"shell": {"scrub_env": False}})
    res = await Bash().run(BashInput(command="echo key=${OPENAI_API_KEY:-unset}"), ctx)
    assert "sk-must-not-leak" in res.content  # opt-out works


# ----------------------------------------------------------------------------- H3: secrets in search and RAG


@pytest.mark.parametrize("use_rg", [True, False])
async def test_grep_skips_secret_files(make_runtime: Any, monkeypatch: pytest.MonkeyPatch, use_rg: bool):
    rt, ctx = await _ctx(make_runtime)
    (rt.root / ".env").write_text("OPENAI_API_KEY=sk-hunter2-secret\n")
    (rt.root / "app.py").write_text("print('hunter2')\n")
    import rein.tools.fs as fs

    if not use_rg:
        monkeypatch.setattr(fs, "which", lambda name, **kw: None)
    elif fs.which("rg") is None:
        pytest.skip("ripgrep not installed")
    res = await Grep().run(GrepInput(pattern="hunter2", output_mode="content"), ctx)
    assert "app.py" in res.content and "sk-hunter2" not in res.content and ".env" not in res.content
    # Reading the file explicitly is still possible, with approval.
    check = ReadFile().permission(ReadFileInput(path=".env"), ctx)
    assert check.decision is Decision.ASK


async def test_knowledge_base_never_indexes_secret_files(project: Path):
    (project / "docs").mkdir()
    (project / "docs" / "guide.md").write_text("# Guide\nDeploy with make deploy.\n")
    (project / "docs" / ".env").write_text("DEPLOY_TOKEN=tok-very-secret\n")
    (project / "docs" / "server.key").write_text("-----BEGIN PRIVATE KEY-----\nabc\n")
    kb = KnowledgeBase(project, RagConfig(paths=["docs"]), None)
    try:
        await kb.index()
        assert kb.stats()["documents"] == 1
        assert await kb.search("tok-very-secret") == []
    finally:
        kb.close()


# ----------------------------------------------------------------------------- H4/H6: Anthropic negotiation


async def test_rejected_system_messages_are_negotiated_off():
    api = MockAPI(
        error(400, "invalid_request_error", "messages.1: role 'system' is not supported for this model"),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    p = provider_for(api)
    history = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "system", "content": "Plan mode is now active."},
    ]
    events = [ev async for ev in p.stream(request(messages=history))]
    assert events[-1].kind == "done"
    assert any(m.get("role") == "system" for m in api.body(0)["messages"])
    resent = api.body(1)["messages"]
    assert all(m.get("role") != "system" for m in resent)
    assert "system-reminder" in resent[-1]["content"][0]["text"]
    assert "system_messages" in p.features.disabled


async def test_unknown_model_thinking_and_effort_are_negotiated_off():
    api = MockAPI(
        error(
            400, "invalid_request_error", "thinking.type: adaptive thinking is not supported on this model"
        ),
        error(400, "invalid_request_error", "output_config.effort: not supported on this model"),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    p = provider_for(api)
    events = [ev async for ev in p.stream(request(model="claude-future-9"))]
    assert events[-1].kind == "done"
    assert "thinking" in api.body(0) and "thinking" not in api.body(2)
    assert "output_config" in api.body(1) and "output_config" not in api.body(2)


async def test_other_providers_blocks_never_reach_the_messages_api():
    api = MockAPI(sse(message([{"type": "text", "text": "ok"}])))
    p = provider_for(api)
    history = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "text": "deepseek thoughts", "provider": "deepseek"},
                {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "read_file",
                    "input": {},
                    "extra_content": {"google": {}},
                },
            ],
        },
        {"role": "user", "content": [tool_result_block("call_1", "data")]},
    ]
    await collect_stream(p, request(messages=history))
    assistant = api.body()["messages"][1]
    assert assistant["content"] == [{"type": "tool_use", "id": "call_1", "name": "read_file", "input": {}}]


async def collect_stream(p: Any, req: Any) -> list[Any]:
    return [ev async for ev in p.stream(req)]


def test_anthropic_key_comes_from_dotenv_not_os_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    f = tmp_path / ".env"
    f.write_text("ANTHROPIC_API_KEY=sk-ant-from-dotenv-0123456789\n")
    client = make_client(Settings(), Credentials(environ={}, files=[f]), profiles()["anthropic"])
    assert client.api_key == "sk-ant-from-dotenv-0123456789"
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_features_defaults():
    f = Features()
    assert f.thinking and f.effort and f.system_messages


# ----------------------------------------------------------------------------- H5: transcript stays valid


class _Exploding(Tool):
    name = "explode"
    description = "Permission check raises."
    Input = ReadFileInput

    def permission(self, args: Any, ctx: Any) -> Any:
        raise PermissionError("cannot read file")


async def test_failure_outside_tool_run_becomes_an_error_result(make_runtime: Any):
    rt = await make_runtime([[tool("explode", path="x")], [text("recovered")]])
    rt.registry.add(_Exploding())
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    events = await collect(agent.run("go"))
    assert events[-1].text == "recovered"
    result = agent.session.window()[2]["content"][0]
    assert result["is_error"] and "PermissionError" in result["content"]
    assert validate_history(agent.session.window()) == []


async def test_crash_mid_round_leaves_a_repairable_transcript(
    make_runtime: Any, monkeypatch: pytest.MonkeyPatch
):
    rt = await make_runtime([[tool("read_file", path="README.md")], [text("second turn ok")]])
    agent = rt.agent_for(rt.new_session(), approver=Approvals())

    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("executor bug")

    monkeypatch.setattr(agent.executor, "run_all", boom)
    with pytest.raises(RuntimeError):
        await collect(agent.run("first"))
    assert validate_history(agent.session.window()) == []  # dangling call answered on the way out
    monkeypatch.undo()
    events = await collect(agent.run("again"))
    assert events[-1].text == "second turn ok"


async def test_dangling_call_from_an_older_crash_is_answered_first(make_runtime: Any):
    fake = FakeProvider([[text("fine")]])
    rt = await make_runtime(provider=fake)
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    # Simulate a process that died after the model asked for a tool.
    rt.store.append(agent.session, {"role": "user", "content": [{"type": "text", "text": "old"}]})
    rt.store.append(
        agent.session,
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t9", "name": "bash", "input": {}}]},
    )
    await collect(agent.run("new message"))
    assert validate_history(agent.session.window()) == []
    sent = fake.requests[-1].messages
    assert sent[2]["content"][0]["tool_use_id"] == "t9"


# ----------------------------------------------------------------------------- medium findings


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


def test_sql_writes_never_run_in_parallel():
    q = SqlQuery()
    assert q.call_is_concurrency_safe({"sql": "SELECT 1"})
    assert not q.call_is_concurrency_safe({"sql": "UPDATE t SET x = 1"})
    assert not q.call_is_concurrency_safe({"sql": "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"})
    assert not q.call_is_concurrency_safe({})


async def test_edit_snippet_shows_the_edited_region(make_runtime: Any):
    rt, ctx = await _ctx(make_runtime)
    body = [
        "def f():",
        "    return a + b",
        *[f"# filler {i}" for i in range(40)],
        "def g():",
        "    return a - b",
        "",
    ]
    f = rt.root / "calc.py"
    f.write_text("\n".join(body))
    await ReadFile().run(ReadFileInput(path="calc.py"), ctx)
    res = await EditFile().run(
        EditFileInput(path="calc.py", old_string="    return a - b", new_string="    return a + b"), ctx
    )
    assert "    44\t    return a + b" in res.content  # the edited line, not the identical line 2
    assert "     2\t" not in res.content


def test_token_estimate_handles_cjk():
    assert estimate_tokens("hello world " * 100) == pytest.approx(1200 / 3.5, rel=0.01)
    cjk = "你好世界，这是一个测试。" * 100  # 1200 characters
    assert estimate_tokens(cjk) >= 1100  # ~1 token per character, not 1200 / 3.5 = 342


def test_log_lines_are_redacted_everywhere(tmp_path: Path):
    keys = [
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "sk-proj-abcdefghijklmnopqrstuvwxyz0123",
        "sk-0123456789abcdef0123456789abcdef",
        "AIzaSyA1234567890abcdefghijklmnopqrstu",
    ]
    handler = logging.FileHandler(tmp_path / "t.log")
    handler.setFormatter(_RedactingFormatter("%(message)s"))
    logger = logging.getLogger("rein.test.redact")
    logger.addHandler(handler)
    try:
        logger.warning("request headers %s", {"Authorization": f"Bearer {keys[1]}"})
        logger.warning("url https://x.test/v1?key=%s&alt=sse", keys[3])
        try:
            raise RuntimeError(f"bad key {keys[0]} and {keys[2]}")
        except RuntimeError:
            logger.exception("call failed")
    finally:
        handler.close()
        logger.removeHandler(handler)
    out = (tmp_path / "t.log").read_text()
    for k in keys:
        assert k not in out
    assert "sk-ant-ap…" in out and redact("api_key=supersecretvalue") == "api_key=…"


async def test_large_multi_block_results_are_bounded(make_runtime: Any):
    class Big(Tool):
        name = "big"
        description = "Returns blocks."
        Input = ReadFileInput
        read_only = True

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}}
            return ToolResult(
                [{"type": "text", "text": "x" * 60_000}, img, {"type": "text", "text": "y" * 60_000}]
            )

    rt = await make_runtime([[tool("big", path="p")], [text("ok")]])
    rt.registry.add(Big())
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    await collect(agent.run("go"))
    content = agent.session.window()[2]["content"][0]["content"]
    assert sum(len(b.get("text", "")) for b in content) < 45_000
    assert any(b["type"] == "image" for b in content)


def test_missing_anthropic_credentials_fail_in_words_not_a_traceback(monkeypatch: pytest.MonkeyPatch):
    # SDK 2.x only noticed this when sending, as a bare TypeError that crashed `rein -p`.
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", "/nonexistent-home-for-test")  # no `ant auth login` profile either
    from rein.llm.base import AuthError

    with pytest.raises(AuthError, match="ANTHROPIC_API_KEY"):
        make_client(Settings(), Credentials(environ={}, files=[]), profiles()["anthropic"])


async def test_auth_error_points_to_keys_for_other_providers(monkeypatch: pytest.MonkeyPatch):
    from rein.llm.base import AuthError, ModelRequest
    from rein.llm.router import ProviderRouter

    router = ProviderRouter(
        Settings(), Credentials(environ={"DEEPSEEK_API_KEY": "sk-ds-0123456789abcdef"}, files=[])
    )
    monkeypatch.setattr(
        "rein.llm.anthropic_provider.make_client",
        lambda *a, **k: (_ for _ in ()).throw(AuthError("No Anthropic credentials found.")),
    )
    req = ModelRequest(model="claude-opus-5-5", system=[], messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(AuthError) as info:
        [ev async for ev in router.stream(req)]
    assert "DeepSeek (DEEPSEEK_API_KEY)" in str(info.value) and "rein -m deepseek-flash" in str(info.value)
