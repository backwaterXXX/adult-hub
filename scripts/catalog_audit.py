#!/usr/bin/env python3
"""Audit the catalog for damaged performer identities and lost credits.

Run it from the host with ``make audit``; the sync worker runs the same report
on the ``catalog-audit`` system schedule and keeps the JSON under ``/data``.
``--strict`` turns the report into a gate, ``--json`` feeds a dashboard.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from common import db
from common.catalog_audit import DEFAULT_MAX_AGE_HOURS, build_report


def _print_details(entry: dict) -> None:
    for row in entry["details"]:
        if entry["key"] == "duplicate_identities":
            ids = ", ".join(f"{one['id']} ({one['videos']})" for one in row["identities"])
            print(f"    {row['name']}: {ids} [{row['basis']}]")
        elif entry["key"] == "studio_prefixed_names":
            print(f"    {row['name']} -> {row['suggested']}")
        elif entry["key"] in {"missing_photos", "unresolved_credits",
                              "unresolved_credits_inactive"}:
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=10, help="sample rows per check")
    ap.add_argument("--max-age-hours", type=int, default=DEFAULT_MAX_AGE_HOURS,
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
