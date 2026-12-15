"""Which approved aliases may be switched off because they copy another name."""

from __future__ import annotations

import unittest

from tools.clean_foreign_catalog_aliases import name_words, select_aliases


def _row(alias: str, holder: str, owner: str, words: int | None = None) -> dict:
    return {"alias_id": 1, "alias": alias, "normalized": alias.replace(" ", "").lower(),
            "owner_name": owner, "holder_id": "stashdb:holder",
            "holder_name": holder, "origin": "stashdb",
            "words": name_words(owner) if words is None else words}


class NameWordsTest(unittest.TestCase):
    def test_a_full_name_has_two_words(self):
        self.assertEqual(name_words("Tyler Saint"), 2)
        self.assertEqual(name_words("Bam Bam"), 2)

    def test_an_initial_is_not_a_word(self):
        # "Leo N" is one stage name, not a first and last name.
        self.assertEqual(name_words("Leo N"), 1)
        self.assertEqual(name_words("Cory"), 1)

    def test_an_empty_name_has_no_words(self):
        self.assertEqual(name_words(""), 0)
        self.assertEqual(name_words(None), 0)


class SelectAliasesTest(unittest.TestCase):
    def test_a_full_name_held_by_a_different_person_is_cleaned(self):
        rows = [_row("Eli Hunter", holder="Eli Taylor", owner="Eli Hunter")]

        self.assertEqual([row["alias"] for row in select_aliases(rows)],
                         ["Eli Hunter"])

    def test_a_one_word_name_is_only_reported(self):
        # "Devonte" on "Devontea Swaanng" may be the same person stored twice.
        rows = [_row("Devonte", holder="Devontea Swaanng", owner="Devonte")]

        self.assertEqual(select_aliases(rows), [])
        self.assertEqual(len(select_aliases(rows, min_words=1)), 1)

    def test_the_spelling_of_the_alias_does_not_matter(self):
        # fansdb writes the alias as one token; the name it copies has two words.
        rows = [_row("tylersaint", holder="Ace Banner", owner="Tyler Saint")]

        self.assertEqual(len(select_aliases(rows)), 1)


if __name__ == "__main__":
    unittest.main()
