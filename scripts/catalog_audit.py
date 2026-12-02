#!/usr/bin/env python3
"""Audit the catalog for damaged performer identities and lost credits.

The resolver has been fixed for the same class of damage twice: one performer
stored under two source identities (``fansdb:`` by name match, ``stashdb:`` by
alias) and credit strings that keep a studio label glued to the name. Both were
repaired after the fact, so this report turns them into something checkable
instead of something someone notices later.

Every check is read-only and reports a count plus a sample, so ``--strict`` can
gate a deploy and ``--json`` can feed a dashboard.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from common import db
from common.performers import (is_known_non_performer_label, is_non_performer_name,
                               strip_studio_prefix)

ERROR = "error"
WARNING = "warning"
INFO = "info"

_DEFAULT_MAX_AGE_HOURS = 48


def _load_local_dotenv() -> None:
    """Make a host-side ``make audit`` work without exporting .env."""
    if os.getenv("DATABASE_URL"):
        return
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "DATABASE_URL":
            os.environ.setdefault(key.strip(), value.strip())


def _db_url() -> str:
    _load_local_dotenv()
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    return url.replace("@postgres:5432", "@127.0.0.1:5432")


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


def _missing_photos(conn, limit: int) -> dict:
    total = conn.execute(
        "SELECT count(*) FROM performer_stats WHERE NOT has_photo").fetchone()[0]
    rows = conn.execute("""
        SELECT canonical_name, video_count FROM performer_stats
        WHERE NOT has_photo
        ORDER BY video_count DESC, canonical_name
        LIMIT %s
    """, (max(1, limit),)).fetchall()
    return _check("missing_photos", "Performers without artwork", INFO, int(total),
                  [{"name": name, "videos": int(videos)} for name, videos in rows])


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


def build_report(conn, limit: int = 10, max_age_hours: int = _DEFAULT_MAX_AGE_HOURS) -> dict:
    checks = [
        _duplicate_identities(conn, limit),
        _studio_prefixed_names(conn, limit),
        _unresolved_credits(conn, limit),
        _missing_photos(conn, limit),
        _stats_freshness(conn, max_age_hours),
    ]
    failing = [one for one in checks
               if one["severity"] in (ERROR, WARNING) and one["count"] > 0]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "checks": checks,
        "failing": len(failing),
    }


def _print_details(entry: dict) -> None:
    for row in entry["details"]:
        if entry["key"] == "duplicate_identities":
            ids = ", ".join(f"{one['id']} ({one['videos']})" for one in row["identities"])
            print(f"    {row['name']}: {ids}")
        elif entry["key"] == "studio_prefixed_names":
            print(f"    {row['name']} -> {row['suggested']}")
        elif entry["key"] == "missing_photos":
            print(f"    {row['name']} ({row['videos']} videos)")
        elif entry["key"] == "unresolved_credits":
            print(f"    {row['name']} ({row['videos']} videos)")
        else:
            print(f"    {row}")


def print_report(report: dict) -> None:
    print(f"Catalog audit — {report['generated_at']}")
    for entry in report["checks"]:
        flag = entry["severity"].upper()
        print(f"[{flag:7}] {entry['title']}: {entry['count']}")
        if entry.get("note"):
            print(f"    {entry['note']}")
        _print_details(entry)
    print()
    print("OK: no errors or warnings" if not report["failing"]
          else f"{report['failing']} check(s) need attention")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=10, help="sample rows per check")
    ap.add_argument("--max-age-hours", type=int, default=_DEFAULT_MAX_AGE_HOURS,
                    help="how old the performer_stats snapshot may be")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a report")
    ap.add_argument("--strict", action="store_true",
                    help="exit non-zero when an error or warning check is non-empty")
    args = ap.parse_args()

    conn = db.connect(_db_url())
    try:
        report = build_report(conn, args.limit, args.max_age_hours)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_report(report)
    if args.strict and report["failing"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
