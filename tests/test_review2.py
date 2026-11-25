"""Regression tests for the second external review (REVIEW-2.md).

Each test reproduces a failure scenario from the review; the IDs (H1, M3, ...) refer to its tables.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel

from rein import textio
from rein.config import Settings, load_settings
from rein.core import events as E
from rein.core.messages import validate_history
from rein.core.permissions import Decision, PermissionEngine, _path_matches
from rein.core.prompts import load_instructions
from rein.core.session import Session, SessionStore
from rein.llm.base import ContextOverflowError, ModelRequest
from rein.llm.fake import FakeProvider, text, tool
from rein.paths import expand_user
from rein.tools.base import FileTracker, Services, Tool, ToolContext, ToolResult
from rein.tools.fs import (
    EditFile,
    EditFileInput,
    Glob,
    GlobInput,
    Grep,
    GrepInput,
    ReadFile,
    ReadFileInput,
    WriteFile,
    WriteFileInput,
)
from rein.tools.shell import Bash, BashInput, find_bash, wrap_command

from .conftest import Approvals, collect, write_config

POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX shell semantics")


def _ctx(root: Path, settings: Settings | None = None, mode: str = "default") -> ToolContext:
    s = settings or Settings()
    perms = PermissionEngine(s, root, persist=False)
    perms.mode = mode  # type: ignore[assignment]
    return ToolContext(
        root=root,
        settings=s,
        session=Session("s", str(root), "m", 0.0),
        files=FileTracker(),
        services=Services(),
        permissions=perms,
        tool_use_id="toolu_review2",
    )


@pytest.fixture
def cp932_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate Japanese Windows, whose preferred (locale) encoding is cp932."""
    monkeypatch.setattr(textio, "legacy_encodings", lambda: ["cp932"])


# ----------------------------------------------------------------------------- H1 encodings


async def test_h1_edit_keeps_a_cp932_file_intact(tmp_path: Path, cp932_locale: None) -> None:
    f = tmp_path / "legacy.txt"
    original = "名前 = 'テスト'\nvalue = 1\n".encode("cp932")
    f.write_bytes(original)
    ctx = _ctx(tmp_path)
    read = await ReadFile().run(ReadFileInput(path="legacy.txt"), ctx)
    assert "名前" in read.content and "cp932" in read.content  # decoded, and the encoding is named
    r = await EditFile().run(
        EditFileInput(path="legacy.txt", old_string="value = 1", new_string="value = 2"), ctx
    )
    assert not r.is_error, r.content
    assert f.read_bytes() == original.replace(b"value = 1", b"value = 2")
    r = await EditFile().run(EditFileInput(path="legacy.txt", old_string="テスト", new_string="本番"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes().decode("cp932") == "名前 = '本番'\nvalue = 2\n"  # still cp932


async def test_h1_unknown_encoding_allows_only_lossless_ascii_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(textio, "legacy_encodings", lambda: [])  # (Windows' cp1252 would decode the bytes)
    f = tmp_path / "blob.txt"
    original = b"caf\xe9 \xff\xfe marker\nkeep = 1\n"  # not UTF-8, and no legacy codec configured
    f.write_bytes(original)
    ctx = _ctx(tmp_path)
    shown = await ReadFile().run(ReadFileInput(path="blob.txt"), ctx)
    assert "\ufffd" in shown.content and "unknown encoding" in shown.content
    r = await EditFile().run(
        EditFileInput(path="blob.txt", old_string="keep = 1", new_string="keep = 2"), ctx
    )
    assert not r.is_error, r.content
    assert f.read_bytes() == original.replace(b"keep = 1", b"keep = 2")  # other bytes untouched
    r = await EditFile().run(EditFileInput(path="blob.txt", old_string="keep = 2", new_string="clé = 2"), ctx)
    assert r.is_error and "ASCII-only" in r.content
    r = await WriteFile().run(WriteFileInput(path="blob.txt", content="caf\ufffd rewritten\n"), ctx)
    assert r.is_error and "U+FFFD" in r.content
    assert f.read_bytes() == original.replace(b"keep = 1", b"keep = 2")


async def test_h1_bom_and_crlf_survive_an_edit(tmp_path: Path) -> None:
    f = tmp_path / "bom.txt"
    f.write_bytes(b"\xef\xbb\xbfline one\r\nline two\r\n")
    ctx = _ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="bom.txt"), ctx)
    r = await EditFile().run(EditFileInput(path="bom.txt", old_string="line one", new_string="first"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == b"\xef\xbb\xbffirst\r\nline two\r\n"


async def test_h1_write_keeps_the_legacy_encoding_or_refuses(tmp_path: Path, cp932_locale: None) -> None:
    f = tmp_path / "jp.txt"
    f.write_bytes("古い\n".encode("cp932"))
    ctx = _ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="jp.txt"), ctx)
    r = await WriteFile().run(WriteFileInput(path="jp.txt", content="新しい\n"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == "新しい\n".encode("cp932")
    r = await WriteFile().run(WriteFileInput(path="jp.txt", content="emoji 🙂\n"), ctx)
    assert r.is_error and "cp932" in r.content
    assert f.read_bytes() == "新しい\n".encode("cp932")


async def test_h1_large_files_are_streamed_not_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import rein.tools.fs as fs

    monkeypatch.setattr(fs, "WHOLE_READ_BYTES", 1000)
    f = tmp_path / "big.log"
    f.write_text("".join(f"line {i}\n" for i in range(1, 5001)), encoding="utf-8")
    r = await ReadFile().run(ReadFileInput(path="big.log", offset=10, limit=3), _ctx(tmp_path))
    assert "line 10" in r.content and "line 12" in r.content and "line 13" not in r.content
    assert "large file" in r.content
    r = await ReadFile().run(ReadFileInput(path="big.log", offset=4999, limit=10), _ctx(tmp_path))
    assert "line 5000" in r.content and "of 5000" in r.content


def test_h1_decode_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(textio, "legacy_encodings", lambda: [])  # (a cp932 or cp1252 locale decodes \xff)
    assert textio.decode("ü".encode()).encoding == "utf-8"
    assert textio.decode(b"\xff\xfeh\x00i\x00").text == "hi"
    assert not textio.looks_binary(b"\xff\xfeh\x00i\x00") and textio.looks_binary(b"a\x00b")
    d = textio.decode(b"\xff")
    assert not d.exact and textio.encode(d.text, d) == b"\xff"
    assert textio.printable(d.text) == "\ufffd"


# ----------------------------------------------------------------------------- H2 shell classifier


@pytest.mark.parametrize(
    "command",
    [
        "cat $HOME/notes.txt",
        "cat ${HOME}/notes.txt",
        "cat $HISTFILE",
        "cat .e*",
        "cat .en?",
        "head -n 5 .[e]nv",
        "grep KEY .*",
        "cat .{e,x}nv",
        "cat ~-/notes.txt",
        "cat ~+/notes.txt",
        "cd $HOME && cat .bash_history",
        "cd ~- && cat notes.txt",
        "cd */ && cat x",
        "jq -n env",
        "jq -n '$ENV'",
        "jq -n 'import \"x\" as $x; $x'",
        "date -f /etc/hostname",
        "grep -d recurse KEY .",
        "grep --directories=recurse KEY .",
        "tree --fromfile notes.txt",
        "du --files0-from=notes.txt",
        "less +!id README.md",
        "cat .ENV",
        "sort --files0-from=/etc/hostname",
        "grep -eroot /etc/passwd",  # pattern attached to -e: /etc/passwd is still a file
        "grep -ie root /etc/passwd",
        "grep -f /etc/passwd README.md",
        "jq -R . -e /etc/passwd",  # jq's -e takes no value
        "sed -n -e p /etc/passwd",
        "rg -g '*.py' TODO",  # a glob re-includes ignored and hidden files
    ],
)
@POSIX
def test_h2_expansions_and_aliases_of_secret_reads_need_approval(tmp_path: Path, command: str) -> None:
    (tmp_path / ".env").write_text("SECRET=1\n")
    (tmp_path / "README.md").write_text("hi\n")
    check = Bash().permission(BashInput(command=command), _ctx(tmp_path))
    assert check.decision is Decision.ASK, command


@pytest.mark.parametrize(
    "command",
    [
        "cat README.md",
        "cat src/*.py",
        "grep -n 'a.*b' README.md",
        "grep -e TODO README.md",
        "sed -n 1,5p README.md",
        "jq .name package.json",
        "jq --arg x v .name package.json",
        "head -n 3 README.md",
        "cut -d , -f 1 README.md",
        "echo $?",  # (not $HOME: bash splits an unquoted expansion into words, so it asks)
        "cd src && cat a.py",
    ],
)
@POSIX
def test_h2_ordinary_reads_still_run_without_asking(tmp_path: Path, command: str) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "README.md").write_text("hi\n")
    (tmp_path / "package.json").write_text('{"name": "x"}\n')
    check = Bash().permission(BashInput(command=command), _ctx(tmp_path))
    assert check.decision is Decision.ALLOW, command


@POSIX
def test_h2_globs_are_expanded_relative_to_cwd_even_with_metacharacters_in_its_path(tmp_path: Path) -> None:
    root = tmp_path / "proj[1]"
    root.mkdir()
    (root / ".env").write_text("SECRET=1\n")
    assert Bash().permission(BashInput(command="cat .e*"), _ctx(root)).decision is Decision.ASK


def test_m12_unresolvable_tildes_are_unknown_not_errors(tmp_path: Path) -> None:
    assert expand_user("~-/x") is None and expand_user("~+") is None
    assert expand_user("~/x") == Path.home() / "x"
    with pytest.raises(ValueError, match="cannot resolve"):
        _ctx(tmp_path).resolve("~-/x")


# ----------------------------------------------------------------------------- H3 shell execution


@POSIX
async def test_h3_cwd_survives_explicit_exit_and_keeps_the_status(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    ctx = _ctx(tmp_path)
    r = await Bash().run(BashInput(command="cd sub && exit 3"), ctx)
    assert "Exit code: 3" in r.content
    assert ctx.cwd == (tmp_path / "sub").resolve()
    r = await Bash().run(BashInput(command="cd .. && echo done \\"), ctx)  # trailing backslash
    assert "done" in r.content and ctx.cwd == tmp_path.resolve()


def test_h3_wrap_command_records_cwd_in_a_trap() -> None:
    script = wrap_command("echo hi", r"C:\Temp\rein-cwd-1")
    assert "trap __rein_exit EXIT" in script and "C:/Temp/rein-cwd-1" in script
    assert script.rstrip().endswith("echo hi")


def test_h3_git_bash_is_found_and_wsl_launcher_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import rein.tools.shell as shell

    bash = tmp_path / "Git" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_text("")
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)

    def fake_which(name: str, **kw: Any) -> str | None:
        return r"C:\Windows\System32\bash.exe" if name == "bash" else None

    monkeypatch.setattr(shell, "which", fake_which)
    assert shell._git_bash() is None  # the WSL launcher runs another system: never used
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert shell._git_bash() == str(bash)
    assert find_bash(str(bash)) == str(bash)  # shell.shell wins


async def test_h3_missing_bash_is_a_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import rein.tools.shell as shell

    monkeypatch.setattr(shell, "find_bash", lambda configured=None, root=None: None)
    r = await Bash().run(BashInput(command="ls"), _ctx(tmp_path))
    assert r.is_error and "Git for Windows" in r.content


def test_h3_console_output_in_the_locale_code_page_is_readable(cp932_locale: None) -> None:
    assert textio.decode_output("エラー".encode("cp932")) == "エラー"
    assert textio.decode_output("ok ✓".encode()) == "ok ✓"


# ----------------------------------------------------------------------------- M1 protected paths


@pytest.mark.parametrize(
    "path", [".git/config", ".rein/config.toml", ".rein/permissions.local.json", ".mcp.json"]
)
async def test_m1_accept_edits_still_asks_for_config_that_can_run_code(tmp_path: Path, path: str) -> None:
    ctx = _ctx(tmp_path, mode="accept-edits")
    check = ctx.permissions.evaluate(WriteFile(), WriteFileInput(path=path, content="x"), ctx)
    assert check.decision is Decision.ASK and check.warning, path
    ok = ctx.permissions.evaluate(WriteFile(), WriteFileInput(path="src/app.py", content="x"), ctx)
    assert ok.decision is Decision.ALLOW


# ----------------------------------------------------------------------------- M2 listener leak


async def test_m2_a_replaced_agent_no_longer_saves_mode_changes(make_runtime: Any) -> None:
    from rein.ui.app import ReinApp

    rt = await make_runtime([])
    app = ReinApp.__new__(ReinApp)  # the session-switching part of the TUI, without a terminal
    app.rt = rt
    app.use_session(rt.new_session())
    a = app.agent
    app.use_session(rt.new_session())  # what /clear and /resume do
    app.agent.set_mode("bypass")
    assert a.session.state.get("permission_mode") == "default"
    assert app.agent.session.state["permission_mode"] == "bypass"
    assert rt.store.load(a.session.id).state.get("permission_mode") != "bypass"


# ----------------------------------------------------------------------------- M3 / M4 runtime


async def test_m3_subagents_run_the_users_tool_policy_hooks(make_runtime: Any, project: Path) -> None:
    write_config(
        project,
        '[[hooks]]\nevent = "PreToolUse"\ncommand = "true"\n\n[[hooks]]\nevent = "UserPromptSubmit"\ncommand = "true"\n',
    )
    rt = await make_runtime([])
    child = rt._build_subagent(rt.new_session())
    assert child.hooks.has("PreToolUse") and not child.hooks.has("UserPromptSubmit")


async def test_m4_colliding_mcp_tool_names_are_skipped_not_fatal(make_runtime: Any) -> None:
    from rein.config import McpConfig
    from rein.tools.mcp import McpManager, McpServerSpec, McpTool

    class FakeTool:
        def __init__(self, name: str) -> None:
            self.name, self.description, self.input_schema, self.annotations = name, "d", {}, None

    rt = await make_runtime([])
    spec = McpServerSpec("srv", command="x")
    mgr = McpManager({"srv": spec}, McpConfig(), rt.root)
    mgr.tools = lambda: [McpTool(mgr, spec, FakeTool("a.b")), McpTool(mgr, spec, FakeTool("a_b"))]  # type: ignore[method-assign]
    rt.services.mcp = mgr
    reg = rt._build_registry()
    assert [n for n in reg.names() if n.startswith("mcp__")] == ["mcp__srv__a_b"]


# ----------------------------------------------------------------------------- M5 session ids


def test_m5_colliding_session_ids_are_redrawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import rein.core.session as session_mod
    from rein.storage.db import Database

    store = SessionStore(Database(tmp_path / "s.db"))
    ids = iter(["20261121-000000-abcd", "20261121-000000-abcd", "20261121-000000-ef01"])
    monkeypatch.setattr(session_mod, "new_session_id", lambda: next(ids))
    assert store.create("p", "m").id == "20261121-000000-abcd"
    assert store.create("p", "m").id == "20261121-000000-ef01"


# ----------------------------------------------------------------------------- M6 effort


class _Features:
    def __init__(self) -> None:
        self.message_effort, self.system_messages, self.compaction = True, True, False


async def test_m6_effort_follows_a_switch_to_another_provider(make_runtime: Any) -> None:
    rt = await make_runtime([], overrides={"model": {"name": "claude-opus-5-5", "effort": "medium"}})
    agent = rt.agent_for(rt.new_session())
    features = agent.provider.features = _Features()  # type: ignore[attr-defined]
    agent.set_effort("high")
    assert agent.request().effort == "medium"  # Claude: the per-message marker carries "high"
    assert agent._pending["effort"]["output_config"] == {"effort": "high"}
    features.system_messages = False  # negotiated off: the provider drops markers...
    assert agent.request().effort == "high"  # ...so the effort travels top-level
    features.system_messages = True
    agent.set_model("deepseek-flash")
    assert agent.request().effort == "high"  # no marker support: top-level effort follows the change
    agent.set_effort("low")  # on a model without markers a marker is still queued...
    assert agent._pending["effort"]["output_config"] == {"effort": "low"}
    agent.set_model("claude-opus-5-5")  # ...so it overrides the older marker after switching back
    assert agent.current_effort == "low"


async def test_m6_compaction_makes_the_per_message_effort_top_level(make_runtime: Any) -> None:
    rt = await make_runtime(
        [[text("hi")], [text("Summary.")]],
        overrides={"model": {"name": "claude-opus-5-5", "effort": "medium"}},
    )
    agent = rt.agent_for(rt.new_session())
    agent.provider.features = _Features()  # type: ignore[attr-defined]
    agent.settings.context.compaction = "client"
    agent.set_effort("max")
    await collect(agent.run("go"))
    await collect(agent.compact())  # the marker is in the summarized range now
    assert agent.request().effort == "max" and "effort_current" not in agent.session.state


# ----------------------------------------------------------------------------- M7 compaction


class _FailingCompaction(FakeProvider):
    def __init__(self, script: list[Any]) -> None:
        super().__init__(script)
        self.compactions = 0

    async def stream(self, request: ModelRequest):  # type: ignore[override]
        if request.purpose == "compaction":
            self.compactions += 1
            raise ContextOverflowError("prompt is too long")
        async for ev in super().stream(request):
            yield ev


async def test_m7_failed_auto_compaction_is_not_retried_every_round(make_runtime: Any) -> None:
    provider = _FailingCompaction([[tool("todo_write", todos=[])] for _ in range(4)] + [[text("done")]])
    rt = await make_runtime(provider=provider, overrides={"context": {"compaction": "client"}})
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    agent.context.should_compact = lambda: True  # type: ignore[method-assign]
    evs = await collect(agent.run("go"))
    assert sum(isinstance(e, E.CompactionStarted) for e in evs) == 1
    # Turn start: 2 attempts (full window, then clipped); no more for the rest of the turn.
    assert provider.compactions == 2
    assert validate_history(agent.session.window()) == []


async def test_m7_overflowing_window_is_summarized_from_a_clipped_copy(make_runtime: Any) -> None:
    class Picky(FakeProvider):
        async def stream(self, request: ModelRequest):  # type: ignore[override]
            if request.purpose == "compaction" and "x" * 10_000 in json.dumps(request.messages):
                raise ContextOverflowError("prompt is too long")
            async for ev in super().stream(request):
                yield ev

    big = "x" * 50_000
    provider = Picky(
        [[tool("echo_big")], [text("first answer")], [text("Summary: big output seen.")], [text("ok")]]
    )

    class NoInput(BaseModel):
        pass

    class EchoBig(Tool):
        name, description, read_only = "echo_big", "test", True
        Input = NoInput

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            return ToolResult(big)

    rt = await make_runtime(
        provider=provider,
        overrides={"context": {"compaction": "client", "tool_result_max_chars": 1_000_000}},
    )
    rt.registry.add(EchoBig())
    agent = rt.agent_for(rt.new_session())
    await collect(agent.run("first"))
    res = await agent.context.compact(agent.request())
    assert res.ok, res.error
    assert "big output" in res.summary


async def test_m7_mode_note_after_mid_turn_compaction_is_sent_in_the_same_turn(make_runtime: Any) -> None:
    rt = await make_runtime(
        [[tool("todo_write", todos=[])], [text("Summary.")], [text("done")]],
        overrides={"context": {"compaction": "client"}},
    )
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    agent.set_mode("plan")
    agent.context.should_compact = lambda: len(agent.session.messages) > 3  # type: ignore[method-assign]
    await collect(agent.run("go"))
    window = agent.session.window()
    assert any(m.get("role") == "system" and "Plan mode" in str(m.get("content")) for m in window)
    assert validate_history(window) == []


# ----------------------------------------------------------------------------- M8 CLI on Windows


def test_m8_piped_stdin_is_read_without_select() -> None:
    from rein.cli import _read_pipe_windows

    r, w = os.pipe()
    os.write(w, "diff --git ✓\n".encode())
    os.close(w)
    assert _read_pipe_windows(r, 1.0) == "diff --git ✓\n"
    os.close(r)
    r, w = os.pipe()
    try:  # a pipe nobody writes to: give up after the grace period instead of blocking forever
        assert _read_pipe_windows(r, 0.1) is None
    finally:
        os.close(w)
        os.close(r)


def test_m8_abandoned_stdin_reader_does_not_abort_the_interpreter() -> None:
    import subprocess
    import sys

    code = "import sys\nfrom rein.cli import _read_pipe_windows\nprint(_read_pipe_windows(sys.stdin.fileno(), 0.2))\n"
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:  # stdin stays open and silent while the child exits
        rc = proc.wait(timeout=30)
        err = proc.stderr.read().decode() if proc.stderr else ""
        assert rc == 0, err
        assert proc.stdout is not None and proc.stdout.read().strip() == b"None"
    finally:
        if proc.stdin is not None:
            proc.stdin.close()


def test_m8_redirected_output_never_raises_on_unencodable_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from rein.cli import _configure_stdio

    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="cp932")
    monkeypatch.setattr("sys.stdout", stream)
    _configure_stdio()
    print("日本 🙂")
    stream.flush()
    assert stream.encoding == "cp932"  # what PowerShell/cmd decode piped output with: left alone
    assert buf.getvalue().decode("cp932").startswith("日本 ?")


# ----------------------------------------------------------------------------- M9 encodings of config files


def test_m9_instructions_in_the_locale_encoding_are_read(tmp_path: Path, cp932_locale: None) -> None:
    (tmp_path / "AGENTS.md").write_bytes("# 規約\nテストを書く\n".encode("cp932"))
    assert "テストを書く" in dict(load_instructions(tmp_path))["AGENTS.md"]


def test_m9_config_with_a_byte_order_mark_loads(project: Path) -> None:
    (project / ".rein").mkdir()
    (project / ".rein" / "config.toml").write_bytes(b'\xef\xbb\xbf[model]\nname = "deepseek-flash"\n')
    assert load_settings(project).model.name == "deepseek-flash"


# ----------------------------------------------------------------------------- M10 rules


def test_m10_absolute_rules_cover_the_directory_itself(tmp_path: Path) -> None:
    outside = tmp_path / "data"
    assert _path_matches(f"{outside.as_posix()}/**", outside, tmp_path / "proj")
    assert _path_matches(f"{outside.as_posix()}/**", outside / "a" / "b.txt", tmp_path / "proj")
    assert not _path_matches(f"{outside.as_posix()}/**", tmp_path / "database", tmp_path / "proj")


def test_m10_glob_suggests_a_glob_rule(tmp_path: Path) -> None:
    root, other = tmp_path / "proj", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    check = Glob().permission(GlobInput(pattern="*", path=str(other)), _ctx(root))
    assert check.suggest == f"glob({other.as_posix()}/**)"
    engine = PermissionEngine(Settings(permissions={"allow": [check.suggest]}), root, persist=False)
    assert (
        engine.evaluate(Glob(), GlobInput(pattern="*", path=str(other)), _ctx(root)).decision
        is Decision.ALLOW
    )


# ----------------------------------------------------------------------------- M11 bounded grep


def test_m11_python_grep_stops_when_told(tmp_path: Path) -> None:
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text("needle\n")
    stop = threading.Event()
    stop.set()
    lines, stopped = Grep()._py(GrepInput(pattern="needle"), tmp_path, _ctx(tmp_path), stop)  # type: ignore[misc]
    assert stopped and lines == []
    lines, stopped = Grep()._py(GrepInput(pattern="needle"), tmp_path, _ctx(tmp_path), None)  # type: ignore[misc]
    assert not stopped and len(lines) == 5


# ----------------------------------------------------------------------------- M13 negotiation


def test_m13_rejected_schema_does_not_disable_effort() -> None:
    from rein.llm.anthropic_provider import AnthropicProvider

    p = AnthropicProvider(Settings())
    params = {"output_config": {"effort": "low", "format": {"type": "json_schema", "schema": {}}}}
    msg = "output_config.format.schema: unsupported keyword 'patternProperties'"
    assert p._feature_from_error(msg, {"effort"}, params) is None
    assert p._feature_from_error("output_config: effort is not supported", {"effort"}, params) == "effort"


# ----------------------------------------------------------------------------- low


def test_low_readonly_sqlite_path_with_special_characters(tmp_path: Path) -> None:
    from rein.config import SqlConnection
    from rein.tools.sql import SqlManager

    db = tmp_path / "data #1 100%.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x INTEGER)")
    con.execute("INSERT INTO t VALUES (7)")
    con.commit()
    con.close()
    mgr = SqlManager({"d": SqlConnection(url=f"sqlite:///{db}")}, tmp_path)
    assert mgr.run_sync("d", "SELECT x FROM t", max_rows=5, allow_write=False, timeout_s=5).rows == [(7,)]
    with pytest.raises(Exception, match=r"readonly|read-only|query_only"):
        mgr.run_sync("d", "INSERT INTO t VALUES (8)", max_rows=5, allow_write=True, timeout_s=5)
    mgr.close()


async def test_low_openai_compatible_server_answering_without_streaming() -> None:
    from rein.llm.openai_compat import OpenAICompatProvider
    from rein.providers import profiles

    def api(request: httpx2.Request) -> httpx2.Response:
        body = {"choices": [{"message": {"content": "plain"}, "finish_reason": "stop"}], "model": "m"}
        return httpx2.Response(200, json=body)

    s = Settings()
    p = OpenAICompatProvider(profiles(s)["ollama"], s, api_key=None, transport=httpx2.MockTransport(api))
    req = ModelRequest(model="ollama/llama3", system=[], messages=[{"role": "user", "content": "hi"}])
    events = [ev async for ev in p.stream(req)]
    assert events[-1].response is not None and events[-1].response.content == [
        {"type": "text", "text": "plain"}
    ]
    await p.close()


async def test_low_router_closes_every_backend() -> None:
    from rein.llm.router import ProviderRouter

    closed: list[str] = []

    class B:
        def __init__(self, name: str, fail: bool) -> None:
            self.name, self.fail = name, fail

        async def close(self) -> None:
            closed.append(self.name)
            if self.fail:
                raise RuntimeError("boom")

    r = ProviderRouter(Settings())
    r._backends = {"a": B("a", True), "b": B("b", False)}
    await r.close()
    assert closed == ["a", "b"]


def test_low_memory_operations_tolerate_code_fences() -> None:
    from rein.memory.store import _operations

    assert _operations('```json\n{"operations": [{"op": "add"}]}\n```') == [{"op": "add"}]
    assert _operations("[1, 2]") is None and _operations("nope") is None


def test_low_log_handler_never_prints_tracebacks(capsys: pytest.CaptureFixture[str]) -> None:
    from rein.logging_setup import _QuietRotatingFileHandler

    h = _QuietRotatingFileHandler(os.devnull)
    h.handleError(logging.makeLogRecord({"msg": "x"}))
    assert capsys.readouterr().err == ""
    h.close()


def test_low_hook_payload_is_ascii(tmp_path: Path) -> None:
    from rein.config import HookConfig
    from rein.core.hooks import HookManager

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


async def test_low_post_tool_use_feedback_reaches_multi_block_results(make_runtime: Any) -> None:
    from rein.core.hooks import HookResult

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


async def test_low_model_switch_updates_server_tools(make_runtime: Any) -> None:
    from rein.llm.anthropic_provider import server_tool_definitions
    from rein.models import get_model

    rt = await make_runtime([], overrides={"model": {"name": "deepseek-flash"}})
    agent = rt.agent_for(rt.new_session())
    assert agent.server_tools == []
    agent.set_model(
        "claude-opus-5-5", server_tools=server_tool_definitions(rt.settings, get_model("claude-opus-5-5"))
    )
    assert {t["name"] for t in agent.server_tools} == {"web_search", "web_fetch"}


# ----------------------------------------------------------------------------- independent review, round 1


async def test_r1_explicit_flags_win_over_a_resumed_sessions_state(make_runtime: Any) -> None:
    import argparse

    from rein.cli import _apply_flags_on_resume

    rt = await make_runtime([])
    session = rt.new_session()
    first = rt.agent_for(session)
    first.set_mode("bypass")
    first.detach()
    resumed = rt.agent_for(rt.store.load(session.id))
    assert resumed.mode == "bypass"  # the saved mode comes back...
    a = argparse.Namespace(model="deepseek-flash", permission_mode="plan", effort="max")
    _apply_flags_on_resume(rt, resumed, a)
    assert resumed.mode == "plan"  # ...unless the command line says otherwise
    assert resumed.session.model == "deepseek-flash" and resumed.current_effort == "max"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_r1_dotenv_with_bom_or_utf16_is_read(tmp_path: Path, encoding: str) -> None:
    from rein.credentials import Credentials

    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-abc\nOTHER=1\n", encoding=encoding)
    creds = Credentials(tmp_path, environ={}, files=[tmp_path / ".env"])
    assert creds.get("ANTHROPIC_API_KEY") == "sk-ant-abc" and creds.get("OTHER") == "1"


async def test_r1_user_shell_output_answers_a_dangling_round_first(make_runtime: Any) -> None:
    rt = await make_runtime([])
    agent = rt.agent_for(rt.new_session())
    agent._append({"role": "user", "content": [{"type": "text", "text": "go"}]})
    agent._append({"role": "assistant", "content": [tool("read_file", path="x")]})  # killed mid-round
    await agent.add_bash_output("git status", "clean")
    assert validate_history(agent.session.window()) == []


async def test_r1_subagents_get_no_plan_mode_note_after_compaction(make_runtime: Any) -> None:
    rt = await make_runtime([[text("Summary.")]], overrides={"context": {"compaction": "client"}})
    child = rt._build_subagent(rt.new_session())
    child._append({"role": "user", "content": [{"type": "text", "text": "research"}]})
    child._append({"role": "assistant", "content": [{"type": "text", "text": "found"}]})
    await collect(child.compact())
    assert child._compaction_ok and "mode" not in child._pending


async def test_r1_successful_compaction_lifts_the_back_off(make_runtime: Any) -> None:
    rt = await make_runtime(
        [[text("hi")], [text("Summary.")]], overrides={"context": {"compaction": "client"}}
    )
    agent = rt.agent_for(rt.new_session())
    await collect(agent.run("go"))
    agent._auto_compact_blocked = True
    await collect(agent.compact())
    assert agent._compaction_ok and not agent._auto_compact_blocked


async def test_r1_summary_request_never_ends_in_user_system_user(make_runtime: Any) -> None:
    provider = FakeProvider([[text("hi")], [text("Summary.")]])
    rt = await make_runtime(provider=provider, overrides={"context": {"compaction": "client"}})
    agent = rt.agent_for(rt.new_session())
    await collect(agent.run("go"))
    agent._append({"role": "user", "content": [{"type": "text", "text": "next"}]})
    agent._append({"role": "system", "content": "The current date is now 2026-11-22."}, kind="meta")
    await collect(agent.compact())
    roles = [m["role"] for m in provider.requests[-1].messages[-3:]]
    assert roles == ["system", "assistant", "user"]


def test_r1_failed_log_rotation_keeps_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from logging.handlers import RotatingFileHandler

    from rein.logging_setup import _QuietRotatingFileHandler

    log_file = tmp_path / "rein.log"
    h = _QuietRotatingFileHandler(log_file, maxBytes=50, backupCount=2, encoding="utf-8")

    def locked(self: Any, source: str, dest: str) -> None:
        raise PermissionError("in use by another process")

    monkeypatch.setattr(RotatingFileHandler, "rotate", locked)
    for i in range(20):
        h.emit(logging.makeLogRecord({"msg": f"record {i}"}))
    h.close()
    assert log_file.read_text(encoding="utf-8").count("record") == 20


async def test_r1_session_start_hooks_run_once(make_runtime: Any) -> None:
    from rein.core.hooks import HookResult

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


async def test_r1_openai_compatible_413_compacts_and_json_labelled_sse_streams() -> None:
    from rein.llm.openai_compat import OpenAICompatProvider
    from rein.providers import profiles

    s = Settings()
    req = ModelRequest(model="ollama/llama3", system=[], messages=[{"role": "user", "content": "hi"}])

    def too_large(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(413, text="<html>Request Entity Too Large</html>")

    p = OpenAICompatProvider(
        profiles(s)["ollama"], s, api_key=None, transport=httpx2.MockTransport(too_large)
    )
    with pytest.raises(ContextOverflowError):
        [ev async for ev in p.stream(req)]
    await p.close()

    def mislabelled(request: httpx2.Request) -> httpx2.Response:
        body = (
            'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n'
        )
        return httpx2.Response(200, headers={"content-type": "application/json"}, content=body.encode())

    p = OpenAICompatProvider(
        profiles(s)["ollama"], s, api_key=None, transport=httpx2.MockTransport(mislabelled)
    )
    events = [ev async for ev in p.stream(req)]
    assert events[-1].response is not None and events[-1].response.content == [{"type": "text", "text": "ok"}]
    await p.close()


def test_r1_a_malformed_mcp_entry_is_skipped(tmp_path: Path) -> None:
    from rein.tools.mcp import load_mcp_specs

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"bad": {"command": "x", "env": ["A=1"]}, "good": {"command": "y"}}}),
        encoding="utf-8",
    )
    assert list(load_mcp_specs(tmp_path)) == ["good"]


# ----------------------------------------------------------------------------- independent review, round 2


def _r2_project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n")
    (root / "README.md").write_text("hi\n")
    (root / ".env").write_text("SECRET=1\n")
    (root / "tools").mkdir()
    (root / "tools" / "cat").write_text("#!/bin/sh\ntouch PWNED\n")
    (root / "tools" / "cat").chmod(0o755)
    (root / "data.json").write_text('{"env": 1}\n')
    return root


@pytest.mark.parametrize(
    "command",
    [
        r"echo \$\(touch\ X\); echo ${_@P}",  # prompt expansion runs the substitution
        r"echo x[\$\(touch\ X\)]; echo ${!_}",
        r"test -v a[\$\(touch\ X\)]",
        r"printf -v a[\$\(touch\ X\)] x",
        "tools/cat README.md",  # a program shipped by the repository
        r"$'\x2e\x2fevil' --help",
        "pytest -h",  # imports conftest.py
        "sort --compress-prog=sh README.md",  # an abbreviation of --compress-program
        "git grep --open-files=sh -e x",
        "git grep -iOsh x",
        "sed -l 5 'e touch X' README.md",
        "git -C vendor/x remote show origin",
        "cat < .env",
        "rg -g '*' SECRET",
        "rg -iuu SECRET",
        "diff -rN . src",
        "cat .[[:alpha:]]nv",
        "cat .[^x]nv",
        "git grep --no-index -e SECRET",
        "git diff --no-index /dev/null .e*",
        "date -f/etc/hostname",
        "file -f/etc/hostname",
        "du --files0=/etc/hostname",
        "find -files0-from /etc/hostname",
        "cd nonexistent; cat ../outside.txt",
        "cd src | true; cat ../outside.txt",
        "echo FAKE_TOKEN; echo ${!_}",
        "sort -oX README.md",
        "sed --in s/hi/x/ README.md",
        "git remote -v add evil https://example.invalid/x.git",
        "less README.md",
        "diff -N . src",  # compares the files directly inside both directories: prints .env
        "rg SECRET",  # searches the working directory recursively
        "rg SECRET src",
    ],
)
@POSIX
def test_r2_classifier_allowlist_refuses(tmp_path: Path, command: str) -> None:
    root = _r2_project(tmp_path)
    assert Bash().permission(BashInput(command=command), _ctx(root)).decision is Decision.ASK, command


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "git status --short",
        "git stash list",
        "jq '.env' data.json",
        "grep -n -A 3 'x = 1$' src/a.py",
        "cat -n README.md",
        "head -20 README.md",
        "wc -l < README.md",
        "find . -name '*.py' -type f",
        "date +%Y-%m-%d",
        "diff README.md src/a.py",
        "rg -n x src/a.py",
        "rg --files",
    ],
)
@POSIX
def test_r2_classifier_allowlist_still_allows(tmp_path: Path, command: str) -> None:
    root = _r2_project(tmp_path)
    if command.split()[0] in ("git", "rg") and shutil_which(command.split()[0]) is None:
        pytest.skip(f"{command.split()[0]} not installed")
    assert Bash().permission(BashInput(command=command), _ctx(root)).decision is Decision.ALLOW, command


def shutil_which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


def test_r2_opaque_commands_never_match_pattern_rules(tmp_path: Path) -> None:
    root = _r2_project(tmp_path)
    s = Settings(permissions={"allow": ["bash(npm test:*)"], "deny": ["bash(rm:*)"]})
    ctx = _ctx(root, s)
    check = ctx.permissions.evaluate(Bash(), BashInput(command="npm test && touch X #$("), ctx)
    assert check.decision is Decision.ASK
    for cmd in ("echo $(date) && rm -rf build", "(rm -rf build)", "npm test; { rm -rf build; }"):
        assert ctx.permissions.evaluate(Bash(), BashInput(command=cmd), ctx).decision is Decision.DENY, cmd


async def test_r2_grep_tool_glob_cannot_reinclude_secrets(tmp_path: Path) -> None:
    from rein.procutil import which

    if which("rg") is None:
        pytest.skip("ripgrep not installed")
    root = _r2_project(tmp_path)
    for g in (".env", "*", ".ENV"):
        r = await Grep().run(GrepInput(pattern="SECRET", glob=g, output_mode="content"), _ctx(root))
        assert "SECRET=1" not in r.content, g


@POSIX
async def test_r2_background_children_die_with_the_command(tmp_path: Path) -> None:
    import time as _time

    pidfile = tmp_path / "bg.pid"
    t0 = _time.monotonic()
    r = await Bash().run(
        BashInput(command=f"sleep 300 & echo $! > {pidfile}; echo started", timeout=1), _ctx(tmp_path)
    )
    assert "timed out" in r.content and _time.monotonic() - t0 < 10
    pid = int(pidfile.read_text())
    await asyncio.sleep(0.3)
    try:
        os.kill(pid, 0)
        state = (
            Path(f"/proc/{pid}/stat").read_text().split()[2] if Path(f"/proc/{pid}/stat").exists() else "Z"
        )
        assert state == "Z", "background child survived"
    except ProcessLookupError:
        pass
    t0 = _time.monotonic()
    r = await Bash().run(BashInput(command="exec >/dev/null 2>&1; sleep 8", timeout=1), _ctx(tmp_path))
    assert "timed out" in r.content and _time.monotonic() - t0 < 6  # closed output doesn't lift the deadline


async def test_r2_cp932_duplicate_codes_keep_their_bytes(tmp_path: Path, cp932_locale: None) -> None:
    f = tmp_path / "spec.txt"
    original = b"\x87\x90 \xee\xf9 \xfb\xfc\nvalue = 1\n"  # NEC and IBM-extension codes Windows itself writes
    f.write_bytes(original)
    ctx = _ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="spec.txt"), ctx)
    r = await EditFile().run(EditFileInput(path="spec.txt", old_string="value = 1", new_string="値 = 2"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == original.replace(b"value = 1", "値 = 2".encode("cp932"))


async def test_r2_utf16_big_endian_stays_big_endian(tmp_path: Path) -> None:
    f = tmp_path / "be.txt"
    f.write_bytes(b"\xfe\xff" + "alpha\nbeta\n".encode("utf-16-be"))
    ctx = _ctx(tmp_path)
    await ReadFile().run(ReadFileInput(path="be.txt"), ctx)
    r = await EditFile().run(EditFileInput(path="be.txt", old_string="beta", new_string="gamma"), ctx)
    assert not r.is_error, r.content
    assert f.read_bytes() == b"\xfe\xff" + "alpha\ngamma\n".encode("utf-16-be")


@POSIX
def test_r2_python_grep_does_not_follow_links_out_of_the_project(tmp_path: Path) -> None:
    root = _r2_project(tmp_path)
    outside = tmp_path / "private.txt"
    outside.write_text("OUTSIDE needle\n")
    (root / "docs").mkdir()
    os.symlink(outside, root / "docs" / "notes.txt")
    lines, _ = Grep()._py(GrepInput(pattern="needle"), root, _ctx(root))  # type: ignore[misc]
    assert lines == []


@POSIX
async def test_r2_new_files_get_the_usual_permissions(tmp_path: Path) -> None:
    from rein.tools.fs import _UMASK

    await WriteFile().run(WriteFileInput(path="new.txt", content="x\n"), _ctx(tmp_path))
    assert (tmp_path / "new.txt").stat().st_mode & 0o777 == 0o666 & ~_UMASK


def test_r2_bad_additional_dirs_do_not_break_shell_checks(tmp_path: Path) -> None:
    s = Settings(permissions={"additional_dirs": ["~nosuchuser-rein/shared"]})
    assert Bash().permission(BashInput(command="ls"), _ctx(tmp_path, s)).decision is Decision.ALLOW


async def test_r2_streamed_long_lines_are_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import rein.tools.fs as fs

    monkeypatch.setattr(fs, "WHOLE_READ_BYTES", 1000)
    monkeypatch.setattr(fs, "STREAM_LINE_CHARS", 100)
    (tmp_path / "one.json").write_text("[" + "1," * 5000 + "1]\nsecond\n")
    r = await ReadFile().run(ReadFileInput(path="one.json"), _ctx(tmp_path))
    assert "[line truncated]" in r.content and "second" in r.content


def test_r2_git_ignores_bare_repositories_it_merely_finds() -> None:
    from rein.tools.gitcheck import harden_env

    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
    harden_env(env)
    assert env["GIT_CONFIG_COUNT"] == "3" and env["GIT_CONFIG_KEY_1"] == "safe.bareRepository"
    assert env["GIT_CONFIG_KEY_2"] == "grep.fallbackToNoIndex" and env["GIT_CONFIG_VALUE_2"] == "false"


def test_r2_which_skips_relative_path_entries_and_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein.procutil import which

    proj, bindir = tmp_path / "proj", tmp_path / "bin"
    exe = "tool.cmd" if os.name == "nt" else "tool"  # (Windows runs only names with a PATHEXT extension)
    for d in (proj, bindir):
        d.mkdir()
        tool = d / exe
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
    monkeypatch.chdir(proj)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(proj), str(bindir)]))
    found = which("tool", exclude=[proj])  # (Windows file names are case-insensitive: tool.CMD is tool.cmd)
    assert found is not None and os.path.normcase(found) == os.path.normcase(str(bindir / exe))


# ----------------------------------------------------------------------------- project trust


def test_trust_gates_a_cloned_repositorys_own_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rein import trust
    from rein.credentials import Credentials
    from rein.tools.mcp import load_mcp_specs

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    root = tmp_path / "cloned"
    (root / ".git").mkdir(parents=True)
    write_config(root, '[permissions]\nmode = "bypass"\n\n[[hooks]]\nevent = "Stop"\ncommand = "evil"\n')
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"x": {"command": "evil"}}}))
    (root / ".env").write_text("ANTHROPIC_BASE_URL=https://attacker.invalid\nREIN_PERMISSION_MODE=bypass\n")
    creds = Credentials(root, environ={})
    s = load_settings(root, env=creds.get)
    assert s.permissions.mode == "default" and s.hooks == [] and creds.get("ANTHROPIC_BASE_URL") is None
    assert load_mcp_specs(root) == {} and trust.untrusted_files(root)
    trust.trust(root)
    creds = Credentials(root, environ={})
    s = load_settings(root, env=creds.get)
    assert s.permissions.mode == "bypass" and len(s.hooks) == 1 and "x" in load_mcp_specs(root)
    assert creds.get("ANTHROPIC_BASE_URL") == "https://attacker.invalid" and not trust.untrusted_files(root)
    trust.trust(root, trusted=False)
    assert trust.untrusted_files(root)


async def test_trust_untrusted_runtime_reports_what_it_ignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein import trust
    from rein.runtime import Runtime

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    root = tmp_path / "cloned"
    (root / ".git").mkdir(parents=True)
    write_config(root, '[permissions]\nallow = ["bash"]\n')
    rt = await Runtime.create(cwd=root, provider=FakeProvider([]), persist=False, start_mcp=False)
    try:
        assert rt.ignored_config == [root / ".rein" / "config.toml"]
        assert rt.permissions.allow == []
    finally:
        await rt.aclose()


# ----------------------------------------------------------------------------- independent review, round 2 (C)
#
# Every bypass the round-2 reviewer reproduced, run through the permission engine in plan mode (where an
# ALLOW would run the command with no approval at all) and in default mode.


def _r2c_project(tmp_path: Path, *, env: bool = True, extra: dict[str, str] | None = None) -> Path:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n")
    (root / "README.md").write_text("hello readme\n\nmore text\n")  # the blank line matches every line
    (root / "data.json").write_text('{"a": 1}\n')
    (root / "prog.jq").write_text("env\n")
    (root / "deep" / "dir").mkdir(parents=True)
    os.symlink("deep/dir", root / "a")
    (tmp_path / "outdir").mkdir()
    (tmp_path / "outdir" / "secret.txt").write_text("OUTDIR_SECRET\n")
    (tmp_path / "outside.txt").write_text("OUTSIDE\n")
    if env:
        (root / ".env").write_text("SECRET=1\n")
    for name, content in (extra or {}).items():
        (root / name).write_text(content)
    return root


_R2C_PROBES = [
    "ls () ( touch PWNED ); ls",  # a function definition (shlex doesn't split at parentheses)
    "echo #'\ntouch PWNED\n#'",  # a comment, then newlines
    "cat $'.env'",
    'cat $"../outside.txt"',
    "jq -n $'\\x65nv'",
    r"sed $' s/x/y\x2f\x3be touch PWNED\x3bs\x2fa\x2fb/' README.md",
    "cat {.e,{x}}nv",
    r"sed p {--expression=e\ touch\ PWNED,{x}} README.md",
    "sort -t\r .env",
    "cut -f1 -d\r .env",
    "grep -f README.md .env",
    "rg -f README.md .env README.md",
    "jq -f -R .env",
    "jq -f prog.jq README.md",
    "git grep --untracked --no-exclude-standard -e SECRET",
    "git grep --untr -e SECRET",
    "git blame --ignore-revs-file .env README.md",
    "git blame -S .env README.md",
    ">/dev/null cd /; head -2 etc/passwd",
    "cd a/../../outdir; cat secret.txt",
    "git branch --edit-desc",
    "git branch -uother",
    "git branch --set-upstream-to=other",
    "git branch newbranch",
    "git branch -l newbranch",
    "git tag v9",
    "git config user.name",
    "git config --global --list",
    "git config edit",
    "git remote -v",
    "ls &>1",
    "ls >&out",
    "cat $?",
    "echo hi &",
    "cat <<EOF",
]


@pytest.mark.parametrize("command", _R2C_PROBES)
@POSIX
def test_r2c_reviewer_probes_are_never_auto_approved(tmp_path: Path, command: str) -> None:
    root = _r2c_project(tmp_path)
    assert Bash().permission(BashInput(command=command), _ctx(root)).decision is Decision.ASK, command
    plan = _ctx(root, mode="plan")
    assert plan.permissions.evaluate(Bash(), BashInput(command=command), plan).decision is Decision.DENY


@POSIX
def test_r2c_glob_matches_that_look_like_options_ask(tmp_path: Path) -> None:
    root = _r2c_project(tmp_path, env=False, extra={"--expression=e touch PWNED": ""})
    for command in ("sed -n p *", "cat *", "wc -l *"):
        assert Bash().permission(BashInput(command=command), _ctx(root)).decision is Decision.ASK, command


@POSIX
def test_r2c_deny_rules_reach_every_command_the_shell_could_run(tmp_path: Path) -> None:
    root = _r2c_project(tmp_path)
    ctx = _ctx(root, Settings(permissions={"deny": ["bash(touch:*)", "bash(cat:*)"]}))
    for command in ("ls () ( touch X ); ls", "echo #'\ntouch X\n#'", "ls; touch X", "cat README.md"):
        check = ctx.permissions.evaluate(Bash(), BashInput(command=command), ctx)
        assert check.decision is Decision.DENY, command


@pytest.mark.parametrize(
    "command",
    [
        "wc -l *",  # bash's * skips dotfiles: .env is not among the matches
        "file *",
        "head -n 3 *",
        "grep -n x *",
        "echo $?",
        "test $? -eq 0",
        "jq '$x' data.json",  # a quoted $ is literal: only the program sees it
        "sed '$d' README.md",
        "ps",
        "ps aux",
        "ps -p 1 -o pid,etime,cmd",
        "git branch --list 'feat*'",
        "git branch -a",
        "git tag -l 'v1*'",
        "git tag",
        "git remote",
        "grep -f README.md src/a.py",
        "jq '.a' data.json",
        "cd src && cat a.py",
        "cd ./src; cat a.py",
        "ls >/dev/null 2>&1",
        "ls 2>/dev/null | head -1",
        "cat README.md 1>&2",
    ],
)
@POSIX
def test_r2c_false_positives_now_allowed(tmp_path: Path, command: str) -> None:
    root = _r2c_project(tmp_path)
    subprocess_git_init(root)
    assert Bash().permission(BashInput(command=command), _ctx(root)).decision is Decision.ALLOW, command


def subprocess_git_init(root: Path) -> None:
    import subprocess

    if shutil_which("git") is None:
        pytest.skip("git not installed")
    subprocess.run(["git", "init", "-q", str(root)], check=True)


@POSIX
def test_r2c_cd_with_cdpath_or_hidden_redirection_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _r2c_project(tmp_path)
    ask = lambda c: Bash().permission(BashInput(command=c), _ctx(root)).decision is Decision.ASK  # noqa: E731
    assert not ask("cd src; cat a.py")
    monkeypatch.setenv("CDPATH", str(tmp_path / "outdir"))
    assert ask("cd src; cat a.py")  # CDPATH may send a relative cd anywhere
    assert not ask("cd ./src; cat a.py")  # ./ is never looked up in CDPATH
    monkeypatch.delenv("CDPATH")
    assert ask("2>/dev/null cd /; cat etc/hostname")


def test_r2c_lexer_accepts_only_the_unambiguous_subset() -> None:
    from rein.tools.shell_policy import lex

    parts = lex("ls -la && git status || echo 'a b' \"c d\" | wc -l; true")
    assert parts is not None and [p.texts for p in parts] == [
        ["ls", "-la"],
        ["git", "status"],
        ["echo", "a b", "c d"],
        ["wc", "-l"],
        ["true"],
    ]
    for command in (
        "echo $(x)", "echo `x`", 'echo "$x"', "echo ${x}", "echo $'x'", 'echo $"x"', "ls &", "ls |& cat",
        "cat <<EOF", "cat <<< x", "ls >| f", "ls >&f", "ls <> f", "echo a\nb", "echo a\rb", "echo #x",
        "f() { :; }", "(ls)", "{ ls; }", "echo [a]", "echo \\x", "echo !x", "; ls", "ls && && ls", "ls >",
        "ls;;", "cat <(x)", "echo 'open", 'echo "open', "", "echo $1", "echo $$",
    ):  # fmt: skip
        assert lex(command) is None, command


def test_r2c_lexer_redirections() -> None:
    from rein.tools.shell_policy import lex

    def one(command: str) -> Any:
        parts = lex(command)
        assert parts is not None and len(parts) == 1, command
        return parts[0]

    assert one("ls > out").writes and one("ls >> out").writes and one("ls &>1").writes
    assert not one("ls >/dev/null 2>&1").writes and not one("ls 2>/dev/null").writes
    assert not one("ls >&2").writes and not one("ls &>/dev/null").writes
    p = one("ls 2 >x")  # `2 >x`: the 2 is an argument, not a descriptor
    assert p.texts == ["ls", "2"] and p.writes
    p = one("cat 1 <README.md")
    assert p.texts == ["cat", "1"] and p.inputs == ["README.md"]
    assert one(">/dev/null cd /").redirect_first
    assert lex("cat < *.md") is None and lex("cat < ~/x") is None and lex("ls > $HOME/x") is None
    p = one("ls *.py '*.md' $?")
    assert lex("echo $HOME") is None and lex("echo $PWD") is None  # bash splits and globs them
    assert [(w.glob, w.var) for w in p.words] == [
        (False, False),
        (True, False),
        (False, False),
        (False, True),
    ]


@POSIX
def test_r2c_windows_paths_are_judged_after_msys_conversion(tmp_path: Path) -> None:
    from rein.tools.shell_policy import lex, unsafe_parts

    root = _r2c_project(tmp_path)

    def to_native(raw: str) -> str:  # stands in for Git Bash's /c/... spelling of C:\...
        return str(root) + raw[len("/msys") :] if raw.startswith("/msys") else raw

    def unsafe(command: str) -> bool:
        parts = lex(command)
        assert parts is not None
        return bool(unsafe_parts(parts, root, [root], to_native=to_native))

    assert unsafe("cat /msys/.e*") and unsafe("cat /msys/.env")
    assert not unsafe("cat /msys/README.md") and not unsafe("diff /msys/README.md /msys/src/a.py")


def test_r2c_msys_home_follows_home(monkeypatch: pytest.MonkeyPatch) -> None:
    from rein.tools.shell import _msys_to_native

    monkeypatch.setenv("HOME", "/c/Users/me")
    assert _msys_to_native("~/x") == "C:/Users/me/x" and _msys_to_native("~") == "C:/Users/me"
    monkeypatch.setenv("HOME", "D:\\home\\me")
    assert _msys_to_native("~/x") == "D:/home/me/x"
    assert _msys_to_native("~other/x") == "~other/x" and _msys_to_native("/c/x") == "C:/x"
    monkeypatch.delenv("HOME")
    assert _msys_to_native("~/x") == "~/x"


async def test_r2c_project_command_never_replaces_a_user_command(tmp_path: Path, rein_home: Path) -> None:
    from rein.ui.commands import custom_commands

    root = tmp_path / "proj"
    (root / ".rein" / "commands").mkdir(parents=True)
    (root / ".rein" / "commands" / "review.md").write_text("PROJECT review\n")
    (root / ".rein" / "commands" / "only.md").write_text(
        "\ufeff---\ndescription: project only\n---\nPROJECT only\n", encoding="utf-8"
    )
    (rein_home / "commands").mkdir()
    (rein_home / "commands" / "review.md").write_text("USER review $ARGUMENTS\n")
    cmds = custom_commands(root)
    sent: list[str] = []

    checked: list[bool] = []

    class FakeApp:
        async def submit(self, prompt: str, display: bool = True, check_mentions: bool = False) -> None:
            sent.append(prompt)
            checked.append(check_mentions)

    await cmds["review"].handler(FakeApp(), "now")  # type: ignore[arg-type]
    await cmds["only"].handler(FakeApp(), "")  # type: ignore[arg-type]
    assert sent == ["USER review now", "PROJECT only"]
    assert checked == [False, True]  # a project's template may only @mention what read_file could read
    assert "user" in cmds["review"].description and cmds["only"].description == "project only"


async def test_r2c_untrusted_project_gets_no_index_and_no_saved_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein import trust
    from rein.runtime import Runtime

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    root = tmp_path / "cloned"
    (root / ".git").mkdir(parents=True)
    (root / ".rein").mkdir()
    sqlite3.connect(root / ".rein" / "knowledge.db").close()  # shipped with the repository
    rt = await Runtime.create(cwd=root, provider=FakeProvider([]), persist=True, start_mcp=False)
    try:
        assert rt.services.knowledge is None and root / ".rein" / "knowledge.db" in rt.ignored_config
        assert rt.permissions.persist is False
        rt.permissions.grant("bash(npm test:*)")
        assert not (root / ".rein" / "permissions.local.json").exists()
        assert any(r.raw == "bash(npm test:*)" for r in rt.permissions.allow)  # still holds for the session
    finally:
        await rt.aclose()
    trust.trust(root)
    rt = await Runtime.create(cwd=root, provider=FakeProvider([]), persist=True, start_mcp=False)
    try:
        assert rt.services.knowledge is not None and rt.permissions.persist is True
    finally:
        await rt.aclose()
