"""Pure Stage 6A/6B metadata quality, provenance, relation, and thumbnail rules.

Zero database dependencies: every decision delegates relation and inheritance
checks to :mod:`common.material_relation` so there is only one rule engine.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from common.material_relation import IDENTICAL, classify, may_inherit

PLAN_SCHEMA_VERSION = 3
POLICY_VERSION = "stage6-v3"

# Explicit mapping from catalog column names to material_relation.INHERITABLE_FIELDS.
# Performers and thumbnails are deliberately excluded from automatic inheritance.
FIELD_POLICY_MAP: dict[str, str] = {
    "title": "title",
    "studio": "studio",
    "date_released": "release_date",
    "plot": "description",
    "categories": "categories",
    "tags": "tags",
}

AUTO_ENRICHABLE_FIELDS: tuple[str, ...] = tuple(FIELD_POLICY_MAP.keys())
REVIEW_ONLY_FIELDS: tuple[str, ...] = ("performers", "thumbnail")
GAP_FIELDS: tuple[str, ...] = ("title", "plot", "categories", "performers", "thumbnail")
LIST_FIELDS: tuple[str, ...] = ("categories", "performers", "tags")

# Highest trust first. Hierarchy never authorizes overwriting existing non-empty data.
PROVENANCE_TRUST_ORDER: tuple[str, ...] = (
    "manual_override",
    "approved_data",
    "confirmed_external_catalog",
    "identical_material_documented",
    "structured_description",
    "title_or_filename",
    "unverified_suggestion",
)

_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_URL_RE = re.compile(r"(?i)(?:https?://|www\.|t\.me/)")
_HANDLE_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{3,}")
_AAEN_PREFIX_RE = re.compile(r"(?i)^aaen\s+")
_PUNCT_SPACE_RE = re.compile(r"[^\w]+", re.UNICODE)
_EMOJI_NOISE_RE = re.compile(r"[\U00010000-\U0010FFFF\u2600-\u27BF]+")
_AD_MARKERS = (
    "subscribe",
    "join channel",
    "join us",
    "full video",
    "full videos",
    "telegram",
    "kanał",
    "kanal",
    "promo",
    "only guys:",
    "best gay",
    "discount",
    "exclusive access",
)
_PLACEHOLDER_MARKERS = {
    "",
    "n/a",
    "na",
    "none",
    "null",
    "unknown",
    "untitled",
    "test",
    "default",
    "tbd",
    "-",
    "?",
}
_THUMB_PLACEHOLDER_MARKERS = (
    "placeholder",
    "no_thumb",
    "no-thumb",
    "default.jpg",
    "missing.jpg",
    "blank.jpg",
)


def validate_batch_id(batch_id: Any) -> str:
    """Validate batch_id without truncation or delimiter collisions."""
    raw = str(batch_id or "")
    if not _BATCH_ID_RE.fullmatch(raw):
        raise ValueError(
            "Invalid batch_id: use 1-80 chars from [A-Za-z0-9._-], starting with alphanumeric "
            "(colons, slashes, and whitespace are forbidden)."
        )
    return raw


def canonical_plan_hash(plan_body: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash over an immutable enrichment plan body."""
    encoded = json.dumps(plan_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
            return dict(decoded) if isinstance(decoded, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def parse_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                decoded = json.loads(text)
                items = decoded if isinstance(decoded, list) else []
            except (TypeError, ValueError):
                items = []
        else:
            items = [part.strip() for part in text.split(",") if part.strip()]
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            result.append(text)
    return result


def clean_scalar(raw: Any) -> str:
    return str(raw or "").strip()


def normalize_value(field: str, value: Any) -> Any:
    if field in LIST_FIELDS:
        return parse_list(value)
    return clean_scalar(value)


def is_empty_value(field: str, value: Any) -> bool:
    if field in LIST_FIELDS:
        return len(parse_list(value)) == 0
    return not clean_scalar(value)


def _norm_text(value: str) -> str:
    text = _EMOJI_NOISE_RE.sub(" ", str(value or ""))
    text = _AAEN_PREFIX_RE.sub("", text.strip())
    text = _PUNCT_SPACE_RE.sub(" ", text).strip().casefold()
    return " ".join(text.split())


def _is_junk_studio(
    text: str,
    lowered: str,
    *,
    channel_names: set[str] | None,
    approved_aliases: dict[str, str] | None,
) -> tuple[bool, str]:
    if any(marker in lowered for marker in _AD_MARKERS):
        return True, "channel_ad_marker"
    norm = _norm_text(text)
    aliases = {_norm_text(k): v for k, v in (approved_aliases or {}).items() if _norm_text(k)}
    if norm in aliases:
        return False, ""
    norm_channels = {_norm_text(ch) for ch in (channel_names or set()) if _norm_text(ch)}
    if norm and norm in norm_channels:
        return True, "matches_channel_name"
    if _AAEN_PREFIX_RE.match(text):
        return True, "channel_prefix"
    if len(norm) <= 1 or norm.isdigit():
        return True, "accidental_value"
    return False, ""


def _is_junk_list_item(item: str, *, channel_names: set[str] | None = None) -> bool:
    text = clean_scalar(item)
    lowered = text.casefold()
    if lowered in _PLACEHOLDER_MARKERS:
        return True
    if _URL_RE.search(text) or _HANDLE_RE.search(text):
        return True
    if any(marker in lowered for marker in _AD_MARKERS):
        return True
    if _AAEN_PREFIX_RE.match(text):
        return True
    norm = _norm_text(text)
    if norm and channel_names:
        norm_channels = {_norm_text(ch) for ch in channel_names if _norm_text(ch)}
        if norm in norm_channels:
            return True
    return False


def filter_junk_list_items(
    field: str,
    value: Any,
    *,
    channel_names: set[str] | None = None,
) -> tuple[list[str], int]:
    """Drop ad markers, URLs, handles, placeholders, and channel names from list fields."""
    items = parse_list(value)
    if field not in {"tags", "categories"}:
        return items, 0
    kept: list[str] = []
    removed = 0
    for item in items:
        if _is_junk_list_item(item, channel_names=channel_names):
            removed += 1
        else:
            kept.append(item)
    return kept, removed


def is_junk_value(
    field: str,
    value: Any,
    *,
    channel_names: set[str] | None = None,
    approved_aliases: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Detect ads, URLs, placeholders, and channel names masquerading as metadata."""
    if field in LIST_FIELDS:
        items = parse_list(value)
        if not items:
            return True, "empty"
        if field in {"tags", "categories"}:
            kept, _removed = filter_junk_list_items(field, items, channel_names=channel_names)
            if not kept:
                return True, "all_items_junk"
        return False, ""
    text = clean_scalar(value)
    lowered = text.casefold()
    if lowered in _PLACEHOLDER_MARKERS:
        return True, "placeholder"
    if _URL_RE.search(text):
        return True, "contains_url"
    if field in {"studio", "title"} and _HANDLE_RE.search(text):
        return True, "contains_handle"
    if field == "studio":
        return _is_junk_studio(
            text, lowered, channel_names=channel_names, approved_aliases=approved_aliases
        )
    return False, ""


def canonicalize_approved_aliases(raw: Any) -> dict[str, str]:
    """Validate and canonicalize an approved studio alias map.

    Keys are normalized with ``_norm_text`` (matching ``is_junk_value`` and
    ``normalize_studio``). Rejects non-dicts, non-string or blank entries, and
    conflicting targets after normalization. Returned dict is sorted by key so
    ``plan_hash`` depends only on alias meaning, never on file order or path.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("approved_aliases must be a JSON object mapping alias strings to canonical studio names.")
    canonical: dict[str, str] = {}
    for raw_key, raw_val in raw.items():
        if type(raw_key) is not str or type(raw_val) is not str:
            raise ValueError("approved_aliases keys and values must be strings.")
        norm_key = _norm_text(raw_key)
        clean_val = clean_scalar(raw_val)
        if not norm_key or not clean_val:
            raise ValueError("approved_aliases entries must not be empty after normalization.")
        existing = canonical.get(norm_key)
        if existing is not None and existing != clean_val:
            raise ValueError(
                f"Conflicting approved_aliases mapping after normalization for {norm_key!r}: "
                f"{existing!r} vs {clean_val!r}."
            )
        canonical[norm_key] = clean_val
    return dict(sorted(canonical.items()))


def normalize_studio(value: str, approved_aliases: dict[str, str] | None = None) -> str:
    text = clean_scalar(value)
    if not text or not approved_aliases:
        return text
    norm = _norm_text(text)
    for alias, canonical in approved_aliases.items():
        if _norm_text(alias) == norm:
            return clean_scalar(canonical)
    return text


def compare_set_field(current: Any, candidate: Any) -> str:
    """Compare categories/tags ignoring order, duplicates, case, and subsets.

    Returns one of ``equal``, ``subset``, ``superset``, ``disjoint_conflict``.
    """
    cur_set = {item.casefold() for item in parse_list(current)}
    cand_set = {item.casefold() for item in parse_list(candidate)}
    if not cand_set:
        return "empty"
    if not cur_set:
        return "fill_empty"
    if cur_set == cand_set:
        return "equal"
    if cand_set.issubset(cur_set):
        return "subset"
    if cur_set.issubset(cand_set):
        return "superset"
    return "disjoint_conflict"


def provenance_rank(level: str) -> int:
    try:
        return PROVENANCE_TRUST_ORDER.index(level)
    except ValueError:
        return len(PROVENANCE_TRUST_ORDER)


def is_usable_thumbnail_url(url: str) -> bool:
    text = clean_scalar(url)
    if not text:
        return False
    lowered = text.casefold()
    if any(marker in lowered for marker in _THUMB_PLACEHOLDER_MARKERS):
        return False
    return lowered.startswith(("https://", "http://", "/"))


def assess_thumbnail(candidate: dict[str, Any]) -> dict[str, Any]:
    """Score a thumbnail using properties of the image itself — never video dimensions."""
    url = clean_scalar(candidate.get("url"))
    if not is_usable_thumbnail_url(url):
        return {"usable": False, "measured": False, "reason": "unusable_or_placeholder_url", "score": None}
    if candidate.get("is_reachable") is False:
        return {"usable": False, "measured": True, "reason": "unreachable", "score": None}
    if candidate.get("is_black") is True:
        return {"usable": False, "measured": True, "reason": "black_frame", "score": None}
    if candidate.get("is_bumper") is True:
        return {"usable": False, "measured": True, "reason": "repetitive_bumper_graphic", "score": None}
    dup_count = int(candidate.get("duplicate_hash_count") or 0)
    if dup_count >= 3:
        return {"usable": False, "measured": True, "reason": "repetitive_graphic", "score": None}

    img_w = int(candidate.get("image_width") or 0)
    img_h = int(candidate.get("image_height") or 0)
    sharpness = candidate.get("sharpness")
    contrast = candidate.get("contrast")
    luminance = candidate.get("mean_luminance")

    has_metrics = any(val is not None for val in (sharpness, contrast, luminance)) or (img_w > 0 and img_h > 0)
    if not has_metrics:
        return {"usable": True, "measured": False, "reason": "missing_image_metrics", "score": None}

    sharp_val = max(0.0, float(sharpness or 0.0))
    contrast_val = max(0.0, float(contrast or 0.0))
    lum_val = float(luminance) if luminance is not None else 128.0
    lum_penalty = 0.0 if 30.0 <= lum_val <= 235.0 else 50.0
    area = max(0, img_w) * max(0, img_h)
    # Image quality dominates; image pixel area breaks ties among crisp, well-exposed thumbnails.
    score = (
        round(sharp_val, 3),
        round(contrast_val, 3),
        round(-lum_penalty, 3),
        1 if url.startswith("/") else 0,
        1 if url.casefold().startswith("https://") else 0,
        area,
    )
    return {"usable": True, "measured": True, "reason": "measured_image_quality", "score": score}


def pick_best_thumbnail(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Choose the best thumbnail using image-level metrics only; return None without proof."""
    scored: list[tuple[tuple, dict[str, Any]]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        assessment = assess_thumbnail(item)
        if assessment["usable"] and assessment["measured"] and assessment["score"] is not None:
            scored.append((assessment["score"], item))
    if not scored:
        return None
    scored.sort(key=lambda pair: (pair[0], str(pair[1].get("source_video_id") or "")), reverse=True)
    best = scored[0][1]
    return {
        "url": clean_scalar(best.get("url")),
        "source_video_id": str(best.get("source_video_id") or ""),
        "image_width": int(best.get("image_width") or 0),
        "image_height": int(best.get("image_height") or 0),
        "sharpness": best.get("sharpness"),
        "contrast": best.get("contrast"),
        "reason": "best_measured_thumbnail_suggestion",
    }


def classify_duplicate_relation(
    keeper: dict[str, Any],
    duplicate: dict[str, Any],
    *,
    visual_confirmed: bool = False,
) -> dict[str, Any]:
    """Delegate relation classification solely to common.material_relation.classify."""
    dup_video = duplicate.get("video") if isinstance(duplicate.get("video"), dict) else duplicate
    return classify(keeper, dup_video, visual_confirmed=visual_confirmed)


def _donor_effective_value(duplicate: dict[str, Any], field: str) -> tuple[Any, str, str, int]:
    """Return ``(value, provenance, donor_origin, donor_override_revision)``."""
    overrides = parse_json_obj(duplicate.get("overrides"))
    donor_origin = str(duplicate.get("donor_origin") or "historical_snapshot")
    override_rev = int(duplicate.get("donor_override_revision") or 0)
    if field in overrides:
        return normalize_value(field, overrides.get(field)), "manual_override", donor_origin, override_rev
    dup_video = duplicate.get("video") if isinstance(duplicate.get("video"), dict) else {}
    return normalize_value(field, dup_video.get(field)), "identical_material_documented", donor_origin, override_rev


def _clean_donor_value(
    field: str,
    raw_val: Any,
    *,
    channel_names: set[str],
    approved_aliases: dict[str, str] | None,
) -> tuple[Any | None, int]:
    """Normalize and filter junk from a donor value; returns ``(value_or_none, junk_count)``."""
    if field == "studio":
        raw_val = normalize_studio(str(raw_val), approved_aliases)
    elif field in {"tags", "categories"}:
        cleaned_items, dropped = filter_junk_list_items(field, raw_val, channel_names=channel_names)
        if not cleaned_items:
            return None, dropped
        return cleaned_items, dropped
    junk, _reason = is_junk_value(
        field, raw_val, channel_names=channel_names, approved_aliases=approved_aliases
    )
    if junk:
        return None, 1
    return raw_val, 0


def _field_candidates(
    keeper: dict[str, Any],
    duplicates: list[dict[str, Any]],
    field: str,
    *,
    policy_enabled: bool,
    approved_aliases: dict[str, str] | None,
) -> tuple[dict[str, tuple[Any, str, str, dict[str, Any]]], list[dict[str, Any]], int, int]:
    """Collect valid inheritable candidates from identical duplicates.

    Returns ``(distinct_valid, review_suggestions, rejected_junk, deferred_no_proof)``.
    """
    distinct: dict[str, tuple[Any, str, str, dict[str, Any]]] = {}
    rejected_junk = 0
    deferred_no_proof = 0
    channel_names = {clean_scalar(keeper.get("channel_name"))}
    for dup in duplicates:
        dup_video = dup.get("video") if isinstance(dup.get("video"), dict) else {}
        ch = clean_scalar(dup_video.get("channel_name"))
        if ch:
            channel_names.add(ch)
    for dup in duplicates:
        rel = dup.get("relation")
        if rel is None:
            rel = classify_duplicate_relation(
                keeper, dup, visual_confirmed=bool(dup.get("visual_confirmed"))
            )
        policy_field = FIELD_POLICY_MAP.get(field)
        if not policy_enabled or policy_field is None or not may_inherit(rel.get("relation", ""), policy_field):
            deferred_no_proof += 1
            continue
        raw_val, provenance, donor_origin, donor_override_rev = _donor_effective_value(dup, field)
        if is_empty_value(field, raw_val):
            continue
        raw_val, junk_count = _clean_donor_value(
            field, raw_val, channel_names=channel_names, approved_aliases=approved_aliases
        )
        rejected_junk += junk_count
        if raw_val is None:
            continue
        key = (
            json.dumps(sorted(item.casefold() for item in parse_list(raw_val)), ensure_ascii=False)
            if field in LIST_FIELDS
            else clean_scalar(raw_val).casefold()
        )
        source_id = f"identical_duplicate:{dup['loser_id']}"
        evidence = {
            "relation": rel.get("relation"),
            "relation_reason": rel.get("reason"),
            "scene": rel.get("scene"),
            "loser_id": dup["loser_id"],
            "donor_provenance": provenance,
            "donor_origin": donor_origin,
            "donor_override_revision": donor_override_rev,
            "donor_value_hash": canonical_plan_hash({"field": field, "value": raw_val}),
            "policy_field": policy_field,
        }
        distinct.setdefault(key, (raw_val, source_id, provenance, evidence))
    return distinct, [], rejected_junk, deferred_no_proof


def plan_field_decision(
    keeper: dict[str, Any],
    duplicates: list[dict[str, Any]],
    field: str,
    *,
    policy_enabled: bool = True,
    approved_aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate one field on a keeper with strict safety, provenance, and relation checks."""
    if field == "performers":
        return {"action": "review_only", "reason": "human_only_cast_field", "rejected_junk": 0, "deferred_no_proof": 0}
    if field not in AUTO_ENRICHABLE_FIELDS:
        return {"action": "reject", "reason": "field_not_allowlisted", "rejected_junk": 0, "deferred_no_proof": 0}
    overrides = parse_json_obj(keeper.get("overrides"))
    if field in overrides:
        return {"action": "protected", "reason": "manual_override_present", "rejected_junk": 0, "deferred_no_proof": 0}

    current = normalize_value(field, keeper.get(field))
    current_empty = is_empty_value(field, current)
    distinct, _, rejected_junk, deferred_no_proof = _field_candidates(
        keeper, duplicates, field, policy_enabled=policy_enabled, approved_aliases=approved_aliases
    )
    if not distinct:
        reason = "deferred_no_identical_proof" if deferred_no_proof else ("rejected_junk" if rejected_junk else "no_candidate")
        return {"action": "noop", "reason": reason, "rejected_junk": rejected_junk, "deferred_no_proof": deferred_no_proof}

    if current_empty:
        if len(distinct) == 1:
            after_val, source, provenance, evidence = next(iter(distinct.values()))
            return {
                "action": "fill",
                "fill": {
                    "field": field,
                    "policy_field": FIELD_POLICY_MAP[field],
                    "before": current,
                    "after": after_val,
                    "source": source,
                    "provenance": provenance,
                    "evidence": evidence,
                    "reason": "filled_empty_from_identical_material",
                },
                "rejected_junk": rejected_junk,
                "deferred_no_proof": deferred_no_proof,
            }
        return {
            "action": "conflict",
            "conflict": {
                "video_id": keeper["id"],
                "field": field,
                "current": current,
                "candidates": [
                    {"value": val, "source": src, "provenance": prov, "evidence": ev}
                    for val, src, prov, ev in distinct.values()
                ],
                "requires_human_choice": True,
                "reason": "conflicting_identical_duplicate_values",
            },
            "rejected_junk": rejected_junk,
            "deferred_no_proof": deferred_no_proof,
        }

    # Existing non-empty value: never overwrite; ignore order/duplicates/subsets for sets.
    if field in LIST_FIELDS:
        conflicts = [
            {"value": val, "source": src, "provenance": prov, "evidence": ev}
            for val, src, prov, ev in distinct.values()
            if compare_set_field(current, val) == "disjoint_conflict"
        ]
        ignored_subsets = sum(
            1 for val, *_ in distinct.values()
            if compare_set_field(current, val) in {"equal", "subset"}
        )
        if not conflicts:
            return {
                "action": "noop",
                "reason": "ignored_equal_or_subset" if ignored_subsets else "existing_preserved",
                "ignored_subset": ignored_subsets,
                "rejected_junk": rejected_junk,
                "deferred_no_proof": deferred_no_proof,
            }
        return {
            "action": "conflict",
            "conflict": {
                "video_id": keeper["id"],
                "field": field,
                "current": current,
                "candidates": conflicts,
                "requires_human_choice": True,
                "reason": "duplicate_disagrees_with_existing",
            },
            "rejected_junk": rejected_junk,
            "deferred_no_proof": deferred_no_proof,
        }

    cur_key = clean_scalar(current).casefold()
    conflicts = [
        {"value": val, "source": src, "provenance": prov, "evidence": ev}
        for key, (val, src, prov, ev) in distinct.items()
        if key != cur_key
    ]
    if conflicts:
        return {
            "action": "conflict",
            "conflict": {
                "video_id": keeper["id"],
                "field": field,
                "current": current,
                "candidates": conflicts,
                "requires_human_choice": True,
                "reason": "duplicate_disagrees_with_existing",
            },
            "rejected_junk": rejected_junk,
            "deferred_no_proof": deferred_no_proof,
        }
    return {"action": "noop", "reason": "already_equal", "rejected_junk": rejected_junk, "deferred_no_proof": deferred_no_proof}


def plan_cast_review_suggestions(keeper: dict[str, Any], duplicates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Produce human-only cast suggestions from identical duplicates without auto-applying."""
    overrides = parse_json_obj(keeper.get("overrides"))
    if "performers" in overrides:
        return []
    existing = {item.casefold() for item in parse_list(keeper.get("performers"))}
    suggestions: list[dict[str, Any]] = []
    for dup in duplicates:
        rel = dup.get("relation")
        if rel is None:
            rel = classify_duplicate_relation(
                keeper, dup, visual_confirmed=bool(dup.get("visual_confirmed"))
            )
        if rel.get("relation") != IDENTICAL:
            continue
        raw_cast, provenance, _donor_origin, _override_rev = _donor_effective_value(dup, "performers")
        new_names = [name for name in parse_list(raw_cast) if name.casefold() not in existing]
        if new_names:
            suggestions.append({
                "video_id": keeper["id"],
                "field": "performers",
                "human_only": True,
                "suggested": new_names,
                "source": f"identical_duplicate:{dup['loser_id']}",
                "provenance": provenance,
                "reason": "human_review_required_cast_suggestion",
            })
    return suggestions


def plan_thumbnail_suggestion(keeper: dict[str, Any], duplicates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return a thumbnail review suggestion when image metrics prove a better copy."""
    overrides = parse_json_obj(keeper.get("overrides"))
    if "thumbnail" in overrides:
        return None
    keeper_url = clean_scalar(keeper.get("thumbnail"))
    keeper_entry = {
        "url": keeper_url,
        "source_video_id": keeper["id"],
        **(parse_json_obj(keeper.get("thumbnail_metrics"))),
    }
    keeper_assessment = assess_thumbnail(keeper_entry)
    dup_entries = []
    for dup in duplicates:
        dup_video = dup.get("video") if isinstance(dup.get("video"), dict) else {}
        rel = dup.get("relation")
        if rel is None:
            rel = classify_duplicate_relation(
                keeper, dup, visual_confirmed=bool(dup.get("visual_confirmed"))
            )
        if rel.get("relation") != IDENTICAL:
            continue
        dup_entries.append({
            "url": clean_scalar(dup_video.get("thumbnail")),
            "source_video_id": dup["loser_id"],
            **(parse_json_obj(dup.get("thumbnail_metrics"))),
        })
    best = pick_best_thumbnail([keeper_entry, *dup_entries])
    if best is None or best["source_video_id"] == keeper["id"] or best["url"] == keeper_url:
        return None
    if not keeper_assessment["measured"] and keeper_assessment["usable"]:
        return None
    return {
        "video_id": keeper["id"],
        "field": "thumbnail",
        "human_only": True,
        "current": keeper_url,
        "suggested": best["url"],
        "source": f"identical_duplicate:{best['source_video_id']}",
        "metrics": {
            "image_width": best["image_width"],
            "image_height": best["image_height"],
            "sharpness": best["sharpness"],
            "contrast": best["contrast"],
        },
        "reason": "review_only_thumbnail_policy_suggestion",
    }
