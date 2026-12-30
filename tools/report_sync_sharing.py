#!/usr/bin/env python3
"""Read-only report on what the background gateway's range sharing was worth.

The pHash and visual workers pull aligned blocks through the gateway in
``sync/video_fingerprints.py``, which gates a block so the consumers racing on it pay for
it once. That gateway books two separate figures into the process ledger and writes one
``sync_ranges {…}`` line where a transfer ends; this tool reads those lines and answers,
per process:

* the real transfer — blocks that arrived over HTTP and the bytes that came with them;
* the avoided downloads — consumers served a block whose trip another consumer had
  already paid for, and the block lengths those consumers never requested;
* what sharing is worth as a share of would-be traffic: ``saved / (transferred + saved)``.

    report_sync_sharing.py /path/to/sync.log
    report_sync_sharing.py sync.log --json report.json

Nothing here is a number the tool invents. A file with no such lines (a release before
this ledger, or ``TRANSFER_METRICS_LOG_ENABLED=false``), a run whose ``seq`` has a hole or
starts inside itself, and a counter set that contradicts itself are each published as
NOT MEASURED with the reason, never as zero and never as a guess. Two figures are
unmeasured by construction and printed as such: bytes spared on a block this process never
paid for (an earlier job's cached ranges have no payer to prove the avoided request) and
any per-task split, because the gateway proves only that a served consumer was not the one
that paid for the trip, never which task it belonged to.

A zero that IS a measurement stays printed as zero: a transfer whose consumers never
contended on a block genuinely avoided nothing.

Exit codes: 0 a report, 2 a refused or malformed request, 3 a log that could not be read.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

#: The whole line shape this tool reads: one bounded JSON object behind this marker.
LINE_MARKER = "sync_ranges {"

#: The four counters the gateway books. A line missing any of them is from a release that
#: did not keep this ledger, which is a reason, not a zero.
COUNTERS = ("blocks_fetched", "transfer_bytes", "shared_joins", "saved_bytes")

#: What this ledger cannot prove, stated once per report so a reader never mistakes the
#: absence of a figure for the absence of sharing.
NOT_MEASURED = [
    "bytes spared on a block this process never paid for (an earlier job's cached ranges"
    " have no payer here, so the avoided request cannot be proved)",
    "any split per task: the gateway proves that a served consumer was not the consumer"
    " that paid for the block, not which task it belonged to",
]


class UsageError(Exception):
    """A request this tool will not attempt, reported as one short line."""


def parse_log(path: Path) -> dict[str, Any]:
    """Every gateway line in the file, grouped by the process that wrote it.

    Anonymous by construction: ``run_id`` is the writer's random instance id and the
    ledger carries no film, account or path.
    """
    runs: dict[str, list[dict[str, Any]]] = {}
    out: dict[str, Any] = {"lines": 0, "bad_lines": 0, "runs": runs}
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError as exc:
        raise UsageError(f"the log could not be read: {type(exc).__name__}") from exc
    with handle:
        for raw in handle:
            index = raw.find(LINE_MARKER)
            if index < 0:
                continue
            try:
                record = json.loads(raw[index + len(LINE_MARKER) - 1:])
            except ValueError:
                out["bad_lines"] += 1
                continue
            out["lines"] += 1
            runs.setdefault(str(record.get("run_id") or "?"), []).append({
                "seq": record.get("seq"),
                "logged_at": record.get("logged_at"),
                "delta": record.get("delta") if isinstance(record.get("delta"), dict) else {},
                "cumulative": (record.get("cumulative")
                               if isinstance(record.get("cumulative"), dict) else {}),
            })
    return out


def _counters(block: dict[str, Any]) -> dict[str, int]:
    return {name: int(block.get(name) or 0) for name in COUNTERS}


def _contradiction(total: dict[str, int]) -> str | None:
    """Why these counters cannot carry a figure, or ``None`` when they can.

    A booked download needs a paid block: the gateway books a join only for a block this
    process fetched, so savings without a block mean the series is not one ledger's story.
    """
    if total["shared_joins"] > 0 and total["saved_bytes"] <= 0:
        return "downloads were booked as avoided with no block length behind them"
    if total["saved_bytes"] > 0 and total["blocks_fetched"] <= 0:
        return "bytes were booked as avoided with no block this process fetched"
    return None


def fold_run(lines: list[dict[str, Any]]) -> dict[str, Any]:
    """One process's series: summed deltas, or the reason the series carries no figure."""
    seqs = [line["seq"] for line in lines]
    if any(not isinstance(seq, int) or isinstance(seq, bool) for seq in seqs):
        return {"measured": False, "reason": "a line carried no sequence number",
                "lines": len(lines)}
    if seqs != list(range(seqs[0], seqs[0] + len(seqs))):
        return {"measured": False,
                "reason": "the sequence jumps, so a window of this run is missing",
                "lines": len(lines)}
    if seqs[0] != 1:
        return {"measured": False,
                "reason": f"the log starts inside this run at seq {seqs[0]}",
                "lines": len(lines)}
    if any(field not in line["delta"] for line in lines for field in COUNTERS):
        return {"measured": False,
                "reason": "the lines predate the sync sharing ledger",
                "lines": len(lines)}
    total: dict[str, int] = dict.fromkeys(COUNTERS, 0)
    for line in lines:
        for name, value in _counters(line["delta"]).items():
            total[name] += value
    if any(value < 0 for value in total.values()):
        return {"measured": False, "reason": "a delta moved backwards", "lines": len(lines)}
    contradiction = _contradiction(total)
    if contradiction is not None:
        return {"measured": False, "reason": contradiction, "lines": len(lines),
                "counters": total}
    would_be = total["transfer_bytes"] + total["saved_bytes"]
    return {
        "measured": True,
        "lines": len(lines),
        "counters": total,
        "savings_share": (round(total["saved_bytes"] / would_be, 4) if would_be else None),
        "not_measured": list(NOT_MEASURED),
    }


def build(path: Path) -> dict[str, Any]:
    parsed = parse_log(path)
    report: dict[str, Any] = {
        "source": str(path),
        "lines": parsed["lines"],
        "bad_lines": parsed["bad_lines"],
        "runs": {},
        "not_measured": list(NOT_MEASURED),
    }
    if not parsed["runs"]:
        report["status"] = "NO DATA"
        report["reason"] = ("no sync_ranges lines in this file: either no background"
                            " transfer ran, the release predates this ledger, or"
                            " TRANSFER_METRICS_LOG_ENABLED=false silenced it")
        return report
    for run_id, lines in sorted(parsed["runs"].items()):
        report["runs"][run_id] = fold_run(lines)
    report["status"] = ("measured" if any(run["measured"]
                                          for run in report["runs"].values())
                        else "NO DATA")
    return report


def _gib(value: int) -> str:
    return f"{value / (1024 * 1024):.2f} MiB"


def print_report(report: dict[str, Any]) -> None:
    print("Background gateway range sharing (sync_ranges lines only)")
    print(f"  source: {report['source']}  lines={report['lines']}"
          f"  unusable={report['bad_lines']}")
    if report["status"] == "NO DATA":
        print(f"  status: NO DATA - {report.get('reason', 'every run refused its own figures')}")
        print("  Nothing is estimated here: an unmeasured saving is reported as unmeasured.")
        return
    for run_id, run in report["runs"].items():
        print(f"  run {run_id}  lines={run['lines']}")
        if not run["measured"]:
            print(f"    status: NOT MEASURED - {run['reason']}")
            continue
        counters = run["counters"]
        share = run["savings_share"]
        print(f"    blocks fetched      {counters['blocks_fetched']:>10}"
              f"   transfer            {_gib(counters['transfer_bytes']):>10}")
        print(f"    avoided downloads   {counters['shared_joins']:>10}"
              f"   avoided bytes       {_gib(counters['saved_bytes']):>10}")
        print(f"    share of would-be traffic:"
              f" {'not measurable' if share is None else f'{share * 100:.1f}%'}"
              f"  (saved / (transferred + saved))")
    print("  Not measured, never guessed:")
    for item in NOT_MEASURED:
        print(f"    - {item}")


def write_report(report: dict[str, Any], destination: Path) -> Path:
    """Publish the JSON payload atomically, readable by its owner only."""
    destination = destination.expanduser()
    parent = destination.parent if str(destination.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=str(parent), prefix=".sharing-", suffix=".tmp")
    temp = Path(temp_name)
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as stream:
            json.dump(report, stream, sort_keys=True, default=str)
            stream.write("\n")
        temp.replace(destination)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return destination


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="report_sync_sharing.py",
        description="Read-only report on the background gateway's range sharing.")
    parser.add_argument("log", help="a sync log containing sync_ranges lines")
    parser.add_argument("--json", dest="json_out", default=None,
                        help="write the report here as well as printing it")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    path = Path(args.log)
    try:
        report = build(path)
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"the log could not be read: {type(exc).__name__}", file=sys.stderr)
        return 3
    print_report(report)
    if args.json_out:
        write_report(report, Path(args.json_out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
