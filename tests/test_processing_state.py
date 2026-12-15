"""The ledger that answers "why would this run again?".

Each test is one of the owner's rules: no change means no work, a changed input
re-runs only that stage, a transient error backs off and eventually gives up, a
durable no-match is remembered, and writing the same attempt twice does not
create a second opinion.
"""

from __future__ import annotations

import unittest

from common import processing_state as state
from pg_helper import PgTestCase


class ProcessingStateTest(PgTestCase):
    VIDEO = "test:p1"

    def setUp(self):
        super().setUp()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration) VALUES (%s, 'test', 'Film', 600)",
                (self.VIDEO,))

    def version(self, *parts) -> str:
        return state.input_version(*parts)

    def record(self, outcome: str, *, version: str | None = None, algorithm: str = "v1",
               retry_seconds=None, reason=None) -> dict:
        with self.conn:
            return state.record_attempt(
                self.conn, self.VIDEO, "titles", input_version=version or self.version("one"),
                algorithm_version=algorithm, outcome=outcome, reason=reason,
                retry_seconds=retry_seconds)

    def test_a_stage_that_never_ran_is_a_reason_to_run(self):
        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1")
        self.assertTrue(verdict["process"])
        self.assertEqual(verdict["reason"], "first_attempt")

    def test_the_same_inputs_after_a_conclusion_are_not_work(self):
        self.record(state.OUTCOME_DONE)

        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1")

        self.assertFalse(verdict["process"])
        self.assertEqual(verdict["reason"], "already_done")

    def test_a_changed_title_runs_the_stage_again(self):
        self.record(state.OUTCOME_DONE)

        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("two"),
                                       algorithm_version="v1")

        self.assertTrue(verdict["process"])
        self.assertEqual(verdict["reason"], "input_changed")

    def test_a_new_version_of_the_code_runs_the_stage_again(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)

        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v2")

        self.assertTrue(verdict["process"])
        self.assertEqual(verdict["reason"], "algorithm_version_changed")

    def test_a_durable_no_match_is_remembered(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)

        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1")

        self.assertFalse(verdict["process"])
        self.assertEqual(verdict["reason"], "permanent_no_match")

    def test_a_no_match_with_a_retry_time_is_not_due_yet(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=3600)

        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1")

        self.assertFalse(verdict["process"])
        self.assertEqual(verdict["reason"], "backoff")

    def test_a_no_match_whose_retry_time_passed_is_due(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=3600)

        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1",
                                       now=__import__("time").time() + 7200)

        self.assertTrue(verdict["process"])
        self.assertEqual(verdict["reason"], "retry_due")

    def test_an_error_backs_off_and_gives_up(self):
        first = self.record(state.OUTCOME_ERROR)
        self.assertIsNotNone(first["retry_in_seconds"])
        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1")
        self.assertFalse(verdict["process"])
        self.assertEqual(verdict["reason"], "backoff")

        # The same failure repeated ends the attempts, so a broken stage stops
        # asking rather than paying for the same error every pass.
        for _ in range(3):
            self.record(state.OUTCOME_ERROR)
        verdict = state.should_process(self.conn, self.VIDEO, "titles",
                                       input_version=self.version("one"),
                                       algorithm_version="v1",
                                       now=__import__("time").time() + 30 * 24 * 3600)
        self.assertFalse(verdict["process"])
        self.assertEqual(verdict["reason"], "gave_up")

    def test_a_success_after_failures_clears_the_backoff(self):
        self.record(state.OUTCOME_ERROR)
        self.record(state.OUTCOME_DONE)
        stored = state.get_state(self.conn, self.VIDEO, "titles")
        self.assertEqual(stored["outcome"], state.OUTCOME_DONE)
        self.assertEqual(stored["error_streak"], 0)
        self.assertIsNone(stored["next_attempt_at"])

    def test_writing_the_same_conclusion_twice_keeps_one_row(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)

        rows = self.conn.execute("SELECT count(*) FROM processing_state").fetchone()[0]
        self.assertEqual(int(rows), 1)
        stored = state.get_state(self.conn, self.VIDEO, "titles")
        self.assertEqual(stored["attempt_count"], 2)

    def test_a_batch_read_answers_every_film_from_one_query(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration) VALUES ('test:p2', 'test', 'Two', 600)")
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)

        states = state.states_for(self.conn, [self.VIDEO, "test:p2"], "titles")

        self.assertEqual(set(states), {self.VIDEO})
        stored = state.should_process(
            self.conn, self.VIDEO, "titles", input_version=self.version("one"),
            algorithm_version="v1", state=states[self.VIDEO])
        unknown = state.should_process(
            self.conn, "test:p2", "titles", input_version=self.version("one"),
            algorithm_version="v1", state=states.get("test:p2"))
        self.assertEqual(stored["reason"], "permanent_no_match")
        self.assertEqual(unknown["reason"], "first_attempt")

    def test_forgetting_a_film_makes_the_next_pass_a_first_attempt(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)
        with self.conn:
            removed = state.forget(self.conn, self.VIDEO, "titles")
        self.assertEqual(removed, 1)
        self.assertIsNone(state.get_state(self.conn, self.VIDEO, "titles"))

    def test_the_report_counts_what_each_stage_concluded(self):
        self.record(state.OUTCOME_NO_MATCH, retry_seconds=0)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration) VALUES ('test:p2', 'test', 'Two', 600)")
            state.record_attempt(self.conn, "test:p2", "titles",
                                 input_version=self.version("x"), algorithm_version="v1",
                                 outcome=state.OUTCOME_ERROR)

        stats = {(row["stage"], row["outcome"]): row for row in state.stage_stats(self.conn)}

        self.assertEqual(stats[("titles", "no_match")]["videos"], 1)
        self.assertEqual(stats[("titles", "error")]["videos"], 1)
        self.assertEqual(stats[("titles", "error")]["failing"], 1)

    def test_an_unknown_outcome_is_refused(self):
        with self.assertRaises(ValueError):
            state.record_attempt(self.conn, self.VIDEO, "titles",
                                 input_version="x", algorithm_version="v1", outcome="maybe")

    def test_the_input_version_changes_only_when_its_inputs_do(self):
        one = state.input_version("Title", "slug", [], [])
        two = state.input_version("Title", "slug", [], [])
        three = state.input_version("Other title", "slug", [], [])
        self.assertEqual(one, two)
        self.assertNotEqual(one, three)


if __name__ == "__main__":
    unittest.main()
