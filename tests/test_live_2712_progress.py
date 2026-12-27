"""Contract tests for in-playback telemetry samples (live web telemetry, 27.12).

Database-free by design: this module proves the payload contract, the throttle, the
discovery hint a client needs before it may send a sample at all, and that the new
path cannot reach the released table.  The real write -> read round trip lives in
``tests/test_live_2712_progress_pg.py``.

Every identifier here is FICTIONAL; no viewer, device or film is described.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import resolver.desktop_api as desktop_api
from common.migrations import m0061_playback_progress_events as m0061
from resolver.desktop_api import BoundedValidationError

SESSION = "0123456789abcdef-0123456789abcdef"


def _sample(**overrides):
    """One mid-playback report as the web player sends it (fictional numbers)."""
    payload = {
        "report_kind": "progress",
        "metrics_version": 2,
        "session_id": SESSION,
        "report_seq": 1,
        "started": True,
        "client_platform": "web",
        "playback_duration_ms": 60_000,
        "watched_duration_ms": 58_000,
        "hidden_duration_ms": 0,
        "rebuffer_count": 1,
        "rebuffer_duration_ms": 400,
        "seek_resume_count": 0,
        "seek_instant_count": 0,
        "dropped_frames": 3,
    }
    payload.update(overrides)
    for key, value in list(payload.items()):
        if value is None:
            payload.pop(key)
    return payload


class ProgressValidationTests(unittest.TestCase):
    def test_a_plain_sample_keeps_only_what_was_measured(self):
        session_id, seq, values = desktop_api._validate_playback_progress_payload(_sample())
        self.assertEqual(session_id, SESSION)
        self.assertEqual(seq, 1)
        self.assertEqual(values["watched_duration_ms"], 58_000)
        # An omitted quantity is absent, never a zero: a later aggregate must be able
        # to tell "not measured" from "measured as nothing".
        self.assertNotIn("first_frame_ms", values)
        self.assertNotIn("stall_open_ms", values)
        self.assertNotIn("error_category", values)

    def test_a_measured_zero_survives(self):
        _sid, _seq, values = desktop_api._validate_playback_progress_payload(
            _sample(hidden_duration_ms=0, first_frame_ms=0))
        self.assertEqual(values["hidden_duration_ms"], 0)
        self.assertEqual(values["first_frame_ms"], 0)

    def test_explicit_null_is_the_same_as_omitted(self):
        _sid, _seq, values = desktop_api._validate_playback_progress_payload(
            _sample(watched_duration_ms=None))
        self.assertNotIn("watched_duration_ms", values)

    def test_an_open_stall_must_say_what_it_is(self):
        # The incident asked to tell a seek pause from a buffering pause apart, so a
        # half-reported stall is refused instead of guessed at.
        for payload in (_sample(stall_open_ms=1200), _sample(stall_cause="seek")):
            with self.subTest(payload=sorted(payload)):
                with self.assertRaises(BoundedValidationError) as ctx:
                    desktop_api._validate_playback_progress_payload(payload)
                self.assertIn("together", str(ctx.exception))

        _sid, _seq, values = desktop_api._validate_playback_progress_payload(
            _sample(stall_open_ms=1200, stall_cause="seek", stall_seek_ms=1200))
        self.assertEqual(values["stall_cause"], "seek")
        self.assertEqual(values["stall_open_ms"], 1200)

    def test_the_cause_vocabulary_matches_the_migration(self):
        self.assertEqual(set(m0061.STALL_CAUSES), set(desktop_api._PROGRESS_STALL_CAUSES))

    def test_a_stored_column_has_a_validator_and_a_column(self):
        # A name the insert would write but the API never validates (or the other way
        # round) is how a telemetry endpoint turns into a 500.
        from resolver import usage_stats

        columns = set(usage_stats._PROGRESS_COLUMNS)
        self.assertEqual(set(desktop_api._PROGRESS_INT_LIMITS) - columns, set())
        for name in (set(desktop_api._PROGRESS_INT_LIMITS) | {"stall_cause", "client_platform",
                                                              "error_category"}):
            self.assertIn(name, columns, f"{name} has no column to be stored in")
        for column in columns - {"session_id", "device_id", "report_seq"}:
            self.assertIn(
                column, set(desktop_api._PROGRESS_INT_LIMITS) | {"stall_cause", "client_platform",
                                                                 "error_category", "started"},
                f"{column} can never be filled from a report",
            )

    def test_unusable_samples_are_refused_by_name(self):
        refusals = {
            "v1": _sample(metrics_version=1),
            "no version": _sample(metrics_version=None),
            "seq 0": _sample(report_seq=0),
            "seq huge": _sample(report_seq=desktop_api._PROGRESS_MAX_SEQ + 1),
            "seq text": _sample(report_seq="1"),
            "seq bool": _sample(report_seq=True),
            "negative": _sample(watched_duration_ms=-1),
            "too big": _sample(rebuffer_duration_ms=43_200_001),
            "bool counter": _sample(rebuffer_count=True),
            "unknown cause": _sample(stall_cause="buffering", stall_open_ms=1),
            "unknown platform": _sample(client_platform="ios"),
            "unknown category": _sample(error_category="mystery"),
            "started text": _sample(started="yes"),
            "short session": _sample(session_id="abc"),
            "no session": _sample(session_id=None),
        }
        for name, payload in refusals.items():
            with self.subTest(case=name):
                with self.assertRaises(BoundedValidationError):
                    desktop_api._validate_playback_progress_payload(payload)

    def test_no_progress_sample_can_carry_an_identifier_or_a_secret(self):
        # Titles, URLs, IPs and tokens are not merely dropped: there is no column and
        # no accepted key, so a future client change cannot start sending them here.
        from resolver import usage_stats

        joined = " ".join(usage_stats._PROGRESS_COLUMNS).lower()
        for forbidden in ("ip", "user_agent", "video", "title", "url", "token", "detail"):
            self.assertNotIn(forbidden, joined, f"progress columns must not hold {forbidden}")
        for payload in (_sample(client_ip="203.0.113.77"), _sample(video_id="fake"),
                        _sample(user_agent="Mozilla/5.0"), _sample(url="https://example.invalid")):
            _sid, _seq, values = desktop_api._validate_playback_progress_payload(payload)
            self.assertEqual(
                set(values) - set(usage_stats._PROGRESS_COLUMNS), set(),
                f"{sorted(payload)} smuggled a key into the stored values")


class ThrottleTests(unittest.TestCase):
    def setUp(self):
        desktop_api._reset_playback_progress_throttle()
        self.addCleanup(desktop_api._reset_playback_progress_throttle)

    def test_two_samples_inside_the_interval_cost_one_write(self):
        self.assertTrue(desktop_api._progress_write_allowed("d", "s", now=100.0))
        self.assertFalse(desktop_api._progress_write_allowed("d", "s", now=101.0))
        self.assertTrue(desktop_api._progress_write_allowed("d", "s", now=100.0
                                                            + desktop_api._PROGRESS_MIN_INTERVAL_SECONDS))

    def test_one_fast_session_cannot_stall_another(self):
        desktop_api._progress_write_allowed("d", "s1", now=100.0)
        self.assertTrue(desktop_api._progress_write_allowed("d", "s2", now=100.1))
        self.assertTrue(desktop_api._progress_write_allowed("d2", "s1", now=100.1))

    def test_a_session_has_a_total_budget(self):
        key = ("d", "s")
        desktop_api._progress_last_write[key] = (
            100.0, desktop_api._PROGRESS_SESSION_BUDGET)
        self.assertFalse(desktop_api._progress_write_allowed("d", "s", now=10_000.0))

    def test_state_does_not_grow_with_sessions(self):
        for index in range(desktop_api._PROGRESS_TRACKED_SESSIONS * 2):
            desktop_api._progress_write_allowed("d", f"session-{index}", now=float(index))
        self.assertLessEqual(len(desktop_api._progress_last_write),
                             desktop_api._PROGRESS_TRACKED_SESSIONS)

    def test_the_budget_covers_a_long_session_at_the_fastest_client_cadence(self):
        # The player samples every 60 s while things are fine and every 15 s while a
        # stall is open, and one session is capped at eight hours of telemetry.  A
        # server guard that fired inside that window would cut off exactly the long,
        # stalling sessions this feature exists to observe, and a server interval
        # shorter than the fastest client period would reject honest samples.
        fastest_client_period_seconds = 15
        longest_session_seconds = 8 * 60 * 60
        self.assertGreaterEqual(desktop_api._PROGRESS_SESSION_BUDGET,
                                longest_session_seconds // fastest_client_period_seconds)
        self.assertLessEqual(desktop_api._PROGRESS_MIN_INTERVAL_SECONDS,
                             fastest_client_period_seconds)


class RouteTests(unittest.TestCase):
    def _drive(self, payload, *, stored=True, records=None, device_id="web-1"):
        connection = Mock()
        connection.commit = Mock()
        connection.close = Mock()
        session = {"device_id": device_id, "session_id": "auth-session"}

        def _record(*_args, **kwargs):
            if records is not None:
                records.append(kwargs)
            return stored

        async def run():
            with patch.object(desktop_api, "_parse_json_object",
                              new=AsyncMock(return_value=(payload, None))), \
                patch.object(desktop_api, "_db_connection",
                             new=Mock(return_value=connection)), \
                patch.object(desktop_api, "_verify_client_session",
                             new=Mock(return_value=session)), \
                patch.object(desktop_api, "record_playback_progress_event",
                             new=Mock(side_effect=_record)), \
                patch.object(desktop_api, "record_playback_quality_event",
                             new=Mock(side_effect=AssertionError(
                                 "a progress sample must not touch the released table"))), \
                patch.object(desktop_api, "client_from_request",
                             new=Mock(side_effect=AssertionError(
                                 "a progress sample must not resolve client_ip"))):
                desktop_api._reset_playback_progress_throttle()
                return await desktop_api.post_playback_quality(
                    Mock(state=Mock(), headers={"authorization": "Bearer token"}))

        return asyncio.run(run())

    def test_a_progress_sample_lands_in_the_progress_table_only(self):
        records = []
        response = self._drive(_sample(), records=records)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body), {"ok": True, "stored": True})
        self.assertEqual(records[0]["session_id"], SESSION)
        self.assertEqual(records[0]["device_id"], "web-1")
        self.assertEqual(records[0]["report_seq"], 1)
        self.assertEqual(records[0]["watched_duration_ms"], 58_000)

    def test_a_retransmitted_sample_is_a_success_without_a_second_row(self):
        response = self._drive(_sample(), stored=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body), {"ok": True, "stored": False})

    def test_a_throttled_sample_is_a_back_pressure_answer(self):
        payload = _sample()
        with patch.object(desktop_api, "_progress_write_allowed", new=Mock(return_value=False)):
            response = self._drive(payload)
        self.assertEqual(response.status_code, 429)
        body = json.loads(response.body)
        self.assertIs(body["ok"], False)
        self.assertIn("retry_after_seconds", body)

    def test_a_final_report_still_takes_the_released_path(self):
        records = []
        connection = Mock()
        connection.commit = Mock()
        connection.close = Mock()
        final = {key: value for key, value in _sample().items() if key != "report_kind"}
        final["retry_count"] = 0

        async def run():
            with patch.object(desktop_api, "_parse_json_object",
                              new=AsyncMock(return_value=(final, None))), \
                patch.object(desktop_api, "_db_connection",
                             new=Mock(return_value=connection)), \
                patch.object(desktop_api, "_verify_client_session",
                             new=Mock(return_value={"device_id": "web-1", "session_id": "auth"})), \
                patch.object(desktop_api, "record_playback_quality_event",
                             new=Mock(side_effect=lambda *a, **kw: records.append(kw))), \
                patch.object(desktop_api, "record_playback_progress_event",
                             new=Mock(side_effect=AssertionError(
                                 "a final report must not be stored as a sample"))):
                return await desktop_api.post_playback_quality(
                    Mock(state=Mock(), headers={"authorization": "Bearer token"}))

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body), {"ok": True})
        self.assertEqual(records[0]["session_id"], SESSION)
        self.assertEqual(records[0]["rebuffer_count"], 1)

    def test_an_unknown_report_kind_keeps_the_released_meaning(self):
        # Only "progress" switches paths.  A client that invents a kind gets the
        # behaviour that exists today - the report is read as a final summary - so the
        # new discriminator cannot quietly redefine what an old payload means.
        records = []
        payload = _sample(report_kind="hourly")
        payload.pop("report_seq")
        payload["retry_count"] = 0
        connection = Mock()
        connection.close = Mock()

        async def run():
            with patch.object(desktop_api, "_parse_json_object",
                              new=AsyncMock(return_value=(payload, None))), \
                patch.object(desktop_api, "_db_connection", new=Mock(return_value=connection)), \
                patch.object(desktop_api, "_verify_client_session",
                             new=Mock(return_value={"device_id": "web-1", "session_id": "a"})), \
                patch.object(desktop_api, "record_playback_quality_event",
                             new=Mock(side_effect=lambda *a, **kw: records.append(kw))), \
                patch.object(desktop_api, "record_playback_progress_event",
                             new=Mock(side_effect=AssertionError("must not store a sample"))):
                return await desktop_api.post_playback_quality(
                    Mock(state=Mock(), headers={"authorization": "Bearer token"}))

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(records), 1)

    def test_a_non_object_report_kind_cannot_reach_the_sample_path(self):
        for kind in (True, 1, ["progress"], {"k": "progress"}):
            with self.subTest(kind=kind):
                with patch.object(desktop_api, "_post_playback_progress",
                                  new=AsyncMock(side_effect=AssertionError("must not run"))):
                    response = self._drive(_sample(report_kind=kind))
                self.assertEqual(response.status_code, 400,
                                 "a malformed kind is read as a final report, and that one "
                                 "is missing the counters v2 requires")

    def _record_device_key(self, payload, stored_in):
        """Drive one report through the endpoint and return the device_id it stored."""
        connection = Mock()
        connection.close = Mock()

        stored = []

        def _store(_conn, **kwargs):
            stored.append(kwargs["device_id"])
            return True

        async def run():
            with patch.object(desktop_api, "_parse_json_object",
                              new=AsyncMock(return_value=(payload, None))), \
                patch.object(desktop_api, "_db_connection",
                             new=Mock(return_value=connection)), \
                patch.object(desktop_api, "_verify_client_session",
                             new=Mock(return_value={"device_id": "default-device",
                                                    "session_id": "auth-session"})), \
                patch.object(desktop_api, "client_from_request",
                             new=Mock(return_value=("203.0.113.77", "fictional-ua"))), \
                patch.object(desktop_api, stored_in, new=Mock(side_effect=_store)):
                desktop_api._reset_playback_progress_throttle()
                await desktop_api.post_playback_quality(
                    Mock(state=Mock(), headers={"authorization": "Bearer token"}))

        asyncio.run(run())
        self.assertEqual(len(stored), 1, f"{stored_in} did not run once")
        return stored[0]

    def test_the_device_key_matches_the_final_report_derivation(self):
        # The two tables are joined on (device_id, session_id), so a session whose
        # token has no device id must hash to the same synthetic key in both paths.
        final = {key: value for key, value in _sample().items() if key != "report_kind"}
        final["retry_count"] = 0
        sample_key = self._record_device_key(_sample(), "record_playback_progress_event")
        final_key = self._record_device_key(final, "record_playback_quality_event")
        self.assertEqual(sample_key, final_key)
        self.assertTrue(sample_key.startswith("session:"))


class DiscoveryTests(unittest.TestCase):
    def test_version_advertises_the_progress_contract(self):
        async def run():
            return await desktop_api.get_version_discovery()

        payload = json.loads(asyncio.run(run()).body)
        self.assertEqual(payload["capabilities"]["playback_quality_progress"],
                         desktop_api.PLAYBACK_QUALITY_PROGRESS_VERSION)
        self.assertEqual(payload["capabilities"]["playback_quality_metrics_version"], 2)

    def test_the_migration_is_registered_and_reversible(self):
        from common.migrations.runner import APPLICATION_TABLES, MIGRATIONS

        by_version = {migration.version: migration for migration in MIGRATIONS}
        self.assertIn(61, by_version)
        self.assertEqual(by_version[61].name, m0061.migration.name)
        self.assertIsNotNone(by_version[61].revert_fn)
        self.assertIn(m0061.TABLE, APPLICATION_TABLES)
        self.assertEqual(MIGRATIONS[-1].version, 61)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
