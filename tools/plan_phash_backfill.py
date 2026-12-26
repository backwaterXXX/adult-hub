#!/usr/bin/env python3
"""Plan (and optionally queue) pHash generation for films that have no cast.

Usage:
    python3 tools/plan_phash_backfill.py --limit 50
    python3 tools/plan_phash_backfill.py --limit 200 --order size --apply

Fingerprinting is the gate to everything else: the pHash finds the scene in
StashDB, and the frames downloaded for it feed the face matcher. It is also the
part that costs Telegram transfer, so a batch is planned before it is queued.

Without ``--apply`` the tool only reports: the films that would be queued, what
recent finished jobs actually read and how long they took, and what that implies
for this batch. With ``--apply`` it queues them behind everything a person asked
for (priority 200), one job per film, and the worker's daily transfer budget
still stops it when the day is spent.

``--prefer-useful-cover`` is an optional ordering hint on top of that: films whose
*existing* cover the offline detector measured a usable face on are pulled forward
inside the background band (priority 180, still behind 0/100 and behind the approved
cover wave) and every other film keeps its place. It reads a private file outside the
repository, writes nothing by itself, and says nothing about who appears in a picture.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.phash_backfill import ORDERS, BACKFILL_PRIORITY, enqueue, plan  # noqa: E402

PLAN_KEYS = ("video_id", "duration", "cover_useful", "priority")


def _short(film: dict) -> dict:
    return {"video_id": film["video_id"], "title": film["title"],
            "duration": film["duration"], "channel_name": film["channel_name"],
            "favourites": film["favourites"], "views": film["views"]}


def plan_digest(candidates: list[dict]) -> str:
    """A hash over the order and the priorities only, so a rerun can be compared."""
    body = "".join(json.dumps({key: film.get(key) for key in PLAN_KEYS},
                              sort_keys=True, default=str) + "\n" for film in candidates)
    return sha256(body.encode()).hexdigest()


def assert_outside_repository(target: Path) -> Path:
    """A plan file names films, so it must never land where it could be committed."""
    resolved = (target if target.is_absolute() else Path.cwd() / target).resolve()
    for root in {REPO_ROOT.resolve(), Path.cwd().resolve()}:
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        raise SystemExit(f"refusing to write a plan inside the project tree: {root}")
    return resolved


def write_plan(target: Path, report: dict, *, mode: str = "dry-run") -> str:
    """Private, atomic, 0600: the ordered rows plus the numbers that produced them."""
    target = assert_outside_repository(target)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps({"mode": mode, "order": report["order"],
                          "hint": report["hint"],
                          "candidates": [{key: film.get(key) for key in PLAN_KEYS}
                                         for film in report["candidates"]],
                          "estimate": report["estimate"]}, sort_keys=True, indent=1) + "\n"
    descriptor, name = tempfile.mkstemp(dir=str(target.parent), prefix=".plan-", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temp.chmod(0o600)
        temp.replace(target)
        target.chmod(0o600)
    finally:
        if temp.exists():
            temp.unlink()
    return str(target)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=50, help="Films to plan or queue (1-5000)")
    parser.add_argument("--order", choices=ORDERS, default="popularity",
                        help="Which films go first")
    parser.add_argument("--days", type=int, default=30,
                        help="Window used to measure what a job costs")
    parser.add_argument("--include-duplicate-losers", action="store_true",
                        help="Plan films a duplicate decision hides behind a keeper too")
    parser.add_argument("--include-with-cast", action="store_true",
                        help="Also plan films that already have a cast")
    parser.add_argument("--apply", action="store_true", help="Queue the planned films")
    parser.add_argument("--prefer-useful-cover", action="store_true",
                        help="Optional hint: a film whose existing cover shows a usable "
                             "face goes earlier inside the background band")
    parser.add_argument("--cover-ranking", type=Path, help="Private per-film cover ranking")
    parser.add_argument("--cover-meta", type=Path, help="Ranking metadata declaring its criteria")
    parser.add_argument("--plan-out", type=Path,
                        help="Write the dry-run plan here (outside the repository, 0600)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    limit = max(1, min(int(args.limit), 5000))
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()

    hints, hints_from = {}, ""
    if args.prefer_useful_cover:
        from tools import cover_useful_hint

        ranking = args.cover_ranking or cover_useful_hint.DEFAULT_RANKING
        meta = args.cover_meta or cover_useful_hint.DEFAULT_META
        expected = cover_useful_hint.production_criteria()
        criteria = cover_useful_hint.load_criteria(meta, expected=expected)
        hints, _stats = cover_useful_hint.load_ranking(ranking, criteria=criteria)
        hints_from = cover_useful_hint.ranking_digest(ranking)

    conn = db.connect(db_url)
    try:
        report = plan(conn, limit=limit, order=args.order,
                      include_with_cast=args.include_with_cast, days=args.days,
                      prefer_useful_cover=args.prefer_useful_cover, cover_hints=hints,
                      skip_confirmed_duplicates=not args.include_duplicate_losers)
        conn.rollback()
    finally:
        conn.close()

    output = {"ok": True, "mode": "apply" if args.apply else "plan",
              "order": report["order"], "films": report["films"],
              "history": report["history"], "estimate": report["estimate"],
              "hint": report["hint"],
              "duplicate_losers_known": report["duplicate_losers_known"],
              "duplicate_losers_in_window": report["duplicate_losers_in_window"],
              "ranking_sha256": hints_from or None,
              "plan_sha256": plan_digest(report["candidates"]),
              "candidates": [_short(film) for film in report["candidates"]]}
    for film, item in zip(report["candidates"], output["candidates"]):
        item["cover_useful"] = bool(film.get("cover_useful"))
        item["priority"] = int(film.get("priority", BACKFILL_PRIORITY))
    if args.plan_out:
        output["plan_file"] = write_plan(args.plan_out, report,
                                         mode="apply" if args.apply else "dry-run")
    if args.apply and report["candidates"]:
        output["queued"] = enqueue(db_url, report["candidates"])
        output["mode"] = "apply"
    print(json.dumps(output, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
