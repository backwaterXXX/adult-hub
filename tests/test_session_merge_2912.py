"""Scalanie częściowych raportów odtwarzania: restart, retransmisja, dwie karty.

Moduł mierzy jedną rzecz: **kto jest autorytatywny, gdy o tej samej sesji istnieją
dwa raporty o różnej zasobności**.  Na wydanej bazie autorytet wynika z tożsamości
wiersza, a nie z tego, ile wiersz wiadomo:

* `resolver_playback_quality_events` ma klucz `(device_id, session_id)` i zapis
  `ON CONFLICT DO NOTHING`, więc pierwszy (biedny) raport po restarcie blokuje ten
  pełniejszy — dane drugiego przepadały bez śladu (`tvcontract-result.md` §2, §„Granice”);
* `read_playback_progress_summary` bierze najnowszą próbkę whole-row, więc próbka,
  która nic jeszcze nie zmierzyła (restart w miejscu: zegar ścianowy jest, obserwacji
  jeszcze nie), zeruje osie, które wcześniejsza próbka zmierzyła.

Reguła, którą testy przypinają: **uzupełniaj, nie wypieraj**.  W serii próbek każdą
kolumnę reprezentuje najnowsza próbka, która ją **faktycznie zmierzyła** (`report_seq`,
nie kolejność dostarczenia) — cisza nie nadpisuje pomiaru, a nic się nie sumuje ani nie
podnosi do maksimum.  Stan ulotny (`stall_open_ms`) nadal należy do najnowszej próbki —
świadomy seek wstecz nie może być odratowany starszą stallą.  W wierszu końcowym, gdzie
nie ma `report_seq`, liczniki narastające łączą się przez `GREATEST`, a brak pola nigdy
nie nadpisuje pomiaru.  Raporty różnych urządzeń, różnych materiałów i różnych platform
nigdy się nie łączą.

Wszystkie identyfikatory i liczby są FIKCYJnymi fixture'ami: dowodzą drogi kodu,
nie zachowania żadnego widza.
"""

from __future__ import annotations

import os
import unittest

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from resolver import usage_stats

DEVICE = "device-fake-merge-1"
OTHER_DEVICE = "device-fake-merge-2"
SERIES = "5e295e295e295e29-5e295e295e295e29"
SEEKER = "6d396d396d396d39-6d396d396d396d39"
CLOSED = "7c287c287c287c28-7c287c287c287c28"
TWIN = "8b178b178b178b17-8b178b178b178b17"
MOVIE_A = "video-fake-aaa"
MOVIE_B = "video-fake-bbb"


class ProgressSeriesMergePgTests(pg_helper.PgTestCase):
    """Czyta przez produkcyjny agregat to, co zapisała produkcyjna wstawka."""

    def _rich(self, session, seq, *, device=DEVICE, **over):
        """A sample taken by a player that has already observed everything it reports."""
        values = {
            "client_platform": "web",
            "started": True,
            "first_frame_ms": 480,
            "playback_duration_ms": seq * 60_000,
            "watched_duration_ms": seq * 58_000,
            "hidden_duration_ms": 1_000,
            "rebuffer_count": 2,
            "rebuffer_duration_ms": 400,
            "stall_seek_ms": 2_500,
            "stall_hidden_ms": 100,
            "seek_resume_count": 1,
            "seek_instant_count": 0,
            "dropped_frames": seq,
        }
        values.update(over)
        return usage_stats.record_playback_progress_event(
            self.conn, session_id=session, device_id=device, report_seq=seq, **values)

    def _sparse(self, session, seq, *, device=DEVICE):
        """The first sample after a restart: a wall clock and nothing else."""
        return usage_stats.record_playback_progress_event(
            self.conn, session_id=session, device_id=device, report_seq=seq,
            client_platform="web", started=True, playback_duration_ms=seq * 60_000)

    def _summary(self):
        return usage_stats.read_playback_progress_summary(self.conn)

    def test_a_sparse_sample_does_not_erase_an_earlier_measurement(self):
        self.assertTrue(self._rich(SERIES, 1))
        self.assertTrue(self._rich(SERIES, 2))
        self.assertTrue(self._sparse(SERIES, 3))
        summary = self._summary()
        self.assertEqual(summary["sessions"], 1, "a third sample is not a third session")
        self.assertEqual(summary["samples"], 3, "the series is still three rows long")
        self.assertEqual(
            summary["watched_duration_ms"], 116_000,
            "the largest cumulative total the session ever reported, never a sum "
            "and never a value a later, poorer sample happened to omit")
        self.assertEqual(summary["hidden_duration_ms"], 1_000)
        self.assertEqual(summary["stall_seek_ms"], 2_500)
        self.assertEqual(summary["seek_resume_count"], 1)
        self.assertEqual(summary["dropped_frames"], 2)
        # The wall clock is the one quantity the sparse sample did carry, and it is
        # ahead of the rich series: the newest measurement still wins.
        self.assertEqual(summary["wall_duration_ms"], 180_000)

    def test_a_retransmitted_sample_changes_nothing(self):
        self._rich(SERIES, 1)
        self._rich(SERIES, 2)
        before = self._summary()
        self.assertFalse(
            self._rich(SERIES, 2, watched_duration_ms=999_999, rebuffer_count=77),
            "the same sequence number is already stored")
        self.assertFalse(self._sparse(SERIES, 1))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM resolver_playback_progress_events").fetchone()[0], 2)
        self.assertEqual(self._summary(), before, "an idempotent write cannot move an answer")

    def test_the_series_never_sums_its_repeated_counters(self):
        for seq in range(1, 6):
            self._rich(SERIES, seq)
        summary = self._summary()
        self.assertEqual(summary["samples"], 5)
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["rebuffer_count"], 2, "the total is repeated, not added up")
        self.assertEqual(summary["rebuffer_duration_ms"], 400)
        self.assertEqual(summary["watched_duration_ms"], 5 * 58_000)
        self.assertEqual(summary["wall_duration_ms"], 5 * 60_000)

    def test_the_answer_does_not_depend_on_the_delivery_order(self):
        forward = [
            {"report_seq": 1, "watched_duration_ms": 58_000, "hidden_duration_ms": 1_000,
             "rebuffer_count": 2, "rebuffer_duration_ms": 400, "dropped_frames": 1,
             "playback_duration_ms": 60_000, "started": True},
            {"report_seq": 2, "watched_duration_ms": None, "hidden_duration_ms": None,
             "rebuffer_count": None, "rebuffer_duration_ms": None, "dropped_frames": None,
             "playback_duration_ms": 120_000, "started": True},
            {"report_seq": 3, "watched_duration_ms": None, "hidden_duration_ms": None,
             "rebuffer_count": 5, "rebuffer_duration_ms": None, "dropped_frames": None,
             "playback_duration_ms": 180_000, "started": True},
        ]
        answers = []
        for order in (forward, list(reversed(forward))):
            with self.conn:
                self.conn.execute("TRUNCATE resolver_playback_progress_events")
            for sample in order:
                usage_stats.record_playback_progress_event(
                    self.conn, session_id=SERIES, device_id=DEVICE, **sample)
            summary = self._summary()
            answers.append((summary["watched_duration_ms"], summary["rebuffer_count"],
                            summary["rebuffer_duration_ms"], summary["wall_duration_ms"]))
        self.assertEqual(answers[0], answers[1], "delivery order must not move the aggregate")
        self.assertEqual(answers[0], (58_000, 5, 400, 180_000))

    def test_a_deliberate_seek_backwards_is_not_resurrected(self):
        self._rich(SEEKER, 1, stall_open_ms=4_900, stall_cause="delivery",
                   rebuffer_duration_ms=4_900, rebuffer_count=1)
        stalling = self._summary()
        self.assertEqual(stalling["stalling_sessions"], 1)
        self.assertEqual(stalling["max_stall_open_ms"], 4_900)
        # The viewer seeks back on purpose.  The wait is over and the new open window is
        # a *seek* wait of one second: the smaller, newer number is the truth and the
        # closed 4 900 ms stall must not come back to life.
        self._rich(SEEKER, 2, stall_open_ms=1_000, stall_cause="seek",
                   rebuffer_duration_ms=4_900, rebuffer_count=1, stall_seek_ms=3_500)
        summary = self._summary()
        self.assertEqual(summary["max_stall_open_ms"], 1_000,
                         "the newest sample states what is open now")
        self.assertEqual(summary["stall_seek_ms"], 3_500)
        self.assertEqual(summary["rebuffer_duration_ms"], 4_900,
                         "the finished incident stays counted on its own axis")
        # And when the seek lands, the session stops being reported as stalling at all.
        self._rich(SEEKER, 3, stall_open_ms=None, stall_cause=None, stall_seek_ms=3_500)
        self.assertEqual(self._summary()["stalling_sessions"], 0)
        self.assertIsNone(self._summary()["max_stall_open_ms"])

    def test_an_unmeasured_quantity_stays_unmeasured_rather_than_zero(self):
        usage_stats.record_playback_progress_event(
            self.conn, session_id=SERIES, device_id=DEVICE, report_seq=1,
            client_platform="web", started=True, playback_duration_ms=60_000)
        stored = self.conn.execute(
            "SELECT watched_duration_ms, hidden_duration_ms, rebuffer_count,"
            " stall_open_ms, stall_cause, first_frame_ms, dropped_frames"
            " FROM resolver_playback_progress_events WHERE session_id = %s",
            (SERIES,)).fetchone()
        self.assertEqual(stored, (None,) * 7)
        summary = self._summary()
        self.assertEqual(summary["watched_duration_ms"], 0)
        self.assertEqual(summary["rebuffer_count"], 0)

    def test_two_tabs_of_one_session_stay_two_sessions(self):
        # Two cards, one minted session_id: the device identity is what separates them,
        # so a merge rule must never reach across it.
        self._rich(TWIN, 1, watched_duration_ms=58_000, hidden_duration_ms=1_000,
                   rebuffer_count=2, rebuffer_duration_ms=400, dropped_frames=5)
        self._rich(TWIN, 2, watched_duration_ms=116_000, hidden_duration_ms=1_000,
                   rebuffer_count=2, rebuffer_duration_ms=400, dropped_frames=5)
        self._rich(TWIN, 1, device=OTHER_DEVICE, watched_duration_ms=20_000,
                   hidden_duration_ms=0, rebuffer_count=0, rebuffer_duration_ms=9_000,
                   dropped_frames=7)
        self._rich(TWIN, 2, device=OTHER_DEVICE, watched_duration_ms=40_000,
                   hidden_duration_ms=0, rebuffer_count=0, rebuffer_duration_ms=9_000,
                   dropped_frames=7)
        summary = self._summary()
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["samples"], 4)
        self.assertEqual(summary["watched_duration_ms"], 116_000 + 40_000)
        self.assertEqual(summary["hidden_duration_ms"], 1_000)
        # One maximum per session, then the sessions are added: the big card cannot lend
        # its 9 000 ms to the small one, and a repeated total cannot be added twice.
        self.assertEqual(summary["rebuffer_count"], 2 + 0)
        self.assertEqual(summary["rebuffer_duration_ms"], 400 + 9_000)
        self.assertEqual(summary["dropped_frames"], 5 + 7)

    def test_the_released_final_report_still_wins_the_wall_clock(self):
        self._rich(SERIES, 1)
        self._rich(SERIES, 2)
        self._sparse(SERIES, 3)
        usage_stats.record_playback_quality_event(
            self.conn, session_id=SERIES, device_id=DEVICE, client_ip="203.0.113.77",
            user_agent="AdultHubFictionalClient/1.0", started=True, first_frame_ms=480,
            rebuffer_count=9, rebuffer_duration_ms=44_870, seek_resume_count=1,
            seek_resume_avg_ms=900, seek_instant_count=0, dropped_frames=3, retry_count=1,
            client_platform="web", playback_duration_ms=900_000)
        summary = self._summary()
        self.assertEqual(summary["sessions"], 1, "a session in both tables counts once")
        self.assertEqual(summary["completed_sessions"], 1)
        self.assertEqual(summary["open_sessions"], 0)
        self.assertEqual(summary["wall_duration_ms"], 900_000)
        self.assertEqual(summary["rebuffer_count"], 9)
        # The samples are the only place watched time is measured: the final report
        # cannot make it disappear, and cannot make it double either.
        self.assertEqual(summary["watched_duration_ms"], 116_000)


class QualityReportMergePgTests(pg_helper.PgTestCase):
    """Druga strona tego samego zdania: raport końcowy, jeden wiersz na sesję."""

    def _report(self, session, *, device=DEVICE, **over):
        """A released end-of-session report, written through the released insert."""
        values = {
            "started": True, "first_frame_ms": 600, "rebuffer_count": 2,
            "rebuffer_duration_ms": 9_000, "seek_resume_count": 1,
            "seek_resume_avg_ms": 700, "seek_instant_count": 0, "dropped_frames": 17,
            "retry_count": 1, "client_platform": "web", "video_id": MOVIE_A,
            "playback_duration_ms": 240_000, "post_cancel_bytes": 1_200,
        }
        values.update(over)
        return usage_stats.record_playback_quality_event(
            self.conn, session_id=session, device_id=device,
            client_ip="203.0.113.77", user_agent="AdultHubFictionalClient/1.0", **values)

    def _row(self, session, *, device=DEVICE):
        return self.conn.execute(
            "SELECT started, first_frame_ms, rebuffer_count, rebuffer_duration_ms,"
            " seek_resume_count, seek_resume_avg_ms, seek_instant_count, dropped_frames,"
            " retry_count, video_id, client_platform, playback_duration_ms,"
            " post_cancel_bytes, error_category, buffer_profile"
            " FROM resolver_playback_quality_events"
            " WHERE device_id = %s AND session_id = %s", (device, session)).fetchone()

    def _rows(self):
        return self.conn.execute(
            "SELECT count(*) FROM resolver_playback_quality_events").fetchone()[0]

    def test_a_partial_first_report_does_not_block_a_fuller_one(self):
        # A TV that reports the session before it has measured anything, then delivers
        # the real numbers on the same session_id after a restart.
        self._report(CLOSED, started=False, first_frame_ms=None, rebuffer_count=0,
                     rebuffer_duration_ms=0, seek_resume_count=0, seek_resume_avg_ms=None,
                     seek_instant_count=0, dropped_frames=0, retry_count=0,
                     client_platform=None, video_id=None, playback_duration_ms=None,
                     post_cancel_bytes=None)
        self._report(CLOSED)
        self.assertEqual(self._rows(), 1, "one session is still one row")
        row = self._row(CLOSED)
        self.assertTrue(row[0], "a session that once started is started")
        self.assertEqual(row[1], 600, "an unmeasured latency is filled, not skipped")
        self.assertEqual(row[2:5], (2, 9_000, 1))
        self.assertEqual(row[5], 700)
        self.assertEqual(row[7], 17)
        self.assertEqual(row[8], 1)
        self.assertEqual(row[9], MOVIE_A, "the material is recovered from the later report")
        self.assertEqual(row[10], "web")
        self.assertEqual(row[11], 240_000)
        self.assertEqual(row[12], 1_200)

    def test_a_second_report_never_adds_up_its_repeated_counters(self):
        self._report(CLOSED, rebuffer_count=3, rebuffer_duration_ms=500,
                     dropped_frames=10, seek_resume_count=2, retry_count=0,
                     playback_duration_ms=120_000)
        self._report(CLOSED, rebuffer_count=1, rebuffer_duration_ms=9_000,
                     dropped_frames=4, seek_resume_count=1, retry_count=2,
                     playback_duration_ms=240_000)
        self.assertEqual(self._rows(), 1)
        row = self._row(CLOSED)
        self.assertEqual(row[2], 3, "the largest cumulative counter wins, never the sum")
        self.assertEqual(row[3], 9_000)
        self.assertEqual(row[4], 2)
        self.assertEqual(row[7], 10)
        self.assertEqual(row[8], 2)
        self.assertEqual(row[11], 240_000)

    def test_a_measurement_is_never_reverted_by_a_later_report(self):
        self._report(CLOSED, first_frame_ms=600, seek_resume_avg_ms=700)
        self._report(CLOSED, first_frame_ms=None, seek_resume_avg_ms=None)
        row = self._row(CLOSED)
        self.assertEqual(row[1], 600, "a re-delivery that omits a latency keeps the measured one")
        self.assertEqual(row[5], 700)
        # An unmeasured value also stays unmeasured: filling in a number nobody took is
        # the failure this contract has always refused.
        self._report(SERIES, error_category=None, buffer_profile=None)
        self.assertEqual(self._row(SERIES)[13:15], (None, None))

    def test_a_second_card_on_one_session_id_is_not_merged(self):
        self._report(TWIN, video_id=MOVIE_A, rebuffer_count=2, rebuffer_duration_ms=9_000,
                     dropped_frames=17)
        self._report(TWIN, video_id=MOVIE_B, rebuffer_count=9, rebuffer_duration_ms=300,
                     dropped_frames=1)
        self.assertEqual(self._rows(), 1)
        row = self._row(TWIN)
        self.assertEqual(row[9], MOVIE_A, "two materials are never merged into one session")
        self.assertEqual(row[2:4], (2, 9_000))
        self.assertEqual(row[7], 17)
        # A different platform on the same device/session key is another client, not a
        # continuation of the first one.
        self._report(CLOSED, client_platform="web")
        self._report(CLOSED, client_platform="android_tv")
        self.assertEqual(self._row(CLOSED)[10], "web")

    def test_two_devices_with_one_session_id_stay_two_rows(self):
        self._report(TWIN, device=DEVICE, rebuffer_count=2)
        self._report(TWIN, device=OTHER_DEVICE, rebuffer_count=9, dropped_frames=44)
        self.assertEqual(self._rows(), 2, "device identity is part of the key, always")
        self.assertEqual(self._row(TWIN)[2], 2)
        self.assertEqual(self._row(TWIN, device=OTHER_DEVICE)[2], 9)

    def test_an_identical_replay_leaves_the_row_byte_for_byte_alone(self):
        self._report(CLOSED)
        first = self._row(CLOSED)
        ts = self.conn.execute(
            "SELECT ts FROM resolver_playback_quality_events WHERE session_id = %s",
            (CLOSED,)).fetchone()[0]
        self._report(CLOSED)
        self.assertEqual(self._row(CLOSED), first)
        self.assertEqual(self.conn.execute(
            "SELECT ts FROM resolver_playback_quality_events WHERE session_id = %s",
            (CLOSED,)).fetchone()[0], ts, "a replay must not re-date the session")

    def test_an_old_client_report_keeps_its_historical_shape(self):
        # v1 semantics: the validator hands absent counters over as the column defaults
        # (0) and absent latencies as NULL, and one report still lands as one row.
        v1 = {
            "started": False, "first_frame_ms": None, "rebuffer_count": 0,
            "rebuffer_duration_ms": 0, "seek_resume_count": 0, "seek_resume_avg_ms": None,
            "seek_instant_count": 0, "dropped_frames": 0, "retry_count": 0,
            "video_id": None, "client_platform": None, "playback_duration_ms": None,
            "post_cancel_bytes": None,
        }
        self._report(CLOSED, **v1)
        row = self._row(CLOSED)
        self.assertEqual(row[1], None)
        self.assertEqual(row[2:5], (0, 0, 0))
        self.assertEqual(row[9:13], (None, None, None, None))
        self.assertEqual(self._rows(), 1)
        # The old client then restarts and delivers what it actually measured.
        self._report(CLOSED, started=True, first_frame_ms=1_900, rebuffer_count=4,
                     rebuffer_duration_ms=12_000, dropped_frames=60, retry_count=3)
        row = self._row(CLOSED)
        self.assertTrue(row[0])
        self.assertEqual(row[1], 1_900)
        self.assertEqual(row[2:4], (4, 12_000))
        self.assertEqual(row[7], 60)
        self.assertEqual(self._rows(), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
