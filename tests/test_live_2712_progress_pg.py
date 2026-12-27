"""Real PostgreSQL round trip for in-playback telemetry samples (live web telemetry).

This is the module that proves the *point* of the feature, because every claim below is
about what PostgreSQL stores and returns rather than what a fake connection echoes:

* a retransmitted sample writes nothing, so it cannot add time or a session;
* samples that arrive out of order still aggregate from the newest one;
* a session that is present both as samples and as a final report counts exactly once;
* cumulative counters are merged with ``GREATEST``, so the series cannot be summed twice;
* an unfinished session - the case the 27.12 incident had no data for at all - is visible
  while it plays, with its open stall attributed to seek, hidden tab or delivery;
* retention bounds the table and the released table is untouched by all of it.

All identifiers and numbers are FICTIONAL fixtures: they prove the code path, not any
viewer.
"""

from __future__ import annotations

import os
import unittest

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from common import db
from common.migrations import m0061_playback_progress_events as m0061
from resolver import usage_stats

DEVICE = "device-fake-live-1"
OTHER_DEVICE = "device-fake-live-2"
STALLING = "0f0f0f0f0f0f0f0f-0f0f0f0f0f0f0f0f"
SEALED = "1e1e1e1e1e1e1e1e-1e1e1e1e1e1e1e1e"
SILENT = "2d2d2d2d2d2d2d2d-2d2d2d2d2d2d2d2d"
FOREIGN = "3c3c3c3c3c3c3c3c-3c3c3c3c3c3c3c3c"


class LiveProgressPgTests(pg_helper.PgTestCase):
    """Write through the production insert, read through the production aggregate."""

    def _sample(self, session, seq, *, device=DEVICE, **values):
        defaults = {
            "client_platform": "web",
            "started": True,
            "playback_duration_ms": seq * 60_000,
            "watched_duration_ms": seq * 58_000,
            "hidden_duration_ms": 0,
            "rebuffer_count": 1,
            "rebuffer_duration_ms": 400,
            "seek_resume_count": 0,
            "seek_instant_count": 0,
            "dropped_frames": seq,
        }
        defaults.update(values)
        return usage_stats.record_playback_progress_event(
            self.conn, session_id=session, device_id=device, report_seq=seq, **defaults)

    def _rows(self, session, *, device=DEVICE):
        return self.conn.execute(
            "SELECT report_seq, watched_duration_ms FROM resolver_playback_progress_events"
            " WHERE device_id = %s AND session_id = %s ORDER BY report_seq",
            (device, session)).fetchall()

    def _final(self, session, *, device=DEVICE, **over):
        """A released end-of-session report, written through the released insert."""
        values = {
            "started": True, "first_frame_ms": 500, "rebuffer_count": 1,
            "rebuffer_duration_ms": 400, "seek_resume_count": 0, "seek_resume_avg_ms": None,
            "seek_instant_count": 0, "dropped_frames": 4, "retry_count": 0,
            "client_platform": "web", "playback_duration_ms": 300_000,
        }
        values.update(over)
        usage_stats.record_playback_quality_event(
            self.conn, session_id=session, device_id=device,
            client_ip="203.0.113.77", user_agent="AdultHubFictionalClient/1.0", **values)

    def test_the_table_is_created_by_the_chain_and_matches_the_baseline(self):
        self.assertIn(m0061.TABLE, set(db.table_names(self.conn)))
        columns = db.table_columns(self.conn, m0061.TABLE)
        self.assertEqual(columns[:4], ["ts", "session_id", "device_id", "report_seq"])
        for column in usage_stats._PROGRESS_COLUMNS:
            self.assertIn(column, columns)
        # Privacy is structural: the columns that identify a person or a film simply
        # do not exist here, unlike in the released table.
        for forbidden in ("client_ip", "user_agent", "video_id", "buffer_profile", "detail"):
            self.assertNotIn(forbidden, columns)
        indexes = {row[0] for row in self.conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = %s", (m0061.TABLE,))}
        self.assertIn(f"{m0061.TABLE}_pkey", indexes)
        self.assertIn(f"{m0061.TABLE}_ts_idx", indexes)
        self.assertIn(f"{m0061.TABLE}_session_seq_idx", indexes)
        pkey = self.conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = %s::regclass AND contype = 'p'", (m0061.TABLE,)).fetchone()[0]
        self.assertEqual(pkey, "PRIMARY KEY (device_id, session_id, report_seq)")

    def test_a_retransmitted_sample_writes_nothing(self):
        self.assertTrue(self._sample(STALLING, 1))
        self.assertTrue(self._sample(STALLING, 2))
        self.assertFalse(self._sample(STALLING, 2), "the same sequence number is already stored")
        self.assertFalse(self._sample(STALLING, 1))
        self.assertEqual(self._rows(STALLING), [(1, 58_000), (2, 116_000)])
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["sessions"], 1, "a retry must not add a session")
        self.assertEqual(summary["samples"], 2)
        self.assertEqual(summary["watched_duration_ms"], 116_000,
                         "the newest cumulative total, never a sum of the series")
        self.assertEqual(summary["dropped_frames"], 2)

    def test_out_of_order_samples_still_aggregate_from_the_newest(self):
        self._sample(STALLING, 3)
        self._sample(STALLING, 1)
        self._sample(STALLING, 2)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["watched_duration_ms"], 3 * 58_000)
        self.assertEqual(summary["wall_duration_ms"], 3 * 60_000)
        # A late arrival of an old sample cannot move the answer, and a genuinely newer
        # sample does move it, whatever order the network delivered them in.
        self._sample(STALLING, 4, watched_duration_ms=999)
        self.assertEqual(
            usage_stats.read_playback_progress_summary(self.conn)["watched_duration_ms"], 999)

    def test_a_session_with_samples_and_a_final_report_counts_once(self):
        self._sample(SEALED, 1, rebuffer_count=3, rebuffer_duration_ms=900)
        self._sample(SEALED, 2, rebuffer_count=9, rebuffer_duration_ms=4_487,
                     dropped_frames=7)
        # The incident film: 97 rebuffers were only visible as one total at the end.
        self._final(SEALED, rebuffer_count=97, rebuffer_duration_ms=448_700,
                    playback_duration_ms=900_000, dropped_frames=2)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["completed_sessions"], 1)
        self.assertEqual(summary["open_sessions"], 0)
        self.assertEqual(summary["samples"], 2, "the series is collapsed, not summed")
        self.assertEqual(summary["wall_duration_ms"], 900_000, "the final report wins")
        self.assertEqual(summary["rebuffer_count"], 97)
        self.assertEqual(summary["rebuffer_duration_ms"], 448_700)
        self.assertEqual(summary["dropped_frames"], 7,
                         "GREATEST keeps the larger cumulative counter from either side")
        self.assertEqual(summary["watched_duration_ms"], 2 * 58_000,
                         "only the samples carry watched time, once each session")

    def test_an_unfinished_session_is_visible_while_it_plays(self):
        self._sample(SILENT, 1)
        self._sample(STALLING, 1, rebuffer_duration_ms=4_900, stall_open_ms=4_900,
                     stall_cause="delivery", stall_seek_ms=0, stall_hidden_ms=0)
        # A seek wait is not a rebuffer, so the player reports it on its own axis: this
        # session waited 2 500 ms for a resume and buffered for nothing.
        self._sample(FOREIGN, 1, device=OTHER_DEVICE, rebuffer_count=0,
                     rebuffer_duration_ms=0, stall_open_ms=2_500, stall_cause="seek",
                     stall_seek_ms=2_500, stall_hidden_ms=0, hidden_duration_ms=1_000,
                     watched_duration_ms=40_000)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["sessions"], 3)
        self.assertEqual(summary["completed_sessions"], 0)
        self.assertEqual(summary["open_sessions"], 3,
                         "the 27.12 report could not see a session that was still playing")
        self.assertEqual(summary["stalling_sessions"], 2)
        self.assertEqual(summary["max_stall_open_ms"], 4_900)
        self.assertEqual(summary["stall_seek_ms"], 2_500)
        self.assertEqual(summary["stall_hidden_ms"], 0)
        # 4 900 ms of visible buffering in one session plus 400 ms of already-closed
        # buffering in another; the seek wait contributes nothing to it.
        self.assertEqual(summary["stall_delivery_ms"], 4_900 + 400)
        self.assertEqual(summary["watched_duration_ms"], 58_000 + 58_000 + 40_000)
        self.assertEqual(summary["hidden_duration_ms"], 1_000)

    def test_a_seek_pause_is_not_counted_as_a_stall_of_the_delivery(self):
        # The incident's other lesson: 4 049 ms of seek resume must not read as buffering.
        self._sample(STALLING, 1, rebuffer_count=0, rebuffer_duration_ms=0,
                     stall_open_ms=4_049, stall_cause="seek", stall_seek_ms=4_049,
                     stall_hidden_ms=0, seek_resume_count=1)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["stall_seek_ms"], 4_049)
        self.assertEqual(summary["rebuffer_duration_ms"], 0)
        self.assertEqual(summary["stall_delivery_ms"], 0)
        self.assertEqual(summary["seek_resume_count"], 1)

    def test_a_hidden_tab_is_attributed_apart_from_a_stall(self):
        self._sample(STALLING, 1, hidden_duration_ms=30_000, rebuffer_count=2,
                     rebuffer_duration_ms=10_000, stall_open_ms=8_000,
                     stall_cause="hidden", stall_seek_ms=0, stall_hidden_ms=8_000)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["hidden_duration_ms"], 30_000)
        self.assertEqual(summary["stall_hidden_ms"], 8_000)
        self.assertEqual(summary["stall_delivery_ms"], 2_000,
                         "the wait the viewer never saw is not a stall of the delivery")

    def test_missing_quantities_stay_missing_instead_of_becoming_zero(self):
        usage_stats.record_playback_progress_event(
            self.conn, session_id=SILENT, device_id=DEVICE, report_seq=1,
            client_platform="web", started=True, playback_duration_ms=60_000)
        row = self._rows(SILENT)
        self.assertEqual(row, [(1, None)])
        stored = self.conn.execute(
            "SELECT watched_duration_ms, hidden_duration_ms, stall_open_ms, stall_cause,"
            " rebuffer_count, first_frame_ms FROM resolver_playback_progress_events"
            " WHERE session_id = %s", (SILENT,)).fetchone()
        self.assertEqual(stored, (None, None, None, None, None, None))
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["watched_duration_ms"], 0,
                         "an unmeasured quantity contributes nothing, not a fabricated zero")
        self.assertEqual(summary["rebuffer_count"], 0)

    def test_two_devices_with_the_same_session_id_do_not_merge(self):
        self._sample(STALLING, 1, watched_duration_ms=10_000)
        self._sample(STALLING, 1, device=OTHER_DEVICE, watched_duration_ms=20_000)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["watched_duration_ms"], 30_000)

    def test_the_window_excludes_old_samples(self):
        self._sample(STALLING, 1)
        with self.conn:
            self.conn.execute(
                "UPDATE resolver_playback_progress_events SET ts = NOW() - interval '2 hours'")
        summary = usage_stats.read_playback_progress_summary(self.conn, minutes=60)
        self.assertEqual(summary["sessions"], 0)
        self.assertEqual(summary["samples"], 0)
        self.assertIsNone(summary["newest_sample_age_seconds"])
        self.assertEqual(usage_stats.read_playback_progress_summary(
            self.conn, minutes=24 * 60)["sessions"], 1)

    def test_retention_prunes_the_series_and_leaves_the_final_report_alone(self):
        with self.conn:
            self.conn.execute("DELETE FROM resolver_playback_quality_events")
        self._final(SEALED)
        self._sample(SEALED, 1)
        with self.conn:
            self.conn.execute(
                "UPDATE resolver_playback_progress_events SET ts = NOW() - (%s || ' days')"
                "::interval", (str(usage_stats.PLAYBACK_PROGRESS_RETENTION_DAYS + 1),))
        # The next write is what triggers the prune, so the endpoint cannot be made to
        # scan the table on a timer.
        usage_stats._progress_events_since_prune = usage_stats._PRUNE_EVERY_EVENTS - 1
        self._sample(STALLING, 1)
        self.assertEqual(self._rows(SEALED), [])
        self.assertEqual(len(self._rows(STALLING)), 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0], 1,
            "progress samples never prune or rewrite the released table")

    def test_the_progress_write_leaves_the_released_contract_untouched(self):
        before = self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0]
        for seq in range(1, 6):
            self._sample(SEALED, seq)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0], before)
        # The released one-row-per-session rule still holds after the samples arrive, so
        # the final report is stored rather than dropped by a conflict.
        self._final(SEALED)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0], before + 1)

    def test_the_check_constraint_rejects_a_sequence_number_without_a_writer(self):
        with self.assertRaises(Exception) as ctx, self.conn:
            self.conn.execute(
                "INSERT INTO resolver_playback_progress_events"
                " (session_id, device_id, report_seq) VALUES (%s, %s, 0)",
                (STALLING, DEVICE))
        self.assertIn("report_seq", str(ctx.exception))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
