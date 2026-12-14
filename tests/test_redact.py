"""Redaction: each detector, its speed on hostile input, and its reach through a whole turn (the model,
the UI and the audit trail)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from bosun.core import events as E
from bosun.llm.fake import text, tool
from bosun.redact import Redactor
from bosun.tools.base import FileTracker

from .conftest import Approvals, builtin_packs, collect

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


def test_only_the_software_pack_sends_images() -> None:
    """Images can show what text redaction would remove. A pack that sends them must say why: software
    does (screenshots and diagrams are part of the work, and it redacts only credentials)."""
    assert {n for n, p in builtin_packs().items() if p.spec.images == "send"} == {"software"}


@pytest.mark.parametrize("pack", sorted(n for n, p in builtin_packs().items() if p.spec.images == "withhold"))
async def test_packs_that_withhold_images_do_so_in_results_and_attachments(
    make_runtime: Any, project: Path, pack: str
) -> None:
    from bosun.mentions import expand_mentions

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


@pytest.mark.parametrize(
    "token",
    [
        "glpat-" + "x1Y2z3A4b5C6d7E8f9G0",  # GitLab
        "npm_" + "aB3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z1234",  # npm
        "hf_" + "aB3dEf6hIj9kLm2nOp5qRs8tUv1wXy4zAB",  # Hugging Face
        "SG." + "aB3dEf6hIj9kLm2nOp5qRs" + "." + "aB3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z1234567890a",  # SendGrid
    ],
)
def test_more_token_formats_are_recognized(token: str) -> None:
    out, counts = Redactor(["secrets"]).text(f"deploy log: using {token} for upload\n")
    assert token not in out and counts == {"secrets": 1}, out


async def test_credentials_are_redacted_by_default_without_a_pack(make_runtime: Any, project: Path) -> None:
    token = "ghp_" + "aB3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z1234"
    (project / "ci.log").write_text(f"step 3: git push https://x-access-token:{token}@github.com/o/r\n")
    rt = await make_runtime(overrides={"redact": ["email"]})  # a kind you add never drops the default
    assert rt.pack is None and rt.redactor.names == ["secrets", "email"]
    out, counts = rt.redactor.text((project / "ci.log").read_text())
    assert token not in out and counts
    # code stays readable: what a credential pattern doesn't match is left alone
    code = 'key = os.environ["OPENAI_API_KEY"]  # see https://github.com/anthropics/anthropic-sdk-python'
    assert rt.redactor.text(code) == (code, {})
    off = await make_runtime(overrides={"redact_credentials": False})  # turned off in your config
    assert not off.redactor


def test_a_private_key_is_redacted_even_when_cut_off() -> None:
    r = Redactor(["secrets"])
    cut = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA" + "x" * 50 + "\n(truncated)"
    assert "MIIEpAIB" not in r.text(cut)[0]
    numbered = "".join(f"{i:>6}\t{line}\n" for i, line in enumerate(KEY_BODY, 4))  # read_file's format
    assert KEY_BODY[0] not in r.text(numbered)[0]


def test_healthcare_patterns_take_common_forms() -> None:
    from bosun.packs import resolve_pack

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


FHIR_PATIENT = """{
  "resourceType": "Patient",
  "identifier": [{"system": "urn:mrn", "value": "MRN99887766"}],
  "name": [{"family": "Doe", "given": ["Jane", "Q"]}],
  "birthDate": "1984-03-12",
  "address": [{"line": ["4 Oak Road"], "city": "Springfield", "postalCode": "62704"}],
  "gender": "female"
}"""


@pytest.mark.parametrize(
    ("doc", "gone", "kept"),
    [
        # JSON records, compact or indented, and JSON Lines
        (
            '[{"mrn": "A1234567", "name": "Jane Doe", "dob": "1984-03-12", "diagnosis": "asthma"}]',
            ["A1234567", "Jane Doe", "1984-03-12"],
            ["asthma", '"name"'],
        ),
        (
            '{"patient_name":"Jane Doe","patient_dob":"1984-03-12"}\n{"patient_name":"John Roe"}',
            ["Jane Doe", "1984-03-12", "John Roe"],
            ["patient_name"],
        ),
        ('{"mrn": 12345678, "visits": 3}', ["12345678"], ["3"]),  # a number is a value too
        # FHIR: camelCase keys, names split into family and given, lists of objects read key by key
        (FHIR_PATIENT, ["Doe", "Jane", '"Q"', "1984-03-12", "62704", "Springfield"], ["female", "Patient"]),
        # YAML and key=value files
        (
            "patient:\n  name: Jane Doe  # admitted\n  dob: 1984-03-12\n  ward: 4B\n",
            ["Jane Doe", "1984-03-12"],
            ["ward: 4B", "# admitted"],
        ),
        ("- name: Jane Doe\n- name: John Roe\n", ["Jane Doe", "John Roe"], []),
        ("given: [Jane, Q]\nfamily = Doe\n", ["Jane, Q", "Doe"], []),
        # nothing to redact: other keys, empty and null values, a structure left to its own keys
        (
            '{"diagnosis": "copd", "name": null, "name2": "x", "patient": {"ward": "4B"}}',
            [],
            ["copd", "null", '"x"', "4B"],
        ),
    ],
)
def test_fields_are_redacted_by_their_key(doc: str, gone: list[str], kept: list[str]) -> None:
    from bosun.packs import resolve_pack

    pack = resolve_pack("healthcare", None, trusted=False)
    assert pack is not None
    out, _ = Redactor(table_columns=pack.spec.redact_columns.items()).text(doc)
    for value in gone:
        assert value not in out, out
    for value in kept:
        assert value in out, out


def test_field_redaction_is_linear_on_hostile_input() -> None:
    import time

    r = Redactor(table_columns=HEALTH_COLUMNS)
    attacks = [
        '"name": ' * 50_000,  # keys with no values
        '"name": x' * 40_000,  # a value that never ends, with a key inside it every few characters
        '"name": [' * 40_000,  # lists that never close
        '"name": ["' * 40_000,  # ... with a string that never closes
        '"name": [{' * 40_000,  # structures
        "name: x\n" * 60_000,  # YAML, every line a field
        "- name: " * 40_000,
        '"' * 200_000,
        '"name' * 50_000,  # keys that never close
    ]
    for attack in attacks:
        t0 = time.perf_counter()
        r.text(attack)
        took = time.perf_counter() - t0
        assert took < 1.0, f"{took:.2f}s on {attack[:20]!r}"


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
        # the free-text kinds: names after labels and titles, dates, addresses, postcodes, ages
        "Mr " * 60_000,
        "Patient: Ab " * 15_000,
        "Dr. Ab Cd Ef Gh " * 12_000,
        "Ab, " * 50_000,
        "1 Ab " * 40_000,
        "12 Ab Cd Ef Gh Ij " * 10_000,
        "12/12/" * 30_000,
        "1.1." * 50_000,
        "Jan 1 " * 30_000,
        "1 Jan 1 " * 25_000,
        "IL 1" * 50_000,
        "AB1 1" * 40_000,
        "age 9" * 40_000,
        "99 y" * 50_000,
    ],
    ids=lambda a: repr(a[:12]),
)
def test_every_detector_is_linear_on_hostile_input(attack: str) -> None:
    import time

    from bosun.redact import KINDS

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
        list((project / ".bosun" / "outputs").glob("*")) if (project / ".bosun" / "outputs").exists() else []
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
    from bosun.mentions import expand_mentions

    (project / "graph.png").write_bytes(PNG)

    async def note_for(redact: list[str]) -> Any:
        rt = await make_runtime(overrides={"redact": redact})  # redaction from config, no pack: images kept
        _, notes = expand_mentions(
            "see @graph.png",
            root=project,
            cwd=project,
            settings=rt.settings,
            files=FileTracker(),
            redactor=rt.attachment_redactor,
        )
        return notes[0] if notes else None

    asked = await note_for(["secrets", "email"])  # personal data asked for: the image can't be checked for it
    assert asked.level == "warn" and "not redacted" in asked.text
    default = await note_for(["secrets"])  # the default credential patterns alone: no note on every image
    assert default is None or "not redacted" not in default.text


# ---------------------------------------------------------------------------- free text (healthcare)

NOTE = """DISCHARGE SUMMARY
Patient: Jane Doe    MRN: A1234567
DOB: 03/12/1931. Admitted 2026-11-02, discharged November 5, 2026; seen again on 7.11.2026.
Mrs. Doe is a 95-year-old woman who lives at 4 Oak Road, Flat 2, Springfield, IL 62704 (PO Box 118).
Patient: Presents with shortness of breath. Seen by Dr. Alan Smith. Next of kin: Mary O'Neil.
Age: 92. Follow-up on 12 March 2027 in the clinic at 1200 N. Lake Shore Dr. Postcode SW1A 1AA.
Jane was admitted for asthma; BP 140/90, SpO2 94%, salbutamol 2.5 mg, 3 doses. Python 3.11.12 is unrelated.
A 45-year-old visitor, age 89, was not examined."""

FOUND = [
    "Jane Doe",
    "Mrs. Doe",
    "Alan Smith",
    "O'Neil",
    "03/12/1931",
    "2026-11-02",
    "November 5, 2026",
    "7.11.2026",
    "12 March 2027",
    "4 Oak Road, Flat 2",
    "1200 N. Lake Shore Dr",
    "PO Box 118",
    "62704",
    "SW1A 1AA",
    "95-year-old",
    "Age: 92",
]
KEPT = [
    "Patient: Presents with shortness of breath",  # a sentence, not a name
    "140/90",
    "SpO2 94%",
    "salbutamol 2.5 mg, 3 doses",
    "3.11.12",
    "45-year-old",  # Safe Harbor groups only ages over 89
    "age 89",
    "Springfield",  # a city alone: kept (the street, ZIP and the rest are not)
]


def test_free_text_identifiers_in_a_note_are_redacted() -> None:
    pack = builtin_packs()["healthcare"]
    out, counts = Redactor(pack.spec.redact).text(NOTE)  # in the pack's order: addresses before names
    for value in FOUND:
        assert value not in out, value
    for value in KEPT:
        assert value in out, value
    assert counts == {"name": 4, "date": 5, "address": 3, "zip": 2, "age": 2}


def test_a_name_nothing_marks_is_not_found() -> None:
    # The residual risk the healthcare pack's local-model rule exists for (bosun.residency).
    out, _ = Redactor(["name"]).text("Jane was admitted on Monday; Jane's daughter visited.")
    assert out.count("Jane") == 2


@pytest.mark.parametrize(
    ("text", "kind", "expected"),
    [
        ("Name: Zoë Ångström-Lee", "name", "Name: [redacted:name]"),
        ("Doe, Jane", "name", "Doe, Jane"),  # no label: not a name to a pattern
        # The next label is not part of the name, so its own pattern still sees it.
        ("Patient: Jane Doe, MRN: A123", "name", "Patient: [redacted:name], MRN: A123"),
        ("Patient: Doe, Jane DOB: 1/2/33", "name", "Patient: [redacted:name] DOB: 1/2/33"),
        ("Signed by Dr Ana P. Ruiz", "name", "Signed by Dr [redacted:name]"),
        ("Mother: unknown", "name", "Mother: unknown"),
        ("12/2026", "date", "12/2026"),  # a month and year without a day: kept, as is 3/4 (a ratio)
        ("3/4", "date", "3/4"),
        ("Jun 2026", "date", "[redacted:date]"),
        ("May be discharged", "date", "May be discharged"),
        ("ZIP code: 02139-4307", "zip", "ZIP code: [redacted:zip]"),
        ("room 12345", "zip", "room 12345"),
        ("aged 101,", "age", "aged [redacted:age],"),
        ("a 90 y/o man", "age", "a [redacted:age] y/o man"),
    ],
)
def test_free_text_edge_cases(text: str, kind: str, expected: str) -> None:
    assert Redactor([kind]).text(text)[0] == expected


async def test_each_call_reports_what_it_redacted_by_kind(make_runtime: Any, project: Path) -> None:
    (project / "note.txt").write_text(NOTE)
    rt = await make_runtime(
        [[tool("read_file", path="note.txt")], [text("ok")]], overrides={"pack": "healthcare"}
    )
    events = await collect(rt.agent_for(rt.new_session()).run("summarise"))
    (done,) = [e for e in events if isinstance(e, E.ToolCallFinished)]
    # the free-text kinds, and the pack's own labelled pattern for "MRN: A1234567"
    assert done.redacted == {"name": 4, "date": 5, "address": 3, "zip": 2, "age": 2, "mrn": 1}
    assert "redacted" in done.summary  # the terminal and the audit trail read it from the summary
