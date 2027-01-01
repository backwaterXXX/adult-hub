#!/usr/bin/env python3
"""Canary verdict for ``MP4_VIEW_ENABLED``: does this window prove the view path?

The mechanism ships OFF, so a deployment cannot promote it on the strength of its tests: the
question is asked of a live window, and it is a measurement question, not a log-grep.  This tool
reads only the resolver's existing ``transfer_metrics {json}`` periodic lines (plus, optionally, a
``report_playback_measurement.py`` JSON report for the same window) and prints one explicit
GO / NO-GO with the number behind every clause.  It writes nothing and queries nothing: the log
file and the report file are its whole world.

    mp4_view_canary.py --metrics-log resolver.log --json canary.json
    mp4_view_canary.py --metrics-log resolver.log --report playback-report.json \
        --since 2026-12-30T18:00 --until 2026-12-31T06:00 \
        --max-file-views 4 --max-pins 4096
    mp4_view_canary.py --demo

Why these lines and not the registry endpoint: ``mp4_view`` is already in the periodic record,
cumulative since process start, and it is ``null`` while the switch is off — an absent measurement
rather than a zero.  A verdict built on zeros read from an off mechanism would be the exact false
negative (or, worse, false positive) the flag's own design refuses to publish, so the first thing
this tool establishes is that the window was measured at all.

Folding rules, because the two halves of the block are different kinds of number:

* ``qualify`` and ``raw`` count since process start, so a window folds them as a difference
  between its earliest and its latest tick of each ``run_id`` — never as a sum of ticks (which
  would book every read once per tick after it) and never as the last tick alone (which would book
  reads from before the window).  A tick whose block is ``null`` is a known zero and serves as a
  baseline: that is exactly the shape the producing code uses for "nothing booked yet".  Restarted
  processes stay separated by ``run_id``, and a run whose ``seq`` has a hole contributes nothing,
  because a window with missing ticks cannot prove a counter is zero.
* ``registry`` gauges (``retained_bytes``, ``file_views``, ``pins``) are instantaneous, so no
  subtraction describes them: the window keeps their maximum, since the budget question is "did it
  ever exceed" — which a final sample answers badly and a sum answers falsely.

What the block proves and what it cannot.  It can show that reads qualified, that views were served
(``qualifies`` minus the booked ``raw`` reasons, i.e. qualified reads that still stayed on the
stored file), that the safety-named failures never fired, and that the ceilings held.  It cannot
show that a single response stayed inside one representation, that a session survived a process
restart on the same digest, or that the rewritten sample table interleaves correctly — those are
properties of the code, proven in ``tests/test_p0view60_acceptance.py``, and this tool prints them
as unproven rather than letting the operator read an absent clause as a passed one.

Exit codes: 0 GO, 2 NO-GO (a verdict was rendered and it is negative), 3 the input was unusable
(no lines, unreadable file, bad thresholds) — never a silent 0.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

LOG_MARKER = "transfer_metrics "
VIEW_KEY = "mp4_view"

# Mirrors of the producing module's vocabularies. ``tests/test_p0view60_canary.py`` fails if a name
# is added, renamed or dropped on either side: an aggregator that silently ignored a new reason
# would report a clean window over a failure it never counted.
QUALIFY_OUTCOMES = (
    "role", "no-session", "no-total", "no-file-id", "probe", "qualifies",
)
RAW_REASONS = (
    "pinned-identity", "no-blocks", "probe", "registry-full", "pending-abandoned",
    "veto", "pending-other", "pin-refused", "select-exception", "declined",
    "no-layout-module", "no-block-size", "build-busy", "head-over-request",
    "head-unavailable", "head-beyond-eof", "head-over-budget", "head-shape",
    "layout-error", "layout-none", "head-length-drift", "layout-invalid",
    "tail-busy", "tail-error", "tail-refused", "tail-read", "tail-budget",
    "tail-timeout", "tail-aborted", "tail-loop-closed", "tail-unverified",
    "tail-head-drift", "other",
)

#: Each of these names means the mechanism reached for something it must not: an exception inside
#: selection, a durable binding the fail-closed store refused, a header the whole-file validator
#: rejected, a length that moved under a promised stream, a tail index it could not prove.  The
#: response was still the stored file, so a viewer saw nothing — but a canary window that books any
#: of them has found a real file the model does not yet understand, which is what an ON window
#: exists to catch.
SAFETY_REASONS = (
    "select-exception", "pin-refused", "layout-error", "layout-invalid",
    "head-length-drift", "tail-unverified", "tail-head-drift",
)
#: These name capacity and timing, not correctness: the file stayed stored because the registry,
#: the build slots or this session's wait budget said no.  Expected to be non-zero under load, so
#: they are bounded as a share of qualified reads instead of required to vanish.
PRESSURE_REASONS = (
    "build-busy", "registry-full", "pending-other", "pending-abandoned",
    "veto", "tail-busy", "tail-budget", "tail-timeout", "tail-aborted",
    "tail-loop-closed",
)

#: The registry's own ceilings in ``resolver/playback_view.py``.  The defaults here are those
#: ceilings, mirrored so a drift fails a test; passing the deployment's configured ``MP4_VIEW_MAX_*``
#: asks the stronger question ("did it respect its budget") instead of the weak one.
MAX_RETAINED_BYTES = 96 * 1024 * 1024
MAX_FILE_VIEWS = 64
MAX_PINS = 65536

#: The registry gauges the ceilings are read from; a view is ``layout`` once its header is decided,
#: ``pending`` while a build is in flight, ``none`` once the file was settled as stored.
GAUGE_KEYS = ("retained_bytes", "file_views", "pins")
STATE_KEYS = ("pending", "layout", "none")

#: Properties a ``transfer_metrics`` window cannot establish; always printed, so the absence of a
#: clause is never read as a passed check.
NOT_PROVEN_BY_LOG = (
    "one response never mixes representations (proven by the acceptance suite and by the "
    "session-bound view digest in the response headers)",
    "a session keeps its view across a process restart (durable binding ledger, "
    "tests/test_serve38_view_binding.py)",
    "the rewritten sample table interleaves audio and video in presentation order "
    "(tests/test_join38_e2e_scale.py and the avverify ffprobe work)",
    "seek cost before and after the switch (the same suite's stored-vs-viewed measurements: "
    "these lines count classified reads, not the bytes each read had to fetch)",
)


class UsageError(Exception):
    """The operator asked for something this window cannot answer."""


# --------------------------------------------------------------------------- input

def parse_instant(raw: Optional[str], name: str) -> Optional[float]:
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return float(text)
    except ValueError:
        pass
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        raise UsageError(
            f"--{name} is not an instant like 2026-12-30T18:00 or epoch seconds: {raw!r}")
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def iter_metric_lines(paths: Iterable[str]) -> tuple[list[dict], dict]:
    """Every parseable ``transfer_metrics`` record in the given files, with what was skipped."""
    records: list[dict] = []
    stats = {"lines": 0, "bad_lines": 0}
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise UsageError(f"cannot read --metrics-log {path}: {exc.strerror or exc}")
        for raw in text.splitlines():
            index = raw.find(LOG_MARKER + "{")
            if index < 0:
                continue
            stats["lines"] += 1
            try:
                record = json.loads(raw[index + len(LOG_MARKER):])
            except ValueError:
                stats["bad_lines"] += 1
                continue
            if not isinstance(record, dict):
                stats["bad_lines"] += 1
                continue
            record["_source"] = str(path)
            records.append(record)
    return records, stats


def _in_window(record: dict, since: Optional[float], until: Optional[float]) -> bool:
    if since is None and until is None:
        return True
    stamp = record.get("logged_at")
    if not isinstance(stamp, (int, float)):
        return False  # an undated record cannot be placed in a dated window
    if since is not None and stamp < since:
        return False
    if until is not None and stamp > until:
        return False
    return True


# --------------------------------------------------------------------------- folding

def _tick(record: dict) -> tuple[str, Optional[dict]]:
    """Classify one record's view field: ``block`` (a tally), ``null`` (nothing booked yet),
    ``absent`` (a release that published no view field) or ``malformed``.

    The producing code returns ``None`` exactly when no read was booked since start, so a null tick
    is a known zero — the difference between "the switch was on and nobody qualified" and "nobody
    looked".  An absent field is the third case and folds into neither.
    """
    if VIEW_KEY not in record:
        return "absent", None
    value = record[VIEW_KEY]
    if value is None:
        return "null", None
    return ("block", value) if isinstance(value, dict) else ("malformed", None)


def _counters(block: dict, field: str) -> dict[str, int]:
    """One side of a view block as a clean name->count mapping, or the reason it is not one."""
    value = block.get(field)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field} is not a mapping")
    out: dict[str, int] = {}
    for name, count in value.items():
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError(f"{field}.{name} is not a count")
        out[str(name)] = count
    return out


def _note_extrema(block: dict, gauges: dict, states: dict) -> None:
    """Fold one tick's instantaneous registry readings into the window maxima."""
    registry = block.get("registry")
    if not isinstance(registry, dict):
        return
    for key in gauges:
        value = registry.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > gauges[key]:
            gauges[key] = value
    live = registry.get("states")
    if isinstance(live, dict):
        for name, value in live.items():
            if isinstance(value, int) and not isinstance(value, bool):
                states[str(name)] = max(states.get(str(name), 0), value)


def _new_run() -> dict:
    return {
        "seqs": [], "samples": [], "ticks": 0, "absent_ticks": 0, "malformed": None,
        "gauges": dict.fromkeys(GAUGE_KEYS, 0), "states": dict.fromkeys(STATE_KEYS, 0),
    }


def _seq_of(record: dict) -> Optional[int]:
    seq = record.get("seq")
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else None


def _fold_record(state: dict, record: dict) -> None:
    """Add one periodic record to a run's window-scoped fold."""
    seq = _seq_of(record)
    if seq is not None:
        state["seqs"].append(seq)
    state["ticks"] += 1
    kind, block = _tick(record)
    if kind == "absent":
        state["absent_ticks"] += 1
        return
    if kind == "malformed":
        state["malformed"] = f"{VIEW_KEY} is neither null nor an object"
        return
    counters = {"qualify": {}, "raw": {}}
    if kind == "block":
        try:
            counters = {field: _counters(block, field) for field in ("qualify", "raw")}
        except ValueError as exc:
            state["malformed"] = str(exc)
            return
        _note_extrema(block, state["gauges"], state["states"])
    logged_at = record.get("logged_at")
    state["samples"].append({
        "seq": seq if seq is not None else 0,
        "at": logged_at if isinstance(logged_at, (int, float)) else 0.0,
        "qualify": counters["qualify"], "raw": counters["raw"], "real": kind == "block",
    })


def fold_runs(records: list[dict], since: Optional[float], until: Optional[float]) -> dict:
    """Per ``run_id`` in the window: window-scoped counters, gauge maxima, series integrity."""
    runs: dict[str, dict] = {}
    for record in records:
        if not _in_window(record, since, until):
            continue
        state = runs.setdefault(str(record.get("run_id") or "?"), _new_run())
        _fold_record(state, record)
    for state in runs.values():
        state["samples"].sort(key=lambda item: (item["seq"], item["at"]))
    return runs


def series_problem(run: dict) -> Optional[str]:
    """Why this run's ticks cannot be trusted, for a counter whose zeroes are load-bearing."""
    seqs = sorted(set(run["seqs"]))
    if not seqs:
        return "no seq in these records (ticks cannot be ordered)"
    if len(seqs) != len(run["seqs"]):
        return "duplicate seq values (the same tick reached this file twice)"
    if seqs[-1] - seqs[0] + 1 != len(seqs):
        return (f"seq hole between {seqs[0]} and {seqs[-1]} ({len(seqs)} of "
                f"{seqs[-1] - seqs[0] + 1} ticks present)")
    return None


def _diff_field(field: str, base: dict[str, int], end: dict[str, int]) -> tuple[dict[str, int], str]:
    """Window counts for one side of the block, or the reason the two ends contradict each other."""
    settled: dict[str, int] = {}
    for name, value in end.items():
        if value < base.get(name, 0):
            return {}, (f"{field}.{name} fell from {base.get(name, 0)} to {value}: a since-start "
                        "counter cannot fall inside one run")
        if value > base.get(name, 0):
            settled[name] = value - base.get(name, 0)
    for name, value in base.items():
        if value > end.get(name, 0):
            return {}, (f"{field}.{name} fell from {value} to {end.get(name, 0)}: a since-start "
                        "counter cannot fall inside one run")
    return settled, ""


def window_counters(run: dict) -> tuple[dict[str, int], dict[str, int], bool, str]:
    """This run's window ``(qualify, raw)``, whether it measured anything, and why it may not bound.

    The first tick of a process already spans from process start (SEEK75 R3: its delta equals its
    cumulative), so a window that reaches it needs no baseline subtracted.  A window that starts
    later does, and a window holding one such tick bounds nothing: it is refused rather than
    reported as a zero, because a since-start counter says nothing about the interval around it.
    """
    samples = run["samples"]
    if not samples or not any(item["real"] for item in samples):
        return {}, {}, False, ""
    first, last = samples[0], samples[-1]
    if first["seq"] == 1:
        return dict(last["qualify"]), dict(last["raw"]), True, ""
    if len(samples) == 1:
        return {}, {}, True, (f"one tick only (seq {first['seq']}), and it is not the process's "
                              "first: a since-start counter cannot be bounded by a single sample")
    qualify, problem = _diff_field("qualify", first["qualify"], last["qualify"])
    if problem:
        return {}, {}, True, problem
    raw, problem = _diff_field("raw", first["raw"], last["raw"])
    if problem:
        return {}, {}, True, problem
    return qualify, raw, True, ""


def _fold_one_run(run_id: str, run: dict) -> tuple[dict, str]:
    """One run's contribution to the window, or the reason the whole verdict is unusable."""
    if run["malformed"]:
        return {}, f"run {run_id}: {run['malformed']}"
    problem = series_problem(run) or ""
    if problem:
        return {}, f"run {run_id}: {problem}"
    if run["ticks"] and run["absent_ticks"] == run["ticks"]:
        return {}, (f"run {run_id}: none of its {run['ticks']} tick(s) published a {VIEW_KEY} "
                    "field (a release older than the view tally) — an absent measurement, not a zero")
    if run["absent_ticks"]:
        return {}, (f"run {run_id}: {run['absent_ticks']} of {run['ticks']} tick(s) carry no "
                    f"{VIEW_KEY} field, so this window spans two releases")
    qualify, raw, measured, bounded = window_counters(run)
    if bounded:
        return {}, f"run {run_id}: {bounded}"
    return {
        "measured": measured,
        "qualify": qualify,
        "raw": raw,
        "gauges": dict(run["gauges"]),
        "states": dict(run["states"]),
    }, ""


def tally(runs: dict[str, dict]) -> dict:
    """The window's single statement about the view path, folded across runs."""
    qualify: dict[str, int] = {}
    raw: dict[str, int] = {}
    gauges = dict.fromkeys(GAUGE_KEYS, 0)
    states = dict.fromkeys(STATE_KEYS, 0)
    reasons: list[str] = []
    measured_runs = 0
    unmeasured_runs = 0
    for run_id, run in sorted(runs.items()):
        folded, problem = _fold_one_run(run_id, run)
        if problem:
            reasons.append(problem)
            continue
        if not folded.get("measured"):
            unmeasured_runs += 1
            continue
        measured_runs += 1
        for name, count in folded["qualify"].items():
            qualify[name] = qualify.get(name, 0) + count
        for name, count in folded["raw"].items():
            raw[name] = raw.get(name, 0) + count
        for key in gauges:
            gauges[key] = max(gauges[key], folded["gauges"][key])
        for name, value in folded["states"].items():
            states[name] = max(states.get(name, 0), value)
    return _summarise(runs, qualify, raw, gauges, states, reasons,
                      measured_runs, unmeasured_runs)


def _summarise(runs: dict, qualify: dict, raw: dict, gauges: dict, states: dict,
               reasons: list[str], measured_runs: int, unmeasured_runs: int) -> dict:
    qualified = qualify.get("qualifies", 0)
    stayed = sum(raw.values())
    return {
        "usable": not reasons,
        "reasons": reasons,
        "runs": len(runs),
        "measured_runs": measured_runs,
        "unmeasured_runs": unmeasured_runs,
        "qualify": qualify,
        "raw": raw,
        "unknown_qualify_outcomes": sorted(set(qualify) - set(QUALIFY_OUTCOMES)),
        "unknown_raw_reasons": sorted(set(raw) - set(RAW_REASONS)),
        "gauges": gauges,
        "states": states,
        "qualified": qualified,
        "classified": sum(qualify.values()),
        "stayed_stored": stayed,
        "viewed": qualified - stayed,
    }


# --------------------------------------------------------------------------- verdict

def _check(name: str, ok: Optional[bool], observed: str, required: str) -> dict:
    return {"name": name, "ok": ok, "observed": observed, "required": required}


def _measurement_checks(viewed: dict, checks: list[dict]) -> str:
    """Does this window describe the view path at all, and did anything qualify?"""
    if not viewed["runs"]:
        return "no transfer_metrics records fall in this window"
    if viewed["measured_runs"] == 0:
        checks.append(_check(
            "measured", False,
            f"the {VIEW_KEY} block was null in every tick of {viewed['unmeasured_runs']} run(s)",
            "at least one run with the switch on: a null block is an absent measurement, not a zero"))
        return "the window never measured the view path (flag off, or no playback read was booked)"
    checks.append(_check(
        "measured", True,
        f"{viewed['measured_runs']} of {viewed['runs']} run(s) published a view block"
        + (f" ({viewed['unmeasured_runs']} run(s) never did)" if viewed["unmeasured_runs"] else ""),
        "at least one measured run"))
    return ""


def _gate_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> str:
    """Did the gate let reads through, and is the two-sided tally self-consistent?"""
    said_no = ", ".join(f"{name}={count}" for name, count in sorted(viewed["qualify"].items())
                        if name != "qualifies") or "nothing"
    ok = viewed["qualified"] >= thresholds["min_qualified"]
    checks.append(_check(
        "qualified", ok,
        f"qualifies={viewed['qualified']} of {viewed['classified']} classified read(s) "
        f"(gate declined: {said_no})",
        f">= {thresholds['min_qualified']}"))
    if not ok:
        return "no read qualified in this window, so no view was ever served"
    coherent = viewed["stayed_stored"] <= viewed["qualified"]
    checks.append(_check(
        "tally-coherent", coherent,
        f"raw total={viewed['stayed_stored']} against qualifies={viewed['qualified']}",
        "every stored-after-qualification read is also a qualified read"))
    if not coherent:
        return ("the raw tally exceeds the qualify tally: the two halves of the block cannot "
                "describe the same window")
    return ""


def _outcome_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> str:
    """Was anything actually served under a view, cleanly and inside the budget?"""
    checks.append(_check(
        "served", viewed["viewed"] > 0,
        f"viewed={viewed['viewed']} read(s) served under a view, stored={viewed['stayed_stored']} "
        "kept the original bytes",
        "> 0: a window that qualified reads and served none of them under a view proves cost, "
        "not benefit"))
    if viewed["viewed"] <= 0:
        return "reads qualified but none were served under a view"
    raw = viewed["raw"]
    safety_hits = {name: raw[name] for name in SAFETY_REASONS if raw.get(name)}
    checks.append(_check(
        "safety", not safety_hits,
        "clean" if not safety_hits else ", ".join(f"{name}={count}"
                                                 for name, count in sorted(safety_hits.items())),
        "zero across " + ", ".join(SAFETY_REASONS)))
    pressure = {name: raw[name] for name in PRESSURE_REASONS if raw.get(name)}
    total = sum(pressure.values())
    share = total / viewed["qualified"] if viewed["qualified"] else 1.0
    checks.append(_check(
        "pressure", share <= thresholds["max_pressure_share"],
        f"{total} of {viewed['qualified']} qualified read(s) declined for capacity or timing "
        f"({share:.1%}): " + (", ".join(f"{name}={count}" for name, count in sorted(pressure.items()))
                              or "none"),
        f"<= {thresholds['max_pressure_share']:.0%} (build-busy, registry-full, pending-*, veto, "
        "tail-* capacity reasons)"))
    return ""


def _ceiling_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> None:
    for key in GAUGE_KEYS:
        limit = thresholds[f"max_{key}"]
        checks.append(_check(
            f"ceiling:{key}", viewed["gauges"][key] <= limit,
            f"window max {viewed['gauges'][key]}", f"<= {limit}"))


def _linkage_checks(viewed: dict, report: Optional[dict], checks: list[dict]) -> None:
    """Cross-check the delivered-bytes side, so a tally is never the only witness."""
    if report is None:
        checks.append(_check(
            "playback-linkage", None,
            "no --report given: the view tally was not cross-checked against delivered playback",
            "optional: pass the report_playback_measurement.py JSON for the same window"))
        return
    section = report.get("playback_prewarm_view")
    kinds = section.get("kinds") if isinstance(section, dict) else None
    playback = kinds.get("playback") if isinstance(kinds, dict) else None
    if not isinstance(playback, dict):
        checks.append(_check(
            "playback-linkage", False,
            "the report carries no playback_prewarm_view.kinds.playback row",
            "a report from the release that books playback delivery, for this window"))
        return
    events = int(playback.get("events") or 0)
    overload = int(playback.get("overload_requests") or 0)
    cancelled = int(playback.get("cancelled_requests") or 0)
    coverage = playback.get("session_id_coverage")
    checks.append(_check(
        "playback-delivered", events > 0,
        f"{events} playback event(s) in the report window",
        "> 0: a view is only worth serving to a player that watched"))
    checks.append(_check(
        "playback-clean", overload == 0 and cancelled == 0,
        f"overload_requests={overload}, cancelled_requests={cancelled}",
        "both zero: a buffer that overflowed or a stream the player abandoned is not smooth"))
    checks.append(_check(
        "session-coverage",
        isinstance(coverage, (int, float)) and not isinstance(coverage, bool) and coverage >= 0.9,
        f"session_id_coverage={coverage if coverage is not None else 'absent'}",
        ">= 0.9: the view binds a session, and an unstated session cannot be followed across "
        "requests"))
    del viewed


def _vocabulary_checks(viewed: dict, checks: list[dict]) -> str:
    unknown = viewed["unknown_qualify_outcomes"] + viewed["unknown_raw_reasons"]
    if unknown:
        checks.append(_check(
            "vocabulary", False, "unknown names " + ", ".join(unknown),
            "only the reason names this tool mirrors; an uncounted name cannot read as a clean window"))
        return "this release books reasons the tool does not know: " + ", ".join(unknown)
    checks.append(_check("vocabulary", True, "all names known", "all names known"))
    return ""


def _refuse(checks: list[dict], reason: str) -> dict:
    return {
        "verdict": "NO-GO",
        "ok": False,
        "refused": reason,
        "checks": checks,
        "not_proven_by_log": list(NOT_PROVEN_BY_LOG),
    }


def build_verdict(viewed: dict, thresholds: dict, report: Optional[dict]) -> dict:
    checks: list[dict] = []
    if not viewed["usable"]:
        return _refuse(checks, "the window is not usable: " + "; ".join(viewed["reasons"]))
    for stage in (_vocabulary_checks, _measurement_checks):
        stop = stage(viewed, checks)
        if stop:
            return _refuse(checks, stop)
    for stage in (_gate_checks, _outcome_checks):
        stop = stage(viewed, thresholds, checks)
        if stop:
            return _refuse(checks, stop)
    _ceiling_checks(viewed, thresholds, checks)
    _linkage_checks(viewed, report, checks)
    # An ``n/a`` clause is a cross-check the operator did not ask for, not a failure: it cannot
    # turn the verdict, which is why it is printed instead of being scored.
    ok = all(check["ok"] is not False for check in checks)
    return {
        "verdict": "GO" if ok else "NO-GO",
        "ok": ok,
        "checks": checks,
        "tally": {
            "qualify": viewed["qualify"], "raw": viewed["raw"],
            "qualified": viewed["qualified"], "stayed_stored": viewed["stayed_stored"],
            "viewed": viewed["viewed"], "registry_max": viewed["gauges"],
            "states_max": viewed["states"],
        },
        "thresholds": thresholds,
        "not_proven_by_log": list(NOT_PROVEN_BY_LOG),
    }


# --------------------------------------------------------------------------- rendering

def _fmt_bytes(value: int) -> str:
    return f"{value} B ({value / (1024 * 1024):.1f} MiB)"


def print_verdict(verdict: dict, stats: dict) -> None:
    print("MP4 View canary verdict (offline, transfer_metrics lines only)")
    if stats.get("lines"):
        print(f"  records read: {stats['lines']} line(s)"
              + (f", unparseable: {stats['bad_lines']}" if stats.get("bad_lines") else ""))
    if verdict.get("refused"):
        print(f"  verdict: NO-GO - {verdict['refused']}")
    else:
        print(f"  verdict: {verdict['verdict']}")
    for check in verdict["checks"]:
        mark = {True: "ok  ", False: "FAIL", None: "n/a "}[check["ok"]]
        print(f"  [{mark}] {check['name']}: {check['observed']} (required: {check['required']})")
    tally_block = verdict.get("tally")
    if tally_block:
        print(f"  served under a view: {tally_block['viewed']} of {tally_block['qualified']} "
              f"qualified read(s); {tally_block['stayed_stored']} kept the stored bytes")
        print("  registry max: " + ", ".join(
            f"{key}={_fmt_bytes(value) if key == 'retained_bytes' else value}"
            for key, value in sorted(tally_block["registry_max"].items())))
        print("  view states max: " + ", ".join(
            f"{key}={value}" for key, value in sorted(tally_block["states_max"].items())))
    print("  this window cannot show:")
    for line in verdict["not_proven_by_log"]:
        print(f"    - {line}")


# --------------------------------------------------------------------------- fixtures

def demo_lines() -> list[str]:
    """A window that would pass, shaped like a real ON tick: null first, then a full block."""
    return [
        json.dumps({"run_id": "demo-a", "seq": 1, "logged_at": 1_767_139_200.0, VIEW_KEY: None}),
        json.dumps({
            "run_id": "demo-a", "seq": 2, "logged_at": 1_767_139_260.0,
            VIEW_KEY: {
                "qualify": {"role": 3, "no-session": 2, "probe": 1, "qualifies": 41},
                "raw": {"pinned-identity": 4, "build-busy": 2, "head-shape": 1,
                        "layout-none": 3, "probe": 1},
                "registry": {"file_views": 3, "pins": 27, "retained_bytes": 12 * 1024 * 1024,
                             "states": {"pending": 1, "layout": 2}},
            },
        }),
        json.dumps({
            "run_id": "demo-b", "seq": 1, "logged_at": 1_767_139_300.0,
            VIEW_KEY: {
                "qualify": {"qualifies": 7, "no-total": 1},
                "raw": {"veto": 1},
                "registry": {"file_views": 4, "pins": 31, "retained_bytes": 15 * 1024 * 1024,
                             "states": {"pending": 2, "layout": 2}},
            },
        }),
    ]


def demo_records() -> list[dict]:
    return [json.loads(line) for line in demo_lines()]


def read_report(path: str) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise UsageError(f"cannot read --report {path}: {exc.strerror or exc}")
    except ValueError as exc:
        raise UsageError(f"--report {path} is not JSON: {exc}")
    if not isinstance(value, dict):
        raise UsageError(f"--report {path} must hold one JSON object")
    return value


# --------------------------------------------------------------------------- CLI

class _Parser(argparse.ArgumentParser):
    """Argument errors must not read as a verdict: 3 (unusable input), never argparse's 2 (NO-GO)."""

    def error(self, message: str) -> None:  # pragma: no cover - covered by the exit-code test
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def parse_thresholds(args: argparse.Namespace) -> dict:
    thresholds = {
        "max_retained_bytes": args.max_retained_bytes,
        "max_file_views": args.max_file_views,
        "max_pins": args.max_pins,
        "max_pressure_share": args.max_pressure_share,
        "min_qualified": args.min_qualified,
    }
    for name, value in thresholds.items():
        if value is None or value < 0:
            raise UsageError(f"--{name.replace('_', '-')} must be a non-negative number")
    if thresholds["max_pressure_share"] > 1:
        raise UsageError("--max-pressure-share is a fraction between 0 and 1")
    return thresholds


def build_parser() -> _Parser:
    parser = _Parser(
        prog="mp4_view_canary.py",
        description="GO / NO-GO for an MP4_VIEW_ENABLED canary window, from transfer_metrics lines.",
        epilog="Reads files only: no database, no service, no admin endpoint, nothing written "
               "except --json.")
    parser.add_argument("--metrics-log", action="append", dest="metrics_logs", metavar="FILE",
                        help="resolver log with transfer_metrics lines (repeatable)")
    parser.add_argument("--report", metavar="FILE",
                        help="report_playback_measurement.py JSON for the same window")
    parser.add_argument("--since", help="window start (epoch seconds or ISO 8601, UTC)")
    parser.add_argument("--until", help="window end (epoch seconds or ISO 8601, UTC)")
    parser.add_argument("--max-retained-bytes", type=int, default=MAX_RETAINED_BYTES,
                        help=f"retained-bytes ceiling to prove against (default {MAX_RETAINED_BYTES},"
                             " the registry's own; pass the deployment's budget to ask the harder"
                             " question)")
    parser.add_argument("--max-file-views", type=int, default=MAX_FILE_VIEWS,
                        help=f"pass MP4_VIEW_MAX_FILES to prove the configured budget (default "
                             f"{MAX_FILE_VIEWS}, the registry's own ceiling)")
    parser.add_argument("--max-pins", type=int, default=MAX_PINS,
                        help=f"pass MP4_VIEW_MAX_PINS (default {MAX_PINS}, the registry's ceiling)")
    parser.add_argument("--max-pressure-share", type=float, default=0.25,
                        help="largest share of qualified reads that may decline for capacity or "
                             "timing (default 0.25)")
    parser.add_argument("--min-qualified", type=int, default=1,
                        help="reads that must have qualified for the window to count (default 1)")
    parser.add_argument("--json", dest="json_out", metavar="FILE",
                        help="write the verdict as JSON (atomic; nothing else is written)")
    parser.add_argument("--demo", action="store_true",
                        help="fold synthetic lines as a self-check of these rules")
    return parser


def _write_json(path: str, verdict: dict) -> None:
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(verdict, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)
    print(f"  written: {target}")


def evaluate(records: list[dict], args: argparse.Namespace) -> dict:
    since = parse_instant(args.since, "since")
    until = parse_instant(args.until, "until")
    if since is not None and until is not None and since > until:
        raise UsageError("--since is after --until")
    report = read_report(args.report) if args.report else None
    viewed = tally(fold_runs(records, since, until))
    return build_verdict(viewed, parse_thresholds(args), report)


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.demo:
            records, stats = demo_records(), {"lines": len(demo_lines()), "bad_lines": 0}
        else:
            if not args.metrics_logs:
                raise UsageError("no --metrics-log given (try --demo for a self-check)")
            records, stats = iter_metric_lines(args.metrics_logs)
            if not records:
                print("MP4 View canary verdict")
                print("  verdict: NO DATA - none of "
                      f"{', '.join(args.metrics_logs)} carries a {LOG_MARKER.strip()} {{json}} line. "
                      "Nothing is inferred from an empty log.")
                return 3
        verdict = evaluate(records, args)
    except UsageError as exc:
        print(f"mp4_view_canary: {exc}", file=sys.stderr)
        return 3
    print_verdict(verdict, stats)
    if args.json_out:
        _write_json(args.json_out, verdict)
    return 0 if verdict["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
