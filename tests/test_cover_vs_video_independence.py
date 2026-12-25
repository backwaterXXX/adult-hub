"""Targeted tests for the cover-vs-video independence layer: synthetic data only.

Run: python3 -m unittest tests.test_cover_vs_video_independence
No database, no filesystem, no models: every input is a made-up measurement.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from tools import cover_vs_video_dry_run as driver
from tools.cover_vs_video_independence import (
    CAVEAT_REPEATED_BYTES,
    CAVEAT_SAMPLE_THINNER,
    OUTCOME_AGREEMENT,
    OUTCOME_CONTRADICTION,
    OUTCOME_NEGATIVE,
    REASON_COVER_DERIVED_FROM_FRAME,
    REASON_CROP_NOT_STORED,
    REASON_FRAME_AT_ZERO,
    REASON_FRAME_IN_GALLERY,
    REASON_FRAME_IS_COVER,
    REASON_FRAMES_NOT_RETAINED,
    REASON_IDENTITY_AMBIGUOUS,
    REASON_IDENTITY_INACTIVE,
    REASON_IDENTITY_LINKED,
    REASON_IDENTITY_MISSING,
    REASON_IDENTITY_UNRESOLVED,
    REASON_INTEGRITY_CONFLICT,
    REASON_LOOKALIKE_PAIR,
    REASON_MODEL_MISMATCH,
    REASON_MODEL_UNKNOWN,
    REASON_PROVENANCE_UNKNOWN,
    REASON_SINGLE_MOMENT,
    REASON_SUPPORT_UNBACKED,
    REASON_THRESHOLDS_MISSING,
    REASON_THRESHOLDS_MOVED,
    VERDICT_COMPARE,
    VERDICT_NO_BASE,
    VERDICT_NO_MATERIAL,
    VERDICT_NO_TIMING,
    VERDICT_NOT_COMPARABLE,
    VERDICT_NOT_INDEPENDENT,
    VERDICT_WITHDRAWN,
    CoverSide,
    FrameRecord,
    Thresholds,
    VideoSide,
    compare_film,
    distinct_moments,
    frame_moments,
    resolve_canonical,
)

MODEL = "yunet-sha256:aaaa;sface-sha256:bbbb;opencv:5.1.0;pipeline:v1"
COVER_REF = "0011223344aa"
ALIAS = "person-one"
OTHER = "person-two"
FRAME_A = "ab" * 32
FRAME_B = "cd" * 32
FRAME_C = "ef" * 32


def thresholds() -> Thresholds:
    return Thresholds(threshold=0.6, margin=0.2, minimum_support_frames=2,
                      minimum_frame_gap_seconds=1.0, declared=True, source="test")


def cover(source="external_studio_image", performer_id=ALIAS, **overrides):
    fields = {
        "video_id": "telegram:-100:1:1", "image_ref": COVER_REF, "artwork_source": source,
        "model_version": MODEL, "level": "candidate", "reason": "single_moment_support",
        "performer_id": performer_id, "score": 0.71, "margin": 0.25, "support": 1,
        "films_sharing_image": 1, "independent_evidence": 1, "is_evidence_owner": True,
        "in_lookalike_group": False,
        "canonical": resolve_canonical(performer_id, [ALIAS, OTHER], [ALIAS, OTHER]),
    }
    return CoverSide(**{**fields, **overrides})


def frames(*specs):
    return tuple(FrameRecord(timestamp_seconds=stamp, image_sha256=digest,
                            gallery_reference=leak) for stamp, digest, leak in specs)


def video(canonical_id=ALIAS, level="candidate", support=3, crops=True, **overrides):
    crop_rows = frames((12.0, FRAME_A, False), (45.0, FRAME_B, False)) if crops else ()
    performer_id = canonical_id if canonical_id else None
    fields = {
        "registered": True, "local_file": True, "frames_retained": bool(crops),
        "job_states": ("done",), "analyzed": True, "level": level, "reason": "unambiguous",
        "model_version": MODEL, "threshold": 0.6, "required_margin": 0.2,
        "performer_id": performer_id, "score": 0.68, "score_margin": 0.3, "support": support,
        "frames_in": 8, "faces_usable": 4, "frames": crop_rows,
        "canonical": resolve_canonical(performer_id, [ALIAS, OTHER], [ALIAS, OTHER])
        if performer_id else None,
        "cast_present": False,
    }
    return VideoSide(**{**fields, **overrides})


class MomentMath(unittest.TestCase):
    def test_gap_separates_only_stamps_far_enough_apart(self):
        self.assertEqual(distinct_moments([0.0, 0.5, 1.0, 3.0], 1.0), 3)
        self.assertEqual(distinct_moments([5.0, 5.2, 5.4], 1.0), 1)
        self.assertEqual(distinct_moments([5.0, 5.2], 0.0), 2)
        self.assertEqual(distinct_moments([], 1.0), 0)

    def test_duplicate_bytes_count_as_one_frame(self):
        distinct, separated, repeated = frame_moments(
            frames((10.0, FRAME_A, False), (60.0, FRAME_A, False)), 1.0)
        self.assertEqual((distinct, separated, repeated), (1, 1, True))


class Categories(unittest.TestCase):
    def test_unregistered_film_is_missing_material(self):
        verdict = compare_film(cover(), video(registered=False, analyzed=False), thresholds())
        self.assertEqual((verdict.category, verdict.comparable), (VERDICT_NO_MATERIAL, False))

    def test_nothing_measured_and_nothing_on_disk_is_missing_material(self):
        verdict = compare_film(cover(), video(analyzed=False, local_file=False,
                                             frames_retained=False, job_states=()), thresholds())
        self.assertEqual(verdict.category, VERDICT_NO_MATERIAL)

    def test_material_without_a_verdict_is_a_missing_base_not_a_conflict(self):
        never = compare_film(cover(), video(analyzed=False, level=None, support=None,
                                           frames=(), job_states=()), thresholds())
        self.assertEqual((never.category, never.reasons),
                         (VERDICT_NO_BASE, ("no_analysis_recorded",)))
        stalled = compare_film(cover(), video(analyzed=False, level=None, support=None,
                                             frames=(), job_states=("failed",)), thresholds())
        self.assertEqual(stalled.reasons, ("analysis_incomplete",))

    def test_decision_without_any_timing_is_separate_from_contradiction(self):
        verdict = compare_film(cover(), video(support=None), thresholds())
        self.assertEqual((verdict.category, verdict.reasons), (VERDICT_NO_TIMING,
                                                              ("no_frame_timestamp_recorded",)))

    def test_cast_locked_films_are_withdrawn_not_compared(self):
        verdict = compare_film(cover(), video(cast_present=True), thresholds())
        self.assertEqual((verdict.category, verdict.reasons),
                         (VERDICT_WITHDRAWN, ("film_already_has_cast",)))
        self.assertFalse(verdict.comparable)


class Independence(unittest.TestCase):
    def test_undocumented_cover_origin_is_not_independence(self):
        verdict = compare_film(cover(source="unknown"), video(), thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_INDEPENDENT)
        self.assertIn(REASON_PROVENANCE_UNKNOWN, verdict.reasons)
        self.assertFalse(verdict.independent)

    def test_frame_derived_cover_is_the_same_sample(self):
        for source in ("generated_frame", "scene_poster"):
            verdict = compare_film(cover(source=source), video(), thresholds())
            self.assertIn(REASON_COVER_DERIVED_FROM_FRAME, verdict.reasons, source)

    def test_a_frame_that_is_the_cover_proves_nothing_new(self):
        verdict = compare_film(cover(), video(frames=frames(
            (12.0, COVER_REF + "f" * 52, False), (45.0, FRAME_B, False))), thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_INDEPENDENT)
        self.assertIn(REASON_FRAME_IS_COVER, verdict.reasons)

    def test_a_frame_that_is_a_gallery_reference_is_a_leak(self):
        verdict = compare_film(cover(), video(frames=frames((12.0, FRAME_A, True),
                                                            (45.0, FRAME_B, False))),
                              thresholds())
        self.assertIn(REASON_FRAME_IN_GALLERY, verdict.reasons)

    def test_repeated_frame_bytes_never_become_two_moments(self):
        verdict = compare_film(cover(), video(support=2,
                                             frames=frames((10.0, FRAME_A, False),
                                                           (60.0, FRAME_A, False))),
                              thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_INDEPENDENT)
        self.assertIn(REASON_SINGLE_MOMENT, verdict.reasons)
        self.assertIn(CAVEAT_REPEATED_BYTES, verdict.reasons)

    def test_stamps_closer_than_the_gap_are_one_moment(self):
        verdict = compare_film(cover(), video(support=1,
                                             frames=frames((10.0, FRAME_A, False),
                                                           (10.4, FRAME_B, False))),
                              thresholds())
        self.assertIn(REASON_SINGLE_MOMENT, verdict.reasons)

    def test_recorded_single_moment_cannot_be_rescued(self):
        verdict = compare_film(cover(), video(support=1), thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_INDEPENDENT)
        self.assertIn(REASON_SINGLE_MOMENT, verdict.reasons)

    def test_support_needs_the_frame_counters_behind_it(self):
        verdict = compare_film(cover(), video(support=3, frames_in=2, faces_usable=2),
                              thresholds())
        self.assertIn(REASON_SUPPORT_UNBACKED, verdict.reasons)

    def test_a_missing_crop_denies_independence_whether_or_not_dirs_survive(self):
        gone = compare_film(cover(), video(frames=(), frames_retained=False), thresholds())
        self.assertIn(REASON_FRAMES_NOT_RETAINED, gone.reasons)
        self.assertIn("no_frame_timestamp_recorded", gone.reasons)
        not_stored = compare_film(cover(), video(frames=(), frames_retained=True), thresholds())
        self.assertIn(REASON_CROP_NOT_STORED, not_stored.reasons)

    def test_crops_thinner_than_the_recorded_support_are_a_caveat_not_a_rejection(self):
        verdict = compare_film(cover(), video(support=3, frames=frames((12.0, FRAME_A, False))),
                              thresholds())
        self.assertEqual(verdict.category, VERDICT_COMPARE)
        self.assertIn(CAVEAT_SAMPLE_THINNER, verdict.reasons)

    def test_zero_stamp_is_the_cover_sentinel(self):
        verdict = compare_film(cover(), video(frames=frames((0.0, FRAME_A, False),
                                                            (45.0, FRAME_B, False))),
                              thresholds())
        self.assertIn(REASON_FRAME_AT_ZERO, verdict.reasons)


class Comparability(unittest.TestCase):
    def test_model_version_has_to_be_the_same_measurement_space(self):
        verdict = compare_film(cover(), video(model_version="yunet-sha256:other"), thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_COMPARABLE)
        self.assertIn(REASON_MODEL_MISMATCH, verdict.reasons)
        self.assertTrue(verdict.independent)

    def test_undeclared_model_version_is_not_comparable(self):
        self.assertIn(REASON_MODEL_UNKNOWN,
                      compare_film(cover(), video(model_version="unknown"),
                                   thresholds()).reasons)

    def test_decision_thresholds_have_to_exist_and_match_current_ones(self):
        missing = compare_film(cover(), video(threshold=None), thresholds())
        self.assertIn(REASON_THRESHOLDS_MISSING, missing.reasons)
        moved = compare_film(cover(), video(threshold=0.5, required_margin=0.05), thresholds())
        self.assertIn(REASON_THRESHOLDS_MOVED, moved.reasons)

    def test_undocumented_operating_point_blocks_every_verdict(self):
        verdict = compare_film(cover(), video(), Thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_COMPARABLE)
        self.assertIn(REASON_THRESHOLDS_MISSING, verdict.reasons)

    def test_identity_that_is_not_one_canonical_row_blocks_the_verdict(self):
        cases = (
            ({"canonical_id": None}, REASON_IDENTITY_MISSING),
            ({"canonical": resolve_canonical("ghost", [ALIAS], [ALIAS])},
             REASON_IDENTITY_UNRESOLVED),
            ({"canonical": resolve_canonical("retired", [ALIAS], ["retired"])},
             REASON_IDENTITY_INACTIVE),
            ({"canonical": resolve_canonical(ALIAS, [ALIAS], [ALIAS],
                                            {ALIAS: [ALIAS, OTHER]})},
             REASON_IDENTITY_AMBIGUOUS),
        )
        for overrides, expected in cases:
            verdict = compare_film(cover(), video(**overrides), thresholds())
            self.assertEqual(verdict.category, VERDICT_NOT_COMPARABLE, overrides)
            self.assertIn(expected, verdict.reasons)

    def test_known_lookalike_pair_is_neither_agreement_nor_contradiction(self):
        verdict = compare_film(cover(), video(canonical_id=OTHER, lookalike_with_cover=True),
                              thresholds())
        self.assertEqual((verdict.category, verdict.outcome), (VERDICT_NOT_COMPARABLE, None))
        self.assertIn(REASON_LOOKALIKE_PAIR, verdict.reasons)

    def test_name_alias_linkage_between_two_rows_is_treated_as_ambiguity(self):
        verdict = compare_film(cover(), video(canonical_id=OTHER, alias_linked_to_cover=True),
                              thresholds())
        self.assertEqual(verdict.category, VERDICT_NOT_COMPARABLE)
        self.assertIn(REASON_IDENTITY_LINKED, verdict.reasons)

    def test_support_below_the_measured_moments_is_an_integrity_flag(self):
        verdict = compare_film(cover(), video(support=1, frames=frames(
            (10.0, FRAME_A, False), (90.0, FRAME_B, False))), thresholds())
        self.assertIn(REASON_INTEGRITY_CONFLICT, verdict.reasons)


class Outcomes(unittest.TestCase):
    def test_two_separated_independent_moments_naming_the_same_id_agree(self):
        verdict = compare_film(cover(), video(), thresholds())
        self.assertEqual((verdict.category, verdict.outcome), (VERDICT_COMPARE, OUTCOME_AGREEMENT))
        self.assertTrue(verdict.comparable and verdict.independent)
        self.assertEqual(verdict.moments, 3)

    def test_an_independent_result_naming_another_id_is_a_contradiction(self):
        verdict = compare_film(cover(), video(canonical_id=OTHER), thresholds())
        self.assertEqual(verdict.outcome, OUTCOME_CONTRADICTION)

    def test_a_clean_non_match_is_a_negative_divergence_not_a_contradiction(self):
        verdict = compare_film(cover(), video(level="no_result", reason="below_threshold",
                                             canonical_id=None, score=0.42, support=4),
                              thresholds())
        self.assertEqual((verdict.category, verdict.outcome), (VERDICT_COMPARE, OUTCOME_NEGATIVE))

    def test_auto_level_counts_as_an_agreement_when_ids_match(self):
        verdict = compare_film(cover(), video(level="auto", reason="unambiguous"), thresholds())
        self.assertEqual(verdict.outcome, OUTCOME_AGREEMENT)

    def test_verdicts_are_deterministic_and_never_invent_metrics(self):
        first = compare_film(cover(), video(), thresholds())
        second = compare_film(cover(), video(), thresholds())
        self.assertEqual(first, second)
        self.assertEqual((first.moments, first.separated_moments, first.support_recorded),
                         (3, 2, 3))
        self.assertIsNone(compare_film(cover(), video(support=None), thresholds()).moments)

    def test_comparable_implies_independent(self):
        for overrides in ({}, {"level": "no_result"}, {"canonical_id": OTHER}):
            self.assertTrue(compare_film(cover(), video(**overrides), thresholds()).independent)


class Resolver(unittest.TestCase):
    def test_states(self):
        self.assertEqual(resolve_canonical(None, [ALIAS], [ALIAS]).state, "missing")
        self.assertEqual(resolve_canonical(ALIAS, [ALIAS], [ALIAS]).state, "resolved")
        self.assertEqual(resolve_canonical(ALIAS, [], [ALIAS]).state, "inactive")
        self.assertEqual(resolve_canonical("absent", [ALIAS], [ALIAS]).state, "unqualified")
        self.assertEqual(resolve_canonical(ALIAS, [ALIAS], [ALIAS],
                                          {ALIAS: [ALIAS, OTHER]}).state, "ambiguous")
        self.assertEqual(resolve_canonical(ALIAS, [ALIAS], [ALIAS],
                                          {ALIAS: [ALIAS]}).state, "resolved")


class DriverHelpers(unittest.TestCase):
    def test_sql_list_refuses_anything_that_is_not_a_technical_id(self):
        self.assertEqual(driver.sql_list(["telegram:-1:2:3", "telegram:-1:2:3"]),
                         "ARRAY['telegram:-1:2:3']")
        self.assertIsNone(driver.sql_list([]))
        with self.assertRaises(ValueError):
            driver.sql_list(["harmless'); DROP TABLE videos; --"])

    def test_thresholds_need_a_source_and_agreement_is_recorded(self):
        artifact = driver.thresholds_from_artifact({"threshold": 0.6, "margin": 0.2,
                                                   "minimum_support_frames": 2,
                                                   "minimum_frame_gap_seconds": 1.0})
        live = {"threshold": 0.6, "margin": 0.2, "minimum_support_frames": 2,
                "minimum_frame_gap_seconds": 1.0, "source": "live-image-MatchSettings"}
        lowered = {**live, "minimum_support_frames": 1}
        agreed, how = driver.build_thresholds(artifact, live)
        self.assertTrue(agreed.usable)
        self.assertEqual(how, "live_and_artifact_agree")
        single, how = driver.build_thresholds(artifact, lowered)
        self.assertEqual((single.minimum_support_frames, how), (1, "single_source"))
        empty, how = driver.build_thresholds({}, {})
        self.assertFalse(empty.usable)
        self.assertEqual(how, "unavailable")

    def test_schema_field_parser_reads_the_documented_columns(self):
        schema = "| `video_id` | str | x |\n| `score` | float | y |\n| Field | Type |\n"
        self.assertEqual(driver.schema_fields(schema), {"video_id", "score"})

    def test_row_parsers_keep_nulls_as_none_and_numbers_as_numbers(self):
        decisions = driver.index_decisions([
            ["telegram:-1:2:3", "job-1", MODEL, "0.6", "0.2", "candidate",
             "single_moment_support", "", "", "", "1", "8", "4", "", "2026-12-25"]])
        record = decisions["telegram:-1:2:3"]
        self.assertEqual((record["threshold"], record["support"], record["performer_id"]),
                         (0.6, 1, None))
        evidence = driver.index_evidence([["telegram:-1:2:3", "job-1", "12.5", FRAME_A, "true"]])
        self.assertEqual(evidence["telegram:-1:2:3"][0].timestamp_seconds, 12.5)
        self.assertTrue(evidence["telegram:-1:2:3"][0].gallery_reference)
        jobs = driver.index_jobs([["telegram:-1:2:3", "job-1", "done", "queue", "queue",
                                  "/tmp/frames", MODEL]])
        self.assertEqual(jobs["telegram:-1:2:3"][0]["state"], "done")

    def built(self, cover_side=None, verdict_video=None):
        cover_side = cover_side or cover()
        video_side = verdict_video or video()
        return [{"row": {"video_id": "telegram:-1:2:3", "image_ref": COVER_REF,
                        "is_evidence_owner": True, "support": 1, "source": "unknown",
                        "level": "candidate"},
                "cover": cover_side, "video": video_side,
                "verdict": compare_film(cover_side, video_side, thresholds())}]

    def test_aggregate_counts_films_and_independent_units_separately(self):
        built = self.built() + self.built(verdict_video=video(canonical_id=OTHER))
        payload = driver.aggregate(built, self.proofs(), thresholds(), self.checks(),
                                  self.media(), {"job-1": True, "job-2": False})
        self.assertEqual(payload["films_input"], 2)
        self.assertEqual(payload["categories"], {"compared": 2})
        self.assertEqual(payload["outcomes"], {"independent_agreement": 1,
                                              "independent_contradiction": 1})
        self.assertEqual(payload["coverage"], {"films_comparable": 2, "films_total": 2,
                                              "ratio": 1.0, "zero": False})
        self.assertEqual(payload["frame_artifacts"], {"job_dirs_present": 1, "job_dirs_total": 2})
        self.assertEqual(payload["thresholds"]["minimum_support_frames"], 2)
        self.assertEqual(payload["zero_coverage_causes"], [])

    def test_zero_coverage_causes_quote_measured_facts(self):
        built = self.built(cover(source="unknown"),
                          video(analyzed=False, level=None, support=None, frames=(),
                                job_states=(), local_file=False, frames_retained=False))
        payload = driver.aggregate(built, self.proofs(), thresholds(), self.checks(),
                                  self.media(), {"job-1": False})
        causes = payload["zero_coverage_causes"]
        self.assertEqual(len(causes), 6)
        self.assertTrue(any("cohort definition" in text for text in causes))
        self.assertTrue(any("artwork_source=unknown" in text for text in causes))
        self.assertTrue(any("stored crops" in text for text in causes))
        self.assertEqual(payload["coverage"], {"films_comparable": 0, "films_total": 1,
                                              "ratio": 0.0, "zero": True})

    def test_crop_proof_counts_certifiable_separation(self):
        rows = [["telegram:-1:2:3", "job-1", "12.0", FRAME_A, "false"],
                ["telegram:-1:2:4", "job-2", "30.0", FRAME_B, "false"],
                ["telegram:-1:2:4", "job-2", "90.0", FRAME_C, "false"]]
        proof = driver.crop_coverage_proof(rows, 1.0)
        self.assertEqual((proof["videos_with_crops"], proof["crops_per_video_max"]), (2, 2))
        self.assertEqual(proof["videos_with_two_separated_crops"], 1)
        self.assertEqual(proof["required_frame_gap_seconds"], 1.0)
        # Stamps one third of a second apart are a single moment, never two.
        single = driver.crop_coverage_proof(rows[:1] + [
            ["telegram:-1:2:4", "job-2", "30.0", FRAME_B, "false"],
            ["telegram:-1:2:4", "job-2", "30.4", FRAME_C, "false"]], 1.0)
        self.assertEqual(single["videos_with_two_separated_crops"], 0)
        self.assertEqual(single["crops_per_video_max"], 2)
        self.assertIsNone(driver.crop_coverage_proof(rows, None)
                          ["videos_with_two_separated_crops"])

    def test_query_session_is_read_only_timed_out_and_rolled_back(self):
        seen = []

        def fake_run(command, input=None, **kwargs):
            seen.append((command, input))
            return SimpleNamespace(returncode=0, stdout="on\n", stderr="")

        with mock.patch.object(driver.subprocess, "run", fake_run):
            driver.psql_rows("SELECT 1", statement_timeout="5s", wall_timeout=10)
        command, session = seen[0]
        self.assertEqual(command[:3], ["docker", "exec", "-i"])
        self.assertTrue(session.startswith("BEGIN READ ONLY;"))
        self.assertTrue(session.rstrip().endswith("ROLLBACK;"))
        self.assertIn("SET LOCAL statement_timeout='5s';", session)
        self.assertIn("SET LOCAL lock_timeout='3s';", session)
        self.assertIn("SHOW transaction_read_only;", session)
        unconfirmed = SimpleNamespace(returncode=0, stdout="off\n1\n", stderr="")
        with mock.patch.object(driver.subprocess, "run",
                               lambda *a, **k: unconfirmed), self.assertRaises(RuntimeError):
            driver.psql_rows("SELECT 1", statement_timeout="5s", wall_timeout=10)

    def proofs(self):
        return {"evidence_rows": 90, "evidence_rows_without_decision": 0, "decision_rows": 303,
                "analysis_jobs": 239, "crops_recorded": 90, "videos_with_crops": 90,
                "crops_per_video_max": 1, "videos_with_two_separated_crops": 0,
                "required_frame_gap_seconds": 1.0}

    def checks(self):
        return {"live_drift": {"films_with_row": 1, "films_with_existing_decision": 0,
                              "films_with_existing_evidence": 0, "films_with_analysis_job": 0,
                              "films_with_cast": 0, "films_playable": 1},
                "frames_retained": 0, "threshold_agreement": "live_and_artifact_agree",
                "every_film_classified_once": True}

    def media(self):
        return {"local_video_files": 0, "media_dir_entries": 51183, "media_dir_present": True}

    def test_privacy_guard_blocks_unit_shapes(self):
        driver.assert_privacy({"categories": {"compared": 2}, "counts": [1, 2]})
        for payload in (
            {"note": "telegram:-1001234567890:12:3456789012345678901"},
            {"note": "cover 0011223344aa appeared"},
            {"note": "stashdb:11111111-2222"},
            {"note": "see /app/adult-hub/media/adult/x.jpg"},
            {"row": {"video_id": "telegram:-1:2:3"}},
        ):
            with self.assertRaises(RuntimeError):
                driver.assert_privacy(payload)


class Isolation(unittest.TestCase):
    def test_engine_module_touches_no_io(self):
        import tools.cover_vs_video_independence as engine
        source = Path(engine.__file__).read_text()
        for forbidden in ("import os", "import socket", "subprocess", "sql", "open(",
                         "requests", "numpy"):
            self.assertNotIn(forbidden, source, forbidden)

    def test_engine_imports_no_production_or_database_modules(self):
        import tools.cover_vs_video_independence as engine
        source = Path(engine.__file__).read_text()
        for forbidden in ("import common", "from common", "import numpy", "import psycopg",
                         "import sqlite3", "import pathlib"):
            self.assertNotIn(forbidden, source, forbidden)


if __name__ == "__main__":
    unittest.main()
