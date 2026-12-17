"""Safety & refusal tests for A33 benchmark isolation in tools/simulate_automation_a31.py."""

import os
import unittest
from unittest import mock

from common import db
from tools import simulate_automation_a31 as sim


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _AdminStub:
    autocommit = False

    def __init__(self, log: list[str]):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append(sql)
        if "SELECT current_database()" in sql:
            return FakeCursor([("postgres",)])
        if "FROM pg_tables" in sql:
            return FakeCursor([])
        return FakeCursor([])

    def close(self):
        pass


class _NonEmptyTargetStub:
    def __init__(self, admin_log: list[str], writes: list[str]):
        self.admin_log = admin_log
        self.writes = writes

    def execute(self, sql, params=None):
        if "CREATE TABLE" in sql or "INSERT" in sql:
            self.writes.append(sql)
        if "SELECT current_database()" in sql:
            return FakeCursor([(self.admin_log[2].split('"')[1],)])
        if "FROM pg_tables" in sql:
            return FakeCursor([(3,)])
        return FakeCursor([])

    def close(self):
        pass


class SimulateAutomationA33SafetyTest(unittest.TestCase):
    def test_default_invocation_never_connects_even_with_test_database_url(self) -> None:
        env = {
            "TEST_DATABASE_URL": "postgresql://u:p@127.0.0.1:5432/some_db",
            "DATABASE_URL": "postgresql://u:p@127.0.0.1:5432/prod_db",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(db, "connect", side_effect=AssertionError("DB must not be contacted")), \
             mock.patch.object(sim, "simulate_variant", return_value={
                 "arrivals_90d": 1, "end_backlog_90d": 0, "still_waiting_pct_90d": 0.0,
                 "max_backlog_90d": 1, "decisions_90d": 1, "re_evaluations_90d": 0,
                 "empty_passes_90d": 0, "total_passes_90d": 1, "sql_time_90d_s": 0.0,
                 "p50_wait_h_90d": 0.0, "p95_wait_h_90d": 0.0, "unique_required_seen_90d": 0,
                 "hidden_required_in_unseen_90d": 0, "days_gt5_required_90d": 0,
                 "after_drain_unseen": 0, "after_drain_deferred": 0,
                 "after_drain_unique_required_total": 0, "counter_consistent": True,
             }), \
             mock.patch("builtins.print"):
            sim.main([])

    def test_refuses_implicit_dsn_for_sql_benchmark(self) -> None:
        with mock.patch.dict(os.environ, {"TEST_DATABASE_URL": "postgresql://u:p@127.0.0.1:5432/db"}), \
             mock.patch.object(db, "connect", side_effect=AssertionError("DB must not be contacted")):
            with self.assertRaises(sim.BenchmarkSafetyError):
                sim.main(["--sql-benchmark"])

    def test_refuses_non_local_host_before_connect(self) -> None:
        with mock.patch.object(db, "connect", side_effect=AssertionError("DB must not be contacted")):
            with self.assertRaises(sim.BenchmarkSafetyError):
                sim.run_sql_benchmark_suite("postgresql://u:p@prod.example.com:5432/postgres")

    def test_refuses_foreign_populated_control_db_and_preserves_marker(self) -> None:
        marker_state = {"preserved": True, "executed_sql": []}

        class ForeignControlConn:
            autocommit = False

            def execute(self, sql, params=None):
                marker_state["executed_sql"].append(sql)
                if "CREATE DATABASE" in sql or "DROP DATABASE" in sql or "TRUNCATE" in sql:
                    marker_state["preserved"] = False
                if "SELECT current_database()" in sql:
                    return FakeCursor([("foreign_hub",)])
                if "FROM pg_tables" in sql:
                    return FakeCursor([("videos",)])
                return FakeCursor([])

            def close(self):
                pass

        with mock.patch.object(db, "connect", return_value=ForeignControlConn()):
            with self.assertRaises(sim.BenchmarkSafetyError):
                with sim.ephemeral_benchmark_db("postgresql://u:p@127.0.0.1:5432/foreign_hub"):
                    pass
        self.assertTrue(marker_state["preserved"])
        self.assertFalse(any("CREATE DATABASE" in s for s in marker_state["executed_sql"]))

    def test_refuses_non_empty_ephemeral_target_and_drops_nothing_unowned(self) -> None:
        admin_sql: list[str] = []
        target_writes: list[str] = []
        conns = [_AdminStub(admin_sql), _NonEmptyTargetStub(admin_sql, target_writes)]
        with mock.patch.object(db, "connect", side_effect=conns):
            with self.assertRaises(sim.BenchmarkSafetyError):
                with sim.ephemeral_benchmark_db("postgresql://u:p@127.0.0.1:5432/postgres"):
                    pass
        self.assertEqual(target_writes, [])
        self.assertFalse(any("DROP DATABASE" in s for s in admin_sql))

    def test_refuses_mismatched_ownership_marker_before_migration(self) -> None:
        class MismatchedOwnerConn:
            def execute(self, sql, params=None):
                if "SELECT current_database()" in sql:
                    return FakeCursor([("ah_agy_a33_1_deadbeef",)])
                if "to_regclass" in sql:
                    return FakeCursor([("public._ah_agy_a33_owner",)])
                if "FROM _ah_agy_a33_owner" in sql:
                    return FakeCursor([("other_run_id", "ah_agy_a33:other_run_id")])
                raise AssertionError(f"Unexpected write/query after mismatch: {sql}")

        with self.assertRaises(sim.BenchmarkSafetyError):
            sim.verify_ephemeral_ownership(
                MismatchedOwnerConn(), "ah_agy_a33_1_deadbeef", "expected_run_id",
            )

    def test_failed_create_database_does_not_attempt_drop(self) -> None:
        admin_sql = []

        class FailingCreateAdminConn:
            autocommit = False

            def execute(self, sql, params=None):
                admin_sql.append(sql)
                if "SELECT current_database()" in sql:
                    return FakeCursor([("postgres",)])
                if "FROM pg_tables" in sql:
                    return FakeCursor([])
                if "CREATE DATABASE" in sql:
                    raise RuntimeError("permission denied to create database")
                return FakeCursor([])

            def close(self):
                pass

        with mock.patch.object(db, "connect", return_value=FailingCreateAdminConn()):
            with self.assertRaises(RuntimeError):
                with sim.ephemeral_benchmark_db("postgresql://u:p@127.0.0.1:5432/postgres"):
                    pass
        self.assertFalse(any("DROP DATABASE" in s for s in admin_sql))
