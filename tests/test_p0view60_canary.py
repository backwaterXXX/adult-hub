"""Tests for the MP4 View canary verdict (``tools/mp4_view_canary.py``).

Stdlib-only by design: the tool reads a log file and prints a verdict, so these tests write a log
file and read the verdict back.  They also run under ``testguard`` (which mounts no project code),
where the source-mirror tests skip because the mirrored files are not reachable.

The behaviour worth protecting is not the printing, it is the arithmetic: ``mp4_view`` counts since
process start, and an aggregator that sums it or reads only its last value reports a number a
canary window never produced.  Every refusal here is a case where the honest answer is "this window
cannot prove it", which must never come out as a GO.
"""
import contextlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:  # repository layout
    from tools import mp4_view_canary as canary
except ImportError:  # testguard stages the tool beside the test, at /src
    import mp4_view_canary as canary

ROOT = Path(__file__).resolve().parents[1]

#: A window is judged on its counters, not on how long the fixture ran for, so the arithmetic tests
#: ask for no minimum span.  ``TestWindowSelection`` covers the span clause itself.
NO_SPAN_FLOOR = ("--min-window-seconds", "0")


def source_of(relative: str):
    path = ROOT / relative
    return path.read_text(encoding="utf-8") if path.is_file() else None


#: ``registry=None`` means "publish no registry object", which the tool must refuse to fold as zero.
_OMIT = object()


def block(qualify=None, raw=None, registry=_OMIT):
    value = {"qualify": qualify or {}, "raw": raw or {}}
    if registry is _OMIT:
        registry = {"file_views": 1, "pins": 4, "retained_bytes": 4096, "states": {"layout": 1}}
    if registry is not None:
        value["registry"] = registry
    return value


def tick(seq, logged_at, view, run_id="run-a"):
    return {"run_id": run_id, "seq": seq, "logged_at": logged_at, "mp4_view": view}


def records_text(records):
    return "".join(f"resolver[1]: transfer_metrics {json.dumps(r)}\n" for r in records)


class LogCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write_log(self, records, name="resolver.log"):
        path = self.dir / name
        path.write_text(records_text(records), encoding="utf-8")
        return str(path)

    def call(self, argv):
        # The tool prints its verdict for an operator; a test reads the JSON instead.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return canary.main(argv)

    def run_tool(self, records_or_path, *args):
        path = (records_or_path if isinstance(records_or_path, str)
                else self.write_log(records_or_path))
        return self.call(("--metrics-log", path) + self._span(args))

    def verdict_for(self, records, *args):
        path = records if isinstance(records, str) else self.write_log(records)
        out = str(self.dir / "verdict.json")
        code = self.call(("--metrics-log", path, "--json", out) + self._span(args))
        return code, json.loads(Path(out).read_text(encoding="utf-8"))

    @staticmethod
    def _span(args):
        return args if "--min-window-seconds" in args else args + NO_SPAN_FLOOR

    @staticmethod
    def failed(verdict):
        return {check["name"] for check in verdict["checks"] if check["ok"] is False}

    @staticmethod
    def observed(verdict, name):
        return next(check["observed"] for check in verdict["checks"] if check["name"] == name)


class TestFoldingIsNotSummation(LogCase):
    def test_two_ticks_book_the_difference_not_the_sum(self):
        # A process that reached qualifies=10 by tick 3 and 14 by tick 4 served 4 reads in that
        # interval; a sum would claim 24 and a last-value read would claim 14.
        records = [
            tick(3, 100.0, block({"qualifies": 10, "role": 1}, {"layout-none": 4})),
            tick(4, 160.0, block({"qualifies": 14, "role": 1}, {"layout-none": 4})),
        ]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["qualified"], 4)
        self.assertEqual(viewed["raw"], {})  # unchanged names fold to nothing
        self.assertEqual(viewed["viewed"], 4)

    def test_a_null_tick_is_a_zero_baseline_not_an_absence(self):
        records = [
            tick(1, 100.0, None),
            tick(2, 160.0, block({"qualifies": 6}, {"build-busy": 1},
                                 {"file_views": 2, "pins": 5, "retained_bytes": 4096})),
        ]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["qualified"], 6)
        self.assertEqual(viewed["measured_runs"], 1)
        self.assertEqual(viewed["viewed"], 5)

    def test_the_first_tick_needs_no_baseline_because_it_spans_process_start(self):
        records = [tick(1, 100.0, block({"qualifies": 9}, {}))]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["qualified"], 9)

    def test_a_lone_later_tick_cannot_bound_a_since_start_counter(self):
        code, verdict = self.verdict_for([tick(7, 700.0, block({"qualifies": 9}, {}))])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("cannot be bounded by a single sample", verdict["refused"])

    def test_registry_gauges_fold_to_their_maximum_not_their_last_sample(self):
        # The budget question is "did it ever exceed": a tick that happens to end low is not proof.
        records = [
            tick(1, 100.0, block({"qualifies": 1}, {},
                                 {"file_views": 4, "pins": 40, "retained_bytes": 90 * 1024 * 1024,
                                  "states": {"layout": 4, "pending": 2}})),
            tick(2, 160.0, block({"qualifies": 2}, {},
                                 {"file_views": 1, "pins": 3, "retained_bytes": 1024,
                                  "states": {"layout": 1, "pending": 0}})),
        ]
        code, verdict = self.verdict_for(records, "--max-retained-bytes", str(64 * 1024 * 1024))
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertEqual(verdict["tally"]["registry_max"]["retained_bytes"], 90 * 1024 * 1024)
        self.assertIn("ceiling:retained_bytes", self.failed(verdict))
        self.assertEqual(verdict["tally"]["states_max"], {"pending": 2, "layout": 4, "none": 0})

    def test_a_block_without_a_registry_refuses_instead_of_folding_a_zero(self):
        # ``transfer_metrics`` omits the gauges when it could not read the registry at all, so a
        # window whose ceiling was never measured cannot report that the ceiling held.
        code, verdict = self.verdict_for([tick(1, 100.0, block({"qualifies": 5}, {}, None))])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("publish no registry", verdict["refused"])

    def test_a_registry_in_only_some_ticks_refuses_because_the_window_spans_the_gap(self):
        code, verdict = self.verdict_for([
            tick(1, 100.0, block({"qualifies": 2}, {}, None)),
            tick(2, 160.0, block({"qualifies": 5}, {})),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("publish no registry", verdict["refused"])

    def test_runs_are_never_merged_across_a_restart(self):
        # Two processes each serving one qualified read: the window saw two, and each series stands
        # on its own baseline.
        records = [
            tick(1, 100.0, block({"qualifies": 3}, {}), run_id="run-a"),
            tick(1, 130.0, block({"qualifies": 5}, {}), run_id="run-b"),
        ]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["runs"], 2)
        self.assertEqual(viewed["qualified"], 8)

    def test_a_record_without_a_run_id_refuses_because_two_processes_cannot_be_told_apart(self):
        records = [{"seq": 1, "logged_at": 100.0, "mp4_view": block({"qualifies": 4}, {})}]
        _code, verdict = self.verdict_for(records)
        self.assertIn("no run_id", verdict["refused"])

    def test_a_seq_hole_refuses_the_window_because_zeroes_cannot_be_proved(self):
        code, verdict = self.verdict_for([
            tick(1, 100.0, block({"qualifies": 2}, {})),
            tick(4, 400.0, block({"qualifies": 8}, {})),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("seq hole", verdict["refused"])

    def test_a_duplicate_seq_refuses_because_the_same_log_reached_the_window_twice(self):
        code, verdict = self.verdict_for([
            tick(2, 100.0, block({"qualifies": 2}, {})),
            tick(2, 160.0, block({"qualifies": 4}, {})),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("duplicate seq", verdict["refused"])

    def test_a_counter_that_falls_within_a_run_refuses_the_window(self):
        code, verdict = self.verdict_for([
            tick(3, 100.0, block({"qualifies": 9}, {})),
            tick(4, 160.0, block({"qualifies": 4}, {})),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("cannot fall inside one run", verdict["refused"])

    def test_a_reset_that_recovers_before_the_last_tick_still_refuses(self):
        # Ends alone are not a monotonicity check: 4 -> 1 -> 9 never falls between the two ends the
        # old fold subtracted, yet the tick that dipped discarded every failure the window booked
        # before it.  A counter cumulative since process start cannot do this to a real process.
        code, verdict = self.verdict_for([
            tick(3, 100.0, block({"qualifies": 4, "role": 3}, {"veto": 3})),
            tick(4, 160.0, block({"qualifies": 1, "role": 0}, {"veto": 0})),
            tick(5, 220.0, block({"qualifies": 9, "role": 4}, {"veto": 4})),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("fell from 4 to 1", verdict["refused"])

    def test_a_reset_to_a_null_tick_refuses_because_the_baseline_was_a_measurement(self):
        code, verdict = self.verdict_for([
            tick(2, 100.0, block({"qualifies": 7}, {})),
            tick(3, 160.0, None),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("cannot fall inside one run", verdict["refused"])

    def test_timestamps_running_backwards_refuse_because_the_order_is_not_the_process_s(self):
        # ``seq`` orders the ticks; a ``logged_at`` that contradicts it means these records did not
        # come from one process clock, so no subtraction between them means anything.
        code, verdict = self.verdict_for([
            tick(2, 200.0, block({"qualifies": 3}, {})),
            tick(3, 100.0, block({"qualifies": 8}, {})),
        ])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("logged_at runs backwards", verdict["refused"])


class TestWindowSelection(LogCase):
    def test_since_and_until_exclude_ticks_outside_the_canary_window(self):
        records = [
            tick(1, 100.0, block({"qualifies": 40}, {})),
            tick(2, 1000.0, block({"qualifies": 45}, {})),
        ]
        code, verdict = self.verdict_for(records, "--since", "1000", "--until", "1100")
        self.assertEqual(code, 2)
        self.assertIn("cannot be bounded by a single sample", verdict["refused"])

    def test_an_undated_record_refuses_a_dated_window_instead_of_being_dropped(self):
        # A silently dropped tick moves the baseline the window subtracts, and the failures booked
        # in the dropped tick vanish with it.
        records = [{"run_id": "r", "seq": 1, "mp4_view": block({"qualifies": 5}, {})}]
        viewed = canary.tally(canary.fold_runs(records, 1.0, 2.0))
        self.assertEqual(viewed["runs"], 1)
        self.assertFalse(viewed["usable"])
        _code, verdict = self.verdict_for(records, "--since", "1", "--until", "2")
        self.assertIn("carry no logged_at", verdict["refused"])

    def test_an_empty_window_says_so_rather_than_reading_zeroes_as_clean(self):
        records = [tick(1, 100.0, block({"qualifies": 5}, {}))]
        code, verdict = self.verdict_for(records, "--since", "900", "--until", "1000")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("no transfer_metrics records fall in this window", verdict["refused"])
        self.assertIn("traffic", self.failed(verdict))

    def test_an_unparseable_line_refuses_because_the_evidence_is_incomplete(self):
        path = self.dir / "resolver.log"
        path.write_text("transfer_metrics {not json\n"
                        + records_text([tick(1, 100.0, block({"qualifies": 2}, {}))]),
                        encoding="utf-8")
        code, verdict = self.verdict_for(str(path))
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("complete-read", self.failed(verdict))
        self.assertIn("not a readable", verdict["refused"])

    def test_a_release_without_the_view_field_is_an_absent_measurement(self):
        records = [{"run_id": "r", "seq": 1, "logged_at": 100.0, "cumulative": {}}]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("older than the view tally", verdict["refused"])

    def test_a_window_spanning_two_releases_is_refused(self):
        records = [
            tick(1, 100.0, block({"qualifies": 3}, {})),
            {"run_id": "run-a", "seq": 2, "logged_at": 160.0, "cumulative": {}},
        ]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("spans two releases", verdict["refused"])

    def test_ticks_that_only_span_minutes_are_not_long_enough_to_promote_on(self):
        # The counters are cumulative since process start: an operator promoting on asks whether the
        # view held for hours, and six hours is the resolver's own lapse grace.
        records = [
            tick(1, 1_767_139_200.0, None),
            tick(2, 1_767_139_260.0, block({"qualifies": 30}, {})),
        ]
        code, verdict = self.verdict_for(records, "--min-window-seconds",
                                          str(canary.MIN_WINDOW_SECONDS))
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("window", self.failed(verdict))
        self.assertIn("too short to promote on", verdict["refused"])

    def test_a_window_of_ticks_spanning_hours_clears_the_traffic_clause(self):
        records = [
            tick(1, 1_767_139_200.0, None),
            tick(2, 1_767_139_200.0 + 7 * 3600, block({"qualifies": 30}, {})),
        ]
        code, verdict = self.verdict_for(records, "--min-window-seconds",
                                          str(canary.MIN_WINDOW_SECONDS))
        self.assertEqual((code, verdict["verdict"]), (0, "GO"))
        self.assertIn("window", {check["name"] for check in verdict["checks"] if check["ok"]})

    def test_a_run_that_measured_nothing_is_carried_as_a_cost_not_a_second_opinion(self):
        # A busy clean process must not pay for a second one that declined every read it was asked.
        records = [
            tick(1, 100.0, block({"qualifies": 20, "role": 2}, {"registry-full": 1}), run_id="run-a"),
            tick(1, 120.0, block({"qualifies": 0, "role": 40}, {}), run_id="run-b"),
        ]
        code, verdict = self.verdict_for(records, "--min-qualified", "1")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("per-run", self.failed(verdict))
        self.assertIn("run-b: nothing qualified", self.observed(verdict, "per-run"))


class TestVerdictClauses(LogCase):
    def test_a_clean_on_window_is_a_go(self):
        records = [
            tick(1, 100.0, None),
            tick(2, 160.0, block({"qualifies": 20, "role": 4, "no-session": 2},
                                 {"build-busy": 2, "layout-none": 3},
                                 {"file_views": 3, "pins": 12, "retained_bytes": 8 * 1024 * 1024})),
        ]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (0, "GO"))
        scored = {check["name"] for check in verdict["checks"] if check["ok"] is not None}
        self.assertIn("served", scored)
        self.assertEqual(verdict["tally"]["viewed"], 15)

    def test_an_off_window_never_measures_the_path(self):
        code, verdict = self.verdict_for([tick(1, 100.0, None), tick(2, 160.0, None)])
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("never measured the view path", verdict["refused"])

    def test_a_safety_named_reason_vetoes_the_window(self):
        for reason in canary.SAFETY_REASONS:
            with self.subTest(reason=reason):
                records = [tick(1, 100.0, block({"qualifies": 10}, {reason: 1, "layout-none": 2}))]
                code, verdict = self.verdict_for(records)
                self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
                self.assertEqual(self.failed(verdict), {"safety"})

    def test_pressure_reasons_are_bounded_rather_than_banned(self):
        records = [tick(1, 100.0, block({"qualifies": 10}, {"build-busy": 6}))]
        code, verdict = self.verdict_for(records, "--max-pressure-share", "0.25")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("pressure", self.failed(verdict))
        code, _verdict = self.verdict_for(records, "--max-pressure-share", "0.7")
        self.assertEqual(code, 0)

    def test_qualifying_reads_that_were_never_served_under_a_view_are_not_a_go(self):
        records = [tick(1, 100.0, block({"qualifies": 9}, {"layout-none": 9}))]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("none were served under a view", verdict["refused"])

    def test_a_window_of_ledger_failures_never_reads_as_served_views(self):
        # ``binding-error`` and ``cancelled`` book no served bytes: the request failed.  Counting a
        # qualified read that left the path with no answer as a served view is the false GO the
        # booking fix exists to prevent.
        for reason in canary.UNSERVED_REASONS:
            with self.subTest(reason=reason):
                records = [tick(1, 100.0, block({"qualifies": 10}, {reason: 10}))]
                viewed = canary.tally(canary.fold_runs(records, None, None))
                self.assertEqual(viewed["viewed"], 0)
                self.assertEqual(viewed["unserved"], 10)
                code, verdict = self.verdict_for(records)
                self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
                self.assertIn("served", self.failed(verdict))

    def test_a_cancelled_read_counts_as_pressure_and_leaves_the_stored_total_alone(self):
        records = [tick(1, 100.0, block({"qualifies": 10}, {"cancelled": 3, "layout-none": 2}))]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["stayed_stored"], 2)
        self.assertEqual(viewed["viewed"], 5)
        code, verdict = self.verdict_for(records, "--max-pressure-share", "0.2")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))

    def test_a_probe_is_billed_once(self):
        # A small probe is a qualify outcome *and* a raw entry for the same read; folding it into the
        # stored total too would subtract the read twice and fail a healthy window.
        records = [tick(1, 100.0, block({"qualifies": 5, "probe": 5}, {"probe": 5}))]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual((viewed["probes"], viewed["stayed_stored"], viewed["viewed"]),
                         (5, 0, 5))
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (0, "GO"))

    def test_a_deployment_that_refused_to_judge_proves_nothing(self):
        records = [tick(1, 100.0, block({"qualifies": 8}, {"no-layout-module": 4, "veto": 1}))]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("judged", self.failed(verdict))

    def test_a_raw_tally_above_the_qualify_tally_is_incoherent(self):
        records = [tick(1, 100.0, block({"qualifies": 2}, {"build-busy": 5}))]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("cannot describe the same window", verdict["refused"])

    def test_an_unknown_reason_name_refuses_rather_than_being_ignored(self):
        records = [tick(1, 100.0, block({"qualifies": 5, "brand-new-gate": 1},
                                        {"qualifies": 2, "brand-new-failure": 3}))]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("does not know", verdict["refused"])

    def test_the_pin_budget_is_proven_against_what_the_operator_passed(self):
        records = [tick(1, 100.0, block({"qualifies": 5}, {},
                                        {"file_views": 5, "pins": 5000, "retained_bytes": 1024}))]
        _code, loose = self.verdict_for(records)
        self.assertEqual(loose["verdict"], "GO")
        _code, tight = self.verdict_for(records, "--max-pins", "4096", "--max-file-views", "4")
        self.assertEqual(self.failed(tight), {"ceiling:file_views", "ceiling:pins"})

    def test_the_unprovable_properties_are_always_named(self):
        _code, verdict = self.verdict_for([tick(1, 100.0, block({"qualifies": 5}, {}))])
        self.assertEqual(len(verdict["not_proven_by_log"]), len(canary.NOT_PROVEN_BY_LOG))
        self.assertTrue(any("representations" in line for line in verdict["not_proven_by_log"]))


class TestReportLinkage(LogCase):
    #: 2026-12-30T18:00Z .. 2026-12-31T06:00Z, the twelve-hour window the README's example asks for.
    START = 1_798_653_600.0
    END = 1_798_696_800.0

    def report(self, playback, **extra):
        body = {"playback_vs_prewarm": {"kinds": {"playback": playback}}}
        body.update(extra)
        path = self.dir / "report.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return str(path)

    def good_report(self, playback, **extra):
        return self.report(playback, window={
            "start": "2026-12-30T18:00:00Z", "end": "2026-12-31T06:00:00Z", "hours": 12}, **extra)

    def clean_row(self, **overrides):
        row = {"events": 80, "overload_requests": 0, "cancelled_requests": 0,
               "session_id_coverage": 0.97}
        row.update(overrides)
        for name in [key for key, value in row.items() if value is None]:
            del row[name]
        return row

    def good_records(self):
        return [tick(1, self.START, block({"qualifies": 12}, {"layout-none": 2},
                                          {"file_views": 2, "pins": 9, "retained_bytes": 1024})),
                tick(2, self.START + 6 * 3600, block({"qualifies": 12}, {"layout-none": 2},
                                                     {"file_views": 2, "pins": 9,
                                                      "retained_bytes": 1024}))]

    def test_a_report_that_shows_nothing_delivered_vetoes_the_window(self):
        path = self.good_report(self.clean_row(events=0, session_id_coverage=1.0))
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 2)

    def test_an_overflowed_buffer_vetoes_the_window(self):
        path = self.good_report(self.clean_row(overload_requests=3))
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 2)

    def test_an_abandoned_stream_vetoes_the_window(self):
        path = self.good_report(self.clean_row(cancelled_requests=5))
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 2)

    def test_sessions_the_log_cannot_follow_vetoes_the_window(self):
        for coverage in (0.5, None):
            with self.subTest(coverage=coverage):
                row = self.clean_row(session_id_coverage=coverage)
                code = self.run_tool(self.good_records(), "--report", self.good_report(row))
                self.assertEqual(code, 2)

    def test_a_matching_report_makes_the_window_a_go(self):
        path = self.good_report(self.clean_row())
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 0)

    def test_a_report_under_the_key_the_producer_does_not_write_is_refused(self):
        # The linkage section is named by ``report_playback_measurement.py``; reading a key it never
        # publishes silently drops the cross-check, which is how a tally became the only witness.
        path = self.dir / "report.json"
        path.write_text(json.dumps({"playback_prewarm_view": {
            "kinds": {"playback": self.clean_row()}}}), encoding="utf-8")
        _code, verdict = self.verdict_for(self.good_records(), "--report", str(path))
        self.assertEqual(verdict["verdict"], "NO-GO")
        self.assertIn("playback-linkage", self.failed(verdict))

    def test_a_report_that_states_no_window_cannot_be_trusted_to_cover_the_tally(self):
        path = self.report(self.clean_row())
        _code, verdict = self.verdict_for(self.good_records(), "--report", path)
        self.assertIn("playback-window", self.failed(verdict))

    def test_a_report_whose_window_stops_short_of_the_tally_is_refused(self):
        path = self.dir / "report.json"
        path.write_text(json.dumps({
            "playback_vs_prewarm": {"kinds": {"playback": self.clean_row()}},
            "window": {"start": "2026-12-30T18:00:00Z", "end": "2026-12-30T20:00:00Z", "hours": 2},
        }), encoding="utf-8")
        _code, verdict = self.verdict_for(
            self.good_records(), "--report", str(path),
            "--since", str(self.START), "--until", str(self.END), "--min-window-seconds", "0")
        self.assertIn("playback-window", self.failed(verdict))

    def test_a_truncated_report_read_is_a_floor_and_cannot_clear_a_threshold(self):
        path = self.good_report(self.clean_row(), row_counts={"playback": 5000, "truncated": True})
        _code, verdict = self.verdict_for(self.good_records(), "--report", path)
        self.assertIn("playback-window", self.failed(verdict))

    def test_a_report_without_the_playback_section_is_refused(self):
        path = self.dir / "report.json"
        path.write_text(json.dumps({"window_start": "2026-12-30"}), encoding="utf-8")
        code = self.run_tool(self.good_records(), "--report", str(path))
        self.assertEqual(code, 2)


class TestRefusalsAreNotVerdicts(LogCase):
    def test_an_empty_log_prints_no_data_and_exits_three(self):
        path = self.dir / "empty.log"
        path.write_text("nothing here\n", encoding="utf-8")
        self.assertEqual(self.call(("--metrics-log", str(path))), 3)

    def test_a_missing_log_exits_three(self):
        self.assertEqual(self.call(("--metrics-log", str(self.dir / "nope.log"))), 3)

    def test_a_malformed_view_block_refuses_the_window_instead_of_reporting_zero(self):
        code = self.run_tool([tick(1, 100.0, "yes")])
        self.assertEqual(code, 2)  # unusable series: a NO-GO with a reason, not a silent pass

    def test_bad_arguments_exit_three_not_two(self):
        # A verdict of NO-GO means "the window says do not promote"; an argument that cannot be
        # interpreted means "no window was read", and the two exit codes must not collide.
        good = self.write_log([tick(1, 100.0, block({"qualifies": 5}, {}))])
        self.assertEqual(self.call(("--metrics-log", good, "--max-pressure-share", "9")), 3)
        self.assertEqual(self.call(("--metrics-log", good, "--min-window-seconds", "-1")), 3)
        self.assertEqual(self.call(("--metrics-log", good, "--since", "yesterday-ish")), 3)
        self.assertEqual(self.call(("--metrics-log", good, "--until", "100", "--since", "200")), 3)
        self.assertEqual(self.call(("--metrics-log", good, "--report", good)), 3)
        with self.assertRaises(SystemExit) as caught:
            canary.main(("--nonsense",))
        self.assertEqual(caught.exception.code, 3)

    def test_the_tool_without_input_exits_three(self):
        self.assertEqual(self.call(()), 3)

    def test_the_json_is_written_and_nothing_else_is_created(self):
        path = self.write_log([tick(1, 100.0, block({"qualifies": 5}, {}))])
        out = self.dir / "nested-verdict.json"
        self.call(("--metrics-log", path, "--json", str(out)) + NO_SPAN_FLOOR)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         ["nested-verdict.json", "resolver.log"])
        self.assertIn("verdict", json.loads(out.read_text(encoding="utf-8")))


class TestReadOnlyAndImports(unittest.TestCase):
    def test_the_tool_reads_files_and_writes_nothing_but_its_verdict(self):
        source = source_of("tools/mp4_view_canary.py")
        if source is None:  # the sandbox stages the tool alone
            self.skipTest("tool source not reachable")
        import ast

        tree = ast.parse(source)
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        self.assertLessEqual(imports, {"__future__", "argparse", "json", "sys", "datetime",
                                       "pathlib", "typing"},
                             "a canary instrument that reaches for a driver stops being offline")
        writes = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Attribute)
                  and node.attr in {"write", "write_text", "remove", "unlink", "mkdir", "replace",
                                    "truncate", "chdir"}]
        self.assertLessEqual(len(writes), 4, "the only write is the --json verdict")

    def test_the_only_write_is_the_verdict_file(self):
        source = source_of("tools/mp4_view_canary.py")
        if source is None:
            self.skipTest("tool source not reachable")
        self.assertNotIn("open(", source, "the log is read through Path.read_text, never opened")
        self.assertEqual(source.count("write_text"), 1,
                         "exactly one write in the whole tool: the atomic --json verdict")
        self.assertEqual(source.count("os."), 0, "no filesystem or process reach beyond pathlib")


class TestMirrorsTheProducingVocabularies(unittest.TestCase):
    """The reason tables, ceilings and report keys are copies; a drift must fail here, not in a
    canary window that quietly stopped reading one side."""

    def literal(self, source, name):
        import ast

        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                continue
            value = node.value
            if isinstance(value, ast.Call) and getattr(value.func, "id", "") in {
                    "frozenset", "set", "tuple", "list"} and value.args:
                value = value.args[0]
            return ast.literal_eval(value)
        self.fail(f"{name} is no longer assigned in the source")

    def subscript_names(self, source, owner):
        """Every ``owner["key"] = ...`` assignment target in a file."""
        import ast

        tree = ast.parse(source)
        found = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                        and target.value.id == owner and isinstance(target.slice, ast.Constant)
                        and isinstance(target.slice.value, str)):
                    found.add(target.slice.value)
        return found

    def dict_keys(self, source, function):
        """Every string key of any dict literal built inside one function."""
        import ast

        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.FunctionDef) or node.name != function:
                continue
            found = set()
            for inner in ast.walk(node):
                if isinstance(inner, ast.Dict):
                    found.update(key.value for key in inner.keys
                                 if isinstance(key, ast.Constant) and isinstance(key.value, str))
            return found
        return set()

    def number(self, text):
        # Constants are written as products and shifts (96 * 1024 * 1024, 1 << 16) in the source,
        # and an interpreter for that grammar is the whole point: a changed expression must fail
        # the mirror rather than be re-typed from memory here.
        total = 1
        for factor in str(text).split("*"):
            factor = factor.strip()
            if "<<" in factor:
                base, shift = (part.strip() for part in factor.split("<<"))
                factor = int(base) << int(shift)
            else:
                factor = float(factor) if "." in factor else int(factor)
            total *= factor
        return total

    def assigned(self, source, name):
        import re

        match = re.search(rf"^{name}\s*=\s*([0-9*<>\s]+)$", source, re.MULTILINE)
        self.assertIsNotNone(match, f"{name} is no longer a plain numeric constant")
        return self.number(match.group(1))

    def bounded(self, source, flag):
        import re

        match = re.search(rf"_bounded_int\({flag},\s*(\d+),\s*(\d+),\s*([0-9<>\s]+)\)", source)
        self.assertIsNotNone(match, f"{flag} is no longer read through _bounded_int")
        return (int(match.group(1)), int(match.group(2)), self.number(match.group(3)))

    def test_qualify_outcomes_match_the_publisher(self):
        for relative, name in (("resolver/transfer_metrics.py", "_MP4_VIEW_QUALIFY_OUTCOMES"),
                              ("resolver/playback_view.py", "VIEW_QUALIFY_OUTCOMES")):
            source = source_of(relative)
            if source is None:
                self.skipTest("resolver sources not reachable")
            with self.subTest(file=relative):
                self.assertEqual(set(canary.QUALIFY_OUTCOMES), set(self.literal(source, name)))

    def test_raw_reasons_match_the_publisher(self):
        for relative, name in (("resolver/transfer_metrics.py", "_MP4_VIEW_RAW_REASONS"),
                              ("resolver/playback_view.py", "VIEW_RAW_REASONS")):
            source = source_of(relative)
            if source is None:
                self.skipTest("resolver sources not reachable")
            with self.subTest(file=relative):
                self.assertEqual(set(canary.RAW_REASONS), set(self.literal(source, name)))

    def test_every_reason_lands_in_exactly_one_outcome_and_a_known_judgement(self):
        outcomes = [set(names) for names in canary.OUTCOME_BUCKETS]
        for index, left in enumerate(outcomes):
            for right in outcomes[index + 1:]:
                self.assertFalse(left & right, f"{sorted(left & right)} is two outcomes at once")
        self.assertEqual(set(canary.RAW_REASONS), set().union(*outcomes),
                         "a reason with no outcome would fall into the stored total by subtraction")
        self.assertFalse(set(canary.SAFETY_REASONS) & set(canary.PRESSURE_REASONS))
        self.assertFalse(set(canary.UNJUDGED_REASONS) & set(canary.SAFETY_REASONS))
        for axis in (canary.SAFETY_REASONS, canary.PRESSURE_REASONS, canary.UNJUDGED_REASONS):
            self.assertLessEqual(set(axis), set(canary.RAW_REASONS))
        self.assertNotIn(canary.PROBE_REASON, canary.SAFETY_REASONS)
        self.assertNotIn(canary.PROBE_REASON, canary.PRESSURE_REASONS)

    def test_the_report_shape_is_the_one_the_producer_publishes(self):
        # The linkage clause is a reader of another tool's JSON.  Every name it reaches for is
        # mirrored here, because a renamed key drops the cross-check and leaves the tally as the
        # only witness of a promotion.  ``tests/test_p0view60_acceptance.py`` calls the real
        # producer end to end; this fails in a sandbox that mounts no project code.
        producer = source_of("tools/report_playback_measurement.py")
        consumer = source_of("resolver/playback_measurement.py")
        if producer is None or consumer is None:
            self.skipTest("report sources not reachable")
        self.assertIn(canary.REPORT_SECTION, self.subscript_names(producer, "report"),
                      "the canary reads a section the report no longer publishes")
        section = self.dict_keys(producer, "playback_prewarm_view")
        self.assertIn("kinds", section)
        self.assertLessEqual({"events", "overload_requests", "cancelled_requests",
                              "session_id_coverage"}, section,
                             "the canary reads these from the report's per-kind playback row")
        window = self.dict_keys(consumer, "build_report")
        self.assertIn("window", window, "the report stopped stating the window it measured")
        self.assertLessEqual({"start", "end"}, window, "the canary parses report.window.start/end")
        self.assertIn("row_counts", self.subscript_names(consumer, "report"),
                      "truncation is read from row_counts; the report stopped publishing it")

    def test_the_ceiling_defaults_are_the_registrys_own(self):
        source = source_of("resolver/playback_view.py")
        if source is None:
            self.skipTest("resolver sources not reachable")
        self.assertEqual(canary.MAX_RETAINED_BYTES, self.assigned(source, "_MAX_RETAINED_BYTES"))
        _default, _low, high_files = self.bounded(source, "FLAG_MAX_FILES")
        _default, _low, high_pins = self.bounded(source, "FLAG_MAX_PINS")
        self.assertEqual(canary.MAX_FILE_VIEWS, high_files)
        self.assertEqual(canary.MAX_PINS, high_pins)

    def test_the_minimum_window_is_the_lapse_grace_the_resolver_promises(self):
        source = source_of("resolver/playback_binding_store.py")
        if source is None:
            self.skipTest("resolver sources not reachable")
        import re

        match = re.search(r"^LAPSE_GRACE_SECONDS\s*=\s*([0-9.*\s]+)$", source, re.MULTILINE)
        self.assertIsNotNone(match, "the view's lapse grace is no longer a plain constant")
        self.assertEqual(canary.MIN_WINDOW_SECONDS, self.number(match.group(1)),
                         "a window shorter than the grace cannot show a binding expiring")


class TestDemoSelfCheck(unittest.TestCase):
    def thresholds(self):
        return {
            "max_retained_bytes": canary.MAX_RETAINED_BYTES,
            "max_file_views": canary.MAX_FILE_VIEWS,
            "max_pins": canary.MAX_PINS,
            "max_pressure_share": 0.25,
            "min_qualified": 1,
            "min_window_seconds": canary.MIN_WINDOW_SECONDS,
        }

    def test_the_demo_window_is_a_go_and_is_folded_from_the_documented_lines(self):
        records = canary.demo_records()
        self.assertEqual(records[0]["mp4_view"], None,
                         "the demo must show the null-then-block shape a real ON tick has")
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["qualified"], 48)
        # 12 raw entries, one of them the probe that the qualify side already counted: the probe
        # leaves the stored total alone, so 37 reads were served under a view and not 36.
        self.assertEqual(viewed["probes"], 1)
        self.assertEqual(viewed["stayed_stored"], 11)
        self.assertEqual(viewed["viewed"], 37)
        self.assertEqual(len(viewed["per_run"]), 2)
        verdict = canary.build_verdict(viewed, self.thresholds(), None)
        self.assertEqual(verdict["verdict"], "GO")

    def test_the_demo_lines_parse_through_the_real_reader(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.log"
            path.write_text("".join(canary.LOG_MARKER + line + "\n"
                                    for line in canary.demo_lines()), encoding="utf-8")
            records, stats = canary.iter_metric_lines([str(path)])
        self.assertEqual(stats["bad_lines"], 0)
        self.assertEqual(len(records), len(canary.demo_lines()))

    def test_the_demo_verdict_comes_out_of_the_real_command_line(self):
        # The README tells an operator to run ``--demo`` as a self-check of these rules, so it has to
        # pass with the shipped defaults rather than a test's patched thresholds.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(canary.main(("--demo",)), 0)


if __name__ == "__main__":
    unittest.main()
