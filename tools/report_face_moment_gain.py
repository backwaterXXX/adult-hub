#!/usr/bin/env python3
"""Read-only: the independent moments a named set of films has after migration 0058.

Usage:
    python3 tools/report_face_moment_gain.py --ids-file cohort.txt --since 2026-12-25T14:45
    python3 tools/report_face_moment_gain.py --video-id A --video-id B \\
        --since 2026-12-25 --out ./gain.json

Answers one question for an explicit cohort: how many *unique films* hold 0, 1 or at
least 2 independent moments in the durable ledger, measured with the production rules
(the counts are what ``video_face_evidence.certify_moments`` left behind, and the
eligibility is what ``face_only_analysis.qualify`` would apply before starting a film).

Old evidence and missing data are not counted as zeros. A film whose newest ledger
predates ``--since`` is *legacy*: the pre-0058 key could store one crop no matter how
many moments the decision counted, so its real answer is "not recorded". A film with no
ledger rows is *absent*. Only a ledger row with ``moment_ordinal = 0`` - a run that
looked and certified nothing - is a measured zero.

Guarantees:
* every statement goes through a guard that refuses anything that is not a read, inside
  a ``BEGIN READ ONLY`` transaction whose ``transaction_read_only`` flag is confirmed
  from the server and ended with ``ROLLBACK``;
* no media is fetched, no frame is extracted, no queue row is filed, no flag is changed;
* the printed payload is counts only, filtered by the same allowlist the face-only route
  prints through, and a self-check refuses to emit anything shaped like a film id, a
  fingerprint or a filesystem path.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common import face_moment_gain as gain  # noqa: E402
from common import face_only_analysis as face_only  # noqa: E402

MAX_IDS = 5000
# The only statements this report may send. Anything else is a bug in a called module,
# and it stops here rather than reaching the database.
READ_ONLY_HEADS = ("select", "with", "show", "set", "begin read only", "rollback",
                   "end", "abort", "savepoint", "release savepoint")


class ReadOnlyConn:
    """Forwards reads and refuses to carry a write, whatever module calls it."""

    def __init__(self, conn):
        self._conn = conn
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        head = " ".join(str(sql).split())[:40].lower()
        if not head.startswith(READ_ONLY_HEADS):
            raise RuntimeError(f"Refusing a non-read statement in the gain report: {head!r}")
        self.statements.append(head)
        return self._conn.execute(sql, params)

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()


def read_ids(path: Path, *, limit: int = MAX_IDS) -> list[str]:
    """Film ids, one per line, ``#`` starting a comment - deduplicated, order kept."""
    ids: list[str] = []
    seen: set[str] = set()
    for line in path.read_text().splitlines():
        value = line.split("#", 1)[0].strip().strip(",\"'")
        if not value or value in seen:
            continue
        seen.add(value)
        ids.append(value)
        if len(ids) >= limit:
            break
    return ids


def _db_url(raw: str | None) -> str:
    url = (raw or os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "").strip()
    if not url:
        raise SystemExit("No database URL: pass --db-url or set DATABASE_URL")
    return url


def write_report(payload: dict[str, Any], destination: Path) -> Path:
    """Publish the aggregate file atomically, readable by its owner only.

    The report is written into a private directory next to the target and renamed, so a
    reader never sees a half-written file - and the mode is set before the content, not
    after it.
    """
    destination = destination.expanduser()
    parent = destination.parent if str(destination.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=str(parent), prefix=".gain-", suffix=".tmp")
    temp = Path(temp_name)
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as stream:
            json.dump(payload, stream, sort_keys=True, default=str)
            stream.write("\n")
        os.replace(temp, destination)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return destination


def build(args) -> dict[str, Any]:
    if args.ids_file:
        ids = read_ids(Path(args.ids_file), limit=args.limit)
    else:
        ids = list(dict.fromkeys(str(value) for value in args.video_id if value.strip()))
    if not ids:
        return {"ok": False, "mode": "refused", "reason": "no_ids",
                "hint": "pass --video-id (repeatable) or --ids-file"}
    if not str(args.since or "").strip():
        return {"ok": False, "mode": "refused", "reason": "no_start_time",
                "hint": "--since is what separates old evidence from a measured zero"}
    conn = gain.read_only_session(db, _db_url(args.db_url))
    guarded = ReadOnlyConn(conn)
    try:
        payload = gain.measure(guarded, video_ids=ids, since=args.since,
                               include_cast=args.include_cast,
                               retry_terminal=args.retry_terminal,
                               limit=args.limit, history_days=args.history_days)
    except Exception as exc:
        guarded.rollback()
        return {"ok": False, "mode": "error", "error": type(exc).__name__}
    finally:
        gain.close_session(guarded)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--video-id", action="append", default=[],
                        help="A film in the cohort (repeatable)")
    parser.add_argument("--ids-file", help="File with one film id per line")
    parser.add_argument("--since", required=True,
                        help="Start time of the new ledger shape (ISO date or timestamp)")
    parser.add_argument("--limit", type=int, default=MAX_IDS, help=f"Cap the cohort (1-{MAX_IDS})")
    parser.add_argument("--history-days", type=int, default=30,
                        help="Window for the measured transfer cost")
    parser.add_argument("--include-cast", action="store_true",
                        help="Count films that already have cast, as the route's flag does")
    parser.add_argument("--retry-terminal", action="store_true",
                        help="Count films a previous run already finished, as the route does")
    parser.add_argument("--out", help="Also write the aggregate JSON here (owner-readable)")
    parser.add_argument("--db-url", help="Database URL (defaults to DATABASE_URL)")
    args = parser.parse_args(argv)
    args.limit = max(1, min(int(args.limit), MAX_IDS))
    args.history_days = max(1, min(int(args.history_days), 3650))

    result = build(args)
    printed = face_only.aggregates_only(result) if result.get("ok") else result
    print(json.dumps(printed, sort_keys=True, default=str))
    if not printed.get("ok"):
        return 1
    if printed.get("privacy_guard") != "clean":
        print(json.dumps({"ok": False, "mode": "refused", "reason": "unit_record_shaped"},
                         sort_keys=True), file=sys.stderr)
        return 1
    if args.out:
        write_report(printed, Path(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
