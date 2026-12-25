#!/usr/bin/env python3
"""Run the approved cover-priority plan through the production pHash queue.

Two modes, one file:

* ``--from-plan DIR`` (host, no database): re-verify the plan and the covers it
  was built from, then emit the ordered work list. Nothing here touches the
  production queues; the output is a private file for the second mode.
* ``--exec-stdin`` (where the catalog env lives): re-check every film against the
  live queue gates, size the wave from the shared transfer ledger, and hand each
  film to ``common.phash_jobs.enqueue`` - the same primitive the Admin panel, the
  duplicate reconciler and ``tools/plan_phash_backfill.py`` already use.

Why the queue and not a direct extraction: ``phash_jobs.enqueue`` is where the
production rules live. It reports a film as ``complete`` when the current
generator already owns its fingerprint (so the 48 blocked films self-exclude and
nobody has to bypass a filter), it never rewrites a job another owner is
running, and the worker keeps the daily transfer budget, the playback deferral
and the three-attempt retry. The frames taken for the fingerprint are what the
face-analysis worker scores afterwards, so no separate download is ever issued.

Ordering is inserted, not invented: evidence owners get ``PRIORITY_OWNER`` and
cluster followers ``PRIORITY_FOLLOWER``, both above ``BACKFILL_PRIORITY`` and
below the 0/100 a person or the reconciler asks with, so this wave never
outranks ordinary work and leaders are still settled before their followers.

Only aggregate numbers are printed; the identifiers stay in the private files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from datetime import UTC, datetime

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

PLAN_TAG = "cover-priority-2512"
QUEUE_USER = PLAN_TAG
PRIORITY_OWNER = 150
PRIORITY_FOLLOWER = 170
BATCH_LIMIT = 20
# The planner's own ceiling for this wave, carried in from aggregate.json.
DEFAULT_DAILY_PRIORITY_CAP = 198
MEASURE_WINDOW_DAYS = 30
STATE_QUEUED = ("queued", "processing")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# host mode: integrity, then the ordered list
# --------------------------------------------------------------------------- #

def verify_plan(plan_dir: Path) -> tuple[dict, list[dict], dict]:
    """READY's own hashes must still describe the files on disk."""
    ready = json.loads((plan_dir / "READY").read_text(encoding="utf-8"))
    for key in ("status", "dry_run", "production_writes", "plan_sha256"):
        if key not in ready:
            raise ValueError(f"READY is missing {key}")
    if ready["status"] != "verified" or not ready["dry_run"] or ready["production_writes"] != 0:
        raise ValueError("READY does not describe a verified dry-run plan")
    digest = sha256((plan_dir / "plan.jsonl").read_bytes())
    if digest != ready["plan_sha256"]:
        raise ValueError("plan.jsonl no longer matches plan_sha256")
    rows = [json.loads(line) for line in (plan_dir / "plan.jsonl").read_text().splitlines() if line]
    facts = json.loads((plan_dir / "facts.json").read_text(encoding="utf-8"))
    aggregate = json.loads((plan_dir / "aggregate.json").read_text(encoding="utf-8"))
    scan_ready = Path(os.path.expanduser(
        os.environ.get("COVER_PRIORITY_SCAN_READY",
                       f"~/.local/state/adult-hub/{ready.get('source_scan', 'sface-covers-2512')}/READY")))
    source_ok = False
    if scan_ready.is_file():
        source_ok = json.loads(scan_ready.read_text(encoding="utf-8")).get(
            "determinism_sha256") == ready.get("source_determinism_sha256")
    if not source_ok:
        raise ValueError("source scan determinism_sha256 cannot be confirmed")
    return ready, rows, {"facts": facts, "aggregate": aggregate}


def ordered_work(plan_dir: Path, media_base: Path | None) -> dict:
    """The plan rows, back to real films, with the covers re-measured on disk."""
    from tools.cover_priority_plan import ref_for

    ready, rows, loaded = verify_plan(plan_dir)
    facts = loaded["facts"]
    by_ref = {ref_for("f", video_id): video_id for video_id in facts}
    blocked_refs = set()
    blocked_path = plan_dir / "blocked.jsonl"
    if blocked_path.is_file():
        blocked_refs = {json.loads(line)["film_ref"]
                        for line in blocked_path.read_text().splitlines() if line}
    ordered, dropped = [], {}
    for row in sorted(rows, key=lambda r: int(r["rank"])):
        video_id = by_ref.get(row["film_ref"])
        if video_id is None:
            dropped["unmapped"] = dropped.get("unmapped", 0) + 1
            continue
        if row["film_ref"] in blocked_refs or row["route"] != "acquire_frames":
            dropped["blocked_listed"] = dropped.get("blocked_listed", 0) + 1
            continue
        fact = facts[video_id]
        if media_base is not None:
            declared = fact.get("artwork_sha256") or ""
            relative = Path(fact.get("file_path") or "")
            try:
                actual = sha256((media_base / relative).read_bytes())
            except OSError:
                dropped["artwork_file_missing"] = dropped.get("artwork_file_missing", 0) + 1
                continue
            if actual != declared:
                dropped["artwork_sha_drift"] = dropped.get("artwork_sha_drift", 0) + 1
                continue
        ordered.append({
            "video_id": video_id,
            "duration_us": int(fact["duration"]) * 1_000_000,
            "rank": int(row["rank"]),
            "tier": row["tier"],
            "owner": bool(row["evidence_owner"]),
            "guarded_day": int(row["guarded_day"]),
            "guarded_batch": int(row["guarded_batch"]),
        })
    daily_cap = int((loaded["aggregate"].get("cost") or {}).get("budget_daily_films")
                    or DEFAULT_DAILY_PRIORITY_CAP)
    return {
        "plan_tag": PLAN_TAG,
        "plan_sha256": ready["plan_sha256"],
        "algorithm": {"version": None, "profile": None},
        "daily_priority_cap": daily_cap,
        "batch_limit": BATCH_LIMIT,
        "hard_daily_limit": int((loaded["aggregate"].get("schedule") or {}).get("hard_daily_limit")
                                or 300),
        "films": len(ordered),
        "dropped": dropped,
        "work": ordered,
    }


# --------------------------------------------------------------------------- #
# exec mode: live gates, budget-aware wave, production enqueue
# --------------------------------------------------------------------------- #

def _scalar_rows(conn, sql: str, params=()) -> list:
    return conn.execute(sql, params).fetchall()


def live_gates(conn, video_ids: list[str]) -> dict[str, str]:
    """Films the live queue would not start, keyed by id, with the gate name.

    Mirrors ``tools/cover_priority_plan.route_block`` plus the membership gates,
    read against the catalog as it is now rather than as it was when scanned.
    """
    if not video_ids:
        return {}
    from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE

    generator = f"{PHASH_ALGORITHM_VERSION}:{PHASH_DECODER_PROFILE}"
    placeholders = ",".join(["%s"] * len(video_ids))
    rows = _scalar_rows(conn, f"""
        SELECT v.id,
               v.provider, coalesce(v.duration, 0), v.playable,
               EXISTS (SELECT 1 FROM video_performers p WHERE p.video_id = v.id),
               EXISTS (SELECT 1 FROM video_face_decisions d WHERE d.video_id = v.id),
               EXISTS (SELECT 1 FROM video_phash_provenance pn
                        JOIN video_fingerprints f ON f.video_id = pn.video_id
                             AND f.algorithm = 'PHASH'
                        WHERE pn.video_id = v.id AND pn.generator_version = %s
                          AND pn.fingerprint = f.fingerprint),
               EXISTS (SELECT 1 FROM video_phash_jobs j
                        WHERE j.video_id = v.id AND j.job_kind = 'phash'
                          AND j.state IN ('queued', 'processing')),
               EXISTS (SELECT 1 FROM video_phash_jobs j
                        WHERE j.video_id = v.id AND j.job_kind = 'combined'
                          AND j.state IN ('queued', 'processing')),
               EXISTS (SELECT 1 FROM video_phash_jobs j
                        WHERE j.video_id = v.id AND j.state = 'failed'
                          AND j.attempts >= 3)
        FROM videos v
        WHERE v.id IN ({placeholders})""", (generator, *video_ids))
    found = {str(row[0]) for row in rows}
    blocked: dict[str, str] = {vid: "video_missing" for vid in video_ids if vid not in found}
    for row in rows:
        reason = _row_gate(*row[1:])
        if reason:
            blocked[str(row[0])] = reason
    return blocked


def _row_gate(provider, duration, playable, has_cast, has_decision, complete,
              active, combined_active, exhausted) -> str:
    """The first production rule this film would trip today, or "" if none."""
    if provider != "telegram" or int(duration or 0) <= 0:
        return "not_fetchable"
    if playable is not None and int(playable) == 0:
        # A NULL playable means "nobody looked", which the planner kept as a note;
        # only a confirmed 0 is a real unavailability.
        return "marked_unavailable"
    if has_cast:
        return "cast_present"
    if has_decision:
        return "decision_present"
    if exhausted:
        return "attempts_exhausted"
    if complete:
        return "fingerprint_complete"
    if active or combined_active:
        return "job_active"
    return ""


def measured_per_film_bytes(conn, *, days: int = MEASURE_WINDOW_DAYS) -> int:
    """p90 of what a finished film actually cost, fingerprint pass and thumbnail pass together.

    Pricing only the phash row halves the bill: the paired thumbnail row reads the
    stream again, and the measured medians of the two kinds are close (61 vs 69 MB).
    """
    row = conn.execute(
        "SELECT percentile_cont(0.9) WITHIN GROUP (ORDER BY read_bytes) FROM ("
        "  SELECT video_id, sum(bytes_read) AS read_bytes FROM video_phash_jobs"
        "   WHERE job_kind IN ('phash', 'thumbnail') AND state = 'done' AND bytes_read > 0"
        "     AND finished_at >= CURRENT_TIMESTAMP - make_interval(days => %s)"
        "   GROUP BY video_id"
        "  HAVING bool_or(job_kind = 'phash')) priced",
        (max(1, int(days)),),
    ).fetchone()
    return int(row[0]) if row and row[0] else 0


def enqueued_today(conn, *, user_id: str) -> int:
    row = conn.execute(
        "SELECT count(*) FROM video_phash_jobs WHERE submitted_by_user_id = %s"
        "  AND job_kind = 'phash' AND created_at >= date_trunc('day', CURRENT_TIMESTAMP)",
        (user_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def started_today(conn) -> int:
    """pHash jobs the day already carries, from every submitter.

    The plan's hard backstop is a combined figure, so it is measured against all
    jobs rather than only this wave's own.
    """
    row = conn.execute(
        "SELECT count(*) FROM video_phash_jobs WHERE job_kind = 'phash'"
        "  AND created_at >= date_trunc('day', CURRENT_TIMESTAMP)").fetchone()
    return int(row[0]) if row else 0


def _read_only_session(db, db_url: str | None, purpose: str):
    """A connection whose session the server itself declares read only.

    Autocommit is switched on before the transaction is opened so that the
    explicit BEGIN is the statement PostgreSQL honours; the driver would
    otherwise have started a plain transaction first and the read-only clause
    would only have produced a warning. The flag is then confirmed from the
    server instead of trusted.
    """
    conn = db.connect(db_url)
    conn.autocommit = True
    conn.execute(f"BEGIN READ ONLY /* cover-priority {purpose} */")
    if str(conn.execute("SHOW transaction_read_only").fetchone()[0]) != "on":
        conn.rollback()
        conn.close()
        raise RuntimeError(f"The {purpose} session is not read only")
    return conn


def plan_size(payload: dict, usage: dict, *, now: float, day_start: float,
              already_queued: int, per_film_bytes: int, started_all: int = 0) -> dict:
    """How many films may start today without starving the ordinary queue.

    The reserve is not a guess: the day's own spend rate stands in for the work
    the schedulers still have to do before midnight, and only what is left over
    after that reserve is offered to this wave. Batches stay whole unless the
    remainder of the plan is smaller than one batch.
    """
    day_length = 86400.0
    elapsed = min(day_length, max(1.0, now - day_start))
    left = max(0.0, day_length - elapsed)
    reserved = int(usage.get("bytes_reserved") or 0)
    remaining = int(usage.get("remaining_bytes") or 0)
    normal_reserve = int((reserved / elapsed) * left)
    if per_film_bytes <= 0:
        return {"films": 0, "reason": "no_measured_job_cost", "per_film_bytes": per_film_bytes,
                "normal_reserve": normal_reserve, "remaining_bytes": remaining,
                "hours_left": round(left / 3600.0, 2)}
    available = max(0, remaining - normal_reserve)
    by_budget = available // per_film_bytes
    batch_limit = int(payload["batch_limit"])
    cap_left = max(0, int(payload["daily_priority_cap"]) - int(already_queued))
    hard_left = max(0, int(payload.get("hard_daily_limit") or 300) - int(started_all))
    whole_plan = int(payload["films"])
    wave = min(int(by_budget), cap_left, hard_left, whole_plan)
    if batch_limit <= wave < whole_plan:
        # Full batches only in the middle of the queue; the tail of the plan is
        # allowed to be short, and so is a day that can only afford one partial.
        wave = (wave // batch_limit) * batch_limit
    return {
        "films": int(wave),
        "per_film_bytes": per_film_bytes,
        "remaining_bytes": remaining,
        "normal_reserve": normal_reserve,
        "bytes_offered": int(wave) * per_film_bytes,
        "cap_left": int(cap_left),
        "hard_left": int(hard_left),
        "started_all": int(started_all),
        "whole_plan": whole_plan,
        "hours_left": round(left / 3600.0, 2),
        "ledger_day": usage.get("day"),
    }


GATE_SQL_TIMEOUT = "20s"


def execute(payload: dict, *, apply: bool, db_url: str | None = None,
            max_batches: int | None = None) -> dict:
    from common import db, phash_jobs
    from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
    from common.telegram_transfer_budget import budget_usage

    work = payload["work"]
    report: dict[str, object] = {"mode": "apply" if apply else "dry-run",
                                 "algorithm_version": PHASH_ALGORITHM_VERSION,
                                 "decoder_profile": PHASH_DECODER_PROFILE,
                                 "films": len(work)}
    conn = _read_only_session(db, db_url, "gate")
    try:
        conn.execute(f"SET LOCAL statement_timeout='{GATE_SQL_TIMEOUT}'")
        conn.execute("SET LOCAL lock_timeout='5s'")
        ids = [item["video_id"] for item in work]
        blocked = live_gates(conn, ids)
        per_film = measured_per_film_bytes(conn)
        already = enqueued_today(conn, user_id=payload.get("queue_user", QUEUE_USER))
        started_all = started_today(conn)
        from common.phash_schedule_face import load_face_cast_settings

        settings = load_face_cast_settings(conn)
        conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    usage = budget_usage()

    reasons: dict[str, int] = {}
    for reason in blocked.values():
        reasons[reason] = reasons.get(reason, 0) + 1
    report["gate_blocked"] = len(blocked)
    report["gate_reasons"] = dict(sorted(reasons.items()))
    report["permissions"] = {
        "auto_mode": settings.get("auto_mode"),
        "auto_apply_enabled": settings.get("auto_apply_enabled"),
        "biometric_enabled": settings.get("biometric_enabled"),
        "face_shadow_enabled": settings.get("face_shadow_enabled"),
        "face_queue": bool(os.getenv("PHASH_FACE_ANALYSIS_QUEUE", "").strip().lower() == "true"),
    }
    if settings.get("auto_apply_enabled") or settings.get("auto_mode") == "auto":
        report["aborted"] = "auto_apply_is_enabled"
        report["queued"] = 0
        return report
    if not usage.get("available"):
        report["wave"] = {"films": 0, "reason": str(usage.get("reason") or "ledger_unavailable")}
        report["queued"] = 0
        return report
    now = time.time()
    from common.telegram_transfer_budget import current_local_day_start_timestamp

    sized = plan_size(payload, usage, now=now, day_start=current_local_day_start_timestamp(),
                      already_queued=already, per_film_bytes=per_film,
                      started_all=started_all)
    report["already_queued_today"] = already
    if max_batches is not None:
        # The approved plan runs in batches so the measured cost can be checked
        # between them; the operator states how many this run may start.
        sized["operator_batch_cap"] = int(max_batches)
        sized["films"] = min(int(sized["films"]),
                              max(0, int(max_batches)) * int(payload["batch_limit"]))
        sized["bytes_offered"] = sized["films"] * per_film
    report["wave"] = sized
    candidates = [item for item in work if item["video_id"] not in blocked][: int(sized["films"])]
    report["wave_films"] = len(candidates)
    report["owners"] = sum(1 for item in candidates if item["owner"])
    report["followers"] = sum(1 for item in candidates if not item["owner"])
    if not apply or not candidates:
        report["queued"] = 0
        return report

    outcomes: dict[str, int] = {}
    for item in candidates:
        try:
            result = phash_jobs.enqueue(
                db_url, video_id=item["video_id"], duration_us=int(item["duration_us"]),
                algorithm_version=PHASH_ALGORITHM_VERSION, decoder_profile=PHASH_DECODER_PROFILE,
                user_id=payload.get("queue_user", QUEUE_USER),
                priority=PRIORITY_OWNER if item["owner"] else PRIORITY_FOLLOWER)
        except Exception:
            outcomes["error"] = outcomes.get("error", 0) + 1
            continue
        outcome = str(result.get("outcome") or "unknown")
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    report["outcomes"] = dict(sorted(outcomes.items()))
    report["queued"] = outcomes.get("queued", 0)
    return report


def read_back(db_url: str | None = None) -> dict:
    """What the catalog actually holds for this wave, counted back from the queue."""
    from common import db
    from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE

    conn = _read_only_session(db, db_url, "read-back")
    try:
        conn.execute(f"SET LOCAL statement_timeout='{GATE_SQL_TIMEOUT}'")
        conn.execute("SET LOCAL lock_timeout='5s'")
        states = conn.execute(
            "SELECT state, count(*) FROM video_phash_jobs"
            " WHERE submitted_by_user_id = %s AND algorithm_version = %s"
            "   AND decoder_profile = %s AND job_kind = 'phash'"
            "   AND created_at >= date_trunc('day', CURRENT_TIMESTAMP) GROUP BY state",
            (QUEUE_USER, PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE),
        ).fetchall()
        head = conn.execute(
            "SELECT job_kind, priority, count(*), min(available_at) FROM video_phash_jobs"
            " WHERE submitted_by_user_id = %s AND state = 'queued' GROUP BY job_kind, priority"
            " ORDER BY job_kind, priority", (QUEUE_USER,),
        ).fetchall()
        foreign = conn.execute(
            "SELECT count(*) FROM video_phash_jobs WHERE state IN ('queued','processing')"
            "   AND submitted_by_user_id IS DISTINCT FROM %s", (QUEUE_USER,),
        ).fetchone()
        conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    earliest = min((row[3] for row in head if row[3] is not None), default=None)
    if hasattr(earliest, "isoformat"):
        start = earliest.replace(microsecond=0).isoformat()
    elif earliest is None:
        start = None
    else:
        start = datetime.fromtimestamp(float(earliest), tz=UTC).replace(microsecond=0).isoformat()
    return {
        "by_state": {str(row[0]): int(row[1]) for row in states},
        "queued_by_kind": {f"{row[0]}@{row[1]}": int(row[2]) for row in head},
        "earliest_start_utc": start,
        "other_active_jobs": int(foreign[0]) if foreign else 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-plan", help="Private plan directory (host mode)")
    parser.add_argument("--media-base", help="Cover artwork root for the SHA re-check")
    parser.add_argument("--emit", help="Write the ordered work list here (0600)")
    parser.add_argument("--exec-stdin", action="store_true",
                        help="Read the work list on stdin and drive the production queue")
    parser.add_argument("--apply", action="store_true", help="Actually queue the wave")
    parser.add_argument("--status", action="store_true",
                        help="Read the queued wave back without queueing anything")
    parser.add_argument("--batches", type=int,
                        help="Start at most this many 20-film batches (exec mode)")
    args = parser.parse_args(argv)

    if args.status:
        print(json.dumps(read_back(), sort_keys=True))
        return 0
    if args.exec_stdin:
        payload = json.loads(sys.stdin.read())
        report = execute(payload, apply=args.apply, max_batches=args.batches)
        if args.apply and report.get("queued"):
            report["read_back"] = read_back()
        print(json.dumps(report, sort_keys=True))
        return 0
    if not args.from_plan:
        parser.error("either --from-plan or --exec-stdin is required")
    plan_dir = Path(os.path.expanduser(args.from_plan))
    media_base = Path(os.path.expanduser(args.media_base)) if args.media_base else None
    payload = ordered_work(plan_dir, media_base)
    if args.emit:
        target = Path(args.emit)
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
    summary = {"ok": True, "plan_sha256": payload["plan_sha256"], "films": payload["films"],
               "dropped": payload["dropped"], "daily_priority_cap": payload["daily_priority_cap"],
               "hard_daily_limit": payload["hard_daily_limit"],
               "owners": sum(1 for item in payload["work"] if item["owner"]),
               "first_ranks": [item["rank"] for item in payload["work"][:3]]}
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
