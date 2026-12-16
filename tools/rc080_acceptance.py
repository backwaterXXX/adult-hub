"""Acceptance checks for the 0.8.0 release candidate: migrations and search cost.

Two questions this answers, on a disposable PostgreSQL 17 instance, without touching
production and without downloading a single byte of media:

``migrations``
    Does a database created from nothing end up with the same schema as one that was
    created by ``main`` and then upgraded through 0045-0047? Is the migrator
    repeatable, does it survive an interrupted step, is ``pg_trgm`` present, and can a
    dump of the result be restored?

``search``
    Do the real catalog queries of this branch - browse, title search, the search of
    films without a title, Discover cold and warm, Similar - use the three trigram
    indexes from 0047, on 30 000 and 100 000 films with the owner's distribution
    (47% of the library in one channel, about half the films without cast)? What does
    the index cost in time, disk and write blocking?

Usage::

    python tools/rc080_acceptance.py migrations --base-url <admin url> --main-tree <path>
    python tools/rc080_acceptance.py search --base-url <admin url> --rows 30000 100000

``--base-url`` must point at a ``postgres`` maintenance database on a disposable
server; the tool creates and drops its own databases there. Everything it prints is
meant to be pasted into the release report.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common import db  # noqa: E402
from common.migrations import (  # noqa: E402
    APPLICATION_TABLES,
    apply_migrations,
    get_migration_status,
)

TRIGRAM_INDEXES = (
    ("idx_videos_source_text_trgm", "source_text"),
    ("idx_videos_source_filename_trgm", "source_filename"),
    ("idx_videos_channel_name_trgm", "channel_name"),
)
CONTAINER = "adult-hub-test-pg"
DB_USER = "test"


# --------------------------------------------------------------------------- #
# Database plumbing
# --------------------------------------------------------------------------- #


def admin_connection(base_url: str):
    conn = db.connect(base_url)
    conn.autocommit = True
    conn.execute("SET statement_timeout = '120s'")
    return conn


def url_for(base_url: str, name: str) -> str:
    return base_url.rsplit("/", 1)[0] + "/" + name


def create_database(base_url: str, name: str) -> str:
    conn = admin_connection(base_url)
    try:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        conn.close()
    return url_for(base_url, name)


def drop_database(base_url: str, name: str) -> None:
    """Drop a throwaway database; a slow checkpoint is reported, never fatal."""
    try:
        conn = admin_connection(base_url)
        try:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            conn.close()
    except Exception as error:  # cleanup must never mask the results above
        print(f"could not drop {name} yet ({type(error).__name__}: {error}); remove it later")


def schema_snapshot(url: str) -> dict[str, Any]:
    """Columns, indexes, constraints, triggers and functions of the public schema."""
    conn = db.connect(url)
    try:
        return {
            "columns": conn.execute(
                "SELECT table_name, column_name, data_type, is_nullable,"
                " coalesce(column_default, '') FROM information_schema.columns"
                " WHERE table_schema = 'public' ORDER BY table_name, column_name").fetchall(),
            "indexes": conn.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
                " ORDER BY indexname").fetchall(),
            "constraints": conn.execute(
                "SELECT conrelid::regclass::text, conname, contype, pg_get_constraintdef(oid)"
                " FROM pg_constraint WHERE connamespace = 'public'::regnamespace"
                " ORDER BY 1, 2").fetchall(),
            "triggers": conn.execute(
                "SELECT event_object_table, trigger_name, action_timing, event_manipulation"
                " FROM information_schema.triggers WHERE trigger_schema = 'public'"
                " ORDER BY 1, 2, 3, 4").fetchall(),
            "functions": conn.execute(
                "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p"
                " JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'"
                " ORDER BY 1").fetchall(),
        }
    finally:
        conn.close()


def compare_snapshots(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    differences: list[str] = []
    for part in ("columns", "indexes", "constraints", "triggers", "functions"):
        left_rows = [tuple(row) for row in left[part]]
        right_rows = [tuple(row) for row in right[part]]
        if left_rows == right_rows:
            continue
        only_left = [row for row in left_rows if row not in right_rows]
        only_right = [row for row in right_rows if row not in left_rows]
        for row in only_left[:10]:
            differences.append(f"{part}: only in the fresh database: {row}")
        for row in only_right[:10]:
            differences.append(f"{part}: only in the upgraded database: {row}")
        if not only_left and not only_right:
            differences.append(f"{part}: the same rows in a different order")
    return differences


def server_version(base_url: str) -> str:
    conn = db.connect(base_url)
    try:
        return str(conn.execute("SHOW server_version").fetchone()[0])
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Migrations: from nothing, and from the schema main shipped
# --------------------------------------------------------------------------- #


def build_main_schema(url: str, main_tree: Path) -> None:
    """Build the schema exactly as ``main`` creates it, using main's own code."""
    script = ("from common.migrations import apply_migrations;"
              f" apply_migrations({url!r})")
    env = {**os.environ, "PYTHONPATH": str(main_tree)}
    result = subprocess.run([sys.executable, "-c", script], cwd=str(main_tree), env=env,
                            capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise RuntimeError(f"main's migrator failed: {result.stderr[-2000:]}")


def section_migrations(args: argparse.Namespace) -> int:
    base = args.base_url
    main_tree = Path(args.main_tree)
    print(f"# Migrations, PostgreSQL {server_version(base)}")

    fresh = create_database(base, "rc080_fresh")
    applied = apply_migrations(fresh)
    status = get_migration_status(fresh)
    print(f"fresh database: applied {len(applied)} migrations, current version "
          f"{status.current_version}, pending {len(status.pending)}")
    fresh_snapshot = schema_snapshot(fresh)

    upgraded = create_database(base, "rc080_upgraded")
    if main_tree.is_dir():
        build_main_schema(upgraded, main_tree)
        before = get_migration_status(upgraded)
        print(f"main schema: version {before.current_version}, pending "
              f"{[m.version for m in before.pending]}")
        applied_upgrade = apply_migrations(upgraded)
        after = get_migration_status(upgraded)
        print(f"upgrade: applied {[m.version for m in applied_upgrade]}, current version "
              f"{after.current_version}, pending {len(after.pending)}")
    else:
        print(f"main tree {main_tree} is missing: the upgrade path was not checked")
        apply_migrations(upgraded)
    upgraded_snapshot = schema_snapshot(upgraded)

    differences = compare_snapshots(fresh_snapshot, upgraded_snapshot)
    print("schema comparison: "
          + ("identical" if not differences else f"{len(differences)} differences"))
    for line in differences[:20]:
        print(f"  - {line}")

    print(f"re-run of the migrator: {len(apply_migrations(upgraded))} migrations applied"
          " (expected 0)")

    conn = db.connect(upgraded)
    try:
        extension = conn.execute(
            "SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()
        print(f"pg_trgm: {'installed' if extension else 'MISSING'}")
        for name, _column in TRIGRAM_INDEXES:
            row = conn.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'"
                               " AND indexname = %s", (name,)).fetchone()
            print(f"  {name}: {'present' if row else 'MISSING'}")
        tables = int(conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
            " AND table_name <> 'schema_migrations'"
        ).fetchone()[0])
        print(f"application tables: {len(APPLICATION_TABLES)} expected, {tables} present")
    finally:
        conn.close()

    conn = db.connect(upgraded)
    try:
        with conn:
            conn.execute("DROP INDEX IF EXISTS idx_videos_source_text_trgm")
            conn.execute("DELETE FROM schema_migrations WHERE version = 47")
        replayed = apply_migrations(upgraded)
        print(f"interrupted step replay: applied {[m.version for m in replayed]}"
              " (expected [47])")
        with conn:
            conn.execute("DELETE FROM schema_migrations WHERE version = 47")
        again = apply_migrations(upgraded)
        print(f"replay when the index already exists: applied {[m.version for m in again]}"
              " (expected [47]; every CREATE is IF NOT EXISTS)")
    finally:
        conn.close()

    restore_check(base, upgraded)
    for name in ("rc080_fresh", "rc080_upgraded"):
        drop_database(base, name)
    return 0 if not differences else 1


def restore_check(base: str, source: str) -> None:
    """Dump the upgraded database and restore it into a fresh one."""
    dump = subprocess.run(
        ["docker", "exec", CONTAINER, "pg_dump", "-U", DB_USER, "-Fc",
         "-d", source.rsplit("/", 1)[-1], "-f", "/tmp/rc080_acceptance.dump"],
        capture_output=True, text=True)
    if dump.returncode != 0:
        print(f"dump failed: {dump.stderr[-400:]}")
        return
    target = create_database(base, "rc080_restored")
    restore = subprocess.run(
        ["docker", "exec", CONTAINER, "pg_restore", "-U", DB_USER, "-d",
         target.rsplit("/", 1)[-1], "--no-owner", "--no-privileges",
         "/tmp/rc080_acceptance.dump"],
        capture_output=True, text=True)
    status = get_migration_status(target)
    print(f"restored copy: version {status.current_version}, pending {len(status.pending)},"
          f" pg_restore exit {restore.returncode}")
    fresh_after_restore = apply_migrations(target)
    print(f"migrator on the restored copy: {len(fresh_after_restore)} applied (expected 0)")
    drop_database(base, "rc080_restored")
    subprocess.run(["docker", "exec", CONTAINER, "rm", "-f", "/tmp/rc080_acceptance.dump"],
                   capture_output=True, text=True)


# --------------------------------------------------------------------------- #
# Search cost: 30 000 and 100 000 films with the owner's distribution
# --------------------------------------------------------------------------- #

SEED_SQL = """
INSERT INTO videos (id, provider, title, duration, performers, studio, channel_name,
                    source_text, source_filename, first_seen, playable, height)
SELECT 'bench:' || g,
       'telegram',
       CASE WHEN g %% 100 < 15 THEN ''
            WHEN g %% 100 < 90 THEN 'Film ' || g || ' Scene ' || (g %% 400)
            ELSE 'Compilation ' || g END,
       420 + (g %% 4) * 600,
       CASE WHEN g %% 2 = 0 THEN '[]'::jsonb
            ELSE jsonb_build_array('Performer ' || (g %% 900)) END,
       CASE WHEN g %% 3 = 0 THEN 'Studio ' || (g %% 60) ELSE NULL END,
       CASE WHEN g %% 100 < 47 THEN 'Big Channel' ELSE 'Channel ' || (g %% 40) END,
       CASE WHEN g %% 10 < 7 THEN 'Beach Walk Clip ' || g || ' full scene caption' ELSE '' END,
       CASE WHEN g %% 100 < 88 THEN 'clip_' || g || '_1080p.mp4' ELSE '' END,
       TIMESTAMPTZ '2025-01-01 00:00:00+00' + (g %% 700) * INTERVAL '1 day',
       1,
       CASE WHEN g %% 4 = 0 THEN 1080 ELSE 720 END
FROM generate_series(%s::int, %s::int) AS g
"""


_TX_CONTROL_PREFIXES = (
    "SAVEPOINT ",
    "RELEASE SAVEPOINT",
    "RELEASE ",
    "ROLLBACK TO SAVEPOINT",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SET ",
    "SELECT SET_CONFIG(",
)


def is_tx_control_statement(sql: str) -> bool:
    normalized = " ".join(sql.split()).upper()
    return normalized.startswith(_TX_CONTROL_PREFIXES)


class CountingConnection:
    """A connection that remembers the statements a benchmark issued."""

    def __init__(self, conn) -> None:
        self._conn = conn
        self.statements: list[tuple[str, Any]] = []
        self.run_counts: list[tuple[int, int]] = []

    def execute(self, statement, params=None):
        self.statements.append((" ".join(str(statement).split()), params))
        return self._conn.execute(statement, params)

    def reset(self) -> None:
        self.statements.clear()

    def clear_runs(self) -> None:
        self.run_counts.clear()
        self.statements.clear()

    def data_statements(self) -> list[tuple[str, Any]]:
        return [item for item in self.statements if not is_tx_control_statement(item[0])]

    def tx_control_statements(self) -> list[tuple[str, Any]]:
        return [item for item in self.statements if is_tx_control_statement(item[0])]

    def sql_counts(self) -> tuple[int, int]:
        """Return (data_sql_count, tx_control_sql_count) for the current statement buffer."""
        tx_count = sum(1 for sql, _params in self.statements if is_tx_control_statement(sql))
        return (len(self.statements) - tx_count, tx_count)

    def record_run(self) -> tuple[int, int]:
        counts = self.sql_counts()
        self.run_counts.append(counts)
        return counts

    def widest_statement(self) -> tuple[str, Any] | None:
        """The widest statement of a run: the real catalog query, not a side lookup."""
        candidates = self.data_statements() or self.statements
        if not candidates:
            return None
        return max(candidates, key=lambda item: len(item[0]))

    @property
    def row_factory(self):
        """Queries set ``row_factory`` on the connection; keep it on the real one."""
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, value) -> None:
        self._conn.row_factory = value

    @property
    def autocommit(self):
        """Delegated, like ``row_factory``: a wrapper attribute would change nothing."""
        return self._conn.autocommit

    @autocommit.setter
    def autocommit(self, value) -> None:
        self._conn.autocommit = bool(value)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def seed(url: str, start: int, stop: int) -> float:
    started = time.monotonic()
    conn = db.connect(url)
    try:
        conn.autocommit = True
        conn.execute(SEED_SQL, (start, stop))
        conn.execute("ANALYZE videos")
    finally:
        conn.close()
    return time.monotonic() - started


def percentiles(samples: list[float]) -> tuple[float, float]:
    ordered = sorted(samples)
    median = float(statistics.median(ordered))
    index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return median, float(ordered[index])


def explain(conn, sql: str, params=None) -> dict[str, Any]:
    rows = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params).fetchall()
    document = rows[0][0]
    if isinstance(document, str):
        document = json.loads(document)
    return document[0]


def plan_summary(document: dict[str, Any]) -> str:
    nodes = [document["Plan"]]

    def walk(node: dict[str, Any]) -> None:
        for child in node.get("Plans", []):
            nodes.append(child)
            walk(child)

    walk(document["Plan"])
    scans = ",".join(sorted({node["Node Type"] for node in nodes}))
    indexes = sorted({node["Index Name"] for node in nodes if node.get("Index Name")})
    return scans + (f" via {','.join(indexes)}" if indexes else "")


def timed(
    operation: Callable[[], Any],
    repeats: int = 5,
    *,
    conn: CountingConnection | None = None,
    warmup: bool = True,
    clear_before_each: Callable[[], None] | None = None,
) -> tuple[float, float, Any]:
    if conn is not None:
        conn.clear_runs()
    if warmup:
        if clear_before_each is not None:
            clear_before_each()
        if conn is not None:
            conn.reset()
        operation()
        if conn is not None:
            conn.reset()
    samples: list[float] = []
    result: Any = None
    for _ in range(repeats):
        if clear_before_each is not None:
            clear_before_each()
        if conn is not None:
            conn.reset()
        started = time.monotonic()
        result = operation()
        samples.append((time.monotonic() - started) * 1000)
        if conn is not None:
            conn.record_run()
    median, p95 = percentiles(samples)
    return median, p95, result


def section_search(args: argparse.Namespace) -> int:
    from resolver.catalog_discovery import clear_discovery_cache, query_discovery_sections
    from resolver.client_catalog import query_catalog_videos, query_similar_videos

    base = args.base_url
    url = create_database(base, "rc080_search")
    apply_migrations(url)
    conn = CountingConnection(db.connect(url))
    conn.autocommit = True  # an open DDL transaction would block the next seed batch
    try:
        print(f"# Search cost, PostgreSQL {server_version(base)}; distribution: 47% in one"
              " channel, 50% without cast, 15% without title")
        seeded_to = 0
        for target in args.rows:
            inserted = seed(url, seeded_to + 1, target)
            seeded_to = target
            print(f"\n## {target:,} films (seeded in {inserted:.1f}s)")
            print(f"{'query':20s} {'median':>9s} {'p95':>9s} {'sql':>5s} {'tx':>4s}  plan")
            recorded: dict[str, tuple[str, Any]] = {}
            for label, operation in build_queries(
                    query_catalog_videos, query_discovery_sections,
                    query_similar_videos, target):
                clear_discovery_cache()
                before_each = clear_discovery_cache if label == "discover cold" else None
                median, p95, _result = timed(
                    lambda op=operation: op(conn),
                    conn=conn,
                    warmup=True,
                    clear_before_each=before_each,
                )
                data_sql, tx_sql = conn.sql_counts()
                statement = conn.widest_statement()
                if statement is None:
                    print(f"{label:20s} {median:8.2f}ms {p95:8.2f}ms {data_sql:5d} {tx_sql:4d}  no statement")
                    continue
                recorded[label] = statement
                document = explain(conn, statement[0], statement[1])
                print(f"{label:20s} {median:8.2f}ms {p95:8.2f}ms {data_sql:5d} {tx_sql:4d}"
                      f"  {plan_summary(document)}")
            print_index_size(conn)

            for name, _column in TRIGRAM_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.execute("ANALYZE videos")
            print(f"  write blocking while a plain index is built: {write_block_seconds(url):.2f}s")
            print("  without 0047, the same statements as above:")
            for label, (sql, params) in recorded.items():
                document = explain(conn, sql, params)
                print(f"    {label:20s} {document['Execution Time']:9.2f} ms  {plan_summary(document)}")
            print("  without 0047, one arm of the search union:")
            for label, sql in planning_sql():
                document = explain(conn, sql, planning_params(label))
                print(f"    {label:20s} {document['Execution Time']:9.2f} ms  {plan_summary(document)}")
            for name, column in TRIGRAM_INDEXES:
                started = time.monotonic()
                conn.execute(f"CREATE INDEX {name} ON public.videos USING gin"
                             f" ({column} gin_trgm_ops)")
                print(f"  rebuild {name}: {time.monotonic() - started:.2f}s")
            conn.execute("ANALYZE videos")
            print_index_size(conn)
    finally:
        conn.close()
        drop_database(base, "rc080_search")
    return 0


def build_queries(query_catalog, query_discovery, query_similar, target: int):
    untitled = f"Beach Walk Clip {target - 5}"
    titled = f"Film {target - 5} Scene"
    return (
        ("browse latest", lambda c: query_catalog(c, sort="latest", limit=24)),
        ("title search", lambda c: query_catalog(c, q=titled, limit=24)),
        ("untitled search", lambda c: query_catalog(c, q=untitled, limit=24)),
        ("channel browse", lambda c: query_catalog(c, channel="Big Channel",
                                                  sort="latest", limit=24)),
        ("discover cold", lambda c: query_discovery(c, user_id=None, limit_per_section=12)),
        ("discover warm", lambda c: query_discovery(c, user_id=None, limit_per_section=12)),
        ("similar", lambda c: query_similar(c, "bench:1", user_id=None, limit=12)),
    )


def planning_sql() -> tuple[tuple[str, str], ...]:
    return (
        ("source_text", "SELECT id FROM videos WHERE source_text ILIKE %s ESCAPE '\\'"),
        ("source_filename", "SELECT id FROM videos WHERE source_filename ILIKE %s ESCAPE '\\'"),
        ("channel_name", "SELECT id FROM videos WHERE channel_name ILIKE %s ESCAPE '\\'"),
    )


def planning_params(label: str) -> tuple[str]:
    if label == "source_text":
        return ("%beach%",)
    return ("%clip_1%",) if label == "source_filename" else ("%Big%",)


def print_index_size(conn) -> None:
    parts = []
    total = 0
    for name, _column in TRIGRAM_INDEXES:
        row = conn.execute("SELECT pg_relation_size(%s)", (name,)).fetchone()
        size = int(row[0]) if row else 0
        total += size
        parts.append(f"{name.replace('idx_videos_', '').replace('_trgm', '')} "
                     f"{size / 1024:.0f} kB")
    print(f"  index size: {total / 1024 / 1024:.2f} MB ({', '.join(parts)})")


def write_block_seconds(url: str) -> float:
    """How long one INSERT waits while a plain (non-concurrent) index is built."""
    name, column = TRIGRAM_INDEXES[0]
    builder = db.connect(url)
    builder.autocommit = True
    writer = db.connect(url)
    writer.autocommit = True
    try:
        built: list[float] = []

        def build() -> None:
            began = time.monotonic()
            builder.execute(f"CREATE INDEX {name} ON public.videos USING gin"
                            f" ({column} gin_trgm_ops)")
            built.append((time.monotonic() - began) * 1000)

        thread = threading.Thread(target=build)
        thread.start()
        time.sleep(0.2)
        began = time.monotonic()
        writer.execute("INSERT INTO videos (id, provider, title, duration) VALUES"
                       " ('bench:writer', 'telegram', 'Writer', 600)")
        waited = (time.monotonic() - began) * 1000
        writer.execute("DELETE FROM videos WHERE id = 'bench:writer'")
        thread.join(120)
        builder.execute(f"DROP INDEX IF EXISTS {name}")
    finally:
        builder.close()
        writer.close()
    return waited / 1000


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release candidate acceptance checks")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", default="postgresql://test:test@127.0.0.1:55432/postgres",
                        help="maintenance database on a disposable server")
    common.add_argument("--container", default=CONTAINER,
                        help="docker container behind --base-url, used for pg_dump/pg_restore")
    for action in common._actions:  # accepted before or after the subcommand
        parser.add_argument(f"--{action.dest.replace('_', '-')}", default=action.default,
                            help=action.help)
    sub = parser.add_subparsers(dest="command", required=True)
    migrations = sub.add_parser("migrations", parents=[common],
                                help="fresh install versus upgrade from main")
    migrations.add_argument("--main-tree", default="/tmp/rc-main",
                            help="checkout of main used to build the old schema")
    migrations.set_defaults(handler=section_migrations)
    search = sub.add_parser("search", parents=[common],
                            help="search cost before and after 0047")
    search.add_argument("--rows", type=int, nargs="+", default=[30000, 100000])
    search.set_defaults(handler=section_search)
    args = parser.parse_args(argv)
    globals()["CONTAINER"] = args.container
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
