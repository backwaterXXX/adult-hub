"""Independent re-run of the B1-B6 reproductions from raport-extract-task-2612.

Written from the blocker descriptions rather than from ``test_phash_endpoint`` /
``test_extraction_causes`` / ``test_face_only_extraction_context``, so a case one of
those files happens to skip still shows up here. Everything is synthetic: loopback
stubs on a port the kernel picked, invented credentials, no database, no media and no
name that could reach a report.

B1 unusable IPv6 address, B2 redirects as unreachable, B3 credential redaction,
B4 timeout/JSON classification, B5 refusal vocabulary, B6 port 0 and shape().
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import common.face_only_analysis as face_only
from common import extraction_causes as causes
from common import phash_endpoint as endpoint

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Stub(BaseHTTPRequestHandler):
    """One route, one answer. ``status``/``body`` are set per test."""

    status = 200
    body = b'{"ok": true}'
    redirect_to = "/admin/health/ready"
    seen: list[str] = []

    def do_GET(self):
        type(self).seen.append(self.path)
        if 300 <= self.status < 400:
            self.send_response(self.status)
            self.send_header("location", urllib.parse.urljoin("/", self.redirect_to))
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.send_response(self.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):  # silence the default stderr access log
        pass


class _Server:
    def __enter__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}/admin"
        _Stub.status, _Stub.body, _Stub.seen = 200, b'{"ok": true}', []
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        return False


def _run(args, env_extra=None, stdin=None):
    env = {key: value for key, value in os.environ.items()
           if key not in ("PHASH_RESOLVER_URL", "RESOLVER_API_URL", "DATABASE_URL",
                          "HUB_DB_URL", "FACE_ONLY_ANALYSIS_ENABLED")}
    env.update(env_extra or {})
    env.setdefault("PYTHONPATH", REPO_ROOT)
    return subprocess.run([sys.executable, *args], input=stdin, capture_output=True,
                          text=True, env=env, cwd=REPO_ROOT, timeout=180)


class B1MalformedAddressTest(unittest.TestCase):
    """A typed mistake in the configured address must stay a configuration answer."""

    UNUSABLE = (
        "http://[::1/admin",            # bracket never closes: urlsplit raises ValueError
        "http://[::1]x/admin",          # urlsplit silently drops the junk after "]"
        "http://[fe80::1%eth0]/admin",  # a zone id is not an address to connect to
        "http://[not-hex]/admin",
        "http://[:::1]/admin",
        "http://exa mple/admin",
        "http:///admin",
        "http://[127.0.0.1]:8090/admin",  # brackets are for IPv6 only
    )

    def test_every_unusable_address_is_an_endpoint_error(self):
        for value in self.UNUSABLE:
            with self.subTest(value=value):
                with self.assertRaises(endpoint.EndpointError) as caught:
                    endpoint.admin_base(value)
                self.assertEqual(str(caught.exception), caught.exception.reason)
                self.assertIn(caught.exception.reason,
                              ("resolver_url_invalid", "resolver_url_unsupported"))

    def test_no_raw_value_error_escapes_the_module(self):
        # The bug was a bare ValueError: the CLI died with a traceback and the child
        # filed the film as invalid_video, blaming a film for a typed mistake.
        for value in self.UNUSABLE:
            with self.subTest(value=value):
                try:
                    endpoint.admin_base(value)
                except endpoint.EndpointError:
                    pass
                except ValueError as exc:  # pragma: no cover - pinning the fix
                    self.fail(f"{value!r} escaped as a raw {type(exc).__name__}")
                else:  # pragma: no cover - pinning the fix
                    self.fail(f"{value!r} was accepted")

    def test_the_cli_refuses_instead_of_crashing(self):
        result = _run(["tools/face_only_analysis.py", "--limit", "1",
                       "--db-url", "postgresql://synthetic.invalid/x"],
                      {"PHASH_RESOLVER_URL": "http://[::1/admin",
                       "FACE_ONLY_ANALYSIS_ENABLED": "true"})
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Invalid IPv6 URL", result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "refused")
        self.assertEqual(list(report["by_reason"]), ["resolver_url_invalid"])
        self.assertEqual(report["privacy_guard"], "clean")
        self.assertNotIn("::1", result.stdout)

    def test_the_child_blames_the_configuration_and_not_the_film(self):
        payload = {"video_id": "synthetic:film:1", "duration_us": 600_000_000,
                   "job_kind": "phash", "cache_dir": "/tmp", "cache_id": "recheck-2612",
                   "resolver_url": "http://[::1/admin", "byte_budget": 1_000_000,
                   "timeout_seconds": 60, "playback_bytes_per_second": 1_000_000,
                   "idle_bytes_per_second": 1_000_000, "ml_frames_dir": "/tmp",
                   "ml_frame_width": 960, "ml_max_bytes": 1_000_000,
                   "ml_max_frames": 5, "ml_extra_samples": 1, "ml_keep_frames": False}
        result = _run(["-m", "resolver.phash_subprocess_entry"], stdin=json.dumps(payload))
        self.assertNotIn("Traceback", result.stderr)
        answer = json.loads(result.stdout)
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["error_code"], "resolver_url_invalid")
        self.assertFalse(answer["retryable"])


class B2RedirectTest(unittest.TestCase):
    """An address that only points elsewhere does not answer on this route."""

    def test_a_redirect_is_never_reachable(self):
        for status in (300, 301, 302, 303, 304, 307, 308):
            with self.subTest(status=status), _Server() as server:
                _Stub.status = status
                self.assertEqual(endpoint.probe(server.base), "resolver_route_missing")

    def test_a_redirect_is_not_followed_to_an_answer(self):
        # The stub redirects to its own healthy route; following it would still say
        # "reachable", which is what let a whole batch through on v0.8.20.
        with _Server() as server:
            _Stub.status, _Stub.redirect_to = 302, "/admin/health/ready"
            endpoint.probe(server.base)
            self.assertEqual(_Stub.seen, ["/admin/health/ready"])

    def test_the_answers_this_route_can_act_on(self):
        for status, expected in ((200, endpoint.REACHABLE), (204, endpoint.REACHABLE),
                                 (401, "resolver_denied"), (403, "resolver_denied"),
                                 (404, "resolver_route_missing"),
                                 (408, "resolver_timeout"), (503, "resolver_error")):
            with self.subTest(status=status), _Server() as server:
                _Stub.status = status
                self.assertEqual(endpoint.probe(server.base), expected)

    def test_nothing_answers_on_a_closed_loopback_port(self):
        self.assertEqual(endpoint.probe("http://127.0.0.1:1/admin"), "resolver_unreachable")

    def test_the_guard_and_the_child_agree_on_the_same_answer(self):
        # sync side: the batch gate. resolver side: the exception a dead route raises.
        # One status has to name one cause, or the two halves of a report disagree.
        import httpx
        for status, expected in ((302, "resolver_route_missing"), (403, "resolver_denied"),
                                 (404, "resolver_route_missing"), (500, "resolver_error")):
            with self.subTest(status=status), _Server() as server:
                _Stub.status = status
                answer = endpoint.probe(server.base)
                request = httpx.Request("GET", server.base)
                streamed = causes.from_exception(httpx.HTTPStatusError(
                    f"Resolver answered {status} for bytes 0-131071",
                    request=request, response=httpx.Response(status, request=request)))
                self.assertEqual(answer, streamed)
                self.assertEqual(answer, expected)
                self.assertEqual(causes.reason_for("generation_failed", answer),
                                 f"generation_failed:{expected}")
                self.assertIn(causes.reason_for("generation_failed", answer), face_only.REASONS)
                self.assertNotIn(str(server.httpd.server_address[1]), answer)


class B3RedactionTest(unittest.TestCase):
    """Fictitious credentials must not survive the free-text field."""

    SECRET = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.synthetic"

    def test_a_bare_authority_pair_is_redacted(self):
        out = causes.sanitize_detail("connect to user:pass@resolver:8090 failed")
        self.assertNotIn("user:pass@", out)
        self.assertIn("[credentials hidden]", out)

    def test_an_authentication_scheme_and_its_value_leave_together(self):
        for header in (f"Authorization: Bearer {self.SECRET}",
                       f"Authorization: Basic {self.SECRET}",
                       f"Proxy-Authorization: Digest {self.SECRET}",
                       f"Authorization={self.SECRET}",
                       f"x-api-key: {self.SECRET}",
                       f"token={self.SECRET}"):
            with self.subTest(header=header):
                self.assertNotIn(self.SECRET, causes.sanitize_detail(header))
                self.assertNotIn("Bearer", causes.sanitize_detail(
                    f"Authorization: Bearer {self.SECRET}"))

    def test_a_secret_inside_a_quoted_key_is_still_a_secret(self):
        # Closed by raport-final821-2612 (was residual R1 in raport-recheck-2612): the
        # classifier used to read only "word: value", so the dict/JSON spelling of a header
        # kept its value in the free-text field.
        for text in (f"headers={{'Authorization': 'Bearer {self.SECRET}'}}",
                     f'payload = {{"token": "{self.SECRET}"}}'):
            with self.subTest(text=text):
                self.assertNotIn(self.SECRET, causes.sanitize_detail(text))

    def test_an_ordinary_sentence_keeps_its_meaning(self):
        for text in ("ConnectTimeout: timed out after 30s",
                     "No module named 'stash_phash'",
                     "telegram:-100:1:7",
                     "failed for bob@corp.example",
                     "note: see reply@thread"):
            with self.subTest(text=text):
                self.assertEqual(causes.sanitize_detail(text), text)

    def test_the_report_never_carries_the_address_it_probed(self):
        for status in (302, 404, 500):
            with self.subTest(status=status), _Server() as server:
                from tools import face_only_analysis as tool
                _Stub.status = status
                os.environ["PHASH_RESOLVER_URL"] = server.base
                try:
                    reason, hint = tool._endpoint_guard()
                finally:
                    del os.environ["PHASH_RESOLVER_URL"]
                self.assertTrue(reason.startswith("generation_failed:"))
                self.assertIn(reason, face_only.REASONS)
                for leak in ("127.0.0.1", str(server.httpd.server_address[1]), "admin"):
                    self.assertNotIn(leak, hint)
                self.assertIn("nothing spent", hint)


class B4ClassificationTest(unittest.TestCase):
    """A timeout is an event and a JSON error is a payload problem."""

    def test_a_json_error_names_the_payload(self):
        for text in ("json.decoder.JSONDecodeError: Unterminated string starting at: "
                     "line 1 column 2 (char 1)",
                     "Expecting value: line 1 column 1 (char 0)"):
            with self.subTest(text=text):
                self.assertEqual(causes.from_stderr(text), "payload_invalid")

    def test_a_json_exception_classifies_through_the_chain(self):
        import json as _json
        try:
            _json.loads("{")
        except _json.JSONDecodeError as error:
            outer = RuntimeError("child produced no result")
            outer.__cause__ = error
            self.assertEqual(causes.from_exception(outer), "payload_invalid")

    def test_a_word_saying_timeout_is_not_a_timeout(self):
        for text in ("KeyError: 'timeout_seconds'",
                     "ValueError: invalid timeout configuration",
                     "reading settings {'timeout': 600, 'retries': 3}",
                     "timeout_seconds=0 rejected by the ceiling"):
            with self.subTest(text=text):
                self.assertNotEqual(causes.from_stderr(text), "resolver_timeout")

    def test_a_real_timeout_still_names_a_timeout(self):
        for text in ("httpx.ConnectTimeout: ",
                     "TimeoutError:",
                     "OSError: Connection timed out",
                     "read timeout",
                     "connection timeout: 30",
                     "deadline exceeded"):
            with self.subTest(text=text):
                self.assertEqual(causes.from_stderr(text), "resolver_timeout")

    def test_a_status_the_range_gateway_prints_is_known_on_both_paths(self):
        # Closed by raport-final821-2612 (was residual R2 in raport-recheck-2612): a child
        # that died with that traceback on stderr was classified from message markers
        # only, so the batch said `generation_failed` without a cause while the exception
        # path named the redirect.
        text = ("Traceback (most recent call last):\n"
                "RuntimeError: pHash range block 0-131071 failed after 3 attempt(s): "
                "RangeBlockError: Resolver answered 302 for bytes 0-131071")
        self.assertEqual(causes.from_stderr(text), "resolver_route_missing")
        self.assertEqual(causes.from_exception(RuntimeError(text)), "resolver_route_missing")

    def test_a_kill_by_the_memory_limit_is_recognised_from_the_exit_status(self):
        for code in (-9, 137, -11, 139):
            with self.subTest(code=code):
                self.assertEqual(causes.from_stderr("", returncode=code), "out_of_memory")
        self.assertEqual(causes.from_stderr("", returncode=1), causes.UNCLASSIFIED)


class B5VocabularyTest(unittest.TestCase):
    """Every reason a run can print has to be a reason a report explains."""

    CHILD_CODES = ("daily_transfer_budget_exhausted", "transfer_budget_unavailable",
                   "playback_deferred", "source_unavailable", "byte_budget_exhausted",
                   "timeout", "invalid_video", "generation_failed",
                   "resolver_url_invalid", "resolver_url_unsupported")

    def test_every_code_the_child_can_answer_with_is_documented(self):
        for code in self.CHILD_CODES:
            for cause in list(causes.CAUSES) + [None]:
                reason = causes.reason_for(code, cause)
                with self.subTest(code=code, cause=cause):
                    self.assertIn(reason, face_only.REASONS)

    def test_only_the_catch_all_code_takes_a_suffix(self):
        self.assertEqual(set(causes.SUFFIXABLE_CODES), {"generation_failed"})
        self.assertEqual(causes.reason_for("extraction_failed", "resolver_unreachable"),
                         "extraction_failed")
        self.assertNotIn("extraction_failed:resolver_unreachable", face_only.REASONS)

    def test_a_cause_the_child_invented_cannot_widen_the_vocabulary(self):
        self.assertEqual(causes.safe_cause("disk_on_fire"), causes.UNCLASSIFIED)
        self.assertEqual(causes.reason_for("generation_failed", "disk_on_fire"),
                         "generation_failed")

    def test_the_reason_the_parent_emits_is_documented_at_the_boundary(self):
        # Closed by raport-final821-2612 (was residual R4 in raport-recheck-2612): fix59
        # prints ``ledger_unattributed`` as the run's reason while the extraction branch
        # owned the vocabulary, so the merged tree printed a cause no reader was told
        # about. The token now lives in REASONS next to ``ledger_unwritten``; the privacy
        # guard still only looks for identifiers, so it stays "clean" by design.
        from tools import face_only_analysis as tool
        emitted = "ledger_unattributed"
        self.assertNotIn(emitted, tool.ERROR_REASONS)   # not a child code, a parent verdict
        self.assertIn(causes.reason_for(emitted, "resolver_timeout"), face_only.REASONS)
        self.assertEqual(face_only._privacy_verdict({"by_reason": {emitted: 1}}), "clean")


class B6ShapeTest(unittest.TestCase):
    """Port 0 is not a port, and a host that merely starts with 127. is not loopback."""

    def test_ports_outside_the_valid_range_are_refused(self):
        for value in ("http://host:0/admin", "http://host:00000/admin",
                      "http://host:65536/admin", "http://host:99999/admin"):
            with self.subTest(value=value):
                with self.assertRaises(endpoint.EndpointError) as caught:
                    endpoint.admin_base(value)
                self.assertEqual(caught.exception.reason, "resolver_url_invalid")

    def test_a_kept_port_is_the_configured_one(self):
        self.assertEqual(endpoint.admin_base("http://host:8090"), "http://host:8090/admin")
        self.assertEqual(endpoint.admin_base("http://host:/admin"), "http://host/admin")

    def test_shape_reports_only_how_the_address_is_reached(self):
        loopback = ("http://127.0.0.1:8090/admin", "http://127.42.0.1/admin",
                    "http://localhost:8090/admin", "http://[::1]:8090/admin")
        network = ("http://127.0.0.1.evil/admin", "http://resolver:8090/admin",
                   "http://[::2]/admin", "http://10.0.0.1/admin", "http://0.0.0.0/admin",
                   "http://127.example.com/admin", "")
        for value in loopback:
            with self.subTest(value=value):
                self.assertEqual(endpoint.shape(value), endpoint.LOOPBACK)
        for value in network:
            with self.subTest(value=value):
                self.assertEqual(endpoint.shape(value), endpoint.NETWORK)


class SyncSideAddressTest(unittest.TestCase):
    """sync/video_visual.py asks for its own container's address, and a bad one is a
    configuration answer that carries a documented reason token."""

    def _frames(self):
        from unittest.mock import patch
        from sync import video_visual
        with patch("sync.video_fingerprints.telegram_frame_samples",
                   lambda *a, **k: [b""] * len(a[1])) as fake:
            return video_visual, fake

    def test_the_sync_stack_address_is_used_and_loopback_never_is(self):
        video_visual, _ = self._frames()
        seen: dict = {}

        def capture(video_id, times, **kwargs):
            seen.update(kwargs)
            return [b""] * len(times)

        from unittest.mock import patch
        with patch("sync.video_fingerprints.telegram_frame_samples", capture):
            with patch.dict(os.environ, {"RESOLVER_API_URL": "http://resolver:8090",
                                         "PHASH_RESOLVER_URL": ""}, clear=True):
                video_visual._extract_telegram_frames("synthetic:film:1", [1.0], "c", 1_000_000, "/tmp")
            self.assertEqual(seen["resolver_url"], "http://resolver:8090/admin")
            with patch.dict(os.environ, {}, clear=True):
                video_visual._extract_telegram_frames("synthetic:film:2", [1.0], "c", 1_000_000, "/tmp")
            self.assertEqual(seen["resolver_url"], "http://127.0.0.1:8090/admin")

    def test_a_bad_address_raises_the_error_that_carries_a_documented_reason(self):
        video_visual, _ = self._frames()
        from unittest.mock import patch
        with patch.dict(os.environ, {"PHASH_RESOLVER_URL": "http://[::1/admin"}, clear=True):
            with self.assertRaises(endpoint.EndpointError) as caught:
                video_visual._extract_telegram_frames("synthetic:film:1", [1.0], "c", 1_000_000, "/tmp")
        self.assertIn(caught.exception.reason, face_only.REASONS)

    def test_a_visual_comparison_escapes_with_the_same_misconfiguration(self):
        # compare_pair() is what resolver/video_visual_worker.py runs, and its failure
        # handler files ``type(exc).__name__`` as the job error code. The reason token the
        # extraction path uses is already on the exception, so the two halves of the code
        # base can name one mistake the same way (raport-recheck-2612 finding 3).
        from unittest.mock import patch
        from sync import video_visual
        with patch.dict(os.environ, {"PHASH_RESOLVER_URL": "http://[::1/admin"}, clear=True):
            with self.assertRaises(endpoint.EndpointError) as caught:
                video_visual.compare_pair("synthetic:film:1", "synthetic:film:2", 600.0, 600.0)
        self.assertEqual(caught.exception.reason, "resolver_url_invalid")
        self.assertTrue(isinstance(caught.exception, ValueError))


if __name__ == "__main__":
    unittest.main()
