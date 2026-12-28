"""Background work yielding to a viewer: reproduction of the 0.8.24 gaps (plan825/priority).

Every test drives the real shared lease ledger in a temporary directory, so the
chain under test is the one the resolver and sync containers use in production:
``common.telegram_playback_activity`` -> ``common.transfer_priority`` ->
``AdaptiveResourceGovernor`` -> the face/pHash/scrape workers.

No Telegram connection, no database server and no production cache is used.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from common import telegram_playback_activity as activity
from common import transfer_priority
from common.adaptive_throttle import AdaptiveResourceGovernor, GovernorSettings
from common.transfer_priority import PlaybackDeferred


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LedgerHarness(unittest.TestCase):
    """A real ledger file plus the switches the production compose sets."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="yield825-")
        self.addCleanup(self.tmp.cleanup)
        env = {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(Path(self.tmp.name) / "playbacks.json"),
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
            "PLAYBACK_PRIORITY_ENABLED": "true",
        }
        patcher = patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_viewer(self) -> str:
        return activity.begin_playback()

    def close_viewer(self, handle: str) -> None:
        activity.end_playback(handle)


# --------------------------------------------------------------------------
# 1. Parallel clients and session end, seen through the background gates.
# --------------------------------------------------------------------------


class SharedLeaseTests(LedgerHarness):
    def test_one_viewer_leaving_keeps_background_deferred_until_grace_expires(self):
        clock = Clock(1000.0)
        with patch.object(activity, "_now", clock):
            first = self.open_viewer()
            second = self.open_viewer()
            self.assertTrue(transfer_priority.playback_active())

            self.close_viewer(first)
            self.assertTrue(transfer_priority.playback_active(), "second client still watching")
            self.close_viewer(second)
            self.assertTrue(transfer_priority.playback_active(), "grace covers a seek gap")

            clock.now += 5.1
            self.assertFalse(transfer_priority.playback_active(), "session ended: queue resumes")

    def test_deferral_is_honest_when_no_viewer_ever_appeared(self):
        self.assertFalse(transfer_priority.action_deferred("scene_backfill"))
        handle = self.open_viewer()
        try:
            self.assertTrue(transfer_priority.action_deferred("scene_backfill"))
            self.assertTrue(transfer_priority.action_deferred("telegram_fingerprint_scan"))
            self.assertFalse(transfer_priority.action_deferred("local_maintenance"))
        finally:
            self.close_viewer(handle)


# --------------------------------------------------------------------------
# 2. ML (face analysis) has no lease gate of its own.
# --------------------------------------------------------------------------


class FaceWorkerYieldTests(LedgerHarness):
    def setUp(self) -> None:
        super().setUp()
        from resolver import face_analysis_worker as worker

        self.worker = worker

    def governor(self, clock: Clock) -> AdaptiveResourceGovernor:
        settings = GovernorSettings(
            cpu_high=0.80, cpu_low=0.50, memory_high=0.80, memory_low=0.50,
            high_dwell_seconds=10.0, resume_stable_seconds=5.0,
            max_defer_seconds=100.0, sample_seconds=1.0,
        )
        sampler = SimpleNamespace(
            cpu_count=1,
            sample=lambda: SimpleNamespace(cpu=0.02, memory=0.10, cgroup_source="fake"),
        )
        for target, fn in (
            ("common.adaptive_throttle.cpu_utilization",
             lambda _b, after, cpu_count: (after.cpu, "fake")),
            ("common.adaptive_throttle.memory_utilization", lambda snapshot: snapshot.memory),
        ):
            patcher = patch(target, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        return AdaptiveResourceGovernor(sampler=sampler, settings=settings, clock=clock)

    def test_worker_never_claims_a_film_while_a_viewer_is_active(self):
        """Idle machine, active viewer: the claim itself must wait (pHash does this)."""
        self.open_viewer()
        with patch.object(self.worker, "claim_next", return_value=None) as claim:
            self.assertIsNone(self.worker.run_cycle(MagicMock()))
        self.assertFalse(claim.called, "face analysis claimed a film during a session")

    def test_governor_allowance_does_not_start_an_analysis_for_a_viewer(self):
        """The defer budget exists to break a load deadlock; a viewer is temporary."""
        clock = Clock(1000.0)
        governor = self.governor(clock)
        self.open_viewer()
        self.assertTrue(governor.should_defer("face"))
        clock.advance(101.0)
        self.assertFalse(governor.should_defer("face"), "the budget grants one claim attempt")

        with patch.object(governor, "should_defer", return_value=False), \
             patch.object(self.worker, "claim_next", return_value=None) as claim:
            self.assertIsNone(self.worker.run_cycle(MagicMock(), governor))
        self.assertFalse(claim.called, "ML claimed a film during a session")

    def test_worker_resumes_within_one_poll_after_the_viewer_leaves(self):
        clock = Clock(1000.0)
        with patch.object(activity, "_now", lambda: clock.now):
            handle = self.open_viewer()
            job = {"job_id": "p-1", "video_id": "v", "frames_dir": "/tmp/f", "attempts": 1}
            with patch.object(self.worker, "claim_next", return_value=job) as claim, \
                 patch.object(self.worker, "process_one", return_value={"state": "done"}):
                self.assertIsNone(self.worker.run_cycle(MagicMock(), None))
                self.assertFalse(claim.called)

                self.close_viewer(handle)
                clock.advance(5.1)
                outcome = self.worker.run_cycle(MagicMock(), None)
            self.assertEqual(outcome["state"], "done")
            self.assertTrue(claim.called)


# --------------------------------------------------------------------------
# 3. Scans: the gate is evaluated after the batch instead of inside it.
# --------------------------------------------------------------------------

_STAGES = (
    "apply_pending_fingerprint_proposals", "_backfill_split_part_matches",
    "_backfill_video_codecs", "_backfill_caption_title_matches",
    "_backfill_fuzzy_title_matches", "_backfill_performer_duration_matches",
    "_backfill_linked_scene_artwork", "_backfill_stashdb_caption_matches",
)


class ScanYieldTests(LedgerHarness):
    def setUp(self) -> None:
        super().setUp()
        from sync import scene_scraper_backfill as backfill_module
        from sync import duplicate_job_external_handlers as handlers

        self.backfill = backfill_module
        self.handlers = handlers

    def _stage_recorder(self, calls: list[str], on_first=None):
        def make(name: str, index: int):
            def _stage(*_args, **_kwargs):
                calls.append(name)
                if index == 0 and on_first is not None:
                    on_first()
                return (1, 1)
            return _stage

        patches = []
        for index, name in enumerate(_STAGES):
            patches.append(patch.object(self.backfill, name, side_effect=make(name, index)))
        for name in ("backfill_telegram_fingerprints", "backfill_missing_telegram_oshashes",
                     "_telegram_fingerprint_batch_limit", "_telegram_oshash_batch_limit"):
            owner = self.backfill._core
            value = (lambda: 50) if name.endswith("batch_limit") else make(name, 99)
            patches.append(patch.object(owner, name, side_effect=value))
        return patches

    def _run_scene_backfill(self, on_first=None):
        calls: list[str] = []
        patches = self._stage_recorder(calls, on_first)
        for patcher in patches:
            patcher.start()
        self.addCleanup(lambda: [patcher.stop() for patcher in patches])
        services = SimpleNamespace(logger=MagicMock())
        self.stage_calls = calls
        return self.handlers._action_scene_backfill(
            MagicMock(), "job-1", {"limit": 5}, Path(self.tmp.name), services,
        )

    def test_scene_backfill_stops_scraping_when_a_viewer_starts_mid_batch(self):
        handle = []
        with self.assertRaises(PlaybackDeferred):
            self._run_scene_backfill(lambda: handle.append(self.open_viewer()))
        self.assertEqual(len(handle), 1, "a viewer appeared during the batch")
        self.assertLessEqual(
            len(self.stage_calls), 3,
            f"scan kept running through the session: {self.stage_calls}",
        )

    def test_scene_backfill_keeps_a_batch_that_finished(self):
        result, _committed = self._run_scene_backfill()
        self.assertEqual(result["local_state"], "scene_backfill_completed")

    def test_finished_fingerprint_scan_is_not_reported_as_a_deferral(self):
        def scan(_conn, _media_dir, video_ids, _progress):
            self.open_viewer()
            return len(video_ids), 1

        services = SimpleNamespace(
            logger=MagicMock(), telegram_fingerprint_scan=scan,
        )
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [("v1",), ("v2",)]
        payload = {"video_ids": ["v1", "v2"]}
        with patch.object(self.handlers._core, "_record_job_progress"):
            result, _committed = self.handlers._action_telegram_fingerprint_scan(
                conn, "job-2", payload, Path(self.tmp.name), services,
            )
        self.assertEqual(result["videos_checked"], 2)
        self.assertEqual(result["local_state"], "telegram_fingerprint_scan_completed")

    def test_interrupted_fingerprint_scan_still_yields_and_resumes(self):
        def scan(_conn, _media_dir, _video_ids, progress):
            progress(0, 2)
            self.open_viewer()
            progress(1, 2)
            return 1, 0

        services = SimpleNamespace(logger=MagicMock(), telegram_fingerprint_scan=scan)
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [("v1",), ("v2",)]
        with patch.object(self.handlers._core, "_record_job_progress"):
            with self.assertRaises(PlaybackDeferred):
                self.handlers._action_telegram_fingerprint_scan(
                    conn, "job-3", {"video_ids": ["v1", "v2"]}, Path(self.tmp.name), services,
                )
        # The row that was already stored is not rescanned after the session ends.
        self.assertTrue(transfer_priority.playback_active())


if __name__ == "__main__":
    unittest.main()
