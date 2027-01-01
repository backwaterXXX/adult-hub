"""Tests for the MP4 View canary verdict (``tools/mp4_view_canary.py``).

Stdlib-only by design: the tool reads a log file and prints a verdict, so these tests write a log
file and read the verdict back.  They also run under ``testguard`` (which mounts no project code),
where the two source-mirror tests skip because the mirrored files are not reachable.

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


def source_of(relative: str):
    path = ROOT / relative
    return path.read_text(encoding="utf-8") if path.is_file() else None


def block(qualify=None, raw=None, registry=None):
    value = {"qualify": qualify or {}, "raw": raw or {}}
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
        return self.call(("--metrics-log", path) + args)

    def verdict_for(self, records, *args):
        path = records if isinstance(records, str) else self.write_log(records)
        out = str(self.dir / "verdict.json")
        code = self.call(("--metrics-log", path, "--json", out) + args)
        return code, json.loads(Path(out).read_text(encoding="utf-8"))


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
                                 {"file_views": 4, "pins": 40, "retained_bytes": 90 * 1024 * 1024})),
            tick(2, 160.0, block({"qualifies": 2}, {},
                                 {"file_views": 1, "pins": 3, "retained_bytes": 1024})),
        ]
        code, verdict = self.verdict_for(records, "--max-retained-bytes", str(64 * 1024 * 1024))
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertEqual(verdict["tally"]["registry_max"]["retained_bytes"], 90 * 1024 * 1024)
        failed = {check["name"] for check in verdict["checks"] if check["ok"] is False}
        self.assertIn("ceiling:retained_bytes", failed)
        self.assertEqual(verdict["tally"]["states_max"], {"pending": 0, "layout": 0, "none": 0})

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


class TestWindowSelection(LogCase):
    def test_since_and_until_exclude_ticks_outside_the_canary_window(self):
        records = [
            tick(1, 100.0, block({"qualifies": 40}, {})),
            tick(2, 1000.0, block({"qualifies": 45}, {})),
        ]
        code, verdict = self.verdict_for(records, "--since", "1000", "--until", "1100")
        self.assertEqual(code, 2)
        self.assertIn("cannot be bounded by a single sample", verdict["refused"])

    def test_an_undated_record_cannot_be_placed_in_a_dated_window(self):
        records = [{"run_id": "r", "seq": 1, "mp4_view": block({"qualifies": 5}, {})}]
        viewed = canary.tally(canary.fold_runs(records, 1.0, 2.0))
        self.assertEqual(viewed["runs"], 0)
        _code, verdict = self.verdict_for(records, "--since", "1", "--until", "2")
        self.assertIn("no transfer_metrics records fall in this window", verdict["refused"])

    def test_an_unparseable_line_is_counted_and_skipped(self):
        path = self.dir / "resolver.log"
        path.write_text("transfer_metrics {not json\n"
                        + records_text([tick(1, 100.0, block({"qualifies": 2}, {}))]),
                        encoding="utf-8")
        code, verdict = self.verdict_for(str(path))
        self.assertEqual(code, 0)
        self.assertEqual(verdict["verdict"], "GO")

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
                failed = {check["name"] for check in verdict["checks"] if check["ok"] is False}
                self.assertEqual(failed, {"safety"})

    def test_pressure_reasons_are_bounded_rather_than_banned(self):
        records = [tick(1, 100.0, block({"qualifies": 10}, {"build-busy": 6}))]
        code, verdict = self.verdict_for(records, "--max-pressure-share", "0.25")
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        failed = {check["name"] for check in verdict["checks"] if check["ok"] is False}
        self.assertIn("pressure", failed)
        code, _verdict = self.verdict_for(records, "--max-pressure-share", "0.7")
        self.assertEqual(code, 0)

    def test_qualifying_reads_that_were_never_served_under_a_view_are_not_a_go(self):
        records = [tick(1, 100.0, block({"qualifies": 9}, {"layout-none": 9}))]
        code, verdict = self.verdict_for(records)
        self.assertEqual((code, verdict["verdict"]), (2, "NO-GO"))
        self.assertIn("none were served under a view", verdict["refused"])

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
        failed = {check["name"] for check in tight["checks"] if check["ok"] is False}
        self.assertEqual(failed, {"ceiling:file_views", "ceiling:pins"})

    def test_the_unprovable_properties_are_always_named(self):
        _code, verdict = self.verdict_for([tick(1, 100.0, block({"qualifies": 5}, {}))])
        self.assertEqual(len(verdict["not_proven_by_log"]), len(canary.NOT_PROVEN_BY_LOG))
        self.assertTrue(any("representations" in line for line in verdict["not_proven_by_log"]))


class TestReportLinkage(LogCase):
    def report(self, playback):
        path = self.dir / "report.json"
        path.write_text(json.dumps({"playback_prewarm_view": {"kinds": {"playback": playback}}}),
                        encoding="utf-8")
        return str(path)

    def good_records(self):
        return [tick(1, 100.0, block({"qualifies": 12}, {"layout-none": 2},
                                     {"file_views": 2, "pins": 9, "retained_bytes": 1024}))]

    def test_a_report_that_shows_nothing_delivered_vetoes_the_window(self):
        path = self.report({"events": 0, "overload_requests": 0, "cancelled_requests": 0,
                            "session_id_coverage": 1.0})
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 2)

    def test_an_overflowed_buffer_vetoes_the_window(self):
        path = self.report({"events": 80, "overload_requests": 3, "cancelled_requests": 0,
                            "session_id_coverage": 0.99})
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 2)

    def test_an_abandoned_stream_vetoes_the_window(self):
        path = self.report({"events": 80, "overload_requests": 0, "cancelled_requests": 5,
                            "session_id_coverage": 0.99})
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 2)

    def test_sessions_the_log_cannot_follow_vetoes_the_window(self):
        for coverage in (0.5, None):
            with self.subTest(coverage=coverage):
                row = {"events": 80, "overload_requests": 0, "cancelled_requests": 0}
                if coverage is not None:
                    row["session_id_coverage"] = coverage
                code = self.run_tool(self.good_records(), "--report", self.report(row))
                self.assertEqual(code, 2)

    def test_a_matching_report_makes_the_window_a_go(self):
        path = self.report({"events": 80, "overload_requests": 0, "cancelled_requests": 0,
                            "session_id_coverage": 0.97})
        code = self.run_tool(self.good_records(), "--report", path)
        self.assertEqual(code, 0)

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
        self.call(("--metrics-log", path, "--json", str(out)))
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
    """The reason tables and ceilings are copies; a drift must fail here, not in a canary window."""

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
                factor = int(factor)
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

    def test_every_reason_is_classified_as_safety_or_pressure_or_benign(self):
        covered = set(canary.SAFETY_REASONS) | set(canary.PRESSURE_REASONS)
        self.assertLessEqual(covered, set(canary.RAW_REASONS))
        self.assertTrue(set(canary.RAW_REASONS) - covered,
                        "a reason nobody classified would be invisible in the verdict")
        self.assertFalse(set(canary.SAFETY_REASONS) & set(canary.PRESSURE_REASONS))

    def test_the_ceiling_defaults_are_the_registrys_own(self):
        source = source_of("resolver/playback_view.py")
        if source is None:
            self.skipTest("resolver sources not reachable")
        self.assertEqual(canary.MAX_RETAINED_BYTES, self.assigned(source, "_MAX_RETAINED_BYTES"))
        _default, _low, high_files = self.bounded(source, "FLAG_MAX_FILES")
        _default, _low, high_pins = self.bounded(source, "FLAG_MAX_PINS")
        self.assertEqual(canary.MAX_FILE_VIEWS, high_files)
        self.assertEqual(canary.MAX_PINS, high_pins)


class TestDemoSelfCheck(unittest.TestCase):
    def test_the_demo_window_is_a_go_and_is_folded_from_the_documented_lines(self):
        records = canary.demo_records()
        self.assertEqual(records[0]["mp4_view"], None,
                         "the demo must show the null-then-block shape a real ON tick has")
        viewed = canary.tally(canary.fold_runs(records, None, None))
        self.assertEqual(viewed["qualified"], 48)
        self.assertEqual(viewed["viewed"], 36)
        verdict = canary.build_verdict(viewed, {
            "max_retained_bytes": canary.MAX_RETAINED_BYTES,
            "max_file_views": canary.MAX_FILE_VIEWS,
            "max_pins": canary.MAX_PINS,
            "max_pressure_share": 0.25,
            "min_qualified": 1,
        }, None)
        self.assertEqual(verdict["verdict"], "GO")

    def test_the_demo_lines_parse_through_the_real_reader(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.log"
            path.write_text("".join(canary.LOG_MARKER + line + "\n"
                                    for line in canary.demo_lines()), encoding="utf-8")
            records, stats = canary.iter_metric_lines([str(path)])
        self.assertEqual(stats["bad_lines"], 0)
        self.assertEqual(len(records), len(canary.demo_lines()))


if __name__ == "__main__":
    unittest.main()
