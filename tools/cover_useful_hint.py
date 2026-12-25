#!/usr/bin/env python3
"""Turn the private artwork SHADOW ranking into an ML-queue ordering hint.

The full local cover scan (``docs/local/raport-artwork-local-shadow-2512.md``) ran
the same YuNet detector and the same production gates as the pilot over every cover
the catalog serves, and wrote one private row per film outside the repository. A row
is ``useful`` when the detector found a face whose smaller box edge is at least
``MIN_FACE_SIDE_PX`` and no second face close to that size - so the picture carries a
face large enough to measure, and it is not a collage where "which face" is a guess.

**This is a hint about sequence, never a statement about a person.** YuNet measures
rectangles: a qualifying box can be a mask, a face on a poster inside the frame, a
mirror image or a compression artefact. Nothing here identifies anybody, compares
faces, touches cast, or regenerates a cover.

Two things are checked before a film is offered to the planner at all:

* the ranking was produced under the production thresholds - a file calibrated
  differently would silently reorder the queue, so it is refused instead of read;
* usefulness is recomputed from the row's own numbers, and the row's own label has
  to agree. A label is never taken on faith.

What the scan cannot know is whether the film has since gained a cast or a different
cover, so the planner re-checks both against the live catalog
(``common.phash_backfill.cover_confirmations``) before the hint moves anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

STATE_ROOT = Path.home() / ".local" / "state" / "adult-hub"
DEFAULT_RANKING = STATE_ROOT / "artwork-shadow-2512" / "ranking.jsonl"
DEFAULT_META = STATE_ROOT / "artwork-shadow-2512" / "ranking.meta.json"

DIGEST_RE = re.compile(r"^[0-9a-f]{12}$")
REQUIRED_KEYS = ("video_id", "image_ref", "band", "verdict", "largest_face_side_px",
                 "ambiguity_ratio", "detector_score", "has_cast", "has_video_face_decision")
# The scan reports these four verdicts; anything else is a schema the reader does not
# have a rule for and must not guess at.
VERDICTS = ("useful", "ambiguous", "below_min_side", "zero_faces")
IN_BAND = ("480_959", "ge_960")
CRITERIA_KEYS = {"minimum_face_side_px": "MIN_FACE_SIDE_PX",
                 "ambiguity_ratio": "AMBIGUITY_RATIO",
                 "resolution_floor_px": "RESOLUTION_FLOOR_PX",
                 "high_resolution_px": "HIGH_RESOLUTION_PX"}


class RankingError(RuntimeError):
    """Raised when the ranking must not be used at all."""


def production_criteria() -> dict[str, float | int]:
    """The detector gates the planner is allowed to reason about, from the pilot tool."""
    from tools import preview_artwork_face_quality as pilot

    try:
        return {name: getattr(pilot, attr) for name, attr in CRITERIA_KEYS.items()}
    except AttributeError as exc:  # the scan file promises numbers the tool no longer has
        raise RankingError(f"the cover quality tool is missing {exc.name}") from exc


def load_criteria(meta_path: Path, *, expected: dict[str, float | int]) -> dict[str, Any]:
    """The ranking is only usable if it was measured under the production thresholds."""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RankingError(f"ranking metadata could not be read from {meta_path.name}") from exc
    criteria = (meta or {}).get("criteria")
    if not isinstance(criteria, dict):
        raise RankingError("ranking metadata declares no criteria")
    mismatched = {name: (criteria.get(name), expected[name]) for name in expected
                  if criteria.get(name) != expected[name]}
    if mismatched:
        raise RankingError("ranking criteria differ from the production thresholds: "
                           + ", ".join(f"{name} {got!r} != {want!r}"
                                       for name, (got, want) in sorted(mismatched.items())))
    if meta.get("note") and "not evidence" not in str(meta["note"]).lower():
        raise RankingError("ranking metadata no longer disclaims identity evidence")
    return criteria


def _number(row: dict, key: str, default):
    value = row.get(key)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def is_useful(row: dict, criteria: dict[str, float | int]) -> bool:
    """Recompute the verdict from the measured numbers instead of trusting the label."""
    if row.get("band") not in IN_BAND:
        return False
    if _number(row, "largest_face_side_px", -1) < criteria["minimum_face_side_px"]:
        return False
    ambiguity = _number(row, "ambiguity_ratio", 1.0)
    if not 0.0 <= ambiguity < criteria["ambiguity_ratio"]:
        return False
    return bool(row.get("passes_min_side")) and bool(row.get("passes_ambiguity"))


def _candidate_row(row: dict, criteria: dict) -> tuple[str, dict | None]:
    """(reason, hint) - an empty reason means the row is accepted as a hint."""
    if not isinstance(row, dict):
        return "bad_row", None
    missing = [key for key in REQUIRED_KEYS if key not in row]
    if missing:
        return "bad_row", None
    video_id = str(row["video_id"] or "")
    image_ref = str(row["image_ref"] or "")
    if not video_id or not DIGEST_RE.match(image_ref):
        return "bad_ref", None
    if row.get("verdict") not in VERDICTS:
        return "bad_row", None
    if row.get("has_video_face_decision"):
        return "decision_present", None
    useful = is_useful(row, criteria)
    if bool(row.get("verdict") == "useful") != useful:
        # A label that disagrees with its own numbers is a file we cannot read safely.
        return "label_disagrees", None
    if not useful:
        return "not_useful", None
    if row.get("has_cast"):
        return "cast_present", None
    return "", {"video_id": video_id, "image_ref": image_ref, "band": str(row["band"]),
                "largest_face_side_px": int(_number(row, "largest_face_side_px", 0)),
                "detector_score": float(_number(row, "detector_score", 0.0)),
                "shared_films": int(_number(row, "shared_films", 1))}


def _better(candidate: dict, incumbent: dict) -> bool:
    """A larger measured face wins; the digest breaks the tie, so file order cannot."""
    return ((-candidate["largest_face_side_px"], candidate["image_ref"])
            < (-incumbent["largest_face_side_px"], incumbent["image_ref"]))


def _accept(hints: dict[str, dict], stats: dict[str, int], hint: dict) -> None:
    """Merge one accepted row into the slice, without ever guessing between two covers."""
    video_id = hint["video_id"]
    previous = hints.get(video_id)
    if previous is None:
        hints[video_id] = hint
        stats["accepted"] += 1
        return
    if previous["image_ref"] != hint["image_ref"]:
        # Two rows for one film disagree about which cover was measured, so
        # the film is dropped rather than guessed at.
        del hints[video_id]
        stats["accepted"] -= 1
        stats["conflicting_rows"] += 1
        return
    stats["duplicate_rows"] += 1
    if _better(hint, previous):
        hints[video_id] = hint


def load_ranking(ranking_path: Path, *, criteria: dict[str, float | int],
                 only: set[str] | None = None) -> tuple[dict[str, dict], dict[str, int]]:
    """Read the per-film ranking into ``{video_id: hint}`` plus aggregate counts.

    ``only`` restricts the scan to the films the plan is about to run; the counts are
    then about that slice, which keeps the reported numbers honest without reading
    20 thousand rows for a 50-film batch.
    """
    hints: dict[str, dict] = {}
    stats = {"rows": 0, "accepted": 0, "duplicate_rows": 0, "conflicting_rows": 0,
             "shared_cover_films": 0, "out_of_slice": 0}
    try:
        handle = ranking_path.open(encoding="utf-8")
    except OSError as exc:
        raise RankingError(f"ranking could not be read from {ranking_path.name}") from exc
    with handle:
        for line in handle:
            if not line.strip():
                continue
            stats["rows"] += 1
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if not isinstance(row, dict):
                stats["bad_row"] = stats.get("bad_row", 0) + 1
                continue
            video_id = str(row.get("video_id") or "")
            if only is not None and video_id not in only:
                stats["out_of_slice"] += 1
                continue
            reason, hint = _candidate_row(row, criteria)
            if reason:
                stats[reason] = stats.get(reason, 0) + 1
                continue
            if hint["shared_films"] > 1:
                stats["shared_cover_films"] += 1
            _accept(hints, stats, hint)
    return hints, stats


def ranking_digest(ranking_path: Path) -> str:
    """SHA-256 of the ranking as read, so a dry run can be repeated and compared."""
    digest = hashlib.sha256()
    try:
        with ranking_path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except OSError as exc:
        raise RankingError(f"ranking could not be read for hashing: {exc.strerror}") from exc
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ranking", type=Path, default=DEFAULT_RANKING)
    parser.add_argument("--meta", type=Path, default=DEFAULT_META)
    args = parser.parse_args(argv)
    criteria = load_criteria(args.meta, expected=production_criteria())
    hints, stats = load_ranking(args.ranking, criteria=criteria)
    print(json.dumps({"ok": True, "dry_run": True, "criteria": criteria,
                      "ranking_sha256": ranking_digest(args.ranking),
                      "hinted_films": len(hints),
                      "bands": {band: sum(1 for hint in hints.values()
                                          if hint["band"] == band) for band in IN_BAND},
                      "stats": dict(sorted(stats.items())),
                      "production_writes": 0}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
