#!/usr/bin/env python3
"""Database migrations and schema recreation CLI for Adult Hub.

Usage:
    python3 migrate_db.py status [--db-url URL]
    python3 migrate_db.py apply [--db-url URL]
    python3 migrate_db.py recreate [--db-url URL] [--yes]
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

from common.cli_env import load_dotenv_database_url
from common.cli_env import normalize_host_url as _normalize_host_url
from common.migrations import (
    MIGRATIONS,
    apply_migrations,
    get_migration_status,
    recreate_database,
)


def _resolve_url(args: argparse.Namespace) -> str:
    load_dotenv_database_url(BASE_DIR)
    url = (args.db_url or os.getenv("DATABASE_URL") or "").strip()
    if not url:
        print("DATABASE_URL is not configured (use --db-url or set DATABASE_URL)", file=sys.stderr)
        sys.exit(1)
    return _normalize_host_url(url)


def cmd_status(args: argparse.Namespace) -> int:
    url = _resolve_url(args)
    status = get_migration_status(url)

    print("Adult Hub Database Migrations Status")
    print("=" * 60)
    print(f"Target Database: {url.split('@')[-1] if '@' in url else url}")
    print(f"Current Version: {status.current_version}")
    if status.schema_is_newer:
        print("Status:          NEWER SCHEMA - this release cannot upgrade it")
    else:
        print(f"Status:          {'UP TO DATE' if status.is_up_to_date else f'{len(status.pending)} PENDING'}")
    if status.unknown_versions:
        chain_end = max(m.version for m in MIGRATIONS)
        chain_versions = {m.version for m in MIGRATIONS}
        print(
            "Unknown history:"
            f" {', '.join(str(version) for version in status.unknown_versions)}"
            f" (this release's chain ends at {chain_end})"
        )
        gaps = [version for version in status.unknown_versions if version not in chain_versions]
        if gaps:
            print(
                "                 note: "
                f"{', '.join(str(version) for version in gaps)} is in range but missing"
                " from this checkout's chain (e.g. a migration merged in parallel);"
                " 'apply' treats it as a leftover and drops its bookkeeping row."
            )
    if status.newer_versions:
        print(
            "                 these rows were written by a newer release: start that"
            " release instead. This migrator refuses to change the database and never"
            " deletes the rows, the objects or the data they describe."
        )
    elif status.unknown_versions:
        print(
            "                 leftovers of the pre-0.6.0 chain or renamed migrations:"
            " 'apply' drops that bookkeeping and re-runs the active steps."
        )
    print("-" * 60)
    print(f"{'Ver':<5} | {'Migration Name':<35} | {'Applied At'}")
    print("-" * 60)

    rows = [
        (record.version, record.name, str(record.applied_at)[:19])
        for record in status.applied
    ]
    rows.extend(
        (migration.version, migration.name, "[PENDING]")
        for migration in status.pending
    )
    for version, name, applied_at in sorted(rows):
        print(f"{version:<5} | {name:<35} | {applied_at}")

    print("=" * 60)
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    url = _resolve_url(args)
    print("Applying migrations to database...")
    try:
        applied = apply_migrations(url)
    except RuntimeError as exc:
        # A refusal is an answer, not a crash: print it without a traceback so a
        # Compose gate or an operator reads the reason and the next step.
        print(f"Cannot migrate this database: {exc}", file=sys.stderr)
        return 2
    if not applied:
        print("Database schema is already up to date. No migrations applied.")
    else:
        print(f"Successfully applied {len(applied)} migration(s):")
        for rec in applied:
            print(f"  + [{rec.version:04d}] {rec.name} (at {rec.applied_at})")
    return 0


def cmd_recreate(args: argparse.Namespace) -> int:
    url = _resolve_url(args)
    if not args.yes:
        confirm = input(
            f"WARNING: This will DROP ALL TABLES and recreate the schema on {url}.\n"
            "Are you sure you want to proceed? [y/N]: "
        )
        if confirm.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1

    print("Recreating database schema from scratch...")
    applied = recreate_database(url)
    print(f"Successfully recreated database and applied {len(applied)} migration(s):")
    for rec in applied:
        print(f"  + [{rec.version:04d}] {rec.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--db-url", default="", help="PostgreSQL connection URL (default: DATABASE_URL env)")

    parser = argparse.ArgumentParser(description="Adult Hub database migration and recreation manager", parents=[parent])
    subparsers = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = subparsers.add_parser("status", help="Show current migration status", parents=[parent])
    p_status.set_defaults(func=cmd_status)

    # apply
    p_apply = subparsers.add_parser("apply", help="Apply pending migrations", parents=[parent])
    p_apply.set_defaults(func=cmd_apply)

    # recreate
    p_recreate = subparsers.add_parser("recreate", help="Drop all tables and re-apply all migrations", parents=[parent])
    p_recreate.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_recreate.set_defaults(func=cmd_recreate)

    parsed = parser.parse_args(argv)
    return parsed.func(parsed)


if __name__ == "__main__":
    sys.exit(main())
