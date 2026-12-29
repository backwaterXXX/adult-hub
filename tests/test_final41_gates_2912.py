"""final41 gates: the two check41 blockers, on the circulation a released player really takes.

``check41-result.md`` named the blockers in the measurement consumer, and
``tests/test_metricfix_contract_2912.py`` pins them from assembled rows. This module differs in
where it starts: every case here drives the released ingest route
(``resolver.desktop_api.post_playback_quality``) end to end and, for the cancel ledger, the real
``ParallelTelegramStreamManager``, so a body, the server's own booking, the stored row and the
report are read in one pass rather than handed to the reader already in table shape. That is the
only way the three places a collision can leak - the cancel ledger, the first-write merge and the
cohort aggregates - are covered by the same bytes.

Fictional throughout: RFC 5737 addresses, invented identifiers, gated fake fetches. No network,
no media file, no PostgreSQL (the schema half lives in ``test_final41_pg_gates_2912.py``).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

import resolver.desktop_api as desktop_api
import resolver.telegram_stream as telegram_stream
from common import transfer_priority
from resolver import playback_measurement as measure
from resolver.transfer_metrics import get_transfer_metrics

BASE = 1_767_000_000.0  # fixed window start, so no assertion is time-dependent
WINDOW = {"window_start": BASE, "window_end": BASE + 7200}
IP = "203.0.113.41"  # RFC 5737 documentation range
DESKTOP_UA = "AdultHub-Desktop/0.2.104 Tauri/wry"
WEB_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/131.0.0.0 Safari/537.36")
TV_UA = "AdultHubTV/0.1.127 ExoPlayer/2.13.0 (SHIELD)"
VIDEO = "telegram:-1002003004005:7777:fictional-only"

#: ``crates/app/src/playback/quality_report.rs`` for a clean session, with the three
#: ``skip_serializing_if = "Option::is_none"`` counters removed because ``from_stats`` left
#: them ``None``: this is the body desktop 0.2.104 puts on the wire, gaps included.
DESKTOP_V1_WITH_GAPS = {
    "session_id": "aa000000-0000-4000-8000-0000000000c3",
    "client_platform": "desktop",
    "metrics_version": 1,
    "started": True,
    "first_frame_ms": 320,
    "rebuffer_count": 0,
    "rebuffer_duration_ms": 0,
    "seek_resume_count": 1,
    "seek_resume_avg_ms": 190,
    "playback_duration_ms": 3_600_000,
    "bitrate_bps": 3_000_000,
}

#: ``static/player.js`` builds every counter through ``boundedCount``, so a web 0 was counted.
WEB_V2_STATED_ZEROS = {
    "session_id": "aa000000-0000-4000-8000-0000000000a1",
    "client_platform": "web",
    "metrics_version": 2,
    "started": True,
    "first_frame_ms": 320,
    "rebuffer_count": 0,
    "rebuffer_duration_ms": 0,
    "seek_resume_count": 0,
    "seek_resume_avg_ms": None,
    "seek_instant_count": 0,
    "dropped_frames": 0,
    "retry_count": 0,
    "playback_duration_ms": 3_600_000,
    "bitrate_bps": 3_000_000,
    "error_category": None,
}

#: ``AdultHubDto.PlaybackQualityReportDto`` with non-nullable counters: every zero is on the wire.
TV_V1_STATED_ZEROS = {
    "session_id": "aa000000-0000-4000-8000-0000000000b2",
    "client_platform": "android_tv",
    "metrics_version": 1,
    "started": True,
    "first_frame_ms": 0,
    "rebuffer_count": 0,
    "rebuffer_duration_ms": 0,
    "seek_resume_count": 0,
    "seek_resume_avg_ms": 0,
    "seek_instant_count": 0,
    "dropped_frames": 0,
    "retry_count": 0,
    "video_id": VIDEO,
    "playback_duration_ms": 3_600_000,
    "bitrate_bps": 6_000_000,
}

BLOCK = 1024
TOTAL_BLOCKS = 64
TOTAL = BLOCK * TOTAL_BLOCKS
LEDGER_SID = "7f3a9c1e-2b48-4d0a-9e61-00000final9"
LEDGER_KEY = "tg:chan:1:doc:65536"


def identifier(tail: str) -> str:
    return f"7c1f2a34-5b6c-4d7e-8f90-{tail:0>12x}"


def _row(kwargs, *, device_id, user_agent, ts, over):
    row = dict.fromkeys(measure.QUALITY_COLUMNS)
    row.update({"ts": ts, "user_agent": user_agent})
    row.update(kwargs)
    row.update(over)
    return row


async def ingest_async(payload, *, device_id, user_agent, ledger=None):
    """One report through the released route, returning the row it handed to storage.

    ``ledger`` stands in for the process stream manager exactly the way the route meets it
    (``_server_post_cancel_bytes`` reads ``session_post_cancel_bytes`` off it), so the number the
    server books is a number a real cancellation produced rather than one assembled here.
    """
    records: list[dict] = []
    manager = ledger if ledger is not None else SimpleNamespace()
    with patch.object(desktop_api, "_parse_json_object",
                      new=AsyncMock(return_value=(dict(payload), None))), \
        patch.object(desktop_api, "_db_connection", new=Mock(return_value=Mock())), \
        patch.object(desktop_api, "_verify_client_session",
                     new=Mock(return_value={"device_id": device_id, "session_id": "auth"})), \
        patch.object(desktop_api, "record_playback_quality_event",
                     new=Mock(side_effect=lambda *a, **kw: records.append(kw))), \
        patch.object(desktop_api, "client_from_request",
                     new=Mock(return_value=(IP, user_agent))), \
        patch("resolver.providers.telegram_download._global_stream_manager", manager):
        response = await desktop_api.post_playback_quality(
            Mock(state=Mock(), headers={"authorization": "Bearer token"}))
    return records[0] if records else None, response


def ingest(payload, **over):
    return asyncio.run(ingest_async(payload, **over))


async def stored_async(payload, *, device_id, user_agent, ts=BASE + 600, ledger=None, **over):
    kwargs, response = await ingest_async(payload, device_id=device_id, user_agent=user_agent,
                                          ledger=ledger)
    assert response.status_code == 200, response.body
    assert kwargs is not None, "the released route refused a body it must store"
    return _row(kwargs, device_id=device_id, user_agent=user_agent, ts=ts, over=over)


def stored(payload, *, device_id, user_agent, ts=BASE + 600, ledger=None, **over):
    """The same report through the route, in table shape (see ``stored_async``)."""
    return asyncio.run(stored_async(payload, device_id=device_id, user_agent=user_agent,
                                    ts=ts, ledger=ledger, **over))


def usage(session_id, *, device_id, video_id=VIDEO, sent=400_000, status=206,
          ts=BASE + 120, kind="playback"):
    return {"ts": ts, "kind": kind, "video_id": video_id, "status": status,
            "bytes_sent": sent, "start_ms": 140, "device_id": device_id,
            "playback_session_id": session_id}


def report(quality_rows=(), sample_rows=(), usage_rows=(), **over):
    return measure.build_report(list(quality_rows), list(sample_rows), list(usage_rows),
                                **WINDOW, **over)


def only(payload, platform):
    matches = [row for row in payload["cohorts"] if row["client_platform"] == platform]
    assert len(matches) == 1, f"{platform}: {len(matches)} cohorts"
    return matches[0]


class ReleasedCirculationKeepsGapAndZeroApart(unittest.TestCase):
    """Blocker 1, read from the route rather than from an assembled row."""

    def test_one_window_keeps_a_v1_gap_and_a_stated_zero_in_different_columns(self):
        rows = [stored(DESKTOP_V1_WITH_GAPS, device_id="desk-a", user_agent=DESKTOP_UA),
                stored(WEB_V2_STATED_ZEROS, device_id="web-a", user_agent=WEB_UA)]
        # The premise, pinned where it happens: the v1 route fills the column default.
        for name in ("seek_instant_count", "dropped_frames", "retry_count"):
            self.assertEqual(0, rows[0][name], f"{name} was not defaulted by the route")
            self.assertEqual(0, rows[1][name], f"{name} is stated by web's own body")
        payload = report(quality_rows=rows)
        desktop, web = only(payload, "desktop"), only(payload, "web")

        # Desktop never measured those three, so no cohort sum may claim zero of them.
        for name, value in (("seek_instant", desktop["seek"]["seek_instant_count"]),
                            ("dropped_frames", desktop["dropped_frames"]),
                            ("retry_count", desktop["retry_count"])):
            self.assertIsNone(value, f"{name} reached the aggregate as an invented zero")
        self.assertEqual(
            {"dropped_frames": 1, "retry_count": 1, "seek_instant_count": 1},
            desktop["excluded_counters"]["columns"])
        self.assertEqual(1, desktop["excluded_counters"]["sessions"])
        self.assertEqual(0.0, desktop["coverage"]["counters"])
        self.assertEqual({"counters_partly_stated": 1}, desktop["counters_evidence"])
        self.assertEqual("contract_unrecorded", desktop["report_format"])

        # The counters desktop does state keep their real zeros, and its seconds stay counted.
        self.assertEqual(0, desktop["rebuffer"]["count"])
        self.assertEqual(1, desktop["seek"]["seek_resume_count"])
        self.assertEqual(1.0, desktop["coverage"]["denominator"])

        # Web stated every counter, so its zeros are measurements and stay in the sums.
        for name, value in (("seek_instant", web["seek"]["seek_instant_count"]),
                            ("dropped_frames", web["dropped_frames"]),
                            ("retry_count", web["retry_count"])):
            self.assertEqual(0, value, f"{name}: a stated zero was discarded")
        self.assertEqual(0, web["excluded_counters"]["sessions"])
        self.assertEqual({}, web["excluded_counters"]["columns"])
        self.assertEqual(1.0, web["coverage"]["counters"])
        self.assertEqual({"counters_stated": 1}, web["counters_evidence"])
        self.assertEqual(1, web["first_frame"]["samples_certified"])

    def test_a_family_that_states_every_counter_keeps_its_zero_even_with_a_booked_cancellation(self):
        # The server books ``post_cancel_bytes`` for either route, so a TV zero must not be
        # read as a fabrication once a cancellation was accounted.
        row = stored(TV_V1_STATED_ZEROS, device_id="tv-a", user_agent=TV_UA,
                     post_cancel_bytes=0)
        cohort = only(report(quality_rows=[row]), "android_tv")
        self.assertEqual(0, cohort["dropped_frames"])
        self.assertEqual(0, cohort["retry_count"])
        self.assertEqual(1, cohort["cancellation"]["sessions_reporting_post_cancel"])
        self.assertEqual(0, cohort["cancellation"]["post_cancel_bytes"])
        self.assertEqual(0, cohort["excluded_counters"]["sessions"])

    def test_a_v2_body_that_omits_a_counter_never_reaches_storage_as_a_zero(self):
        # Why no stored v2 row can prove its own version, and why the fix is per column: the
        # v2 route refuses the whole report instead of defaulting the counter away.
        incomplete = {key: value for key, value in WEB_V2_STATED_ZEROS.items()
                      if key != "dropped_frames"}
        kwargs, response = ingest(incomplete, device_id="web-a", user_agent=WEB_UA)
        self.assertEqual(400, response.status_code, response.body)
        self.assertIsNone(kwargs, "a refused v2 report still wrote a row")

    def test_an_unknown_family_states_nothing_about_its_zeros(self):
        body = {key: value for key, value in DESKTOP_V1_WITH_GAPS.items()
                if key != "client_platform"}
        row = stored(body, device_id="desk-b", user_agent="fictional-agent/9")
        cohort = only(report(quality_rows=[row]), "unknown")
        self.assertEqual({"default_possible": 1}, cohort["counters_evidence"])
        self.assertIsNone(cohort["dropped_frames"])
        self.assertEqual(0.0, cohort["coverage"]["counters"])
        self.assertEqual(1, cohort["excluded_counters"]["sessions"])


class ServersBookingIsFirstWrite(unittest.TestCase):
    """The ingest books its own number only where the client stated none."""

    def test_a_client_that_named_the_number_is_never_overwritten_by_the_server(self):
        ledger = SimpleNamespace(session_post_cancel_bytes=lambda _sid: 40_000)
        payload = {**WEB_V2_STATED_ZEROS, "post_cancel_bytes": 7, "error_category": "none"}
        row = stored(payload, device_id="web-a", user_agent=WEB_UA, ledger=ledger)
        self.assertEqual(7, row["post_cancel_bytes"])

    def test_the_servers_booking_lands_only_in_the_gap_the_client_left(self):
        ledger = SimpleNamespace(session_post_cancel_bytes=lambda _sid: 40_000)
        row = stored(WEB_V2_STATED_ZEROS, device_id="web-a", user_agent=WEB_UA, ledger=ledger)
        self.assertEqual(40_000, row["post_cancel_bytes"])
        cohort = only(report(quality_rows=[row]), "web")
        self.assertEqual(40_000, cohort["cancellation"]["post_cancel_bytes"])

    def test_a_ledger_that_measured_nothing_leaves_the_column_null_not_zero(self):
        ledger = SimpleNamespace(session_post_cancel_bytes=lambda _sid: None)
        row = stored(WEB_V2_STATED_ZEROS, device_id="web-a", user_agent=WEB_UA, ledger=ledger)
        self.assertIsNone(row["post_cancel_bytes"])
        cohort = only(report(quality_rows=[row]), "web")
        self.assertEqual(0, cohort["cancellation"]["sessions_reporting_post_cancel"])
        self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"])


class CollisionsSeparateInEveryLedger(unittest.IsolatedAsyncioTestCase):
    """Blocker 2 in all three places a shared identifier can leak: ledger, first write, sums."""

    async def asyncSetUp(self) -> None:
        get_transfer_metrics().reset()
        self.mgr = telegram_stream.ParallelTelegramStreamManager(
            workers=2, global_workers=6, block_size=BLOCK, read_ahead_bytes=4 * BLOCK,
            max_cache_bytes=16 * 1024 * 1024, cache_ttl_seconds=300.0,
            download_timeout_seconds=30.0, timeout_retries=0)
        self.addCleanup(self._close_manager)

    async def _close_manager(self) -> None:
        await self.mgr.close()

    def _fetch(self, auto):
        class _Gated:
            def __init__(self):
                self.gates = {}

            async def __call__(self, offset, length):
                blk = offset // BLOCK
                gate = self.gates.setdefault(blk, asyncio.Event())
                if blk in auto:
                    gate.set()
                get_transfer_metrics().add_provider_payload(length, "playback")
                await gate.wait()
                return bytes((blk * 31 + i) % 251 for i in range(length))

            def release(self):
                for gate in self.gates.values():
                    gate.set()

        return _Gated()

    async def _stream(self, fetch):
        with transfer_priority.playback_session_id_context(LEDGER_SID):
            carried = transfer_priority.current_playback_session_id()
        gen = self.mgr.stream(LEDGER_KEY, 0, None, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id=carried,
                              bitrate_bps=4_000_000)
        await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        return gen

    async def test_one_identifier_on_one_film_books_a_number_no_carrier_may_keep(self):
        # Two viewers, one player-chosen identifier, the same film: the ledger has no device
        # axis, so its single number is the sum of both. The report must not launder that sum
        # into one client's measurement, and it must not lose the bytes either.
        first = self._fetch({0})
        opener = await self._stream(first)
        await asyncio.sleep(0.02)
        await opener.aclose()
        await asyncio.sleep(0.02)
        own = self.mgr.session_post_cancel_bytes(LEDGER_SID)
        self.assertIsInstance(own, int)
        self.assertGreater(own, 0, "the case is untested: nothing was booked")

        second = self._fetch({0})
        joiner = await self._stream(second)
        await asyncio.sleep(0.02)
        await joiner.aclose()
        await asyncio.sleep(0.02)
        combined = self.mgr.session_post_cancel_bytes(LEDGER_SID)
        self.assertGreater(combined, own, "the second carrier's transfer vanished")

        rows = [await stored_async(DESKTOP_V1_WITH_GAPS, device_id="desk-a",
                                   user_agent=DESKTOP_UA, post_cancel_bytes=own),
                await stored_async(WEB_V2_STATED_ZEROS, device_id="web-a", user_agent=WEB_UA,
                                   post_cancel_bytes=combined - own)]
        for row in rows:  # both carriers hold the same identifier, as on the wire
            row["session_id"] = LEDGER_SID
        payload = report(quality_rows=rows, usage_rows=[
            usage(LEDGER_SID, device_id="desk-a", sent=own),
            usage(LEDGER_SID, device_id="web-a", sent=combined - own, ts=BASE + 130)])
        for platform in ("desktop", "web"):
            cohort = only(payload, platform)
            self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"], platform)
            self.assertEqual(0, cohort["cancellation"]["sessions_reporting_post_cancel"],
                             platform)
            self.assertEqual(1, cohort["correlation"]["shared_identifier_sessions"], platform)
        self.assertEqual(2, payload["totals"]["sessions"])
        # Nothing was invented and nothing was dropped: the window's background still holds
        # the whole booking, and the two sessions' media stay separate.
        desktop_media = only(payload, "desktop")["media"]["bytes"]
        web_media = only(payload, "web")["media"]["bytes"]
        self.assertEqual(own, desktop_media)
        self.assertEqual(combined - own, web_media)
        self.assertEqual(combined, payload["background"]["kinds"]["playback"]["bytes"])

    async def test_the_same_identifier_on_two_films_is_retired_before_any_carrier_reads_it(self):
        first = self._fetch({0})
        opener = await self._stream(first)
        await asyncio.sleep(0.02)
        await opener.aclose()
        await asyncio.sleep(0.02)
        self.assertIsInstance(self.mgr.session_post_cancel_bytes(LEDGER_SID), int)

        other_key = "tg:chan:2:doc:65536"
        with transfer_priority.playback_session_id_context(LEDGER_SID):
            carried = transfer_priority.current_playback_session_id()
        joiner = self.mgr.stream(other_key, 0, None, TOTAL, self._fetch({0}), job_key="acc1",
                                 account_id="acc1", playback_session_id=carried,
                                 bitrate_bps=4_000_000)
        await asyncio.wait_for(joiner.__anext__(), timeout=2.0)
        await asyncio.sleep(0.02)
        await joiner.aclose()
        await asyncio.sleep(0.02)

        self.assertIsNone(self.mgr.session_post_cancel_bytes(LEDGER_SID),
                          "one identifier billed two films to one session")
        row = await stored_async(DESKTOP_V1_WITH_GAPS, device_id="desk-a",
                                 user_agent=DESKTOP_UA, post_cancel_bytes=None)
        row["session_id"] = LEDGER_SID
        cohort = only(report(quality_rows=[row], usage_rows=[
            usage(LEDGER_SID, device_id="desk-a", sent=100_000),
            usage(LEDGER_SID, device_id="desk-a", sent=200_000, video_id=other_key,
                  ts=BASE + 130)]), "desktop")
        self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"])
        self.assertEqual(1, cohort["correlation"]["shared_identifier_sessions"])

    def test_a_colliding_first_write_and_a_replay_stay_one_session_in_the_aggregates(self):
        # First write: two deliveries of one (device, identifier) are one row, so the fold has
        # to keep the larger totals and the window the session opened in - never a second
        # session, which is what would double a cohort sum.
        shared = identifier(40)
        poor = stored({**DESKTOP_V1_WITH_GAPS, "retry_count": 2, "dropped_frames": 4},
                      device_id="desk-a", user_agent=DESKTOP_UA, ts=BASE + 60)
        poor["session_id"] = shared
        poor["post_cancel_bytes"] = None
        full = stored({**DESKTOP_V1_WITH_GAPS, "retry_count": 3, "dropped_frames": 12},
                      device_id="desk-a", user_agent=DESKTOP_UA, ts=BASE + 90)
        full["session_id"] = shared
        full["post_cancel_bytes"] = 5_000
        # desk-b carries the same identifier and states nothing about retries, so the only
        # number the cohort may hold is desk-a's measured three.
        stranger = stored(DESKTOP_V1_WITH_GAPS, device_id="desk-b", user_agent=DESKTOP_UA,
                          ts=BASE + 70)
        stranger["session_id"] = shared
        stranger["post_cancel_bytes"] = 5_000

        folded = measure.measurement_sessions([poor, full, stranger], {}, [])
        self.assertEqual(2, len(folded), "a re-delivery opened a third session")
        own = [row for row in folded if row["device_id"] == "desk-a"][0]
        # A total since the session started is the larger number, never the sum: 2 and 3 are
        # the same two retries counted twice if the fold adds.
        self.assertEqual(3, own["retry_count"], "the replayed report doubled a counter")
        self.assertEqual(12, own["dropped_frames"])
        self.assertEqual(BASE + 60, own["ts_epoch"],
                         "a late re-delivery re-dated the session into another window")
        self.assertIsNone([row for row in folded if row["device_id"] == "desk-b"][0]
                          ["post_cancel_bytes"],
                          "a shared identifier billed one booking to both carriers")

        payload = report(quality_rows=[poor, full, stranger],
                         usage_rows=[usage(shared, device_id="desk-a", sent=300_000),
                                     usage(shared, device_id="desk-b", sent=700_000,
                                           ts=BASE + 130)])
        cohort = only(payload, "desktop")
        self.assertEqual(2, cohort["sessions_with_denominator"])
        self.assertEqual(2, cohort["sessions"], "a replay opened a second session")
        self.assertEqual(3, cohort["retry_count"], "the fold summed a total since session start")
        self.assertEqual(12, cohort["dropped_frames"])
        self.assertEqual(1_000_000, cohort["media"]["bytes"],
                         "the shared identifier copied each device's traffic to the other")
        self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"])
        self.assertEqual(2, cohort["correlation"]["shared_identifier_sessions"])
        self.assertEqual(3, payload["totals"]["quality_rows"])
        self.assertEqual(2, payload["totals"]["sessions"])
        self.assertEqual({"playback": 1_000_000},
                         {kind: bucket["bytes"] for kind, bucket
                          in payload["background"]["kinds"].items()})

    def test_sessions_that_own_their_identifier_keep_every_measurement(self):
        # The rule must not cost a real client anything: distinct identifiers on distinct
        # devices hold their bytes, their booked cancellation and their full cohort sums.
        own_a, own_b = identifier(44), identifier(45)
        rows = [stored(DESKTOP_V1_WITH_GAPS, device_id="desk-a", user_agent=DESKTOP_UA),
                stored({**WEB_V2_STATED_ZEROS, "retry_count": 2}, device_id="web-a",
                       user_agent=WEB_UA)]
        for row, session_id, cancel in zip(rows, (own_a, own_b), (262_144, 0)):
            row["session_id"] = session_id
            row["post_cancel_bytes"] = cancel
        payload = report(quality_rows=rows, usage_rows=[
            usage(own_a, device_id="desk-a", sent=400_000),
            usage(own_b, device_id="web-a", sent=500_000),
            usage(own_a, device_id="desk-a", status=499, sent=0, ts=BASE + 130)])
        desktop, web = only(payload, "desktop"), only(payload, "web")
        self.assertEqual(0, desktop["correlation"]["shared_identifier_sessions"])
        self.assertEqual(400_000, desktop["media"]["bytes"])
        self.assertEqual(262_144, desktop["cancellation"]["post_cancel_bytes"])
        self.assertEqual(1, desktop["cancellation"]["cancelled_requests"])
        self.assertEqual(0, web["cancellation"]["post_cancel_bytes"])
        self.assertEqual(500_000, web["media"]["bytes"])
        self.assertEqual(2, web["retry_count"])
        self.assertEqual("session_id", desktop["correlation"]["by"])


if __name__ == "__main__":
    unittest.main()
