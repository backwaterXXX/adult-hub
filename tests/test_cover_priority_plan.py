"""Targeted tests for the cover priority planner, on synthetic data only.

Nothing here touches a database, a production filesystem, or the network. The facts a
real run gathers from production are replaced by literal dicts, so the tests state what
the planner decides rather than what the environment happened to hold.

Written against the standard library so the suite runs with ``python3 -m unittest``;
the repository has no pytest in reach and this task forbids installing one.
"""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from tools import cover_priority_plan as plan


def record(video_id, *, band="480_959", reason="single_moment_support", score=0.72,
           owner=True, sharing=1, image_ref=None):
    return {
        "video_id": video_id,
        "image_ref": image_ref or f"img{video_id[-1:]}0000",
        "band": band,
        "reason": reason,
        "score": score,
        "margin": 0.25,
        "performer_id": f"stashdb:{video_id}",
        "source": "unknown",
        "films_sharing_image": sharing,
        "is_evidence_owner": owner,
        "scan_support": 1,
    }


def facts(**overrides):
    base = {
        "has_cast": False, "has_decision": False, "artwork_row": True, "in_band": True,
        "provider_telegram": True, "duration": 640, "playable_state": "yes",
        "availability": "available", "gallery_ready": True, "lookalike_excluded": False,
        "fingerprint_complete": False, "analysis_row": False, "stored_moments": 0,
        "artwork": {"exists": True, "sha_matches": True, "ref_matches": True},
        "phash_job": {}, "frames_probe": {"probed": True, "frame_files": 0, "distinct_moments": 0},
    }
    base.update(overrides)
    return base


CLEAN = facts()


class BucketsTest(unittest.TestCase):
    def test_unreadable_frame_root_never_counts_as_frames(self):
        """A pHash row says a fingerprint exists; it never says a frame exists."""
        bucket, reason, notes = plan.classify(facts(
            stored_moments=0, frames_probe={"probed": False, "frame_files": 0,
                                           "distinct_moments": 0, "error": "unreadable"}))
        self.assertEqual((bucket, reason), ("acquire", ""))
        self.assertEqual(notes, [])

    def test_two_stored_moments_make_the_film_locally_verifiable(self):
        bucket, _reason, _notes = plan.classify(facts(stored_moments=2))
        self.assertEqual(bucket, "local")

    def test_two_frames_on_disk_also_count_as_local(self):
        bucket, _reason, _notes = plan.classify(facts(
            frames_probe={"probed": True, "present": True, "frame_files": 9, "distinct_moments": 9}))
        self.assertEqual(bucket, "local")

    def test_one_moment_is_never_enough_for_the_local_bucket(self):
        bucket, _reason, _notes = plan.classify(facts(
            frames_probe={"probed": True, "frame_files": 1, "distinct_moments": 1}))
        self.assertEqual(bucket, "acquire")

    def test_every_production_filter_blocks_with_its_own_name(self):
        cases = [
            ({"has_cast": True}, "cast_present"),
            ({"has_decision": True}, "decision_present"),
            ({"artwork_row": False}, "artwork_row_missing"),
            ({"in_band": False}, "artwork_below_band"),
            ({"artwork": {"exists": False}}, "artwork_file_missing"),
            ({"artwork": {"exists": True, "sha_matches": False, "ref_matches": True}},
             "artwork_sha_drift"),
            ({"artwork": {"exists": True, "sha_matches": True, "ref_matches": False}},
             "artwork_ref_mismatch"),
            ({"gallery_ready": False}, "gallery_not_ready"),
            ({"lookalike_excluded": True}, "lookalike_excluded"),
            ({"provider_telegram": False, "duration": 640}, "not_fetchable"),
            ({"provider_telegram": True, "duration": 0}, "not_fetchable"),
            ({"playable_state": "no"}, "marked_unavailable"),
            ({"availability": "unavailable"}, "marked_unavailable"),
            ({"fingerprint_complete": True}, "fingerprint_complete"),
            ({"phash_job": {"foreign_active": True, "state": "", "attempts": 0}},
             "foreign_job_active"),
            ({"phash_job": {"foreign_active": False, "state": "failed",
                            "attempts": plan.MAX_JOB_ATTEMPTS}}, "attempts_exhausted"),
        ]
        for override, expected in cases:
            with self.subTest(reason=expected):
                self.assertIn(expected, plan.BLOCKS)
                merged = {**CLEAN, **override}
                bucket, reason, _notes = plan.classify(merged)
                self.assertEqual((bucket, reason), ("blocked", expected))

    def test_a_failed_attempt_below_the_budget_still_queues_but_says_so(self):
        bucket, reason, notes = plan.classify(facts(
            phash_job={"foreign_active": False, "state": "failed", "attempts": 1}))
        self.assertEqual((bucket, reason), ("acquire", ""))
        self.assertEqual(notes, ["extraction_failed"])

    def test_unconfirmed_playability_is_a_note_and_never_a_block(self):
        """playable IS NULL and status 'unknown' mean nobody looked, not that it is broken."""
        for override in ({"playable_state": "unknown"}, {"availability": "unknown"},
                         {"availability": "transient_error"}, {"availability": "unchecked"}):
            with self.subTest(**override):
                bucket, reason, notes = plan.classify({**CLEAN, **override})
                self.assertEqual((bucket, reason), ("acquire", ""))
                self.assertIn("playability_unconfirmed", notes)

    def test_a_finished_foreign_phash_row_is_a_note_because_the_slot_is_taken_over(self):
        bucket, _reason, notes = plan.classify(facts(phash_job={"foreign_done": True}))
        self.assertEqual(bucket, "acquire")
        self.assertIn("foreign_phash_row_done", notes)

    def test_an_analysis_row_without_frames_is_recorded_as_such(self):
        _bucket, _reason, notes = plan.classify(facts(analysis_row=True))
        self.assertEqual(notes, ["analysis_row_without_frames"])


class OrderingTest(unittest.TestCase):
    def test_tiers_separate_band_from_margin_and_margin_from_score(self):
        self.assertEqual(plan.tier_for(record("a", band="ge_960"), []), "P1")
        self.assertEqual(plan.tier_for(record("b", score=0.80), []), "P2")
        self.assertEqual(plan.tier_for(record("c", score=0.61), []), "P3")
        self.assertEqual(plan.tier_for(record("d", reason="margin_too_small", score=0.91), []), "P4")

    def test_ranking_is_stable_under_input_order_and_puts_owners_first(self):
        records = {
            "telegram:1:1": record("telegram:1:1", image_ref="aaaaaaaaaaaa"),
            "telegram:1:2": record("telegram:1:2", owner=False, sharing=2, image_ref="aaaaaaaaaaaa"),
            "telegram:1:3": record("telegram:1:3", band="ge_960", image_ref="bbbbbbbbbbbb"),
        }
        forward = plan.build_plan(records, dict.fromkeys(records, CLEAN))
        reversed_records = dict(reversed(list(records.items())))
        backward = plan.build_plan(reversed_records, dict.fromkeys(records, CLEAN))
        self.assertEqual([e["video_id"] for e in backward["acquire"]],
                         [e["video_id"] for e in forward["acquire"]])
        packed = plan.pack_buckets(forward)
        self.assertEqual([e["video_id"] for e in packed],
                         ["telegram:1:3", "telegram:1:1", "telegram:1:2"])
        self.assertTrue(packed[1]["is_evidence_owner"])
        self.assertFalse(packed[2]["is_evidence_owner"])

    def test_batch_and_day_ceilings_are_exact_at_the_boundaries(self):
        self.assertEqual(plan.packed_batches(0), (1, 1, 1))
        self.assertEqual(plan.packed_batches(19), (1, 1, 20))
        self.assertEqual(plan.packed_batches(20), (1, 2, 1))
        self.assertEqual(plan.packed_batches(299), (1, 15, 20))
        self.assertEqual(plan.packed_batches(300), (2, 16, 1))

    def test_guard_never_exceeds_the_daily_ceiling_and_never_goes_below_one(self):
        records = {f"telegram:1:{index}": record(f"telegram:1:{index}") for index in range(50)}
        buckets = plan.build_plan(records, dict.fromkeys(records, CLEAN))
        packed = plan.pack_buckets(buckets)
        self.assertEqual(plan.apply_guard(packed, 10_000), plan.DAILY_LIMIT)
        self.assertEqual(packed[0]["guarded_day"], 1)
        self.assertEqual(plan.apply_guard(packed, 0), 1)
        self.assertEqual(packed[-1]["guarded_day"], len(packed))
        self.assertEqual(plan.apply_guard(packed, 7), 7)
        self.assertEqual(packed[6]["guarded_day"], 1)
        self.assertEqual(packed[7]["guarded_day"], 2)

    def test_schedule_reports_both_the_ceilings_and_the_guard(self):
        packed = [{"rank": index + 1} for index in range(45)]
        shape = plan.plan_shape(packed, 20)
        self.assertEqual(shape["guarded_days"], 3)
        self.assertEqual(shape["guarded_batches"], 3)
        self.assertEqual(shape["ceiling_days"], 1)
        self.assertEqual(shape["ceiling_batches"], 3)


class EstimateTest(unittest.TestCase):
    def test_transfer_estimate_scales_linearly_and_keeps_headroom(self):
        packed = [{"rank": index + 1} for index in range(301)]
        cost = plan.estimate(packed, 8_187_065_100)
        self.assertEqual(cost["total_bytes"]["avg"], 301 * plan.TRANSFER_AVG)
        self.assertEqual(cost["headroom"], plan.DAILY_TRANSFER_BUDGET - 8_187_065_100)
        self.assertEqual(cost["budget_daily_films"], cost["headroom"] // plan.TRANSFER_P90)
        self.assertAlmostEqual(cost["wall_seconds"]["p50"],
                               301 * (plan.JOB_SECONDS_P50 + plan.FRAME_ANALYSIS_SECONDS))

    def test_a_reserve_above_the_budget_leaves_no_films_rather_than_a_negative_count(self):
        cost = plan.estimate([{"rank": 1}], plan.DAILY_TRANSFER_BUDGET + 1)
        self.assertEqual(cost["budget_daily_films"], 0)


class OutputTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="cp2512-test-"))
        self.addCleanup(lambda: os.removedirs(self.work) if not any(self.work.iterdir()) else None)

    def _plan(self, count=25):
        records = {f"telegram:1:{index}": record(f"telegram:1:{index}", score=0.60 + index / 100)
                   for index in range(count)}
        buckets = plan.build_plan(records, dict.fromkeys(records, CLEAN))
        packed = plan.pack_buckets(buckets)
        per_day = plan.apply_guard(packed, plan.DAILY_LIMIT)
        summary = plan.aggregate(buckets, packed, plan.estimate(packed, 1),
                                 plan.plan_shape(packed, per_day))
        return buckets, packed, summary

    def test_private_output_is_hashed_private_and_reproducible(self):
        buckets, packed, summary = self._plan()
        out = self.work / "private"
        first = plan.write_private(out, buckets, packed, summary,
                                   {"scan": "sface-covers-2512", "determinism_sha256": "x"})
        modes = {path.name: stat.S_IMODE(path.stat().st_mode) for path in out.iterdir()}
        self.assertEqual(modes["plan.jsonl"], 0o600)
        self.assertEqual(modes["aggregate.json"], 0o600)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        rows = [json.loads(line) for line in (out / "plan.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[0]["rank"], 1)
        self.assertTrue(rows[0]["film_ref"].startswith("f-"))
        self.assertIn("notes", rows[0])
        for row in rows:
            self.assertNotIn("video_id", row)
            self.assertNotIn("performer_id", row)
        self.assertEqual(first["plan_sha256"], sha256(
            (out / "plan.jsonl").read_bytes()).hexdigest())
        second = plan.write_private(out, buckets, packed, summary,
                                    {"scan": "sface-covers-2512", "determinism_sha256": "x"})
        self.assertEqual(first["plan_sha256"], second["plan_sha256"])

    def test_readiness_gate_refuses_an_unverified_input(self):
        stale = self.work / "stale"
        stale.mkdir()
        (stale / "READY").write_text(json.dumps({"status": "running", "schema": "SCHEMA.md"}))
        with self.assertRaises(SystemExit):
            plan.check_readiness(stale)
        (stale / "READY").write_text(json.dumps({"status": "verified", "schema": "MISSING.md"}))
        with self.assertRaises(SystemExit):
            plan.check_readiness(stale)

    def test_blocked_films_are_never_numbered_into_the_queue(self):
        records = {"telegram:1:1": record("telegram:1:1"), "telegram:1:2": record("telegram:1:2")}
        buckets = plan.build_plan(records, {"telegram:1:1": CLEAN,
                                           "telegram:1:2": facts(has_cast=True)})
        packed = plan.pack_buckets(buckets)
        self.assertEqual([e["video_id"] for e in packed], ["telegram:1:1"])
        summary = plan.aggregate(buckets, packed, plan.estimate(packed, 1),
                                 plan.plan_shape(packed, 20))
        self.assertEqual(summary["notes"], {})
        self.assertEqual(summary["buckets"], {"local": 0, "acquire": 1, "blocked": 1})
        self.assertEqual(summary["blocked_reasons"], {"cast_present": 1})
        self.assertEqual(summary["candidates"], 2)

    def test_committed_code_carries_no_unit_identifiers(self):
        """The plan's identifiers are hashed, so the source must not embed any real ones."""
        for module in (plan,):
            text = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotIn("telegram:-100", text)
            self.assertNotIn("/media/adult/", text)


class ReadModelTest(unittest.TestCase):
    def test_film_records_keep_only_candidate_rows(self):
        rows = [
            {"video_id": "v1", "level": "candidate", "image_ref": "a" * 12, "band": "ge_960",
             "reason": "single_moment_support", "score": 0.7, "margin": 0.3, "support": 1,
             "performer_id": "stashdb:1", "films_sharing_image": 1, "is_evidence_owner": True},
            {"video_id": "v2", "level": "no_result", "image_ref": "b" * 12, "band": "480_959",
             "reason": "below_threshold", "score": 0.4, "margin": None, "support": 1,
             "performer_id": None, "films_sharing_image": 1, "is_evidence_owner": True},
        ]
        records = plan.film_records(rows)
        self.assertEqual(list(records), ["v1"])
        self.assertEqual(records["v1"]["band"], "ge_960")


if __name__ == "__main__":
    unittest.main(verbosity=2)
