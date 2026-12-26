"""What kind of relation is this, between two films?

The catalog knows a lot of near-misses: two rows of the same scene from two
channels, the same scene at a different runtime, a clip cut out of a feature, a
compilation that contains three scenes, and two films that merely look alike.
Everything else in the pipeline used to answer this with one boolean ("is this a
duplicate?"), which is why a name could travel from a film to a film that only
looked similar.

This module names the relation and, more importantly, says what may be inherited
across it. Only ``identical`` material - the same scene, proven, not merely
similar - may hand its metadata to another row, and only for fields that are
published facts about the material (title, studio, date, description). A cast
list never travels automatically: identity stays a human decision.

The classifier is a pure function over the columns the catalog already has, so a
caller can explain the answer without a query, and a test can pin every branch.
"""

from __future__ import annotations

import json
import re
from typing import Any

IDENTICAL = "identical"
EDITION = "edition"
FRAGMENT = "fragment"
COMPILATION = "compilation"
SIMILAR = "similar"
UNRELATED = "unrelated"

RELATIONS = (IDENTICAL, EDITION, FRAGMENT, COMPILATION, SIMILAR, UNRELATED)

# The scenes are the same published material; only the release differs.
_RUNTIME_TOLERANCE_ABS = 15
_RUNTIME_TOLERANCE_PERCENT = 0.01
# A phash within this distance is proof for a duplicate hide; a near band above
# it is a candidate a person still has to look at.
PHASH_IDENTICAL_DISTANCE = 2
PHASH_NEAR_DISTANCE = 10
# A clip this much shorter than the scene it came from is a fragment, and a film
# this much longer than the scene it contains is a compilation.
FRAGMENT_RATIO = 0.6
COMPILATION_RATIO = 1.8

_ALTERNATE_EDITION = re.compile(
    r"(?i)\b(remaster(?:ed)?|director'?s? cut|extended|uncut|unrated|alternate cut|"
    r"alternate version|special edition|collectors? edition|4k|uhd|restoration)\b"
)
_COMPILATION = re.compile(
    r"(?i)\b(compilation|collection|anthology|best of|vol(?:ume)?\.?\s*\d+|"
    r"part\s*\d+\s*(?:of|/)\s*\d+|scene\s*\d+\s*(?:of|/)\s*\d+)\b"
)


def _duration(row: dict[str, Any]) -> float:
    try:
        return float(row.get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def _text(row: dict[str, Any]) -> str:
    return " ".join(str(row.get(key) or "") for key in
                    ("title", "source_text", "source_filename"))


def _phash_distance(a: dict[str, Any], b: dict[str, Any]) -> int | None:
    left, right = str(a.get("phash") or ""), str(b.get("phash") or "")
    if not (re.fullmatch(r"[0-9a-fA-F]{16}", left) and re.fullmatch(r"[0-9a-fA-F]{16}", right)):
        return None
    return (int(left, 16) ^ int(right, 16)).bit_count()


def _scene_key(row: dict[str, Any]) -> tuple[str, str] | None:
    """The provider and id of the scene this row was matched to, if any."""
    source = str(row.get("scene_match_source") or "").strip().lower()
    external = str(row.get("scene_match_external_id") or "").strip()
    if not source or not external:
        return None
    provider = source.split(":", 1)[0]
    return provider, external


def _runtimes_compatible(a: dict[str, Any], b: dict[str, Any],
                         tolerance: float | None = None) -> bool:
    left, right = _duration(a), _duration(b)
    if left <= 0 or right <= 0:
        return False
    if tolerance is not None:
        return abs(left - right) <= tolerance
    return abs(left - right) <= min(_RUNTIME_TOLERANCE_ABS,
                                    max(5.0, _RUNTIME_TOLERANCE_PERCENT * max(left, right)))


def _same_scene(scene: tuple[str, str], a: dict[str, Any], b: dict[str, Any],
                ratio: float, distance: int | None, visual_confirmed: bool,
                *, alternate_title: bool = False) -> dict[str, Any]:
    """One published scene, at the same runtime or at a different length."""
    label = f"{scene[0]}:{scene[1]}"
    if _runtimes_compatible(a, b):
        return {"relation": IDENTICAL, "reason": "same_scene_same_runtime", "scene": label,
                "evidence": {"phash_distance": distance,
                             "visual_confirmed": visual_confirmed}}
    if ratio and ratio < FRAGMENT_RATIO:
        return {"relation": FRAGMENT, "reason": "same_scene_short_runtime", "scene": label,
                "evidence": {"runtime_ratio": round(ratio, 3)}}
    return {"relation": EDITION, "reason": "same_scene_different_runtime", "scene": label,
            "evidence": {"runtime_ratio": round(ratio, 3),
                         "alternate_edition_title": alternate_title}}


def classify(a: dict[str, Any], b: dict[str, Any], *,
             visual_confirmed: bool = False) -> dict[str, Any]:
    """Name the relation between two catalog rows and say why.

    The order matters: a proven identity beats a runtime difference (a remaster
    is the same scene at a different length), and a shared scene id beats a
    phash coincidence.
    """
    left_scene, right_scene = _scene_key(a), _scene_key(b)
    distance = _phash_distance(a, b)
    same_scene = bool(left_scene and right_scene and left_scene == right_scene)
    left_duration, right_duration = _duration(a), _duration(b)
    ratio = (min(left_duration, right_duration) / max(left_duration, right_duration)
             if left_duration > 0 and right_duration > 0 else 0.0)
    text = _text(a) + " " + _text(b)

    if same_scene:
        return _same_scene(left_scene, a, b, ratio, distance, visual_confirmed,
                           alternate_title=bool(_ALTERNATE_EDITION.search(text)))

    if visual_confirmed and _runtimes_compatible(a, b):
        return {"relation": IDENTICAL, "reason": "visual_sequence_confirmed",
                "scene": None, "evidence": {"phash_distance": distance}}

    if distance is not None and distance <= PHASH_IDENTICAL_DISTANCE:
        if _runtimes_compatible(a, b):
            return {"relation": IDENTICAL, "reason": "phash_identical",
                    "scene": None, "evidence": {"phash_distance": distance}}
        if ratio and ratio < FRAGMENT_RATIO:
            return {"relation": FRAGMENT, "reason": "phash_identical_short_runtime",
                    "scene": None,
                    "evidence": {"phash_distance": distance, "runtime_ratio": round(ratio, 3)}}
        return {"relation": EDITION, "reason": "phash_identical_different_runtime",
                "scene": None,
                "evidence": {"phash_distance": distance, "runtime_ratio": round(ratio, 3)}}

    # A film that is much longer and names itself a collection of scenes is a
    # compilation; a scene it contains is never the same material.
    if ratio and ratio < FRAGMENT_RATIO and _COMPILATION.search(text):
        return {"relation": COMPILATION, "reason": "compilation_title_and_runtime",
                "scene": None, "evidence": {"runtime_ratio": round(ratio, 3)}}
    if ratio and ratio < FRAGMENT_RATIO:
        return {"relation": FRAGMENT, "reason": "short_runtime",
                "scene": None, "evidence": {"runtime_ratio": round(ratio, 3)}}

    if distance is not None and distance <= PHASH_NEAR_DISTANCE:
        return {"relation": SIMILAR, "reason": "phash_near",
                "scene": None, "evidence": {"phash_distance": distance}}
    if left_scene and right_scene and left_scene[0] == right_scene[0]:
        # Two different scenes at the same provider are not the same material,
        # however close their titles look.
        return {"relation": SIMILAR, "reason": "same_provider_different_scene",
                "scene": None,
                "evidence": {"left_scene": f"{left_scene[0]}:{left_scene[1]}",
                             "right_scene": f"{right_scene[0]}:{right_scene[1]}"}}
    return {"relation": UNRELATED, "reason": "no_shared_evidence", "scene": None,
            "evidence": {"phash_distance": distance}}


# Fields that describe the published material rather than a person. DATES and
# studio travel with identical material; a cast list does not, and neither does a
# manual override (the caller checks that separately).
INHERITABLE_FIELDS = ("title", "studio", "release_date", "description", "categories",
                      "tags", "duration")


def may_inherit(relation: str, field: str | None = None) -> bool:
    """Whether metadata may follow this relation, for this field.

    Only proven identical material shares metadata, and only for the fields that
    describe the material. A cast entry is a statement about a person in a film,
    so it is never inherited here, whatever the relation says.
    """
    if str(relation) != IDENTICAL:
        return False
    if field is None:
        return True
    return str(field) in INHERITABLE_FIELDS


def relation_between(conn, left_id: str, right_id: str) -> dict[str, Any]:
    """Read both rows and classify the relation between them."""
    from common.duplicate_evidence import _visual_evidence

    columns = ("id", "duration", "title", "source_text", "source_filename",
               "scene_match_source", "scene_match_external_id")
    rows = conn.execute(
        "SELECT " + ", ".join(columns) + ","
        " (SELECT fingerprint FROM video_fingerprints f"
        "   WHERE f.video_id = v.id AND f.algorithm = 'PHASH')"
        " FROM videos v WHERE v.id = ANY(%s)",
        ([str(left_id), str(right_id)],),
    ).fetchall()
    if len(rows) != 2:
        return {"relation": UNRELATED, "reason": "unknown_video", "scene": None,
                "evidence": {}}
    records = {str(row[0]): dict(zip((*columns, "phash"), row)) for row in rows}
    left, right = records.get(str(left_id)), records.get(str(right_id))
    if left is None or right is None:
        return {"relation": UNRELATED, "reason": "unknown_video", "scene": None,
                "evidence": {}}
    try:
        confirmed = _visual_evidence(conn, str(left_id), str(right_id), left, right) is not None
    except Exception:  # a missing visual table must not decide a relation
        confirmed = False
    return classify(left, right, visual_confirmed=confirmed)


# --- Confirmed duplicate losers -------------------------------------------------
#
# ``video_duplicate_decisions`` records that a hide put one film (``loser_id``) behind
# another (``keeper_id``). It does not say the two are the same material: the hide could
# have rested on a fingerprint inside the near band, which this module names SIMILAR, and
# a similar film can still carry a performer no other row has. Only ``identical`` may
# stand in for another row, so only an ``identical`` loser may be left out of a scan.
#
# The read below carries every column ``classify`` needs and nothing else, and the verdict
# is ``classify`` itself: the same pure function the metadata routes ask, so a queue can
# never disagree with an inheritance.

_PAIR_FIELDS = ("duration", "title", "source_text", "source_filename",
                "scene_match_source", "scene_match_external_id", "phash")

ACTIVE_DUPLICATE_PAIR_SQL = """
    SELECT d.loser_id, d.keeper_id, d.evidence,
           lv.duration, lv.title, lv.source_text, lv.source_filename,
           lv.scene_match_source, lv.scene_match_external_id, lp.fingerprint,
           kv.duration, kv.title, kv.source_text, kv.source_filename,
           kv.scene_match_source, kv.scene_match_external_id, kp.fingerprint
    FROM video_duplicate_decisions d
    JOIN videos lv ON lv.id = d.loser_id
    JOIN videos kv ON kv.id = d.keeper_id
    LEFT JOIN LATERAL (
        SELECT f.fingerprint
        FROM video_fingerprints f
        JOIN video_phash_provenance pr ON pr.video_id = f.video_id
             AND pr.fingerprint = f.fingerprint AND pr.generator_version = %s
        WHERE f.video_id = lv.id AND f.algorithm = 'PHASH'
        LIMIT 1
    ) lp ON TRUE
    LEFT JOIN LATERAL (
        SELECT f.fingerprint
        FROM video_fingerprints f
        JOIN video_phash_provenance pr ON pr.video_id = f.video_id
             AND pr.fingerprint = f.fingerprint AND pr.generator_version = %s
        WHERE f.video_id = kv.id AND f.algorithm = 'PHASH'
        LIMIT 1
    ) kp ON TRUE
    WHERE d.state = 'active' AND d.keeper_id <> d.loser_id
"""


def _pair_side(video_id: Any, values: Any) -> dict[str, Any]:
    """One side of a pair, in the shape ``classify`` reads."""
    row: dict[str, Any] = {"id": str(video_id)}
    row.update(zip(_PAIR_FIELDS, values))
    return row


def _decision_is_visually_confirmed(evidence: Any) -> bool:
    """Whether the hide recorded a strict visual-sequence proof for this pair.

    ``classify`` cannot re-derive a visual comparison from columns, so the one fact the
    decision was entitled to record is taken from the decision. Anything that does not
    parse as that proof counts as unconfirmed, which keeps the film in the queue.
    """
    from common.duplicate_evidence import VISUAL_POLICY

    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return False
    if not isinstance(evidence, dict):
        return False
    return (str(evidence.get("type") or "") == "visual_sequence"
            and str(evidence.get("policy") or "") == VISUAL_POLICY)


def active_duplicate_pairs(conn, *, generator_version: str | None = None
                           ) -> list[dict[str, str]]:
    """Every live hide as ``{loser_id, keeper_id, relation, reason}``, from one read.

    A quarantine row is not a pair: its ``keeper_id`` is the film itself, so there is no
    keeper to speak for it and it is left out rather than treated as its own duplicate.
    A keeper a merge retired drops out with the join, and a merge that re-points a loser
    to a surviving keeper changes the pair read here - which is what lets an undone or
    re-pointed decision qualify its film again without a second bookkeeping pass.
    """
    from common.duplicate_evidence import PHASH_GENERATOR

    stamp = generator_version or PHASH_GENERATOR
    pairs: list[dict[str, str]] = []
    for row in conn.execute(ACTIVE_DUPLICATE_PAIR_SQL, (stamp, stamp)).fetchall():
        loser = _pair_side(row[0], row[3:10])
        keeper = _pair_side(row[1], row[10:17])
        verdict = classify(loser, keeper,
                           visual_confirmed=_decision_is_visually_confirmed(row[2]))
        pairs.append({"loser_id": str(row[0]), "keeper_id": str(row[1]),
                      "relation": str(verdict["relation"]),
                      "reason": str(verdict["reason"])})
    return pairs


def duplicate_relation_counts(conn, **kwargs) -> dict[str, int]:
    """How the active hides split across relations: the numbers a plan quotes."""
    counts: dict[str, int] = {}
    for pair in active_duplicate_pairs(conn, **kwargs):
        counts[pair["relation"]] = counts.get(pair["relation"], 0) + 1
    return counts


def confirmed_duplicate_loser_ids(conn, **kwargs) -> set[str]:
    """Films an active decision hides under a keeper of provably identical material.

    A scan of these films answers a question the catalog has already answered: nothing
    a viewer can reach changes. Anything this module cannot call ``identical`` - a near
    fingerprint, another cut, a clip, a compilation, a decision a person undid - stays
    out of this set, and so stays in the queue.
    """
    return {pair["loser_id"] for pair in active_duplicate_pairs(conn, **kwargs)
            if pair["relation"] == IDENTICAL}
