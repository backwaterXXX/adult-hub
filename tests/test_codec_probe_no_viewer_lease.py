"""A codec probe is an indexer request, never a viewer (0.8.4 regression).

On 2026-12-18 the codec backfill probed 115 films through the resolver's play
route.  The request carried no role of its own, so the 0.8.4 prioritisation read
it as a ``playback`` request: it opened a 90 s lease per Range, renewed it while
ffprobe read, and the sync worker then excluded its own background actions for
as long as those leases lived.  ``resolver_usage_events`` recorded 330 ``Lavf``
scans with no ``kind='playback'`` row all day, i.e. nobody was watching.

The tests below pin the two halves of the fix: the probe must declare a
non-viewer role, and a probe that cannot get an answer must never be recorded as
a broken film.  The route-level cases use the real ``resolver/app.py`` and a
fake Telegram provider over the real HTTP surface; the ffprobe case runs the
real binary against a synthetic movie on a loopback server.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sync import video_codec_backfill as backfill

REF = "telegram:-1001:42"
PAYLOAD = bytes((i * 11) % 251 for i in range(24_000))


class _Provider:
    """Minimal Telegram provider for the real resolver route."""

    def __init__(self, payload: bytes = PAYLOAD) -> None:
        self.payload = payload
        self.download_calls: list[tuple] = []

    def is_channel_authorized(self, channel_ref) -> bool:
        return True

    async def file_size(self, ref):
        return len(self.payload)

    async def resolve_stream(self, raw_id, variant=None):
        return f"tg://{REF}"

    async def download_range(self, ref, offset, length):
        self.download_calls.append((ref, offset, length))

        async def chunks():
            end = len(self.payload) if length is None else min(len(self.payload), offset + length)
            for start in range(offset, end, 8192):
                yield self.payload[start:min(end, start + 8192)]

        return chunks()


class _Cursor:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)


class _Connection:
    """Records statements; answers the candidate query from a fixed list."""

    def __init__(self, candidate_ids=()):
        self.candidate_ids = list(candidate_ids)
        self.statements: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "pg_catalog.pg_tables" in sql:
            return _Cursor([("videos",), ("dead_streams",), ("external_metadata_attempts",)])
        if sql.lstrip().startswith("SELECT v.id"):
            return _Cursor([(video_id,) for video_id in self.candidate_ids])
        return _Cursor()

    def stored_codecs(self):
        return [(params[0], params[1]) for sql, params in self.statements
                if sql.startswith("UPDATE videos SET video_codec")]


class ProbeUrlTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"RESOLVER_API_URL": "http://resolver:8090"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_the_probe_url_declares_the_probe_role(self):
        url = backfill._play_url(REF)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query.get("usage"), ["probe"], url)
        self.assertEqual(query.get("mode"), ["proxy"], url)

    def test_the_probe_url_keeps_the_play_route_shape(self):
        parts = urlsplit(backfill._play_url(REF))
        self.assertEqual(parts.path, "/admin/play/telegram:-1001:42/stream")

    def test_a_rejected_role_is_reported_separately_from_a_bad_film(self):
        rejected = subprocess.CompletedProcess(
            args=["ffprobe"], returncode=1, stdout="{}",
            stderr="http://resolver:8090/admin/play/x/stream: "
                   "Server returned 4XX Client Error, but not one of 40{0,1,3,4}",
        )
        with patch.object(backfill.subprocess, "run", return_value=rejected):
            with self.assertRaises(backfill.CodecProbeRejected):
                backfill.probe_video_codec(REF, ffprobe="/usr/bin/ffprobe")

    def test_a_transport_failure_is_still_only_a_retryable_miss(self):
        broken = subprocess.CompletedProcess(args=["ffprobe"], returncode=1, stdout="{}",
                                             stderr="moov atom not found")
        with patch.object(backfill.subprocess, "run", return_value=broken):
            self.assertIsNone(backfill.probe_video_codec(REF, ffprobe="/usr/bin/ffprobe"))


class BatchYieldTests(unittest.TestCase):
    """The batch yields to a viewer and never turns a yield into a defect row."""

    def setUp(self):
        env = patch.dict(os.environ, {"PLAYBACK_PRIORITY_ENABLED": "true"})
        env.start()
        self.addCleanup(env.stop)

    def test_no_probe_runs_while_a_viewer_is_active(self):
        conn = _Connection([REF, "telegram:-1001:43"])
        with patch.object(backfill, "_playback_active", return_value=True), \
                patch.object(backfill, "probe_video_codec") as probe, \
                patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=2, sleep_sec=0)

        self.assertEqual((checked, updated), (0, 0))
        probe.assert_not_called()
        attempts.assert_not_called()

    def test_a_viewer_that_starts_mid_probe_leaves_no_verdict(self):
        conn = _Connection([REF])
        states = iter([False, True])          # free before the probe, busy after it

        with patch.object(backfill, "_playback_active", side_effect=lambda: next(states, True)), \
                patch.object(backfill, "probe_video_codec", return_value=None), \
                patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=1, sleep_sec=0)

        self.assertEqual((checked, updated), (1, 0))
        self.assertEqual(conn.stored_codecs(), [])
        attempts.assert_not_called()

    def test_a_rejected_probe_stops_the_batch_without_failing_the_film(self):
        conn = _Connection([REF, "telegram:-1001:43"])
        with patch.object(backfill, "_playback_active", return_value=False), \
                patch.object(backfill, "probe_video_codec",
                             side_effect=backfill.CodecProbeRejected("4XX Client Error")), \
                patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=2, sleep_sec=0)

        self.assertEqual((checked, updated), (1, 0))
        attempts.assert_not_called()

    def test_an_unreadable_film_is_still_recorded_once(self):
        conn = _Connection([REF])
        with patch.object(backfill, "_playback_active", return_value=False), \
                patch.object(backfill, "probe_video_codec", return_value=None), \
                patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=1, sleep_sec=0)

        self.assertEqual((checked, updated), (1, 0))
        self.assertEqual(attempts.call_args.args[4], "error")


class CodecProbeRouteTests(unittest.TestCase):
    """The real resolver route, a fake provider and a private lease ledger."""

    def setUp(self):
        from tests.test_resolver_http import ResolverHarness

        self._harness = ResolverHarness()
        self._harness.setUp()
        self.addCleanup(self._harness.doCleanups)
        self.tmp = tempfile.TemporaryDirectory(prefix="codec-probe-lease-")
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "active-playbacks.json"
        self.env = patch.dict(os.environ, {
            "RESOLVER_API_URL": "http://resolver:8090",
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(self.ledger),
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "INTERNAL_API_TOKEN": "codec-probe-token",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _load(self, provider):
        from tests.helpers.private_client import TestClient

        module = self._harness.load(env={
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(self.ledger),
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "INTERNAL_API_TOKEN": "codec-probe-token",
        })
        self._harness.use_providers(module, telegram=provider)
        module.single_candidate = lambda video_id: [video_id]
        module._get_stream_candidate_ids = lambda video_id: [video_id]
        self.usage_kinds: list[str] = []
        module.record_usage_event = lambda kind, *_a, **_k: self.usage_kinds.append(kind)
        module.record_playback_attempt = lambda *_a, **_k: None
        module.record_stream_usage = lambda *_a, kind=None, **_k: self.usage_kinds.append(kind)
        module._record_playback_file_size = lambda *_a, **_k: None
        module._telegram_channel_unauthorized = lambda raw_id: False
        return module, TestClient(module.app)

    def _path_and_query(self, url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.path}?{parts.query}" if parts.query else parts.path

    def _ledger_entries(self) -> dict:
        try:
            return json.loads(self.ledger.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            return {}

    def test_a_codec_probe_does_not_create_a_viewer_lease(self):
        provider = _Provider()
        module, client = self._load(provider)

        response = client.get(
            self._path_and_query(backfill._play_url(REF)),
            headers={"Range": "bytes=0-", "User-Agent": "Lavf/61.7.103"},
        )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, PAYLOAD)
        self.assertEqual(self._ledger_entries(), {},
                         "an indexer probe must never look like a viewer")

    def test_the_legacy_unmarked_url_is_what_created_the_lease(self):
        provider = _Provider()
        module, client = self._load(provider)

        # Exactly what ffprobe sent on 2026-12-18: no usage, no marker, no token.
        response = client.get(
            "/admin/play/telegram:-1001:42/stream?mode=proxy",
            headers={"Range": "bytes=0-", "User-Agent": "Lavf/61.7.103"},
        )

        self.assertEqual(response.status_code, 206)
        self.assertNotEqual(self._ledger_entries(), {},
                            "the unmarked URL is the defect this suite fixes")

    def test_two_hundred_short_sweep_probes_never_lease(self):
        provider = _Provider()
        module, client = self._load(provider)
        url = "/admin/play/telegram:-1001:42/stream?mode=proxy"
        headers = {"X-Adult-Hub-Transfer": "probe", "X-Internal-Token": "codec-probe-token"}

        for _ in range(200):
            response = client.get(url, headers={**headers, "Range": "bytes=0-4096"})
            self.assertEqual(response.status_code, 206)

        self.assertEqual(self._ledger_entries(), {})

    def test_probes_leave_a_real_viewer_lease_alone(self):
        provider = _Provider()
        module, client = self._load(provider)
        viewer_url = "/admin/play/telegram:-1001:42/stream?mode=proxy&usage=playback"
        self.assertEqual(client.get(viewer_url, headers={"Range": "bytes=0-1023"}).status_code, 206)
        viewer_entries = self._ledger_entries()
        self.assertTrue(viewer_entries, "a real viewer still gets its lease")

        probe_url = self._path_and_query(backfill._play_url(REF))
        self.assertEqual(client.get(probe_url, headers={"Range": "bytes=0-"}).status_code, 206)

        self.assertEqual(set(self._ledger_entries()), set(viewer_entries))


    def test_a_finished_probe_does_not_defer_the_next_background_job(self):
        provider = _Provider()
        module, client = self._load(provider)
        probe_url = self._path_and_query(backfill._play_url(REF))
        for _ in range(5):
            self.assertEqual(client.get(probe_url, headers={"Range": "bytes=0-"}).status_code, 206)

        from common import transfer_priority

        self.assertFalse(transfer_priority.playback_active(),
                         "a scan must not keep the app's own background work back")
        phash = client.get(
            "/admin/play/telegram:-1001:42/stream?mode=proxy",
            headers={"Range": "bytes=0-4096", "X-Adult-Hub-Transfer": "phash",
                     "X-Internal-Token": "codec-probe-token"},
        )
        self.assertEqual(phash.status_code, 206)
        self.assertEqual(len(provider.download_calls), 6)

    def test_probes_are_recorded_as_scans_never_as_playback(self):
        provider = _Provider()
        module, client = self._load(provider)
        probe_url = self._path_and_query(backfill._play_url(REF))
        self.assertEqual(client.get(probe_url, headers={"Range": "bytes=0-"}).status_code, 206)

        self.assertTrue(self.usage_kinds, "the probe must still be recorded for monitoring")
        self.assertTrue(all(kind != "playback" for kind in self.usage_kinds), self.usage_kinds)

    def test_parallel_probes_on_the_real_route_never_lease(self):
        provider = _Provider()
        module, client = self._load(provider)
        url = self._path_and_query(backfill._play_url(REF))
        failures: list[str] = []

        def probe(index: int):
            for _ in range(5):
                response = client.get(url, headers={"Range": f"bytes={index * 100}-",
                                                    "User-Agent": "Lavf/61.7.103"})
                if response.status_code != 206:
                    failures.append(f"{index}: {response.status_code}")

        threads = [threading.Thread(target=probe, args=(index,)) for index in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        self.assertEqual(failures, [])
        self.assertEqual(len(provider.download_calls), 15)
        self.assertEqual(self._ledger_entries(), {})


    def test_an_older_resolver_that_rejects_the_role_pauses_the_batch(self):
        """0.8.3 accepts only ``usage=playback``; a rejected role is not a bad film."""
        conn = _Connection([REF])
        rejected_probe = subprocess.CompletedProcess(
            args=["ffprobe"], returncode=1, stdout="{}",
            stderr="stream?mode=proxy&usage=probe: Server returned 4XX Client Error",
        )
        with patch.object(backfill, "_playback_active", return_value=False), \
                patch.object(backfill.subprocess, "run", return_value=rejected_probe), \
                patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=1, sleep_sec=0)

        self.assertEqual((checked, updated), (1, 0))
        attempts.assert_not_called()
        self.assertEqual(conn.stored_codecs(), [])

class LedgerGuardTests(unittest.TestCase):
    """The batch guard follows the ledger exactly as the rest of 0.8.4 does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="codec-probe-ledger-")
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "active-playbacks.json"
        env = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(self.ledger),
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "90",
        })
        env.start()
        self.addCleanup(env.stop)

    def _live_lease(self) -> None:
        self.ledger.write_text(json.dumps({"handle": time.time() + 90}), encoding="utf-8")

    def test_a_live_lease_pauses_the_batch(self):
        self._live_lease()
        self.assertTrue(backfill._playback_active())

    def test_a_stale_entry_does_not_pause_the_batch(self):
        self.ledger.write_text(json.dumps({"handle": time.time() - 100}), encoding="utf-8")
        self.assertFalse(backfill._playback_active())

    def test_the_switch_off_state_keeps_probing_as_in_083(self):
        self._live_lease()
        with patch.dict(os.environ, {"PLAYBACK_PRIORITY_ENABLED": "false"}):
            self.assertFalse(backfill._playback_active())

    def test_a_corrupt_ledger_pauses_without_recording_a_defect(self):
        self.ledger.write_text("not json at all", encoding="utf-8")
        self.assertTrue(backfill._playback_active(), "a broken ledger keeps background work back")

        conn = _Connection([REF])
        with patch.object(backfill, "probe_video_codec") as probe, \
                patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=1, sleep_sec=0)

        self.assertEqual((checked, updated), (0, 0))
        probe.assert_not_called()
        attempts.assert_not_called()

class _RangeHandler(http.server.BaseHTTPRequestHandler):
    body = b""
    seen: list[dict] = []

    def log_message(self, *_args):
        pass

    def do_GET(self):
        _RangeHandler.seen.append({
            "path": self.path,
            "range": self.headers.get("Range"),
            "user_agent": self.headers.get("User-Agent"),
        })
        match = (self.headers.get("Range") or "").partition("=")[2].partition("-")
        if match[0]:
            start = int(match[0])
            raw_end = match[2]
            end = int(raw_end) if raw_end else len(_RangeHandler.body) - 1
            end = min(end, len(_RangeHandler.body) - 1)
            chunk = _RangeHandler.body[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(_RangeHandler.body)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            self.wfile.write(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(_RangeHandler.body)))
        self.send_header("Content-Type", "video/mp4")
        self.end_headers()
        self.wfile.write(_RangeHandler.body)


class RealFfprobeTests(unittest.TestCase):
    """The real ffprobe binary against a synthetic movie served over loopback."""

    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = shutil.which("ffmpeg")
        cls.ffprobe = shutil.which("ffprobe")
        if not cls.ffmpeg or not cls.ffprobe:
            raise unittest.SkipTest("ffmpeg/ffprobe are not installed")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="codec-probe-ffprobe-")
        self.addCleanup(self.tmp.cleanup)
        movie = Path(self.tmp.name) / "tiny.mp4"
        subprocess.run(
            [self.ffmpeg, "-loglevel", "error", "-threads", "1", "-f", "lavfi",
             "-i", "testsrc=size=160x120:rate=10:duration=2", "-c:v", "mpeg4", "-y", str(movie)],
            check=True, capture_output=True, timeout=120,
        )
        _RangeHandler.body = movie.read_bytes()
        _RangeHandler.seen = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(setattr, _RangeHandler, "body", b"")

    def test_a_real_probe_declares_the_role_and_reads_the_codec(self):
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        with patch.dict(os.environ, {"RESOLVER_API_URL": base}):
            codec = backfill.probe_video_codec(REF, ffprobe=self.ffprobe)

        self.assertEqual(codec, "mpeg4")
        self.assertTrue(_RangeHandler.seen, "ffprobe must have reached the synthetic movie")
        for request in _RangeHandler.seen:
            query = parse_qs(urlsplit(request["path"]).query)
            self.assertEqual(query.get("usage"), ["probe"], request["path"])
            self.assertTrue((request["user_agent"] or "").startswith("Lavf/"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
