"""The duplicate report separates one person stored twice from a shared name."""

from __future__ import annotations

import unittest

from tools.audit_performer_duplicates import _section, _suggested_owner


def _group(name: str, *, words: int, profiles: int = 2, videos: int = 0,
           galleries: int = 0, ids: list[str] | None = None) -> dict:
    return {"name": name, "words": words, "profiles": profiles,
            "library_videos": videos, "profiles_with_gallery": galleries,
            "sources": ["stashdb"], "ids": ids or ["stashdb:a", "stashdb:b"]}


class SectionTest(unittest.TestCase):
    def test_one_word_credits_are_counted_apart_from_full_names(self):
        # 31 profiles named "Josh" are 31 people; "Rico Vega" twice can be one.
        section = _section([_group("josh", words=1, profiles=31, videos=18),
                            _group("ricovega", words=2, videos=16)], limit=5)

        self.assertEqual(section["groups"], 2)
        self.assertEqual(section["single_word_groups"], 1)
        self.assertEqual(section["multi_word_groups"], 1)
        self.assertEqual(section["multi_word_profiles"], 2)
        self.assertEqual(section["multi_word_groups_with_library_credits"], 1)

    def test_two_galleries_in_one_group_are_reported_because_they_split_a_person(self):
        section = _section([_group("ricovega", words=2, galleries=2),
                            _group("coltonfox", words=2, galleries=1)], limit=5)

        self.assertEqual(section["groups_where_two_profiles_own_a_gallery"], 1)

    def test_the_worst_groups_lead_with_the_most_library_credits(self):
        section = _section([_group("quiet", words=2, videos=1),
                            _group("busy", words=2, videos=40)], limit=1)

        self.assertEqual([group["name"] for group in section["worst"]], ["busy"])


class SuggestedOwnerTest(unittest.TestCase):
    def test_the_profile_that_already_owns_a_gallery_is_kept(self):
        group = _group("ricovega", words=2, ids=["stashdb:a", "stashdb:b"])
        profiles = {"stashdb:a": {"gallery": "no_vector", "reference_images": 9},
                    "stashdb:b": {"gallery": "ready", "reference_images": 1}}

        self.assertEqual(_suggested_owner(group, profiles), "stashdb:b")

    def test_without_a_gallery_the_richest_reference_set_is_kept(self):
        group = _group("ricovega", words=2, ids=["stashdb:a", "stashdb:b"])
        profiles = {"stashdb:a": {"gallery": "missing", "reference_images": 9},
                    "stashdb:b": {"gallery": "missing", "reference_images": 1}}

        self.assertEqual(_suggested_owner(group, profiles), "stashdb:a")


if __name__ == "__main__":
    unittest.main()
