"""final41 PG gates: the two check41 blockers on the schema that actually stores them.

``tests/test_final41_gates_2912.py`` proves the circulation without a database; this module
repeats the three claims that only real storage can carry, because the defect lives in the
difference between a NULL the client left and the ``NOT NULL DEFAULT 0`` migration 0034 wrote:

* a released v1 body that skipped a counter arrives back as ``0`` and must not be summed;
* the ``(device_id, session_id)`` first write merges a re-delivery monotonically, so one session
  is never two rows and one total is never an addition of its own repeats;
* two devices carrying one identifier keep their bytes, their cancellation and their cohort sums
  apart, read through the same bounded ``SELECT``s the operator tool runs.

Everything is fictional: invented identifiers, RFC 5737 addresses, synthetic volumes. Runs only
against the disposable database ``pg_helper`` points at (``TEST_DATABASE_URL``), skips otherwise.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from resolver import playback_measurement as measure
from resolver.desktop_api import _validate_playback_quality_payload
from resolver.usage_stats import record_playback_quality_event
from tools import report_playback_measurement as tool

IP = "203.0.113.42"  # RFC 5737 documentation range
DESKTOP_UA = "AdultHub-Desktop/0.2.104 Tauri/wry"
WEB_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")
VIDEO = "telegram:-1002003004005:7777:fictional-only"
OTHER_VIDEO = "telegram:-1002003004005:8888:fictional-other"
#: ``crates/app/src/playback/quality_report.rs``: three ``Option`` counters with
#: ``skip_serializing_if``, so they are simply not in the body.
DESKTOP_V1_WITH_GAPS = {
    "metrics_version": 1,
    "started": True, "first_frame_ms": 320, "rebuffer_count": 0, "rebuffer_duration_ms": 0,
    "seek_resume_count": 1, "seek_resume_avg_ms": 190, "video_id": VIDEO,
    "client_platform": "desktop", "playback_duration_ms": 3_600_000, "bitrate_bps": 3_000_000,
}
#: ``static/player.js`` states every counter through ``boundedCount``: a 0 there was counted.
WEB_V2_STATED_ZEROS = {
    "metrics_version": 2,
    "started": True, "first_frame_ms": 320, "rebuffer_count": 0, "rebuffer_duration_ms": 0,
    "seek_resume_count": 0, "seek_resume_avg_ms": None, "seek_instant_count": 0,
    "dropped_frames": 0, "retry_count": 0, "video_id": VIDEO, "client_platform": "web",
    "playback_duration_ms": 3_600_000, "bitrate_bps": 3_000_000, "error_category": None,
}


class _Measured(pg_helper.PgTestCase):
    """Storage helpers: write the way the routes write, read the way the operator tool reads."""

    def setUp(self):
        super().setUp()
        # The released routes never name ``ts``; the column takes ``now()``. A window pinned
        # around the insert is what makes a re-read of the same rows a comparable report.
        self.end = datetime.now(timezone.utc) + timedelta(minutes=10)
        self.start = self.end - timedelta(hours=2)

    def store_quality(self, session_id, device_id, user_agent, body, *, post_cancel=None):
        """The route's own two steps: the released validator, then the released writer.

        ``post_cancel`` stands for ``_server_post_cancel_bytes`` - the route sets it only where
        the client left the column empty, which is why a shared booking can reach two rows.
        """
        stated, metrics = _validate_playback_quality_payload(dict(body, session_id=session_id))
        if post_cancel is not None:
            metrics.setdefault("post_cancel_bytes", post_cancel)
        return record_playback_quality_event(
            self.conn, session_id=stated, device_id=device_id, client_ip=IP,
            user_agent=user_agent, **metrics)

    def add_usage(self, *, session_id, device_id, sent, video_id=VIDEO, status=206,
                  kind="playback"):
        self.conn.execute(
            "INSERT INTO resolver_usage_events (kind, video_id, client_ip, user_agent, status, "
            "bytes_sent, device_id, start_ms, playback_session_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (kind, video_id, IP, "fictional-agent", status, sent, device_id, 140, session_id))
        self.conn.commit()

    def stored(self, session_id, device_id):
        row = self.conn.execute(
            "SELECT ts, started, first_frame_ms, rebuffer_count, rebuffer_duration_ms, "
            "seek_resume_count, seek_resume_avg_ms, seek_instant_count, dropped_frames, "
            "retry_count, video_id, client_platform, playback_duration_ms, post_cancel_bytes, "
            "error_category, buffer_profile, bitrate_bps "
            "FROM resolver_playback_quality_events WHERE device_id = %s AND session_id = %s",
            (device_id, session_id)).fetchone()
        self.assertIsNotNone(row, f"{device_id}/{session_id} left no row")
        # The same names the bounded read uses, so a comparison here is a comparison of columns.
        return dict(zip(("ts",) + measure.QUALITY_COLUMNS[4:], row))

    def report(self):
        inputs = measure.fetch_measurement_inputs(self.conn, window_start=self.start,
                                                  window_end=self.end)
        self.assertFalse(inputs["truncated"], "a fixture window must not hit the read limit")
        return measure.build_report(inputs["quality_rows"], inputs["sample_rows"],
                                    inputs["usage_rows"], window_start=self.start,
                                    window_end=self.end,
                                    aggregated_background=inputs["aggregated_background"])

    def cohort(self, payload, platform):
        matches = [row for row in payload["cohorts"] if row["client_platform"] == platform]
        self.assertEqual(1, len(matches), f"{platform}: {len(matches)} cohorts")
        return matches[0]


class StatedZeroAndDefaultedZero(_Measured):
    """Blocker 1, on columns whose default really is 0."""

    def test_a_v1_gap_comes_back_from_storage_as_a_zero_and_stays_out_of_the_sums(self):
        self.assertTrue(self.store_quality("f4a10000-0000-4000-8000-000000000001", "desk-a",
                                           DESKTOP_UA, DESKTOP_V1_WITH_GAPS))
        self.assertTrue(self.store_quality("f4a10000-0000-4000-8000-0000000000a2", "web-a",
                                           WEB_UA, WEB_V2_STATED_ZEROS))
        # The premise, straight from the table: three columns the desktop body never named.
        row = self.stored("f4a10000-0000-4000-8000-000000000001", "desk-a")
        for name in ("seek_instant_count", "dropped_frames", "retry_count"):
            self.assertEqual(0, row[name], f"{name} did not fall back to the column default")
        payload = self.report()
        desktop = self.cohort(payload, "desktop")
        web = self.cohort(payload, "web")

        for name, value in (("seek_instant", desktop["seek"]["seek_instant_count"]),
                            ("dropped_frames", desktop["dropped_frames"]),
                            ("retry_count", desktop["retry_count"])):
            self.assertIsNone(value, f"{name} was certified from a column default")
        self.assertEqual({"dropped_frames": 1, "retry_count": 1, "seek_instant_count": 1},
                         desktop["excluded_counters"]["columns"])
        self.assertEqual(0.0, desktop["coverage"]["counters"])
        self.assertEqual("contract_unrecorded", desktop["report_format"])
        # What desktop did state keeps its measured zero, and its seconds stay in the denominator.
        self.assertEqual(0, desktop["rebuffer"]["count"])
        self.assertEqual(1.0, desktop["coverage"]["denominator"])
        # Web's zeros are measurements: they are summed, and nothing is excluded for it.
        for name, value in (("seek_instant", web["seek"]["seek_instant_count"]),
                            ("dropped_frames", web["dropped_frames"]),
                            ("retry_count", web["retry_count"])):
            self.assertEqual(0, value, f"{name}: a stated zero was thrown away")
        self.assertEqual(0, web["excluded_counters"]["sessions"])
        self.assertEqual(1.0, web["coverage"]["counters"])

    def test_a_server_booked_cancellation_does_not_certify_a_v1_row(self):
        # The route fills ``post_cancel_bytes`` for either version, so its presence proves
        # nothing about the contract - and the number still has to reach the cohort.
        self.assertTrue(self.store_quality("f4a10000-0000-4000-8000-0000000000b3", "desk-b",
                                           DESKTOP_UA, DESKTOP_V1_WITH_GAPS,
                                           post_cancel=262_144))
        cohort = self.cohort(self.report(), "desktop")
        self.assertEqual("contract_unrecorded", cohort["report_format"])
        self.assertEqual(262_144, cohort["cancellation"]["post_cancel_bytes"])
        self.assertEqual({"dropped_frames": 1, "retry_count": 1, "seek_instant_count": 1},
                         cohort["excluded_counters"]["columns"])

    def test_the_report_body_carries_no_raw_identifier_of_the_rows_it_read(self):
        self.assertTrue(self.store_quality("f4a10000-0000-4000-8000-0000000000c4", "desk-c",
                                           DESKTOP_UA, DESKTOP_V1_WITH_GAPS))
        self.add_usage(session_id="f4a10000-0000-4000-8000-0000000000c4", device_id="desk-c",
                       sent=123_456)
        body = json.dumps(self.report(), sort_keys=True)
        for secret in ("f4a10000-0000-4000-8000-0000000000c4", "desk-c", IP,
                       DESKTOP_UA, VIDEO):
            self.assertNotIn(secret, body, "an identifier reached the aggregate report")


class FirstWriteIsMonotone(_Measured):
    """Blocker 2's storage half: one key is one session, whatever arrives second."""

    def test_a_replayed_report_never_doubles_a_total_and_never_reopens_the_window(self):
        session_id = "f4a10000-0000-4000-8000-0000000000d5"
        self.assertTrue(self.store_quality(session_id, "desk-a", DESKTOP_UA,
                                           {**DESKTOP_V1_WITH_GAPS, "retry_count": 2,
                                            "dropped_frames": 4}))
        first = self.stored(session_id, "desk-a")
        self.assertTrue(self.store_quality(session_id, "desk-a", DESKTOP_UA,
                                           {**DESKTOP_V1_WITH_GAPS, "retry_count": 3,
                                            "dropped_frames": 12}, post_cancel=5_000))
        merged = self.stored(session_id, "desk-a")
        self.assertEqual(3, merged["retry_count"], "a repeated total was added, not folded")
        self.assertEqual(12, merged["dropped_frames"])
        self.assertEqual(5_000, merged["post_cancel_bytes"])
        self.assertEqual(first["ts"], merged["ts"],
                         "a re-delivery moved the session out of the window it opened in")
        self.assertEqual(1, self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0])
        payload = self.report()
        cohort = self.cohort(payload, "desktop")
        self.assertEqual(1, cohort["sessions"], "one key read back as two sessions")
        self.assertEqual(3, cohort["retry_count"])
        self.assertEqual(5_000, cohort["cancellation"]["post_cancel_bytes"])

    def test_a_second_report_naming_another_film_is_refused_rather_than_merged(self):
        session_id = "f4a10000-0000-4000-8000-0000000000e6"
        self.assertTrue(self.store_quality(session_id, "desk-a", DESKTOP_UA,
                                           {**DESKTOP_V1_WITH_GAPS, "retry_count": 3}))
        self.assertFalse(self.store_quality(session_id, "desk-a", DESKTOP_UA,
                                            {**DESKTOP_V1_WITH_GAPS, "video_id": OTHER_VIDEO,
                                             "retry_count": 9}),
                         "a stranger's film was folded into the row that opened first")
        self.assertEqual(3, self.stored(session_id, "desk-a")["retry_count"])


class SharedIdentifierStaysSeparate(_Measured):
    """Blocker 2 end to end: two carriers, one identifier, no byte counted twice."""

    def test_two_devices_on_one_identifier_keep_their_media_their_booking_and_their_sessions(self):
        shared = "f4a10000-0000-4000-8000-0000000000f7"
        # The ledger has no device axis, so the number it hands the route is the sum of both
        # carriers' transfers; that is exactly why no carrier may keep it.
        combined = 262_144
        self.assertTrue(self.store_quality(shared, "desk-a", DESKTOP_UA,
                                           DESKTOP_V1_WITH_GAPS, post_cancel=100_000))
        self.assertTrue(self.store_quality(shared, "web-a", WEB_UA, WEB_V2_STATED_ZEROS,
                                           post_cancel=combined))
        self.add_usage(session_id=shared, device_id="desk-a", sent=400_000)
        self.add_usage(session_id=shared, device_id="web-a", sent=900_000)
        payload = self.report()
        desktop = self.cohort(payload, "desktop")
        web = self.cohort(payload, "web")

        self.assertEqual(400_000, desktop["media"]["bytes"], "one device's traffic reached both")
        self.assertEqual(900_000, web["media"]["bytes"], "one device's traffic reached both")
        for cohort, name in ((desktop, "desk"), (web, "web")):
            self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"],
                              f"{name}: a shared booking was read as one session's")
            self.assertEqual(0, cohort["cancellation"]["sessions_reporting_post_cancel"], name)
            self.assertEqual(1, cohort["correlation"]["shared_identifier_sessions"], name)
        self.assertEqual(2, payload["totals"]["sessions"])
        self.assertEqual(2, payload["totals"]["quality_rows"])
        self.assertEqual(1_300_000, payload["background"]["kinds"]["playback"]["bytes"],
                         "the window total and the per-session sums disagree")
        # Web stated all six counters, so its own zeros are still certified after the fix.
        self.assertEqual(1.0, web["coverage"]["counters"])
        self.assertEqual(0.0, desktop["coverage"]["counters"])

    def test_a_preheater_never_borrows_a_viewers_bytes(self):
        shared = "f4a10000-0000-4000-8000-000000000108"
        self.assertTrue(self.store_quality(shared, "tv-a", "AdultHubTV/0.1.127 ExoPlayer/2.13.0",
                                           {**DESKTOP_V1_WITH_GAPS,
                                            "client_platform": "android_tv"}))
        self.add_usage(session_id=shared, device_id="tv-a", sent=500_000)
        self.add_usage(session_id=shared, device_id="tv-a", sent=7_000_000, kind="prewarm")
        payload = self.report()
        cohort = self.cohort(payload, "android_tv")
        self.assertEqual(500_000, cohort["media"]["bytes"])
        self.assertEqual(7_000_000, cohort["media"]["prewarm_bytes"])
        self.assertEqual(7_000_000, payload["background"]["kinds"]["prewarm"]["bytes"])


class ReadOnlyReadPathStandsUp(_Measured):
    """The operator read: one verified read-only transaction, repeatable per window."""

    def test_the_tool_reads_the_same_digest_twice_and_refuses_a_write(self):
        self.assertTrue(self.store_quality("f4a10000-0000-4000-8000-000000000119", "desk-a",
                                           DESKTOP_UA, DESKTOP_V1_WITH_GAPS))
        self.add_usage(session_id="f4a10000-0000-4000-8000-000000000119", device_id="desk-a",
                       sent=400_000)
        start = self.start.strftime("%Y-%m-%dT%H:%M:%SZ")
        end = self.end.strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "measure.json"
            first = tool.build(pg_helper.TEST_URL, window_start=start, window_end=end,
                               cutover=None, hours=2, limit=20_000, statement_timeout_ms=5_000)
            second = tool.build(pg_helper.TEST_URL, window_start=start, window_end=end,
                                cutover=None, hours=2, limit=20_000,
                                statement_timeout_ms=5_000)
            self.assertTrue(first["read_only"]["verified"])
            self.assertEqual("BEGIN READ ONLY", first["read_only"]["transaction"])
            self.assertEqual(first["content_sha256"], second["content_sha256"],
                             "a named window re-read as a different report")
            self.assertFalse(first["row_counts"]["truncated"])
            tool.write_report(first, out)
            self.assertEqual("0600", f"{out.stat().st_mode & 0o777:04o}")
            tool.assert_no_identifiers(json.loads(out.read_text()))
            guarded = tool.ReadOnlyConn(self.conn)
            guarded.execute("BEGIN READ ONLY")
            with self.assertRaises(tool.UsageError):
                guarded.execute("DELETE FROM resolver_playback_quality_events")
            guarded.rollback()
        self.assertEqual(1, self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
