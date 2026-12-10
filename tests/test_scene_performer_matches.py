"""Unit tests for the StashDB performer + duration scene strategy."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from sync import scene_scraper_performer_matches as matches


def _scene(scene_id, duration, performer_ids, title="Scene"):
    return {
        "id": scene_id, "title": title, "duration": duration,
        "studio": {"name": "Studio"},
        "performers": [{"performer": {"id": pid, "name": f"Actor {index}"}}
                        for index, pid in enumerate(performer_ids)],
        "tags": [{"name": "Tag"}], "images": [{"url": f"https://img/{scene_id}.jpg"}],
        "urls": [{"url": f"https://stashdb.org/scenes/{scene_id}"}],
    }


class NormalizePerformerIdsTests(unittest.TestCase):
    def test_strips_prefix_dedupes_and_skips_blanks(self):
        raw = ["stashdb:abc", "def", "", None, "stashdb:abc", "ghi"]
        self.assertEqual(matches._normalize_performer_ids(raw), ["abc", "def", "ghi"])
        self.assertEqual(matches._normalize_performer_ids("not-a-list"), [])
        self.assertEqual(matches._normalize_performer_ids('["stashdb:one"]'), ["one"])


class PerformerDurationLookupTests(unittest.TestCase):
    def _search(self, pages, performer_ids, duration):
        with patch.dict("os.environ", {"STASHDB_API_KEY": "key"}), \
             patch.object(matches, "_fetch_scenes_page", side_effect=pages):
            return matches.search_stashdb_scene_by_performers_and_duration(
                performer_ids, duration=duration)

    def test_unique_duration_and_cast_match_wins(self):
        scene = _scene("one", 719, ["abc", "def"])
        result = self._search([[scene]], ["stashdb:abc", "stashdb:def"], 720)
        self.assertIsNotNone(result)
        self.assertEqual(result.external_id, "one")
        self.assertEqual(result.source, matches.SOURCE)
        self.assertEqual(result.performers, ["Actor 0", "Actor 1"])
        self.assertEqual(result.studio, "Studio")

    def test_tie_between_scenes_refuses_to_pick(self):
        first = _scene("one", 719, ["abc"])
        second = _scene("two", 721, ["abc"])
        result = self._search([[first, second]], ["abc"], 720)
        self.assertIsNone(result)

    def test_scene_missing_a_performer_is_rejected(self):
        scene = _scene("one", 720, ["abc"])
        result = self._search([[scene]], ["abc", "def"], 720)
        self.assertIsNone(result)

    def test_duration_out_of_tolerance_is_rejected(self):
        scene = _scene("one", 900, ["abc"])
        result = self._search([[scene]], ["abc"], 720)
        self.assertIsNone(result)

    def test_pagination_stops_on_short_page_and_dedupes_ids(self):
        scene = _scene("one", 720, ["abc"])
        full_page = [_scene(f"other-{i}", 600 + i, ["abc"]) for i in range(matches.PAGE_SIZE)]
        result = self._search(
            [full_page, [scene, full_page[0]]], ["abc"], 720)
        self.assertIsNotNone(result)
        self.assertEqual(result.external_id, "one")

    def test_truncated_filmography_does_not_claim_a_unique_match(self):
        candidate = _scene("possible-match", 720, ["abc"])
        full_page = [_scene(f"other-{i}", 600 + i, ["abc"])
                     for i in range(matches.PAGE_SIZE)]
        pages = [[candidate, *full_page[1:]], *([full_page] * (matches.MAX_PAGES - 1))]
        result = self._search(pages, ["abc"], 720)
        self.assertIsNone(result)

    def test_match_on_a_later_page_inside_the_bound_is_accepted(self):
        target = _scene("late-match", 721, ["abc"])
        full_page = [_scene(f"other-{i}", 600 + i, ["abc"])
                     for i in range(matches.PAGE_SIZE)]
        pages = [full_page, full_page, full_page, [target], [_scene("tail", 611, ["abc"])]]
        result = self._search(pages, ["abc"], 720)
        self.assertIsNotNone(result)
        self.assertEqual(result.external_id, "late-match")

    def test_requires_token_ids_and_duration(self):
        self.assertIsNone(matches.search_stashdb_scene_by_performers_and_duration(
            ["abc"], duration=0))
        with patch.dict("os.environ", {"STASHDB_API_KEY": ""}):
            self.assertIsNone(matches.search_stashdb_scene_by_performers_and_duration(
                ["abc"], duration=720))
        with patch.dict("os.environ", {"STASHDB_API_KEY": "key"}):
            self.assertIsNone(matches.search_stashdb_scene_by_performers_and_duration(
                [], duration=720))


if __name__ == "__main__":
    unittest.main()
