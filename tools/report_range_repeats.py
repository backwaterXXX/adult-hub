#!/usr/bin/env python3
"""Offline report on repeated background range fetches (Etap 3A measurement).

Reads the bounded JSONL event files written by the opt-in range probe
(``RANGE_PROBE_ENABLED=1`` in the resolver/sync workers) and answers, per
confirmed material version and variant, how many bytes were fetched over
HTTP between the background gateway and the resolver, how much of that was
repeated (sum of received interval lengths minus the length of their union),
and how the repeats split between within-task retries and across-task overlap.

    report_range_repeats.py /data/cache/phash-ranges/_probe --top 10
    report_range_repeats.py PROBE_DIR --json report.json --since 2026-12-20T00:00 --until 2026-12-23
    report_range_repeats.py --demo            # self-check on synthetic events
    report_range_repeats.py PROBE_DIR --metrics-log resolver.log

The four cost layers stay separate and are never summed together: budget
reservations (usage.json mirror of the pre-charge), local cache reads (disk
.range files and in-process RAM segments), inter-service HTTP bytes (responses
the gateway actually received) and provider (Telegram) bytes. Provider bytes
are NOT attributable from this layer: the resolver's own ``transfer_metrics``
periodic lines only aggregate them per role, so ``--metrics-log`` adds them as
a contextual denominator with an explicit coverage caveat, and the HTTP number
is the upper bound of what those fetches cost upstream at most.

Repeated bytes are *potentially avoidable*, not a measured saving: closing
them requires the shared-identity work (T4) that this measurement informs.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Optional

# Run as a script: make the checkout importable so `common.*` resolves.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import range_probe  # noqa: E402

GB = 1e9


def fmt_gb(value: int) -> str:
    return f"{value} B ({value / GB:.4f} GB)"


def parse_time(raw: Optional[str]) -> Optional[float]:
    """Epoch seconds or ISO 8601; an explicit UTC offset is honoured, not overwritten."""
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        raise SystemExit(f"Invalid timestamp: {raw!r} (use epoch seconds or ISO 8601)")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).timestamp()


def parse_metrics_log(path: str) -> dict:
    """Pull the resolver's own aggregate transfer lines for provider context.

    Only per-role totals exist there (no material key), so this is a coverage
    statement, never an attribution of provider bytes to materials.
    """
    out = {"files_read": 0, "runs": {}, "bad_lines": 0}
    runs: dict[str, dict] = out["runs"]
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError as exc:
        out["error"] = type(exc).__name__
        return out
    with handle:
        for raw in handle:
            index = raw.find("transfer_metrics {")
            if index < 0:
                continue
            out["files_read"] += 1
            try:
                record = json.loads(raw[index + len("transfer_metrics "):])
            except ValueError:
                out["bad_lines"] += 1
                continue
            run = str(record.get("run_id") or "?")
            cumulative = record.get("cumulative") or {}
            background = record.get("background") or cumulative
            entry = runs.setdefault(run, {"latest_at": 0.0, "provider_payload_bytes": 0,
                                          "cache_hit_bytes": 0, "client_bytes": 0})
            logged_at = float(record.get("logged_at") or 0.0)
            if logged_at >= entry["latest_at"]:
                entry["latest_at"] = logged_at
                entry["provider_payload_bytes"] = int(background.get("provider_payload_bytes", 0) or 0)
                entry["cache_hit_bytes"] = int(background.get("cache_hit_bytes", 0) or 0)
                entry["client_bytes"] = int(background.get("client_bytes", 0) or 0)
    return out


def demo_events() -> list[dict]:
    """The canonical command example: [0,100), [50,150), [0,100) -> 300/150/150."""
    base = {"v": range_probe.EVENT_VERSION, "ts": 1_767_000_000.0,
            "mat": "demo", "job": "job-1", "conf": 1}
    events = [dict(base, k="meta", size=150, conf=1)]
    for start, end in ((0, 100), (50, 150), (0, 100)):
        events.append(dict(base, k="net", s=start, e=end, b=end - start, a=1))
    return events


def print_report(summary: dict, stats: dict, top: int, metrics: Optional[dict]) -> None:
    totals = summary["totals"]
    coverage = summary["coverage"]
    received = totals["received_http_bytes"]
    duplicates = stats.get("duplicate_paths") or 0
    print("Range-repeat measurement report (Etap 3A, T1)")
    print("=============================================")
    print(f"Event files read:      {stats['files']} "
          f"(unreadable: {stats['unreadable_files']}, saturated: {stats['saturated_files']},"
          f" bad lines: {stats['bad_lines']}"
          + (f", duplicate paths skipped: {duplicates}" if duplicates else "") + ")")
    print(f"Confirmed materials:   {totals['materials']}   tasks: {totals['jobs']}")
    print()
    print(f"HTTP layer (gateway <-> resolver, actually received): "
          f"{fmt_gb(received)} in {totals['http_responses']} responses "
          f"(failed attempts with no bytes: {totals['http_attempts_failed']})")
    print(f"  unique (union):      {fmt_gb(totals['unique_http_bytes'])}")
    print(f"  repeated total:      {fmt_gb(totals['repeated_bytes_total'])} "
          f"= {totals['repeat_pct_of_received_http']}% of received HTTP bytes (denominator: "
          f"{received} B)")
    print(f"    within-task:       {fmt_gb(totals['repeated_bytes_in_task'])} "
          f"(retries/overlapping requests of one task)")
    print(f"    across-tasks:      {fmt_gb(totals['repeated_bytes_across_tasks'])} "
          f"(same range fetched by different tasks)")
    print(f"Budget layer:          reserved {fmt_gb(totals['reserved_bytes'])}, "
          f"refunded {fmt_gb(totals['refunded_bytes'])} (pre-charge, not a transfer)")
    print(f"Local cache reads:     {fmt_gb(totals['cache_hit_bytes'])} served without network "
          f"in {totals['cache_hit_reads']} reads (disk block IO: "
          f"{fmt_gb(totals['local_disk_read_bytes'])})")
    print("Layers are reported separately; the same byte is never summed twice.")
    print()
    unconfirmed = coverage["unconfirmed_identity"]
    print(f"Unconfirmed identity:  {unconfirmed['received_http_bytes']} B received in "
          f"{unconfirmed['http_responses']} responses across "
          f"{len(unconfirmed['jobs'])} tasks (kept out of material groups)")
    if totals["received_http_bytes"]:
        conf_ok = unconfirmed["received_http_bytes"] <= totals["received_http_bytes"]
        print(f"Identity coverage:     unconfirmed share "
              f"{unconfirmed['received_http_bytes'] / received * 100:.2f}% of received HTTP bytes"
              + ("" if conf_ok else " (exceeds confirmed total: window split)"))
    if metrics is not None:
        print()
        print("Provider (Telegram) context from resolver transfer_metrics lines:")
        if metrics.get("error"):
            print(f"  could not read metrics log: {metrics['error']}")
        elif not metrics["runs"]:
            print("  no transfer_metrics lines found")
        for run, entry in sorted(metrics["runs"].items()):
            print(f"  run {run}: background provider_payload_bytes="
                  f"{fmt_gb(entry['provider_payload_bytes'])} "
                  f"cache_hit_bytes={fmt_gb(entry['cache_hit_bytes'])} "
                  f"client_bytes={fmt_gb(entry['client_bytes'])} (cumulative, since process start)")
        print("  caveat: role-wide totals without a material key; they bound but do not "
              "attribute Telegram bytes to the materials above.")
    print()
    print(f"Top materials by repeated bytes (of {len(summary['materials'])} shown up to {top}):")
    ranked = sorted(summary["materials"].items(),
                    key=lambda item: item[1]["repeated_bytes_total"], reverse=True)
    for mat, entry in ranked[:top]:
        if entry["received_http_bytes"] <= 0 and entry["cache_hit_bytes"] <= 0:
            continue
        print(f"  material {mat}: size={entry.get('total_size', '?')} tasks={entry['job_count']} "
              f"received={fmt_gb(entry['received_http_bytes'])} "
              f"unique={fmt_gb(entry['unique_http_bytes'])} "
              f"repeated={fmt_gb(entry['repeated_bytes_total'])} "
              f"({entry['repeat_pct_of_received_http']}% of its received bytes) "
              f"in-task={fmt_gb(entry['repeated_bytes_in_task'])} "
              f"across={fmt_gb(entry['repeated_bytes_across_tasks'])} "
              f"hits={fmt_gb(entry['cache_hit_bytes'])} "
              f"unfinished_tasks={entry['jobs_unfinished']}")
    print()
    print(summary["disclaimer"])


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline report of repeated background range fetches (range probe).")
    parser.add_argument("paths", nargs="*", help="probe directories or event files")
    parser.add_argument("--json", dest="json_out", help="also write the full summary as JSON")
    parser.add_argument("--since", help="window start (epoch seconds or ISO 8601, UTC)")
    parser.add_argument("--until", help="window end (epoch seconds or ISO 8601, UTC)")
    parser.add_argument("--metrics-log", help="resolver log containing transfer_metrics lines")
    parser.add_argument("--top", type=int, default=15, help="material rows to print")
    parser.add_argument("--demo", action="store_true",
                        help="run the built-in synthetic example instead of reading files")
    args = parser.parse_args(argv)

    if args.demo:
        events = demo_events()
        stats = {"files": 0, "lines": len(events), "bad_lines": 0,
                 "saturated_files": 0, "unreadable_files": 0, "duplicate_paths": 0}
        expected = (300, 150, 150)
        summary = range_probe.summarize(events)
        totals = summary["totals"]
        got = (totals["received_http_bytes"], totals["unique_http_bytes"],
               totals["repeated_bytes_total"])
        print_report(summary, stats, args.top, None)
        print(f"demo check: expected received/unique/repeated = {expected}, got {got} "
              f"-> {'OK' if got == expected else 'MISMATCH'}")
        return 0 if got == expected else 1

    if not args.paths:
        parser.error("give at least one probe directory or event file (or --demo)")
    events, stats = range_probe.read_events(args.paths)
    summary = range_probe.summarize(events, since=parse_time(args.since),
                                     until=parse_time(args.until))
    metrics = parse_metrics_log(args.metrics_log) if args.metrics_log else None
    print_report(summary, stats, args.top, metrics)
    if args.json_out:
        payload = dict(summary, files=stats,
                       generated_at=datetime.now(timezone.utc).isoformat())
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, sort_keys=True, default=sorted)
        print(f"JSON written: {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
