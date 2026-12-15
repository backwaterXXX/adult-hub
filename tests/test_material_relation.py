"""Naming the relation, and what may follow it.

The classifier is the answer to "is this the same material?", and the answer
decides whether metadata may travel between two catalog rows. Every branch here is
a real case from the catalog: a second copy of one scene, a remaster with a
different runtime, a clip cut out of a feature, a compilation, and two films that
merely look alike.
"""

from __future__ import annotations

import unittest

from common import material_relation as relation
from common.material_relation import FRAGMENT, IDENTICAL, COMPILATION, EDITION, SIMILAR, UNRELATED


def film(**overrides):
    base = {"id": "a", "duration": 1800.0, "title": "Scene One", "source_text": "",
            "source_filename": "", "scene_match_source": "stashdb:phash",
            "scene_match_external_id": "scene-1", "phash": None}
    base.update(overrides)
    return base


class ClassifyTest(unittest.TestCase):
    def test_the_same_scene_at_the_same_runtime_is_identical(self):
        verdict = relation.classify(film(), film(id="b", phash="0000000000000001"))
        self.assertEqual(verdict["relation"], IDENTICAL)
        self.assertEqual(verdict["reason"], "same_scene_same_runtime")

    def test_the_same_scene_at_a_different_runtime_is_an_edition(self):
        verdict = relation.classify(film(), film(id="b", duration=2400.0))
        self.assertEqual(verdict["relation"], EDITION)
        self.assertIn("runtime", verdict["reason"])

    def test_the_same_scene_at_a_much_shorter_runtime_is_a_fragment(self):
        verdict = relation.classify(film(), film(id="b", duration=300.0))
        self.assertEqual(verdict["relation"], FRAGMENT)

    def test_a_confirmed_visual_match_at_the_same_runtime_is_identical(self):
        verdict = relation.classify(
            film(scene_match_source=None, scene_match_external_id=None),
            film(id="b", scene_match_source=None, scene_match_external_id=None),
            visual_confirmed=True)
        self.assertEqual(verdict["relation"], IDENTICAL)
        self.assertEqual(verdict["reason"], "visual_sequence_confirmed")

    def test_a_very_close_fingerprint_at_the_same_runtime_is_identical(self):
        verdict = relation.classify(
            film(scene_match_source=None, scene_match_external_id=None, phash="0000000000000000"),
            film(id="b", scene_match_source=None, scene_match_external_id=None,
                 phash="0000000000000001"))
        self.assertEqual(verdict["relation"], IDENTICAL)
        self.assertEqual(verdict["reason"], "phash_identical")

    def test_a_compilation_names_itself_and_is_longer(self):
        verdict = relation.classify(
            film(scene_match_source=None, scene_match_external_id=None, duration=3600.0,
                 title="Best of Vol. 2 compilation"),
            film(id="b", scene_match_source=None, scene_match_external_id=None,
                 duration=1800.0))
        self.assertEqual(verdict["relation"], COMPILATION)

    def test_a_near_fingerprint_is_only_similar(self):
        verdict = relation.classify(
            film(scene_match_source=None, scene_match_external_id=None,
                 phash="0000000000000000", duration=1800.0),
            film(id="b", scene_match_source=None, scene_match_external_id=None,
                 phash="00000000000003ff", duration=1800.0))
        self.assertEqual(verdict["relation"], SIMILAR)

    def test_two_different_scenes_at_one_provider_are_similar_not_identical(self):
        verdict = relation.classify(film(), film(id="b", scene_match_external_id="scene-2"))
        self.assertEqual(verdict["relation"], SIMILAR)
        self.assertEqual(verdict["reason"], "same_provider_different_scene")

    def test_nothing_in_common_is_unrelated(self):
        verdict = relation.classify(
            film(scene_match_source=None, scene_match_external_id=None),
            film(id="b", scene_match_source=None, scene_match_external_id=None,
                 duration=1200.0, title="Something Else"))
        self.assertEqual(verdict["relation"], UNRELATED)


class InheritanceTest(unittest.TestCase):
    def test_metadata_follows_only_proven_identical_material(self):
        self.assertTrue(relation.may_inherit(IDENTICAL))
        for verdict in (EDITION, FRAGMENT, COMPILATION, SIMILAR, UNRELATED):
            self.assertFalse(relation.may_inherit(verdict), verdict)

    def test_a_cast_never_follows_any_relation(self):
        for verdict in relation.RELATIONS:
            self.assertFalse(relation.may_inherit(verdict, "performers"), verdict)

    def test_published_material_fields_are_the_ones_that_may_follow(self):
        for field in ("title", "studio", "release_date", "description"):
            self.assertTrue(relation.may_inherit(IDENTICAL, field), field)
        self.assertFalse(relation.may_inherit(IDENTICAL, "performers"))
        self.assertFalse(relation.may_inherit(IDENTICAL, "unknown_field"))


if __name__ == "__main__":
    unittest.main()
