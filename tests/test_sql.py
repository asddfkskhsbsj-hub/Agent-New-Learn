"""The SQL tools: statement classification, read-only enforcement, schema and limits."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from bosun.config import Settings, SqlConnection
from bosun.core.permissions import Decision, PermissionEngine
from bosun.tools.sql import SqlManager, SqlQuery, SqlQueryInput, SqlSchema, SqlSchemaInput, classify_sql

from .conftest import (
    tool_ctx,
)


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
    assert q.permission(SqlQueryInput(sql="SELECT 1"), tool_ctx(tmp_path, sql=ro)).decision is Decision.ALLOW
    deny = q.permission(SqlQueryInput(sql="DELETE FROM users"), tool_ctx(tmp_path, sql=ro))
    assert deny.decision is Decision.DENY and "read-only" in deny.reason
    ask = q.permission(SqlQueryInput(sql="DELETE FROM users WHERE id=1"), tool_ctx(tmp_path, sql=rw))
    assert ask.decision is Decision.ASK and ask.suggest == "sql_query(t:write)"
    ddl = q.permission(SqlQueryInput(sql="DROP TABLE users"), tool_ctx(tmp_path, sql=rw))
    assert ddl.decision is Decision.ASK and ddl.warning and ddl.suggest is None
    res = await q.run(SqlQueryInput(sql="DELETE FROM users WHERE id=1"), tool_ctx(tmp_path, sql=rw))
    assert "1 row(s) affected" in res.content
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM users").fetchone()[0] == 299


async def test_results_are_capped_and_formatted(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url="sqlite:///t.db", max_rows=50)}, tmp_path)  # relative to root
    res = await SqlQuery().run(
        SqlQueryInput(sql="SELECT id, name FROM users ORDER BY id"), tool_ctx(tmp_path, sql=mgr)
    )
    lines = res.content.splitlines()
    assert lines[0] == "| id | name |" and lines[2] == "| 1 | u0 |"
    assert "50 rows shown; more rows exist" in res.content
    one = await SqlQuery().run(SqlQueryInput(sql="SELECT 1; SELECT 2"), tool_ctx(tmp_path, sql=mgr))
    assert one.is_error and "exactly one" in one.content


async def test_schema_lists_and_describes(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}", description="test db")}, tmp_path)
    listing = await SqlSchema().run(SqlSchemaInput(), tool_ctx(tmp_path, sql=mgr))
    assert "users (3 columns, 300 rows)" in listing.content and "test db" in listing.content
    detail = await SqlSchema().run(SqlSchemaInput(tables=["USERS"]), tool_ctx(tmp_path, sql=mgr))
    assert (
        "id INTEGER PRIMARY KEY" in detail.content and "FOREIGN KEY (team_id) -> teams(id)" in detail.content
    )
    assert "Sample rows" in detail.content


async def test_runaway_query_times_out(tmp_path, db):
    mgr = SqlManager({"t": SqlConnection(url=f"sqlite:///{db}", timeout_s=0.5)}, tmp_path)
    slow = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"
    res = await SqlQuery().run(SqlQueryInput(sql=slow), tool_ctx(tmp_path, sql=mgr))
    assert res.is_error and "timeout" in res.content.lower()


async def test_env_expansion_and_unknown_connection(tmp_path, db, monkeypatch):
    monkeypatch.setenv("DB_FILE", str(db))
    mgr = SqlManager({"t": SqlConnection(url="sqlite:///${DB_FILE}")}, tmp_path)
    res = await SqlQuery().run(
        SqlQueryInput(sql="SELECT COUNT(*) AS n FROM teams"), tool_ctx(tmp_path, sql=mgr)
    )
    assert "| 2 |" in res.content
    bad = await SqlQuery().run(SqlQueryInput(sql="SELECT 1", connection="nope"), tool_ctx(tmp_path, sql=mgr))
    assert bad.is_error and "Unknown connection" in bad.content


def test_sql_writes_never_run_in_parallel():
    q = SqlQuery()
    assert q.call_is_concurrency_safe({"sql": "SELECT 1"})
    assert not q.call_is_concurrency_safe({"sql": "UPDATE t SET x = 1"})
    assert not q.call_is_concurrency_safe({"sql": "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"})
    assert not q.call_is_concurrency_safe({})


def test_readonly_sqlite_path_with_special_characters(tmp_path: Path) -> None:
    from bosun.config import SqlConnection
    from bosun.tools.sql import SqlManager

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


def test_reads_ask_on_backends_without_database_enforced_read_only(tmp_path: Path) -> None:
    from bosun.tools.sql import SqlManager, SqlQuery, SqlQueryInput

    s = Settings()
    eng = PermissionEngine(s, tmp_path, persist=False)
    mgr = SqlManager(
        {
            "lite": SqlConnection(url=f"sqlite:///{tmp_path / 'x.db'}"),
            "duck": SqlConnection(url="duckdb:///analytics.duckdb"),
        },
        tmp_path,
    )
    ctx = tool_ctx(tmp_path, s, engine=eng, sql=mgr)
    q = SqlQuery()
    lite = eng.evaluate(q, SqlQueryInput(connection="lite", sql="SELECT 1"), ctx)
    assert lite.decision is Decision.ALLOW
    duck = eng.evaluate(q, SqlQueryInput(connection="duck", sql="SELECT * FROM read_csv('/etc/passwd')"), ctx)
    assert duck.decision is Decision.ASK and duck.suggest == "sql_query(duck:read)"
    s.permissions.allow = ["sql_query(duck:read)"]
    eng2 = PermissionEngine(s, tmp_path, persist=False)
    assert eng2.evaluate(q, SqlQueryInput(connection="duck", sql="SELECT 1"), ctx).decision is Decision.ALLOW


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
    from bosun.tools import sql as sqlmod
    from bosun.tools.sql import SqlManager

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
    from bosun.tools.sql import read_only_enforced

    for b in ("sqlite", "postgresql", "mysql", "mariadb"):
        assert read_only_enforced(b)
    for b in ("duckdb", "mssql", "oracle", "snowflake", "bigquery", "redshift", "trino", "clickhouse"):
        assert not read_only_enforced(b)
