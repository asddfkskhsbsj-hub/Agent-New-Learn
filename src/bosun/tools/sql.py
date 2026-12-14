"""SQL tools: sql_schema and sql_query over any SQLAlchemy URL.

Safety is layered, because a parser alone is not a security boundary:

1. sqlglot parses the statement for the connection's dialect and walks the
   *whole tree* (so ``WITH d AS (DELETE ...) SELECT`` counts as a write);
   anything it can't classify is treated as a write.
2. Read-only connections are read-only at the database level too: SQLite opens
   with ``mode=ro`` and ``PRAGMA query_only``; PostgreSQL/MySQL run each
   statement in a READ ONLY transaction.
3. Reads always roll back; writes commit only after the user approved them.
4. One statement per call, a statement timeout, and a row cap.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlglot
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import QueuePool
from sqlglot import exp

from bosun.config import Lookup, SqlConnection, expand_env
from bosun.core.permissions import Decision, PermissionCheck
from bosun.tools.base import Tool, ToolContext, ToolResult, error

_DIALECTS = {
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "sqlite": "sqlite",
    "mssql": "tsql",
    "oracle": "oracle",
    "duckdb": "duckdb",
    "snowflake": "snowflake",
    "bigquery": "bigquery",
    "redshift": "redshift",
    "trino": "trino",
    "clickhouse": "clickhouse",
}
# Backends where run_sync makes a read the database's own business (a read-only transaction, query_only):
# a statement classified as a read runs there without approval. Elsewhere (DuckDB's read_csv('/any/file'),
# side-effecting functions in a SELECT, ...) the classification is all there is, so reads ask too
# (an allow rule `sql_query(<connection>:read)` grants them).
_ENFORCED_READ_ONLY = {"sqlite", "postgresql", "mysql", "mariadb"}


def read_only_enforced(backend: str) -> bool:
    """Whether a read on this backend runs where the database itself refuses writes (see run_sync).
    The one policy for every entry point that runs SQL without asking: sql_query reads, sql_schema."""
    return backend in _ENFORCED_READ_ONLY


_READ_COMMANDS = {"EXPLAIN", "SHOW", "DESCRIBE", "DESC"}
# PRAGMA foo(x) is sometimes a setter (journal_mode(WAL)); only introspection pragmas count as reads.
_READ_PRAGMAS = {
    "table_info",
    "table_xinfo",
    "table_list",
    "index_list",
    "index_info",
    "index_xinfo",
    "foreign_key_list",
    "foreign_key_check",
    "database_list",
    "collation_list",
    "function_list",
    "pragma_list",
    "compile_options",
    "integrity_check",
    "quick_check",
    "module_list",
}
_PRAGMA = re.compile(r"^\s*pragma\s+(?:\w+\.)?(\w+)\s*(=|\()?", re.I)


def _pragma_kind(sql: str) -> str:
    m = _PRAGMA.match(sql)
    if not m:
        return "unknown"
    name, op = m.group(1).lower(), m.group(2)
    if op is None or (name in _READ_PRAGMAS and op == "("):
        return "read"
    return "write"


_WRITE_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Merge)
_DDL_NODES = tuple(
    t
    for t in (getattr(exp, n, None) for n in ("Create", "Drop", "Alter", "TruncateTable", "Grant", "Revoke"))
    if t
)


def classify_sql(sql: str, dialect: str | None) -> tuple[str, int]:
    """Return (kind, statement_count); kind is read | write | ddl | unknown."""
    try:
        statements = [e for e in sqlglot.parse(sql, read=dialect) if e is not None]
    except sqlglot.errors.SqlglotError:
        return "unknown", max(1, sql.count(";"))
    kinds = []
    for e in statements:
        if isinstance(e, _DDL_NODES):
            kinds.append("ddl")
        elif e.find(*_WRITE_NODES) is not None:
            kinds.append("write")
        elif isinstance(e, exp.Query):  # SELECT, UNION, WITH ... SELECT
            kinds.append("read")
        elif isinstance(e, exp.Pragma):
            kinds.append(_pragma_kind(sql) if len(statements) == 1 else "unknown")
        elif isinstance(e, exp.Command):
            kinds.append("read" if str(e.this).upper() in _READ_COMMANDS else "unknown")
        elif type(e).__name__ in ("Describe", "Show"):
            kinds.append("read")
        else:
            kinds.append("unknown")
    if not kinds:
        return "unknown", 0
    for k in ("ddl", "write", "unknown"):
        if k in kinds:
            return k, len(kinds)
    return "read", len(kinds)


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    truncated: bool
    rowcount: int
    elapsed_ms: int


class SqlManager:
    def __init__(
        self, connections: dict[str, SqlConnection], root: Path, *, lookup: Lookup | None = None
    ) -> None:
        self.connections = connections
        self.root = root
        self.lookup = lookup  # ${VAR} resolution in URLs (environment, then .env files)
        self._engines: dict[str, Engine] = {}
        self._lock = threading.Lock()

    def names(self) -> list[str]:
        return sorted(self.connections)

    def default(self) -> str | None:
        return self.names()[0] if len(self.connections) == 1 else None

    def config(self, name: str | None) -> tuple[str, SqlConnection]:
        chosen = name or self.default()
        if not chosen or chosen not in self.connections:
            raise KeyError(f"Unknown connection {chosen!r}. Available: {', '.join(self.names()) or '(none)'}")
        return chosen, self.connections[chosen]

    def backend(self, name: str) -> str:
        return make_url(self._url(self.connections[name])).get_backend_name()

    def dialect(self, name: str) -> str | None:
        return _DIALECTS.get(self.backend(name))

    def _url(self, conn: SqlConnection) -> str:
        url = expand_env(conn.url, self.lookup)
        u = make_url(url)
        if (
            u.get_backend_name() == "sqlite"
            and u.database
            and u.database != ":memory:"
            and not u.database.startswith("file:")
        ):
            path = Path(u.database).expanduser()
            if not path.is_absolute():
                path = (self.root / path).resolve()
            u = u.set(database=str(path))
            url = u.render_as_string(hide_password=False)
        return url

    def engine(self, name: str) -> Engine:
        with self._lock:
            if name in self._engines:
                return self._engines[name]
            conn = self.connections[name]
            url = self._url(conn)
            u = make_url(url)
            kwargs: dict[str, Any] = {"pool_pre_ping": True}
            if u.get_backend_name() == "sqlite":
                kwargs["connect_args"] = {"check_same_thread": False}
                if (
                    conn.read_only
                    and u.database
                    and u.database != ":memory:"
                    and not u.database.startswith("file:")
                ):
                    db = Path(u.database)
                    if not db.exists():
                        raise FileNotFoundError(f"SQLite database not found: {u.database}")
                    # Path.as_uri() percent-encodes ? # % and spaces and handles drive letters,
                    # which naive "file:{path}" concatenation gets wrong. No resolve(): on Windows it
                    # turns a mapped drive into a UNC path; UNC paths get SQLite's file://// form.
                    uri = db.absolute().as_uri()
                    if not uri.startswith("file:///"):
                        uri = "file:////" + uri.removeprefix("file://")
                    uri += "?mode=ro"
                    kwargs["creator"] = lambda: sqlite3.connect(uri, uri=True, check_same_thread=False)
                    kwargs["poolclass"] = QueuePool
                    kwargs.pop("connect_args")
                    url = "sqlite://"
            eng = create_engine(url, **kwargs)
            if eng.dialect.name == "sqlite" and conn.read_only:

                @event.listens_for(eng, "connect")
                def _ro(dbapi_conn: Any, _rec: Any) -> None:
                    dbapi_conn.execute("PRAGMA query_only = ON")

            self._engines[name] = eng
            return eng

    def describe(self) -> list[str]:
        out = []
        for n in self.names():
            c = self.connections[n]
            try:
                backend = self.backend(n)
            except Exception:  # bad URL: report, don't crash startup
                backend = "invalid url"
            ro = "read-only" if c.read_only else "read-write"
            out.append(f"- {n} ({backend}, {ro}){': ' + c.description if c.description else ''}")
        return out

    # ------------------------------------------------------------------ queries

    def run_sync(
        self, name: str, sql: str, *, max_rows: int, allow_write: bool, timeout_s: float
    ) -> QueryResult:
        eng = self.engine(name)
        backend = eng.dialect.name
        read_only = not allow_write
        t0 = time.monotonic()
        with eng.connect() as conn:
            dbapi = conn.connection.dbapi_connection
            deadline = t0 + timeout_s
            if backend == "sqlite" and dbapi is not None:
                dbapi.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
            elif backend == "postgresql":
                conn.exec_driver_sql(f"SET statement_timeout = {int(timeout_s * 1000)}")
                if read_only:
                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            elif backend in ("mysql", "mariadb"):
                conn.exec_driver_sql(f"SET SESSION max_execution_time = {int(timeout_s * 1000)}")
                if read_only:
                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            try:
                result = conn.exec_driver_sql(sql)
                if result.returns_rows:
                    cols = list(result.keys())
                    rows = [tuple(r) for r in result.fetchmany(max_rows + 1)]
                    truncated = len(rows) > max_rows
                    rows = rows[:max_rows]
                    rowcount = len(rows)
                else:
                    cols, rows, truncated, rowcount = [], [], False, result.rowcount
                if allow_write:
                    conn.commit()
                else:
                    conn.rollback()
            finally:
                if backend == "sqlite" and dbapi is not None:
                    dbapi.set_progress_handler(None, 0)
        return QueryResult(cols, rows, truncated, rowcount, int((time.monotonic() - t0) * 1000))

    def schema_sync(self, name: str, tables: list[str] | None) -> str:
        eng = self.engine(name)
        insp = inspect(eng)
        all_tables = insp.get_table_names()
        views = insp.get_view_names()
        cfg = self.connections[name]
        header = f'Connection "{name}" ({eng.dialect.name}, {"read-only" if cfg.read_only else "read-write"})'
        if cfg.description:
            header += f": {cfg.description}"
        if not tables:
            lines = [header, f"Tables ({len(all_tables)}):"]
            for t in all_tables:
                cols = insp.get_columns(t)
                count = self._count(eng, t) if eng.dialect.name in ("sqlite", "duckdb") else None
                lines.append(f"- {t} ({len(cols)} columns{f', {count:,} rows' if count is not None else ''})")
            if views:
                lines.append(f"Views ({len(views)}): {', '.join(views)}")
            lines.append("Call sql_schema with tables=[...] for columns, keys, indexes and sample rows.")
            return "\n".join(lines)
        known = {t.lower(): t for t in [*all_tables, *views]}
        out = [header]
        for req in tables:
            found = known.get(req.lower())
            if found is None:
                out.append(f"\nTable {req!r} not found. Known: {', '.join(all_tables[:50])}")
                continue
            t = found
            pk = set(insp.get_pk_constraint(t).get("constrained_columns") or [])
            out.append(f"\nTable {t}:")
            for c in insp.get_columns(t):
                flags = [
                    f
                    for f, on in (("PRIMARY KEY", c["name"] in pk), ("NOT NULL", not c.get("nullable", True)))
                    if on
                ]
                default = f" DEFAULT {c['default']}" if c.get("default") is not None else ""
                out.append(f"  {c['name']} {c['type']}{' ' + ' '.join(flags) if flags else ''}{default}")
            for fk in insp.get_foreign_keys(t):
                out.append(
                    f"  FOREIGN KEY ({', '.join(fk['constrained_columns'])}) -> "
                    f"{fk['referred_table']}({', '.join(fk['referred_columns'])})"
                )
            for ix in insp.get_indexes(t):
                out.append(
                    f"  INDEX {ix['name']} ({', '.join(str(c) for c in ix['column_names'])}){' UNIQUE' if ix.get('unique') else ''}"
                )
            if t not in all_tables and not read_only_enforced(eng.dialect.name):
                # A view runs its defining query: on this backend that may read files (DuckDB's
                # read_csv) or call side-effecting functions, and nothing in the database prevents it.
                out.append(
                    "  (no sample rows for a view on this backend: query it with sql_query, which asks first)"
                )
                continue
            try:
                q = eng.dialect.identifier_preparer.quote(t)
                sample = self.run_sync(
                    name, f"SELECT * FROM {q} LIMIT 3", max_rows=3, allow_write=False, timeout_s=10
                )
                if sample.rows:
                    out.append("  Sample rows:\n" + _indent(format_table(sample.columns, sample.rows), "  "))
            except Exception as e:  # sampling is best-effort (permissions, exotic types)
                out.append(f"  (sample rows unavailable: {type(e).__name__})")
        return "\n".join(out)

    def _count(self, eng: Engine, table: str) -> int | None:
        try:
            q = eng.dialect.identifier_preparer.quote(table)
            with eng.connect() as conn:
                return int(conn.exec_driver_sql(f"SELECT COUNT(*) FROM {q}").scalar() or 0)
        except Exception:
            return None

    def close(self) -> None:
        for eng in self._engines.values():
            eng.dispose()


def _cell(v: Any, width: int = 120) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(v))} bytes>"
    if isinstance(v, float):
        s = f"{v:.6g}"
    elif isinstance(v, (decimal.Decimal, dt.date, dt.datetime, dt.time)):
        s = str(v)
    else:
        s = str(v)
    s = s.replace("\n", "⏎").replace("|", "\\|")
    return s if len(s) <= width else s[: width - 1] + "…"


def format_table(columns: list[str], rows: list[tuple[Any, ...]]) -> str:
    head = "| " + " | ".join(_cell(c, 60) for c in columns) + " |"
    sep = "|" + "|".join("---" for _ in columns) + "|"
    body = ["| " + " | ".join(_cell(v) for v in r) + " |" for r in rows]
    return "\n".join([head, sep, *body])


def _indent(s: str, pad: str) -> str:
    return "\n".join(pad + ln for ln in s.splitlines())


class SqlSchemaInput(BaseModel):
    connection: str | None = Field(
        None, description="Connection name (optional when only one is configured)."
    )
    tables: list[str] | None = Field(
        None, description="Tables to describe in detail; omit to list all tables."
    )


class SqlSchema(Tool):
    name = "sql_schema"
    description = (
        "Inspect a configured SQL database: without `tables`, list its tables and views; with `tables`, show "
        "their columns, types, keys, indexes and a few sample rows. Always call this before writing a query "
        "against tables you haven't inspected."
    )
    Input = SqlSchemaInput
    read_only = True

    def label(self, args: SqlSchemaInput) -> str:
        return f"sql_schema({args.connection or ''}{': ' + ', '.join(args.tables) if args.tables else ''})"

    async def run(self, args: SqlSchemaInput, ctx: ToolContext) -> ToolResult:
        mgr: SqlManager | None = ctx.services.sql
        if mgr is None:
            return error("No SQL connections are configured (see [sql.connections] in the config).")
        try:
            name, _ = mgr.config(args.connection)
            text = await asyncio.to_thread(mgr.schema_sync, name, args.tables)
        except Exception as e:
            return error(f"{type(e).__name__}: {e}")
        n = len(args.tables) if args.tables else text.count("\n- ")
        return ToolResult(
            text,
            summary=f"Described {n} table{'s' if n != 1 else ''}" if args.tables else f"Listed {n} tables",
        )


class SqlQueryInput(BaseModel):
    sql: str = Field(description="One SQL statement in the connection's dialect.")
    connection: str | None = Field(
        None, description="Connection name (optional when only one is configured)."
    )
    max_rows: int | None = Field(None, description="Row cap for results (default from config, max 1000).")


class SqlQuery(Tool):
    name = "sql_query"
    description = (
        "Run one SQL statement on a configured database and return the result as a table. Read-only statements "
        "run directly; INSERT/UPDATE/DELETE/DDL need a writable connection and the user's approval. Aggregate in "
        "SQL rather than fetching many rows; check the schema first with sql_schema."
    )
    Input = SqlQueryInput
    rule_kind = "literal"

    @property
    def concurrency_safe(self) -> bool:
        return True

    def call_is_concurrency_safe(self, raw_input: Any) -> bool:
        # Reads may run in parallel; a write must run alone, in the order the model issued it.
        sql = raw_input.get("sql") if isinstance(raw_input, dict) else None
        return isinstance(sql, str) and classify_sql(sql, None)[0] == "read"

    def _kind(self, args: SqlQueryInput, ctx: ToolContext) -> tuple[str, str, SqlConnection] | str:
        mgr: SqlManager | None = ctx.services.sql
        if mgr is None:
            return "No SQL connections are configured."
        try:
            name, conn = mgr.config(args.connection)
            dialect = mgr.dialect(name)
        except Exception as e:
            return str(e)
        kind, count = classify_sql(args.sql, dialect)
        if count > 1:
            return "Run exactly one SQL statement per call."
        return kind, name, conn

    def permission(self, args: SqlQueryInput, ctx: ToolContext) -> PermissionCheck:
        k = self._kind(args, ctx)
        if isinstance(k, str):
            return PermissionCheck(Decision.ALLOW)  # run() reports the problem
        kind, name, conn = k
        if kind == "read":
            mgr = ctx.services.sql
            try:
                backend = mgr.backend(name) if mgr is not None else ""
            except Exception:
                backend = ""
            if read_only_enforced(backend):
                return PermissionCheck(Decision.ALLOW, subjects=[f"{name}:read"], read_only=True)
            return PermissionCheck(
                Decision.ASK,
                subjects=[f"{name}:read"],
                title=f"SQL read on {name}",
                detail=args.sql,
                suggest=f"sql_query({name}:read)",
                read_only=True,  # (still a read: plan mode and sub-agents may run it once approved)
            )
        if conn.read_only:
            return PermissionCheck(
                Decision.DENY,
                reason=f'Connection "{name}" is read-only, and this statement is classified as {kind}. '
                "Only SELECT-style statements are allowed. (A writable connection needs read_only = false.)",
            )
        warning = (
            "Schema change (DDL)."
            if kind == "ddl"
            else ("Statement type not recognized; treating it as a write." if kind == "unknown" else None)
        )
        return PermissionCheck(
            Decision.ASK,
            subjects=[f"{name}:{kind}"],
            title=f"SQL {kind} on {name}",
            detail=args.sql,
            warning=warning,
            suggest=f"sql_query({name}:write)" if kind == "write" else None,
        )

    def label(self, args: SqlQueryInput) -> str:
        s = " ".join(args.sql.split())
        return f"sql_query({s[:90] + '…' if len(s) > 90 else s})"

    async def run(self, args: SqlQueryInput, ctx: ToolContext) -> ToolResult:
        k = self._kind(args, ctx)
        if isinstance(k, str):
            return error(k)
        kind, name, conn = k
        mgr: SqlManager = ctx.services.sql
        max_rows = min(args.max_rows or conn.max_rows, 1000)
        try:
            res = await asyncio.wait_for(
                asyncio.to_thread(
                    mgr.run_sync,
                    name,
                    args.sql,
                    max_rows=max_rows,
                    allow_write=kind != "read",
                    timeout_s=conn.timeout_s,
                ),
                timeout=conn.timeout_s + 10,
            )
        except TimeoutError:
            return error(f"Query exceeded the {conn.timeout_s:.0f}s timeout.")
        except Exception as e:
            msg = str(getattr(e, "orig", None) or e).strip()
            if "interrupted" in msg.lower():
                msg = f"Query exceeded the {conn.timeout_s:.0f}s timeout and was interrupted."
            return error(f"SQL error: {msg[:1500]}", summary="SQL error")
        if not res.columns:
            return ToolResult(
                f"Statement executed: {res.rowcount} row(s) affected ({res.elapsed_ms} ms).",
                summary=f"{res.rowcount} rows affected",
            )
        note = (
            f"\n({len(res.rows)} rows shown; more rows exist - refine the query or aggregate)"
            if res.truncated
            else f"\n({len(res.rows)} row{'s' if len(res.rows) != 1 else ''}, {res.elapsed_ms} ms)"
        )
        table = format_table(res.columns, res.rows) if res.rows else "(no rows)"
        return ToolResult(
            table + note,
            summary=f"{len(res.rows)}{'+' if res.truncated else ''} rows · {res.elapsed_ms} ms",
            preview="\n".join(table.splitlines()[:6]),
        )
