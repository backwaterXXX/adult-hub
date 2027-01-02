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
  because a window with missing ticks cannot prove a counter is zero.  Because those counters are
  the only witness, every adjacent tick pair is checked for monotonicity and not just the two ends:
  a reset inside one ``run_id`` would otherwise lower the number the verdict is built from, and a
  booked failure would disappear with it.
* ``registry`` gauges (``retained_bytes``, ``file_views``, ``pins``) are instantaneous, so no
  subtraction describes them: the window keeps their maximum, since the budget question is "did it
  ever exceed" — which a final sample answers badly and a sum answers falsely.  A measured block
  that publishes no ``registry`` object is refused rather than folded as a zero, because the
  producing code omits that key exactly when it could not read the registry at all.
* a read the gate classified as ``probe`` is not a ``qualifies`` read, so the ``probe`` entry on the
  raw side never subtracts from ``qualified``; and ``binding-error``/``cancelled`` booked no served
  bytes at all, so they leave ``viewed`` rather than inflating it.  ``viewed`` is therefore
  ``qualifies - stored-after-qualification - unserved``, which is the only reading under which a
  window of ledger failures cannot score as a served view.

What the block proves and what it cannot.  It can show that reads qualified, that views were served
(``qualifies`` minus the raw entries that name a stored answer, i.e. qualified reads that still
stayed on the stored file, and minus the ones that left the path with no bytes at all), that the
safety-named failures never fired, and that the ceilings held.  It cannot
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
    "tail-head-drift", "binding-error", "cancelled", "window-exception",
    "decision-exception", "other",
)

#: Each of these names means the mechanism reached for something it must not: an exception inside
#: selection, a durable binding the fail-closed store refused, a header the whole-file validator
#: rejected, a length that moved under a promised stream, a tail index it could not prove.  The
#: response was still the stored file, so a viewer saw nothing — but a canary window that books any
#: of them has found a real file the model does not yet understand, which is what an ON window
#: exists to catch.
SAFETY_REASONS = (
    "select-exception", "pin-refused", "layout-error", "layout-invalid",
    "head-length-drift", "tail-unverified", "tail-head-drift", "tail-error",
    "tail-read", "binding-error", "window-exception", "decision-exception", "other",
)
#: These name capacity and timing, not correctness: the file stayed stored because the registry,
#: the build slots or this session's wait budget said no.  Expected to be non-zero under load, so
#: they are bounded as a share of qualified reads instead of required to vanish.
PRESSURE_REASONS = (
    "build-busy", "registry-full", "pending-other", "pending-abandoned",
    "veto", "tail-busy", "tail-budget", "tail-timeout", "tail-aborted",
    "tail-loop-closed",
)
#: A read that left the view path with no bytes at all.  ``binding-error`` is a durable binding the
#: fail-closed store could not reproduce (the request failed), ``cancelled`` is the reader giving up
#: while the decision was in flight, ``window-exception`` a source or layout fault inside the lazy
#: window and ``decision-exception`` a fault the decision machinery has no clause for.  None of them
#: served a view and none served the stored file, so subtracting them from ``qualifies`` as if they
#: were stored answers would be wrong in both directions — they are removed from ``qualified`` before
#: ``viewed`` is derived.
UNSERVED_REASONS = ("binding-error", "cancelled", "window-exception", "decision-exception")
#: The read could not be judged because of this deployment rather than this file: no layout module,
#: no block size.  A window full of these measured a misconfiguration, so it proves nothing.
UNJUDGED_REASONS = ("no-layout-module", "no-block-size")
#: A small probe is classified as ``probe`` on the qualify side and booked as ``probe`` on the raw
#: side for the *same* read.  Folding it into the stored total would bill one read twice and turn a
#: probe-heavy window into a false NO-GO.
PROBE_REASON = "probe"
#: Everything else: the read qualified and was answered from the stored file, for a reason that is
#: this file's shape or this moment's capacity rather than a defect.  Expected under normal traffic.
STORED_OUTCOME_REASONS = (
    "pinned-identity", "no-blocks", "declined", "head-over-request", "head-unavailable",
    "head-beyond-eof", "head-over-budget", "head-shape", "layout-none", "tail-refused",
    "registry-full", "pending-abandoned", "pending-other", "build-busy", "veto",
    "tail-busy", "tail-budget", "tail-timeout", "tail-aborted", "tail-loop-closed",
    "no-layout-module", "no-block-size", "pin-refused", "select-exception", "layout-error",
    "layout-invalid", "head-length-drift", "tail-error", "tail-read", "tail-unverified",
    "tail-head-drift", "other",
)
#: The outcome axis: what happened to the read.  These three partition ``RAW_REASONS`` — the tests
#: prove it, because a name in none of them would fall into the stored total by subtraction and read
#: as a benign decline.  The judgement axes above (safety, pressure, unjudged) are a separate axis:
#: they say how a verdict weighs a name, not which bytes the client got.
OUTCOME_BUCKETS = (STORED_OUTCOME_REASONS, UNSERVED_REASONS, (PROBE_REASON,))

#: The report key ``report_playback_measurement.py`` publishes its per-kind linkage under, and the
#: window/truncation facts that key must carry before it can cross-check a tally.
REPORT_SECTION = "playback_vs_prewarm"
#: The report's own read is bounded, and a bounded read is a floor: it cannot clear a threshold.
REPORT_WINDOW_TOLERANCE_SECONDS = 60.0

#: The registry's own ceilings in ``resolver/playback_view.py``.  The defaults here are those
#: ceilings, mirrored so a drift fails a test; passing the deployment's configured ``MP4_VIEW_MAX_*``
#: asks the stronger question ("did it respect its budget") instead of the weak one.
MAX_RETAINED_BYTES = 96 * 1024 * 1024
MAX_FILE_VIEWS = 64
MAX_PINS = 65536

#: How long a window of ticks must span to promote on.  The counters are cumulative since process
#: start, so a five-minute ON window shows what five minutes of traffic did; the durability that
#: actually worries an operator (lapse grace, pinned views across a seek, the registry under a real
#: working set) has a timescale of hours.  ``LAPSE_GRACE_SECONDS`` in the resolver is six hours, and
#: a window shorter than that cannot show a binding expiring at all.
MIN_WINDOW_SECONDS = 6 * 3600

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
                if LOG_MARKER in raw:
                    # A line that names the marker and carries no object is a tick this reader lost,
                    # and a lost tick moves the baseline every difference is taken against.
                    stats["bad_lines"] += 1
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


def _stamp_of(record: dict) -> Optional[float]:
    stamp = record.get("logged_at")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    return float(stamp)


def _placement(record: dict, since: Optional[float], until: Optional[float]) -> str:
    """``in``, ``out`` or ``undated``: where one record sits against the requested window.

    ``undated`` is its own answer because a record the window cannot place must not be dropped in
    silence: losing the tick that carries a booked failure removes it from the verdict instead of
    reporting it.
    """
    if since is None and until is None:
        return "in"
    stamp = _stamp_of(record)
    if stamp is None:
        return "undated"
    if since is not None and stamp < since:
        return "out"
    if until is not None and stamp > until:
        return "out"
    return "in"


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
        "blocks": 0, "gauged": 0, "undated": 0, "unnamed": False,
        "at_min": None, "at_max": None,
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
    logged_at = _stamp_of(record)
    if logged_at is not None:
        state["at_min"] = logged_at if state["at_min"] is None else min(state["at_min"], logged_at)
        state["at_max"] = logged_at if state["at_max"] is None else max(state["at_max"], logged_at)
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
        state["blocks"] += 1
        if isinstance(block.get("registry"), dict):
            state["gauged"] += 1
            _note_extrema(block, state["gauges"], state["states"])
    state["samples"].append({
        "seq": seq if seq is not None else 0,
        "at": logged_at if logged_at is not None else 0.0,
        "qualify": counters["qualify"], "raw": counters["raw"], "real": kind == "block",
    })


def fold_runs(records: list[dict], since: Optional[float], until: Optional[float]) -> dict:
    """Per ``run_id`` in the window: window-scoped counters, gauge maxima, series integrity."""
    runs: dict[str, dict] = {}
    for record in records:
        placed = _placement(record, since, until)
        if placed == "out":
            continue
        name = str(record.get("run_id") or "")
        state = runs.setdefault(name or "?", _new_run())
        if not name:
            state["unnamed"] = True
        if placed == "undated":
            state["undated"] += 1
            continue
        _fold_record(state, record)
    for state in runs.values():
        state["samples"].sort(key=lambda item: (item["seq"], item["at"]))
    return runs


def series_problem(run: dict) -> Optional[str]:
    """Why this run's ticks cannot be trusted, for a counter whose zeroes are load-bearing."""
    seqs = sorted(set(run["seqs"]))
    if not seqs:
        return "no seq in these records (ticks cannot be ordered)"
    if len(run["seqs"]) != run["ticks"]:
        return (f"{run['ticks'] - len(run['seqs'])} of {run['ticks']} tick(s) carry no integer seq: a "
                "tick that cannot be numbered folds to seq 0 and becomes a false baseline for every "
                "difference taken after it")
    if len(seqs) != len(run["seqs"]):
        return "duplicate seq values (the same tick reached this file twice)"
    if seqs[-1] - seqs[0] + 1 != len(seqs):
        return (f"seq hole between {seqs[0]} and {seqs[-1]} ({len(seqs)} of "
                f"{seqs[-1] - seqs[0] + 1} ticks present)")
    stamps = [item["at"] for item in run["samples"] if item["at"]]
    if any(later < earlier for earlier, later in zip(stamps, stamps[1:])):
        return "logged_at runs backwards inside one run (the ticks are not the process's own order)"
    return None


def _falls_within(field: str, name: str, samples: list[dict]) -> str:
    """Why one counter name is not a since-start series, or ``""`` when every tick agrees with it."""
    previous = 0
    for sample in samples:
        value = sample[field].get(name, 0)
        if value < previous:
            return (f"{field}.{name} fell from {previous} to {value} at seq {sample['seq']}: a "
                    "since-start counter cannot fall inside one run")
        previous = value
    return ""


def _monotonic(samples: list[dict]) -> str:
    """Every counter name, against every adjacent tick pair — not just the two ends of the window.

    The ends alone are not enough: a tick that resets in the middle and climbs back above its own
    baseline hides the reset, and the failure the reset erased was booked in the tick that vanished.
    A ``null`` tick after a block is the same defect wearing a different face, and folds to zero for
    every name, so it is caught here too.
    """
    for field in ("qualify", "raw"):
        names = {name for sample in samples for name in sample[field]}
        for name in sorted(names):
            problem = _falls_within(field, name, samples)
            if problem:
                return problem
    return ""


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


def _bounded_difference(samples: list[dict]) -> tuple[dict[str, int], dict[str, int], str]:
    """The window's two sides, taken between the ends of an already monotonic tick series."""
    first, last = samples[0], samples[-1]
    if first["seq"] == 1:
        return dict(last["qualify"]), dict(last["raw"]), ""
    if len(samples) == 1:
        return {}, {}, (f"one tick only (seq {first['seq']}), and it is not the process's first: "
                        "a since-start counter cannot be bounded by a single sample")
    settled: dict[str, dict[str, int]] = {}
    for field in ("qualify", "raw"):
        side, problem = _diff_field(field, first[field], last[field])
        if problem:
            return {}, {}, problem
        settled[field] = side
    return settled["qualify"], settled["raw"], ""


def window_counters(run: dict) -> tuple[dict[str, int], dict[str, int], bool, str]:
    """This run's window ``(qualify, raw)``, whether it measured anything, and why it may not bound.

    The first tick of a process already spans from process start (SEEK75 R3: its delta equals its
    cumulative), so a window that reaches it needs no baseline subtracted.  A window that starts
    later does, and a window holding one such tick bounds nothing: it is refused rather than
    reported as a zero, because a since-start counter says nothing about the interval around it.
    Either way the whole tick series has to be monotonic first: taking the last sample of a run whose
    counters reset mid-window would silently discard the failures the earlier samples booked.
    """
    samples = run["samples"]
    if not samples or not any(item["real"] for item in samples):
        return {}, {}, False, ""
    falling = _monotonic(samples)
    if falling:
        return {}, {}, True, falling
    qualify, raw, problem = _bounded_difference(samples)
    return qualify, raw, True, problem


def _series_problems(run_id: str, run: dict) -> list[str]:
    """Why this run's ticks cannot carry a verdict at all, in the order the fold meets them."""
    label = f"run {run_id}"
    problems: list[str] = []
    if run["unnamed"]:
        problems.append(f"{label}: a record carries no run_id, so two processes cannot be told "
                        "apart and their since-start counters cannot be subtracted")
    if run["malformed"]:
        problems.append(f"{label}: {run['malformed']}")
    if run["undated"]:
        problems.append(f"{label}: {run['undated']} record(s) carry no logged_at, so a dated window "
                        "cannot place them (a dropped tick moves the baseline it subtracts)")
    problem = series_problem(run) if run["ticks"] else ""
    if problem:
        problems.append(f"{label}: {problem}")
    if run["ticks"] and run["absent_ticks"] == run["ticks"]:
        problems.append(f"{label}: none of its {run['ticks']} tick(s) published a {VIEW_KEY} field "
                        "(a release older than the view tally) — an absent measurement, not a zero")
    elif run["absent_ticks"]:
        problems.append(f"{label}: {run['absent_ticks']} of {run['ticks']} tick(s) carry no "
                        f"{VIEW_KEY} field, so this window spans two releases")
    if run["blocks"] != run["gauged"]:
        problems.append(f"{label}: {run['blocks'] - run['gauged']} of {run['blocks']} view block(s) "
                        "publish no registry, so the ceilings were never read here")
    return problems


def _fold_one_run(run_id: str, run: dict) -> tuple[dict, str]:
    """One run's contribution to the window, or the reason the whole verdict is unusable."""
    problems = _series_problems(run_id, run)
    if problems:
        return {}, "; ".join(problems)
    qualify, raw, measured, bounded = window_counters(run)
    if bounded:
        return {}, f"run {run_id}: {bounded}"
    return {
        "measured": measured,
        "qualify": qualify,
        "raw": raw,
        "gauges": dict(run["gauges"]),
        "states": dict(run["states"]),
        "at_min": run["at_min"],
        "at_max": run["at_max"],
    }, ""


def _split_raw(raw: dict[str, int]) -> tuple[int, int, int]:
    """``(stayed_stored, unserved, probes)``: the three things a raw entry can have been."""
    unserved = sum(raw.get(name, 0) for name in UNSERVED_REASONS)
    probes = raw.get(PROBE_REASON, 0)
    return sum(raw.values()) - unserved - probes, unserved, probes


def _pressure_total(raw: dict[str, int]) -> int:
    """Raw entries naming capacity or timing, with the reads the viewer gave up on."""
    return sum(raw.get(name, 0) for name in PRESSURE_REASONS) + raw.get("cancelled", 0)


def _unjudged_total(raw: dict[str, int]) -> int:
    return sum(raw.get(name, 0) for name in UNJUDGED_REASONS)


def _run_entry(folded: dict) -> dict:
    """One measured process on its own terms, so a busy run cannot cover for a broken one."""
    stayed, unserved, probes = _split_raw(folded["raw"])
    qualified = folded["qualify"].get("qualifies", 0)
    return {
        "raw": dict(folded["raw"]),
        "qualified": qualified,
        "stayed_stored": stayed,
        "unserved": unserved,
        "probes": probes,
        "viewed": qualified - stayed - unserved,
        "gauges": dict(folded["gauges"]),
        "measured": bool(folded["measured"]),
        "at_min": folded["at_min"],
        "at_max": folded["at_max"],
    }


def _merge(target: dict[str, int], extra: dict[str, int]) -> None:
    for name, count in extra.items():
        target[name] = target.get(name, 0) + count


def _folded_runs(runs: dict) -> tuple[list[tuple[str, dict]], list[str]]:
    """Every run the window can trust, plus the reasons the rest of them cannot be read at all."""
    usable: list[tuple[str, dict]] = []
    reasons: list[str] = []
    for run_id, run in sorted(runs.items()):
        folded, problem = _fold_one_run(run_id or "?", run)
        if problem:
            reasons.append(problem)
            continue
        usable.append((run_id or "?", folded))
    return usable, reasons


def tally(runs: dict[str, dict]) -> dict:
    """The window's single statement about the view path, folded across runs."""
    usable, reasons = _folded_runs(runs)
    qualify: dict[str, int] = {}
    raw: dict[str, int] = {}
    gauges = dict.fromkeys(GAUGE_KEYS, 0)
    states = dict.fromkeys(STATE_KEYS, 0)
    detail: dict[str, dict] = {}
    measured_runs = unmeasured_runs = 0
    for run_id, folded in usable:
        entry = _run_entry(folded)
        detail[run_id] = entry
        if not entry["measured"]:
            unmeasured_runs += 1
            continue
        measured_runs += 1
        _merge(qualify, folded["qualify"])
        _merge(raw, folded["raw"])
        for key in gauges:
            gauges[key] = max(gauges[key], folded["gauges"][key])
        for name, value in folded["states"].items():
            states[name] = max(states.get(name, 0), value)
    return _summarise(runs, qualify, raw, gauges, states, reasons, detail,
                      measured_runs, unmeasured_runs)


def _measured_runs(detail: dict[str, dict]) -> list[dict]:
    """The processes in this window whose ticks actually published a view block."""
    return [entry for entry in detail.values() if entry["measured"]]


def _window_seconds(detail: dict[str, dict]) -> Optional[float]:
    """How long the view path was under measurement, summed over the runs that measured it.

    Two facts were being confused here. The span from the first tick to the last is how long the
    log ran; the coverage of the measured runs is how long anything was observed. Only the second
    can promote on: six hours of ``mp4_view: null`` (the flag off, an older release) followed by two
    minutes after a recreate is two minutes of evidence, not a six-hour window. The coverages add
    rather than overlap, so a restart into a second measured run extends what was watched instead of
    re-counting the idle stretch between the two.
    """
    spans = [entry["at_max"] - entry["at_min"] for entry in _measured_runs(detail)
             if entry["at_min"] is not None and entry["at_max"] is not None]
    return sum(max(0.0, span) for span in spans) if spans else None


def _measured_bounds(detail: dict[str, dict]) -> tuple[Optional[float], Optional[float]]:
    """The interval the measured ticks of this window really occupy, for a report to have to cover."""
    dated = [entry for entry in _measured_runs(detail)
             if entry["at_min"] is not None and entry["at_max"] is not None]
    if not dated:
        return None, None
    return (min(entry["at_min"] for entry in dated),
            max(entry["at_max"] for entry in dated))


def _summarise(runs: dict, qualify: dict, raw: dict, gauges: dict, states: dict,
               reasons: list[str], detail: dict, measured_runs: int,
               unmeasured_runs: int) -> dict:
    qualified = qualify.get("qualifies", 0)
    stayed, unserved, probes = _split_raw(raw)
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
        "per_run": detail,
        "window_seconds": _window_seconds(detail),
        "measured_bounds": _measured_bounds(detail),
        "qualified": qualified,
        "classified": sum(qualify.values()),
        "probes": probes,
        "unserved": unserved,
        "unjudged": _unjudged_total(raw),
        "stayed_stored": stayed,
        "viewed": qualified - stayed - unserved,
    }


# --------------------------------------------------------------------------- verdict

def _check(name: str, ok: Optional[bool], observed: str, required: str) -> dict:
    return {"name": name, "ok": ok, "observed": observed, "required": required}


def _measurement_checks(viewed: dict, checks: list[dict]) -> str:
    """Does this window describe the view path at all, and did anything qualify?"""
    if not viewed["runs"]:
        checks.append(_check(
            "traffic", False, "no transfer_metrics record falls in this window",
            "at least one tick of a run that measured the path"))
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
    billed = viewed["stayed_stored"] + viewed["unserved"]
    coherent = billed <= viewed["qualified"]
    checks.append(_check(
        "tally-coherent", coherent,
        f"stored total={viewed['stayed_stored']} + unserved={viewed['unserved']} against "
        f"qualifies={viewed['qualified']} (the {viewed['probes']} probe read(s) are booked on the "
        "qualify side and are not billed twice)",
        "every read that qualified and did not serve a view is accounted for once"))
    if not coherent:
        return ("the raw tally exceeds the qualify tally: the two halves of the block cannot "
                "describe the same window")
    return ""


def _traffic_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> str:
    """Was this window long enough, and busy enough on its own, to promote on?"""
    span = viewed["window_seconds"]
    required = thresholds["min_window_seconds"]
    observed = ("no dated tick of a measured run in the window" if span is None
                else f"{span:.0f}s measured across {viewed['measured_runs']} run(s)")
    ok = span is not None and span >= required
    checks.append(_check("window", ok, observed, f">= {required:.0f}s"))
    if not ok:
        return (f"the view path was measured for {observed}, too short to promote on: a since-start "
                "counter read over minutes says nothing about an operator's hours, and the ticks "
                "that published no view block add span without adding evidence")
    return ""


def _run_sentence(run_id: str, entry: dict, thresholds: dict) -> str:
    """Why this one process would not pass on its own, or ``""`` when it would.

    The ceilings are not re-asked here: the window's registry maxima are taken across runs, so a run
    that fits them fits the aggregate and one that does not is already named by ``ceiling:*``.

    What is re-asked is whether this process served anything at all. Aggregating lets a busy, clean
    ``run_id`` pay for a second one that only ever declined: the window then reports a mechanism that
    works, when the release actually being promoted is the second one.
    """
    if not entry["measured"]:
        return ""
    if entry["qualified"] <= 0:
        return f"{run_id}: nothing qualified"
    if entry["qualified"] < thresholds["min_qualified"]:
        return f"{run_id}: qualifies={entry['qualified']}"
    billed = entry["stayed_stored"] + entry["unserved"]
    if billed > entry["qualified"]:
        return (f"{run_id}: stored={entry['stayed_stored']} + unserved={entry['unserved']} exceed "
                f"qualifies={entry['qualified']} (the two halves cannot describe one process)")
    if entry["viewed"] <= 0:
        return f"{run_id}: nothing served under a view"
    unjudged = _unjudged_total(entry["raw"])
    if unjudged:
        return f"{run_id}: {unjudged} read(s) could not be judged"
    share = _pressure_total(entry["raw"]) / entry["qualified"]
    if share > thresholds["max_pressure_share"]:
        return f"{run_id}: pressure {share:.0%}"
    return ""


def _per_run_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> str:
    """Every process in the window has to stand on its own; the fold across them is not a licence.

    Summing the halves lets a single busy, clean ``run_id`` carry the verdict for a second process
    that spent the same window declining everything it was asked — which is the shape a regression
    ships in, not the shape a promotion needs.
    """
    measured = {name: entry for name, entry in viewed["per_run"].items() if entry["measured"]}
    weak = [sentence for run_id, entry in sorted(measured.items())
            if (sentence := _run_sentence(run_id, entry, thresholds))]
    idle = (f" ({viewed['unmeasured_runs']} run(s) never measured the path)"
            if viewed["unmeasured_runs"] else "")
    observed = (f"each of {len(measured)} measured run(s) met the thresholds on its own"
                if not weak else "below threshold: " + "; ".join(weak))
    checks.append(_check(
        "per-run", not weak, observed + idle,
        "every measured run_id qualifies and holds its pressure share on its own"))
    if weak:
        return "at least one process in this window fails the thresholds by itself"
    return ""


def _outcome_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> str:
    """Was anything actually served under a view, cleanly and inside the budget?"""
    checks.append(_check(
        "served", viewed["viewed"] > 0,
        f"viewed={viewed['viewed']} read(s) served under a view, stored={viewed['stayed_stored']} "
        f"kept the original bytes, {viewed['unserved']} left the path with no bytes at all",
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
    if safety_hits:
        return "the mechanism reached for something it must not: " + ", ".join(
            sorted(safety_hits))
    if viewed["unjudged"]:
        checks.append(_check(
            "judged", False,
            f"{viewed['unjudged']} read(s) could not be judged for want of "
            + ", ".join(f"{name}={count}" for name, count in sorted(raw.items())
                        if name in UNJUDGED_REASONS),
            f"zero across {', '.join(UNJUDGED_REASONS)}"))
        return "this deployment refused to judge the files it was asked about"
    checks.append(_check("judged", True, "every qualified read was judged", "zero unjudged"))
    total = _pressure_total(raw)
    share = total / viewed["qualified"] if viewed["qualified"] else 1.0
    pressure = {name: raw[name] for name in PRESSURE_REASONS if raw.get(name)}
    if raw.get("cancelled"):
        pressure["cancelled"] = raw["cancelled"]
    checks.append(_check(
        "pressure", share <= thresholds["max_pressure_share"],
        f"{total} of {viewed['qualified']} qualified read(s) declined for capacity or timing "
        f"({share:.1%}): " + (", ".join(f"{name}={count}" for name, count in sorted(pressure.items()))
                              or "none"),
        f"<= {thresholds['max_pressure_share']:.0%} (build-busy, registry-full, pending-*, veto, "
        "tail-* capacity reasons, cancelled)"))
    return ""


def _ceiling_checks(viewed: dict, thresholds: dict, checks: list[dict]) -> None:
    for key in GAUGE_KEYS:
        limit = thresholds[f"max_{key}"]
        checks.append(_check(
            f"ceiling:{key}", viewed["gauges"][key] <= limit,
            f"window max {viewed['gauges'][key]}", f"<= {limit}"))


def _report_playback(report: dict) -> Optional[dict]:
    """The report's ``playback`` row, read from the key its producer actually writes."""
    section = report.get(REPORT_SECTION)
    kinds = section.get("kinds") if isinstance(section, dict) else None
    playback = kinds.get("playback") if isinstance(kinds, dict) else None
    return playback if isinstance(playback, dict) else None


def _report_bounds(report: dict) -> tuple[Optional[float], Optional[float]]:
    """The window the report says it measured, as instants, or ``None`` for a bound it lacks."""
    window = report.get("window")
    if not isinstance(window, dict):
        return None, None
    bounds = []
    for name in ("start", "end"):
        try:
            bounds.append(parse_instant(window.get(name), f"report.window.{name}"))
        except UsageError:
            bounds.append(None)
    return bounds[0], bounds[1]


def _report_covers_window(report: dict, window: tuple,
                          bounds: tuple = (None, None)) -> tuple[bool, str]:
    """Whether the report describes the interval the tally folded, and what it said if it did not.

    Without ``--since``/``--until`` the interval is the one the log itself names: the dated bounds of
    the measured ticks. Borrowing the report's own bounds here would turn the clause into a tautology
    -- a report from last week, or from five minutes, would pass a check that compares it with itself.
    """
    start, end = window
    report_start, report_end = _report_bounds(report)
    if report_start is None or report_end is None:
        return False, "the report states no window it measured"
    if start is None:
        start = bounds[0]
    if end is None:
        end = bounds[1]
    if start is None or end is None:
        return False, ("neither --since/--until nor a dated measured tick bounds the tally, so there "
                       "is no interval this report could be checked against")
    tolerance = REPORT_WINDOW_TOLERANCE_SECONDS
    if report_start - tolerance > start or report_end + tolerance < end:
        return False, (f"the tally covers {start:.0f}..{end:.0f} and the report covers "
                       f"{report_start:.0f}..{report_end:.0f}")
    rows = report.get("row_counts")
    if isinstance(rows, dict) and rows.get("truncated") is True:
        return False, ("the report's own read was bounded (row_counts.truncated), so its counts are "
                       "a floor and cannot clear a threshold")
    return True, f"report window {report_start:.0f}..{report_end:.0f} covers the tally's window"


def _count_of(row: dict, name: str) -> Optional[int]:
    """A counter the report actually states, or ``None``: a missing field is not a measured zero."""
    value = row.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _linkage_checks(viewed: dict, report: Optional[dict], checks: list[dict],
                    window: tuple) -> None:
    """Cross-check the delivered-bytes side, so a tally is never the only witness."""
    if report is None:
        checks.append(_check(
            "playback-linkage", None,
            "no --report given: the view tally was not cross-checked against delivered playback",
            "optional: pass the report_playback_measurement.py JSON for the same window"))
        return
    covers, detail = _report_covers_window(report, window,
                                           tuple(viewed.get("measured_bounds") or (None, None)))
    checks.append(_check(
        "playback-window", covers, detail,
        f"the report must cover the tally's own window within "
        f"{REPORT_WINDOW_TOLERANCE_SECONDS:.0f}s and not be a truncated read"))
    playback = _report_playback(report)
    if playback is None:
        checks.append(_check(
            "playback-linkage", False,
            f"the report carries no {REPORT_SECTION}.kinds.playback row",
            "a report from the release that books playback delivery, for this window"))
        return
    stated = {name: _count_of(playback, name)
              for name in ("events", "overload_requests", "cancelled_requests")}
    coverage = playback.get("session_id_coverage")
    silent = sorted(name for name, value in stated.items() if value is None)
    checks.append(_check(
        "playback-counts", not silent,
        "all three counters stated" if not silent else "not stated: " + ", ".join(silent),
        "events, overload_requests and cancelled_requests each present as a non-negative integer: a "
        "field the report never wrote is an absent measurement, not a clean zero"))
    if silent:
        return
    events, overload, cancelled = (stated["events"], stated["overload_requests"],
                                   stated["cancelled_requests"])
    checks.append(_check(
        "playback-linkage", True,
        f"{REPORT_SECTION}.kinds.playback row read from the report",
        "the section the producer writes is the section this tool reads"))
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


def _reader_checks(bad_lines: int, checks: list[dict]) -> str:
    """The reader's own omissions, so that every path to a verdict has to pass through them."""
    if bad_lines > 0:
        checks.append(_check(
            "complete-read", False, f"{bad_lines} unparseable line(s) in the log", "zero"))
        return (f"{bad_lines} line(s) in the log were not a readable {VIEW_KEY} record: a window "
                "with evidence the tool could not fold is incomplete evidence, not a clean one")
    return ""


def build_verdict(viewed: dict, thresholds: dict, report: Optional[dict], *,
                  window: tuple = (None, None), bad_lines: int = 0) -> dict:
    checks: list[dict] = []
    stop = _reader_checks(bad_lines, checks)
    if stop:
        return _refuse(checks, stop)
    if not viewed["usable"]:
        return _refuse(checks, "the window is not usable: " + "; ".join(viewed["reasons"]))
    for stage in (_vocabulary_checks, _measurement_checks):
        stop = stage(viewed, checks)
        if stop:
            return _refuse(checks, stop)
    for stage in (_gate_checks, _outcome_checks, _traffic_checks, _per_run_checks):
        stop = stage(viewed, thresholds, checks)
        if stop:
            return _refuse(checks, stop)
    _ceiling_checks(viewed, thresholds, checks)
    _linkage_checks(viewed, report, checks, window)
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
    """A window that would pass, shaped like a real ON tick: null first, then a full block.

    The two demo processes span seven hours of ``logged_at``, longer than ``MIN_WINDOW_SECONDS``:
    a fixture that fitted in two minutes would talk itself out of its own verdict.
    """
    start = 1_767_139_200.0
    return [
        json.dumps({"run_id": "demo-a", "seq": 1, "logged_at": start, VIEW_KEY: None}),
        json.dumps({
            "run_id": "demo-a", "seq": 2, "logged_at": start + 7 * 3600,
            VIEW_KEY: {
                "qualify": {"role": 3, "no-session": 2, "probe": 1, "qualifies": 41},
                "raw": {"pinned-identity": 4, "build-busy": 2, "head-shape": 1,
                        "layout-none": 3, "probe": 1},
                "registry": {"file_views": 3, "pins": 27, "retained_bytes": 12 * 1024 * 1024,
                             "states": {"pending": 1, "layout": 2}},
            },
        }),
        json.dumps({
            "run_id": "demo-b", "seq": 1, "logged_at": start + 300,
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
        "min_window_seconds": args.min_window_seconds,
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
    parser.add_argument("--min-window-seconds", type=float, default=MIN_WINDOW_SECONDS,
                        help=f"how long the ticks must span for a promotion (default "
                             f"{MIN_WINDOW_SECONDS:.0f}s, the resolver's own lapse grace)")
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


def evaluate(records: list[dict], args: argparse.Namespace,
             stats: Optional[dict] = None) -> dict:
    since = parse_instant(args.since, "since")
    until = parse_instant(args.until, "until")
    if since is not None and until is not None and since > until:
        raise UsageError("--since is after --until")
    report = read_report(args.report) if args.report else None
    viewed = tally(fold_runs(records, since, until))
    return build_verdict(viewed, parse_thresholds(args), report, window=(since, until),
                         bad_lines=int((stats or {}).get("bad_lines") or 0))


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.demo:
            records = demo_records()
            stats = {"lines": len(records), "bad_lines": 0}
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
        verdict = evaluate(records, args, stats)
    except UsageError as exc:
        print(f"mp4_view_canary: {exc}", file=sys.stderr)
        return 3
    if any(getattr(args, name) == ceiling for name, ceiling in
           (("max_file_views", MAX_FILE_VIEWS), ("max_pins", MAX_PINS),
            ("max_retained_bytes", MAX_RETAINED_BYTES))):
        # Passing the registry's own maxima only proves the mechanism refuses at the code ceiling. The
        # deployment is configured far below it (MP4_VIEW_MAX_FILES=4, MP4_VIEW_MAX_PINS=4096), and a
        # canary is graded against the budget it actually runs on.
        print("  note: at least one --max-* was left at the registry's own ceiling, so the ceiling "
              "clauses prove refusal at the code limit, not at the configured budget")
    print_verdict(verdict, stats)
    if args.json_out:
        _write_json(args.json_out, verdict)
    return 0 if verdict["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
