#!/usr/bin/env python3
"""Look at the faces of films whose fingerprint is already finished (dry run first).

Usage:
    python3 tools/face_only_analysis.py --limit 60
    FACE_ONLY_ANALYSIS_ENABLED=true python3 tools/face_only_analysis.py --execute
    FACE_ONLY_ANALYSIS_ENABLED=true python3 tools/face_only_analysis.py --execute \\
        --via-worker --max-films 20
    python3 tools/face_only_analysis.py --cancel-run fo-2512a --reason operator

The scheduled route answers ``complete`` for a film that has a current pHash and
never extracts frames again, so the 2512 cohort holds films with a fingerprint and
no moments (``docs/local/raport-cover-priority-2512.md``). This tool files those
films in the analysis queue the standard worker already reads. It never writes,
regenerates or deletes a fingerprint, and it never touches cast.

Default behaviour is a dry run: one read-only query, then counts. ``--execute``
additionally needs ``FACE_ONLY_ANALYSIS_ENABLED=true`` in the environment, because
it costs Telegram transfer. ``--via-worker`` runs the standard worker's own cycle in
this process afterwards; without it the rows wait for the deployed worker. Every
printed number is an aggregate - no film, person or path leaves this process - and
``--cancel-run`` closes the rows of an abandoned run together with the transfer they
already cost.

The extraction this files reads its byte ranges through the resolver's admin surface, so
the address has to be one *this* container can reach: ``PHASH_RESOLVER_URL``, else
``RESOLVER_API_URL``, else loopback - which is the resolver itself and never the sync
image. A run whose address does not answer is refused before the first byte.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

REPO_ROOT = Path(__file__).resolve().parent.parent
STANDING_MAX_FILMS = 20
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common import extraction_causes as causes  # noqa: E402
from common import face_only_analysis as face_only  # noqa: E402
from common import phash_endpoint  # noqa: E402
from common.phash_backfill import estimate as transfer_estimate  # noqa: E402
from common.phash_backfill import history  # noqa: E402
from common.telegram_transfer_budget import budget_usage  # noqa: E402

MAX_TIMEOUT_SECONDS = 1200
MAX_BYTE_BUDGET = 1024 * 1024 * 1024
STOP = threading.Event()

# The subprocess reports these; they map onto the reason vocabulary of the module. A
# catch-all code additionally carries a cause (``generation_failed:resolver_unreachable``),
# because nineteen identical reasons could not say what was wrong on the night of 0.8.20.
ERROR_REASONS = {
    "daily_transfer_budget_exhausted": "daily_transfer_budget_exhausted",
    "transfer_budget_unavailable": "transfer_budget_unavailable",
    "playback_deferred": "playback_deferred",
    "source_unavailable": "source_unavailable",
    "byte_budget_exhausted": "byte_budget_exhausted",
    "timeout": "timeout",
    "invalid_video": "invalid_video",
    "generation_failed": "generation_failed",
}


def _enabled() -> bool:
    return os.environ.get("FACE_ONLY_ANALYSIS_ENABLED", "false").strip().lower() == "true"


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _db_url(raw: str | None) -> str | None:
    return (raw or os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
            or "dbname=adulthub").strip() or None


def _clamped_settings() -> dict:
    """The same ceilings the pHash worker hands its extraction subprocess."""
    return {
        "byte_budget": _int_env("PHASH_SERVER_BYTE_BUDGET", MAX_BYTE_BUDGET, 1, MAX_BYTE_BUDGET),
        "timeout_seconds": _int_env("PHASH_SERVER_TIMEOUT_SECONDS", 600, 30, MAX_TIMEOUT_SECONDS),
        "playback_bytes_per_second": _int_env("PHASH_SERVER_BYTES_PER_SECOND",
                                              2 * 1024 * 1024, 64 * 1024, 10_000_000),
        "idle_bytes_per_second": _int_env("PHASH_SERVER_IDLE_BYTES_PER_SECOND",
                                          10_000_000, 64 * 1024, 10_000_000),
        "ml_frame_width": _int_env("PHASH_ML_FRAME_WIDTH", 960, 320, 1920),
        "ml_max_bytes": _int_env("PHASH_ML_MAX_BYTES", 64 * 1024 * 1024, 0, 512 * 1024 * 1024),
        "ml_max_frames": _int_env("PHASH_ML_MAX_FRAMES", 25, 0, 50),
        # Two sightings at neighbouring positions, one is not support.
        "ml_extra_samples": _int_env("PHASH_ML_EXTRA_SAMPLES", 1, 0, 1),
        "cache_dir": os.environ.get("PHASH_RANGE_CACHE_DIR", "/data/cache/phash-ranges"),
        # The tool may run in either container, and only this process knows which
        # address its own network can reach; the child is told, not left to guess.
        "resolver_url": phash_endpoint.admin_base(),
    }


def _payload(video_id: str, duration: int, frames_dir: str, cache_id: str,
             settings: dict) -> dict:
    return {
        "video_id": video_id, "duration_us": int(duration) * 1_000_000,
        "job_kind": "phash", "cache_dir": settings["cache_dir"], "cache_id": cache_id,
        "resolver_url": settings["resolver_url"],
        "byte_budget": settings["byte_budget"],
        "timeout_seconds": settings["timeout_seconds"],
        "playback_bytes_per_second": settings["playback_bytes_per_second"],
        "idle_bytes_per_second": settings["idle_bytes_per_second"],
        "ml_frames_dir": frames_dir, "ml_frame_width": settings["ml_frame_width"],
        "ml_max_bytes": settings["ml_max_bytes"], "ml_max_frames": settings["ml_max_frames"],
        "ml_extra_samples": settings["ml_extra_samples"], "ml_keep_frames": True,
    }


def _run_extraction(payload: dict, settings: dict) -> dict:
    """One extraction process: the hardened pHash path, fingerprint thrown away."""
    process = subprocess.Popen(
        [sys.executable, "-m", "resolver.phash_subprocess_entry"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, cwd=str(REPO_ROOT),
    )
    try:
        raw, stderr = process.communicate(json.dumps(payload),
                                          timeout=settings["timeout_seconds"] + 30)
    except subprocess.TimeoutExpired:
        _kill(process)
        process.communicate()
        return {"ok": False, "reason": "timeout"}
    if process.returncode != 0:
        # The child died before it could report. Its stderr says why, but only as a
        # pattern: the matched text never leaves this function.
        return {"ok": False, "error_code": "generation_failed",
                "error_cause": causes.from_stderr(stderr, returncode=process.returncode)}
    try:
        return json.loads(raw or "{}")
    except ValueError:
        return {"ok": False, "error_code": "generation_failed",
                "error_cause": causes.from_stdout(raw)}


def _kill(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def extractor(settings: dict):
    """The callable ``face_only.run`` uses for one film - the only network here.

    Reusing ``resolver.phash_subprocess_entry`` means the per-film budget, the
    playback gate, the rate limiter and the range cache are the production ones, so
    a film that was fingerprinted inside the cache TTL is read from local blocks.
    The fingerprint the call returns is discarded: this route is a look, not a
    regeneration.
    """
    from resolver.face_analysis_entry import load_frames

    def extract(*, video_id: str, duration: int, frames_dir: str,
                cache_id: str) -> dict:
        payload = _payload(video_id, duration, frames_dir, cache_id, settings)
        result = _run_extraction(payload, settings)
        if not result.get("ok"):
            code = str(result.get("error_code") or result.get("reason") or "")
            reason = ERROR_REASONS.get(code, code or "extraction_failed")
            return {"ok": False, "bytes_read": int(result.get("bytes_read") or 0),
                    "reason": causes.reason_for(reason, result.get("error_cause"))}
        return {"ok": True, "bytes_read": int(result.get("bytes_read") or 0),
                "frames_written": len(load_frames(frames_dir))}

    return extract


def _per_film_estimate(past: dict, settings: dict) -> tuple[int, str]:
    """What the next film will cost, from what finished jobs actually read."""
    avg = int(past.get("avg_bytes") or 0)
    if avg > 0:
        return avg, f"average of {past.get('jobs')} finished jobs"
    return min(int(settings["byte_budget"]), 110_000_000), "no finished job to measure"


def _budget_guard(conn, settings: dict) -> tuple[bool, dict]:
    """Stop before a film the day cannot pay for any more."""
    usage = budget_usage()
    per_film, basis = _per_film_estimate(history(conn), settings)
    if not usage.get("available"):
        return False, {"reason": "transfer_budget_unavailable", "per_film_estimate": per_film}
    remaining = int(usage.get("remaining_bytes") or 0)
    return remaining >= per_film, {
        "remaining_bytes": remaining, "daily_limit": usage.get("daily_limit"),
        "per_film_estimate": per_film, "estimate_basis": basis,
    }


def _analysis_guard(db_url: str | None) -> tuple[bool, str]:
    """Analysis only: refuse to look while automatic cast changes are switched on.

    The queue's own gates already stop a proposal from becoming cast, but a route
    whose whole promise is "no automatic changes" does not run beside a switch that
    makes them, and it does not rely on a second process reading its flags right.
    """
    from resolver.face_shadow import resolve_auto_mode

    mode = resolve_auto_mode(db_url)
    if mode == "auto":
        return False, "auto_mode_enabled"
    if mode == "unknown":
        return False, "transfer_budget_unavailable"
    return True, mode


def _refused(reason: str, summary: dict, *, ledger: dict | None = None,
             hint: str | None = None) -> dict:
    """A run that costs nothing says why, in the same shape as one that ran."""
    eligible = int(summary.get("eligible") or 0)
    output: dict = {"ok": False, "mode": "refused", "eligible": eligible,
                    "films_scanned": summary.get("films_scanned"),
                    "by_reason": {reason: eligible},
                    "hint": hint or ("set FACE_ONLY_ANALYSIS_ENABLED=true to spend transfer"
                                     if reason == "disabled" else reason)}
    if ledger is not None:
        output["guardian"] = ledger
    return output


def _endpoint_guard() -> tuple[str, str]:
    """An empty string, or the reason a run cannot reach its extraction address and a hint.

    The extraction child fetches its ranges over HTTP from the resolver, and which
    address works depends on the container this runs in. On the night of 0.8.20 the
    sync side reached for loopback and spent nineteen films on one bare reason, so a
    dead address is named before the first byte rather than after the last film. The
    hint may say how the address is reached, never which address that is.
    """
    base = phash_endpoint.admin_base()
    answer = phash_endpoint.probe(base)
    if answer == phash_endpoint.REACHABLE:
        return "", ""
    return causes.reason_for("generation_failed", answer), (
        f"no answer from the resolver address ({phash_endpoint.shape(base)});"
        " set PHASH_RESOLVER_URL or RESOLVER_API_URL (nothing spent)")


def _run_worker(conn, passes: int) -> dict:
    """Hand the filed rows to the standard worker, one cycle at a time."""
    from resolver.face_analysis_worker import queue_enabled, run_cycle

    if not queue_enabled(conn):
        return {"reason": "worker_disabled", "processed": 0, "states": {}}
    states: dict[str, int] = {}
    processed = 0
    unwritten = 0
    unattributed = 0
    for _ in range(max(0, int(passes))):
        if STOP.is_set():
            break
        outcome = run_cycle(conn)
        if outcome is None:
            break
        processed += 1
        key = str(outcome.get("state") or "unknown")
        states[key] = states.get(key, 0) + 1
        if outcome.get("reason") == "ledger_unwritten":
            # The film was measured and the records were refused: counted here so the
            # run cannot print ok for a pass that kept nothing.
            unwritten += 1
        elif outcome.get("state") == "done" and not (outcome.get("ledger") or {}).get("run_token"):
            # A closed row whose ledger cannot name the run that wrote it is the same
            # failure wearing a different hat, so it is refused just as loudly.
            unattributed += 1
    return {"reason": None, "processed": processed, "states": states,
            "ledger_unwritten": unwritten, "ledger_unattributed": unattributed}


def cancel_run(db_url: str | None, run_id: str, *, reason: str) -> dict:
    """Close the open rows of one face-only run and report what they already cost."""
    conn = db.connect(db_url)
    try:
        rows = conn.execute(
            "SELECT job_id, attempts FROM video_face_analysis_jobs"
            " WHERE run_id = %s AND source_kind = %s AND state = ANY(%s)"
            " ORDER BY created_at",
            (str(run_id), face_only.FACE_ONLY_SOURCE, list(face_only.ACTIVE_STATES)),
        ).fetchall()
        closed = 0
        for row in rows:
            # The transfer a cancelled film already reserved stays charged: that is
            # the ledger's own rule, so the report states it instead of hiding it.
            closed += int(face_only.cancel(conn, str(row[0]), reason=reason,
                                           attempts=int(row[1] or 0))["closed"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"ok": True, "mode": "cancel", "run_id": str(run_id), "rows_seen": len(rows),
            "rows_closed": closed, "reason": f"cancelled:{reason}", "refunded_bytes": 0}


def _paced_max_films(conn) -> int:
    """The batch this run asks for: the standing 20, or the paced one when the profile is on.

    ``main`` only calls this when ``--max-films`` was absent, so a flag still wins, and the
    profile is off by default - an untouched run asks for exactly what it always asked for.
    Nothing here decides whether a film may be paid for: ``_gate`` and the per-film budget
    inside ``face_only.run`` stop the run on their own terms whatever the number says.
    """
    try:
        from common import face_pace
        return face_pace.batch_for(conn, base_batch=STANDING_MAX_FILMS)
    except Exception:  # a missing or broken profile is the standing batch, never a crash
        return STANDING_MAX_FILMS


def _gate(conn, facts: list[dict], args, settings: dict, db_url: str | None,
          *, duplicate_losers_skipped: int = 0) -> tuple[dict | None, dict]:
    """Everything that must be true before a single byte is requested."""
    past = history(conn)
    summary = face_only.summarise(
        facts, include_cast=args.include_cast, retry_terminal=args.retry_terminal,
        estimate=lambda planned: transfer_estimate(planned, past))
    if duplicate_losers_skipped:
        # Reachable films this scan declined because a duplicate decision hides them.
        summary["duplicate_losers_skipped"] = int(duplicate_losers_skipped)
    if not args.execute:
        return {"ok": True, "mode": "dry-run", **face_only.aggregates_only(summary)}, summary
    if not _enabled():
        return _refused("disabled", summary), summary
    allowed, guard = _analysis_guard(db_url)
    if not allowed:
        return _refused(guard, summary), summary
    unreachable, hint = _endpoint_guard()
    if unreachable:
        return _refused(unreachable, summary, hint=hint), summary
    affordable, ledger = _budget_guard(conn, settings)
    return (None if affordable else _refused("daily_transfer_budget_exhausted", summary,
                                             ledger=ledger)), summary


def report(db_url: str | None, args) -> dict:
    try:
        settings = _clamped_settings()
    except phash_endpoint.EndpointError as exc:
        # An address that cannot be used is a configuration answer, not a crash: the
        # token says which of the two accepted variables is wrong, never its content.
        return _refused(exc.reason, {}, hint="configured resolver address is unusable")
    conn = db.connect(db_url)
    try:
        conn.execute("SELECT set_config('statement_timeout', %s, true)", ("90s",))
        # A named film is asked for on purpose, and --include-duplicate-losers is the
        # operator's own opt-out; neither is a verdict about the material.
        hidden = [] if (args.video_id or args.include_duplicate_losers) else sorted(
            face_only.confirmed_duplicate_losers(conn))
        facts = face_only.cohort(conn, video_ids=args.video_id or None, limit=args.limit,
                                 confirmed_duplicates=hidden)
        skipped = face_only.confirmed_duplicate_films_in_scope(
            conn, confirmed_duplicates=hidden) if hidden else 0
        refusal, summary = _gate(conn, facts, args, settings, db_url,
                                 duplicate_losers_skipped=skipped)
        conn.rollback()
        if refusal is not None:
            return refusal
        if getattr(args, "max_films", None) is None:
            args.max_films = _paced_max_films(conn)
        return _execute(conn, facts, args, settings, summary)
    except Exception as exc:
        conn.rollback()
        return {"ok": False, "mode": "error", "error": type(exc).__name__}
    finally:
        conn.close()


def _execute(conn, facts: list[dict], args, settings: dict, summary: dict) -> dict:
    run_id = args.run_id or f"fo-{os.getpid()}"
    tally = face_only.run(conn, facts=facts, extractor=extractor(settings), execute=True,
                          include_cast=args.include_cast, retry_terminal=args.retry_terminal,
                          max_films=args.max_films, run_id=run_id,
                          cancel_requested=STOP.is_set)
    conn.commit()
    output = {"ok": True, "mode": "execute", "run_id": run_id,
              "planned": summary.get("eligible"), "cost": summary.get("cost"),
              "max_films": int(args.max_films)}
    output.update(face_only.aggregates_only(tally))
    if args.via_worker:
        output["worker"] = _run_worker(conn, args.worker_passes)
        conn.commit()
        lost = int(output["worker"].get("ledger_unwritten") or 0)
        unattributed = int(output["worker"].get("ledger_unattributed") or 0)
        if lost or unattributed:
            output["ok"] = False
            output["reason"] = "ledger_unwritten" if lost else "ledger_unattributed"
            output["ledger_unwritten"] = lost
            output["ledger_unattributed"] = unattributed
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=300, help="Films to scan (1-5000)")
    parser.add_argument("--max-films", type=int, default=None,
                        help="Films to extract in one run (batch discipline; the standing "
                             f"{STANDING_MAX_FILMS}, or the paced batch when the face pace "
                             "profile is on)")
    parser.add_argument("--video-id", action="append", default=[],
                        help="Restrict to these films (repeatable)")
    parser.add_argument("--execute", action="store_true",
                        help="Extract and file rows; without it nothing is written")
    parser.add_argument("--via-worker", action="store_true",
                        help="Run the standard analysis worker cycles in this process")
    parser.add_argument("--worker-passes", type=int, default=5,
                        help="Worker cycles to run with --via-worker")
    parser.add_argument("--include-cast", action="store_true",
                        help="Also look at films that already have cast")
    parser.add_argument("--include-duplicate-losers", action="store_true",
                        help="Also scan films a duplicate decision hides behind a keeper")
    parser.add_argument("--retry-terminal", action="store_true",
                        help="Renew rows that already finished, failed or were skipped")
    parser.add_argument("--run-id", help="Tag the rows of this run (defaults to the pid)")
    parser.add_argument("--cancel-run", metavar="RUN_ID",
                        help="Close the open rows of a face-only run and exit")
    parser.add_argument("--reason", default="operator", help="Cancellation reason")
    parser.add_argument("--db-url", help="Database URL (defaults to DATABASE_URL)")
    args = parser.parse_args(argv)
    args.limit = max(1, min(int(args.limit), face_only.MAX_COHORT_SCAN))
    if args.max_films is not None:
        args.max_films = max(0, int(args.max_films))
    args.worker_passes = max(0, min(int(args.worker_passes), 500))

    signal.signal(signal.SIGTERM, lambda *_a: STOP.set())
    signal.signal(signal.SIGINT, lambda *_a: STOP.set())
    db_url = _db_url(args.db_url)
    result = (cancel_run(db_url, args.cancel_run, reason=args.reason) if args.cancel_run
              else report(db_url, args))
    print(json.dumps(face_only.aggregates_only(result), sort_keys=True, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
