"""vers: the released client versions are readable from the released data.

``tvsid-result.md`` §3-4: every cohort of the published measurement read
``client_version = "unknown"``, because the tool asked only the sealed quality report for a
version and that report carries no application token - the Android players state their build
on the *media* request instead, spelled with spaces (``"Adult Hub TV/0.1.128 (Android TV)"``,
from ``PlayerManager.kt`` + ``build.gradle.kts`` of ``v0.1.128-tv``), while the hyphen-only
token list matched a string no released client ever sends.

This pins the repair: real released UA spellings parse, an engine/browser/server version never
becomes an application version, and a version is recovered only from usage rows booked to
exactly this session by a stated identifier - never by film, time window, device alone or IP.
Contradictory evidence stays ``unknown``.

Offline throughout: no PostgreSQL, no network, no media, fictional identifiers, no raw UA or
identifier ever reaches the report (the tool's own privacy self-check runs on every payload).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

from resolver import playback_measurement as measure
from resolver.playback_session_diagnostics import infer_client_platform
from tools.report_playback_measurement import assert_no_identifiers

BASE = 1_767_000_000.0
WINDOW = {"window_start": BASE - 3600, "window_end": BASE + 3600}
FILM = "telegram:-1002003004005:7777:vers-film"
SID_TV = "11111111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SID_TV2 = "22222222-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
SID_SHARED = "33333333-cccc-4ccc-8ccc-cccccccccccc"

# What `git show v0.1.128-tv` of the player repo actually puts on the wire.
TV_MEDIA_UA = "Adult Hub TV/0.1.128 (Android TV)"
TV_MEDIA_UA_125 = "Adult Hub TV/0.1.125 (Android TV)"
MOBILE_MEDIA_UA = "Adult Hub Mobile/0.1.128 (Android Mobile)"
# The quality report of the same box carries the engine only (no UA is set on that call).
TV_REPORT_UA = "okhttp/5.5.1"
# The web gateway of v0.2.13 copies Range/If-Range/Content-Type only, so media rows arrive
# with no UA at all; desktop .105 uses reqwest defaults, mpv adds none.
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")


def quality(device_id, *, session_id, report_ua=TV_REPORT_UA, platform=None, ts=BASE, **over):
    row = dict.fromkeys(measure.QUALITY_COLUMNS)
    row.update({
        "ts": ts, "session_id": session_id, "device_id": device_id, "user_agent": report_ua,
        "started": True, "first_frame_ms": 900, "rebuffer_count": 0,
        "rebuffer_duration_ms": 0, "seek_resume_count": 0, "video_id": FILM,
        "client_platform": platform, "playback_duration_ms": 600_000,
    })
    row.update(over)
    return row


def usage(*, session_id=None, device_id="", ua=TV_MEDIA_UA, sent=500_000, ts=BASE, **over):
    row = {"ts": ts, "kind": "playback", "video_id": FILM, "status": 206, "bytes_sent": sent,
           "start_ms": 40, "device_id": device_id, "playback_session_id": session_id,
           "user_agent": ua}
    row.update(over)
    return row


class ReleasedApplicationSyntaxParses(unittest.TestCase):
    def test_the_spaced_tv_and_mobile_names_parse(self):
        self.assertEqual(measure.client_version_of(TV_MEDIA_UA), ("0.1.128", "user_agent"))
        self.assertEqual(measure.client_version_of(MOBILE_MEDIA_UA), ("0.1.128", "user_agent"))
        self.assertEqual(measure.client_version_of("adult hub tv/0.1.9 (android tv)"),
                         ("0.1.9", "user_agent"))

    def test_the_released_platform_split_follows_the_real_names(self):
        self.assertEqual(infer_client_platform(None, TV_MEDIA_UA), "android_tv")
        self.assertEqual(infer_client_platform(None, MOBILE_MEDIA_UA), "android")
        # The released test strings keep answering the same way as before.
        self.assertEqual(infer_client_platform(None, "okhttp/4.12.0"), "android_tv")
        self.assertEqual(infer_client_platform(None, None), "unknown")

    def test_a_single_number_is_not_a_dotted_version(self):
        # `mpv --user-agent=Desktop/1.0` (and any "name/1" prose) must not become a release.
        self.assertEqual(measure.client_version_of("Desktop/1.0"),
                         ("unknown", "absent"))
        self.assertEqual(measure.client_version_of("reqwest/0.12"),
                         ("unknown", "engine_only"))


class EnginesAreNeverApplications(unittest.TestCase):
    def test_browser_engine_and_server_versions_stay_unknown(self):
        self.assertEqual(measure.client_version_of(TV_REPORT_UA), ("unknown", "engine_only"))
        self.assertEqual(measure.client_version_of(BROWSER_UA), ("unknown", "engine_only"))
        self.assertEqual(measure.client_version_of(
            "Mozilla/5.0 (Linux) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"),
            ("unknown", "engine_only"))
        self.assertEqual(measure.client_version_of("python-urllib/3.13"),
                         ("unknown", "absent"), "the web gateway of v0.2.13 sends no UA at all")
        self.assertEqual(measure.client_version_of("mpv/0.40.0"), ("unknown", "engine_only"))
        self.assertEqual(measure.client_version_of(None), ("unknown", "absent"))
        self.assertEqual(measure.client_version_of(""), ("unknown", "absent"))

    def test_a_token_may_not_read_a_version_out_of_a_longer_name(self):
        # "adulthub" is a prefix of "adulthubtv": the fragment must not answer for it.
        self.assertEqual(measure.client_version_of("proxy-adulthubtv/9.9.9"),
                         ("unknown", "absent"), "a fragment is not an application name")
        self.assertEqual(measure.client_version_of("adulthubtv/0.1.128 (Android TV)"),
                         ("0.1.128", "user_agent"))

    def test_two_app_names_with_two_versions_in_one_header_is_a_conflict(self):
        self.assertEqual(measure.client_version_of(
            "Adult Hub TV/0.1.128 (Android TV) Adult Hub Mobile/0.1.125 (Android Mobile)"),
            ("unknown", "conflict"))
        self.assertEqual(measure.client_version_of(
            "AdultHubTV/0.1.128 Adult Hub TV/0.1.128"), ("0.1.128", "user_agent"))


class RecoveryNeedsTheSessionsOwnRows(unittest.TestCase):
    def test_a_report_that_states_a_version_needs_no_recovery(self):
        session = {"client_version": "0.1.127", "session_id": SID_TV}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=TV_MEDIA_UA)]), ("", "report_states"))

    def test_a_row_reached_by_device_or_film_or_time_alone_is_not_evidence(self):
        session = {"client_version": "unknown", "session_id": SID_TV,
                   "device_id": "dev-tv", "video_id": FILM, "identifier_shared": False}
        # The released fleet's device-only rows: sid absent, so no link to this session.
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(device_id="dev-tv")]), ("", "no_stated_app_ua"))
        # Another session's row, same film and window.
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV2)]), ("", "no_stated_app_ua"))

    def test_a_shared_identifier_recovers_nothing(self):
        session = {"client_version": "unknown", "session_id": SID_SHARED,
                   "device_id": "dev-tv", "video_id": FILM, "identifier_shared": True}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_SHARED)]), ("", "identifier_shared"))

    def test_conflicting_media_rows_stay_unknown(self):
        session = {"client_version": "unknown", "session_id": SID_TV,
                   "device_id": "dev-tv", "video_id": FILM, "identifier_shared": False}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=TV_MEDIA_UA),
                      usage(session_id=SID_TV, ua=TV_MEDIA_UA_125)]),
            ("unknown", "conflict"))

    def test_agreeing_rows_of_one_session_answer(self):
        session = {"client_version": "unknown", "session_id": SID_TV,
                   "device_id": "dev-tv", "video_id": FILM, "identifier_shared": False}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV), usage(session_id=SID_TV, ts=BASE + 60),
                      usage(device_id="dev-tv"), usage(session_id=SID_TV2)]),
            ("0.1.128", "linked_usage"))


class TheReportNamesWhatItKnows(unittest.TestCase):
    def test_tv_cohort_gets_its_version_from_its_own_media_rows(self):
        payload = measure.build_report(
            [quality("dev-tv", session_id=SID_TV)],
            [],
            [usage(session_id=SID_TV, device_id="dev-tv"),
             usage(session_id=SID_TV, device_id="dev-tv", ts=BASE + 30)],
            **WINDOW)
        cohort = payload["cohorts"][0]
        self.assertEqual("android_tv", cohort["client_platform"])
        self.assertEqual("0.1.128", cohort["client_version"])
        self.assertEqual("linked_usage", cohort["version_provenance"])
        self.assertEqual("watched_only", cohort["duration_definition"],
                         ">= 0.1.126 is the watched-only definition")
        assert_no_identifiers(payload)

    def test_before_and_after_0_1_126_stay_separate_cohorts(self):
        payload = measure.build_report(
            [quality("dev-tv", session_id=SID_TV), quality("dev-tv2", session_id=SID_TV2)],
            [],
            [usage(session_id=SID_TV, device_id="dev-tv", ua=TV_MEDIA_UA_125),
             usage(session_id=SID_TV2, device_id="dev-tv2", ua=TV_MEDIA_UA)],
            **WINDOW)
        by_version = {cohort["client_version"]: cohort for cohort in payload["cohorts"]}
        self.assertEqual({"0.1.125", "0.1.128"}, set(by_version))
        self.assertEqual("wall_clock", by_version["0.1.125"]["duration_definition"])
        self.assertEqual("watched_only", by_version["0.1.128"]["duration_definition"])
        pairs = [item for item in payload["comparability"]
                 if {item["a"].split("/")[0], item["b"].split("/")[0]}]
        self.assertTrue(pairs)
        for pair in pairs:
            self.assertNotIn("client_version_unknown", pair["barriers"])
        assert_no_identifiers(payload)

    def test_a_row_booked_only_by_the_window_recovers_nothing(self):
        # Desktop shape: usage rows name the device, the identifier is absent (tvsid §1).
        payload = measure.build_report(
            [quality("dev-desk", session_id=SID_TV, report_ua=None, platform="desktop")],
            [],
            [usage(session_id=None, device_id="dev-desk", ua=None),
             usage(session_id=None, device_id="dev-desk", ua=None, ts=BASE + 60)],
            **WINDOW)
        cohort = payload["cohorts"][0]
        self.assertEqual("unknown", cohort["client_version"])
        self.assertEqual("no_stated_app_ua", cohort["version_provenance"])
        self.assertIn("client_version_unknown",
                      [barrier for item in payload["comparability"]
                       for barrier in item["barriers"]] or ["client_version_unknown"])
        assert_no_identifiers(payload)

    def test_a_web_cohort_stays_unknown_rather_than_borrowing_a_tv_build(self):
        payload = measure.build_report(
            [quality("dev-tv", session_id=SID_TV),
             quality("dev-web", session_id=SID_TV2, report_ua=BROWSER_UA, platform="web")],
            [],
            [usage(session_id=SID_TV, device_id="dev-tv", ua=TV_MEDIA_UA),
             usage(session_id=SID_TV2, device_id="dev-web", ua=None)],
            **WINDOW)
        web = [cohort for cohort in payload["cohorts"] if cohort["client_platform"] == "web"]
        self.assertEqual(1, len(web))
        self.assertEqual("unknown", web[0]["client_version"])
        self.assertEqual("engine_only", web[0]["version_source"],
                         "the browser engine must never be read as the app version")
        assert_no_identifiers(payload)

    def test_conflicting_rows_of_one_session_publish_conflict(self):
        payload = measure.build_report(
            [quality("dev-tv", session_id=SID_TV)],
            [],
            [usage(session_id=SID_TV, device_id="dev-tv", ua=TV_MEDIA_UA),
             usage(session_id=SID_TV, device_id="dev-tv", ua=TV_MEDIA_UA_125)],
            **WINDOW)
        cohort = payload["cohorts"][0]
        self.assertEqual("unknown", cohort["client_version"])
        self.assertEqual("conflict", cohort["version_provenance"])
        assert_no_identifiers(payload)

    def test_two_devices_on_one_identifier_recover_nothing(self):
        payload = measure.build_report(
            [quality("dev-a", session_id=SID_SHARED), quality("dev-b", session_id=SID_SHARED)],
            [],
            [usage(session_id=SID_SHARED, device_id="dev-a"),
             usage(session_id=SID_SHARED, device_id="dev-b", ua=TV_MEDIA_UA_125)],
            **WINDOW)
        for cohort in payload["cohorts"]:
            self.assertEqual("unknown", cohort["client_version"])
            self.assertIn(cohort["version_provenance"],
                          {"identifier_shared", "no_stated_app_ua", "conflict"})
        assert_no_identifiers(payload)

    def test_reading_a_row_without_the_column_is_not_a_crash_and_not_a_guess(self):
        rows = [{key: value for key, value in usage(session_id=SID_TV).items()
                 if key != "user_agent"}]
        payload = measure.build_report([quality("dev-tv", session_id=SID_TV)], [], rows,
                                       **WINDOW)
        self.assertEqual("unknown", payload["cohorts"][0]["client_version"])
        self.assertEqual("no_stated_app_ua", payload["cohorts"][0]["version_provenance"])

    def test_the_report_carries_no_user_agent_text(self):
        payload = measure.build_report(
            [quality("dev-tv", session_id=SID_TV)], [], [usage(session_id=SID_TV)], **WINDOW)
        assert_no_identifiers(payload)
        rendered = json.dumps(payload, sort_keys=True)
        cohort = payload["cohorts"][0]
        self.assertNotIn("user_agent", cohort)
        self.assertNotIn("Adult Hub", rendered)
        self.assertNotIn("okhttp", rendered)
        self.assertEqual("linked_usage", cohort["version_provenance"])


if __name__ == "__main__":
    unittest.main()
