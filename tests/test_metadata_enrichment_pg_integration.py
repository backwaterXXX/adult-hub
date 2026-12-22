"""PostgreSQL integration & concurrency tests for Stage 6D.4 (run ONLY on disposable PG).

NOT executed in no-DB rounds. Run against a disposable PostgreSQL container:
    PYTHONPATH=".:tests" ADULT_HUB_REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=... \
        python -m unittest -v tests.test_metadata_enrichment_pg_integration
"""

from __future__ import annotations

import json
import threading
import time
import tracemalloc
import unittest
from unittest.mock import patch

from psycopg.types.json import Jsonb

from common import db
from common import metadata_enrichment as me
from common.metadata_enrichment import (
    apply_enrichment_batch,
    approve_enrichment_plan,
    compute_gap_report,
    filter_with_processing_state,
    plan_enrichment_batch,
    rollback_enrichment_batch,
)
from common.processing_state import input_version, record_attempt
from tests.pg_helper import PgTestCase


class MetadataEnrichmentPgIntegrationTest(PgTestCase):
    def _seed_video(self, video_id: str, *, plot: str = "", studio: str = "", categories=None, performers=None, duration: int = 1800, scene_ext: str | None = "scene-1") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos "
                "(id, provider, title, plot, studio, categories, performers, tags, thumbnail, duration, scene_match_source, scene_match_external_id, scene_matched_at) "
                "VALUES (%s, 'telegram', %s, %s, %s, %s, %s, '[]'::jsonb, 'https://cdn.example/t.jpg', %s, %s, %s, CASE WHEN %s::text IS NOT NULL THEN CURRENT_TIMESTAMP ELSE NULL END)",
                (
                    video_id, f"Title {video_id}", plot, studio,
                    Jsonb(categories or []), Jsonb(performers or []), duration,
                    "stashdb" if scene_ext else None, scene_ext, scene_ext,
                ),
            )

    def _seed_dup(self, keeper_id: str, loser_id: str, video_snapshot: dict) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions "
                "(loser_id, keeper_id, operation_id, state, created_at, snapshot, evidence) "
                "VALUES (%s, %s, 'op-1', 'active', CURRENT_TIMESTAMP, %s, 'same_scene')",
                (loser_id, keeper_id, json.dumps({"video": video_snapshot})),
            )

    def _make_approved_batch(self, batch_id: str, *, video_limit: int = 5, approved_aliases=None, max_dups_per_keeper: int = 50) -> str:
        preview = plan_enrichment_batch(
            self.conn, batch_id=batch_id, video_limit=video_limit, scan_limit=50,
            conflict_limit=20, max_dups_per_keeper=max_dups_per_keeper, approved_aliases=approved_aliases,
        )
        approve_enrichment_plan(self.conn, preview, expected_hash=preview["plan_hash"])
        return preview["plan_hash"]

    def _wait_for_exact_block(self, waiter_pid: int, blocker_pid: int, timeout: float = 5.0) -> bool:
        """Confirm that ``waiter_pid`` is specifically blocked by ``blocker_pid``."""
        deadline = time.monotonic() + timeout
        obs = db.connect(self.db_url)
        try:
            while time.monotonic() < deadline:
                row = obs.execute(
                    "SELECT %s = ANY(pg_blocking_pids(%s))",
                    (blocker_pid, waiter_pid),
                ).fetchone()
                if row and row[0] is True:
                    return True
                time.sleep(0.05)
            return False
        finally:
            obs.close()

    def _run_two_real_ops(self, batch_id: str, first_hook_target: str, first_fn, second_fn):
        """Run two REAL operations on independent connections with exact PID block verification."""
        first_locked = threading.Event()
        release_first = threading.Event()
        pids: dict[str, int] = {}
        results: dict[str, object] = {}
        errors: dict[str, BaseException] = {}
        orig_hook = getattr(me, first_hook_target)

        def paused_hook(*args, **kwargs):
            if not first_locked.is_set() and threading.current_thread().name == "op-first":
                first_locked.set()
                release_first.wait(timeout=8.0)
            return orig_hook(*args, **kwargs)

        def run_first() -> None:
            c = db.connect(self.db_url)
            try:
                c.execute("SET lock_timeout = '5s'")
                pids["first"] = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                results["first"] = first_fn(c)
            except BaseException as exc:
                errors["first"] = exc
            finally:
                release_first.set()
                c.close()

        def run_second() -> None:
            c = db.connect(self.db_url)
            try:
                c.execute("SET lock_timeout = '5s'")
                pids["second"] = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                results["second"] = second_fn(c)
            except BaseException as exc:
                errors["second"] = exc
            finally:
                c.close()

        t1 = threading.Thread(target=run_first, name="op-first")
        t2 = threading.Thread(target=run_second, name="op-second")
        with patch.object(me, first_hook_target, side_effect=paused_hook):
            try:
                t1.start()
                self.assertTrue(first_locked.wait(timeout=5.0), f"first op ({batch_id}) never reached lock hook")
                t2.start()
                deadline = time.monotonic() + 5.0
                while "second" not in pids and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertIn("first", pids)
                self.assertIn("second", pids)
                self.assertTrue(
                    self._wait_for_exact_block(pids["second"], pids["first"], timeout=5.0),
                    f"second PID {pids.get('second')} was not blocked by first PID {pids.get('first')}",
                )
            finally:
                release_first.set()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)
        self.assertFalse(t1.is_alive(), "first thread leaked")
        self.assertFalse(t2.is_alive(), "second thread leaked")
        return results, errors

    def test_concurrent_apply_apply_serialized_on_real_connections(self) -> None:
        self._seed_video("ka1", scene_ext="sa-1")
        self._seed_dup("ka1", "la1", {"id": "la1", "duration": 1800, "plot": "Race plot", "scene_match_source": "stashdb", "scene_match_external_id": "sa-1"})
        ph = self._make_approved_batch("race-apply-apply")
        results, errors = self._run_two_real_ops(
            "race-apply-apply",
            "_lock_batch_resources",
            lambda c: apply_enrichment_batch(c, batch_id="race-apply-apply", plan_hash=ph),
            lambda c: apply_enrichment_batch(c, batch_id="race-apply-apply", plan_hash=ph),
        )
        self.assertEqual(errors, {})
        self.assertEqual(results["first"]["applied_videos"], 1)
        self.assertTrue(results["second"]["already_completed"])
        self.assertEqual(results["second"]["applied_videos"], 0)
        audit_cnt = self.conn.execute("SELECT count(*) FROM admin_audit_events WHERE split_part(event_key, ':', 2) = 'race-apply-apply'").fetchone()[0]
        self.assertEqual(audit_cnt, 1)

    def test_concurrent_apply_then_rollback_serialized(self) -> None:
        self._seed_video("kar1", scene_ext="sar-1")
        self._seed_dup("kar1", "lar1", {"id": "lar1", "duration": 1800, "plot": "AR plot", "scene_match_source": "stashdb", "scene_match_external_id": "sar-1"})
        ph = self._make_approved_batch("race-apply-then-rb")
        results, errors = self._run_two_real_ops(
            "race-apply-then-rb",
            "_lock_batch_resources",
            lambda c: apply_enrichment_batch(c, batch_id="race-apply-then-rb", plan_hash=ph),
            lambda c: rollback_enrichment_batch(c, batch_id="race-apply-then-rb"),
        )
        self.assertEqual(errors, {})
        self.assertEqual(results["first"]["applied_videos"], 1)
        self.assertEqual(results["second"]["reverted_videos"], 1)
        self.assertEqual(results["second"]["status"], "rolled_back")
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'kar1'").fetchone()[0], "")

    def test_concurrent_rollback_then_apply_serialized_blocks_reapply(self) -> None:
        self._seed_video("kra1", scene_ext="sra-1")
        self._seed_dup("kra1", "lra1", {"id": "lra1", "duration": 1800, "plot": "RA plot", "scene_match_source": "stashdb", "scene_match_external_id": "sra-1"})
        ph = self._make_approved_batch("race-rb-then-apply")
        apply_enrichment_batch(self.conn, batch_id="race-rb-then-apply", plan_hash=ph)
        results, errors = self._run_two_real_ops(
            "race-rb-then-apply",
            "_load_keepers",
            lambda c: rollback_enrichment_batch(c, batch_id="race-rb-then-apply"),
            lambda c: apply_enrichment_batch(c, batch_id="race-rb-then-apply", plan_hash=ph),
        )
        self.assertEqual(results["first"]["reverted_videos"], 1)
        self.assertIn("second", errors)
        self.assertIn("rolled back", str(errors["second"]).lower())
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'kra1'").fetchone()[0], "")

    def test_concurrent_rollback_rollback_and_repeated_partial_preservation(self) -> None:
        self._seed_video("krr1", scene_ext="srr-1")
        self._seed_dup("krr1", "lrr1", {"id": "lrr1", "duration": 1800, "plot": "RR plot", "scene_match_source": "stashdb", "scene_match_external_id": "srr-1"})
        ph = self._make_approved_batch("race-rb-rb")
        apply_enrichment_batch(self.conn, batch_id="race-rb-rb", plan_hash=ph)
        with self.conn:
            self.conn.execute("INSERT INTO video_metadata_overrides (video_id, fields, revision) VALUES ('krr1', %s, 1)", (Jsonb({"plot": "Manual"}),))
        results, errors = self._run_two_real_ops(
            "race-rb-rb",
            "_load_keepers",
            lambda c: rollback_enrichment_batch(c, batch_id="race-rb-rb"),
            lambda c: rollback_enrichment_batch(c, batch_id="race-rb-rb"),
        )
        self.assertEqual(errors, {})
        self.assertEqual(results["first"]["status"], "rolled_back_partial")
        self.assertTrue(results["first"]["partial"])
        self.assertEqual(results["second"]["status"], "rolled_back_partial")
        self.assertTrue(results["second"]["partial"])
        self.assertEqual(results["second"]["current_call"]["already_rolled_back"], 1)
        third = rollback_enrichment_batch(self.conn, batch_id="race-rb-rb")
        self.assertEqual(third["status"], "rolled_back_partial")
        self.assertTrue(third["partial"])
        plan_res = json.loads(self.conn.execute("SELECT result FROM admin_operation_plans WHERE plan_id = 'race-rb-rb'").fetchone()[0])
        self.assertTrue(plan_res["partial"])
        self.assertEqual(plan_res["preserved_manual_edits"], 1)

    def test_apply_defers_film_when_120_donors_added_after_preview_mixed_batch(self) -> None:
        self._seed_video("kmix_bad", scene_ext="smix-1")
        self._seed_dup("kmix_bad", "lmix_0", {"id": "lmix_0", "duration": 1800, "plot": "Plot Bad", "scene_match_source": "stashdb", "scene_match_external_id": "smix-1"})
        self._seed_video("kmix_ok", scene_ext="smix-2")
        self._seed_dup("kmix_ok", "lmix_ok", {"id": "lmix_ok", "duration": 1800, "plot": "Plot OK", "scene_match_source": "stashdb", "scene_match_external_id": "smix-2"})
        ph = self._make_approved_batch("mixed-120", max_dups_per_keeper=50)
        for j in range(1, 121):
            self._seed_dup("kmix_bad", f"lmix_{j:04d}", {"id": f"lmix_{j:04d}", "duration": 1800, "plot": "Plot Bad", "scene_match_source": "stashdb", "scene_match_external_id": "smix-1"})
        applied = apply_enrichment_batch(self.conn, batch_id="mixed-120", plan_hash=ph)
        self.assertEqual(applied["applied_videos"], 1)
        self.assertTrue(any(s["video_id"] == "kmix_bad" and s["reason"] == "deferred_incomplete_duplicate_evidence" for s in applied["skipped"]))
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'kmix_bad'").fetchone()[0], "")
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'kmix_ok'").fetchone()[0], "Plot OK")

    def test_concurrent_donor_update_blocks_stale_apply_on_real_connections(self) -> None:
        # Donor ID 'a_donor' < keeper ID 'z_keeper' exercises canonical lock order too.
        self._seed_video("z_keeper", scene_ext="s-donor-race")
        self._seed_video("a_donor", plot="Original", scene_ext="s-donor-race")
        self._seed_dup("z_keeper", "a_donor", {
            "id": "a_donor", "duration": 1800, "plot": "Original",
            "scene_match_source": "stashdb", "scene_match_external_id": "s-donor-race",
        })
        ph = self._make_approved_batch("donor-race-real")
        donor_updated = threading.Event()
        release_updater = threading.Event()
        pids: dict[str, int] = {}
        results: dict[str, dict] = {}
        errors: dict[str, BaseException] = {}

        def update_donor() -> None:
            c = db.connect(self.db_url)
            try:
                c.execute("SET lock_timeout = '5s'")
                pids["updater"] = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                c.execute("UPDATE videos SET plot = 'Updated concurrently' WHERE id = 'a_donor'")
                # Signal strictly AFTER UPDATE and BEFORE commit so apply blocks on a_donor's row lock.
                donor_updated.set()
                release_updater.wait(timeout=8.0)
                c.commit()
            except BaseException as exc:
                c.rollback()
                errors["updater"] = exc
            finally:
                donor_updated.set()
                release_updater.set()
                c.close()

        def run_apply() -> None:
            c = db.connect(self.db_url)
            try:
                c.execute("SET lock_timeout = '5s'")
                pids["apply"] = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                results["apply"] = apply_enrichment_batch(c, batch_id="donor-race-real", plan_hash=ph)
            except BaseException as exc:
                errors["apply"] = exc
            finally:
                c.close()

        t_upd = threading.Thread(target=update_donor, name="donor-updater")
        t_app = threading.Thread(target=run_apply, name="apply-runner")
        try:
            t_upd.start()
            self.assertTrue(donor_updated.wait(timeout=5.0), "updater never completed UPDATE before commit")
            t_app.start()
            deadline = time.monotonic() + 5.0
            while "apply" not in pids and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn("updater", pids)
            self.assertIn("apply", pids)
            self.assertTrue(
                self._wait_for_exact_block(pids["apply"], pids["updater"], timeout=5.0),
                f"apply PID {pids.get('apply')} was not blocked by updater PID {pids.get('updater')}",
            )
        finally:
            release_updater.set()
            t_upd.join(timeout=10.0)
            t_app.join(timeout=10.0)

        self.assertFalse(t_upd.is_alive())
        self.assertFalse(t_app.is_alive())
        self.assertEqual(errors, {})
        self.assertEqual(results["apply"]["applied_videos"], 0)
        self.assertTrue(any(s["reason"] == "donor_value_changed" for s in results["apply"]["skipped"]))
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'a_donor'").fetchone()[0], "Updated concurrently")
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'z_keeper'").fetchone()[0], "")
        audit_cnt = self.conn.execute(
            "SELECT count(*) FROM admin_audit_events WHERE split_part(event_key, ':', 2) = 'donor-race-real'"
        ).fetchone()[0]
        self.assertEqual(audit_cnt, 0)

    def test_studio_alias_preview_approve_apply_pg(self) -> None:
        self._seed_video("ka_alias", scene_ext="sa-alias")
        self._seed_dup("ka_alias", "la_alias", {
            "id": "la_alias", "duration": 1800, "studio": "men at play",
            "scene_match_source": "stashdb", "scene_match_external_id": "sa-alias",
        })
        ph = self._make_approved_batch("alias-pg", approved_aliases={"Men At Play": "MenAtPlay"})
        res = apply_enrichment_batch(self.conn, batch_id="alias-pg", plan_hash=ph)
        self.assertEqual(res["applied_videos"], 1)
        self.assertEqual(self.conn.execute("SELECT studio FROM videos WHERE id = 'ka_alias'").fetchone()[0], "MenAtPlay")

    def test_plan_expiry_boundaries_before_exact_after(self) -> None:
        self._seed_video("kb1", scene_ext="sb-1")
        self._seed_dup("kb1", "lb1", {"id": "lb1", "duration": 1800, "plot": "B plot", "scene_match_source": "stashdb", "scene_match_external_id": "sb-1"})
        ph = self._make_approved_batch("exp-bound")
        # After expiry -> rejected
        with self.conn:
            self.conn.execute("UPDATE admin_operation_plans SET expires_at = clock_timestamp() - interval '1 second' WHERE plan_id = 'exp-bound'")
        with self.assertRaises(ValueError):
            apply_enrichment_batch(self.conn, batch_id="exp-bound", plan_hash=ph)
        # Exact boundary (expires_at <= clock_timestamp()) -> rejected
        with self.conn:
            self.conn.execute("UPDATE admin_operation_plans SET expires_at = clock_timestamp() WHERE plan_id = 'exp-bound'")
        with self.assertRaises(ValueError):
            apply_enrichment_batch(self.conn, batch_id="exp-bound", plan_hash=ph)
        # Well before expiry -> succeeds
        with self.conn:
            self.conn.execute("UPDATE admin_operation_plans SET expires_at = clock_timestamp() + interval '5 minutes' WHERE plan_id = 'exp-bound'")
        ok_res = apply_enrichment_batch(self.conn, batch_id="exp-bound", plan_hash=ph)
        self.assertEqual(ok_res["applied_videos"], 1)

    def test_immutable_plan_hash_limit_5_of_12_and_post_rollback_lock(self) -> None:
        for i in range(12):
            vid = f"k{i:02d}"
            self._seed_video(vid, scene_ext=f"s-{i}")
            self._seed_dup(vid, f"l{i:02d}", {"id": f"l{i:02d}", "duration": 1800, "plot": f"Plot {i}", "scene_match_source": "stashdb", "scene_match_external_id": f"s-{i}"})
        ph = self._make_approved_batch("batch-A", video_limit=5)
        first = apply_enrichment_batch(self.conn, batch_id="batch-A", plan_hash=ph)
        self.assertEqual(first["applied_videos"], 5)
        second = apply_enrichment_batch(self.conn, batch_id="batch-A", plan_hash=ph)
        self.assertTrue(second["already_completed"])
        rb = rollback_enrichment_batch(self.conn, batch_id="batch-A")
        self.assertEqual(rb["reverted_videos"], 5)
        with self.assertRaises(ValueError):
            apply_enrichment_batch(self.conn, batch_id="batch-A", plan_hash=ph)

    def test_apply_expires_while_waiting_on_plan_lock_via_clock_timestamp(self) -> None:
        self._seed_video("kw1", scene_ext="sw-1")
        self._seed_dup("kw1", "lw1", {"id": "lw1", "duration": 1800, "plot": "Expire race", "scene_match_source": "stashdb", "scene_match_external_id": "sw-1"})
        ph = self._make_approved_batch("exp-wait")
        with self.conn:
            self.conn.execute("UPDATE admin_operation_plans SET expires_at = clock_timestamp() + interval '0.4 seconds' WHERE plan_id = 'exp-wait'")
        holder = db.connect(self.db_url)
        waiter_pid: list[int] = []
        errors: list[Exception] = []
        try:
            holder_pid = int(holder.execute("SELECT pg_backend_pid()").fetchone()[0])
            holder.execute("SELECT plan_id FROM admin_operation_plans WHERE plan_id = 'exp-wait' FOR UPDATE").fetchone()

            def waiter() -> None:
                c = db.connect(self.db_url)
                try:
                    c.execute("SET lock_timeout = '5s'")
                    waiter_pid.append(int(c.execute("SELECT pg_backend_pid()").fetchone()[0]))
                    apply_enrichment_batch(c, batch_id="exp-wait", plan_hash=ph)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    c.close()

            t = threading.Thread(target=waiter)
            t.start()
            while not waiter_pid:
                time.sleep(0.02)
            self.assertTrue(self._wait_for_exact_block(waiter_pid[0], holder_pid))
            time.sleep(0.55)
            holder.commit()
            t.join(10)
        finally:
            holder.close()
        self.assertEqual(len(errors), 1)
        self.assertIn("expired", str(errors[0]).lower())

    def test_exception_after_video_update_rolls_back_atomically_and_retry_succeeds(self) -> None:
        self._seed_video("kcrash", scene_ext="s-crash")
        self._seed_dup("kcrash", "lcrash", {"id": "lcrash", "duration": 1800, "plot": "Crash plot", "scene_match_source": "stashdb", "scene_match_external_id": "s-crash"})
        ph = self._make_approved_batch("crash-batch")
        with patch("common.metadata_enrichment._record_batch_audit", side_effect=RuntimeError("simulated crash")):
            with self.assertRaises(RuntimeError):
                apply_enrichment_batch(self.conn, batch_id="crash-batch", plan_hash=ph)
        self.assertEqual(self.conn.execute("SELECT plot FROM videos WHERE id = 'kcrash'").fetchone()[0], "")
        retry = apply_enrichment_batch(self.conn, batch_id="crash-batch", plan_hash=ph)
        self.assertEqual(retry["applied_videos"], 1)

    def test_proposal_queuing_idempotent_on_retry(self) -> None:
        self._seed_video("kq1", studio="Studio A", scene_ext="sq-1")
        self._seed_dup("kq1", "lq1", {"id": "lq1", "duration": 1800, "plot": "Plot Q", "studio": "Studio B", "scene_match_source": "stashdb", "scene_match_external_id": "sq-1"})
        ph = self._make_approved_batch("prop-idem")
        first = apply_enrichment_batch(self.conn, batch_id="prop-idem", plan_hash=ph, queue_conflicts=True, proposal_limit=5)
        self.assertEqual(first["conflicts_queued"], 1)
        second = apply_enrichment_batch(self.conn, batch_id="prop-idem", plan_hash=ph, queue_conflicts=True, proposal_limit=5)
        self.assertTrue(second["already_completed"])
        self.assertEqual(second["conflicts_queued"], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM video_proposals WHERE video_id = 'kq1'").fetchone()[0], 1)

    def test_scale_5_videos_bounded_page_and_proposal_limits(self) -> None:
        for i in range(40):
            vid = f"sb{i:04d}"
            self._seed_video(vid, studio=f"SA{i}", scene_ext=f"sb-{i}")
            self._seed_dup(vid, f"slb{i:04d}", {
                "id": f"slb{i:04d}", "duration": 1800, "title": f"TB{i}", "plot": f"PB{i}",
                "studio": f"SB{i}", "date_released": "2022-01-01", "categories": ["CB"],
                "tags": ["TB"], "scene_match_source": "stashdb", "scene_match_external_id": f"sb-{i}",
            })
        preview = plan_enrichment_batch(
            self.conn, batch_id="pg-bounded-5", video_limit=5, scan_limit=20,
            conflict_limit=20, suggestion_limit=10,
        )
        self.assertEqual(preview["summary"]["videos_to_update"], 5)
        self.assertLessEqual(preview["summary"]["conflicts_returned"], 20)
        self.assertLessEqual(preview["summary"]["review_suggestions_returned"], 10)
        record_attempt(self.conn, "sb0000", "metadata_automation", input_version=input_version("Title sb0000", "", "SA0", [], [], ""), algorithm_version="stage6-v3", outcome="done")
        self.conn.commit()
        report = compute_gap_report(self.conn, scan_limit=10)
        self.assertEqual(report["global_counts"]["total_videos"], 40)
        to_proc, skipped = filter_with_processing_state(self.conn, [{"id": "sb0000", "title": "Title sb0000", "plot": "", "studio": "SA0", "categories": [], "tags": [], "date_released": ""}])
        self.assertEqual(to_proc, [])
        self.assertEqual(skipped.get("already_done"), 1)

    def test_scale_10000_unique_conflicts_paginated_and_explain(self) -> None:
        # Bulk-seed 5,000 keepers in 2 batched transactions (instead of 10,000 separate transactions).
        video_rows = [
            (f"sc{i:04d}", f"Title A {i}", f"Plot {i}", f"StudioA{i}", f"s-{i}")
            for i in range(5000)
        ]
        dup_rows = [
            (
                f"sl{i:04d}", f"sc{i:04d}",
                json.dumps({"video": {
                    "id": f"sl{i:04d}", "duration": 1800, "title": f"Title B {i}",
                    "plot": f"Plot {i}", "studio": f"StudioB{i}",
                    "date_released": "2022-01-01", "categories": ["Cat"], "tags": ["Tag"],
                    "scene_match_source": "stashdb", "scene_match_external_id": f"s-{i}",
                }}),
            )
            for i in range(5000)
        ]
        with self.conn:
            self.conn.executemany(
                "INSERT INTO videos "
                "(id, provider, title, plot, studio, categories, performers, tags, date_released, thumbnail, duration, scene_match_source, scene_match_external_id, scene_matched_at) "
                "VALUES (%s, 'telegram', %s, %s, %s, '[\"Cat\"]'::jsonb, '[]'::jsonb, '[\"Tag\"]'::jsonb, '2022-01-01', 'https://cdn.example/t.jpg', 1800, 'stashdb', %s, CURRENT_TIMESTAMP)",
                video_rows,
            )
            self.conn.executemany(
                "INSERT INTO video_duplicate_decisions "
                "(loser_id, keeper_id, operation_id, state, created_at, snapshot, evidence) "
                "VALUES (%s, %s, 'op-scale', 'active', CURRENT_TIMESTAMP, %s, 'same_scene')",
                dup_rows,
            )

        observed: set[tuple[str, str]] = set()
        cursor = None
        seen_cursors: set[str] = set()
        pages = 0
        query_count = 0
        orig_execute = self.conn.execute

        def counting_execute(sql, params=None):
            nonlocal query_count
            query_count += 1
            return orig_execute(sql, params)

        tracemalloc.start()
        with patch.object(self.conn, "execute", side_effect=counting_execute):
            while True:
                pages += 1
                preview = plan_enrichment_batch(
                    self.conn, batch_id=f"pg-10k-p{pages}",
                    video_limit=100, scan_limit=100, conflict_limit=250,
                    suggestion_limit=0, after_video_id=cursor,
                )
                self.assertEqual(preview["summary"]["conflicts_truncated"], 0)
                for conflict in preview["conflicts"]:
                    pair = (str(conflict["video_id"]), str(conflict["field"]))
                    self.assertNotIn(pair, observed)
                    observed.add(pair)
                cursor = preview["next_cursor"]
                if cursor is None:
                    break
                self.assertNotIn(cursor, seen_cursors)
                seen_cursors.add(cursor)
        _cur, py_peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        expected = {(f"sc{i:04d}", field) for i in range(5000) for field in ("title", "studio")}
        self.assertEqual(len(observed), 10_000)
        self.assertEqual(observed, expected)
        self.assertEqual(pages, 50)
        self.assertLessEqual(query_count, 50 * 8)
        self.assertLess(py_peak_bytes, 64 * 1024 * 1024)

        # EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) on the actual snapshot-joining window query used by preview/apply.
        explain_raw = self.conn.execute(
            """
            EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
            WITH ranked AS (
                SELECT d.keeper_id, d.loser_id, d.evidence, d.snapshot,
                       ROW_NUMBER() OVER (PARTITION BY d.keeper_id ORDER BY d.loser_id) AS rn
                FROM video_duplicate_decisions d
                WHERE d.state = 'active' AND d.snapshot IS NOT NULL AND d.keeper_id = ANY(%s)
            )
            SELECT r.keeper_id, r.loser_id, r.evidence, r.snapshot,
                   lv.id IS NOT NULL AS live_exists
            FROM ranked r
            LEFT JOIN videos lv ON lv.id = r.loser_id
            LEFT JOIN video_metadata_overrides lo ON lo.video_id = r.loser_id
            WHERE r.rn <= 51
            ORDER BY r.keeper_id, r.loser_id
            """,
            ([f"sc{i:04d}" for i in range(100)],),
        ).fetchone()[0]
        explain_doc = json.loads(explain_raw) if isinstance(explain_raw, str) else explain_raw
        plan_node = explain_doc[0]["Plan"]
        self.assertIn("Actual Total Time", plan_node)
        self.assertIn("Actual Rows", plan_node)
        self.assertIn("Shared Hit Blocks", plan_node)
        self.assertLess(float(plan_node["Actual Total Time"]), 5000.0)
        self.assertEqual(int(plan_node["Actual Rows"]), 100)
        # Note: container/server RSS & cgroup memory are measured externally during 6D.4, not via Python tracemalloc.

    def test_categories_audit_snapshot_channel_fallback_and_norm_gap_report(self) -> None:
        from common.admin_audit_events import list_change_events

        # 1. Normalized junk_studio_matches_channel (P1.3) on real PostgreSQL regex engine
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, plot, studio, channel_name, categories, performers, tags, thumbnail, duration, scene_match_source, scene_match_external_id, scene_matched_at) "
                "VALUES "
                "('g1', 'telegram', 'T1', '', '🔥 AAEN Naughty & Horny!', 'naughty horny', '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 'https://cdn.example/t.jpg', 1800, 'stashdb', 'sg-1', CURRENT_TIMESTAMP),"
                "('g2', 'telegram', 'T2', '', 'MenAtPlay', 'AAEN Naughty', '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 'https://cdn.example/t.jpg', 1800, 'stashdb', 'sg-2', CURRENT_TIMESTAMP),"
                "('g3', 'telegram', 'T3', '', '!!!', '', '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 'https://cdn.example/t.jpg', 1800, 'stashdb', 'sg-3', CURRENT_TIMESTAMP)"
            )
        report = compute_gap_report(self.conn, scan_limit=10)
        self.assertEqual(report["global_counts"]["junk_studio_matches_channel"], 1)

        # 2. Historical snapshot missing channel_name resolves via video_sources/videos (P1.2)
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_sources (video_id, source_id, provider, channel_id, priority, is_active, created_at) "
                "VALUES ('g2', 'telegram:-100555666:99:docB', 'telegram', '-100555666', 1, 1, CURRENT_TIMESTAMP)"
            )
            self.conn.execute(
                "UPDATE videos SET channel_name = 'Channel One' WHERE id = 'g2'"
            )
        self._seed_dup("g3", "telegram:-100555666:10:docA", {
            "id": "telegram:-100555666:10:docA",
            "duration": 1800,
            "studio": "Channel One",
            "categories": ["Action"],
            "scene_match_source": "stashdb",
            "scene_match_external_id": "sg-3",
        })
        preview = plan_enrichment_batch(self.conn, batch_id="pg-p12-cat", video_ids=["g3"], video_limit=5, scan_limit=5)
        self.assertEqual(len(preview["candidates"]), 1)
        filled_fields = [f["field"] for f in preview["candidates"][0]["fills"]]
        self.assertNotIn("studio", filled_fields)
        self.assertIn("categories", filled_fields)

        # 3. categories change is preserved by list_change_events
        approve_enrichment_plan(self.conn, preview, expected_hash=preview["plan_hash"])
        applied = apply_enrichment_batch(self.conn, batch_id="pg-p12-cat", plan_hash=preview["plan_hash"])
        self.assertEqual(applied["applied_videos"], 1)
        events = list_change_events(self.conn, event_type="metadata_update", query="g3")
        self.assertEqual(len(events["items"]), 1)
        self.assertIn("categories", events["items"][0]["changes"])
        self.assertEqual(events["items"][0]["changes"]["categories"]["after"], ["Action"])

    def test_concurrency_hardening_proposal_race_phash_share_and_rule_lock(self) -> None:
        # 1. Two DIFFERENT batches concurrently queuing the SAME conflict must produce exactly 1 proposal
        self._seed_video("cr1", studio="StudioA", scene_ext="scr-1")
        self._seed_dup("cr1", "lcr1", {
            "id": "lcr1", "duration": 1800, "title": "Title cr1", "studio": "StudioB",
            "scene_match_source": "stashdb", "scene_match_external_id": "scr-1",
        })
        ph_a = self._make_approved_batch("race-batch-a", video_limit=5)
        ph_b = self._make_approved_batch("race-batch-b", video_limit=5)
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}
        errors: dict[str, BaseException] = {}

        def _worker(name: str, bid: str, ph: str) -> None:
            c = db.connect(self.db_url)
            try:
                barrier.wait(timeout=5)
                results[name] = apply_enrichment_batch(
                    c, batch_id=bid, plan_hash=ph, queue_conflicts=True, proposal_limit=5
                )
            except BaseException as exc:
                errors[name] = exc
            finally:
                c.close()

        t1 = threading.Thread(target=_worker, args=("a", "race-batch-a", ph_a))
        t2 = threading.Thread(target=_worker, args=("b", "race-batch-b", ph_b))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, {})
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_proposals WHERE video_id = 'cr1'").fetchone()[0],
            1,
        )

        # 2. Post-lock re-probe catches a duplicate inserted between step 2 and step 5 (READ COMMITTED)
        self._seed_video("cp1", plot="", scene_ext="scp-1")
        self._seed_dup("cp1", "lcp1", {
            "id": "lcp1", "duration": 1800, "plot": "Plot1",
            "scene_match_source": "stashdb", "scene_match_external_id": "scp-1",
        })
        orig_probe = me._probe_bounded_donors
        calls = {"n": 0}

        def _inject_late_dup(conn, ordered_keepers, *, max_dups_per_keeper):
            calls["n"] += 1
            if calls["n"] == 3 and "cp1" in ordered_keepers:
                other = db.connect(self.db_url)
                try:
                    with other:
                        other.execute(
                            "INSERT INTO video_duplicate_decisions "
                            "(loser_id, keeper_id, operation_id, state, created_at, snapshot, evidence) "
                            "VALUES ('lcp2', 'cp1', 'op-late', 'active', CURRENT_TIMESTAMP, %s, 'same_scene')",
                            (json.dumps({"video": {"id": "lcp2", "duration": 1800, "plot": "Late", "scene_match_source": "stashdb", "scene_match_external_id": "scp-1"}}),),
                        )
                finally:
                    other.close()
            return orig_probe(conn, ordered_keepers, max_dups_per_keeper=max_dups_per_keeper)

        with patch.object(me, "_probe_bounded_donors", side_effect=_inject_late_dup):
            _locked, dups, _pre, incomplete = me._lock_batch_resources(self.conn, ["cp1"], max_dups_per_keeper=50)
        self.assertIn("cp1", incomplete)
        self.assertNotIn("cp1", dups)
        self.conn.rollback()

        # 3. _load_keepers(for_update=True) locks PHASH rows with FOR SHARE and reads them cleanly
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint, computed_at) "
                "VALUES ('cp1', 'PHASH', '0123456789abcdef', CURRENT_TIMESTAMP) "
                "ON CONFLICT (video_id, algorithm) DO UPDATE SET fingerprint = EXCLUDED.fingerprint"
            )
        locked_k = me._load_keepers(self.conn, ["cp1"], for_update=True)
        self.assertEqual(locked_k["cp1"]["phash"], "0123456789abcdef")

        # 4. automation_rules FOR SHARE blocks concurrent disable until apply transaction finishes
        with self.conn:
            self.conn.execute(
                "INSERT INTO automation_rules (rule_id, decision, title, reason, enabled) "
                "VALUES ('auto_apply.published_metadata', 'auto_apply', 'Published metadata', 'PG concurrency test', true) "
                "ON CONFLICT (rule_id) DO UPDATE SET enabled = true"
            )
        rule_locked = threading.Event()
        release_rule = threading.Event()
        holder_pid: dict[str, int] = {}
        updater_pid: dict[str, int] = {}
        blocked_ok = {"val": False}

        def _reader() -> None:
            c = db.connect(self.db_url)
            try:
                holder_pid["pid"] = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                self.assertTrue(me._automation_policy_enabled(c, for_share=True))
                rule_locked.set()
                release_rule.wait(timeout=5)
                c.commit()
            finally:
                c.close()

        def _disabler() -> None:
            c = db.connect(self.db_url)
            try:
                updater_pid["pid"] = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
                c.execute(
                    "UPDATE automation_rules SET enabled = false WHERE rule_id = 'auto_apply.published_metadata'"
                )
                c.commit()
            finally:
                c.close()

        tr = threading.Thread(target=_reader)
        tr.start()
        self.assertTrue(rule_locked.wait(timeout=5))
        td = threading.Thread(target=_disabler)
        td.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and "pid" not in updater_pid:
            time.sleep(0.02)
        if "pid" in updater_pid and "pid" in holder_pid:
            blocked_ok["val"] = self._wait_for_exact_block(updater_pid["pid"], holder_pid["pid"], timeout=4.0)
        release_rule.set()
        tr.join(timeout=10)
        td.join(timeout=10)
        self.assertTrue(blocked_ok["val"])
        self.assertFalse(me._automation_policy_enabled(self.conn))


if __name__ == "__main__":
    unittest.main()
