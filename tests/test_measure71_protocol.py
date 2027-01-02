"""Tests for the MP4 View measurement protocol (``tools/mp4_view_measure_protocol.py``).

Stdlib-only by design, like ``tests/test_p0view60_canary.py``: the tool reads files and returns an
exit code, so these tests write files and read the code back.  They also run under ``testguard``
(which mounts no project code), where the source-mirror tests skip because the mirrored files are not
reachable.

What is worth protecting here is not the arithmetic — the canary owns that and is tested separately —
it is the *three-state* discipline.  Every case where the window failed to produce evidence must come
back INCONCLUSIVE (4), never GO (0) and never NO-GO (2): an empty window is not a failed mechanism, and
a report nobody exported is not a clean session side.  Conversely, every case where the mechanism
did fail must come back NO-GO and not hide behind "we could not tell".
"""
import contextlib
import io
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:  # repository layout
    from tools import mp4_view_measure_protocol as protocol
    from tools import mp4_view_canary as canary
except ImportError:  # testguard stages the tool beside the test, at /src
    import mp4_view_measure_protocol as protocol
    import mp4_view_canary as canary

ROOT = Path(__file__).resolve().parents[1]

#: The demo's own clock and cadence, so a mutation below moves in the same steps the fixture does.
BASE = protocol.DEMO_BASE
STEP = protocol.DEMO_PERIOD
TRIAL_END = BASE + 25 * STEP


def source_of(relative: str):
    path = ROOT / relative
    return path.read_text(encoding="utf-8") if path.is_file() else None


# --------------------------------------------------------------------------- fixtures

def read_log(path: Path) -> list:
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        index = line.find(canary.LOG_MARKER + "{")
        if index >= 0:
            records.append(json.loads(line[index + len(canary.LOG_MARKER):]))
    return records


def write_log(path: Path, records) -> None:
    path.write_text("".join(
        f"resolver[1]: {canary.LOG_MARKER}{json.dumps(record)}\n" for record in records),
        encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class Case:
    """The demo case, with the named parts of it reachable for a test to damage."""

    def __init__(self, directory: Path, **overrides):
        self.directory = directory
        self.values = protocol.demo_files(directory)
        self.values["json_out"] = str(directory / "verdict.json")
        for name, value in overrides.items():
            if name not in self.values:
                raise KeyError(f"unknown case argument {name}")
            self.values[name] = value

    def argv(self) -> list:
        argv: list = []
        for name, value in self.values.items():
            if value is None:
                continue
            argv.append("--json" if name == "json_out" else "--" + name.replace("_", "-"))
            argv += value if isinstance(value, list) else [str(value)]
        return argv

    def run(self, *extra: str):
        """        Return ``(exit_code, verdict_dict, printed_text)``; the JSON is what the operator keeps as
        evidence, and the text is what the terminal showed."""
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = protocol.main([*self.argv(), *extra])
        output = Path(self.values["json_out"])
        return code, (read_json(output) if output.is_file() else None), stream.getvalue()

    def clause(self, name: str, verdict: dict):
        return next((item for item in verdict["clauses"] if item["name"] == name), None)

    def tick(self, run_id: str, seq: int) -> dict:
        return next(record for record in read_log(self.trial_log)
                    if record["run_id"] == run_id and record["seq"] == seq)

    @property
    def trial_log(self) -> Path:
        return Path(self.values["trial_log"][0])

    @property
    def baseline_log(self) -> Path:
        return Path(self.values["baseline_log"][0])

    def replace_ticks(self, path: Path, changes) -> None:
        records = read_log(path)
        for record in records:
            changes(record)
        write_log(path, records)

    def trial_report(self, **changes) -> None:
        payload = read_json(Path(self.values["trial_report"]))
        payload.update(changes)
        write_json(Path(self.values["trial_report"]), payload)

    def cohort(self, **changes) -> None:
        payload = read_json(Path(self.values["trial_report"]))
        cohort = payload["cohorts"][0]
        for name, value in changes.items():
            section = cohort.get(name)
            if isinstance(section, dict):
                section.update(value)
            else:
                cohort[name] = value
        write_json(Path(self.values["trial_report"]), payload)

    def declaration(self, **changes) -> None:
        payload = read_json(Path(self.values["declaration"]))
        payload.update(changes)
        write_json(Path(self.values["declaration"]), payload)

    def ledger(self, which: str, representation: str = None, expires: float = None) -> None:
        path = Path(self.values[f"binding_ledger_{which}"])
        payload = read_json(path)
        for scope, files in payload["scopes"].items():
            for key, entry in files.items():
                entry[0] = representation if representation is not None else entry[0]
                entry[1] = expires if expires is not None else entry[1]
        write_json(path, payload)


def single_run_case(directory: Path) -> Case:
    """A 6 h+ window owned by ONE process: no restart, so nothing has to prove durability."""
    case = Case(directory)
    ticks = [protocol._demo_tick(BASE + index * STEP, "run-a", 1 + index,
                                 protocol._demo_block({"qualifies": 2 + 2 * index, "probe": 1},
                                                      {"pinned-identity": 1 + index, "probe": 1}),
                                 protocol._demo_source(6.0 + index))
             for index in range(26)]
    write_log(case.trial_log, ticks)
    case.values["trial_until"] = f"{BASE + 25 * STEP:.0f}"
    report = read_json(Path(case.values["trial_report"]))
    report["window"] = {"start": f"{BASE:.0f}", "end": f"{BASE + 25 * STEP:.0f}"}
    write_json(Path(case.values["trial_report"]), report)
    case.values["binding_ledger_before"] = None
    case.values["binding_ledger_after"] = None
    return case


# --------------------------------------------------------------------------- the case that should pass

class TestDemoCase(unittest.TestCase):
    def test_demo_verdict_is_go_with_no_clause_left_ungraded(self):
        with TemporaryDirectory() as directory:
            code, verdict, text = Case(Path(directory)).run()
            self.assertEqual(code, protocol.EXIT_GO, text)
            self.assertEqual(verdict["verdict"], "GO")
            self.assertTrue(verdict["ok"])
            self.assertEqual([item["name"] for item in verdict["clauses"] if item["ok"] is not True],
                             [])
            self.assertEqual(verdict["canary"]["verdict"], "GO")

    def test_demo_with_no_json_target_still_grades_itself(self):
        """``--demo`` alone is the self-check an operator runs before trusting a real window.

        The fixture lives in a directory removed before the verdict prints, so a default output path
        inside it would be a write to a directory that no longer exists.
        """
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = protocol.main(["--demo"])
        self.assertEqual(code, protocol.EXIT_GO, stream.getvalue())
        self.assertIn("verdict: GO", stream.getvalue())

    def test_demo_digests_every_input_so_the_window_can_be_audit_later(self):
        with TemporaryDirectory() as directory:
            code, verdict, _ = Case(Path(directory)).run()
            self.assertEqual(code, protocol.EXIT_GO)
            digests = verdict["evidence"]["inputs"]
            self.assertEqual(len(digests), 7, sorted(digests))
            for digest in digests.values():
                self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_demo_reports_the_serving_arithmetic_it_graded(self):
        with TemporaryDirectory() as directory:
            _, verdict, _ = Case(Path(directory)).run()
            trial = verdict["trial"]
            self.assertEqual(trial["qualified"], 31)
            self.assertEqual(trial["viewed"], 6)
            self.assertEqual(trial["source"]["sums"]["reads"], 362.0)
            self.assertEqual(trial["source"]["ticks_missing_source"], 0)


# --------------------------------------------------------------------------- absent evidence is absent

class TestMissingEvidence(unittest.TestCase):
    def assert_inconclusive(self, case, name, expected=True):
        code, verdict, text = case.run()
        self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, f"{name}: {text}")
        clause = case.clause(name, verdict)
        self.assertIsNotNone(clause, name)
        if expected:
            self.assertIsNone(clause["ok"], f"{name} must stay ungraded: {clause}")
        return verdict

    def test_a_window_without_a_baseline_is_not_a_comparison(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), baseline_log=None, baseline_since=None,
                        baseline_until=None, baseline_report=None)
            verdict = self.assert_inconclusive(case, "baseline-present")
            self.assertEqual(verdict["verdict"], "INCONCLUSIVE")

    def test_a_window_without_a_report_never_asked_the_session_questions(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), trial_report=None)
            self.assert_inconclusive(case, "report-present")

    def test_a_window_without_an_attestation_has_nobody_who_committed_to_it(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), declaration=None)
            self.assert_inconclusive(case, "declared")

    def test_a_restart_without_ledger_snapshots_leaves_durability_unproven(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), binding_ledger_before=None, binding_ledger_after=None)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            clause = case.clause("binding-across-restart", verdict)
            self.assertIsNone(clause["ok"], clause)
            self.assertIn("1 restart(s) observed", clause["observed"])

    def test_an_empty_window_is_no_evidence_and_not_a_negative_result(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), trial_since=f"{TRIAL_END + 10 * STEP:.0f}",
                        trial_until=f"{TRIAL_END + 20 * STEP:.0f}")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            self.assertEqual(verdict["verdict"], "INCONCLUSIVE")
            self.assertIsNone(case.clause("traffic", verdict)["ok"])
            self.assertNotIn("canary-go", [item["name"] for item in verdict["clauses"]])
            self.assertNotIn("sid-coverage", [item["name"] for item in verdict["clauses"]])

    def test_the_flag_never_being_on_is_an_absent_measurement_not_a_zero(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.replace_ticks(case.trial_log, lambda record: record.update(
                {canary.VIEW_KEY: None}))
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            self.assertIsNone(case.clause("measured", verdict)["ok"])

    def test_a_falling_counter_makes_the_window_unreadable_rather_than_clean(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.replace_ticks(case.trial_log, lambda record: record.update(
                {canary.VIEW_KEY: None}) if record["run_id"] == "run-1" and record["seq"] == 3
                else None)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            self.assertIsNone(case.clause("series", verdict)["ok"])

    def test_a_reason_name_nobody_counts_leaves_the_window_undecided(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))

            def inject(record):
                if record["run_id"] == "run-1" and record["seq"] == 4:
                    record[canary.VIEW_KEY]["raw"]["brand-new-name"] = 1

            case.replace_ticks(case.trial_log, inject)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            self.assertIsNone(case.clause("instrument-known", verdict)["ok"], text)

    def test_a_tick_the_reader_lost_is_incomplete_evidence(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            with case.trial_log.open("a", encoding="utf-8") as handle:
                handle.write(f"resolver[1]: {canary.LOG_MARKER}{{\"run_id\": \"run-3\"\n")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            self.assertIn("unparseable", case.clause("instrument-known", verdict)["observed"])

    def test_a_missing_input_file_is_unusable_input_not_a_verdict(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), trial_log=[str(Path(directory) / "absent.log")])
            stream = io.StringIO()
            with contextlib.redirect_stderr(stream):
                code = protocol.main(case.argv())
            self.assertEqual(code, protocol.EXIT_UNUSABLE)
            self.assertIn("cannot read", stream.getvalue())


# --------------------------------------------------------------------------- the frozen hour

class TestBaseline(unittest.TestCase):
    def test_a_baseline_that_already_booked_views_is_contaminated(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))

            def inject(record):
                if record["seq"] == 5:
                    record[canary.VIEW_KEY] = protocol._demo_block({"qualifies": 3},
                                                                   {"pinned-identity": 2})

            case.replace_ticks(case.baseline_log, inject)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("baseline-off", verdict)["ok"], False)

    def test_a_baseline_shorter_than_an_hour_is_not_the_hour_the_procedure_asks_for(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), baseline_since=f"{BASE - 3 * STEP:.0f}")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("1800s covered", case.clause("baseline-span", verdict)["observed"])

    def test_a_baseline_that_ends_after_the_trial_started_is_the_wrong_side(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), baseline_since=f"{TRIAL_END + STEP:.0f}",
                        baseline_until=f"{TRIAL_END + 5 * STEP:.0f}")
            code, verdict, _ = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO)
            self.assertIs(case.clause("baseline-present", verdict)["ok"], False)

    def test_a_logging_hole_in_the_baseline_breaks_the_comparison_too(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            ticks = [record for record in read_log(case.baseline_log)
                     if record["seq"] not in (3, 4)]
            write_log(case.baseline_log, ticks)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            clause = case.clause("baseline-coverage", verdict)
            self.assertIs(clause["ok"], False, clause)
            self.assertIn("2700.0", clause["observed"])


# --------------------------------------------------------------------------- window shape

class TestWindowShape(unittest.TestCase):
    def test_a_five_hour_logging_outage_shortens_the_evidence_not_the_clock(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            ticks = [record for record in read_log(case.trial_log)
                     if not (BASE + 5 * STEP < record["logged_at"] < BASE + 20 * STEP)]
            for run_id in {record["run_id"] for record in ticks}:
                own = [record for record in ticks if record["run_id"] == run_id]
                for position, record in enumerate(sorted(own, key=lambda item: item["logged_at"])):
                    record["seq"] = position + 1  # the clock moved on, the numbering did not stop
            write_log(case.trial_log, ticks)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            clause = case.clause("coverage", verdict)
            self.assertIs(clause["ok"], False, clause)
            self.assertGreater(clause["observed"].count("1"), 0)
            self.assertIn("long break(s)", clause["observed"])

    def test_three_processes_in_one_window_is_a_different_experiment(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            extra = dict(case.tick("run-2", 1))
            extra["run_id"] = "run-3"
            extra["logged_at"] = BASE + 20 * STEP
            write_log(case.trial_log, read_log(case.trial_log) + [extra])
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("2 restart(s)", case.clause("restarts", verdict)["observed"])

    def test_a_window_shorter_than_six_hours_is_refused_here_and_by_the_canary(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory), trial_until=f"{BASE + 4 * STEP:.0f}")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("window", verdict)["ok"], False)
            self.assertEqual(protocol.MIN_TRIAL_SECONDS, 21600.0)

    def test_asking_for_a_shorter_window_floor_is_refused_as_a_change_of_criterion(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                code = protocol.main([*case.argv(), "--min-window-seconds", "100"])
            self.assertEqual(code, protocol.EXIT_UNUSABLE)
            self.assertIn("change of criterion", stream.getvalue())


# --------------------------------------------------------------------------- restarts and bindings

class TestDurableBindings(unittest.TestCase):
    def test_a_binding_that_changes_representation_across_a_restart_is_the_failure_this_gate_exists_for(
            self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.ledger("after", representation="identity")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("changed representation",
                          case.clause("binding-across-restart", verdict)["observed"])

    def test_a_binding_that_expired_before_the_restart_proves_nothing(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.ledger("after", expires=BASE + STEP)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            self.assertIsNone(case.clause("binding-across-restart", verdict)["ok"])

    def test_a_single_process_window_does_not_claim_anything_about_restarts(self):
        with TemporaryDirectory() as directory:
            case = single_run_case(Path(directory))
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_GO, text)
            clause = case.clause("binding-across-restart", verdict)
            self.assertIsNone(clause["ok"], clause)
            self.assertIn("not applicable", clause["required"])

    def test_interleaved_processes_give_no_restart_instant_to_check_durability_against(self):
        bounds = [{"run_id": "a", "first_tick": 0.0, "last_tick": 100.0},
                  {"run_id": "b", "first_tick": 50.0, "last_tick": 200.0}]
        folded = protocol.restart_instants(bounds)
        self.assertEqual(folded["instants"], [])
        self.assertTrue(folded["unorderable"])
        clean = protocol.restart_instants([{"run_id": "a", "first_tick": 0.0, "last_tick": 10.0},
                                           {"run_id": "b", "first_tick": 20.0, "last_tick": 30.0}])
        self.assertEqual(clean["instants"], [15.0])
        self.assertFalse(clean["unorderable"])


# --------------------------------------------------------------------------- sessions and report shape

class TestReportSide(unittest.TestCase):
    def run_case(self, case):
        code, verdict, text = case.run()
        return code, verdict, text

    def test_session_ids_the_report_cannot_follow_cannot_be_reconciled(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            payload = read_json(Path(case.values["trial_report"]))
            payload[canary.REPORT_SECTION]["kinds"]["playback"]["session_id_coverage"] = 0.5
            write_json(Path(case.values["trial_report"]), payload)
            code, verdict, text = self.run_case(case)
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("sid-coverage", verdict)["ok"], False)

    def test_a_truncated_report_is_a_floor_and_cannot_clear_a_threshold(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.trial_report(row_counts={"truncated": True})
            code, verdict, text = self.run_case(case)
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("report-complete", verdict)["ok"], False)

    def test_one_device_is_not_a_cohort(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.cohort(largest_device_share=0.8)
            code, verdict, text = self.run_case(case)
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("0.80 on tv", case.clause("single-device", verdict)["observed"])

    def test_a_platform_under_the_denominator_gate_is_named_and_no_calibration_licence(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            payload = read_json(Path(case.values["trial_report"]))
            payload["totals"]["platform_gate"][0]["at_least_min"] = False
            payload["totals"]["platform_gate"][0]["denominated_viewer_sessions"] = 4
            write_json(Path(case.values["trial_report"]), payload)
            code, verdict, text = self.run_case(case)
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("tv=4", case.clause("cohort-denominators", verdict)["observed"])
            self.assertFalse(verdict["calibration"]["licensed"])

    def test_a_report_that_describes_no_window_is_not_evidence_about_this_one(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.trial_report(window={})
            code, verdict, text = self.run_case(case)
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("report-window-named", verdict)["ok"], False)
            self.assertIs(case.clause("canary-go", verdict)["ok"], False, text)

    def test_a_report_that_booked_no_viewer_traffic_contradicts_the_tally(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            payload = read_json(Path(case.values["trial_report"]))
            payload[canary.REPORT_SECTION]["kinds"]["playback"]["events"] = 0
            write_json(Path(case.values["trial_report"]), payload)
            code, verdict, text = self.run_case(case)
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("report-traffic", verdict)["ok"], False)


# --------------------------------------------------------------------------- seek versus rebuffer

class TestSeekAttribution(unittest.TestCase):
    def test_a_stall_on_the_seek_axis_with_a_quiet_provider_is_a_deep_seek(self):
        with TemporaryDirectory() as directory:
            code, verdict, text = Case(Path(directory)).run()
            self.assertEqual(code, protocol.EXIT_GO, text)
            clause = next(item for item in verdict["clauses"] if item["name"] == "cause-attribution")
            self.assertTrue(clause["ok"], clause)
            self.assertIn("seek_ms=4200", clause["observed"])

    def test_a_stall_alongside_booked_provider_faults_is_attributable_to_the_source(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))

            def inject(record):
                record["source"]["playback"]["silence_episodes"] = 2
                record["source"]["playback"]["silence_s_max"] = 7.5
                record["source"]["playback"]["retries"] = 1

            case.replace_ticks(case.trial_log, inject)
            case.cohort(stalls={"seek_ms": 1200.0, "delivery_ms": 3400.0, "hidden_ms": 0.0})
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_GO, text)
            clause = next(item for item in verdict["clauses"] if item["name"] == "cause-attribution")
            self.assertIn("delivery_ms=3400 alongside booked faults", clause["observed"])
            self.assertIn("silence_episodes=52", clause["observed"])

    def test_the_ambiguous_zone_is_reported_as_a_missing_instrument_not_a_guess(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.cohort(stalls={"seek_ms": 4200.0, "delivery_ms": 900.0, "hidden_ms": 0.0})
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            clause = next(item for item in verdict["clauses"] if item["name"] == "cause-attribution")
            self.assertIsNone(clause["ok"], clause)
            self.assertIn("ambiguous zone", clause["required"])

    def test_a_window_that_never_states_its_provider_side_cannot_explain_a_stall(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.replace_ticks(case.trial_log, lambda record: record.pop("source", None))
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)
            clause = case.clause("source-instrumented", verdict)
            self.assertIsNone(clause["ok"], clause)
            self.assertIn("unread", " ".join(verdict["states"]))

    def test_more_rebuffering_than_the_baseline_with_a_quiet_provider_is_a_regression(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.cohort(rebuffer={"count": 9, "duration_ms": 41000, "stalls_per_hour": 3.0})
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            clause = next(item for item in verdict["clauses"]
                          if item["name"] == "rebuffer-vs-baseline")
            self.assertIs(clause["ok"], False, clause)
            self.assertIn("3.000/h against baseline 0.000/h", clause["observed"])

    def test_a_baseline_without_a_rebuffer_rate_leaves_the_trial_rate_alone(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            payload = read_json(Path(case.values["baseline_report"]))
            payload["cohorts"][0]["rebuffer"] = {"count": 0}
            write_json(Path(case.values["baseline_report"]), payload)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_INCONCLUSIVE, text)


# --------------------------------------------------------------------------- safety and the gate

class TestSafetyAndGate(unittest.TestCase):
    def last_tick_of(self, name):
        """Inject one raw reason into the tick a since-start difference actually reads."""

        def apply(record):
            if record["run_id"] == "run-1" and record["seq"] == 4:
                record[canary.VIEW_KEY]["raw"][name] = 1

        return apply

    def test_any_safety_booking_is_a_stop_not_a_debate(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.replace_ticks(case.trial_log, self.last_tick_of("tail-head-drift"))
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("tail-head-drift=1", case.clause("safety", verdict)["observed"])
            self.assertIn("alarm", " ".join(verdict["states"]))

    def test_a_deployment_that_refused_to_judge_measured_its_configuration(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.replace_ticks(case.trial_log, self.last_tick_of("no-block-size"))
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("no-block-size=1", case.clause("unjudged", verdict)["observed"])

    def test_a_gate_that_never_qualified_anything_is_a_failed_window(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))

            def empty(record):
                if record[canary.VIEW_KEY]:
                    record[canary.VIEW_KEY]["qualify"] = {"role": 3, "no-session": 2}
                    record[canary.VIEW_KEY]["raw"] = {}

            case.replace_ticks(case.trial_log, empty)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("nothing qualified", " ".join(verdict["states"]))

    def test_reads_that_qualified_but_served_no_bytes_are_cost_not_benefit(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))

            def stored(record):
                block = record[canary.VIEW_KEY]
                if block:
                    block["raw"] = {"pinned-identity": block["qualify"]["qualifies"]}

            case.replace_ticks(case.trial_log, stored)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("served", verdict)["ok"], False)


# --------------------------------------------------------------------------- the attestation

class TestDeclaration(unittest.TestCase):
    def test_two_changed_factors_at_once_is_not_an_experiment(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.declaration(changed_factor="playback_buffer_hysteresis_enabled")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("one-factor", verdict)["ok"], False)

    def test_an_unbounded_window_is_refused_because_the_flag_never_switches_itself_off(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.declaration(deadline_utc=f"{BASE + STEP:.0f}")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("no expiry", case.clause("time-bounded", verdict)["required"])

    def test_an_unsupported_flag_route_is_the_view70_blocker_written_down(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            case.declaration(flag_route="hand-edit-the-production-compose")
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIs(case.clause("flag-route", verdict)["ok"], False)

    def test_a_missing_field_in_the_attestation_is_an_absent_statement(self):
        with TemporaryDirectory() as directory:
            case = Case(Path(directory))
            payload = read_json(Path(case.values["declaration"]))
            payload.pop("abort_owner")
            write_json(Path(case.values["declaration"]), payload)
            code, verdict, text = case.run()
            self.assertEqual(code, protocol.EXIT_NOGO, text)
            self.assertIn("abort_owner", case.clause("declared-fields", verdict)["observed"])


# --------------------------------------------------------------------------- folding rules

class TestFoldingRules(unittest.TestCase):
    def records(self, *playbacks):
        return [{"run_id": "r", "seq": index + 1, "logged_at": 1000.0 * (index + 1),
                 "source": {"playback": playback}} for index, playback in enumerate(playbacks)]

    def test_window_scoped_source_counters_add_across_ticks_rather_than_subtract(self):
        tick = {"reads": 2, "silence_episodes": 1, "first_data_ms_max": 100,
                "provider_chunk_bps_min": 5_000_000}
        folded = protocol.source_fold(self.records(tick, dict(tick)), None, None)
        self.assertEqual(folded["sums"]["reads"], 4.0)
        self.assertEqual(folded["sums"]["silence_episodes"], 2.0)
        self.assertEqual(folded["maxima"]["first_data_ms_max"], 100)
        self.assertEqual(folded["minima"]["provider_chunk_bps_min"], 5_000_000)
        self.assertEqual(folded["faults"], {"silence_episodes": 2.0})
        self.assertEqual(folded["ticks_missing_source"], 0)

    def test_extrema_take_the_worst_moment_and_a_rate_takes_the_lowest(self):
        first = {"reads": 1, "first_data_ms_max": 900, "provider_chunk_bps_min": 4_000_000,
                 "silence_s_max": 6.0}
        second = {"reads": 1, "first_data_ms_max": 300, "provider_chunk_bps_min": 1_000_000,
                  "silence_s_max": 12.0}
        folded = protocol.source_fold(self.records(first, second), None, None)
        self.assertEqual(folded["maxima"]["first_data_ms_max"], 900)
        self.assertEqual(folded["maxima"]["silence_s_max"], 12.0)
        self.assertEqual(folded["minima"]["provider_chunk_bps_min"], 1_000_000)

    def test_an_unstated_field_stays_absent_instead_of_becoming_a_clean_zero(self):
        folded = protocol.source_fold(self.records({"reads": 3}), None, None)
        self.assertIn("floodwait_s", folded["unstated"])
        self.assertIsNone(folded["maxima"]["silence_s_max"])
        self.assertEqual(folded["faults"], {})

    def test_a_tick_with_no_source_object_is_counted_as_a_hole(self):
        folded = protocol.source_fold([{"run_id": "r", "seq": 1, "logged_at": 10.0},
                                       {"run_id": "r", "seq": 2, "logged_at": 20.0,
                                        "source": {"playback": {"reads": 1}}}], None, None)
        self.assertEqual(folded["ticks"], 2)
        self.assertEqual(folded["ticks_with_source"], 1)
        self.assertEqual(folded["ticks_missing_source"], 1)

    def test_coverage_adds_intervals_and_reports_the_largest_hole(self):
        cover = protocol.coverage([(0.0, 100.0), (90.0, 200.0), (500.0, 560.0)])
        self.assertEqual(cover["covered_seconds"], 260.0)
        self.assertEqual(cover["largest_gap_seconds"], 300.0)
        self.assertEqual(cover["intervals"], 2)
        self.assertEqual(protocol.coverage([])["covered_seconds"], 0.0)

    def test_tick_gaps_are_measured_against_the_deployment_sown_period(self):
        runs = {"a": [0.0, 300.0, 600.0, 30_000.0]}
        gaps = protocol.tick_gaps(runs, 300.0)
        self.assertEqual(gaps["largest_tick_gap_seconds"], 29_400.0)
        self.assertEqual(gaps["breaks"], 1)
        self.assertEqual(protocol.median_tick_period([{"window_s": 300}] * 5), 300.0)
        self.assertEqual(protocol.median_tick_period([]), 900.0)

    def test_the_trial_floor_is_the_canary_floor_and_not_a_second_number(self):
        self.assertEqual(protocol.MIN_TRIAL_SECONDS, canary.MIN_WINDOW_SECONDS)
        self.assertEqual(protocol.MIN_BASELINE_SECONDS, 3600.0)


# --------------------------------------------------------------------------- mirrors of the producer

class TestMirroredThresholds(unittest.TestCase):
    def test_report_thresholds_are_the_producers_own_numbers(self):
        source = source_of("resolver/playback_measurement.py")
        if source is None:
            return self.skipTest("resolver sources are not mounted (testguard runs files, not the repo)")
        for name, mirrored in (("MIN_DENOMINATED_SESSIONS", protocol.MIN_DENOMINATED_SESSIONS),
                              ("MIN_SESSION_ID_COVERAGE", protocol.MIN_SESSION_ID_COVERAGE),
                              ("MAX_DEVICE_SHARE", protocol.MAX_SINGLE_DEVICE_SHARE)):
            match = re.search(rf"^{name} = ([0-9.]+)$", source, re.MULTILINE)
            self.assertIsNotNone(match, f"{name} no longer stated in the producer")
            self.assertEqual(float(match.group(1)), float(mirrored),
                             f"{name}: this protocol would grade against a rule nobody released")

    def test_source_field_names_are_the_producers_own(self):
        source = source_of("resolver/transfer_metrics.py")
        if source is None:
            return self.skipTest("resolver sources are not mounted (testguard runs files, not the repo)")
        extrema = re.search(r"_SOURCE_MAX_FIELDS = frozenset\(\{(.+?)\}\)", source, re.DOTALL)
        self.assertIsNotNone(extrema, "the producer's extrema list moved")
        self.assertEqual({name.strip(' "') for name in extrema.group(1).split(",")},
                         set(protocol.SOURCE_MAX_FIELDS))
        for name in protocol.SOURCE_SUM_FIELDS + protocol.SOURCE_MIN_FIELDS:
            self.assertRegex(source, rf'"{name}":',
                             f"source.playback.{name} is no longer a published key")


if __name__ == "__main__":
    unittest.main()
