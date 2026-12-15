"""Explainable, multi-signal related-video ranking (B2).

Uses only verified catalog metadata, source/channel context, and voluntary
user preferences. Never uses face embeddings, unrecognized faces, biometric
suggestions, or inferred personal traits.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

_TOKEN_RE = re.compile(r"[a-z0-9\u00C0-\u024F]{3,}", re.IGNORECASE)
_SERIES_PREFIX_RE = re.compile(
    r"^(?P<prefix>.+?)\s*(?:[-:|#]\s*(?:part|pt|ep|episode|vol|volume|scene|sc)?\s*\d+|"
    r"\b(?:part|pt|ep|episode|vol|volume)\s*\d+)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "into", "her", "his",
    "she", "him", "you", "your", "are", "was", "were", "has", "have", "had",
    "part", "episode", "scene", "video", "film", "movie", "full", "xxx", "hd",
    "1080p", "720p", "2160p", "4k", "mp4", "mkv", "avi",
})


def tokenize_text(text: str | None) -> set[str]:
    """Extract normalized meaningful tokens for title/plot similarity."""
    if not text or not isinstance(text, str):
        return set()
    return {
        tok.casefold()
        for tok in _TOKEN_RE.findall(text)
        if tok.casefold() not in _STOPWORDS
    }


def extract_series_key(title: str | None) -> str:
    """Extract a normalized series/collection prefix when a title has part/episode markers."""
    if not title or not isinstance(title, str):
        return ""
    match = _SERIES_PREFIX_RE.match(title.strip())
    if not match:
        return ""
    prefix = re.sub(r"[^a-z0-9\u00C0-\u024F]+", " ", match.group("prefix").casefold()).strip()
    return prefix if len(prefix) >= 4 else ""


def extract_video_features(
    item: Any,
    *,
    external_id: str | None = None,
) -> dict[str, Any]:
    """Build a lightweight feature dict from a serialized VideoItem."""
    performers = {
        p.id.strip().casefold()
        for p in (getattr(item, "performers", None) or [])
        if getattr(p, "id", None) and str(p.id).strip()
    }
    categories = {
        c.strip().casefold()
        for c in (getattr(item, "categories", None) or [])
        if c and str(c).strip()
    }
    tags = {
        t.strip().casefold()
        for t in (getattr(item, "tags", None) or [])
        if t and str(t).strip()
    }
    studio = (getattr(item, "studio", None) or "").strip().casefold()
    channel = (getattr(item, "channel_name", None) or "").strip().casefold()
    title = getattr(item, "title", None) or ""
    plot = getattr(item, "plot", None) or ""
    duration = int(getattr(item, "duration_seconds", 0) or 0)
    return {
        "performers": performers,
        "categories": categories,
        "tags": tags,
        "studio": studio,
        "channel": channel,
        "title_tokens": tokenize_text(title),
        "plot_tokens": tokenize_text(plot),
        "series": extract_series_key(title),
        "external_id": (external_id or "").strip().casefold(),
        "duration": duration,
        "norm_title": re.sub(r"[^a-z0-9\u00C0-\u024F]+", " ", title.casefold()).strip(),
    }


def _score_text_signals(
    target: Mapping[str, Any],
    candidate: Mapping[str, Any],
    reasons: list[str],
) -> int:
    score = 0
    t_title, c_title = target["title_tokens"], candidate["title_tokens"]
    if t_title and c_title:
        shared_title = t_title & c_title
        union_title = t_title | c_title
        jaccard = len(shared_title) / len(union_title) if union_title else 0.0
        if len(shared_title) >= 2 or (len(shared_title) == 1 and jaccard >= 0.34):
            score += 6 if jaccard >= 0.45 else 3
            reasons.append("Podobny tytuł")

    shared_plot = target["plot_tokens"] & candidate["plot_tokens"]
    if len(shared_plot) >= 2:
        score += min(4, len(shared_plot))
        if "Podobny tytuł" not in reasons:
            reasons.append("Podobny opis")
    return score


def _score_catalog_signals(
    target: Mapping[str, Any],
    candidate: Mapping[str, Any],
    reasons: list[str],
) -> int:
    score = 0
    shared_perf = target["performers"] & candidate["performers"]
    if shared_perf:
        score += min(28, 14 * len(shared_perf))
        reasons.append("Ten sam wykonawca")

    same_series = bool(
        (target["series"] and target["series"] == candidate["series"])
        or (target["external_id"] and target["external_id"] == candidate["external_id"])
    )
    if same_series:
        score += 12
        reasons.append("Ta sama seria")

    if target["studio"] and target["studio"] == candidate["studio"]:
        score += 8
        reasons.append("To samo studio")

    shared_cats = target["categories"] & candidate["categories"]
    if shared_cats:
        score += min(8, 4 * len(shared_cats))
        reasons.append("Ta sama kategoria")

    shared_tags = target["tags"] & candidate["tags"]
    if shared_tags:
        score += min(9, 3 * len(shared_tags))
        reasons.append("Podobne tagi")
    return score


def score_related_candidate(
    target: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    favorite_profile: tuple[set[str], set[str], set[str], set[str]] | None = None,
    watch_profile: tuple[set[str], set[str], set[str], set[str]] | None = None,
) -> tuple[int, list[str]]:
    """Score a candidate video against the target and return (score, explainable_reasons).

    Duration proximity is used strictly as a weak tie-breaker when at least one
    content or source signal already matched.
    """
    reasons: list[str] = []
    score = _score_catalog_signals(target, candidate, reasons)
    score += _score_text_signals(target, candidate, reasons)

    if target["channel"] and target["channel"] == candidate["channel"]:
        score += 3
        if not reasons:
            reasons.append("Ten sam kanał")

    if score <= 0:
        return 0, []

    # Weak auxiliary duration signal — never standalone proof of similarity.
    t_dur, c_dur = target["duration"], candidate["duration"]
    if t_dur > 0 and c_dur > 0 and abs(t_dur - c_dur) / max(t_dur, c_dur) <= 0.25:
        score += 1

    if favorite_profile is not None and _matches_profile(candidate, favorite_profile):
        score += 2
    if watch_profile is not None and _matches_profile(candidate, watch_profile):
        score += 1

    return score, reasons[:3]


def _matches_profile(
    features: Mapping[str, Any],
    profile: tuple[set[str], set[str], set[str], set[str]],
) -> bool:
    return bool(
        (features["performers"] & profile[0])
        or (features["categories"] & profile[1])
        or (features["tags"] & profile[2])
        or (features["studio"] and features["studio"] in profile[3])
    )


def _scene_key_for(feat: Mapping[str, Any]) -> str:
    if feat["external_id"]:
        return feat["external_id"]
    return f"{feat['studio']}|{feat['norm_title']}" if feat["norm_title"] else ""


def diversify_and_rank(
    scored_rows: Sequence[tuple[bool, int, str, str, list[str], Mapping[str, Any]]],
    *,
    limit: int,
) -> list[tuple[str, list[str]]]:
    """Select top ``limit`` items while avoiding duplicate scenes and monolithic runs.

    Each input tuple is:
    ``(is_watched, score, date_added, video_id, reasons, features)``.
    """
    ordered = sorted(scored_rows, key=lambda r: r[3])
    ordered = sorted(ordered, key=lambda r: r[2], reverse=True)
    ordered = sorted(ordered, key=lambda r: (r[0], -r[1]))

    selected: list[tuple[str, list[str]]] = []
    deferred: list[tuple[str, list[str]]] = []
    seen_scene_keys: set[str] = set()
    studio_counts: dict[str, int] = {}
    channel_counts: dict[str, int] = {}

    for _watched, _score, _date, vid, reasons, feat in ordered:
        scene_key = _scene_key_for(feat)
        if scene_key and scene_key in seen_scene_keys:
            continue
        if scene_key:
            seen_scene_keys.add(scene_key)

        studio, channel = feat["studio"], feat["channel"]
        if (studio and studio_counts.get(studio, 0) >= 3) or (not studio and channel and channel_counts.get(channel, 0) >= 4):
            deferred.append((vid, reasons))
            continue

        if studio:
            studio_counts[studio] = studio_counts.get(studio, 0) + 1
        if channel:
            channel_counts[channel] = channel_counts.get(channel, 0) + 1
        selected.append((vid, reasons))
        if len(selected) >= limit:
            return selected

    return (selected + deferred)[:limit]
