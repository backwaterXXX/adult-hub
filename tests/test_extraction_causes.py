"""The extraction cause vocabulary: closed, classified, and never the raw text.

Nineteen films failed identically on the night of v0.8.20 and the batch could only
say ``generation_failed`` (``docs/local/raport-night-release-0820.md`` section 4.9),
because the diagnostics lived in text the report was not allowed to carry. These tests
pin both halves of the rule: a known failure gains a cause, and nothing that was said
to the child can come back out through the cause.

No database, no resolver, no transfer.
"""

from __future__ import annotations

import socket
import unittest

import httpx

import common.face_only_analysis as face_only
from common import extraction_causes as causes


def _wrapped(inner: BaseException, message: str) -> RuntimeError:
    """The shape ``FingerprintBudget`` uses: a retry summary that keeps the real error."""
    try:
        raise inner
    except BaseException as exc:
        outer = RuntimeError(message)
        outer.__cause__ = exc
        return outer


class FromExceptionTest(unittest.TestCase):
    def test_a_refused_connection_is_named_as_unreachable(self):
        error = httpx.ConnectError("[Errno 111] Error connecting to http://127.0.0.1:8090 ...")
        self.assertEqual(causes.from_exception(error), "resolver_unreachable")

    def test_a_name_that_does_not_resolve_is_named_apart(self):
        self.assertEqual(causes.from_exception(socket.gaierror("Name or service not known")),
                         "resolver_unresolvable")

    def test_a_timeout_survives_being_wrapped_in_a_summary(self):
        wrapped = _wrapped(httpx.ConnectTimeout("timed out"),
                           "pHash range block 0-131071 failed after 3 attempt(s)")
        self.assertEqual(causes.from_exception(wrapped), "resolver_timeout")

    def test_a_missing_module_is_a_dependency_gap_not_a_film_problem(self):
        self.assertEqual(causes.from_exception(ModuleNotFoundError("stash_phash")),
                         "dependency_missing")

    def test_a_missing_decoder_is_named(self):
        self.assertEqual(causes.from_exception(RuntimeError("ffmpeg is required for pHash")),
                         "ffmpeg_missing")

    def test_an_http_status_on_the_response_is_classified(self):
        request = httpx.Request("GET", "http://resolver:8090/admin/play/x/stream")
        response = httpx.Response(403, request=request)
        error = httpx.HTTPStatusError("denied", request=request, response=response)
        self.assertEqual(causes.from_exception(error), "resolver_denied")

    def test_the_status_the_range_gateway_prints_is_classified(self):
        for status, expected in (("401", "resolver_denied"), ("404", "resolver_route_missing"),
                                 ("405", "resolver_route_missing"), ("500", "resolver_error"),
                                 ("408", "resolver_timeout")):
            with self.subTest(status=status):
                error = RuntimeError(f"Resolver answered {status} for bytes 0-131071")
                self.assertEqual(causes.from_exception(error), expected)

    def test_an_unrelated_failure_stays_unclassified(self):
        self.assertEqual(causes.from_exception(ValueError("corrupt mp4")), causes.UNCLASSIFIED)
        self.assertEqual(causes.from_exception(None), causes.UNCLASSIFIED)

    def test_a_self_referencing_chain_does_not_loop(self):
        error = RuntimeError("nothing recognised")
        error.__cause__ = error
        self.assertEqual(causes.from_exception(error), causes.UNCLASSIFIED)

    def test_an_ip_in_a_message_is_not_read_as_a_status(self):
        error = httpx.ConnectError("Error connecting to http://172.18.0.4:8090/admin")
        self.assertEqual(causes.from_exception(error), "resolver_unreachable")


class FromChildOutputTest(unittest.TestCase):
    def test_stderr_marks_are_classified_and_the_text_is_left_behind(self):
        cases = {
            "Traceback...\nhttpx.ConnectError: [Errno 111] Connection refused":
                "resolver_unreachable",
            "OSError: [Errno -2] Name or service not known": "resolver_unresolvable",
            "ModuleNotFoundError: No module named 'stash_phash'": "dependency_missing",
            "MemoryError: unable to allocate 512 MiB": "out_of_memory",
        }
        for text, expected in cases.items():
            with self.subTest(text=text[:30]):
                answer = causes.from_stderr(text, returncode=1)
                self.assertEqual(answer, expected)
                self.assertNotIn("Traceback", answer)

    def test_a_child_that_could_not_read_its_payload_is_named_as_such(self):
        # The marker used to read "jsondecodererror", so the exception this route actually
        # raises - ``json.decoder.JSONDecodeError`` - fell through to ``unknown``.
        cases = (
            "Traceback (most recent call last):\njson.decoder.JSONDecodeError: "
            "Unterminated string starting at: line 1 column 2 (char 1)",
            "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
        )
        for text in cases:
            with self.subTest(text=text[-40:]):
                self.assertEqual(causes.from_stderr(text, returncode=1), "payload_invalid")
        try:
            import json as _json
            _json.loads("{")
        except ValueError as exc:
            self.assertEqual(causes.from_exception(exc), "payload_invalid")

    def test_a_word_containing_timeout_is_not_a_timeout(self):
        # A bare "timeout" marker turned a configuration mistake into a network one, and
        # an operator then went looking for a resolver that never stopped answering.
        cases = {
            "KeyError: 'timeout_seconds'": causes.UNCLASSIFIED,
            "ValueError: invalid timeout configuration": causes.UNCLASSIFIED,
            "AttributeError: 'Settings' object has no attribute 'timeout_seconds'":
                causes.UNCLASSIFIED,
            "TimeoutError: the read operation timed out": "resolver_timeout",
            "httpx.ReadTimeout: read timeout after 30s": "resolver_timeout",
            "Request failed: connection timeout": "resolver_timeout",
            "deadline exceeded while waiting for the resolver": "resolver_timeout",
            "asyncio.TimeoutError": "resolver_timeout",
            # A traceback can name the exception and carry no message at all.
            "Traceback (most recent call last):\nhttpx.ConnectTimeout: ": "resolver_timeout",
            "Traceback (most recent call last):\nTimeoutError:": "resolver_timeout",
            "payload was {'timeout': 600, 'byte_budget': 4}": causes.UNCLASSIFIED,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(causes.from_stderr(text, returncode=1), expected)
        self.assertEqual(causes.from_exception(ValueError("invalid timeout configuration")),
                         causes.UNCLASSIFIED)
        self.assertEqual(causes.from_exception(httpx.TimeoutException("")), "resolver_timeout")
        self.assertEqual(causes.from_exception(TimeoutError()), "resolver_timeout")

    def test_a_child_killed_for_memory_is_recognised_by_its_status(self):
        self.assertEqual(causes.from_stderr("", returncode=137), "out_of_memory")
        self.assertEqual(causes.from_stderr("", returncode=-9), "out_of_memory")

    def test_a_child_that_died_silently_is_reported_as_having_died(self):
        self.assertEqual(causes.from_stdout("   "), "process_died")

    def test_a_child_that_printed_something_unusable_is_reported_as_unreadable(self):
        self.assertEqual(causes.from_stdout("WARNING: something\nnot json"), "output_unreadable")


class ReasonTest(unittest.TestCase):
    def test_a_known_cause_joins_the_code_it_belongs_to(self):
        self.assertEqual(causes.reason_for("generation_failed", "resolver_unreachable"),
                         "generation_failed:resolver_unreachable")

    def test_an_unknown_cause_leaves_the_documented_reason_alone(self):
        # A driver that greps for ``generation_failed`` must keep matching it.
        self.assertEqual(causes.reason_for("generation_failed", "unknown"), "generation_failed")
        self.assertEqual(causes.reason_for("generation_failed", None), "generation_failed")
        self.assertEqual(causes.reason_for("generation_failed", "telegram:-100:1:7"),
                         "generation_failed")

    def test_a_specific_reason_keeps_its_own_name(self):
        for code in ("playback_deferred", "timeout", "daily_transfer_budget_exhausted"):
            with self.subTest(code=code):
                self.assertEqual(causes.reason_for(code, "resolver_unreachable"), code)

    def test_a_missing_code_falls_back_to_the_generic_extraction_failure(self):
        self.assertEqual(causes.reason_for("", "resolver_unreachable"), "extraction_failed")

    def test_only_documented_codes_take_a_suffix(self):
        # ``extraction_failed`` is the reason for a failure that carried no reason, so a
        # suffixed form of it would be an undocumented key in a batch summary.
        for code in ("extraction_failed", "timeout", "playback_deferred", "invalid_video",
                     "resolver_url_invalid"):
            with self.subTest(code=code):
                self.assertEqual(causes.reason_for(code, "resolver_unreachable"), code)

    def test_every_reason_the_route_can_print_is_documented(self):
        # Every code that may be suffixed, not only the one path that was common when
        # these tests were written (raport-extract-task-2612 B5).
        for code in sorted(causes.SUFFIXABLE_CODES):
            for cause in causes.CAUSES:
                reason = causes.reason_for(code, cause)
                with self.subTest(reason=reason):
                    self.assertIn(reason, face_only.REASONS)
                    self.assertTrue(face_only.REASONS[reason].strip())

    def test_a_redirect_answer_is_a_route_that_is_not_there(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.assertEqual(causes.from_status(status), "resolver_route_missing")
        self.assertEqual(causes.from_exception(RuntimeError("Resolver answered 302 for "
                                                            "bytes 0-131071")),
                         "resolver_route_missing")

    def test_the_vocabulary_is_explained_and_contains_no_free_text(self):
        self.assertEqual(len(set(causes.CAUSES.values())), len(causes.CAUSES))
        for cause, text in causes.CAUSES.items():
            self.assertTrue(text.strip(), cause)
            self.assertNotIn("/", cause)
            self.assertEqual(cause, cause.lower())

    def test_a_cause_from_a_broken_child_cannot_widen_the_vocabulary(self):
        for value in ("", None, "resolver:", "GENERATION_FAILED", 7,
                      "telegram:-100:1:2"):
            with self.subTest(value=value):
                self.assertIn(causes.safe_cause(value), set(causes.CAUSES))


class SanitizeDetailTest(unittest.TestCase):
    def test_urls_paths_and_secrets_are_dropped_but_the_sentence_survives(self):
        raw = ("ConnectError: could not reach http://admin:secret@resolver:8090/admin/play/"
               "telegram:-100:1:7/stream?token=abc from /data/cache/phash-ranges/job "
               "with password=hunter2")
        detail = causes.sanitize_detail(raw)
        for leak in ("secret@resolver", "token=abc", "hunter2", "/data/cache",
                     "http://resolver"):
            with self.subTest(leak=leak):
                self.assertNotIn(leak, detail)
        self.assertIn("could not reach", detail)

    def test_a_bare_credential_pair_and_an_authorization_header_are_dropped(self):
        # A child that logs the address it failed on writes it the way an operator typed
        # it, scheme or no scheme, and a header value is two tokens: redacting only the
        # word "Bearer" printed the token itself (raport-extract-task-2612 B3).
        cases = {
            "ConnectError: user:pass@resolver:8090 refused": ("user:pass@", "pass@"),
            "retrying admin:hunter2@resolver-standby:8090 later": ("hunter2",),
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIs.secret.value": ("eyJhbGciOi", "secret.value"),
            "Authorization: Basic dXNlcjpwYXNzd29yZA==": ("dXNlcjpwYXNzd29yZA",),
            "x-api-key:  AKIAILOPSEQUCRET12": ("AKIAILOPSEQUCRET12",),
            "rejected with token=abc123def": ("abc123def",),
        }
        for raw, secrets in cases.items():
            with self.subTest(raw=raw[:32]):
                detail = causes.sanitize_detail(raw)
                for secret in secrets:
                    self.assertNotIn(secret, detail)
                self.assertTrue(detail.strip())
        # The pair has to look like a credential: an address someone writes in a sentence
        # stays readable, or the diagnostic stops being one.
        for readable in ("mail from bob@corp.example arrived",
                         "note: see reply@thread for the outcome",
                         "attempt 3:timed out@resolver"):
            with self.subTest(readable=readable):
                self.assertEqual(causes.sanitize_detail(readable), readable)

    def test_control_characters_and_length_are_bound(self):
        detail = causes.sanitize_detail("line\x00one\n" + "x" * 5000)
        self.assertNotIn("\x00", detail)
        self.assertLessEqual(len(detail), 2000)


if __name__ == "__main__":
    unittest.main()
