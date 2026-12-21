"""Two-process HTTP boundary coverage for playback/probe/background roles (P16)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from common import telegram_playback_activity as activity

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD_LEN = 8192
REF = "-1001:42"

SERVER_SCRIPT = r'''
import json
import os
import sys
from pathlib import Path

import uvicorn
import resolver.app as appmod

BASE = Path(os.environ["BOUNDARY_DIR"])
COUNT_FILE = BASE / "download_calls"
PAYLOAD = bytes((i * 7) % 251 for i in range(int(os.environ["BOUNDARY_PAYLOAD"])))
REF = os.environ["BOUNDARY_REF"]


def bump_count():
    with COUNT_FILE.open("a", encoding="utf-8") as handle:
        handle.write("x\n")


class Provider:
    def is_channel_authorized(self, channel_ref):
        return True

    async def resolve_stream(self, raw_id, variant=None):
        return f"tg://{REF}"

    async def file_size(self, ref):
        return len(PAYLOAD)

    async def download_range(self, ref, offset, length):
        bump_count()

        async def chunks():
            end = len(PAYLOAD) if length is None else min(len(PAYLOAD), offset + length)
            yield PAYLOAD[offset:end]

        return chunks()


provider = Provider()
appmod.get_provider = lambda name: provider
appmod._get_stream_candidate_ids = lambda video_id: [video_id]
async def allow_background_candidate(_candidate):
    return True
appmod._background_candidate_allowed = allow_background_candidate
appmod._telegram_channel_unauthorized = lambda raw_id: False
appmod.record_usage_event = lambda *a, **k: None
appmod.record_playback_attempt = lambda *a, **k: None
appmod.record_stream_usage = lambda *a, **k: None
appmod._record_playback_file_size = lambda *a, **k: None
appmod.db = type("Db", (), {"connect": staticmethod(lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no db")))})()
config = uvicorn.Config(appmod.app, host="127.0.0.1", port=int(os.environ["BOUNDARY_PORT"]),
                        log_level="error", access_log=False)
uvicorn.Server(config).run()
'''


class BoundaryHttpTests(unittest.TestCase):
    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _start_server(self, *, token: str, enabled: str = "true", grace: str = "1"):
        directory = tempfile.TemporaryDirectory(prefix="playback-boundary-")
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        ledger = base / "active-playbacks.json"
        port = self._free_port()
        log_path = base / "server.log"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": f"{ROOT}:{ROOT / 'tests'}",
            "DATABASE_URL": "",
            "CONFIG_PATH": str(ROOT / "tests" / "fixtures" / "config_telegram_only.yaml"),
            "BOUNDARY_DIR": str(base),
            "BOUNDARY_PORT": str(port),
            "BOUNDARY_PAYLOAD": str(PAYLOAD_LEN),
            "BOUNDARY_REF": REF,
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(ledger),
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": grace,
            "TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS": "10",
            "PLAYBACK_PRIORITY_ENABLED": enabled,
            "PLAYBACK_PRIORITY_POLL_SECONDS": "0.05",
            "INTERNAL_API_TOKEN": token,
        }
        log_file = log_path.open("w", encoding="utf-8")
        self.addCleanup(log_file.close)
        process = subprocess.Popen(
            [sys.executable, "-c", SERVER_SCRIPT],
            cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT,
        )
        self.addCleanup(self._stop_process, process)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                log_file.flush()
                self.fail(f"server exited early:\n{log_path.read_text(encoding='utf-8')}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail(f"server did not start:\n{log_path.read_text(encoding='utf-8')}")
        return port, base, ledger

    @staticmethod
    def _stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    @staticmethod
    def _download_calls(base: Path) -> int:
        path = base / "download_calls"
        if not path.exists():
            return 0
        return len(path.read_text(encoding="utf-8").splitlines())

    def test_two_process_lease_background_425_and_disabled_paths(self):
        port, base, ledger = self._start_server(token="boundary-token", grace="1")
        url = f"http://127.0.0.1:{port}/admin/play/telegram:{REF}/stream?mode=proxy&usage=playback"
        with patch.dict(os.environ, {"TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(ledger)}):
            with httpx.Client(timeout=10.0) as client:
                head = client.head(url, headers={"Range": "bytes=0-99"})
                self.assertEqual(head.status_code, 206)
                self.assertEqual(head.content, b"")
                self.assertEqual(self._download_calls(base), 0)
                self.assertFalse(activity.has_active_playback())

                viewer = client.get(url, headers={"Range": "bytes=100-1099"})
                self.assertEqual(viewer.status_code, 206)
                self.assertEqual(len(viewer.content), 1000)
                self.assertEqual(viewer.headers["content-range"], f"bytes 100-1099/{PAYLOAD_LEN}")
                self.assertEqual(self._download_calls(base), 1)
                self.assertTrue(activity.has_active_playback(),
                                "the test process sees the server's lease in the shared file")

                background = client.get(
                    f"http://127.0.0.1:{port}/admin/play/telegram:{REF}/stream?mode=proxy",
                    headers={"X-Adult-Hub-Transfer": "phash", "X-Internal-Token": "boundary-token",
                             "Range": "bytes=0-999"},
                )
                self.assertEqual(background.status_code, 425)
                self.assertEqual(background.headers["x-adult-hub-deferred"], "playback")
                self.assertIn("retry-after", background.headers)
                self.assertEqual(self._download_calls(base), 1,
                                 "a deferred background response must not touch the provider")

                spoofed = client.get(
                    url, headers={"X-Adult-Hub-Transfer": "phash",
                                  "User-Agent": "Mozilla/5.0 (TCL) AppleWebKit/537.36"},
                )
                self.assertEqual(spoofed.status_code, 200)
                self.assertEqual(self._download_calls(base), 2)
                self.assertTrue(activity.has_active_playback())

                time.sleep(1.15)
                self.assertFalse(activity.has_active_playback())
                resumed = client.get(
                    f"http://127.0.0.1:{port}/admin/play/telegram:{REF}/stream?mode=proxy",
                    headers={"X-Adult-Hub-Transfer": "phash", "X-Internal-Token": "boundary-token"},
                )
                self.assertEqual(resumed.status_code, 200)
                self.assertEqual(self._download_calls(base), 3)
                self.assertFalse(activity.has_active_playback(),
                                 "background resumes without creating a viewer lease")

    def test_two_process_without_token_and_priority_disabled(self):
        port, base, ledger = self._start_server(token="", enabled="false", grace="1")
        viewer_url = f"http://127.0.0.1:{port}/admin/play/telegram:{REF}/stream?mode=proxy&usage=playback"
        bg_url = f"http://127.0.0.1:{port}/admin/play/telegram:{REF}/stream?mode=proxy"
        with patch.dict(os.environ, {"TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(ledger)}):
            with httpx.Client(timeout=10.0) as client:
                viewer = client.get(viewer_url, headers={"Range": "bytes=0-99"})
                self.assertEqual(viewer.status_code, 206)
                self.assertTrue(activity.has_active_playback(),
                                "with priority disabled the lease still exists after the old point")
                background = client.get(
                    bg_url, headers={"X-Adult-Hub-Transfer": "phash"},
                )
                self.assertEqual(background.status_code, 200,
                                 "PLAYBACK_PRIORITY_ENABLED=false disables deferral")
                self.assertEqual(self._download_calls(base), 2)
                spam = client.get(
                    viewer_url,
                    headers={"X-Adult-Hub-Transfer": "phash",
                             "User-Agent": "Mozilla/5.0 (TCL) AppleWebKit/537.36"},
                )
                self.assertEqual(spam.status_code, 200)


if __name__ == "__main__":
    unittest.main()
