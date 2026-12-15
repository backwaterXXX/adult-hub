"""Presentation helpers for videos with incomplete or missing metadata (B1).

Provides deterministic, non-inventive fallback titles from source text,
filenames, and technical facts (duration, resolution), plus a lightweight
neutral SVG placeholder for cards without local artwork or pHash thumbnails.
"""

from __future__ import annotations

import re
from typing import Any

_VIDEO_EXTENSIONS_RE = re.compile(
    r"\.(?:mp4|mkv|avi|mov|wmv|m4v|webm|ts|flv|mpg|mpeg|3gp)$",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+|t\.me/\S+", re.IGNORECASE)
_MENTION_OR_TAG_RE = re.compile(r"(?:^|\s)[@#][A-Za-z0-9_]+")
_TECH_TOKENS_RE = re.compile(
    r"(?:\[(?:1080p|720p|480p|2160p|4k|uhd|hd|fhd|hevc|x264|x265|h264|h265|aac)\]"
    r"|\((?:1080p|720p|480p|2160p|4k|uhd|hd|fhd|hevc|x264|x265|h264|h265|aac)\)"
    r"|\b(?:1080p|720p|480p|2160p|4k|uhd|fhd|x264|x265|h\.?264|h\.?265|hevc|web-?dl|bluray|bdrip|hdrip)\b)",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_HAS_ALNUM_RE = re.compile(r"[A-Za-z0-9\u00C0-\u024F\u0400-\u04FF]{2,}")


def clean_source_text_title(source_text: str | None, *, max_length: int = 120) -> str | None:
    """Extract a clean, readable title line from raw Telegram/source caption text."""
    if not source_text or not isinstance(source_text, str):
        return None
    for raw_line in source_text.splitlines():
        line = _URL_RE.sub(" ", raw_line)
        line = _MENTION_OR_TAG_RE.sub(" ", line)
        line = _WHITESPACE_RE.sub(" ", line).strip(" -|•·:;,.")
        if not line or not _HAS_ALNUM_RE.search(line):
            continue
        if len(line) > max_length:
            cut = line[: max_length - 1].rsplit(" ", 1)[0].strip()
            line = (cut or line[: max_length - 1]).rstrip(" -|•·:;,.") + "…"
        return line
    return None


def clean_filename_title(source_filename: str | None, *, max_length: int = 120) -> str | None:
    """Turn a raw source filename into a readable title without inventing metadata."""
    if not source_filename or not isinstance(source_filename, str):
        return None
    base = source_filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()
    if not base:
        return None
    stem = _VIDEO_EXTENSIONS_RE.sub("", base)
    readable = re.sub(r"[._]+", " ", stem)
    stripped = _TECH_TOKENS_RE.sub(" ", readable)
    candidate = _WHITESPACE_RE.sub(" ", stripped).strip(" -|•·:;,.")
    if not _HAS_ALNUM_RE.search(candidate):
        candidate = _WHITESPACE_RE.sub(" ", readable).strip(" -|•·:;,.")
    if not candidate or not _HAS_ALNUM_RE.search(candidate):
        return None
    if len(candidate) > max_length:
        cut = candidate[: max_length - 1].rsplit(" ", 1)[0].strip()
        candidate = (cut or candidate[: max_length - 1]).rstrip(" -|•·:;,.") + "…"
    return candidate


def format_duration_compact(duration_seconds: int | None) -> str | None:
    """Format duration into a concise human-readable label like '42m' or '1h 15m'."""
    if duration_seconds is None or duration_seconds <= 0:
        return None
    total = int(duration_seconds)
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m" if minutes else f"{hours}h"
    if minutes > 0:
        return f"{minutes}m"
    return f"{seconds}s"


def format_resolution_label(height: int | None, width: int | None = None) -> str | None:
    """Return a concise resolution label such as '4K', '1080p', or '720p'."""
    h = int(height) if height and height > 0 else 0
    w = int(width) if width and width > 0 else 0
    if h >= 2000 or w >= 3800:
        return "4K"
    if h >= 1000:
        return "1080p"
    if h >= 700:
        return "720p"
    if h >= 460:
        return "480p"
    if h > 0:
        return f"{h}p"
    return None


def neutral_fallback_title(
    *,
    duration_seconds: int | None = None,
    height: int | None = None,
    width: int | None = None,
) -> str:
    """Build a neutral fallback title using only verified technical facts."""
    facts: list[str] = []
    res_label = format_resolution_label(height, width)
    if res_label:
        facts.append(res_label)
    dur_label = format_duration_compact(duration_seconds)
    if dur_label:
        facts.append(dur_label)
    if facts:
        return "Video · " + " · ".join(facts)
    return "Library Video"


def resolve_display_title(
    title: str | None,
    *,
    source_text: str | None = None,
    source_filename: str | None = None,
    duration_seconds: int | None = None,
    height: int | None = None,
    width: int | None = None,
) -> str:
    """Resolve the display title in strict B1 priority order without inventing metadata.

    Priority:
    1. Confirmed override / provider scene title (passed in as ``title``)
    2. Cleaned source caption/title (``source_text``)
    3. Readable filename (``source_filename``)
    4. Neutral fallback with verified technical facts (resolution / duration)
    """
    if title is not None:
        clean = str(title).strip()
        if clean:
            return clean
    from_source = clean_source_text_title(source_text)
    if from_source:
        return from_source
    from_file = clean_filename_title(source_filename)
    if from_file:
        return from_file
    return neutral_fallback_title(
        duration_seconds=duration_seconds,
        height=height,
        width=width,
    )


def neutral_video_placeholder_svg(*, label: str | None = None) -> bytes:
    """Return a clean, neutral SVG placeholder image for videos without artwork."""
    safe_label = ""
    if label:
        safe_label = (
            str(label)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )[:24]
    text_el = (
        f'<text x="320" y="232" text-anchor="middle" fill="#94a3b8" '
        f'font-family="system-ui,-apple-system,sans-serif" font-size="18" '
        f'font-weight="600">{safe_label}</text>'
        if safe_label
        else ""
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#0f172a"/><stop offset="100%" stop-color="#1e293b"/>'
        '</linearGradient></defs>'
        '<rect width="640" height="360" fill="url(#bg)"/>'
        '<circle cx="320" cy="164" r="38" fill="#334155" fill-opacity="0.7"/>'
        '<polygon points="309,146 309,182 341,164" fill="#cbd5e1"/>'
        f"{text_el}"
        "</svg>"
    )
    return svg.encode("utf-8")


def has_rich_metadata(item: Any) -> bool:
    """Return True when a VideoItem has editorial metadata beyond technical/source facts."""
    return bool(
        getattr(item, "performers", None)
        or getattr(item, "studio", None)
        or getattr(item, "categories", None)
        or getattr(item, "tags", None)
        or getattr(item, "plot", None)
    )
