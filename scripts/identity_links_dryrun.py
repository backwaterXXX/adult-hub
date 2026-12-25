"""Dry-run CLI: StashDB/FansDB identity duplicate recognition, aggregates only.

Opens the database READ ONLY with timeouts, loads the identity snapshot, runs
:func:`common.identity_links.analyze_identities` and the conflict-gate impact
model, and evaluates the writer's own alias gate twice per target - with and
without ``performer_identity_links`` attribution - so the reported difference is
the measured effect of the flag. Prints aggregate JSON and rolls the transaction
back.  It never writes, merges, flags or changes any gate, and it never prints
unit-level rows: the output contains counts and class names only.

Usage: python scripts/identity_links_dryrun.py --db-url "$DATABASE_URL"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover - script entry convenience
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.identity_link_loaders import load_identity_snapshot
from common.identity_links import (
    analyze_identities,
    conflict_gate_impact,
    linked_pairs,
)

STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "1s"
#: The live-gate twin evaluates one target with three indexed reads; the cap
#: keeps a production dry run inside a bounded number of statements.
LIVE_GATE_TARGET_CAP = 500


def load_auto_targets(conn) -> list[str]:
    """Performer ids referenced by auto face-cast decisions (deduplicated)."""
    return [str(row[0]) for row in conn.execute("""
        SELECT DISTINCT performer_id FROM video_face_decisions
        WHERE level = 'auto' AND performer_id IS NOT NULL
        ORDER BY performer_id
    """).fetchall()]


def live_gate_view(conn, targets: list[str], *, use_links: bool) -> dict:
    """The writer's own verdict per target, with and without link attribution.

    Counts only. ``without_links`` is the behaviour in production today, so the
    difference between the two views is the measured effect of the flag - on the
    real catalogue, not on a model of it.
    """
    from common.identity_links import conflict_hits_for_connection

    scoped = targets[:LIVE_GATE_TARGET_CAP]
    blocking: dict[str, int] = {}
    released: dict[str, int] = {}
    blocked_rows = mirrors = truncated_rows = 0
    for target in scoped:
        report = conflict_hits_for_connection(conn, target, use_links=use_links)
        if report["err"] == "ambiguous_performer_alias":
            blocked_rows += 1
        if report["aggregate"]["truncated"]:
            truncated_rows += 1
        for hit in report["hits"]:
            if hit["explained_by"] == "confirmed_identity_link":
                released[hit["kind"]] = released.get(hit["kind"], 0) + 1
            elif hit["explained_by"] == "name_duplicate":
                mirrors += 1
            elif hit["explained_by"] is None:
                blocking[hit["kind"]] = blocking.get(hit["kind"], 0) + 1
    return {"targets": len(scoped), "targets_available": len(targets),
            "rows_blocked": blocked_rows, "blocking_kinds": dict(sorted(blocking.items())),
            "released_kinds": dict(sorted(released.items())),
            "self_name_mirrors": mirrors, "truncated_rows": truncated_rows,
            "link_evidence": bool(use_links)}


def build_report(conn) -> dict:
    snapshot = load_identity_snapshot(conn)
    analysis = analyze_identities(snapshot["rows"], snapshot["evidence"],
                                  snapshot["alias_rows"])
    links = set(linked_pairs(analysis["pairs"]))
    targets = load_auto_targets(conn)
    impact = conflict_gate_impact(targets, snapshot["rows"], snapshot["alias_rows"],
                                  snapshot["alias_map"], links,
                                  pair_classes=analysis["pairs"])
    return {"mode": "dry_run", "analysis": analysis["summary"],
            "dropped_evidence": analysis["dropped_evidence"],
            "journal": snapshot["journal_stats"], "gate_impact": impact,
            "identity_links": {"loaded": snapshot["durable_links"],
                               "table": snapshot["link_counters"]},
            "live_gate": {"without_links": live_gate_view(conn, targets, use_links=False),
                          "with_links": live_gate_view(conn, targets, use_links=True)}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db-url", required=True, help="PostgreSQL DSN (read-only use)")
    args = parser.parse_args(argv)

    import psycopg
    with psycopg.connect(args.db_url, connect_timeout=10) as conn:
        conn.execute("BEGIN TRANSACTION READ ONLY")
        conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
        conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        if str(conn.execute("SHOW transaction_read_only").fetchone()[0]) != "on":
            raise SystemExit("refusing to continue: transaction is not read-only")
        report = build_report(conn)
        conn.rollback()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
