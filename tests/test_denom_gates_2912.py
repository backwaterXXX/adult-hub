"""denom: the ROADMAP "Teraz 1" gate, and the version labels it is read beside.

``verify42-result.md`` §7 left three non-blocking positions on the released ``0.8.36`` read:

1. **a real regression** - when a session's own media row contradicted the build its sealed
   report stated, the build was retracted to ``unknown`` while ``duration_definition`` kept the
   value that retracted build implied, so a cohort published ``client_version=unknown`` together
   with ``duration_definition=watched_only``;
2. **a real regression in what the number answers** - ``totals.clients_at_min`` demanded >=30
   denominated sessions *per version cohort* while ROADMAP "Teraz 1" writes „≥30 sesji TV i ≥30
   web z nie-NULL mianownikiem", i.e. per platform: 45 TV sessions split 25/20 across two builds
   vanished from the gate entirely;
3. a pre-existing false positive - ``origin_of`` read the whole stored column, and that column is
   ``"{device_name} · {UA}"`` (``usage_stats.client_from_request``), so a viewer who named a screen
   „Roku test box" was counted as harness traffic and dropped from the real-session count.

This pins the repair and the distinctions it has to keep: a platform count is the roadmap gate and
is **not** a licence to calibrate (that stays per cohort and cannot be reached by adding cohorts),
and the release side, build, denominator type, completeness and per-release safety still bind.

Offline throughout: no PostgreSQL, no network, no media, fictional identifiers, and the tool's own
privacy self-check runs on every payload built here.
"""

from __future__ import annotations

import os
from pathlib import Path
import unittest

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

from resolver import playback_measurement as measure
from tools.report_playback_measurement import assert_no_identifiers

BASE = 1_767_000_000.0
WINDOW = {"window_start": BASE, "window_end": BASE + 7200}
FILM = "telegram:-1002003004005:8888:denom-film"

#: The released Android TV spellings: the player states its build on the media request
#: (``PlayerManager.kt``), the sealed report travels on the engine's own header.
TV_128 = "Adult Hub TV/0.1.128 (Android TV)"
TV_127 = "Adult Hub TV/0.1.127 (Android TV)"
TV_125 = "Adult Hub TV/0.1.125 (Android TV)"
OKHTTP = "okhttp/5.5.1"
#: ``common/transfer_priority.py`` recognises this repository's own automation by exactly these
#: transports, and every HTTP test in the suite (``test_client_phash_http_db_086.py``) arrives as
#: one of them - which is why the header frame alone still separates harness traffic.
HARNESS = "python-requests/2.32 soak-runner"
HTTPX = "python-httpx/0.27.2"


def quality(device_id, *, session_id, user_agent=TV_128, ts=BASE + 600, platform="android_tv",
           stated_duration=600_000, **over):
    row = dict.fromkeys(measure.QUALITY_COLUMNS)
    row.update({
        "ts": ts, "session_id": session_id, "device_id": device_id, "user_agent": user_agent,
        "started": True, "first_frame_ms": 1200, "rebuffer_count": 2,
        "rebuffer_duration_ms": 9000, "seek_resume_count": 1, "seek_resume_avg_ms": 800,
        "seek_instant_count": 0, "dropped_frames": 30, "retry_count": 0,
        "client_platform": platform, "video_id": FILM, "post_cancel_bytes": 0,
        "buffer_profile": "balanced", "bitrate_bps": 6_000_000,
    })
    if stated_duration is not None:
        row["playback_duration_ms"] = stated_duration
    row.update(over)
    return row


def sample(session_id, device_id, *, watched=240_000, ts=BASE + 300, platform="android_tv"):
    row = dict.fromkeys(measure.PROGRESS_COLUMNS)
    row.update({"ts": ts, "session_id": session_id, "device_id": device_id, "report_seq": 2,
                "client_platform": platform, "watched_duration_ms": watched})
    return row


def usage(session_id, device_id, *, user_agent=TV_128, ts=BASE + 120, sent=500_000):
    return {"ts": ts, "kind": "playback", "video_id": FILM, "status": 206, "bytes_sent": sent,
            "start_ms": 140, "device_id": device_id, "playback_session_id": session_id,
            "user_agent": user_agent}


def tv_sessions(count, *, start=0, user_agent=TV_128, **over):
    """``count`` distinct sessions of one build, each on its own device."""
    return [quality(f"tv-{start + index}", session_id=f"sid-{start + index}",
                    user_agent=user_agent, **over) for index in range(count)]


def build(quality_rows=(), sample_rows=(), usage_rows=(), **over):
    payload = measure.build_report(list(quality_rows), list(sample_rows), list(usage_rows),
                                   **over, **WINDOW)
    # The tool publishes exactly this payload, so its privacy check has to keep passing here.
    assert_no_identifiers(payload)
    return payload


def gate_for(payload, platform, side=None):
    matches = [row for row in payload["totals"]["platform_gate"]
               if row["client_platform"] == platform and row["release_side"] == side]
    assert len(matches) == 1, "gate rows: %r" % (payload["totals"]["platform_gate"],)
    return matches[0]


def cohort_of(payload, **wanted):
    matches = [row for row in payload["cohorts"]
               if all(row.get(key) == value for key, value in wanted.items())]
    assert len(matches) == 1, "%r matching cohorts: %r" % (wanted, payload["cohorts"])
    return matches[0]


class RetractedBuildLosesItsDefinition(unittest.TestCase):
    """verify42 §7.1: a build retracted to ``unknown`` may not keep the label it implied."""

    def test_a_contradicted_build_publishes_an_unknown_duration_definition(self):
        # The sealed report names 0.1.128; this session's own media row names 0.1.127.
        payload = build(quality_rows=tv_sessions(1),
                        usage_rows=[usage("sid-0", "tv-0", user_agent=TV_127)])
        cohort = cohort_of(payload, version_provenance="conflict")
        self.assertEqual(cohort["client_version"], "unknown")
        self.assertEqual(cohort["duration_definition"], "unknown")

    def test_the_retracted_cohort_is_still_blocked_from_every_comparison(self):
        payload = build(quality_rows=tv_sessions(3),
                        usage_rows=[usage("sid-0", "tv-0", user_agent=TV_127)])
        conflicted = cohort_of(payload, version_provenance="conflict")
        named = cohort_of(payload, client_version="0.1.128")
        pairs = [row for row in payload["comparability"]
                 if {row["a"], row["b"]} == {measure._cohort_ref(conflicted),
                                             measure._cohort_ref(named)}]
        self.assertEqual(len(pairs), 1)
        self.assertIn("client_version_unknown", pairs[0]["barriers"])
        self.assertIn("duration_definition", pairs[0]["barriers"])
        self.assertFalse(pairs[0]["comparable"])

    def test_an_agreeing_build_keeps_its_definition(self):
        payload = build(quality_rows=tv_sessions(1),
                        usage_rows=[usage("sid-0", "tv-0", user_agent=TV_128)])
        cohort = cohort_of(payload, version_provenance="report_states")
        self.assertEqual(cohort["client_version"], "0.1.128")
        self.assertEqual(cohort["duration_definition"], "watched_only")


class PlatformGateVersusCalibration(unittest.TestCase):
    """verify42 §7.2: the roadmap counts a platform; calibration reads one cohort."""

    def test_the_roadmap_count_is_per_platform_while_no_cohort_may_be_added_up(self):
        # 25 sessions on 0.1.127 and 20 on 0.1.125: the platform met "Teraz 1", no build did.
        payload = build(quality_rows=tv_sessions(25, user_agent=TV_127)
                        + tv_sessions(20, start=25, user_agent=TV_125))
        self.assertEqual(payload["totals"]["denominated_sessions"], 45)
        gate = gate_for(payload, "android_tv")
        self.assertEqual(gate["denominated_viewer_sessions"], 45)
        self.assertTrue(gate["at_least_min"])
        self.assertEqual(gate["client_versions"], {"0.1.125": 20, "0.1.127": 25})
        # The count spans the release line, and says so instead of looking like one measurement.
        self.assertEqual(gate["duration_definitions"], {"wall_clock": 20, "watched_only": 25})
        self.assertFalse(gate["single_duration_definition"])
        self.assertTrue(gate["single_denominator_basis"])
        # ...and it is not a calibration licence: no cohort of one build reaches 30.
        self.assertEqual(payload["totals"]["calibratable_cohorts"], [])
        for cohort in payload["cohorts"]:
            self.assertFalse(cohort["denominated_sessions_at_least_min"])

    def test_a_cohort_of_its_own_still_grants_calibration(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=TV_127))
        self.assertEqual(payload["totals"]["calibratable_cohorts"],
                         ["android_tv/0.1.127/-/viewer/contract_unrecorded"])
        self.assertTrue(gate_for(payload, "android_tv")["at_least_min"])

    def test_two_release_sides_of_one_platform_are_never_glued(self):
        # 45 sessions either side of the release instant: the window is one, the periods are two.
        before = tv_sessions(25, user_agent=TV_127)
        after = tv_sessions(20, start=25, user_agent=TV_127, ts=BASE + 5000)
        payload = build(quality_rows=before + after, cutover=BASE + 3600)
        self.assertEqual(payload["totals"]["denominated_sessions"], 45)
        self.assertEqual([row["release_side"] for row in payload["totals"]["platform_gate"]],
                         ["after", "before"])
        self.assertEqual(gate_for(payload, "android_tv", "before")["denominated_viewer_sessions"],
                         25)
        self.assertEqual(gate_for(payload, "android_tv", "after")["denominated_viewer_sessions"],
                         20)
        self.assertFalse(gate_for(payload, "android_tv", "before")["at_least_min"])
        self.assertFalse(gate_for(payload, "android_tv", "after")["at_least_min"])
        self.assertEqual(payload["totals"]["calibratable_cohorts"], [])
        # A window that names no release instant states one side, not a guessed split.
        unsplit = build(quality_rows=before + after)
        self.assertIsNone(gate_for(unsplit, "android_tv")["release_side"])
        self.assertEqual(gate_for(unsplit, "android_tv")["denominated_viewer_sessions"], 45)

    def test_harness_and_unreadable_carriers_never_reach_the_real_session_count(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=HARNESS))
        gate = gate_for(payload, "android_tv")
        self.assertEqual(gate["denominated_sessions"], 31)
        self.assertEqual(gate["denominated_viewer_sessions"], 0)
        self.assertEqual(gate["denominated_sessions_not_viewer"], 31)
        self.assertFalse(gate["at_least_min"])
        # A harness cohort of its own is not a client to calibrate either, however large it is.
        self.assertEqual(payload["totals"]["calibratable_cohorts"], [])
        self.assertEqual(payload["totals"]["synthetic_sessions"], 31)
        self.assertTrue(cohort_of(payload,
                                  origin="synthetic")["denominated_sessions_at_least_min"])

    def test_a_replayed_report_adds_no_session_to_the_platform_count(self):
        rows = tv_sessions(29)
        rows.append(dict(rows[7]))  # the same (device, session) delivered twice
        payload = build(quality_rows=rows)
        self.assertEqual(payload["totals"]["sessions"], 29)
        gate = gate_for(payload, "android_tv")
        self.assertEqual(gate["sessions"], 29)
        self.assertEqual(gate["denominated_viewer_sessions"], 29)
        self.assertFalse(gate["at_least_min"])

    def test_a_platform_at_min_on_one_device_reports_its_own_risk(self):
        payload = build(quality_rows=[quality("tv-one", session_id="sid-%d" % index,
                                             user_agent=TV_127) for index in range(31)])
        gate = gate_for(payload, "android_tv")
        self.assertTrue(gate["at_least_min"])
        self.assertEqual(gate["devices"], 1)
        self.assertEqual(gate["largest_device_share"], 1.0)
        self.assertTrue(gate["single_device_risk"])

    def test_the_two_questions_are_published_under_two_names(self):
        payload = build(quality_rows=tv_sessions(2))
        self.assertNotIn("clients_at_min", payload["totals"])
        self.assertEqual(payload["shape"], "playback-measurement/3")
        criteria = payload["criteria"]
        self.assertIn("platform_gate", criteria)
        self.assertIn("calibration_rule", criteria)
        self.assertIn("release side", criteria["platform_gate"])
        # The count names its own completeness limit: a capped read is a floor.
        self.assertIn("row_counts.truncated", criteria["platform_gate"])
        self.assertIn("sum of", criteria["calibration_rule"])


class OriginReadsTheCarrierNotTheLabel(unittest.TestCase):
    """verify42 §7.3: the login label is free text; the header is the provenance signal."""

    def _origins(self, *user_agents):
        return [build(quality_rows=tv_sessions(1, user_agent=agent))["cohorts"][0]["origin"]
                for agent in user_agents]

    def test_a_viewer_is_not_made_of_its_device_name(self):
        self.assertEqual(self._origins("Roku test box · %s" % TV_128,
                                       "Bedroom bot · %s" % TV_127), ["viewer", "viewer"])

    def test_the_build_behind_a_harness_sounding_label_is_still_measured(self):
        payload = build(quality_rows=tv_sessions(1, user_agent="Roku test box · %s" % TV_128))
        cohort = payload["cohorts"][0]
        self.assertEqual(cohort["client_version"], "0.1.128")
        self.assertEqual(cohort["version_source"], "user_agent")
        self.assertEqual(cohort["duration_definition"], "watched_only")
        self.assertEqual(gate_for(payload, "android_tv")["denominated_viewer_sessions"], 1)

    def test_real_harness_traffic_stays_out(self):
        self.assertEqual(self._origins(HARNESS, "CI soak box · %s" % HARNESS,
                                       "Living room · %s" % HTTPX, HTTPX),
                         ["synthetic"] * 4)

    def test_a_label_carried_with_no_header_still_classifies_on_its_own_wording(self):
        # Nothing else in the row can speak for provenance, so this stays the honest answer.
        self.assertEqual(self._origins("Roku test box"), ["synthetic"])
        self.assertEqual(self._origins("Living room shield"), ["unknown"])

    def test_the_engine_header_of_a_released_tv_is_viewer_traffic(self):
        self.assertEqual(self._origins("Roku test box · %s" % OKHTTP), ["viewer"])


class CountsStayHonestAboutWhatTheyCover(unittest.TestCase):
    """A row that measured no clock, or measured a different clock, is not silently included."""

    def test_a_report_that_states_no_clock_is_not_a_denominated_session(self):
        payload = build(quality_rows=tv_sessions(31, stated_duration=None))
        gate = gate_for(payload, "android_tv")
        self.assertEqual(gate["sessions"], 31)
        self.assertEqual(gate["denominated_sessions"], 0)
        self.assertEqual(gate["denominated_viewer_sessions"], 0)
        self.assertFalse(gate["at_least_min"])
        self.assertEqual(gate["duration_definitions"], {})

    def test_two_denominator_types_of_one_platform_are_reported_as_a_mix(self):
        rows = tv_sessions(3, user_agent=TV_127)
        payload = build(quality_rows=rows, sample_rows=[sample("sid-0", "tv-0")])
        gate = gate_for(payload, "android_tv")
        self.assertEqual(gate["denominator_bases"], {"wall_clock": 2, "watched_only": 1})
        self.assertFalse(gate["single_denominator_basis"])
        self.assertEqual(gate["duration_definitions"], {"watched_only": 3})
        self.assertTrue(gate["single_duration_definition"])
        self.assertEqual(gate["denominated_viewer_sessions"], 3)
        # The cohort that holds all three sessions calls its own denominator type mixed.
        self.assertEqual(cohort_of(payload, client_version="0.1.127")["denominator_basis"], "mixed")

    def test_a_platform_count_of_unattributable_builds_says_so(self):
        # An engine-only header files the session on the released inference and names no build, so
        # the gate passes on sessions while publishing that not one of them is attributable.
        payload = build(quality_rows=tv_sessions(31, platform=None, user_agent=OKHTTP))
        gate = gate_for(payload, "android_tv")
        self.assertEqual(gate["denominated_viewer_sessions"], 31)
        self.assertTrue(gate["at_least_min"])
        self.assertEqual(gate["client_versions"], {"unknown": 31})
        self.assertEqual(gate["duration_definitions"], {"unknown": 31})
        self.assertEqual(cohort_of(payload, client_version="unknown")["duration_definition"],
                         "unknown")


if __name__ == "__main__":
    unittest.main()
