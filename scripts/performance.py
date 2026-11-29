#!/usr/bin/env python3
"""Show the slowest SQL statements and table scan pressure."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from common.db_performance import read_db_performance


def _db_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if url:
        return url.replace("@postgres:5432", "@127.0.0.1:5432")
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().replace("@postgres:5432", "@127.0.0.1:5432")
    raise SystemExit("DATABASE_URL is not set")


def _bytes(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if amount < 1024 or unit == "GB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} GB"


def print_report(report: dict) -> None:
    if not report.get("available"):
        print("Database performance data is unavailable.")
        return
    print(f"Database: {_bytes(report['database_bytes'])}")
    conns = report["connections"]
    print(f"Connections: active={conns['active']} known={conns['known']} total={conns['total']}")
    if report["statements_available"]:
        print("\nTop statements by total time:")
        print(f"{'total_ms':>12} {'mean_ms':>10} {'calls':>10}  query")
        for row in report["statements"]:
            print(f"{row['total_ms']:>12.1f} {row['mean_ms']:>10.2f} {row['calls']:>10}  {row['query'][:110]}")
    else:
        print("\npg_stat_statements is unavailable.")
    print("\nTables by sequential scan count:")
    print(f"{'table':40} {'seq':>8} {'idx':>8} {'live':>10} {'dead':>10} {'size':>10}")
    for row in report["tables"]:
        print(f"{row['name'][:40]:40} {row['seq_scan']:>8} {row['idx_scan']:>8} "
              f"{row['live_rows']:>10} {row['dead_rows']:>10} {_bytes(row['total_bytes']):>10}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    report = read_db_performance(_db_url(), limit=args.limit)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_report(report)
    return 0 if report.get("available") else 1


if __name__ == "__main__":
    raise SystemExit(main())
