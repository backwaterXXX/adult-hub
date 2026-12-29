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
# What the Web (PR #14) and Desktop (PR #58) clients actually put on the quality report:
# ``QUALITY_USER_AGENT = f"AdultHub/{RELEASE_VERSION}"`` assigned after the header copy loop,
# and ``format!("AdultHub-Desktop/{}", env!("CARGO_PKG_VERSION"))`` on that POST only.
WEB_REPORT_UA = "AdultHub/0.2.14"
DESKTOP_REPORT_UA = "AdultHub-Desktop/0.2.106"
# ``usage_stats.client_from_request`` stores ``"{device_name} · {UA}"`` in the same column, and
# ``device_name`` is free login text - so a label may neither donate nor hide a release.
FRAMED_WEB_REPORT_UA = "Living room shield · " + WEB_REPORT_UA
SPOOFED_LABEL = "Adult Hub TV/0.1.128 (Android TV)"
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

    def test_a_stated_build_keeps_the_released_three_part_shape(self):
        # Every version a released client ever announced is major.minor.patch: 0.1.61…0.1.128
        # (Android), 0.2.3…0.2.13 (Web), 0.2.5…0.2.105 (Desktop). Older announcements survive.
        for ua, version in ((TV_MEDIA_UA, "0.1.128"), ("AdultHubTV/0.1.61", "0.1.61"),
                            (WEB_REPORT_UA, "0.2.14"), (DESKTOP_REPORT_UA, "0.2.106")):
            self.assertEqual(measure.client_version_of(ua), (version, "user_agent"))
        # cross-result §5 B3: a two-part or non-numeric string used to be published as a
        # release, and a two-part one even flipped the duration definition.
        self.assertEqual(measure.client_version_of("AdultHub/1.0"), ("unknown", "absent"))
        self.assertEqual(measure.client_version_of("Adult Hub TV/0.1.abc (Android TV)"),
                         ("unknown", "absent"))
        self.assertEqual(measure.client_version_of("Adult Hub TV/not-a-version (Android TV)"),
                         ("unknown", "absent"))
        self.assertEqual(measure.client_version_of(
            "AdultHub/99999999999999999999.1.1"), ("unknown", "absent"))
        self.assertEqual(measure.client_version_of("AdultHubTV/0.1.128.4"),
                         ("unknown", "absent"))
        self.assertEqual(measure.duration_definition("android_tv",
                                                    measure.client_version_of("AdultHub/1.0")[0]),
                         "unknown")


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
        session = {"client_version": "0.1.128", "session_id": SID_TV, "platform": "android_tv"}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=TV_MEDIA_UA)]), ("", "report_states"))

    def test_a_report_and_media_rows_never_split_the_same_build(self):
        # The released fleet: a TV report names only okhttp, so the rows answer alone.
        session = {"client_version": "unknown", "session_id": SID_TV, "platform": "android_tv"}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=TV_MEDIA_UA)]), ("0.1.128", "linked_usage"))

    def test_a_report_disagreeing_with_the_media_rows_is_not_resolved_by_precedence(self):
        # cross-result §5 B2: the report used to win silently, so a session whose two carriers
        # name different builds published a version nobody could defend.
        session = {"client_version": "0.1.127", "session_id": SID_TV, "platform": "android_tv"}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=TV_MEDIA_UA)]), ("unknown", "conflict"))

    def test_a_row_naming_another_product_does_not_answer_for_the_session(self):
        # cross-result §5 B1: an android_tv session whose media rows name the mobile build used
        # to inherit 0.1.128 and move to the watched-only definition.
        session = {"client_version": "unknown", "session_id": SID_TV, "platform": "android_tv"}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=MOBILE_MEDIA_UA)]), ("unknown", "conflict"))
        # Even one agreeing row cannot outvote the contradiction.
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=MOBILE_MEDIA_UA),
                      usage(session_id=SID_TV, ua=TV_MEDIA_UA)]), ("unknown", "conflict"))

    def test_a_row_naming_another_product_leaves_a_platformless_session_alone(self):
        # Nothing contradicts an unknown platform; the row is then the only evidence there is.
        session = {"client_version": "unknown", "session_id": SID_TV, "platform": "unknown"}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua=MOBILE_MEDIA_UA)]), ("0.1.128", "linked_usage"))

    def test_an_engine_row_never_clashes_with_the_sessions_platform(self):
        # The released desktop/web media rows carry no application token at all; they state
        # nothing, so they must not turn into a contradiction.
        session = {"client_version": "unknown", "session_id": SID_TV, "platform": "android_tv"}
        self.assertEqual(measure.version_from_linked_usage(
            session, [usage(session_id=SID_TV, ua="reqwest/0.12.28"),
                      usage(session_id=SID_TV, ua=BROWSER_UA)]), ("", "no_stated_app_ua"))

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


class TheDeviceLabelIsNotTheClient(unittest.TestCase):
    """cross-result §5 B4: ``usage_stats`` stores ``"{device_name} · {UA}"`` in this column.

    ``device_name`` is login text (128 free characters), so it is the one channel through which a
    client can name a build it never ran. The label is cut away, and a build that only the label
    states still has to agree with what the session says about its own product.
    """

    def test_a_label_in_front_of_the_header_does_not_change_the_answer(self):
        self.assertEqual(measure.client_version_of(FRAMED_WEB_REPORT_UA),
                         ("0.2.14", "user_agent"))
        self.assertEqual(measure.client_version_of(FRAMED_WEB_REPORT_UA),
                         measure.client_version_of(WEB_REPORT_UA))

    def test_a_label_naming_another_build_donates_nothing(self):
        self.assertEqual(measure.client_version_of(SPOOFED_LABEL + " · okhttp/5.5.1"),
                         ("unknown", "engine_only"))
        self.assertEqual(measure.client_version_of("My box · EvilAdultHub-Desktop/0.2.106"),
                         ("unknown", "absent"))

    def test_a_label_alone_is_cross_checked_against_the_declared_product(self):
        # A client that sends no User-Agent at all leaves the bare label in the column, with no
        # separator to cut. The declared platform is the second statement that answers for it.
        payload = measure.build_report(
            [quality("dev-web", session_id=SID_TV2, report_ua=SPOOFED_LABEL, platform="web")],
            [], [], **WINDOW)
        web = [cohort for cohort in payload["cohorts"] if cohort["client_platform"] == "web"]
        self.assertEqual(1, len(web))
        self.assertEqual("unknown", web[0]["client_version"])
        self.assertEqual("conflict", web[0]["version_provenance"],
                         "a web session cannot be renamed an Android build by its device label")
        assert_no_identifiers(payload)

    def test_the_web_and_desktop_report_headers_answer_on_the_report_path(self):
        # The released PRs sign the quality report themselves; media rows stay engine-only, so
        # the report is the carrier and no media recovery is needed.
        for device, platform, ua, version in (
                ("dev-web", "web", WEB_REPORT_UA, "0.2.14"),
                # The same web header behind a free-text device label is still the web header.
                ("dev-framed", "web", FRAMED_WEB_REPORT_UA, "0.2.14"),
                ("dev-desk", "desktop", DESKTOP_REPORT_UA, "0.2.106")):
            with self.subTest(platform=platform, ua=ua):
                payload = measure.build_report(
                    [quality(device, session_id=SID_TV, report_ua=ua, platform=platform)],
                    [], [], **WINDOW)
                cohort = payload["cohorts"][0]
                self.assertEqual(version, cohort["client_version"])
                self.assertEqual("report_states", cohort["version_provenance"])
                assert_no_identifiers(payload)


    def test_a_header_of_another_product_is_not_borrowed_by_a_session(self):
        # The desktop client states its own name; a plain web header filed under a desktop
        # session is one session described by two clients, so neither side is counted as known.
        payload = measure.build_report(
            [quality("dev-desk", session_id=SID_TV, report_ua=WEB_REPORT_UA, platform="desktop")],
            [], [], **WINDOW)
        cohort = payload["cohorts"][0]
        self.assertEqual("unknown", cohort["client_version"])
        self.assertEqual("conflict", cohort["version_provenance"])
        assert_no_identifiers(payload)


    def test_a_label_does_not_file_the_session_under_another_product(self):
        # The same column, seen by the platform reader: the header part answers, the label does not.
        self.assertEqual(measure.platform_of(None, SPOOFED_LABEL + " · " + BROWSER_UA),
                         ("web", "user_agent"))
        self.assertEqual(measure.platform_of(None, "My box · okhttp/5.5.1"),
                         ("android_tv", "user_agent"))
        # A real released quality header names its own product when the row states no platform.
        self.assertEqual(measure.platform_of(None, WEB_REPORT_UA), ("web", "user_agent"))
        self.assertEqual(measure.platform_of(None, DESKTOP_REPORT_UA), ("desktop", "user_agent"))
        self.assertEqual(measure.platform_of(None, FRAMED_WEB_REPORT_UA), ("web", "user_agent"))
        assert_no_identifiers(measure.build_report(
            [quality("dev-web", session_id=SID_TV2, report_ua=WEB_REPORT_UA, platform=None)],
            [], [], **WINDOW))

    def test_a_labeled_browser_row_stays_in_the_web_cohort(self):
        payload = measure.build_report(
            [quality("dev-web", session_id=SID_TV2,
                     report_ua=SPOOFED_LABEL + " · " + BROWSER_UA, platform=None)],
            [], [], **WINDOW)
        cohort = payload["cohorts"][0]
        self.assertEqual("web", cohort["client_platform"],
                         "a login label may not move a browser session into the TV cohort")
        self.assertEqual("unknown", cohort["client_version"])
        assert_no_identifiers(payload)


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

    def test_an_older_release_keeps_its_announcement_and_its_definition(self):
        # The strict shape must not reject a real old build: 0.1.61 announced itself the same way
        # and sits before the watched-only cut, so it stays measured under its own definition.
        payload = measure.build_report(
            [quality("dev-tv", session_id=SID_TV)],
            [],
            [usage(session_id=SID_TV, device_id="dev-tv", ua="Adult Hub TV/0.1.61 (Android TV)")],
            **WINDOW)
        cohort = payload["cohorts"][0]
        self.assertEqual("0.1.61", cohort["client_version"])
        self.assertEqual("linked_usage", cohort["version_provenance"])
        self.assertEqual("wall_clock", cohort["duration_definition"])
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
