"""Report damaged performer identities and lost credits in the catalog.

The resolver has been repaired by hand for the same two kinds of damage: one
performer stored under two source identities (``fansdb:`` by name match,
``stashdb:`` by alias) and credit strings that keep a studio label glued to the
name. Both are silent until someone counts videos, so this module turns them
into a report the running worker can produce on a schedule as well as on
demand.

Every check is read-only and returns a count plus a sample.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from common import db
from common import performer_photos as performer_photo_files
from common.performers import (is_known_non_performer_label, is_non_performer_name,
                               strip_studio_prefix)

ERROR = "error"
WARNING = "warning"
INFO = "info"

DEFAULT_MAX_AGE_HOURS = 48


def _check(key: str, title: str, severity: str, count: int, details: list[dict],
           note: str = "") -> dict:
    entry = {"key": key, "title": title, "severity": severity, "count": count,
             "details": details}
    if note:
        entry["note"] = note
    return entry


def _duplicate_identities(conn, limit: int) -> dict:
    """One multi-word name stored under more than one canonical id.

    Mononyms are left out on purpose: ``Angel`` and ``Kris`` are different
    people sharing a short name, while a two-word name repeating across ids is
    the split that ``merge_performer_names.py --unify-split-identities`` fixes.
    """
    rows = conn.execute("""
        SELECT canonical_name, canonical_id, video_count
        FROM performer_stats
        WHERE array_length(string_to_array(btrim(canonical_name), ' '), 1) > 1
        ORDER BY canonical_name, canonical_id
    """).fetchall()
    grouped: dict[str, dict] = {}
    for name, canonical_id, videos in rows:
        entry = grouped.setdefault(name.lower(), {"name": name, "identities": []})
        entry["identities"].append({"id": canonical_id, "videos": int(videos)})
    split = [item for item in grouped.values() if len(item["identities"]) > 1]
    split.sort(key=lambda item: -sum(one["videos"] for one in item["identities"]))
    return _check("duplicate_identities", "Performers split across two identities", ERROR,
                  len(split), split[:limit])


def _studio_prefixed_names(conn, limit: int) -> dict:
    rows = conn.execute(
        "SELECT canonical_name FROM performer_stats ORDER BY canonical_name").fetchall()
    hits = []
    for (name,) in rows:
        stripped = strip_studio_prefix(name)
        if stripped != name:
            hits.append({"name": name, "suggested": stripped})
    return _check("studio_prefixed_names", "Performer names carrying a studio label", ERROR,
                  len(hits), hits[:limit])


def _known_names(conn) -> set[str]:
    known: set[str] = set()
    for name, search_names in conn.execute(
            "SELECT canonical_name, search_names FROM performer_stats").fetchall():
        known.add((name or "").strip().lower())
        for alias in search_names or ():
            known.add(alias.strip().lower())
    for (normalized,) in conn.execute(
            "SELECT normalized FROM performer_catalog_aliases").fetchall():
        if normalized:
            known.add(normalized.strip().lower())
    return known


def _unresolved_credits(conn, limit: int) -> dict:
    """Credits that no performer row or alias claims, so no profile ever shows them."""
    known = _known_names(conn)
    rows = conn.execute("""
        SELECT btrim(performer_name) AS name, count(*) AS videos
        FROM video_performers
        GROUP BY 1
        ORDER BY videos DESC, name
    """).fetchall()
    misses = [{"name": name, "videos": int(videos)} for name, videos in rows
              if name and name.lower() not in known
              and not is_non_performer_name(name)
              and not is_known_non_performer_label(name)]
    lost = sum(item["videos"] for item in misses)
    return _check("unresolved_credits", "Credits no performer profile claims", WARNING,
                  len(misses), misses[:limit], note=f"{lost} video credit(s) affected")


def _missing_photo_reason(
    name: str,
    flag: bool,
    index: dict,
    root: Path,
    ready: bool,
    conflicts: set[str],
    fallback_dir_cache: dict,
) -> str | None:
    lower = name.lower()
    if lower in conflicts:
        return "identity_conflict"
    if not ready:
        # Without a readable mount we cannot verify local files; preserve the
        # legacy flag based count instead of marking every profile missing.
        return "unverifiable" if flag else "no_artwork"
    resources = performer_photo_files.displayable_resources(index, name)
    if not resources:
        resources = performer_photo_files.fallback_displayable_resources(
            root, name, fallback_dir_cache, resolved_root=True,
        )
    if resources:
        return None
    if flag:
        return "unavailable_despite_flag"
    return "non_displayable_entries" if index.get(lower) else "no_artwork"


def _missing_photos(conn, limit: int, media_root=None) -> dict:
    """Profiles without a displayable local artwork, with indistinguishable reasons.

    The old query only counted ``NOT has_photo``, so an entry whose flag was true
    but pointed at a URL/missing file was invisible.  Categories are reported in
    the note and per-detail ``reason`` while the check stays INFO: artwork is an
    optional enrichment, not a mandatory intervention.
    """
    root = (
        Path(media_root).resolve()
        if media_root is not None
        else performer_photo_files.current_media_root()
    )
    ready = performer_photo_files.media_root_ready(root)
    tables = set(db.table_names(conn))
    profile_rows = conn.execute("""
        SELECT canonical_id, canonical_name, video_count, has_photo
        FROM performer_stats
        ORDER BY video_count DESC, canonical_name, canonical_id
    """).fetchall()
    names = [str(row[1] or "").strip() for row in profile_rows]
    if "performer_photos" in tables:
        index = performer_photo_files.load_photo_index(conn, None, root, verify_files=ready)
    else:
        index = {}
    shared_conflicts = performer_photo_files.shared_canonical_conflicts(conn, tables, names)
    name_only = [
        str(row[1] or "").strip() for row in profile_rows
        if str(row[0] or "").startswith("name:")
    ]
    alias_conflicts = (
        performer_photo_files.conflicting_alias_names(conn, tables, name_only)
        if name_only else set()
    )
    conflicts = shared_conflicts | alias_conflicts

    counts = {
        "no_artwork": 0,
        "non_displayable_entries": 0,
        "unavailable_despite_flag": 0,
        "identity_conflict": 0,
        "unverifiable": 0,
    }
    flagged_total = 0
    issues = []
    fallback_dir_cache: dict[Path, tuple[str, object]] = {}
    for canonical_id, raw_name, videos, has_photo in profile_rows:
        name = str(raw_name or "").strip()
        flag = bool(has_photo)
        reason = _missing_photo_reason(
            name, flag, index, root, ready, conflicts, fallback_dir_cache,
        )
        if reason is None:
            continue
        if reason == "unverifiable":
            counts["unverifiable"] += 1
            continue
        counts[reason] += 1
        issues.append({
            "name": name,
            "videos": int(videos),
            "reason": reason,
        })
        if flag:
            flagged_total += 1
    total = len(issues)
    note = (
        "Breakdown: no_artwork={no_artwork}, non_displayable_entries={non_displayable_entries}, "
        "unavailable_despite_flag={unavailable_despite_flag}, identity_conflict={identity_conflict}, "
        "unverifiable={unverifiable}; media_root={state}; flagged_present={flagged}"
    ).format(
        **counts,
        state="ready" if ready else "unverified",
        flagged=flagged_total,
    )
    return _check(
        "missing_photos",
        "Performers without artwork",
        INFO,
        total,
        issues[:max(1, limit)],
        note=note,
    )


def _as_datetime(value) -> datetime:
    """``common.db`` exposes timestamptz columns as epoch seconds."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def _stats_freshness(conn, max_age_hours: int) -> dict:
    """``performer_stats`` is a materialized snapshot; stale rows hide fixes."""
    meta = conn.execute(
        "SELECT refreshed_at, row_count FROM performer_stats_meta").fetchone()
    actual = int(conn.execute("SELECT count(*) FROM performer_stats").fetchone()[0])
    if not meta or not meta[0]:
        return _check("stats_freshness", "Performer stats snapshot freshness", WARNING, 1,
                      [{"problem": "performer_stats was never refreshed"}])
    refreshed_at = _as_datetime(meta[0])
    age_hours = (datetime.now(timezone.utc) - refreshed_at).total_seconds() / 3600
    problems = []
    if age_hours > max_age_hours:
        problems.append({"problem": "snapshot is stale",
                         "age_hours": round(age_hours, 1),
                         "max_age_hours": max_age_hours})
    if int(meta[1]) != actual:
        problems.append({"problem": "row_count disagrees with the table",
                         "row_count": int(meta[1]), "rows": actual})
    return _check("stats_freshness", "Performer stats snapshot freshness", WARNING,
                  len(problems), problems)


def build_report(conn, limit: int = 10, max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
                 media_root=None) -> dict:
    checks = [
        _duplicate_identities(conn, limit),
        _studio_prefixed_names(conn, limit),
        _unresolved_credits(conn, limit),
        _missing_photos(conn, limit, media_root=media_root),
        _stats_freshness(conn, max_age_hours),
    ]
    failing = [one for one in checks
               if one["severity"] in (ERROR, WARNING) and one["count"] > 0]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "checks": checks,
        "failing": len(failing),
    }


def summary_line(report: dict) -> str:
    """One log line: the failing checks with their counts."""
    if not report["failing"]:
        return "catalog audit: clean"
    parts = [f"{one['key']}={one['count']}" for one in report["checks"]
             if one["severity"] in (ERROR, WARNING) and one["count"] > 0]
    return f"catalog audit: {report['failing']} check(s) need attention ({', '.join(parts)})"


