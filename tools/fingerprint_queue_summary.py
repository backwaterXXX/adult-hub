"""Offline replay of the automatic Telegram fingerprint queue selection.

Mirrors ``_fetch_telegram_fingerprint_rows`` (``video_ids=None``) from
``sync/scene_scraper_fingerprint_backfill.py`` (lines 169-183): the eligibility
filter, ``ORDER BY a.last_attempt_at ASC NULLS FIRST, v.first_seen DESC,
v.id DESC`` and ``LIMIT``. Reads JSONL from stdin, prints counter JSON on
stdout. Standard library only; no database, no network, no identifiers in
the output.

Input lines (one JSON object each, every key required):
    {"id": "telegram:<channel>:<message>",
     "first_seen": <unix seconds>,
     "has_hash": <bool>,
     "last_attempt_at": <unix seconds or null>,
     "next_attempt_at": <unix seconds or null>}

Both attempt timestamps are null when the film has no
``external_metadata_attempts`` row; both keys must be present explicitly and
the pair must be null-null or integer-integer. The run is fail-closed: a
non-JSON line, an invalid or incomplete record and a duplicate id each fail
the run with exit code 2 and no output. Error messages name a position but
never echo record data; an invalid ``--now``/``--limit`` fails the run too.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional, Tuple

TELEGRAM_PREFIX = "telegram:"
TELEGRAM_PROVIDER = "telegram"


class InputError(Exception):
    """A usage or input problem reported as a short stderr message."""


def _valid_unix(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_unix(obj: Dict[str, Any], where: str, key: str) -> int:
    if key not in obj:
        raise InputError(f"{where}: missing {key}")
    value = obj[key]
    if not _valid_unix(value):
        raise InputError(f"{where}: {key} must be an integer number of seconds")
    return value


def _validate_video_id(obj: Dict[str, Any], where: str) -> str:
    video_id = obj.get("id")
    if not isinstance(video_id, str) or not video_id:
        raise InputError(f"{where}: missing or invalid id")
    parts = video_id.split(":")
    if len(parts) < 3 or parts[0] != TELEGRAM_PROVIDER:
        raise InputError(f"{where}: id is not a telegram video id")
    if not parts[1] or not ":".join(parts[2:]):
        raise InputError(f"{where}: id is not a telegram video id")
    return video_id


def _attempt_pair(obj: Dict[str, Any], where: str) -> Tuple[Optional[int], Optional[int]]:
    # A missing key is not a null value: the replay mirrors a SQL pair, so
    # both attempt timestamps must be present explicitly.
    for key in ("last_attempt_at", "next_attempt_at"):
        if key not in obj:
            raise InputError(f"{where}: missing {key}")
    last_attempt_at = obj["last_attempt_at"]
    next_attempt_at = obj["next_attempt_at"]
    if (last_attempt_at is None) != (next_attempt_at is None):
        raise InputError(f"{where}: attempt timestamps must be null-null or integer-integer")
    if last_attempt_at is not None and not (
            _valid_unix(last_attempt_at) and _valid_unix(next_attempt_at)):
        raise InputError(f"{where}: attempt timestamps must be integers or null")
    return last_attempt_at, next_attempt_at


def normalize_record(obj: Any, *, position: int) -> Dict[str, Any]:
    """Return a validated record dict or raise InputError.

    Nothing is silently dropped: every defect fails the run. ``position`` is a
    1-based record index that locates the defect for the operator; messages
    never echo an id, a value or any other record data.
    """
    where = f"record at position {position}"
    if not isinstance(obj, dict):
        raise InputError(f"{where}: expected a JSON object")
    video_id = _validate_video_id(obj, where)
    first_seen = _require_unix(obj, where, "first_seen")
    if "has_hash" not in obj:
        raise InputError(f"{where}: missing has_hash")
    has_hash = obj["has_hash"]
    if not isinstance(has_hash, bool):
        raise InputError(f"{where}: has_hash must be a boolean")
    last_attempt_at, next_attempt_at = _attempt_pair(obj, where)
    return {
        "id": video_id,
        "first_seen": first_seen,
        "has_hash": has_hash,
        "last_attempt_at": last_attempt_at,
        "next_attempt_at": next_attempt_at,
    }


def _sql_order(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """ORDER BY last_attempt_at ASC NULLS FIRST, first_seen DESC, id DESC.

    Stable multi-pass sort: least significant key first.
    """
    ordered = sorted(rows, key=lambda r: r["id"], reverse=True)
    ordered.sort(key=lambda r: r["first_seen"], reverse=True)
    # NULLS FIRST: rows without an attempt key sort before any timestamp.
    ordered.sort(key=lambda r: (r["last_attempt_at"] is not None, r["last_attempt_at"] or 0))
    return ordered


def select_queue(
    records: List[Any],
    now: int,
    limit: int,
    channel_id: Optional[str] = None,
) -> Tuple[List[str], Dict[str, int]]:
    """Replay the queue SELECT; return (selected ids in SQL order, counters).

    Fail-closed: an invalid or incomplete record, or a duplicate id, raises
    InputError naming a 1-based record position and no record data.
    """
    if not _valid_unix(limit) or limit < 1:
        raise InputError("--limit must be a positive integer")
    if not _valid_unix(now):
        raise InputError("--now must be an integer number of seconds")

    seen: set = set()
    eligible: List[Dict[str, Any]] = []
    no_hash = hashed_no_attempt = hashed_due_now = hashed_waiting = 0
    for index, obj in enumerate(records, start=1):
        record = normalize_record(obj, position=index)
        if record["id"] in seen:
            raise InputError(f"duplicate id at record {index}")
        seen.add(record["id"])
        if channel_id is not None and not record["id"].startswith(f"{TELEGRAM_PREFIX}{channel_id}:"):
            continue
        if not record["has_hash"]:
            no_hash += 1
            continue
        if record["next_attempt_at"] is None:
            hashed_no_attempt += 1
            eligible.append(record)
        elif record["next_attempt_at"] <= now:
            hashed_due_now += 1
            eligible.append(record)
        else:
            hashed_waiting += 1

    ordered = _sql_order(eligible)
    selected = ordered[:limit]
    selected_ids = [r["id"] for r in selected]
    selected_no_attempt = sum(1 for r in selected if r["next_attempt_at"] is None)
    stats = {
        "no_hash": no_hash,
        "hashed_no_attempt": hashed_no_attempt,
        "hashed_due_now": hashed_due_now,
        "hashed_waiting": hashed_waiting,
        "eligible": hashed_no_attempt + hashed_due_now,
        "selected": len(selected_ids),
        "deferred_by_limit": hashed_no_attempt + hashed_due_now - len(selected_ids),
        "selected_no_attempt": selected_no_attempt,
        "selected_due_now": len(selected_ids) - selected_no_attempt,
    }
    return selected_ids, stats


def _parse_argv(argv: List[str]) -> Dict[str, Optional[str]]:
    options: Dict[str, Optional[str]] = {"now": None, "limit": "100", "channel-id": None}
    names = list(options)
    i = 0
    while i < len(argv):
        arg = argv[i]
        matched = False
        for name in names:
            flag = "--" + name
            if arg == flag and i + 1 < len(argv):
                options[name] = argv[i + 1]
                i += 2
                matched = True
                break
            if arg.startswith(flag + "="):
                options[name] = arg.split("=", 1)[1]
                i += 1
                matched = True
                break
        if not matched:
            raise InputError(
                "invalid usage: --now <unix seconds> [--limit <positive int>] [--channel-id <id>]"
            )
    return options


def _parse_int(value: Optional[str], flag: str, required_message: Optional[str] = None) -> int:
    if value is None:
        raise InputError(required_message or f"{flag} is required")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise InputError(f"{flag} must be an integer") from None


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        options = _parse_argv(argv)
        now = _parse_int(options["now"], "--now")
        limit = _parse_int(options["limit"], "--limit")
        channel_id = options["channel-id"]
        if channel_id is not None and channel_id == "":
            raise InputError("--channel-id must not be empty")
        try:
            raw = sys.stdin.read()
        except OSError:
            raise InputError("could not read stdin") from None
        records: List[Any] = []
        for line_number, line in enumerate(raw.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                raise InputError(f"line {line_number}: invalid JSON") from None
        _selected, stats = select_queue(records, now, limit, channel_id)
    except InputError as exc:
        sys.stderr.write(f"fingerprint_queue_summary: {exc}\n")
        return 2
    sys.stdout.write(json.dumps(stats, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        sys.stderr.write("fingerprint_queue_summary: invalid input or usage\n")
        sys.exit(2)
