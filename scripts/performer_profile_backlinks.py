#!/usr/bin/env python3
"""Operator surface for public profile backlinks (alias-backlink-2512).

The alias gate blocks a performer whenever another active catalogue row shares a
name or an alias. For a person who exists once per provider that refusal is wrong,
and both providers do publish the id-level proof - one profile naming the peer's own
provider id. This CLI is the acquirer that was missing:

* ``plan``    - read-only: which cross-provider candidate pairs exist, how many
  profile reads they need, and whether the attempt budget covers them;
* ``acquire`` - read those profiles through the official clients under a hard
  attempt budget, and report the classes: one-sided, mutual, incomplete, conflicts
  and many-to-one shapes. Needs ``--allow-network``; nothing is sent without it;
* ``record``  - hand the resulting ``profile_backlink_id`` claims to
  :func:`common.performer_identity_links.record_assertions` as ``proposed`` rows -
  the existing assertion path, unchanged. Dry run unless ``--apply --actor`` says
  otherwise; ``confirmed`` is never written from here.

Output is aggregates only: no names, no profile URLs, no catalogue ids, no unit
rows. A one-sided reading is reported as one-sided, and the gate column is labelled
for what it is - ``proposed`` evidence releases nothing today, so any change shown
under ``if_confirmed`` is a hypothetical for a reviewer to decide on, pair by pair.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - script entry convenience
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import db
from common.identity_link_loaders import load_identity_snapshot
from common.identity_links import analyze_identities, conflict_gate_impact
from common.performer_identity_links import (
    LINK_TABLE,
    record_assertions,
    table_exists,
)
from common.provider_profile_backlinks import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MIN_INTERVAL_SECONDS,
    ProfileAcquirer,
    RequestBudget,
    collect_profile_evidence,
    cross_provider_candidate_pairs,
)

STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "1s"
#: Profile reads are the scarce resource here; a run must never fan out past this.
DEFAULT_PAIR_CAP = 50


def _database_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    return url


def _open_read_only(conn: Any) -> None:
    conn.execute("BEGIN TRANSACTION READ ONLY")
    conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
    conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if str(conn.execute("SHOW transaction_read_only").fetchone()[0]) != "on":
        raise SystemExit("refusing to continue: transaction is not read-only")


def candidate_pairs_for_run(conn: Any, *, pair_cap: int) -> dict:
    """Cross-provider candidate twins, ordered, plus the counts behind them."""
    snapshot = load_identity_snapshot(conn)
    analysis = analyze_identities(snapshot["rows"], snapshot["evidence"],
                                  snapshot["alias_rows"])
    candidates = cross_provider_candidate_pairs(snapshot["rows"], analysis["pairs"])
    return {"rows": snapshot["rows"], "alias_rows": snapshot["alias_rows"],
            "alias_map": snapshot["alias_map"], "pairs": analysis["pairs"],
            "candidates": candidates[:max(0, int(pair_cap))],
            "candidate_pairs_total": len(candidates),
            "analysis_summary": analysis["summary"]["verdicts"]}


def gate_delta(report: dict, *, targets: list[str]) -> dict:
    """Gate impact of the acquisition, split into what is real and what is not.

    ``proposed`` rows are read by no gate, so ``as_recorded`` is the honest state
    after a record: still blocking. ``if_confirmed`` re-runs the same model as if an
    operator had confirmed every positive pair, which is the ceiling this evidence
    buys - not a result, and a one-sided claim does not become a record on its own.
    """
    positive = sorted({tuple(sorted((item.left_id, item.right_id)))
                       for item in report["items"]
                       if item.classification.get("supports")})
    base = {"targets": len(targets)}
    return {
        "as_recorded": {**base, "links": 0, **conflict_gate_impact(
            targets, report["rows"], report["alias_rows"], report["alias_map"],
            (), pair_classes=report["pairs"])},
        "if_confirmed_hypothetical": {**base, "links": len(positive), **conflict_gate_impact(
            targets, report["rows"], report["alias_rows"], report["alias_map"],
            positive, pair_classes=report["pairs"])},
    }


def _acquirer(*, max_attempts: int, min_interval: float) -> ProfileAcquirer:
    return ProfileAcquirer(budget=RequestBudget(max_attempts=max_attempts,
                                                min_interval_seconds=min_interval))


def _report(conn: Any, *, command: str, pair_cap: int, allow_network: bool,
            max_attempts: int, min_interval: float, applying: bool) -> dict:
    prepared = candidate_pairs_for_run(conn, pair_cap=pair_cap)
    body: dict[str, Any] = {
        "command": command,
        "mode": "write" if applying else "dry_run",
        "network": bool(allow_network),
        "candidate_pairs_total": prepared["candidate_pairs_total"],
        "candidate_pairs_selected": len(prepared["candidates"]),
        "profile_reads_planned": min(len(prepared["candidates"]) * 2, max_attempts),
        "attempt_budget": max_attempts,
        "budget_covers_plan": len(prepared["candidates"]) * 2 <= max_attempts,
    }
    if not prepared["candidates"]:
        return {**body, "classes": {}, "assertions": 0,
                "note": "no cross-provider candidate pairs to read"}
    if not allow_network:
        return {**body, "classes": {}, "assertions": 0,
                "note": "plan only: no outbound request was made"}
    result = collect_profile_evidence(
        prepared["rows"], prepared["candidates"],
        acquirer=_acquirer(max_attempts=max_attempts, min_interval=min_interval))
    body["classes"] = result["classes"]
    body["stats"] = result["stats"]
    body["assertions"] = len(result["assertions"])
    body["proposed_kinds"] = {
        polarity: sum(1 for item in result["assertions"] if item["polarity"] == polarity)
        for polarity in ("supports", "contradicts")}
    body["gate"] = gate_delta({**prepared, "items": result["items"]},
                              targets=_auto_targets(conn))
    body["_prepared"] = prepared
    body["_result"] = result
    return body


def _auto_targets(conn: Any) -> list[str]:
    from scripts.identity_links_dryrun import load_auto_targets

    return load_auto_targets(conn)


def _summary(payload: dict) -> dict:
    """Drop unit-bearing values before anything is printed or written."""
    return {key: value for key, value in payload.items() if not key.startswith("_")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db-url", default=None, help="PostgreSQL DSN (default: DATABASE_URL)")
    parser.add_argument("command", choices=("plan", "acquire", "record"))
    parser.add_argument("--pair-cap", type=int, default=DEFAULT_PAIR_CAP,
                        help=f"candidate pairs per run (default {DEFAULT_PAIR_CAP})")
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS,
                        help=f"hard cap on outbound attempts (default {DEFAULT_MAX_ATTEMPTS})")
    parser.add_argument("--min-interval", type=float, default=DEFAULT_MIN_INTERVAL_SECONDS,
                        help="seconds between outbound attempts")
    parser.add_argument("--allow-network", action="store_true",
                        help="permit outbound profile reads (plan never reads)")
    parser.add_argument("--actor", default=None, help="operator name, required for --apply")
    parser.add_argument("--apply", action="store_true",
                        help="write proposed rows (default: dry run)")
    parser.add_argument("--json-out", default=None,
                        help="private path for aggregate JSON (0600); stdout stays aggregate")
    args = parser.parse_args(argv)

    if args.command == "plan":
        allow_network = False
    elif not args.allow_network:
        raise SystemExit("acquire and record read provider profiles; "
                         "pass --allow-network to permit the outbound budget")
    else:
        allow_network = True
    if args.command == "record" and args.apply and not str(args.actor or "").strip():
        raise SystemExit("record --apply needs --actor")

    conn = db.connect(args.db_url or _database_url())
    applying = args.command == "record" and bool(args.apply)
    try:
        if not applying:
            _open_read_only(conn)
        elif not table_exists(conn, LINK_TABLE):
            raise SystemExit(f"{LINK_TABLE} is missing: apply migrations before recording")
        body = _report(conn, command=args.command, pair_cap=args.pair_cap,
                       allow_network=allow_network, max_attempts=args.max_attempts,
                       min_interval=args.min_interval, applying=applying)
        result = body.pop("_result", None)
        prepared = body.pop("_prepared", None)
        del prepared
        if args.command == "record" and result is not None:
            stats = record_assertions(conn, result["assertions"], actor=args.actor,
                                      dry_run=not args.apply)
            body["record"] = {"mode": "write" if args.apply else "dry_run", **stats}
            if args.apply:
                conn.commit()
            else:
                conn.rollback()
        else:
            conn.rollback()
        payload = _summary(body)
        rendered = json.dumps(payload, indent=2, sort_keys=True)
        print(rendered)
        if args.json_out:
            path = Path(args.json_out)
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            with open(os.open(path, flags, 0o600), "w", encoding="utf-8") as handle:
                handle.write(rendered + "\n")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
