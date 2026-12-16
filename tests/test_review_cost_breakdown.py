"""The cost breakdown counts claims, not evaluations.

The point of the tool is the difference between "the engine reached a conclusion" and
"something new arrived". These tests pin that difference on a handful of rows, so a
month's numbers can be compared without re-reading SQL by eye.
"""

from __future__ import annotations

import json
import unittest

from common.proposals import upsert_proposal
from pg_helper import PgTestCase
from tools import review_cost_breakdown as breakdown


class Breakdown(PgTestCase):
    def setUp(self):
        super().setUp()
        self.proposals: dict[str, str] = {}

    def proposal(self, video_id: str) -> str:
        """One claim per film, reused when the same claim is decided again."""
        if video_id in self.proposals:
            return self.proposals[video_id]
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title) VALUES (%s, 'test', %s)"
                " ON CONFLICT (id) DO NOTHING", (video_id, f"Film {video_id}"))
            created = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id=video_id,
                payload={"performer_name": "Jane Doe"}, evidence={},
                claim={"performer": "Jane Doe"})
        self.proposals[video_id] = created["proposal_id"]
        return created["proposal_id"]

    def decision(self, rule_id: str, video_id: str,
                 decision: str = "review", outcome: str = "queued_for_review",
                 days_ago: float = 1.0, changed: bool = False) -> None:
        proposal_id = self.proposal(video_id)
        with self.conn:
            self.conn.execute(
                "INSERT INTO automation_decisions"
                " (proposal_id, video_id, kind, rule_id, decision, outcome, reason,"
                "  changed, actor, at)"
                " VALUES (%s, %s, 'cast', %s, %s, %s, 'test', %s, 'automation',"
                "  CURRENT_TIMESTAMP - make_interval(secs => %s))",
                (proposal_id, video_id, rule_id, decision, outcome, changed,
                 float(days_ago) * 86400))

    def test_the_same_claim_looked_at_twice_is_one_claim(self):
        self.decision("review.identity_assignment", "v1", days_ago=3)
        self.decision("review.identity_assignment", "v1", days_ago=1)
        self.decision("review.identity_assignment", "v2")

        result = breakdown.breakdown(self.conn)
        assert result["totals"]["decisions"] == 3
        assert result["totals"]["claims"] == 2
        assert result["totals"]["reevaluations"] == 1
        rule = result["rules"][0]
        assert rule["rule_id"] == "review.identity_assignment"
        assert rule["class"] == "optional"
        assert rule["decisions"] == 3 and rule["claims"] == 2
        assert result["first_look"]["optional"] == 2

    def test_a_problem_and_a_waiting_claim_are_counted_apart(self):
        self.decision("review.manual_override", "v1")
        self.decision("review.cast_conflict", "v2")
        self.decision("defer.source_unavailable", "v3",
                      decision="defer", outcome="deferred")
        self.decision("auto_apply.already_satisfied", "v4",
                      decision="auto_apply", outcome="closed")

        result = breakdown.breakdown(self.conn)
        assert result["by_class"]["required"]["claims"] == 2, "manual override and a lost cast"
        assert result["by_class"]["optional"]["claims"] == 0
        assert result["by_class"]["waiting"]["claims"] == 2
        assert result["first_look"] == {"required": 2, "optional": 0, "waiting": 2}

    def test_a_cast_conflict_on_a_film_that_kept_its_cast_is_a_suggestion(self):
        """The guard is per claim, so the split here follows the panel, not the table."""
        self.decision("review.cast_conflict", "v1")
        with self.conn:
            self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = 'v1'",
                              (json.dumps(["Jane Doe"]),))

        result = breakdown.breakdown(self.conn)
        assert result["by_class"]["required"]["claims"] == 0
        assert result["by_class"]["optional"]["claims"] == 1
        assert result["guarded_cast_conflicts"] == {"decisions": 0, "claims": 0}
        assert result["first_look"]["optional"] == 1
        assert result["per_day"]["new_optional"]["total"] == 1

    def test_new_work_is_counted_on_the_day_it_first_appeared(self):
        self.decision("review.manual_override", "v1", days_ago=10)
        self.decision("review.manual_override", "v1", days_ago=2)
        self.decision("review.identity_assignment", "v2", days_ago=2)

        result = breakdown.breakdown(self.conn)
        per_day = result["per_day"]["new_claims"]
        assert len(per_day) == 2, per_day
        assert sum(day["required"] for day in per_day) == 1, "one problem, not two"
        assert sum(day["optional"] for day in per_day) == 1
        assert result["per_day"]["new_required"]["median"] == 0.5

    def test_the_panel_shows_rules_not_claims(self):
        self.decision("review.identity_assignment", "v1")
        self.decision("review.identity_assignment", "v2")
        self.decision("review.cast_conflict", "v3")

        result = breakdown.breakdown(self.conn)
        today = result["per_day"]["ui"][0]
        assert today["rows"] == 2, "two rows a person reads"
        assert today["claims"] == 3

    def test_a_simulation_summary_is_attached_without_changing_the_counts(self):
        self.decision("review.identity_assignment", "v1")
        sim = {"label": "rc", "passes_per_day": 96, "empty_pass_ms_median": 27.0,
               "totals": {"passes": 2880},
               "days": [{"day": 1, "review_open": 12, "oldest_open_days": 4.5}]}

        result = breakdown.breakdown(self.conn, sim=sim)
        assert result["totals"]["decisions"] == 1
        assert result["simulation"]["label"] == "rc"
        assert result["simulation"]["review_open_last"] == 12
        assert result["simulation"]["oldest_open_days_last"] == 4.5

    def test_an_empty_catalog_reports_zeroes_instead_of_failing(self):
        result = breakdown.breakdown(self.conn)
        assert result["totals"]["decisions"] == 0
        assert result["totals"]["reevaluation_share"] == 0.0
        assert result["per_day"]["new_required"]["days"] == 0
        assert result["per_day"]["ui"] == []


if __name__ == "__main__":
    unittest.main()
