"""Where a month of automation money and attention actually goes.

``night_simulation.py`` answers "how much happened". This tool answers the next
question, which is the one that decides whether the owner can ignore the panel for a
month: of all those decisions, how many are *new work*, how many are the same claim
looked at again, how many collapse into one row a person reads, and how many are
problems rather than suggestions.

It reads a database the simulation left behind, so the numbers come from rows and not
from counters the run accumulated itself:

* **decisions** - every evaluation the engine recorded (``automation_decisions``);
* **unique claims** - distinct proposals behind those decisions;
* **re-evaluations** - decisions minus unique claims, i.e. the same claim looked at
  again because the clock moved, the source came back or a rule changed;
* **rows a person would read** - distinct rule ids per day, which is how the panel
  groups them, against the number of claims behind those rows;
* **classes** - each rule is classified by ``common.automation_attention``, the same
  table the panel uses, so a problem here is a problem there.

Read-only. It refuses any database whose name does not start with the simulation
prefix, and it never writes.

    cd /path/to/checkout && PYTHONPATH=. python tools/review_cost_breakdown.py \\
        --db-url postgresql://test:test@127.0.0.1:55442/ah_review_a_sim \\
        --sim-json /tmp/night.json --out /tmp/breakdown.json
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from typing import Any, Iterable

SAFE_PREFIXES = ("ah_night_a", "ah_review_a")

if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

from common import automation_attention, db  # noqa: E402


def _one(conn, sql: str, params: Iterable[Any] = ()) -> int:
    row = conn.execute(sql, tuple(params)).fetchone()
    return int(row[0] or 0) if row else 0


def _rows(conn, sql: str, params: Iterable[Any] = ()) -> list[tuple]:
    return list(conn.execute(sql, tuple(params)).fetchall())


def decisions_by_rule(conn) -> list[dict[str, Any]]:
    """Every rule, what it decided, and how often it was asked the same thing twice."""
    rows = _rows(conn, """
        SELECT d.rule_id,
               count(*) AS decisions,
               count(DISTINCT d.proposal_id) AS claims,
               count(*) FILTER (WHERE d.outcome = 'applied') AS applied,
               count(*) FILTER (WHERE d.outcome = 'closed') AS closed,
               count(*) FILTER (WHERE d.outcome = 'queued_for_review') AS queued,
               count(*) FILTER (WHERE d.outcome = 'deferred') AS deferred,
               count(*) FILTER (WHERE d.outcome = 'rejected') AS rejected,
               count(*) FILTER (WHERE d.outcome = 'failed') AS failed,
               count(*) FILTER (WHERE d.changed) AS changed
        FROM automation_decisions d
        GROUP BY d.rule_id
        ORDER BY count(*) DESC""")
    out = []
    for (rule_id, decisions, claims, applied, closed, queued, deferred, rejected,
         failed, changed) in rows:
        decisions = int(decisions)
        claims = int(claims)
        out.append({
            "rule_id": str(rule_id),
            "class": automation_attention.classify(str(rule_id)),
            "decisions": decisions,
            "claims": claims,
            "reevaluations": max(0, decisions - claims),
            "applied": int(applied), "closed": int(closed), "queued_for_review": int(queued),
            "deferred": int(deferred), "rejected": int(rejected), "failed": int(failed),
            "changed": int(changed),
        })
    return out


#: The same question the panel asks: does the film this claim is about still carry a
#: cast? A withheld name is an addition while it does, and the only record of the cast
#: when it does not.
_NO_CAST_SQL = ("coalesce(jsonb_array_length(coalesce(v.performers, '[]'::jsonb)), 0) = 0")


def unsafe_cast_conflicts(conn) -> dict[str, int]:
    """Withheld-cast claims whose film has no cast left, so the panel must show them."""
    row = conn.execute(
        "SELECT count(*), count(DISTINCT d.proposal_id)"
        " FROM automation_decisions d LEFT JOIN videos v ON v.id = d.video_id"
        f" WHERE d.rule_id = 'review.cast_conflict' AND {_NO_CAST_SQL}").fetchone()
    return {"decisions": int(row[0] or 0), "claims": int(row[1] or 0)}


def new_claims_by_day(conn) -> list[dict[str, Any]]:
    """Claims by the day they were first decided, split by class.

    A claim decided on day 3 and again on day 9 is new work once. Counting decisions
    instead is what made the queue look like a hundred tasks a day.
    """
    rows = _rows(conn, """
        WITH firsts AS (
            SELECT d.rule_id, d.proposal_id, d.video_id, min(d.at) AS first_at
            FROM automation_decisions d
            WHERE d.proposal_id IS NOT NULL
            GROUP BY d.rule_id, d.proposal_id, d.video_id)
        SELECT date_trunc('day', f.first_at)::date AS day, f.rule_id, count(*),
               count(*) FILTER (WHERE f.rule_id = 'review.cast_conflict'
                                AND coalesce(jsonb_array_length(
                                        coalesce(v.performers, '[]'::jsonb)), 0) = 0)
        FROM firsts f LEFT JOIN videos v ON v.id = f.video_id
        GROUP BY 1, 2 ORDER BY 1""")
    days: dict[str, dict[str, int]] = {}
    for day, rule_id, count, unsafe in rows:
        bucket = days.setdefault(str(day), {"required": 0, "optional": 0, "waiting": 0})
        kind = automation_attention.classify(str(rule_id))
        bucket[kind] += int(count)
        if int(unsafe or 0) and kind != "required":
            bucket[kind] -= int(unsafe)
            bucket["required"] += int(unsafe)
    return [{"day": day, **counts} for day, counts in sorted(days.items())]


def ui_rows_by_day(conn) -> list[dict[str, Any]]:
    """What the panel would have shown: one row per rule, not per claim."""
    rows = _rows(conn, """
        SELECT date_trunc('day', d.at)::date AS day,
               count(DISTINCT d.rule_id) AS rows,
               count(*) AS decisions,
               count(DISTINCT d.proposal_id) AS claims
        FROM automation_decisions d
        GROUP BY 1 ORDER BY 1""")
    return [{"day": str(day), "rows": int(rows_), "decisions": int(decisions),
             "claims": int(claims)} for day, rows_, decisions, claims in rows]


def first_look(conn) -> dict[str, Any]:
    """Each claim counted once, by the class of the rule that met it first.

    This is the owner's own number: how much genuinely new work arrived, as opposed
    to the same claim being re-decided after a retry or a rule change.
    """
    claims = _rows(conn, """
        WITH firsts AS (
            SELECT DISTINCT ON (d.proposal_id) d.proposal_id, d.rule_id, d.at
            FROM automation_decisions d
            WHERE d.proposal_id IS NOT NULL
            ORDER BY d.proposal_id, d.at)
        SELECT rule_id, count(*) FROM firsts GROUP BY 1""")
    totals = {"required": 0, "optional": 0, "waiting": 0}
    for rule_id, count in claims:
        totals[automation_attention.classify(str(rule_id))] += int(count)
    guarded = unsafe_cast_conflicts(conn)["claims"]
    totals["optional"] -= guarded
    totals["required"] += guarded
    return totals


def open_state(conn) -> dict[str, Any]:
    """What is still open, by class, at the end of the simulated month."""
    rows = _rows(conn, """
        SELECT s.rule_id, s.decision, count(*),
               count(*) FILTER (WHERE s.rule_id = 'review.cast_conflict'
                                AND coalesce(jsonb_array_length(
                                        coalesce(v.performers, '[]'::jsonb)), 0) = 0)
        FROM automation_proposal_state s
        JOIN video_proposals p ON p.proposal_id = s.proposal_id
        LEFT JOIN videos v ON v.id = p.video_id
        WHERE p.status = 'pending'
        GROUP BY 1, 2""")
    totals = {"required": 0, "optional": 0, "waiting": 0}
    for rule_id, decision, count, unsafe in rows:
        kind = automation_attention.classify(str(rule_id), decision=str(decision))
        totals[kind] += int(count)
        if int(unsafe or 0) and kind != "required":
            totals[kind] -= int(unsafe)
            totals["required"] += int(unsafe)
    return totals


def summarise(series: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [int(item.get(key) or 0) for item in series]
    if not values:
        return {"days": 0, "median": 0.0, "p95": 0.0, "max": 0, "total": 0}
    ordered = sorted(values)
    return {
        "days": len(values),
        "median": round(statistics.median(values), 2),
        "p95": float(ordered[int(0.95 * (len(ordered) - 1))]),
        "max": ordered[-1],
        "total": sum(values),
    }


def breakdown(conn, *, sim: dict[str, Any] | None = None) -> dict[str, Any]:
    rules = decisions_by_rule(conn)
    totals = {
        "decisions": sum(rule["decisions"] for rule in rules),
        "claims": sum(rule["claims"] for rule in rules),
        "changed": sum(rule["changed"] for rule in rules),
        "applied": sum(rule["applied"] for rule in rules),
        "closed": sum(rule["closed"] for rule in rules),
        "queued_for_review": sum(rule["queued_for_review"] for rule in rules),
        "deferred": sum(rule["deferred"] for rule in rules),
        "rejected": sum(rule["rejected"] for rule in rules),
        "failed": sum(rule["failed"] for rule in rules),
    }
    by_class = {"required": {"decisions": 0, "claims": 0, "changed": 0, "failed": 0},
                "optional": {"decisions": 0, "claims": 0, "changed": 0, "failed": 0},
                "waiting": {"decisions": 0, "claims": 0, "changed": 0, "failed": 0}}
    for rule in rules:
        bucket = by_class[rule["class"]]
        bucket["decisions"] += rule["decisions"]
        bucket["claims"] += rule["claims"]
        bucket["changed"] += rule["changed"]
        bucket["failed"] += rule["failed"]
    # A rule can be a suggestion in general and a problem for one claim: the panel
    # decides that per claim, so the split here has to follow it rather than the table.
    guarded = unsafe_cast_conflicts(conn)
    by_class["optional"]["claims"] -= guarded["claims"]
    by_class["required"]["claims"] += guarded["claims"]
    by_class["optional"]["decisions"] -= guarded["decisions"]
    by_class["required"]["decisions"] += guarded["decisions"]

    days = new_claims_by_day(conn)
    first = first_look(conn)
    open_now = open_state(conn)
    result: dict[str, Any] = {
        "rules": rules,
        "totals": {**totals,
                   "reevaluations": max(0, totals["decisions"] - totals["claims"]),
                   "reevaluation_share": round(
                       max(0, totals["decisions"] - totals["claims"])
                       / totals["decisions"], 3) if totals["decisions"] else 0.0},
        "by_class": by_class,
        "first_look": first,
        "guarded_cast_conflicts": guarded,
        "open": open_now,
        "per_day": {
            "new_claims": days,
            "new_required": summarise(days, "required"),
            "new_optional": summarise(days, "optional"),
            "new_waiting": summarise(days, "waiting"),
            "ui": ui_rows_by_day(conn),
        },
    }
    if sim:
        result["simulation"] = {
            "label": sim.get("label"),
            "passes_per_day": sim.get("passes_per_day"),
            "empty_pass_ms_median": sim.get("empty_pass_ms_median"),
            "totals": sim.get("totals", {}),
            "review_open_last": (sim.get("days") or [{}])[-1].get("review_open"),
            "oldest_open_days_last": (sim.get("days") or [{}])[-1].get("oldest_open_days"),
        }
    return result


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-url", required=True)
    parser.add_argument("--sim-json", default="", help="night_simulation.py output to annotate")
    parser.add_argument("--out", default="")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    name = args.db_url.rsplit("/", 1)[-1]
    if not name.startswith(SAFE_PREFIXES):
        raise SystemExit(f"refusing to read {name!r}: expected a simulation database "
                         f"({', '.join(SAFE_PREFIXES)})")
    sim = None
    if args.sim_json:
        with open(args.sim_json, encoding="utf-8") as handle:
            sim = json.load(handle)
    conn = db.connect(args.db_url)
    try:
        result = breakdown(conn, sim=sim)
        conn.rollback()
    finally:
        conn.close()
    text = json.dumps(result, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
        print(f"written {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
