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


def demo_retry_events() -> list[dict]:
    """A retry re-paying a block a first attempt already fetched: 700/1000/300 -> 200/100."""
    base = {"v": range_probe.EVENT_VERSION, "ts": 1_767_000_000.0,
            "mat": "demo-retry", "job": "job-1", "conf": 1,
            "pid": os.getpid(), "service": "sync"}
    events = [dict(base, k="meta", size=1_000, conf=1)]
    for start, end, attempt, stamp in ((0, 600, 1, 1.0), (0, 600, 2, 2.0), (500, 1_000, 1, 3.0)):
        events.append(dict(base, k="net", s=start, e=end, b=end - start, a=attempt, ts=stamp))
    return events


def _print_savings(summary: dict) -> None:
    print("ROADMAP 'Teraz 3' target row - axes separated, units named (verify836 §1)")
    savings = summary.get("savings") or {}
    totals = summary["totals"]
    if not savings.get("measured"):
        print("  status: NO DATA - no confirmed HTTP bytes in this window (the probe is off "
              "by default). No saving is estimated in its place.")
        return
    print(f"  denominator (bytes): {savings['denominator']}: {savings['denominator_bytes']} B")
    print("  BYTES axes (the target row's own unit: % of HTTP bytes received):")
    print(f"    within-block (in-task): {fmt_gb(totals['repeated_bytes_in_task'])} "
          f"= {totals['in_task_pct_of_received_http']}%  <- the ~6.0% start of 'Teraz 3'")
    print(f"    across-task:            {fmt_gb(totals['repeated_bytes_across_tasks'])}")
    print(f"    repeated total:         {fmt_gb(totals['repeated_bytes_total'])} "
          f"= {totals['repeat_pct_of_received_http']}%")
    print(f"    avoidable (a=1 overlap):{fmt_gb(savings['avoidable_http_bytes'])} "
          f"= {savings['pct_of_denominator']}% of bytes = "
          f"{totals['avoidable_pct_of_repeated_bytes']}% of repeated bytes")
    print(f"    retry floor (a>1):      {fmt_gb(savings['retry_floor_bytes'])} "
          f"= {savings['retry_floor_pct_of_denominator']}% of bytes = "
          f"{savings['retry_pct_of_repeated_bytes']}% of repeated bytes (irreducible by de-dup)")
    print("  COUNT axis (unit: number of responses - a proxy for the '~0.1%' order, "
          "NOT the byte target):")
    print(f"    a>1 responses:          {totals['responses_with_attempt_gt1']} of "
          f"{totals['http_responses']} = {savings['target_row_response_count_pct']}%")
    print("  caveat: the byte target row and the a>1 response count are different measures "
          "with different denominators; the ~0.1% is quoted in counts and the ~6.0% target in "
          "bytes, so a count never 'confirms' the byte figure (verify836 §1).")
    print("  provider (Telegram) bytes are NOT in any denominator above: transfer_metrics "
          "has no material key.")


def _print_processes(summary: dict, top: int) -> None:
    processes = summary.get("processes") or []
    attribution = (summary.get("coverage") or {}).get("process_attribution") or {}
    print(f"Per process (pid/service): {attribution.get('processes', 0)} sinks, "
          f"{attribution.get('labelled_processes', 0)} labelled")
    if not processes:
        print("  status: NO DATA - no events were read.")
        return
    if not attribution.get("labelled_processes"):
        print("  status: NO DATA for the per-process table (v1 logs carry no pid/service) - "
              "note the HTTP BYTES above ARE still measured; only per-container attribution "
              "is absent, and nothing is guessed from file names.")
        return
    for row in processes[:top]:
        pid = row["pid"] if row["pid"] is not None else "unknown"
        print(f"  {row['service']} pid={pid}: received {fmt_gb(row['received_http_bytes'])} "
              f"in {row['http_responses']} responses, repeated "
              f"{fmt_gb(row['repeated_bytes_total'])} "
              f"(a>1 {row['repeated_bytes_retry_attempts']} B, a=1 "
              f"{row['repeated_bytes_overlapping_fetches']} B), cache hits "
              f"{fmt_gb(row['cache_hit_bytes'])}")
    if len(processes) > top:
        print(f"  ... {len(processes) - top} more sinks not shown (--top)")
    if attribution.get("unlabelled_events"):
        print(f"  caveat: {attribution['unlabelled_events']} events have no pid/service and "
              "sit in the unlabelled row; the process rows are additive and never summed "
              "with the material totals.")


def _print_disjointness_notes(stats: dict) -> None:
    """Say what reading several event files cannot exclude, and when it rules nothing out.

    Only byte-identical files are dropped, so a partial overlap - a rotation that kept writing, or
    one window collected twice under different bytes - inflates the received denominator by itself
    and no whole-file digest can see it. Nothing is merged or deleted here: event-level de-dup
    across files needs unbounded memory and would erase legal repeats, so the tool states the
    assumption, and refuses the label "measurement" once the overlap is visible (revfinal §4).
    """
    if stats.get("multi_file_sinks"):
        print(f"  caveat: {stats['multi_file_sinks']} sink(s) contributed more than one event "
              "file, and everything above ASSUMES the files of one sink are disjoint. Reading "
              "them does not exclude the opposite: only byte-identical files are dropped, so a "
              "rotation that kept writing or a second collection of part of one window inflates "
              "the received denominator by itself.")
    overlap = stats.get("overlapping_prefix_files") or 0
    shared = stats.get("shared_window_files") or 0
    if overlap or shared:
        print(f"  NOT AUTHORITATIVE: {overlap} file(s) begin at an event another file of the same "
              f"sink (service|pid) begins at, and {shared} file(s) restate a whole "
              "(service|pid, first, last) window already seen. Their events are kept rather than "
              "merged, so the received, unique and repeated figures above are upper bounds on a "
              "denominator that may be partly the same traffic - quote them as an indication, "
              "never as the measurement (revfinal §4).")
        print("  recovery: point the tool at one fresh probe directory only, and re-measure; do "
              "not copy, rename or re-collect events alongside the originals.")


def print_report(summary: dict, stats: dict, top: int, metrics: Optional[dict]) -> None:
    totals = summary["totals"]
    coverage = summary["coverage"]
    received = totals["received_http_bytes"]
    duplicates = stats.get("duplicate_paths") or 0
    duplicate_files = stats.get("duplicate_files") or 0
    print("Range-repeat measurement report (Etap 3A, T1)")
    print("=============================================")
    print(f"Event files read:      {stats['files']} "
          f"(unreadable: {stats['unreadable_files']}, saturated: {stats['saturated_files']},"
          f" bad lines: {stats['bad_lines']}"
          + (f", duplicate paths skipped: {duplicates}" if duplicates else "")
          + (f", duplicate files skipped: {duplicate_files}" if duplicate_files else "") + ")")
    saturated_by = stats.get("saturated_by_process") or {}
    if saturated_by:
        ranked = sorted(saturated_by.items(), key=lambda kv: (-kv[1], kv[0]))
        shown = ", ".join(f"{proc} x{count}" for proc, count in ranked)
        print(f"Saturation by sink:    {stats['saturated_files']} marker(s) attributed to "
              f"(service|pid): {shown}")
    if duplicate_files:
        print("  note: byte-identical or aliased event files (copies, hard/symlinks, renamed "
              "rotations) were read once so the denominator does not double. Partial overlap "
              "of individual events between DIFFERENT files is not silently merged - exact "
              "event-level dedup there needs unbounded memory, so inspect the file list if "
              "you suspect a truncated rotation rather than trust a guess.")
    _print_disjointness_notes(stats)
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
    print("  repeated bytes by request attempt (adds up to the total above):")
    print(f"    retry attempts a>1:  {fmt_gb(totals['repeated_bytes_retry_attempts'])} "
          f"= {totals['retry_repeat_pct_of_received_http']}% of received HTTP bytes "
          f"(re-paid by a retry)")
    print(f"    first attempts a=1:  {fmt_gb(totals['repeated_bytes_overlapping_fetches'])} "
          f"= {totals['avoidable_pct_of_received_http']}% of received HTTP bytes "
          f"(overlapping fetches of the same block)")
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
    print()
    _print_savings(summary)
    _print_processes(summary, top)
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
        stats = range_probe.new_stats()
        stats["lines"] = len(events)
        expected = (300, 150, 150)
        summary = range_probe.summarize(events)
        totals = summary["totals"]
        got = (totals["received_http_bytes"], totals["unique_http_bytes"],
               totals["repeated_bytes_total"])
        print_report(summary, stats, args.top, None)
        print(f"demo check: expected received/unique/repeated = {expected}, got {got} "
              f"-> {'OK' if got == expected else 'MISMATCH'}")
        if got != expected:
            return 1
        retry = range_probe.summarize(demo_retry_events())
        retry_totals = retry["totals"]
        retry_expected = (1700, 1000, 700, 600, 100)
        retry_got = (retry_totals["received_http_bytes"], retry_totals["unique_http_bytes"],
                     retry_totals["repeated_bytes_total"],
                     retry_totals["repeated_bytes_retry_attempts"],
                     retry_totals["repeated_bytes_overlapping_fetches"])
        print(f"demo check (attempt split): expected received/unique/repeated/retry(a>1)"
              f"/overlap(a=1) = {retry_expected}, got {retry_got} "
              f"-> {'OK' if retry_got == retry_expected else 'MISMATCH'}")
        invariants = retry["invariants"]
        labelled = [row for row in retry["processes"] if row["labelled"]]
        print(f"demo check (invariants): {invariants}; labelled sinks: {len(labelled)}")
        return 0 if retry_got == retry_expected and all(invariants.values()) and labelled else 1

    if not args.paths:
        parser.error("give at least one probe directory or event file (or --demo)")
    # Stream: iter_events folds the window straight into summarize so the full
    # event list is never resident (verify836 §3 RAM finding).
    stats = range_probe.new_stats()
    summary = range_probe.summarize(
        range_probe.iter_events(args.paths, stats),
        since=parse_time(args.since), until=parse_time(args.until))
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
