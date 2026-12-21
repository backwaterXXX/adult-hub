import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

try:
    import telethon  # noqa: F401
except ImportError:
    telethon_mock = MagicMock()
    sys.modules["telethon"] = telethon_mock
    sys.modules["telethon.tl"] = telethon_mock.tl
    sys.modules["telethon.tl.functions"] = telethon_mock.tl.functions
    sys.modules["telethon.tl.types"] = telethon_mock.tl.types
    sys.modules["telethon.errors"] = telethon_mock.errors
try:
    import numpy  # noqa: F401
except ImportError:
    sys.modules["numpy"] = MagicMock()

from resolver.telegram_stream import ParallelTelegramStreamManager
from sync.telegram_pipeline import _ChannelSync


class StreamGovernorTests(unittest.TestCase):
    def test_only_background_limit_is_delegated(self):
        governor = MagicMock()
        governor.background_limit.return_value = 2
        manager = ParallelTelegramStreamManager(global_workers=8, resource_governor=governor)
        self.assertEqual(manager._background_limit_locked(), 2)
        governor.background_limit.assert_called_once_with(6)

    def test_no_governor_preserves_existing_reserve(self):
        manager = ParallelTelegramStreamManager(global_workers=8)
        self.assertEqual(manager._background_limit_locked(), 6)


class WorkerGovernorTests(unittest.TestCase):
    def test_phash_defers_before_database_probe_or_claim(self):
        import resolver.phash_worker as worker

        governor = MagicMock()
        governor.should_defer.return_value = True
        leader = MagicMock()
        with patch.object(worker.transfer_priority, "priority_enabled", return_value=False), \
             patch.object(worker.phash_jobs, "claim_next") as claim, \
             patch.object(worker, "_stop", MagicMock()):
            worker._run_cycle(leader, 0.0, governor)
        leader.execute.assert_not_called()
        claim.assert_not_called()
        governor.should_defer.assert_called_once_with("phash")

    def test_face_defers_before_claim_and_resets_only_after_claim(self):
        import resolver.face_analysis_worker as worker

        conn = MagicMock()
        governor = MagicMock()
        governor.should_defer.return_value = True
        with patch.object(worker, "claim_next") as claim:
            self.assertIsNone(worker.run_cycle(conn, governor))
        claim.assert_not_called()

        job = {"job_id": "p-1", "video_id": "v", "frames_dir": "/tmp/frames"}
        governor.should_defer.return_value = False
        with patch.object(worker, "claim_next", return_value=job), \
             patch.object(worker, "process_one", return_value={"state": "done"}):
            outcome = worker.run_cycle(conn, governor)
        self.assertEqual(outcome, {"state": "done"})
        governor.note_started.assert_called_once_with("face")
        self.assertEqual(conn.commit.call_count, 2)  # claim commit + final outcome commit


class SyncGovernorTests(unittest.TestCase):
    def test_history_batch_uses_governor_limit(self):
        channel = _ChannelSync.__new__(_ChannelSync)
        governor = MagicMock()
        governor.batch_size.side_effect = lambda requested: max(1, requested // 2)
        channel.services = SimpleNamespace(resource_governor=governor)
        self.assertEqual(channel._batch_limit(100), 50)
        governor.batch_size.assert_called_once_with(100)

    def test_metadata_stage_defers_but_retention_is_not_mapped(self):
        import sync.sync_orchestration as orchestration

        governor = MagicMock()
        governor.should_defer.return_value = True
        with patch.object(orchestration, "_ACTIVE_RESOURCE_GOVERNOR", governor), \
             patch.object(orchestration._core, "stop_requested", return_value=False):
            self.assertTrue(orchestration._skip_stage("metadata_scenes"))
            self.assertFalse(orchestration._skip_stage("library_maintenance"))
        governor.should_defer.assert_called_once_with("metadata")

    def test_title_backfill_and_cleanup_use_metadata_policy(self):
        import sync.sync_orchestration as orchestration

        governor = MagicMock()
        governor.should_defer.return_value = True
        with (
            patch.object(orchestration, "_ACTIVE_RESOURCE_GOVERNOR", governor),
            patch.object(orchestration._core, "stop_requested", return_value=False),
        ):
            self.assertTrue(orchestration._skip_stage("performer_title_backfill"))
            self.assertTrue(orchestration._skip_stage("telegram_title_cleanup"))
        self.assertEqual(
            [call.args[0] for call in governor.should_defer.call_args_list],
            ["metadata", "metadata"],
        )

    def test_duplicate_queue_excludes_only_deferred_costly_actions(self):
        import sync.duplicate_job_worker as worker

        governor = MagicMock()
        governor.should_defer.side_effect = lambda group: group == "phash"
        services = SimpleNamespace(resource_governor=governor, logger=MagicMock())
        conn = MagicMock()
        conn.execute.return_value.rowcount = 0
        with patch.object(worker, "fail_exhausted_jobs", return_value=0), \
             patch.object(worker.transfer_priority, "priority_enabled", return_value=False), \
             patch.object(worker, "_claim_next_job", return_value=None) as claim:
            worker.process_video_duplicate_jobs_locked(conn, MagicMock(), services)
        excluded = claim.call_args.kwargs["excluded_actions"]
        self.assertIn("phash_generation", excluded)
        self.assertIn("telegram_fingerprint_scan", excluded)
        self.assertNotIn("artwork_generate", excluded)
        self.assertNotIn("scene_backfill", excluded)

    def test_shared_group_anti_starvation_does_not_starve_second_action(self):
        from common.adaptive_throttle import AdaptiveResourceGovernor, GovernorSettings
        import sync.duplicate_job_worker as worker

        now = [0.0]
        settings = GovernorSettings(
            max_defer_seconds=10.0,
            sample_seconds=60.0,
        )
        sampler = MagicMock()
        sampler.cpu_count = 1
        sampler.sample.return_value = SimpleNamespace(
            captured_monotonic=0.0, captured_wall=0.0,
            process_cpu_seconds=0.0, children_cpu_seconds=0.0,
            process_max_rss_bytes=0, children_max_rss_bytes=0,
            process_rss_bytes=0, disk={},
            cgroup_cpu_seconds=None, cgroup_cpu_limit=None,
            cgroup_memory_current_bytes=None, cgroup_memory_limit_bytes=None,
            cgroup_source="unavailable",
        )
        with patch("common.adaptive_throttle.memory_utilization", return_value=0.96):
            governor = AdaptiveResourceGovernor(
                playback_active=lambda: False,
                sampler=sampler,
                settings=settings,
                clock=lambda: now[0],
            )
            services = SimpleNamespace(resource_governor=governor, logger=MagicMock())
            conn = MagicMock()
            conn.execute.return_value.rowcount = 0

            with patch.object(worker, "fail_exhausted_jobs", return_value=0), \
                 patch.object(worker.transfer_priority, "priority_enabled", return_value=False), \
                 patch.object(worker, "_claim_next_job", return_value=None) as claim:
                worker.process_video_duplicate_jobs_locked(conn, MagicMock(), services)
            excluded_first = claim.call_args.kwargs["excluded_actions"]
            self.assertIn("phash_generation", excluded_first)
            self.assertIn("telegram_fingerprint_scan", excluded_first)

            now[0] = 11.0
            with patch.object(worker, "fail_exhausted_jobs", return_value=0), \
                 patch.object(worker.transfer_priority, "priority_enabled", return_value=False), \
                 patch.object(worker, "_claim_next_job", return_value=None) as claim_after:
                worker.process_video_duplicate_jobs_locked(conn, MagicMock(), services)
            excluded_after = claim_after.call_args.kwargs["excluded_actions"]
            self.assertNotIn("phash_generation", excluded_after)
            self.assertNotIn("telegram_fingerprint_scan", excluded_after)


if __name__ == "__main__":
    unittest.main()
