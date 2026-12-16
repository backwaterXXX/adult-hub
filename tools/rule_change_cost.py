"""What one small change costs the queue.

Two events happen often in a real library and neither should cost a full re-scan:
an operator switches a rule or bumps its version, and the catalog learns one alias.
This tool measures both against a settled queue of a realistic size, so a change to
the incremental selection can be judged by rows read and seconds spent instead of by
how plausible the SQL looks.

It seeds a catalog and a queue with the same helpers the month simulation uses,
drains the queue until nothing is selectable, then replays each event:

* **quiet** - nothing changed. The queue should be skipped entirely;
* **rule_version** - one rule's version moves by one;
* **switch** - one rule is switched off and back on;
* **alias** - one new alias arrives in the catalog.

For every event it reports the passes it took to drain the selection, how many claims
were evaluated, how many of those changed their answer (``decided``) and how many were
read for nothing (``unchanged``), plus the wall time.

Local and disposable: the database name must start with the simulation prefix, and
nothing touches a source.

    cd /path/to/checkout && PYTHONPATH=. python tools/rule_change_cost.py \\
        --db-url postgresql://test:test@127.0.0.1:55442/ah_night_a_cost
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
from typing import Any

SAFE_PREFIX = "ah_night_a"
DAY = 86400.0

if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

from common import automation, db  # noqa: E402
from common.migrations import apply_migrations  # noqa: E402
from tools import night_simulation as night  # noqa: E402


def fresh_database(url: str, *, reuse: bool) -> None:
    name = url.rsplit("/", 1)[-1]
    if not name.startswith(SAFE_PREFIX):
        raise SystemExit(f"refusing to write to {name!r}: the name must start with "
                         f"{SAFE_PREFIX}")
    if not reuse:
        admin = db.connect(url.rsplit("/", 1)[0] + "/postgres")
        admin.autocommit = True
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{name}"')
        finally:
            admin.close()
    apply_migrations(url)


def drain(conn, clock: night.Clock, *, batch: int, max_passes: int) -> dict[str, Any]:
    """Run passes until nothing is selectable, and count what that cost."""
    times: list[float] = []
    measured = {"passes": 0, "considered": 0, "unchanged": 0, "decided": 0,
                "changes": 0, "applied": 0, "closed": 0, "review": 0, "deferred": 0,
                "rejected": 0, "failed": 0}
    for _ in range(max_passes):
        started = time.time()
        with conn:
            report = automation.run(conn, now=clock.simulated, limit=batch)
        times.append((time.time() - started) * 1000)
        measured["passes"] += 1
        measured["considered"] += int(report["considered"])
        measured["unchanged"] += int(report["unchanged"])
        for key in ("changes", "applied", "closed", "review", "deferred", "rejected",
                    "failed"):
            measured[key] += int(report.get(key) or 0)
        decided = (int(report["considered"]) - int(report["unchanged"]))
        measured["decided"] += max(0, decided)
        if int(report["considered"]) == 0:
            break
    else:
        measured["truncated"] = True
    measured["pass_ms_median"] = round(statistics.median(times), 2) if times else None
    measured["pass_ms_max"] = round(max(times), 2) if times else None
    measured["seconds"] = round(sum(times) / 1000.0, 2)
    measured["wasted_share"] = (round(measured["unchanged"] / measured["considered"], 3)
                                if measured["considered"] else 0.0)
    return measured


def quiet(conn, clock: night.Clock, *, batch: int) -> dict[str, Any]:
    """One pass with nothing changed: the number every other case is compared to."""
    started = time.time()
    with conn:
        report = automation.run(conn, now=clock.simulated, limit=batch)
    return {"considered": int(report["considered"]),
            "seconds": round(time.time() - started, 3)}


def deploy_rule_change(rule_id: str) -> int:
    """A deploy that changes one rule: its version moves, the registry follows.

    ``ensure_rules`` writes the code's version on every pass, so a changed rule is a
    changed ``RULES`` entry and not an ``UPDATE`` - patching the registry by hand
    would be undone by the next pass, which is the behaviour we want.
    """
    import dataclasses

    for index, entry in enumerate(automation.RULES):
        if entry.rule_id == rule_id:
            bumped = dataclasses.replace(entry, version=entry.version + 1)
            automation.RULES = (automation.RULES[:index] + (bumped,)
                                + automation.RULES[index + 1:])
            return bumped.version
    return 0


def make_deferrals_due(conn, now: float) -> int:
    """Let every deferral's retry timer expire, so the queue really is selectable.

    The window is measured against the clock the pass is given, not the wall clock:
    seeding takes a while, and a timer set relative to ``CURRENT_TIMESTAMP`` would
    still be in the future for a pass that believes it is thirty seconds earlier.
    """
    with conn:
        row = conn.execute(
            "UPDATE automation_proposal_state SET next_attempt_at ="
            " to_timestamp(%s) - interval '1 second' WHERE decision = 'defer'"
            " RETURNING 1", (float(now),)).fetchall()
    return len(row)


def toggle_rule(conn, rule_id: str) -> None:
    with conn:
        conn.execute("UPDATE automation_rules SET enabled = NOT enabled"
                     " WHERE rule_id = %s", (rule_id,))


def add_alias(conn, name: str) -> None:
    with conn:
        conn.execute("INSERT INTO performer_aliases (alias, canonical) VALUES (%s, %s)"
                     " ON CONFLICT DO NOTHING", (name, name.split()[0] + " " + name[-1]))


def stranger_arrival(conn) -> str | None:
    """Teach the catalog one name the queue is waiting for.

    This is the case that should be cheap: one name arrives, and only the claims
    waiting for that name can possibly change their answer.
    """
    row = conn.execute(
        "SELECT p.video_id, coalesce(p.payload->>'performer_name', ''),"
        "       coalesce(p.payload->>'candidate', '')"
        " FROM video_proposals p"
        " JOIN automation_proposal_state s ON s.proposal_id = p.proposal_id"
        " WHERE s.rule_id = 'defer.name_unknown_in_catalog'"
        " ORDER BY p.created_at LIMIT 1").fetchone()
    if not row:
        return None
    name = str(row[1] or row[2] or "").strip()
    if not name:
        return None
    with conn:
        conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name)"
            " VALUES (%s, 'stashdb', %s, %s) ON CONFLICT DO NOTHING",
            (f"perf:arrival:{name}", f"arrival:{name}", name))
    return name


def queue_facts(conn) -> dict[str, int]:
    def one(sql: str) -> int:
        row = conn.execute(sql).fetchone()
        return int(row[0] or 0) if row else 0

    return {
        "films": one("SELECT count(*) FROM videos"),
        "pending": one("SELECT count(*) FROM video_proposals WHERE status = 'pending'"),
        "settled": one("SELECT count(*) FROM automation_proposal_state"),
        "settled_auto": one("SELECT count(*) FROM automation_proposal_state"
                            " WHERE decision = 'auto_apply'"),
        "settled_closed": one("SELECT count(*) FROM automation_proposal_state"
                              " WHERE decision = 'reject'"),
        "settled_review": one("SELECT count(*) FROM automation_proposal_state"
                              " WHERE decision = 'review'"),
        "settled_defer": one("SELECT count(*) FROM automation_proposal_state"
                             " WHERE decision = 'defer'"),
    }


def measure(conn, clock: night.Clock, *, batch: int, max_passes: int,
            rule_id: str) -> dict[str, Any]:
    facts_before = queue_facts(conn)
    cases: dict[str, Any] = {}
    cases["quiet"] = quiet(conn, clock, batch=batch)

    cases["rule_version_bumped"] = {"version": deploy_rule_change(rule_id)}
    cases["rule_version_bumped"].update(
        drain(conn, clock, batch=batch, max_passes=max_passes))
    cases["quiet_after_rule_change"] = quiet(conn, clock, batch=batch)

    toggle_rule(conn, rule_id)
    cases["switched_off"] = drain(conn, clock, batch=batch, max_passes=max_passes)
    toggle_rule(conn, rule_id)
    cases["switched_on"] = drain(conn, clock, batch=batch, max_passes=max_passes)

    # Each deferral case starts from a quiet queue with every retry timer expired, so
    # the only difference between them is what the catalog learned.
    drain(conn, clock, batch=batch, max_passes=max_passes)
    make_deferrals_due(conn, clock.simulated)
    cases["deferrals_due"] = drain(conn, clock, batch=batch, max_passes=max_passes)

    drain(conn, clock, batch=batch, max_passes=max_passes)
    make_deferrals_due(conn, clock.simulated)
    add_alias(conn, f"Queue Alias {clock.as_day()}")
    cases["alias_with_deferrals_due"] = drain(conn, clock, batch=batch,
                                              max_passes=max_passes)

    drain(conn, clock, batch=batch, max_passes=max_passes)
    make_deferrals_due(conn, clock.simulated)
    name = stranger_arrival(conn)
    cases["stranger_with_deferrals_due"] = drain(conn, clock, batch=batch,
                                                 max_passes=max_passes)
    if name:
        cases["stranger_with_deferrals_due"]["name"] = name

    return {"rule_id": rule_id, "batch": batch, "queue": facts_before,
            "cases": cases, "queue_after": queue_facts(conn)}


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-url",
                        default="postgresql://test:test@127.0.0.1:55442/ah_night_a_cost")
    parser.add_argument("--rows", type=int, default=30_000)
    parser.add_argument("--claims", type=int, default=1_461)
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--max-passes", type=int, default=2_000)
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--rule", default="auto_apply.formatting_only")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--out", default="")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    fresh_database(args.db_url, reuse=args.keep)
    clock = night.Clock(simulated=time.time())
    rng = random.Random(args.seed)
    scenario = night.Scenario(rows=args.rows, seed_claims=args.claims, days=1,
                              new_films_per_day=0, claims_per_day=0, owner_capacity=0,
                              manual_edit_every_days=0, alias_every_days=0,
                              outage_every_days=0)
    conn = db.connect(args.db_url)
    try:
        night.seed_catalog(conn, scenario.rows, clock)
        night.seed_queue(conn, scenario, rng, clock)
        night.move_writes_into_simulation(conn, clock)
        conn.commit()
        print(f"queue: {queue_facts(conn)['pending']} claims over "
              f"{queue_facts(conn)['films']} films", flush=True)
        started = time.time()
        warmup = drain(conn, clock, batch=args.batch, max_passes=args.max_passes)
        print(f"warm-up: {warmup['passes']} passes, {warmup['considered']} evaluations, "
              f"{warmup['decided']} decided, {warmup['seconds']}s", flush=True)
        result = measure(conn, clock, batch=args.batch, max_passes=args.max_passes,
                         rule_id=args.rule)
        result["warmup"] = warmup
        result["elapsed_seconds"] = round(time.time() - started, 1)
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
