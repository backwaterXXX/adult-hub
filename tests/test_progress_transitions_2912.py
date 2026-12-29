"""The progress sampler across pause -> resume -> stop, and duplicated samples.

Written around the finding this pins: an in-playback series is read back as "what players
are doing *right now*", but the released end-of-session report has no open-stall column at
all.  A film stopped while a frame is late therefore leaves a newest sample that still
claims an open stall, and the aggregate answered ``stalling_sessions = 1`` inside the very
payload that answered ``open_sessions = 0`` - a finished film reported as buffering, for as
long as the window reaches.  The read-side rule lives here, and the write-side rules a
pause/resume/stop session depends on (a retransmission writes no row, a refused write moves
no clock) are pinned beside it because both are about the same series.

Every identifier and number is a FICTIONAL fixture.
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

import resolver.desktop_api as desktop_api
from resolver import usage_stats

SESSION = "5e5e5e5e5e5e5e5e-5e5e5e5e5e5e5e5e"
CONTROLLER = "device-fake-controller"
VIEWER = "device-fake-viewer"

# One viewer, one session: a minute of playback, a pause from 60 s to 240 s, two more
# minutes, and the tab closed at 360 s while a delivery window was open.  `wall` is the
# clock since the first frame (a pause is still the same session), `watched` is only the
# time the viewer could see, so the two part company at seq 2 and never meet again.
_SERIES = {
    1: {"wall": 60_000, "watched": 60_000},
    2: {"wall": 120_000, "watched": 60_000},
    3: {"wall": 240_000, "watched": 60_000},
    4: {"wall": 300_000, "watched": 120_000},
    5: {"wall": 360_000, "watched": 180_000},
}


class _Series:
    """The fixture session, written through the production insert."""

    def __init__(self, conn, *, device=CONTROLLER, session=SESSION):
        self.conn = conn
        self.device = device
        self.session = session

    def sample(self, seq, **values):
        # `record_playback_progress_event` takes the quantities as **values and ignores a
        # name it has no column for, so a mistyped key would quietly write nothing.
        unknown = (set(values) - set(usage_stats._PROGRESS_COLUMNS)
                   - {"session_id", "device_id", "report_seq"})
        if unknown:
            raise AssertionError(f"not a stored progress quantity: {sorted(unknown)}")
        shape = _SERIES[seq]
        defaults = {
            "client_platform": "web", "started": True,
            "playback_duration_ms": shape["wall"],
            "watched_duration_ms": shape["watched"],
            "hidden_duration_ms": 0,
            "rebuffer_count": 1, "rebuffer_duration_ms": 1_500,
            "seek_resume_count": 0, "seek_instant_count": 0, "dropped_frames": 2,
        }
        defaults.update(values)
        return usage_stats.record_playback_progress_event(
            self.conn, session_id=self.session, device_id=self.device,
            report_seq=seq, **defaults)

    def final(self, **values):
        defaults = {
            "started": True, "first_frame_ms": 500, "rebuffer_count": 2,
            # The player closes the stall before it reports, so the wait the last sample
            # still called open is inside this total already.
            "rebuffer_duration_ms": 10_500, "seek_resume_count": 1,
            "seek_resume_avg_ms": 2_000, "seek_instant_count": 0, "dropped_frames": 2,
            "retry_count": 0, "client_platform": "web", "playback_duration_ms": 361_000,
        }
        defaults.update(values)
        usage_stats.record_playback_quality_event(
            self.conn, session_id=self.session, device_id=self.device,
            client_ip="203.0.113.77", user_agent="AdultHubFictionalClient/1.0", **defaults)


class ProgressTransitionPgTests(pg_helper.PgTestCase):
    """Write through the production insert, read through the production aggregate."""

    def _stalling_series(self, series):
        for seq in range(1, 5):
            series.sample(seq)
        series.sample(5, stall_open_ms=9_000, stall_cause="delivery",
                      rebuffer_count=2, rebuffer_duration_ms=9_000)

    def test_a_session_stopped_while_stalling_is_not_stalling_afterwards(self):
        series = _Series(self.conn)
        self._stalling_series(series)

        playing = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(playing["sessions"], 1)
        self.assertEqual(playing["completed_sessions"], 0)
        self.assertEqual(playing["open_sessions"], 1)
        self.assertEqual(playing["stalling_sessions"], 1,
                         "while the film plays an open window is the whole point")
        self.assertEqual(playing["max_stall_open_ms"], 9_000)

        series.final()
        closed = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(closed["sessions"], 1, "the final report adds no session")
        self.assertEqual(closed["completed_sessions"], 1)
        self.assertEqual(closed["open_sessions"], 0)
        self.assertEqual(
            closed["stalling_sessions"], 0,
            "a payload may not call a session it just reported as closed stalling")
        self.assertIsNone(closed["max_stall_open_ms"])

    def test_the_closed_stall_survives_on_the_cumulative_axes(self):
        # Saying "this session is not stalling now" must not throw the incident away: the
        # wait belongs to the totals, which is what the 27.12 report asked for.
        series = _Series(self.conn)
        self._stalling_series(series)
        series.final()
        closed = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(closed["rebuffer_count"], 2)
        self.assertEqual(closed["rebuffer_duration_ms"], 10_500,
                         "GREATEST keeps the closed total the final report brought")
        self.assertEqual(closed["stall_delivery_ms"], 10_500)
        self.assertEqual(closed["samples"], 5, "the series is still stored and still counted")

    def test_a_pause_adds_wall_time_and_no_watched_time(self):
        series = _Series(self.conn)
        self._stalling_series(series)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["wall_duration_ms"], 360_000)
        self.assertEqual(summary["watched_duration_ms"], 180_000,
                         "the newest cumulative total excludes the three-minute pause")
        # Pausing is neither a fault of the delivery nor a seek.
        self.assertEqual(summary["stall_seek_ms"], 0)
        self.assertEqual(summary["stall_hidden_ms"], 0)

    def test_a_retransmitted_sample_adds_no_row_to_the_series(self):
        series = _Series(self.conn)
        for seq in range(1, 6):
            self.assertTrue(series.sample(seq))
        before = self._rows()
        # The same bytes twice more: a browser resending a keepalive POST, a proxy that
        # retried, a tab that inherited an attempt it had already reported.
        self.assertFalse(series.sample(5, watched_duration_ms=999_999,
                                       stall_open_ms=30_000, stall_cause="delivery"))
        self.assertFalse(series.sample(1))
        self.assertEqual(self._rows(), before)
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["samples"], 5)
        self.assertEqual(summary["watched_duration_ms"], 180_000,
                         "a resend cannot rewrite the total the first write stored")
        self.assertEqual(summary["stall_delivery_ms"], 1_500,
                         "nor widen a stall that was already closed")
        self.assertIsNone(summary["max_stall_open_ms"],
                          "the refused sample's stall never entered the table")

    def test_the_same_session_from_two_client_identities_is_two_readings(self):
        # Measured, not invented: the series key is (device_id, session_id), so a session
        # that a second client identity reports is a second row everywhere downstream.
        # A retransmission under the same key is still free of charge.
        series = _Series(self.conn)
        other = _Series(self.conn, device=VIEWER)
        self.assertTrue(series.sample(1))
        self.assertFalse(series.sample(1, watched_duration_ms=999_999))
        self.assertEqual(self._rows(), [(1, 60_000)])

        self.assertTrue(other.sample(2, watched_duration_ms=1_000))
        summary = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["samples"], 2)
        self.assertEqual(summary["watched_duration_ms"], 61_000)
        self.assertEqual(summary["wall_duration_ms"], 180_000,
                         "60 s for the controller plus 120 s for the other identity")

        series.final()
        sealed = usage_stats.read_playback_progress_summary(self.conn)
        self.assertEqual(sealed["completed_sessions"], 1,
                         "only the identity that sent the final report is closed")
        self.assertEqual(sealed["open_sessions"], 1)
        self.assertEqual(sealed["sessions"], 2)

    def _rows(self):
        return self.conn.execute(
            "SELECT report_seq, watched_duration_ms FROM resolver_playback_progress_events"
            " WHERE device_id = %s AND session_id = %s ORDER BY report_seq",
            (CONTROLLER, SESSION)).fetchall()


class ProgressPacingTests(unittest.TestCase):
    """The resolver's pacing guard, driven with the cadence the web player really makes."""

    def setUp(self):
        desktop_api._reset_playback_progress_throttle()
        self.addCleanup(desktop_api._reset_playback_progress_throttle)

    def test_a_close_flush_inside_the_resolver_window_is_refused(self):
        # `static/player.js` exempts the terminal flush from its own spacing rule ("the
        # flush is the one sample that may come early") while the resolver spaces every
        # write of a key by exactly that interval, so a tab closed within ten seconds of
        # its last accepted sample loses the flush.  Pinned as measured behaviour: a
        # change on either side has to say so here.
        interval = desktop_api._PROGRESS_MIN_INTERVAL_SECONDS
        self.assertTrue(desktop_api._progress_write_allowed("d", SESSION, now=0.0))
        self.assertFalse(desktop_api._progress_write_allowed("d", SESSION, now=interval / 2))
        self.assertTrue(desktop_api._progress_write_allowed("d", SESSION, now=interval))

    def test_a_refused_write_does_not_move_the_window(self):
        interval = desktop_api._PROGRESS_MIN_INTERVAL_SECONDS
        desktop_api._progress_write_allowed("d", SESSION, now=0.0)
        for offset in range(1, 10):
            self.assertFalse(desktop_api._progress_write_allowed("d", SESSION, now=float(offset)))
        self.assertTrue(desktop_api._progress_write_allowed("d", SESSION, now=interval),
                        "a duplicate storm cannot extend the wait it was refused for")

    def test_a_refused_write_consumes_nothing_from_the_session(self):
        key = ("d", SESSION)
        budget = desktop_api._PROGRESS_SESSION_BUDGET
        desktop_api._progress_last_write[key] = (0.0, budget)
        self.assertFalse(desktop_api._progress_write_allowed("d", SESSION, now=10_000.0))
        self.assertEqual(desktop_api._progress_last_write[key], (0.0, budget),
                         "the bookkeeping is untouched, so a retry costs the same as the refusal")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
