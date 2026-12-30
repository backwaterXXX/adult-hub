#!/usr/bin/env python3
"""Read-only: the per-client playback measurement baseline for one named window.

Usage:
    python3 tools/report_playback_measurement.py --window-start 2026-12-29T12:10:37 \
        --window-end 2027-01-05T00:00:00 --cutover 2026-12-29T12:10:37 --out ./measure.json
    python3 tools/report_playback_measurement.py --hours 168
    python3 tools/report_playback_measurement.py --window-start ... --window-end ... \
        --expect-sha 6a1c...   # prove a re-read of a frozen window is the same report

ROADMAP "Teraz 1" asks for the baseline as *a read and an export of aggregates*, and a
release cut is frozen by its own instant, so the read has to be repeatable from a shell on
the resolver host. It does not ask for a new public route, and every number this prints is
reachable without one, so the report ships here instead of widening the HTTP surface: the
admin router is reachable from the same loopback the panel already uses, and a route earns
a caller that has to be authenticated, rate limited and kept honest about privacy forever.

Guarantees:
* every statement goes through a guard that refuses anything that is not a read, inside a
  ``BEGIN READ ONLY`` transaction whose ``transaction_read_only`` flag is confirmed from the
  server and ended with ``ROLLBACK``;
* one bounded read per table (``FETCH_LIMIT`` rows), and a bounded read is published as
  ``row_counts.truncated`` rather than as a total;
* the payload is aggregates only -- the producer already refuses an ip, a user agent, a
  device, a session or a video identifier, and a self-check here refuses to print one;
* the window's linkage is published per kind, so the viewer's own delivery and prewarm traffic
  are two measurements, and the blended figure is labelled an artefact instead of a criterion;
* nothing is prefetched, nothing is written, no flag or retention rule is touched.

Exit codes: 0 a report, 2 a refused or malformed request, 3 a database that could not be
read. A failure names itself on stderr and never prints a traceback.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from resolver import playback_measurement as measure  # noqa: E402

#: The only statement heads this report may send. Anything else is a bug in a called
#: module, and it stops here instead of reaching the database.
READ_ONLY_HEADS = ("select", "with", "show", "set", "begin read only", "rollback",
                   "end", "abort")

#: A window has to be named by an instant, not by prose, or a re-read is a different cut.
_INSTANT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?$")

#: The payload must stay aggregates. A raw identifier would be a leak, not a report.
_IDENTIFIER_KEYS = frozenset({
    "client_ip", "ip", "user_agent", "device_id", "session_id", "video_id",
    "playback_session_id", "token", "title", "path",
})
_HEXISH = re.compile(r"^[0-9a-f]{32,64}$")


class UsageError(Exception):
    """A request this tool will not attempt, reported as one short line."""


#: A waiting read is worse for the resolver host than a missing report.
_LOCK_TIMEOUT_MS = 250


def _ms(value: Any) -> int:
    """A timeout in whole milliseconds, or a refusal.

    ``SET`` is not parameterised, so the number is interpolated into the statement and must
    therefore be a number first; a string with anything else in it never reaches the server.
    """
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise UsageError("statement_timeout_ms must be a whole number of milliseconds")
    try:
        return int(str(value))
    except ValueError:
        raise UsageError("statement_timeout_ms must be a whole number of milliseconds") from None


class ReadOnlyConn:
    """Forwards reads and refuses to carry a write, whatever module calls it."""

    def __init__(self, conn):
        self._conn = conn
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        head = " ".join(str(sql).split())[:40].lower()
        if not head.startswith(READ_ONLY_HEADS):
            raise UsageError(f"refusing a non-read statement: {head!r}")
        self.statements.append(head)
        return self._conn.execute(sql, params)

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()


def _db_url(raw: str | None) -> str:
    url = (raw or os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "").strip()
    if not url:
        raise UsageError("no database URL: pass --db-url or set DATABASE_URL")
    return url


def _instant(value: str, name: str) -> str:
    if not _INSTANT_RE.match(value.strip()):
        raise UsageError(f"--{name} must be an instant like 2026-12-29T12:10:37Z")
    return value.strip()


def _carries_identifier(value: Any) -> bool:
    """Whether a value could *be* an identifier, as opposed to a measurement of one.

    The report states how often a column was filled in, so ``cohorts[].coverage.video_id``
    is a ratio and a count, never a film. Refusing a number under an identifier key would
    not protect anything; it would only make an honest report unprintable.
    """
    if isinstance(value, (str, bytes)):
        return bool(value)
    if isinstance(value, (list, tuple, set, dict)):
        items = value.values() if isinstance(value, dict) else value
        return any(_carries_identifier(item) for item in items)
    return False


def assert_no_identifiers(payload: Any, where: str = "report") -> None:
    """Refuse to print a payload that grew a raw identifier since the report was built."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).lower() in _IDENTIFIER_KEYS and _carries_identifier(value):
                raise UsageError(f"{where}.{key} carries a raw identifier")
            assert_no_identifiers(value, f"{where}.{key}")
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            assert_no_identifiers(value, f"{where}[{index}]")
    elif isinstance(payload, str) and _HEXISH.match(payload) and where.split(".")[-1] != "content_sha256":
        raise UsageError(f"{where} carries an opaque identifier")


def write_report(payload: dict[str, Any], destination: Path) -> Path:
    """Publish the report atomically, readable by its owner only."""
    destination = destination.expanduser()
    parent = destination.parent if str(destination.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=str(parent), prefix=".measure-", suffix=".tmp")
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


#: The two kinds a session window is read over, published apart.  The manual baseline cut
#: quoted one linkage figure for both together (``cancel-result.md`` §5): 89.3 % over 178 rows
#: that were really 161 playback + 17 prewarm, which left an honest *interval* of 88.2-98.8 %
#: instead of a measurement.  Two exact numbers per kind retire that interval.
_LINKAGE_KINDS = ("playback", "prewarm")


def playback_prewarm_view(report: dict[str, Any]) -> dict[str, Any]:
    """The same window's linkage split by kind, folded from rows this read already took.

    No second query: every number here comes out of ``background.kinds``, which the report
    builds from one bounded read plus one per-kind aggregate.  The blended figure stays
    published but is labelled as the artefact it is, so nobody can quote it as the criterion.
    """
    kinds = (report.get("background") or {}).get("kinds") or {}
    per_kind: dict[str, Any] = {}
    blended_events = blended_stated = 0
    for kind in _LINKAGE_KINDS:
        bucket = kinds.get(kind) or {}
        events = int(bucket.get("events") or 0)
        stated = int(bucket.get("session_id_stated") or 0)
        blended_events += events
        blended_stated += stated
        per_kind[kind] = {
            "events": events,
            "bytes": int(bucket.get("bytes") or 0),
            "session_id_stated": stated,
            # None stays None: a kind this window did not serve measured nothing.
            "session_id_coverage": bucket.get("session_id_coverage"),
            "overload_requests": int(bucket.get("overload_requests") or 0),
            "cancelled_requests": int(bucket.get("cancelled_requests") or 0),
        }
    return {
        "kinds": per_kind,
        "blended": {
            "events": blended_events,
            "session_id_stated": blended_stated,
            "session_id_coverage": (measure._coverage(blended_stated, blended_events)
                                    if blended_events else None),
            "usable_as_criterion": False,
            "why": ("blends the viewer's own delivery with prewarm traffic; the per-kind "
                    "coverages above are the answer"),
        },
        "queue_dimension": {
            "measured_here": False,
            "where": ("the session read path folds the event-time queue token into "
                      "server_queue_at_event; this report's usage read selects no detail "
                      "column, so it states nothing about the governor's queue"),
        },
    }


def build(db_url: str, *, window_start: str | None, window_end: str | None,
          cutover: str | None, hours: int, limit: int,
          statement_timeout_ms: int) -> dict[str, Any]:
    """One verified read-only transaction, one report."""
    # `SET` accepts no bind parameter, so each ceiling is proven an integer and interpolated as a
    # literal; a value that is not a number is refused before a socket opens.
    ceiling = _ms(statement_timeout_ms)
    raw = db.connect(db_url, connect_timeout=5)
    conn = ReadOnlyConn(raw)
    try:
        conn.execute("BEGIN READ ONLY")
        conn.execute(f"SET LOCAL statement_timeout = {ceiling}")
        conn.execute(f"SET LOCAL lock_timeout = {_LOCK_TIMEOUT_MS}")
        verified = conn.execute("SHOW transaction_read_only").fetchone()
        if str(verified[0]).lower() != "on":
            raise UsageError("the session is not read-only; nothing was reported")
        report = measure.read_measurement_report(
            conn, window_start=window_start, window_end=window_end, cutover=cutover,
            hours=hours, limit=limit)
        report["read_only"] = {
            "transaction": "BEGIN READ ONLY",
            "verified": True,
            "statement_timeout_ms": ceiling,
            "statements": len(conn.statements),
        }
        # Derived from the read above, inside the same read-only transaction: the window's
        # linkage asked per kind, so a blended percentage is never the criterion number.
        report["playback_vs_prewarm"] = playback_prewarm_view(report)
        conn.rollback()
        return report
    except Exception:
        # A read that failed halfway must not leave an open transaction behind either.
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="report_playback_measurement.py",
        description="Read-only per-client playback measurement baseline for one window.")
    parser.add_argument("--window-start", dest="window_start", default=None,
                        help="frozen cut instant; omit to derive the window from --hours")
    parser.add_argument("--window-end", dest="window_end", default=None,
                        help="cut instant the baseline stops at; omit for the newest sample")
    parser.add_argument("--cutover", default=None,
                        help="release instant that splits each cohort into before/after")
    parser.add_argument("--hours", type=int, default=168,
                        help="window length when --window-start is absent (default 168)")
    parser.add_argument("--limit", type=int, default=measure.FETCH_LIMIT,
                        help="row cap per client table; a capped read is reported as such")
    parser.add_argument("--statement-timeout-ms", dest="statement_timeout_ms", type=int,
                        default=5000, help="per-statement ceiling for this read (default 5000)")
    parser.add_argument("--db-url", dest="db_url", default=None,
                        help="PostgreSQL URL; defaults to DATABASE_URL then HUB_DB_URL")
    parser.add_argument("--out", default=None, help="write the report here instead of stdout")
    parser.add_argument("--expect-sha", dest="expect_sha", default=None,
                        help="fail (exit 2) unless this read hashes to exactly that value")
    return parser


def _request(args: argparse.Namespace) -> dict[str, Any]:
    """The named read, or the reason this invocation will not be attempted.

    Bounds are checked here rather than trusted from the flags because a wider read on a
    live resolver host is a load incident, and a window named in prose is not a cut.
    """
    hours = int(args.hours)
    if not 1 <= hours <= 24 * 365:
        raise UsageError("--hours must be between 1 and 8760")
    limit = int(args.limit)
    if not 1 <= limit <= measure.FETCH_LIMIT:
        raise UsageError(f"--limit must be between 1 and {measure.FETCH_LIMIT}")
    timeout = int(args.statement_timeout_ms)
    if not 100 <= timeout <= 60000:
        raise UsageError("--statement-timeout-ms must be between 100 and 60000")
    for name in ("window_start", "window_end", "cutover"):
        value = getattr(args, name)
        if value:
            setattr(args, name, _instant(value, name.replace("_", "-")))
    return {
        "window_start": args.window_start, "window_end": args.window_end,
        "cutover": args.cutover, "hours": hours, "limit": limit, "statement_timeout_ms": timeout,
    }


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = build(_db_url(args.db_url), **_request(args))
        assert_no_identifiers(report)
        if args.expect_sha and report["content_sha256"] != args.expect_sha.strip().lower():
            print("window drifted: %s != %s" % (report["content_sha256"], args.expect_sha),
                  file=sys.stderr)
            return 2
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except SystemExit:
        raise
    except Exception:
        print("playback measurement is unavailable: the database could not be read",
              file=sys.stderr)
        return 3
    body = json.dumps(report, sort_keys=True, default=str)
    if args.out:
        write_report(report, Path(args.out))
        print("%s %s" % (report["content_sha256"], args.out))
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
