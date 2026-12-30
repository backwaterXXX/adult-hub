"""guards837: the two ROADMAP P0/P1 measurement gates that PR #43 left open.

**(2) A calibration licence has to name a client build.** ``qa837-result.md`` left one hazard open
on the released ``0.8.37`` report: a cohort whose ``client_version`` (or ``client_platform``) is the
protocol's ``unknown`` reached ``>= 30 denominated sessions`` and appeared in
``totals.calibratable_cohorts``, which is the field
that licenses reading a buffer parameter off the window.  That contradicts ``criteria.calibration_rule``
- "of one client build" - and the sentinel is not an exotic input:

* ``unknown`` is a member of the ingest enum ``desktop_api._PLAYBACK_QUALITY_PLATFORMS``, so a
  client may store it and the API accepts the row;
* ``client_version_of`` answers ``unknown`` for a header that names no build (a session whose media
  went out on the bare engine transport ``okhttp/…`) and for a header naming two products.

So a window can hold 30 real viewer sessions that name no release at all.  The repair is the
narrowest one consistent with the existing rule: the *licence* additionally requires a named
client and a named build, while ``totals.platform_gate`` and ``cohorts`` keep counting those
sessions, because ROADMAP "Teraz 1" asks about a platform and an operator still has to see them.
No new field, threshold, source, flag or infrastructure, and nothing is rejected at ingest.

**(1) The churn ceiling is a per-session statement.** ``ChurnIsJudgedPerSession`` pins the repair
that the two ``churn.patch`` rounds left open: ``tools/adaptive-stop-check.py`` accepted a window
whose only counter was the process-wide sum and printed ``GO churn 0.71 zmiany/h (proces)``, i.e. it
used an aggregate as proof of ``<= 4`` changes/hour *for one session*.

Red/green: every unknown-build case here published a licence on ``29edb4b3`` before the fix, and
every aggregate-only window here printed GO there; the three released builds (TV, web, desktop) keep
their licence in the same run, so the repair does not discriminate against a client that states
itself honestly.

Offline throughout: no PostgreSQL, no network, no media, fictional identifiers, the tool's own
privacy self-check runs on every payload built here, and the stop-check is invoked as its documented
stdlib-only CLI.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

from resolver import playback_measurement as measure
from tools.report_playback_measurement import assert_no_identifiers

try:  # the ingest end of the same vocabulary; absent extras must not hide the report-side cases
    from resolver import desktop_api
except ImportError:  # pragma: no cover - depends on the interpreter running the suite
    desktop_api = None

BASE = 1_767_000_000.0
WINDOW = {"window_start": BASE, "window_end": BASE + 7200}
FILM = "telegram:-1002003004005:8888:guards837-film"

#: Released spellings, all three from the shipped clients rather than from a guess.
TV_128 = "Adult Hub TV/0.1.128 (Android TV)"
TV_127 = "Adult Hub TV/0.1.127 (Android TV)"
WEB = "AdultHub/0.2.14"
DESKTOP = "AdultHub-desktop/0.2.106"
#: A transport that is not a product, and a header that names two of them.
OKHTTP = "okhttp/5.5.1"
TWO_PRODUCTS = "AdultHub/0.2.14 Adult Hub TV/0.1.128"


def quality(device_id, *, session_id, user_agent=TV_128, platform="android_tv", **over):
    row = dict.fromkeys(measure.QUALITY_COLUMNS)
    row.update({
        "ts": BASE + 600, "session_id": session_id, "device_id": device_id,
        "user_agent": user_agent, "started": True, "first_frame_ms": 1200,
        "rebuffer_count": 2, "rebuffer_duration_ms": 9000, "seek_resume_count": 1,
        "seek_resume_avg_ms": 800, "seek_instant_count": 0, "dropped_frames": 30,
        "retry_count": 0, "client_platform": platform, "video_id": FILM,
        "post_cancel_bytes": 0, "buffer_profile": "balanced", "bitrate_bps": 6_000_000,
        "playback_duration_ms": 600_000,
    })
    row.update(over)
    return row


def tv_sessions(count, *, start=0, user_agent=TV_128, **over):
    """``count`` distinct sessions of one carrier, each on its own device."""
    return [quality(f"dev-{start + index}", session_id=f"sid-{start + index}",
                    user_agent=user_agent, **over) for index in range(count)]


def build(quality_rows=(), sample_rows=(), usage_rows=(), **over):
    payload = measure.build_report(list(quality_rows), list(sample_rows), list(usage_rows),
                                   **over, **WINDOW)
    # The tool publishes exactly this payload, so its privacy check has to keep passing here.
    assert_no_identifiers(payload)
    return payload


def licensed(payload):
    return payload["totals"]["calibratable_cohorts"]


def only_cohort(payload):
    assert len(payload["cohorts"]) == 1, payload["cohorts"]
    return payload["cohorts"][0]


class UnattributableCohortLosesOnlyItsLicence(unittest.TestCase):
    """The hazard: ``>= 30`` sessions that name no build were enough for a parameter."""

    def test_a_header_that_names_no_build_is_not_one_measured_quantity(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=OKHTTP))
        self.assertEqual(licensed(payload), [])
        cohort = only_cohort(payload)
        self.assertEqual((cohort["client_platform"], cohort["client_version"]),
                         ("android_tv", "unknown"))
        self.assertTrue(cohort["denominated_sessions_at_least_min"])

    def test_the_stored_unknown_platform_is_not_a_client_either(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=OKHTTP, platform="unknown"))
        self.assertEqual(licensed(payload), [])
        cohort = only_cohort(payload)
        self.assertEqual((cohort["client_platform"], cohort["client_version"]),
                         ("unknown", "unknown"))
        self.assertTrue(cohort["denominated_sessions_at_least_min"])

    def test_a_header_naming_two_products_retracts_the_build_not_the_sessions(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=TWO_PRODUCTS))
        self.assertEqual(licensed(payload), [])
        cohort = only_cohort(payload)
        self.assertEqual(cohort["client_version"], "unknown")
        self.assertEqual(cohort["sessions_with_denominator"], 31)

    def test_the_roadmap_still_sees_every_one_of_those_sessions(self):
        # Refusing the licence must not delete the measurement: "Teraz 1" counts a platform.
        for name, rows in (("engine-only", tv_sessions(31, user_agent=OKHTTP)),
                           ("unknown-platform", tv_sessions(31, user_agent=OKHTTP,
                                                            platform="unknown"))):
            with self.subTest(name):
                payload = build(quality_rows=rows)
                gate = payload["totals"]["platform_gate"]
                self.assertEqual(sum(row["denominated_viewer_sessions"] for row in gate), 31)
                self.assertTrue(any(row["at_least_min"] for row in gate))
                self.assertEqual(payload["totals"]["denominated_sessions"], 31)
                self.assertEqual(licensed(payload), [])

    def test_the_published_rule_and_the_field_now_say_the_same_thing(self):
        rule = build(quality_rows=tv_sessions(31, user_agent=OKHTTP))["criteria"]["calibration_rule"]
        self.assertIn("unknown", rule)
        self.assertIn("sum of", rule)  # the older binding: adding cohorts never licenses

    def test_comparability_still_names_the_barrier_instead_of_hiding_it(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=TV_127)
                        + tv_sessions(20, start=31, user_agent=OKHTTP))
        self.assertEqual(licensed(payload), ["android_tv/0.1.127/-/viewer/contract_unrecorded"])
        barriers = {tuple(sorted(pair["barriers"])) for pair in payload["comparability"]}
        self.assertTrue(any("client_version_unknown" in row for row in barriers), barriers)

    def test_a_count_below_the_threshold_never_becomes_a_licence_with_the_fix(self):
        # 20 unnamed sessions were refused before and stay refused: the repair adds a condition,
        # it does not turn a small cohort into a licensed one.
        payload = build(quality_rows=tv_sessions(20, user_agent=OKHTTP))
        self.assertEqual(licensed(payload), [])
        self.assertFalse(only_cohort(payload)["denominated_sessions_at_least_min"])


class ReleasedBuildsAreNotDiscriminated(unittest.TestCase):
    """The fix reads a sentinel, not a client: an honest build keeps what it had."""

    def test_named_tv_web_and_desktop_builds_are_all_still_licensed(self):
        for name, rows, want in (
                ("TV", tv_sessions(31, user_agent=TV_127), "android_tv/0.1.127"),
                ("web", tv_sessions(31, user_agent=WEB, platform="web"), "web/0.2.14"),
                ("desktop", tv_sessions(31, user_agent=DESKTOP, platform="desktop"),
                 "desktop/0.2.106")):
            with self.subTest(name):
                payload = build(quality_rows=rows)
                self.assertEqual([ref.split("/-")[0] for ref in licensed(payload)], [want])
                self.assertTrue(only_cohort(payload)["denominated_sessions_at_least_min"])

    def test_a_mixed_window_licenses_the_named_cohort_alone(self):
        payload = build(quality_rows=tv_sessions(31, user_agent=TV_127)
                        + tv_sessions(31, start=31, user_agent=OKHTTP))
        self.assertEqual(licensed(payload), ["android_tv/0.1.127/-/viewer/contract_unrecorded"])
        self.assertEqual(len(payload["cohorts"]), 2)
        self.assertEqual(sum(cohort["sessions_with_denominator"] for cohort in payload["cohorts"]),
                         62)

    def test_the_sentinel_cannot_donate_a_count_to_a_named_cohort(self):
        # 20 named + 15 unnamed is 35 sessions and still no single build at 30.
        payload = build(quality_rows=tv_sessions(20, user_agent=TV_127)
                        + tv_sessions(15, start=20, user_agent=OKHTTP))
        self.assertEqual(licensed(payload), [])
        self.assertEqual(payload["totals"]["denominated_sessions"], 35)


class NamesOneBuildIsTheProtocolVocabulary(unittest.TestCase):
    """Both ends have to mean the same thing by ``unknown``.

    The report may not invent a value ingest rejects, and ingest may not accept a value the report
    pretends is a claim: so the test reads the real enum and the real inference.
    """

    @unittest.skipUnless(desktop_api is not None, "ingest vocabulary needs the backend extras")
    def test_the_enum_that_admits_unknown_also_reaches_the_report_as_unknown(self):
        self.assertIn("unknown", desktop_api._PLAYBACK_QUALITY_PLATFORMS)
        session_id, metrics = desktop_api._validate_playback_quality_payload({
            "session_id": "0f0f0f0f-1a2b-4c3d-9e8f-000000000837",
            "started": True, "first_frame_ms": 1200, "rebuffer_count": 1,
            "rebuffer_duration_ms": 900, "seek_resume_count": 0, "seek_resume_avg_ms": 0,
            "seek_instant_count": 0, "dropped_frames": 0, "retry_count": 0,
            "client_platform": "unknown",
        })
        self.assertEqual(metrics["client_platform"], "unknown")
        payload = build(quality_rows=[quality("dev-x", session_id="sid-x", platform="unknown",
                                             user_agent=OKHTTP)])
        self.assertEqual(licensed(payload), [])

    def test_the_helper_reads_the_sentinel_and_not_the_shape_of_a_name(self):
        for platform, version, want in (
                ("android_tv", "0.1.128", True),
                ("android_tv", "unknown", False),
                ("unknown", "0.1.128", False),
                ("", "0.1.128", False),
                ("ANDROID_TV", "UNKNOWN", False),
                ("unknown", "unknown", False)):
            with self.subTest(platform=platform, version=version):
                self.assertIs(measure._names_one_build(
                    {"client_platform": platform, "client_version": version}), want)

    def test_a_version_of_zero_or_a_placeholders_name_is_still_no_build(self):
        # The published clients are the only things that may be licensed; a header that named
        # itself with the sentinel in another case is the same absence of evidence.
        self.assertEqual(measure.client_version_of("Adult Hub TV/unknown (Android TV)")[0],
                         "unknown")


class ChurnIsJudgedPerSession(unittest.TestCase):
    """guards837 (1): the same CLI over the same windows, with the aggregate kept descriptive.

    ROADMAP "Następnie 1" is a per-session ceiling (<= 4 changes/hour), while
    ``reserve_budget.transitions`` and the older flat ``reserve_transitions`` key are the sum over
    every film the process holds (``buffer_hysteresis.aggregate()``).  A calm number taken from
    there describes the radio, not the viewer, so it may not print GO; a number above the ceiling
    still has to stop the window, and the operator contract of ``tools/adaptive-stop-check.py``
    (exit codes, ``STOP`` rows on stderr, the flags) stays as documented in ``adaptive-pilot.md``.
    """

    TOOL = Path(__file__).parent.parent / "tools" / "adaptive-stop-check.py"
    ZERO = "2026-01-01T00:00:00"
    SHAPE = {"recommended_profile": "standard", "target_buffer_seconds": 20.0,
             "min_buffer_ms": 6000, "max_buffer_ms": 40000, "rebuffer_ms": 2000,
             "parallel_downloads": 3, "reserve_held": False, "memory_pressure": 0.3,
             "desired_buffer_seconds": 20.0}

    def row(self, index, *, process, item=None, bound=None, enabled=True):
        body = dict(self.SHAPE, t="2026-01-01T%02d:%02d:00" % (index // 6, (index * 10) % 60),
                    reserve_transitions=process,
                    reserve_budget={"enabled": enabled, "retire_dwell_seconds": 15.0,
                                    "dead_band_seconds": 2.0, "max_keys": 128,
                                    "tracked_keys": 0 if enabled is False else 1,
                                    "committed_blocks": 0 if enabled is False else 40,
                                    "committed_mib": 0.0 if enabled is False else 20.0,
                                    "deepest_file_blocks": 0 if enabled is False else 40,
                                    "deepest_file_mib": 0.0 if enabled is False else 20.0,
                                    "per_file_ceiling_blocks": 128,
                                    "per_file_ceiling_mib": 64.0, "block_bytes": 524288,
                                    "cache_budget_bytes": 268435456,
                                    "reserved_inflight_bytes": 8 << 20,
                                    "holds": 0 if enabled is False else 4,
                                    "transitions": process},
                    advice_scope="item")
        if item is not None:
            body["reserve_item_diagnostics"] = {
                "enabled": enabled, "committed_seconds": 20.0, "committed_blocks": 40,
                "pending_blocks": 0, "pending_age_seconds": None, "holds": 4,
                "seconds_since_change": 1.0, "retire_dwell_seconds": 15.0, "transitions": item}
        if bound is not None:
            body["advice_bound"] = bound
            body["advice_item_id"] = "film-A" if bound else None
        return body

    def verdict(self, rows, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            events = Path(tmp) / "events.jsonl"
            events.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            out = subprocess.run([sys.executable, "-I", "-B", str(self.TOOL),
                                  "--events", str(events)] + list(flags),
                                 capture_output=True, text=True, timeout=60)
        churn = [line for line in (out.stdout + out.stderr).splitlines()
                 if len(line.split()) > 1 and line.split()[1] == "churn"]
        return out.returncode, churn

    def test_a_calm_process_sum_alone_is_not_proof_for_a_session(self):
        rows = [self.row(i, process=1 + i // 6) for i in range(18)]
        code, churn = self.verdict(rows)
        self.assertEqual(code, 1, churn)
        self.assertTrue(any(line.startswith("INSUFFICIENT") for line in churn), churn)
        self.assertFalse(any(line.startswith("GO") for line in churn), churn)

    def test_a_film_counter_that_stays_under_the_ceiling_is_proof(self):
        rows = [self.row(i, process=1 + i // 6, item=1 + i // 6, bound=True)
                for i in range(18)]
        code, churn = self.verdict(rows)
        self.assertEqual(code, 0, churn)
        self.assertTrue(any(line.startswith("GO") for line in churn), churn)

    def test_the_ceiling_is_still_a_stop_whatever_it_was_read_from(self):
        for name, rows in (("film", [self.row(i, process=1 + i, item=1 + i, bound=True)
                                     for i in range(18)]),
                           ("proces", [self.row(i, process=1 + i) for i in range(18)])):
            with self.subTest(name):
                code, churn = self.verdict(rows)
                self.assertEqual(code, 2, churn)
                self.assertTrue(any(line.startswith("STOP") for line in churn), churn)

    def test_an_aggregate_that_only_shows_noise_never_upgrades_or_downgrades_the_verdict(self):
        # GO on the film counter, with the process sum far above the ceiling: the extra number is
        # published as an observation and must not flip the session's own answer.
        rows = [self.row(i, process=1 + i * 5, item=1 + i // 6, bound=True) for i in range(18)]
        code, churn = self.verdict(rows)
        self.assertEqual(code, 0, churn)
        self.assertTrue(any(line.startswith("OBSERVE") for line in churn), churn)

    def test_a_window_that_stated_no_hysteresis_answers_the_criterion_rather_than_lacking_data(self):
        rows = [self.row(i, process=0, enabled=False) for i in range(18)]
        code, churn = self.verdict(rows, "--rolled-back")
        self.assertEqual(code, 0, churn)
        self.assertTrue(any(line.startswith("GO") for line in churn), churn)

    def test_the_tools_own_built_in_suite_stays_green(self):
        out = subprocess.run([sys.executable, "-I", "-B", str(self.TOOL), "--selftest"],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("przypadków zgodnych", out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
