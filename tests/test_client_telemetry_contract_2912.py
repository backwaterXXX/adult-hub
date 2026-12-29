"""Contract: a released client that measured nothing must not read back as zero.

Covers the two additive Stage 4 fields that every shipped player leaves out
because it cannot observe them:

* ``error_category`` - web 0.2.13 sends the key with an explicit ``null``
  (``static/player.js:833``), TV 0.1.127 and Desktop 0.2.104 omit it entirely
  (``@EncodeDefault(NEVER)`` / ``skip_serializing_if = "Option::is_none"``).
* ``post_cancel_bytes`` - no released client has the field in its report struct
  at all, so the column is NULL for every real session.

The write side already keeps that honest, and this module pins it so a future
"just default it to 0" change has to argue with a test. The read side is the
other half: an all-NULL window used to aggregate to ``0`` byte(s), which the
admin panel renders as a measured "0 B" post-cancel transfer.

Payloads here are fictional; the PostgreSQL cases need an isolated
``TEST_DATABASE_URL`` and never touch production data.
"""

from __future__ import annotations

import unittest

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

from resolver.desktop_api import BoundedValidationError, _validate_playback_quality_payload
from resolver.playback_session_diagnostics import read_playback_sessions
from resolver.usage_stats import record_playback_quality_event

# A complete v2 counter set, so no assertion below is about an unrelated field.
MEASURED = {
    "started": True,
    "metrics_version": 2,
    "first_frame_ms": 320,
    "rebuffer_count": 0,
    "rebuffer_duration_ms": 0,
    "seek_resume_count": 1,
    "seek_resume_avg_ms": 190,
    "seek_instant_count": 2,
    "dropped_frames": 0,
    "retry_count": 0,
    "playback_duration_ms": 3_600_000,
    "bitrate_bps": 3_000_000,
}

#: Exactly the three shapes the released players put on the wire for a clean session.
RELEASED_CLEAN_REPORTS = {
    # player.js builds the key unconditionally, so a clean session carries JSON null.
    "web-0.2.13": {"session_id": "aa000000-0000-4000-8000-0000000000a1",
                   "client_platform": "web", **MEASURED, "error_category": None},
    # AdultHubDto.PlaybackQualityReportV2Dto: errorCategory stays null -> key absent.
    "tv-0.1.127": {"session_id": "aa000000-0000-4000-8000-0000000000b2",
                   "client_platform": "android_tv", **MEASURED},
    # quality.rs: error_category is Option::None -> serde skips the key.
    "desktop-0.2.104": {"session_id": "aa000000-0000-4000-8000-0000000000c3",
                        "client_platform": "desktop", **MEASURED},
}


class ReleasedPayloadsStayUnmeasured(unittest.TestCase):
    """The wire contract: absent and null are "not measured", never a value."""

    def test_clean_reports_carry_neither_field(self):
        for client, payload in RELEASED_CLEAN_REPORTS.items():
            with self.subTest(client=client):
                _session_id, metrics = _validate_playback_quality_payload(payload)
                self.assertNotIn("error_category", metrics)
                self.assertNotIn("post_cancel_bytes", metrics)

    def test_a_reported_none_is_a_distinct_answer(self):
        """``error_category: "none"`` means the player looked and found no error."""
        payload = {**RELEASED_CLEAN_REPORTS["web-0.2.13"], "error_category": "none",
                   "post_cancel_bytes": 0}
        _session_id, metrics = _validate_playback_quality_payload(payload)
        self.assertEqual(metrics["error_category"], "none")
        self.assertEqual(metrics["post_cancel_bytes"], 0)

    def test_a_zero_cannot_masquerade_as_a_category(self):
        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload(
                {**RELEASED_CLEAN_REPORTS["tv-0.1.127"], "error_category": 0})

    def test_a_fabricated_post_cancel_is_rejected_not_clamped(self):
        for bad in (-1, True, "262144", 10_000_000_001):
            with self.subTest(value=bad), self.assertRaises(BoundedValidationError):
                _validate_playback_quality_payload(
                    {**RELEASED_CLEAN_REPORTS["web-0.2.13"], "post_cancel_bytes": bad})


@unittest.skipUnless(pg_helper.TEST_URL, "TEST_DATABASE_URL is not configured")
class UnmeasuredDoesNotReadBackAsZero(pg_helper.PgTestCase):
    """Storage and the admin read path keep "no data" apart from "zero"."""

    def _record(self, session_key: str, **overrides) -> None:
        payload = {**RELEASED_CLEAN_REPORTS[session_key], **overrides}
        session_id, metrics = _validate_playback_quality_payload(payload)
        with self.conn:
            record_playback_quality_event(
                self.conn,
                session_id=session_id,
                device_id=f"contract-{session_id[-4:]}",
                client_ip="10.0.0.1",
                user_agent=f"fictional/{payload['client_platform']}",
                **metrics,
            )

    def _columns(self, session_id: str):
        return self.conn.execute(
            "SELECT error_category, post_cancel_bytes FROM resolver_playback_quality_events "
            "WHERE session_id = %s", (session_id,)
        ).fetchone()

    def test_the_columns_keep_null_apart_from_zero(self):
        self._record("web-0.2.13")
        self._record("tv-0.1.127", error_category="none", post_cancel_bytes=0)
        unmeasured = self._columns(RELEASED_CLEAN_REPORTS["web-0.2.13"]["session_id"])
        measured = self._columns(RELEASED_CLEAN_REPORTS["tv-0.1.127"]["session_id"])
        self.assertEqual(unmeasured, (None, None))
        self.assertEqual(measured, ("none", 0))

    def test_a_fleet_that_never_measured_reports_no_number(self):
        for key in RELEASED_CLEAN_REPORTS:
            self._record(key)
        payload = read_playback_sessions(self.conn, limit=10)
        self.assertEqual(payload["total"], 3)
        self.assertEqual(
            [s["post_cancel_bytes"] for s in payload["sessions"]], [None, None, None])
        self.assertIsNone(payload["summary"]["post_cancel_bytes"],
                          "no measurement must not surface as a 0 B transfer")

    def test_an_explicit_zero_fleet_still_reports_zero(self):
        for key in RELEASED_CLEAN_REPORTS:
            self._record(key, error_category="none", post_cancel_bytes=0)
        summary = read_playback_sessions(self.conn, limit=10)["summary"]
        self.assertEqual(summary["post_cancel_bytes"], 0)

    def test_a_mixed_fleet_sums_only_the_measured_sessions(self):
        self._record("web-0.2.13")
        self._record("tv-0.1.127", post_cancel_bytes=131_072)
        self._record("desktop-0.2.104", post_cancel_bytes=65_536)
        summary = read_playback_sessions(self.conn, limit=10)["summary"]
        self.assertEqual(summary["post_cancel_bytes"], 196_608)

    def test_an_empty_window_agrees_with_an_unmeasured_one(self):
        empty = read_playback_sessions(self.conn, limit=10)["summary"]
        self._record("web-0.2.13")
        unmeasured = read_playback_sessions(self.conn, limit=10)["summary"]
        self.assertIsNone(empty["post_cancel_bytes"])
        self.assertEqual(unmeasured["post_cancel_bytes"], empty["post_cancel_bytes"])


class MetricsVersionOneStillDefaultsCounters(unittest.TestCase):
    """The one place a zero is still invented, kept visible rather than silent.

    Desktop 0.2.104 ships ``metrics_version: 1``, where the columns are
    ``NOT NULL DEFAULT 0`` (migration 0034) and an omitted counter is stored as
    zero by design. The two fields under contract here are *not* in that group.
    """

    def test_v1_defaults_counters_but_never_the_contract_fields(self):
        # The shape desktop actually sends when it cannot complete a v2 report:
        # `from_stats` leaves seek_instant_count, retry_count and dropped_frames None,
        # and serde drops those keys.
        payload = {**RELEASED_CLEAN_REPORTS["desktop-0.2.104"], "metrics_version": 1}
        for omitted in ("seek_instant_count", "retry_count", "dropped_frames"):
            payload.pop(omitted)
        _session_id, metrics = _validate_playback_quality_payload(payload)
        for defaulted in ("seek_instant_count", "retry_count", "dropped_frames"):
            self.assertEqual(metrics[defaulted], 0, f"{defaulted} falls back to the column default")
        self.assertNotIn("error_category", metrics)
        self.assertNotIn("post_cancel_bytes", metrics)

if __name__ == "__main__":
    unittest.main()
