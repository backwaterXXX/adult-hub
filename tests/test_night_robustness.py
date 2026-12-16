"""A night of failures: what happens when the machine is interrupted or argued with.

The automation decides thousands of claims a day, so the interesting questions are
not "does a rule work" but "what survives a crash, a switch flipped mid-flight, an
undo after somebody edited the same rows, or a worker that dies holding a claim".
Each test here reproduces one of those moments on a real database and asserts the
promise the owner cares about: nothing is written twice, nothing half-written stays,
and a refusal never pretends to have succeeded.
"""

from __future__ import annotations

import json
import threading
import time
import unittest
from unittest import mock

from common import automation, db
from common.performer_merge_journal import record_merge, undo_merge
from common.proposals import upsert_proposal
from tests.pg_helper import PgTestCase

CAST_RULE = "review.identity_assignment"


class AutomationCase(PgTestCase):
    """One film, one name, one proposal - the smallest shape that can go wrong."""

    def film(self, video_id: str = "night:1", *, cast: list[str] | None = None) -> str:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, performers, playable)"
                " VALUES (%s, 'telegram', 'A film', 1800, %s::jsonb, 1)",
                (video_id, json.dumps(cast or [])))
        return video_id

    def performer(self, name: str = "Jane Doe") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES (%s, 'stashdb', %s, %s) ON CONFLICT (id) DO NOTHING",
                ("perf:" + name.lower().replace(" ", "-"), name.lower().replace(" ", "-"),
                 name))

    def cast_claim(self, video_id: str = "night:1", name: str = "Jane Doe",
                   *, unknown: bool = False) -> str:
        with self.conn:
            filed = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id=video_id,
                performer_id=None if unknown else "perf:" + name.lower().replace(" ", "-"),
                payload={"performer_name": name},
                evidence={"provider": "phash"},
                claim={"performer": name})
        return str(filed["proposal_id"])

    def run_pass(self, **kwargs) -> dict:
        with self.conn:
            return automation.run(self.conn, **kwargs)

    def state(self, proposal_id: str):
        with self.conn:
            return self.conn.execute(
                "SELECT rule_id, decision, rules_epoch, defer_count"
                " FROM automation_proposal_state WHERE proposal_id = %s",
                (proposal_id,)).fetchone()

    def switch(self, rule_id: str, enabled: bool) -> None:
        with self.conn:
            automation.set_rule_enabled(self.conn, rule_id, enabled)


class RuleSwitchTest(AutomationCase):
    """Flipping a switch must change what happens next, including for settled rows.

    A conclusion is only valid for the rules that drew it. Switched off, the rule
    that decided "this needs a person" cannot be the reason a claim keeps waiting
    unread: the engine has to look again and give the claim the answer the *other*
    enabled rules produce.
    """

    def setUp(self):
        super().setUp()
        self.film()
        self.performer()
        self.proposal = self.cast_claim()

    def test_switching_a_rule_off_revisits_what_it_decided(self):
        first = self.run_pass()
        self.assertEqual(first["considered"], 1)
        self.assertEqual(self.state(self.proposal)[0], CAST_RULE)

        self.switch(CAST_RULE, False)
        second = self.run_pass()

        self.assertEqual(second["considered"], 1, "the settled claim was not looked at again")
        self.assertEqual(self.state(self.proposal)[0], "review.unclassified")

    def test_switching_the_rule_back_on_revisits_again(self):
        self.run_pass()
        self.switch(CAST_RULE, False)
        self.run_pass()
        self.switch(CAST_RULE, True)

        third = self.run_pass()

        self.assertEqual(third["considered"], 1)
        self.assertEqual(self.state(self.proposal)[0], CAST_RULE)

    def test_a_settled_queue_with_no_switch_stays_unread(self):
        self.run_pass()
        again = self.run_pass()

        self.assertEqual(again["considered"], 0)
        self.assertEqual(again["held_back"], 1)

    def test_an_operator_switch_costs_one_pass_not_one_per_row(self):
        with self.conn:
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration, performers)"
                " VALUES (%s, 'telegram', 'A film', 1800, '[]'::jsonb)",
                [(f"night:{index}",) for index in range(2, 40)])
        with self.conn:
            for index in range(2, 40):
                upsert_proposal(self.conn, kind="cast", source="phash",
                                video_id=f"night:{index}",
                                performer_id="perf:jane-doe",
                                payload={"performer_name": "Jane Doe"},
                                evidence={"provider": "phash"},
                                claim={"performer": "Jane Doe"})
        self.run_pass(limit=100)
        self.switch(CAST_RULE, False)
        after_switch = self.run_pass(limit=100)
        after_settling = self.run_pass(limit=100)

        self.assertEqual(after_switch["considered"], 39)
        self.assertEqual(after_settling["considered"], 0)


class PartialUndoTest(AutomationCase):
    """An undo that could only put part of the merge back is not "done".

    Marking the journal row undone while an alias was refused leaves the operator
    with no way back: the merge is recorded as reversed, the cast is restored, the
    alias still points at the survivor, and a second attempt answers
    ``already_undone``. The retry has to stay possible, and the report has to say
    which part is missing.
    """

    def setUp(self):
        super().setUp()
        self.film(cast=["Jane Doe"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_aliases (alias, canonical) VALUES"
                " ('Jane D', 'Jane Doe'), ('Janey', 'Jane Doe')")
            self.merge_id = record_merge(
                self.conn, alias="Jane D", canonical="Jane Doe",
                payload={
                    "pairs": [{"alias": "Jane D", "canonical": "Jane Doe"}],
                    "videos": [{"video_id": "night:1", "cast": ["Jane D"],
                                "applied": ["Jane Doe"]}],
                    "aliases": [{"alias": "Jane D", "canonical": "Jane D"}],
                    "applied": {"aliases": [{"alias": "Jane D", "canonical": "Jane Doe"}]},
                }, actor="test")

    def test_a_refused_alias_leaves_the_undo_retryable(self):
        # Somebody repoints the alias after the merge: the recorded state is no
        # longer what the row holds, so restoring it would delete that decision.
        with self.conn:
            self.conn.execute(
                "UPDATE performer_aliases SET canonical = 'Somebody Else'"
                " WHERE alias = 'Jane D'")
            report = undo_merge(self.conn, self.merge_id, dry_run=False, actor="night")

        self.assertTrue(report["ok"])
        self.assertEqual(report["restored"]["aliases"], 0)
        self.assertEqual(report["conflict_count"], 1)
        self.assertFalse(report["complete"], "an undo that refused a row reported success")
        with self.conn:
            undone_at, undo_report = self.conn.execute(
                "SELECT undone_at, undo_report FROM performer_merge_journal"
                " WHERE merge_id = %s", (self.merge_id,)).fetchone()
        self.assertIsNone(undone_at, "the merge was stamped undone although part was refused")
        self.assertIsNotNone(undo_report, "what the undo refused was not recorded")

    def test_the_operator_can_retry_after_fixing_the_row(self):
        with self.conn:
            self.conn.execute(
                "UPDATE performer_aliases SET canonical = 'Somebody Else'"
                " WHERE alias = 'Jane D'")
            undo_merge(self.conn, self.merge_id, dry_run=False, actor="night")
        with self.conn:
            self.conn.execute(
                "UPDATE performer_aliases SET canonical = 'Jane Doe' WHERE alias = 'Jane D'")
            retry = undo_merge(self.conn, self.merge_id, dry_run=False, actor="night")

        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["restored"]["aliases"], 1)
        self.assertTrue(retry["complete"])
        with self.conn:
            undone_at = self.conn.execute(
                "SELECT undone_at FROM performer_merge_journal WHERE merge_id = %s",
                (self.merge_id,)).fetchone()[0]
        self.assertIsNotNone(undone_at)

    def test_a_clean_undo_is_stamped_once_and_refuses_a_second_run(self):
        with self.conn:
            first = undo_merge(self.conn, self.merge_id, dry_run=False, actor="night")
        self.assertTrue(first["complete"])
        with self.conn:
            second = undo_merge(self.conn, self.merge_id, dry_run=False, actor="night")
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "already_undone")

    def test_a_dry_run_writes_nothing(self):
        with self.conn:
            before = self.conn.execute(
                "SELECT canonical FROM performer_aliases WHERE alias = 'Jane D'").fetchone()
            cast_before = self.conn.execute(
                "SELECT performers FROM videos WHERE id = 'night:1'").fetchone()
            report = undo_merge(self.conn, self.merge_id, dry_run=True, actor="night")
            after = self.conn.execute(
                "SELECT canonical FROM performer_aliases WHERE alias = 'Jane D'").fetchone()
            cast_after = self.conn.execute(
                "SELECT performers FROM videos WHERE id = 'night:1'").fetchone()
            undone_at = self.conn.execute(
                "SELECT undone_at FROM performer_merge_journal WHERE merge_id = %s",
                (self.merge_id,)).fetchone()[0]

        self.assertTrue(report["dry_run"])
        self.assertEqual(report["restored"]["videos"], 1)
        self.assertEqual(before, after)
        self.assertEqual(cast_before, cast_after)
        self.assertIsNone(undone_at)

    def test_a_conflict_between_the_dry_run_and_the_apply_is_caught(self):
        with self.conn:
            dry = undo_merge(self.conn, self.merge_id, dry_run=True, actor="night")
            self.assertEqual(dry["conflict_count"], 0)
            # The same rows change between looking and acting.
            self.conn.execute("UPDATE videos SET performers = '[\"Somebody Else\"]'::jsonb"
                              " WHERE id = 'night:1'")
            applied = undo_merge(self.conn, self.merge_id, dry_run=False, actor="night")

        self.assertEqual(applied["restored"]["videos"], 0)
        self.assertEqual(applied["conflict_count"], 1)
        self.assertFalse(applied["complete"])
        with self.conn:
            cast = self.conn.execute("SELECT performers FROM videos WHERE id = 'night:1'"
                                     ).fetchone()[0]
        self.assertEqual(json.loads(cast) if isinstance(cast, str) else cast,
                         ["Somebody Else"], "a later edit was overwritten by the undo")


class InterruptionTest(AutomationCase):
    """A pass that dies halfway must leave neither a torn row nor a lost claim."""

    def setUp(self):
        super().setUp()
        self.performer()
        with self.conn:
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration, performers)"
                " VALUES (%s, 'telegram', 'A film', 1800, '[]'::jsonb)",
                [(f"night:{index}",) for index in range(1, 4)])
        self.proposals = [self.cast_claim(f"night:{index}") for index in range(1, 4)]

    def test_a_failure_inside_one_proposal_rolls_back_only_that_proposal(self):
        real_handle = automation._handle
        calls = {"n": 0}

        def flaky(conn, record, evaluation, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("the write died here")
            return real_handle(conn, record, evaluation, **kwargs)

        with mock.patch.object(automation, "_handle", flaky):
            report = self.run_pass(limit=10)

        self.assertEqual(report["considered"], 3)
        self.assertEqual(report["failed"], 1)
        with self.conn:
            outcomes = dict(self.conn.execute(
                "SELECT outcome, count(*) FROM automation_decisions GROUP BY 1").fetchall())
            states = self.conn.execute(
                "SELECT decision, next_attempt_at IS NOT NULL"
                " FROM automation_proposal_state").fetchall()
        # The two proposals that worked are decided; the one that died is written down
        # as a failure instead of vanishing, and is put back with a retry time so the
        # next pass does not run into the same wall.
        self.assertEqual({str(key): int(value) for key, value in outcomes.items()},
                         {"queued_for_review": 2, "failed": 1})
        self.assertEqual(len(states), 3, "the failed proposal was not kept in the queue")
        self.assertEqual(sorted(str(row[0]) for row in states),
                         ["defer", "review", "review"])
        failed = [row for row in states if str(row[0]) == "defer"][0]
        self.assertTrue(failed[1], "the failed claim has no retry time")

    def test_a_rolled_back_pass_leaves_the_queue_exactly_as_it_was(self):
        with self.conn:
            self.conn.execute("SAVEPOINT before_pass") if False else None
        conn = db.connect(self.db_url)
        try:
            automation.run(conn, limit=10)
            conn.rollback()
        finally:
            conn.close()
        with self.conn:
            decisions = self.conn.execute(
                "SELECT count(*) FROM automation_decisions").fetchone()[0]
            pending = self.conn.execute(
                "SELECT count(*) FROM video_proposals WHERE status = 'pending'").fetchone()[0]
        self.assertEqual(int(decisions), 0)
        self.assertEqual(int(pending), 3)

    def test_two_workers_split_the_queue_and_none_decides_twice(self):
        results: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            conn = db.connect(self.db_url)
            try:
                results.append(automation.run(conn, limit=10))
                conn.commit()
            except BaseException as exc:  # a worker may fail; the queue must not care
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertEqual(errors, [])
        self.assertEqual(sum(report["considered"] for report in results), 3)
        with self.conn:
            decisions = self.conn.execute(
                "SELECT count(*) FROM automation_decisions").fetchone()[0]
        self.assertEqual(int(decisions), 3, "a proposal was decided twice")

    def test_a_redelivered_job_after_a_restart_does_not_write_twice(self):
        first = self.run_pass()
        second = self.run_pass()

        self.assertEqual(first["considered"], 3)
        self.assertEqual(second["considered"], 0)
        with self.conn:
            decisions = self.conn.execute(
                "SELECT count(*) FROM automation_decisions").fetchone()[0]
        self.assertEqual(int(decisions), 3)

    def test_a_provider_that_keeps_failing_backs_off_instead_of_dying(self):
        with self.conn:
            for index in range(1, 4):
                self.conn.execute(
                    "UPDATE video_proposals SET evidence = '{\"provider_unavailable\": true}'::jsonb"
                    " WHERE proposal_id = %s", (self.proposals[index - 1],))
        counts = []
        now = time.time()
        for step in range(6):
            with self.conn:
                report = automation.run(self.conn, now=now + step * 60)
            counts.append(report["considered"])
        with self.conn:
            rows = self.conn.execute(
                "SELECT defer_count FROM automation_proposal_state"
                " ORDER BY defer_count").fetchall()
        self.assertEqual(counts[0], 3)
        self.assertLess(sum(counts), 18, "a silent source produced a pass every minute")
        self.assertEqual([int(row[0]) for row in rows], [1, 1, 1])


class RejectedClaimTest(AutomationCase):
    """A decision a person made is remembered, whichever way the claim is spelled."""

    def setUp(self):
        super().setUp()
        self.film()
        self.performer()

    def test_the_same_claim_filed_again_is_suppressed(self):
        first = upsert_proposal(self.conn, kind="cast", source="phash", video_id="night:1",
                                performer_id="perf:jane-doe",
                                payload={"performer_name": "Jane Doe"},
                                claim={"performer": "Jane Doe"})
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET status = 'rejected', decided_by = 'owner',"
                " decided_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
                (first["proposal_id"],))
            again = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id="night:1",
                performer_id="perf:jane-doe", payload={"performer_name": "Jane Doe"},
                claim={"performer": "Jane Doe"})

        self.assertTrue(again.get("suppressed"), again)
        self.assertEqual(again["status"], "rejected")

    def test_a_reworded_claim_is_still_the_same_decision(self):
        first = upsert_proposal(self.conn, kind="cast", source="phash", video_id="night:1",
                                performer_id="perf:jane-doe",
                                payload={"performer_name": "Jane Doe"},
                                claim={"performer": "Jane Doe"})
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET status = 'rejected', decided_by = 'owner',"
                " decided_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
                (first["proposal_id"],))
            again = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id="night:1",
                performer_id="perf:jane-doe", payload={"performer_name": "Jane Doe"},
                claim={"performer": "  jane   doe "})

        self.assertTrue(again.get("suppressed"),
                        "spacing and case made the library ask the same question again")


if __name__ == "__main__":
    unittest.main()


class WaitingForANameTest(AutomationCase):
    """A claim waiting for a name the catalog does not have must not cost a pass.

    The queue used to re-evaluate every waiting claim on a timer, so 800 claims
    nobody could decide were decided again eleven times a month to the same answer.
    A claim that is waiting for a name is worth another look exactly when a name
    arrives - and then it is worth a real one.
    """

    def setUp(self):
        super().setUp()
        self.film()
        self.proposal = self.cast_claim(name="Nobody Known", unknown=True)

    def decisions(self) -> int:
        with self.conn:
            return int(self.conn.execute(
                "SELECT count(*) FROM automation_decisions").fetchone()[0])

    def test_an_unnamed_claim_is_deferred_once_and_then_left_alone(self):
        now = time.time()
        first = self.run_pass(now=now)
        self.assertEqual(first["considered"], 1)
        afterwards = self.decisions()

        later = [self.run_pass(now=now + step * 3600) for step in range(1, 24)]

        self.assertEqual([report["considered"] for report in later], [0] * 23)
        self.assertEqual(self.decisions(), afterwards, "a waiting claim was decided again")

    def test_a_new_name_makes_the_waiting_claim_decidable(self):
        now = time.time()
        self.run_pass(now=now)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf:nobody-known', 'stashdb', 'nobody-known', 'Nobody Known')")

        report = self.run_pass(now=now + 7200)

        self.assertEqual(report["considered"], 1, "the claim was not looked at once a name arrived")
        self.assertEqual(self.state(self.proposal)[0], "review.identity_assignment")

    def test_an_alias_approved_later_also_reopens_the_claim(self):
        now = time.time()
        self.run_pass(now=now)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf:jane-doe', 'stashdb', 'jane-doe', 'Jane Doe')")
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved)"
                " VALUES ('perf:jane-doe', 'Nobody Known', 'nobodyknown', 'manual', true)")

        report = self.run_pass(now=now + 7200)

        self.assertEqual(report["considered"], 1)
        self.assertEqual(self.state(self.proposal)[0], "review.identity_assignment")

    def waiting_for(self) -> str | None:
        with self.conn:
            row = self.conn.execute(
                "SELECT details->>'candidate_name' FROM automation_proposal_state"
                " WHERE proposal_id = %s", (self.proposal,)).fetchone()
        return row[0] if row else None

    def test_the_name_the_claim_waits_for_is_remembered(self):
        self.run_pass(now=time.time())
        self.assertEqual(self.waiting_for(), "Nobody Known")

    def test_another_name_does_not_wake_a_waiting_claim(self):
        """One new name in the catalog used to re-decide every waiting claim.

        A month of real claims showed this as the single largest source of repeated
        work: 3 684 evaluations of the same 787 claims, all waiting for names that
        had not arrived.
        """
        now = time.time()
        self.run_pass(now=now)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf:somebody-else', 'stashdb', 'somebody-else', 'Somebody Else')")
            self.conn.execute(
                "INSERT INTO performer_aliases (alias, canonical)"
                " VALUES ('Nobody Unrelated', 'Somebody Else')")
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved)"
                " VALUES ('perf:somebody-else', 'Nobody Unrelated', 'nobodyunrelated',"
                "         'manual', true)")

        report = self.run_pass(now=now + 7200)

        self.assertEqual(report["considered"], 0, "an unrelated name woke the claim")
        self.assertEqual(self.state(self.proposal)[0],
                         "defer.name_unknown_in_catalog")

    def test_a_name_spelled_differently_still_counts_as_the_same_name(self):
        """The comparison folds accents and punctuation exactly like the lookup does."""
        now = time.time()
        self.run_pass(now=now)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf:nobody-known', 'stashdb', 'nobody-known', 'NOBODY  known')")

        report = self.run_pass(now=now + 7200)

        self.assertEqual(report["considered"], 1)
        self.assertEqual(self.state(self.proposal)[0], "review.identity_assignment")

    def test_an_older_deferral_without_a_candidate_is_looked_at_once_more(self):
        """Rows written before candidates were recorded must still make progress."""
        now = time.time()
        self.run_pass(now=now)
        with self.conn:
            self.conn.execute(
                "UPDATE automation_proposal_state"
                " SET details = details - 'candidate_name' WHERE proposal_id = %s",
                (self.proposal,))
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf:somebody-else', 'stashdb', 'somebody-else', 'Somebody Else')")

        first = self.run_pass(now=now + 7200)
        self.assertEqual(first["considered"], 1, "an older deferral was left frozen")
        self.assertEqual(self.waiting_for(), "Nobody Known", "the candidate was not recorded")

        again = self.run_pass(now=now + 14400)
        self.assertEqual(again["considered"], 0)

    def test_a_changed_claim_is_reconsidered_even_with_no_new_name(self):
        now = time.time()
        self.run_pass(now=now)
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET payload = '{\"performer_name\": \"Somebody New\"}'::jsonb,"
                " evidence = '{\"provider\": \"stashdb\"}'::jsonb WHERE proposal_id = %s",
                (self.proposal,))

        report = self.run_pass(now=now + 7200)

        self.assertEqual(report["considered"], 1)
