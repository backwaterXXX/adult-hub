"""Tests for A50-A51 default-deny opt-in, multi-gate auto-cast, protection, and undo."""

from __future__ import annotations

import json
import os
import threading
from unittest.mock import patch

from common import db
from common.face_cast_auto import (
    AUTO_CAST_ACTOR,
    evaluate_and_apply_face_cast,
    normalize_source_key,
    revert_face_cast_batch,
    revert_face_cast_decision,
)
from common.performer_lookalikes import audit_freshness
from pg_helper import PgTestCase
from resolver.face_shadow import evaluate_face_shadow


_KEPT_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "PYTHONPATH",
    "ADULT_HUB_TEST_PROFILE", "ADULT_HUB_REQUIRE_TEST_DATABASE", "CONFIG_PATH",
    "DATABASE_URL", "TEST_DATABASE_URL", "STANDALONE_DATABASE_URL",
    "TELEGRAM_FINGERPRINT_USAGE_PATH",
)


def _process_env(values: dict[str, str]) -> dict[str, str]:
    """Face-cast flags for one test while the process keeps its own environment.

    ``clear=True`` has to keep meaning "no biometric flag is set", because that is
    what the kill switch reads. Dropping ``PATH``, ``TEST_DATABASE_URL`` and the
    peer values instead leaves the next module in the same interpreter without a
    shell or a database, and a resolver imported inside this block would cache a
    missing ``DATABASE_URL`` for the rest of the run.
    """
    return {**{name: os.environ[name] for name in _KEPT_ENV if name in os.environ}, **values}


class FaceCastAutoTest(PgTestCase):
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
        source_kind: str = "phash-generation",
        opt_in_performer: bool = True,
        opt_in_source: bool = True,
        confirm_stashdb: bool = True,
    ) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
            "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
            "VALUES (%s, 'telegram', %s, %s, 900, %s::jsonb, '[]'::jsonb, '[]'::jsonb, "
            "%s, %s, %s::jsonb) ON CONFLICT (id) DO NOTHING",
            (
                video_id,
                title,
                channel_name,
                json.dumps(list(existing_cast or [])),
                "stashdb" if confirm_stashdb else None,
                "sc-1" if confirm_stashdb else None,
                json.dumps({"performers": [performer_name]}) if confirm_stashdb else "{}",
            ),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
            "VALUES (%s, 'PHASH', %s) ON CONFLICT (video_id, algorithm) DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
            (video_id, self.FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'phash-generation', 'done', %s, 'phash', %s, %s) "
            "ON CONFLICT (id) DO NOTHING",
            (job_id, video_id, self.FP, source_kind, run_id),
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
        if opt_in_performer:
            self.conn.execute(
                "INSERT INTO face_cast_eligible_performers "
                "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
                "VALUES (%s, true, true, 'admin', CURRENT_TIMESTAMP) "
                "ON CONFLICT (performer_id) DO NOTHING",
                (performer_id,),
            )
        if opt_in_source:
            self.conn.execute(
                "INSERT INTO face_cast_eligible_sources "
                "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
                "VALUES (%s, 'channel', %s, true, true, 'admin', CURRENT_TIMESTAMP), "
                "       (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP) "
                "ON CONFLICT (source_key) DO NOTHING",
                (
                    normalize_source_key("channel", channel_name), channel_name,
                    normalize_source_key("video", video_id), video_id,
                ),
            )
        self.conn.commit()

    def _summary(self, *, performer_id: str = "stashdb:alice", level: str = "auto", support: int = 3) -> dict:
        return {"level": level, "performer_id": performer_id, "score": 0.91, "margin": 0.25, "support": support}

    def _payload(self, *, gap: float = 15.0) -> dict:
        return {
            "model_version": self.MODEL,
            "observations": [{"timestamp_s": 5.0}, {"timestamp_s": 5.0 + gap}],
        }

    def _env(self, mode: str, apply_enabled: str = "false") -> dict[str, str]:
        return {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": mode,
            "FACE_CAST_AUTO_APPLY_ENABLED": apply_enabled,
        }

    def test_no_vector_gallery_does_not_mark_current_ready_audit_stale(self):
        self._seed_ready_environment()
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES ('stashdb:novec', 'stashdb', 'novec', 'No Vector', true)"
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, "
            "reference_set_updated_at, built_at) "
            "VALUES ('stashdb:novec', %s, 'no_vector', NULL, NULL, 1, 1, 0, 0, 1, 0.6, 2, 0.8, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (self.MODEL,),
        )
        self.conn.commit()
        fresh = audit_freshness(self.conn)
        self.assertFalse(fresh["audit_is_stale"])
        self.assertEqual(fresh["no_vector_galleries"], 1)
        self.assertEqual(fresh["ready_galleries"], 1)

    def test_default_deny_and_shadow_vs_auto_and_kill_switch(self):
        self._seed_ready_environment()
        vid = "telegram:-100:20:1"
        with patch.dict(os.environ, _process_env({}), clear=True):
            res_off = evaluate_and_apply_face_cast(
                self.conn, job_id="job-1", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(res_off["mode"], "off")
        self.assertFalse(res_off["changed"])

        # Auto requested while kill-switch false -> blocked
        with patch.dict(os.environ, _process_env(self._env("auto", "false")), clear=True):
            res_ks = evaluate_and_apply_face_cast(
                self.conn, job_id="job-1", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
            self.conn.commit()
        self.assertEqual((res_ks["outcome"], res_ks["reason"]), ("blocked", "kill_switch_off"))
        self.assertEqual(json.loads(self.conn.execute("SELECT performers::text FROM videos WHERE id=%s", (vid,)).fetchone()[0]), [])

        # Shadow mode simulates without modifying cast
        with patch.dict(os.environ, _process_env(self._env("shadow", "false")), clear=True):
            res_shadow = evaluate_and_apply_face_cast(
                self.conn, job_id="job-1", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
            self.conn.commit()
        self.assertEqual(res_shadow["outcome"], "shadow_would_apply")
        self.assertEqual(res_shadow["cast_action"], "cast_first")
        self.assertFalse(res_shadow["changed"])
        self.assertEqual(json.loads(self.conn.execute("SELECT performers::text FROM videos WHERE id=%s", (vid,)).fetchone()[0]), [])

        # Auto mode with kill-switch enabled writes cast additively & syncs trigger
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            res_auto = evaluate_and_apply_face_cast(
                self.conn, job_id="job-1", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
            self.conn.commit()
        self.assertEqual((res_auto["outcome"], res_auto["cast_action"]), ("applied", "cast_first"))
        self.assertTrue(res_auto["changed"])
        self.assertEqual(
            [r[0] for r in self.conn.execute("SELECT performer_name FROM video_performers WHERE video_id=%s", (vid,)).fetchall()],
            ["Alice Able"],
        )
        # Never marked as human approval
        decided_by = self.conn.execute(
            "SELECT decided_by FROM face_cast_decisions_audit WHERE decision_id=%s", (res_auto["decision_id"],),
        ).fetchone()[0]
        self.assertEqual(decided_by, AUTO_CAST_ACTOR)

        # Idempotent re-run does nothing
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            res_again = evaluate_and_apply_face_cast(
                self.conn, job_id="job-1", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertFalse(res_again["changed"])
        self.assertEqual(res_again["outcome"], "already_applied")

    def test_blocks_missing_opt_in_promo_no_confirmation_lookalike_override_and_rejected_alias(self):
        # 1. No opt-in performer
        self._seed_ready_environment(video_id="telegram:-100:20:10", job_id="j10", opt_in_performer=False)
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r1 = evaluate_and_apply_face_cast(
                self.conn, job_id="j10", video_id="telegram:-100:20:10",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r1["reason"], "performer_not_opted_in")

        # 2. No opt-in source (neither material nor channel, then material-only without channel)
        self._seed_ready_environment(
            video_id="telegram:-100:20:11", job_id="j11", channel_name="channel-untrusted", opt_in_source=False,
        )
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r2 = evaluate_and_apply_face_cast(
                self.conn, job_id="j11", video_id="telegram:-100:20:11",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r2["reason"], "material_not_opted_in")
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, 'video', 'telegram:-100:20:11', true, true, 'admin', CURRENT_TIMESTAMP)",
            (normalize_source_key("video", "telegram:-100:20:11"),),
        )
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r2_chan = evaluate_and_apply_face_cast(
                self.conn, job_id="j11", video_id="telegram:-100:20:11",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r2_chan["reason"], "source_not_opted_in")

        # 3. Promo / compilation excluded
        self._seed_ready_environment(
            video_id="telegram:-100:20:12", job_id="j12", title="Best Of Compilation Promo Trailer",
        )
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r3 = evaluate_and_apply_face_cast(
                self.conn, job_id="j12", video_id="telegram:-100:20:12",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r3["reason"], "promo_or_compilation_excluded")

        # 4. No independent trusted confirmation
        self._seed_ready_environment(
            video_id="telegram:-100:20:13", job_id="j13", confirm_stashdb=False,
        )
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r4 = evaluate_and_apply_face_cast(
                self.conn, job_id="j13", video_id="telegram:-100:20:13",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r4["reason"], "no_independent_confirmation")

        # 5. Rejected claim under an alias blocks auto-apply
        self._seed_ready_environment(video_id="telegram:-100:20:14", job_id="j14")
        self.conn.execute(
            "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
            "VALUES ('stashdb:alice', 'Ally A', 'ally a', 'stashdb', true)"
        )
        self.conn.execute(
            "INSERT INTO video_cast_proposals "
            "(proposal_id, video_id, performer_name, source, status, decided_at, decided_by) "
            "VALUES ('prop-rej-1', 'telegram:-100:20:14', 'Ally A', 'manual', 'rejected', CURRENT_TIMESTAMP, 'reviewer')"
        )
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r5 = evaluate_and_apply_face_cast(
                self.conn, job_id="j14", video_id="telegram:-100:20:14",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r5["reason"], "rejected_or_skipped_claim")

        # 6. Manual override on performers blocks auto-apply
        self._seed_ready_environment(video_id="telegram:-100:20:15", job_id="j15")
        self.conn.execute(
            "INSERT INTO video_metadata_overrides (video_id, fields, revision) "
            "VALUES ('telegram:-100:20:15', '{\"performers\": []}'::jsonb, 1)"
        )
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r6 = evaluate_and_apply_face_cast(
                self.conn, job_id="j15", video_id="telegram:-100:20:15",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r6["reason"], "manual_override_present")

        # 7. Insufficient temporal gap (< 1.0s)
        self._seed_ready_environment(video_id="telegram:-100:20:16", job_id="j16")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r7 = evaluate_and_apply_face_cast(
                self.conn, job_id="j16", video_id="telegram:-100:20:16",
                summary=self._summary(), shadow_payload=self._payload(gap=0.4),
            )
        self.assertEqual(r7["reason"], "insufficient_temporal_gap")

        # 8. Lookalike exclusion blocks auto-apply
        self._seed_ready_environment(video_id="telegram:-100:20:17", job_id="j17")
        self.conn.execute(
            "INSERT INTO performer_lookalike_exclusions (performer_id, group_label, reasons) "
            "VALUES ('stashdb:alice', 'group-1', ARRAY['centroid>=0.6'])"
        )
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r8 = evaluate_and_apply_face_cast(
                self.conn, job_id="j17", video_id="telegram:-100:20:17",
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r8["reason"], "lookalike_excluded")

    def test_additive_widened_cast_dry_run_undo_batch_revert_and_conflict_guard(self):
        vid = "telegram:-100:20:20"
        self._seed_ready_environment(
            video_id=vid, job_id="j20", run_id="batch-77", existing_cast=["Existing CoStar"],
        )
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            applied = evaluate_and_apply_face_cast(
                self.conn, job_id="j20", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
            self.conn.commit()
        self.assertEqual(applied["cast_action"], "cast_widened")
        self.assertEqual(applied["cast_after"], ["Existing CoStar", "Alice Able"])

        dry = revert_face_cast_decision(self.conn, applied["decision_id"], actor="op", dry_run=True)
        self.assertEqual(dry["status"], "would_revert")
        self.assertFalse(dry["changed"])
        self.assertEqual(dry["restored_cast"], ["Existing CoStar"])

        batch_undo = revert_face_cast_batch(self.conn, "batch-77", actor="op", reason="pilot_cleanup")
        self.conn.commit()
        self.assertEqual((batch_undo["reverted"], batch_undo["conflicts"]), (1, 0))
        self.assertEqual(
            json.loads(self.conn.execute("SELECT performers::text FROM videos WHERE id=%s", (vid,)).fetchone()[0]),
            ["Existing CoStar"],
        )

        # Manual edit after auto-apply -> revert reports conflict and preserves manual cast
        self._seed_ready_environment(video_id="telegram:-100:20:21", job_id="j21", run_id="batch-78")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            app2 = evaluate_and_apply_face_cast(
                self.conn, job_id="j21", video_id="telegram:-100:20:21",
                summary=self._summary(), shadow_payload=self._payload(),
            )
            self.conn.commit()
        self.conn.execute(
            "UPDATE videos SET performers = '[\"Alice Able\", \"Human CoStar\"]'::jsonb WHERE id='telegram:-100:20:21'"
        )
        self.conn.commit()
        conflict = revert_face_cast_decision(self.conn, app2["decision_id"], actor="op")
        self.conn.commit()
        self.assertEqual(conflict["status"], "conflict")
        self.assertEqual(conflict["reason"], "cast_modified_since_apply")

    def test_concurrent_workers_and_shadow_hook_do_not_duplicate_cast(self):
        vid = "telegram:-100:20:30"
        self._seed_ready_environment(video_id=vid, job_id="j30", run_id="batch-conc")
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES ('j31', %s, 'stash-v2', 'ffmpeg-v3', 900000000, 'phash-generation', 'done', %s, 'phash', 'queue', 'batch-conc')",
            (vid, self.FP),
        )
        self.conn.commit()

        results: list[dict] = []
        errors: list[BaseException] = []

        def worker_fn(jid: str) -> None:
            try:
                c = db.connect(self.db_url)
                try:
                    with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
                        with c:
                            out = evaluate_and_apply_face_cast(
                                c, job_id=jid, video_id=vid,
                                summary=self._summary(), shadow_payload=self._payload(),
                            )
                        results.append(out)
                finally:
                    c.close()
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker_fn, args=("j30",))
        t2 = threading.Thread(target=worker_fn, args=("j31",))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, [])
        cast = json.loads(self.conn.execute("SELECT performers::text FROM videos WHERE id=%s", (vid,)).fetchone()[0])
        self.assertEqual(cast, ["Alice Able"])
        outcomes = sorted(r["outcome"] for r in results)
        self.assertEqual(outcomes, ["already_in_cast", "applied"])

        # End-to-end hook inside evaluate_face_shadow skips redundant human queue on auto-applied
        vid_e2e = "telegram:-100:20:31"
        self._seed_ready_environment(video_id=vid_e2e, job_id="j32", run_id="batch-e2e")
        fake_vec = (1.0, 0.0, 0.0, 0.0)
        shadow_payload = {
            "status": "ok",
            "video_id": vid_e2e,
            "model_version": self.MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(fake_vec), "box_min_side": 120, "timestamp": 5.0},
                {"embedding": list(fake_vec), "box_min_side": 120, "timestamp": 25.0},
            ],
        }
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            summary = evaluate_face_shadow(
                self.db_url,
                "j32",
                shadow_payload,
                gallery_loader=lambda _c: (
                    {"stashdb:alice": fake_vec, "stashdb:bob": (0.0, 1.0, 0.0, 0.0)},
                    set(),
                ),
            )
        self.assertEqual(summary["auto_cast"]["outcome"], "applied")
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM video_cast_proposals WHERE video_id=%s AND source='phash'",
                (vid_e2e,),
            ).fetchone()[0],
            0,
        )

    def test_a57_kill_switch_precedence_db_unavailable_and_channel_vs_material_opt_in(self):
        from common.phash_schedule_face import load_face_cast_settings

        vid = "telegram:-100:20:40"
        self._seed_ready_environment(video_id=vid, job_id="j40", channel_name="chan-only", opt_in_source=False)
        # Enroll ONLY channel, NOT material -> must still block
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, 'channel', 'chan-only', true, true, 'admin', CURRENT_TIMESTAMP)",
            (normalize_source_key("channel", "chan-only"),),
        )
        # DB explicitly sets auto_mode='auto', auto_apply_enabled=true
        self.conn.execute(
            "INSERT INTO face_cast_settings (id, schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_by) "
            "VALUES (1, true, true, 'auto', 'ops@local') ON CONFLICT (id) DO UPDATE SET "
            "schedule_analysis_enabled=true, auto_apply_enabled=true, auto_mode='auto', updated_by='ops@local'"
        )
        self.conn.commit()

        # Invalid or missing FACE_CAST_AUTO_APPLY_ENABLED always overrides DB 'auto'
        for bad_val in (None, "false", "yes", "1", "garbage"):
            env = {"ADULT_HUB_BIOMETRIC_ENABLED": "true", "PHASH_FACE_SHADOW_ENABLED": "true"}
            if bad_val is not None:
                env["FACE_CAST_AUTO_APPLY_ENABLED"] = bad_val
            with patch.dict(os.environ, _process_env(env), clear=True):
                s = load_face_cast_settings(self.conn)
                self.assertFalse(s["auto_apply_enabled"])
                self.assertEqual(s["auto_mode"], "off")
                self.assertEqual(s["block_reason"], "kill_switch_off")

        # Unavailable DB fails closed even if env asks for auto
        class _BrokenConn:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("db down")

        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            broken = load_face_cast_settings(_BrokenConn())
            self.assertFalse(broken["auto_apply_enabled"])
            self.assertEqual(broken["auto_mode"], "off")
            self.assertEqual(broken["block_reason"], "database_unavailable")

        # Channel opt-in without material opt-in is refused
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            res_mat = evaluate_and_apply_face_cast(
                self.conn, job_id="j40", video_id=vid, summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(res_mat["reason"], "material_not_opted_in")

    def test_a57_rejects_self_derived_ml_proposals_stale_lost_gallery_and_revocation(self):
        # 1. Self-derived proposal with decision_job_id / phash markers cannot confirm itself
        vid_self = "telegram:-100:20:41"
        self._seed_ready_environment(video_id=vid_self, job_id="j41", confirm_stashdb=False)
        self.conn.execute(
            "INSERT INTO video_cast_proposals "
            "(proposal_id, video_id, performer_id, performer_name, source, status, decision_job_id, note) "
            "VALUES ('p-self', %s, 'stashdb:alice', 'Alice Able', 'stashdb', 'pending', 'j41', 'copied phash ml_decision')",
            (vid_self,),
        )
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r_self = evaluate_and_apply_face_cast(
                self.conn, job_id="j41", video_id=vid_self, summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r_self["reason"], "no_independent_confirmation")

        # 2. Losing or deleting an audited ready gallery blocks even after no_vector correction
        vid_stale = "telegram:-100:20:42"
        self._seed_ready_environment(video_id=vid_stale, job_id="j42")
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES ('stashdb:lost', 'stashdb', 'lost', 'Lost Vector', true)"
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, reference_set_updated_at, built_at) "
            "VALUES ('stashdb:lost', %s, 'no_vector', NULL, NULL, 3, 3, 0, 0, 3, 0.6, 2, 0.8, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (self.MODEL,),
        )
        # Audit claims 2 ready galleries, now only 1 is ready -> mismatch & degraded!
        self.conn.execute(
            "UPDATE performer_lookalike_audits SET gallery_count = 2 WHERE audit_key = 'latest'"
        )
        self.conn.commit()
        fresh = audit_freshness(self.conn)
        self.assertTrue(fresh["audit_is_stale"])
        self.assertEqual(fresh["reason"], "ready_gallery_lost_or_degraded")
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r_stale = evaluate_and_apply_face_cast(
                self.conn, job_id="j42", video_id=vid_stale, summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r_stale["reason"], "stale_lookalike_audit")

        # 3. Revoking opt-in after queueing blocks execution before write
        vid_rev = "telegram:-100:20:43"
        self._seed_ready_environment(video_id=vid_rev, job_id="j43")
        self.conn.execute("UPDATE performer_lookalike_audits SET gallery_count = 1 WHERE audit_key = 'latest'")
        self.conn.execute(
            "UPDATE face_cast_eligible_sources SET opt_in_enabled = false, revoked_at = CURRENT_TIMESTAMP "
            "WHERE source_key = %s",
            (normalize_source_key("video", vid_rev),),
        )
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self._env("auto", "true")), clear=True):
            r_rev = evaluate_and_apply_face_cast(
                self.conn, job_id="j43", video_id=vid_rev, summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(r_rev["reason"], "material_not_opted_in")
