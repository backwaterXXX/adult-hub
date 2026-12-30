"""Regression: the two NO-GO blockers ``check41-result.md`` named, on released client payloads.

Both defects were in the measurement consumer, not in a client, so every case here starts
from a body a shipped player really puts on the wire, runs it through the released ingest
validator (``_validate_playback_quality_payload``) and reads the stored row back through
``build_report``. The shapes are quoted from the release trees:

* desktop 0.2.104/0.2.105 - ``crates/client/src/adult_hub/quality.rs`` (v1 constant, three
  ``Option`` counters with ``skip_serializing_if``) and
  ``crates/app/src/playback/quality_report.rs:80-95`` (``seek_instant_count: None``,
  ``retry_count: None``, ``client_platform: Some("desktop")``);
* web 0.2.13 - ``static/player.js:818-846``: a v2 body with the platform and duration fields,
  and a v1 fallback that states every counter but names no platform at all;
* Android TV 0.1.125/0.1.127 - ``AdultHubDto.PlaybackQualityReportDto`` with non-nullable
  counters, serialised by ``AdultHubClientManager``'s ``Json { encodeDefaults = true }``.

Payloads and volumes are fictional; no request leaves the process and no database is touched.
"""

from __future__ import annotations

from datetime import datetime, timezone
import unittest

from resolver import playback_measurement as measure
from resolver.desktop_api import BoundedValidationError, _validate_playback_quality_payload

BASE = 1_767_000_000.0  # fixed window start, so no assertion is time-dependent
WINDOW = {"window_start": BASE, "window_end": BASE + 7200}

#: ``metrics_version`` 2 asks for every counter; the two latencies may stay absent.
V2_COMPLETE = {
    "started": True,
    "metrics_version": 2,
    "first_frame_ms": 900,
    "rebuffer_count": 0,
    "rebuffer_duration_ms": 0,
    "seek_resume_count": 0,
    "seek_resume_avg_ms": None,
    "seek_instant_count": 0,
    "dropped_frames": 0,
    "retry_count": 0,
    "playback_duration_ms": 900_000,
    "bitrate_bps": 8_000_000,
}

TV_UA = "AdultHubTV/0.1.127 ExoPlayer/2.13.0 (SHIELD)"
DESKTOP_UA = "AdultHub-Desktop/0.2.104 Tauri/wry"
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")


def identifier(tail: str) -> str:
    """A session id in the shape the ingest accepts (``[A-Fa-f0-9-]{16,64}``)."""
    return f"7c1f2a34-5b6c-4d7e-8f90-{tail:0>12x}"


def stored(payload, *, device_id, user_agent, ts=BASE + 600, post_cancel_bytes=None):
    """The row the released route leaves in ``resolver_playback_quality_events``.

    ``post_cancel_bytes`` is what the server books itself (``desktop_api.py:2154-2157``
    ``metrics.setdefault(...)``) because no released player reports it; passing ``None`` here
    means the route found nothing and the column stays NULL rather than 0.
    """
    session_id, metrics = _validate_playback_quality_payload(dict(payload))
    row = dict.fromkeys(measure.QUALITY_COLUMNS)
    row.update({"ts": ts, "session_id": session_id, "device_id": device_id,
                "user_agent": user_agent})
    row.update(metrics)
    if post_cancel_bytes is not None:
        row["post_cancel_bytes"] = post_cancel_bytes
    return row


def desktop_v1(tail, **over):
    """Exactly the desktop 0.2.104 body: three counters stated, three skipped by serde."""
    payload = {"session_id": identifier(tail), "client_platform": "desktop",
               "metrics_version": 1, "started": True, "rebuffer_count": 0,
               "rebuffer_duration_ms": 0, "seek_resume_count": 0,
               "playback_duration_ms": 900_000, "bitrate_bps": 8_000_000}
    payload.update(over)
    return payload


def tv_v1(tail, **over):
    """The TV ``PlaybackQualityReportDto``: non-null counters, so every zero is on the wire."""
    payload = {"session_id": identifier(tail), "client_platform": "android_tv",
               "metrics_version": 1, "started": True, "first_frame_ms": 900,
               "rebuffer_count": 0, "rebuffer_duration_ms": 0, "seek_resume_count": 0,
               "seek_instant_count": 0, "dropped_frames": 0, "retry_count": 0,
               "video_id": "telegram:-100:7:s", "playback_duration_ms": 900_000,
               "bitrate_bps": 6_000_000}
    payload.update(over)
    return payload


def web_v1(tail, **over):
    """The web 0.2.13 v1 fallback: all counters present, no platform or duration fields."""
    payload = {"session_id": identifier(tail), "started": True, "first_frame_ms": 900,
               "rebuffer_count": 0, "rebuffer_duration_ms": 0, "seek_resume_count": 0,
               "seek_resume_avg_ms": 0, "seek_instant_count": 0, "dropped_frames": 0,
               "retry_count": 0}
    payload.update(over)
    return payload


def usage(session_id, *, device_id="", video_id="", sent=400_000, status=206,
          ts=BASE + 120, kind="playback"):
    """One ``resolver_usage_events`` row in table shape (``ts`` normalised by the consumer)."""
    return {"ts": ts, "kind": kind, "video_id": video_id or None, "status": status,
            "bytes_sent": sent, "start_ms": 140, "device_id": device_id,
            "playback_session_id": session_id}


def report(quality_rows=(), sample_rows=(), usage_rows=(), **over):
    return measure.build_report(list(quality_rows), list(sample_rows), list(usage_rows),
                                **WINDOW, **over)


def only(payload, platform):
    matches = [row for row in payload["cohorts"] if row["client_platform"] == platform]
    assert len(matches) == 1, f"{platform}: {len(matches)} cohorts"
    return matches[0]


class FabricatedZerosAreNotCertified(unittest.TestCase):
    """Blocker 1: a v1 report must not read back as a measured set of zeros."""

    def test_the_desktop_v1_body_is_stored_with_three_counters_it_never_sent(self):
        # The premise of the defect, pinned at the ingest: serde drops the keys, and the v1
        # route fills the column default. This is where the fabricated zero is created.
        _session_id, metrics = _validate_playback_quality_payload(desktop_v1(1))
        self.assertEqual([metrics[name] for name in
                          ("seek_instant_count", "dropped_frames", "retry_count")], [0, 0, 0])
        self.assertNotIn("metrics_version", metrics)  # nothing records the route

    def test_a_desktop_v1_row_is_no_longer_certified_as_v2_by_its_diagnostic_fields(self):
        # The old rule looked for a column "only v2 writes" (client_platform among them). The
        # released desktop v1 body fills all of them, which is how the row got certified.
        row = stored(desktop_v1(2), device_id="desk-a", user_agent=DESKTOP_UA)
        for marker in ("client_platform", "playback_duration_ms", "bitrate_bps"):
            self.assertIsNotNone(row[marker], f"{marker} is written by the v1 route too")
        cohort = only(report(quality_rows=[row]), "desktop")
        self.assertEqual(cohort["report_format"], "contract_unrecorded")
        self.assertEqual(cohort["counters_evidence"], {"counters_partly_stated": 1})
        self.assertEqual(cohort["coverage"]["counters"], 0.0)
        self.assertEqual(cohort["excluded_counters"]["sessions"], 1)
        self.assertEqual(cohort["excluded_counters"]["columns"],
                         {"dropped_frames": 1, "retry_count": 1, "seek_instant_count": 1})

    def test_the_counters_desktop_never_measured_stay_absent_instead_of_becoming_zero(self):
        cohort = only(report(quality_rows=[stored(desktop_v1(3), device_id="desk-a",
                                                   user_agent=DESKTOP_UA)]), "desktop")
        self.assertIsNone(cohort["dropped_frames"])
        self.assertIsNone(cohort["retry_count"])
        self.assertIsNone(cohort["seek"]["seek_instant_count"])
        self.assertIsNone(cohort["seek"]["instant_share"])
        self.assertEqual(cohort["counters_certified_sessions"], 0)

    def test_the_counters_desktop_does_measure_keep_their_real_zero(self):
        # quality.rs declares these three as plain integers, so a 0 arrived on the wire.
        cohort = only(report(quality_rows=[stored(desktop_v1(4), device_id="desk-a",
                                                   user_agent=DESKTOP_UA)]), "desktop")
        self.assertEqual(cohort["rebuffer"]["count"], 0)
        self.assertEqual(cohort["rebuffer"]["duration_ms"], 0)
        self.assertEqual(cohort["seek"]["seek_resume_count"], 0)
        self.assertEqual(cohort["rebuffer"]["stalls_per_hour"], 0.0)

    def test_a_desktop_counter_above_zero_is_kept_whatever_the_route_was(self):
        # The column default is 0, so a larger number can only have come from a client that
        # counted it; refusing the row's zeros must not discard this measurement.
        row = stored(desktop_v1(5, seek_instant_count=7, dropped_frames=1200, retry_count=2),
                     device_id="desk-a", user_agent=DESKTOP_UA)
        cohort = only(report(quality_rows=[row]), "desktop")
        self.assertEqual(cohort["dropped_frames"], 1200)
        self.assertEqual(cohort["retry_count"], 2)
        self.assertEqual(cohort["seek"]["seek_instant_count"], 7)
        self.assertEqual(cohort["seek"]["instant_share"], 1.0)
        self.assertEqual(cohort["counters_certified_sessions"], 1)

    def test_a_web_or_tv_zero_is_a_measurement_because_their_bodies_state_every_counter(self):
        # The finding said "v1 zeros are not measurements". For these two families that is
        # wrong, and treating them like desktop would have deleted a whole fleet's real zeros.
        rows = [stored(web_v1(6), device_id="web-a", user_agent=BROWSER_UA),
                stored(tv_v1(7), device_id="tv-a", user_agent=TV_UA)]
        payload = report(quality_rows=rows)
        for platform in ("web", "android_tv"):
            with self.subTest(platform=platform):
                cohort = only(payload, platform)
                self.assertEqual(cohort["counters_evidence"], {"counters_stated": 1})
                self.assertEqual(cohort["excluded_counters"]["sessions"], 0)
                self.assertEqual(cohort["excluded_counters"]["columns"], {})
                self.assertEqual(cohort["coverage"]["counters"], 1.0)
                self.assertEqual(cohort["dropped_frames"], 0)
                self.assertEqual(cohort["retry_count"], 0)
                self.assertEqual(cohort["rebuffer"]["count"], 0)
                self.assertEqual(cohort["first_frame"]["stated_zero"], 0)

    def test_an_empty_cohort_is_reported_as_no_data_and_not_as_a_healthy_zero(self):
        # A row whose family cannot be named proves nothing about its zeros, so the cohort says
        # "no data" instead of publishing 0 stalls per hour out of defaulted columns.
        rows = [stored(desktop_v1(tail, client_platform="unknown"), device_id="x-a",
                       user_agent="") for tail in (8, 9)]
        cohort = only(report(quality_rows=rows), "unknown")
        self.assertIsNone(cohort["rebuffer"]["count"])
        self.assertIsNone(cohort["rebuffer"]["stalls_per_hour"])
        self.assertIsNone(cohort["dropped_frames"])
        self.assertIsNone(cohort["retry_count"])
        self.assertEqual(cohort["counters_evidence"], {"default_possible": 2})
        self.assertEqual(cohort["coverage"]["counters"], 0.0)

    def test_no_stored_row_can_prove_its_metrics_version(self):
        # Why the defect cannot be fixed by "detect the version from the row": the v2 route
        # refuses an omitted counter, so a NULL that would betray v1 can never exist, while the
        # v1 route silently defaults one - and no column records which route ran.
        incomplete = {key: value for key, value in V2_COMPLETE.items()
                      if key != "dropped_frames"}
        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload({"session_id": identifier(10), **incomplete})
        _session_id, v1_metrics = _validate_playback_quality_payload(web_v1(11))
        self.assertEqual(v1_metrics["dropped_frames"], 0)

    def test_a_progress_sample_states_its_own_counters_so_the_report_need_not(self):
        quality = stored(desktop_v1(12), device_id="desk-a", user_agent=DESKTOP_UA)
        sample = dict.fromkeys(measure.PROGRESS_COLUMNS)
        sample.update({"ts": BASE + 300, "session_id": quality["session_id"],
                       "device_id": "desk-a", "report_seq": 1,
                       "client_platform": "desktop", "dropped_frames": 60,
                       "watched_duration_ms": 600_000})
        cohort = only(report(quality_rows=[quality], sample_rows=[sample]), "desktop")
        self.assertEqual(cohort["dropped_frames"], 60)
        self.assertEqual(cohort["counters_certified_sessions"], 1)
        self.assertEqual(cohort["coverage"]["counters"], 1.0)


class OptionalFieldsNeverBecomeArtificialZeros(unittest.TestCase):
    """``post_cancel_bytes`` and the nullable latencies, on released v1 and v2 rows."""

    def test_a_server_that_booked_nothing_leaves_the_column_null(self):
        rows = [stored(desktop_v1(13), device_id="desk-a", user_agent=DESKTOP_UA),
                stored(tv_v1(14, metrics_version=2, **{"client_platform": "android_tv"}),
                       device_id="tv-a", user_agent=TV_UA)]
        for row in rows:
            self.assertIsNone(row["post_cancel_bytes"])
        cohort = only(report(quality_rows=rows), "desktop")
        self.assertEqual(cohort["cancellation"]["sessions_reporting_post_cancel"], 0)
        self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"])

    def test_a_client_stated_zero_is_still_a_zero_after_the_fix(self):
        row = stored(tv_v1(15, metrics_version=2, error_category="none",
                           post_cancel_bytes=0, client_platform="android_tv"),
                     device_id="tv-a", user_agent=TV_UA)
        cohort = only(report(quality_rows=[row]), "android_tv")
        self.assertEqual(cohort["cancellation"]["sessions_reporting_post_cancel"], 1)
        self.assertEqual(cohort["cancellation"]["post_cancel_bytes"], 0)

    def test_a_v1_row_with_a_server_booked_cancellation_is_not_read_as_v2(self):
        # The other half of the old marker rule: the server fills ``post_cancel_bytes`` for
        # either version, so its presence proved nothing.
        row = stored(desktop_v1(16), device_id="desk-a", user_agent=DESKTOP_UA,
                     post_cancel_bytes=262_144)
        cohort = only(report(quality_rows=[row]), "desktop")
        self.assertEqual(cohort["report_format"], "contract_unrecorded")
        self.assertEqual(cohort["cancellation"]["post_cancel_bytes"], 262_144)

    def test_an_unmeasured_latency_and_profile_stay_absent_rather_than_zero(self):
        row = stored(tv_v1(17, first_frame_ms=None, seek_resume_avg_ms=None,
                           bitrate_bps=None, error_category="network"),
                     device_id="tv-a", user_agent=TV_UA)
        cohort = only(report(quality_rows=[row]), "android_tv")
        self.assertIsNone(cohort["first_frame"]["p50"])
        self.assertEqual(cohort["first_frame"]["samples"], 0)
        self.assertIsNone(cohort["seek_resume_avg"]["p50"])
        self.assertEqual(cohort["media"]["sessions_with_bitrate"], 0)
        self.assertEqual(cohort["stalls"]["error_categories"], {"network": 1})


class SessionIdentifierCollisions(unittest.TestCase):
    """Blocker 2: one player-chosen identifier carried by two devices, films or people."""

    def test_two_devices_sharing_an_identifier_do_not_book_each_others_bytes(self):
        shared_id = identifier(20)
        rows = [
            stored(desktop_v1(20), device_id="desk-a", user_agent=DESKTOP_UA),
            stored(tv_v1(21), device_id="tv-a", user_agent=TV_UA),
        ]
        for row in rows:  # both carriers chose the same string
            row["session_id"] = shared_id
        events = [usage(shared_id, device_id="desk-a", video_id="telegram:-100:7:s",
                        sent=400_000),
                  usage(shared_id, device_id="tv-a", video_id="telegram:-100:7:s",
                        sent=900_000, ts=BASE + 130)]
        payload = report(quality_rows=rows, usage_rows=events)
        desktop = only(payload, "desktop")
        television = only(payload, "android_tv")
        self.assertEqual(desktop["media"]["bytes"], 400_000)
        self.assertEqual(television["media"]["bytes"], 900_000)
        self.assertNotEqual(desktop["media"]["bytes"] + television["media"]["bytes"],
                            2 * (400_000 + 900_000))
        self.assertEqual(desktop["correlation"]["shared_identifier_sessions"], 1)
        self.assertEqual(television["correlation"]["shared_identifier_sessions"], 1)
        self.assertEqual(desktop["correlation"]["by"], "session_id_shared")
        self.assertEqual(payload["background"]["kinds"]["playback"]["bytes"], 1_300_000)

    def test_a_colliding_identifier_does_not_split_one_devices_traffic_by_the_film(self):
        # Two films under one identifier on one device: the storage key is one row, so the
        # export carries one session and the rows of the film it does not name are nobody's.
        shared_id = identifier(22)
        row = stored(tv_v1(22), device_id="tv-a", user_agent=TV_UA)
        payload = report(quality_rows=[row],
                         usage_rows=[usage(shared_id, device_id="tv-a", sent=300_000),
                                     usage(shared_id, device_id="tv-a",
                                           video_id="telegram:-100:9:other", sent=700_000,
                                           ts=BASE + 130)])
        cohort = only(payload, "android_tv")
        self.assertEqual(cohort["media"]["bytes"], 300_000)
        self.assertEqual(cohort["media"]["requests"], 1)
        self.assertEqual(payload["background"]["kinds"]["playback"]["bytes"], 1_000_000)

    def test_a_row_naming_no_owner_is_attributed_to_nobody_when_the_identifier_collides(self):
        shared_id = identifier(23)
        rows = [stored(desktop_v1(23), device_id="desk-a", user_agent=DESKTOP_UA),
                stored(tv_v1(24), device_id="tv-a", user_agent=TV_UA)]
        for row in rows:
            row["session_id"] = shared_id
        payload = report(quality_rows=rows,
                         usage_rows=[usage(shared_id, sent=500_000)])
        for platform in ("desktop", "android_tv"):
            cohort = only(payload, platform)
            self.assertEqual(cohort["media"]["bytes"], 0, platform)
            self.assertEqual(cohort["correlation"]["by"], "no_data", platform)
        # Nothing is lost: the byte total survives in the window background, unattributed.
        self.assertEqual(payload["background"]["kinds"]["playback"]["bytes"], 500_000)
        self.assertEqual(payload["totals"]["sessions"], 2)

    def test_a_server_booked_cancellation_is_not_copied_to_both_carriers(self):
        shared_id = identifier(25)
        rows = [stored(desktop_v1(25), device_id="desk-a", user_agent=DESKTOP_UA,
                       post_cancel_bytes=262_144),
                stored(tv_v1(26), device_id="tv-a", user_agent=TV_UA,
                       post_cancel_bytes=262_144)]
        for row in rows:
            row["session_id"] = shared_id
        payload = report(quality_rows=rows)
        for platform in ("desktop", "android_tv"):
            cohort = only(payload, platform)
            self.assertEqual(cohort["cancellation"]["sessions_reporting_post_cancel"], 0)
            self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"])
        self.assertEqual(payload["totals"]["sessions"], 2)

    def test_two_clients_sharing_an_identifier_are_one_row_and_are_never_doubled(self):
        # One device carrying one identifier for two players is one storage row: the consumer
        # cannot resurrect the history that the key already merged, so it keeps exactly one
        # session, names the collision, and refuses to read the booking as one client's.
        shared_id = identifier(27)
        rows = [stored(tv_v1(27), device_id="tv-a", user_agent=TV_UA,
                       post_cancel_bytes=262_144),
                stored(tv_v1(28), device_id="tv-a", post_cancel_bytes=262_144,
                       user_agent="AdultHubTV/0.1.125 ExoPlayer/2.12.1 (SHIELD)")]
        for row in rows:
            row["session_id"] = shared_id
        payload = report(quality_rows=rows)
        cohort = only(payload, "android_tv")
        self.assertEqual(cohort["sessions"], 1)
        self.assertEqual(cohort["correlation"]["shared_identifier_sessions"], 1)
        self.assertIsNone(cohort["cancellation"]["post_cancel_bytes"])
        self.assertEqual(cohort["cancellation"]["sessions_reporting_post_cancel"], 0)
        self.assertEqual(payload["totals"]["quality_rows"], 2)

    def test_parallel_sessions_with_their_own_identifiers_are_untouched_by_the_rule(self):
        first, second = identifier(30), identifier(31)
        rows = [stored(tv_v1(30), device_id="tv-a", user_agent=TV_UA),
                stored(tv_v1(31), device_id="tv-b", user_agent=TV_UA)]
        for row, session_id in zip(rows, (first, second)):
            row["session_id"] = session_id
        payload = report(
            quality_rows=rows,
            usage_rows=[usage(first, device_id="tv-a", sent=300_000),
                        usage(second, device_id="tv-b", sent=200_000),
                        usage(first, device_id="tv-a", status=499, sent=0, ts=BASE + 130)],
        )
        cohort = only(payload, "android_tv")
        self.assertEqual(cohort["sessions"], 2)
        self.assertEqual(cohort["media"]["bytes"], 500_000)
        self.assertEqual(cohort["correlation"]["shared_identifier_sessions"], 0)
        self.assertEqual(cohort["correlation"]["by"], "session_id")
        self.assertEqual(cohort["cancellation"]["cancelled_requests"], 1)

    def test_an_unlabelled_row_still_reaches_the_session_it_confirms(self):
        # The released fallback stays: proximity alone never attaches, a row that names this
        # device or film does, and none of this is about a colliding identifier.
        session_id = identifier(32)
        row = stored(tv_v1(32), device_id="tv-a", user_agent=TV_UA)
        row["session_id"] = session_id
        payload = report(quality_rows=[row],
                         usage_rows=[usage("", device_id="tv-a", sent=250_000)])
        cohort = only(payload, "android_tv")
        self.assertEqual(cohort["media"]["bytes"], 250_000)
        self.assertEqual(cohort["correlation"]["by"], "window_only")


class ReplaysAndOrderAreDeterministic(unittest.TestCase):
    """Re-delivery, re-reporting and row order may neither double nor lose a session."""

    def fold(self, rows):
        return list(measure.measurement_sessions(rows, {}, []))

    def test_a_replayed_report_is_one_session_holding_each_measurement_once(self):
        row = stored(tv_v1(33), device_id="tv-a", user_agent=TV_UA, post_cancel_bytes=65_536)
        payload = report(quality_rows=[dict(row), dict(row)],
                         usage_rows=[usage(row["session_id"], device_id="tv-a", sent=400_000)])
        cohort = only(payload, "android_tv")
        self.assertEqual(cohort["sessions"], 1)
        self.assertEqual(cohort["media"]["bytes"], 400_000)
        self.assertEqual(cohort["media"]["requests"], 1)
        self.assertEqual(cohort["cancellation"]["post_cancel_bytes"], 65_536)
        self.assertEqual(payload["totals"]["quality_rows"], 2)
        self.assertEqual(payload["totals"]["sessions"], 1)

    def test_a_later_report_folds_monotonically_and_cannot_erase_an_earlier_measurement(self):
        # ``record_playback_quality_event`` merges with GREATEST/COALESCE; a fold that copied
        # the last row instead would silently discard the fuller report.
        early = stored(tv_v1(34, rebuffer_count=3, rebuffer_duration_ms=4000),
                       device_id="tv-a", user_agent=TV_UA, ts=BASE + 400)
        late = stored(tv_v1(34, rebuffer_count=5, rebuffer_duration_ms=9000,
                            bitrate_bps=None, first_frame_ms=None),
                      device_id="tv-a", user_agent=TV_UA, ts=BASE + 700)
        self.assertEqual(len(self.fold([early, late])), 1)
        session = self.fold([early, late])[0]
        self.assertEqual(session["rebuffer_count"], 5)
        self.assertEqual(session["rebuffer_duration_ms"], 9000)
        self.assertEqual(session["bitrate_bps"], 6_000_000)
        self.assertEqual(session["first_frame_ms"], 900)

    def test_the_fold_does_not_depend_on_the_order_the_rows_arrived_in(self):
        early = stored(tv_v1(35, rebuffer_count=3), device_id="tv-a", user_agent=TV_UA, ts=BASE + 400)
        late = stored(tv_v1(35, rebuffer_count=5), device_id="tv-a", user_agent=TV_UA, ts=BASE + 700)
        forwards = self.fold([early, late])[0]
        backwards = self.fold([late, early])[0]
        self.assertEqual(forwards["rebuffer_count"], backwards["rebuffer_count"])
        self.assertEqual(measure.content_sha256(forwards),
                         measure.content_sha256(backwards))

    def test_the_whole_report_is_identical_for_a_shuffled_export(self):
        rows = [stored(tv_v1(tail), device_id=f"tv-{tail % 2}", user_agent=TV_UA,
                        ts=BASE + 400 + tail)
                for tail in range(40, 46)]
        rows += [stored(desktop_v1(tail), device_id=f"desk-{tail % 2}", user_agent=DESKTOP_UA,
                        ts=BASE + 500 + tail) for tail in range(50, 53)]
        events = [usage(row["session_id"], device_id=row["device_id"],
                        video_id=row["video_id"] or "", sent=100_000 + index,
                        ts=BASE + 120 + index) for index, row in enumerate(rows)]
        forwards = report(quality_rows=rows, usage_rows=events)
        backwards = report(quality_rows=list(reversed(rows)), usage_rows=list(reversed(events)))
        self.assertEqual(measure.content_sha256(forwards["cohorts"]),
                         measure.content_sha256(backwards["cohorts"]))
        self.assertEqual(measure.content_sha256(forwards), measure.content_sha256(backwards))

    def test_a_re_read_of_the_same_window_repeats_its_digest(self):
        rows = [stored(tv_v1(tail), device_id=f"tv-{tail}",
                           user_agent=TV_UA) for tail in range(60, 63)]
        first = report(quality_rows=[dict(row) for row in rows])
        second = report(quality_rows=[dict(row) for row in rows])
        self.assertEqual(measure.content_sha256(first), measure.content_sha256(second))
        self.assertEqual(first["shape"], "playback-measurement/3")


class TimestampsStayInTheContract(unittest.TestCase):
    """The consumer reads table shapes, so a ``timestamptz`` value must fold like an epoch."""

    def test_a_datetime_row_and_its_epoch_equivalent_produce_the_same_session(self):
        stamp = datetime.fromtimestamp(BASE + 600, tz=timezone.utc)
        as_datetime = list(measure.measurement_sessions(
            [stored(tv_v1(70), device_id="tv-a", user_agent=TV_UA, ts=stamp)], {}, []))[0]
        as_epoch = list(measure.measurement_sessions(
            [stored(tv_v1(70), device_id="tv-a", user_agent=TV_UA, ts=BASE + 600)], {}, []))[0]
        self.assertEqual(as_datetime["ts_epoch"], round(stamp.timestamp(), 3))
        self.assertEqual(measure.content_sha256(as_datetime), measure.content_sha256(as_epoch))


if __name__ == "__main__":
    unittest.main()
