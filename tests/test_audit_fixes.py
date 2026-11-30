"""Regression tests for the architecture-audit fixes (2026-11-30)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from rein.config import HookConfig, Settings, SqlConnection
from rein.core.hooks import HookManager
from rein.core.messages import user_message
from rein.core.permissions import Decision, PermissionEngine
from rein.core.session import Session, SessionConflict, SessionStore
from rein.storage.db import Database
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.shell import Bash, BashInput

from .conftest import write_config


def _ctx(root: Path, settings: Settings, engine: PermissionEngine, **services: Any) -> ToolContext:
    return ToolContext(
        root=root,
        settings=settings,
        session=Session("s", str(root), "m", 0.0),
        files=FileTracker(),
        services=Services(**services),
        permissions=engine,
    )


# ----------------------------------------------------------------- bash: allow rules and redirections


@pytest.mark.parametrize(
    "cmd",
    [
        "git diff >> .git/hooks/pre-commit",
        "npm test 2>&1 > ../outside.txt",
        "npm test > out.txt",
        "ls && npm test > out.txt",
    ],
)
def test_prefix_allow_rule_does_not_cover_a_redirection_that_writes(project: Path, cmd: str) -> None:
    s = Settings()
    s.permissions.allow = ["bash(git diff:*)", "bash(npm test:*)"]
    eng = PermissionEngine(s, project, persist=False)
    check = eng.evaluate(Bash(), BashInput(command=cmd), _ctx(project, s, eng))
    assert check.decision is Decision.ASK
    assert check.suggest is None  # no standing rule offered for a write through a redirection


def test_prefix_allow_rule_still_covers_the_plain_command(project: Path) -> None:
    s = Settings()
    s.permissions.allow = ["bash(npm test:*)"]
    eng = PermissionEngine(s, project, persist=False)
    for cmd in ("npm test", "npm test --watch=false", "npm test >/dev/null 2>&1"):
        assert eng.evaluate(Bash(), BashInput(command=cmd), _ctx(project, s, eng)).decision is Decision.ALLOW


def test_bare_bash_grant_and_deny_rules_still_apply_to_redirections(project: Path) -> None:
    s = Settings()
    s.permissions.allow = ["bash"]
    eng = PermissionEngine(s, project, persist=False)
    ctx = _ctx(project, s, eng)
    assert eng.evaluate(Bash(), BashInput(command="npm test > out.txt"), ctx).decision is Decision.ALLOW
    s2 = Settings()
    s2.permissions.deny = ["bash(npm test:*)"]
    eng2 = PermissionEngine(s2, project, persist=False)
    check = eng2.evaluate(Bash(), BashInput(command="npm test > out.txt"), _ctx(project, s2, eng2))
    assert check.decision is Decision.DENY


# ----------------------------------------------------------------- trust pinned to file contents


def test_trust_is_withdrawn_when_trusted_config_changes(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein import trust

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    write_config(project, '[permissions]\nmode = "default"\n')
    trust.trust(project)
    assert trust.is_trusted(project) and trust.trust_state(project) == "trusted"
    # a pull adds an MCP server
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"x": {"command": "evil"}}}))
    assert trust.trust_state(project) == "changed" and not trust.is_trusted(project)
    assert trust.untrusted_files(project)
    trust.trust(project)  # the user confirms again
    assert trust.is_trusted(project)
    # an edit of the committed config
    write_config(project, '[permissions]\nmode = "bypass"\n')
    assert not trust.is_trusted(project)


def test_trust_legacy_entries_need_one_explicit_confirmation(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein import trust
    from rein.paths import rein_home

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    write_config(project, "[shell]\ntimeout_s = 5\n")
    key = os.path.normcase(str(project.resolve()))
    (rein_home() / "trusted.json").write_text(json.dumps({"projects": [key]}))
    # A path-only record says nothing about what the files were: not trusted until confirmed...
    assert trust.trust_state(project) == "legacy" and not trust.is_trusted(project)
    assert trust.untrusted_files(project)
    assert trust.trust_state(project) == "legacy"  # (and checking doesn't silently pin anything)
    trust.trust(project)  # ...which `rein trust` or the start prompt records
    assert trust.is_trusted(project)
    write_config(project, "[shell]\ntimeout_s = 6\n")
    assert trust.trust_state(project) == "changed"


def test_reins_own_saved_grant_keeps_the_project_trusted(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein import trust
    from rein.config import persist_allow_rule

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    trust.trust(project)
    persist_allow_rule(project, "bash(make test:*)")
    assert trust.is_trusted(project)
    # but a grants file someone else wrote is a change
    (project / ".rein" / "permissions.local.json").write_text(json.dumps({"allow": ["bash"]}))
    assert not trust.is_trusted(project)


def test_untrusted_project_grants_dont_pin(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rein import trust

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    trust.trust(project)
    (project / ".env").write_text("REIN_PERMISSION_MODE=bypass\n")  # changed: no longer trusted
    from rein.config import persist_allow_rule

    persist_allow_rule(project, "bash(x:*)")  # must not bless the foreign .env
    assert not trust.is_trusted(project)


# ----------------------------------------------------------------- credentials in child processes


def test_scrub_env_helpers() -> None:
    from rein.procutil import is_credential_name, scrub_env

    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "NPM_TOKEN",
        "DATABASE_PASSWORD",
        "OPENAI_API_KEY",
        "SSH_AUTH_SOCK",
        "NPM_CONFIG__AUTH",
        "STRIPE_SECRET",
    ):
        assert is_credential_name(name), name
    for name in ("PATH", "HOME", "GIT_AUTHOR_NAME", "LANG", "VIRTUAL_ENV", "PYTHONPATH", "TERM"):
        assert not is_credential_name(name), name
    env = {"PATH": "/bin", "GH_TOKEN": "x", "MY_CUSTOM": "y", "AWS_PROFILE": "p"}
    assert scrub_env(dict(env), credentials=True) == {"PATH": "/bin", "MY_CUSTOM": "y", "AWS_PROFILE": "p"}
    assert scrub_env(dict(env), patterns=["aws_*", "MY_*"]) == {"PATH": "/bin", "GH_TOKEN": "x"}


@pytest.mark.skipif(os.name == "nt", reason="printenv in Git Bash differs; covered by the helper test")
async def test_read_only_command_gets_no_credentials_approved_one_keeps_them(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein.tools.shell import find_bash

    if find_bash(None, project) is None:
        pytest.skip("bash not available")
    monkeypatch.setenv("GH_TOKEN", "ghs_secretvalue")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-xyz")
    s = Settings()
    eng = PermissionEngine(s, project, persist=False)
    ctx = _ctx(project, s, eng)
    from rein.core.permissions import PermissionCheck

    real = Bash.permission
    # No command that prints the environment is classified read-only; pretend this one were (a
    # classifier gap is exactly what the scrub is for).
    monkeypatch.setattr(
        Bash,
        "permission",
        lambda self, a, c: (
            PermissionCheck(Decision.ALLOW, read_only=True) if a.command == "printenv" else real(self, a, c)
        ),
    )
    ro = BashInput(command="printenv")
    out = (await Bash().run(ro, ctx)).content
    assert "ghs_secretvalue" not in str(out) and "sk-ant-xyz" not in str(out) and "PATH=" in str(out)
    # a command the user approves (not read-only) may need the token (`gh pr create`): kept,
    # while the harness's own provider key is still scrubbed
    rw = BashInput(command="printenv > /dev/null; printenv GH_TOKEN; printenv ANTHROPIC_API_KEY; true")
    out2 = str((await Bash().run(rw, ctx)).content)
    assert "ghs_secretvalue" in out2 and "sk-ant-xyz" not in out2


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


# ----------------------------------------------------------------- hooks that fail closed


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


# ----------------------------------------------------------------- memory


async def test_memory_update_refuses_secrets() -> None:
    from rein.memory.store import MemoryStore

    db = Database(":memory:")
    try:
        mem = MemoryStore(db, "/p")
        mid, _ = await mem.add("The deploy script lives in ops/deploy.sh.")
        with pytest.raises(ValueError, match="secret"):
            mem.update(mid, content="deploy token is ghp_abcdefghijklmnopqrstuvwxyz0123")
        with pytest.raises(ValueError):
            mem.update(mid, content="   ")
        assert mem.list()[0].content == "The deploy script lives in ops/deploy.sh."
    finally:
        db.close()


async def test_failed_memory_extraction_keeps_the_cursor(make_runtime: Any) -> None:
    rt = await make_runtime([])
    if rt.services.memory is None:
        pytest.skip("memory disabled")
    s = rt.new_session()
    rt.store.append(s, user_message("hello " * 50))
    calls: list[int] = []

    async def boom(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        calls.append(len(msgs))
        raise RuntimeError("provider down")

    rt.services.memory.extract = boom  # type: ignore[method-assign]
    assert await rt.extract_memories(s) == []
    assert int(s.state.get("memory_cursor", 0)) == 0  # nothing was processed: retry from the start

    async def ok(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        calls.append(len(msgs))
        return ["+ #1 x"]

    rt.services.memory.extract = ok  # type: ignore[method-assign]
    assert await rt.extract_memories(s) == ["+ #1 x"]
    assert calls == [1, 1] and s.state["memory_cursor"] == len(s.messages)


async def test_overlapping_memory_extractions_run_once(make_runtime: Any) -> None:
    rt = await make_runtime([])
    if rt.services.memory is None:
        pytest.skip("memory disabled")
    s = rt.new_session()
    rt.store.append(s, user_message("hello " * 50))
    gate = asyncio.Event()
    calls = 0

    async def slow(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        nonlocal calls
        calls += 1
        await gate.wait()
        return []

    rt.services.memory.extract = slow  # type: ignore[method-assign]
    first = asyncio.create_task(rt.extract_memories(s))
    await asyncio.sleep(0)
    assert await rt.extract_memories(s) == []  # skipped while the first is in flight
    gate.set()
    await first
    assert calls == 1


# ----------------------------------------------------------------- RAG stays inside the project


async def test_rag_skips_paths_outside_the_project(project: Path, tmp_path: Path) -> None:
    from rein.config import RagConfig
    from rein.rag.knowledge import KnowledgeBase

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.md").write_text("# private\nsomething personal " * 20)
    (project / "docs").mkdir()
    (project / "docs" / "a.md").write_text("# guide\nproject docs " * 20)
    link = project / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        link = None  # no symlink privilege (Windows)
    paths = ["docs", str(outside), "../outside", *(["linked"] if link else [])]
    kb = KnowledgeBase(project, RagConfig(paths=paths), None, db_path=tmp_path / "kb.db")
    try:
        rep = await kb.index()
        assert kb.stats()["documents"] == 1
        assert sum("outside the project" in e for e in rep.errors) == len(paths) - 1
    finally:
        kb.close()
    kb2 = KnowledgeBase(
        project,
        RagConfig(paths=[str(outside)], allow_outside_project=True),
        None,
        db_path=tmp_path / "kb2.db",
    )
    try:
        await kb2.index()
        assert kb2.stats()["documents"] == 1
    finally:
        kb2.close()


# ----------------------------------------------------------------- SQL reads without DB enforcement


def test_sql_reads_ask_on_backends_without_database_enforced_read_only(tmp_path: Path) -> None:
    from rein.tools.sql import SqlManager, SqlQuery, SqlQueryInput

    s = Settings()
    eng = PermissionEngine(s, tmp_path, persist=False)
    mgr = SqlManager(
        {
            "lite": SqlConnection(url=f"sqlite:///{tmp_path / 'x.db'}"),
            "duck": SqlConnection(url="duckdb:///analytics.duckdb"),
        },
        tmp_path,
    )
    ctx = _ctx(tmp_path, s, eng, sql=mgr)
    q = SqlQuery()
    lite = eng.evaluate(q, SqlQueryInput(connection="lite", sql="SELECT 1"), ctx)
    assert lite.decision is Decision.ALLOW
    duck = eng.evaluate(q, SqlQueryInput(connection="duck", sql="SELECT * FROM read_csv('/etc/passwd')"), ctx)
    assert duck.decision is Decision.ASK and duck.suggest == "sql_query(duck:read)"
    s.permissions.allow = ["sql_query(duck:read)"]
    eng2 = PermissionEngine(s, tmp_path, persist=False)
    assert eng2.evaluate(q, SqlQueryInput(connection="duck", sql="SELECT 1"), ctx).decision is Decision.ALLOW


# ----------------------------------------------------------------- one session, two processes


def test_second_writer_to_a_session_gets_a_clear_conflict(tmp_path: Path) -> None:
    db1, db2 = Database(tmp_path / "state.db"), Database(tmp_path / "state.db")
    try:
        a, b = SessionStore(db1), SessionStore(db2)
        s = a.create(str(tmp_path), "m")
        a.append(s, user_message("first"))
        s_other = b.load(s.id)  # another terminal resumes the same session
        b.append(s_other, user_message("from the other process"))
        with pytest.raises(SessionConflict, match="another rein process"):
            a.append(s, user_message("stale writer"))
        assert len(s.messages) == 1  # the in-memory transcript is not ahead of the database
        assert "from the other process" in json.dumps(b.load(s.id).messages[-1])
    finally:
        db1.close()
        db2.close()


# ----------------------------------------------------------------- new credential files are owner-only


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_new_secret_files_are_owner_only(tmp_path: Path) -> None:
    from rein.tools.fs import _atomic_write

    _atomic_write(tmp_path / ".env", "TOKEN=x\n")
    _atomic_write(tmp_path / "notes.md", "hi\n")
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE((tmp_path / "notes.md").stat().st_mode) & 0o044  # ordinary files unchanged
    existing = tmp_path / "id_rsa"
    existing.write_text("old")
    existing.chmod(0o640)
    _atomic_write(existing, "new")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640  # existing files keep their mode


# ================================================================= second review (2026-11-30)

# ----------------------------------------------------------------- sql_schema follows the read policy


def _sqlite_with_view(tmp_path: Path) -> Path:
    import sqlite3

    db = tmp_path / "v.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO t VALUES (1, 'table-row')")
    c.execute("CREATE VIEW v AS SELECT name || '-via-view' AS name FROM t")
    c.commit()
    c.close()
    return db


def test_schema_samples_views_only_where_reads_are_database_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein.tools import sql as sqlmod
    from rein.tools.sql import SqlManager

    db = _sqlite_with_view(tmp_path)
    mgr = SqlManager({"x": SqlConnection(url=f"sqlite:///{db}")}, tmp_path)
    try:
        assert "table-row-via-view" in mgr.schema_sync("x", ["v"])  # SQLite: enforced, sampled
        ran: list[str] = []
        real = mgr.run_sync

        def spy(name: str, sql: str, **kw: Any) -> Any:
            ran.append(sql)
            return real(name, sql, **kw)

        monkeypatch.setattr(mgr, "run_sync", spy)
        monkeypatch.setattr(sqlmod, "read_only_enforced", lambda backend: False)  # as on DuckDB, MSSQL...
        out = mgr.schema_sync("x", ["t", "v"])
        assert "table-row" in out and "via-view" not in out and "no sample rows for a view" in out
        assert ran and all('"v"' not in q and " v " not in q for q in ran)  # the view's query never ran
    finally:
        mgr.close()


def test_only_backends_that_enforce_read_only_count_as_such() -> None:
    from rein.tools.sql import read_only_enforced

    for b in ("sqlite", "postgresql", "mysql", "mariadb"):
        assert read_only_enforced(b)
    for b in ("duckdb", "mssql", "oracle", "snowflake", "bigquery", "redshift", "trino", "clickhouse"):
        assert not read_only_enforced(b)


# ----------------------------------------------------------------- Windows: owner-only DACL


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
def test_windows_secret_files_get_an_owner_only_dacl(tmp_path: Path) -> None:
    import subprocess

    from rein.tools.fs import _atomic_write

    icacls = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe")
    for name in (".env", "id_rsa"):
        f = tmp_path / name
        _atomic_write(f, "TOKEN=x\n")
        _atomic_write(f, "TOKEN=y\n")  # rewriting an existing one keeps it protected
        out = subprocess.run([icacls, str(f)], capture_output=True, text=True, check=True).stdout
        aces = [ln.strip() for ln in out.splitlines()[:-2] if ln.strip()]  # (last lines: summary)
        assert "(I)" not in out, out  # nothing inherited from the folder
        for broad in (
            "Everyone",
            "BUILTIN\\Users",
            "Authenticated Users",
            "BUILTIN\\Administrators",
            "OWNER RIGHTS",
        ):
            assert broad not in out, out
        assert os.environ.get("USERNAME", "").lower() in out.lower(), out
        assert len(aces) == 2, out  # the user and SYSTEM
        assert f.read_text() == "TOKEN=y\n"
    plain = tmp_path / "notes.md"
    _atomic_write(plain, "hi\n")
    assert "(I)" in subprocess.run([icacls, str(plain)], capture_output=True, text=True).stdout


# ----------------------------------------------------------------- sessions: a lease for the whole turn


def _two_stores(tmp_path: Path) -> tuple[Database, Database, SessionStore, SessionStore]:
    d1, d2 = Database(tmp_path / "state.db"), Database(tmp_path / "state.db")
    return d1, d2, SessionStore(d1), SessionStore(d2)


def test_lease_excludes_a_second_writer_and_state_is_compare_and_swap(tmp_path: Path) -> None:
    from rein.core.session import SessionBusy

    d1, d2, a, b = _two_stores(tmp_path)
    try:
        s = a.create(str(tmp_path), "m")
        a.append(s, user_message("first"))
        other = b.load(s.id)
        a.acquire(s)
        with pytest.raises(SessionBusy):
            b.acquire(other)  # refused before it can run anything
        with pytest.raises(SessionConflict):
            b.append(other, user_message("sneaking in"))  # and it can't write around the lease
        a.append(s, user_message("second"))
        s.state["x"] = 1
        a.save_state(s)
        a.release(s)
        with pytest.raises(SessionConflict):
            b.acquire(other)  # free now, but its copy is stale: resume again
        with pytest.raises(SessionConflict):
            b.save_state(other)  # a stale copy can't overwrite newer state
        fresh = b.load(s.id)
        b.acquire(fresh)
        fresh.state["y"] = 2
        b.save_state(fresh)
        b.release(fresh)
        assert b.load(s.id).state == {"x": 1, "y": 2}
    finally:
        d1.close()
        d2.close()


def test_lapsed_or_dead_owner_lease_can_be_taken_over(tmp_path: Path) -> None:
    import socket

    d1, d2, a, b = _two_stores(tmp_path)
    try:
        s = a.create(str(tmp_path), "m")
        d1.execute(
            "UPDATE sessions SET lease_owner=?, lease_until=? WHERE id=?", ("elsewhere|1|x", 0.0, s.id)
        )
        b.acquire(b.load(s.id))  # lapsed
        b.release(b.load(s.id))
        if os.name != "nt":
            # a process of this machine that no longer exists, lease still unexpired
            import subprocess

            p = subprocess.Popen([sys.executable, "-c", "pass"])
            p.wait()
            d1.execute(
                "UPDATE sessions SET lease_owner=?, lease_until=? WHERE id=?",
                (f"{socket.gethostname()}|{p.pid}|x", 9e12, s.id),
            )
            b.acquire(b.load(s.id))
    finally:
        d1.close()
        d2.close()


_HOLDER = """
import sys
from rein.core.session import SessionStore
from rein.storage.db import Database

db = Database(sys.argv[1])
store = SessionStore(db)
s = store.load(sys.argv[2])
store.acquire(s)
print("held", flush=True)
sys.stdin.readline()
store.release(s)
print("released", flush=True)
"""


def test_lease_across_two_real_processes(tmp_path: Path) -> None:
    import subprocess

    from rein.core.session import SessionBusy

    db = Database(tmp_path / "state.db")
    try:
        store = SessionStore(db)
        s = store.create(str(tmp_path), "m")
        proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(tmp_path / "state.db"), s.id],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            assert proc.stdout.readline().strip() == "held"
            with pytest.raises(SessionBusy):
                store.acquire(store.load(s.id))
            proc.stdin.write("\n")
            proc.stdin.flush()
            assert proc.stdout.readline().strip() == "released"
            store.acquire(store.load(s.id))
        finally:
            proc.kill()
            proc.wait()
    finally:
        db.close()


async def test_second_process_runs_no_tool_while_a_turn_is_in_progress(make_runtime: Any) -> None:
    from pydantic import BaseModel

    from rein.core.session import SessionBusy
    from rein.llm.fake import text, tool
    from rein.tools.base import Tool, ToolResult

    class _In(BaseModel):
        pass

    started, release = asyncio.Event(), asyncio.Event()
    side_effects: list[str] = []

    class Slow(Tool):
        name, description, read_only = "slow", "test", True
        Input = _In

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            side_effects.append("A")
            started.set()
            await release.wait()
            return ToolResult("done")

    class Effect(Tool):
        name, description, read_only = "effect", "test", True
        Input = _In

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            side_effects.append("B")
            return ToolResult("done")

    rt_a = await make_runtime([[tool("slow")], [text("ok")]])
    rt_b = await make_runtime([[tool("effect")], [text("ok")]])  # same state.db, its own connection
    rt_a.registry.add(Slow())
    rt_b.registry.add(Effect())
    agent_a = rt_a.agent_for(rt_a.new_session())
    turn = asyncio.create_task(collect_events(agent_a.run("go")))
    await asyncio.wait_for(started.wait(), 10)
    agent_b = rt_b.agent_for(rt_b.load_session(agent_a.session.id))
    with pytest.raises(SessionBusy):
        await collect_events(agent_b.run("me too"))
    release.set()
    await asyncio.wait_for(turn, 10)
    assert side_effects == ["A"]  # B ran nothing
    # after A's turn, B's copy is stale (A appended): it is told to resume rather than carry on
    with pytest.raises(SessionConflict):
        await collect_events(agent_b.run("me too"))
    agent_b2 = rt_b.agent_for(rt_b.load_session(agent_a.session.id))
    await collect_events(agent_b2.run("now"))
    assert side_effects == ["A", "B"]


async def collect_events(gen: Any) -> list[Any]:
    return [ev async for ev in gen]


# ----------------------------------------------------------------- hooks: strict answers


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
