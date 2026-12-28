"""Priority-chain checks the plan825/priority patch left unproven (p0-2812/priority).

Same discipline as ``tests/test_background_yield825``: every test drives the real
shared lease ledger in a temporary directory with a fake clock. No database, no
Telegram, no production cache. These cover the dimensions the roadmap task asks
to verify that the 825 patch's nine tests did not: pause held across heartbeats,
expiry of an abandoned (never-closed) session, resumption after the *last* viewer,
requeue-without-loss of an interrupted batch, and the absence of permanent
starvation of the background queue.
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
from common.transfer_priority import PlaybackDeferred


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="prio2812-")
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


# ---------------------------------------------------------------------------
# 1. Pause: a viewer that holds its stream keeps priority; a dropped one falls
#    through grace to expiry so the queue is never blocked forever.
# ---------------------------------------------------------------------------


class PauseTests(Harness):
    def test_pause_held_by_heartbeats_keeps_background_deferred(self):
        clock = Clock(1000.0)
        with patch.object(activity, "_now", clock):
            handle = activity.begin_playback()
            # A real paused player refreshes every TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS;
            # the lease must survive a pause far longer than its own TTL.
            for _ in range(6):
                clock.advance(20.0)
                activity.refresh_playback(handle)
                self.assertTrue(transfer_priority.playback_active(),
                                "a paused-but-held stream still owns the transfer")

    def test_pause_that_drops_the_lease_resumes_after_grace(self):
        clock = Clock(2000.0)
        with patch.object(activity, "_now", clock):
            handle = activity.begin_playback()
            activity.end_playback(handle)  # pause closed the HTTP range
            self.assertTrue(transfer_priority.playback_active(),
                            "grace covers the reconnect a pause triggers")
            clock.advance(5.1)
            self.assertFalse(transfer_priority.playback_active(),
                             "a long idle pause frees the queue")


# ---------------------------------------------------------------------------
# 2. Abandoned session: a client that dies without end_playback must expire, or
#    the background queue is starved forever, and must not let work through while
#    the lease is still legitimately held.
# ---------------------------------------------------------------------------


class AbandonedSessionTests(Harness):
    def setUp(self) -> None:
        super().setUp()
        from resolver import face_analysis_worker as worker
        self.worker = worker

    def _cycle(self, claim):
        with patch.object(self.worker, "claim_next", return_value=None) as _claim:
            self.worker.run_cycle(MagicMock(), None)
            claim.append(_claim.called)

    def test_face_worker_holds_while_abandoned_lease_is_still_held(self):
        clock = Clock(3000.0)
        with patch.object(activity, "_now", clock):
            activity.begin_playback()  # never ended: crash, lost cleanup task
            clock.advance(25.0)  # still inside the 30 s TTL
            called: list[bool] = []
            self._cycle(called)
            self.assertFalse(called[0], "lease is still live; ML must not start")

    def test_face_worker_resumes_when_an_abandoned_lease_expires(self):
        clock = Clock(4000.0)
        with patch.object(activity, "_now", clock):
            activity.begin_playback()
            clock.advance(31.0)  # past TTL, no heartbeat, no end
            self.assertFalse(transfer_priority.playback_active())
            called: list[bool] = []
            self._cycle(called)
            self.assertTrue(called[0],
                            "an abandoned viewer must not starve the queue forever")


# ---------------------------------------------------------------------------
# 3. Resumption after the LAST viewer, and requeue-without-loss of a batch.
# ---------------------------------------------------------------------------


class LastViewerTests(Harness):
    def setUp(self) -> None:
        super().setUp()
        from resolver import face_analysis_worker as worker
        self.worker = worker

    def test_background_resumes_only_after_the_last_of_many_viewers_leaves(self):
        clock = Clock(5000.0)
        job = {"job_id": "p-9", "video_id": "v", "frames_dir": "/tmp/f", "attempts": 2}
        with patch.object(activity, "_now", clock):
            first = activity.begin_playback()
            second = activity.begin_playback()
            activity.end_playback(first)  # one leaves; a second still watches
            with patch.object(self.worker, "claim_next", return_value=job) as claim, \
                 patch.object(self.worker, "process_one", return_value={"state": "done"}):
                self.assertIsNone(self.worker.run_cycle(MagicMock(), None))
                self.assertFalse(claim.called, "the remaining viewer still owns priority")

                activity.end_playback(second)  # last viewer leaves
                self.assertIsNone(self.worker.run_cycle(MagicMock(), None),
                                  "grace keeps it deferred across a seek gap")
                clock.advance(5.1)
                outcome = self.worker.run_cycle(MagicMock(), None)
            self.assertEqual(outcome["state"], "done")
            self.assertTrue(claim.called, "queue resumed within one poll after the last viewer")


class RequeueSignalTests(Harness):
    def setUp(self) -> None:
        super().setUp()
        from sync import duplicate_job_external_handlers as handlers
        self.handlers = handlers

    def test_interrupted_scene_batch_raises_the_requeue_signal(self):
        # A viewer mid-batch: the handler must raise PlaybackDeferred specifically,
        # the exception the worker maps to "state='queued', attempts=GREATEST(-1,0)".
        # Anything else would be recorded as a failure and could drop the task.
        import sync.scene_scrapers as scrapers
        services = SimpleNamespace(logger=MagicMock())

        def scenes(_conn, _media_dir, limit=50, stop_requested=None, **_kw):
            # honour the gate exactly like the real stage loop: stop at the first check
            if stop_requested is not None and stop_requested():
                return 0, 0
            activity.begin_playback()  # viewer appears partway through the batch
            stop_requested()  # the gate now reports yielded=True
            return 3, 3

        with patch.object(scrapers, "backfill_scenes", side_effect=scenes), \
             patch.object(self.handlers._core, "_record_job_progress"):
            with self.assertRaises(PlaybackDeferred):
                self.handlers._action_scene_backfill(
                    MagicMock(), "job-r", {"limit": 5}, Path(self.tmp.name), services,
                )

    def test_completed_scene_batch_is_not_requeued(self):
        # No viewer ever appeared: the finished batch is committed work, so it must
        # return normally (requeueing completed work would re-scan under the next pass).
        import sync.scene_scrapers as scrapers
        services = SimpleNamespace(logger=MagicMock())

        def scenes(_conn, _media_dir, limit=50, stop_requested=None, **_kw):
            return limit, limit

        with patch.object(scrapers, "backfill_scenes", side_effect=scenes), \
             patch.object(self.handlers._core, "_record_job_progress"):
            result, _committed = self.handlers._action_scene_backfill(
                MagicMock(), "job-c", {"limit": 5}, Path(self.tmp.name), services,
            )
        self.assertEqual(result["local_state"], "scene_backfill_completed")


if __name__ == "__main__":
    unittest.main()
