#!/usr/bin/env python3
"""Evaluate a Stage 5B SHADOW face-recognition pilot and optional Firebat comparison.

Usage:
    python3 tools/evaluate_face_pilot.py --labels sample.jsonl
    python3 tools/evaluate_face_pilot.py --labels sample.jsonl --compare profiles.json

Evaluation unit: **unique ``video_id``** for effectiveness metrics.
Safety unit: **ALL raw input rows** BEFORE deduplication or label filtering, so
input ordering never hides a ``cast_mutated=True`` violation or missing audit.

No evaluation result enables automatic cast writes: SHADOW remains active.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

SLICE_TAGS = ("out_of_catalog", "multi_face", "low_quality")
SUGGESTION_LEVELS = {"auto", "candidate"}
WILSON_Z_95 = 1.959963984540054

DEFAULT_MIN_SAMPLE = 300
DEFAULT_MIN_POSITIVE_PREDICTIONS = 100
DEFAULT_MIN_PRECISION = 0.98
DEFAULT_MIN_OUT_OF_CATALOG = 50
DEFAULT_MIN_MULTI_FACE = 50
DEFAULT_MAX_FALSE_ASSIGNMENTS = 0


def _clean_id(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num >= 0.0 else None


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def wilson_ci_95(successes: int, total: int) -> tuple[float | None, float | None]:
    """Compute the 95% Wilson score confidence interval for a binomial proportion."""
    if total <= 0:
        return None, None
    p = successes / total
    z = WILSON_Z_95
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)


def _parse_multi_label(raw_list: Any) -> tuple[str, set[str] | None]:
    if raw_list is None:
        return "out_of_catalog", set()
    if not isinstance(raw_list, list):
        return "invalid", None
    ids = {_clean_id(item) for item in raw_list}
    if None in ids:
        return "invalid", None
    cleaned = {item for item in ids if item is not None}
    return ("out_of_catalog", set()) if not cleaned else ("known", cleaned)


def _parse_single_label(raw_single: Any) -> tuple[str, set[str] | None]:
    if raw_single is None:
        return "out_of_catalog", set()
    cleaned = _clean_id(raw_single)
    return ("invalid", None) if cleaned is None else ("known", {cleaned})


def _parse_label(row: dict[str, Any]) -> tuple[str, set[str] | None]:
    """Return ``(status, expected_ids)`` distinguishing unlabeled vs out-of-catalog."""
    label_status = str(row.get("label_status") or "").strip().lower()
    if label_status == "unlabeled":
        return "unlabeled", None
    if label_status == "out_of_catalog":
        return "out_of_catalog", set()
    has_multi = "expected_performer_ids" in row
    has_single = "expected_performer_id" in row
    if not has_multi and not has_single:
        return "unlabeled", None
    multi_parsed = _parse_multi_label(row.get("expected_performer_ids")) if has_multi else None
    single_parsed = _parse_single_label(row.get("expected_performer_id")) if has_single else None
    if multi_parsed is not None and single_parsed is not None:
        if multi_parsed[0] == "invalid" or single_parsed[0] == "invalid":
            return "invalid", None
        return multi_parsed if multi_parsed == single_parsed else ("invalid", None)
    return multi_parsed if multi_parsed is not None else single_parsed  # type: ignore[return-value]


def _prediction_signature(row: dict[str, Any]) -> tuple[str | None, str]:
    pred = _clean_id(row.get("predicted_performer_id"))
    level = str(row.get("level") or "").strip().lower()
    return pred, level


def _deduplicate_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Keep unique ``video_id`` rows; drop exact duplicates, reject any label or prediction conflict."""
    by_video: dict[str, dict[str, Any]] = {}
    sigs_by_video: dict[str, tuple[tuple[str, set[str] | None], tuple[str | None, str]]] = {}
    duplicate_rows_dropped = 0
    invalid_rows = 0
    label_conflicts: set[str] = set()
    prediction_conflicts: set[str] = set()

    for row in rows:
        if not isinstance(row, dict):
            invalid_rows += 1
            continue
        video_id = _clean_id(row.get("video_id"))
        if video_id is None:
            invalid_rows += 1
            continue
        label_sig = _parse_label(row)
        if label_sig[0] == "invalid":
            invalid_rows += 1
            continue
        pred_sig = _prediction_signature(row)
        if video_id in by_video:
            prev_label, prev_pred = sigs_by_video[video_id]
            if prev_label == label_sig and prev_pred == pred_sig:
                duplicate_rows_dropped += 1
            else:
                if prev_label != label_sig:
                    label_conflicts.add(video_id)
                if prev_pred != pred_sig:
                    prediction_conflicts.add(video_id)
            continue
        by_video[video_id] = row
        sigs_by_video[video_id] = (label_sig, pred_sig)

    all_conflicts = label_conflicts | prediction_conflicts
    for video_id in all_conflicts:
        by_video.pop(video_id, None)
    return list(by_video.values()), {
        "duplicate_rows_dropped": duplicate_rows_dropped,
        "invalid_rows": invalid_rows,
        "conflicting_duplicate_videos": len(all_conflicts),
        "conflicting_label_videos": len(label_conflicts),
        "conflicting_prediction_videos": len(prediction_conflicts),
    }


def _is_predicted(row: dict[str, Any], *, suggestion_levels: set[str]) -> bool:
    predicted = _clean_id(row.get("predicted_performer_id"))
    if predicted is None:
        return False
    level = str(row.get("level") or "").strip().lower()
    if level and level not in suggestion_levels:
        return False
    return True


def _classify_row(row: dict[str, Any], *, suggestion_levels: set[str]) -> str:
    label_status, expected = _parse_label(row)
    if label_status == "unlabeled":
        return "unlabeled"
    if label_status == "invalid" or expected is None:
        return "invalid"
    predicted = _clean_id(row.get("predicted_performer_id")) if _is_predicted(
        row, suggestion_levels=suggestion_levels
    ) else None
    if label_status == "out_of_catalog":
        return "tn" if predicted is None else "fp_ooc"
    if predicted is None:
        return "fn"
    return "tp" if predicted in expected else "fp_wrong"


def _row_tags(row: dict[str, Any]) -> set[str]:
    raw = row.get("tags")
    tags = {str(item).strip().lower() for item in raw if str(item).strip()} if isinstance(raw, (list, tuple, set)) else set()
    label_status, _ = _parse_label(row)
    if label_status == "out_of_catalog":
        tags.add("out_of_catalog")
    return tags


def compute_slice_metrics(rows: list[dict[str, Any]], *, suggestion_levels: set[str] | None = None) -> dict[str, Any]:
    """Compute confusion counts, Wilson 95% CI, coverage, and resource averages for one slice."""
    levels = suggestion_levels or {"auto"}
    counts = {"tp": 0, "fp_wrong": 0, "fp_ooc": 0, "fn": 0, "tn": 0, "unlabeled": 0, "invalid": 0}
    cpu_values: list[float] = []
    wall_values: list[float] = []
    bytes_values: list[float] = []
    for row in rows:
        counts[_classify_row(row, suggestion_levels=levels)] += 1
        cpu = _float_or_none(row.get("total_cpu_seconds") if "total_cpu_seconds" in row else row.get("cpu_seconds"))
        wall = _float_or_none(row.get("wall_ms"))
        transferred = _float_or_none(row.get("bytes_read"))
        if cpu is not None:
            cpu_values.append(cpu)
        if wall is not None:
            wall_values.append(wall)
        if transferred is not None:
            bytes_values.append(transferred)

    labeled = counts["tp"] + counts["fp_wrong"] + counts["fp_ooc"] + counts["fn"] + counts["tn"]
    false_positives = counts["fp_wrong"] + counts["fp_ooc"]
    positive_predictions = counts["tp"] + false_positives
    known_positives = counts["tp"] + counts["fn"] + counts["fp_wrong"]
    ci_low, ci_high = wilson_ci_95(counts["tp"], positive_predictions)
    return {
        "sample_size": labeled,
        "unlabeled_count": counts["unlabeled"],
        "invalid_count": counts["invalid"],
        "positive_predictions": positive_predictions,
        "true_positive": counts["tp"],
        "false_positive": false_positives,
        "false_positive_wrong_identity": counts["fp_wrong"],
        "out_of_catalog_false_assignments": counts["fp_ooc"],
        "false_negative": counts["fn"],
        "true_negative": counts["tn"],
        "precision": _ratio(counts["tp"], positive_predictions),
        "precision_ci95_low": ci_low,
        "precision_ci95_high": ci_high,
        "sensitivity": _ratio(counts["tp"], known_positives),
        "coverage": _ratio(positive_predictions, labeled),
        "false_assignment_rate": _ratio(false_positives, labeled),
        "cpu_seconds_per_film": _avg(cpu_values),
        "wall_ms_per_film": _avg(wall_values),
        "avg_transfer_bytes_per_film": _avg(bytes_values),
    }


def _classify_safety_row(row: Any, *, audit_verified: bool) -> tuple[str, bool]:
    """Return ``(state, invalid_flag)`` for one raw input row."""
    if not isinstance(row, dict):
        return "unknown", True
    flag = row.get("cast_mutated")
    if type(flag) is not bool:
        return "unknown", ("cast_mutated" in row)
    if flag is True:
        return "violation", False
    row_audit = row.get("audit_verified")
    if "audit_verified" in row and type(row_audit) is not bool:
        return "unknown", True
    if row_audit is False:
        return "unknown", False
    return ("verified_safe", False) if (audit_verified or row_audit is True) else ("unknown", False)


def _evaluate_shadow_safety(rows: list[dict[str, Any]], *, audit_verified: bool) -> dict[str, Any]:
    """Check ALL raw input rows before deduplication/filtering; order never hides a violation."""
    mutated = 0
    unknown = 0
    verified_rows = 0
    invalid_flags = 0
    for row in rows:
        state, invalid = _classify_safety_row(row, audit_verified=audit_verified)
        if invalid:
            invalid_flags += 1
        if state == "violation":
            mutated += 1
        elif state == "verified_safe":
            verified_rows += 1
        else:
            unknown += 1
    if mutated > 0:
        status = "violation"
    elif unknown > 0 or not rows:
        status = "unknown"
    else:
        status = "verified_safe"
    return {
        "status": status,
        "safe": status == "verified_safe",
        "evaluated_on": "all_raw_input_rows",
        "raw_rows_checked": len(rows),
        "cast_mutated_count": mutated,
        "invalid_safety_flags": invalid_flags,
        "unverified_rows": unknown,
        "verified_safe_rows": verified_rows,
    }


def compare_deployments(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    same_sample_verified: bool = False,
) -> dict[str, Any]:
    """Compare local execution against a Firebat worker on the same sample."""
    fields = (
        "cpu_seconds_per_film",
        "wall_ms_per_film",
        "transfer_bytes_per_film",
        "playback_p50_ms",
        "playback_p95_ms",
        "playback_error_rate",
    )
    deltas: dict[str, float | None] = {}
    for field in fields:
        base_val = _float_or_none(baseline.get(field))
        cand_val = _float_or_none(candidate.get(field))
        deltas[field] = round(cand_val - base_val, 4) if (base_val is not None and cand_val is not None) else None
    return {
        "benchmark_type": "verified_same_sample" if same_sample_verified else "synthetic_template",
        "same_sample_verified": bool(same_sample_verified),
        "baseline_name": str(baseline.get("name") or "local"),
        "candidate_name": str(candidate.get("name") or "Firebat"),
        "baseline": {field: _float_or_none(baseline.get(field)) for field in fields},
        "candidate": {field: _float_or_none(candidate.get(field)) for field in fields},
        "delta_candidate_minus_baseline": deltas,
    }


def _insufficient_reasons(
    overall: dict[str, Any],
    slices: dict[str, dict[str, Any]],
    *,
    min_sample: int,
    min_positive_predictions: int,
    min_out_of_catalog: int,
    min_multi_face: int,
) -> list[str]:
    checks = (
        (overall["sample_size"], min_sample, "sample_too_small"),
        (overall["positive_predictions"], min_positive_predictions, "positive_predictions_too_small"),
        (slices["out_of_catalog"]["sample_size"], min_out_of_catalog, "out_of_catalog_too_small"),
        (slices["multi_face"]["sample_size"], min_multi_face, "multi_face_too_small"),
    )
    return [f"{label}:{actual}<{limit}" for actual, limit, label in checks if actual < limit]


def _recommendation(
    overall: dict[str, Any],
    slices: dict[str, dict[str, Any]],
    safety: dict[str, Any],
    data_quality: dict[str, int],
    *,
    min_sample: int,
    min_positive_predictions: int,
    min_precision: float,
    min_out_of_catalog: int,
    min_multi_face: int,
    max_false_assignments: int,
) -> tuple[str, list[str]]:
    if safety["status"] == "violation":
        return "keep_shadow", [f"shadow_safety_violation:{safety['cast_mutated_count']}"]
    if safety["status"] != "verified_safe":
        return "insufficient_sample", ["shadow_safety_unknown_requires_audit_verification"]

    insufficient = _insufficient_reasons(
        overall, slices,
        min_sample=min_sample,
        min_positive_predictions=min_positive_predictions,
        min_out_of_catalog=min_out_of_catalog,
        min_multi_face=min_multi_face,
    )
    reasons: list[str] = []
    if data_quality["conflicting_duplicate_videos"] > 0:
        reasons.append(f"conflicting_duplicate_videos:{data_quality['conflicting_duplicate_videos']}")
    if overall["false_positive"] > max_false_assignments:
        reasons.append(f"false_assignments_above_limit:{overall['false_positive']}>{max_false_assignments}")
    precision = overall["precision"]
    if precision is not None and precision < min_precision:
        reasons.append(f"precision_below_threshold:{precision}<{min_precision}")

    if reasons:
        return "keep_shadow", [*reasons, *insufficient]
    if insufficient:
        return "insufficient_sample", insufficient
    if precision is None:
        return "insufficient_sample", ["no_positive_predictions"]
    return "recommend_suggestions", ["pilot_thresholds_met_shadow_remains_active"]


def evaluate_pilot(
    rows: list[dict[str, Any]],
    *,
    include_candidates: bool = False,
    audit_verified: bool = False,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    min_positive_predictions: int = DEFAULT_MIN_POSITIVE_PREDICTIONS,
    min_precision: float = DEFAULT_MIN_PRECISION,
    min_out_of_catalog: int = DEFAULT_MIN_OUT_OF_CATALOG,
    min_multi_face: int = DEFAULT_MIN_MULTI_FACE,
    max_false_assignments: int = DEFAULT_MAX_FALSE_ASSIGNMENTS,
    comparison: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check safety across ALL raw rows first, then evaluate unique verified films."""
    levels = set(SUGGESTION_LEVELS) if include_candidates else {"auto"}
    # Safety check MUST happen on all raw input rows BEFORE deduplication/filtering.
    safety = _evaluate_shadow_safety(rows, audit_verified=audit_verified)
    unique_rows, dedup_stats = _deduplicate_rows(rows)
    data_quality = {"input_rows": len(rows), "unique_rows": len(unique_rows), **dedup_stats}

    overall = compute_slice_metrics(unique_rows, suggestion_levels=levels)
    slices: dict[str, dict[str, Any]] = {}
    for tag in SLICE_TAGS:
        tagged = [row for row in unique_rows if tag in _row_tags(row)]
        slices[tag] = compute_slice_metrics(tagged, suggestion_levels=levels)
    standard = [row for row in unique_rows if not (_row_tags(row) & set(SLICE_TAGS))]
    slices["standard"] = compute_slice_metrics(standard, suggestion_levels=levels)

    verdict, reasons = _recommendation(
        overall,
        slices,
        safety,
        data_quality,
        min_sample=max(1, int(min_sample)),
        min_positive_predictions=max(1, int(min_positive_predictions)),
        min_precision=float(min_precision),
        min_out_of_catalog=max(0, int(min_out_of_catalog)),
        min_multi_face=max(0, int(min_multi_face)),
        max_false_assignments=max(0, int(max_false_assignments)),
    )
    report: dict[str, Any] = {
        "ok": True,
        "mode": "shadow_evaluation",
        "evaluation_unit": "unique_video_id",
        "policy_note": "SHADOW remains active; no evaluation outcome automatically enables cast writes.",
        "confidence_note": (
            "precision is a point estimate; precision_ci95_low/high is the 95% Wilson score interval "
            "reflecting sample size uncertainty."
        ),
        "metric_definitions": {
            "precision": "TP / (TP + FP)",
            "sensitivity": "TP / (TP + FN + FP_wrong_identity)",
            "coverage": "(TP + FP) / labeled_unique_videos",
            "false_assignment_rate": "FP / labeled_unique_videos",
        },
        "data_quality": data_quality,
        "evaluated_levels": sorted(levels),
        "shadow_safety": safety,
        "overall": overall,
        "slices": slices,
        "decision": verdict,
        "reasons": reasons,
    }
    if comparison is not None:
        report["deployment_comparison"] = comparison
    return report


def load_rows(path: Path) -> list[dict[str, Any]]:
    """Load sample rows from a JSON array file or a JSONL file."""
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        if not isinstance(data, list):
            raise ValueError("JSON labels file must contain an array of objects")
        return list(data)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", required=True, help="Path to JSON or JSONL manually verified sample")
    parser.add_argument("--compare", default=None, help="Optional JSON file comparing local vs Firebat")
    parser.add_argument("--include-candidates", action="store_true")
    parser.add_argument("--shadow-audit-verified", action="store_true",
                        help="Declare that cast_mutated=false rows were verified against audit logs")
    parser.add_argument("--min-sample", type=int, default=DEFAULT_MIN_SAMPLE)
    parser.add_argument("--min-positive-predictions", type=int, default=DEFAULT_MIN_POSITIVE_PREDICTIONS)
    parser.add_argument("--min-precision", type=float, default=DEFAULT_MIN_PRECISION)
    parser.add_argument("--min-out-of-catalog", type=int, default=DEFAULT_MIN_OUT_OF_CATALOG)
    parser.add_argument("--min-multi-face", type=int, default=DEFAULT_MIN_MULTI_FACE)
    parser.add_argument("--max-false-assignments", type=int, default=DEFAULT_MAX_FALSE_ASSIGNMENTS)
    args = parser.parse_args(argv)

    rows = load_rows(Path(args.labels))
    comparison = None
    if args.compare:
        raw_compare = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        if (not isinstance(raw_compare, dict)
                or not isinstance(raw_compare.get("baseline"), dict)
                or not isinstance(raw_compare.get("candidate"), dict)):
            raise SystemExit("--compare JSON must contain 'baseline' and 'candidate' objects")
        comparison = compare_deployments(
            raw_compare["baseline"],
            raw_compare["candidate"],
            same_sample_verified=bool(raw_compare.get("same_sample_verified")),
        )

    report = evaluate_pilot(
        rows,
        include_candidates=bool(args.include_candidates),
        audit_verified=bool(args.shadow_audit_verified),
        min_sample=args.min_sample,
        min_positive_predictions=args.min_positive_predictions,
        min_precision=args.min_precision,
        min_out_of_catalog=args.min_out_of_catalog,
        min_multi_face=args.min_multi_face,
        max_false_assignments=args.max_false_assignments,
        comparison=comparison,
    )
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
