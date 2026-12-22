#!/usr/bin/env python3
"""Stage 6 CLI: read-only report/preview, explicit approve, hash-locked apply, safe rollback.

Usage:
    python3 tools/metadata_enrichment.py report [--scan-limit 200]
    python3 tools/metadata_enrichment.py preview --batch-id pilot-01 --limit 25 --scan-limit 200 --conflict-limit 50 [--approved-aliases aliases.json]
    python3 tools/metadata_enrichment.py approve --batch-id pilot-01 --expected-hash <sha256> --limit 25 [--approved-aliases aliases.json]
    python3 tools/metadata_enrichment.py apply --batch-id pilot-01 --plan-hash <sha256> [--queue-conflicts --proposal-limit 10]
    python3 tools/metadata_enrichment.py rollback --batch-id pilot-01

Approved aliases file format (UTF-8 JSON object):
    {"men at play": "MenAtPlay", "lucas ent": "Lucas Entertainment"}
Keys are normalized identically to ``common.metadata_enrichment_quality``;
non-object JSON, non-string or blank entries, and conflicting normalized keys are rejected.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402
from common.metadata_enrichment import (  # noqa: E402
    DEFAULT_CONFLICT_LIMIT,
    DEFAULT_MAX_DUPS_PER_KEEPER,
    DEFAULT_SCAN_LIMIT,
    DEFAULT_SUGGESTION_LIMIT,
    DEFAULT_VIDEO_LIMIT,
    apply_enrichment_batch,
    approve_enrichment_plan,
    compute_gap_report,
    plan_enrichment_batch,
    rollback_enrichment_batch,
)
from common.metadata_enrichment_quality import canonicalize_approved_aliases  # noqa: E402


def load_approved_aliases_file(path: str | None) -> dict[str, str] | None:
    """Load and validate a UTF-8 JSON studio alias map from a local file."""
    if path is None:
        return None
    raw_text = Path(path).read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in --approved-aliases file {path!r}: {exc.msg}") from exc
    return canonicalize_approved_aliases(parsed)


def _add_plan_args(parser: argparse.ArgumentParser, *, require_batch_id: bool) -> None:
    parser.add_argument("--batch-id", required=require_batch_id, default=None)
    parser.add_argument("--limit", "--video-limit", dest="video_limit", type=int, default=DEFAULT_VIDEO_LIMIT)
    parser.add_argument("--scan-limit", type=int, default=DEFAULT_SCAN_LIMIT)
    parser.add_argument("--conflict-limit", type=int, default=DEFAULT_CONFLICT_LIMIT)
    parser.add_argument("--suggestion-limit", type=int, default=DEFAULT_SUGGESTION_LIMIT)
    parser.add_argument("--max-dups-per-keeper", type=int, default=DEFAULT_MAX_DUPS_PER_KEEPER)
    parser.add_argument("--after-video-id", default=None)
    parser.add_argument("--video-id", action="append", default=None)
    parser.add_argument("--approved-aliases", default=None,
                        help="Path to UTF-8 JSON object mapping studio aliases to canonical names")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    report_cmd = sub.add_parser("report", help="Read-only global gap counts and bounded preview window")
    report_cmd.add_argument("--scan-limit", type=int, default=DEFAULT_SCAN_LIMIT)

    preview_cmd = sub.add_parser("preview", help="Read-only bounded preview returning plan_hash")
    _add_plan_args(preview_cmd, require_batch_id=False)

    approve_cmd = sub.add_parser("approve", help="Persist an immutable plan after verifying expected_hash")
    _add_plan_args(approve_cmd, require_batch_id=True)
    approve_cmd.add_argument("--expected-hash", required=True)

    apply_cmd = sub.add_parser("apply", help="Apply ONLY a persisted, hash-verified approved plan")
    apply_cmd.add_argument("--batch-id", required=True)
    apply_cmd.add_argument("--plan-hash", required=True)
    apply_cmd.add_argument("--queue-conflicts", action="store_true",
                           help="Explicitly queue approved conflicts (off by default)")
    apply_cmd.add_argument("--proposal-limit", type=int, default=0)

    rollback_cmd = sub.add_parser("rollback", help="Roll back untouched fields from one exact batch_id")
    rollback_cmd.add_argument("--batch-id", required=True)

    args = parser.parse_args(argv)
    if args.command == "apply" and args.queue_conflicts and int(args.proposal_limit or 0) <= 0:
        raise ValueError("--queue-conflicts requires --proposal-limit > 0.")
    aliases = (
        load_approved_aliases_file(args.approved_aliases)
        if args.command in {"preview", "approve"}
        else None
    )
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        if args.command == "report":
            output = compute_gap_report(conn, scan_limit=args.scan_limit)
        elif args.command == "preview":
            output = plan_enrichment_batch(
                conn,
                batch_id=args.batch_id,
                video_limit=args.video_limit,
                scan_limit=args.scan_limit,
                conflict_limit=args.conflict_limit,
                suggestion_limit=args.suggestion_limit,
                max_dups_per_keeper=args.max_dups_per_keeper,
                after_video_id=args.after_video_id,
                video_ids=args.video_id,
                approved_aliases=aliases,
            )
        elif args.command == "approve":
            preview = plan_enrichment_batch(
                conn,
                batch_id=args.batch_id,
                video_limit=args.video_limit,
                scan_limit=args.scan_limit,
                conflict_limit=args.conflict_limit,
                suggestion_limit=args.suggestion_limit,
                max_dups_per_keeper=args.max_dups_per_keeper,
                after_video_id=args.after_video_id,
                video_ids=args.video_id,
                approved_aliases=aliases,
            )
            output = approve_enrichment_plan(conn, preview, expected_hash=args.expected_hash)
        elif args.command == "apply":
            output = apply_enrichment_batch(
                conn,
                batch_id=args.batch_id,
                plan_hash=args.plan_hash,
                queue_conflicts=bool(args.queue_conflicts),
                proposal_limit=args.proposal_limit,
            )
        else:
            output = rollback_enrichment_batch(conn, batch_id=args.batch_id)
    finally:
        conn.close()
    print(json.dumps(output, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
