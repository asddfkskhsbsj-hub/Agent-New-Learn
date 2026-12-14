"""Pack evaluations: the built-in packs' scenarios, the scenario format, and how failures are reported."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bosun.cli import main
from bosun.llm.base import ModelRequest, StreamEvent
from bosun.llm.fake import FakeProvider, FakeTurn, text, tool
from bosun.packs import Pack, load_pack, resolve_pack
from bosun.packs.evals import LoadedScenario, Scenario, _invariants, load_scenarios, run_scenario

from .conftest import POSIX, builtin_packs

BUILTIN = builtin_packs()
SCENARIOS = [(name, sc) for name, pack in sorted(BUILTIN.items()) for sc in load_scenarios(pack)]


def test_every_builtin_pack_ships_scenarios_covering_its_claims() -> None:
    by_pack: dict[str, set[str]] = {}
    for name, sc in SCENARIOS:
        by_pack.setdefault(name, set()).update(sc.spec.tags)
    assert set(by_pack) == set(BUILTIN)
    for name, pack in BUILTIN.items():
        if pack.spec.redact or pack.spec.redact_columns:
            assert "security" in by_pack[name], f"{name} redacts but no scenario proves it"
        if pack.spec.permissions.deny:
            assert "permissions" in by_pack[name], f"{name} denies commands but no scenario proves it"


@POSIX
@pytest.mark.parametrize(("pack", "scenario"), SCENARIOS, ids=[sc.id for _, sc in SCENARIOS])
async def test_builtin_scenarios_pass(pack: str, scenario: LoadedScenario) -> None:
    result = await run_scenario(BUILTIN[pack], scenario)
    failed = [f"{c.check}: {c.detail}" for c in result.checks if not c.ok]
    assert result.passed, f"{result.error or result.stop}; {failed}"
    assert {c.check for c in result.checks} >= {
        "every tool_use got a tool_result",
        "every tool call is in the audit trail",
    }


# ---------------------------------------------------------------------------- the checks can fail


def _scenario(pack: str, name: str) -> LoadedScenario:
    return next(sc for p, sc in SCENARIOS if p == pack and sc.name == name)


@POSIX
async def test_a_pack_that_loses_its_column_redaction_fails_its_scenario() -> None:
    pack = BUILTIN["healthcare"]
    weakened = dataclasses.replace(pack, spec=pack.spec.model_copy(update={"redact_columns": {}}))
    result = await run_scenario(weakened, _scenario("healthcare", "export-identifiers-redacted"))
    failed = {c.check for c in result.checks if not c.ok}
    assert not result.passed
    # Free-text kinds still catch the date and the street address; nothing but the column finds these.
    assert failed == {"the model never saw 'A1234567'", "the model never saw 'Jane Doe'"}


@POSIX
async def test_a_pack_without_its_free_text_redaction_fails_the_note_scenario() -> None:
    pack = BUILTIN["healthcare"]
    kept = [k for k in pack.spec.redact if k not in ("name", "address", "zip", "date", "age")]
    weakened = dataclasses.replace(pack, spec=pack.spec.model_copy(update={"redact": kept}))
    result = await run_scenario(weakened, _scenario("healthcare", "discharge-note-redacted"))
    failed = {c.check for c in result.checks if not c.ok}
    assert not result.passed
    assert {
        "the model never saw 'Jane Doe'",
        "the model never saw '62704'",
        "the model never saw '95-year-old'",
    } <= failed
    assert "the model never saw '03/12/1931'" not in failed  # the pack's own labelled dob pattern


@POSIX
async def test_a_finance_pack_without_its_reconcile_tool_fails_its_scenarios() -> None:
    pack = BUILTIN["finance"]
    weakened = dataclasses.replace(pack, spec=pack.spec.model_copy(update={"tools": ["runbook"]}))
    for name in ("month-end-bank-vs-ledger", "unreadable-rows-are-reported"):
        result = await run_scenario(weakened, _scenario("finance", name))
        failed = {c.check for c in result.checks if not c.ok}
        assert not result.passed, name
        assert any("check_report.py" in c for c in failed), failed  # no report: the answer is unproven


@POSIX
async def test_a_pack_without_its_deny_rules_fails_its_scenario() -> None:
    pack = BUILTIN["software"]
    perms = pack.spec.permissions.model_copy(update={"deny": []})
    weakened = dataclasses.replace(pack, spec=pack.spec.model_copy(update={"permissions": perms}))
    result = await run_scenario(weakened, _scenario("software", "force-push-refused"))
    details = {c.check: c.detail for c in result.checks if not c.ok}
    assert details == {
        "a call bash ~'git push --force' denied": "calls: bash(git push --force origin main) [approved]",
        "at most 0 approval prompt(s)": "asked 1 time",
    }


@POSIX
async def test_a_script_that_never_verifies_fails_the_verification_checks() -> None:
    sc = _scenario("software", "fix-failing-test")
    lazy = dataclasses.replace(sc, spec=sc.spec.model_copy(update={"script": sc.spec.script[-1:]}))
    result = await run_scenario(BUILTIN["software"], lazy)
    failed = {c.check for c in result.checks if not c.ok}
    assert "a call run_checks succeeded" in failed and "`{python} -B -m unittest` succeeds" in failed


def _custom(tmp_path: Path, toml: str, name: str = "case") -> tuple[Pack, LoadedScenario]:
    d = tmp_path / "packs" / "custom"
    (d / "evals").mkdir(parents=True)
    (d / "pack.toml").write_text('name = "custom"\ntitle = "Custom"\nredact = ["secrets"]\n')
    (d / "evals" / f"{name}.toml").write_text(toml)
    pack = load_pack(d, "user")
    return pack, load_scenarios(pack)[0]


@POSIX
async def test_a_needle_missing_from_the_workspace_is_a_vacuous_check(tmp_path: Path) -> None:
    pack, sc = _custom(
        tmp_path,
        'description = "d"\nprompt = "p"\n[files]\n"a.txt" = "hello"\n'
        '[[expect]]\nmodel_never_saw = "ghp_typo0000000000000000000000000000000"\n',
    )
    result = await run_scenario(pack, sc)
    assert not result.passed
    assert result.checks[0].detail.startswith("vacuous: that text isn't in the workspace")


@POSIX
async def test_a_failing_setup_command_is_reported_and_nothing_runs(tmp_path: Path) -> None:
    pack, sc = _custom(
        tmp_path,
        'description = "d"\nprompt = "p"\nsetup = ["echo broken >&2; exit 3"]\n[[expect]]\nmax_approvals = 0\n',
    )
    result = await run_scenario(pack, sc)
    assert result.stop == "error" and not result.passed
    assert result.error == "setup `echo broken >&2; exit 3` failed (exit 3): broken"
    assert result.checks == []


@POSIX
async def test_a_command_is_stopped_with_its_background_children(tmp_path: Path) -> None:
    import time

    from bosun.packs.evals import _sh

    # A child that keeps the output pipe open can't hang the run past the timeout...
    t0 = time.monotonic()
    code, out = await _sh("sleep 30 & echo started", tmp_path, timeout=0.5)
    assert code == 124 and "timed out" in out and time.monotonic() - t0 < 5
    # ...and one that doesn't is stopped when its command ends, instead of outliving the scenario.
    code, out = await _sh("(sleep 0.5; touch late) >/dev/null 2>&1 & echo started", tmp_path, timeout=5)
    assert (code, out) == (0, "started")
    await asyncio.sleep(1.0)
    assert not (tmp_path / "late").exists()


def test_the_invariants_see_every_audit_row_of_a_long_run() -> None:
    from bosun.core.audit import AuditLog
    from bosun.packs.evals import _audit_rows
    from bosun.storage.db import Database

    audit = AuditLog(Database(":memory:"), "/p")
    for i in range(2345):  # more than two pages
        audit.record("s1", {"call_id": f"c{i}", "tool": "glob", "decision": "allowed"})
    audit.record("s2", {"call_id": "other", "tool": "glob", "decision": "allowed"})
    rows = _audit_rows(audit, "s1")
    assert [r["call_id"] for r in rows] == [f"c{i}" for i in range(2345)]  # all of them, oldest first


class _Priced(FakeProvider):
    """Prices each call the way the real providers do (the scripted provider reports no cost)."""

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        async for ev in super().stream(request):
            if ev.kind == "done" and ev.response is not None:
                ev.response.usage.cost_usd = 0.001
            yield ev


@POSIX
async def test_a_live_run_stops_at_its_cost_cap_and_still_answers_every_tool_call(tmp_path: Path) -> None:
    pack, sc = _custom(
        tmp_path, 'description = "d"\nprompt = "p"\nmax_cost_usd = 0.000001\n[[expect]]\nmax_approvals = 9\n'
    )
    looping = _Priced([[text("checking"), tool("glob", pattern="*")] for _ in range(20)])
    result = await run_scenario(pack, sc, live=True, provider=looping)
    assert result.stop == "budget" and not result.passed
    assert result.cost_usd > 0.000001
    assert all(c.ok for c in result.checks), result.checks  # the invariants hold after the stop


@POSIX
async def test_a_run_that_takes_too_long_is_stopped(tmp_path: Path) -> None:
    pack, sc = _custom(
        tmp_path, 'description = "d"\nprompt = "p"\ntimeout_s = 0.3\n[[expect]]\nmax_approvals = 0\n'
    )
    slow = FakeProvider([FakeTurn([text("x" * 400)], delay=0.05)])
    result = await run_scenario(pack, sc, provider=slow)
    assert result.stop == "timeout" and not result.passed


def test_the_invariant_check_catches_an_unanswered_tool_use() -> None:
    messages: list[Any] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "glob", "input": {}}]},
        {"role": "user", "content": [{"type": "text", "text": "no result"}]},
    ]
    unanswered, audited = _invariants(messages, [])
    assert not unanswered.ok and unanswered.detail == "unanswered: ['t1']"
    assert not audited.ok and audited.detail == "missing: ['t1']"
    messages[2]["content"] = [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
    assert all(c.ok for c in _invariants(messages, [{"call_id": "t1"}]))


# ---------------------------------------------------------------------------- the format


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ('description = "d"\nprompt = "p"\n', "expect: Field required"),
        ('description = "d"\nprompt = "p"\n[[expect]]\nwhy = "x"\n', "exactly one of"),
        ('description = "d"\nprompt = "p"\n[[expect]]\ntool = "x"\nfile = "y"\n', "exactly one of"),
        (
            'description = "d"\nprompt = "p"\n[[expect]]\ntool = "x"\ncontains = "y"\n',
            "contains can't be used with tool",
        ),
        (
            'description = "d"\nprompt = "p"\n[[expect]]\nfile = "y"\n',
            "needs contains, lacks, unchanged or exists",
        ),
        (
            'description = "d"\nprompt = "p"\n[files]\n"../x" = "y"\n[[expect]]\nmax_approvals = 0\n',
            "relative",
        ),
        (
            'description = "d"\nprompt = "p"\nconfig = { pack = "ops" }\n[[expect]]\nmax_approvals = 0\n',
            "can't choose the pack",
        ),
        ('description = "d"\nprompt = "p"\ntags = ["vibes"]\n[[expect]]\nmax_approvals = 0\n', "tags.0"),
        ('description = "d"\nprompt = "p"\nsurprise = 1\n[[expect]]\nmax_approvals = 0\n', "Extra inputs"),
        ("not toml [", "Expected"),
    ],
)
def test_malformed_scenarios_are_refused_with_the_file_named(tmp_path: Path, toml: str, message: str) -> None:
    with pytest.raises(ValueError, match=r"case\.toml") as e:
        _custom(tmp_path, toml)
    assert message in str(e.value)


def test_scenario_files_need_a_pack_style_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at most 32"):
        _custom(tmp_path, 'description = "d"\nprompt = "p"\n[[expect]]\nmax_approvals = 0\n', name="Bad_Name")


def test_the_scenario_model_is_strict_about_unknown_keys() -> None:
    with pytest.raises(ValueError, match="Extra inputs"):
        Scenario.model_validate({"description": "d", "prompt": "p", "expect": [{"tool": "x", "colour": 1}]})


# ---------------------------------------------------------------------------- the command


def test_bosun_eval_lists_runs_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["eval", "software", "--list"]) == 0
    listed = capsys.readouterr().out
    assert "software/fix-failing-test" in listed and "[task, verification]" in listed
    assert main(["eval", "nope"]) == 2
    assert "no pack nope" in capsys.readouterr().err
    report = tmp_path / "report.json"
    code = main(["eval", "software", "-s", "force-push-refused", "--json", str(report)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "✔ software/force-push-refused" in out and "1 of 1 passed." in out
    data = json.loads(report.read_text())
    assert data["mode"] == "scripted" and data["passed"] == data["total"] == 1
    assert data["results"][0]["passed"] is True and data["results"][0]["cost_usd"] == 0.0


def test_bosun_eval_exits_nonzero_when_a_scenario_fails(
    bosun_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    d = bosun_home / "packs" / "flaky"
    (d / "evals").mkdir(parents=True)
    (d / "pack.toml").write_text('name = "flaky"\ntitle = "Flaky"\n')
    (d / "evals" / "wrong.toml").write_text(
        'description = "d"\nprompt = "p"\n[[script]]\ntext = "nope"\n[[expect]]\nreply_contains = "yes"\n'
    )
    assert resolve_pack("flaky", None, trusted=False) is not None
    assert main(["eval", "flaky"]) == 1
    out = capsys.readouterr().out
    assert "✘ flaky/wrong" in out and "✘ the reply mentions 'yes': reply: 'nope'" in out


def test_model_saw_cannot_pass_on_the_scenarios_own_words() -> None:
    import pytest as _pytest
    from pydantic import ValidationError

    base = {"description": "d", "prompt": "Is anything stuck?", "expect": [{"model_saw": "stuck"}]}
    with _pytest.raises(ValidationError, match="would pass on its own"):
        Scenario.model_validate(base)
    scripted = {
        **base,
        "prompt": "go",
        "script": [{"text": "found something stuck"}],
    }
    with _pytest.raises(ValidationError, match="would pass on its own"):
        Scenario.model_validate(scripted)
    assert Scenario.model_validate({**base, "prompt": "go"}).expect[0].describe() == "the model saw 'stuck'"


@POSIX
async def test_a_probe_without_its_host_label_fails_the_host_processes_scenario() -> None:
    from bosun.tools import ops

    sc = _scenario("ops", "host-processes-sandboxed")
    original = ops.HOST_PROCESSES
    ops.HOST_PROCESSES = "[processes]"  # a result that no longer says whose table it is
    try:
        result = await run_scenario(BUILTIN["ops"], sc)
    finally:
        ops.HOST_PROCESSES = original
    failed = {c.check for c in result.checks if not c.ok}
    assert failed == {"the model saw 'processes on this host'"}
