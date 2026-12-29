"""Regression for the four residuals closed while integrating candidate v0.8.21.

``raport-recheck-2612`` confirmed the extraction repair and left four remarks; this file
pins the state after ``raport-final821-2612`` closed them:

R1  ``sanitize_detail`` read ``word: value`` only, so the dict/JSON spelling of a header
    kept its token in the free-text field, and a quoted ``Bearer aaaa bbbb`` lost one word.
R2  ``from_stderr`` knew the message markers but not the statuses ``from_exception`` reads,
    so a child that died with "Resolver answered 302" on stderr reported a bare cause.
R3  The visual queue filed ``type(exc).__name__`` for an unusable resolver address and
    retried it; the extraction route files the reason token with no retry.
R4  ``ledger_unattributed`` is printed by the fix59 branch and was registered only as a
    safe report field, not as an explained reason, once the three branches were merged.

No database, no network, no media: the shapes under test are strings and one handler.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import ANY, patch

import common.face_only_analysis as face_only
from common import extraction_causes as causes
from common import phash_endpoint as endpoint
from common.phash_endpoint import EndpointError

SECRET = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.synthetic"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class R1QuotedSecretTest(unittest.TestCase):
    """A secret quoted as a key or as a value is still the secret."""

    def test_a_dumped_mapping_loses_the_value_of_a_secret_key(self):
        for text in (f"headers={{'Authorization': 'Bearer {SECRET}'}}",
                     f'payload = {{"token": "{SECRET}"}}',
                     '{"api_key": "AKIAILOPSEQUCRET12"}',
                     f"config={{'password': '{SECRET}'}}",
                     f'set the secret = "{SECRET}"'):
            with self.subTest(text=text[:38]):
                detail = causes.sanitize_detail(text)
                self.assertNotIn(SECRET, detail)
                self.assertNotIn("AKIAILOPSEQUCRET12", detail)
                self.assertIn("[hidden]", detail)
                self.assertTrue(detail.strip())

    def test_a_quoted_scheme_value_leaves_in_one_piece(self):
        # The old pass ate `"Bearer` and printed the rest of the token behind it.
        for text in (f'Authorization: "Bearer {SECRET}" was rejected',
                     f"Authorization: 'Basic {SECRET}' was rejected",
                     'Authorization: "Bearer aaaa bbbb cccc" rejected'):
            with self.subTest(text=text[:38]):
                detail = causes.sanitize_detail(text)
                self.assertNotIn("aaaa", detail)
                self.assertNotIn("bbbb", detail)
                self.assertNotIn("cccc", detail)
                self.assertNotIn(SECRET, detail)
                self.assertIn("rejected", detail)

    def test_an_ordinary_sentence_is_still_not_redacted(self):
        for text in ("ConnectTimeout: timed out after 30s",
                     "No module named 'stash_phash'",
                     "telegram:-100:1:7",
                     "failed for bob@corp.example",
                     "note: see reply@thread",
                     "attempt 3:timed out@resolver",
                     "the worker budget is 4 tokens per film"):
            with self.subTest(text=text):
                self.assertEqual(causes.sanitize_detail(text), text)

    def test_redaction_is_stable_when_applied_twice(self):
        for text in (f"headers={{'Authorization': 'Bearer {SECRET}'}}",
                     'Authorization: "Bearer aaaa bbbb" rejected',
                     "ConnectError: could not reach http://admin:secret@resolver:8090/x "
                     "from /data/cache/phash-ranges/job with password=hunter2"):
            with self.subTest(text=text[:38]):
                once = causes.sanitize_detail(text)
                self.assertEqual(once, causes.sanitize_detail(once))


class R2StderrStatusTest(unittest.TestCase):
    """The gate's own sentence is readable on the road the child died on."""

    @staticmethod
    def _gateway_text(status: int) -> str:
        return ("Traceback (most recent call last):\n"
                "RuntimeError: pHash range block 0-131071 failed after 3 attempt(s): "
                f"RangeBlockError: Resolver answered {status} for bytes 0-131071")

    def test_a_gate_status_classifies_the_same_on_both_paths(self):
        for status in (301, 302, 303, 304, 307, 401, 403, 404, 405, 408, 500, 501, 503):
            text = self._gateway_text(status)
            with self.subTest(status=status):
                from_stderr = causes.from_stderr(text, returncode=1)
                from_exception = causes.from_exception(RuntimeError(text))
                self.assertEqual(from_stderr, from_exception)
                self.assertEqual(from_stderr, causes.from_status(status))
                self.assertIn(causes.reason_for("generation_failed", from_stderr),
                              face_only.REASONS)

    def test_a_named_status_in_a_dumped_mapping_is_a_answer_too(self):
        for text, expected in (("RuntimeError: fetch failed, status=503", "resolver_error"),
                               ("RangeBlockError: http 404 for bytes 0-131071",
                                "resolver_route_missing"),
                               ("gateway replied with status code 401", "resolver_denied")):
            with self.subTest(text=text):
                self.assertEqual(causes.from_stderr(text, returncode=1), expected)

    def test_a_message_marker_still_beats_the_exit_status(self):
        self.assertEqual(
            causes.from_stderr("ModuleNotFoundError: No module named 'stash_phash'",
                               returncode=137), "dependency_missing")
        self.assertEqual(causes.from_stderr(self._gateway_text(302), returncode=137),
                         "resolver_route_missing")

    def test_no_status_means_no_invented_cause(self):
        for text in ("payload was {'timeout': 600, 'byte_budget': 4}",
                     "KeyError: 'status_code'",
                     "ValueError: invalid timeout configuration",
                     ""):
            with self.subTest(text=text[:30]):
                self.assertEqual(causes.from_stderr(text, returncode=1), causes.UNCLASSIFIED)


class R3VisualRefusalTest(unittest.TestCase):
    """The visual queue names an address mistake the way the extraction route does."""

    @staticmethod
    def _claimed(kind: str = "verify_pair") -> dict:
        return {"id": "synthetic:visual:1", "kind": kind, "lease_token": "lease-1"}

    def _run(self, failure: BaseException):
        from resolver import video_visual_worker as worker

        with patch.object(worker, "heartbeat", return_value=True), \
             patch.object(worker, "DB_URL", "synthetic://db"), \
             patch.object(worker, "_comparison", side_effect=failure), \
             patch.object(worker, "finish_failure") as finish:
            worker._process_claimed_job(self._claimed())
        return finish

    def test_an_unusable_address_is_filed_as_its_reason_and_never_retried(self):
        finish = self._run(EndpointError("resolver_url_invalid"))
        finish.assert_called_once_with("synthetic://db", self._claimed(),
                                       "resolver_url_invalid", retryable=False,
                                       error_detail=ANY)

    def test_the_refusal_token_is_explained_in_the_vocabulary(self):
        for reason in ("resolver_url_invalid", "resolver_url_unsupported"):
            with patch.object(endpoint, "admin_base", side_effect=EndpointError(reason)):
                self.assertIn(reason, face_only.REASONS)

    def test_any_other_failure_keeps_its_type_and_its_retry(self):
        finish = self._run(RuntimeError("the sheet could not be built"))
        # An unrecognised reason is filed under its type and retried, but the sentence
        # that came with it is kept: the code says what kind failed, the detail says which.
        finish.assert_called_once_with(
            "synthetic://db", self._claimed(), "RuntimeError", retryable=True,
            error_detail="RuntimeError: the sheet could not be built", retry_seconds=None)


class R4VocabularyBoundaryTest(unittest.TestCase):
    """Nothing the merged tree prints may leave the explained vocabulary."""

    def test_the_ledger_verdicts_are_explained_side_by_side(self):
        for reason in ("ledger_unwritten", "ledger_unattributed"):
            with self.subTest(reason=reason):
                self.assertIn(reason, face_only.REASONS)
                self.assertTrue(face_only.REASONS[reason].strip())
                self.assertIn(reason, face_only._SAFE_KEYS)

    def test_the_printed_ledger_verdict_is_the_registered_one(self):
        from tools import face_only_analysis as tool

        path = os.path.join(REPO_ROOT, "tools", "face_only_analysis.py")
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn('output["reason"] = "ledger_unwritten" if lost else '
                      '"ledger_unattributed"', source)
        for reason in ("ledger_unwritten", "ledger_unattributed"):
            self.assertIn(causes.reason_for(reason, "resolver_timeout"), face_only.REASONS)
        self.assertTrue(tool.ERROR_REASONS)

    def test_every_code_the_child_can_answer_with_stays_documented(self):
        from resolver import phash_subprocess_entry as child

        codes = {code for _type, code, _retry in child._FAILURES} | {"generation_failed"}
        codes |= {err.reason for err in self._endpoint_refusals()}
        for code in sorted(codes):
            for cause in list(causes.CAUSES) + [None]:
                reason = causes.reason_for(code, cause)
                with self.subTest(code=code, cause=cause):
                    self.assertIn(reason, face_only.REASONS)

    @staticmethod
    def _endpoint_refusals() -> list[EndpointError]:
        refusals = []
        for bad in ("http://[::1/admin", "http://host:0/admin", "ftp://host/admin",
                    "http://exa mple/admin", "http:///admin"):
            try:
                endpoint.admin_base(bad)
            except EndpointError as exc:
                refusals.append(exc)
        return refusals

    def test_a_reason_from_a_quoted_failure_carries_no_secret(self):
        detail = causes.sanitize_detail(
            f"RangeBlockError: headers={{'Authorization': 'Bearer {SECRET}'}} answered 503")
        self.assertNotIn(SECRET, detail)
        self.assertIn(causes.reason_for("generation_failed",
                                        causes.from_stderr(detail)), face_only.REASONS)


if __name__ == "__main__":
    unittest.main()
