"""End to end on synthetic data: a ready pHash, a warm cache, the real queue.

Three things had to be demonstrated rather than argued, so they are asserted here:

* a film whose fingerprint is current really is answered ``complete`` by the
  scheduled route before this change, and after a face-only run every byte of the
  fingerprint rows is still identical;
* frames that the fingerprint run already downloaded are not downloaded again - the
  second pass asks the source for nothing, because the range-cache identity is the
  split phash job's own;
* a film that does not qualify is skipped with one reason and no row, and the standard
  analysis worker closes a ``face-only`` row like any other - keeping its ledger gate,
  which refuses to call a job finished that stored nothing.

The database class needs ``TEST_DATABASE_URL`` pointing at a disposable cluster (it
skips otherwise); the transfer class needs neither a database nor a network.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import common.face_only_analysis as face_only

try:
    from tests.test_video_fingerprints_serving import (
        PREFETCH,
        Completed,
        FingerprintHarness,
        frame_payload,
    )
    from tests.pg_helper import PgTestCase
except ImportError:  # the suite also runs with tests/ on sys.path
    from test_video_fingerprints_serving import (
        PREFETCH,
        Completed,
        FingerprintHarness,
        frame_payload,
    )
    from pg_helper import PgTestCase

from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE

GENERATOR = f"{PHASH_ALGORITHM_VERSION}:{PHASH_DECODER_PROFILE}"
READY = "synthetic:film:ready"
WITH_CAST = "synthetic:film:cast"
NO_PRINT = "synthetic:film:no-phash"
BUSY = "synthetic:film:busy-job"
HELD = "synthetic:film:held-analysis"
DEAD = "synthetic:film:gone-source"
DONE_ALREADY = "synthetic:film:analysed"
ALL_FILMS = [READY, WITH_CAST, NO_PRINT, BUSY, HELD, DEAD, DONE_ALREADY]

# The rows this route must leave exactly as it found them.
SNAPSHOT_TABLES = ("video_fingerprints", "video_phash_provenance", "video_phash_jobs",
                   "video_performers", "video_face_decisions", "video_face_evidence")


def manifest_frames(directory: str) -> list[dict]:
    """The moments a finished extraction left behind, the way the entry reads them."""
    from sync.video_fingerprints import ml_frame_manifest_path

    with open(ml_frame_manifest_path(directory), "r", encoding="utf-8") as handle:
        return json.load(handle)["frames"]


def _remove(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


class StubExtractor:
    """The network stand-in: it writes frames and reports what it would have cost."""

    def __init__(self, *, charges=0, outcomes=None):
        self.charges = int(charges)
        self.outcomes = list(outcomes or [])
        self.calls: list[dict] = []

    def __call__(self, *, video_id, duration, frames_dir, cache_id):
        self.calls.append({"video_id": video_id, "duration": duration,
                           "frames_dir": frames_dir, "cache_id": cache_id})
        if self.outcomes:
            return self.outcomes.pop(0)
        os.makedirs(frames_dir, exist_ok=True)
        Path(frames_dir, "manifest.json").write_text(
            json.dumps({"frames": [{"path": str(Path(frames_dir) / "frame.jpg"),
                                    "timestamp": float(index * 24)}
                                   for index in range(25)]}),
            encoding="utf-8")
        return {"ok": True, "bytes_read": self.charges, "frames_written": 25}


class FaceOnlyQueueTest(PgTestCase):
    """The queue behaviour, on a real PostgreSQL with synthetic rows only."""

    def setUp(self):
        super().setUp()
        self.frames_root = Path(tempfile.mkdtemp(prefix="face-only-e2e-"))
        self.addCleanup(_remove, self.frames_root)
        env = patch.dict(os.environ, {"PHASH_ML_FRAMES_DIR": str(self.frames_root)})
        env.start()
        self.addCleanup(env.stop)
        for video_id in ALL_FILMS:
            self._video(video_id)
        # NO_PRINT stays without a fingerprint: that is the whole point of its case.
        self._fingerprinted(READY, WITH_CAST, BUSY, HELD, DEAD, DONE_ALREADY)
        self._performer(WITH_CAST)
        self._phash_job(BUSY, state="queued")
        self._analysis_row(HELD, state="processing", source_kind="phash-generation")
        self._analysis_row(DONE_ALREADY, state="done", source_kind=face_only.FACE_ONLY_SOURCE)
        self._availability(DEAD, "unavailable")
        self.conn.commit()

    # ---------------------------------------------------------------- fixtures

    def _old_frames(self, name: str) -> str:
        """Frames a finished attempt left under the root: renewal has to clean them."""
        path = self.frames_root / f"ml-frames-old-{name}"
        path.mkdir(parents=True, exist_ok=True)
        (path / "frame.jpg").write_bytes(b"synthetic")
        return str(path)

    def _video(self, video_id, *, provider="telegram", duration=900):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, file_size_bytes, playable)"
            " VALUES (%s, %s, %s, %s, %s, 1)",
            (video_id, provider, video_id, duration, 55_000_000),
        )

    def _fingerprinted(self, *video_ids, fingerprint="0123456789abcdef"):
        """A film the scheduled route answers ``complete`` for: print and artwork."""
        for video_id in video_ids:
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                " VALUES (%s, 'PHASH', %s)", (video_id, fingerprint))
            self.conn.execute(
                "INSERT INTO video_phash_provenance"
                " (video_id, fingerprint, generator_version, decoder_profile,"
                "  submitted_by_user_id)"
                " VALUES (%s, %s, %s, %s, 'synthetic')",
                (video_id, fingerprint, GENERATOR, PHASH_DECODER_PROFILE))
            self.conn.execute(
                "INSERT INTO video_phash_thumbnails (video_id, image_bytes)"
                " VALUES (%s, %s)", (video_id, b"synthetic artwork"))

    def _performer(self, video_id):
        self.conn.execute(
            "INSERT INTO video_performers (video_id, performer_name, \"position\")"
            " VALUES (%s, 'synthetic person', 0)", (video_id,))

    def _phash_job(self, video_id, *, state="queued", job_kind="phash"):
        self.conn.execute(
            "INSERT INTO video_phash_jobs"
            " (id, video_id, algorithm_version, decoder_profile, duration_us,"
            "  submitted_by_user_id, job_kind, state)"
            " VALUES (%s, %s, %s, %s, 900000000, 'synthetic', %s, %s)",
            (f"ph-{video_id}", video_id, PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE,
             job_kind, state))

    def _analysis_row(self, video_id, *, state, source_kind, frames_dir=None):
        """A row as its own route would have filed it - face-only uses the derived id."""
        job_id = (face_only.face_only_job_id(video_id) if source_kind == face_only.FACE_ONLY_SOURCE
                  else f"{source_kind}-{video_id}")
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs"
            " (job_id, video_id, frames_dir, state, source_kind, trigger_mode)"
            " VALUES (%s, %s, %s, %s, %s, 'queue')",
            (job_id, video_id, frames_dir or str(self.frames_root / "ml-frames-gone"),
             state, source_kind))

    def _availability(self, video_id, status):
        """The latest check the cohort reads, on the job row its FK demands."""
        self.conn.execute(
            "INSERT INTO video_duplicate_jobs (id, action, state, payload,"
            " created_at, updated_at) VALUES ('synthetic-check', 'availability_check',"
            " 'done', '{}', clock_timestamp(), clock_timestamp()) ON CONFLICT (id) DO NOTHING")
        self.conn.execute(
            "INSERT INTO video_availability_checks (job_id, video_id, status, checked_at)"
            " VALUES ('synthetic-check', %s, %s, clock_timestamp())", (video_id, status))

    def _snapshot(self) -> dict:
        """Every row of every protected table, as one comparable value."""
        out = {}
        for table in SNAPSHOT_TABLES:
            rows = self.conn.execute(
                f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            out[table] = json.dumps([list(row) for row in rows], default=str, sort_keys=True)
        return out

    def _cohort(self, *, complete_only=True):
        return face_only.cohort(self.conn, limit=100, complete_only=complete_only)

    def _ready(self):
        return [row for row in self._cohort() if row["id"] == READY]

    def _facts(self, *video_ids, complete_only=False):
        """The scanned rows of named films, so a test can state its own order."""
        chosen = set(video_ids) or set(ALL_FILMS)
        return [row for row in self._cohort(complete_only=complete_only)
                if row["id"] in chosen]

    def _run(self, facts=None, *, extractor=None, **kwargs):
        return face_only.run(self.conn, facts=self._ready() if facts is None else facts,
                            extractor=extractor or StubExtractor(), execute=True,
                            run_id="fo-e2e", **kwargs)

    def _rows(self, video_id=READY):
        return face_only.face_only_rows(self.conn, video_id)

    def _state(self, video_id):
        row = self.conn.execute(
            "SELECT state, reason, error FROM video_face_analysis_jobs"
            " WHERE video_id = %s ORDER BY created_at DESC LIMIT 1", (video_id,)).fetchone()
        return None if row is None else (row[0], row[1], row[2])

    # ----------------------------------------------------------------- the gap

    def test_a_ready_fingerprint_is_answered_complete_and_files_nothing(self):
        """The behaviour the report measured: 'complete' means no frames, ever."""
        import common.phash_jobs as phash_jobs

        outcome = phash_jobs.enqueue(self.db_url, video_id=READY, duration_us=900_000_000,
                                    algorithm_version=PHASH_ALGORITHM_VERSION,
                                    decoder_profile=PHASH_DECODER_PROFILE,
                                    user_id="synthetic")
        self.conn.commit()
        self.assertEqual(outcome["outcome"], "complete")
        self.assertIsNone(self._state(READY))

    def test_the_face_only_run_fills_the_gap_the_scheduled_route_left(self):
        tally = self._run()
        self.conn.commit()
        self.assertEqual((tally["queued"], tally["frames_kept"]), (1, 25))
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["state"], rows[0]["attempts"]), ("queued", 0))
        self.assertTrue(Path(rows[0]["frames_dir"]).is_dir())

    def test_the_fingerprint_rows_are_byte_for_byte_identical_after_a_full_run(self):
        before = self._snapshot()
        self._run()
        self.conn.commit()
        self.assertEqual(self._snapshot(), before,
                         "a fingerprint was written by the analysis-only route")

    def test_cast_is_never_touched_by_this_route(self):
        self._run()
        self.conn.commit()
        counted = self.conn.execute(
            "SELECT count(*) FROM video_performers WHERE video_id = %s", (READY,)).fetchone()
        self.assertEqual(int(counted[0]), 0)

    # ------------------------------------------------------------ non-qualifying

    def test_every_film_that_does_not_qualify_is_skipped_with_its_own_reason(self):
        extractor = StubExtractor()
        tally = self._run(self._facts(), extractor=extractor)
        self.conn.commit()
        self.assertEqual([call["video_id"] for call in extractor.calls], [READY])
        self.assertEqual(tally["queued"], 1)
        for video_id in (WITH_CAST, NO_PRINT, BUSY, DEAD):
            self.assertIsNone(self._state(video_id), f"{video_id} got a row anyway")
        # The two films that already had a row must still have exactly that row.
        self.assertEqual(face_only.face_only_rows(self.conn, HELD), [],
                         "face-only queued beside an in-flight analysis")
        self.assertEqual(self._state(HELD)[0], "processing")
        self.assertEqual([row["state"] for row in face_only.face_only_rows(self.conn,
                                                                          DONE_ALREADY)],
                         ["done"], "a finished row was renewed without being asked")

    def test_the_skip_reasons_are_the_ones_the_route_documents(self):
        reasons = {}
        for facts in self._facts():
            _ok, reason = face_only.qualify(facts)
            reasons[facts["id"]] = reason
        self.assertEqual(reasons, {
            READY: "eligible", WITH_CAST: "cast_present",
            NO_PRINT: "fingerprint_incomplete", BUSY: "phash_job_active",
            HELD: "analysis_active", DEAD: "source_unavailable",
            DONE_ALREADY: "analysis_done"})
        for reason in reasons.values():
            self.assertIn(reason, face_only.REASONS)

    def test_a_dry_run_reads_the_queue_and_writes_nothing(self):
        plan = face_only.plan(self.conn, limit=100)
        self.conn.rollback()
        # The default scan stops at the films the scheduled route already answered,
        # so the film without a fingerprint is not even walked.
        self.assertEqual(plan["films_scanned"], len(ALL_FILMS) - 1)
        self.assertEqual(plan["eligible"], 1)
        self.assertEqual(plan["skipped_total"], len(ALL_FILMS) - 2)
        self.assertIsNone(self._state(READY), "a dry run filed a row")
        wide = face_only.plan(self.conn, limit=100, complete_only=False)
        self.conn.rollback()
        self.assertEqual((wide["films_scanned"], wide["eligible"]), (len(ALL_FILMS), 1),
                         "a wider scan started wanting a fingerprint")
        self.assertEqual(list(self.frames_root.iterdir()), [],
                         "a dry run created a frames directory")

    # ------------------------------------------------------------- idempotency

    def test_a_second_run_adds_no_row_and_leaves_no_frames_behind(self):
        self._run()
        self.conn.commit()
        second = self._run()
        self.conn.commit()
        self.assertEqual(len(self._rows()), 1, "two live analyses for one film")
        # The live row is visible in the fresh scan, so the film is refused before
        # extraction; ``enqueue`` refuses it again for the process that raced past it.
        self.assertEqual(second["by_reason"].get("analysis_active"), 1)
        self.assertEqual(second["queued"], 0)
        self.assertEqual(len(list(self.frames_root.iterdir())), 1,
                         "the refused attempt left its directory on disk")

    def test_a_finished_row_is_not_renewed_until_somebody_asks_for_it(self):
        """A look that already happened is not silently re-opened by the next run."""
        stale = self._old_frames("analysed")
        self.conn.execute("UPDATE video_face_analysis_jobs SET frames_dir = %s"
                          " WHERE job_id = %s",
                          (stale, face_only.face_only_job_id(DONE_ALREADY)))
        self.conn.commit()
        quiet = self._run(self._facts(DONE_ALREADY))
        self.conn.commit()
        self.assertEqual((quiet["queued"], quiet["by_reason"].get("analysis_done")), (0, 1))
        self.assertTrue(Path(stale).is_dir(), "a skipped film had its frames cleaned anyway")
        forced = self._run(self._facts(DONE_ALREADY), retry_terminal=True)
        self.conn.commit()
        self.assertEqual(forced["queued"], 1, "an explicit renewal did nothing")
        self.assertEqual(len(self._rows(DONE_ALREADY)), 1,
                         "renewal stacked a row instead of reusing it")
        self.assertEqual(self._rows(DONE_ALREADY)[0]["job_id"],
                         face_only.face_only_job_id(DONE_ALREADY),
                         "the renewal did not meet the row the derived id names")
        self.assertEqual(len(list(self.frames_root.iterdir())), 1,
                         "the renewed attempt left the old frames behind")
        self.assertFalse(Path(stale).exists(),
                         "the frames of the row that was renewed are still on disk")

    # ------------------------------------------------------------- the transfer

    def test_the_extractor_is_asked_for_the_split_phash_cache_identity(self):
        extractor = StubExtractor()
        self._run(extractor=extractor)
        self.assertEqual(extractor.calls[0]["cache_id"], face_only.range_cache_id(READY))
        self.assertEqual(extractor.calls[0]["duration"], 900)

    def test_a_film_yielding_to_a_viewer_costs_no_attempt_and_keeps_nothing(self):
        extractor = StubExtractor(outcomes=[
            {"ok": False, "bytes_read": 0, "reason": "playback_deferred"}])
        tally = self._run(extractor=extractor)
        self.assertEqual((tally["deferred"], tally["queued"]), (1, 0))
        self.assertIsNone(self._state(READY))
        self.assertEqual(list(self.frames_root.iterdir()), [])

    def test_a_film_that_kept_no_frame_is_not_filed(self):
        extractor = StubExtractor(outcomes=[{"ok": True, "bytes_read": 3_000_000,
                                            "frames_written": 0}])
        tally = self._run(extractor=extractor)
        self.assertEqual((tally["queued"], tally["bytes_charged"]), (0, 3_000_000))
        self.assertIsNone(self._state(READY))
        self.assertEqual(list(self.frames_root.iterdir()), [])

    def test_an_exhausted_day_stops_the_batch_and_counts_the_rest(self):
        # The eligible film goes first: the day runs out on the very first look, and
        # the films behind it must be reported as never reached, not as attempted.
        facts = self._facts(READY) + [row for row in self._facts() if row["id"] != READY]
        outcomes = [{"ok": False, "bytes_read": 0,
                     "reason": "daily_transfer_budget_exhausted"}] * len(facts)
        tally = self._run(facts, extractor=StubExtractor(outcomes=outcomes))
        self.conn.commit()
        self.assertEqual(tally["stopped_reason"], "daily_transfer_budget_exhausted")
        self.assertEqual(tally["films_seen"], 1)
        self.assertEqual(tally["not_reached"], len(facts) - 1)
        self.assertGreater(tally["not_reached"], 0)

    def test_cancellation_reports_the_reserved_transfer_and_refunds_nothing(self):
        self._run(extractor=StubExtractor(charges=8_000_000))
        self.conn.commit()
        result = face_only.cancel(self.conn, self._rows()[0]["job_id"], reason="operator",
                                 bytes_charged=8_000_000, attempts=1)
        self.conn.commit()
        self.assertTrue(result["closed"])
        self.assertEqual(result["refunded_bytes"], 0)
        self.assertEqual(result["bytes_charged"], 8_000_000)
        self.assertEqual(self._state(READY), ("skipped", "cancelled:operator", "8000000"))

    def test_a_cancelled_run_closes_only_its_own_rows(self):
        from tools.face_only_analysis import cancel_run

        self._run()
        self.conn.commit()
        self._analysis_row(WITH_CAST, state="queued", source_kind="queue")
        self.conn.commit()
        report = cancel_run(self.db_url, "fo-e2e", reason="operator")
        self.assertEqual((report["rows_seen"], report["rows_closed"],
                         report["refunded_bytes"]), (1, 1, 0))
        self.assertEqual(self._state(WITH_CAST)[0], "queued", "another route's row was closed")
        self.assertEqual(self._state(READY)[0], "skipped")

    def test_a_stop_between_films_reports_the_films_it_never_reached(self):
        facts = self._cohort()
        with patch.object(face_only, "qualify", side_effect=face_only.qualify) as gate:
            calls = iter([False] + [True] * len(facts))
            tally = face_only.run(self.conn, facts=facts, extractor=StubExtractor(),
                                 execute=True, cancel_requested=lambda: next(calls))
        self.conn.commit()
        gate.assert_called_once()
        self.assertTrue(tally["cancelled"])
        self.assertEqual(tally["not_reached"], len(facts) - 1)
        self.assertIsNone(self._state(READY))

    # ------------------------------------------------------- the standard worker

    def test_the_standard_worker_closes_a_face_only_row_like_any_other(self):
        import resolver.face_analysis_worker as worker

        self._run()
        self.conn.commit()
        frames_dir = self._rows()[0]["frames_dir"]
        job = worker.claim_next(self.conn)
        self.assertEqual((job["source_kind"], job["video_id"]),
                         (face_only.FACE_ONLY_SOURCE, READY))

        seen: dict[str, object] = {}

        def fake_analyse(directory, video_id):
            seen["directory"] = directory
            seen["video_id"] = video_id
            seen["moments"] = len(manifest_frames(directory))
            return {"status": "ok", "video_id": video_id, "model_version": "stub-1",
                    "frames": {"frames_in": seen["moments"]}, "observations": []}

        with patch.object(worker, "analyse_frames", side_effect=fake_analyse), \
                patch.object(worker, "evaluate_face_shadow",
                             return_value={"level": "no_result",
                                           "reason": "below_threshold"}) as evaluate:
            outcome = worker.process_one(self.conn, job)
        self.conn.commit()

        self.assertEqual(outcome["state"], "done")
        self.assertEqual(seen["directory"], frames_dir)
        self.assertEqual(seen["video_id"], READY)
        self.assertEqual(seen["moments"], 25, "the analysis was handed fewer moments")
        evaluate.assert_called_once()
        self.assertFalse(Path(frames_dir).exists(), "the frames outlived their row")
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM video_performers WHERE video_id = %s",
            (READY,)).fetchone()[0]), 0)
        self.assertEqual(self._state(READY)[0], "done")

    def test_a_face_only_row_that_stored_no_ledger_is_not_allowed_to_look_finished(self):
        """The night scan's shape: the scoring ran, the ledger write was refused."""
        import resolver.face_analysis_worker as worker

        self._run()
        self.conn.commit()
        frames_dir = self._rows()[0]["frames_dir"]
        job = worker.claim_next(self.conn)
        payload = {"status": "ok", "video_id": READY, "model_version": "stub-1",
                   "frames": {"frames_in": 25}, "observations": []}
        stop = SimpleNamespace(wait=lambda _seconds: None, is_set=lambda: False)
        thin = {"level": "candidate", "reason": "unambiguous",
                "ledger": {"stored_moments": 0, "unwritten": ["decision", "evidence"]}}
        with patch.object(worker, "_stop", stop), \
                patch.object(worker, "analyse_frames", return_value=payload), \
                patch.object(worker, "evaluate_face_shadow", return_value=thin):
            outcome = worker.process_one(self.conn, job)
        self.conn.commit()

        self.assertEqual((outcome["state"], outcome["reason"]),
                         ("queued", "ledger_unwritten"))
        self.assertEqual(self._state(READY)[::2],
                         ("queued", "ledger_unwritten:decision+evidence"))
        self.assertTrue(Path(frames_dir).exists(),
                        "the retry was sent away from the frames it still needs")
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM video_cast_proposals WHERE video_id = %s",
            (READY,)).fetchone()[0]), 0, "a refused ledger reached the reviewer anyway")

        # The second attempt is a normal row again: it closes, and only then loses its
        # frames. raport-review59-2612 B5 - the wait is the row's ``available_at``, so the
        # row is queued and unclaimed rather than held in a sleep inside a lock.
        self.assertIsNone(worker.claim_next(self.conn),
                          "a deferred retry may not be taken before its backoff")
        self.conn.execute(
            "UPDATE video_face_analysis_jobs SET available_at = available_at"
            " - INTERVAL '40 seconds' WHERE job_id = %s", (job["job_id"],))
        self.conn.commit()
        retry = worker.claim_next(self.conn)
        self.assertEqual(retry["job_id"], job["job_id"])
        self.assertEqual(retry["attempts"], 2, "the row was not counted as a second attempt")
        with patch.object(worker, "_stop", stop), \
                patch.object(worker, "analyse_frames", return_value=payload), \
                patch.object(worker, "evaluate_face_shadow",
                             return_value={"level": "candidate", "reason": "unambiguous",
                                           "ledger": {"stored_moments": 2, "unwritten": []}}):
            healed = worker.process_one(self.conn, retry)
        self.conn.commit()

        self.assertEqual(healed["state"], "done")
        self.assertEqual(self._state(READY), ("done", "unambiguous", None))
        self.assertFalse(Path(frames_dir).exists(), "the frames outlived their row")

    def test_the_worker_takes_a_face_only_row_even_with_the_schedule_switch_off(self):
        """The route is separate from the scheduled pipeline, so that flag cannot strand it."""
        import common.phash_schedule_face as schedule_face
        import resolver.face_analysis_worker as worker

        self._run()
        self.conn.commit()
        payload = {"status": "ok", "video_id": READY, "frames": {"frames_in": 25},
                   "observations": []}
        kept = self._rows()[0]["frames_dir"]
        with patch.dict(os.environ, {"PHASH_ML_FRAMES_DIR": str(self.frames_root)},
                        clear=True), \
                patch.object(schedule_face, "schedule_face_analysis_enabled",
                             return_value=False), \
                patch.object(worker, "analyse_frames", return_value=payload), \
                patch.object(worker, "evaluate_face_shadow",
                             return_value={"level": "no_result", "reason": "below_threshold"}):
            job = worker.claim_next(self.conn)
            outcome = worker.process_one(self.conn, job)
            self.conn.commit()
        self.assertEqual((outcome["state"], job["source_kind"]),
                         ("done", face_only.FACE_ONLY_SOURCE))
        self.assertFalse(Path(kept).exists(), "the worker kept the frames of a closed row")

    def test_a_scheduled_row_is_still_skipped_when_the_schedule_is_off(self):
        """The existing guard stays where it was: only face-only rows are unconditional."""
        import common.phash_schedule_face as schedule_face
        import resolver.face_analysis_worker as worker

        self._analysis_row(NO_PRINT, state="queued", source_kind="phash-generation")
        self.conn.commit()
        with patch.dict(os.environ, {"PHASH_FACE_ANALYSIS_QUEUE": "false"}), \
                patch.object(schedule_face, "schedule_face_analysis_enabled",
                             return_value=False), \
                patch.object(worker, "analyse_frames") as analyse:
            job = worker.claim_next(self.conn)
            outcome = worker.process_one(self.conn, job)
            self.conn.commit()
        self.assertEqual(outcome["reason"], "disabled_while_queued")
        analyse.assert_not_called()

    def test_the_shared_recovery_and_purge_passes_see_face_only_rows(self):
        """Nothing here needs its own cleanup: the worker's sweeps already cover it."""
        from common.face_analysis_jobs import orphan_dirs, queue_stats, stale_dirs

        self._run()
        self.conn.commit()
        self.assertGreaterEqual(queue_stats(self.conn)["queued"], 1)
        kept = self._rows()[0]["frames_dir"]
        self.conn.execute("UPDATE video_face_analysis_jobs SET state = 'processing',"
                          " updated_at = clock_timestamp() - interval '48 hours'"
                          " WHERE frames_dir = %s", (kept,))
        self.conn.commit()
        self.assertEqual(stale_dirs(self.conn, hours=24), [kept])
        self.assertEqual(orphan_dirs(self.conn, str(self.frames_root), hours=1), [])


class FaceOnlyWarmTransferTest(FingerprintHarness):
    """Frames the fingerprint run already brought across are not brought again."""

    VIDEO = "telegram:-100:1:42"

    def setUp(self):
        super().setUp()
        self.cache_id = face_only.range_cache_id(self.VIDEO)
        (self.root / "ranges").mkdir(exist_ok=True)

    def _fake_ffmpeg(self, argv, **kwargs):
        target = Path(argv[-1])
        if "-filter_complex" in argv and target.suffix:
            target.write_bytes(b"X" * 400)
        return Completed(stdout=frame_payload())

    def _extract(self, frames_dir: Path, cache_id: str | None = None):
        self.subprocess.run = self._fake_ffmpeg
        return self.phash(self.VIDEO, 2432, ml_frames_dir=str(frames_dir),
                          ml_keep_frames=True,
                          cache_dir=str(self.root / "ranges"),
                          cache_id=cache_id or self.cache_id,
                          byte_budget=8 * PREFETCH)

    def test_the_warm_pass_asks_the_source_for_nothing_and_still_keeps_its_moments(self):
        first, second = self.root / "ml-first", self.root / "ml-second"
        first.mkdir()
        second.mkdir()

        _digest, cold_served = self._extract(first)
        cold_charged = self._charged_bytes()
        self.assertGreater(cold_charged, 0, "the first pass should have cost the film")
        self.assertGreater(self._range_requests(), 0)

        self.ledger.charges.clear()
        self.resolver.requests.clear()
        _digest2, warm_served = self._extract(second)

        self.assertEqual(self._range_requests(), 0,
                         "a warm film was fetched from the source a second time")
        self.assertEqual(self._charged_bytes(), 0,
                         "a warm film was charged to the daily Telegram ledger again")
        self.assertEqual(warm_served, cold_served,
                         "the warm pass decoded less media than the cold one")
        self.assertEqual(len(manifest_frames(str(second))), 25)

    def _range_requests(self) -> int:
        return len([entry for entry in self.resolver.requests if entry[0] != "HEAD"])

    def _charged_bytes(self) -> int:
        return sum(int(count) for count, _kwargs in self.ledger.charges)

    def test_the_identity_is_the_one_the_split_phash_job_used(self):
        # Read from the file, not imported: this harness stubs the modules the worker
        # pulls in, and the claim is about a string, not about behaviour.
        source = (Path(__file__).resolve().parents[1]
                  / "resolver" / "phash_worker.py").read_text(encoding="utf-8")
        self.assertIn("""f"split:{job['video_id']}:{job['algorithm_version']}""", source)
        self.assertEqual(self.cache_id, f"split:{self.VIDEO}:{GENERATOR}")

    def test_a_different_cache_identity_would_have_been_a_second_film(self):
        """The saving is the shared identity, not a cache that happened to be warm."""
        first, other = self.root / "ml-first", self.root / "ml-other"
        first.mkdir()
        other.mkdir()
        self._extract(first)
        charged_after_first = self._charged_bytes()
        self.assertGreater(charged_after_first, 0)

        self.ledger.charges.clear()
        self.resolver.requests.clear()
        self._extract(other, cache_id=f"split:{self.VIDEO}:other-recipe")

        self.assertGreater(self._charged_bytes(), 0,
                           "a foreign identity read the film from the local blocks")
        self.assertGreater(self._range_requests(), 0)


if __name__ == "__main__":
    unittest.main()
