"""Availability probe classes from the 28.12 night report (unknown 3 -> 109).

All 109 inconclusive checks were resolver answers reading "Telegram message not
found for ref", so the register must name that class and must never hide material
or treat it as a strike.
"""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from sync.dead_streams import (
    RESOLVER_DEAD_MARKERS,
    _outcome_from_proxy_mode,
    _outcome_from_redirect_mode,
    classify_inconclusive_probe,
)
from sync.duplicate_job_metadata import (
    _availability_sweep,
    _probe_availability_outcome,
    _store_availability_status,
    availability_evidence,
)

REF_BODY = b'{"detail":"Telegram message not found for ref \'-1001188200|91\'"}'


class RecordingConn:
    """Stand-in that records statements instead of talking to PostgreSQL."""

    def __init__(self, rows=()):
        self.statements = []
        self.rows = list(rows)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return MagicMock(fetchall=lambda: self.rows)


class ServiceStub:
    resolver_api_url = "http://resolver:8080"
    probe_stream_detailed = None
    probe_stream = None

    def __init__(self, detailed=None, plain=None):
        if detailed is not None:
            self.probe_stream_detailed = lambda _video_id: detailed
        if plain is not None:
            self.probe_stream = lambda _video_id: plain


class ProxyOutcomeTests(unittest.TestCase):
    def test_ref_lookup_404_is_inconclusive_not_a_strike(self):
        self.assertEqual(_outcome_from_proxy_mode(404, REF_BODY), "unknown:ref_unresolved")

    def test_ref_lookup_behind_502_wrapper_is_not_a_strike(self):
        body = b"Telegram download failed: Telegram message not found for ref 'x|1'"
        self.assertEqual(_outcome_from_proxy_mode(502, body), "unknown:ref_unresolved")
        self.assertEqual(
            _outcome_from_redirect_mode(ServiceStub(), 502, None, body), "unknown:ref_unresolved")

    def test_bare_not_found_no_longer_proves_death(self):
        self.assertNotIn("not found", RESOLVER_DEAD_MARKERS)
        self.assertEqual(_outcome_from_proxy_mode(502, b"not found"), "transient_error")

    def test_genuine_dead_marker_still_proves_death(self):
        self.assertEqual(_outcome_from_proxy_mode(502, b"Freshly resolved URL is dead"), "unavailable")

    def test_transient_statuses_are_unchanged(self):
        for status in (425, 429, 503):
            self.assertEqual(_outcome_from_proxy_mode(status, b"deferred"), "transient_error")

    def test_served_bytes_stay_available(self):
        self.assertEqual(_outcome_from_proxy_mode(206, b"\x00\x00\x00\x18ftypmp42"), "available")

    def test_inconclusive_classes_are_named(self):
        self.assertEqual(classify_inconclusive_probe(404, b"{}"), "unknown:not_reported")
        self.assertEqual(classify_inconclusive_probe(206, b"\x1aE\xdf\xa3"), "unknown:unrecognised_first_chunk")


class RegisterTests(unittest.TestCase):
    def test_unknown_keeps_previous_meaning_and_names_the_class(self):
        self.assertEqual(
            availability_evidence("unknown"),
            "The playback probe was inconclusive; no availability change was made.")
        self.assertIn("(ref_unresolved)", availability_evidence("unknown", reason="ref_unresolved"))
        self.assertEqual(
            availability_evidence("unknown", metadata_only=True, reason="ref_unresolved"),
            "Telegram message-check was inconclusive; no availability change was made.")

    def test_probe_outcome_carries_the_reason(self):
        self.assertEqual(_probe_availability_outcome(ServiceStub(detailed="unknown:ref_unresolved"), "telegram:x"),
                         ("unknown", "ref_unresolved"))
        self.assertEqual(_probe_availability_outcome(ServiceStub(detailed="available"), "telegram:x"),
                         ("available", None))
        self.assertEqual(_probe_availability_outcome(ServiceStub(detailed="unexpected"), "telegram:x"),
                         ("unknown", None))
        self.assertEqual(_probe_availability_outcome(ServiceStub(plain=True), "telegram:x"), ("available", None))

    def test_inconclusive_never_hides_or_deactivates(self):
        conn = RecordingConn()
        with patch("sync.duplicate_jobs.time") as clock:
            clock.time.return_value = 1_760_000_000
            _store_availability_status(conn, "job-1", "telegram:-1001188200|91", "unknown",
                                       reason="ref_unresolved")
        sqls = [sql for sql, _params in conn.statements]
        self.assertEqual(len(sqls), 1)
        self.assertIn("INSERT INTO video_availability_checks", sqls[0])
        self.assertIn("ref_unresolved", conn.statements[0][1][4])
        self.assertFalse([s for s in sqls if "UPDATE videos" in s or "dead_streams" in s or "is_active=0" in s])

    def test_sweep_records_one_named_row_per_item(self):
        conn = RecordingConn(rows=[("telegram:-1|1",), ("telegram:-2|2",)])
        services = ServiceStub(detailed="unknown:ref_unresolved")
        with patch("sync.duplicate_jobs._record_job_progress"), \
                patch("sync.duplicate_jobs.time") as clock:
            clock.time.return_value = 1_760_000_000
            result = _availability_sweep(conn, "job-2", {"limit": 2}, services)
        self.assertEqual(result["counts"]["unknown"], 2)
        inserts = [params for sql, params in conn.statements if "INSERT INTO video_availability_checks" in sql]
        self.assertEqual(len(inserts), 2)
        self.assertTrue(all("(ref_unresolved)" in params[4] for params in inserts))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
