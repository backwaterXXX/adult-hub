#!/usr/bin/env python3
"""Reproducible A31/A33/A34 automation capacity & SQL benchmark script.

Notes on provenance:
- Simulation (default) runs purely in Python without touching any database, even if
  TEST_DATABASE_URL or DATABASE_URL is present in the environment.
- SQL benchmarks require explicit ``--sql-benchmark --cluster-admin-dsn <local_dsn>``
  and execute inside a freshly created, ownership-verified ephemeral database.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import statistics
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sync import runner, sync_settings

DEFAULT_SEED = 20261216
BATCH_LIMIT = 200
SYNC_BATCH_500 = 500
DAYS_ACTIVE = 90
DAYS_DRAIN = 30
DAY_SECONDS = 86400


class BenchmarkSafetyError(RuntimeError):
    """Raised when DB isolation, ownership, or safety preconditions fail."""


_HUB_TABLES = (
    "videos",
    "video_proposals",
    "automation_decisions",
    "performer_catalog",
    "schema_migrations",
)
_LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}
_OWNER_TABLE = "_ah_agy_a33_owner"


def _validate_local_admin_dsn(dsn: str) -> None:
    if not isinstance(dsn, str) or not dsn.strip():
        raise BenchmarkSafetyError(
            "Explicit --cluster-admin-dsn is required for --sql-benchmark; implicit env DSNs are refused."
        )
    parsed = urlsplit(dsn.strip())
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise BenchmarkSafetyError("Unsupported DSN scheme; expected postgres:// or postgresql://.")
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOCAL_HOSTS:
        raise BenchmarkSafetyError(f"Refusing non-local database host {host!r} for ephemeral benchmark.")


def _replace_dsn_dbname(dsn: str, new_dbname: str) -> str:
    parsed = urlsplit(dsn.strip())
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{new_dbname}", parsed.query, parsed.fragment))


def _assert_clean_control_db(admin_conn) -> None:
    db_row = admin_conn.execute("SELECT current_database()").fetchone()
    current_db = str(db_row[0]) if db_row else ""
    existing = admin_conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)",
        (list(_HUB_TABLES),),
    ).fetchall()
    if existing:
        names = ", ".join(str(r[0]) for r in existing)
        raise BenchmarkSafetyError(
            f"Refusing control database {current_db!r}: contains hub/populated tables ({names})."
        )


def verify_ephemeral_ownership(conn, expected_db: str, expected_run_id: str) -> None:
    """Verify current_database() and synthetic ownership marker before any destructive step."""
    db_row = conn.execute("SELECT current_database()").fetchone()
    actual_db = str(db_row[0]) if db_row else ""
    if actual_db != expected_db:
        raise BenchmarkSafetyError(
            f"Database identity mismatch: expected {expected_db!r}, got {actual_db!r}."
        )
    has_owner = conn.execute("SELECT to_regclass(%s)", (f"public.{_OWNER_TABLE}",)).fetchone()
    if not has_owner or not has_owner[0]:
        raise BenchmarkSafetyError(f"Missing ownership table {_OWNER_TABLE!r} in {actual_db!r}.")
    rows = conn.execute(f"SELECT run_id, marker FROM {_OWNER_TABLE}").fetchall()
    expected_marker = f"ah_agy_a33:{expected_run_id}"
    if len(rows) != 1 or str(rows[0][0]) != expected_run_id or str(rows[0][1]) != expected_marker:
        raise BenchmarkSafetyError(
            f"Ownership marker mismatch in {actual_db!r}; refusing destructive operation."
        )


@contextmanager
def ephemeral_benchmark_db(admin_dsn: str):
    """Create and validate an isolated empty database, then drop only if created here."""
    from common import db

    _validate_local_admin_dsn(admin_dsn)
    run_id = uuid.uuid4().hex[:12]
    ephemeral_db = f"ah_agy_a33_{os.getpid()}_{run_id}"
    if not re.fullmatch(r"ah_agy_a33_[0-9]+_[0-9a-f]{12}", ephemeral_db):
        raise BenchmarkSafetyError("Invalid ephemeral database identifier.")

    admin_conn = db.connect(admin_dsn)
    admin_conn.autocommit = True
    created_db = False
    verified_owned = False
    try:
        _assert_clean_control_db(admin_conn)
        admin_conn.execute(f'CREATE DATABASE "{ephemeral_db}"')
        created_db = True

        ephemeral_dsn = _replace_dsn_dbname(admin_dsn, ephemeral_db)
        conn = db.connect(ephemeral_dsn)
        try:
            db_row = conn.execute("SELECT current_database()").fetchone()
            if not db_row or str(db_row[0]) != ephemeral_db:
                raise BenchmarkSafetyError("Ephemeral database identity check failed.")
            tables = conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'").fetchone()
            if tables and int(tables[0]) != 0:
                raise BenchmarkSafetyError(
                    f"Ephemeral database {ephemeral_db!r} is not empty ({tables[0]} tables)."
                )
            with conn:
                conn.execute(
                    f"CREATE TABLE {_OWNER_TABLE} ("
                    "run_id text PRIMARY KEY, marker text NOT NULL, "
                    "created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                )
                conn.execute(
                    f"INSERT INTO {_OWNER_TABLE} (run_id, marker) VALUES (%s, %s)",
                    (run_id, f"ah_agy_a33:{run_id}"),
                )
            verify_ephemeral_ownership(conn, ephemeral_db, run_id)
            verified_owned = True
        finally:
            conn.close()

        yield ephemeral_dsn, ephemeral_db, run_id
    finally:
        if created_db and verified_owned:
            try:
                admin_conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (ephemeral_db,),
                )
                admin_conn.execute(f'DROP DATABASE IF EXISTS "{ephemeral_db}"')
            except Exception:
                pass
        admin_conn.close()


def _seed_catalog_60k(conn) -> None:
    """Seed 60k synthetic performers, plus 1 alias target and 2 ambiguous spellings."""
    with conn:
        conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name) "
            "SELECT 'sp-' || g, 'synth', 'sid-' || g, 'Synth Performer ' || g "
            "FROM generate_series(1, 59997) AS g"
        )
        conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name) VALUES "
            "('sp-alias-target', 'synth', 'sid-alias', 'Synth Alias Canonical'),"
            "('sp-ambig-1', 'synth', 'sid-amb1', 'Synth Ambig Name'),"
            "('sp-ambig-2', 'synth', 'sid-amb2', 'Synth Ambig-Name')"
        )
        conn.execute(
            "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
            "VALUES ('sp-alias-target', 'Synth Known Alias', 'synthknownalias', 'manual', TRUE)"
        )


def _insert_series_proposals(conn, count: int, prefix: str, source: str) -> int:
    conn.execute(
        "INSERT INTO videos (id, title, duration) "
        "SELECT 'v-' || g, 'Synth Video ' || g, 600 FROM generate_series(1, %s) AS g",
        (count,),
    )
    conn.execute(
        "INSERT INTO video_proposals (proposal_id, video_id, kind, source, status, payload, dedupe_key) "
        "SELECT 'p-' || g, 'v-' || g, 'performer_name', %s, 'pending', "
        "jsonb_build_object('candidate', %s::text || g, 'normalized', %s::text || g, 'source_field', %s::text), "
        "'k-' || g FROM generate_series(1, %s) AS g",
        (source, prefix + " ", prefix.lower().replace(" ", "") + "", source, count),
    )
    return count


def _insert_mixed_batch(conn) -> int:
    conn.execute(
        "INSERT INTO videos (id, title, duration) "
        "SELECT 'v-' || g, 'Synth Video ' || g, 600 FROM generate_series(1, 200) AS g"
    )
    for g in range(1, 201):
        if g <= 50:
            cand, norm = f"Synth Performer {g}", f"synthperformer{g}"
        elif g <= 80:
            cand, norm = "Synth Known Alias", "synthknownalias"
        elif g <= 100:
            cand, norm = "Synth Ambig Name", "synthambigname"
        else:
            cand, norm = f"Unknown Mixed {g}", f"unknownmixed{g}"
        conn.execute(
            "INSERT INTO video_proposals (proposal_id, video_id, kind, source, status, payload, dedupe_key) "
            "VALUES (%s, %s, 'performer_name', 'caption', 'pending', %s::jsonb, %s)",
            (
                f"p-{g}", f"v-{g}",
                json.dumps({"candidate": cand, "normalized": norm, "source_field": "caption"}),
                f"k-{g}",
            ),
        )
    return 200


def _seed_proposals(conn, scenario: str) -> int:
    """Insert synthetic videos & proposals matching real producer payload shapes."""
    with conn:
        if scenario == "missing_200":
            return _insert_series_proposals(conn, 200, "Unknown Synth", "caption")
        if scenario == "deferred_226_due":
            return _insert_series_proposals(conn, 226, "Deferred Synth", "filename")
        if scenario == "queue_1211_unseen_226_deferred":
            return _insert_series_proposals(conn, 1437, "Queue Synth", "caption")
        if scenario == "mixed_200":
            return _insert_mixed_batch(conn)
        if scenario == "repeated_names_200":
            conn.execute(
                "INSERT INTO videos (id, title, duration) "
                "SELECT 'v-' || g, 'Synth Video ' || g, 600 FROM generate_series(1, 200) AS g"
            )
            conn.execute(
                "INSERT INTO video_proposals (proposal_id, video_id, kind, source, status, payload, dedupe_key) "
                "SELECT 'p-' || g, 'v-' || g, 'performer_name', 'caption', 'pending', "
                "jsonb_build_object('candidate', 'Repeated Unknown ' || ((g - 1) % 10), "
                "'normalized', 'repeatedunknown' || ((g - 1) % 10), 'source_field', 'caption'), "
                "'k-' || g FROM generate_series(1, 200) AS g"
            )
            return 200
        if scenario == "negative_control_invalid_payload":
            n = 200
            conn.execute(
                "INSERT INTO videos (id, title, duration) "
                "SELECT 'v-' || g, 'Synth Video ' || g, 600 FROM generate_series(1, 200) AS g"
            )
            conn.execute(
                "INSERT INTO video_proposals (proposal_id, video_id, kind, source, status, payload, dedupe_key) "
                "SELECT 'p-' || g, 'v-' || g, 'performer_name', 'caption', 'pending', "
                "jsonb_build_object('name', 'Invalid Shape ' || g), 'k-' || g FROM generate_series(1, 200) AS g"
            )
            return n
        raise ValueError(f"Unknown SQL scenario: {scenario}")


def _validate_scenario_outcome(scenario: str, report: dict[str, Any]) -> None:
    rules = report.get("rules") or {}
    if scenario == "negative_control_invalid_payload":
        if "reject.invalid_claim" not in rules:
            raise RuntimeError(f"Negative control expected reject.invalid_claim, got {rules}")
        return
    if "reject.invalid_claim" in rules:
        raise RuntimeError(
            f"Scenario {scenario!r} unexpectedly hit reject.invalid_claim ({rules}); lookup was bypassed!"
        )
    if scenario in ("missing_200", "repeated_names_200", "deferred_226_due"):
        if (rules.get("defer.name_unknown_in_catalog") or {}).get("defer", 0) == 0:
            raise RuntimeError(f"Scenario {scenario!r} expected defer.name_unknown_in_catalog, got {rules}")
    elif scenario == "queue_1211_unseen_226_deferred":
        if (rules.get("defer.name_unknown_in_catalog") or {}).get("defer", 0) == 0:
            raise RuntimeError(f"Scenario {scenario!r} expected defer.name_unknown_in_catalog, got {rules}")
    elif scenario == "mixed_200":
        expected = ("review.identity_assignment", "review.name_ambiguous", "defer.name_unknown_in_catalog")
        if not all(k in rules for k in expected):
            raise RuntimeError(f"Scenario {scenario!r} missing expected rules {expected}: got {rules}")


def _measure_single_run(conn, limit: int, now: float) -> dict[str, Any]:
    from common import automation

    sql_count = 0
    name_answers_calls = 0
    orig_execute = conn.execute
    orig_name_answers = automation._name_answers

    def _counting_execute(sql, params=None):
        nonlocal sql_count
        sql_count += 1
        return orig_execute(sql, params)

    def _counting_name_answers(*args, **kwargs):
        nonlocal name_answers_calls
        name_answers_calls += 1
        return orig_name_answers(*args, **kwargs)

    conn.execute = _counting_execute  # type: ignore[method-assign]
    automation._name_answers = _counting_name_answers  # type: ignore[assignment]
    try:
        t_wall0 = time.perf_counter()
        t_cpu0 = time.process_time()
        with conn:
            report = automation.run(conn, limit=limit, now=now)
        wall_s = time.perf_counter() - t_wall0
        cpu_s = time.process_time() - t_cpu0
    finally:
        conn.execute = orig_execute  # type: ignore[method-assign]
        automation._name_answers = orig_name_answers  # type: ignore[assignment]

    return {
        "wall_s": round(wall_s, 4),
        "cpu_s": round(cpu_s, 4),
        "sql_count": sql_count,
        "name_answers_calls": name_answers_calls,
        "considered": report["considered"],
        "rules": report["rules"],
    }


def _explain_plans(conn) -> dict[str, list[str]]:
    from common import automation

    cat_expr = automation.NAME_NORMALIZED_SQL.format("c.name")
    sql_batch = (
        f"EXPLAIN (ANALYZE, BUFFERS) SELECT {cat_expr}, c.name FROM performer_catalog AS c "
        f"WHERE {cat_expr} = ANY(%s)"
    )
    batch_plan = [str(r[0]) for r in conn.execute(sql_batch, (["unknownsynth1", "unknownsynth2"],)).fetchall()]

    sql_due = (
        "EXPLAIN (ANALYZE, BUFFERS) "
        "SELECT s.proposal_id, coalesce(s.details->>'candidate_name', '') "
        "FROM automation_proposal_state s "
        "JOIN video_proposals p ON p.proposal_id = s.proposal_id "
        "WHERE p.status = 'pending' AND s.decision = 'defer' "
        "AND s.rule_id = 'defer.name_unknown_in_catalog' "
        "AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= to_timestamp(%s)) "
        "AND coalesce(s.details->>'candidate_name', '') <> ''"
    )
    due_plan = [str(r[0]) for r in conn.execute(sql_due, (1_700_200_000.0,)).fetchall()]
    return {"batch_catalog_plan": batch_plan, "due_defer_queue_plan": due_plan}


def run_sql_benchmark_suite(admin_dsn: str, *, repeats: int = 3) -> dict[str, Any]:
    """Run A34 isolated SQL benchmarks in separate ephemeral DBs per scenario."""
    from common import db
    from common.migrations import runner as migrations_runner

    scenarios = [
        "missing_200",
        "mixed_200",
        "repeated_names_200",
        "deferred_226_due",
        "queue_1211_unseen_226_deferred",
        "negative_control_invalid_payload",
    ]
    out: dict[str, Any] = {"pg_version": None, "scenarios": {}, "plans": {}}

    for scenario in scenarios:
        runs: list[dict[str, Any]] = []
        setup_times: list[float] = []
        extra: dict[str, Any] = {}

        rep_count = 1 if scenario == "negative_control_invalid_payload" else repeats
        for _ in range(rep_count):
            with ephemeral_benchmark_db(admin_dsn) as (ephemeral_dsn, ephemeral_db, run_id):
                conn = db.connect(ephemeral_dsn)
                try:
                    if out["pg_version"] is None:
                        out["pg_version"] = str(conn.execute("SELECT version()").fetchone()[0])
                    verify_ephemeral_ownership(conn, ephemeral_db, run_id)
                    t_setup0 = time.perf_counter()
                    migrations_runner.apply_migrations(conn)
                    verify_ephemeral_ownership(conn, ephemeral_db, run_id)
                    _seed_catalog_60k(conn)
                    _seed_proposals(conn, scenario)
                    setup_times.append(round(time.perf_counter() - t_setup0, 4))

                    m1 = _measure_single_run(conn, 200, 1_700_000_000.0)
                    _validate_scenario_outcome(scenario, m1)
                    runs.append(m1)

                    if scenario == "missing_200" and not out["plans"]:
                        out["plans"] = _explain_plans(conn)

                    if scenario == "deferred_226_due":
                        # Measure remaining 26 + empty pass + 1 alias wakeup
                        m2 = _measure_single_run(conn, 200, 1_700_000_010.0)
                        m_empty = _measure_single_run(conn, 200, 1_700_000_020.0)
                        with conn:
                            conn.execute(
                                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
                                "VALUES ('sp-1', 'Deferred Synth 42', 'deferredsynth42', 'manual', TRUE)"
                            )
                        m_wake = _measure_single_run(conn, 200, time.time() + 200_000.0)
                        extra = {"remaining_26": m2, "empty_pass": m_empty, "alias_wakeup_1": m_wake}

                    if scenario == "queue_1211_unseen_226_deferred":
                        # First 2 passes defer 226 items; then measure 7 consecutive passes over 1211 unseen + 226 deferred
                        with conn:
                            _measure_single_run(conn, 26, 1_700_000_001.0)
                        passes = []
                        for idx in range(7):
                            passes.append(_measure_single_run(conn, 200, time.time() + 200_000.0 + idx))
                        extra = {"multi_pass_drain": passes}
                finally:
                    conn.close()

        out["scenarios"][scenario] = {
            "setup_wall_s": setup_times,
            "runs": runs,
            "median_wall_s": round(statistics.median(r["wall_s"] for r in runs), 4),
            "median_cpu_s": round(statistics.median(r["cpu_s"] for r in runs), 4),
            "median_sql_count": int(statistics.median(r["sql_count"] for r in runs)),
            **extra,
        }
    return out


# ---------------- Pure-Python Simulation (A31/A37) ----------------

@dataclass(frozen=True)
class Event:
    idx: int
    ts: int
    day: int
    category: str


_PROFILE_PARAMS: dict[str, tuple[tuple[int, int], tuple[float, float, float, float], float]] = {
    "low_load": ((120, 120), (0.35, 0.30, 0.30, 0.05), 0.15),
    "bursty_long_sync": ((140, 650), (0.35, 0.35, 0.25, 0.05), 0.12),
    "names_dominated": ((260, 260), (0.02, 0.78, 0.18, 0.02), 0.20),
    "mixed": ((180, 460), (0.32, 0.33, 0.27, 0.08), 0.15),
}


def _is_burst_day(profile: str, day: int) -> bool:
    if profile == "bursty_long_sync":
        return day % 7 in (2, 5)
    if profile == "mixed":
        return day % 6 == 0
    return False


def generate_stream(profile: str, scale: int, *, seed: int = DEFAULT_SEED) -> tuple[list[Event], str]:
    """Generate one deterministic 90-day arrival stream and its SHA-256 checksum."""
    if profile not in _PROFILE_PARAMS:
        raise ValueError(f"Unknown profile: {profile}")
    (base_low, base_high), weights, rel_std = _PROFILE_PARAMS[profile]
    rng = random.Random(f"{seed}:{profile}:{scale}")
    scale_factor = min(scale / 30000.0, 1.5) if profile == "low_load" else (scale / 30000.0)
    cats = ("auto_apply", "defer_name", "review_optional", "review_required")
    events: list[Event] = []
    idx = 0

    for day in range(DAYS_ACTIVE):
        raw_base = base_high if _is_burst_day(profile, day) else base_low
        base = int(round(raw_base * scale_factor))
        count = max(20, int(rng.gauss(base, base * rel_std)))
        for _ in range(count):
            offset = rng.randint(0, DAY_SECONDS - 1)
            cat = rng.choices(cats, weights=weights, k=1)[0]
            events.append(Event(idx=idx, ts=day * DAY_SECONDS + offset, day=day, category=cat))
            idx += 1

    events.sort(key=lambda e: (e.ts, e.idx))
    digest = hashlib.sha256(
        "\n".join(f"{e.idx}:{e.ts}:{e.category}" for e in events).encode("utf-8")
    ).hexdigest()
    return events, digest


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[int(round((len(ordered) - 1) * pct))]


@dataclass
class _SimState:
    events: list[Event]
    batch_sql_s: float
    empty_sql_s: float
    active_end_ts: int = DAYS_ACTIVE * DAY_SECONDS
    cursor: int = 0
    unseen: list[Event] = field(default_factory=list)
    deferred_due: list[tuple[int, Event]] = field(default_factory=list)
    wait_hours_90d: list[float] = field(default_factory=list)
    empty_passes_90d: int = 0
    total_passes_90d: int = 0
    decisions_90d: int = 0
    re_evaluations_90d: int = 0
    sql_time_90d: float = 0.0
    max_backlog_90d: int = 0
    required_by_day_90d: dict[int, int] = field(default_factory=dict)
    unique_required_seen_90d: set[int] = field(default_factory=set)
    unique_required_total_all: set[int] = field(default_factory=set)
    resolved: dict[str, int] = field(
        default_factory=lambda: {"auto_apply": 0, "defer_name": 0, "review_optional": 0, "review_required": 0}
    )

    def advance_arrivals(self, up_to_ts: int) -> None:
        while self.cursor < len(self.events) and self.events[self.cursor].ts <= up_to_ts:
            self.unseen.append(self.events[self.cursor])
            self.cursor += 1

    def _apply_decision(self, now_ts: int, is_re: bool, ev: Event) -> None:
        if now_ts <= self.active_end_ts:
            self.decisions_90d += 1
            if is_re:
                self.re_evaluations_90d += 1
            else:
                self.wait_hours_90d.append((now_ts - ev.ts) / 3600.0)
        if ev.category == "defer_name":
            if is_re and (ev.idx % 5 == 0):
                self.resolved["defer_name"] += 1
            else:
                delay = 7 * DAY_SECONDS if is_re else DAY_SECONDS
                self.deferred_due.append((now_ts + delay, ev))
            return
        self.resolved[ev.category] += 1
        if ev.category == "review_required":
            self.unique_required_total_all.add(ev.idx)
            if now_ts <= self.active_end_ts:
                self.unique_required_seen_90d.add(ev.idx)
                ev_day = min(DAYS_ACTIVE - 1, now_ts // DAY_SECONDS)
                self.required_by_day_90d[ev_day] = self.required_by_day_90d.get(ev_day, 0) + 1

    def run_pass(self, now_ts: int, batch_size: int) -> tuple[int, bool]:
        self.advance_arrivals(now_ts)
        due_defer = [item for item in self.deferred_due if item[0] <= now_ts]
        self.deferred_due = [item for item in self.deferred_due if item[0] > now_ts]
        backlog_now = len(self.unseen) + len(due_defer) + len(self.deferred_due)
        if now_ts <= self.active_end_ts and backlog_now > self.max_backlog_90d:
            self.max_backlog_90d = backlog_now

        selected: list[tuple[bool, Event]] = []
        while len(selected) < batch_size and self.unseen:
            selected.append((False, self.unseen.pop(0)))
        while len(selected) < batch_size and due_defer:
            selected.append((True, due_defer.pop(0)[1]))
        self.deferred_due.extend(due_defer)

        truncated = bool(self.unseen)
        considered = len(selected)
        if now_ts <= self.active_end_ts:
            self.total_passes_90d += 1
            if considered == 0:
                self.empty_passes_90d += 1
                self.sql_time_90d += self.empty_sql_s
            else:
                self.sql_time_90d += self.batch_sql_s * (considered / float(BATCH_LIMIT))
        for is_re, ev in selected:
            self._apply_decision(now_ts, is_re, ev)
        return considered, truncated

    def snapshot_90d(self) -> dict[str, Any]:
        self.advance_arrivals(self.active_end_ts)
        unseen_90d = len(self.unseen)
        deferred_90d = len(self.deferred_due)
        waiting_90d = unseen_90d + deferred_90d
        total_arrived_90d = len(self.events)
        hidden_required = sum(1 for e in self.unseen if e.category == "review_required")
        days_gt5 = sum(1 for c in self.required_by_day_90d.values() if c > 5)
        return {
            "arrivals_90d": total_arrived_90d,
            "unseen_90d": unseen_90d,
            "unseen_pct_90d": round(100.0 * unseen_90d / max(1, total_arrived_90d), 2),
            "deferred_waiting_90d": deferred_90d,
            "end_backlog_90d": waiting_90d,
            "still_waiting_pct_90d": round(100.0 * waiting_90d / max(1, total_arrived_90d), 2),
            "max_backlog_90d": self.max_backlog_90d,
            "decisions_90d": self.decisions_90d,
            "re_evaluations_90d": self.re_evaluations_90d,
            "empty_passes_90d": self.empty_passes_90d,
            "total_passes_90d": self.total_passes_90d,
            "sql_time_90d_s": round(self.sql_time_90d, 2),
            "daily_sql_cost_s": round(self.sql_time_90d / DAYS_ACTIVE, 3),
            "p50_wait_h_90d": round(_percentile(self.wait_hours_90d, 0.50), 2),
            "p95_wait_h_90d": round(_percentile(self.wait_hours_90d, 0.95), 2),
            "unique_required_seen_90d": len(self.unique_required_seen_90d),
            "hidden_required_in_unseen_90d": hidden_required,
            "days_gt5_required_90d": days_gt5,
        }


class _patched_settings:
    def __enter__(self):
        self._orig = (
            sync_settings.CATALOG_AUTOMATION_INTERVAL_MINUTES,
            sync_settings.CATALOG_AUTOMATION_MIN_INTERVAL_MINUTES,
            sync_settings.CATALOG_AUTOMATION_MAX_INTERVAL_MINUTES,
            sync_settings.CATALOG_AUTOMATION_ADAPTIVE,
        )
        sync_settings.CATALOG_AUTOMATION_INTERVAL_MINUTES = 30
        sync_settings.CATALOG_AUTOMATION_MIN_INTERVAL_MINUTES = 15
        sync_settings.CATALOG_AUTOMATION_MAX_INTERVAL_MINUTES = 120
        sync_settings.CATALOG_AUTOMATION_ADAPTIVE = True

    def __exit__(self, *args):
        (
            sync_settings.CATALOG_AUTOMATION_INTERVAL_MINUTES,
            sync_settings.CATALOG_AUTOMATION_MIN_INTERVAL_MINUTES,
            sync_settings.CATALOG_AUTOMATION_MAX_INTERVAL_MINUTES,
            sync_settings.CATALOG_AUTOMATION_ADAPTIVE,
        ) = self._orig


def _next_interval_step(variant: str, considered: int, truncated: bool, empty_streak: int) -> int:
    if variant == "15m":
        return 15 * 60
    if variant == "30m":
        return 30 * 60
    if variant != "adaptive":
        raise ValueError(f"Unknown variant: {variant}")
    with _patched_settings():
        step = runner._next_automation_delay_seconds(
            {"considered": considered, "truncated": truncated, "failed": 0},
            success=True,
            consecutive_empty=empty_streak,
            consecutive_failures=0,
        )
    return max(60, int(step))


def simulate_variant(
    events: list[Event],
    variant: str,
    profile: str,
    *,
    batch_sql_s: float,
    empty_sql_s: float,
) -> dict[str, Any]:
    """Simulate 90 active days + 30 drain days using the real adaptive scheduler."""
    total_end_ts = (DAYS_ACTIVE + DAYS_DRAIN) * DAY_SECONDS
    sync_duration_s = 4 * 3600 if profile == "bursty_long_sync" else 3600
    sim = _SimState(events=events, batch_sql_s=batch_sql_s, empty_sql_s=empty_sql_s)
    snap_90d: dict[str, Any] | None = None

    if variant in ("200_daily", "500_daily"):
        batch_sz = BATCH_LIMIT if variant == "200_daily" else SYNC_BATCH_500
        for day in range(DAYS_ACTIVE + DAYS_DRAIN):
            if day == DAYS_ACTIVE and snap_90d is None:
                snap_90d = sim.snapshot_90d()
            sim.run_pass(day * DAY_SECONDS + sync_duration_s, batch_sz)
    else:
        t = 0
        empty_streak = 0
        while t <= total_end_ts:
            if t >= sim.active_end_ts and snap_90d is None:
                snap_90d = sim.snapshot_90d()
            considered, truncated = sim.run_pass(t, BATCH_LIMIT)
            empty_streak = (empty_streak + 1) if considered == 0 else 0
            t += _next_interval_step(variant, considered, truncated, empty_streak)

    if snap_90d is None:
        snap_90d = sim.snapshot_90d()

    accounted = sum(sim.resolved.values()) + len(sim.unseen) + len(sim.deferred_due)
    assert accounted == len(events), f"Counter mismatch: {accounted} != {len(events)}"
    return {
        **snap_90d,
        "after_drain_unseen": len(sim.unseen),
        "after_drain_deferred": len(sim.deferred_due),
        "after_drain_unique_required_total": len(sim.unique_required_total_all),
        "counter_consistent": accounted == len(events),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="A31/A33/A34 reproducible SQL + simulation experiment")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--sql-benchmark", action="store_true",
                        help="Explicitly run the isolated PostgreSQL microbenchmark.")
    parser.add_argument("--cluster-admin-dsn", default="",
                        help="Explicit local PostgreSQL control DSN for creating an ephemeral DB.")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--skip-simulation", action="store_true")
    parser.add_argument("--batch-sql-s", type=float, default=0.428)
    parser.add_argument("--empty-sql-s", type=float, default=0.023)
    args = parser.parse_args(argv)

    sql_bench = None
    if args.sql_benchmark:
        sql_bench = run_sql_benchmark_suite(args.cluster_admin_dsn, repeats=args.repeats)
        batch_s = sql_bench["scenarios"]["missing_200"]["median_wall_s"]
        empty_s = sql_bench["scenarios"]["deferred_226_due"]["empty_pass"]["wall_s"]
    else:
        batch_s = args.batch_sql_s
        empty_s = args.empty_sql_s

    results: list[dict[str, Any]] = []
    streams: dict[str, str] = {}
    if not args.skip_simulation:
        profiles = ["low_load", "bursty_long_sync", "names_dominated", "mixed"]
        scales = [30000, 100000]
        variants = ["200_daily", "500_daily", "30m", "15m", "adaptive"]
        for scale in scales:
            for profile in profiles:
                events, checksum = generate_stream(profile, scale, seed=args.seed)
                streams[f"{scale}:{profile}"] = checksum
                for variant in variants:
                    metrics = simulate_variant(
                        events, variant, profile, batch_sql_s=batch_s, empty_sql_s=empty_s,
                    )
                    results.append({"scale": scale, "profile": profile, "variant": variant, **metrics})

    output = {
        "seed": args.seed,
        "sql_experiment": sql_bench,
        "calibration": {"batch_sql_s": batch_s, "empty_sql_s": empty_s},
        "stream_sha256": streams,
        "model_results": results,
    }
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
