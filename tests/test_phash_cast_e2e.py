"""End-to-end 20-video synthetic benchmark & integration test for A48-A52 (A53)."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import resolver.face_analysis_worker as worker
from common.face_cast_auto import normalize_source_key
from pg_helper import PgTestCase
from resolver import admin_v2_phash_cast
from sync.duplicate_job_external_handlers import _action_phash_generation

_V_EVA = [1.0, 0.0, 0.0, 0.0]
_V_NORA = [0.0, 1.0, 0.0, 0.0]
_V_LUNA = [0.0, 0.0, 1.0, 0.0]


class PhashCastTwentyVideoE2ETest(PgTestCase):
    MODEL = "buffalo_l"

    def _admin_client(self) -> TestClient:
        async def _json_body(request):
            raw = await request.body()
            return json.loads(raw.decode("utf-8")) if raw else None

        fake_admin = SimpleNamespace(
            HUB_DB_URL=self.db_url,
            _admin_blocked=lambda _req: False,
            _write_denied=lambda _req: None,
            _json_body=_json_body,
            _actor=lambda _req: "pilot-ops",
        )
        app = FastAPI()
        app.include_router(admin_v2_phash_cast.build_router(fake_admin))
        return TestClient(app)

    def _seed_catalog(self) -> None:
        for pid, name in (
            ("stashdb:eva", "Eva Eligible"),
            ("stashdb:nora", "Nora NoOptIn"),
            ("stashdb:luna", "Luna Lookalike"),
        ):
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) "
                "VALUES (%s, 'stashdb', %s, %s, true)",
                (pid, pid.split(":")[-1], name),
            )
            self.conn.execute(
                "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
                "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
                "single_face_count, accepted_reference_count, excluded_reference_count, "
                "consensus_threshold, minimum_support, minimum_coverage, reference_set_updated_at, built_at) "
                "VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
                "now() - interval '2 hours', now() - interval '2 hours')",
                (pid, self.MODEL, b"\x00" * 16),
            )
        self.conn.execute(
            "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
            "VALUES ('stashdb:eva', 'Evie E', 'evie e', 'stashdb', true)"
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now() - interval '1 hour', 3, 1, 1, 0.6, 0.45)"
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_exclusions (performer_id, group_label, reasons) "
            "VALUES ('stashdb:luna', 'group-1', ARRAY['centroid>=0.6'])"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers "
            "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES ('stashdb:eva', true, true, 'admin', CURRENT_TIMESTAMP), "
            "       ('stashdb:luna', true, true, 'admin', CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, 'channel', 'chan-optin', true, true, 'admin', CURRENT_TIMESTAMP)",
            (normalize_source_key("channel", "chan-optin"),),
        )
        for i in range(1, 21):
            if i != 12:
                mvid = f"telegram:-100:900:{i}"
                self.conn.execute(
                    "INSERT INTO face_cast_eligible_sources "
                    "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
                    "VALUES (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP)",
                    (normalize_source_key("video", mvid), mvid),
                )

    def _video_spec(self, idx: int) -> tuple[str, str, str, list[str], str | None, str | None, dict]:
        cast_map = {4: ["Existing Star"], 5: ["Existing Star"], 6: ["Existing Star"], 7: ["Eva Eligible"], 8: ["Eva Eligible"]}
        kind_map = {11: "nora", 15: "override", 16: "rejected_alias", 17: "luna", 18: "no_face", 19: "zero_frames", 20: "zero_frames"}
        res_name = {"nora": "Nora NoOptIn", "luna": "Luna Lookalike"}.get(kind_map.get(idx, "eva"), "Eva Eligible")
        ch = "chan-untrusted" if idx == 12 else "chan-optin"
        title = f"Best Of Promo Trailer {idx}" if idx in (13, 14) else f"Studio Scene {idx}"
        if idx in (9, 10):
            return kind_map.get(idx, "eva"), title, ch, cast_map.get(idx, []), None, None, {}
        return kind_map.get(idx, "eva"), title, ch, cast_map.get(idx, []), "stashdb", f"sc-{idx}", {"performers": [res_name]}

    def _seed_twenty_videos(self) -> dict[str, str]:
        scenarios: dict[str, str] = {}
        for i in range(1, 21):
            vid = f"telegram:-100:900:{i}"
            kind, title, ch, cast, c_src, c_ext, res = self._video_spec(i)
            scenarios[vid] = kind
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
                "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
                "VALUES (%s, 'telegram', %s, %s, 900, %s::jsonb, '[]'::jsonb, '[]'::jsonb, %s, %s, %s::jsonb)",
                (vid, title, ch, json.dumps(cast), c_src, c_ext, json.dumps(res)),
            )
        self.conn.execute(
            "INSERT INTO video_metadata_overrides (video_id, fields, revision) "
            "VALUES ('telegram:-100:900:15', '{\"performers\": []}'::jsonb, 1)"
        )
        self.conn.execute(
            "INSERT INTO video_cast_proposals "
            "(proposal_id, video_id, performer_name, source, status, decided_at, decided_by) "
            "VALUES ('rej-alias-16', 'telegram:-100:900:16', 'Evie E', 'manual', 'rejected', CURRENT_TIMESTAMP, 'reviewer')"
        )
        for hist_i in (101, 102):
            hvid = f"telegram:-100:900:{hist_i}"
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, performers, categories, tags) "
                "VALUES (%s, 'telegram', %s, 900, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)",
                (hvid, f"Historical {hist_i}"),
            )
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
                "VALUES (%s, 'PHASH', 'aaaabbbbccccdddd')",
                (hvid,),
            )
        self.conn.commit()
        return scenarios

    def _run_pipeline(self, scenarios: dict[str, str], tmpdir: str) -> tuple[dict, int, list[str], float]:
        stream_reads: list[str] = []
        galleries = {"stashdb:eva": tuple(_V_EVA), "stashdb:nora": tuple(_V_NORA), "stashdb:luna": tuple(_V_LUNA)}

        def fake_phash(video_id, duration, **kwargs):
            stream_reads.append(video_id)
            ml_dir = Path(kwargs["ml_frames_dir"])
            if scenarios.get(video_id) == "zero_frames":
                kwargs["ml_stats_sink"]["frames_written"] = 0
            else:
                (ml_dir / "f1.jpg").write_bytes(b"jpg1")
                (ml_dir / "f2.jpg").write_bytes(b"jpg2")
                kwargs["ml_stats_sink"]["frames_written"] = 2
            return (f"{int(video_id.split(':')[-1]):016x}", 2048)

        def fake_analyse(frames_dir, video_id):
            kind = scenarios.get(video_id)
            if kind == "no_face":
                return {
                    "status": "ok",
                    "video_id": video_id,
                    "model_version": self.MODEL,
                    "frames": {"frames_in": 25, "faces_usable": 0, "frames_without_face": 25},
                    "observations": [],
                }
            vec = _V_NORA if kind == "nora" else (_V_LUNA if kind == "luna" else _V_EVA)
            return {
                "status": "ok",
                "video_id": video_id,
                "model_version": self.MODEL,
                "frames": {"frames_in": 25, "faces_usable": 2},
                "observations": [
                    {"embedding": vec, "box_min_side": 128, "timestamp": 5.0},
                    {"embedding": vec, "box_min_side": 128, "timestamp": 35.0},
                ],
            }

        env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
            "PHASH_FACE_ANALYSIS_QUEUE": "true",
            "FACE_CAST_AUTO_MODE": "auto",
            "FACE_CAST_AUTO_APPLY_ENABLED": "true",
            "PHASH_ML_FRAMES_DIR": tmpdir,
        }
        with patch.dict(os.environ, env, clear=True), \
             patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash), \
             patch.object(worker, "DB_URL", self.db_url), \
             patch.object(worker, "analyse_frames", side_effect=fake_analyse), \
             patch("resolver.face_shadow.gallery_inputs_cached", return_value=(galleries, {"stashdb:luna"})):
            t0 = time.perf_counter()
            sched_res, _ = _action_phash_generation(self.conn, "run-e2e-20", {"limit": 50}, tmpdir, None)
            processed = 0
            while worker.run_cycle(self.conn) is not None:
                processed += 1
            return sched_res, processed, stream_reads, time.perf_counter() - t0

    def test_twenty_video_scheduled_phash_face_cast_pipeline_and_batch_undo(self):
        self._seed_catalog()
        scenarios = self._seed_twenty_videos()
        client = self._admin_client()

        with tempfile.TemporaryDirectory() as tmpdir:
            sched_res, processed, stream_reads, elapsed = self._run_pipeline(scenarios, tmpdir)
            self.assertEqual(os.listdir(tmpdir), [])

        self.assertEqual(len(stream_reads), 20)
        self.assertEqual(sched_res["phash_generated"], 20)
        self.assertEqual(sched_res["face_analysis_queued"], 18)
        self.assertEqual(sched_res["face_analysis_no_frames"], 2)
        self.assertEqual(processed, 18)
        self.assertLess(elapsed, 15.0)

        ov = client.get("/api/v2/phash-cast/overview?source=phash-generation").json()
        self.assertEqual(ov["films"]["selected"], 20)
        self.assertEqual(ov["films"]["phash_stored"], 20)
        self.assertEqual(ov["films"]["no_frames"], 2)
        self.assertEqual(ov["films"]["no_usable_face"], 1)
        self.assertEqual(ov["films"]["ambiguous"], 1)
        self.assertEqual(ov["films"]["applied"], 6)
        self.assertEqual(ov["films"]["cast_first"], 3)
        self.assertEqual(ov["films"]["cast_widened"], 3)
        self.assertEqual(ov["decisions"]["already_in_cast"], 2)
        self.assertEqual(ov["decisions"]["blocked"], 8)

        undo_dry = client.post("/api/v2/phash-cast/batches/run-e2e-20/revert", json={"dry_run": True}).json()
        self.assertEqual(undo_dry["reverted"], 6)
        undo_real = client.post("/api/v2/phash-cast/batches/run-e2e-20/revert", json={"dry_run": False}).json()
        self.assertEqual((undo_real["reverted"], undo_real["conflicts"]), (6, 0))
        for i, expected in ((1, []), (2, []), (3, []), (4, ["Existing Star"]), (5, ["Existing Star"]), (6, ["Existing Star"])):
            cast = json.loads(self.conn.execute("SELECT performers::text FROM videos WHERE id=%s", (f"telegram:-100:900:{i}",)).fetchone()[0])
            self.assertEqual(cast, expected)
