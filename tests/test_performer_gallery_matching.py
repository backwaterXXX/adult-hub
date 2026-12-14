"""Unit tests for the performer decision layer (no database, no models)."""

from __future__ import annotations

import math
import unittest

from common.performer_gallery_matching import (
    AUTO,
    CANDIDATE,
    NO_RESULT,
    FrameObservation,
    MatchSettings,
    decide,
    score_frames,
)


def unit(*values: float) -> tuple[float, ...]:
    norm = math.sqrt(sum(value * value for value in values))
    return tuple(value / norm for value in values)


GALLERIES = {"alice": unit(1.0, 0.0), "bob": unit(0.0, 1.0)}
SPREAD = {"one": unit(1.0, 0.0), "two": unit(-0.5, 0.866), "three": unit(-0.5, -0.866)}


def frame(timestamp: float, vector: tuple[float, ...], *, box: int = 128,
          detector: float = 0.9) -> FrameObservation:
    return FrameObservation(timestamp=timestamp, embedding=vector,
                            detector_score=detector, box_min_side=box)


class MatchSettingsValidationTest(unittest.TestCase):
    def test_defaults_follow_protocol(self) -> None:
        settings = MatchSettings()
        self.assertEqual(settings.threshold, 0.60)
        self.assertEqual(settings.margin, 0.10)
        self.assertEqual(settings.minimum_support_frames, 2)
        self.assertEqual(settings.ambiguity_ratio, 0.9)

    def test_rejects_out_of_range_threshold(self) -> None:
        for threshold in (0.0, -0.1, 1.01):
            with self.assertRaises(ValueError):
                MatchSettings(threshold=threshold)

    def test_rejects_bad_support_and_margin(self) -> None:
        with self.assertRaises(ValueError):
            MatchSettings(minimum_support_frames=0)
        with self.assertRaises(ValueError):
            MatchSettings(margin=-0.01)
        with self.assertRaises(ValueError):
            MatchSettings(minimum_frame_gap_seconds=-1.0)
        with self.assertRaises(ValueError):
            MatchSettings(minimum_face_side=-1)
        for ratio in (0.0, -0.1, 1.01):
            with self.assertRaises(ValueError):
                MatchSettings(ambiguity_ratio=ratio)


class ScoreFramesTest(unittest.TestCase):
    def test_ranks_best_gallery_first(self) -> None:
        scored = score_frames([frame(0.0, unit(1.0, 0.0))], GALLERIES, MatchSettings())
        self.assertEqual(len(scored), 1)
        self.assertEqual(scored[0]["performer_id"], "alice")
        self.assertAlmostEqual(scored[0]["score"], 1.0, places=5)
        self.assertGreater(scored[0]["margin"], 0.0)

    def test_drops_tiny_faces(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0), box=32)]
        self.assertEqual(score_frames(frames, GALLERIES, MatchSettings()), [])

    def test_keeps_small_faces_when_floor_disabled(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0), box=32)]
        scored = score_frames(frames, GALLERIES, MatchSettings(minimum_face_side=0))
        self.assertEqual(len(scored), 1)

    def test_skips_unusable_embeddings(self) -> None:
        frames = [
            frame(0.0, (0.0, 0.0)),
            frame(1.0, (float("nan"), 1.0)),
            frame(2.0, unit(0.0, 1.0)),
        ]
        scored = score_frames(frames, GALLERIES, MatchSettings())
        self.assertEqual([entry["performer_id"] for entry in scored], ["bob"])

    def test_skips_mismatched_dimensions(self) -> None:
        self.assertEqual(score_frames([frame(0.0, unit(1.0, 0.0, 0.0))], GALLERIES,
                                      MatchSettings()), [])

    def test_returns_nothing_without_galleries(self) -> None:
        self.assertEqual(score_frames([frame(0.0, unit(1.0, 0.0))], {}, MatchSettings()), [])

    def test_returns_nothing_for_degenerate_gallery(self) -> None:
        self.assertEqual(score_frames([frame(0.0, unit(1.0, 0.0))], {"alice": (0.0, 0.0)},
                                      MatchSettings()), [])

    def test_ignores_gallery_scale(self) -> None:
        scaled = {"alice": (10.0, 0.0), "bob": (0.0, 0.5)}
        scored = score_frames([frame(0.0, unit(1.0, 0.0))], scaled, MatchSettings())
        self.assertEqual(scored[0]["performer_id"], "alice")
        self.assertAlmostEqual(scored[0]["score"], 1.0, places=5)


class DecideTest(unittest.TestCase):
    def test_auto_needs_several_moments(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0)), frame(2.0, unit(1.0, 0.0))]
        result = decide(frames, GALLERIES)
        self.assertEqual(result["level"], AUTO)
        self.assertEqual(result["performer_id"], "alice")
        self.assertEqual(result["reason"], "unambiguous")
        self.assertEqual(result["support"], 2)

    def test_close_frames_count_as_one_moment(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0)), frame(0.4, unit(1.0, 0.0))]
        result = decide(frames, GALLERIES)
        self.assertEqual(result["level"], CANDIDATE)
        self.assertEqual(result["reason"], "single_moment_support")
        self.assertEqual(result["support"], 1)

    def test_single_frame_is_only_a_candidate(self) -> None:
        result = decide([frame(0.0, unit(1.0, 0.0))], GALLERIES)
        self.assertEqual(result["level"], CANDIDATE)
        self.assertEqual(result["reason"], "single_moment_support")

    def test_below_threshold_gives_no_result(self) -> None:
        weak = unit(0.5, 0.866)
        result = decide([frame(0.0, weak), frame(3.0, weak)], SPREAD)
        self.assertEqual(result["level"], NO_RESULT)
        self.assertEqual(result["reason"], "below_threshold")
        self.assertIsNone(result["performer_id"])
        self.assertIn(result["closest_performer_id"], {"one", "two"})

    def test_no_faces_gives_no_result(self) -> None:
        result = decide([], GALLERIES)
        self.assertEqual(result["level"], NO_RESULT)
        self.assertEqual(result["reason"], "no_usable_face")

    def test_margin_too_small_downgrades_to_candidate(self) -> None:
        galleries = {"alice": unit(1.0, 0.0, 0.0), "twin": unit(0.9, 0.3, 0.0)}
        frames = [frame(0.0, unit(1.0, 0.0, 0.0)), frame(2.0, unit(0.6, 0.0, 0.8))]
        result = decide(frames, galleries)
        self.assertEqual(result["level"], CANDIDATE)
        self.assertEqual(result["reason"], "margin_too_small")
        self.assertEqual(result["performer_id"], "alice")
        self.assertEqual(result["runner_up_performer_id"], "twin")
        self.assertLess(result["margin"], 0.10)

    def test_conflicting_performers_give_no_result(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0)), frame(2.0, unit(0.0, 1.0))]
        result = decide(frames, GALLERIES)
        self.assertEqual(result["level"], NO_RESULT)
        self.assertEqual(result["reason"], "conflicting_performers")

    def test_excluded_lookalike_gives_no_result(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0)), frame(2.0, unit(1.0, 0.0))]
        result = decide(frames, GALLERIES, excluded_performers={"alice"})
        self.assertEqual(result["level"], NO_RESULT)
        self.assertEqual(result["reason"], "lookalike_group")
        self.assertEqual(result["performer_id"], "alice")

    def test_tiny_faces_alone_give_no_result(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0), box=20), frame(2.0, unit(1.0, 0.0), box=20)]
        self.assertEqual(decide(frames, GALLERIES)["reason"], "no_usable_face")

    def test_settings_can_be_relaxed(self) -> None:
        settings = MatchSettings(minimum_support_frames=1, margin=0.0, threshold=0.3)
        result = decide([frame(0.0, unit(1.0, 1.0))], GALLERIES, settings=settings)
        self.assertEqual(result["level"], AUTO)

    def test_result_is_rounded_and_stable(self) -> None:
        frames = [frame(0.0, unit(1.0, 0.0)), frame(5.0, unit(1.0, 0.0))]
        result = decide(frames, GALLERIES)
        self.assertEqual(result["score"], 1.0)
        self.assertEqual(result["frames_considered"], 2)
        self.assertIsInstance(result["margin"], float)


if __name__ == "__main__":
    unittest.main()
