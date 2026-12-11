"""Redaction: each detector, its speed on hostile input, and its reach through a whole turn (the model,
the UI and the audit trail)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from rein.core import events as E
from rein.llm.fake import text, tool
from rein.redact import Redactor
from rein.tools.base import FileTracker

from .conftest import (
    Approvals,
    collect,
)

KEY_BODY = ["b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW" + "Q" * 2] * 4


async def test_redaction_covers_model_ui_and_audit(make_runtime: Any, project: Path) -> None:
    (project / "deploy.yaml").write_text(
        "db:\n  user: app\n-----BEGIN OPENSSH PRIVATE KEY-----\n" + "\n".join(KEY_BODY)
        + "\n-----END OPENSSH PRIVATE KEY-----\n"
    )  # fmt: skip
    (project / "logs").mkdir()
    (project / "logs" / "app.log").write_text(
        "2026-12-08T10:00:00Z ERROR login failed password=hunter2hunter2\n"
    )
    gh = "ghp_" + "A" * 36
    script = [
        [
            tool("read_file", path="deploy.yaml", offset=4, limit=3),  # the key body without its BEGIN line
            tool("log_search", path="logs", level="any"),
            tool("bash", command=f'curl -H "Authorization: Bearer {gh}" https://example.invalid'),
        ],
        [text("done")],
    ]
    rt = await make_runtime(script, overrides={"pack": "ops"})
    session = rt.new_session()
    evs = await collect(rt.agent_for(session, approver=Approvals("deny")).run("go"))
    model = json.dumps(session.messages[1:])  # everything after the user's own prompt
    assert KEY_BODY[0] not in model and "hunter2hunter2" not in model
    ui = json.dumps([dataclasses.asdict(e) for e in evs if isinstance(e, E.ToolCallFinished)], default=str)
    assert "hunter2hunter2" not in ui and KEY_BODY[0] not in ui  # previews too
    rows = rt.audit.entries(session_ids=[session.id])
    stored = json.dumps(rows)
    assert gh not in stored and "hunter2hunter2" not in stored  # label and input, not only the result
    assert {r["tool"] for r in rows} == {"read_file", "log_search", "bash"}


async def test_an_interrupted_call_is_still_audited(make_runtime: Any, project: Path) -> None:
    script = [[tool("bash", command="touch ran.txt; sleep 5")], [text("next")]]
    rt = await make_runtime(script, overrides={"pack": "ops"})
    session = rt.new_session()
    task = asyncio.create_task(collect(rt.agent_for(session, approver=Approvals("allow_once")).run("go")))
    for _ in range(100):
        if (project / "ran.txt").exists():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = rt.audit.entries(session_ids=[session.id])
    assert len(rows) == 1 and rows[0]["decision"] == "approved" and rows[0]["is_error"]
    assert rows[0]["summary"] == "interrupted"


PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4"
    b"\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _builtin_packs() -> dict[str, Any]:
    from rein.packs import available_packs

    return available_packs(None, trusted=False)[0]


def test_only_the_software_pack_sends_images() -> None:
    """Images can show what text redaction would remove. A pack that sends them must say why: software
    does (screenshots and diagrams are part of the work, and it redacts only credentials)."""
    assert {n for n, p in _builtin_packs().items() if p.spec.images == "send"} == {"software"}


@pytest.mark.parametrize(
    "pack", sorted(n for n, p in _builtin_packs().items() if p.spec.images == "withhold")
)
async def test_packs_that_withhold_images_do_so_in_results_and_attachments(
    make_runtime: Any, project: Path, pack: str
) -> None:
    from rein.mentions import expand_mentions

    (project / "scan.png").write_bytes(PNG)
    rt = await make_runtime([[tool("read_file", path="scan.png")], [text("ok")]], overrides={"pack": pack})
    session = rt.new_session()
    await collect(rt.agent_for(session, approver=Approvals()).run("look"))
    model = json.dumps(session.messages)
    assert '"type": "image"' not in model and "image withheld" in model
    blocks, notes = expand_mentions(
        "see @scan.png", root=project, cwd=project, settings=rt.settings, files=FileTracker(),
        redactor=rt.attachment_redactor,
    )  # fmt: skip
    assert all(b.get("type") != "image" for b in blocks) and "withholds images" in notes[0].text


def test_cards_are_found_next_to_other_numbers_and_ids_mostly_survive() -> None:
    r = Redactor(["card"])
    for line, kept in [
        ("Card: 4111 1111 1111 1111 12/27", "12/27"),
        ("4111111111111111 123", "123"),
        ("row 3 5500000000000004 MASTERCARD", "row 3"),
        ("qty 2 4111111111111111", "qty 2"),
        ("order-4111111111111111", "order-"),
        ("4111.1111.1111.1111 ok", "ok"),
        ("4111 1111 1111 1111 ok", "ok"),
        ("amex 378282246310005", "amex"),
    ]:
        out, counts = r.text(line)
        assert counts["card"] == 1 and "[redacted:card]" in out and kept in out, (line, out)
    for safe in ("ts=1700000000123", "id 1234567812345670", "uuid 79927398713", "2026-12-08 10:00:00"):
        assert r.text(safe)[0] == safe  # epoch ms, wrong prefix or length: not cards


def test_assignments_redact_values_but_leave_code_alone() -> None:
    r = Redactor(["secrets", "assignments"])
    code = (
        "def __init__(self, token: str, api_key=None):\n"
        "    self.api_key = api_key or os.environ['API_KEY']\n"
        '    password = os.environ.get("DB_PASSWORD")\n'
        "    self.secret = load_secret(path)\n"
        "    if password == other:\n"
        "    password_hash = hashlib.sha256(password.encode())\n"
    )
    assert r.text(code)[0] == code
    for line in (
        "DATABASE_PASSWORD=hunter2hunter2",
        "PGPASSWORD=hunter2x psql",
        "dbPassword=s3cr3tvalue",
        "clientSecret: abcd1234efgh",
        "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        '{"password": "correct horse battery staple"}',
        'mysql --password="hunter2x9"',
        '{"cmd": "mysql --password=\\"hunter2x9\\""}',
    ):
        out = r.text(line)[0]
        assert "hunter2" not in out and "s3cr3t" not in out and "battery" not in out, out
        assert "wJalr" not in out and "abcd1234" not in out, out
    for line, gone in (
        ("postgres://admin:S3cr3tPass@db:5432/app", "S3cr3tPass"),
        ("Authorization: Bearer abcdefghijklmnop1234", "abcdefghijklmnop1234"),
        ("mysql --password hunter2x9 -h db", "hunter2x9"),
        ("sk_live_" + "a1" * 12, "sk_live_"),
    ):
        assert gone not in r.text(line)[0], line


def test_a_private_key_is_redacted_even_when_cut_off() -> None:
    r = Redactor(["secrets"])
    cut = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA" + "x" * 50 + "\n(truncated)"
    assert "MIIEpAIB" not in r.text(cut)[0]
    numbered = "".join(f"{i:>6}\t{line}\n" for i, line in enumerate(KEY_BODY, 4))  # read_file's format
    assert KEY_BODY[0] not in r.text(numbered)[0]


def test_healthcare_patterns_take_common_forms() -> None:
    from rein.packs import resolve_pack

    pack = resolve_pack("healthcare", None, trusted=False)
    assert pack is not None
    r = Redactor(pack.spec.redact, [(p.name, p.regex) for p in pack.spec.redact_patterns])
    for line, gone in (
        ('"dob": "1980-02-03"', "1980-02-03"),
        ("patient_dob,1980-02-03", "1980-02-03"),
        ("Date of Birth - 1980-02-03", "1980-02-03"),
        ("DOB: Feb 3, 1980", "Feb 3, 1980"),
        ("MRN: 1234", "1234"),
        ("+44 20 7946 0958", "7946"),
        ("SSN 078 05 1120", "078 05 1120"),
    ):
        assert gone not in r.text(line)[0], line


HEALTH_COLUMNS = [("mrn", ["mrn", "patient_id"]), ("dob", ["dob"]), ("name", ["name", "patient_name"])]


@pytest.mark.parametrize(
    ("table", "gone", "kept"),
    [
        # CSV with a quoted cell that contains the separator
        (
            'id,mrn,dob\n1,A1234567,1984-03-12\n2,"B76,54321",1990-01-02',
            ["A1234567", "B76,54321", "1990-01-02"],
            ["id,mrn,dob"],
        ),
        # read_file output: numbered lines, a tab after the number, then the CSV
        ("     1\tname,mrn\n     2\tJane Doe,A1234567", ["Jane Doe", "A1234567"], ["     2\t"]),
        # a raw TSV whose first column is a number: not read_file's numbering
        ("id\tmrn\n1\tA1234567\n2\tB7654321", ["A1234567", "B7654321"], ["1\t", "2\t"]),
        # sql_query's Markdown table
        ("| mrn | diagnosis |\n|---|---|\n| A1234567 | asthma |\n(1 row, 0 ms)", ["A1234567"], ["asthma"]),
        # header names: case, spaces and dashes don't matter
        ("Patient Name;Diagnosis\nJane Doe;asthma", ["Jane Doe"], ["asthma"]),
        # a ragged row stays in the table and fails closed; the next row is still covered
        ("mrn,dob\nA1234567,extra,1984-03-12\nB7654321,1990-01-02", ["A1234567", "extra", "B7654321"], []),
    ],
)
def test_table_columns_are_redacted_by_their_header(table: str, gone: list[str], kept: list[str]) -> None:
    out, counts = Redactor(table_columns=HEALTH_COLUMNS).text(table)
    for value in gone:
        assert value not in out, out
    for value in kept:
        assert value in out, out
    assert counts


def test_a_table_ends_at_a_blank_line_and_prose_is_left_alone() -> None:
    text = "mrn,dob\nA1234567,1984-03-12\n\nThe mrn and dob columns, as discussed, matter.\nA1234567 again"
    out, counts = Redactor(table_columns=HEALTH_COLUMNS).text(text)
    assert counts == {"mrn": 1, "dob": 1}
    assert out.endswith("The mrn and dob columns, as discussed, matter.\nA1234567 again")


def test_a_wide_export_keeps_its_column_redaction() -> None:
    # 1,500 columns: a header far longer than the 8,192 characters a pack's own pattern sees at once.
    header = ",".join(f"measurement_{i}" for i in range(1500)) + ",mrn"
    row = ",".join("1.5" for _ in range(1500)) + ",A1234567"
    out, counts = Redactor(table_columns=HEALTH_COLUMNS).text(f"{header}\n{row}\n{row}\n")
    assert len(header) > 8192
    assert "A1234567" not in out and counts == {"mrn": 2}


def test_column_redaction_is_linear_on_hostile_tables() -> None:
    import time

    r = Redactor(table_columns=HEALTH_COLUMNS)
    attacks = [
        "mrn," * 600 + "\n" + ("x," * 600 + "\n") * 300,  # wider than the column limit
        "mrn,dob\n" + ('"' + "a," * 50_000 + "\n") * 4,  # an unterminated quote
        "mrn\tdob\n" + "1\t2\n" * 50_000,  # many rows
        "     1\t" * 40_000,  # line-number prefixes and nothing else
        ("|" * 100_000 + "\n") * 3,
        "mrn," + "a," * 200 + "\n" + ("b," * 200 + "\n") * 2000,  # a wide table, every row checked
        "mrn," + "a," * 200 + "\n" + ("b," * 199 + "\n") * 2000,  # every row ragged: the full split
        "mrn," + "a," * 200 + "\n" + ('"b",' * 200 + "\n") * 2000,  # every row quoted: the full split
        ("mrn," + "a," * 200 + "\n") * 2000,  # every line could be a header
        ("mrn," * 50 + "\nx\n") * 4000,  # every other line is a header
        ("mrn," * 4000 + "\nx\n") * 50,  # ... a very wide one
    ]
    for attack in attacks:
        t0 = time.perf_counter()
        r.text(attack)
        took = time.perf_counter() - t0
        assert took < 1.0, f"{took:.2f}s on {attack[:20]!r}"


@pytest.mark.parametrize(
    "attack",
    [
        "a." * 100_000,
        "a-" * 100_000,
        "svc." * 50_000,
        "x" * 200_000,
        "1 " * 100_000,
        "1-" * 100_000,
        "A1" * 100_000,
        "@" + "a." * 100_000,
        "password" * 25_000,
        "token=" * 30_000,
        ("a" * 63 + "\n") * 3000,
        "-----BEGIN PRIVATE KEY-----" * 5000,
    ],
    ids=lambda a: repr(a[:12]),
)
def test_every_detector_is_linear_on_hostile_input(attack: str) -> None:
    import time

    from rein.redact import KINDS

    for kind in KINDS:
        r = Redactor([kind])
        t0 = time.perf_counter()
        r.text(attack)
        took = time.perf_counter() - t0
        assert took < 1.0, f"{kind} took {took:.2f}s on {len(attack):,} chars"


async def test_a_large_result_is_redacted_off_the_loop_and_in_its_spill_file(
    make_runtime: Any, project: Path
) -> None:
    lines = [f"{i:06d} INFO request ok" for i in range(20_000)]
    lines[12_345] = "ERROR DATABASE_PASSWORD=hunter2hunter2 rejected"
    (project / "big.log").write_text("\n".join(lines) + "\n")
    rt = await make_runtime([[tool("bash", command="cat big.log")], [text("ok")]], overrides={"pack": "ops"})
    session = rt.new_session()
    await collect(rt.agent_for(session, approver=Approvals("allow_once")).run("go"))
    assert "hunter2hunter2" not in json.dumps(session.messages)
    spilled = (
        list((project / ".rein" / "outputs").glob("*")) if (project / ".rein" / "outputs").exists() else []
    )
    assert all("hunter2hunter2" not in f.read_text() for f in spilled)


async def test_audit_reason_and_summary_are_redacted_too(make_runtime: Any, project: Path) -> None:
    odd_path = "DATABASE_PASSWORD=hunter2hunter2.txt"
    rt = await make_runtime([[tool("read_file", path=odd_path)], [text("ok")]], overrides={"pack": "ops"})
    session = rt.new_session()
    evs = await collect(rt.agent_for(session, approver=Approvals()).run("go"))
    assert "hunter2hunter2" not in json.dumps(rt.audit.entries(session_ids=[session.id]))
    finished = [e for e in evs if isinstance(e, E.ToolCallFinished)]
    assert finished and all("hunter2hunter2" not in e.summary for e in finished)


async def test_an_image_kept_while_redacting_is_reported_as_not_redacted(
    make_runtime: Any, project: Path
) -> None:
    from rein.mentions import expand_mentions

    (project / "graph.png").write_bytes(PNG)
    rt = await make_runtime(overrides={"redact": ["secrets"]})  # redaction from config, no pack: images kept
    _, notes = expand_mentions(
        "see @graph.png",
        root=project,
        cwd=project,
        settings=rt.settings,
        files=FileTracker(),
        redactor=rt.attachment_redactor,
    )
    assert notes[0].level == "warn" and "not redacted" in notes[0].text
