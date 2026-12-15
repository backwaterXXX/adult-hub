"""A merged name is written back in the spelling the merges settled on."""

from __future__ import annotations

import unittest

from common.performer_alias_names import canonical_name, canonical_names
from pg_helper import PgTestCase


class ChainTest(unittest.TestCase):
    MAPPING = {"adam cast": "Adam Caste", "bostanjock": "Boston Jock"}

    def test_a_name_without_a_mapping_is_returned_unchanged(self):
        self.assertEqual(canonical_name("Someone Else", self.MAPPING), "Someone Else")

    def test_a_mapped_name_becomes_its_canonical_spelling(self):
        self.assertEqual(canonical_name("Adam Cast", self.MAPPING), "Adam Caste")

    def test_a_chain_is_followed_to_the_end(self):
        mapping = {"a b": "B C", "b c": "C D"}
        self.assertEqual(canonical_name("A B", mapping), "C D")

    def test_a_loop_stops_instead_of_spinning(self):
        mapping = {"a b": "B C", "b c": "A B"}
        self.assertIn(canonical_name("A B", mapping), {"A B", "B C"})

    def test_names_are_collapsed_to_one_spelling_each(self):
        self.assertEqual(canonical_names(["Adam Cast", "Adam Caste"], self.MAPPING),
                         ["Adam Caste"])

    def test_an_empty_name_stays_empty(self):
        self.assertEqual(canonical_name("", self.MAPPING), "")


class ClaimResolutionTest(PgTestCase):
    def _catalog(self, performer_id: str, name: str) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s, 'stashdb', %s, %s, TRUE)",
            (performer_id, performer_id.split(":", 1)[-1], name))

    def test_a_claim_answers_with_the_canonical_spelling(self):
        from common.proposals import _catalog_names_for_claim

        with self.conn:
            self._catalog("stashdb:one", "Adam Cast")
            self.conn.execute(
                "INSERT INTO performer_aliases (alias, canonical) VALUES ('adam cast', 'Adam Caste')")

        name, answers = _catalog_names_for_claim(self.conn, None, "Adam Cast")
        self.assertEqual((name, answers), ("Adam Caste", 1))

    def test_two_spellings_merged_into_one_stop_being_ambiguous(self):
        from common.proposals import _catalog_names_for_claim

        with self.conn:
            self._catalog("stashdb:one", "Adam Cast")
            self._catalog("stashdb:two", "Adam Caste")
            self.conn.execute(
                "INSERT INTO performer_aliases (alias, canonical) VALUES ('adam cast', 'Adam Caste')")

        name, answers = _catalog_names_for_claim(self.conn, None, "Adam Cast")
        self.assertEqual((name, answers), ("Adam Caste", 1))

    def test_a_claim_with_no_catalogue_answer_is_reported(self):
        from common.proposals import _catalog_names_for_claim

        name, answers = _catalog_names_for_claim(self.conn, None, "Nobody Known")
        self.assertEqual((name, answers), (None, 0))


if __name__ == "__main__":
    unittest.main()
