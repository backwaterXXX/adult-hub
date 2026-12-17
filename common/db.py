"""Shared PostgreSQL access layer for Adult Hub (psycopg 3)."""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from typing import Any, Iterable, Iterator, Sequence

import psycopg
from psycopg import errors as pg_errors
from psycopg.types.json import set_json_loads

__all__ = [
    "Record", "Connection", "Cursor", "connect", "connection", "database_url",
    "table_exists", "table_names", "table_columns", "pg_backup", "pg_restore",
    "prune_old_backups",
    "restore_test_target_available",
    "Error", "DatabaseError", "OperationalError", "IntegrityError",
    "ProgrammingError", "UndefinedTable", "UndefinedColumn",
]

Error = psycopg.Error
DatabaseError = psycopg.DatabaseError
OperationalError = psycopg.OperationalError
IntegrityError = psycopg.IntegrityError
ProgrammingError = psycopg.ProgrammingError
UndefinedTable = pg_errors.UndefinedTable
UndefinedColumn = pg_errors.UndefinedColumn


def _postgres_database_identity(value: str | None):
    """Return the effective simple host/database identity for a PostgreSQL URI."""
    from urllib.parse import parse_qs, unquote, urlsplit

    if not isinstance(value, str) or not value.strip():
        return None
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"postgres", "postgresql"}:
        return None
    query = parse_qs(parsed.query, keep_blank_values=True)
    # Service/hostaddr options can redirect libpq independently of the URI host;
    # fail closed rather than accidentally treating the primary as a safe target.
    if query.get("service") or query.get("hostaddr"):
        return None
    hosts = query.get("host", [])
    ports = query.get("port", [])
    users = query.get("user", [])
    passwords = query.get("password", [])
    if (len(hosts) > 1 or len(ports) > 1 or len(users) > 1 or len(passwords) > 1
            or (hosts and parsed.hostname) or (ports and parsed.port is not None)
            or (users and parsed.username) or (passwords and parsed.password)
            or any(len(query.get(key, [])) > 1 for key in
                   ("sslmode", "sslrootcert", "sslcert", "sslkey", "target_session_attrs"))):
        return None
    hostname = hosts[0] if hosts else unquote(parsed.hostname) if parsed.hostname else None
    if not hostname or "," in hostname:
        return None

    if hostname.startswith("/"):
        endpoint = ("socket", hostname)
    else:
        port = int(ports[0]) if ports else (parsed.port or 5432)
        if not 1 <= port <= 65535:
            return None
        endpoint = ("tcp", hostname.casefold(), port)

    dbnames = query.get("dbname", [])
    databases = query.get("database", [])
    if len(dbnames) > 1 or len(databases) > 1 or (dbnames and databases):
        return None
    database_values = dbnames or databases
    database = database_values[0] if database_values else unquote(parsed.path.lstrip("/"))
    if not database:
        return None
    return (*endpoint, database)


_RESTORE_TEST_QUERY_KEYS = frozenset({
    "host", "port", "user", "password", "dbname", "database",
    "sslmode", "sslrootcert", "sslcert", "sslkey", "target_session_attrs",
})


def _restore_test_url_is_safe(value: str | None) -> bool:
    """Reject DSN parameters that could redirect libpq away from the checked target."""
    from urllib.parse import parse_qsl, urlsplit
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value.strip())
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
    except ValueError:
        return False
    seen = set()
    for key, raw_value in pairs:
        key_folded = key.casefold()
        if key_folded not in _RESTORE_TEST_QUERY_KEYS:
            return False
        if key_folded in {"dbname", "database"}:
            continue
        if key_folded in seen or not str(raw_value).strip():
            return False
        seen.add(key_folded)
    return True


def restore_test_target_available(restore_admin_db_url: str | None,
                                  primary_db_url: str | None) -> bool:
    """Check a restore-test URI is syntactically usable and distinct from primary.

    This is a configuration check only; database reachability, cluster identity
    and CREATEDB permissions are verified when a restore test job runs. Never
    return URI details to callers.
    """

    try:
        target = _postgres_database_identity(restore_admin_db_url)
        primary = _postgres_database_identity(primary_db_url)
        return bool(target is not None and primary is not None and target != primary
                    and _restore_test_url_is_safe(restore_admin_db_url))
    except (AttributeError, TypeError, ValueError):
        return False


_EPOCH_TIME_COLUMNS = frozenset({
    "performers_checked_at", "performers_audited_at",
    "scene_matched_at", "first_seen", "last_seen", "detected_at",
    "created_at", "updated_at", "backfill_completed_at", "pbc_updated_at",
    "expire_at", "last_accessed", "ended_at", "last_run_at",
})
_JSONB_COLUMNS = frozenset({"performers", "categories", "tags", "aliases"})
_FLOAT_TIME_COLUMNS = frozenset({"expire_at", "last_accessed", "ended_at"})
_NANO_TIME_COLUMNS = frozenset({"performers_audited_at"})


def _build_epoch_patterns():
    """Compile the SQL-rewriting patterns once at import time (H-2: avoid per-call recompilation)."""
    names = "|".join(sorted(map(re.escape, _EPOCH_TIME_COLUMNS), key=len, reverse=True))
    nanos = "|".join(sorted(map(re.escape, _NANO_TIME_COLUMNS), key=len, reverse=True))
    json_names = "|".join(sorted(map(re.escape, _JSONB_COLUMNS), key=len, reverse=True))
    return (
        re.compile(rf"(?i)(\b(?:[\w\"]+\.)?(?:{nanos})\s*=\s*)(%s)"),
        re.compile(rf"(?i)(\b(?:[\w\"]+\.)?(?:{nanos})\s*(?:<=|>=|<>|!=|=|<|>)\s*)(%s)"),
        re.compile(rf"(?i)(\b(?:[\w\"]+\.)?(?:{names})\s*=\s*)(%s)"),
        re.compile(rf"(?i)(\b(?:[\w\"]+\.)?(?:{names})\s*(?:<=|>=|<>|!=|=|<|>)\s*)(%s)"),
        re.compile(rf"(?i)(\b(?:[\w\"]+\.)?(?:{json_names})\s*=\s*)(%s)"),
        re.compile(r"(?i)(THEN\s+)(%s)(\s+ELSE\s+aliases\b)"),
    )


(_RE_NANO_EQ, _RE_NANO_CMP, _RE_EPOCH_EQ, _RE_EPOCH_CMP,
 _RE_JSON_EQ, _RE_JSON_ELSE) = _build_epoch_patterns()


def _split_sql_list(value: str) -> list[str]:
    """Split a SQL expression list without splitting nested expressions."""
    parts: list[str] = []
    start = depth = 0
    quote: str | None = None
    i = 0
    while i < len(value):
        char = value[i]
        if quote:
            if char == quote:
                if i + 1 < len(value) and value[i + 1] == quote:
                    i += 1
                else:
                    quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(value[start:i].strip())
            start = i + 1
        i += 1
    parts.append(value[start:].strip())
    return parts


_TABLE_COLUMNS_CACHE: dict[tuple[str, str, str], list[str]] = {}
"""Column lists for INSERTs without a column list, keyed by (database URL, schema, table).

Only non-empty results are cached, so a table created later in the process is picked up.
Callers that change the schema must call clear_table_columns_cache().
"""


def clear_table_columns_cache() -> None:
    _TABLE_COLUMNS_CACHE.clear()


def _adapt_no_column_insert(sql: str, connection=None) -> str:
    no_columns = re.search(
        r'(?is)(INSERT\s+INTO\s+([\w"]+)(?:\.[\w"]+)?\s+)(VALUES\s*\([^()]*\))', sql
    )
    if no_columns and connection is not None:
        table = no_columns.group(2).split(".")[-1].strip('"')
        schema = getattr(connection, "_column_cache_schema", None)
        if schema is None:
            row = connection.execute("SELECT current_schema()").fetchone()
            schema = str(row[0] or "") if row else ""
            try:
                connection._column_cache_schema = schema
            except Exception:
                pass
        key = (str(getattr(connection, "_url", None) or ""), schema, table)
        columns_cached = _TABLE_COLUMNS_CACHE.get(key)
        if columns_cached is None:
            rows = connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s "
                "ORDER BY ordinal_position",
                (table,),
            ).fetchall()
            columns_cached = [row[0] for row in rows]
            if columns_cached:
                _TABLE_COLUMNS_CACHE[key] = columns_cached
        if columns_cached:
            column_list = ", ".join('"' + col.replace('"', '""') + '"' for col in columns_cached)
            replacement = no_columns.group(1) + "(" + column_list + ") " + no_columns.group(3)
            sql = sql[:no_columns.start()] + replacement + sql[no_columns.end():]
    return sql


def _adapt_insert_value(column: str, value: str) -> str | None:
    """Return the adapted expression for one INSERT value, or None when it stays unchanged."""
    if column in _EPOCH_TIME_COLUMNS:
        epoch = "%s / 1000000000.0" if column in _NANO_TIME_COLUMNS else "%s"
        if value == "%s":
            return f"to_timestamp({epoch})"
        if re.fullmatch(r"-?\d+(?:\.\d+)?", value):
            return (f"to_timestamp({value} / 1000000000.0)"
                    if column in _NANO_TIME_COLUMNS else f"to_timestamp({value})")
        return None
    if column in _JSONB_COLUMNS and value == "%s":
        return "%s::jsonb"
    return None


def _adapt_insert_values(sql: str) -> str:
    insert = re.search(
        r"(?is)(INSERT\s+INTO\s+(?:[\w\"]+\.)?[\w\"]+\s*)"
        r"\(([^()]*)\)\s*VALUES\s*\(([^()]*)\)", sql,
    )
    if insert:
        columns = _split_sql_list(insert.group(2))
        values = _split_sql_list(insert.group(3))
        if len(columns) == len(values):
            changed = False
            for index, (column, value) in enumerate(zip(columns, values)):
                column = column.rsplit(".", 1)[-1].strip().strip('"').lower()
                adapted = _adapt_insert_value(column, value)
                if adapted is not None:
                    values[index] = adapted
                    changed = True
            if changed:
                replacement = (insert.group(1) + "(" + insert.group(2) + ") VALUES ("
                               + ", ".join(values) + ")")
                sql = sql[:insert.start()] + replacement + sql[insert.end():]
    return sql


def _adapt_epoch_comparisons(sql: str) -> str:
    sql = _RE_NANO_EQ.sub(r"\1to_timestamp(\2 / 1000000000.0)", sql)
    sql = _RE_NANO_CMP.sub(r"\1to_timestamp(\2 / 1000000000.0)", sql)
    sql = _RE_EPOCH_EQ.sub(r"\1to_timestamp(\2)", sql)
    sql = _RE_EPOCH_CMP.sub(r"\1to_timestamp(\2)", sql)
    sql = _RE_JSON_EQ.sub(r"\1\2::jsonb", sql)
    sql = _RE_JSON_ELSE.sub(r"\1\2::jsonb\3", sql)
    return sql


@lru_cache(maxsize=4096)
def _rewrite_static_sql(sql: str) -> str:
    """Connection-independent half of the epoch adaptation, memoized.

    The regex passes run on every ``execute()`` and most statements repeat, so
    the pure rewrite (INSERT value lists and epoch comparisons) is cached per
    SQL text. ``_adapt_no_column_insert`` reads live table metadata and stays
    uncached. The bound keeps dynamically assembled statements from growing
    the cache without limit.
    """
    return _adapt_epoch_comparisons(_adapt_insert_values(sql))


def _adapt_epoch_sql(sql: str, connection=None) -> str:
    """Keep the existing epoch-seconds API working with timestamptz columns."""
    sql = _adapt_no_column_insert(sql, connection)
    return _rewrite_static_sql(sql)


def _values_close_index(sql: str, start: int) -> int:
    """Return the index just past the parenthesis closing the VALUES list opened before start."""
    depth = 1
    quote: str | None = None
    value_close = start
    while value_close < len(sql) and depth:
        char = sql[value_close]
        if quote:
            if char == quote:
                if value_close + 1 < len(sql) and sql[value_close + 1] == quote:
                    value_close += 1
                else:
                    quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        value_close += 1
    return value_close


def _normalize_empty_json_lists(sql: str, params: Sequence[Any]) -> tuple[Any, ...]:
    """Map legacy empty TEXT list values to valid empty JSON arrays."""
    values = list(params)
    insert = re.search(
        r"(?is)INSERT\s+INTO\s+(?:[\w\"]+\.)?[\w\"]+\s*"
        r"\(([^()]*)\)\s*VALUES\s*\(", sql,
    )
    if not insert:
        return tuple(values)
    value_open = insert.end() - 1
    value_close = _values_close_index(sql, value_open + 1)
    expressions = _split_sql_list(sql[value_open + 1:value_close - 1])
    offset = sql[:insert.start()].count("%s")
    columns = _split_sql_list(insert.group(1))
    if len(columns) != len(expressions):
        return tuple(values)
    for column, expression in zip(columns, expressions):
        name = column.rsplit(".", 1)[-1].strip().strip('"').lower()
        if name not in _JSONB_COLUMNS:
            offset += expression.count("%s")
            continue
        for _ in range(expression.count("%s")):
            if offset < len(values) and values[offset] == "":
                values[offset] = "[]"
            offset += 1
    return tuple(values)


class Record(tuple):
    """Tuple row with column-name access for query results."""

    def __new__(cls, values: Sequence[Any], columns: Sequence[str]):
        instance = super().__new__(cls, tuple(values))
        instance._columns = list(columns)
        # O(1) name→index map (H-3: replaces O(n) list.index() per access)
        instance._columns_map: dict[str, int] = {name: i for i, name in enumerate(columns)}
        return instance

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._columns_map[key]
            except KeyError:
                raise KeyError(key) from None
        return super().__getitem__(key)

    def keys(self):
        return list(self._columns)

    def __contains__(self, key):
        if isinstance(key, str):
            return key in self._columns_map
        return super().__contains__(key)


def database_url(*, test: bool = False, allow_test_fallback: bool = False) -> str:
    """Return the configured PostgreSQL URL or raise a clear error."""
    from common.config import get_database_url
    return get_database_url(test=test, allow_test_fallback=allow_test_fallback)


def _wrap(row, columns: Sequence[str], row_factory):
    if row is None:
        return None
    values = tuple(
        (value.timestamp() if name.lower() in _FLOAT_TIME_COLUMNS else int(value.timestamp()))
        if isinstance(value, datetime) and name.lower() != "applied_at"
        else value
        for value, name in zip(row, columns)
    )
    return Record(values, columns) if row_factory is Record else values


class Cursor:
    """Small cursor adapter that supports the shared Record row format."""

    def __init__(self, conn: "Connection", raw: psycopg.Cursor):
        self._conn = conn
        self._raw = raw

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> "Cursor":
        sql = _adapt_epoch_sql(sql, self._raw.connection)
        if params is not None:
            params = _normalize_empty_json_lists(sql, params)
        self._raw.execute(sql, tuple(params) if params is not None else None)
        return self

    def executemany(self, sql: str, seq: Iterable[Sequence[Any]]) -> "Cursor":
        # psycopg executemany consumes the sequence lazily (pipelined), so a
        # generator keeps large batches from doubling in memory. The per-item
        # tuple() adaptation stays, evaluated as psycopg pulls each row.
        self._raw.executemany(
            _adapt_epoch_sql(sql, self._raw.connection),
            (tuple(params) for params in seq))
        return self

    def fetchone(self):
        return _wrap(self._raw.fetchone(), self.columns, self._conn._row_factory)

    def fetchall(self):
        return [_wrap(row, self.columns, self._conn._row_factory)
                for row in self._raw.fetchall()]

    def fetchmany(self, size: int = 1):
        return [_wrap(row, self.columns, self._conn._row_factory)
                for row in self._raw.fetchmany(size)]

    @property
    def columns(self) -> list[str]:
        return [column.name for column in self._raw.description or ()]

    @property
    def rowcount(self) -> int:
        return self._raw.rowcount

    @property
    def description(self):
        return self._raw.description

    def close(self) -> None:
        self._raw.close()

    def __iter__(self) -> Iterator:
        while (row := self.fetchone()) is not None:
            yield row


class Connection:
    """Connection facade with explicit commit/rollback context semantics.

    If the server drops the session (for example after a database restart), the next call
    opens a fresh session to the same URL. Work from the lost session was rolled back by the
    server, and callers re-select their pending work, so the wrapper does not replay statements.
    """

    def __init__(self, raw: psycopg.Connection, url: str | None = None,
                 connect_timeout: int = 10):
        self._raw = raw
        self._url = url
        self._connect_timeout = connect_timeout
        self._row_factory: Any = None

    def _ensure_open(self) -> None:
        if self._raw.closed and self._url:
            self._raw = _open_raw(self._url, self._connect_timeout)

    @property
    def row_factory(self):
        return self._row_factory

    @row_factory.setter
    def row_factory(self, value) -> None:
        if value not in (None, Record):
            raise ValueError("row_factory must be None or db.Record")
        self._row_factory = value

    @property
    def in_transaction(self) -> bool:
        return self._raw.info.transaction_status != psycopg.pq.TransactionStatus.IDLE

    @property
    def autocommit(self) -> bool:
        return self._raw.autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._raw.autocommit = bool(value)

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Cursor:
        self._ensure_open()
        idle = not self.in_transaction
        try:
            return Cursor(self, self._raw.cursor()).execute(sql, params)
        except psycopg.OperationalError:
            # psycopg notices a dropped session only when it is used. Retry once on a fresh session,
            # but only outside a transaction: a retry inside one would commit a partial transaction.
            if not idle or not self._raw.closed or not self._url:
                raise
            self._ensure_open()
            return Cursor(self, self._raw.cursor()).execute(sql, params)

    def executemany(self, sql: str, seq: Iterable[Sequence[Any]]) -> Cursor:
        self._ensure_open()
        return Cursor(self, self._raw.cursor()).executemany(sql, seq)

    def cursor(self, name: str | None = None) -> Cursor:
        """Return a cursor adapter; a ``name`` selects a server-side cursor.

        Server-side cursors stream their result in ``fetchmany`` batches, so
        ordered scans of large tables do not have to land in client memory.
        They live inside the current transaction, which a commit or rollback
        ends.
        """
        self._ensure_open()
        raw = self._raw.cursor(name=name) if name else self._raw.cursor()
        return Cursor(self, raw)

    def commit(self) -> None:
        if self._raw.closed:
            # Reopening here would create a new empty transaction and report a
            # success although the original work was rolled back by the server.
            raise psycopg.OperationalError(
                "connection lost before commit; the transaction was not committed")
        self._raw.commit()

    def rollback(self) -> None:
        if self._raw.closed:
            return
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()


def _env_seconds(name: str, default: int) -> int:
    """Return the integer environment override ``name``, or ``default`` when unset/invalid."""
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


_DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS = 15 * 60


def _open_raw(conninfo: str, connect_timeout: int) -> psycopg.Connection:
    raw = psycopg.connect(conninfo, connect_timeout=connect_timeout)
    # Preserve the database layer's long-standing JSON-as-text interface while
    # JSON/JSONB columns are introduced. Callers can continue using json.loads.
    set_json_loads(lambda value: value.decode("utf-8") if isinstance(value, bytes) else value, raw)
    raw.execute("SET TIME ZONE 'UTC'")
    # PostgreSQL plans JIT compilation for any query above jit_above_cost (100k),
    # and these list queries run once per request. Measured on the performer
    # catalog list: 838 ms with JIT against 341 ms without it, all of it
    # compilation. Nothing here is an analytical scan, so turn it off per session.
    raw.execute("SET jit = off")
    # A session parked inside an open transaction holds its snapshot and row
    # locks until it dies, so cap it server-side as leaked-transaction
    # insurance. Long blocking work (pg_dump, ffmpeg, resolver waits) runs with
    # the session idle and committed, which this timeout does not touch.
    idle_txn_seconds = max(0, _env_seconds(
        "DB_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_SECONDS",
        _DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS))
    if idle_txn_seconds:
        raw.execute(f"SET idle_in_transaction_session_timeout = '{idle_txn_seconds}s'")
    # Statement timeout stays off by default: queue jobs legitimately run long
    # single statements (batched deletes, backfills). Opt in per process with
    # DB_STATEMENT_TIMEOUT_SECONDS where every query must stay bounded.
    statement_seconds = max(0, _env_seconds("DB_STATEMENT_TIMEOUT_SECONDS", 0))
    if statement_seconds:
        raw.execute(f"SET statement_timeout = '{statement_seconds}s'")
    raw.commit()
    return raw


def connect(url: str | None = None, *, connect_timeout: int = 10) -> Connection:
    """Open a PostgreSQL connection; the caller owns and closes it."""
    conninfo = (url or "").strip() or database_url()
    if not conninfo.startswith(("postgresql://", "postgres://")):
        raise ValueError("A PostgreSQL connection URL is required")
    return Connection(_open_raw(conninfo, connect_timeout), url=conninfo, connect_timeout=connect_timeout)


@contextmanager
def connection(url: str | None = None, *, connect_timeout: int = 10) -> Iterator[Connection]:
    conn = connect(url, connect_timeout=connect_timeout)
    try:
        yield conn
    finally:
        conn.close()


class PooledConnection(Connection):
    """A catalog connection whose ``close()`` returns it to the shared pool.

    The API process opens one connection per request today; at ~6 ms per connect
    (plus a backend process) that is pure overhead. Callers keep the same
    ``connect``/``close`` shape, and a dropped session still reopens through
    ``Connection._ensure_open``.
    """

    def __init__(self, raw: psycopg.Connection, url: str, pool: "_ConnectionPool",
                 connect_timeout: int = 10):
        super().__init__(raw, url=url, connect_timeout=connect_timeout)
        self._pool = pool
        self._released = False

    def close(self) -> None:
        # A second close (endpoint ``finally`` twice, a context manager plus an
        # explicit call) must not put the same raw session in the pool twice.
        if self._released:
            return
        self._released = True
        self._pool.release(self)


class _ConnectionPool:
    """Keep a handful of idle sessions for the long-running API process."""

    def __init__(self, url: str, *, max_idle: int = 8, connect_timeout: int = 10):
        self._url = url
        self._max_idle = max(1, int(max_idle))
        self._connect_timeout = connect_timeout
        self._idle: list[psycopg.Connection] = []
        self._lock = threading.Lock()

    def acquire(self) -> PooledConnection:
        raw = None
        with self._lock:
            while self._idle:
                candidate = self._idle.pop()
                if not candidate.closed:
                    raw = candidate
                    break
        if raw is None:
            raw = _open_raw(self._url, self._connect_timeout)
        return PooledConnection(raw, self._url, self, self._connect_timeout)

    def release(self, conn: PooledConnection) -> None:
        raw = conn._raw
        try:
            # A request that raised halfway through must not hand a transaction
            # (or a session setting) to the next caller.
            if not raw.closed:
                if raw.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    raw.rollback()
                raw.autocommit = False
        except Exception:
            _close_quietly(raw)
            return
        if raw.closed:
            return
        conn._row_factory = None
        with self._lock:
            if len(self._idle) >= self._max_idle:
                _close_quietly(raw)
                return
            self._idle.append(raw)


def _close_quietly(raw: psycopg.Connection) -> None:
    try:
        raw.close()
    except Exception:
        pass


_POOLS: dict[str, _ConnectionPool] = {}
_POOLS_LOCK = threading.Lock()


def pooled_connect(url: str | None = None, *, max_idle: int = 8,
                   connect_timeout: int = 10) -> Connection:
    """Return a pooled connection; ``close()`` releases it instead of closing."""
    conninfo = (url or "").strip() or database_url()
    if not conninfo.startswith(("postgresql://", "postgres://")):
        raise ValueError("A PostgreSQL connection URL is required")
    with _POOLS_LOCK:
        pool = _POOLS.get(conninfo)
        if pool is None:
            pool = _ConnectionPool(conninfo, max_idle=max_idle, connect_timeout=connect_timeout)
            _POOLS[conninfo] = pool
    return pool.acquire()


def close_pools() -> None:
    """Close every idle pooled session (shutdown and tests)."""
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        with pool._lock:
            idle, pool._idle = pool._idle, []
        for raw in idle:
            _close_quietly(raw)


def table_names(conn: Connection) -> set[str]:
    rows = conn.execute(
        "SELECT tablename FROM pg_catalog.pg_tables "
        "WHERE schemaname = current_schema()"
    ).fetchall()
    return {row[0] for row in rows}


def table_exists(conn: Connection, table: str) -> bool:
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_tables "
        "WHERE schemaname = current_schema() AND tablename = %s)",
        (table,),
    ).fetchone()[0]


def table_columns(conn: Connection, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s "
        "ORDER BY ordinal_position",
        (table,),
    ).fetchall()
    return [row[0] for row in rows]


def generated_table_columns(conn: Connection, table: str) -> set[str]:
    """Return the generated columns of one table, which an INSERT may not set."""
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s "
        "AND is_generated = 'ALWAYS'",
        (table,),
    ).fetchall()
    return {row[0] for row in rows}


def writable_row_dict(conn: Connection, table: str, row, columns: Sequence[str]) -> dict:
    """Map a ``SELECT *`` row onto a dict ready to be written back.

    Duplicate operations snapshot whole rows and later replay them as an INSERT;
    a generated column such as ``videos.bitrate_kbps`` cannot be part of that
    INSERT, so it is dropped here instead of every caller remembering to.
    """
    record = dict(zip(columns, row))
    for name in generated_table_columns(conn, table):
        record.pop(name, None)
    return record


def pg_backup(db_url: str | None = None, backup_dir=None, prefix: str = "adulthub", *, job_id: str | None = None) -> "object":
    """Compatibility wrapper; implementation lives in ``common.backup``."""
    from common.backup import pg_backup as backup
    return backup(db_url, backup_dir, prefix, job_id=job_id)


def prune_old_backups(dest_dir, current_dest=None, keep_days: int | None = None) -> int:
    """Compatibility wrapper; implementation lives in ``common.backup``."""
    from common.backup import prune_old_backups as prune
    return prune(dest_dir, current_dest, keep_days=keep_days)


def pg_restore(dump_path: "object", db_url: str | None = None, *,
               clean: bool = True, run_migrations: bool = True) -> bool:
    """Compatibility wrapper; implementation lives in ``common.backup``."""
    from common.backup import pg_restore as restore
    return restore(dump_path, db_url, clean=clean, run_migrations=run_migrations)


def pg_restore_test(dump_path: "object", restore_admin_db_url: str | None = None, *,
                    primary_db_url: str | None, job_id: str,
                    max_uncompressed_bytes: int = 8 * 1024 * 1024 * 1024,
                    expected_version_token: str | None = None) -> dict:
    """Compatibility wrapper; implementation lives in ``common.backup``."""
    from common.backup import pg_restore_test as restore_test
    return restore_test(
        dump_path,
        restore_admin_db_url,
        primary_db_url=primary_db_url,
        job_id=job_id,
        max_uncompressed_bytes=max_uncompressed_bytes,
        expected_version_token=expected_version_token,
    )
