"""One extraction batch, seen from both containers that can run it.

The v0.8.20 night batch ran ``tools/face_only_analysis.py --execute`` inside
``adult-sync`` and every one of nineteen films came back as a bare
``generation_failed``: the extraction child asked the resolver on loopback, which no
process serves in that container, and the failure carried no reason
(``docs/local/raport-night-release-0820.md`` section 4.9).

These tests cover the whole route in both contexts - the address the child is given,
the cause it reports when that address does not answer, and the refusal that now stops
a batch before it spends anything. The child really is spawned as a subprocess against
a local stub resolver, so the shape of the admin route it asks for is checked too.

No production data, no Telegram, no transfer: the stub answers 404 before any byte.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
from urllib.parse import urlsplit
import socket
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

import unittest

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

import common.face_only_analysis as face_only
import resolver.phash_subprocess_entry as entry
import tools.face_only_analysis as tool
from common import extraction_causes as causes
from common import phash_endpoint

FILM = "synthetic:film:night"
SYNC_ENV = {"RESOLVER_API_URL": "http://resolver:8090", "PLAYBACK_PRIORITY_ENABLED": "false"}
RESOLVER_ENV = {"PLAYBACK_PRIORITY_ENABLED": "false"}


def _child_output(payload: dict) -> dict:
    """Run the entry exactly as a parent runs it: JSON in, one JSON line out."""
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
            patch("sys.stdout", out):
        entry.main()
    return json.loads(out.getvalue())


class ChildAddressPerContextTest(unittest.TestCase):
    """The child must reach the resolver of the container that spawned it."""

    def payload(self, **extra) -> dict:
        base = {
            "video_id": FILM, "duration_us": 600 * 1_000_000, "job_kind": "phash",
            "byte_budget": 1_000_000, "timeout_seconds": 30, "cache_dir": None,
            "cache_id": "cache-1", "playback_bytes_per_second": 500_000,
            "idle_bytes_per_second": 2_000_000,
        }
        return {**base, **extra}

    def captured_kwargs(self, environ: dict, payload: dict) -> dict:
        seen: dict = {}

        def fake_phash(video_id, duration, **kwargs):
            seen.update(kwargs)
            return ("f" * 16, 1000)

        with patch.dict(os.environ, environ, clear=False), \
                patch.object(entry, "telegram_phash", fake_phash):
            result = _child_output(payload)
        self.assertTrue(result["ok"], result)
        return seen

    def test_inside_the_resolver_loopback_still_answers(self):
        with patch.dict(os.environ, {}, clear=True):
            kwargs = self.captured_kwargs(RESOLVER_ENV, self.payload())
        self.assertEqual(kwargs["resolver_url"], "http://127.0.0.1:8090/admin")

    def test_inside_sync_the_stack_address_is_used(self):
        with patch.dict(os.environ, {}, clear=True):
            kwargs = self.captured_kwargs(SYNC_ENV, self.payload())
        self.assertEqual(kwargs["resolver_url"], "http://resolver:8090/admin")

    def test_the_parent_overrides_both(self):
        with patch.dict(os.environ, {}, clear=True):
            kwargs = self.captured_kwargs(
                SYNC_ENV, self.payload(resolver_url="http://resolver-standby:8092"))
        self.assertEqual(kwargs["resolver_url"], "http://resolver-standby:8092/admin")

    def test_the_tool_hands_the_child_the_address_it_validated(self):
        with patch.dict(os.environ, SYNC_ENV, clear=True):
            settings = tool._clamped_settings()
            payload = tool._payload(FILM, 600, "/tmp/frames", "cache-1", settings)
        self.assertEqual(payload["resolver_url"], "http://resolver:8090/admin")

    def test_a_configured_address_that_cannot_be_used_is_answered_not_raised(self):
        with patch.dict(os.environ, {phash_endpoint.ENDPOINT_ENV: "http://pw@resolver:8090"},
                        clear=True):
            with self.assertRaises(phash_endpoint.EndpointError) as caught:
                tool._clamped_settings()
            result = tool.report("postgresql://synthetic.invalid/db", SimpleNamespace(
                execute=True, video_id=[], limit=10, include_cast=False, retry_terminal=False))
        self.assertEqual(result["mode"], "refused")
        # The token is documented and the refused count is zero: no film was looked at.
        self.assertEqual(result["by_reason"], {caught.exception.reason: 0})
        self.assertIn(caught.exception.reason, face_only.REASONS)
        printed = json.dumps(result)
        self.assertNotIn("pw", printed)
        self.assertNotIn(":8090", printed)

    def test_a_malformed_ipv6_address_is_answered_on_every_level(self):
        # ``urlsplit`` raises a bare ValueError for an IPv6 literal whose bracket never
        # closes. Left to escape, that traceback ended the CLI and the child filed the film
        # as ``invalid_video`` - a film blamed for a typed mistake (raport-extract-2612 B1).
        bad = "http://[::1/admin"
        for value in (bad, "http://[::1]x/admin"):
            with self.subTest(value=value), patch.dict(
                    os.environ, {phash_endpoint.ENDPOINT_ENV: value}, clear=True):
                with self.assertRaises(phash_endpoint.EndpointError) as caught:
                    tool._clamped_settings()
                child = _child_output(self.payload(resolver_url=value))
                result = tool.report("postgresql://synthetic.invalid/db", SimpleNamespace(
                    execute=True, video_id=[], limit=10, include_cast=False,
                    retry_terminal=False))
            self.assertEqual(caught.exception.reason, "resolver_url_invalid")
            self.assertEqual(child, {"ok": False, "error_code": "resolver_url_invalid",
                                    "retryable": False})
            self.assertEqual(result["mode"], "refused")
            self.assertEqual(result["by_reason"], {"resolver_url_invalid": 0})
            printed = json.dumps(child) + json.dumps(result)
            self.assertNotIn("[::1", printed)
            self.assertNotIn("invalid_video", printed)


class _StubResolver:
    """A resolver-shaped answer on loopback: the admin routes exist, then stop."""

    def __init__(self, status: int = 404):
        self.status = status
        self.paths: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self._answer()

            def do_GET(self):
                self._answer()

            def _answer(self):
                outer.paths.append(self.path)
                self.send_response(outer.status)
                self.end_headers()

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/admin"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class RealChildFailureTest(unittest.TestCase):
    """The night path: the tool spawns a real child and reads its reason back."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="resolver-2612-"))
        self.settings = {
            "byte_budget": 4_000_000, "timeout_seconds": 30,
            "playback_bytes_per_second": 500_000, "idle_bytes_per_second": 2_000_000,
            "ml_frame_width": 960, "ml_max_bytes": 1_000_000, "ml_max_frames": 2,
            "ml_extra_samples": 0, "cache_dir": str(self.root / "ranges"),
        }
        (self.root / "ranges").mkdir(parents=True, exist_ok=True)
        # The child inherits this process' environment, so the gates it reads have to
        # point at files this run owns - never at a deployed ledger.
        self.environ = {
            "PLAYBACK_PRIORITY_ENABLED": "false",
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(self.root / "playback.json"),
            "TELEGRAM_TRANSFER_USAGE_PATH": str(self.root / "transfer.json"),
        }

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def extract_against(self, resolver_url: str) -> dict:
        settings = {**self.settings, "resolver_url": resolver_url}
        extract = tool.extractor(settings)
        with patch.dict(os.environ, self.environ, clear=False):
            return extract(video_id=FILM, duration=600,
                           frames_dir=str(self.root / "frames"), cache_id="cache-1")

    def test_a_dead_address_says_so_instead_of_a_bare_failure(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        outcome = self.extract_against(f"http://127.0.0.1:{port}/admin")
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["reason"], "generation_failed:resolver_unreachable")
        self.assertEqual(outcome["bytes_read"], 0)

    def test_an_address_that_answers_on_another_route_is_named_apart(self):
        stub = _StubResolver(status=404)
        self.addCleanup(stub.stop)
        outcome = self.extract_against(stub.base)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["reason"], "generation_failed:resolver_route_missing")
        # Proof the child used the address it was handed instead of loopback, in the
        # shape the resolver serves: the variant list first, then the range stream.
        seen = [(urlsplit(path).path, urlsplit(path).query) for path in stub.paths]
        self.assertIn((f"/admin/play/{FILM}/variants", "usage=background"), seen)
        self.assertTrue(any(path == f"/admin/play/{FILM}/stream" and "mode=proxy" in query
                            for path, query in seen), seen)

    def test_an_address_that_only_redirects_is_named_as_a_missing_route(self):
        # The range stream wants 206 and the client never follows a redirect, so a 3xx
        # answers the same way a 404 does: nothing is served at that address.
        stub = _StubResolver(status=302)
        self.addCleanup(stub.stop)
        outcome = self.extract_against(stub.base)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["reason"], "generation_failed:resolver_route_missing")
        self.assertEqual(outcome["bytes_read"], 0)
        self.assertIn(outcome["reason"], face_only.REASONS)

    def test_nineteen_identical_failures_report_one_cause_and_no_leak(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        tally = {"by_reason": {}, "queued": 0, "deferred": 0, "bytes_charged": 0,
                 "frames_kept": 0}
        reason = self.extract_against(f"http://127.0.0.1:{port}/admin")["reason"]
        for _ in range(19):
            tally["by_reason"][reason] = tally["by_reason"].get(reason, 0) + 1
        report = face_only.aggregates_only({"by_reason": tally["by_reason"]})
        self.assertEqual(report["by_reason"], {"generation_failed:resolver_unreachable": 19})
        self.assertEqual(report["privacy_guard"], "clean")
        printed = json.dumps(report)
        self.assertNotIn(str(port), printed)
        self.assertNotIn(FILM, printed)


class SyncSideVerificationTest(unittest.TestCase):
    """The same address rule applies to the duplicate check that runs in sync only."""

    def test_frame_samples_are_fetched_through_the_address_of_this_container(self):
        from sync import video_visual

        seen: dict = {}

        def fake_samples(video_id, times, **kwargs):
            seen.update(kwargs)
            return [b""] * len(times)

        with patch("sync.video_fingerprints.telegram_frame_samples", fake_samples):
            with patch.dict(os.environ, SYNC_ENV, clear=True):
                video_visual._extract_telegram_frames(FILM, [1.0, 2.0], "cache-9",
                                                      1_000_000, "/tmp")
            self.assertEqual(seen["resolver_url"], "http://resolver:8090/admin")
            with patch.dict(os.environ, {}, clear=True):
                video_visual._extract_telegram_frames(FILM, [1.0], "cache-9", 1_000_000, "/tmp")
            self.assertEqual(seen["resolver_url"], "http://127.0.0.1:8090/admin")


class GateRefusalTest(unittest.TestCase):
    """A batch that cannot extract must refuse before it spends anything."""

    def facts(self) -> list[dict]:
        return [{"id": f"synthetic:film:{index}", "provider": "telegram", "duration": 600,
                 "file_size_bytes": 55_000_000, "playable_state": "yes",
                 "availability": "available", "has_cast": False, "has_decision": False,
                 "fingerprint_complete": True, "phash_job_active": False,
                 "analysis_state": None, "face_only_state": None, "stored_moments": 0}
                for index in range(19)]

    def args(self) -> SimpleNamespace:
        return SimpleNamespace(execute=True, video_id=[], limit=100, include_cast=False,
                               retry_terminal=False)

    def test_an_unreachable_address_refuses_the_run(self):
        settings = {"resolver_url": "http://resolver.invalid:8090/admin"}
        env = {"FACE_ONLY_ANALYSIS_ENABLED": "true",
               phash_endpoint.ENDPOINT_ENV: "http://resolver.invalid:8090"}
        probed: list[str] = []

        def fake_probe(base: str) -> str:
            probed.append(base)
            return "resolver_unreachable"

        with patch.dict(os.environ, env, clear=True), \
                patch.object(tool, "_analysis_guard", lambda _db_url: (True, "shadow")), \
                patch.object(tool, "history", lambda _conn: {}), \
                patch.object(tool, "transfer_estimate", lambda *_a: 0), \
                patch.object(phash_endpoint, "probe", fake_probe), \
                patch.object(tool, "_budget_guard") as budget:
            refusal, summary = tool._gate(object(), self.facts(), self.args(), settings, None)
        self.assertEqual(refusal["mode"], "refused")
        self.assertEqual(refusal["by_reason"], {"generation_failed:resolver_unreachable": 19})
        # The gate checked the address the child would have been given, and spent nothing.
        self.assertEqual(probed, ["http://resolver.invalid:8090/admin"])
        self.assertEqual(summary["eligible"], 19)
        self.assertEqual(summary["skipped_total"], 0)
        self.assertLessEqual(len(refusal["hint"]), 120)
        self.assertIn(f"({phash_endpoint.NETWORK})", refusal["hint"])
        self.assertNotIn("resolver.invalid", json.dumps(refusal))
        self.assertNotIn("resolver.invalid", refusal["hint"])
        budget.assert_not_called()

    def test_a_redirecting_address_refuses_the_run_before_anything_is_spent(self):
        # ``probe`` used to accept 3xx as reachable, so the guard let the batch through and
        # each film then failed in the child (raport-extract-task-2612 B2).
        stub = _StubResolver(status=302)
        self.addCleanup(stub.stop)
        port = stub.server.server_address[1]
        env = {"FACE_ONLY_ANALYSIS_ENABLED": "true",
               phash_endpoint.ENDPOINT_ENV: f"http://127.0.0.1:{port}"}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(tool, "_analysis_guard", lambda _db_url: (True, "shadow")), \
                patch.object(tool, "history", lambda _conn: {}), \
                patch.object(tool, "transfer_estimate", lambda *_a: 0), \
                patch.object(tool, "_budget_guard") as budget:
            refusal, _summary = tool._gate(object(), self.facts(), self.args(),
                                          {"resolver_url": stub.base}, None)
        self.assertEqual(refusal["mode"], "refused")
        self.assertEqual(refusal["by_reason"],
                         {"generation_failed:resolver_route_missing": 19})
        self.assertIn(f"({phash_endpoint.LOOPBACK})", refusal["hint"])
        self.assertNotIn(str(port), json.dumps(refusal))
        budget.assert_not_called()

    def test_a_dry_run_still_probes_nothing(self):
        args = self.args()
        args.execute = False
        with patch.dict(os.environ, {phash_endpoint.ENDPOINT_ENV: "http://resolver.invalid:8090"},
                        clear=True), \
                patch.object(tool, "history", lambda _conn: {}), \
                patch.object(tool, "transfer_estimate", lambda *_a: 0), \
                patch.object(phash_endpoint, "probe") as probe:
            plan, _summary = tool._gate(object(), self.facts(), args,
                                        {"resolver_url": "http://x:8090/admin"}, None)
        self.assertEqual(plan["mode"], "dry-run")
        probe.assert_not_called()


class CauseContractTest(unittest.TestCase):
    """The two modules may not drift apart from the documented reason vocabulary."""

    def test_suffixable_reasons_and_the_vocabulary_agree_both_ways(self):
        # Every code that may carry a cause, not the one that happened to be common when
        # these tests were written (raport-extract-task-2612 B5).
        for code in causes.SUFFIXABLE_CODES:
            documented = {reason.split(":", 1)[1] for reason in face_only.REASONS
                          if reason.startswith(f"{code}:")}
            with self.subTest(code=code):
                self.assertEqual(documented, set(causes.CAUSES) - {causes.UNCLASSIFIED})
        # And the other way round: a registered suffix must belong to a code the route can
        # actually print, so a report key is never undocumented.
        for reason in face_only.REASONS:
            if ":" not in reason:
                continue
            code, token = reason.split(":", 1)
            self.assertIn(code, causes.SUFFIXABLE_CODES, reason)
            self.assertIn(token, causes.CAUSES, reason)

    def test_a_code_that_takes_no_suffix_is_documented_bare(self):
        for code in ("extraction_failed", "timeout", "invalid_video", "queued",
                     "resolver_url_invalid", "resolver_url_unsupported", "playback_deferred"):
            with self.subTest(code=code):
                self.assertIn(code, face_only.REASONS)
                self.assertEqual(causes.reason_for(code, "resolver_unreachable"), code)

    def test_an_unusable_address_is_refused_with_a_documented_reason(self):
        for reason in ("resolver_url_invalid", "resolver_url_unsupported"):
            self.assertIn(reason, face_only.REASONS)

    def test_the_child_reports_only_a_known_cause(self):
        payload = {
            "video_id": FILM, "duration_us": 600 * 1_000_000, "job_kind": "phash",
            "byte_budget": 1_000_000, "timeout_seconds": 30, "cache_dir": None,
            "cache_id": "cache-1", "playback_bytes_per_second": 500_000,
            "idle_bytes_per_second": 2_000_000,
        }

        def broken(_video_id, _duration, **_kwargs):
            raise httpx.ConnectError(f"[Errno 111] Error connecting to {FILM} :8090")

        with patch.dict(os.environ, SYNC_ENV, clear=True), \
                patch.object(entry, "telegram_phash", broken):
            result = _child_output(payload)
        self.assertEqual(result["error_code"], "generation_failed")
        self.assertEqual(result["error_cause"], "resolver_unreachable")
        self.assertIn(causes.reason_for(result["error_code"], result["error_cause"]),
                      face_only.REASONS)
        # Nothing the caller put in the payload comes back out of the child.
        self.assertNotIn(FILM, result["error_cause"])


if __name__ == "__main__":
    unittest.main()
