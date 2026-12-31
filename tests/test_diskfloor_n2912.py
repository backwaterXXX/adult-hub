"""Disk floor: new background work stops below the configured free space (Następnie 3).

The byte cap on the range cache bounds one cache; it cannot see space the same
filesystem loses to anything else.  These cases decide the floor from injected
readings, so no test fills a volume, needs PostgreSQL, or touches real data.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

try:
    import telethon  # noqa: F401
except ImportError:
    _telethon = MagicMock()
    sys.modules["telethon"] = _telethon
    sys.modules["telethon.tl"] = _telethon.tl
    sys.modules["telethon.tl.functions"] = _telethon.tl.functions
    sys.modules["telethon.tl.types"] = _telethon.tl.types
    sys.modules["telethon.errors"] = _telethon.errors
try:
    import numpy  # noqa: F401
except ImportError:
    sys.modules["numpy"] = MagicMock()

from common import adaptive_throttle, resource_metrics
from common.adaptive_throttle import (
    AdaptiveResourceGovernor,
    DISK_FLOOR_BYTES_ENV,
    DISK_FLOOR_INODES_ENV,
    DISK_PATHS_ENV,
    DISK_RESUME_MARGIN_ENV,
    DISK_SAMPLE_SECONDS_ENV,
    GovernorSettings,
    disk_headroom,
    disk_watch_paths,
)
from common.resource_metrics import FilesystemUsage, filesystem_usage

GIB = 1024 ** 3
ROOMY = 117 * GIB
FORTY_GIB = 40 * GIB
GROUPS = ("face", "phash", "thumbnails", "artwork", "sync", "metadata", "unknown-group")


def usage(path: str, available: int | None, inodes: int | None = 10_000_000) -> FilesystemUsage:
    """A reading on a volume big enough for the floor to mean something, unless a test says so."""
    return FilesystemUsage(path, available_bytes=available,
                           total_bytes=(available or 0) + 400 * GIB,
                           free_inodes=inodes, total_inodes=30_000_000, fs_id=abs(hash(path)),
                           reason="measured" if available is not None else "path_missing")


def probe(**by_path: FilesystemUsage):
    """A stand-in for statvfs that answers only for the paths a test declares."""
    return lambda path: by_path.get(path, FilesystemUsage(path, reason="path_missing"))


def injected_memory(snapshot) -> float:
    """The value a test put on its own snapshot; the real reading for the default sampler."""
    return snapshot.memory if hasattr(snapshot, "memory") else resource_metrics.memory_utilization(snapshot)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class QuietSampler:
    """CPU and memory comfortably below every threshold: only the disk can act."""

    cpu_count = 1

    def __init__(self) -> None:
        self.snapshots = []

    def sample(self):
        snapshot = SimpleNamespace(cpu=0.05, memory=0.10, cgroup_source="fake-shared")
        self.snapshots.append(snapshot)
        return snapshot


class DiskEnvTests(unittest.TestCase):
    """The setting is a byte count in the project's own units, opt-in like the cache cap."""

    def setUp(self) -> None:
        for name in (DISK_FLOOR_BYTES_ENV, DISK_FLOOR_INODES_ENV, DISK_RESUME_MARGIN_ENV,
                     DISK_PATHS_ENV, DISK_SAMPLE_SECONDS_ENV):
            self.addCleanup(os.environ.pop, name, None)

    def test_no_floor_is_configured_by_default(self):
        os.environ.pop(DISK_FLOOR_BYTES_ENV, None)
        os.environ.pop(DISK_FLOOR_INODES_ENV, None)
        self.assertEqual(adaptive_throttle.configured_disk_floor_bytes(), 0)
        self.assertEqual(adaptive_throttle.configured_disk_floor_inodes(), 0)

    def test_the_setting_is_a_byte_count_and_floors_at_zero(self):
        for raw, expected in (("0", 0), ("-5", 0), ("", 0), ("not-a-number", 0), ("1.5", 0),
                              ("42949672960", 40 * GIB), (" 40000000000 ", 40_000_000_000)):
            with self.subTest(raw=raw):
                os.environ[DISK_FLOOR_BYTES_ENV] = raw
                self.assertEqual(adaptive_throttle.configured_disk_floor_bytes(), expected)

    def test_the_sample_cadence_falls_back_instead_of_spinning(self):
        os.environ.pop(DISK_SAMPLE_SECONDS_ENV, None)
        self.assertEqual(adaptive_throttle.disk_sample_seconds(),
                         adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS)
        for raw, expected in (("0", adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS),
                              ("-3", adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS),
                              ("junk", adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS),
                              ("0.5", adaptive_throttle.MIN_DISK_SAMPLE_SECONDS),
                              ("30", 30.0)):
            with self.subTest(raw=raw):
                os.environ[DISK_SAMPLE_SECONDS_ENV] = raw
                self.assertEqual(adaptive_throttle.disk_sample_seconds(), expected)

    def test_an_operator_overrides_the_watched_filesystem(self):
        os.environ[DISK_PATHS_ENV] = os.pathsep.join(("/mnt/data", "/mnt/media"))
        self.assertEqual(disk_watch_paths(), ("/mnt/data", "/mnt/media"))
        os.environ[DISK_PATHS_ENV] = "  "
        os.environ["PHASH_RANGE_CACHE_DIR"] = "/data/cache/phash-ranges"
        self.addCleanup(os.environ.pop, "PHASH_RANGE_CACHE_DIR", None)
        paths = disk_watch_paths()
        self.assertEqual(paths[0], "/data/cache/phash-ranges")
        self.assertEqual(len(paths), len(set(paths)), "watched paths must be deduplicated")

    def test_the_watch_list_names_the_directories_background_work_writes_into(self):
        os.environ.pop(DISK_PATHS_ENV, None)
        os.environ["CACHE_DIR"] = "/tmp/guard-cache"
        os.environ["MEDIA_DIR"] = "/tmp/guard-media"
        os.environ["DATA_DIR"] = "/tmp/guard-data"
        for name in ("CACHE_DIR", "MEDIA_DIR", "DATA_DIR"):
            self.addCleanup(os.environ.pop, name, None)
        self.assertEqual(disk_watch_paths(), ("/tmp/guard-cache", "/tmp/guard-media", "/tmp/guard-data"))


class FilesystemReadingTests(unittest.TestCase):
    """Aggregated reads only, and the same number ``df`` prints for "Available"."""

    def test_available_bytes_is_what_an_unprivileged_writer_may_still_use(self):
        stat = SimpleNamespace(f_frsize=4096, f_bsize=4096, f_blocks=116_228_515,
                               f_bfree=36_574_205, f_bavail=30_526_333, f_files=30_220_288,
                               f_ffree=14_436_684, f_favail=14_420_853, f_fsid=1, f_flag=0,
                               f_namemax=255)
        with patch("os.statvfs", return_value=stat):
            reading = filesystem_usage("/data")
        self.assertEqual(reading.available_bytes, 30_526_333 * 4096)
        self.assertNotEqual(reading.available_bytes, 36_574_205 * 4096,
                            "the super-user reserve must not be counted as headroom")
        self.assertEqual(reading.free_inodes, 14_420_853)
        self.assertEqual(reading.total_inodes, 30_220_288)
        self.assertEqual(reading.reason, "measured")

    def test_a_platform_without_an_inode_reserve_reports_the_plain_count(self):
        stat = SimpleNamespace(f_frsize=4096, f_bsize=4096, f_blocks=10, f_bfree=9, f_bavail=9,
                               f_files=100, f_ffree=80, f_favail=0, f_fsid=2, f_flag=0,
                               f_namemax=255)
        with patch("os.statvfs", return_value=stat):
            self.assertEqual(filesystem_usage("/data").free_inodes, 80)

    def test_a_missing_or_unreadable_path_is_a_reason_and_not_a_verdict(self):
        self.assertFalse(filesystem_usage("/no/such/path").usable)
        self.assertEqual(filesystem_usage("/no/such/path").reason, "path_missing")
        with patch("os.statvfs", side_effect=OSError(13, "Permission denied")):
            reading = filesystem_usage("/locked")
        self.assertFalse(reading.usable)
        self.assertTrue(reading.reason.startswith("statvfs_failed:"))

    def test_a_real_read_is_aggregated_and_never_writes_anything(self):
        reading = filesystem_usage(os.getcwd())
        self.assertTrue(reading.usable)
        self.assertGreater(reading.available_bytes, 0)
        self.assertLessEqual(reading.available_bytes, reading.total_bytes)


class FloorDecisionTests(unittest.TestCase):
    def test_no_floor_means_no_opinion_but_still_reports_the_space(self):
        decision = disk_headroom(("/data",), floor_bytes=0, floor_inodes=0,
                                 probe=probe(**{"/data": usage("/data", GIB)}))
        self.assertFalse(decision.blocked)
        self.assertEqual(decision.reason, "unconfigured")
        self.assertEqual(decision.available_bytes, GIB)

    def test_breaching_the_floor_blocks_and_names_the_filesystem_that_bound(self):
        decision = disk_headroom(("/data",), floor_bytes=FORTY_GIB, floor_inodes=0,
                                 probe=probe(**{"/data": usage("/data", 39 * GIB)}))
        self.assertTrue(decision.blocked)
        self.assertEqual(decision.reason, "low_space")
        self.assertEqual(decision.bound_path, "/data")

    def test_the_threshold_is_the_configured_number_and_not_one_byte_more(self):
        for available, blocked in ((FORTY_GIB - 1, True), (FORTY_GIB, False), (FORTY_GIB + 1, False)):
            with self.subTest(available=available):
                decision = disk_headroom(("/data",), floor_bytes=FORTY_GIB, floor_inodes=0,
                                         probe=probe(**{"/data": usage("/data", available)}))
                self.assertEqual(decision.blocked, blocked)

    def test_a_roomy_root_does_not_mask_the_data_mount_that_filled_first(self):
        decision = disk_headroom(("/cache", "/media", "/data"),
                                 floor_bytes=FORTY_GIB, floor_inodes=0,
                                 probe=probe(**{"/cache": usage("/cache", ROOMY),
                                                "/media": usage("/media", ROOMY),
                                                "/data": usage("/data", 12 * GIB)}))
        self.assertTrue(decision.blocked)
        self.assertEqual(decision.bound_path, "/data")
        self.assertEqual(decision.available_bytes, 12 * GIB)

    def test_only_paths_that_cannot_be_read_are_skipped(self):
        decision = disk_headroom(("/media", "/data"), floor_bytes=FORTY_GIB, floor_inodes=0,
                                 probe=probe(**{"/data": usage("/data", 30 * GIB)}))
        self.assertTrue(decision.blocked)
        self.assertEqual(decision.bound_path, "/data")

    def test_a_measurement_that_is_missing_never_stops_background_work(self):
        decision = disk_headroom(("/data", "/media"), floor_bytes=FORTY_GIB, floor_inodes=1000,
                                 probe=probe())
        self.assertFalse(decision.blocked)
        self.assertEqual(decision.reason, "unmeasured")
        self.assertEqual(len(decision.readings), 2)

    def test_inodes_are_a_separate_pressure_and_are_reported_together(self):
        space_only = disk_headroom(("/data",), floor_bytes=0, floor_inodes=1_000_000,
                                   probe=probe(**{"/data": usage("/data", ROOMY, inodes=900_000)}))
        self.assertTrue(space_only.blocked)
        self.assertEqual(space_only.reason, "low_inodes")
        both = disk_headroom(("/data",), floor_bytes=FORTY_GIB, floor_inodes=1_000_000,
                             probe=probe(**{"/data": usage("/data", 30 * GIB, inodes=10)}))
        self.assertEqual(both.reason, "low_space_and_inodes")

    def test_the_resume_margin_defaults_to_a_band_and_zero_disables_it(self):
        self.assertEqual(adaptive_throttle.configured_disk_resume_margin_bytes(),
                         adaptive_throttle.DEFAULT_DISK_RESUME_MARGIN_BYTES)
        os.environ[DISK_RESUME_MARGIN_ENV] = "0"
        self.assertEqual(adaptive_throttle.configured_disk_resume_margin_bytes(), 0)
        os.environ[DISK_RESUME_MARGIN_ENV] = "nonsense"
        self.assertEqual(adaptive_throttle.configured_disk_resume_margin_bytes(),
                         adaptive_throttle.DEFAULT_DISK_RESUME_MARGIN_BYTES)

    def test_the_resume_margin_only_holds_a_floor_that_is_already_holding(self):
        barely = FORTY_GIB + GIB
        fresh = disk_headroom(("/data",), floor_bytes=FORTY_GIB, floor_inodes=0,
                              resume_margin_bytes=4 * GIB, was_blocked=False,
                              probe=probe(**{"/data": usage("/data", barely)}))
        self.assertFalse(fresh.blocked)
        latched = disk_headroom(("/data",), floor_bytes=FORTY_GIB, floor_inodes=0,
                                resume_margin_bytes=4 * GIB, was_blocked=True,
                                probe=probe(**{"/data": usage("/data", barely)}))
        self.assertTrue(latched.blocked)
        self.assertEqual(latched.reason, "low_space")


class GovernorFloorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.active = False
        self.space = ROOMY
        self.inodes = 10_000_000
        self.probe_calls = 0
        for name in (DISK_FLOOR_BYTES_ENV, DISK_FLOOR_INODES_ENV, DISK_RESUME_MARGIN_ENV,
                     DISK_PATHS_ENV, DISK_SAMPLE_SECONDS_ENV,
                     "BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED"):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        self.cpu_patch = patch("common.adaptive_throttle.cpu_utilization",
                               side_effect=lambda before, after, cpu_count: (after.cpu, "fake-shared"))
        self.memory_patch = patch("common.adaptive_throttle.memory_utilization",
                                  side_effect=injected_memory)
        self.cpu_patch.start()
        self.memory_patch.start()
        self.addCleanup(self.cpu_patch.stop)
        self.addCleanup(self.memory_patch.stop)

    def disk_probe(self, path: str) -> FilesystemUsage:
        self.probe_calls += 1
        return usage(path, self.space, inodes=self.inodes)

    def governor(self, **overrides) -> AdaptiveResourceGovernor:
        settings = GovernorSettings(cpu_high=0.80, cpu_low=0.50, memory_high=0.80, memory_low=0.50,
                                    high_dwell_seconds=10.0, resume_stable_seconds=5.0,
                                    max_defer_seconds=100.0, sample_seconds=1.0)
        return AdaptiveResourceGovernor(playback_active=lambda: self.active, sampler=QuietSampler(),
                                        settings=settings, clock=self.clock,
                                        disk_probe=self.disk_probe, **overrides)

    def test_without_a_floor_nothing_about_the_governor_changes(self):
        os.environ[DISK_PATHS_ENV] = "/data"
        governor = self.governor()
        self.assertFalse(governor.should_defer("phash"))
        self.assertEqual(governor.background_limit(8), 8)
        self.assertFalse(governor.new_background_blocked())
        self.assertEqual(governor.snapshot()["disk"]["reason"], "unconfigured")

    def test_breaching_the_floor_defers_every_kind_of_new_background_work(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB)})
        self.space = 38 * GIB
        governor = self.governor()
        for group in GROUPS:
            with self.subTest(group=group):
                self.assertTrue(governor.should_defer(group))
        self.assertEqual(governor.background_limit(8), 0)
        self.assertEqual(governor.snapshot()["level"], 3)
        self.assertIn("disk_low", governor.snapshot()["reasons"])

    def test_the_stop_survives_the_kill_switch_of_the_optimisation_governor(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB),
                           "BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED": "false"})
        self.space = 20 * GIB
        governor = self.governor()
        self.assertTrue(governor.should_defer("sync"))
        self.assertTrue(governor.new_background_blocked())
        self.assertIn("disk_low", governor.snapshot()["reasons"])

    def test_the_stop_has_no_anti_starvation_leak(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB)})
        self.space = 30 * GIB
        governor = self.governor(max_defer_seconds=10.0)
        self.assertTrue(governor.should_defer("phash"))
        # Past the allowance the CPU/memory ladder would have granted one claim.
        self.clock.advance(11)
        self.assertTrue(governor.should_defer("phash"))
        self.clock.advance(100)
        self.assertTrue(governor.should_defer("phash"))
        governor.note_started("phash")
        self.assertTrue(governor.should_defer("phash"),
                        "a claim that slipped through must not re-open the gate")

    def test_space_returning_releases_the_gate_without_a_manual_step(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB)})
        self.space = 30 * GIB
        governor = self.governor()
        self.assertTrue(governor.should_defer("phash"))
        self.space = 60 * GIB
        self.assertTrue(governor.should_defer("phash"), "the reading is cached until its cadence")
        self.clock.advance(adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS + 1)
        self.assertFalse(governor.new_background_blocked(), "the floor lifts on its own reading")
        self.assertEqual(governor.snapshot()["disk"]["reason"], "ok")
        # The ladder then returns each group, one level per stable window, still with
        # no human step: deferral lifts at level 1 and the slots are back at level 0.
        self.assertTrue(governor.should_defer("phash"), "level 3 opens the resume window")
        self.clock.advance(6)
        self.assertTrue(governor.should_defer("phash"), "3 -> 2 still defers the phash group")
        self.clock.advance(6)
        self.assertFalse(governor.should_defer("phash"), "2 -> 1 lets the group run again")
        self.clock.advance(6)
        self.assertEqual(governor.background_limit(8), 8, "1 -> 0 returns every slot")

    def test_the_disk_is_read_on_its_own_cadence_not_once_per_decision(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB)})
        governor = self.governor()
        for _ in range(20):
            governor.should_defer("phash")
            self.clock.advance(1)
        self.assertEqual(self.probe_calls, 1)
        self.clock.advance(adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS)
        governor.should_defer("phash")
        self.assertEqual(self.probe_calls, 2)

    def test_a_probe_that_raises_keeps_background_work_running_and_says_so(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB)})
        governor = AdaptiveResourceGovernor(playback_active=lambda: self.active,
                                            sampler=QuietSampler(),
                                            settings=GovernorSettings(sample_seconds=1.0,
                                                                      resume_stable_seconds=5.0,
                                                                      high_dwell_seconds=10.0,
                                                                      max_defer_seconds=100.0),
                                            clock=self.clock,
                                            disk_probe=lambda _path: (_ for _ in ()).throw(
                                                OSError("statvfs exploded")))
        self.assertFalse(governor.should_defer("phash"))
        self.assertFalse(governor.new_background_blocked())
        self.assertTrue(governor.snapshot()["disk"]["reason"].startswith("probe_failed"))

    def test_a_host_without_the_data_paths_works_as_it_did_before(self):
        os.environ.update({DISK_FLOOR_BYTES_ENV: str(FORTY_GIB),
                           DISK_PATHS_ENV: os.pathsep.join(("/definitely/not/here", "/nor/this"))})
        governor = AdaptiveResourceGovernor(
            playback_active=lambda: self.active, sampler=QuietSampler(),
            settings=GovernorSettings(sample_seconds=1.0, resume_stable_seconds=5.0,
                                      high_dwell_seconds=10.0, max_defer_seconds=100.0),
            clock=self.clock,
            disk_probe=lambda path: FilesystemUsage(path, reason="path_missing"))
        self.assertFalse(governor.should_defer("phash"))
        self.assertEqual(governor.background_limit(8), 8)
        self.assertEqual(governor.snapshot()["disk"]["reason"], "unmeasured")

    def test_an_active_viewer_does_not_change_the_floor_decision(self):
        os.environ.update({DISK_PATHS_ENV: "/data", DISK_FLOOR_BYTES_ENV: str(FORTY_GIB)})
        self.space = 30 * GIB
        self.active = True
        governor = self.governor()
        self.assertTrue(governor.should_defer("phash"))
        snapshot = governor.snapshot()
        self.assertTrue(snapshot["playback_active_proxy"])
        self.assertTrue(snapshot["disk"]["blocked"])
        self.assertEqual(snapshot["disk"]["reason"], "low_space")
        # Nothing here measures a client buffer: the governor only answers for
        # background units, which is what its documented scope already says.
        self.assertIn("not a client buffer measurement", snapshot["scope"])


class WiringTests(unittest.TestCase):
    """Each roadmap kind of new background work is reached through the one gate."""

    def setUp(self) -> None:
        self.cpu_patch = patch("common.adaptive_throttle.cpu_utilization",
                               side_effect=lambda before, after, cpu_count: (after.cpu, "fake-shared"))
        self.memory_patch = patch("common.adaptive_throttle.memory_utilization",
                                  side_effect=injected_memory)
        self.cpu_patch.start()
        self.memory_patch.start()
        self.addCleanup(self.cpu_patch.stop)
        self.addCleanup(self.memory_patch.stop)
        self.disk = self.enter_disk(30 * GIB, FORTY_GIB)

    def enter_disk(self, available: int, floor: int):
        patcher = patch.object(adaptive_throttle, "filesystem_usage",
                               side_effect=lambda path: usage(path, available))
        env = patch.dict(os.environ, {DISK_FLOOR_BYTES_ENV: str(floor), DISK_PATHS_ENV: "/data"},
                         clear=False)
        env.start()
        patcher.start()
        self.addCleanup(env.stop)
        self.addCleanup(patcher.stop)
        return patcher

    def governor(self) -> AdaptiveResourceGovernor:
        return AdaptiveResourceGovernor(playback_active=lambda: False, sampler=QuietSampler(),
                                        settings=GovernorSettings(sample_seconds=1.0),
                                        clock=Clock())

    def test_a_full_disk_stops_a_phash_job_before_any_claim(self):
        import resolver.phash_worker as worker

        with patch.object(worker.transfer_priority, "priority_enabled", return_value=False), \
                patch.object(worker, "_stop", MagicMock()), \
                patch.object(worker.phash_jobs, "claim_next") as claim:
            leader = MagicMock()
            worker._run_cycle(leader, 0.0, self.governor())
        leader.execute.assert_not_called()
        claim.assert_not_called()

    def test_a_full_disk_stops_a_face_job_before_any_claim(self):
        import resolver.face_analysis_worker as worker

        conn = MagicMock()
        with patch.object(worker.transfer_priority, "playback_active", return_value=False), \
                patch.object(worker, "claim_next") as claim:
            self.assertIsNone(worker.run_cycle(conn, self.governor()))
        claim.assert_not_called()
        conn.commit.assert_not_called()

    def test_a_roomy_disk_lets_the_same_claim_proceed(self):
        import resolver.face_analysis_worker as worker

        self.enter_disk(90 * GIB, FORTY_GIB)
        conn = MagicMock()
        with patch.object(worker.transfer_priority, "playback_active", return_value=False), \
                patch.object(worker, "claim_next", return_value=None) as claim:
            self.assertIsNone(worker.run_cycle(conn, self.governor()))
        self.assertEqual(claim.call_count, 1)

    def test_sync_skips_a_stage_that_has_no_resource_group_at_all(self):
        from sync import sync_orchestration

        for blocked, expected in ((True, True), (False, False)):
            with self.subTest(blocked=blocked):
                with patch.object(sync_orchestration._core, "stop_requested", return_value=False), \
                        patch.object(adaptive_throttle, "background_blocked_by_disk",
                                     return_value=blocked):
                    self.assertEqual(sync_orchestration._skip_stage("telegram_channels"), expected)

    def test_sync_skips_a_mapped_stage_on_the_floor_even_with_a_governor_that_says_no(self):
        from sync import sync_orchestration

        governor = SimpleNamespace(should_defer=lambda _group: False, note_started=lambda _g: None)
        with patch.object(sync_orchestration._core, "stop_requested", return_value=False), \
                patch.object(sync_orchestration, "_ACTIVE_RESOURCE_GOVERNOR", governor), \
                patch.object(adaptive_throttle, "background_blocked_by_disk", return_value=True):
            self.assertTrue(sync_orchestration._skip_stage("metadata_scenes"))

    def test_the_visual_worker_leaves_its_job_queued_while_the_floor_holds(self):
        from resolver import video_visual_worker

        with patch.object(video_visual_worker, "_resolver_ready", return_value=True), \
                patch.object(video_visual_worker, "claim_next") as claim, \
                patch.object(adaptive_throttle, "background_blocked_by_disk", return_value=True), \
                patch.object(video_visual_worker.time, "sleep"):
            video_visual_worker._run_cycle()
        self.assertEqual(claim.call_count, 0)

    def test_the_visual_worker_claims_normally_once_the_space_is_back(self):
        from resolver import video_visual_worker

        with patch.object(video_visual_worker, "_resolver_ready", return_value=True), \
                patch.object(video_visual_worker, "claim_next", return_value=None) as claim, \
                patch.object(adaptive_throttle, "background_blocked_by_disk", return_value=False), \
                patch.object(video_visual_worker.time, "sleep"):
            video_visual_worker._run_cycle()
        self.assertEqual(claim.call_count, 1)

    def test_the_resolver_hands_back_background_slots_but_not_the_viewer_ones(self):
        from resolver.telegram_stream import ParallelTelegramStreamManager

        manager = ParallelTelegramStreamManager(global_workers=8,
                                                workers=4,
                                                resource_governor=self.governor())
        manager.account_workers = None
        demand = SimpleNamespace(key="vid-demand", account_id=1, background=False, started=False)
        queued = SimpleNamespace(key="vid-scan", account_id=1, background=True, started=False)
        manager._jobs = {demand.key: demand, queued.key: queued}
        manager._background_running_locked = lambda: 0
        self.assertTrue(manager._can_start_job_locked(demand),
                        "a viewer's own demand block is never gated by the disk floor")
        self.assertTrue(manager._can_start_job_locked(queued) is False,
                        "a new background job is not admitted while the floor holds")
        self.assertEqual(manager._background_limit_locked(), 0)

    def test_a_roomy_disk_leaves_the_reserve_the_release_shipped_with(self):
        from resolver.telegram_stream import ParallelTelegramStreamManager

        self.enter_disk(90 * GIB, FORTY_GIB)
        manager = ParallelTelegramStreamManager(global_workers=8, workers=4,
                                                resource_governor=self.governor())
        self.assertEqual(manager._background_limit_locked(), 6)
        # A manager with no governor of its own is decided by the process-wide floor, so the floor
        # is stood in with the quiet sampler this file already uses: read off the shared singleton,
        # the answer tracked the suite's own history, because only a *second* real sample made the
        # patched ``cpu_utilization`` see a product ``ResourceSnapshot``, which has no ``cpu`` field
        # (ship31-ci-flake.md).  The real gate still decides: a roomy disk read as blocked is red.
        quiet_default = AdaptiveResourceGovernor(sampler=QuietSampler(),
                                                 playback_active=lambda: False)
        with patch.object(adaptive_throttle, "get_default_governor", return_value=quiet_default):
            without = ParallelTelegramStreamManager(global_workers=4)
            self.assertEqual(without._background_limit_locked(), 2)


_UNSET = object()


class FloorBatchTests(unittest.TestCase):
    """rev836 1: the floor also binds the batch_size-only paths, without a 0 = unlimited trap."""

    def setUp(self) -> None:
        self.clock = Clock()
        self.space = ROOMY
        for name in (DISK_FLOOR_BYTES_ENV, DISK_FLOOR_INODES_ENV, DISK_RESUME_MARGIN_ENV,
                     DISK_PATHS_ENV, DISK_SAMPLE_SECONDS_ENV,
                     "BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED"):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)
        os.environ.update({DISK_FLOOR_BYTES_ENV: str(FORTY_GIB), DISK_PATHS_ENV: "/data"})
        cpu = patch("common.adaptive_throttle.cpu_utilization",
                    side_effect=lambda before, after, cpu_count: (0.05, "fake-shared"))
        memory = patch("common.adaptive_throttle.memory_utilization",
                       side_effect=injected_memory)
        cpu.start()
        memory.start()
        self.addCleanup(cpu.stop)
        self.addCleanup(memory.stop)

    def governor(self, space=_UNSET, **overrides) -> AdaptiveResourceGovernor:
        available = self.space if space is _UNSET else space

        def probe(path: str) -> FilesystemUsage:
            return usage(path, available)

        settings = GovernorSettings(cpu_high=0.80, cpu_low=0.50, memory_high=0.80, memory_low=0.50,
                                    high_dwell_seconds=10.0, resume_stable_seconds=5.0,
                                    max_defer_seconds=100.0, sample_seconds=1.0)
        return AdaptiveResourceGovernor(playback_active=lambda: False, sampler=QuietSampler(),
                                        settings=settings, clock=self.clock, logger=MagicMock(),
                                        disk_probe=probe, **overrides)

    def test_the_floor_zeroes_a_batch_as_well_as_a_slot(self):
        governor = self.governor(space=30 * GIB)
        self.assertTrue(governor.should_defer("face"))
        self.assertEqual(governor.background_limit(4), 0)
        self.assertEqual(governor.batch_size(50), 0,
                         "a consumer that only ever asks for a batch must be stopped too")

    def test_a_roomy_disk_leaves_batch_size_on_its_ladder(self):
        governor = self.governor()
        self.assertEqual(governor.batch_size(50), 50)
        self.assertFalse(governor.should_defer("face"))

    def test_face_pace_does_not_read_the_floor_as_a_missing_answer(self):
        from common import face_pace

        class Scaled:
            def __init__(self, answer):
                self.answer = answer

            def batch_size(self, requested):
                return self.answer

        self.assertEqual(face_pace._scale(Scaled(0), 20), 0,
                         "clamping zero back to MIN_BATCH would cross the floor a film at a time")
        self.assertEqual(face_pace._scale(Scaled(7), 20), 7)
        self.assertEqual(face_pace._scale(Scaled(5000), 20), face_pace.MAX_BATCH_CEILING,
                         "a positive answer is still bounded by the ceiling")
        self.assertEqual(face_pace._scale(None, 20), 20)

    def test_a_halted_face_batch_stops_the_run_before_it_fetches(self):
        import common.face_only_analysis as face_only

        tally = {"queued": 0}
        self.assertTrue(face_only._halt(tally, cancel_requested=lambda: False, max_films=0),
                        "zero films must stop the run rather than mean no limit")
        self.assertEqual(tally["stopped_reason"], "max_films")
        self.assertFalse(face_only._halt({"queued": 0}, cancel_requested=lambda: False,
                                         max_films=None))

    def test_a_telegram_page_keeps_its_size_instead_of_crawling(self):
        from sync.telegram_pipeline import _ChannelSync

        class Floor:
            def __init__(self, answer):
                self.answer = answer

            def batch_size(self, requested):
                return self.answer

        def sync_with(governor):
            services = SimpleNamespace(resource_governor=governor, logger=MagicMock(),
                                 time=time)
            return _ChannelSync("-100chan", SimpleNamespace(), MagicMock(), MagicMock(),
                                {}, services, "scheduled")

        # The history endpoint reads limit<1 as its own default of one message, so a
        # floor arriving mid-pass must not turn into a crawl; admission is _skip_stage's.
        self.assertEqual(sync_with(Floor(0))._batch_limit(50), 50)
        self.assertEqual(sync_with(Floor(25))._batch_limit(50), 25)
        self.assertEqual(sync_with(None)._batch_limit(0), 1, "a limit of one is never zero")

    def test_a_refused_batch_is_not_queued_as_a_full_pass(self):
        import datetime as dt

        from common import admin_schedules, system_schedules

        instant = admin_schedules._utc(dt.datetime.now(dt.timezone.utc))
        row = (True, None, None, None, False, 1,
               instant - dt.timedelta(seconds=60), "succeeded", None, None)
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = row

        self.assertFalse(system_schedules._dispatch_system_schedule(
            conn, "phash-generation", "phash_generation",
            {"limit": lambda _conn: 0}, "SELECT ...", instant))
        self.assertEqual(conn.execute.call_count, 1, "only the schedule row was read, nothing queued")

        self.assertTrue(system_schedules._dispatch_system_schedule(
            conn, "phash-generation", "phash_generation",
            {"limit": lambda _conn: 20}, "SELECT ...", instant))
        self.assertGreater(conn.execute.call_count, 1, "a granted batch is queued as before")

    def _logs(self, governor):
        return [call.args[0] % call.args[1:] for call in governor._logger.warning.call_args_list]

    def test_an_unmeasurable_volume_says_so_instead_of_running_unseen(self):
        governor = self.governor(space=None)
        self.assertFalse(governor.should_defer("phash"), "fail-open is required in a test host")
        self.assertEqual(governor.snapshot()["disk"]["reason"], "unmeasured")
        lines = self._logs(governor)
        self.assertEqual(len(lines), 1, f"expected one warning, got {lines}")
        self.assertIn("path_missing", lines[0])
        self.assertIn("/data", lines[0])
        self.assertIn(str(FORTY_GIB), lines[0], "the unusable threshold has to be named")

    def test_a_volume_that_stays_unreadable_does_not_repeat_itself(self):
        governor = self.governor(space=None)
        for _ in range(6):
            governor.should_defer("phash")
            self.clock.advance(adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS + 1)
        self.assertEqual(len(self._logs(governor)), 1, "one warning per transition, not per sample")

    def test_a_reading_that_recovers_reports_the_recovery_once(self):
        governor = self.governor(space=None)
        self.assertFalse(governor.should_defer("phash"))
        governor._disk_probe = lambda path: usage(path, 30 * GIB)
        self.clock.advance(adaptive_throttle.DEFAULT_DISK_SAMPLE_SECONDS + 1)
        self.assertTrue(governor.should_defer("phash"))
        notices = [call.args[0] % call.args[1:] for call in governor._logger.info.call_args_list]
        self.assertTrue(any("measurable again" in line for line in notices), notices)
        self.assertFalse(any("lifted" in line for line in notices),
                         "a gate that never engaged cannot announce that it lifted")

    def test_the_first_healthy_reading_claims_nothing_was_lifted(self):
        governor = self.governor()
        self.assertFalse(governor.should_defer("phash"))
        notices = [call.args[0] % call.args[1:] for call in governor._logger.info.call_args_list]
        self.assertFalse(any("lifted" in line for line in notices), notices)

    def test_a_hung_mount_does_not_hold_the_governor_lock(self):
        entered = threading.Event()
        release = threading.Event()

        def stuck(path: str) -> FilesystemUsage:
            entered.set()
            release.wait(5)
            return usage(path, 30 * GIB)

        settings = GovernorSettings(sample_seconds=1.0, resume_stable_seconds=5.0,
                                    high_dwell_seconds=10.0, max_defer_seconds=100.0)
        governor = AdaptiveResourceGovernor(playback_active=lambda: False, sampler=QuietSampler(),
                                           settings=settings, clock=time.monotonic,
                                           logger=MagicMock(), disk_probe=stuck)
        first = threading.Thread(target=lambda: governor.should_defer("phash"))
        first.start()
        self.assertTrue(entered.wait(2))
        try:
            started = time.monotonic()
            self.assertEqual(governor.background_limit(4), 4, "the last published decision holds")
            waited = time.monotonic() - started
            self.assertLess(waited, 0.5, "statvfs must not run under the governor lock")
        finally:
            release.set()
            first.join(5)
        self.assertEqual(governor.batch_size(50), 0, "the finished reading then binds the floor")

    def test_a_floor_the_volume_cannot_satisfy_reports_instead_of_latching(self):
        headroom = disk_headroom(("/data",), floor_bytes=FORTY_GIB, floor_inodes=0,
                                 probe=lambda path: FilesystemUsage(
                                     path, available_bytes=30 * GIB, total_bytes=40 * GIB,
                                     free_inodes=10_000_000))
        self.assertEqual(headroom.reason, "floor_implausible")
        self.assertFalse(headroom.blocked, "a floor above the whole volume has no way out")
        governor = self.governor()
        governor._disk_probe = lambda path: FilesystemUsage(
            path, available_bytes=30 * GIB, total_bytes=40 * GIB, free_inodes=10_000_000)
        self.assertFalse(governor.should_defer("phash"))
        self.assertTrue(any("floor_implausible" in line for line in self._logs(governor)))

    def test_a_floor_bigger_than_one_mount_still_gates_the_volume_it_fits(self):
        readings = {
            "/cache": FilesystemUsage("/cache", available_bytes=15 * GIB, total_bytes=20 * GIB,
                                      free_inodes=10_000_000),
            "/data": FilesystemUsage("/data", available_bytes=30 * GIB, total_bytes=486 * GIB,
                                     free_inodes=10_000_000),
        }
        headroom = disk_headroom(("/cache", "/data"), floor_bytes=FORTY_GIB, floor_inodes=0,
                                 probe=lambda path: readings[path])
        self.assertTrue(headroom.blocked,
                        "a small mount must not excuse low space on the volume that can meet the floor")
        self.assertEqual((headroom.reason, headroom.bound_path), ("low_space", "/data"))


if __name__ == "__main__":
    unittest.main()
