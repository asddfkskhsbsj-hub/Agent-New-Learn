"""The reconciliation engine (bosun.reconcile) and the reconcile tool (bosun.tools.reconcile)."""

from __future__ import annotations

import datetime as dt
import json
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bosun import reconcile as engine
from bosun.config import Settings
from bosun.core.permissions import Decision, PermissionEngine
from bosun.redact import Redactor
from bosun.tools.reconcile import Reconcile, ReconcileInput

from .conftest import tool_ctx

FMT = engine.Format()


def _entries(side: engine.Side, csv_text: str, fmt: engine.Format = FMT) -> list[engine.Entry]:
    lines = [line for line in csv_text.strip().splitlines()]
    header = lines[0].split(",")
    cols = engine.resolve_columns(header)
    rows = [(i + 2, line.split(",")) for i, line in enumerate(lines[1:])]
    got, bad = engine.parse_rows(side, rows, cols, fmt)
    assert not bad, bad
    return got


def _run(left: str, right: str, **kw: Any) -> dict[str, Any]:
    entries = _entries("left", left) + _entries("right", right)
    result = engine.match(entries, **kw)
    sources: dict[engine.Side, dict[str, Any]] = {"left": {"name": "l"}, "right": {"name": "r"}}
    return engine.report(sources, entries, [], [], result, places=FMT.places, settings={})


def _rules(report: dict[str, Any]) -> dict[tuple[str, ...], str]:
    """references of each match -> its rule"""
    return {tuple(m["references"]): m["rule"] for m in report["matches"]}


# ---------------------------------------------------------------------------- amounts and dates


@pytest.mark.parametrize(
    ("text", "minor"),
    [
        ("120.00", 12000),
        ("120", 12000),
        ("0.5", 50),
        ("-2.50", -250),
        ("(2.50)", -250),
        ("2.50-", -250),
        ("+3.10", 310),
        ("1,234.56", 123456),
        ("12,345,678.90", 1234567890),
        ("$1,000", 100000),
        ("€ 9.99", 999),
        (" 7.00 ", 700),
    ],
)
def test_amounts_are_exact_minor_units(text: str, minor: int) -> None:
    assert engine.parse_amount(text, FMT) == minor


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("1.005", "more than 2 decimal places"),  # never rounded
        ("1,23", "read two ways"),  # a decimal comma in a dot-decimal file
        ("1,2345.00", "read two ways"),
        ("abc", "not an amount"),
        ("1e5", "not an amount"),
        ("NaN", "not an amount"),
        ("", "no amount"),
        ("--5", "not an amount"),
        ("(-5)", "not an amount"),
    ],
)
def test_amounts_that_could_be_misread_are_rejected(text: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        engine.parse_amount(text, FMT)


def test_decimal_comma_and_other_currencies() -> None:
    comma = engine.Format(decimal_separator=",")
    assert engine.parse_amount("1.234,56", comma) == 123456
    assert engine.parse_amount("-0,07", comma) == -7
    with pytest.raises(ValueError, match="read two ways"):
        engine.parse_amount("1234.56", comma)
    assert engine.parse_amount("1500", engine.Format(decimals=0)) == 1500  # JPY
    with pytest.raises(ValueError, match="more than 0"):
        engine.parse_amount("15.5", engine.Format(decimals=0))
    assert engine.parse_amount("1.234", engine.Format(decimals=3)) == 1234  # KWD
    assert engine.format_minor(-1234, 3) == "-1.234"
    assert engine.format_minor(5, 0) == "5"
    assert engine.format_minor(-7) == "-0.07"


def test_dates_are_iso_unless_a_format_is_given() -> None:
    assert engine.parse_date("2026-11-02", FMT) == dt.date(2026, 11, 2)
    assert engine.parse_date("2026-11-02T23:59:00Z", FMT) == dt.date(2026, 11, 2)
    with pytest.raises(ValueError, match="set date_format"):
        engine.parse_date("02/11/2026", FMT)  # 2 November or February 11: not guessed
    assert engine.parse_date("02/11/2026", engine.Format(date_format="%d/%m/%Y")) == dt.date(2026, 11, 2)
    with pytest.raises(ValueError, match="valid date"):
        engine.parse_date("2026-02-30", FMT)


def test_columns_are_recognized_or_named() -> None:
    cols = engine.resolve_columns(["Posting Date", "Ref", "Amount", "Memo"])
    assert cols == {"date": 0, "reference": 1, "amount": 2, "description": 3}
    dc = engine.resolve_columns(["date", "debit", "credit", "amount_usd"])
    assert dc.keys() == {"date", "debit", "credit"}
    named = engine.resolve_columns(
        ["when", "what", "sum"], engine.Columns(date="when", reference="what", amount="sum")
    )
    assert named == {"date": 0, "reference": 1, "amount": 2}
    with pytest.raises(engine.ReconcileError, match="no column 'total'"):
        engine.resolve_columns(["date", "amount"], engine.Columns(amount="total"))
    with pytest.raises(engine.ReconcileError, match="no amount column"):
        engine.resolve_columns(["date", "reference"])
    with pytest.raises(engine.ReconcileError, match="not both"):
        engine.resolve_columns(["a", "b"], engine.Columns(amount="a", debit="b"))


def test_debit_and_credit_columns_make_one_signed_amount() -> None:
    cols = engine.resolve_columns(["date", "reference", "debit", "credit"])
    rows = [
        (2, ["2026-11-01", "A", "10.00", ""]),
        (3, ["2026-11-01", "B", "", "4.50"]),
        (4, ["2026-11-01", "C", "", ""]),
    ]
    got, bad = engine.parse_rows("left", rows, cols, FMT)
    assert [e.amount for e in got] == [-1000, 450]
    assert [(r.row, r.reason) for r in bad] == [(4, "no debit or credit")]
    flipped, _ = engine.parse_rows("left", rows[:1], cols, engine.Format(negate=True))
    assert flipped[0].amount == 1000


# ---------------------------------------------------------------------------- the rules

BANK = """
date,reference,amount,currency,description
2026-11-02,INV-1041,120.00,USD,
2026-11-02,INV-1041,120.00,USD,duplicate payment
2026-11-05,inv 1042,80.50,USD,
2026-11-08,INV-3001,150.00,USD,one payment for two invoices
2026-11-10,TRF 88213,75.25,USD,
2026-11-15,DEP 5521,500.00,USD,deposit
2026-11-18,INV-5001,90.00,USD,short payment
2026-11-20,CHQ 1,40.00,USD,
2026-11-21,CHQ 2,40.00,USD,
2026-11-25,INV-7001,10.00,EUR,
2026-11-30,FEE-11,-2.50,USD,Monthly account fee
"""
LEDGER = """
posted,reference,amount,currency,description
2026-11-01,INV-1041,120.00,USD,
2026-11-06,INV-1042,80.50,USD,
2026-11-07,INV-2001,300.00,USD,posted twice
2026-11-09,INV-2001,-300.00,USD,reversal
2026-11-08,INV-3001,100.00,USD,
2026-11-08,INV-3001,50.00,USD,
2026-11-12,PO-7,75.25,USD,
2026-11-14,INV-4001,200.00,USD,
2026-11-14,INV-4002,300.00,USD,
2026-11-18,INV-5001,100.00,USD,
2026-11-20,INV-6001,40.00,USD,
2026-11-25,INV-7001,10.00,USD,
"""


def test_each_rule_and_each_kind_of_difference() -> None:
    r = _run(BANK, LEDGER)
    rules = _rules(r)
    assert ("INV-1041",) not in rules  # paid twice, booked once: which payment is which is for a person
    assert (
        rules[("INV-1042", "inv 1042")] == "reference+amount"
    )  # the reference compared without case or spaces
    assert rules[("INV-2001",)] == "reversal"
    assert rules[("INV-3001",)] == "split"
    assert rules[("PO-7", "TRF 88213")] == "amount+date"
    assert rules[("DEP 5521", "INV-4001", "INV-4002")] == "combination"
    assert r["counts"]["by_rule"] == {
        "amount+date": 1,
        "combination": 1,
        "reference+amount": 1,
        "reversal": 1,
        "split": 1,
    }
    split = next(m for m in r["matches"] if m["rule"] == "split")
    assert [e["row"] for e in split["left"]] == [5] and [e["row"] for e in split["right"]] == [6, 7]
    assert split["amount"] == "150.00"
    reversal = next(m for m in r["matches"] if m["rule"] == "reversal")
    assert reversal["left"] == [] and [e["amount"] for e in reversal["right"]] == ["300.00", "-300.00"]

    review = {x["kind"]: x for x in r["review"]}
    assert set(review) == {"duplicate", "partial", "ambiguous", "currency_mismatch"}
    dup = review["duplicate"]  # both INV-1041 payments and the one ledger line, none of them guessed
    assert [e["row"] for e in dup["left"]] == [2, 3] and [e["row"] for e in dup["right"]] == [2]
    assert "2 left and 1 right row" in dup["detail"]
    assert "left - right = -10.00 USD" in review["partial"]["detail"]
    amb = review["ambiguous"]  # two cheques of 40.00, one ledger line: never guessed
    assert [e["row"] for e in amb["left"]] == [9, 10] and [e["row"] for e in amb["right"]] == [12]
    assert "EUR, USD" in review["currency_mismatch"]["detail"]

    unmatched = {(e["side"], e["row"]) for e in r["unmatched"]}
    reviewed = {(e["side"], e["row"]) for x in r["review"] for s in ("left", "right") for e in x[s]}
    assert reviewed <= unmatched  # a review never names a matched row
    fee = next(e for e in r["unmatched"] if e["reference"] == "FEE-11")
    assert fee["category"] == "charge"
    assert r["status"] == "differences"


def test_the_tie_out_is_an_identity_per_currency() -> None:
    r = _run(BANK, LEDGER)
    totals = {t["currency"]: t for t in r["totals"]}
    usd = totals["USD"]
    # left: 120+120+80.50+150+75.25+500+90+40+40-2.50 = 1213.25
    # right: 120+80.50+300-300+100+50+75.25+200+300+100+40+10 (INV-7001 is in USD on the right) = 1075.75
    assert (usd["left"], usd["right"], usd["difference"]) == ("1213.25", "1075.75", "137.50")
    # unmatched left: INV-1041 2 x 120 + partial 90 + cheques 80 - fee 2.50; right: INV-1041 120 + 100 + 40 + 10
    assert (usd["unmatched_left"], usd["unmatched_right"]) == ("407.50", "270.00")
    assert usd["balanced"] and totals["EUR"]["balanced"] and totals["EUR"]["difference"] == "10.00"
    assert all(t["balanced"] for t in r["totals"])


def test_a_clean_match_is_reconciled() -> None:
    r = _run("date,reference,amount\n2026-01-01,A,1.00", "date,reference,amount\n2026-01-03,A,1.00")
    assert r["status"] == "reconciled" and r["unmatched"] == [] and r["review"] == []


def test_amount_and_date_needs_a_unique_candidate_on_both_sides() -> None:
    left = "date,reference,amount\n2026-03-01,X1,25.00"
    right = "date,reference,amount\n2026-03-01,Y1,25.00\n2026-03-02,Y2,25.00"
    r = _run(left, right)
    assert r["matches"] == []
    (amb,) = r["review"]
    assert amb["kind"] == "ambiguous" and len(amb["left"]) == 1 and len(amb["right"]) == 2
    # Outside the window there is no candidate at all, so nothing is ambiguous either.
    far = _run(left, "date,reference,amount\n2026-03-09,Y1,25.00")
    assert far["matches"] == [] and far["review"] == []
    assert _run(left, "date,reference,amount\n2026-03-09,Y1,25.00", date_window_days=8)["matches"]


def test_a_reference_on_both_sides_is_never_paired_by_amount_alone() -> None:
    # INV-9 is paid twice. Neither payment may pair with the unrelated 50.00 on the right by amount and date:
    # that would hide both the duplicate and the missing PO-3.
    left = "date,reference,amount\n2026-03-01,INV-9,50.00\n2026-03-02,INV-9,50.00"
    right = "date,reference,amount\n2026-03-01,INV-9,50.00\n2026-03-02,PO-3,50.00"
    r = _run(left, right)
    assert r["matches"] == []  # (which INV-9 payment is the booked one can't be told either)
    assert [x["kind"] for x in r["review"]] == ["duplicate"]
    assert {e["reference"] for e in r["unmatched"]} == {"INV-9", "PO-3"}


def test_two_combinations_that_add_up_go_to_review() -> None:
    left = "date,reference,amount\n2026-04-10,DEP,300.00"
    right = "date,reference,amount\n2026-04-10,A,100.00\n2026-04-10,B,200.00\n2026-04-11,C,200.00"
    r = _run(left, right)
    assert r["matches"] == []
    (amb,) = r["review"]
    assert amb["kind"] == "ambiguous" and "2 sets" in amb["detail"]
    assert [e["row"] for e in amb["right"]] == [2, 3, 4]


def test_a_crowded_window_is_not_searched_for_combinations() -> None:
    right = "date,reference,amount\n" + "\n".join(f"2026-05-01,R{i},{i}.00" for i in range(1, 15))
    r = _run("date,reference,amount\n2026-05-01,DEP,50.00", right)  # 1 to 14: none is 50
    assert r["matches"] == [] and any("more than 12 candidates" in n for n in r["notes"])


def test_rows_outside_the_period_and_rows_that_cannot_be_read() -> None:
    cols = engine.resolve_columns(["date", "reference", "amount"])
    rows = [
        (2, ["2026-10-31", "A", "5.00"]),
        (3, ["2026-11-01", "B", "5.00"]),
        (4, ["2026-11-02", "C", "5.0.0"]),
    ]
    got, bad = engine.parse_rows("left", rows, cols, FMT)
    inside, outside = engine.split_period(got, dt.date(2026, 11, 1), dt.date(2026, 11, 30))
    assert [e.row for e in inside] == [3] and [e.row for e in outside] == [2]
    rep = engine.report(
        {"left": {}, "right": {}}, inside, bad, outside, engine.match(inside), places=FMT.places, settings={}
    )
    assert rep["status"] == "incomplete"  # a row that wasn't read means the result can't be complete
    assert rep["rejected"] == [{"side": "left", "row": 4, "reason": "'5.0.0' is not an amount"}]
    assert rep["sources"]["left"]["rows"] == 3 and rep["counts"]["excluded"] == 1


def test_matching_large_files_is_fast() -> None:
    n = 40_000
    left = [
        engine.Entry(
            "left",
            i + 2,
            dt.date(2026, 1, 1) + dt.timedelta(days=i % 28),
            f"INV-{i}",
            f"INV{i}",
            100 + i % 977,
            "USD",
            "",
        )
        for i in range(n)
    ]
    right = [
        engine.Entry(
            "right",
            i + 2,
            dt.date(2026, 1, 1) + dt.timedelta(days=i % 28),
            f"PAY{i}" if i % 10 == 0 else f"INV-{i}",
            f"PAY{i}" if i % 10 == 0 else f"INV{i}",
            100 + i % 977,
            "USD",
            "",
        )
        for i in range(n)
    ]
    started = time.perf_counter()
    result = engine.match(left + right)
    elapsed = time.perf_counter() - started
    assert len(result.matches) >= n * 0.9
    assert elapsed < 10, elapsed  # about a second on a laptop: the bound catches quadratic behaviour


def test_many_rows_of_one_amount_on_one_day_stay_fast() -> None:
    n = 5_000  # e.g. a payroll run without references: every row is every other's candidate
    day = dt.date(2026, 2, 1)
    rows = [engine.Entry(s, i + 2, day, "", "", 250000, "USD", "") for s in engine.SIDES for i in range(n)]
    started = time.perf_counter()
    result = engine.match(rows)
    assert time.perf_counter() - started < 10
    assert result.matches == [] and len(result.review) == 1 and len(result.unmatched) == 2 * n


# ---------------------------------------------------------------------------- the tool


def _project(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "books"
    root.mkdir()
    for name, text in files.items():
        (root / name).write_text(text.strip() + "\n", encoding="utf-8")
    return root


async def test_nothing_in_scope_is_no_activity_never_reconciled(tmp_path: Path) -> None:
    # Header-only exports, and a period that leaves every row out, compare nothing: both look exactly like a
    # quiet month, so the result says so instead of "reconciled".
    header = "date,reference,amount"
    october = header + "\n2026-10-03,INV-1,10.00\n2026-10-04,INV-2,20.00"
    root = _project(tmp_path, {"empty.csv": header, "ledger.csv": header, "october.csv": october})
    tool, ctx = Reconcile(), tool_ctx(root)
    res = await tool.run(ReconcileInput(left="empty.csv", right="ledger.csv"), ctx)
    assert not res.is_error and res.summary.startswith("no_activity:")
    assert isinstance(res.content, str) and "nothing was compared" in res.content
    november = ReconcileInput(
        left="october.csv", right="october.csv", period_start="2026-11-01", period_end="2026-11-30"
    )
    res = await tool.run(november, ctx)
    assert res.summary.startswith("no_activity:")
    assert (
        isinstance(res.content, str)
        and "(rows outside the period: october.csv 2, october.csv 2)" in res.content
    )
    # One side empty is a difference (every row of the other is open), with the likely cause named
    res = await tool.run(ReconcileInput(left="october.csv", right="ledger.csv"), ctx)
    assert res.summary.startswith("differences:")
    assert isinstance(res.content, str) and "ledger.csv (right) has no row in scope" in res.content


def test_a_status_is_computed_one_way_for_a_new_report_and_a_recount() -> None:
    assert engine.status_of(rejected=False, in_scope=0, unmatched=0) == "no_activity"
    assert engine.status_of(rejected=True, in_scope=0, unmatched=0) == "incomplete"
    assert engine.status_of(rejected=False, in_scope=4, unmatched=1) == "differences"
    assert engine.status_of(rejected=False, in_scope=4, unmatched=0) == "reconciled"


async def test_the_tool_reports_saves_and_displays_the_result(tmp_path: Path) -> None:
    root = _project(tmp_path, {"bank.csv": BANK, "ledger.tsv": LEDGER.replace(",", "\t")})
    res = await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.tsv"), tool_ctx(root))
    assert not res.is_error, res.content
    assert isinstance(res.content, str)
    assert "Tie-out USD: left 1213.25, right 1075.75, difference 137.50" in res.content
    assert "duplicate: left rows 2, 3, right rows 2" in res.content and "[charge]" in res.content
    assert res.summary == "differences: 5 matched, 11 unmatched, 4 to review"
    assert "it doesn't check account balances" in res.content  # a tie-out of rows, not a balance control
    (saved,) = (root / ".bosun" / "reconciliations").glob("*-bank-vs-ledger.json")
    report = json.loads(saved.read_text(encoding="utf-8"))
    assert report["schema"] == "bosun.reconciliation/1"
    assert report["sources"]["right"]["columns"]["date"] == "posted"
    assert report["counts"]["matched_groups"] == 5
    assert res.display is not None and res.display["kind"] == "reconciliation"
    assert res.display["report_path"] == saved.relative_to(root).as_posix()
    assert not list(saved.parent.glob("*.tmp"))
    assert (saved.parent / ".gitignore").read_text() == "*\n"


async def test_the_saved_report_is_redacted(tmp_path: Path) -> None:
    bank = "date,reference,amount,description\n2026-11-02,A,5.00,card 4111 1111 1111 1111"
    root = _project(tmp_path, {"bank.csv": bank, "ledger.csv": "date,reference,amount\n2026-11-02,B,6.00"})
    ctx = tool_ctx(root, redactor=Redactor(["card"]))
    res = await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), ctx)
    (saved,) = (root / ".bosun" / "reconciliations").glob("*.json")
    text = saved.read_text(encoding="utf-8")
    assert "4111" not in text and "[redacted:card]" in text
    assert not res.is_error


async def test_bad_inputs_are_explained(tmp_path: Path) -> None:
    root = _project(
        tmp_path, {"a.csv": "date,reference\n2026-01-01,A", "b.csv": "date,amount\n2026-01-01,1.00"}
    )
    tool = Reconcile()
    ctx = tool_ctx(root)
    res = await tool.run(ReconcileInput(left="a.csv", right="b.csv"), ctx)
    assert res.is_error and "no amount column" in str(res.content)
    res = await tool.run(ReconcileInput(left="missing.csv", right="b.csv"), ctx)
    assert res.is_error and "no such file" in str(res.content)
    period = ReconcileInput(left="b.csv", right="b.csv", period_start="2026-02-01", period_end="2026-01-01")
    assert (await tool.run(period, ctx)).is_error
    (root / "c.csv").write_text("date,amount\n02/01/2026,1.00\n", encoding="utf-8")
    res = await tool.run(ReconcileInput(left="c.csv", right="b.csv"), ctx)
    assert (
        not res.is_error and "Rows not read (1)" in str(res.content) and "set date_format" in str(res.content)
    )
    assert "incomplete" in (res.summary or "")


def test_reading_the_files_follows_read_file_rules(tmp_path: Path) -> None:
    root = _project(tmp_path, {"bank.csv": BANK, "ledger.csv": LEDGER})
    outside = tmp_path / "elsewhere.csv"
    outside.write_text(LEDGER, encoding="utf-8")
    tool = Reconcile()

    def decide(args: ReconcileInput, mode: str = "default", **permissions: Any) -> Decision:
        s = Settings(permissions=permissions)
        engine_ = PermissionEngine(s, root, persist=False)
        engine_.mode = mode  # type: ignore[assignment]
        return engine_.evaluate(tool, args, tool_ctx(root, s)).decision

    inside = ReconcileInput(left="bank.csv", right="ledger.csv")
    assert decide(inside) is Decision.ALLOW
    assert decide(inside, mode="plan") is Decision.ALLOW  # it changes nothing outside .bosun/
    assert decide(inside, deny=["read_file(ledger.csv)"]) is Decision.DENY
    assert decide(ReconcileInput(left="bank.csv", right=str(outside))) is Decision.ASK
    assert (
        decide(
            ReconcileInput(left="bank.csv", right=str(outside)), allow=[f"read_file({outside.as_posix()})"]
        )
        is Decision.ALLOW
    )


async def test_rows_cite_the_first_line_of_their_record(tmp_path: Path) -> None:
    bank = (
        'date,reference,amount,description\n2026-11-02,A,5.00,"a memo\nover two lines"\n2026-11-03,B,7.00,\n'
    )
    root = _project(tmp_path, {"bank.csv": bank, "ledger.csv": "date,reference,amount\n2026-11-02,A,5.00"})
    await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    (saved,) = (root / ".bosun" / "reconciliations").glob("*.json")
    report = json.loads(saved.read_text(encoding="utf-8"))
    assert [e["row"] for e in report["unmatched"]] == [4]  # B starts on line 4; A spans lines 2 and 3
    assert report["matches"][0]["left"][0]["row"] == 2


async def test_a_delimiter_the_header_hides_can_be_named(tmp_path: Path) -> None:
    pipes = "date|reference, a, b, c|amount\n2026-11-02|A|5.00\n"  # more commas than pipes in the header
    root = _project(
        tmp_path, {"bank.csv": pipes, "ledger.csv": "date|reference, a, b, c|amount\n2026-11-02|A|5.00"}
    )
    guessed = await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    assert guessed.is_error and "no amount column" in str(guessed.content)
    named = await Reconcile().run(
        ReconcileInput(left="bank.csv", right="ledger.csv", delimiter="|"), tool_ctx(root)
    )
    assert not named.is_error and named.summary is not None and named.summary.startswith("reconciled")


async def test_a_report_that_cannot_be_saved_still_gives_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bosun.tools.reconcile as tool

    def full(*_: Any) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tool, "_save", full)
    root = _project(tmp_path, {"bank.csv": BANK, "ledger.csv": LEDGER})
    res = await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    assert not res.is_error and "Report: not saved (No space left on device)" in str(res.content)


def test_each_currency_keeps_its_own_minor_units() -> None:
    fmt = engine.Format()
    assert [fmt.places(c) for c in ("USD", "jpy", "KWD", "CLF", "EUR", "")] == [2, 0, 3, 4, 2, 2]
    assert engine.parse_amount("15000", fmt, "JPY") == 15000
    assert engine.parse_amount("12.50", fmt, "USD") == 1250
    assert engine.parse_amount("1.234", fmt, "KWD") == 1234
    with pytest.raises(ValueError, match=r"more than 0 decimal places \(JPY\)"):
        engine.parse_amount("150.5", fmt, "JPY")
    own = engine.Format(decimals=0, currency_decimals={"BTC": 8})
    assert engine.parse_amount("0.00012345", own, "BTC") == 12345
    assert own.places("") == 0 and own.places("USD") == 2  # decimals is only for rows without a currency
    left = "date,reference,amount,currency\n2026-11-02,A,15000,JPY\n2026-11-02,B,12.50,USD\n2026-11-03,C,1.234,KWD"
    right = "date,reference,amount,currency\n2026-11-02,A,15000,JPY\n2026-11-02,B,12.50,USD\n2026-11-03,C,1.234,KWD"
    entries = _entries("left", left) + _entries("right", right)
    r = engine.report(
        {"left": {}, "right": {}}, entries, [], [], engine.match(entries), places=fmt.places, settings={}
    )
    totals = {t["currency"]: (t["left"], t["decimals"]) for t in r["totals"]}
    assert totals == {"JPY": ("15000", 0), "USD": ("12.50", 2), "KWD": ("1.234", 3)}
    assert r["status"] == "reconciled"


# ---------------------------------------------------------------------------- decisions a person makes


def test_row_keys_survive_renumbering_and_tell_duplicates_apart() -> None:
    text = "date,reference,amount\n2026-01-01,A,5.00\n2026-01-01,A,5.00\n2026-01-02,B,7.00"
    first = engine.row_keys(_entries("left", text), b"k" * 32)
    shifted = _entries("left", text.replace("amount\n", "amount\n\n\n"))  # two blank lines: rows move down
    for e in shifted:
        object.__setattr__(e, "row", e.row + 2)
    again = engine.row_keys(shifted, b"k" * 32)
    assert sorted(first.values()) == sorted(again.values())
    assert len(set(first.values())) == 3  # the duplicate payment has a key of its own
    assert set(engine.row_keys(_entries("left", text), b"x" * 32).values()).isdisjoint(first.values())


@pytest.mark.parametrize(
    ("left", "right", "problem"),
    [
        ([("USD", Decimal("40.00"))], [("USD", Decimal("40.00"))], None),
        ([("USD", Decimal("25")), ("USD", Decimal("15"))], [("USD", Decimal("40.00"))], None),
        ([], [("USD", Decimal("40"))], "at least one row on each side"),
        ([("USD", Decimal("40"))], [("EUR", Decimal("40"))], "one currency only"),
        ([("USD", Decimal("40"))], [("USD", Decimal("39.99"))], "differ by 0.01"),
    ],
)
def test_a_match_by_hand_must_balance_in_one_currency(left: Any, right: Any, problem: str | None) -> None:
    got = engine.decision_problem(left, right)
    assert got is None if problem is None else (got is not None and problem in got)


async def test_a_decision_is_recorded_applied_and_applied_again(tmp_path: Path) -> None:
    from bosun.tools.reconcile import load_decisions, resolve

    bank = "date,reference,amount\n2026-11-20,CHQ 1,40.00\n2026-11-21,CHQ 2,40.00\n"
    ledger = "date,reference,amount\n2026-11-20,INV-6001,40.00\n"
    root = _project(tmp_path, {"bank.csv": bank, "ledger.csv": ledger})
    tool = Reconcile()
    args = ReconcileInput(left="bank.csv", right="ledger.csv")
    await tool.run(args, tool_ctx(root))
    (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
    rel = path.relative_to(root).as_posix()
    report = json.loads(path.read_text())
    assert report["review"][0]["kind"] == "ambiguous"
    chq1 = next(e for e in report["unmatched"] if e["reference"] == "CHQ 1")
    inv = next(e for e in report["unmatched"] if e["reference"] == "INV-6001")
    chq2 = next(e for e in report["unmatched"] if e["reference"] == "CHQ 2")

    with pytest.raises(engine.ReconcileError, match="say why"):
        resolve(root, rel, [chq1["key"]], [inv["key"]], "   ")
    with pytest.raises(engine.ReconcileError, match="differ by 40"):
        resolve(root, rel, [chq1["key"], chq2["key"]], [inv["key"]], "both")
    with pytest.raises(engine.ReconcileError, match="not an unmatched row"):
        resolve(root, rel, [inv["key"]], [chq1["key"]], "sides swapped")
    with pytest.raises(engine.ReconcileError, match="not a reconciliation report"):
        resolve(root, "bank.csv", [chq1["key"]], [inv["key"]], "x")

    shown, record = resolve(
        root, rel, [chq1["key"]], [inv["key"]], "Cheque 1 paid INV-6001 (remittance advice)"
    )
    assert record["left_rows"] == [2] and record["right_rows"] == [2] and record["amount"] == "40.00"
    saved = json.loads(path.read_text())
    manual = saved["matches"][-1]
    assert manual["rule"] == "manual" and manual["decision"]["note"].startswith("Cheque 1 paid")
    assert [e["reference"] for e in saved["unmatched"]] == ["CHQ 2"]
    assert saved["review"] == []  # the ambiguity is settled: CHQ 2 is plainly unmatched now

    (t,) = saved["totals"]
    assert (t["unmatched_left"], t["unmatched_right"], t["balanced"]) == ("40.00", "0.00", True)
    assert saved["counts"]["by_rule"] == {"manual": 1} and shown["counts"]["matched_groups"] == 1
    assert len(load_decisions(root, "bank.csv", "ledger.csv")) == 1

    # The next run of the same files applies it again, before the rules.
    res = await tool.run(args, tool_ctx(root))
    assert "manual 1" in str(res.content)
    # A row that changed: the decision is reported as not applied, never forced.
    (root / "bank.csv").write_text(bank.replace("CHQ 1,40.00", "CHQ 1,41.00"))
    res = await tool.run(args, tool_ctx(root))
    assert "not applied: its rows are not in the files as they were" in str(res.content)
    assert "manual" not in str(res.content).split("Matched")[1].split("\n")[0]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize(
    "link", [".bosun", ".bosun/reconciliations", ".bosun/reconciliations/decisions.jsonl"]
)
async def test_reconciliation_never_writes_through_a_link(tmp_path: Path, link: str) -> None:
    from bosun.tools.reconcile import resolve

    bank = "date,reference,amount\n2026-11-20,CHQ 1,40.00\n2026-11-21,CHQ 2,40.00\n"
    root = _project(
        tmp_path, {"bank.csv": bank, "ledger.csv": "date,reference,amount\n2026-11-20,INV-1,40.00\n"}
    )
    args = ReconcileInput(left="bank.csv", right="ledger.csv")
    outside = tmp_path / "outside"
    outside.mkdir()
    if link == ".bosun/reconciliations/decisions.jsonl":
        await Reconcile().run(args, tool_ctx(root))  # a real report first, then the link next to it
        (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
        report = json.loads(path.read_text())
        rows = {e["reference"]: e["key"] for e in report["unmatched"]}
        target = outside / "decisions.jsonl"
        target.write_text("")
        (root / link).symlink_to(target)
        with pytest.raises(OSError, match="is a link"):
            resolve(root, path.relative_to(root).as_posix(), [rows["CHQ 1"]], [rows["INV-1"]], "by hand")
        assert target.read_text() == ""  # not appended to
        return
    (root / link).parent.mkdir(parents=True, exist_ok=True)
    (root / link).symlink_to(outside, target_is_directory=True)
    res = await Reconcile().run(args, tool_ctx(root))
    assert res.is_error and "is a link" in str(res.content)
    assert list(outside.iterdir()) == []  # no report, key or .gitignore landed outside


async def test_a_match_by_hand_can_be_undone_and_stays_undone(tmp_path: Path) -> None:
    from bosun.tools.reconcile import load_decisions, resolve, revoke

    bank = "date,reference,amount\n2026-11-20,CHQ 1,40.00\n2026-11-21,CHQ 2,40.00\n"
    root = _project(
        tmp_path, {"bank.csv": bank, "ledger.csv": "date,reference,amount\n2026-11-20,INV-1,40.00\n"}
    )
    args = ReconcileInput(left="bank.csv", right="ledger.csv")
    await Reconcile().run(args, tool_ctx(root))
    (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
    rel = path.relative_to(root).as_posix()
    rows = {e["reference"]: e["key"] for e in json.loads(path.read_text())["unmatched"]}
    _, record = resolve(root, rel, [rows["CHQ 1"]], [rows["INV-1"]], "cheque 1 paid it")
    with pytest.raises(engine.ReconcileError, match="no match by hand"):
        revoke(root, rel, "nope")
    shown, undone = revoke(root, rel, record["id"])
    assert undone["revokes"] == record["id"]
    assert shown["counts"]["by_rule"] == {} and shown["counts"]["unmatched_left"] == 2
    assert {e["reference"] for e in shown["unmatched"]} == {"CHQ 1", "CHQ 2", "INV-1"}
    assert all(t["balanced"] for t in shown["totals"])
    assert load_decisions(root, "bank.csv", "ledger.csv") == []  # later runs don't apply it again
    res = await Reconcile().run(args, tool_ctx(root))
    assert "manual" not in str(res.content)


async def test_every_row_of_a_long_list_is_reachable_a_page_at_a_time(tmp_path: Path) -> None:
    from bosun.tools.reconcile import PAGE_MAX, page, saved_display

    n = 25_000  # beyond any one response, well within the 200,000-row input limit
    bank = "date,reference,amount\n" + "".join(f"2026-11-01,B{i},{i}.00\n" for i in range(1, n + 1))
    root = _project(tmp_path, {"bank.csv": bank, "ledger.csv": "date,reference,amount\n2026-11-01,X,0.50\n"})
    await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
    rel = path.relative_to(root).as_posix()
    capped = saved_display(root, rel)
    assert (
        capped is not None and len(capped["unmatched"]) == 200 and capped["truncated"] == {"unmatched": n + 1}
    )
    last = page(root, rel, "unmatched", n + 1 - 200, 200)
    assert last is not None and last["total"] == n + 1 and len(last["rows"]) == 200
    assert last["rows"][-1]["reference"] == "X"  # the very last row (the ledger's, after the bank's)
    big = page(root, rel, "unmatched", 0, 10**6)
    assert big is not None and len(big["rows"]) == PAGE_MAX  # a bounded page, whatever is asked
    beyond = page(root, rel, "unmatched", 10**9)
    assert beyond is not None and beyond["rows"] and beyond["offset"] == n  # clamped to the last row
    with pytest.raises(engine.ReconcileError, match="no list"):
        page(root, rel, "secrets_of_the_universe", 0)
    assert page(root, "bank.csv", "unmatched", 0) is None


def test_a_saved_report_is_plain_json_with_a_row_a_line() -> None:
    from bosun.tools import reconcile as tool

    rows = [
        {
            "side": "left",
            "row": 2,
            "description": "line one\nline two \u2028 caf\u00e9 \u4f1a\u8ba1",
            "key": "a",
        },
        {"side": "left", "row": 3, "description": '", "x": [', "key": "b"},  # (text that looks like layout)
    ]
    report = {"schema": engine.SCHEMA, "status": "open", "notes": ["a: ["], "unmatched": rows, "matches": []}
    raw = tool._encode(report)
    assert json.loads(raw) == report  # any JSON reader reads it as it was
    lines = raw.decode().split("\n")  # (not splitlines(): it also splits at U+2028, as readline doesn't)
    assert lines[4:8] == [
        ' "unmatched": [',
        f"  {json.dumps(rows[0], ensure_ascii=False)},",
        f"  {json.dumps(rows[1], ensure_ascii=False)}",
        " ],",
    ]
    import io

    idx = tool._scan(io.BytesIO(raw))
    assert idx is not None and idx.lists == {
        "unmatched": (2, (idx.lists["unmatched"][1][0],)),
        "matches": (0, ()),
    }
    assert idx.head == {"schema": engine.SCHEMA, "status": "open", "notes": ["a: ["]}
    assert tool._read_rows(io.BytesIO(raw), idx, "unmatched", 1, 5) == rows[1:]
    for cut in (raw[:-2], raw[: raw.index(b"  {") + 5], raw + b"{}"):  # cut short, or more after the end
        assert tool._scan(io.BytesIO(cut)) is None


async def test_a_page_or_a_view_never_parses_the_whole_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bosun.tools import reconcile as tool

    n = 25_000
    bank = "date,reference,amount\n" + "".join(f"2026-11-01,B{i},{i}.00\n" for i in range(1, n + 1))
    root = _project(tmp_path, {"bank.csv": bank, "ledger.csv": "date,reference,amount\n2026-11-01,X,0.50\n"})
    await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
    rel = path.relative_to(root).as_posix()
    assert path.stat().st_size > 2_000_000
    parsed: list[int] = []
    real = json.loads
    monkeypatch.setattr(tool.json, "loads", lambda b, *a, **k: parsed.append(len(b)) or real(b, *a, **k))
    monkeypatch.setattr(tool, "MAX_SHOWN_REPORT", 1)  # (applies only to another layout)
    tool._indexes.clear()
    shown = tool.saved_display(root, rel)
    assert shown is not None and len(shown["unmatched"]) == 200 and shown["truncated"] == {"unmatched": n + 1}
    last = tool.page(root, rel, "unmatched", n, 1)
    assert last is not None and last["rows"][0]["reference"] == "X"
    assert parsed and max(parsed) < 2_000  # a row or a field at a time, never the file


async def test_a_page_follows_the_report_after_a_match_by_hand(tmp_path: Path) -> None:
    from bosun.tools.reconcile import _indexes, page, resolve, revoke

    root = _project(
        tmp_path,
        {
            "bank.csv": "date,reference,amount\n2026-10-31,CHQ 1,40.00\n2026-11-01,B1,1.00\n",
            "ledger.csv": "date,reference,amount\n2026-11-28,INV-6001,40.00\n",
        },
    )
    await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
    rel = path.relative_to(root).as_posix()
    before = page(root, rel, "unmatched", 0)
    assert before is not None and before["total"] == 3 and path in _indexes  # indexed once, kept
    chq, inv = (r["key"] for r in before["rows"] if r["reference"] in ("CHQ 1", "INV-6001"))
    _, record = resolve(root, rel, [chq], [inv], "cheque 1 paid INV-6001")
    after = page(root, rel, "unmatched", 0)
    assert after is not None and [r["reference"] for r in after["rows"]] == ["B1"]  # not the old index
    matches = page(root, rel, "matches", 0)
    assert matches is not None and matches["total"] == 1
    revoke(root, rel, record["id"])
    again = page(root, rel, "unmatched", 0)
    assert again is not None and again["total"] == 3


async def test_a_report_in_another_layout_is_still_read_when_small(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bosun.tools import reconcile as tool

    root = _project(
        tmp_path,
        {"bank.csv": "date,reference,amount\n2026-11-01,B1,1.00\n", "ledger.csv": "date,reference,amount\n"},
    )
    await Reconcile().run(ReconcileInput(left="bank.csv", right="ledger.csv"), tool_ctx(root))
    (path,) = (root / ".bosun" / "reconciliations").glob("*.json")
    rel = path.relative_to(root).as_posix()
    path.write_text(
        json.dumps(json.loads(path.read_text()), indent=1)
    )  # pretty-printed, by hand or an editor
    got = tool.page(root, rel, "unmatched", 0)
    assert got is not None and got["total"] == 1 and got["rows"][0]["reference"] == "B1"
    assert tool.saved_display(root, rel) is not None
    monkeypatch.setattr(tool, "MAX_SHOWN_REPORT", 10)
    assert tool.page(root, rel, "unmatched", 0) is None  # too large to parse whole: not read


# ---------------------------------------------------------------------------- one reference, several rows


def _refs(r: dict[str, Any]) -> list[tuple[str, list[int], list[int]]]:
    return [(m["rule"], [e["row"] for e in m["left"]], [e["row"] for e in m["right"]]) for m in r["matches"]]


def test_a_reference_and_amount_on_several_rows_is_never_paired_by_position() -> None:
    # 2 x 2 on one day: a duplicate on each side cancels out if the rows are paired in file order
    two = "date,reference,amount\n2026-04-01,INV-7,100.00\n2026-04-01,INV-7,100.00"
    r = _run(two, two)
    assert r["matches"] == [] and [x["kind"] for x in r["review"]] == ["duplicate"]
    assert "2 left and 2 right rows" in r["review"][0]["detail"] and r["status"] == "differences"
    # 3 x 2 within the window: still nothing to tell them apart
    three = two + "\n2026-04-02,INV-7,100.00"
    r = _run(three, two)
    assert r["matches"] == [] and len(r["review"][0]["left"]) == 3


def test_a_reference_reused_month_after_month_pairs_by_date() -> None:
    # Rent with the same reference each month: the dates tell the rows apart, one counterpart each.
    left = "date,reference,amount\n2026-01-03,RENT,900.00\n2026-02-03,RENT,900.00\n2026-03-03,RENT,900.00"
    right = "date,reference,amount\n2026-01-01,RENT,900.00\n2026-02-02,RENT,900.00"
    r = _run(left, right)
    assert _refs(r) == [("reference+amount", [2], [2]), ("reference+amount", [3], [3])]
    # March has no booking: the one payment left is reported, as a reference already matched
    assert [x["kind"] for x in r["review"]] == ["duplicate"] and [
        e["row"] for e in r["review"][0]["left"]
    ] == [4]


def test_what_dates_leave_of_a_reused_reference_is_reviewed_never_called_partial() -> None:
    # January pairs by date. The March payment and the February booking are 28 days apart: one late
    # transaction, or two that each miss their counterpart. Their totals agree, so they are no partial payment.
    left = "date,reference,amount\n2026-01-05,RENT,900.00\n2026-03-05,RENT,900.00"
    right = "date,reference,amount\n2026-01-06,RENT,900.00\n2026-02-05,RENT,900.00"
    r = _run(left, right)
    assert _refs(r) == [("reference+amount", [2], [2])]
    rows = [(x["kind"], [e["row"] for e in x["left"]], [e["row"] for e in x["right"]]) for x in r["review"]]
    assert rows == [("duplicate", [3], [3])] and "also on other rows" in r["review"][0]["detail"]


def test_references_that_normalize_alike_are_not_one_transaction() -> None:
    # "INV 12" and "inv-12" compare equal (case, spaces and dashes aside): two rows of one key on the left
    left = "date,reference,amount\n2026-05-01,INV 12,60.00\n2026-05-01,inv-12,60.00"
    right = "date,reference,amount\n2026-05-01,INV12,60.00"
    r = _run(left, right)
    assert r["matches"] == [] and [x["kind"] for x in r["review"]] == ["duplicate"]


def test_a_reversal_is_never_paired_with_one_of_several_postings_by_position() -> None:
    # Posted, reversed, posted again, and nothing on the other side: one posting is left, but whether it is the
    # first or the last can't be told from the file. Nothing is taken; the rows are listed for review.
    ledger = (
        "date,reference,amount\n2026-11-01,INV-1,100.00\n2026-11-02,INV-1,-100.00\n2026-11-03,INV-1,100.00"
    )
    r = _run("date,reference,amount\n2026-11-05,OTHER,5.00", ledger)
    assert not any(m["rule"] == "reversal" for m in r["matches"])
    (item,) = [x for x in r["review"] if x["right"]]
    assert item["kind"] == "ambiguous" and [e["row"] for e in item["right"]] == [2, 3, 4]
    assert "2 rows of 100.00 and 1 of -100.00" in item["detail"]
    # As many reversals as postings still isn't evidence of which reverses which: the four go to review
    twice = ledger + "\n2026-11-04,INV-1,-100.00"
    r = _run("date,reference,amount\n2026-11-05,OTHER,5.00", twice)
    assert _refs(r) == [] and [[e["row"] for e in x["right"]] for x in r["review"]] == [[2, 3, 4, 5]]
    # The bank paid the reference once: its rows net to the bank's, which settles it as a split
    r = _run("date,reference,amount\n2026-11-04,INV-1,100.00", ledger)
    assert _refs(r) == [("split", [2], [2, 3, 4])] and r["status"] == "reconciled"


def test_a_reversal_is_an_entry_and_its_negative_within_the_window() -> None:
    other = "date,reference,amount\n2026-11-05,OTHER,5.00"
    r = _run(other, "date,reference,amount\n2026-11-02,INV-4,60.00\n2026-11-04,INV-4,-60.00")
    assert _refs(r) == [("reversal", [], [2, 3])]
    # A month apart under a reused reference: a refund and a new charge as likely as a reversal
    r = _run(other, "date,reference,amount\n2026-10-02,SUB-1,60.00\n2026-11-02,SUB-1,-60.00")
    assert _refs(r) == []
    (item,) = [x for x in r["review"] if x["right"]]
    assert item["kind"] == "ambiguous" and "dated 31 days apart" in item["detail"]


def test_equal_totals_over_many_rows_on_both_sides_are_no_split() -> None:
    # 100 + 200 against 150 + 150: the sums agree, which says nothing about which rows belong together
    r = _run(
        "date,reference,amount\n2026-06-01,Z,100.00\n2026-06-01,Z,200.00",
        "date,reference,amount\n2026-06-02,Z,150.00\n2026-06-02,Z,150.00",
    )
    assert r["matches"] == [] and [x["kind"] for x in r["review"]] == ["ambiguous"]
    assert "2 left and 2 right rows with equal totals" in r["review"][0]["detail"]
    # Many rows against one is a split either way round
    r = _run(
        "date,reference,amount\n2026-06-01,Y,100.00\n2026-06-01,Y,50.00",
        "date,reference,amount\n2026-06-02,Y,150.00",
    )
    assert _refs(r) == [("split", [2, 3], [2])]


def test_rows_of_one_amount_are_no_split() -> None:
    # Two payments of 120 against two postings of 120 add up, but that proves nothing row by row.
    r = _run(
        "date,reference,amount\n2026-06-01,X,120.00\n2026-06-01,X,120.00",
        "date,reference,amount\n2026-06-02,X,120.00\n2026-06-02,X,120.00",
    )
    assert not any(m["rule"] == "split" for m in r["matches"])
    # A real split still is one: one payment, two invoice lines of different amounts
    r = _run(
        "date,reference,amount\n2026-06-01,Y,150.00",
        "date,reference,amount\n2026-06-01,Y,100.00\n2026-06-01,Y,50.00",
    )
    assert [m["rule"] for m in r["matches"]] == ["split"]
