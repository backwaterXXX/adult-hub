"""Offline concurrency and isolation tests for pHash deduplication.

No real media, Telegram service, resolver service or production database is
used.  The download is a synthetic stub; the scheduled and resolver paths run
their real dedup wrappers and only their media/storage edges are faked.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from common import phash_dedup
from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
from common.transfer_priority import PlaybackDeferred

VIDEO_ID = "telegram:-100:1:7"
FINGERPRINT = "0123456789abcdef"
BYTES_READ = 4096
ORIGINAL_SIZE = 3_000_000_000
VARIANTS = ("alt_480", "alt_360")

ENV_KEYS = (
    "PHASH_DEDUP_ENABLED",
    "PHASH_DEDUP_DIR",
    "PHASH_DEDUP_WAIT_SECONDS",
    "PHASH_DEDUP_POLL_SECONDS",
    "PHASH_DEDUP_RESULT_TTL_SECONDS",
    "PHASH_DEDUP_ACCESS_CONTEXT",
    "PHASH_ML_FRAMES_DIR",
    "PHASH_ML_FRAMES_ENABLED",
    "PHASH_FACE_SHADOW_ENABLED",
    "ADULT_HUB_BIOMETRIC_ENABLED",
    "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED",
    "PHASH_FACE_ANALYSIS_QUEUE",
    "PHASH_FACE_ANALYSIS_SEPARATE",
)


@contextmanager
def dedup_env(**values):
    saved = {key: os.environ.get(key) for key in ENV_KEYS}
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    os.environ.update({key: str(value) for key, value in values.items()})
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def identity_for(**overrides):
    values = {
        "video_id": VIDEO_ID,
        "duration_us": 120_000_000,
        "algorithm_version": "alg-v1",
        "decoder_profile": "profile-v1",
        "variant": "original",
        "provider": "telegram",
    }
    values.update(overrides)
    return phash_dedup.build_identity(**values)


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _claim_racer(root, role, start, stop, results):
    os.environ[phash_dedup.FLAG_ENV] = "true"
    os.environ[phash_dedup.DIR_ENV] = root
    os.environ[phash_dedup.WAIT_SECONDS_ENV] = "0.05"
    os.environ[phash_dedup.POLL_SECONDS_ENV] = "0.01"
    os.environ[phash_dedup.RESULT_TTL_SECONDS_ENV] = "600"
    identity = phash_dedup.build_identity(
        video_id=VIDEO_ID, duration_us=120_000_000,
        algorithm_version="alg-v1", decoder_profile="profile-v1",
        variant="original", provider="telegram",
    )
    start.wait(3)
    handle = phash_dedup.claim_work(
        identity, role=role, wait_seconds=0.0, root=root,
    )
    results.put((role, handle.state, handle.owned, os.getpid()))
    if handle.owned:
        stop.wait(5)
        handle.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                         "source": role, "face_analysis_handled": False})
        handle.release_skipped("done")


def _crash_holder(root, ready_conn, exit_code):
    os.environ[phash_dedup.FLAG_ENV] = "true"
    os.environ[phash_dedup.DIR_ENV] = root
    identity = phash_dedup.build_identity(
        video_id=VIDEO_ID, duration_us=120_000_000,
        algorithm_version="alg-v1", decoder_profile="profile-v1",
        variant="original", provider="telegram",
    )
    handle = phash_dedup.claim_work(identity, role="crashy", wait_seconds=0.0, root=root)
    ready_conn.send(handle.state)
    if handle.owned:
        os._exit(exit_code)


class TestDedupClaimPrimitives(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = os.path.join(self.temp.name, "dedup")
        self.identity = identity_for()

    def test_flag_off_is_a_noop_and_writes_no_state(self):
        with dedup_env(PHASH_DEDUP_ENABLED="false", PHASH_DEDUP_DIR=self.root):
            first = phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0)
            second = phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0)
            self.assertTrue(first.owned)
            self.assertTrue(second.owned)
            self.assertTrue(first.degraded)
            self.assertEqual(second.state, phash_dedup.STATE_DISABLED)
            self.assertFalse(os.path.exists(self.root))
            self.assertEqual(phash_dedup.snapshot_counters(self.root)["claims_acquired"], 0)

    def test_lock_is_busy_then_result_is_reused_and_counted(self):
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                self.assertTrue(owner.owned)
                waiter = phash_dedup.claim_work(
                    self.identity, role="resolver", wait_seconds=0.05, poll_seconds=0.01,
                )
                self.assertEqual(waiter.state, phash_dedup.STATE_TIMEOUT)
                self.assertFalse(waiter.owned)
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
            with phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0.05) as late:
                self.assertTrue(late.reused)
                self.assertEqual(late.result["fingerprint"], FINGERPRINT)
                self.assertEqual(late.result["bytes_read"], BYTES_READ)
            counters = phash_dedup.snapshot_counters(self.root)
            self.assertEqual(counters["claims_acquired"], 1)
            self.assertEqual(counters["claims_reused"], 1)
            self.assertEqual(counters["waits_started"], 1)
            self.assertEqual(counters["waits_timed_out"], 1)
            self.assertEqual(counters["results_published"], 1)
            # Only coordination metadata lives in the root; no media/caches.
            names = sorted(os.listdir(self.root))
            self.assertNotIn(".tmp", " ".join(names))
            self.assertEqual(len([name for name in names if name.endswith(".json")]), 2)

    def test_waiting_party_reuses_result_while_lock_is_still_held(self):
        result_seen = {}

        def waiter():
            with phash_dedup.claim_work(
                self.identity, role="resolver", wait_seconds=1.0, poll_seconds=0.01,
            ) as handle:
                result_seen["state"] = handle.state
                result_seen["result"] = handle.result

        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                thread = threading.Thread(target=waiter)
                thread.start()
                self.assertTrue(wait_until(
                    lambda: phash_dedup.snapshot_counters(self.root)["waits_started"] >= 1
                ))
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
                thread.join(2)
                self.assertFalse(thread.is_alive())
        self.assertEqual(result_seen["state"], phash_dedup.STATE_REUSED)
        self.assertEqual(result_seen["result"]["fingerprint"], FINGERPRINT)
        self.assertEqual(phash_dedup.snapshot_counters(self.root)["claims_reused"], 1)

    def test_callback_failure_fails_open_without_leaking_lock(self):
        def explode(_result):
            raise RuntimeError("synthetic callback failure")

        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
            with phash_dedup.claim_work(
                self.identity, role="resolver", wait_seconds=0, result_usable=explode,
            ) as failed_open:
                self.assertTrue(failed_open.owned)
                self.assertTrue(failed_open.degraded)
            with phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0) as reused:
                self.assertTrue(reused.reused)
                self.assertEqual(reused.result["fingerprint"], FINGERPRINT)

            busy_identity = identity_for(video_id="telegram:2:3:4")
            with phash_dedup.claim_work(busy_identity, role="scheduled", wait_seconds=0) as owner:
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
                started = time.monotonic()
                with phash_dedup.claim_work(
                    busy_identity, role="resolver", wait_seconds=1.0, poll_seconds=0.01,
                    result_usable=explode,
                ) as wait_failed_open:
                    self.assertTrue(wait_failed_open.owned)
                    self.assertTrue(wait_failed_open.degraded)
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertTrue(owner.owned)
            counters = phash_dedup.snapshot_counters(self.root)
            self.assertEqual(counters["claims_acquired"], 2)
            self.assertEqual(counters["claims_reused"], 1)
            self.assertEqual(counters["claim_errors"], 2)

    def test_error_cancellation_and_playback_releases_are_distinct(self):
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                self.assertTrue(owner.owned)
            # Normal context exit without a result is an error, not a silent success.
            with phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0.05) as owner:
                self.assertTrue(owner.owned)
                owner.release_cancelled("cancel")
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0.05) as owner:
                self.assertTrue(owner.owned)
                owner.release_deferred("playback")
            with self.assertRaises(RuntimeError):
                with phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0.05) as owner:
                    self.assertTrue(owner.owned)
                    raise RuntimeError("synthetic failure")
            with self.assertRaises(asyncio.CancelledError):
                with phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0.05) as owner:
                    self.assertTrue(owner.owned)
                    raise asyncio.CancelledError()
            counters = phash_dedup.snapshot_counters(self.root)
            self.assertEqual(counters["releases_failed"], 2)
            self.assertEqual(counters["releases_cancelled"], 2)
            self.assertEqual(counters["releases_deferred"], 1)
            # Every released claim is immediately acquirable by another process/user.
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0.05) as owner:
                self.assertTrue(owner.owned)

    def test_wait_for_playback_returns_without_blocking_holder(self):
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                started = time.monotonic()
                waiter = phash_dedup.claim_work(
                    self.identity, role="resolver", wait_seconds=5.0, poll_seconds=0.01,
                    playback_check=lambda: True,
                )
                self.assertEqual(waiter.state, phash_dedup.STATE_DEFERRED_PLAYBACK)
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertTrue(owner.owned)
            counters = phash_dedup.snapshot_counters(self.root)
            self.assertEqual(counters["waits_deferred_playback"], 1)

    def test_wait_abort_is_immediate_and_releases_nothing(self):
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                waiter = phash_dedup.claim_work(
                    self.identity, role="resolver", wait_seconds=5.0, poll_seconds=0.01,
                    should_abort=lambda: True,
                )
                self.assertEqual(waiter.state, phash_dedup.STATE_ABORTED)
                self.assertTrue(owner.owned)
            self.assertEqual(phash_dedup.snapshot_counters(self.root)["waits_aborted"], 1)

    def test_stale_result_ttl_and_rejected_result_do_not_shortcut_work(self):
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
            face_identity = identity_for(variant="alt_480")
            with phash_dedup.claim_work(face_identity, role="scheduled", wait_seconds=0) as owner:
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="0"):
            with phash_dedup.claim_work(self.identity, role="resolver", wait_seconds=0) as owner:
                self.assertTrue(owner.owned)
                owner.release_failed("fresh work after ttl")
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(
                face_identity, role="resolver", wait_seconds=0,
                result_usable=lambda result: bool(result.get("face_analysis_handled")),
            ) as owner:
                self.assertTrue(owner.owned)
                owner.release_failed("face frames required")
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertGreaterEqual(counters["stale_results_ignored"], 2)
        self.assertEqual(counters["claims_reused"], 0)

    def test_identity_isolates_variant_context_source_duration_algorithm_and_kind(self):
        base = identity_for()
        variants = [
            identity_for(variant="alt_480"),
            identity_for(access_context="other-user-context"),
            identity_for(provider="local"),
            identity_for(video_id="local:1:2:3"),
            identity_for(duration_us=120_500_000),
            identity_for(algorithm_version="alg-v2"),
            identity_for(decoder_profile="profile-v2"),
            identity_for(job_kind="thumbnail"),
        ]
        self.assertEqual(len({base["hash"], *(item["hash"] for item in variants)}), len(variants) + 1)
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_ACCESS_CONTEXT="context-a"):
            first = identity_for()
            second = identity_for()
            self.assertEqual(first["hash"], second["hash"])
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_ACCESS_CONTEXT="context-b"):
            third = identity_for()
        self.assertNotEqual(first["hash"], third["hash"])

    def test_different_identity_does_not_reuse_result_or_share_context(self):
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="scheduled", wait_seconds=0) as owner:
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "scheduled", "face_analysis_handled": False})
            for other in (
                identity_for(variant="alt_480"),
                identity_for(access_context="another-context"),
                identity_for(provider="local"),
                identity_for(job_kind="thumbnail"),
            ):
                with phash_dedup.claim_work(other, role="resolver", wait_seconds=0) as owner:
                    self.assertTrue(owner.owned)
                    self.assertNotEqual(owner.result, FINGERPRINT)
                    owner.release_failed("isolated")
            counters = phash_dedup.snapshot_counters(self.root)
            self.assertEqual(counters["claims_reused"], 0)
            self.assertEqual(counters["claims_acquired"], 5)

    def test_two_processes_can_only_hold_one_claim_and_one_reuses_result(self):
        context = multiprocessing.get_context("fork")
        start = context.Event()
        stop = context.Event()
        results = context.Queue()
        processes = [
            context.Process(target=_claim_racer, args=(self.root, role, start, stop, results))
            for role in ("scheduled", "resolver")
        ]
        for proc in processes:
            proc.start()
        start.set()
        entries = []
        try:
            for _ in processes:
                entries.append(results.get(timeout=5))
        finally:
            stop.set()
            for proc in processes:
                proc.join(timeout=5)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=2)
        states = sorted((role, state) for role, state, owned, _pid in entries)
        self.assertEqual(len(states), 2)
        self.assertEqual([state for _, state in states].count("owned"), 1)
        self.assertEqual([state for _, state in states].count("timeout"), 1)
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["claims_acquired"], 1)
        self.assertEqual(counters["waits_timed_out"], 1)
        # The loser can reuse the result published by the cross-process winner.
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="parent", wait_seconds=0.05) as handle:
                self.assertTrue(handle.reused)
                self.assertEqual(handle.result["fingerprint"], FINGERPRINT)

    def test_crashed_holder_lock_is_released_and_running_state_is_recovered(self):
        context = multiprocessing.get_context("fork")
        recv_conn, send_conn = context.Pipe(duplex=False)
        proc = context.Process(target=_crash_holder, args=(self.root, send_conn, 0))
        proc.start()
        send_conn.close()
        try:
            self.assertTrue(recv_conn.poll(5))
            self.assertEqual(recv_conn.recv(), "owned")
            proc.join(timeout=5)
        finally:
            recv_conn.close()
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=2)
        state_path = os.path.join(self.root, f"{self.identity['hash']}.json")
        with open(state_path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["state"], "running")
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="recovering", wait_seconds=0) as owner:
                self.assertTrue(owner.owned)
                owner.complete({"fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                                "source": "recovering", "face_analysis_handled": False})
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["stale_running_recovered"], 1)
        self.assertEqual(counters["results_published"], 1)
        with dedup_env(PHASH_DEDUP_ENABLED="true", PHASH_DEDUP_DIR=self.root,
                       PHASH_DEDUP_RESULT_TTL_SECONDS="600"):
            with phash_dedup.claim_work(self.identity, role="late", wait_seconds=0) as handle:
                self.assertTrue(handle.reused)


class SyntheticStore:
    """Thread-safe synthetic persistence + budget ledger for the race harness."""

    def __init__(self, candidate_rows):
        self.lock = threading.Lock()
        self.fingerprints = {}
        self.candidate_rows = list(candidate_rows)
        self.downloads = []
        self.reservations = []
        self.fingerprint_writes = []
        self.face_queue = []

    def store_fingerprint(self, source, video_id, fingerprint):
        with self.lock:
            self.fingerprints[str(video_id)] = str(fingerprint)
            self.fingerprint_writes.append((source, str(video_id), str(fingerprint)))

    def get_fingerprint(self, video_id):
        with self.lock:
            return self.fingerprints.get(str(video_id))

    def record_download(self, role, variant, kwargs):
        with self.lock:
            self.downloads.append({"role": role, "variant": variant, "kwargs": dict(kwargs)})
            # The synthetic transfer budget is charged exactly when media is fetched.
            self.reservations.append({"role": role, "bytes": BYTES_READ})

    def counters(self):
        with self.lock:
            return {
                "downloads": len(self.downloads),
                "reservations": len(self.reservations),
                "charged_bytes": sum(item["bytes"] for item in self.reservations),
            }


class DownloadStub:
    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.calls = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.fail_roles = set()
        self.raise_exc = None

    def __call__(self, video_id, duration, *, role, variant=None, **kwargs):
        with self.lock:
            self.calls.append((role, variant))
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("download stub timed out waiting for release")
        if role in self.fail_roles:
            raise RuntimeError("synthetic download failure")
        if self.raise_exc is not None:
            raise self.raise_exc
        self.store.record_download(role, variant, kwargs)
        if kwargs.get("ml_frames_dir"):
            target = Path(kwargs["ml_frames_dir"])
            target.mkdir(parents=True, exist_ok=True)
            (target / "frame_00.jpg").write_bytes(b"synthetic-frame")
            sink = kwargs.get("ml_stats_sink")
            if sink is not None:
                sink["frames_written"] = 1
        return FINGERPRINT, BYTES_READ


class _Cursor:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = list(rows or [])

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class ScheduledConn:
    def __init__(self, store, active_job_row=None):
        self.store = store
        self.active_job_row = active_job_row
        self.queries = []
        self.size_updates = []
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc, _tb):
        if exc_type is None:
            self.commits += 1
        return False

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def execute(self, sql, params=None):
        text = " ".join(str(sql).lower().split())
        self.queries.append((text, params))
        if "from face_cast_settings" in text:
            return _Cursor(None)
        if "from videos v" in text:
            return _Cursor(rows=self.store.candidate_rows)
        if "from video_phash_jobs" in text:
            return _Cursor(self.active_job_row)
        if "select fingerprint from video_fingerprints" in text:
            fp = self.store.get_fingerprint(params[0]) if params else None
            return _Cursor((fp,) if fp else None)
        if "update videos set file_size_bytes" in text:
            self.size_updates.append(int(params[0]))
        return _Cursor(None)


class FakeQueue:
    def __init__(self):
        self.heartbeat_result = True
        self.heartbeats = []
        self.failures = []
        self.playback_defers = []
        self.dedup_defers = []
        self.daily_defers = []
        self.successes = []

    def heartbeat(self, db_url, job_id, token):
        self.heartbeats.append((db_url, job_id, token))
        return self.heartbeat_result

    def finish_failure(self, db_url, job, error_code, *, retryable, error_detail=""):
        self.failures.append((db_url, job["id"], error_code, retryable))
        return True

    def defer_for_playback(self, db_url, job):
        self.playback_defers.append((db_url, job["id"]))
        return True

    def defer_dedup(self, db_url, job):
        self.dedup_defers.append((db_url, job["id"]))
        return True

    def defer_until_daily_reset(self, db_url, job):
        self.daily_defers.append((db_url, job["id"]))
        return True

    def finish_success(self, conn, job, fingerprint, bytes_read):
        self.successes.append((job["id"], fingerprint, bytes_read))
        return True


JOB = {
    "id": "p-dedup-test",
    "video_id": VIDEO_ID,
    "duration_us": 120_000_000,
    "algorithm_version": PHASH_ALGORITHM_VERSION,
    "decoder_profile": PHASH_DECODER_PROFILE,
    "lease_token": "lease-token",
    "submitted_by_user_id": "operator",
    "attempts": 1,
    "job_kind": "phash",
}


class TestScheduledResolverRace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = os.path.join(self.temp.name, "dedup")
        self.frames_root = os.path.join(self.temp.name, "frames")
        os.makedirs(self.frames_root, exist_ok=True)
        self.stack = __import__("contextlib").ExitStack()
        self.addCleanup(self.stack.close)
        self.store = SyntheticStore([(VIDEO_ID, 120)])
        self.stub = DownloadStub(self.store)
        self.queue = FakeQueue()
        self.stop_event = threading.Event()
        self.store_calls = []
        self.store_gate = None
        self.store_result = True

        self.stack.enter_context(patch(
            "sync.video_fingerprints.telegram_phash",
            side_effect=lambda video_id, duration, **kwargs: self.stub(
                video_id, duration, role="scheduled", **kwargs),
        ))
        self.stack.enter_context(patch(
            "sync.scene_scrapers._store_video_fingerprint",
            side_effect=lambda conn, video_id, algorithm, fingerprint, **_kw: (
                self.store.store_fingerprint("scheduled", video_id, fingerprint)
                if algorithm == "PHASH" else None
            ),
        ))
        self.stack.enter_context(patch("sync.scene_scrapers.record_attempt", MagicMock()))
        self.stack.enter_context(patch("common.transfer_priority.priority_enabled", return_value=False))
        self.stack.enter_context(patch("common.transfer_priority.playback_active", return_value=False))
        self.stack.enter_context(patch.object(
            phash_dedup, "resolve_variant", return_value=("alt_480", ORIGINAL_SIZE)))
        self.stack.enter_context(patch.object(phash_dedup, "playback_wait_blocked", return_value=False))

        import resolver.phash_worker as phash_worker
        self.worker = phash_worker
        self.stack.enter_context(patch.object(phash_worker, "DB_URL", "postgresql://synthetic/db"))
        self.stack.enter_context(patch.object(phash_worker, "_stop", self.stop_event))
        self.stack.enter_context(patch.object(phash_worker, "HEARTBEAT_SECONDS", 3600))
        self.stack.enter_context(patch.object(phash_worker, "phash_jobs", self.queue))
        self.stack.enter_context(patch.object(phash_worker, "_publish", MagicMock()))
        self.stack.enter_context(patch.object(phash_worker, "_log_face_shadow", MagicMock()))
        self.stack.enter_context(patch.object(phash_worker, "_compute", side_effect=self._resolver_compute))
        self.compute_calls = []
        self.stack.enter_context(patch.object(
            phash_worker, "_store_success", side_effect=self._resolver_store))

    def _resolver_compute(self, job):
        variant = job.get("_dedup_variant")
        self.compute_calls.append((job["id"], variant))
        fp, bytes_read = self.stub(
            job["video_id"], job["duration_us"] / 1_000_000,
            role="resolver", variant=variant,
        )
        result = {"ok": True, "fingerprint": fp, "bytes_read": bytes_read, "thumbnail": None}
        if os.environ.get("PHASH_FACE_SHADOW_ENABLED", "").lower() == "true":
            ml_dir = Path(self.frames_root) / f"ml-job-{self.temp.name.rsplit('/', 1)[-1]}"
            ml_dir.mkdir(parents=True, exist_ok=True)
            (ml_dir / "frame_00.jpg").write_bytes(b"resolver-frame")
            result["face_analysis_queued"] = True
        return result

    def _resolver_store(self, job, result):
        self.store_calls.append((job["id"], result))
        if self.store_gate is not None and not self.store_gate.wait(5):
            raise AssertionError("store gate timed out")
        if not self.store_result:
            return False
        if result.get("fingerprint"):
            source = "resolver" if not result.get("dedup_reused") else "resolver-reused"
            self.store.store_fingerprint(source, job["video_id"], result["fingerprint"])
        self.queue.successes.append((job["id"], result.get("fingerprint"),
                                     int(result.get("bytes_read") or 0)))
        return True

    def _run_scheduled(self, outcome):
        import sync.scene_scraper_fingerprint_backfill as backfill
        try:
            conn = ScheduledConn(self.store)
            outcome["conn"] = conn
            outcome["stats"] = {}
            outcome["checked"], outcome["generated"] = backfill.generate_telegram_phashes(
                conn, video_ids=[VIDEO_ID], sleep_sec=0, face_stats=outcome["stats"],
            )
        except BaseException as exc:
            outcome["error"] = exc

    def _run_resolver(self, outcome):
        try:
            self.worker._process(dict(JOB), MagicMock())
        except BaseException as exc:
            outcome["error"] = exc

    def _run_race(self, first_role, *, enabled):
        outcomes = {"scheduled": {}, "resolver": {}}
        targets = {"scheduled": self._run_scheduled, "resolver": self._run_resolver}
        first = threading.Thread(target=targets[first_role], args=(outcomes[first_role],))
        first.start()
        self.assertTrue(self.stub.entered.wait(3), "first download never started")
        second_role = "resolver" if first_role == "scheduled" else "scheduled"
        second = threading.Thread(target=targets[second_role], args=(outcomes[second_role],))
        second.start()
        try:
            if enabled:
                self.assertTrue(wait_until(
                    lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1,
                    timeout=3,
                ), "second path did not wait on the dedup lock")
            else:
                self.assertTrue(wait_until(lambda: len(self.stub.calls) >= 2, timeout=3),
                            "second path did not attempt its own download")
        finally:
            self.stub.release.set()
        first.join(5)
        second.join(5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        return outcomes

    def _env(self, enabled, **overrides):
        values = {
            "PHASH_DEDUP_ENABLED": "true" if enabled else "false",
            "PHASH_DEDUP_DIR": self.root,
            "PHASH_DEDUP_WAIT_SECONDS": "3",
            "PHASH_DEDUP_POLL_SECONDS": "0.01",
            "PHASH_DEDUP_RESULT_TTL_SECONDS": "600",
            "PHASH_ML_FRAMES_DIR": self.frames_root,
            "PHASH_ML_FRAMES_ENABLED": "false",
            "PHASH_FACE_SHADOW_ENABLED": "false",
            "ADULT_HUB_BIOMETRIC_ENABLED": "false",
            "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "false",
        }
        values.update(overrides)
        return dedup_env(**values)

    def test_flag_off_race_downloads_twice_in_both_orderings(self):
        for first_role in ("scheduled", "resolver"):
            with self.subTest(first_role=first_role):
                self._reset()
                with self._env(False):
                    outcomes = self._run_race(first_role, enabled=False)
                self.assertNotIn("error", outcomes["scheduled"])
                self.assertNotIn("error", outcomes["resolver"])
                self.assertEqual(len(self.store.downloads), 2)
                self.assertEqual(len(self.store.reservations), 2)
                self.assertEqual(self.store.counters()["charged_bytes"], 2 * BYTES_READ)
                self.assertEqual({item["role"] for item in self.store.downloads},
                                 {"scheduled", "resolver"})
                self.assertEqual(self.queue.successes[0][2], BYTES_READ)
                counters = phash_dedup.snapshot_counters(self.root)
                self.assertEqual(counters["claims_acquired"], 0)
                self.assertEqual(counters["claims_reused"], 0)

    def test_flag_on_race_scheduled_first_downloads_once_and_reuses(self):
        with self._env(True):
            outcomes = self._run_race("scheduled", enabled=True)
        self.assertNotIn("error", outcomes["scheduled"])
        self.assertNotIn("error", outcomes["resolver"])
        self.assertEqual([item["role"] for item in self.store.downloads], ["scheduled"])
        self.assertEqual(len(self.store.reservations), 1)
        self.assertEqual(self.store.counters()["charged_bytes"], BYTES_READ)
        self.assertEqual(self.store.downloads[0]["variant"], "alt_480")
        self.assertEqual(outcomes["scheduled"]["conn"].size_updates, [ORIGINAL_SIZE])
        self.assertTrue(outcomes["scheduled"]["stats"]["dedup_reused"] == 0)
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, 0)])
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["claims_acquired"], 1)
        self.assertEqual(counters["claims_reused"], 1)
        self.assertEqual(counters["results_published"], 1)
        self.assertEqual(counters["waits_started"], 1)

    def test_flag_on_race_resolver_first_downloads_once_and_reuses(self):
        with self._env(True):
            outcomes = self._run_race("resolver", enabled=True)
        self.assertNotIn("error", outcomes["scheduled"])
        self.assertNotIn("error", outcomes["resolver"])
        self.assertEqual([item["role"] for item in self.store.downloads], ["resolver"])
        self.assertEqual(len(self.store.reservations), 1)
        self.assertEqual(self.store.counters()["charged_bytes"], BYTES_READ)
        self.assertEqual(self.store.downloads[0]["variant"], "alt_480")
        self.assertEqual(outcomes["scheduled"]["stats"]["dedup_reused"], 1)
        self.assertEqual(outcomes["scheduled"]["checked"], 1)
        self.assertEqual(outcomes["scheduled"]["generated"], 1)
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, BYTES_READ)])
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["claims_acquired"], 1)
        self.assertEqual(counters["claims_reused"], 1)
        self.assertEqual(counters["waits_started"], 1)

    def test_claim_is_held_through_resolver_store_publication(self):
        self.store_gate = threading.Event()
        outcome = {}
        resolver = threading.Thread(target=self._run_resolver, args=(outcome,))
        with self._env(True):
            resolver.start()
            self.assertTrue(self.stub.entered.wait(3))
            self.stub.release.set()
            self.assertTrue(wait_until(lambda: len(self.store_calls) >= 1))
            # The download finished, but the fingerprint transaction is still held.
            self.assertEqual(len(self.store.downloads), 1)
            scheduled_outcome = {}
            scheduled = threading.Thread(
                target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            time.sleep(0.1)
            self.assertEqual(len(self.store.downloads), 1,
                             "scheduled downloaded before the resolver store committed")
            self.store_gate.set()
            resolver.join(5)
            scheduled.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertFalse(scheduled.is_alive())
        self.assertEqual(len(self.store.downloads), 1)
        self.assertEqual(scheduled_outcome["stats"]["dedup_reused"], 1)
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, BYTES_READ)])

    def test_resolver_error_after_download_releases_claim_for_scheduled_fallback(self):
        self.stub.release.set()
        self.stub.fail_roles = set()
        # A failure result (not only an exception) must release the claim too.
        import resolver.phash_worker as phash_worker
        def failing_compute(job):
            self._resolver_compute(job)
            return {"ok": False, "error_code": "timeout", "retryable": True}
        with self._env(True), patch.object(phash_worker, "_compute", side_effect=failing_compute):
            self._run_resolver({})
            scheduled_outcome = {}
            self._run_scheduled(scheduled_outcome)
        self.assertEqual(self.queue.failures, [("postgresql://synthetic/db", JOB["id"], "timeout", True)])
        self.assertEqual(self.queue.successes, [])
        # Resolver's failed download is followed by scheduled's single successful download.
        self.assertEqual([item["role"] for item in self.store.downloads], ["resolver", "scheduled"])
        self.assertEqual(len(self.store.reservations), 2)
        self.assertEqual(scheduled_outcome["generated"], 1)
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["releases_failed"], 1)
        self.assertEqual(counters["claims_acquired"], 2)
        self.assertEqual(counters["claims_reused"], 0)

    def test_resolver_playback_wait_defers_without_attempt_and_keeps_lock_owner(self):
        self.stub.release.set()
        self.stub.fail_roles = set()
        self.stub.release.clear()
        scheduled_outcome = {}
        with self._env(True), patch.object(phash_dedup, "playback_wait_blocked", return_value=True):
            scheduled = threading.Thread(target=self._run_scheduled,
                                         args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(self.stub.entered.wait(3))
            self._run_resolver({})
            self.assertEqual(self.queue.playback_defers,
                             [("postgresql://synthetic/db", JOB["id"])])
            self.assertEqual(self.queue.failures, [])
            self.assertEqual(self.compute_calls, [])
            self.stub.release.set()
            scheduled.join(5)
        self.assertFalse(scheduled.is_alive())
        self.assertEqual([item["role"] for item in self.store.downloads], ["scheduled"])
        self.assertEqual(phash_dedup.snapshot_counters(self.root)["waits_deferred_playback"], 1)

    def test_scheduled_playback_wait_defers_without_error_or_download(self):
        self.stub.release.clear()
        resolver_outcome = {}
        scheduled_outcome = {}
        with self._env(True), patch.object(phash_dedup, "playback_wait_blocked", return_value=True):
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(self.stub.entered.wait(3))
            self._run_scheduled(scheduled_outcome)
            self.assertIsInstance(scheduled_outcome.get("error"), PlaybackDeferred)
            self.assertEqual(self.compute_calls, [(JOB["id"], "alt_480")])
            self.stub.release.set()
            resolver.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertEqual([item["role"] for item in self.store.downloads], ["resolver"])
        self.assertEqual(self.store.counters()["reservations"], 1)
        self.assertEqual(phash_dedup.snapshot_counters(self.root)["waits_deferred_playback"], 1)

    def test_resolver_wait_timeout_defers_task_without_consuming_attempt(self):
        self.stub.release.clear()
        scheduled_outcome = {}
        with self._env(True, PHASH_DEDUP_WAIT_SECONDS="0.05"):
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(self.stub.entered.wait(3))
            self._run_resolver({})
            self.assertEqual(self.queue.dedup_defers,
                             [("postgresql://synthetic/db", JOB["id"])])
            self.assertEqual(self.queue.failures, [])
            self.assertEqual(self.compute_calls, [])
            self.stub.release.set()
            scheduled.join(5)
        self.assertFalse(scheduled.is_alive())
        self.assertEqual(self.store.counters()["downloads"], 1)
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["waits_timed_out"], 1)
        self.assertEqual(counters["resolver_dedup_wait_timeout"], 1)

    def test_resolver_cancellation_releases_claim_and_skips_store(self):
        self.stub.release.clear()
        self.stack.enter_context(patch.object(self.worker, "HEARTBEAT_SECONDS", 0.01))
        self.queue.heartbeat_result = False
        def blocked_compute(job):
            self._resolver_compute(job)
            self.assertTrue(wait_until(lambda: self.stop_event.is_set(), timeout=2))
            return {"ok": True, "fingerprint": FINGERPRINT, "bytes_read": BYTES_READ,
                    "thumbnail": None}
        # Note: _resolver_compute would block on the stub; release it after heartbeat fires.
        def compute_after_cancel(job):
            self.stub.release.set()
            return blocked_compute(job)
        with self._env(True), patch.object(self.worker, "_compute", side_effect=compute_after_cancel):
            self._run_resolver({})
        self.assertEqual(self.queue.successes, [])
        self.assertEqual(self.queue.failures, [])
        self.assertEqual(phash_dedup.snapshot_counters(self.root)["releases_cancelled"], 1)
        # The claim is free; a new owner can proceed.
        with self._env(True):
            with phash_dedup.claim_work(identity_for(
                algorithm_version=PHASH_ALGORITHM_VERSION,
                decoder_profile=PHASH_DECODER_PROFILE,
                variant="alt_480",
            ), role="late", wait_seconds=0) as handle:
                self.assertTrue(handle.owned)

    def test_resolver_rejects_result_without_faces_and_downloads_for_them(self):
        # Resolver needs face frames; scheduled has face analysis disabled.
        frames_before = set(os.listdir(self.frames_root))
        resolver_outcome = {}
        scheduled_outcome = {}
        self.stub.release.clear()
        with self._env(True, PHASH_FACE_SHADOW_ENABLED="true"):
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(self.stub.entered.wait(3))
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            self.stub.release.set()
            scheduled.join(5)
            # Resolver cannot reuse a fingerprint that produced no face frames.
            self.assertTrue(wait_until(lambda: len(self.stub.calls) >= 2, timeout=3))
            self.stub.release.set()  # already set; second call passes immediately
            resolver.join(5)
        self.assertFalse(scheduled.is_alive())
        self.assertFalse(resolver.is_alive())
        self.assertEqual([role for role, _ in self.stub.calls], ["scheduled", "resolver"])
        self.assertEqual(len(self.store.reservations), 2)
        self.assertEqual(self.queue.successes[-1][0], JOB["id"])
        created = set(os.listdir(self.frames_root)) - frames_before
        self.assertTrue(any(name.startswith("ml-job-") for name in created))
        self.assertFalse(any(name.startswith("sched-") for name in created))

    def test_resolver_winner_reuses_when_scheduled_faces_enabled_and_preserves_frames(self):
        # Scheduled needs face frames; resolver produces/queues them.
        frames_before = set(os.listdir(self.frames_root))
        queue_records = []
        def fake_enqueue(conn, **kwargs):
            queue_records.append(kwargs)
            return {"queued": True, "job_id": kwargs["planned_job_id"], "frames": 1}
        resolver_outcome = {}
        scheduled_outcome = {}
        self.stub.release.clear()
        with self._env(
            True,
            PHASH_FACE_SHADOW_ENABLED="true",
            ADULT_HUB_BIOMETRIC_ENABLED="true",
            PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED="true",
        ), patch("common.phash_schedule_face.enqueue_scheduled_face_analysis",
                 side_effect=fake_enqueue):
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(self.stub.entered.wait(3))
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            self.stub.release.set()
            resolver.join(5)
            scheduled.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertFalse(scheduled.is_alive())
        self.assertEqual([role for role, _ in self.stub.calls], ["resolver"])
        self.assertEqual(queue_records, [], "scheduled loser must not create its own frames/queue row")
        created = set(os.listdir(self.frames_root)) - frames_before
        self.assertEqual(len([name for name in created if name.startswith("ml-job-")]), 1)
        ml_dir = Path(self.frames_root) / next(name for name in created if name.startswith("ml-job-"))
        self.assertTrue((ml_dir / "frame_00.jpg").is_file(), "winner frames must survive")
        self.assertEqual(scheduled_outcome["stats"]["dedup_reused"], 1)
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, BYTES_READ)])

    def test_scheduled_faces_winner_keeps_frames_when_resolver_reuses(self):
        queue_records = []
        def fake_enqueue(conn, **kwargs):
            queue_records.append(kwargs)
            return {"queued": True, "job_id": kwargs["planned_job_id"], "frames": 1}
        scheduled_outcome = {}
        resolver_outcome = {}
        self.stub.release.clear()
        with self._env(
            True,
            PHASH_FACE_SHADOW_ENABLED="true",
            ADULT_HUB_BIOMETRIC_ENABLED="true",
            PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED="true",
        ), patch("common.phash_schedule_face.enqueue_scheduled_face_analysis",
                 side_effect=fake_enqueue):
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(self.stub.entered.wait(3))
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            self.stub.release.set()
            scheduled.join(5)
            resolver.join(5)
        self.assertFalse(scheduled.is_alive())
        self.assertFalse(resolver.is_alive())
        self.assertEqual([role for role, _ in self.stub.calls], ["scheduled"])
        self.assertEqual(len(queue_records), 1)
        frames_dir = Path(queue_records[0]["frames_dir"])
        self.assertTrue((frames_dir / "frame_00.jpg").is_file(),
                        "scheduled winner frames stay for the face worker")
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, 0)])
        self.assertEqual(self.compute_calls, [])

    def test_resolver_inline_shadow_ok_is_reused_by_scheduled_faces(self):
        queue_records = []
        def fake_enqueue(conn, **kwargs):
            queue_records.append(kwargs)
            return {"queued": True, "job_id": kwargs["planned_job_id"], "frames": 1}
        # rapport-review59-2612 B4: "ok" is no longer a payload field another job may
        # reuse - the inline run has to show the records it wrote. setUp stubs the whole
        # shadow step out, so this test supplies the one thing the reuse rule reads: the
        # run's own readable ledger.
        written = {"level": "candidate", "reason": "margin_too_small",
                   "performer_id": None, "run_token": "run-inline",
                   "ledger": {"decision": True, "decision_level": "candidate",
                              "evidence": "recorded", "stored_moments": 2,
                              "unreadable": False, "unwritten": [],
                              "run_token": "run-inline"}}

        def shadow(job, result):
            result["face_shadow_decision"] = dict(written)
            result["face_shadow_unwritten"] = []

        def compute(job):
            self.compute_calls.append((job["id"], job.get("_dedup_variant")))
            fp, bytes_read = self.stub(
                job["video_id"], job["duration_us"] / 1_000_000,
                role="resolver", variant=job.get("_dedup_variant"),
            )
            return {
                "ok": True, "fingerprint": fp, "bytes_read": bytes_read, "thumbnail": None,
                "face_shadow": {"status": "ok", "frames": {"frames_in": 25}},
            }
        resolver_outcome = {}
        scheduled_outcome = {}
        self.stub.release.clear()
        with self._env(
            True,
            PHASH_FACE_SHADOW_ENABLED="true",
            ADULT_HUB_BIOMETRIC_ENABLED="true",
            PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED="true",
        ), patch.object(self.worker, "_compute", side_effect=compute), patch(
            "common.phash_schedule_face.enqueue_scheduled_face_analysis",
            side_effect=fake_enqueue,
        ), patch.object(self.worker, "_log_face_shadow", side_effect=shadow):
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(self.stub.entered.wait(3))
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            self.stub.release.set()
            resolver.join(5)
            scheduled.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertFalse(scheduled.is_alive())
        self.assertNotIn("error", resolver_outcome)
        self.assertNotIn("error", scheduled_outcome)
        self.assertEqual([role for role, _ in self.stub.calls], ["resolver"])
        self.assertEqual(self.compute_calls, [(JOB["id"], "alt_480")])
        self.assertEqual(queue_records, [])
        self.assertEqual(self.store.counters()["reservations"], 1)
        self.assertEqual(scheduled_outcome["stats"]["dedup_reused"], 1)
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, BYTES_READ)])
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["claims_acquired"], 1)
        self.assertEqual(counters["claims_reused"], 1)

    def test_an_inline_shadow_that_cannot_report_is_not_reused_by_scheduled_faces(self):
        # rapport-review59-2612 B4: a fingerprint whose face step never said what it
        # wrote is not an answer another job may inherit - it has to make its own faces.
        queue_records = []
        def fake_enqueue(conn, **kwargs):
            queue_records.append(kwargs)
            return {"queued": True, "job_id": kwargs["planned_job_id"], "frames": 1}

        def shadow(job, result):
            result["face_shadow_decision"] = None
            result["face_shadow_unwritten"] = ["decision"]

        def compute(job):
            self.compute_calls.append((job["id"], job.get("_dedup_variant")))
            fp, bytes_read = self.stub(
                job["video_id"], job["duration_us"] / 1_000_000,
                role="resolver", variant=job.get("_dedup_variant"),
            )
            return {
                "ok": True, "fingerprint": fp, "bytes_read": bytes_read, "thumbnail": None,
                "face_shadow": {"status": "ok", "frames": {"frames_in": 25}},
            }
        resolver_outcome = {}
        scheduled_outcome = {}
        self.stub.release.clear()
        with self._env(
            True,
            PHASH_FACE_SHADOW_ENABLED="true",
            ADULT_HUB_BIOMETRIC_ENABLED="true",
            PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED="true",
        ), patch.object(self.worker, "_compute", side_effect=compute), patch(
            "common.phash_schedule_face.enqueue_scheduled_face_analysis",
            side_effect=fake_enqueue,
        ), patch.object(self.worker, "_log_face_shadow", side_effect=shadow):
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(self.stub.entered.wait(3))
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            self.stub.release.set()
            resolver.join(5)
            scheduled.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertFalse(scheduled.is_alive())
        self.assertNotIn("error", resolver_outcome)
        self.assertEqual([role for role, _ in self.stub.calls], ["resolver", "scheduled"],
                         "the scheduled job inherited an unverifiable face result")
        self.assertEqual(self.store.counters()["reservations"], 2)

    def test_resolver_inline_shadow_failure_is_not_reused_by_scheduled_faces(self):
        frames_before = set(os.listdir(self.frames_root))
        queue_records = []
        def fake_enqueue(conn, **kwargs):
            queue_records.append(kwargs)
            return {"queued": True, "job_id": kwargs["planned_job_id"], "frames": 1}
        def compute(job):
            self.compute_calls.append((job["id"], job.get("_dedup_variant")))
            fp, bytes_read = self.stub(
                job["video_id"], job["duration_us"] / 1_000_000,
                role="resolver", variant=job.get("_dedup_variant"),
            )
            return {
                "ok": True, "fingerprint": fp, "bytes_read": bytes_read, "thumbnail": None,
                "face_shadow": {"status": "skipped", "reason": "AnalysisFailed"},
            }
        resolver_outcome = {}
        scheduled_outcome = {}
        self.stub.release.clear()
        with self._env(
            True,
            PHASH_FACE_SHADOW_ENABLED="true",
            ADULT_HUB_BIOMETRIC_ENABLED="true",
            PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED="true",
        ), patch.object(self.worker, "_compute", side_effect=compute), patch(
            "common.phash_schedule_face.enqueue_scheduled_face_analysis",
            side_effect=fake_enqueue,
        ):
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            self.assertTrue(self.stub.entered.wait(3))
            scheduled = threading.Thread(target=self._run_scheduled, args=(scheduled_outcome,))
            scheduled.start()
            self.assertTrue(wait_until(
                lambda: phash_dedup.snapshot_counters(self.root).get("waits_started", 0) >= 1
            ))
            self.stub.release.set()
            resolver.join(5)
            scheduled.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertFalse(scheduled.is_alive())
        self.assertNotIn("error", resolver_outcome)
        self.assertNotIn("error", scheduled_outcome)
        self.assertEqual([role for role, _ in self.stub.calls], ["resolver", "scheduled"])
        self.assertEqual(self.compute_calls, [(JOB["id"], "alt_480")])
        self.assertEqual(self.store.counters()["reservations"], 2)
        self.assertEqual(self.store.counters()["charged_bytes"], 2 * BYTES_READ)
        self.assertEqual(len(queue_records), 1)
        frames_dir = Path(queue_records[0]["frames_dir"])
        self.assertTrue((frames_dir / "frame_00.jpg").is_file(),
                        "scheduled must extract fresh frames after rejecting the resolver result")
        created = set(os.listdir(self.frames_root)) - frames_before
        self.assertTrue(any(name.startswith("sched-") for name in created))
        self.assertEqual(scheduled_outcome["stats"]["dedup_reused"], 0)
        self.assertEqual(scheduled_outcome["stats"]["queued"], 1)
        self.assertEqual(self.queue.successes, [(JOB["id"], FINGERPRINT, BYTES_READ)])
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["claims_acquired"], 2)
        self.assertEqual(counters["claims_reused"], 0)
        self.assertGreaterEqual(counters["stale_results_ignored"], 1)

    def test_scheduled_skips_before_download_when_foreign_resolver_job_is_active(self):
        import sync.scene_scraper_fingerprint_backfill as backfill
        conn = ScheduledConn(self.store, active_job_row=("p-foreign", "processing", "operator", "queue"))
        with self._env(True), patch(
            "common.phash_schedule_face.prepare_scheduled_ml_frames_dir",
            MagicMock(side_effect=AssertionError("must not prepare frames before dedup check")),
        ):
            outcome = backfill._store_one_telegram_phash(
                conn, VIDEO_ID, 120, 1024, 30, 1000, run_id="run-active",
            )
        self.assertTrue(outcome["phash_job_busy"])
        self.assertTrue(outcome["skipped_before_download"])
        self.assertEqual(self.store.counters()["downloads"], 0)
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["scheduled_skipped_active_resolver_job"], 1)
        self.assertEqual(counters["releases_skipped"], 1)
        self.assertEqual(counters["results_published"], 0)

    def test_scheduled_wait_timeout_skips_without_download_or_generated_count(self):
        self.stub.release.clear()
        resolver_outcome = {}
        scheduled_outcome = {}
        with self._env(True, PHASH_DEDUP_WAIT_SECONDS="0.05"):
            resolver = threading.Thread(target=self._run_resolver, args=(resolver_outcome,))
            resolver.start()
            try:
                self.assertTrue(self.stub.entered.wait(3))
                self._run_scheduled(scheduled_outcome)
                self.assertNotIn("error", scheduled_outcome)
                self.assertEqual(scheduled_outcome["checked"], 1)
                self.assertEqual(scheduled_outcome["generated"], 0)
                self.assertEqual(scheduled_outcome["stats"]["dedup_wait_timeout"], 1)
                self.assertEqual(self.stub.calls, [("resolver", "alt_480")])
            finally:
                self.stub.release.set()
                resolver.join(5)
        self.assertFalse(resolver.is_alive())
        self.assertEqual([item["role"] for item in self.store.downloads], ["resolver"])
        counters = phash_dedup.snapshot_counters(self.root)
        self.assertEqual(counters["waits_timed_out"], 1)
        self.assertEqual(counters["scheduled_dedup_wait_timeout"], 1)

    def test_candidate_query_excludes_active_foreign_jobs_only_when_enabled(self):
        import sync.scene_scraper_fingerprint_backfill as backfill
        conn = ScheduledConn(self.store)
        with self._env(False):
            backfill._fetch_phash_candidate_rows(conn, None, 5)
        off_sql, off_params = conn.queries[-1]
        self.assertNotIn("video_phash_jobs", off_sql)
        self.assertEqual(off_params, (1, 5, 5, 5))
        with self._env(True):
            backfill._fetch_phash_candidate_rows(conn, None, 5)
        on_sql, on_params = conn.queries[-1]
        self.assertIn("not exists", on_sql)
        self.assertIn("video_phash_jobs", on_sql)
        self.assertIn(PHASH_ALGORITHM_VERSION, on_params)
        self.assertIn(PHASH_DECODER_PROFILE, on_params)
        self.assertIn("phash-generation", on_params)
        # The retry share is a property of the queue, not of the dedup variant that decorates it,
        # so the guarded query must still carry the same four slot parameters as the plain one.
        self.assertEqual(on_params[-4:], off_params)

    def test_explicit_ids_only_add_the_foreign_job_guard(self):
        import sync.scene_scraper_fingerprint_backfill as backfill
        conn = ScheduledConn(self.store)
        with self._env(False):
            backfill._fetch_phash_candidate_rows(conn, ["telegram:-100:1:1"], 5)
        off_sql, off_params = conn.queries[-1]
        self.assertNotIn("video_phash_jobs", off_sql)
        self.assertEqual(off_params, (["telegram:-100:1:1"],))
        with self._env(True):
            backfill._fetch_phash_candidate_rows(conn, ["telegram:-100:1:1"], 5)
        on_sql, on_params = conn.queries[-1]
        self.assertIn("video_phash_jobs", on_sql)
        self.assertEqual(on_params[0], ["telegram:-100:1:1"])

    def test_named_ids_keep_their_batch_without_retry_slots(self):
        # A caller that names the films already chose them; the retry share exists to reach
        # backlog the queue ordering would starve, so it must not filter an explicit batch.
        import sync.scene_scraper_fingerprint_backfill as backfill
        conn = ScheduledConn(self.store)
        for flag in (False, True):
            with self._env(flag):
                backfill._fetch_phash_candidate_rows(conn, ["telegram:-100:1:1"], 5)
            sql, params = conn.queries[-1]
            self.assertIn("order by v.id", sql)
            self.assertNotIn("greatest", sql)
            self.assertNotIn("with candidates", sql)
            self.assertNotIn("retry", sql)
            self.assertEqual(len(params), 1 if not flag else 5)

    def _reset(self):
        self.store.downloads.clear()
        self.store.reservations.clear()
        self.store.fingerprint_writes.clear()
        self.store.fingerprints.clear()
        self.stub.calls.clear()
        self.stub.entered.clear()
        self.stub.release.clear()
        self.queue.successes.clear()
        self.queue.failures.clear()
        self.queue.playback_defers.clear()
        self.queue.dedup_defers.clear()
        self.queue.heartbeats.clear()
        self.compute_calls.clear()
        self.store_calls.clear()
        self.stop_event.clear()
        # Wipe dedup coordination/counter metadata between subtests.
        if os.path.isdir(self.root):
            for name in os.listdir(self.root):
                os.unlink(os.path.join(self.root, name))


if __name__ == "__main__":
    unittest.main()
