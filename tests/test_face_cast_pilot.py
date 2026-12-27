"""Tests for A58: the reversible auto-cast pilot (shared qualification, identity-free
counters, hard apply cap, durable audit/undo) on synthetic data."""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import patch

from common import db, face_cast_pilot
from common.face_cast_auto import (
    dry_run_cast_qualification,
    dry_run_recent_qualifications,
    evaluate_and_apply_face_cast,
    normalize_source_key,
    revert_face_cast_decision,
)
from common.phash_schedule_face import load_face_cast_settings
from common.face_run_attribution import new_run_token
from common.video_face_evidence import load_moment_ledger, store_moments
from pg_helper import PgTestCase
from resolver import admin_v2_phash_cast


_KEPT_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "PYTHONPATH",
    "ADULT_HUB_TEST_PROFILE", "ADULT_HUB_REQUIRE_TEST_DATABASE", "CONFIG_PATH",
    "DATABASE_URL", "TEST_DATABASE_URL", "STANDALONE_DATABASE_URL",
    "TELEGRAM_FINGERPRINT_USAGE_PATH",
)


def _process_env(values: dict[str, str]) -> dict[str, str]:
    return {**{name: os.environ[name] for name in _KEPT_ENV if name in os.environ}, **values}


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class FaceCastPilotTest(PgTestCase):
    MODEL = "buffalo_l"
    FP = "0123456789abcdef"

    def _seed_ready_environment(
        self,
        *,
        video_id: str = "telegram:-100:20:1",
        job_id: str = "job-1",
        performer_id: str = "stashdb:alice",
        performer_name: str = "Alice Able",
        channel_name: str = "channel-alpha",
        title: str = "Clean Studio Scene",
        existing_cast: list[str] | None = None,
        run_id: str = "run-1",
        confirm_stashdb: bool = True,
        with_decision_row: bool = False,
        evidence: list[float] | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
            "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
            "VALUES (%s, 'telegram', %s, %s, 900, %s::jsonb, '[]'::jsonb, '[]'::jsonb, "
            "%s, %s, %s::jsonb) ON CONFLICT (id) DO NOTHING",
            (
                video_id, title, channel_name,
                json.dumps(list(existing_cast or [])),
                "stashdb" if confirm_stashdb else None,
                "sc-1" if confirm_stashdb else None,
                json.dumps({"performers": [performer_name]}) if confirm_stashdb else "{}",
            ),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
            "VALUES (%s, 'PHASH', %s) "
            "ON CONFLICT (video_id, algorithm) DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
            (video_id, self.FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'phash-generation', 'done', %s, "
            "'phash', 'phash-generation', %s) ON CONFLICT (id) DO NOTHING",
            (job_id, video_id, self.FP, run_id),
        )
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES (%s, 'stashdb', %s, %s, true) ON CONFLICT (id) DO NOTHING",
            (performer_id, performer_id.split(":")[-1], performer_name),
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, "
            "reference_set_updated_at, built_at) "
            "VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
            "now() - interval '2 hours', now() - interval '2 hours') "
            "ON CONFLICT (performer_id) DO NOTHING",
            (performer_id, self.MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45) "
            "ON CONFLICT (audit_key) DO NOTHING",
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers "
            "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, true, true, 'admin', CURRENT_TIMESTAMP) "
            "ON CONFLICT (performer_id) DO NOTHING",
            (performer_id,),
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, "
            "verified_by, verified_at) "
            "VALUES (%s, 'channel', %s, true, true, 'admin', CURRENT_TIMESTAMP), "
            "       (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP) "
            "ON CONFLICT (source_key) DO NOTHING",
            (
                normalize_source_key("channel", channel_name), channel_name,
                normalize_source_key("video", video_id), video_id,
            ),
        )
        if with_decision_row:
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, threshold, "
                "required_margin, level, reason, performer_id, score, support, frames_in, "
                "frames_without_face, frames_multiple_faces, frames_small_face, frames_invalid, "
                "faces_usable, run_token) VALUES (%s, %s, %s, %s, 0.7, 0.1, 'auto', 'auto_match', %s, 0.91, 3, "
                "30, 2, 1, 0, 0, 27, %s) ON CONFLICT (job_id) DO NOTHING",
                (job_id, job_id, video_id, self.MODEL, performer_id, _run_token_for(job_id)),
            )
        if evidence:
            self._record_moments(job_id, video_id, evidence)
        self.conn.commit()

    def _record_moments(
        self,
        job_id: str,
        video_id: str,
        stamps: list[float],
        *,
        run_number: int | None = None,
        recorded_zero: bool = True,
    ) -> dict:
        """The durable ledger a real run would have left for this film."""
        moments = [{"timestamp_seconds": stamp, "box_min_side": 96, "detector_score": 0.8,
                    "image_bytes": ("crop-%s" % stamp).encode()
                    if index == len(stamps) else None}
                   for index, stamp in enumerate(stamps, start=1)]
        with self.conn:
            return store_moments(self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id,
                                 moments=moments, run_number=run_number,
                                 model_version=self.MODEL, recorded_zero=recorded_zero)

    def _summary(self, *, performer_id: str = "stashdb:alice") -> dict:
        return {"level": "auto", "performer_id": performer_id, "score": 0.91,
                "margin": 0.25, "support": 3}

    def _payload(self) -> dict:
        return {"model_version": self.MODEL,
                "observations": [{"timestamp_s": 5.0}, {"timestamp_s": 20.0}]}

    def _env(self, mode: str, apply_enabled: str = "false") -> dict[str, str]:
        return {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": mode,
            "FACE_CAST_AUTO_APPLY_ENABLED": apply_enabled,
        }

    def _counters(self) -> dict[str, int]:
        return face_cast_pilot.read_rejection_counters(self.conn)

    def _pilot_count(self) -> int:
        return int(face_cast_pilot.read_pilot_state(self.conn)["pilot_applied_count"])

    # ---------------------------------------------------------------- state

    def test_pilot_is_off_by_default_and_validated(self):
        state = face_cast_pilot.read_pilot_state(self.conn)
        self.assertFalse(state["pilot_enabled"])
        self.assertIsNone(state["pilot_max_applies"])
        self.assertEqual(state["pilot_applied_count"], 0)

        with self.conn:
            with self.assertRaisesRegex(ValueError, "requires an explicit"):
                face_cast_pilot.apply_pilot_settings(
                    self.conn, pilot_enabled=True, pilot_max_applies=None, actor="ops@local")
        # the refused enable left nothing behind
        self.assertFalse(face_cast_pilot.read_pilot_state(self.conn)["pilot_enabled"])

        with self.conn:
            with self.assertRaisesRegex(ValueError, "between 0 and"):
                face_cast_pilot.apply_pilot_settings(
                    self.conn, pilot_enabled=True,
                    pilot_max_applies=face_cast_pilot.MAX_PILOT_APPLIES + 1, actor="ops@local")
            with self.assertRaisesRegex(ValueError, "operator"):
                face_cast_pilot.apply_pilot_settings(
                    self.conn, pilot_enabled=True, pilot_max_applies=5, actor=" ")
            after = face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=5, actor="ops@local",
                reason="cohort start")
        self.assertTrue(after["pilot_enabled"])
        self.assertEqual(after["pilot_max_applies"], 5)
        self.assertEqual(after["pilot_applies_remaining"], 5)

        event = self.conn.execute(
            "SELECT actor, reason, before_settings->>'pilot_enabled', "
            "after_settings->>'pilot_max_applies' FROM face_cast_setting_events "
            "ORDER BY event_id DESC LIMIT 1").fetchone()
        self.assertEqual(event[0], "ops@local")
        self.assertEqual(event[1], "cohort start")
        self.assertNotEqual(event[2], "true",
                            "the before snapshot still says the pilot was off")
        self.assertEqual(event[3], "5")

        # settings consumers see the pilot without extra queries of their own
        s = load_face_cast_settings(self.conn)
        self.assertTrue(s["pilot_enabled"])
        self.assertEqual(s["pilot_max_applies"], 5)

    def test_unmigrated_schema_behaves_like_pilot_off_without_poisoning(self):
        # Real PostgreSQL, not a Python fake (raport-face-pilot-review-2412 B3):
        # a pre-0056 schema must answer "pilot off" from the catalog probe and
        # leave the caller's transaction usable - a failed SELECT would abort
        # it and every later write would raise "current transaction is aborted".
        self.conn.execute("ALTER TABLE face_cast_settings DROP COLUMN pilot_enabled")
        self.conn.execute("ALTER TABLE face_cast_settings DROP COLUMN pilot_max_applies")
        self.conn.execute("ALTER TABLE face_cast_settings DROP COLUMN pilot_applied_count")
        self.conn.execute("DROP TABLE face_cast_rejection_counters")
        state = face_cast_pilot.read_pilot_state(self.conn)
        self.assertFalse(state["pilot_enabled"])
        self.assertFalse(face_cast_pilot.pilot_enabled_now(self.conn))
        self.assertEqual(self._counters(), {})
        ok, quota_state = face_cast_pilot.consume_apply_quota(self.conn)
        self.assertTrue(ok, "pre-0056 keeps the pre-pilot behaviour: no cap")
        self.assertEqual(quota_state, {"pilot_enabled": False})
        # the same connection still takes writes (this line raised before the fix)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM videos").fetchone()[0], 0)
        self.conn.rollback()  # transactional DDL: the 0056 schema is restored

    def test_a_broken_connection_is_not_masked_as_pilot_off(self):
        class _BrokenConn:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("connection lost")

        with self.assertRaises(RuntimeError):
            face_cast_pilot.read_pilot_state(_BrokenConn())
        with self.assertRaises(RuntimeError):
            face_cast_pilot.consume_apply_quota(_BrokenConn())
        with self.assertRaises(RuntimeError):
            face_cast_pilot.read_rejection_counters(_BrokenConn())

    # ------------------------------------------------------------- durability

    def test_audit_survives_phash_job_deletion_but_not_video_deletion(self):
        self._seed_ready_environment(evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=10, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            res = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-1",
                run_token=_run_token_for("job-1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(res["outcome"], "applied")

        # A force-regen deletes the job; the undo trail has to survive it.
        with self.conn:
            self.conn.execute("DELETE FROM video_phash_jobs WHERE id = 'job-1'")
        row = self.conn.execute(
            "SELECT outcome, cast_after::text FROM face_cast_decisions_audit "
            "WHERE decision_id = %s", (res["decision_id"],)).fetchone()
        self.assertIsNotNone(row, "deleting the pHash job must not erase the audit row")
        self.assertEqual(row[0], "applied")
        self.assertEqual(json.loads(row[1]), ["Alice Able"])

        # Undo still works without the job row.
        with self.conn:
            revert = revert_face_cast_decision(
                self.conn, res["decision_id"], actor="ops@local", reason="pilot undo")
        self.assertEqual(revert["status"], "reverted")
        cast = self.conn.execute(
            "SELECT performers::text FROM videos WHERE id = 'telegram:-100:20:1'").fetchone()[0]
        self.assertEqual(json.loads(cast), [])

        # Movie deletion keeps its existing policy: the audit follows the video.
        with self.conn:
            self.conn.execute("DELETE FROM videos WHERE id = 'telegram:-100:20:1'")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM face_cast_decisions_audit WHERE decision_id = %s",
            (res["decision_id"],)).fetchone())

    # ------------------------------------------------------------- counters

    def test_rejection_counters_are_identity_free_and_restated(self):
        self._seed_ready_environment(job_id="job-c1", video_id="telegram:-100:20:1",
                                     title="Best Of Compilation", evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=100, actor="ops@local")

        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r1 = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-c1",
                run_token=_run_token_for("job-c1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            self.assertEqual((r1["outcome"], r1["reason"]),
                             ("blocked", "promo_or_compilation_excluded"))
            self.assertEqual(self._counters(), {"promo_or_compilation_excluded": 1})

            # a retry of the same job restates, never double-counts
            evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-c1",
                run_token=_run_token_for("job-c1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(self._counters(), {"promo_or_compilation_excluded": 1})

        # the same decision flipping to a different blocked code moves the gauge
        with self.conn:
            self.conn.execute("UPDATE videos SET title = 'Clean Studio Scene' "
                              "WHERE id = 'telegram:-100:20:1'")
            self.conn.execute("UPDATE face_cast_eligible_performers "
                              "SET opt_in_enabled = false WHERE performer_id = 'stashdb:alice'")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r3 = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-c1",
                run_token=_run_token_for("job-c1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual((r3["outcome"], r3["reason"]),
                         ("blocked", "performer_not_opted_in"))
        self.assertEqual(self._counters(), {"performer_not_opted_in": 1})

        # the counter table can hold no identity by construction
        columns = {row[0] for row in self.conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'face_cast_rejection_counters'").fetchall()}
        self.assertEqual(columns, {"reason", "count", "updated_at"})

    def test_counters_are_untouched_while_the_pilot_is_off(self):
        self._seed_ready_environment(job_id="job-off", video_id="telegram:-100:20:2",
                                     title="Trailer Teaser")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            res = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-off",
                run_token=_run_token_for("job-off"),
                video_id="telegram:-100:20:2",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(res["outcome"], "blocked")
        self.assertEqual(self._counters(), {},
                         "a deployment that never runs the pilot writes nothing new")

    def test_counters_survive_the_cascade_that_removes_their_source_row(self):
        # documented limitation ("Pamięć liczników" in raport-face-pilot-review-2412):
        # sync_* restate a gauge only when the same key is assessed again, so a
        # decision row removed through the videos cascade leaves the counter
        # stale until the next evaluation of that key. Operators read the gauge
        # knowing this; the test pins the behaviour instead of hiding it.
        self._seed_ready_environment(job_id="job-cc", video_id="telegram:-100:20:10",
                                     title="Promo Reel", with_decision_row=True)
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=10, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("shadow")), clear=True):
            evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-cc",
                run_token=_run_token_for("job-cc"),
                video_id="telegram:-100:20:10",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(self._counters(), {"promo_or_compilation_excluded": 1})
        with self.conn:
            self.conn.execute("DELETE FROM videos WHERE id = 'telegram:-100:20:10'")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM video_face_decisions WHERE job_id = 'job-cc'").fetchone())
        self.assertEqual(self._counters(), {"promo_or_compilation_excluded": 1},
                         "no backfill: the stale gauge is the documented trade-off")

    def test_shadow_verdicts_feed_the_counters_from_the_decision_row(self):
        self._seed_ready_environment(job_id="job-sh", video_id="telegram:-100:20:3",
                                     title="Making Of Special", with_decision_row=True)
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=10, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("shadow")), clear=True):
            evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-sh",
                run_token=_run_token_for("job-sh"),
                video_id="telegram:-100:20:3",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(self._counters(), {"promo_or_compilation_excluded": 1})

        # flipping the verdict to would_apply releases the blocked count
        with self.conn:
            self.conn.execute("UPDATE videos SET title = 'Clean Studio Scene' "
                              "WHERE id = 'telegram:-100:20:3'")
        with patch.dict(os.environ, _process_env(self._env("shadow")), clear=True):
            evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-sh",
                run_token=_run_token_for("job-sh"),
                video_id="telegram:-100:20:3",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(self._counters().get("promo_or_compilation_excluded", 0), 0)
        self.assertEqual(self.conn.execute(
            "SELECT auto_gate FROM video_face_decisions WHERE job_id = 'job-sh'").fetchone()[0],
            "would_apply")

    # ---------------------------------------------------------------- quota

    def test_hard_cap_blocks_further_appends_without_touching_the_cast(self):
        self._seed_ready_environment(job_id="job-q1", video_id="telegram:-100:20:1",
                                     evidence=[5.0, 20.0])
        self._seed_ready_environment(job_id="job-q2", video_id="telegram:-100:20:2",
                                     evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=1, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            first = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-q1",
                run_token=_run_token_for("job-q1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            self.assertEqual(first["outcome"], "applied")
            self.assertEqual(self._pilot_count(), 1)

            second = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-q2",
                run_token=_run_token_for("job-q2"),
                video_id="telegram:-100:20:2",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual((second["outcome"], second["reason"]),
                         ("blocked", "pilot_apply_cap_reached"))
        cast2 = self.conn.execute(
            "SELECT performers::text FROM videos WHERE id = 'telegram:-100:20:2'").fetchone()[0]
        self.assertEqual(json.loads(cast2), [], "the cap refuses before any write")
        self.assertEqual(self._pilot_count(), 1, "a refused append consumes nothing")

        # replay of the applied job is short-circuited by the audit guard and
        # must not consume the quota a second time
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            replay = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-q1",
                run_token=_run_token_for("job-q1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(replay["outcome"], "already_applied")
        self.assertFalse(replay["changed"])
        self.assertEqual(self._pilot_count(), 1)

    def test_revert_never_refunds_the_quota(self):
        self._seed_ready_environment(job_id="job-r1", video_id="telegram:-100:20:1",
                                     evidence=[5.0, 20.0])
        self._seed_ready_environment(job_id="job-r2", video_id="telegram:-100:20:2",
                                     evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=1, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            applied = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-r1",
                run_token=_run_token_for("job-r1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            with self.conn:
                revert = revert_face_cast_decision(
                    self.conn, applied["decision_id"], actor="ops@local", reason="undo")
            self.assertEqual(revert["status"], "reverted")
            self.assertEqual(self._pilot_count(), 1,
                             "the cap bounds the blast radius, not the net effect")
            again = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-r2",
                run_token=_run_token_for("job-r2"),
                video_id="telegram:-100:20:2",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(again["reason"], "pilot_apply_cap_reached")

    def test_rolled_back_append_returns_the_quota(self):
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=2, actor="ops@local")
        other = db.connect(self.db_url)
        self.addCleanup(other.close)
        ok, _state = face_cast_pilot.consume_apply_quota(other)
        self.assertTrue(ok)
        self.assertEqual(self._pilot_count(), 0, "uncommitted count is invisible")
        other.rollback()
        self.assertEqual(self._pilot_count(), 0)
        ok, _state = face_cast_pilot.consume_apply_quota(other)
        self.assertTrue(ok)
        other.commit()
        self.assertEqual(self._pilot_count(), 1)

    def test_full_evaluate_rollback_returns_quota_and_cast_together(self):
        # the review's gap: the rollback test above only rolls back the bare
        # quota consume; here the WHOLE evaluate_and_apply transaction (audit
        # row + reserved quota + cast write) is undone as one unit.
        self._seed_ready_environment(job_id="job-f1", video_id="telegram:-100:20:8",
                                     evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=2, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            res = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-f1",
                run_token=_run_token_for("job-f1"),
                video_id="telegram:-100:20:8",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.rollback()
        self.assertEqual(res["outcome"], "applied")
        self.assertEqual(self._pilot_count(), 0)
        cast = self.conn.execute(
            "SELECT performers::text FROM videos WHERE id = 'telegram:-100:20:8'").fetchone()[0]
        self.assertEqual(json.loads(cast), [])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM face_cast_decisions_audit").fetchone()[0], 0)

    def test_quota_is_resilient_to_concurrent_consumers(self):
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=2, actor="ops@local")
        outcomes: list[bool] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(3)

        def worker() -> None:
            try:
                c = db.connect(self.db_url)
                try:
                    with c:
                        barrier.wait(timeout=15)
                        ok, _ = face_cast_pilot.consume_apply_quota(c)
                        outcomes.append(ok)
                finally:
                    c.close()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(outcomes), [False, True, True])
        self.assertEqual(self._pilot_count(), 2, "exactly the cap was consumed")

    # ------------------------------------------------------------ dry-run

    def test_dry_run_shares_the_gate_chain_and_writes_nothing(self):
        self._seed_ready_environment(job_id="job-d1", video_id="telegram:-100:20:1",
                                     with_decision_row=True, evidence=[5.0, 20.0])
        self._seed_ready_environment(job_id="job-d2", video_id="telegram:-100:20:2",
                                     title="Behind The Scenes", with_decision_row=True,
                                     evidence=[5.0, 20.0])
        self._seed_ready_environment(job_id="job-d3", video_id="telegram:-100:20:3",
                                     existing_cast=["Alice Able"], with_decision_row=True,
                                     evidence=[5.0, 20.0])

        # rapport-face-pilot-review-2412 B4: with the flags off, the preview must
        # refuse exactly where the writer refuses (mode_off), not claim would_apply.
        with patch.dict(os.environ, _process_env({}), clear=True):
            off = dry_run_cast_qualification(self.conn, job_id="job-d1", run_token=_run_token_for("job-d1"),
                                             video_id="telegram:-100:20:1",
                                             summary=self._summary(),
                                             shadow_payload=self._payload())
            self.assertEqual((off["verdict"], off["reason"], off["would_add"]),
                             ("blocked", "mode_off", False))

        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            d1 = dry_run_cast_qualification(self.conn, job_id="job-d1", run_token=_run_token_for("job-d1"),
                                            video_id="telegram:-100:20:1",
                                            summary=self._summary(), shadow_payload=self._payload())
            self.assertEqual(d1["verdict"], "would_apply")
            self.assertTrue(d1["would_add"])
            self.assertEqual(d1["confirming_source"], "scene_match:stashdb:sc-1")

            d2 = dry_run_cast_qualification(self.conn, job_id="job-d2", run_token=_run_token_for("job-d2"),
                                            video_id="telegram:-100:20:2",
                                            summary=self._summary(), shadow_payload=self._payload())
            self.assertEqual((d2["verdict"], d2["reason"]),
                             ("blocked", "promo_or_compilation_excluded"))

            d3 = dry_run_cast_qualification(self.conn, job_id="job-d3", run_token=_run_token_for("job-d3"),
                                            video_id="telegram:-100:20:3",
                                            summary=self._summary(), shadow_payload=self._payload())
            self.assertEqual(d3["verdict"], "already_in_cast")

            # answering from stored decisions alone still works, and resolves the
            # real stored job instead of a synthetic "dry-run:..." one
            stored = dry_run_cast_qualification(self.conn, job_id="job-d2", run_token=_run_token_for("job-d2"))
            self.assertEqual((stored["status"], stored["verdict"]), ("ok", "blocked"))
            self.assertNotIn("dry-run:", str(stored))
            missing = dry_run_cast_qualification(self.conn, job_id="ghost-job", run_token=_run_token_for("ghost-job"))
            self.assertEqual(missing["status"], "not_found")

            report = dry_run_recent_qualifications(self.conn, limit=10)
            self.assertEqual(report["evaluated"], 3)
            self.assertEqual(report["by_verdict"],
                             {"would_apply": 1, "blocked": 1, "already_in_cast": 1})
            self.assertIn("promo_or_compilation_excluded", report["by_reason"])
            for item in report["items"]:
                self.assertEqual(set(item),
                                 {"job_id", "video_id", "verdict", "reason", "cast_action"})

            # nothing was written - no audit, no counters, no quota, no cast change
            audit_rows = self.conn.execute(
                "SELECT count(*) FROM face_cast_decisions_audit").fetchone()[0]
            counter_rows = self.conn.execute(
                "SELECT count(*) FROM face_cast_rejection_counters").fetchone()[0]
            self.assertEqual((audit_rows, counter_rows), (0, 0))
            self.assertEqual(self._pilot_count(), 0)
            for vid in ("telegram:-100:20:1", "telegram:-100:20:2"):
                cast = self.conn.execute(
                    "SELECT performers::text FROM videos WHERE id = %s", (vid,)).fetchone()[0]
                self.assertEqual(json.loads(cast), [])

            # B4: the preview takes no row locks - it must answer while another
            # connection holds the opt-in row FOR UPDATE (writer blocks there)
            holder = db.connect(self.db_url)
            self.addCleanup(holder.close)
            holder.execute("SELECT source_key FROM face_cast_eligible_sources "
                           "WHERE source_key = %s FOR UPDATE",
                           (normalize_source_key("video", "telegram:-100:20:1"),))
            self.conn.execute("SET statement_timeout = '2s'")
            try:
                locked = dry_run_cast_qualification(
                    self.conn,
                    job_id="job-d1",
                    run_token=_run_token_for("job-d1"),
                    video_id="telegram:-100:20:1",
                    summary=self._summary(), shadow_payload=self._payload())
            finally:
                self.conn.execute("RESET statement_timeout")
                holder.rollback()
            self.assertEqual(locked["verdict"], "would_apply")

        # parity: the auto path takes the same verdicts on the same data
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=10, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            a1 = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-d1",
                run_token=_run_token_for("job-d1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            a2 = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-d2",
                run_token=_run_token_for("job-d2"),
                video_id="telegram:-100:20:2",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            a3 = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-d3",
                run_token=_run_token_for("job-d3"),
                video_id="telegram:-100:20:3",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            # after the writer applied job-d1, the preview mirrors the replay
            # guard instead of offering a second append
            replayed = dry_run_cast_qualification(
                self.conn,
                job_id="job-d1",
                run_token=_run_token_for("job-d1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
        self.assertEqual(a1["outcome"], "applied")
        self.assertEqual(a2["reason"], d2["reason"])
        self.assertEqual(a3["outcome"], "already_in_cast")
        self.assertEqual(replayed["verdict"], "already_applied")
        self.assertFalse(replayed["would_add"])

    # ---------------------------------------------------- preview equivalence

    def test_video_id_only_preview_resolves_the_stored_job(self):
        self._seed_ready_environment(job_id="job-v1", video_id="telegram:-100:20:7",
                                     with_decision_row=True, evidence=[5.0, 20.0])
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            preview = dry_run_cast_qualification(self.conn, video_id="telegram:-100:20:7")
        self.assertEqual(preview["job_id"], "job-v1")
        self.assertEqual(preview["verdict"], "would_apply")
        self.assertEqual(preview["batch_id"], "run-1")

    def test_the_writer_grades_the_durable_ledger_and_the_preview_the_payload(
            self):
        tight = {"model_version": self.MODEL,
                 "observations": [{"timestamp_s": 5.0}, {"timestamp_s": 5.4}]}
        self._seed_ready_environment(job_id="job-t1", video_id="telegram:-100:20:4",
                                     with_decision_row=True)
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            preview = dry_run_cast_qualification(
                self.conn,
                job_id="job-t1",
                run_token=_run_token_for("job-t1"),
                video_id="telegram:-100:20:4",
                summary=self._summary(), shadow_payload=dict(tight))
            self.assertEqual((preview["verdict"], preview["reason"]),
                             ("blocked", "insufficient_temporal_gap"))
            written = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-t1",
                run_token=_run_token_for("job-t1"),
                video_id="telegram:-100:20:4",
                summary=self._summary(), shadow_payload=dict(tight))
            self.conn.rollback()
            # rapport-review59-2612 B3: the writer no longer grades itself on the
            # observations it still holds. This run recorded nothing, so the durable
            # answer is that no moments exist - a refusal for the same reason the
            # preview gives (the film cannot show two separated instants), named after
            # the evidence a reviewer would go looking for.
            self.assertEqual((written["outcome"], written["reason"]),
                             ("blocked", "evidence_moments_absent"))
            # the preview is a what-if for a run that has not written yet, so it keeps
            # grading the payload it was handed; the stored-only preview says it cannot tell
            unrecorded = dry_run_cast_qualification(self.conn, job_id="job-t1", run_token=_run_token_for("job-t1"))
            self.assertEqual((unrecorded["verdict"], unrecorded["reason"]),
                             ("blocked", "evidence_moments_absent"))

            # a run that really did leave a tight ledger is refused on the gap itself
            self._seed_ready_environment(job_id="job-t4", video_id="telegram:-100:20:11",
                                         with_decision_row=True, evidence=[5.0, 5.4])
            durable = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-t4",
                run_token=_run_token_for("job-t4"),
                video_id="telegram:-100:20:11",
                summary=self._summary(), shadow_payload=dict(tight))
            self.conn.rollback()
            self.assertEqual((durable["outcome"], durable["reason"]),
                             ("blocked", "insufficient_temporal_gap"))

        # A run that certified one instant twice records one moment, and the
        # stored-only preview reads the gap failure off the ledger instead of
        # passing because no timestamps were persisted.
        self._seed_ready_environment(job_id="job-t2", video_id="telegram:-100:20:8",
                                     with_decision_row=True, evidence=[5.0])
        self._seed_ready_environment(job_id="job-t3", video_id="telegram:-100:20:9",
                                     with_decision_row=True, evidence=[5.0, 20.0])
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            single = dry_run_cast_qualification(self.conn, job_id="job-t2", run_token=_run_token_for("job-t2"))
            self.assertEqual((single["verdict"], single["reason"]),
                             ("blocked", "insufficient_temporal_gap"))
            separated = dry_run_cast_qualification(self.conn, job_id="job-t3", run_token=_run_token_for("job-t3"))
            self.assertEqual(separated["verdict"], "would_apply")

    def test_a_measured_zero_is_not_the_same_as_no_data(self):
        self._seed_ready_environment(job_id="job-z1", video_id="telegram:-100:20:10",
                                     with_decision_row=True)
        self._record_moments("job-z1", "telegram:-100:20:10", [])
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            zero = dry_run_cast_qualification(self.conn, job_id="job-z1", run_token=_run_token_for("job-z1"))
        self.assertEqual((zero["verdict"], zero["reason"]),
                         ("blocked", "insufficient_temporal_gap"))
        # and the two states stay distinguishable in the ledger itself
        ledger_zero = load_moment_ledger(self.conn, "job-z1")
        self.assertEqual(ledger_zero["status"], "zero")
        self.assertEqual(ledger_zero["independent_moment_count"], 0)
        ledger_absent = load_moment_ledger(self.conn, "job-nope")
        self.assertEqual(ledger_absent["status"], "absent")
        self.assertIsNone(ledger_absent["independent_moment_count"])

    def test_dry_run_previews_the_cap_without_consuming_it(self):
        self._seed_ready_environment(job_id="job-k1", video_id="telegram:-100:20:5",
                                     evidence=[5.0, 20.0])
        self._seed_ready_environment(job_id="job-k2", video_id="telegram:-100:20:6",
                                     evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=1, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            first = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-k1",
                run_token=_run_token_for("job-k1"),
                video_id="telegram:-100:20:5",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
            self.assertEqual(first["outcome"], "applied")
            preview = dry_run_cast_qualification(
                self.conn,
                job_id="job-k2",
                run_token=_run_token_for("job-k2"),
                video_id="telegram:-100:20:6",
                summary=self._summary(), shadow_payload=self._payload())
        self.assertEqual((preview["verdict"], preview["reason"]),
                         ("blocked", "pilot_apply_cap_reached"))
        self.assertFalse(preview["would_add"])
        self.assertEqual(self._pilot_count(), 1, "a preview never consumes quota")

    def test_recent_preview_validates_hours_and_source(self):
        for kwargs in ({"hours": 10 ** 12}, {"hours": "soon"}, {"hours": 0},
                      {"source": "bogus"}, {"source": "videos"}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                dry_run_recent_qualifications(self.conn, limit=5, **kwargs)
        report = dry_run_recent_qualifications(self.conn, limit=5, hours=24, source="queue")
        self.assertEqual(report["evaluated"], 0)

    # ------------------------------------------------------------ quota rules

    def test_pilot_enabled_without_a_cap_is_unrepresentable(self):
        # rapport-face-pilot-review-2412 B5: the invariant lives in the schema,
        # not only in API/CLI validation.
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=False, pilot_max_applies=None, actor="ops@local")
        with self.assertRaises(db.IntegrityError):
            with self.conn:
                self.conn.execute("UPDATE face_cast_settings SET pilot_max_applies = NULL,"
                                  " pilot_enabled = true")
        self.conn.rollback()
        with self.assertRaises(db.IntegrityError):
            with self.conn:
                self.conn.execute("UPDATE face_cast_settings SET pilot_enabled = true")
        self.conn.rollback()

    def test_disabling_the_pilot_only_removes_the_cap(self):
        # B5 semantics, documented everywhere it is offered: disable is not a
        # kill switch - auto keeps writing, now uncapped, until auto_mode stops.
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=1, actor="ops@local")
            self.conn.execute("UPDATE face_cast_settings SET auto_mode = 'auto', "
                              "auto_apply_enabled = true")
        on = face_cast_pilot.pilot_assessment(self.conn)
        self.assertEqual(on["verdict"], "ok")
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=False, pilot_max_applies=None, actor="ops@local")
        off = face_cast_pilot.pilot_assessment(self.conn)
        self.assertEqual(off["verdict"], "pilot_off")
        self.assertIn("auto_still_wanted", off["findings"])
        allowed, state = face_cast_pilot.consume_apply_quota(self.conn)
        self.assertTrue(allowed)
        self.assertEqual(state, {"pilot_enabled": False})
        self.conn.rollback()

    # ----------------------------------------------------------- assessment

    def test_pilot_assessment_reports_the_state_without_identity(self):
        off = face_cast_pilot.pilot_assessment(self.conn)
        self.assertEqual(off["verdict"], "pilot_off")
        self.assertEqual(off["findings"], ["pilot_off"])

        self._seed_ready_environment(job_id="job-a1", video_id="telegram:-100:20:1",
                                     evidence=[5.0, 20.0])
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=2, actor="ops@local")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-a1",
                run_token=_run_token_for("job-a1"),
                video_id="telegram:-100:20:1",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()

        ok = face_cast_pilot.pilot_assessment(self.conn)
        self.assertEqual(ok["verdict"], "ok")
        self.assertEqual(ok["audit"]["applied"], 1)
        self.assertEqual(ok["audit"]["outstanding_revertible"], 1)

        self._seed_ready_environment(job_id="job-a2", video_id="telegram:-100:20:2",
                                     title="Promo Reel", evidence=[5.0, 20.0])
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            blocked = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-a2",
                run_token=_run_token_for("job-a2"),
                video_id="telegram:-100:20:2",
                summary=self._summary(), shadow_payload=self._payload())
            self.conn.commit()
        self.assertEqual(blocked["reason"], "promo_or_compilation_excluded")

        # tightening the cap to what is already spent makes it self-report
        with self.conn:
            face_cast_pilot.apply_pilot_settings(
                self.conn, pilot_enabled=True, pilot_max_applies=1, actor="ops@local",
                reason="tighten")
        attention = face_cast_pilot.pilot_assessment(self.conn)
        self.assertEqual(attention["verdict"], "attention")
        self.assertIn("cap_reached", attention["findings"])
        self.assertEqual(attention["top_blocker"], "promo_or_compilation_excluded")
        blob = json.dumps(attention, sort_keys=True)
        self.assertNotIn("Alice", blob, "the assessment carries no performer names")

    # -------------------------------------------------------------- API

    def _client(self, denied: bool = False):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        async def _json_body(request):
            raw = await request.body()
            return json.loads(raw.decode("utf-8")) if raw else None

        fake_admin = SimpleNamespace(
            HUB_DB_URL=self.db_url,
            _admin_blocked=lambda _req: False,
            _write_denied=lambda _req: (
                admin_v2_phash_cast._err(403, "forbidden", "Read-only admin mode")
                if denied else None
            ),
            _json_body=_json_body,
            _actor=lambda _req: "ops@local",
        )
        app = FastAPI()
        app.include_router(admin_v2_phash_cast.build_router(fake_admin))
        return TestClient(app)

    def test_admin_pilot_and_dry_run_endpoints(self):
        client = self._client()
        self._seed_ready_environment(job_id="job-p1", video_id="telegram:-100:20:1",
                                     with_decision_row=True, evidence=[5.0, 20.0])

        got = client.get("/api/v2/phash-cast/pilot")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["verdict"], "pilot_off")

        bad = client.post("/api/v2/phash-cast/pilot",
                          json={"pilot_enabled": True})
        self.assertEqual(bad.status_code, 400, "enabling without a cap is refused")

        ok = client.post("/api/v2/phash-cast/pilot",
                         json={"pilot_enabled": True, "pilot_max_applies": 3,
                               "reason": "panel start"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["pilot"]["pilot_max_applies"], 3)
        self.assertEqual(ok.json()["assessment"]["verdict"], "ok",
                         "a fresh capped pilot has nothing to flag yet")

        denied_client = self._client(denied=True)
        refused = denied_client.post("/api/v2/phash-cast/pilot",
                                     json={"pilot_enabled": False})
        self.assertEqual(refused.status_code, 403)

        # B4: the endpoint mirrors the flags too - with the environment kill
        # switch off, the stored decision is not "would_apply" but refused at
        # mode_off, exactly as the writer would be.
        dry_off = client.get("/api/v2/phash-cast/dry-run?limit=10")
        self.assertEqual(dry_off.status_code, 200)
        self.assertEqual(dry_off.json()["evaluated"], 1)
        self.assertEqual(dry_off.json()["by_verdict"], {"blocked": 1})
        self.assertEqual(dry_off.json()["by_reason"]["mode_off"], 1)

        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            dry = client.get("/api/v2/phash-cast/dry-run?limit=10")
        self.assertEqual(dry.status_code, 200)
        self.assertEqual(dry.json()["evaluated"], 1)
        self.assertEqual(dry.json()["by_verdict"].get("would_apply"), 1)

        # B4: hours/source are validated, not passed through to SQL untrusted
        for query in ("hours=0", "hours=1000000000000", "source=bogus"):
            bad_input = client.get(f"/api/v2/phash-cast/dry-run?limit=5&{query}")
            self.assertEqual(bad_input.status_code, 400, query)
            self.assertEqual(bad_input.json()["error"], "invalid_request")

        disabled = client.post("/api/v2/phash-cast/pilot",
                               json={"pilot_enabled": False})
        self.assertEqual(disabled.status_code, 200)
        self.assertIn("does not stop", disabled.json()["note"],
                      "disable must not be mistaken for a kill switch")

        overview = client.get("/api/v2/phash-cast/overview")
        self.assertEqual(overview.status_code, 200)
        self.assertIn("pilot", overview.json())
        self.assertEqual(overview.json()["pilot"]["pilot"]["pilot_enabled"], False)

    def test_pilot_endpoints_pass_the_real_admin_middleware(self):
        # the review flagged that pilot endpoint tests only ever used a fake
        # _write_denied; these go through resolver.admin's real ENABLE_ADMIN,
        # read-only, Origin and worker-gate paths.
        from resolver import admin as real_admin

        admin_obj = SimpleNamespace(
            HUB_DB_URL=self.db_url,
            _admin_blocked=real_admin._admin_blocked,
            _write_denied=real_admin._write_denied,
            _json_body=real_admin._json_body,
            _actor=real_admin._actor,
        )
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.include_router(admin_v2_phash_cast.build_router(admin_obj))
        client = TestClient(app)

        def caps(*, ready: bool, enabled: bool = True, reason=None):
            return lambda: {
                "actions_enabled": enabled and ready, "read_only": not (enabled and ready),
                "read_only_reason": None if (enabled and ready) else reason,
                "token_required": False,
                "worker": {"available": ready, "missing_actions": [] if ready else ["sync"]},
                "worker_ready": ready,
            }

        body = {"pilot_enabled": True, "pilot_max_applies": 2}
        with patch.multiple(real_admin, ENABLE_ADMIN=True, ADMIN_PUBLIC=False,
                            _capabilities=caps(ready=True)):
            self.assertEqual(client.get("/api/v2/phash-cast/pilot").status_code, 200)
            anon = client.post("/api/v2/phash-cast/pilot", json=body)
            self.assertEqual(anon.status_code, 403, "no Origin means no write")
            evil = client.post("/api/v2/phash-cast/pilot", json=body,
                               headers={"Origin": "https://evil.example"})
            self.assertEqual(evil.status_code, 403, "Origin must equal the panel's own")
            allowed = client.post("/api/v2/phash-cast/pilot", json=body,
                                  headers={"Origin": "http://testserver"})
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.json()["pilot"]["pilot_max_applies"], 2)
            self.assertEqual(client.get("/api/v2/phash-cast/dry-run",
                                        headers={"Origin": "https://evil.example"}).status_code,
                             200, "reads never require an Origin")
        with patch.multiple(real_admin, ENABLE_ADMIN=False, ADMIN_PUBLIC=False,
                            _capabilities=caps(ready=True, enabled=False, reason="admin_disabled")):
            self.assertEqual(client.get("/api/v2/phash-cast/pilot").status_code, 403)
            self.assertEqual(client.post("/api/v2/phash-cast/pilot", json=body,
                                         headers={"Origin": "http://testserver"}).status_code, 403)
        with patch.multiple(real_admin, ENABLE_ADMIN=True, ADMIN_PUBLIC=False,
                            _capabilities=caps(ready=False, reason="worker_unavailable")):
            refused = client.post("/api/v2/phash-cast/pilot", json=body,
                                  headers={"Origin": "http://testserver"})
            self.assertEqual(refused.status_code, 503)
