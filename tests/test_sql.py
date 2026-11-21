import sqlite3
from pathlib import Path

import pytest

from rein.config import Settings, SqlConnection
from rein.core.permissions import Decision, PermissionEngine
from rein.core.session import Session
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.sql import SqlManager, SqlQuery, SqlQueryInput, SqlSchema, SqlSchemaInput, classify_sql


@pytest.fixture
def db(tmp_path: Path) -> Path:
    p = tmp_path / "t.db"
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, team_id INTEGER REFERENCES teams(id));
        CREATE TABLE teams(id INTEGER PRIMARY KEY, title TEXT);
        INSERT INTO teams VALUES (1, 'core'), (2, 'infra');
    """)
    c.executemany(
        "INSERT INTO users(name, team_id) VALUES (?, ?)", [(f"u{i}", 1 + i % 2) for i in range(300)]
    )
    c.commit()
    c.close()
    return p


def _ctx(tmp_path, mgr):
    s = Settings()
    return ToolContext(
        root=tmp_path,
        settings=s,
        session=Session("s", str(tmp_path), "m", 0.0),
        files=FileTracker(),
        services=Services(sql=mgr),
        permissions=PermissionEngine(s, tmp_path, persist=False),
    )


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("SELECT * FROM users", "read"),
        ("with t as (select 1) select * from t", "read"),
        ("WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d", "write"),
        ("INSERT INTO users(name) SELECT name FROM users", "write"),
        ("UPDATE users SET name='x'", "write"),
        ("DROP TABLE users", "ddl"),
        ("CREATE TABLE x(a int)", "ddl"),
        ("PRAGMA table_info(users)", "read"),
        ("PRAGMA journal_mode(WAL)", "write"),
        ("VACUUM", "unknown"),
        ("this is not sql", "unknown"),
    ],
)
def test_classification(sql, kind):
    assert classify_sql(sql, "sqlite")[0] == kind


def test_multiple_statements_counted():
    assert classify_sql("SELECT 1; SELECT 2", "sqlite") == ("read", 2)


def test_read_only_is_enforced_by_the_database_too(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}")}, tmp_path)
    with pytest.raises(Exception, match=r"readonly|read-only|attempt to write"):
        mgr.run_sync("t", "DELETE FROM users", max_rows=5, allow_write=True, timeout_s=5)  # parser bypassed
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM users").fetchone()[0] == 300


async def test_permissions_by_statement_kind(tmp_path, db):
    ro = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}")}, tmp_path)
    rw = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}", read_only=False)}, tmp_path)
    q = SqlQuery()
    assert q.permission(SqlQueryInput(sql="SELECT 1"), _ctx(tmp_path, ro)).decision is Decision.ALLOW
    deny = q.permission(SqlQueryInput(sql="DELETE FROM users"), _ctx(tmp_path, ro))
    assert deny.decision is Decision.DENY and "read-only" in deny.reason
    ask = q.permission(SqlQueryInput(sql="DELETE FROM users WHERE id=1"), _ctx(tmp_path, rw))
    assert ask.decision is Decision.ASK and ask.suggest == "sql_query(t:write)"
    ddl = q.permission(SqlQueryInput(sql="DROP TABLE users"), _ctx(tmp_path, rw))
    assert ddl.decision is Decision.ASK and ddl.warning and ddl.suggest is None
    res = await q.run(SqlQueryInput(sql="DELETE FROM users WHERE id=1"), _ctx(tmp_path, rw))
    assert "1 row(s) affected" in res.content
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM users").fetchone()[0] == 299


async def test_results_are_capped_and_formatted(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url="sqlite:///t.db", max_rows=50)}, tmp_path)  # relative to root
    res = await SqlQuery().run(
        SqlQueryInput(sql="SELECT id, name FROM users ORDER BY id"), _ctx(tmp_path, mgr)
    )
    lines = res.content.splitlines()
    assert lines[0] == "| id | name |" and lines[2] == "| 1 | u0 |"
    assert "50 rows shown; more rows exist" in res.content
    one = await SqlQuery().run(SqlQueryInput(sql="SELECT 1; SELECT 2"), _ctx(tmp_path, mgr))
    assert one.is_error and "exactly one" in one.content


async def test_schema_lists_and_describes(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}", description="test db")}, tmp_path)
    listing = await SqlSchema().run(SqlSchemaInput(), _ctx(tmp_path, mgr))
    assert "users (3 columns, 300 rows)" in listing.content and "test db" in listing.content
    detail = await SqlSchema().run(SqlSchemaInput(tables=["USERS"]), _ctx(tmp_path, mgr))
    assert (
        "id INTEGER PRIMARY KEY" in detail.content and "FOREIGN KEY (team_id) -> teams(id)" in detail.content
    )
    assert "Sample rows" in detail.content


async def test_runaway_query_times_out(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}", timeout_s=0.5)}, tmp_path)
    slow = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"
    res = await SqlQuery().run(SqlQueryInput(sql=slow), _ctx(tmp_path, mgr))
    assert res.is_error and "timeout" in res.content.lower()


async def test_env_expansion_and_unknown_connection(tmp_path, db, monkeypatch):
    monkeypatch.setenv("DB_FILE", str(db))
    mgr = SqlManager({"t": SqlConnection(url="sqlite:///${DB_FILE}")}, tmp_path)
    res = await SqlQuery().run(SqlQueryInput(sql="SELECT COUNT(*) AS n FROM teams"), _ctx(tmp_path, mgr))
    assert "| 2 |" in res.content
    bad = await SqlQuery().run(SqlQueryInput(sql="SELECT 1", connection="nope"), _ctx(tmp_path, mgr))
    assert bad.is_error and "Unknown connection" in bad.content
