"""What needs a person, and what is only a suggestion.

The owner's rule for a month without the panel: a missing name must never become a
task. These tests hold the classifier to that: a cast suggestion is optional and
counts nothing in "needs attention", a blocked write or a failed pass is a problem,
and a claim waiting for the world to change is neither.

The tests read real rows, because the difference between the classes is a difference
between SQL predicates; a fake cursor would happily return whatever the code expects.
"""

from __future__ import annotations

import json
import unittest

from common import automation_attention as attention
from common.proposals import upsert_proposal
from pg_helper import PgTestCase


class Fixture(PgTestCase):
    def video(self, video_id: str = "test:v1", title: str = "Film One") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title) VALUES (%s, 'test', %s)",
                (video_id, title))

    def proposal(self, video_id: str = "test:v1", kind: str = "cast",
                 name: str = "Jane Doe") -> str:
        self.video(video_id)
        with self.conn:
            created = upsert_proposal(
                self.conn, kind=kind, source="phash", video_id=video_id,
                payload={"performer_name": name}, evidence={}, claim={"performer": name})
        return created["proposal_id"]

    def claim(self, proposal_id: str, rule_id: str, decision: str,
              *, age_hours: float = 1.0, details: dict | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO automation_proposal_state"
                " (proposal_id, rule_id, decision, evaluated_hash, evaluated_at, details)"
                " VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP - make_interval(secs => %s), %s)",
                (proposal_id, rule_id, decision, "hash", float(age_hours) * 3600,
                 json.dumps(details or {})))

    def decision(self, rule_id: str, outcome: str, *, video_id: str = "test:v1",
                 proposal_id: str | None = None, age_hours: float = 1.0,
                 decision: str = "auto_apply") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO automation_decisions"
                " (proposal_id, video_id, kind, rule_id, decision, outcome, reason, actor, at)"
                " VALUES (%s, %s, 'cast', %s, %s, %s, 'test', 'automation',"
                " CURRENT_TIMESTAMP - make_interval(secs => %s))",
                (proposal_id, video_id, rule_id, decision, outcome,
                 float(age_hours) * 3600))

    def journal(self, merge_id: str, *, undone: bool = False,
                complete: bool | None = None) -> None:
        report = None if complete is None else json.dumps({"complete": complete})
        with self.conn:
            if undone:
                self.conn.execute(
                    "INSERT INTO performer_merge_journal"
                    " (merge_id, alias, canonical, payload, undone_at, undo_report)"
                    " VALUES (%s, 'jane doe', 'Jane Doe', '{}', CURRENT_TIMESTAMP, %s)",
                    (merge_id, report))
                return
            self.conn.execute(
                "INSERT INTO performer_merge_journal"
                " (merge_id, alias, canonical, payload, undo_report)"
                " VALUES (%s, 'jane doe', 'Jane Doe', '{}', %s)",
                (merge_id, report))


class Classes(Fixture):
    def test_a_cast_suggestion_is_optional_and_never_a_task(self):
        first = self.proposal("test:v1")
        second = self.proposal("test:v2")
        self.claim(first, "review.identity_assignment", "review", age_hours=30)
        self.claim(second, "review.identity_assignment", "review", age_hours=5)

        report = attention.report(self.conn)
        assert report["required"]["total"] == 0
        assert report["required"]["groups"] == []
        assert report["required"]["needs_attention"] is False
        assert report["optional"]["total"] == 2
        group = report["optional"]["groups"][0]
        assert group["key"] == "review.identity_assignment"
        assert group["kind"] == attention.OPTIONAL
        assert group["title"], "a suggestion still has to say what it is"
        assert "missing from the library" in group["reason"]
        # A suggestion carries the advice a reader needs to act on it at all.
        assert group["next_step"]
        assert group["sample_proposal_id"] in {first, second}

    def test_a_hand_written_value_is_a_problem(self):
        blocked = self.proposal("test:v1")
        self.claim(blocked, "review.manual_override", "review")

        report = attention.report(self.conn)
        assert report["required"]["total"] == 1
        group = report["required"]["groups"][0]
        assert group["key"] == "conflict:review.manual_override"
        assert group["kind"] == attention.REQUIRED
        assert group["rule_ids"], "a problem must name the rule it came from"
        assert group["reason"] and group["next_step"]

    def test_a_cast_conflict_is_a_suggestion_when_the_film_kept_its_cast(self):
        """The merge completed and the film carries names: the extra ones can wait."""
        conflict = self.proposal("test:v2")
        self.claim(conflict, "review.cast_conflict", "review")
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = %s::jsonb WHERE id = 'test:v2'",
                (json.dumps(["Jane Doe"]),))

        report = attention.report(self.conn)
        assert report["required"]["total"] == 0, report["required"]["groups"]
        assert report["optional"]["total"] == 1
        assert report["optional"]["groups"][0]["key"] == "review.cast_conflict"

    def test_a_cast_conflict_that_would_lose_a_cast_is_a_problem(self):
        """No cast left on the film: the withheld names are the only record of it."""
        conflict = self.proposal("test:v3")
        self.claim(conflict, "review.cast_conflict", "review")

        report = attention.report(self.conn)
        assert report["optional"]["total"] == 0, "a film with no cast was only suggested"
        assert report["required"]["total"] == 1
        group = report["required"]["groups"][0]
        assert group["key"] == "conflict:review.cast_conflict"
        assert "no cast" in group["title"]
        assert group["rule_ids"] == ["review.cast_conflict"], "the filter must still work"

    def test_waiting_for_the_world_is_counted_and_not_shown(self):
        first = self.proposal("test:v1")
        second = self.proposal("test:v2")
        self.claim(first, "defer.source_unavailable", "defer", age_hours=100)
        self.claim(second, "defer.name_unknown_in_catalog", "defer")
        # A write the automation finished is neither a problem nor a suggestion.
        third = self.proposal("test:v3")
        self.claim(third, "auto_apply.already_satisfied", "auto_apply")

        report = attention.report(self.conn)
        assert report["waiting"]["total"] == 2
        assert report["required"]["total"] == 0
        assert report["optional"]["total"] == 0

    def test_a_blocked_write_becomes_a_problem_only_after_a_day(self):
        fresh = self.proposal("test:v1")
        old = self.proposal("test:v2")
        self.claim(fresh, "defer.stale_audit", "defer", age_hours=2)
        self.claim(old, "defer.stale_audit", "defer", age_hours=30)

        report = attention.report(self.conn)
        assert report["required"]["total"] == 1, "only the stale one is stuck"
        assert report["required"]["groups"][0]["key"] == "blocked:defer.stale_audit"
        assert report["required"]["groups"][0]["films"] == 1
        assert report["waiting"]["total"] == 2, "both are still waiting for a refresh"

    def test_a_failed_pass_is_a_problem_with_its_film(self):
        self.video("test:v1")
        self.decision("auto_apply.published_metadata", "failed", video_id="test:v1")
        self.decision("auto_apply.published_metadata", "failed", video_id="test:v1")

        report = attention.report(self.conn)
        assert report["required"]["total"] == 2
        group = report["required"]["groups"][0]
        assert group["key"] == "failed:auto_apply.published_metadata"
        assert group["films"] == 1
        assert group["sample_video_id"] == "test:v1"

    def test_a_closed_or_reverted_pass_is_not_a_problem(self):
        self.video("test:v1")
        self.decision("auto_apply.published_metadata", "closed")
        self.decision("auto_apply.formatting_only", "applied")
        assert attention.report(self.conn)["required"]["total"] == 0

    def test_an_undone_merge_is_not_a_problem_and_a_stuck_one_is(self):
        self.journal("m1", undone=True, complete=True)
        self.journal("m2", complete=True)
        assert attention.report(self.conn)["required"]["total"] == 0

        # An undo that stopped part-way leaves the merge reading as reversed while
        # the catalogue still has it merged; only that state is a problem.
        self.journal("m3", complete=False)
        report = attention.report(self.conn)
        assert report["required"]["total"] == 1
        group = report["required"]["groups"][0]
        assert group["key"] == "undo:unfinished"
        assert group["count"] == 1

    def test_an_unresolved_failure_older_than_seven_days_stays_visible(self):
        pid = self.proposal("test:v1")
        self.conn.execute(
            "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id, rule_version, decision, outcome, reason, changed, actor, at)"
            " VALUES (%s, 'test:v1', 'metadata', 'auto_apply.published_metadata', 1, 'auto_apply', 'failed', 'err', false, 'automation', now() - interval '10 days')",
            (pid,),
        )
        self.conn.commit()
        report = attention.report(self.conn, hours=168)
        assert report["required"]["total"] == 1
        assert report["required"]["groups"][0]["key"] == "failed:auto_apply.published_metadata"

    def test_a_resolved_failure_disappears_from_required_but_stays_in_history(self):
        pid = self.proposal("test:v1")
        self.conn.execute(
            "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id, rule_version, decision, outcome, reason, changed, actor, at)"
            " VALUES (%s, 'test:v1', 'metadata', 'auto_apply.published_metadata', 1, 'auto_apply', 'failed', 'err', false, 'automation', now() - interval '2 hours')",
            (pid,),
        )
        self.conn.execute(
            "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id, rule_version, decision, outcome, reason, changed, actor, at)"
            " VALUES (%s, 'test:v1', 'metadata', 'auto_apply.published_metadata', 1, 'auto_apply', 'applied', 'ok', true, 'automation', now() - interval '1 hour')",
            (pid,),
        )
        self.conn.commit()
        assert attention.report(self.conn)["required"]["total"] == 0
        cnt = self.conn.execute("SELECT count(*) FROM automation_decisions WHERE proposal_id = %s", (pid,)).fetchone()[0]
        assert cnt == 2

    def test_unseen_proposals_are_counted_separately_from_optional_suggestions(self):
        self.proposal("test:v1")
        self.proposal("test:v2")
        reviewed = self.proposal("test:v3")
        self.claim(reviewed, "review.identity_assignment", "review")
        report = attention.report(self.conn)
        assert report["unseen"]["total"] == 2
        assert report["optional"]["total"] == 1

        self.journal("m3", complete=False)
        report = attention.report(self.conn)
        assert report["required"]["total"] == 1
        group = report["required"]["groups"][0]
        assert group["key"] == "undo:unfinished"
        assert group["films"] == 1, "one performer name, not one film"
        assert "undo_performer_merge" in group["next_step"]

    def test_an_unknown_review_rule_is_listed_as_a_problem(self):
        proposal = self.proposal("test:v1")
        self.claim(proposal, "review.something_new", "review")

        report = attention.report(self.conn)
        self.assertEqual(report["required"]["total"], 1)
        group = report["required"]["groups"][0]
        self.assertEqual(group["key"], "unknown:review.something_new")
        self.assertEqual(group["kind"], attention.REQUIRED)
        self.assertEqual(group["rule_ids"], ["review.something_new"])

    def test_an_unknown_rule_is_a_problem_never_a_suggestion(self):
        assert attention.classify("review.something_new") == attention.REQUIRED
        assert attention.classify(None, decision="review") == attention.REQUIRED
        assert attention.classify(None) == attention.WAITING
        # Every rule the engine ships is classified, or the table has drifted.
        from common import automation

        for rule in automation.RULES:
            rule_id = getattr(rule, "rule_id", None) or rule["rule_id"]
            assert rule_id in attention.RULE_CLASS, rule_id

    def test_the_same_rows_read_as_two_answers(self):
        """The panel's old keys and the classifier agree, so neither can drift."""
        from common import automation

        first = self.proposal("test:v1")
        self.claim(first, "review.identity_assignment", "review")
        self.decision("review.identity_assignment", "queued_for_review",
                      proposal_id=first, decision="review")
        second = self.proposal("test:v2")
        self.claim(second, "review.cast_conflict", "review")
        self.decision("review.cast_conflict", "queued_for_review",
                      proposal_id=second, decision="review")

        legacy = automation.attention_digest(self.conn, hours=168, limit=20)
        report = attention.report(self.conn, hours=168, limit=20)
        legacy_rules = {item["rule_id"] for item in legacy["items"]}
        classified_rules = {rule for group in report["optional"]["groups"] + report["required"]["groups"]
                            for rule in group["rule_ids"]}
        assert legacy_rules == classified_rules
        assert sum(item["decisions"] for item in legacy["items"]) == (
            report["required"]["total"] + report["optional"]["total"])


if __name__ == "__main__":
    unittest.main()
