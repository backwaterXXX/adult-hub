"""Pure no-DB unit and regression tests for Stage 5B SHADOW evaluation and timing."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from common.performer_gallery_matching import MatchSettings
from tests.test_measure_video_face_decisions import (
    FakeDetector,
    FakeFace,
    _gallery_fixture,
)
from tools.evaluate_face_pilot import (
    DEFAULT_MIN_MULTI_FACE,
    DEFAULT_MIN_OUT_OF_CATALOG,
    DEFAULT_MIN_POSITIVE_PREDICTIONS,
    DEFAULT_MIN_PRECISION,
    DEFAULT_MIN_SAMPLE,
    compare_deployments,
    evaluate_pilot,
    main as evaluate_main,
    wilson_ci_95,
)
from tools.measure_video_face_decisions import measure


def _make_passing_pilot_rows() -> list[dict]:
    """Build 300 unique verified films (synthetic) meeting all default Stage 5B gates."""
    rows: list[dict] = []
    # 150 standard TP
    for i in range(150):
        rows.append({
            "video_id": f"std-{i}",
            "expected_performer_id": "stashdb:alice",
            "predicted_performer_id": "stashdb:alice",
            "level": "auto",
            "cpu_seconds": 1.4,
            "wall_ms": 2800.0,
            "bytes_read": 4_000_000,
            "cast_mutated": False,
            "audit_verified": True,
        })
    # 50 multi_face TP
    for i in range(50):
        rows.append({
            "video_id": f"mf-{i}",
            "expected_performer_ids": ["stashdb:alice", "stashdb:bob"],
            "predicted_performer_id": "stashdb:bob",
            "level": "auto",
            "tags": ["multi_face"],
            "cpu_seconds": 1.8,
            "wall_ms": 3400.0,
            "bytes_read": 5_000_000,
            "cast_mutated": False,
            "audit_verified": True,
        })
    # 50 confirmed out_of_catalog TN
    for i in range(50):
        rows.append({
            "video_id": f"ooc-{i}",
            "expected_performer_id": None,
            "predicted_performer_id": None,
            "level": "no_result",
            "tags": ["out_of_catalog"],
            "cpu_seconds": 1.2,
            "wall_ms": 2400.0,
            "bytes_read": 3_000_000,
            "cast_mutated": False,
            "audit_verified": True,
        })
    # 50 low_quality FN
    for i in range(50):
        rows.append({
            "video_id": f"lq-{i}",
            "expected_performer_id": "stashdb:carol",
            "predicted_performer_id": None,
            "level": "no_result",
            "tags": ["low_quality"],
            "cpu_seconds": 1.0,
            "wall_ms": 2000.0,
            "bytes_read": 2_500_000,
            "cast_mutated": False,
            "audit_verified": True,
        })
    return rows


class EvaluateFacePilotTest(unittest.TestCase):
    def test_default_thresholds_match_strict_pilot_gates(self) -> None:
        self.assertEqual(DEFAULT_MIN_SAMPLE, 300)
        self.assertEqual(DEFAULT_MIN_POSITIVE_PREDICTIONS, 100)
        self.assertEqual(DEFAULT_MIN_PRECISION, 0.98)
        self.assertEqual(DEFAULT_MIN_OUT_OF_CATALOG, 50)
        self.assertEqual(DEFAULT_MIN_MULTI_FACE, 50)

    def test_recommends_suggestions_only_when_all_strict_gates_and_audit_pass(self) -> None:
        report = evaluate_pilot(_make_passing_pilot_rows())
        self.assertEqual(report["shadow_safety"]["status"], "verified_safe")
        self.assertTrue(report["shadow_safety"]["safe"])
        self.assertEqual(report["decision"], "recommend_suggestions")
        self.assertEqual(report["overall"]["sample_size"], 300)
        self.assertEqual(report["overall"]["positive_predictions"], 200)
        self.assertEqual(report["overall"]["precision"], 1.0)
        self.assertLess(report["overall"]["precision_ci95_low"], 1.0)
        self.assertEqual(report["overall"]["precision_ci95_high"], 1.0)
        self.assertEqual(report["overall"]["sensitivity"], 0.8)
        self.assertEqual(report["overall"]["coverage"], round(200 / 300, 4))
        self.assertEqual(report["slices"]["multi_face"]["true_positive"], 50)
        self.assertEqual(report["slices"]["out_of_catalog"]["true_negative"], 50)
        self.assertEqual(report["slices"]["low_quality"]["false_negative"], 50)

    def test_1_tp_and_19_fn_cannot_recommend_suggestions(self) -> None:
        rows = [{"video_id": "v0", "expected_performer_id": "p1", "predicted_performer_id": "p1",
                 "level": "auto", "cast_mutated": False, "audit_verified": True}]
        rows += [{"video_id": f"v{i}", "expected_performer_id": "p1", "predicted_performer_id": None,
                  "level": "no_result", "cast_mutated": False, "audit_verified": True} for i in range(1, 20)]
        report = evaluate_pilot(rows, min_sample=20, min_precision=0.90)
        self.assertNotEqual(report["decision"], "recommend_suggestions")
        self.assertEqual(report["decision"], "insufficient_sample")
        self.assertIn("positive_predictions_too_small:1<100", report["reasons"])

    def test_1_tp_and_299_fn_cannot_recommend_suggestions(self) -> None:
        rows = [{"video_id": "v0", "expected_performer_id": "p1", "predicted_performer_id": "p1",
                 "level": "auto", "cast_mutated": False, "audit_verified": True}]
        rows += [{"video_id": f"v{i}", "expected_performer_id": "p1", "predicted_performer_id": None,
                  "level": "no_result", "cast_mutated": False, "audit_verified": True} for i in range(1, 300)]
        report = evaluate_pilot(rows)
        self.assertEqual(report["decision"], "insufficient_sample")
        self.assertEqual(report["overall"]["positive_predictions"], 1)
        self.assertLess(report["overall"]["precision_ci95_low"], 0.25)

    def test_no_positive_predictions_blocks_recommendation(self) -> None:
        rows = [{"video_id": f"v{i}", "expected_performer_id": "p1", "predicted_performer_id": None,
                 "level": "no_result", "cast_mutated": False, "audit_verified": True} for i in range(300)]
        report = evaluate_pilot(rows)
        self.assertEqual(report["decision"], "insufficient_sample")
        self.assertIsNone(report["overall"]["precision"])

    def test_missing_cast_mutated_or_audit_is_unknown_and_blocks(self) -> None:
        rows = _make_passing_pilot_rows()
        del rows[0]["cast_mutated"]
        report = evaluate_pilot(rows)
        self.assertEqual(report["shadow_safety"]["status"], "unknown")
        self.assertFalse(report["shadow_safety"]["safe"])
        self.assertEqual(report["decision"], "insufficient_sample")

        rows2 = _make_passing_pilot_rows()
        for row in rows2:
            del row["audit_verified"]
        report2 = evaluate_pilot(rows2)
        self.assertEqual(report2["shadow_safety"]["status"], "unknown")
        self.assertEqual(report2["decision"], "insufficient_sample")

    def test_cast_mutated_violation_forces_keep_shadow(self) -> None:
        rows = _make_passing_pilot_rows()
        rows[0]["cast_mutated"] = True
        report = evaluate_pilot(rows)
        self.assertEqual(report["shadow_safety"]["status"], "violation")
        self.assertFalse(report["shadow_safety"]["safe"])
        self.assertEqual(report["decision"], "keep_shadow")

    def test_deduplicates_exact_rows_and_drops_conflicting_duplicate_labels(self) -> None:
        rows = [
            {"video_id": "dup1", "expected_performer_id": "p1", "predicted_performer_id": "p1",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
            {"video_id": "dup1", "expected_performer_id": "p1", "predicted_performer_id": "p1",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
            {"video_id": "conf1", "expected_performer_id": "p1", "predicted_performer_id": "p1",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
            {"video_id": "conf1", "expected_performer_id": "p2", "predicted_performer_id": "p1",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
        ]
        report = evaluate_pilot(rows)
        self.assertEqual(report["data_quality"]["duplicate_rows_dropped"], 1)
        self.assertEqual(report["data_quality"]["conflicting_duplicate_videos"], 1)
        self.assertEqual(report["data_quality"]["unique_rows"], 1)

    def test_distinguishes_unlabeled_from_confirmed_out_of_catalog_and_invalid(self) -> None:
        rows = [
            # Unlabeled (no expected_performer_id key) -> excluded from sample_size
            {"video_id": "u1", "predicted_performer_id": "p1", "level": "auto",
             "cast_mutated": False, "audit_verified": True},
            # Confirmed out of catalog -> FP
            {"video_id": "ooc1", "expected_performer_id": None, "predicted_performer_id": "p1",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
            # Invalid label (empty string) -> invalid_rows
            {"video_id": "bad1", "expected_performer_id": "  ", "predicted_performer_id": "p1",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
            # Wrong identity -> fp_wrong
            {"video_id": "w1", "expected_performer_id": "p1", "predicted_performer_id": "p2",
             "level": "auto", "cast_mutated": False, "audit_verified": True},
        ]
        report = evaluate_pilot(rows)
        self.assertEqual(report["overall"]["unlabeled_count"], 1)
        self.assertEqual(report["overall"]["out_of_catalog_false_assignments"], 1)
        self.assertEqual(report["overall"]["false_positive_wrong_identity"], 1)
        self.assertEqual(report["data_quality"]["invalid_rows"], 1)
        self.assertEqual(report["overall"]["sample_size"], 2)

    def test_wilson_ci_95_and_firebat_comparison_markers(self) -> None:
        low, high = wilson_ci_95(1, 1)
        self.assertLess(low, 0.25)
        self.assertEqual(high, 1.0)
        comp = compare_deployments(
            {"name": "local", "cpu_seconds_per_film": 2.8, "playback_p95_ms": 1150},
            {"name": "Firebat", "cpu_seconds_per_film": 0.2, "playback_p95_ms": 980},
        )
        self.assertEqual(comp["candidate_name"], "Firebat")
        self.assertEqual(comp["benchmark_type"], "synthetic_template")
        self.assertFalse(comp["same_sample_verified"])

    def test_cli_runs_with_firebat_compare_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            labels = Path(tmp) / "labels.jsonl"
            labels.write_text("\n".join(json.dumps(r) for r in _make_passing_pilot_rows()) + "\n", encoding="utf-8")
            compare = Path(tmp) / "compare.json"
            compare.write_text(json.dumps({
                "same_sample_verified": False,
                "baseline": {"name": "local", "cpu_seconds_per_film": 2.0},
                "candidate": {"name": "Firebat", "cpu_seconds_per_film": 0.3},
            }), encoding="utf-8")
            rc = evaluate_main(["--labels", str(labels), "--compare", str(compare)])
            self.assertEqual(rc, 0)

    def test_measure_reports_parent_and_child_cpu_and_bytes(self) -> None:
        # Match real telegram_phash default 2-tuple return (phash, bytes_read).
        def fake_fp_2tuple(video_id, duration, *, callback, frames_dir, width, max_bytes, max_frames, **extra):
            path = os.path.join(frames_dir, "frame_00.jpg")
            Path(path).write_bytes(b"face")
            callback([{"index": 0, "timestamp": 1.0, "path": path, "size_bytes": 4}])
            return None, 4096

        # Also ensure legacy 3-tuple return remains supported.
        def fake_fp_3tuple(video_id, duration, *, callback, frames_dir, width, max_bytes, max_frames, **extra):
            path = os.path.join(frames_dir, "frame_00.jpg")
            Path(path).write_bytes(b"face")
            callback([{"index": 0, "timestamp": 1.0, "path": path, "size_bytes": 4}])
            return None, 2048, b""

        detector = FakeDetector({b"face": [FakeFace((0, 0, 180, 180), 0.92, (1.0, 0.0))]})
        for fn, expected_bytes in ((fake_fp_2tuple, 4096), (fake_fp_3tuple, 2048)):
            reports = measure(
                _gallery_fixture(), ["telegram:1:2:3"],
                fingerprint=fn, detector=detector, settings=MatchSettings(),
                width=960, max_bytes=1024, max_frames=25,
            )
            self.assertNotIn("error", reports[0])
            self.assertEqual(reports[0]["bytes_read"], expected_bytes)
            self.assertIn("parent_cpu_seconds", reports[0])
            self.assertIn("child_cpu_seconds", reports[0])
            self.assertIn("total_cpu_seconds", reports[0])
            self.assertIn("wall_ms", reports[0])
            self.assertIn("cost_note", reports[0])

    def test_06d_violation_copy_wins_regardless_of_input_order(self) -> None:
        base = _make_passing_pilot_rows()
        bad = dict(base[0], cast_mutated=True)
        for idx in (0, len(base) // 2, len(base)):
            rows = list(base)
            rows.insert(idx, bad)
            report = evaluate_pilot(rows)
            self.assertEqual(report["shadow_safety"]["status"], "violation")
            self.assertFalse(report["shadow_safety"]["safe"])
            self.assertEqual(report["shadow_safety"]["cast_mutated_count"], 1)
            self.assertEqual(report["decision"], "keep_shadow")
            self.assertEqual(report["overall"]["sample_size"], 300)

    def test_06d_violation_in_dropped_or_missing_id_row_still_wins(self) -> None:
        rows = _make_passing_pilot_rows()
        rows.append({"cast_mutated": True})  # missing video_id & label
        report = evaluate_pilot(rows)
        self.assertEqual(report["shadow_safety"]["status"], "violation")
        self.assertEqual(report["decision"], "keep_shadow")

    def test_06d_invalid_flag_types_and_missing_audit_yield_unknown(self) -> None:
        for bad_flag in ("false", 0, 1, None, []):
            rows = _make_passing_pilot_rows()
            rows[10]["cast_mutated"] = bad_flag
            report = evaluate_pilot(rows)
            self.assertEqual(report["shadow_safety"]["status"], "unknown")
            self.assertEqual(report["decision"], "insufficient_sample")
        rows_bad_audit = _make_passing_pilot_rows()
        rows_bad_audit[5]["audit_verified"] = "yes"
        report2 = evaluate_pilot(rows_bad_audit)
        self.assertEqual(report2["shadow_safety"]["status"], "unknown")
        self.assertEqual(report2["decision"], "insufficient_sample")

    def test_06d_conflicting_predictions_for_same_video_block_recommendation(self) -> None:
        rows = _make_passing_pilot_rows()
        rows.append(dict(rows[0], predicted_performer_id="stashdb:other"))
        for idx in (0, len(rows) - 1):
            permuted = list(rows)
            permuted[0], permuted[idx] = permuted[idx], permuted[0]
            report = evaluate_pilot(permuted)
            self.assertEqual(report["data_quality"]["conflicting_prediction_videos"], 1)
            self.assertEqual(report["decision"], "keep_shadow")
            self.assertIn("conflicting_duplicate_videos:1", report["reasons"])

    def test_06d_exact_duplicate_does_not_inflate_sample(self) -> None:
        rows = _make_passing_pilot_rows()
        rows.append(dict(rows[0]))
        report = evaluate_pilot(rows)
        self.assertEqual(report["overall"]["sample_size"], 300)
        self.assertEqual(report["data_quality"]["duplicate_rows_dropped"], 1)
        self.assertEqual(report["shadow_safety"]["raw_rows_checked"], 301)

    def test_06d_explicit_row_audit_false_overrides_global_flag(self) -> None:
        rows = _make_passing_pilot_rows()
        rows[0]["audit_verified"] = False
        report = evaluate_pilot(rows, audit_verified=True)
        self.assertEqual(report["shadow_safety"]["status"], "unknown")
        self.assertFalse(report["shadow_safety"]["safe"])
        self.assertEqual(report["decision"], "insufficient_sample")

    def test_06d_conflicting_dual_label_keys_marked_invalid(self) -> None:
        rows = [
            {
                "video_id": "dual-bad",
                "expected_performer_id": "stashdb:alice",
                "expected_performer_ids": ["stashdb:bob"],
                "predicted_performer_id": "stashdb:alice",
                "level": "auto",
                "cast_mutated": False,
                "audit_verified": True,
            },
            {
                "video_id": "dual-ok",
                "expected_performer_id": "stashdb:alice",
                "expected_performer_ids": ["stashdb:alice"],
                "predicted_performer_id": "stashdb:alice",
                "level": "auto",
                "cast_mutated": False,
                "audit_verified": True,
            },
        ]
        report = evaluate_pilot(rows)
        self.assertEqual(report["data_quality"]["invalid_rows"], 1)
        self.assertEqual(report["overall"]["sample_size"], 1)


if __name__ == "__main__":
    unittest.main()
