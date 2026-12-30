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
    report_range_repeats.py --metrics-log resolver.log
    report_range_repeats.py PROBE_DIR --metrics-log resolver.log

``--metrics-log`` on its own is the offline ROADMAP "Następnie 3" report: it reads only
the resolver's existing ``transfer_metrics {json}`` lines and prints the bytes sharing
saved and their share of would-be provider traffic, per ``run_id``, from ``delta``. With
no ledger counters in those lines (an older release), with a hole in ``seq``, with a
mixed or empty window, with savings that carry no task identity, or with a booked total
the delivered traffic cannot account for, it prints NO DATA and the reason instead of a
number, and it never estimates a saving from ``client_bytes - provider_payload_bytes``.

What that booked total really measures, because the two readings differ:
``shared_fetch_saved_bytes`` is GROSS - one block per reader a paid trip served - and it
counts every avoided request whether or not the run also paid for bytes nobody received.
The NET reduction of provider traffic is bounded by ``client_bytes - provider_payload_bytes``
(what arrived at a client minus what Telegram actually sent). When a window re-fetches a
block after eviction, or reads ahead further than anybody demands, the gross figure is
larger than the net one by exactly that payload, and the periodic log has nothing to say
about whether the payload would have been fetched without sharing either. So a booked
total above the delivered-minus-payload gap is refused rather than published, and a total
at or below it is published unchanged (it is then conservative: an ordinary cache hit is
delivered but never booked, which widens the gap without adding savings). What cannot be
inferred from these lines in either case: that every booked block would really have been
requested again without sharing, how much of the paid payload was waste, and anything per
material - the ledger is role-wide and has no material key.

The bound is applied to ``playback`` and ``background`` with each role's own counters, and
a role whose own traffic contradicts its booking refuses the summed figure too: an ordinary
cache hit in one role never rescues a contradiction in the other, because the two roles pay
for their traffic independently. A role that booked no saving is not such a contradiction -
nothing was booked to contradict - so it refuses only its own line even when it paid more
than it delivered, which is what a prewarm handing its read-ahead to playback looks like.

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
    series: dict[str, list[dict]] = {}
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
            # The sharing ledger needs the per-window ``delta`` of every line, in
            # sequence order: ``cumulative`` is since process start, so adding it
            # across lines would multiply the same bytes (SEEK75 R3).
            series.setdefault(run, []).append({
                "seq": record.get("seq"),
                "delta": record.get("delta") or {},
                "playback": record.get("playback") or {},
                "background": record.get("background") or {},
            })
    for run, lines in series.items():
        runs[run]["savings"] = savings_from_series(lines)
    return out


# The three fields ``telegram_stream._book_shared_serve`` books and
# ``RoleTransferCounters`` carries. Absent means the release predates the ledger.
SAVINGS_FIELDS = ("shared_fetch_joins", "shared_fetch_saved_bytes",
                  "shared_fetch_cross_task_bytes")
SAVINGS_ROLES = ("playback", "background")


def _savings_total(lines: list[dict], field: str) -> int:
    return sum(int((line["delta"].get(field) or 0)) for line in lines)


def _savings_of(delta: dict) -> Optional[dict]:
    """``{saved, cross, paid, joins, client, excess}`` from one window, or None if unusable."""
    if any(field not in delta for field in SAVINGS_FIELDS):
        return None
    return {"joins": int(delta["shared_fetch_joins"] or 0),
            "saved": int(delta["shared_fetch_saved_bytes"] or 0),
            "cross": int(delta["shared_fetch_cross_task_bytes"] or 0),
            "paid": int(delta.get("provider_payload_bytes") or 0),
            "client": (None if "client_bytes" not in delta
                       else int(delta["client_bytes"] or 0)),
            # Payload the counters prove no client ever received, so it is the only part
            # of a booked saving that provider traffic can blame on anything but sharing.
            "excess": int(delta.get("evicted_unused_bytes") or 0)
                      + int(delta.get("provider_dropped_bytes") or 0)}


def _fold(blocks: list[dict]) -> dict:
    """Sum per-window blocks, keeping an unknown ``client_bytes`` unknown."""
    folded = {key: sum(block[key] for block in blocks)
              for key in ("joins", "saved", "cross", "paid", "excess")}
    folded["client"] = (None if any(block["client"] is None for block in blocks)
                        else sum(block["client"] for block in blocks))
    return folded


def _raw_counters(total: dict) -> dict:
    """The counters a refusal still publishes: NO DATA never hides what was booked."""
    return {"shared_fetch_joins": total["joins"],
            "shared_fetch_saved_bytes": total["saved"],
            "shared_fetch_saved_bytes_gb": _gb(total["saved"]),
            "shared_fetch_cross_task_bytes": total["cross"],
            "provider_payload_bytes": total["paid"],
            "client_bytes": total["client"],
            "provider_payload_never_delivered_bytes": total["excess"],
            "net_traffic_gap_bytes": (None if total["client"] is None
                                      else total["client"] - total["paid"])}


def _gross_net_refusal(total: dict) -> Optional[str]:
    """Why these counters cannot carry a percentage, or ``None`` if they can.

    Booked savings are GROSS (one block per reader a paid trip served) while the net
    reduction of provider traffic is bounded by ``client - paid``; see the module
    docstring. Above the bound the log cannot say which of the two the percentage would
    be read against, and it is not a measured zero either, so the figure is refused -
    never clamped, because a clamp would publish the bound as if it were a measurement.
    """
    client, saved, paid, excess = total["client"], total["saved"], total["paid"], total["excess"]
    if client is None:
        return ("a periodic window carried no client_bytes, so the booked savings cannot "
                "be bounded by delivered traffic")
    gap = saved - (client - paid)
    if gap <= 0:
        return None
    booked = f"{saved} B booked over {total['joins']} joins against {client} B delivered " \
             f"and {paid} B paid"
    if excess >= gap:
        return (f"{booked}: this run can be shown to have avoided at most {client - paid} B, "
                f"and the {gap} B difference is provider payload no client received ({excess} B "
                f"counted as re-fetched, unused or dropped), so the booked total is gross where "
                f"the percentage claims net traffic - this window re-fetched shared blocks")
    return (f"{booked}: {gap} B above the delivered-minus-payload bound, and {gap - excess} B of "
            f"it beyond every payload these counters show nobody received, so this booking has "
            f"no explanation at all")


def _gb(value: int) -> float:
    """Bytes to decimal gigabytes, at a resolution no real byte can round away.

    Rounding to six places turns a small-but-proven saving into a printed 0.000000,
    which is exactly the unmeasured-looking zero this report must never emit.
    """
    return round(value / GB, 9)


def _ratio(numerator: int, denominator: int) -> Optional[float]:
    if denominator <= 0:
        return None
    return round(100.0 * numerator / denominator, 4)


def _no_data(reason: str, **extra) -> dict:
    out = {"measured": False, "status": "no data", "reason": reason,
           "provider_payload_bytes": 0, "shared_fetch_joins": 0,
           "shared_fetch_saved_bytes": 0, "shared_fetch_saved_bytes_gb": 0.0,
           "shared_fetch_cross_task_bytes": 0, "shared_fetch_unattributed_bytes": 0,
           "pct_of_would_be_provider_traffic": None, "cross_task": None, "roles": {}}
    out.update(extra)
    return out


def _share(block: dict) -> dict:
    """One window's ``{saved, cross, paid}`` folded into GB and a named percentage."""
    saved, cross, paid, joins = (block["saved"], block["cross"], block["paid"],
                                 block["joins"])
    unattributed = saved - cross
    denominator = paid + saved
    return {
        "measured": True,
        "status": "measured",
        "shared_fetch_joins": joins,
        "provider_payload_bytes": paid,
        "shared_fetch_saved_bytes": saved,
        "shared_fetch_saved_bytes_gb": _gb(saved),
        "pct_of_would_be_provider_traffic": _ratio(saved, denominator),
        "denominator": "shared_fetch_saved_bytes + provider_payload_bytes",
        "denominator_bytes": denominator,
        "cross_task": {
            # A proven-zero is a measurement; an unprovable one is not. Only bytes
            # the manager could attribute to a second task count here, so the
            # remainder is published as unmeasured instead of as 0 %.
            "measured": unattributed == 0,
            "status": "measured" if unattributed == 0 else "no data",
            "shared_fetch_cross_task_bytes": cross,
            "shared_fetch_cross_task_bytes_gb": _gb(cross),
            "shared_fetch_unattributed_bytes": unattributed,
            "pct_of_would_be_provider_traffic": (
                _ratio(cross, denominator) if unattributed == 0 else None),
            "pct_of_saved_bytes": _ratio(cross, saved) if unattributed == 0 else None,
            "reason": ("" if unattributed == 0 else
                       f"{unattributed} B of savings carry no task identity "
                       "(job_key == account_id and no playback session on one side)"),
        },
    }


def _role_blocks(ordered: list[dict], role: str) -> Optional[list[dict]]:
    """Per-window deltas of one role's cumulative snapshot, or None if unusable.

    The first line's snapshot is its own delta (SEEK75 R3) and every later line is
    differenced against the neighbour before it, which is whole windows only because
    ``seq`` was checked for continuity first.
    """
    buckets: list[dict] = []
    previous: Optional[dict] = None
    for line in ordered:
        snapshot = line.get(role) or {}
        if any(field not in snapshot for field in SAVINGS_FIELDS):
            return None
        if "client_bytes" not in snapshot:
            return None  # without delivered traffic the bound below cannot be computed
        current = {key: int(snapshot[field] or 0) for key, field in
                   (("joins", "shared_fetch_joins"),
                    ("saved", "shared_fetch_saved_bytes"),
                    ("cross", "shared_fetch_cross_task_bytes"),
                    ("paid", "provider_payload_bytes"),
                    ("client", "client_bytes"))}
        # Both excess fields ride on the same periodic record (the 0.8.8 counters predate
        # the ledger), read leniently so a trimmed or hand-written line cannot crash a report.
        current["excess"] = (int(snapshot.get("evicted_unused_bytes") or 0)
                             + int(snapshot.get("provider_dropped_bytes") or 0))
        if any(value < 0 for value in current.values()) or (
                previous is not None and any(current[k] < previous[k] for k in current)):
            return None  # counters went backwards inside one run: not a series
        buckets.append(dict(current) if previous is None else
                         {k: current[k] - previous[k] for k in current})
        previous = current
    return buckets


def _trustworthy_series(lines: list[dict]) -> tuple[list[int], list[dict], list[dict],
                                       Optional[str]]:
    """``(seq, per-window blocks, ordered lines, refusal)`` for one run's periodic lines.

    Refuses rather than estimates: the ledger fields must be present on every line (an
    older release books nothing, and an absent counter is not a zero) and ``seq`` must
    run 1..n without a repeat or a hole - a hole or a restart means windows the report
    never saw, so summing the rest would understate both sides of the ratio.
    """
    if not lines:
        return [], [], [], "no transfer_metrics lines for this run"
    if any(line["seq"] is None for line in lines):
        return [], [], [], "a periodic line carried no seq, so the window cannot be ordered"
    ordered = sorted(lines, key=lambda line: int(line["seq"]))
    seen = [int(line["seq"]) for line in ordered]
    if len(set(seen)) != len(seen):
        return [], [], [], f"duplicate seq in {seen}: a window would be summed twice"
    if seen[0] != 1 or seen != list(range(1, len(seen) + 1)):
        return [], [], [], (f"seq is not a continuous window from 1 (seen {seen[0]}..{seen[-1]}, "
                        f"{len(seen)} lines): periodic lines are missing, so the deltas "
                        f"belowstate both sides")
    blocks = []
    for line in ordered:
        block = _savings_of(line["delta"])
        if block is None:
            return seen, [], ordered, ("shared_fetch_* counters are absent from these "
                                       "lines (the release predates the ledger) - not a "
                                       "measured zero")
        blocks.append(block)
    return seen, blocks, ordered, None


def _role_savings(ordered: list[dict]) -> tuple[dict, list[str]]:
    """Per-role statements, and the roles whose own traffic contradicts their booking.

    A role is bounded by its own counters: background prewarm cannot borrow playback's
    delivered bytes and a viewer cannot hide behind automation traffic, so roles that
    never appear in these lines stay unmeasured instead of propping one another up.
    """
    roles, contradicting = {}, []
    for role in SAVINGS_ROLES:
        buckets = _role_blocks(ordered, role)
        if buckets is None:
            roles[role] = _no_data("role counters absent or non-monotonic in these lines")
            continue
        total = _fold(buckets)
        raw = _raw_counters(total)
        if total["paid"] + total["saved"] <= 0:
            roles[role] = _no_data("no provider payload and no booked saving for this role",
                                   **raw)
            continue
        reason = _gross_net_refusal(total)
        if reason:
            roles[role] = _no_data(reason, **raw)
            # Only a role that booked something can contradict the sum: a role that booked
            # nothing has no booking to contradict, and its paid-but-undelivered payload is
            # the read-ahead the other role delivered (prewarm -> playback hand-off).
            if total["saved"] > 0:
                contradicting.append(role)
            continue
        roles[role] = _share(total)
    return roles, contradicting


def savings_from_series(lines: list[dict]) -> dict:
    """Fold one ``run_id``'s periodic deltas into the sharing-savings statement.

    Only ``delta`` windows are summed (``cumulative`` is since process start, so adding
    it across lines would multiply the same bytes) and ``client_bytes`` is never the
    denominator, because it also counts cache hits. It is the bound instead: the summed
    series is published only while the booked total stays inside delivered traffic minus
    paid traffic, which is the whole gross/net question of this report.
    """
    seen, blocks, ordered, refusal = _trustworthy_series(lines)
    if refusal:
        return _no_data(refusal)
    total = _fold(blocks)
    raw = _raw_counters(total)
    roles, contradicting = _role_savings(ordered)
    reason = _gross_net_refusal(total)
    if reason is None and contradicting:
        reason = ("role " + " and ".join(contradicting) + " books more than its own delivered "
                  "bytes minus its own provider payload, and independent roles never "
                  "compensate each other: the summed figure is not a measured percentage")
    if reason is None and total["cross"] > total["saved"]:
        reason = "cross-task bytes exceed saved bytes: mixed or partial sources"
    if reason is None and total["paid"] + total["saved"] <= 0:
        reason = ("no provider payload and no booked saving in this window: there is nothing "
                  "to divide")
    if reason:
        return _no_data(reason, roles=roles, **raw)
    out = _share(total)
    out["lines"] = len(blocks)
    out["seq"] = [seen[0], seen[-1]]
    out["roles"] = roles
    return out


def _print_metrics_savings(metrics: dict) -> None:
    print("Provider sharing savings from the same transfer_metrics lines "
          "(ROADMAP 'Następnie 3'; GB = bytes / 1e9, this tool's unit):")
    runs = metrics.get("runs") or {}
    if not runs:
        print("  status: NO DATA - no transfer_metrics lines were found. Nothing is "
              "estimated in their place.")
        return
    for run, entry in sorted(runs.items()):
        savings = entry.get("savings") or _no_data("no savings series")
        if not savings.get("measured"):
            print(f"  run {run}: NO DATA - {savings['reason']}. Not a measured 0 %.")
            continue
        print(f"  run {run}: {savings['lines']} windows (seq {savings['seq'][0]}"
              f"..{savings['seq'][1]}, summed as delta, never as cumulative)")
        print(f"    saved by sharing:         {fmt_gb(savings['shared_fetch_saved_bytes'])}"
              f" over {savings['shared_fetch_joins']} served joins")
        print(f"    provider payload paid:    {fmt_gb(savings['provider_payload_bytes'])}")
        print(f"    share of would-be traffic:{savings['pct_of_would_be_provider_traffic']}% "
              f"of {savings['denominator_bytes']} B = saved + payload "
              f"(client_bytes is NOT the denominator: it contains cache hits)")
        cross = savings["cross_task"]
        if cross["measured"]:
            print(f"    between-task subset:      "
                  f"{fmt_gb(cross['shared_fetch_cross_task_bytes'])} "
                  f"= {cross['pct_of_saved_bytes']}% of the savings, "
                  f"{cross['pct_of_would_be_provider_traffic']}% of would-be traffic")
        else:
            print(f"    between-task subset:      NOT MEASURED - "
                  f"{cross['shared_fetch_unattributed_bytes']} B unattributed "
                  f"({cross['reason']}); the proven part is "
                  f"{fmt_gb(cross['shared_fetch_cross_task_bytes'])}, and the unattributed "
                  f"remainder must not be read as 0 %")
        for role, block in savings["roles"].items():
            if not block.get("measured"):
                print(f"    {role}: NO DATA - {block['reason']}")
                continue
            print(f"    {role}: {fmt_gb(block['shared_fetch_saved_bytes'])} saved"
                  f" of {block['denominator_bytes']} B would-be"
                  f" = {block['pct_of_would_be_provider_traffic']}%")
    print("  caveat: these are the resolver's own role-wide counters - real served bytes, "
          "but no material key, so they bound the sharing saving for the whole process and "
          "are never attributable to one material or to the HTTP layers above.")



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
        print()
        _print_metrics_savings(metrics)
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
        if args.metrics_log:
            # The sharing ledger lives in the resolver log alone, and the probe stays
            # off in production, so a GB/% reading must not need probe files to exist.
            metrics = parse_metrics_log(args.metrics_log)
            print("Provider sharing report (offline, transfer_metrics lines only)")
            print("==============================================================")
            if metrics.get("error"):
                print(f"  could not read metrics log: {metrics['error']}")
            elif not metrics["runs"]:
                print("  no transfer_metrics lines found")
            if metrics.get("bad_lines"):
                print(f"  bad transfer_metrics lines skipped: {metrics['bad_lines']}")
            print()
            _print_metrics_savings(metrics)
            if args.json_out:
                payload = {"savings": {run: entry.get("savings")
                                       for run, entry in metrics["runs"].items()},
                           "generated_at": datetime.now(timezone.utc).isoformat()}
                with open(args.json_out, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, indent=1, sort_keys=True, default=sorted)
                print(f"JSON written: {args.json_out}")
            return 0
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
