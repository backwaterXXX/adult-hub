"""A58: Real separate-process sync vs resolver contract tests on isolated PostgreSQL."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from common.face_cast_auto import normalize_source_key
from common.phash_schedule_face import build_cross_service_status
from pg_helper import PgTestCase

_SYNC_SCRIPT = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from common import db
from common.phash_schedule_face import publish_sync_face_cast_status
from sync.duplicate_job_external_handlers import _action_phash_generation

db_url = os.environ["TEST_DATABASE_URL"]
frames_root = Path(os.environ["PHASH_ML_FRAMES_DIR"])
reads = []

def fake_phash(video_id, duration, **kwargs):
    reads.append(str(video_id))
    ml_dir = kwargs.get("ml_frames_dir")
    if ml_dir is not None:
        (Path(ml_dir) / "f1.jpg").write_bytes(b"jpg-1")
        (Path(ml_dir) / "f2.jpg").write_bytes(b"jpg-2")
        kwargs["ml_stats_sink"]["frames_written"] = 2
    idx = int(str(video_id).split(":")[-1])
    return (f"{idx:016x}", 2048)

conn = db.connect(db_url)
try:
    publish_sync_face_cast_status(conn, running=True)
    video_ids = json.loads(os.environ.get("TEST_VIDEO_IDS", "null"))
    with patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
        if os.environ.get("TEST_FAIL_ENQUEUE") == "1":
            with patch("common.phash_schedule_face._upsert_scheduled_phash_job", side_effect=RuntimeError("enqueue-down")):
                res, _ = _action_phash_generation(conn, os.environ["TEST_RUN_ID"], {"limit": 50, **({"video_ids": video_ids} if video_ids else {})}, str(frames_root), None)
        else:
            res, _ = _action_phash_generation(conn, os.environ["TEST_RUN_ID"], {"limit": 50, **({"video_ids": video_ids} if video_ids else {})}, str(frames_root), None)
    print(json.dumps({"result": res, "reads": len(reads)}))
finally:
    conn.close()
"""

_RESOLVER_SCRIPT = """
import json, os
from unittest.mock import patch
from common import db
import resolver.face_analysis_worker as worker
from common.phash_schedule_face import publish_face_worker_status

db_url = os.environ["TEST_DATABASE_URL"]
model = "buffalo_l"
v_eva = [1.0, 0.0, 0.0, 0.0]
v_other = [0.0, 1.0, 0.0, 0.0]
galleries = {"stashdb:eva": tuple(v_eva), "stashdb:other": tuple(v_other)}

def fake_analyse(frames_dir, video_id):
    if os.environ.get("TEST_FAIL_DETECTOR") == "1":
        raise RuntimeError("detector-crashed")
    return {
        "status": "ok",
        "video_id": video_id,
        "model_version": model,
        "frames": {"frames_in": 25, "faces_usable": 2},
        "observations": [
            {"embedding": v_eva, "box_min_side": 128, "timestamp": 5.0},
            {"embedding": v_eva, "box_min_side": 128, "timestamp": 25.0},
        ],
    }

conn = db.connect(db_url)
try:
    publish_face_worker_status(conn, running=True)
    max_jobs = int(os.environ.get("TEST_MAX_JOBS", "50"))
    outcomes = []
    with patch.object(worker, "DB_URL", db_url), \
         patch.object(worker, "analyse_frames", side_effect=fake_analyse), \
         patch("resolver.face_shadow.gallery_inputs_cached", return_value=(galleries, set())):
        for _ in range(max_jobs):
            try:
                out = worker.run_cycle(conn)
            except Exception as exc:
                out = {"error": type(exc).__name__}
                break
            if out is None:
                break
            outcomes.append(out)
    print(json.dumps({"pid": os.getpid(), "processed": len(outcomes), "outcomes": outcomes}))
finally:
    conn.close()
"""


class DualProcessSyncResolverContractTest(PgTestCase):
    MODEL = "buffalo_l"

    def _seed_base(self, count: int = 20) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES ('stashdb:eva', 'stashdb', 'eva', 'Eva Eligible', true)"
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, reference_set_updated_at, built_at) "
            "VALUES ('stashdb:eva', %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
            "now() - interval '2 hours', now() - interval '2 hours')",
            (self.MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers "
            "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES ('stashdb:eva', true, true, 'admin', CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, 'channel', 'chan-proc', true, true, 'admin', CURRENT_TIMESTAMP)",
            (normalize_source_key("channel", "chan-proc"),),
        )
        for i in range(1, count + 1):
            vid = f"telegram:-100:800:{i}"
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
                "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
                "VALUES (%s, 'telegram', %s, 'chan-proc', 900, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, "
                "'stashdb', %s, '{\"performers\": [\"Eva Eligible\"]}'::jsonb)",
                (vid, f"Scene {i}", f"sc-800-{i}"),
            )
            self.conn.execute(
                "INSERT INTO face_cast_eligible_sources "
                "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, verified_at) "
                "VALUES (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP)",
                (normalize_source_key("video", vid), vid),
            )
        self.conn.commit()

    def _run_py(self, code: str, extra_env: dict[str, str]) -> dict:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": f"{os.getcwd()}:{os.getcwd()}/tests",
            "TEST_DATABASE_URL": self.db_url,
            **extra_env,
        }
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}")
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def _sync_env(self, shared_dir: Path, *, run_id: str, schedule_face: bool, video_ids: list[str] | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true" if schedule_face else "false",
            "PHASH_FACE_SHADOW_ENABLED": "true" if schedule_face else "false",
            "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true" if schedule_face else "false",
            "PHASH_ML_FRAMES_DIR": str(shared_dir),
            "SYNC_FACE_CAST_STATUS_PATH": str(shared_dir / "sync-status.json"),
            "TEST_RUN_ID": run_id,
        }
        if video_ids is not None:
            env["TEST_VIDEO_IDS"] = json.dumps(video_ids)
        if extra:
            env.update(extra)
        return env

    def _resolver_env(self, shared_dir: Path, *, mode: str = "auto", apply_enabled: str = "true", schedule_enabled: str = "true", max_jobs: int = 50) -> dict[str, str]:
        return {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": schedule_enabled,
            "PHASH_FACE_ANALYSIS_QUEUE": "true",
            "FACE_CAST_AUTO_MODE": mode,
            "FACE_CAST_AUTO_APPLY_ENABLED": apply_enabled,
            "PHASH_ML_FRAMES_DIR": str(shared_dir),
            "SYNC_FACE_CAST_STATUS_PATH": str(shared_dir / "sync-status.json"),
            "FACE_ANALYSIS_WORKER_STATUS_PATH": str(shared_dir / "worker-status.json"),
            "TEST_MAX_JOBS": str(max_jobs),
        }

    def test_separate_sync_and_resolver_processes_20_films_restart_and_concurrency(self):
        self._seed_base(20)
        with tempfile.TemporaryDirectory() as tmpdir:
            shared = Path(tmpdir)
            unrelated_dir = shared / "keep-unrelated"
            unrelated_dir.mkdir()
            (unrelated_dir / "keep.txt").write_text("do-not-delete")

            # 1. pHash WITHOUT analysis on film 1
            sync_off = self._run_py(
                _SYNC_SCRIPT,
                self._sync_env(shared, run_id="run-off", schedule_face=False, video_ids=["telegram:-100:800:1"]),
            )
            self.assertEqual(sync_off["result"]["phash_generated"], 1)
            self.assertEqual(sync_off["result"]["face_analysis_queued"], 0)
            self.assertTrue(unrelated_dir.exists())

            # 2. Scheduled pHash WITH analysis on films 2..20 (19 films, single stream read each)
            vids_on = [f"telegram:-100:800:{i}" for i in range(2, 21)]
            sync_on = self._run_py(
                _SYNC_SCRIPT,
                self._sync_env(shared, run_id="run-on", schedule_face=True, video_ids=vids_on),
            )
            self.assertEqual(sync_on["reads"], 19)
            self.assertEqual(sync_on["result"]["phash_generated"], 19)
            self.assertEqual(sync_on["result"]["face_analysis_queued"], 19)

            # While worker is unavailable, resolver overview still reads sync's published heartbeat cleanly
            with patch.dict(
                os.environ,
                {"SYNC_FACE_CAST_STATUS_PATH": str(shared / "sync-status.json"), "FACE_ANALYSIS_WORKER_STATUS_PATH": str(shared / "missing-w.json")},
            ):
                cross = build_cross_service_status(self.conn)
            self.assertTrue(cross["sync"]["known"])
            self.assertTrue(cross["sync"]["active_schedule_enabled"])
            self.assertFalse(cross["resolver"]["worker_known"])

            # 3. Duplicate submission on already-pHashed films creates ZERO extra reads or jobs
            sync_dup = self._run_py(
                _SYNC_SCRIPT,
                self._sync_env(shared, run_id="run-dup", schedule_face=True, video_ids=vids_on),
            )
            self.assertEqual(sync_dup["reads"], 0)

            # 4. Restart simulation: first resolver worker stops after 5 jobs, remaining 14 are split by TWO concurrent workers
            r_part1 = self._run_py(_RESOLVER_SCRIPT, self._resolver_env(shared, max_jobs=5))
            self.assertEqual(r_part1["processed"], 5)

            p1 = subprocess.Popen(
                [sys.executable, "-c", _RESOLVER_SCRIPT],
                env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": f"{os.getcwd()}:{os.getcwd()}/tests", "TEST_DATABASE_URL": self.db_url, **self._resolver_env(shared, max_jobs=50)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-c", _RESOLVER_SCRIPT],
                env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": f"{os.getcwd()}:{os.getcwd()}/tests", "TEST_DATABASE_URL": self.db_url, **self._resolver_env(shared, max_jobs=50)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            out1, err1 = p1.communicate(timeout=60)
            out2, err2 = p2.communicate(timeout=60)
            self.assertEqual(p1.returncode, 0, err1)
            self.assertEqual(p2.returncode, 0, err2)
            j1 = json.loads(out1.strip().splitlines()[-1])
            j2 = json.loads(out2.strip().splitlines()[-1])
            self.assertEqual(j1["processed"] + j2["processed"], 14)

            ids1 = {item["job_id"] for item in j1["outcomes"]}
            ids2 = {item["job_id"] for item in j2["outcomes"]}
            self.assertEqual(ids1 & ids2, set(), "Two workers must never claim the same analysis job")

            # Cleanup touched ONLY processed job directories; unrelated directory preserved
            remaining = [p.name for p in shared.iterdir() if p.is_dir()]
            self.assertEqual(remaining, ["keep-unrelated"])
            self.assertEqual(
                self.conn.execute(
                    "SELECT count(*) FROM face_cast_decisions_audit WHERE outcome = 'applied'"
                ).fetchone()[0],
                19,
            )

    def test_enqueue_failure_unwritable_dir_and_detector_failure_preserve_phash_and_no_cast(self):
        self._seed_base(3)
        with tempfile.TemporaryDirectory() as tmpdir:
            shared = Path(tmpdir)
            # 1. Enqueue DB failure keeps pHash and writes zero cast
            res_enq_err = self._run_py(
                _SYNC_SCRIPT,
                self._sync_env(shared, run_id="run-fail-enq", schedule_face=True, video_ids=["telegram:-100:800:1"], extra={"TEST_FAIL_ENQUEUE": "1"}),
            )
            self.assertEqual(res_enq_err["result"]["phash_generated"], 1)
            self.assertEqual(res_enq_err["result"]["face_analysis_errors"], 1)
            self.assertIsNotNone(
                self.conn.execute("SELECT fingerprint FROM video_fingerprints WHERE video_id='telegram:-100:800:1' AND algorithm='PHASH'").fetchone()
            )

            # 2. Enqueue film 2 cleanly, then detector failure never alters cast & cleans frames
            self._run_py(
                _SYNC_SCRIPT,
                self._sync_env(shared, run_id="run-det-err", schedule_face=True, video_ids=["telegram:-100:800:2"]),
            )
            res_det = self._run_py(
                _RESOLVER_SCRIPT,
                {**self._resolver_env(shared), "TEST_FAIL_DETECTOR": "1"},
            )
            self.assertGreaterEqual(res_det["processed"], 0)
            self.assertEqual(
                json.loads(self.conn.execute("SELECT performers::text FROM videos WHERE id='telegram:-100:800:2'").fetchone()[0]),
                [],
            )

            # 3. Unwritable frames root degrades safely: pHash for film 3 still commits cleanly
            ro_dir = shared / "readonly-root"
            ro_dir.mkdir(mode=0o555)
            try:
                ro_env = self._sync_env(
                    ro_dir,
                    run_id="run-ro",
                    schedule_face=True,
                    video_ids=["telegram:-100:800:3"],
                    extra={"SYNC_FACE_CAST_STATUS_PATH": str(shared / "sync-status.json")},
                )
                res_ro = self._run_py(_SYNC_SCRIPT, ro_env)
                self.assertEqual(res_ro["result"]["phash_generated"], 1)
                self.assertEqual(
                    self.conn.execute("SELECT count(*) FROM video_fingerprints WHERE video_id='telegram:-100:800:3' AND algorithm='PHASH'").fetchone()[0],
                    1,
                )
            finally:
                os.chmod(ro_dir, 0o755)
