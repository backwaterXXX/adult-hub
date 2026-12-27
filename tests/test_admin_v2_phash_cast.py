"""HTTP + PostgreSQL tests for Admin v2 pHash-cast controls, telemetry, opt-in, and undo (A52)."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from common.face_cast_auto import evaluate_and_apply_face_cast, normalize_source_key
from common.face_run_attribution import new_run_token
from common.video_face_evidence import store_moments
from pg_helper import PgTestCase
from resolver import admin_v2_phash_cast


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


def _build_client(db_url: str, *, denied: bool = False) -> TestClient:
    async def _json_body(request):
        raw = await request.body()
        return json.loads(raw.decode("utf-8")) if raw else None

    fake_admin = SimpleNamespace(
        HUB_DB_URL=db_url,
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


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class AdminV2PhashCastTest(PgTestCase):
    MODEL = "buffalo_l"
    FP = "0123456789abcdef"

    def setUp(self) -> None:
        super().setUp()
        self.client = _build_client(self.db_url, denied=False)
        self.ro_client = _build_client(self.db_url, denied=True)

    def _seed_sample_state(self) -> tuple[int, int]:
        for vid, ch, cast in (
            ("telegram:-100:50:1", "chan-a", []),
            ("telegram:-100:50:2", "chan-a", ["Existing Star"]),
        ):
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
                "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
                "VALUES (%s, 'telegram', %s, %s, 900, %s::jsonb, '[]'::jsonb, '[]'::jsonb, "
                "'stashdb', 'sc-50', '{\"performers\": [\"Clara Clear\"]}'::jsonb)",
                (vid, vid, ch, json.dumps(cast)),
            )
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
                "VALUES (%s, 'PHASH', %s)",
                (vid, self.FP),
            )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES ('j50-1', 'telegram:-100:50:1', 'v2', 'ff', 900000000, 'phash-generation', 'done', %s, 'phash', 'phash-generation', 'run-50'),"
            "       ('j50-2', 'telegram:-100:50:2', 'v2', 'ff', 900000000, 'phash', 'done', %s, 'phash', 'queue', 'run-51')",
            (self.FP, self.FP),
        )
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs "
            "(job_id, video_id, frames_dir, state, source_kind, run_id, trigger_mode) "
            "VALUES ('j50-1', 'telegram:-100:50:1', '/data/cache/phash-ml-frames/sched-1', 'done', 'phash-generation', 'run-50', 'scheduled'),"
            "       ('j50-2', 'telegram:-100:50:2', '/data/cache/phash-ml-frames/q-2', 'skipped', 'queue', 'run-51', 'queue')"
        )
        self.conn.execute(
            "UPDATE video_face_analysis_jobs SET reason = 'no_frames_extracted' WHERE job_id = 'j50-2'"
        )
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, level, reason, performer_id, score, score_margin, "
            "threshold, required_margin, support, frames_in, frames_without_face, frames_multiple_faces, "
            "frames_small_face, frames_invalid, faces_usable, model_version) "
            "VALUES ('j50-1', 'j50-1', 'telegram:-100:50:1', 'auto', 'unambiguous', 'stashdb:clara', 0.91, 0.25, 0.72, 0.08, 3, 25, 0, 0, 0, 0, 3, 'buffalo_l'),"
            "       ('j50-2', 'j50-2', 'telegram:-100:50:2', 'candidate', 'ambiguous_runner_up', 'stashdb:clara', 0.74, 0.02, 0.72, 0.08, 2, 25, 0, 0, 0, 0, 2, 'buffalo_l')"
        )
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES ('stashdb:clara', 'stashdb', 'clara', 'Clara Clear', true)"
        )
        # The cast the panel reports as applied has to be certified by stored moments, not
        # only by the payload the caller handed over (raport-review59-2612 B3), so the
        # fixture files the two separated moments each of these runs measured.
        for job, film in (("j50-1", "telegram:-100:50:1"), ("j50-2", "telegram:-100:50:2")):
            store_moments(self.conn, job_id=job, run_token=_run_token_for(job), video_id=film, model_version=self.MODEL,
                          moments=[{"moment_ordinal": 1, "timestamp_seconds": 2.0,
                                    "box_min_side": 96},
                                   {"moment_ordinal": 2, "timestamp_seconds": 12.0,
                                    "box_min_side": 96}])
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, reference_set_updated_at, built_at) "
            "VALUES ('stashdb:clara', 'buffalo_l', 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
            "now() - interval '2 hours', now() - interval '2 hours')",
            (b"\x01" * 16,),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers (performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES ('stashdb:clara', true, true, 'admin', CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources (source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, 'channel', 'chan-a', true, true, 'admin', CURRENT_TIMESTAMP), "
            "       (%s, 'video', 'telegram:-100:50:1', true, true, 'admin', CURRENT_TIMESTAMP), "
            "       (%s, 'video', 'telegram:-100:50:2', true, true, 'admin', CURRENT_TIMESTAMP)",
            (
                normalize_source_key("channel", "chan-a"),
                normalize_source_key("video", "telegram:-100:50:1"),
                normalize_source_key("video", "telegram:-100:50:2"),
            ),
        )
        self.conn.commit()

        env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "shadow",
            "FACE_CAST_AUTO_APPLY_ENABLED": "false",
        }
        with patch.dict(os.environ, _process_env(env), clear=True):
            r_shadow = evaluate_and_apply_face_cast(
                self.conn, job_id="j50-2", run_token=_run_token_for("j50-2"), video_id="telegram:-100:50:2",
                summary={"level": "auto", "performer_id": "stashdb:clara", "support": 3},
                shadow_payload={"model_version": self.MODEL, "observations": [{"timestamp": 2.0}, {"timestamp": 12.0}]},
            )
            self.conn.commit()

        # SHADOW writes no audit row at all: there is no decision id to hand back,
        # and nothing about this film names a person in the audit table.
        self.assertIsNone(
            self.conn.execute(
                "SELECT decision_id FROM face_cast_decisions_audit WHERE mode = 'shadow'"
            ).fetchone(),
            "a SHADOW run must not create an audit decision",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT auto_gate FROM video_face_decisions WHERE job_id = 'j50-2'"
            ).fetchone()[0],
            "would_apply",
            "the SHADOW answer is counted on the anonymous decision row",
        )

        env_auto = {**env, "FACE_CAST_AUTO_MODE": "auto", "FACE_CAST_AUTO_APPLY_ENABLED": "true"}
        with patch.dict(os.environ, _process_env(env_auto), clear=True):
            r_auto = evaluate_and_apply_face_cast(
                self.conn, job_id="j50-1", run_token=_run_token_for("j50-1"), video_id="telegram:-100:50:1",
                summary={"level": "auto", "performer_id": "stashdb:clara", "support": 3},
                shadow_payload={"model_version": self.MODEL, "observations": [{"timestamp": 2.0}, {"timestamp": 12.0}]},
            )
            self.conn.commit()
        self.assertNotIn("decision_id", r_shadow,
                         "SHADOW answers with a verdict, not an audit record")
        return int(r_auto["decision_id"])

    def test_overview_separates_sources_windows_and_never_leaks_biometrics(self):
        self._seed_sample_state()
        resp_all = self.client.get("/api/v2/phash-cast/overview?hours=24")
        self.assertEqual(resp_all.status_code, 200, resp_all.text)
        body = resp_all.json()
        raw_text = json.dumps(body).lower()
        for forbidden in ("centroid", "embedding", "token", "secret", "password"):
            self.assertNotIn(forbidden, raw_text)
        self.assertEqual(body["films"]["selected"], 2)
        self.assertEqual(body["films"]["phash_stored"], 2)
        self.assertEqual(body["films"]["applied"], 1)
        self.assertEqual(body["films"]["cast_first"], 1)
        self.assertEqual(body["films"]["shadow_would_apply"], 1)
        shadow = body["shadow"]
        self.assertEqual(shadow["would_apply_films"], 1)
        self.assertEqual(shadow["would_apply_decisions"], 1)
        self.assertEqual(shadow["reasons"]["shadow_simulated"], {"films": 1, "decisions": 1})
        self.assertEqual(
            sorted(shadow),
            ["already_in_cast_films", "blocked_films", "reasons",
             "would_apply_decisions", "would_apply_films"],
            "the panel gets counts and codes, nothing about a person",
        )
        self.assertNotIn("stashdb", json.dumps(shadow).lower())
        self.assertNotIn("clara", json.dumps(shadow).lower())
        self.assertEqual(body["films"]["no_frames"], 1)
        self.assertEqual(body["films"]["ambiguous"], 1)

        resp_sched = self.client.get("/api/v2/phash-cast/overview?source=phash-generation")
        self.assertEqual(resp_sched.status_code, 200)
        sched = resp_sched.json()
        self.assertEqual(sched["films"]["selected"], 1)
        self.assertEqual(sched["films"]["applied"], 1)
        self.assertEqual(sched["films"]["shadow_would_apply"], 0)

        resp_bad = self.client.get("/api/v2/phash-cast/overview?source=bogus")
        self.assertEqual(resp_bad.status_code, 400)

        # Without sync heartbeat, resolver never infers sync status from local env
        with patch.dict(os.environ, {"SYNC_FACE_CAST_STATUS_PATH": "/tmp/missing-sync-status-a56.json"}):
            unknown_ov = self.client.get("/api/v2/phash-cast/overview").json()
        self.assertFalse(unknown_ov["services"]["sync"]["known"])
        self.assertEqual(unknown_ov["services"]["sync"]["state"], "unknown")

    def test_face_only_decisions_reach_the_panel_counters(self):
        """raport-review59-2612 B7: the panel must show the films the pilot actually ran.

        A face-only analysis has no row in ``video_phash_jobs`` - its id is the queue row's -
        so every counter that joined only the fingerprint table reported none of them while
        ``dry_run_recent_qualifications`` over the same rows counted them. The repro sat at
        ``shadow_auto_suggestions=0`` next to ``dry_run_evaluated=1``.
        """
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers,"
            " categories, tags, scene_match_source, scene_match_external_id)"
            " VALUES ('telegram:-100:50:3', 'telegram', 'Face-only film', 'chan-a', 900,"
            " '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 'stashdb', 'sc-53')"
        )
        self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                          " VALUES ('telegram:-100:50:3', 'PHASH', %s)", (self.FP,))
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
            " source_kind, run_id, trigger_mode) VALUES ('fo-50-3', 'telegram:-100:50:3',"
            " '/data/cache/phash-ml-frames/fo-3', 'done', 'phash-generation', 'run-53',"
            " 'scheduled')"
        )
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, analysis_job_id, video_id,"
            " level, reason, performer_id, score, score_margin, threshold, required_margin,"
            " support, frames_in, frames_without_face, frames_multiple_faces, frames_small_face,"
            " frames_invalid, faces_usable, model_version, auto_gate, auto_gate_reason)"
            " VALUES ('fo-50-3', NULL, 'fo-50-3', 'telegram:-100:50:3', 'auto',"
            " 'unambiguous', 'stashdb:clara', 0.93, 0.31, 0.72, 0.08, 2, 25, 0, 0, 0, 0, 2,"
            " 'buffalo_l', 'would_apply', 'unambiguous')"
        )
        self.conn.commit()

        every = self.client.get("/api/v2/phash-cast/overview?source=all").json()
        self.assertEqual(every["pipeline"]["shadow_auto_suggestions"], 1,
                         "a face-only ``auto`` decision is a suggestion the panel has to count")
        self.assertEqual(every["films"]["shadow_would_apply"], 1)
        self.assertEqual(every["shadow"]["would_apply_films"], 1)
        self.assertEqual(every["shadow"]["would_apply_decisions"], 1)
        self.assertEqual(every["films"]["selected"], 0,
                         "and it is still not a fingerprint run nobody asked for")

        by_source = self.client.get("/api/v2/phash-cast/overview?source=phash-generation").json()
        self.assertEqual(by_source["films"]["shadow_would_apply"], 1,
                         "the source filter reaches the decision through its analysis row")
        elsewhere = self.client.get("/api/v2/phash-cast/overview?source=queue").json()
        self.assertEqual(elsewhere["films"]["shadow_would_apply"], 0,
                         "the filter still separates the sources it claims to")

    def test_thumbnail_jobs_stay_out_of_the_phash_counters_and_the_window_filters_decisions(self):
        """F16: thumbnail jobs are not pHash work, and the window reaches decisions."""
        self._seed_sample_state()
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind)"
            " VALUES ('thumb-1', 'telegram:-100:50:1', 'stash-v1', 'default', 600000000,"
            " 'operator', 'done', 'thumbnail')"
        )
        self.conn.commit()

        overview = self.client.get("/api/v2/phash-cast/overview").json()
        phash_done = self.conn.execute(
            "SELECT count(*) FROM video_phash_jobs WHERE state = 'done' AND job_kind = 'phash'"
        ).fetchone()[0]
        self.assertEqual(overview["pipeline"]["phash_jobs_done"], phash_done)

        recent = self.client.get("/api/v2/phash-cast/decisions?hours=1").json()
        old = self.client.get("/api/v2/phash-cast/decisions?hours=1&source=all").json()
        self.assertEqual(recent["filters"]["hours"], 1)
        self.assertEqual(old["filters"]["hours"], 1)
        self.conn.execute(
            "UPDATE face_cast_decisions_audit SET created_at = CURRENT_TIMESTAMP - interval '10 days'"
        )
        self.conn.commit()
        after = self.client.get("/api/v2/phash-cast/decisions?hours=1").json()
        self.assertEqual(after["decisions"], [])
        everything = self.client.get("/api/v2/phash-cast/decisions").json()
        self.assertTrue(everything["decisions"])
        self.assertIsNone(everything["filters"]["hours"])

    def test_settings_audit_write_protection_and_emergency_stop(self):
        self.assertEqual(self.ro_client.post("/api/v2/phash-cast/stop", json={}).status_code, 403)
        bad = self.client.post(
            "/api/v2/phash-cast/settings",
            json={"schedule_analysis_enabled": True, "auto_apply_enabled": False, "auto_mode": "auto"},
        )
        self.assertEqual(bad.status_code, 400)

        with patch.dict(
            os.environ,
            _process_env({"ADULT_HUB_BIOMETRIC_ENABLED": "true", "PHASH_FACE_SHADOW_ENABLED": "true"}),
            clear=True,
        ):
            ok = self.client.post(
                "/api/v2/phash-cast/settings",
                json={
                    "schedule_analysis_enabled": True,
                    "auto_apply_enabled": True,
                    "auto_mode": "shadow",
                    "reason": "stage pilot",
                },
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertTrue(ok.json()["settings"]["schedule_analysis_enabled"])
            self.assertEqual(ok.json()["settings"]["auto_mode"], "shadow")
            self.assertEqual(ok.json()["events"][0]["actor"], "ops@local")

            stopped = self.client.post("/api/v2/phash-cast/stop", json={"reason": "halt"})
            self.assertEqual(stopped.status_code, 200)
            self.assertEqual(stopped.json()["settings"]["auto_mode"], "off")
            self.assertFalse(stopped.json()["settings"]["schedule_analysis_enabled"])

    def test_opt_in_eligibility_requires_adult_verification_and_persists(self):
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES ('stashdb:dana', 'stashdb', 'dana', 'Dana Dusk', true)"
        )
        self.conn.commit()
        unverified = self.client.post(
            "/api/v2/phash-cast/eligibility/performers",
            json={"performer_id": "stashdb:dana", "opt_in_enabled": True, "adult_verified": False},
        )
        self.assertEqual(unverified.status_code, 400)
        missing = self.client.post(
            "/api/v2/phash-cast/eligibility/performers",
            json={"performer_id": "stashdb:missing", "opt_in_enabled": True, "adult_verified": True},
        )
        self.assertEqual(missing.status_code, 404)

        p_ok = self.client.post(
            "/api/v2/phash-cast/eligibility/performers",
            json={
                "performer_id": "stashdb:dana",
                "opt_in_enabled": True,
                "adult_verified": True,
                "verification_note": "18+ verified",
            },
        )
        self.assertEqual(p_ok.status_code, 200)
        s_ok = self.client.post(
            "/api/v2/phash-cast/eligibility/sources",
            json={
                "source_kind": "channel",
                "source_value": "Channel Beta",
                "opt_in_enabled": True,
                "adult_verified": True,
            },
        )
        self.assertEqual(s_ok.status_code, 200)
        listed = self.client.get("/api/v2/phash-cast/eligibility").json()
        self.assertEqual(listed["performers"][0]["performer_id"], "stashdb:dana")
        self.assertEqual(listed["sources"][0]["source_key"], "channel:channel beta")

    def test_decisions_list_dry_run_revert_and_batch_undo(self):
        applied_id = self._seed_sample_state()
        listing = self.client.get("/api/v2/phash-cast/decisions?source=phash-generation&outcome=applied")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(len(listing.json()["decisions"]), 1)

        # A SHADOW run leaves nothing to revert: no shadow decision exists at all,
        # so the only revertable row is the automatic one.
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM face_cast_decisions_audit WHERE mode = 'shadow'"
            ).fetchone()[0],
            0,
        )
        missing = self.client.post("/api/v2/phash-cast/decisions/999999/revert",
                                   json={"dry_run": False})
        self.assertIn(missing.status_code, (404, 409))
        # Default dry_run=True makes no change
        dry = self.client.post(f"/api/v2/phash-cast/decisions/{applied_id}/revert", json={})
        self.assertEqual(dry.status_code, 200)
        self.assertEqual(dry.json()["status"], "would_revert")

        # Real revert via batch endpoint
        real = self.client.post("/api/v2/phash-cast/batches/run-50/revert", json={"dry_run": False, "reason": "rollback"})
        self.assertEqual(real.status_code, 200, real.text)
        self.assertEqual(real.json()["reverted"], 1)
        self.assertEqual(
            self.client.get("/api/v2/phash-cast/overview").json()["films"]["reverted"],
            1,
        )
