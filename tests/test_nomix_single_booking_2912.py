"""nomix: one usage row is booked by at most one session.

``recheck-result.md`` §5 reproduced the shape from the admin route: a usage row that carries
bytes but names no device, ``resolver/app.py:1227`` writing ``request.state.usage_device_id``
only where ``desktop_api.py:2336`` sets it.  The released window rule confirmed such a row on
*film* alone, so every parallel session of that film took it and a single 900 000 B transfer
became ``cohorts[].media.bytes = 1 800 000``.  The same leak opened wherever two sessions could
take one row on a signal neither holds alone: one player-chosen identifier carried by two
devices, one device with two parallel films, one film watched on two platforms.

The rule now attributes a row to a session only when no other session can take it, so a weak
signal is booked once or not at all - never twice.  Nothing is invented and nothing is dropped:
an unattributed row stays in ``background``, a session that stands alone keeps its bytes, and a
client that names its device keeps every byte it transferred.  A missing signal stays missing
rather than becoming a zero.

Offline throughout: no PostgreSQL (the PG half of this family is
``tests/test_final41_pg_gates_2912.py``), no network, no media, fictional identifiers.
"""

from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

from resolver import playback_session_diagnostics as diag
from resolver.playback_measurement import build_report

BASE = 1_767_000_000.0  # fixed window, so no assertion is time-dependent
WINDOW = {"window_start": BASE - 3600, "window_end": BASE + 3600}
FILM = "telegram:-1002003004005:7777:nomix-film"
OTHER_FILM = "telegram:-1002003004005:8888:nomix-other"
SID_A = "aaaaaaaa-1111-4111-8111-111111111111"
SID_B = "bbbbbbbb-2222-4222-8222-222222222222"
SID_SHARED = "cccccccc-3333-4333-8333-333333333333"
DESKTOP_UA = "AdultHub-Desktop/0.2.105 Tauri/wry"
TV_UA = "AdultHubTV/0.1.127 ExoPlayer/2.13.0 (SHIELD)"


def quality(device_id, platform, *, session_id=SID_SHARED, video_id=FILM, ts=BASE, **over):
    """One stored ``resolver_playback_quality_events`` row, in table shape."""
    row = {
        "ts": ts, "ts_epoch": ts, "session_id": session_id, "device_id": device_id,
        "user_agent": DESKTOP_UA if platform == "desktop" else TV_UA, "started": True,
        "first_frame_ms": 800, "rebuffer_count": 0, "rebuffer_duration_ms": 0,
        "seek_resume_count": 0, "seek_resume_avg_ms": None, "seek_instant_count": 0,
        "dropped_frames": 0, "retry_count": 0, "video_id": video_id,
        "client_platform": platform, "playback_duration_ms": 600_000,
        "post_cancel_bytes": None, "error_category": None, "buffer_profile": None,
        "bitrate_bps": None,
    }
    row.update(over)
    return row


def usage(bytes_sent, *, device_id="", session_id=None, video_id=FILM, ts=BASE, status=206,
          kind="playback"):
    """One stored ``resolver_usage_events`` row: the transfer the server actually booked."""
    return {"ts": ts, "ts_epoch": ts, "kind": kind, "video_id": video_id, "status": status,
            "bytes_sent": bytes_sent, "start_ms": 40, "device_id": device_id,
            "playback_session_id": session_id, "detail": ""}


def report(quality_rows, usage_rows):
    return build_report(list(quality_rows), [], list(usage_rows), **WINDOW)


def booked(payload):
    """Bytes the cohorts hold, across every cohort and platform, and what stayed background."""
    return (sum(cohort["media"]["bytes"] or 0 for cohort in payload["cohorts"]),
            payload["background"]["kinds"].get("playback", {}).get("bytes", 0))


class DeviceLessRowsAreNotSharedOut(unittest.TestCase):
    """The §5 counterexample, on the offline consumer."""

    def test_one_film_row_does_not_reach_every_parallel_session_of_that_film(self):
        payload = report([quality("dev-1", "desktop", session_id=SID_A),
                          quality("dev-2", "desktop", session_id=SID_B)],
                         [usage(900_000)])
        cohorts, background = booked(payload)
        self.assertEqual(900_000, background, "the transfer left the window")
        self.assertLessEqual(cohorts, background,
                             "one 900 000 B transfer was booked to parallel sessions twice")
        self.assertEqual(0, cohorts,
                         "the row names no device and no identifier, so it is nobody's alone")
        self.assertEqual(2, payload["totals"]["sessions"], "a session vanished with its bytes")

    def test_a_lone_viewers_row_without_a_device_still_belongs_to_it(self):
        # The cost of the rule is a contested row, never an unambiguous one: the admin route
        # streaming a film nobody else watched keeps its bytes and its window_only label.
        payload = report([quality("dev-1", "desktop", session_id=SID_A)], [usage(900_000)])
        cohort = payload["cohorts"][0]
        self.assertEqual(900_000, cohort["media"]["bytes"])
        self.assertEqual("window_only", cohort["correlation"]["by"])
        self.assertEqual(900_000, payload["background"]["kinds"]["playback"]["bytes"])

    def test_one_row_is_never_booked_across_platforms(self):
        payload = report([quality("dev-1", "desktop", session_id=SID_A),
                          quality("tv-1", "android_tv", session_id=SID_B)],
                         [usage(900_000)])
        cohorts, background = booked(payload)
        self.assertEqual(0, cohorts, "a set-top and a desktop were billed the same transfer")
        self.assertEqual(900_000, background)

    def test_a_device_holding_two_parallel_films_shares_its_unlabelled_transfer_with_neither(self):
        payload = report([quality("dev-1", "desktop", session_id=SID_A, video_id=FILM),
                          quality("dev-1", "desktop", session_id=SID_B, video_id=OTHER_FILM)],
                         [usage(900_000, device_id="dev-1", video_id="")])
        cohorts, background = booked(payload)
        self.assertEqual(0, cohorts, "two sessions of one device took the same range twice")
        self.assertEqual(900_000, background)

    def test_the_real_fleet_route_keeps_every_byte_it_named(self):
        # Nothing about a row that states its device and its identifier is contested, so the
        # fix must cost a released client nothing at all.
        payload = report([quality("dev-1", "desktop", session_id=SID_A),
                          quality("dev-2", "desktop", session_id=SID_B)],
                         [usage(400_000, device_id="dev-1", session_id=SID_A),
                          usage(500_000, device_id="dev-2", session_id=SID_B)])
        cohort = payload["cohorts"][0]
        self.assertEqual(900_000, cohort["media"]["bytes"])
        self.assertEqual("session_id", cohort["correlation"]["by"])
        self.assertEqual(0, cohort["correlation"]["shared_identifier_sessions"])

    def test_an_error_row_naming_one_identifier_stays_with_that_session(self):
        payload = report([quality("dev-1", "desktop", session_id=SID_A),
                          quality("dev-2", "desktop", session_id=SID_B)],
                         [usage(0, device_id="", session_id=SID_A, status=425)])
        cohort = payload["cohorts"][0]
        self.assertEqual(1, cohort["media"]["overload_requests"],
                         "a deferred attempt was booked to both sessions or to none")
        self.assertEqual(1, cohort["media"]["requests"])
        self.assertEqual("session_id", cohort["correlation"]["by"])


class ConflictingIdentifiersAreNotBookedTwice(unittest.TestCase):
    """A player-chosen identifier is a weak signal the moment two sessions carry it."""

    def test_an_identifier_two_devices_carry_does_not_bill_a_device_less_row_to_both(self):
        payload = report([quality("dev-1", "desktop", session_id=SID_SHARED),
                          quality("dev-2", "desktop", session_id=SID_SHARED)],
                         [usage(900_000, session_id=SID_SHARED)])
        cohorts, background = booked(payload)
        cohort = payload["cohorts"][0]
        self.assertEqual(0, cohorts, "one booking was kept by both carriers of the identifier")
        self.assertEqual(900_000, background)
        self.assertEqual(2, cohort["correlation"]["shared_identifier_sessions"],
                         "the collision stopped being published once the bytes were withheld")

    def test_the_same_identifier_on_two_films_keeps_the_traffic_each_film_states(self):
        payload = report([quality("dev-1", "desktop", session_id=SID_SHARED, video_id=FILM),
                          quality("tv-1", "android_tv", session_id=SID_SHARED,
                                  video_id=OTHER_FILM)],
                         [usage(400_000, session_id=SID_SHARED, video_id=FILM),
                          usage(500_000, session_id=SID_SHARED, video_id=OTHER_FILM)])
        by_platform = {cohort["client_platform"]: cohort["media"]["bytes"]
                       for cohort in payload["cohorts"]}
        self.assertEqual({"desktop": 400_000, "android_tv": 500_000}, by_platform,
                         "a row that states its film lost its own session")
        self.assertEqual(2, payload["totals"]["sessions"])
        self.assertEqual(900_000, payload["background"]["kinds"]["playback"]["bytes"])

    def test_a_replayed_report_is_one_claimant_not_a_rival_of_itself(self):
        # Storage keys the row on (device_id, session_id), so a re-delivery is the same session
        # repeating itself; treating it as a second claimant would withhold real traffic.
        payload = report([quality("dev-1", "desktop", session_id=SID_A),
                          quality("dev-1", "desktop", session_id=SID_A)],
                         [usage(900_000)])
        cohort = payload["cohorts"][0]
        self.assertEqual(1, payload["totals"]["sessions"])
        self.assertEqual(900_000, cohort["media"]["bytes"])


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Answers the two queries ``read_playback_sessions`` issues, by SQL keyword."""

    def __init__(self, quality_rows, usage_rows):
        self._quality, self._usage = quality_rows, usage_rows

    def execute(self, sql, *args, **kwargs):
        if "resolver_playback_quality_events" in sql:
            return _FakeResult(self._quality)
        if "resolver_usage_events" in sql:
            return _FakeResult(self._usage)
        raise AssertionError("unexpected query")


class ThePanelBooksEachRowOnceToo(unittest.TestCase):
    """``read_playback_sessions`` runs the same rule, so it cannot show the row twice either."""

    @staticmethod
    def _quality_row(session_id, device_id, *, video_id=FILM, ts=BASE):
        # 22 columns, matching the panel's SELECT (indices 0..21).
        return [None, ts, session_id, device_id, DESKTOP_UA, True, 800, 0, 0, 0, None, 0, 0, 0,
                video_id, "desktop", 600_000, None, None, None, None, "Sample"]

    @staticmethod
    def _usage_row(bytes_sent, *, device_id="", session_id=None, video_id=FILM, ts=BASE):
        # 9 columns, matching the panel's usage SELECT (indices 0..8).
        return [ts, "playback", video_id, 206, bytes_sent, 40, device_id, session_id, None]

    def _payload(self, quality_rows, usage_rows):
        with patch.object(diag, "_current_server_snapshot", return_value={}):
            return diag.read_playback_sessions(_FakeConn(quality_rows, usage_rows),
                                               limit=25, offset=0)

    def test_two_sessions_of_one_film_do_not_each_show_the_device_less_transfer(self):
        payload = self._payload(
            [self._quality_row(SID_A, "dev-1"), self._quality_row(SID_B, "dev-2")],
            [self._usage_row(900_000)])
        shown = sum(session["server_bytes_sent"] for session in payload["sessions"])
        self.assertLessEqual(shown, 900_000,
                             "the panel billed one 900 000 B transfer to both sessions")
        self.assertEqual(2, payload["summary"]["sessions"], "a session disappeared from the list")

    def test_a_single_session_keeps_its_unlabelled_transfer_in_the_panel(self):
        payload = self._payload([self._quality_row(SID_A, "dev-1")], [self._usage_row(900_000)])
        self.assertEqual(900_000, payload["sessions"][0]["server_bytes_sent"])


class TheRuleHoldsOnItsOwn(unittest.TestCase):
    """The invariant lives in one function, so it can be pinned without a report around it."""

    def test_a_row_two_sessions_take_is_booked_by_neither_and_one_claimant_keeps_it(self):
        rows = [usage(900_000)]
        mine = {"session_id": SID_A, "device_id": "dev-1", "video_id": FILM, "ended_epoch": BASE,
                "duration_ms": 600_000}
        rival = {"session_id": SID_B, "device_id": "dev-2", "video_id": FILM, "ended_epoch": BASE,
                 "duration_ms": 600_000}
        self.assertEqual({0: rows}, diag.attribute_usage_rows(rows, {0: mine}))
        self.assertEqual({0: [], 1: []}, diag.attribute_usage_rows(rows, {0: mine, 1: rival}))
        # The same stored session handed in twice is one claimant, not a collision.
        self.assertEqual({0: rows, 1: rows},
                         diag.attribute_usage_rows(rows, {0: mine, 1: dict(mine)}))

    def test_an_absent_device_is_not_read_as_a_device_that_matches(self):
        # ``device_id = ""`` claims nothing, so a row naming a real device is not handed to the
        # session that states no device on the strength of two empty strings agreeing - and the
        # session that does name that device still gets its own traffic.
        rows = [usage(900_000, device_id="dev-1", video_id="")]
        blank = {"session_id": SID_A, "device_id": "", "video_id": FILM, "ended_epoch": BASE,
                 "duration_ms": 600_000}
        named = {"session_id": SID_B, "device_id": "dev-1", "video_id": FILM, "ended_epoch": BASE,
                 "duration_ms": 600_000}
        self.assertEqual({0: [], 1: rows}, diag.attribute_usage_rows(rows, {0: blank, 1: named}))


if __name__ == "__main__":
    unittest.main()
