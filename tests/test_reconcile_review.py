"""A reconciliation's review: dispositions, sign-off (and the lock it puts on the report), the agent's view of
a selection, the workpaper, and the reconciliation workspace's web API (rein.reconcile_review,
rein.web.reconciliation)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from rein import reconcile as engine
from rein import reconcile_review as review
from rein.llm.fake import FakeProvider, text, tool
from rein.runtime import Runtime
from rein.web import panels
from rein.web import reconciliation as recon
from rein.web.controller import WebController, transcript_events
from rein.web.server import WebServer

from .conftest import collect
from .test_web import Client, until

BANK = (
    "date,reference,description,amount\n"
    "2026-11-02,INV-1001,ACME SUPPLY,-1250.00\n"
    "2026-11-05,CHQ 1043,CHEQUE 1043,-250.00\n"
    "2026-11-12,,MONTHLY ACCOUNT FEE,-15.00\n"
    "2026-11-28,,INTEREST,3.12\n"
)
LEDGER = (
    "date,reference,description,amount\n"
    "2026-11-01,INV-1001,Acme Supply,-1250.00\n"
    "2026-11-20,INV-6001,Office chairs,-250.00\n"
    "2026-11-30,INV-1012,Payroll accrual,-7951.50\n"
)


async def finance(project: Path, runs: int = 1) -> tuple[Runtime, WebController]:
    """A finance runtime whose agent reconciled bank.csv against ledger.csv ``runs`` times."""
    (project / "bank.csv").write_text(BANK)
    (project / "ledger.csv").write_text(LEDGER)
    return await finance_files(project, runs)


async def finance_files(project: Path, runs: int = 1) -> tuple[Runtime, WebController]:
    """``finance`` with whatever bank.csv and ledger.csv the project already has."""
    script = [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("Done.")]] * runs
    rt = await Runtime.create(
        cwd=project,
        provider=FakeProvider(script),
        overrides={"pack": "finance"},
        persist=True,
        start_mcp=False,
    )
    ctl = WebController(rt)
    for _ in range(runs):
        await collect(ctl.agent.run("reconcile"))
    return rt, ctl


def newest(project: Path) -> str:
    return review.runs(project)[0]["report"]


def rows(view: dict[str, Any], **match: Any) -> list[tuple[str, str]]:
    return [
        (r["side"], r["key"]) for r in view["items"]["rows"] if all(r.get(k) == v for k, v in match.items())
    ]


@pytest.fixture
async def fin(project: Path) -> Any:
    rt, ctl = await finance(project)
    yield rt, ctl
    await ctl.aclose()
    await rt.aclose()
    rt.db.close()


# ---------------------------------------------------------------------------- the rules (pure)


def test_close_summary_says_what_stands_in_the_way_and_sums_exactly() -> None:
    head = {"status": "differences", "counts": {"rejected": 0}, "totals": [
        {"currency": "USD", "decimals": 2, "balanced": True},
        {"currency": "KWD", "decimals": 3, "balanced": True},
    ]}  # fmt: skip
    open_rows = [
        {"side": "left", "key": "a", "amount": "0.10", "currency": "USD"},
        {"side": "left", "key": "b", "amount": "0.20", "currency": "USD"},
        {"side": "right", "key": "c", "amount": "-1.005", "currency": "KWD"},
        {"side": "right", "key": "d", "amount": "5.00", "currency": "USD"},
    ]
    none = engine.close_summary(head, open_rows, {})
    assert not none["ready"] and none["blockers"] == ["4 open items without a disposition"]
    some = engine.close_summary(head, open_rows, {("left", "a"): "timing", ("right", "d"): "investigate"})
    assert some["counts"] == {"open": 2, "investigating": 1, "explained": 1, "unkeyed": 0}
    assert some["blockers"] == ["2 open items without a disposition", "1 item still being investigated"]
    explained = {
        ("left", "a"): "timing",
        ("left", "b"): "timing",
        ("right", "c"): "bank_error",
        ("right", "d"): "adjustment",
    }
    done = engine.close_summary(head, open_rows, explained)
    assert done["ready"] and done["blockers"] == []
    # 0.1 + 0.2 is 0.30 here, never 0.30000000000000004; each currency in its own minor units
    assert done["by_disposition"]["timing"]["USD"] == {"left": "0.30", "right": "0.00", "count": 2}
    assert done["by_disposition"]["bank_error"]["KWD"] == {"left": "0.000", "right": "-1.005", "count": 1}


def test_unread_rows_and_rows_without_a_key_block_sign_off() -> None:
    head = {"status": "incomplete", "counts": {"rejected": 2}, "totals": [{"currency": "", "balanced": True}]}
    out = engine.close_summary(head, [{"side": "left", "amount": "1.00"}], {})
    assert out["blockers"] == [
        "2 rows could not be read: fix the file and reconcile again",
        "1 open rows have no key: reconcile the files again",
    ]
    assert not engine.close_summary({"status": "reconciled", "totals": [{"balanced": False}]}, [], {})[
        "ready"
    ]


# ---------------------------------------------------------------------------- dispositions and sign-off


async def test_dispositions_filter_the_queue_and_carry_over_to_a_later_run(fin: Any, project: Path) -> None:
    rel = newest(project)
    view = review.view(project, rel)
    assert view["items"]["total"] == 5 and view["summary"]["counts"]["open"] == 5
    fee = rows(view, description="MONTHLY ACCOUNT FEE")
    out = review.dispose(project, rel, fee, "adjustment", "  book the   fee  ")
    assert out["note"] == "book the fee" and out["count"] == 1  # (spaces collapsed)
    assert review.view(project, rel, "open")["items"]["total"] == 4
    explained = review.view(project, rel, "explained")["items"]
    assert explained["total"] == 1 and explained["rows"][0]["disposition"] == "adjustment"
    assert review.view(project, rel, "all")["items"]["total"] == 5
    # Clearing needs no reason; a disposition does.
    with pytest.raises(review.ReviewError, match="give a reason"):
        review.dispose(project, rel, fee, "timing", "  ")
    review.dispose(project, rel, fee, None, "")
    assert review.view(project, rel, "explained")["items"]["total"] == 0
    review.dispose(project, rel, fee, "adjustment", "book the fee")
    # The same files reconciled again: the conclusion still applies to the row (keyed, not by line number).
    _rt, ctl = fin
    ctl.agent.provider = FakeProvider(
        [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("Again.")]]
    )
    await collect(ctl.agent.run("again"))
    later = newest(project)
    assert later != rel
    assert (
        review.view(project, later, "explained")["items"]["rows"][0]["description"] == "MONTHLY ACCOUNT FEE"
    )


async def test_a_disposition_needs_open_rows_of_this_report(fin: Any, project: Path) -> None:
    rel = newest(project)
    (side, key), *_ = rows(review.view(project, rel))
    with pytest.raises(review.ReviewError, match="not an unmatched row"):
        review.dispose(project, rel, [("left" if side == "right" else "right", key)], "timing", "x")
    with pytest.raises(review.ReviewError, match="at most"):
        review.dispose(project, rel, [(side, key), (side, key)], "timing", "x")
    with pytest.raises(review.ReviewError, match="disposition is one of"):
        review.dispose(project, rel, [(side, key)], "write_off", "x")
    with pytest.raises(review.ReviewError, match="not a reconciliation report"):
        review.dispose(project, "../bank.csv", [(side, key)], "timing", "x")
    with pytest.raises(review.ReviewError, match="under 500"):
        review.dispose(project, rel, [(side, key)], "timing", "x" * 501)


async def test_sign_off_waits_for_every_item_then_closes_the_report_until_reopened(
    fin: Any, project: Path
) -> None:
    rel = newest(project)
    view = review.view(project, rel)
    with pytest.raises(review.ReviewError, match="not ready to sign off: 5 open items"):
        review.sign_off(project, rel, "")
    review.dispose(project, rel, rows(view), "investigate", "asking the bank")
    with pytest.raises(review.ReviewError, match="5 items still being investigated"):
        review.sign_off(project, rel, "")
    review.dispose(project, rel, rows(view), "timing", "clears in December")
    record = review.sign_off(project, rel, "checked against the statement")
    assert record["digest"] == review.digest(project / rel) and record["by"]
    state = review.view(project, rel)["signoff"]
    assert state["state"] == "signed_off" and state["note"] == "checked against the statement"
    with pytest.raises(review.ReviewError, match="already signed off"):
        review.sign_off(project, rel, "")
    # Closed: nothing changes the report or its review until it is reopened.
    with pytest.raises(review.ReviewError, match="reopen it"):
        review.dispose(project, rel, rows(view)[:1], "adjustment", "x")
    with pytest.raises(review.ReviewError, match="reopen it"):
        review.ensure_open(project, rel)
    with pytest.raises(review.ReviewError, match="give a reason"):
        review.reopen(project, rel, "")
    review.reopen(project, rel, "the bank sent a corrected statement")
    assert review.view(project, rel)["signoff"]["state"] == "open"
    review.dispose(project, rel, rows(view)[:1], "adjustment", "a fee after all")
    with pytest.raises(review.ReviewError, match="not signed off"):
        review.reopen(project, rel, "again")


async def test_a_report_changed_after_sign_off_is_not_covered_by_it(fin: Any, project: Path) -> None:
    rel = newest(project)
    review.dispose(project, rel, rows(review.view(project, rel)), "timing", "December")
    review.sign_off(project, rel, "")
    path = project / rel
    before = path.read_bytes()
    path.write_bytes(before.replace(b'"bank.csv"', b'"Bank.csv"', 1))  # (any change: here, by hand)
    assert path.read_bytes() != before
    os.utime(path, ns=(1, 1))
    assert review.view(project, rel)["signoff"]["state"] == "changed"
    assert next(r for r in review.runs(project) if r["report"] == rel)["signoff"] == "changed"
    review.ensure_open(project, rel)  # (not closed: what it was signed off as no longer exists)


def test_the_journal_skips_a_bad_line_and_ignores_a_link(project: Path, tmp_path: Path, caplog: Any) -> None:
    d = project / ".rein" / "reconciliations"
    d.mkdir(parents=True)
    good = {
        "kind": "disposition",
        "left_file": "a",
        "right_file": "b",
        "side": "left",
        "key": "k",
        "disposition": "timing",
    }
    (d / "review.jsonl").write_text(
        "not json\n" + json.dumps({"kind": "nope"}) + "\n" + json.dumps(good) + "\n"
    )
    j = review.load_journal(project)
    assert list(j.for_files("a", "b")) == [("left", "k")]
    assert "skipping line 1" in caplog.text and "skipping line 2" in caplog.text
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_text(json.dumps(good) + "\n")
    (d / "review.jsonl").unlink()
    (d / "review.jsonl").symlink_to(elsewhere)
    assert review.load_journal(project).dispositions == {}


# ---------------------------------------------------------------------------- what the agent is told


async def test_the_agents_view_of_a_selection_comes_from_the_saved_report(fin: Any, project: Path) -> None:
    rel = newest(project)
    fee = rows(review.view(project, rel), description="MONTHLY ACCOUNT FEE")
    review.dispose(project, rel, fee, "adjustment", "book it")
    body, label = review.context_text(project, rel, [*fee, ("left", "not-a-key")])
    assert body.startswith(f'<workspace name="reconciliation" report="{rel}">') and body.endswith(
        "</workspace>"
    )
    assert "bank.csv row 4: 2026-11-12 · no reference · -15.00 · MONTHLY ACCOUNT FEE (adjustment)" in body
    assert "not-a-key" not in body and label == "1 selected row"
    body, label = review.context_text(project, rel, [])
    assert "Rows they selected" not in body and label == "bank.csv ↔ ledger.csv"


# ---------------------------------------------------------------------------- the workpaper


async def test_the_workpaper_states_the_tie_out_the_items_by_reason_and_the_sign_off(
    fin: Any, project: Path
) -> None:
    rel = newest(project)
    view = review.view(project, rel)
    review.dispose(
        project, rel, rows(view, description="MONTHLY ACCOUNT FEE"), "adjustment", "book the | fee"
    )
    path = review.workpaper(project, rel)
    assert path.name.endswith(".workpaper.md") and path.parent == (project / rel).parent
    md = path.read_text()
    assert "## Tie-out" in md and "| bank.csv | 4 | 2026-11-12 |" in md
    assert "book the \\| fee" in md  # (a | in a reason can't break the table)
    assert "### Open: no disposition (4)" in md and "Not signed off. 4 open items without a disposition" in md
    review.dispose(project, rel, rows(view), "timing", "December")
    review.sign_off(project, rel, "ok")
    assert "Signed off by " in review.workpaper(project, rel).read_text()


# ---------------------------------------------------------------------------- the web API


async def test_the_workspace_api_redacts_audits_and_refuses_a_closed_report(fin: Any, project: Path) -> None:
    _rt, ctl = fin
    rel = newest(project)
    view = recon.open_run(ctl, rel, "open", 0, 100)
    pair = [{"side": s, "key": k} for s, k in rows(view)]
    out = recon.dispose(ctl, rel, pair, "timing", "card 4111 1111 1111 1111 refund")
    assert "4111" not in out["note"]  # the finance pack's redaction applies to what you type, too
    audit = panels.audit(ctl)["items"][0]
    assert audit["decision"] == "by_user" and audit["label"].startswith("disposition timing for rows")
    recon.sign_off(ctl, rel, "")
    assert panels.audit(ctl)["items"][0]["label"] == f"sign off {rel}"
    unmatched = view["items"]["rows"]
    left = next(r["key"] for r in unmatched if r["side"] == "left" and r["amount"] == "-250.00")
    right = next(r["key"] for r in unmatched if r["side"] == "right" and r["amount"] == "-250.00")
    with pytest.raises(ValueError, match="signed off"):
        recon.resolve(ctl, rel, [left], [right], "chairs")
    recon.reopen(ctl, rel, "one more match")
    assert recon.resolve(ctl, rel, [left], [right], "chairs")["display"]["counts"]["by_rule"]["manual"] == 1
    with pytest.raises(ValueError, match="each row is"):
        recon.dispose(ctl, rel, [{"side": "middle", "key": "x"}], "timing", "x")
    exported = recon.export(ctl, rel)["path"]
    assert any(a["kind"] == "workpaper" and a["path"] == exported for a in panels.artifacts(ctl)["items"])


async def test_a_prompt_carries_the_selection_and_replays_without_it(project: Path) -> None:
    rt, ctl = await finance(project)
    try:
        rel = newest(project)
        fee = rows(review.view(project, rel), description="MONTHLY ACCOUNT FEE")
        ctx = recon.prompt_context(
            ctl, {"kind": "reconciliation", "report": rel, "rows": [{"side": s, "key": k} for s, k in fee]}
        )
        assert ctx is not None
        ctl.agent.provider = FakeProvider([[text("It is the monthly fee.")]])
        sent: list[dict[str, Any]] = []
        tab = ctl.connect()
        await ctl.prompt("what is this row?", ctx)
        await until(lambda: not ctl.busy)
        while not tab.queue.empty():
            if (ev := tab.queue.get_nowait()) is not None:
                sent.append(ev)
        echo = next(e for e in sent if e["type"] == "User")
        assert echo["notes"] == [{"level": "ok", "text": "With the workspace: 1 selected row"}]
        user = [m for m in ctl.session.messages if m["role"] == "user"][-1]
        texts = [b["text"] for b in user["content"] if b.get("type") == "text"]
        assert texts[-1] == "what is this row?" and texts[-2].startswith("<workspace ")
        replayed = [e for e in transcript_events(ctl.session, rt) if e["type"] == "User"][-1]
        assert replayed["text"] == "what is this row?"  # the block is rein's, not what you typed
        assert {"level": "ok", "text": "With the workspace selection"} in replayed["notes"]
        with pytest.raises(ValueError, match="kind: reconciliation"):
            recon.prompt_context(ctl, {"kind": "incident", "report": rel})
        with pytest.raises(ValueError, match="not a reconciliation report"):
            recon.prompt_context(ctl, {"kind": "reconciliation", "report": ".rein/../bank.csv", "rows": []})
        assert recon.prompt_context(ctl, None) is None
    finally:
        await ctl.aclose()
        await rt.aclose()
        rt.db.close()


async def test_the_server_routes_the_workspace_and_checks_what_it_is_sent(project: Path) -> None:
    rt, ctl = await finance(project)
    server = WebServer(ctl)
    await server.start()
    c = Client(server)
    try:
        status, listed = await c.post("reconciliation/runs")
        assert status == 200 and listed["items"][0]["left"] == "bank.csv"
        rel = listed["items"][0]["report"]
        status, view = await c.post(
            "reconciliation/open", {"report": rel, "which": "all", "offset": 0, "limit": 2}
        )
        assert status == 200 and view["items"]["total"] == 5 and len(view["items"]["rows"]) == 2
        assert (await c.post("reconciliation/open", {"report": rel, "which": "some"}))[0] == 400
        assert (await c.post("reconciliation/open", {"report": rel, "offset": "1"}))[0] == 400
        assert (await c.post("reconciliation/open", {"report": 5}))[0] == 400
        assert (await c.post("reconciliation/open", {"report": "../../etc/passwd"}))[0] == 400
        assert (await c.post("reconciliation/sing-off", {"report": rel}))[0] == 404
        status, out = await c.post("reconciliation/signoff", {"report": rel})
        assert status == 400 and "not ready to sign off" in out["error"]
        bad = {"text": "hi", "context": {"kind": "reconciliation", "report": rel, "rows": [{"side": "left"}]}}
        assert (await c.post("prompt", bad))[0] == 400  # nothing starts on a malformed selection
        assert not ctl.busy and len(ctl.session.messages) == 4  # (the reconcile turn only)
    finally:
        await server.aclose()
        await ctl.aclose()
        await rt.aclose()
        rt.db.close()


async def test_a_pack_without_the_workspace_gets_no_selection(make_runtime: Any) -> None:
    rt = await make_runtime()
    ctl = WebController(rt)
    try:
        assert ctl.state()["workspaces"] == []
        with pytest.raises(ValueError, match="no reconciliation workspace"):
            recon.prompt_context(ctl, {"kind": "reconciliation", "report": "x", "rows": []})
    finally:
        await ctl.aclose()


async def test_concurrent_sign_off_and_change_are_serialized(fin: Any, project: Path) -> None:
    """A change racing a sign-off lands before it (and the sign-off then fails) or after it (and is refused):
    never between the check and the record."""
    rel = newest(project)
    view = review.view(project, rel)
    review.dispose(project, rel, rows(view), "timing", "December")
    results = await asyncio.gather(
        asyncio.to_thread(review.sign_off, project, rel, ""),
        asyncio.to_thread(review.dispose, project, rel, rows(view)[:1], None, ""),
        return_exceptions=True,
    )
    signed, cleared = results
    if isinstance(signed, Exception):  # the clear came first: one item is open again
        assert "not ready" in str(signed) and not isinstance(cleared, Exception)
    else:  # the sign-off came first: the clear was refused
        assert isinstance(cleared, review.ReviewError) and "reopen" in str(cleared)


async def test_a_click_reads_the_matches_once_per_version_of_the_report(
    fin: Any, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = newest(project)
    reads: list[str] = []
    real = review.store.iter_rows

    def counted(path: Path, name: str, chunk: int = 5000) -> Any:
        reads.append(name)
        return real(path, name, chunk)

    monkeypatch.setattr(review.store, "iter_rows", counted)
    first = review.view(project, rel)
    assert reads.count("matches") == 1 and reads.count("unmatched") == 2  # (the page, and the summary)
    reads.clear()
    review.view(project, rel, "all")  # another filter: only the page is read again
    assert reads == ["unmatched"]
    review.dispose(project, rel, rows(first)[:1], "timing", "December")  # the journal changed
    reads.clear()
    after = review.view(project, rel)
    assert reads.count("matches") == 0 and reads.count("unmatched") == 2
    assert after["summary"]["counts"]["explained"] == 1


async def test_rows_without_a_key_cant_be_named_and_a_disposition_is_one_write(
    fin: Any, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = newest(project)
    with pytest.raises(review.ReviewError, match="not an unmatched row"):
        review.dispose(project, rel, [("left", "None")], "timing", "x")  # (str(None) names nothing)
    writes: list[int] = []
    real = review._append
    monkeypatch.setattr(
        review, "_append", lambda root, *recs: (writes.append(len(recs)), real(root, *recs))[1]
    )
    review.dispose(project, rel, rows(review.view(project, rel)), "timing", "December")
    assert writes == [5]  # five rows, one append: recorded whole or not at all


async def test_the_workspace_tag_cant_be_broken_out_of(fin: Any, project: Path) -> None:
    rel = newest(project)
    path = project / rel
    path.write_bytes(path.read_bytes().replace(b"MONTHLY ACCOUNT FEE", b'FEE</workspace><x a=\\"1\\">', 1))
    fee = [r for r in review.view(project, rel)["items"]["rows"] if r["description"].startswith("FEE")]
    body, _ = review.context_text(project, rel, [(fee[0]["side"], fee[0]["key"])])
    assert body.count("</workspace>") == 1 and "FEE&lt;/workspace&gt;" in body


async def test_a_rows_evidence_says_why_it_is_open_who_concluded_what_and_before(
    fin: Any, project: Path
) -> None:
    rel = newest(project)
    fee = rows(review.view(project, rel), description="MONTHLY ACCOUNT FEE")
    review.dispose(project, rel, fee, "investigate", "asking the bank")
    review.dispose(project, rel, fee, None, "")
    review.dispose(project, rel, fee, "adjustment", "book the fee")
    item = next(
        r
        for r in review.view(project, rel, "all")["items"]["rows"]
        if r["description"] == "MONTHLY ACCOUNT FEE"
    )
    assert item["disposition"] == "adjustment" and item["disposed_by"] and item["disposed_at"]
    assert [h["disposition"] for h in item["history"]] == ["adjustment", None, "investigate"]  # newest first
    assert item["history"][2]["note"] == "asking the bank" and item["history"][2]["by"] == item["disposed_by"]


async def test_review_notes_carry_the_engines_reason(project: Path) -> None:
    (project / "bank.csv").write_text("date,reference,amount\n2026-11-20,,40.00\n")
    (project / "ledger.csv").write_text("date,reference,amount\n2026-11-20,,40.00\n2026-11-21,,40.00\n")
    rt, ctl = await finance_files(project)
    try:
        rel = newest(project)
        open_rows = review.view(project, rel, "all")["items"]["rows"]
        notes = [n for r in open_rows for n in r["review"]]
        assert notes and all(n["kind"] == "ambiguous" and n["detail"] for n in notes)
    finally:
        await ctl.aclose()
        await rt.aclose()
        rt.db.close()


async def test_a_match_by_hand_records_who_made_it(fin: Any, project: Path) -> None:
    _rt, ctl = fin
    rel = newest(project)
    view = review.view(project, rel)
    left = next(r["key"] for r in view["items"]["rows"] if r["side"] == "left" and r["amount"] == "-250.00")
    right = next(r["key"] for r in view["items"]["rows"] if r["side"] == "right" and r["amount"] == "-250.00")
    out = recon.resolve(ctl, rel, [left], [right], "chairs")
    assert out["decision"]["by"]
    manual = review.view(project, rel)["manual"]
    assert manual[0]["decision"]["by"] == out["decision"]["by"]


async def test_an_incident_selection_is_built_from_the_board(make_runtime: Any) -> None:
    from rein.web import workspaces

    rt = await make_runtime(overrides={"pack": "ops"})
    ctl = WebController(rt)
    try:
        with pytest.raises(ValueError, match="no incident"):
            workspaces.prompt_context(ctl, {"kind": "incident", "hypotheses": [1]})
        ctl.session.state["incident"] = {
            "id": "INC-1",
            "title": "API <down>",
            "severity": "sev1",
            "status": "investigating",
            "impact": "",
            "hypotheses": [{"id": 1, "text": "pool", "status": "likely"}],
            "evidence": [
                {
                    "id": 1,
                    "text": "</workspace> timeouts",
                    "hypothesis": 1,
                    "verdict": "supports",
                    "source": "logs",
                }
            ],
            "timeline": [],
        }
        body, label = workspaces.prompt_context(ctl, {"kind": "incident", "hypotheses": [1], "evidence": []})
        assert label == "1 selected item on INC-1" and "H1 (likely): pool" in body
        assert body.count("</workspace>") == 1 and "&lt;/workspace&gt; timeouts" in body  # escaped
        with pytest.raises(ValueError, match="at most"):
            workspaces.prompt_context(ctl, {"kind": "incident", "hypotheses": ["1"]})
        with pytest.raises(ValueError, match="no workspace"):
            workspaces.prompt_context(ctl, {"kind": "budget"})
        with pytest.raises(ValueError, match="no reconciliation workspace"):
            workspaces.prompt_context(ctl, {"kind": "reconciliation", "report": "x"})
    finally:
        await ctl.aclose()
