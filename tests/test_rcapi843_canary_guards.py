"""rcapi843: the canary must not hand out a GO that its own evidence does not carry.

Five ways the gate could be walked through, each named by the independent night review of PR #56
and re-checked on this tree (``he-mp65-result.md``):

* span counted from ticks that published no view block at all, so an hour of flag-off traffic plus
  two minutes after a recreate read as a six-hour window;
* the report cross-check compared with itself when the operator gave ``--report`` but no
  ``--since``/``--until``, which is the shape the README's own example command has;
* a tick with no ``seq`` sitting beside numbered ones, becoming a false ``seq 0`` baseline;
* one clean process carrying a second one that served nothing under a view;
* a report that never wrote ``overload_requests``/``cancelled_requests``, read as a measured zero.

Every case here is the honest answer "this window cannot prove it", so each one asserts the failing
clause by name: a refusal that arrives for a different reason would rot into a pass.
"""
from __future__ import annotations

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

SIX_HOURS = 6 * 3600
LOG_PREFIX = "resolver[1]: transfer_metrics "
OMIT = object()  # a report row that never stated the key at all, as opposed to stating zero


def block(qualify=None, raw=None, registry=None):
    value = {"qualify": qualify or {}, "raw": raw or {}}
    value["registry"] = registry or {"file_views": 2, "pins": 9, "retained_bytes": 1024,
                                     "states": {"layout": 1}}
    return value


def tick(seq, logged_at, view, run_id="run-a"):
    return {"run_id": run_id, "seq": seq, "logged_at": logged_at, "mp4_view": view}


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, records, name="resolver.log"):
        path = self.dir / name
        path.write_text("".join(f"resolver[1]: transfer_metrics {json.dumps(r)}\n"
                                for r in records), encoding="utf-8")
        return str(path)

    def verdict(self, records, *args, report=None):
        out = str(self.dir / "verdict.json")
        argv = ["--metrics-log", self.write(records), "--json", out]
        if report is not None:
            argv += ["--report", report]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = canary.main(tuple(argv) + args)
        return code, json.loads(Path(out).read_text(encoding="utf-8"))

    @staticmethod
    def failed(verdict):
        return {check["name"] for check in verdict["checks"] if check["ok"] is False}

    @staticmethod
    def observed(verdict, name):
        return next(check["observed"] for check in verdict["checks"] if check["name"] == name)


class TestWindowIsMeasuredTime(Case):
    def test_traffic_from_before_the_switch_buys_no_window(self):
        # Two process-hours of ``mp4_view: null`` (flag off, older release) and two minutes of real
        # measurement after a recreate: the span is over six hours, the evidence is two minutes.
        start = 1_800_000_000.0
        records = [
            tick(1, start, None, run_id="run-off"),
            tick(2, start + 25_000, None, run_id="run-off"),
            tick(1, start + 25_060, block({"qualifies": 5}, {}), run_id="run-on"),
            tick(2, start + 25_120, block({"qualifies": 9}, {}), run_id="run-on"),
        ]
        code, verdict = self.verdict(records, "--min-window-seconds", str(SIX_HOURS),
                                     "--min-qualified", "1")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("window", self.failed(verdict))
        self.assertIn("60s measured across 1 run(s)", self.observed(verdict, "window"))

    def test_the_measured_coverage_of_two_restarts_adds_instead_of_spanning_the_gap(self):
        start = 1_800_000_000.0
        records = [
            tick(1, start, block({"qualifies": 4}, {}), run_id="run-a"),
            tick(2, start + 4 * 3600, block({"qualifies": 8}, {}), run_id="run-a"),
            tick(1, start + 4 * 3600 + 60, block({"qualifies": 3}, {}), run_id="run-b"),
            tick(2, start + 4 * 3600 + 60 + 2 * 3600, block({"qualifies": 6}, {}),
                 run_id="run-b"),
        ]
        viewed = canary.tally(canary.fold_runs(records, None, None))
        span = records[-1]["logged_at"] - records[0]["logged_at"]
        # 4 h of one process plus 2 h of the next, not the 6 h 1 min between the first and last tick:
        # the minute in which nothing was measured is not evidence of anything.
        self.assertAlmostEqual(viewed["window_seconds"], SIX_HOURS, delta=1.0)
        self.assertLess(viewed["window_seconds"], span)
        code, verdict = self.verdict(records, "--min-window-seconds", str(SIX_HOURS + 1),
                                     "--min-qualified", "1")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("window", self.failed(verdict))

    def test_a_measured_window_long_enough_still_passes_the_clause(self):
        start = 1_800_000_000.0
        records = [tick(1, start, block({"qualifies": 4}, {}), run_id="run-a"),
                   tick(2, start + 7 * 3600, block({"qualifies": 9}, {}), run_id="run-a")]
        code, verdict = self.verdict(records, "--min-window-seconds", str(SIX_HOURS),
                                     "--min-qualified", "1")
        self.assertEqual((code, verdict["verdict"]), (0, "GO"), verdict["checks"])


class TestReportCannotCheckItself(Case):
    START = 1_800_000_000.0

    def records(self):
        return [tick(1, self.START, block({"qualifies": 12}, {"layout-none": 2})),
                tick(2, self.START + SIX_HOURS, block({"qualifies": 12}, {"layout-none": 2}))]

    def report_covering(self, start, end, **row_overrides):
        row = {"events": 80, "overload_requests": 0, "cancelled_requests": 0,
               "session_id_coverage": 0.97}
        for key, value in row_overrides.items():
            if value is OMIT:
                row.pop(key, None)
            else:
                row[key] = value
        body = {"playback_vs_prewarm": {"kinds": {"playback": row}},
                "window": {"start": start, "end": end, "hours": 1}}
        path = self.dir / "report.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return str(path)

    def test_a_report_from_another_interval_is_not_a_cross_check(self):
        # No --since/--until: the tally's interval is the one its own dated ticks name (START..
        # START+6 h). A report describing a three-minute window a day later must fail the clause.
        path = self.report_covering(self.START + 86_400, self.START + 86_700)
        code, verdict = self.verdict(self.records(), "--min-window-seconds", "0", report=path)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("playback-window", self.failed(verdict))

    def test_a_report_that_covers_the_log_still_passes(self):
        path = self.report_covering(self.START - 30, self.START + SIX_HOURS + 30)
        code, verdict = self.verdict(self.records(), "--min-window-seconds", "0", report=path)
        self.assertEqual((code, verdict["verdict"]), (0, "GO"), verdict["checks"])

    def test_counters_the_report_never_wrote_are_not_measured_zeroes(self):
        for missing in ("events", "overload_requests", "cancelled_requests"):
            with self.subTest(missing=missing):
                path = self.report_covering(self.START - 30, self.START + SIX_HOURS + 30,
                                            **{missing: OMIT})
                code, verdict = self.verdict(self.records(), "--min-window-seconds", "0",
                                             report=path)
                self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
                self.assertIn("playback-counts", self.failed(verdict))


class TestRunIntegrity(Case):
    def test_a_tick_that_cannot_be_numbered_refuses_the_run(self):
        # ``seq=None`` folded to 0 sorted ahead of seq 1 and quietly became the baseline the window's
        # differences were taken from, so a run whose ticks cannot be ordered is refused outright.
        records = [{**tick(1, 100.0, block({"qualifies": 2}, {})), "seq": None},
                   tick(2, 200.0, block({"qualifies": 5}, {}))]
        code, verdict = self.verdict(records, "--min-window-seconds", "0")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("no integer seq", verdict.get("refused", ""))

    def test_a_second_process_that_served_nothing_is_named_per_run(self):
        records = [tick(1, 100.0, block({"qualifies": 100}, {}), run_id="run-a"),
                   tick(1, 120.0, block({"qualifies": 10}, {"layout-none": 10}), run_id="run-b")]
        code, verdict = self.verdict(records, "--min-window-seconds", "0",
                                     "--max-pressure-share", "0.25")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("per-run", self.failed(verdict))
        self.assertIn("run-b: nothing served under a view", self.observed(verdict, "per-run"))

    def test_a_second_process_whose_halves_do_not_add_up_is_named_per_run(self):
        # The window as a whole is coherent: qualifies=130 against stored=105 + unserved=5, and 25
        # reads were served under a view. run-b alone booked 15 stored reads against 10
        # qualifications, and run-a's 20 spare qualifications are what hid it, because the tool folded
        # the two processes into one tally.
        records = [tick(1, 100.0, block({"qualifies": 120}, {"layout-none": 90, "cancelled": 5}),
                        run_id="run-a"),
                   tick(1, 120.0, block({"qualifies": 10}, {"layout-none": 15}), run_id="run-b")]
        code, verdict = self.verdict(records, "--min-window-seconds", "0")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("per-run", self.failed(verdict))
        self.assertIn("run-b", self.observed(verdict, "per-run"))

    def test_a_line_that_lost_its_object_is_not_a_quiet_skip(self):
        path = self.dir / "truncated.log"
        good = json.dumps(tick(1, 100.0, block({"qualifies": 4}, {})))
        path.write_text(f"{LOG_PREFIX}{good}\n{LOG_PREFIX}\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            records, stats = canary.iter_metric_lines([str(path)])
        self.assertEqual(len(records), 1)
        self.assertEqual(stats["bad_lines"], 1,
                         "a truncated tick is a lost baseline, not a line to walk past")


if __name__ == "__main__":
    unittest.main()
