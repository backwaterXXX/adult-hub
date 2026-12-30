"""Contract tests for the per-client playback measurement baseline.

The suite is database-free on purpose: ``build_report`` is a pure function over the rows of
the three released telemetry tables, so every rule the baseline claims - samples folded and
not summed, no data never written as a zero, media kept apart from scans and cancellations,
versions and release sides kept apart, synthetic traffic kept out of the viewer numbers - is
checked without a PostgreSQL instance. The read path runs against a stub connection and the
operator command against a stub driver, so the production consumer of the samples is covered.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from starlette.requests import Request

from resolver import playback_measurement as measure

BASE = 1_767_000_000.0  # fixed window start, so no assertion is time-dependent

TV_OLD = "AdultHubTV/0.1.125 ExoPlayer/2.12.1 (SHIELD)"
TV_NEW = "AdultHubTV/0.1.127 ExoPlayer/2.13.0 (SHIELD)"
DESKTOP = "AdultHub-Desktop/0.8.34 Tauri/wry"
BROWSER = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/131.0.0.0 Safari/537.36")
HARNESS = "python-requests/2.32 soak-runner"


def quality(session_id, device_id, user_agent, *, ts=BASE + 600, platform="android_tv",
           v2=True, video_id="telegram:-100:x:s", **over):
    row = dict.fromkeys(measure.QUALITY_COLUMNS)
    row.update({
        "ts": ts, "session_id": session_id, "device_id": device_id, "user_agent": user_agent,
        "started": True, "first_frame_ms": 1200, "rebuffer_count": 2,
        "rebuffer_duration_ms": 9000, "seek_resume_count": 1, "seek_resume_avg_ms": 800,
        "seek_instant_count": 0, "dropped_frames": 30, "retry_count": 0,
    })
    if v2:
        row.update({"client_platform": platform, "video_id": video_id,
                    "playback_duration_ms": 600_000, "post_cancel_bytes": 0,
                    "buffer_profile": "balanced", "bitrate_bps": 6_000_000})
    row.update(over)
    return row


def sample(session_id, device_id, seq, *, ts=BASE + 300, platform="android_tv", **over):
    row = dict.fromkeys(measure.PROGRESS_COLUMNS)
    row.update({"ts": ts, "session_id": session_id, "device_id": device_id,
                "report_seq": seq, "client_platform": platform})
    row.update(over)
    return row


def usage(session_id, device_id, *, kind="playback", status=206, sent=500_000,
          ts=BASE + 120, start_ms=140, video_id="telegram:-100:x:s", user_agent=TV_NEW):
    return {"ts": ts, "kind": kind, "video_id": video_id, "status": status, "bytes_sent": sent,
            "start_ms": start_ms, "device_id": device_id, "playback_session_id": session_id,
            "user_agent": user_agent}


def scan(**over):
    row = usage(None, "tv1", kind="scan", status=200, sent=9_000_000, ts=BASE + 900,
                video_id=None)
    row.update(over)
    return row


def report(quality_rows=(), sample_rows=(), usage_rows=(), **over):
    return measure.build_report(list(quality_rows), list(sample_rows), list(usage_rows),
                                window_start=BASE, window_end=BASE + 7200, **over)


def cohort(payload, platform, **wanted):
    matches = [row for row in payload["cohorts"]
               if row["client_platform"] == platform
               and all(row.get(key) == value for key, value in wanted.items())]
    assert len(matches) == 1, f"{platform} {wanted}: {len(matches)} matching cohorts"
    return matches[0]


class SampleFoldingTests(unittest.TestCase):
    def test_cumulative_samples_are_folded_and_never_summed(self):
        rows = [
            sample("s1", "tv1", 1, rebuffer_count=1, rebuffer_duration_ms=2000,
                   watched_duration_ms=10_000, stall_seek_ms=500),
            sample("s1", "tv1", 3, rebuffer_count=3, rebuffer_duration_ms=6000,
                   watched_duration_ms=30_000, stall_seek_ms=1500),
            sample("s1", "tv1", 2, rebuffer_count=2, rebuffer_duration_ms=4000,
                   watched_duration_ms=20_000, stall_seek_ms=1000),
        ]
        entry = measure.collapse_progress_samples(rows)[("tv1", "s1")]
        self.assertEqual(entry["samples"], 3)
        self.assertEqual(entry["report_seq"], 3)
        self.assertEqual(entry["rebuffer_count"], 3)
        self.assertEqual(entry["rebuffer_duration_ms"], 6000)
        self.assertEqual(entry["watched_duration_ms"], 30_000)
        self.assertEqual(entry["stall_seek_ms"], 1500)
        self.assertNotEqual(entry["rebuffer_duration_ms"], 12_000)

    def test_a_sparse_later_sample_erases_nothing_an_earlier_one_measured(self):
        # A player restart can send a first sample carrying almost nothing.
        rows = [
            sample("s1", "tv1", 1, rebuffer_count=4, rebuffer_duration_ms=9000,
                   watched_duration_ms=40_000),
            sample("s1", "tv1", 2, watched_duration_ms=41_000),
        ]
        entry = measure.collapse_progress_samples(rows)[("tv1", "s1")]
        self.assertEqual(entry["rebuffer_count"], 4)
        self.assertEqual(entry["rebuffer_duration_ms"], 9000)
        self.assertEqual(entry["watched_duration_ms"], 41_000)

    def test_an_open_stall_is_read_from_the_newest_sample_null_and_all(self):
        rows = [sample("s1", "tv1", 1, stall_open_ms=8000, stall_cause="delivery"),
                sample("s1", "tv1", 2, watched_duration_ms=21_000)]
        entry = measure.collapse_progress_samples(rows)[("tv1", "s1")]
        self.assertIsNone(entry["stall_open_ms"])
        self.assertIsNone(entry["stall_cause"])
        self.assertEqual(entry["watched_duration_ms"], 21_000)
        # The fold must not depend on the order the rows arrived in.
        self.assertEqual(measure.collapse_progress_samples(list(reversed(rows)))[("tv1", "s1")],
                         entry)

    def test_a_retransmitted_sample_changes_nothing(self):
        first = sample("s1", "tv1", 2, watched_duration_ms=20_000, rebuffer_count=1)
        again = sample("s1", "tv1", 2, watched_duration_ms=20_000, rebuffer_count=1)
        entry = measure.collapse_progress_samples([first, again])[("tv1", "s1")]
        self.assertEqual(entry["report_seq"], 2)
        self.assertEqual(entry["watched_duration_ms"], 20_000)

    def test_a_sample_without_a_session_id_is_not_a_session(self):
        self.assertEqual(measure.collapse_progress_samples([sample("", "tv1", 1)]), {})

    def test_report_and_samples_together_count_the_session_once(self):
        payload = report(
            quality_rows=[quality("s1", "tv1", TV_OLD, first_frame_ms=1500, rebuffer_count=2,
                                  rebuffer_duration_ms=9000)],
            sample_rows=[sample("s1", "tv1", 1, watched_duration_ms=200_000, rebuffer_count=5,
                                rebuffer_duration_ms=12_000)],
        )
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["sessions"], 1)
        self.assertEqual(tv["sealed_sessions"], 1)
        self.assertEqual(tv["open_sessions"], 0)
        self.assertEqual(tv["sampled_sessions"], 1)
        self.assertEqual(tv["progress_samples"], 1)
        self.assertEqual(payload["totals"]["sessions_with_both"], 1)
        # The larger claim wins; the two are never added, and the session is never two rows.
        self.assertEqual(tv["rebuffer"]["count"], 5)
        self.assertEqual(tv["rebuffer"]["duration_ms"], 12_000)
        self.assertEqual(tv["first_frame"]["p50"], 1500)

    def test_a_session_the_player_never_sealed_still_gets_a_denominator(self):
        payload = report(sample_rows=[sample("open1", "tv1", 1, started=True,
                                             watched_duration_ms=900_000, rebuffer_count=7,
                                             rebuffer_duration_ms=30_000, stall_seek_ms=4000,
                                             stall_hidden_ms=1000)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["report_format"], "samples_only")
        self.assertEqual(tv["open_sessions"], 1)
        self.assertEqual(tv["sessions_with_denominator"], 1)
        self.assertEqual(tv["denominator_basis"], "watched_only")
        self.assertEqual(tv["rebuffer"]["count"], 7)
        self.assertEqual(tv["stalls"]["seek_ms"], 4000)
        self.assertEqual(tv["stalls"]["hidden_ms"], 1000)
        self.assertEqual(tv["stalls"]["delivery_ms"], 29_000)
        self.assertEqual(payload["totals"]["sessions_from_samples_only"], 1)


class DenominatorTests(unittest.TestCase):
    def test_watched_time_wins_over_the_wall_clock(self):
        self.assertEqual(
            measure._denominator({"watched_duration_ms": 50_000, "playback_duration_ms": 90_000},
                                 {"playback_duration_ms": 90_000}),
            (50_000, "watched_only"))

    def test_a_wall_clock_is_named_as_one(self):
        self.assertEqual(
            measure._denominator({"playback_duration_ms": 90_000},
                                 {"playback_duration_ms": 90_000}),
            (90_000, "wall_clock"))

    def test_a_session_too_short_to_measure_has_no_denominator(self):
        self.assertEqual(measure._denominator({}, {"playback_duration_ms": 400}),
                         (None, "no_data"))
        self.assertEqual(measure._denominator(None, None), (None, "no_data"))

    def test_two_clocks_never_share_one_stalls_per_hour_figure(self):
        payload = report(
            quality_rows=[
                quality("s1", "tv1", TV_NEW, playback_duration_ms=1_800_000),
                quality("s2", "tv2", TV_NEW, playback_duration_ms=1_800_000),
            ],
            # Only the first session reports watched time, so the cohort mixes two clocks.
            sample_rows=[sample("s1", "tv1", 1, watched_duration_ms=600_000)],
        )
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["denominator_basis"], "mixed")
        self.assertEqual(tv["sessions_with_denominator"], 2)
        self.assertEqual(tv["coverage"]["denominator"], 1.0)
        self.assertIsNotNone(tv["rebuffer"]["stalls_per_hour"])


class NoDataIsNotZeroTests(unittest.TestCase):
    def test_a_session_that_measured_nothing_reports_nothing(self):
        payload = report(sample_rows=[sample("s1", "tv1", 1)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["sessions"], 1)
        self.assertIsNone(tv["denominator_hours"])
        self.assertIsNone(tv["first_frame"]["p50"])
        self.assertEqual(tv["first_frame"]["samples"], 0)
        self.assertIsNone(tv["seek_resume_avg"]["p50"])
        self.assertIsNone(tv["rebuffer"]["count"])
        self.assertIsNone(tv["rebuffer"]["stalls_per_hour"])
        self.assertIsNone(tv["dropped_frames"])
        self.assertIsNone(tv["stalls"]["seek_ms"])
        self.assertIsNone(tv["stalls"]["hidden_ms"])
        self.assertIsNone(tv["media"]["expected_bytes_proxima"])
        self.assertIsNone(tv["media"]["excess_bytes"])
        self.assertIsNone(tv["cancellation"]["post_cancel_bytes"])
        self.assertEqual(tv["stalls"]["open_causes"], {})
        self.assertEqual(tv["coverage"]["denominator"], 0.0)

    def test_an_empty_database_reports_no_data_rather_than_zero(self):
        context = measure.background_context([])
        self.assertIsNone(context["session_id_coverage"])
        self.assertIsNone(context["playback_overload_events"])
        self.assertIsNone(context["scan_background_bytes"])
        self.assertEqual(context["kinds"], {})
        payload = report()
        self.assertEqual(payload["cohorts"], [])
        self.assertIsNone(payload["totals"]["denominator_hours"])
        self.assertEqual(payload["totals"]["calibratable_cohorts"], [])
        self.assertEqual(payload["totals"]["platform_gate"], [])

    def test_a_value_that_is_not_a_number_is_not_a_measurement(self):
        self.assertIsNone(measure._num(-5))
        self.assertIsNone(measure._num(True))
        self.assertIsNone(measure._num("12"))
        self.assertEqual(measure._num(0), 0)

    def test_sum_stated_never_invents_a_zero(self):
        self.assertIsNone(measure._sum_stated([None, None]))
        self.assertEqual(measure._sum_stated([None, 0]), 0)
        self.assertEqual(measure._sum_stated([1, 2, None]), 3)


class AttributionTests(unittest.TestCase):
    def test_the_application_version_comes_from_the_user_agent_token(self):
        self.assertEqual(measure.client_version_of(TV_OLD), ("0.1.125", "user_agent"))
        self.assertEqual(measure.client_version_of(DESKTOP), ("0.8.34", "user_agent"))
        self.assertEqual(measure.client_version_of(BROWSER)[1], "engine_only")
        self.assertEqual(measure.client_version_of(""), ("unknown", "absent"))
        # A transport engine version is never presented as a client release.
        self.assertNotEqual(measure.client_version_of(BROWSER)[0], "131.0.0.0")

    def test_the_wall_clock_line_is_the_release_the_roadmap_names(self):
        self.assertEqual(measure.duration_definition("android_tv", "0.1.125"), "wall_clock")
        self.assertEqual(measure.duration_definition("android_tv", "0.1.126"), "watched_only")
        self.assertEqual(measure.duration_definition("android_tv", "unknown"), "unknown")
        self.assertEqual(measure.duration_definition("desktop", "0.8.34"), "unspecified")

    def test_synthetic_provenance_is_separated_from_a_viewer(self):
        self.assertEqual(measure.origin_of(HARNESS), "synthetic")
        self.assertEqual(measure.origin_of(TV_OLD), "viewer")
        self.assertEqual(measure.origin_of(BROWSER), "viewer")
        self.assertEqual(measure.origin_of(""), "unknown")

    def test_the_reported_platform_is_preferred_over_an_inferred_one(self):
        self.assertEqual(measure.platform_of("android_tv", BROWSER),
                         ("android_tv", "report"))
        self.assertEqual(measure.platform_of(None, TV_NEW)[1], "user_agent")
        self.assertEqual(measure.platform_of(None, "", "android_tv"), ("android_tv", "sample"))
        self.assertEqual(measure.platform_of(None, ""), ("unknown", "absent"))


class CohortSplitTests(unittest.TestCase):
    def test_versions_before_and_after_the_change_are_not_pooled(self):
        payload = report(quality_rows=[
            quality("s1", "tv1", TV_OLD, v2=False, rebuffer_count=3, rebuffer_duration_ms=9000),
            quality("s2", "tv2", TV_NEW, playback_duration_ms=900_000),
        ])
        self.assertEqual({row["client_version"] for row in payload["cohorts"]},
                         {"0.1.125", "0.1.127"})
        old = cohort(payload, "android_tv", client_version="0.1.125")
        new = cohort(payload, "android_tv", client_version="0.1.127")
        self.assertEqual(old["duration_definition"], "wall_clock")
        self.assertEqual(new["duration_definition"], "watched_only")
        pair = payload["comparability"][0]
        self.assertIn("duration_definition", pair["barriers"])
        self.assertIn("denominator_basis", pair["barriers"])
        self.assertFalse(pair["comparable"])
        self.assertEqual(payload["totals"]["sessions"], 2)

    def test_a_release_instant_splits_the_window_without_hiding_either_side(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_OLD, ts=BASE + 100),
                                       quality("s2", "tv2", TV_OLD, ts=BASE + 5000)],
                         cutover=BASE + 3600)
        self.assertEqual({row["release_side"] for row in payload["cohorts"]},
                         {"before", "after"})
        self.assertEqual(cohort(payload, "android_tv", release_side="before")["sessions"], 1)
        self.assertEqual(cohort(payload, "android_tv", release_side="after")["sessions"], 1)
        self.assertEqual(payload["cutover"], "2025-12-29T10:20:00Z")

    def test_a_window_without_a_release_instant_has_no_release_side_claim(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_OLD)])
        self.assertIsNone(payload["cutover"])
        self.assertIsNone(payload["cohorts"][0]["release_side"])

    def test_an_unattributable_version_is_its_own_cohort(self):
        payload = report(quality_rows=[quality("s1", "tv1", BROWSER, platform=None, v2=False),
                                       quality("s2", "tv2", TV_NEW)])
        self.assertEqual({row["client_version"] for row in payload["cohorts"]},
                         {"unknown", "0.1.127"})
        unknown = cohort(payload, "web", client_version="unknown")
        self.assertEqual(unknown["version_source"], "engine_only")
        self.assertIn("client_version_unknown", payload["comparability"][0]["barriers"])

    def test_synthetic_sessions_never_reach_the_viewer_baseline(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW),
                                       quality("s2", "tv2", HARNESS, platform="android_tv")])
        self.assertEqual({row["origin"] for row in payload["cohorts"]}, {"synthetic", "viewer"})
        harness = cohort(payload, "android_tv", origin="synthetic")
        self.assertEqual(harness["sessions"], 1)
        self.assertTrue(payload["comparability"][0]["barriers"])
        self.assertEqual(payload["totals"]["synthetic_sessions"], 1)
        self.assertEqual(payload["totals"]["viewer_sessions"], 1)

    def test_a_single_device_cohort_is_flagged_as_not_a_client_measurement(self):
        payload = report(quality_rows=[quality(f"s{index}", "tv1", TV_NEW)
                                       for index in range(31)])
        tv = cohort(payload, "android_tv")
        self.assertTrue(tv["denominated_sessions_at_least_min"])
        self.assertEqual(tv["devices"], 1)
        self.assertEqual(tv["largest_device_share"], 1.0)
        self.assertTrue(tv["single_device_risk"])

    def test_the_minimum_counts_denominated_sessions_not_reported_rows(self):
        payload = report(sample_rows=[sample(f"s{index}", f"tv{index}", 1)
                                      for index in range(31)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["sessions"], 31)
        self.assertFalse(tv["denominated_sessions_at_least_min"])
        self.assertEqual(payload["totals"]["calibratable_cohorts"], [])
        self.assertEqual(tv["coverage"]["denominator"], 0.0)
        self.assertFalse(tv["single_device_risk"])
        self.assertEqual(tv["devices"], 31)
        # The platform gate counts sessions that carry a denominator, so 31 sealed-less rows
        # answer the roadmap question with a named zero instead of an absent platform.
        gate = payload["totals"]["platform_gate"]
        self.assertEqual([row["client_platform"] for row in gate], ["android_tv"])
        self.assertEqual(gate[0]["sessions"], 31)
        self.assertEqual(gate[0]["denominated_sessions"], 0)
        self.assertEqual(gate[0]["denominated_viewer_sessions"], 0)
        self.assertFalse(gate[0]["at_least_min"])

    def test_a_sealed_row_states_its_evidence_instead_of_a_version_storage_never_recorded(self):
        # ``metrics_version`` is not a column and a counter can never be NULL there, so no
        # sealed row can prove which route wrote it - it publishes its evidence instead. For
        # this family that evidence is strong: the released Kotlin body declares every counter
        # non-nullable and the client's Retrofit mapper runs with ``encodeDefaults = true``, so
        # the zeros below were counted and the reader keeps them as zeros.
        payload = report(quality_rows=[
            quality("s1", "tv1", TV_OLD, v2=False, rebuffer_count=0, dropped_frames=0,
                    seek_resume_count=0),
            quality("s2", "tv2", TV_NEW, rebuffer_count=2, dropped_frames=40,
                    seek_resume_count=1),
        ])
        legacy = cohort(payload, "android_tv", client_version="0.1.125")
        self.assertEqual(legacy["report_format"], "contract_unrecorded")
        self.assertEqual(legacy["counters_evidence"], {"counters_stated": 1})
        self.assertEqual(legacy["excluded_counters"]["sessions"], 0)
        self.assertEqual(legacy["coverage"]["counters"], 1.0)
        self.assertEqual(legacy["dropped_frames"], 0)
        self.assertEqual(legacy["rebuffer"]["count"], 0)
        self.assertEqual(legacy["first_frame"]["samples"], 1)
        self.assertEqual(legacy["first_frame"]["samples_certified"], 1)
        modern = cohort(payload, "android_tv", client_version="0.1.127")
        self.assertEqual(modern["report_format"], "contract_unrecorded")
        self.assertEqual(modern["coverage"]["counters"], 1.0)
        self.assertEqual(modern["dropped_frames"], 40)
        self.assertEqual(modern["seek"]["seek_resume_count"], 1)

    def test_a_sample_certifies_a_counter_a_v1_report_left_defaulted(self):
        payload = report(
            quality_rows=[quality("s1", "tv1", TV_OLD, v2=False, dropped_frames=0,
                                  rebuffer_count=0)],
            sample_rows=[sample("s1", "tv1", 1, dropped_frames=120,
                                watched_duration_ms=60_000)],
        )
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["excluded_counters"]["sessions"], 0)
        self.assertEqual(tv["dropped_frames"], 120)
        self.assertEqual(tv["coverage"]["counters"], 1.0)

    def test_stall_axes_and_their_causes_are_reported_apart(self):
        payload = report(sample_rows=[
            sample("s1", "tv1", 1, watched_duration_ms=600_000, rebuffer_duration_ms=20_000,
                   stall_seek_ms=12_000, stall_hidden_ms=3000, stall_open_ms=4000,
                   stall_cause="delivery"),
            sample("s2", "tv1", 1, watched_duration_ms=600_000, rebuffer_duration_ms=10_000,
                   stall_seek_ms=8000, stall_hidden_ms=2000, stall_open_ms=1500,
                   stall_cause="seek"),
        ])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["stalls"]["seek_ms"], 20_000)
        self.assertEqual(tv["stalls"]["hidden_ms"], 5000)
        self.assertEqual(tv["stalls"]["delivery_ms"], 25_000)
        self.assertEqual(tv["stalls"]["open_sessions"], 2)
        self.assertEqual(tv["stalls"]["open_causes"], {"delivery": 1, "seek": 1})
        self.assertNotEqual(tv["stalls"]["seek_ms"] + tv["stalls"]["hidden_ms"],
                            tv["rebuffer"]["duration_ms"])


class ServerBackgroundTests(unittest.TestCase):
    def test_scans_are_counted_apart_and_never_enter_a_denominator(self):
        payload = report(
            quality_rows=[quality("s1", "tv1", TV_NEW)],
            usage_rows=[usage("s1", "tv1", sent=400_000),
                        usage("s1", "tv1", status=499, sent=60_000, ts=BASE + 200),
                        usage("s1", "tv1", status=503, sent=0, ts=BASE + 260),
                        scan()],
            aggregated_background=[{"kind": "scan", "events": 4200, "bytes": 9_500_000,
                                    "devices": 3, "cancelled_requests": 2,
                                    "cancelled_bytes": 0, "overload_requests": 0,
                                    "error_requests": 4, "session_id_stated": 0}],
        )
        background = payload["background"]
        # The exact SQL aggregate replaces the bounded row count for the background kind.
        self.assertEqual(background["kinds"]["scan"]["bytes"], 9_500_000)
        self.assertEqual(background["kinds"]["scan"]["events"], 4200)
        self.assertEqual(background["kinds"]["scan"]["devices"], 3)
        self.assertEqual(background["scan_background_bytes"], 9_500_000)
        self.assertEqual(background["scan_share_of_window_bytes"],
                         background["kinds"]["scan"]["bytes_share"])
        self.assertEqual(background["playback_overload_events"], 1)
        self.assertEqual(background["playback_cancelled_requests"], 1)
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["media"]["bytes"], 400_000)
        self.assertEqual(tv["media"]["requests"], 3)
        self.assertEqual(tv["media"]["overload_requests"], 1)
        self.assertEqual(tv["cancellation"]["cancelled_requests"], 1)
        self.assertEqual(tv["cancellation"]["cancelled_bytes"], 60_000)
        self.assertEqual(tv["cancellation"]["sessions_reporting_post_cancel"], 1)
        self.assertNotIn("scan", json.dumps(tv["media"]))
        self.assertLess(tv["denominator_hours"], 1.0)

    def test_bytes_served_on_an_error_status_are_not_media_bytes(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW)],
                         usage_rows=[usage("s1", "tv1", sent=100_000),
                                     usage("s1", "tv1", status=500, sent=25_000,
                                           ts=BASE + 240)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["media"]["bytes"], 100_000)
        self.assertEqual(tv["media"]["bytes_on_error_status"], 25_000)

    def test_a_prewarm_is_not_media(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW)],
                         usage_rows=[usage("s1", "tv1", sent=200_000),
                                     usage("s1", "tv1", kind="prewarm", sent=70_000,
                                           ts=BASE + 60)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["media"]["bytes"], 200_000)
        self.assertEqual(tv["media"]["prewarm_bytes"], 70_000)
        self.assertEqual(payload["background"]["kinds"]["prewarm"]["bytes"], 70_000)
        self.assertEqual(payload["background"]["kinds"]["playback"]["bytes"], 200_000)

    def test_excess_transfer_is_a_named_proxima_not_a_measurement(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW)],
                         usage_rows=[usage("s1", "tv1", sent=900_000)])
        media = cohort(payload, "android_tv")["media"]
        self.assertEqual(media["basis"], "bitrate_x_denominator_proxima")
        self.assertEqual(media["expected_bytes_proxima"], 450_000_000)
        self.assertEqual(media["excess_bytes"], 900_000 - 450_000_000)
        self.assertLess(media["excess_ratio"], 0.0)
        self.assertEqual(media["sessions_with_bitrate"], 1)

    def test_session_identifier_coverage_is_published_against_the_criterion(self):
        payload = report(usage_rows=[usage("s1", "tv1"), usage("", "tv2", ts=BASE + 200)])
        background = payload["background"]
        self.assertEqual(background["session_id_coverage"], 0.5)
        self.assertFalse(background["session_id_coverage_at_least_min"])
        self.assertEqual(payload["criteria"]["min_session_id_coverage"], 0.9)
        self.assertEqual(background["kinds"]["playback"]["session_id_stated"], 1)

    def test_a_window_only_match_is_labelled_as_one(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW)],
                         usage_rows=[usage("", "tv1")])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["correlation"]["by"], "window_only")
        self.assertEqual(tv["media"]["sessions_correlated"], 1)
        self.assertEqual(tv["media"]["bytes"], 500_000)

    def test_an_identifier_match_is_labelled_as_one(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW)],
                         usage_rows=[usage("s1", "tv1"), usage("other", "tv1", ts=BASE + 130)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["correlation"]["by"], "session_id")
        self.assertEqual(tv["media"]["bytes"], 500_000)

    def test_an_unrelated_device_is_not_attached_to_the_session(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW)],
                         usage_rows=[usage("", "other-device")])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["media"]["bytes"], 0)
        self.assertEqual(tv["correlation"]["by"], "no_data")


class PrivacyAndRepeatabilityTests(unittest.TestCase):
    def test_the_payload_carries_no_identifier(self):
        payload = report(
            quality_rows=[quality("s1", "tv1", TV_NEW), quality("s2", "tv2", HARNESS)],
            sample_rows=[sample("s3", "tv3", 1, watched_duration_ms=60_000,
                                error_category="network")],
            usage_rows=[usage("s1", "tv1"), usage("s2", "tv2", status=499, sent=0)],
        )
        text = json.dumps(payload, sort_keys=True)
        for secret in ("s1", "s2", "s3", "tv1", "tv2", "tv3", "telegram:-100", "AdultHubTV",
                       "python-requests", "100.64.0.10", "ExoPlayer"):
            self.assertNotIn(secret, text)
        self.assertEqual(payload["privacy"]["omitted"],
                         ["client_ip", "user_agent", "device_id", "session_id", "video_id",
                          "video_title"])
        for row in payload["cohorts"]:
            self.assertNotIn("device_id", row)
            self.assertNotIn("user_agent", row)
            self.assertNotIn("video_id", row)

    def test_the_only_client_strings_are_enforced_vocabularies(self):
        payload = report(sample_rows=[sample("s1", "tv1", 1, error_category="network",
                                             stall_cause="seek", stall_open_ms=1500,
                                             watched_duration_ms=60_000)])
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["stalls"]["error_categories"], {"network": 1})
        self.assertEqual(tv["stalls"]["open_causes"], {"seek": 1})

    def test_the_same_rows_build_the_same_report(self):
        rows = {
            "quality_rows": [quality("s1", "tv1", TV_NEW),
                             quality("s2", "tv2", TV_OLD, v2=False)],
            "sample_rows": [sample("s1", "tv1", 1, watched_duration_ms=60_000,
                                   stall_open_ms=900, stall_cause="seek")],
            "usage_rows": [usage("s1", "tv1"), usage("s2", "tv2", status=499, sent=0)],
        }
        first = report(**rows)
        reversed_input = report(**{key: list(reversed(value)) for key, value in rows.items()})
        self.assertEqual(first, reversed_input)
        self.assertEqual(measure.content_sha256(first["totals"]),
                         measure.content_sha256(reversed_input["totals"]))
        moved = report(**{**rows, "sample_rows": [sample("s1", "tv1", 1,
                                                         watched_duration_ms=61_000)]})
        self.assertNotEqual(measure.content_sha256(first["totals"]),
                            measure.content_sha256(moved["totals"]))

    def test_a_row_outside_the_window_is_not_part_of_the_report(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW, ts=BASE - 400)])
        self.assertEqual(payload["cohorts"], [])
        self.assertEqual(payload["totals"]["sessions"], 0)
        # The input count is still published, so a reader sees the row existed.
        self.assertEqual(payload["totals"]["quality_rows"], 1)

    def test_the_window_is_named_in_the_payload(self):
        payload = report(quality_rows=[quality("s1", "tv1", TV_NEW, ts=BASE)])
        self.assertEqual(payload["window"], {"start": "2025-12-29T09:20:00Z",
                                             "end": "2025-12-29T11:20:00Z", "hours": 2.0})


class ReadPathTests(unittest.TestCase):
    class _Conn:
        def __init__(self, resolver):
            self.resolver = resolver
            self.queries = []
            self.bound = []

        def execute(self, sql, params=None):
            self.queries.append(sql)
            self.bound.append((sql, list(params or ())))
            self._rows = self.resolver(sql)
            return self

        def fetchone(self):
            return self._rows[0] if self._rows else (None,)

        def fetchall(self):
            return self._rows

    @staticmethod
    def _project(rows, columns):
        # A driver hands rows back positionally, so the fixtures do too: the read path is
        # only correct if its column order and its mapping agree.
        return [tuple(row[name] for name in columns) for row in rows]

    def _tables(self, sql):
        if "MAX(ts)" in sql:
            return [(BASE,)]
        if "resolver_playback_quality_events" in sql:
            return self._project([quality("s1", "tv1", TV_NEW, ts=BASE)],
                                 measure.QUALITY_COLUMNS)
        if "resolver_playback_progress_events" in sql:
            return self._project([sample("s1", "tv1", 1, watched_duration_ms=60_000, ts=BASE)],
                                 measure.PROGRESS_COLUMNS)
        if "GROUP BY kind" in sql:
            return [("scan", 12, 4_000_000, 2, 0, 0, 0, 1, 0)]
        return self._project([usage("s1", "tv1", ts=BASE)], measure.USAGE_COLUMNS)

    def test_the_read_path_builds_a_hashed_report_from_the_released_tables(self):
        conn = self._Conn(self._tables)
        payload = measure.read_measurement_report(conn, window_start=BASE,
                                                  window_end=BASE + 3600)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["shape"], measure.REPORT_SHAPE)
        self.assertEqual(payload["row_counts"], {"quality": 1, "samples": 1, "usage": 1,
                                                 "truncated": False})
        self.assertRegex(payload["content_sha256"], r"^[0-9a-f]{64}$")
        tv = cohort(payload, "android_tv")
        self.assertEqual(tv["sessions"], 1)
        self.assertEqual(tv["denominator_basis"], "watched_only")
        self.assertEqual(tv["media"]["bytes"], 500_000)
        self.assertEqual(payload["background"]["kinds"]["scan"]["bytes"], 4_000_000)
        # Four statements, one per shape of read: the client tables in full, the background
        # as a single aggregate, and no MAX probe while a window is named.
        self.assertEqual(len(conn.queries), 4)
        self.assertIn("GROUP BY kind", conn.queries[-1])
        self.assertIn("ORDER BY ts DESC, session_id, report_seq DESC", conn.queries[1])
        self.assertNotIn("MAX(ts)", "".join(conn.queries))

    def test_the_hash_covers_the_body_and_not_itself(self):
        conn = self._Conn(self._tables)
        first = measure.read_measurement_report(conn, window_start=BASE, window_end=BASE + 3600)
        second = measure.read_measurement_report(conn, window_start=BASE,
                                                 window_end=BASE + 3600)
        self.assertEqual(first["content_sha256"], second["content_sha256"])
        body = {key: value for key, value in first.items() if key != "content_sha256"}
        self.assertEqual(first["content_sha256"], measure.content_sha256(body))
        self.assertNotIn("content_sha256", body)

    def test_the_latest_instant_is_used_when_no_window_is_named(self):
        conn = self._Conn(self._tables)
        payload = measure.read_measurement_report(conn, hours=48)
        self.assertEqual(payload["window"]["start"], "2025-12-27T09:20:00Z")
        self.assertEqual(payload["window"]["end"], "2025-12-29T09:20:00Z")
        self.assertIn("MAX(ts)", "".join(conn.queries))

    def test_a_bounded_read_is_published_as_a_floor(self):
        rows = self._project([usage("s1", "tv1", ts=BASE)] * 5, measure.USAGE_COLUMNS)
        conn = self._Conn(lambda sql: [] if "GROUP BY kind" in sql else rows)
        payload = measure.read_measurement_report(conn, window_start=BASE,
                                                 window_end=BASE + 3600, limit=5)
        self.assertTrue(payload["row_counts"]["truncated"])
        self.assertEqual(payload["totals"]["sample_rows"], 5)

    def test_a_database_with_no_telemetry_reports_no_data(self):
        conn = self._Conn(lambda sql: [] if "MAX(ts)" not in sql else [(None,)])
        payload = measure.read_measurement_report(conn)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["cohorts"], [])
        self.assertIsNone(payload["background"]["session_id_coverage"])
        self.assertIsNone(payload["totals"]["denominator_hours"])
        self.assertFalse(payload["row_counts"]["truncated"])

    def test_a_window_bound_reaches_the_driver_as_a_timestamp_not_an_epoch(self):
        """`ts` is timestamptz, so a bound number is an undefined operator on a real server.

        The pure core counts in epoch seconds and that is correct there; only the parameter
        has to be a timestamp, and an epoch reaching the driver would fail every read in
        production while a stub connection stays green.
        """
        conn = self._Conn(self._tables)
        measure.read_measurement_report(conn, window_start=BASE, window_end=BASE + 3600)

        windowed = [params for sql, params in conn.bound if "ts >=" in sql]
        self.assertEqual(len(windowed), 4, "a windowed read was not attempted")
        for params in windowed:
            self.assertEqual([value for value in params if isinstance(value, float)], [],
                             f"an epoch bound timestamptz: {params}")
            self.assertEqual(sum(isinstance(value, datetime) for value in params), 2, params)

    def test_a_row_the_server_hands_back_as_a_timestamp_is_counted_like_an_epoch(self):
        stamp = datetime.fromtimestamp(BASE, timezone.utc)

        def tables(sql):
            if "GROUP BY kind" in sql:
                return self._tables(sql)  # that read's first column is a kind, not an instant
            return [(stamp,) + tuple(row[1:]) for row in self._tables(sql)]

        payload = measure.read_measurement_report(self._Conn(tables), window_start=BASE,
                                                 window_end=BASE + 3600)
        self.assertEqual(payload["totals"]["sessions"], 1)
        self.assertEqual(cohort(payload, "android_tv")["watched_duration_ms"], 60_000)
        self.assertEqual(payload["window"], {"start": "2025-12-29T09:20:00Z",
                                            "end": "2025-12-29T10:20:00Z", "hours": 1.0})


def _project_row(row, columns):
    # A driver hands rows back positionally, so the fixtures do too: a read is only correct
    # if its column order and its mapping agree.
    return tuple(row[name] for name in columns)


def _window_rows(kind):
    """What the released tables hand back for the one session these fixtures describe."""
    if kind == "quality":
        return [_project_row(quality("s1", "tv1", TV_NEW, ts=BASE), measure.QUALITY_COLUMNS)]
    if kind == "samples":
        return [_project_row(sample("s1", "tv1", 1, watched_duration_ms=60_000, ts=BASE),
                             measure.PROGRESS_COLUMNS)]
    return [_project_row(usage("s1", "tv1", ts=BASE), measure.USAGE_COLUMNS)]


def _instant(seconds):
    """An instant the command line accepts, so a named window is not time-dependent."""
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReadOnlyReportToolTests(unittest.TestCase):
    """The baseline reaches an operator as a bounded read-only command, not as a new route.

    ``ROADMAP`` "Teraz 1" asks for an odczyt and an export of aggregates, and a release cut is
    frozen by its own instant, so the read has to be repeatable from a shell on the resolver
    host. It never asks for a public endpoint, and a route would owe a caller that has to be
    authenticated, rate limited and kept honest about privacy forever - so the production
    consumer of the sample table is ``tools/report_playback_measurement.py`` and these tests
    hold it to the guarantees the route was meant to have.
    """

    class _Conn:
        """A driver stand-in: records every statement and answers each read in kind."""

        def __init__(self, read_only="on"):
            self.read_only = read_only
            self.statements: list[str] = []
            self.sql: list[str] = []
            self.rolled_back = 0
            self.closed = 0

        def execute(self, sql, params=None):
            statement = " ".join(str(sql).split())
            self.sql.append(statement)
            self.statements.append(statement[:40].lower())
            # The first phrase that fits answers the read, so a column list can never be
            # mistaken for the table it selects from.
            if statement.lower().startswith("show"):
                self._rows = [(self.read_only,)]
            elif "MAX(ts)" in statement:
                self._rows = [(BASE,)]
            elif "GROUP BY kind" in statement:
                self._rows = [("scan", 12, 4_000_000, 2, 0, 0, 0, 1, 0)]
            elif "resolver_playback_quality_events" in statement:
                self._rows = _window_rows("quality")
            elif "resolver_playback_progress_events" in statement:
                self._rows = _window_rows("samples")
            else:
                self._rows = _window_rows("usage")
            return self

        def fetchone(self):
            return self._rows[0] if self._rows else (None,)

        def fetchall(self):
            return list(self._rows)

        def rollback(self):
            self.rolled_back += 1
            self.statements.append("rollback")

        def close(self):
            self.closed += 1
            self.statements.append("close")

    class _Db:
        """Stands in for ``common.db`` so no socket is ever opened."""

        def __init__(self, conn, error=None):
            self.conn = conn
            self.error = error
            self.connects = 0

        def connect(self, url=None, **_kwargs):
            self.connects += 1
            if self.error is not None:
                raise self.error
            return self.conn

    def setUp(self):
        from tools import report_playback_measurement as tool
        self.tool = tool
        self.tmp = Path(tempfile.mkdtemp(prefix="measure-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run(self, argv, conn=None, error=None):
        """``main`` with the database swapped out, and both output streams captured."""
        conn = self._Conn() if conn is None else conn
        out, err = io.StringIO(), io.StringIO()
        with patch.object(self.tool, "db", self._Db(conn, error)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = self.tool.main(["--db-url", "dbname=synthetic", *argv])
        return code, out.getvalue(), err.getvalue(), conn

    def test_the_guard_refuses_a_write_before_it_reaches_any_connection(self):
        inner = self._Conn()
        guarded = self.tool.ReadOnlyConn(inner)

        for statement in ("INSERT INTO resolver_usage_events VALUES (1)",
                          "DELETE FROM resolver_playback_quality_events WHERE ts < %s",
                          "UPDATE videos SET playable = 0",
                          "CREATE INDEX loud ON resolver_playback_progress_events (ts)",
                          "VACUUM", "CALL something()"):
            with self.subTest(statement=statement.split()[0]):
                with self.assertRaises(self.tool.UsageError):
                    guarded.execute(statement)

        self.assertEqual(inner.sql, [])

    def test_the_guard_still_carries_a_read(self):
        inner = self._Conn()

        self.tool.ReadOnlyConn(inner).execute(
            "SELECT ts FROM resolver_playback_progress_events WHERE ts >= %s", (BASE,))

        self.assertEqual(len(inner.sql), 1)

    def test_the_report_is_read_inside_a_transaction_the_server_confirms_read_only(self):
        _code, _out, _err, conn = self._run(["--window-start", _instant(BASE),
                                            "--window-end", _instant(BASE + 3600)])
        heads = conn.statements

        self.assertTrue(heads[0].startswith("begin read only"))
        self.assertIn("show transaction_read_only", heads)
        self.assertIn("set local statement_timeout", " ".join(heads))
        self.assertIn("set local lock_timeout", " ".join(heads))
        self.assertIn("rollback", heads)
        self.assertNotIn("commit", heads)
        self.assertEqual(conn.rolled_back, 1)
        self.assertEqual(conn.closed, 1)
        # The sample table is the consumer this whole delta exists for, and no statement
        # this run sent may write: the tool is a read, not a report job.
        joined = "".join(conn.sql).upper()
        self.assertIn("RESOLVER_PLAYBACK_PROGRESS_EVENTS", joined)
        self.assertNotIn("INSERT", joined)
        self.assertNotIn("UPDATE", joined)

    def test_the_timeouts_reach_the_server_as_literals_because_set_takes_no_parameter(self):
        """A bind parameter in `SET` is a syntax error on a real server, so the ceiling is text."""
        _code, _out, _err, conn = self._run(["--statement-timeout-ms", "7500"])

        ceilings = [sql for sql in conn.sql if sql.lower().startswith("set local")]
        self.assertEqual(ceilings, ["SET LOCAL statement_timeout = 7500",
                                    "SET LOCAL lock_timeout = 250"])

    def test_a_ceiling_that_is_not_a_number_is_refused_and_never_reaches_the_statement(self):
        for junk in ("7500; DROP TABLE resolver_usage_events", "1s", None, [], True):
            with self.subTest(ceiling=junk):
                with self.assertRaises(self.tool.UsageError):
                    self.tool._ms(junk)

        db = self._Db(self._Conn())
        with patch.object(self.tool, "db", db):
            with contextlib.redirect_stderr(io.StringIO()):
                code = self.tool.main(["--db-url", "dbname=synthetic", "--statement-timeout-ms",
                                       "0"])
        self.assertEqual(code, 2)
        self.assertEqual(db.connects, 0)

    def test_a_session_the_server_does_not_declare_read_only_is_closed_and_refused(self):
        code, out, err, conn = self._run([], conn=self._Conn(read_only="off"))

        self.assertEqual(code, 2)
        self.assertIn("not read-only", err)
        self.assertEqual(out, "")
        self.assertEqual(conn.closed, 1)

    def test_the_command_line_publishes_aggregates_for_a_named_window(self):
        destination = self.tmp / "measure.json"

        code, out, _err, _conn = self._run(["--window-start", _instant(BASE),
                                           "--window-end", _instant(BASE + 3600),
                                           "--out", str(destination)])
        self.assertEqual(code, 0)
        report = json.loads(destination.read_text())

        self.assertTrue(report["ok"])
        self.assertEqual(report["shape"], measure.REPORT_SHAPE)
        self.assertEqual(report["read_only"]["verified"], True)
        self.assertEqual(report["row_counts"], {"quality": 1, "samples": 1, "usage": 1,
                                                "truncated": False})
        self.assertEqual(cohort(report, "android_tv")["sessions"], 1)
        self.assertEqual(cohort(report, "android_tv")["media"]["bytes"], 500_000)
        self.assertEqual(report["background"]["kinds"]["scan"]["bytes"], 4_000_000)
        # Nothing raw crossed the boundary: a device, a session or a film would be a leak.
        self.assertNotIn("tv1", json.dumps(report, default=str))
        self.assertNotIn("-100:x:s", json.dumps(report, default=str))
        self.assertEqual(out.split()[0], report["content_sha256"])

    def test_a_re_read_of_a_frozen_window_is_the_same_report(self):
        digest = json.loads(self._run([])[1])["content_sha256"]

        code, second, err, _conn = self._run(["--expect-sha", digest])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(second)["content_sha256"], digest)

        code, _out, err, _conn = self._run(["--expect-sha", "0" * 64])
        self.assertEqual(code, 2)
        self.assertIn("window drifted", err)

    def test_the_written_report_is_readable_by_its_owner_only_and_leaves_no_temp(self):
        destination = self.tmp / "nested" / "measure.json"

        self.assertEqual(self._run(["--out", str(destination)])[0], 0)

        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list((self.tmp / "nested").glob(".measure-*")), [])

    def test_a_request_this_tool_will_not_attempt_is_one_line_and_no_connection(self):
        cases = (
            (["--window-start", "last tuesday"], "--window-start"),
            (["--hours", "0"], "--hours"),
            (["--hours", "999999"], "--hours"),
            (["--limit", "0"], "--limit"),
            (["--statement-timeout-ms", "1"], "--statement-timeout-ms"),
        )
        for argv, marker in cases:
            with self.subTest(argv=argv):
                db = self._Db(self._Conn())
                with patch.object(self.tool, "db", db):
                    code, _out, err = self._quiet(
                        lambda argv=argv: self.tool.main(["--db-url", "dbname=synthetic", *argv]))
                self.assertEqual(code, 2)
                self.assertIn(marker, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(db.connects, 0)

    def test_a_missing_database_url_is_refused_without_a_connection(self):
        db = self._Db(self._Conn(), error=AssertionError("a connect would be a bug"))
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(self.tool, "db", db):
                code, _out, err = self._quiet(lambda: self.tool.main([]))

        self.assertEqual(code, 2)
        self.assertIn("no database URL", err)
        self.assertEqual(db.connects, 0)

    def test_a_database_that_cannot_be_read_degrades_to_one_line(self):
        code, _out, err, _conn = self._run([], error=RuntimeError("could not connect"))

        self.assertEqual(code, 3)
        self.assertIn("unavailable", err)
        self.assertNotIn("Traceback", err)

    def test_a_read_that_hit_its_cap_is_reported_as_a_cap(self):
        code, out, _err, _conn = self._run(["--limit", "1"])

        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["row_counts"]["truncated"])

    def test_the_privacy_self_check_refuses_a_payload_that_grew_an_identifier(self):
        clean = measure.build_report([], [], [], window_start=BASE, window_end=BASE + 3600)
        self.tool.assert_no_identifiers(clean)

        for poisoned in ({"cohorts": [{"device_id": "tv1"}]},
                        {"cohorts": [{"video_id": "telegram:-100:x:s"}]},
                        {"cohorts": [{"name": "0" * 40}]}):
            with self.subTest(payload=list(poisoned["cohorts"][0])):
                with self.assertRaises(self.tool.UsageError):
                    self.tool.assert_no_identifiers(poisoned)

    def test_help_answers_without_a_database(self):
        db = self._Db(self._Conn(), error=AssertionError("--help must not connect"))
        with patch.object(self.tool, "db", db):
            with contextlib.suppress(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                self.tool.main(["--help"])
        self.assertEqual(db.connects, 0)

    def _quiet(self, call):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = call()
        return code, out.getvalue(), err.getvalue()

    # --- the HTTP surface stays exactly as released -------------------------------------

    def _sessions_endpoint(self, module, path="/api/v2/playback/sessions"):
        router = module.build_router(self._Admin())
        return next(route.endpoint for route in router.routes if route.path == path)

    class _Admin:
        HUB_DB_URL = "postgresql://test@invalid/unused"

        def _admin_blocked(self, _request):
            return False

        @staticmethod
        def JSONResponse(content, status_code=200):
            from fastapi.responses import JSONResponse
            return JSONResponse(content=content, status_code=status_code)

    class _RouteConn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, sql, params=None):
            self.sql = getattr(self, "sql", [])
            self.sql.append(sql)
            return self

        def fetchone(self):
            return (BASE,)

        def fetchall(self):
            return []

    def _request(self):
        return Request({"type": "http", "method": "GET", "headers": [],
                        "client": ("127.0.0.1", 12345)})

    def test_the_admin_router_gained_no_measurement_route_and_sessions_still_answers(self):
        from resolver import admin_v2_playback_sessions as module

        router = module.build_router(self._Admin())
        self.assertEqual([route.path for route in router.routes], ["/api/v2/playback/sessions"])

        original = module.db.connection
        module.db.connection = lambda url, **_kw: self._RouteConn()
        try:
            sessions = asyncio.run(self._sessions_endpoint(module)(self._request(), limit=25,
                                                                   offset=0))
        finally:
            module.db.connection = original
        self.assertTrue(sessions["ok"])
if __name__ == "__main__":
    unittest.main()
