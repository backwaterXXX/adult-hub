"""The rules are the automation: test their shape before their behaviour.

A rule without a stable id, a reason or a switch cannot be explained to the person
who has to trust it, and a rule that would assign a person to a film cannot exist
at all. These assertions are cheap and they are the ones a future change breaks
first.
"""

from __future__ import annotations

import unittest

from common import automation


class RuleRegistryTest(unittest.TestCase):
    def test_every_rule_has_a_stable_id_and_an_explanation(self):
        ids = [rule.rule_id for rule in automation.RULES]
        self.assertEqual(len(ids), len(set(ids)))
        for rule in automation.RULES:
            self.assertRegex(rule.rule_id, r"^[a-z_]+\.[a-z_]+$")
            self.assertIn(rule.decision, automation.DECISIONS)
            self.assertTrue(rule.title.strip())
            self.assertIn(".", rule.reason, "the reason must be a sentence, not a label")
            self.assertGreaterEqual(rule.version, 1)

    def test_the_rule_id_prefix_matches_the_decision_it_takes(self):
        # The id is what the panel groups by, so it must not claim one class and
        # decide another. The recovery-style id is the documented exception.
        for rule in automation.RULES:
            if rule.rule_id.startswith("recovery."):
                continue
            prefix = rule.rule_id.split(".", 1)[0]
            self.assertEqual(prefix, rule.decision, f"{rule.rule_id} decides {rule.decision}")

    def test_no_rule_assigns_a_person_to_a_film_on_an_inference(self):
        # Identity is a human decision, whatever the evidence says: an ``auto_apply``
        # rule cannot exist for a kind the proposal registry marks human_only, with one
        # documented exception - a credit the provider itself published for the exact
        # scene, which has to ship switched off. Its behaviour is pinned in
        # tests/test_scene_credit_cast.py.
        exceptions = {"auto_apply.confirmed_scene_credit"}
        for rule in automation.RULES:
            if rule.decision != automation.DECISION_AUTO_APPLY:
                continue
            if rule.rule_id in exceptions:
                self.assertFalse(rule.default_enabled,
                                 f"{rule.rule_id} must not be on by default")
                continue
            for kind in ("cast", "performer_name", "alias"):
                self.assertNotIn(kind, rule.rule_id,
                                 f"{rule.rule_id} would apply a {kind} claim automatically")

    def test_an_unknown_rule_id_is_an_error_not_a_default(self):
        with self.assertRaises(ValueError):
            automation.rule("does.not_exist")

    def test_the_catalog_entry_carries_the_switch_and_the_reason(self):
        entries = automation.rule_catalog()
        self.assertEqual(len(entries), len(automation.RULES))
        for entry in entries:
            self.assertIn("enabled" if "enabled" in entry else "default_enabled", entry)
            self.assertIn("reason", entry)


if __name__ == "__main__":
    unittest.main()
