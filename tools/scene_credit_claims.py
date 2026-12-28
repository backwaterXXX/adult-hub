#!/usr/bin/env python3
"""Preview or file the cast claims a proven scene match publishes by itself.

Usage:
    python3 tools/scene_credit_claims.py --stats
    python3 tools/scene_credit_claims.py                          # preview, writes nothing
    python3 tools/scene_credit_claims.py --apply --max-claims 3
    python3 tools/scene_credit_claims.py --apply --limit 200 --max-claims 3
    python3 tools/scene_credit_claims.py --apply --after telegram:123 --limit 200

``--limit`` is how many films one pass looks at and ``--max-claims`` is how many it may
file, so a small first batch does not have to mean a small scan. The pass resumes where
the previous one stopped (``meta.scene_credit_scan_after``) and rewinds after a sweep, so
the periodic loop reaches every film instead of rereading the newest ones.

A confirmed fingerprint scene match records the provider's own cast credit, and where
the provider's performer id resolves to exactly one active catalogue person, the credit
names that person rather than guessing from a name. This tool only files those claims in
the shared queue; the cast itself is written by the automation engine through
``auto_apply.confirmed_scene_credit``, which has to be switched on by an operator:

    python3 tools/catalog_automation.py --enable auto_apply.confirmed_scene_credit
    python3 tools/catalog_automation.py --apply --limit 3
    python3 tools/catalog_automation.py --revert <decision_id> --apply

Nothing here creates, merges, renames or removes a performer, and nothing removes a
name from a film: the engine appends and journals every write it makes. A film whose
cast a person edited by hand, a credit that carries no provider id, an id the catalogue
does not know or that answers to several people, and a claim somebody rejected are all
left out of the queue. The output is counters only - no titles, names or file paths.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.cast_merge import (  # noqa: E402
    SCENE_CAST_EVIDENCE_KEY, cast_names, flatten_name)
from common.scene_credits import (  # noqa: E402
    PROVEN_SCENE_SOURCE, RULE_ID, SOURCE, confirmed_credits, queue_confirmed_credits,
    rule_enabled)


def _stats(conn, *, sample: int = 2000) -> dict:
    """How much proven scene evidence there is, and how much of it is usable."""
    totals = conn.execute(
        "SELECT count(*),"
        " count(*) FILTER (WHERE coalesce(performer_resolution->>'status', '') = 'resolved'"
        "   AND coalesce(performer_resolution->>'source', '') = %s)"
        " FROM videos WHERE performer_resolution ? %s",
        (PROVEN_SCENE_SOURCE, SCENE_CAST_EVIDENCE_KEY)).fetchone()
    rows = conn.execute(
        "SELECT id, performers, scene_match_source, scene_match_external_id,"
        " performer_resolution FROM videos"
        " WHERE performer_resolution ? %s"
        "   AND coalesce(performer_resolution->>'status', '') = 'resolved'"
        "   AND coalesce(performer_resolution->>'source', '') = %s"
        " ORDER BY scene_matched_at DESC NULLS LAST, id ASC LIMIT %s",
        (SCENE_CAST_EVIDENCE_KEY, PROVEN_SCENE_SOURCE, max(1, min(int(sample), 20000)))).fetchall()

    films = credits = missing = 0
    for raw in rows:
        movie = {"id": raw[0], "performers": raw[1], "scene_match_source": raw[2],
                 "scene_match_external_id": raw[3], "performer_resolution": raw[4]}
        known = {flatten_name(name) for name in cast_names(movie["performers"])}
        positions = confirmed_credits(conn, movie)
        if positions:
            films += 1
            credits += len(positions)
            missing += sum(1 for entry in positions
                           if flatten_name(entry["performer_name"]) not in known)
    queue = conn.execute("SELECT count(*) FROM video_proposals WHERE source = %s"
                         " AND status = 'pending'", (SOURCE,)).fetchone()
    applied = conn.execute("SELECT count(*) FROM automation_decisions WHERE rule_id = %s"
                           " AND changed", (RULE_ID,)).fetchone()
    reverted = conn.execute("SELECT count(*) FROM automation_decisions WHERE rule_id = %s"
                            " AND outcome = 'reverted'", (RULE_ID,)).fetchone()
    from common.scene_credits import CURSOR_KEY, stored_cursor

    return {"rule_id": RULE_ID, "rule_enabled": rule_enabled(conn),
            "scan_cursor_key": CURSOR_KEY, "scan_cursor": stored_cursor(conn),
            "films_with_scene_credit": int(totals[0] or 0),
            "films_with_proven_scene_credit": int(totals[1] or 0),
            "sampled": len(rows), "deterministic_films": films,
            "deterministic_credits": credits, "credits_missing_from_cast": missing,
            "pending_claims": int(queue[0] or 0),
            "applied_writes": int(applied[0] or 0), "reverted_writes": int(reverted[0] or 0)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stats", action="store_true", help="Only count, queue nothing")
    parser.add_argument("--apply", action="store_true", help="File the claims in the queue")
    parser.add_argument("--limit", type=int, default=200,
                        help="Films to look at in this pass (the scan resumes where the "
                             "last pass stopped)")
    parser.add_argument("--max-claims", type=int, default=None,
                        help="File at most this many claims in this pass")
    parser.add_argument("--after", default=None, help="Resume after this film id")
    parser.add_argument("--sample", type=int, default=2000, help="Films --stats reads")
    parser.add_argument("--actor", default="cli", help="Who filed the claims")
    args = parser.parse_args(argv)

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        if args.stats:
            report = _stats(conn, sample=args.sample)
            conn.rollback()
            print(json.dumps({"ok": True, "mode": "stats", **report}, sort_keys=True))
            return 0
        with conn:
            report = queue_confirmed_credits(
                conn, dry_run=not args.apply, limit=args.limit, after_id=args.after,
                actor=args.actor, max_claims=args.max_claims)
            if not args.apply:
                conn.rollback()
        print(json.dumps({"ok": True, "mode": "apply" if args.apply else "dry_run",
                          **report}, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
