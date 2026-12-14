"""bosun web's views and settings: projects, packs, files, changes, usage, memory, sub-agents, audit."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from bosun import projects
from bosun.config import persist_allow_rule
from bosun.core.session import SessionNotFound
from bosun.llm.base import TokenUsage
from bosun.llm.fake import FakeProvider, text, tool
from bosun.runtime import Runtime
from bosun.web import panels
from bosun.web.controller import WebController
from bosun.web.workbench import Workbench

from .conftest import (
    collect,
)
from .test_web import Client, until


@pytest.fixture
async def bench(project: Path) -> Any:
    made: list[Runtime] = []

    async def factory(path: Path, pack: str | None = None) -> Runtime:
        rt = await Runtime.create(
            cwd=path,
            overrides={"pack": pack} if pack else None,
            provider=FakeProvider([]),
            persist=True,
            start_mcp=False,
        )
        made.append(rt)
        return rt

    first = await factory(project)
    b = Workbench(WebController(first), factory)
    b.made = made  # type: ignore[attr-defined]  # (tests count the runtimes it built)
    yield b
    await b.aclose()
    for rt in made:
        rt.db.close()


# ---------------------------------------------------------------------------- files


async def test_library_lists_one_folder_and_flags_ignored_and_secret_entries(
    bench: Any, project: Path
) -> None:
    (project / ".gitignore").write_text("build/\n*.log\n")
    (project / "src").mkdir()
    (project / "src" / "app.py").write_text("print(1)\n")
    (project / "build").mkdir()
    (project / "debug.log").write_text("x")
    (project / ".env").write_text("A=1")
    lib = panels.library(bench.active, "")
    by = {e["name"]: e for e in lib["entries"]}
    assert lib["parent"] is None and [e["dir"] for e in lib["entries"][:2]] == [True, True]  # folders first
    assert by["build"]["ignored"] and by["debug.log"]["ignored"] and not by["src"]["ignored"]
    assert by[".env"]["secret"] and ".git" not in by
    sub = panels.library(bench.active, "src")
    assert sub["parent"] == "" and sub["entries"][0]["path"] == "src/app.py"
    for bad in ("..", "../..", "/etc", "src/../.."):
        with pytest.raises(ValueError):
            panels.library(bench.active, bad)


async def test_file_reads_refuse_secrets_binaries_and_paths_outside(
    bench: Any, project: Path, tmp_path: Path
) -> None:
    (project / "notes.md").write_bytes(b"hello\n")  # exact bytes on every platform
    (project / ".env").write_text("TOKEN=abc\n")
    (project / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    (project / "big.txt").write_text("x" * (panels.MAX_FILE + 10))
    assert panels.read_file(bench.active, "notes.md")["text"] == "hello\n"
    assert panels.read_file(bench.active, ".env")["text"] is None
    assert panels.read_file(bench.active, "blob.bin")["reason"] == "Binary file."
    big = panels.read_file(bench.active, "big.txt")
    assert big["truncated"] and len(big["text"]) <= panels.MAX_FILE
    outside = tmp_path / "outside.txt"
    outside.write_text("no")
    if os.name != "nt":
        (project / "link.txt").symlink_to(outside)
        with pytest.raises(ValueError):
            panels.read_file(bench.active, "link.txt")  # a link leading out is still outside
    with pytest.raises(ValueError):
        panels.read_file(bench.active, "../outside.txt")
    with pytest.raises(ValueError):
        panels.read_file(bench.active, "src")  # not a file


# ---------------------------------------------------------------------------- settings


async def test_settings_show_masked_keys_rules_packs_and_save_instructions(
    bench: Any, project: Path, bosun_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-1234567890abcdef")
    s = panels.settings(bench.active)
    openai = next(k for k in s["models"]["keys"] if k["provider"] == "openai")
    assert openai["value"] and "1234567890abcdef" not in openai["value"]
    assert {p["name"] for p in s["packs"]["available"]} >= {"ops", "finance", "healthcare"}
    assert s["instructions"]["personal"] == ""
    assert panels.save_instructions("Answer in French.")["saved"]
    assert (bosun_home / "AGENTS.md").read_text() == "Answer in French.\n"
    assert "Answer in French." in bench.active.rt.system_prompt("claude-opus-5-5")[1]["text"]  # new chats
    assert not panels.save_instructions("   ")["saved"] and not (bosun_home / "AGENTS.md").exists()
    with pytest.raises(ValueError):
        panels.save_instructions("x" * (panels.MAX_INSTRUCTIONS + 1))


async def test_only_granted_rules_can_be_revoked(bench: Any, project: Path) -> None:
    persist_allow_rule(project, "bash(npm test:*)")
    rt = bench.active.rt
    rt.permissions.grant("bash(npm test:*)")
    rules = panels.settings(bench.active)["permissions"]["allow"]
    assert {"rule": "bash(npm test:*)", "granted": True} in rules
    panels.revoke(bench.active, "bash(npm test:*)")
    assert "bash(npm test:*)" not in rt.permissions.rules_summary()["allow"]
    with pytest.raises(ValueError):
        panels.revoke(bench.active, "bash(npm test:*)")  # gone now


async def test_usage_sums_this_projects_chats_with_their_sub_agents(bench: Any) -> None:
    rt = bench.active.rt
    chat = rt.store.create(str(rt.root), "m")
    rt.store.append(chat, {"role": "user", "content": "q"})
    child = rt.store.create(str(rt.root), "m", parent_id=chat.id)
    elsewhere = rt.store.create("/other/project", "m")
    for sid, cost in ((chat.id, 0.25), (child.id, 0.05), (elsewhere.id, 9.0)):
        rt.store.log_usage(
            sid,
            model="m",
            purpose="main",
            usage=TokenUsage(100, 10, cost_usd=cost),
            stop_reason="end_turn",
            request_id=None,
            latency_s=1,
        )
    u = panels.usage(bench.active, 7)
    assert round(u["total"]["cost"], 2) == 0.30 and u["total"]["calls"] == 2
    assert u["by_chat"][0]["chat"] == chat.id and round(u["by_chat"][0]["cost"], 2) == 0.30
    assert len(u["by_day"]) == 1 and u["by_model"][0]["model"] == "m"


async def test_memory_list_add_delete(bench: Any) -> None:
    ctl = bench.active
    added = await panels.memory_add(ctl, "Deploys happen on Tuesdays", "project")
    items = (await panels.memories(ctl))["items"]
    assert any(m["id"] == added["id"] and m["content"] == "Deploys happen on Tuesdays" for m in items)
    assert (await panels.memories(ctl, "Tuesdays"))["items"][0]["id"] == added["id"]
    panels.memory_delete(ctl, added["id"])
    with pytest.raises(ValueError):
        panels.memory_delete(ctl, added["id"])
    with pytest.raises(ValueError):
        await panels.memory_add(ctl, "x", "global")


# ---------------------------------------------------------------------------- chat-derived views


async def test_changes_and_artifacts_come_from_what_the_agent_did(project: Path) -> None:
    (project / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    script = [
        [tool("read_file", path="calc.py")],
        [tool("edit_file", path="calc.py", old_string="return a - b", new_string="return a + b")],
        [tool("write_file", path="NOTES.md", content="# Notes\nfixed add\n")],
        [tool("incident", action="open", title="Bad math", severity="sev3")],
        [tool("incident", action="hypothesis", text="the operator is wrong")],
        [tool("incident", action="evidence", text="add(2, 2) == 0", hypothesis_id=1, verdict="supports")],
        [tool("incident", action="hypothesis", hypothesis_id=1, status="confirmed")],
        [
            tool(
                "incident",
                action="resolve",
                root_cause="typo",
                resolution="fixed operator",
                hypothesis_id=1,
                verification="add(2, 2) == 4",
            )
        ],
        [tool("incident", action="export")],
        [text("done")],
    ]
    rt = await Runtime.create(
        cwd=project, provider=FakeProvider(script), overrides={"pack": "ops"}, start_mcp=False
    )
    try:
        ctl = WebController(rt)
        ctl.agent.permissions.mode = "accept-edits"
        await collect(ctl.agent.run("fix it"))
        ch = {f["path"]: f for f in panels.changes(ctl)["files"]}
        assert (
            "\n-return a - b\n+return a + b" in ch["calc.py"]["edits"][0]["diff"] and ch["calc.py"]["exists"]
        )
        assert ch["NOTES.md"]["edits"][0] == {"kind": "write", "lines": 2, "preview": "# Notes\nfixed add\n"}
        items = {a["path"]: a for a in panels.artifacts(ctl)["items"]}
        assert items["calc.py"]["origin"] == "agent" and items["NOTES.md"]["kind"] == "file"
        assert any(
            a["kind"] == "report" and a["path"].startswith(".bosun/incidents/INC-") for a in items.values()
        )
        assert panels.incident(ctl)["incident"]["status"] == "resolved"
        audit = panels.audit(ctl)["items"]
        assert [a["tool"] for a in reversed(audit)][:2] == ["read_file", "edit_file"]
    finally:
        await rt.aclose()


async def test_sub_agents_are_listed_and_open_read_only(project: Path) -> None:
    script = [
        [tool("task", description="map the retry policy", prompt="find retry config")],
        [tool("grep", pattern="retry")],  # the sub-agent's turn
        [text("Retries are configured in config.py:3")],  # its report
        [text("All done")],
    ]
    rt = await Runtime.create(cwd=project, provider=FakeProvider(script), start_mcp=False)
    try:
        ctl = WebController(rt)
        evs = await collect(ctl.agent.run("investigate"))
        started = [
            e
            for e in evs
            if type(e).__name__ == "SubagentEvent" and type(e.event).__name__ == "ToolCallReady"
        ]
        assert started
        subs = panels.subagents(ctl)["items"]
        assert len(subs) == 1 and subs[0]["description"] == "map the retry policy"
        opened = panels.subagent(ctl, subs[0]["id"])
        assert any(e["type"] == "ToolCallReady" and e["name"] == "grep" for e in opened["events"])
        other = rt.store.create(str(rt.root), "m")
        with pytest.raises(SessionNotFound):
            panels.subagent(ctl, other.id)  # not one of this chat's sub-agents
    finally:
        await rt.aclose()


async def test_context_and_environment_describe_what_the_model_sees(bench: Any) -> None:
    await bench.set_pack("ops")
    ctl = bench.active
    ctx = panels.context(ctl)
    groups = {t["name"]: t["group"] for t in ctx["tools"]}
    assert groups["probe"] == "pack" and groups["read_file"] == "system"
    assert ctx["budget"] > 0 and set(ctx["breakdown"]) >= {
        "system+tools",
        "user",
        "assistant",
        "tool results",
    }
    assert any(t["name"] == "triage" and t["origin"] == "pack" for t in ctx["templates"])
    env = panels.environment(ctl)
    assert env["pack"]["name"] == "ops" and env["redaction"] == ["secrets", "assignments"]


# ---------------------------------------------------------------------------- projects


async def test_projects_switch_rebuild_on_pack_change_and_need_confirmation_to_trust(
    bench: Any, project: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    tab = bench.connect()
    first = bench.active
    assert [p["active"] for p in bench.projects_state()] == [True]
    await bench.open(str(other))
    assert bench.active is not first and bench.active.rt.root == other.resolve()
    assert tab in bench.active.tabs and tab not in first.tabs
    assert {p["path"] for p in bench.projects_state()} == {str(project.resolve()), str(other.resolve())}
    with pytest.raises(ValueError):
        await bench.remove(str(other))  # the active one
    await bench.open(str(project))
    assert bench.active is first  # reused, not rebuilt
    await bench.set_pack("finance")
    assert bench.active is not first and bench.active.rt.pack.name == "finance"
    shown = {p["path"]: p for p in bench.projects_state()}[str(project.resolve())]
    assert shown["pack"] == "finance" and shown["running_pack"] == "finance"  # what the cards show
    assert projects.get(project).pack == "finance"
    with pytest.raises(ValueError):
        await bench.set_pack("nope")
    await bench.remove(str(other))
    assert {p["path"] for p in bench.projects_state()} == {str(project.resolve())}
    with pytest.raises(ValueError):
        await bench.open(str(tmp_path / "missing"))


async def test_project_routes_over_http(project: Path, tmp_path: Path) -> None:
    from bosun.web.server import WebServer

    async def factory(path: Path, pack: str | None = None) -> Runtime:
        over = {"pack": pack} if pack else None
        return await Runtime.create(cwd=path, overrides=over, provider=FakeProvider([]), start_mcp=False)

    rt = await factory(project)
    b = Workbench(WebController(rt), factory)
    server = WebServer(b)
    await server.start()
    c = Client(server)
    try:
        assert (await c.post("project/trust", {"trusted": True}))[0] == 400  # needs the confirmation
        assert (await c.post("project/trust", {"trusted": "yes", "confirm": "trust"}))[0] == 400
        status, body = await c.post("projects")
        assert status == 200 and body["items"][0]["active"]
        assert (await c.post("project/pack", {"pack": "ops"}))[0] == 200
        assert b.active.rt.pack.name == "ops"
        assert (await c.post("project/pack", {"pack": 3}))[0] == 400
        assert (await c.post("library", {"path": "../"}))[0] == 400
        assert (await c.post("file", {"path": "nope.txt"}))[0] == 400
        status, ctx = await c.post("context")
        assert status == 200 and any(t["name"] == "probe" for t in ctx["tools"])
        assert (await c.post("usage", {"days": "7"}))[0] == 400
        (tmp_path / "p2").mkdir()
        assert (await c.post("project/open", {"path": str(tmp_path / "p2")}))[0] == 200
        await until(lambda: b.active.rt.root == (tmp_path / "p2").resolve())
    finally:
        await server.aclose()
        await b.aclose()
        await rt.aclose()


async def test_a_pack_template_runs_from_the_web_box(project: Path) -> None:
    script = [[text("Opening the incident.")]]
    rt = await Runtime.create(
        cwd=project, provider=FakeProvider(script), overrides={"pack": "ops"}, start_mcp=False
    )
    try:
        ctl = WebController(rt)
        assert any(t["name"] == "triage" for t in ctl.hello()["templates"])
        tab = ctl.connect()
        await ctl.prompt("/triage checkout 502s since 14:00")
        await until(lambda: not ctl.busy)
        sent = ctl.session.messages[0]["content"][-1]["text"]
        assert "checkout 502s since 14:00" in sent and "Open the incident" in sent
        seen = [tab.queue.get_nowait() for _ in range(tab.queue.qsize())]
        assert any(e and e.get("type") == "User" and e["text"].startswith("/triage") for e in seen)
    finally:
        await rt.aclose()


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:  # Windows without the symlink privilege
        pytest.skip("symlinks are not available here")


async def test_artifacts_ignore_links_out_of_the_project(
    make_runtime: Any, project: Path, tmp_path: Path
) -> None:
    from bosun.web import panels
    from bosun.web.controller import WebController

    (project / ".bosun" / "outputs").mkdir(parents=True)
    (project / ".bosun" / "outputs" / "ok.md").write_text("fine\n")
    (tmp_path / "elsewhere.md").write_text("x\n")
    _link(project / ".bosun" / "outputs" / "away.md", tmp_path / "elsewhere.md")
    rt = await make_runtime()
    ctl = WebController(rt, None)
    try:
        paths = [a["path"] for a in panels.artifacts(ctl)["items"]]
    finally:
        await ctl.aclose()
    assert paths == [".bosun/outputs/ok.md"]


async def test_revoking_trust_fails_closed(
    bench: Any, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bosun import trust
    from bosun.config import ConfigError

    monkeypatch.setattr(trust, "is_trusted", trust.real_is_trusted)
    d = project / ".bosun" / "packs" / "team"
    d.mkdir(parents=True)
    (d / "pack.toml").write_text('name = "team"\ntitle = "Team"\n')
    await bench.set_trust(True)
    await bench.set_pack("team")
    trusted_rt = bench.active.rt
    assert trusted_rt.pack.name == "team"
    with pytest.raises(ConfigError, match="Trust revoked"):
        await bench.set_trust(False)  # the project pack can't load untrusted: rebuilt with no pack
    assert not trust.real_is_trusted(project)
    assert bench.active.rt is not trusted_rt and bench.active.rt.pack is None
    assert trusted_rt not in bench.owned  # the trusted runtime was shut down


async def test_a_failed_pack_change_changes_nothing(bench: Any, project: Path) -> None:
    from bosun import projects

    async def broken(path: Path, pack: str | None = None) -> Any:
        raise RuntimeError("cannot build")

    before = bench.active
    bench.factory = broken
    with pytest.raises(RuntimeError):
        await bench.set_pack("finance")
    assert bench.active is before and projects.get(project).pack is None


async def test_opening_one_folder_twice_at_once_builds_one_runtime(bench: Any, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    n = len(bench.made)
    await asyncio.gather(bench.open(str(other)), bench.open(str(other)))
    assert len(bench.made) == n + 1


async def test_a_subfolder_opens_its_repository(bench: Any, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "api").mkdir()
    await bench.open(str(repo / "api"))
    keys = [p["path"] for p in bench.projects_state()]
    assert str(repo.resolve()) in keys and str((repo / "api").resolve()) not in keys
    await bench.open(str(repo))
    assert bench.active.rt.root == repo.resolve()


async def test_removing_a_project_closes_its_runtime(bench: Any, project: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    await bench.open(str(other))
    opened = bench.active.rt
    await bench.open(str(project))
    await bench.remove(str(other))
    assert opened not in bench.owned and str(other.resolve()) not in bench.controllers


def test_a_malformed_registry_is_kept_and_bad_fields_tolerated(bosun_home: Path, tmp_path: Path) -> None:
    from bosun import projects

    folder = tmp_path / "f"
    folder.mkdir()
    f = projects.registry_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('{"projects": [{"path": "/x", "added": "yesterday", "opened": null}]}')
    assert projects.load()[0].added == 0.0  # a bad number doesn't stop bosun from starting
    f.write_text('{"projects": [{"path": "/kept"')  # truncated
    projects.register(folder)
    backups = list(f.parent.glob("projects.json.bad-*"))
    assert len(backups) == 1 and "/kept" in backups[0].read_text()
    assert [p.path for p in projects.load()] == [str(folder.resolve())]


async def test_revoking_a_grant_keeps_the_same_rule_from_config(
    make_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bosun.core.permissions import Rule
    from bosun.web import panels
    from bosun.web.controller import WebController

    rt = await make_runtime(overrides={"permissions": {"allow": ["bash(make:*)"]}})
    rt.permissions.allow.append(Rule.parse("bash(make:*)"))  # the same rule, granted with Always allow
    monkeypatch.setattr(panels, "revoke_allow_rule", lambda root, rule: True)  # (the grant file: elsewhere)
    ctl = WebController(rt, None)
    try:
        panels.revoke(ctl, "bash(make:*)")
    finally:
        await ctl.aclose()
    assert [r.raw for r in rt.permissions.allow].count("bash(make:*)") == 1  # the config's copy stays


# ---------------------------------------------------------------------------- domain results


async def test_a_reconciliation_is_an_artifact_and_survives_a_reload(project: Path) -> None:
    (project / "bank.csv").write_text("date,reference,amount\n2026-11-02,A,5.00\n2026-11-03,B,7.00\n")
    (project / "ledger.csv").write_text("date,reference,amount\n2026-11-02,A,5.00\n")
    script = [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("B is missing.")]]
    rt = await Runtime.create(
        cwd=project, provider=FakeProvider(script), overrides={"pack": "finance"}, start_mcp=False
    )
    try:
        ctl = WebController(rt)
        events = await collect(ctl.agent.run("reconcile"))
        live = next(e for e in events if type(e).__name__ == "ToolCallFinished")
        assert live.display is not None and live.display["kind"] == "reconciliation"
        (item,) = [a for a in panels.artifacts(ctl)["items"] if a["kind"] == "reconciliation"]
        opened = panels.read_file(ctl, item["path"])
        assert opened["text"] is None and opened["display"]["status"] == "differences"
        assert opened["display"]["unmatched"][0]["reference"] == "B"
        # A reloaded chat rebuilds the view from the saved report, not from the digest the model read.
        (finished,) = [e for e in ctl.hello()["events"] if e["type"] == "ToolCallFinished"]
        assert finished["display"]["report_path"] == item["path"] and finished["preview"] == ""
        assert finished["replay"] is True
    finally:
        await rt.aclose()
        rt.db.close()


def test_only_a_report_in_its_folder_is_shown_as_a_reconciliation(project: Path) -> None:
    from bosun.tools.reconcile import saved_display

    reports = project / ".bosun" / "reconciliations"
    reports.mkdir(parents=True)
    (reports / "other.json").write_text('{"schema": "something/1"}')
    (reports / "broken.json").write_text("{")
    (project / "outside.json").write_text('{"schema": "bosun.reconciliation/1"}')
    assert saved_display(project, ".bosun/reconciliations/other.json") is None
    assert saved_display(project, ".bosun/reconciliations/broken.json") is None
    assert saved_display(project, ".bosun/reconciliations/../../outside.json") is None
    assert saved_display(project, "outside.json") is None
    big = reports / "big.json"
    big.write_text('{"schema": "bosun.reconciliation/1", "pad": "' + "x" * (8 << 20) + '"}')
    assert saved_display(project, ".bosun/reconciliations/big.json") is None  # not parsed on the event loop


async def test_redaction_counts_and_where_the_model_runs(project: Path) -> None:
    (project / "note.txt").write_text("Patient: Jane Doe\nAdmitted 2026-11-02, discharged 2026-11-05.\n")
    script = [[tool("read_file", path="note.txt")], [text("ok")]]
    rt = await Runtime.create(
        cwd=project,
        provider=FakeProvider(script),
        overrides={"pack": "healthcare", "model": {"name": "ollama/llama3"}},
        start_mcp=False,
    )
    try:
        ctl = WebController(rt)
        assert ctl.state()["destination"] == {
            "host": "localhost",
            "where": "machine",
            "local": True,
            "local_only": True,
            "pack_local": True,  # (the pack asks for a local model: the header says where it runs)
        }
        await collect(ctl.agent.run("summarise"))
        (finished,) = [e for e in ctl.hello()["events"] if e["type"] == "ToolCallFinished"]
        assert finished["redacted"] == {"date": 2, "name": 1}  # counted from the markers the model got
    finally:
        await rt.aclose()
        rt.db.close()


async def test_a_checks_result_shows_the_same_live_and_after_a_reload(project: Path) -> None:
    import sys

    from .conftest import write_config

    (project / "check.py").write_text(
        "import sys\nprint('FAILED t.py::a - boom')\nprint('1 failed, 2 passed in 0.1s')\nsys.exit(1)\n"
    )
    command = f"{Path(sys.executable).as_posix()} check.py"
    write_config(project, f"[checks]\ntest = '{command}'\n[permissions]\nallow = ['bash({command})']\n")
    rt = await Runtime.create(
        cwd=project,
        provider=FakeProvider([[tool("run_checks", check="test")], [text("One failure.")]]),
        overrides={"pack": "software"},
        start_mcp=False,
    )
    try:
        ctl = WebController(rt)
        events = await collect(ctl.agent.run("run the tests"))
        live = next(e for e in events if type(e).__name__ == "ToolCallFinished").display
        assert (
            live is not None and live["status"] == "failed" and live["failures"] == ["FAILED t.py::a - boom"]
        )
        (replayed,) = [e for e in ctl.hello()["events"] if e["type"] == "ToolCallFinished"]
        assert replayed["display"] == live and replayed["preview"] == ""
    finally:
        await rt.aclose()
        rt.db.close()


async def test_a_match_by_hand_is_audited_as_yours_and_its_reason_redacted(project: Path) -> None:
    (project / "bank.csv").write_text(
        "date,reference,amount\n2026-11-20,CHQ 1,40.00\n2026-11-21,CHQ 2,40.00\n"
    )
    (project / "ledger.csv").write_text("date,reference,amount\n2026-11-20,INV-6001,40.00\n")
    script = [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("Two cheques, one line.")]]
    rt = await Runtime.create(
        cwd=project, provider=FakeProvider(script), overrides={"pack": "finance"}, start_mcp=False
    )
    try:
        ctl = WebController(rt)
        await collect(ctl.agent.run("reconcile"))
        (item,) = [a for a in panels.artifacts(ctl)["items"] if a["kind"] == "reconciliation"]
        report = panels.read_file(ctl, item["path"])["display"]
        chq1 = next(e for e in report["unmatched"] if e["reference"] == "CHQ 1")
        inv = next(e for e in report["unmatched"] if e["reference"] == "INV-6001")
        with pytest.raises(ValueError, match="chosen twice"):
            panels.resolve_reconciliation(ctl, item["path"], [chq1["key"]], [inv["key"], inv["key"]], "x")
        out = panels.resolve_reconciliation(
            ctl, item["path"], [chq1["key"]], [inv["key"]], "paid by card 4111 1111 1111 1111"
        )
        assert out["display"]["status"] == "differences" and out["display"]["counts"]["by_rule"] == {
            "manual": 1
        }
        assert "4111" not in json.dumps(out["decision"])  # the reason is redacted like anything bosun saves
        audit = panels.audit(ctl)["items"][0]
        assert audit["tool"] == "reconcile" and audit["decision"] == "by_user"
        assert audit["label"] == "manual match [2] = [2]"
        undone = panels.revoke_reconciliation(ctl, item["path"], out["decision"]["id"])
        assert undone["display"]["counts"]["by_rule"] == {}
        last = panels.audit(ctl)["items"][0]
        assert last["decision"] == "by_user" and last["label"] == f"undo manual match {out['decision']['id']}"
    finally:
        await rt.aclose()
        rt.db.close()
