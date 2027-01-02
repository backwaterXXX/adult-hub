#!/usr/bin/env python3
"""Protocol gate for the P0 MP4 View measurement: GO / NO-GO / INCONCLUSIVE.

    mp4_view_measure_protocol.py --baseline-log resolver-before.log --baseline-since ... \
        --baseline-until ... --baseline-report baseline.json \
        --trial-log resolver.log --trial-since ... --trial-until ... --trial-report trial.json \
        --binding-ledger-before bindings-1.json --binding-ledger-after bindings-2.json \
        --declaration operator.json --json measure71.json
    mp4_view_measure_protocol.py --demo

``tools/mp4_view_canary.py`` grades ONE window of ``transfer_metrics`` ticks.  That split is right —
the canary owns the counter arithmetic and the clause names — but a window on its own cannot answer
the questions this night's reports kept finding unanswered, each of which ended "undecided" because
no instrument existed:

* ``view70/HOLD`` — a trial without a frozen baseline is not a comparison, and the shipped procedure
  (``docs/p0view60-canary/README.md`` §Przed włączeniem 1) demands a baseline of at least one hour on
  which the canary **must** come back ``measured=False``.  Nothing checked that.
* ``he-seek66`` §1 — the telemetry cannot tell a 45-minute seek from a slow provider, because nothing
  records an offset and nothing splits ``post_cancel_bytes`` into seek versus teardown.  The canary is
  silent about seeks; this tool refuses to guess and grades the attribution instead.
* ``pom64`` §2 — the W/A/C checklists are boxes an operator ticks by hand.  The boxes that can be
  read out of files (window length, tick gaps, restart count, session-id coverage, denominators,
  device share) are computed here, so a ticked box cannot outrun its evidence.

Three-state answers are the point.  ``mp4_view_canary.py`` returns GO or NO-GO, and a window that was
never measurable comes out NO-GO alongside a window that genuinely failed.  Reporting "there was no
traffic" as a negative result teaches an operator to stop collecting evidence; reporting it as a pass
would be exactly the false GO that ``he-mp65`` names as the reason activation stays refused.  So:

  NO-GO        the window ran, the instrument worked, and the mechanism did not hold up
  INCONCLUSIVE the window produced no evidence — missing baseline, no traffic, flag never on, reason
               names nobody counted, no report, an unattributable stall — which is not a result

``mp4_view_canary.py`` is imported and never modified: its verdict is embedded as ``canary``, and a
GO here additionally requires a GO there with no clause left ungraded.  Nothing in this file talks to
a service, a database, a socket or a port; the whole world is the files named on the command line, and
the only thing written is ``--json``.

Folding rules, because the two families of counters in one tick are different kinds of number:

* ``mp4_view`` counts since process start, so the canary's per-``run_id`` difference owns it and this
  tool only reads the canary's answer.
* ``source`` is **window-scoped**: ``TransferMetrics.period_log_record`` closes the provider samples
  and resets them on every emission (``_source_roll_forward_locked``), so summing ticks is correct and
  subtracting first from last would report zero faults for a window that booked plenty.  Maxima
  (``first_data_ms_max``, ``silence_s_max``) take the worst tick, ``provider_chunk_bps_min`` the
  smallest stated value, and a tick with no ``source`` object makes the sums a floor — reported as a
  missing instrument, never as a clean provider.

Exit codes: 0 GO, 2 NO-GO, 3 the input was unusable (unreadable file, bad instant, bad threshold) —
never a silent 0 — and 4 INCONCLUSIVE, which is neither a verdict nor a failure to read one.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from operator import add
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterable, Optional, Sequence

try:  # repository layout: python3 -m tools.mp4_view_measure_protocol
    from tools import mp4_view_canary as canary
except ImportError:  # run as tools/x.py, or staged beside the test in a sandbox
    import mp4_view_canary as canary

UsageError = canary.UsageError

#: ``docs/p0view60-canary/README.md`` §Przed włączeniem 1, in seconds: an hour of the world as it was,
#: so the trial has something frozen to be different from.
MIN_BASELINE_SECONDS = 3600.0
#: The trial floor is the canary's own ``MIN_WINDOW_SECONDS`` (= ``LAPSE_GRACE_SECONDS``).
MIN_TRIAL_SECONDS = canary.MIN_WINDOW_SECONDS
#: The released loop emits a tick every ``window_s`` (300-900 s).  Three periods of silence is the
#: logger stopping rather than the traffic thinning, and a gap that size means the window's sums and
#: spans describe less than the clock claims.
MAX_TICK_GAP_SECONDS = 1800.0
#: Share of the trial interval that dated ticks must actually cover for its totals to be a measurement
#: rather than a floor.
MIN_COVERAGE_SHARE = 0.95
#: ``resolver/playback_measurement.py`` mirrors, pinned by tests/test_measure71_protocol.py against the
#: producing module's source exactly as the canary pins its vocabularies: a threshold that drifts here
#: would grade a window against a rule nobody released.
MIN_SESSION_ID_COVERAGE = 0.90
MIN_DENOMINATED_SESSIONS = 30
MAX_SINGLE_DEVICE_SHARE = 0.50
#: The one factor the procedure may change (README §Przed włączeniem 4).  An attestation naming
#: anything else makes the window two experiments at once, and neither one is measurable.
CHANGED_FACTOR = "mp4_view_enabled"
#: ``resolver/playback_binding_store.py`` writes ``{"v": 1, "scopes": {scope: {file: [repr, expires]}}}``
#: where a representation is the string ``identity`` or a 16-hex view digest.
LEDGER_VERSION = 1
REPRESENTATION_IDENTITY = "identity"
VIEW_DIGEST_LENGTH = 16
#: The attestation fields the protocol cannot infer from a log, because they are facts about the
#: deployment rather than facts about the counters.
DECLARATION_FIELDS = ("release", "changed_factor", "deadline_utc", "abort_owner", "flag_route",
                     "binding_path_durable", "rollback_practiced", "seek_performed", "single_film")

#: ``source.playback`` names that accumulate within one tick's window.
SOURCE_SUM_FIELDS = (
    "reads", "first_data_reads", "silence_episodes", "silence_aborted", "disconnects",
    "cancelled", "retries", "resumes", "retry_exhausted", "active_s", "floodwait_s",
)
#: Names describing the worst moment of the window rather than its total.
SOURCE_MAX_FIELDS = ("first_data_ms_max", "silence_s_max")
#: Smallest stated value: a rate, where the low point is the one that starved a player.
SOURCE_MIN_FIELDS = ("provider_chunk_bps_min",)
#: Provider faults that make "the source was slow" a stated fact instead of an assumption.
SOURCE_FAULT_FIELDS = (
    "silence_episodes", "silence_aborted", "retries", "retry_exhausted", "disconnects",
    "floodwait_s",
)

EXIT_GO, EXIT_NOGO, EXIT_UNUSABLE, EXIT_INCONCLUSIVE = 0, 2, 3, 4

#: What this protocol still cannot establish, printed with every verdict so an absent clause is never
#: read as a passed one.  The canary has its own list (``NOT_PROVEN_BY_LOG``); this is the wider one,
#: and it is only shorter than the operator's hope.
NOT_PROVEN_BY_PROTOCOL = (
    "that a single response stayed inside one representation (proven by the acceptance suite and by "
    "the response ETag, not by a log line)",
    "the cost of one individual seek: no released field records an offset or a per-request source "
    "sample (he-seek66 §3.1-3.2), so attribution here is cohort-level against a baseline",
    "that the flag would switch itself off: the released resolver has no expiry for the switch, so a "
    "bounded window rests on the operator's timer and on the attestation, not on this tool",
    "that a viewer kept its view across a restart unless two ledger snapshots name the same binding on "
    "both sides of the restart, which a log cannot show",
)


def check(name: str, ok: Optional[bool], observed: str, required: str) -> dict:
    return {"name": name, "ok": ok, "observed": observed, "required": required}


def _stated_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --------------------------------------------------------------------------- evidence

def digest_inputs(paths: Iterable[str]) -> dict[str, str]:
    """sha256 of every input file, so a verdict names the bytes it was read from.

    A baseline is only "frozen" if someone can prove afterwards that the file behind it did not move,
    and a log rotated mid-window is a different window.  These digests are what a later reader audits.
    """
    out: dict[str, str] = {}
    for path in paths:
        try:
            out[str(path)] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError as exc:
            raise UsageError(f"cannot read {path}: {exc.strerror or exc}")
    return out


# --------------------------------------------------------------------------- ticks

def dated_ticks(records: list[dict], since: Optional[float],
                until: Optional[float]) -> dict:
    """Per ``run_id``: the dated ticks inside the bounds, sorted, plus what could not be placed.

    Deliberately separate from the canary's fold.  The canary needs counter integrity to subtract
    numbers; this needs wall-clock shape to measure gaps, restarts and coverage, and it has to report
    those even when the counter series is unusable — a window that lost its counters is precisely the
    case an operator must see as a hole rather than as a short window.
    """
    runs: dict[str, list[float]] = {}
    undated = 0
    for record in records:
        placed = canary._placement(record, since, until)
        if placed == "out":
            continue
        stamp = canary._stamp_of(record)
        if placed == "undated" or stamp is None:
            undated += 1
            continue
        runs.setdefault(str(record.get("run_id") or "?"), []).append(stamp)
    for stamps in runs.values():
        stamps.sort()
    return {"runs": runs, "undated": undated, "ticks": sum(len(v) for v in runs.values())}


def coverage(spans: Sequence[Sequence[float]]) -> dict:
    """Union length, largest interior gap and interval count of a set of ``[start, end]`` intervals."""
    ordered = sorted((float(start), float(end)) for start, end in spans if float(end) >= float(start))
    if not ordered:
        return {"covered_seconds": 0.0, "largest_gap_seconds": None, "intervals": 0}
    merged: list[list[float]] = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    gaps = [merged[i + 1][0] - merged[i][1] for i in range(len(merged) - 1)]
    return {"covered_seconds": round(sum(end - start for start, end in merged), 3),
            "largest_gap_seconds": round(max(gaps), 3) if gaps else 0.0,
            "intervals": len(merged)}


def covered_spans(runs: dict[str, list[float]], expected_period: float) -> list[tuple[float, float]]:
    """Each process's tick series cut at every silence, so a hole inside one process is a real gap.

    First and last tick alone would report a 6 h window assembled around a 5 h logging outage as 6 h
    covered: the outage sits between the bounds, so only the ticks say where the evidence stops.
    """
    tolerance = max(expected_period * 2.0, expected_period + 1.0)
    spans: list[tuple[float, float]] = []
    for stamps in runs.values():
        if not stamps:
            continue
        start = previous = stamps[0]
        for stamp in stamps[1:]:
            if stamp - previous > tolerance:
                spans.append((start, previous))
                start = stamp
            previous = stamp
        spans.append((start, previous))
    return spans


def tick_gaps(runs: dict[str, list[float]], expected_period: float) -> dict:
    """Largest silence between consecutive ticks of one process, and how often it was too long.

    A 6 h window assembled from two 20-minute stretches around a 5 h logging outage is not a 6 h
    measurement, and neither the canary's span clause nor a hand-ticked checklist catches that alone.
    """
    worst = 0.0
    breaks = 0
    tolerance = max(expected_period * 2.0, expected_period + 1.0)
    for stamps in runs.values():
        for earlier, later in zip(stamps, stamps[1:]):
            worst = max(worst, later - earlier)
            if later - earlier > tolerance:
                breaks += 1
    return {"largest_tick_gap_seconds": round(worst, 3), "breaks": breaks,
            "expected_period_seconds": round(expected_period, 3)}


def median_tick_period(records: Sequence[dict], fallback: float = 900.0) -> float:
    """The deployment's own reporting period, from the ``window_s`` of the ticks that carry it.

    Hard-coding 300 s would call every slow-window deployment broken and, worse, would let a real
    outage hide inside a tolerance tuned for a different release.
    """
    values = sorted(float(record["window_s"]) for record in records
                    if _stated_number(record.get("window_s")) and float(record["window_s"]) > 0)
    return values[len(values) // 2] if values else fallback


def restart_bounds(runs: dict[str, list[float]]) -> list[dict]:
    """First and last dated tick of every process in the window, earliest process first."""
    return [{"run_id": name, "first_tick": stamps[0], "last_tick": stamps[-1]}
            for name, stamps in sorted(runs.items(), key=lambda item: item[1][0]) if stamps]


def restart_instants(bounds: Sequence[dict]) -> dict:
    """Where one process ends and the next begins, or the reason no instant can be named.

    Overlapping series are reported as unorderable instead of being given a midpoint: two ``run_id``s
    whose ticks interleave mean two processes were writing the same log, and a "restart" inferred from
    them would be an invented time that a ledger comparison is then checked against.
    """
    instants: list[float] = []
    for earlier, later in zip(bounds, bounds[1:]):
        if later["first_tick"] > earlier["last_tick"]:
            instants.append(round((earlier["last_tick"] + later["first_tick"]) / 2.0, 3))
    return {"instants": instants,
            "unorderable": bool(bounds) and len(instants) != len(bounds) - 1}


# --------------------------------------------------------------------------- source samples

def _fold_names(playback: dict, names: Sequence[str], target: dict, combine,
                absent: list[str]) -> None:
    """Fold one family of ``source.playback`` names into the window's running answer.

    ``combine`` is the rule the family obeys: addition for counts, ``max`` for the worst moment of the
    window, ``min`` for the lowest rate.  A name the release never wrote is collected in ``absent``
    instead of defaulting to zero, because "no sample" and "no fault" are different statements.
    """
    for name in names:
        value = playback.get(name)
        if not _stated_number(value):
            absent.append(name)
            continue
        current = target[name]
        target[name] = float(value) if current is None else combine(current, float(value))


def source_fold(records: list[dict], since: Optional[float],
                until: Optional[float]) -> dict:
    """Sum the window-scoped ``source.playback`` samples over the ticks in the window.

    A missing ``source`` object and a stated zero are different facts: ``reads = 0`` is "nothing was
    read in this window", while no object at all is "this release told us nothing", and the second must
    not read as a clean provider.  ``None`` on a rate field means "no sample", so it never becomes a
    zero and never wins a minimum.
    """
    sums = dict.fromkeys(SOURCE_SUM_FIELDS, 0.0)
    maxima = dict.fromkeys(SOURCE_MAX_FIELDS)
    minima = dict.fromkeys(SOURCE_MIN_FIELDS)
    ticks = ticks_with_source = ticks_missing_source = 0
    states: dict[str, int] = {}
    unstated: set[str] = set()
    families = ((SOURCE_SUM_FIELDS, sums, add), (SOURCE_MAX_FIELDS, maxima, max),
                (SOURCE_MIN_FIELDS, minima, min))
    for record in records:
        if canary._placement(record, since, until) == "out":
            continue
        ticks += 1
        source = record.get("source")
        playback = source.get("playback") if isinstance(source, dict) else None
        if not isinstance(playback, dict):
            ticks_missing_source += 1
            continue
        ticks_with_source += 1
        state = str(playback.get("state") or "unstated")
        states[state] = states.get(state, 0) + 1
        missing: list[str] = []
        for names, target, combine in families:
            _fold_names(playback, names, target, combine, missing)
        unstated.update(missing)
    return {"ticks": ticks, "ticks_with_source": ticks_with_source,
            "ticks_missing_source": ticks_missing_source, "sums": sums, "maxima": maxima,
            "minima": minima, "states": states, "unstated": sorted(unstated),
            "faults": {name: sums[name] for name in SOURCE_FAULT_FIELDS if sums[name] > 0},
            "reads": sums["reads"]}


# --------------------------------------------------------------------------- baseline window

def read_baseline(records: list[dict], since: Optional[float], until: Optional[float],
                  thresholds: dict, report: Optional[dict], stats: dict) -> dict:
    """What the frozen hour says, including the answer the procedure requires it to give.

    §Przed włączeniem 1 is a test of the instrument, not of the mechanism: on a window from before the
    switch, ``mp4_view_canary`` must come back NO-GO with ``measured=False``.  A baseline that returns
    GO was taken after the flag reached the container, and every difference computed against it is a
    difference between two ON windows — the trial would then prove nothing at all.  The trial's
    window floor is lifted here because the baseline is not the promotion window; asking an hour for
    six hours would refuse the baseline for the wrong reason and hide the right one.
    """
    viewed = canary.tally(canary.fold_runs(records, since, until))
    verdict = canary.build_verdict(viewed, dict(thresholds, min_window_seconds=0.0), report,
                                   window=(since, until), bad_lines=int(stats.get("bad_lines") or 0))
    kinds = {"block": 0, "null": 0, "absent": 0, "malformed": 0}
    for record in records:
        if canary._placement(record, since, until) != "out":
            kind, _ = canary._tick(record)
            kinds[kind] = kinds.get(kind, 0) + 1
    ticks = dated_ticks(records, since, until)
    return {"viewed": viewed, "canary": verdict, "kinds": kinds, "ticks": ticks,
            "spans": covered_spans(ticks["runs"], median_tick_period(records)),
            "source": source_fold(records, since, until), "report": report_facts(report)}


# --------------------------------------------------------------------------- report facts

def report_facts(report: Optional[dict]) -> Optional[dict]:
    """The report fields this protocol grades, with absent fields kept absent.

    ``_count_of`` in the canary is the rule mirrored here: a field the producer never wrote is an
    absent measurement, not a zero, so it stays ``None`` and the clause that needs it cannot pass.
    """
    if report is None:
        return None
    section = report.get(canary.REPORT_SECTION)
    kinds = section.get("kinds") if isinstance(section, dict) else None
    playback = kinds.get("playback") if isinstance(kinds, dict) else None
    playback = playback if isinstance(playback, dict) else {}
    cohorts = report.get("cohorts")
    totals = report.get("totals")
    totals = totals if isinstance(totals, dict) else {}
    rows = report.get("row_counts")
    gate = totals.get("platform_gate")
    coverage_value = playback.get("session_id_coverage")
    return {
        "window": report.get("window") if isinstance(report.get("window"), dict) else {},
        "truncated": bool(rows["truncated"]) if isinstance(rows, dict)
        and "truncated" in rows else None,
        "playback": playback,
        "events": playback.get("events") if _stated_number(playback.get("events")) else None,
        "coverage": coverage_value if _stated_number(coverage_value) else None,
        "overload": playback.get("overload_requests")
        if _stated_number(playback.get("overload_requests")) else None,
        "cancelled": playback.get("cancelled_requests")
        if _stated_number(playback.get("cancelled_requests")) else None,
        "cohorts": [row for row in cohorts if isinstance(row, dict)] if isinstance(cohorts, list)
        else [],
        "platform_gate": gate if isinstance(gate, list) else None,
        "calibratable": totals.get("calibratable_cohorts"),
    }


def _cohort_sum(cohorts: Sequence[dict], section: str, field: str) -> Optional[float]:
    """Sum one per-cohort field over the cohorts that state it, or ``None`` when none does."""
    values = []
    for cohort in cohorts:
        block = cohort.get(section)
        value = block.get(field) if isinstance(block, dict) else cohort.get(field)
        if _stated_number(value):
            values.append(float(value))
    return sum(values) if values else None


def rebuffer_rate_per_hour(cohorts: Sequence[dict]) -> Optional[float]:
    """Worst stated ``rebuffer.stalls_per_hour``, or ``None`` when nothing was measured.

    Cohorts are never added: ROADMAP's own rule is that a platform count and a calibration permission
    are two questions, and summing stalls per hour across two builds would invent a third answer nobody
    took.  The worst cohort is the one an operator has to explain.
    """
    values = []
    for cohort in cohorts:
        block = cohort.get("rebuffer")
        value = block.get("stalls_per_hour") if isinstance(block, dict) else None
        if _stated_number(value):
            values.append(float(value))
    return max(values) if values else None


# --------------------------------------------------------------------------- durable bindings

def _read_json_object(path: str, what: str) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise UsageError(f"cannot read {what} {path}: {exc.strerror or exc}")
    except ValueError as exc:
        raise UsageError(f"{what} {path} is not JSON: {exc}")
    if not isinstance(payload, dict):
        raise UsageError(f"{what} {path} must hold one JSON object")
    return payload


def read_ledger(path: str) -> dict:
    """One snapshot of ``MP4_VIEW_BINDING_PATH`` as ``scope/file -> (representation, expires)``."""
    payload = _read_json_object(path, "binding ledger")
    if payload.get("v") != LEDGER_VERSION:
        raise UsageError(f"{path} is not a version {LEDGER_VERSION} binding ledger")
    scopes = payload.get("scopes")
    if not isinstance(scopes, dict):
        raise UsageError(f"{path} carries no scopes mapping")
    entries: dict[str, tuple[str, float]] = {}
    for scope, files in scopes.items():
        if not isinstance(files, dict):
            continue
        for file_hash, record in files.items():
            if (isinstance(record, (list, tuple)) and len(record) == 2
                    and isinstance(record[0], str) and _stated_number(record[1])):
                entries[f"{scope}/{file_hash}"] = (record[0], float(record[1]))
    return {"path": path, "entries": entries,
            "views": sorted(name for name, (representation, _) in entries.items()
                            if representation != REPRESENTATION_IDENTITY
                            and len(representation) == VIEW_DIGEST_LENGTH)}


def binding_survives_restart(before: dict, after: dict, restart: Optional[float]) -> dict:
    """Whether a named binding is still the same representation on both sides of a restart.

    This is the one restart claim a log can never make: after a process comes back its counters start
    at zero, while the byte order a viewer was served does not.  Two snapshots of the durable ledger,
    taken around the restart, are the honest instrument.  Entries present in only one snapshot are not
    counter-evidence — that is a binding made or expired in between — so the clause needs at least one
    shared, still-alive binding to say anything, and says "nothing was proven" without it.
    """
    shared = sorted(set(before["entries"]) & set(after["entries"]))
    if restart is None:
        return {"verdict": None, "shared": len(shared),
                "detail": "no restart instant can be named from these ticks, so no binding can be "
                          "shown to cross one"}
    straddling = [key for key in shared
                  if before["entries"][key][1] > restart and after["entries"][key][1] > restart]
    if not straddling:
        return {"verdict": None, "shared": len(shared),
                "detail": f"no binding present in both snapshots is still alive after the restart at "
                          f"{restart:.0f}: the ledger proves it prunes, not that it preserves"}
    mixed = [key for key in straddling if before["entries"][key][0] != after["entries"][key][0]]
    if mixed:
        return {"verdict": False, "shared": len(shared), "straddling": len(straddling),
                "mixed": mixed[:5],
                "detail": f"{len(mixed)} of {len(straddling)} binding(s) changed representation across "
                          "the restart — that is the mixed-representation session this whole switch "
                          "exists to prevent"}
    return {"verdict": True, "shared": len(shared), "straddling": len(straddling),
            "detail": f"{len(straddling)} binding(s) outlive the restart at {restart:.0f} with the same "
                      f"representation ({len(after['views'])} view digest(s) in the ledger)"}


# --------------------------------------------------------------------------- attestation

def declaration_clauses(declared: Optional[dict], trial_end: Optional[float],
                        spoke: bool) -> tuple[list[dict], str]:
    """The operator's own statements, graded: one factor, a bounded window, a way out.

    ``view70/HOLD`` refused the trial partly because nothing switches the flag off by itself and
    because the supported path for that installation does not carry the flag at all.  Neither is a fact
    a log can show, so the protocol asks for it in writing and refuses to call the window decided when
    the writing is missing — an attestation is evidence about the deployment, and an absent one is an
    absent measurement.
    """
    if not spoke:
        return ([check("declared", None, "not graded: the log window itself holds no evidence",
                       "an operator attestation, asked once the window produced something to attest to")],
                "inconclusive: the attestation was not graded, because the log side never answered")
    if declared is None:
        return ([check("declared", None, "no --declaration given",
                       "an operator attestation stating " + ", ".join(DECLARATION_FIELDS))],
                "inconclusive: no operator attestation, so the window's scope and deadline are nobody's "
                "record")
    clauses: list[dict] = []
    missing = [name for name in DECLARATION_FIELDS if name not in declared]
    clauses.append(check("declared-fields", not missing,
                         "all fields stated" if not missing else "missing: " + ", ".join(missing),
                         ", ".join(DECLARATION_FIELDS)))
    single = declared.get("changed_factor") == CHANGED_FACTOR
    clauses.append(check("one-factor", single, repr(declared.get("changed_factor")),
                         f"exactly {CHANGED_FACTOR!r} (README §Przed włączeniem 4)"))
    reversible = declared.get("binding_path_durable") is True and declared.get(
        "rollback_practiced") is True
    clauses.append(check("reversibility", reversible,
                         f"binding_path_durable={declared.get('binding_path_durable')!r}, "
                         f"rollback_practiced={declared.get('rollback_practiced')!r}",
                         "both true: a durable ledger, and a rehearsed way back"))
    deadline = canary.parse_instant(declared.get("deadline_utc"), "deadline_utc")
    bounded = deadline is not None and trial_end is not None and deadline >= trial_end
    clauses.append(check("time-bounded", bounded,
                         f"deadline_utc={declared.get('deadline_utc')!r} against a trial ending "
                         f"{trial_end!r}",
                         "a UTC deadline at or after the trial end: the released flag has no expiry of "
                         "its own, so the window is bounded by this sentence or by nothing"))
    route = str(declared.get("flag_route") or "")
    supported = route in ("compose", "env-file")
    clauses.append(check("flag-route", supported, repr(route),
                         "compose or env-file: view70 §4 showed that hand-editing the production "
                         "compose breaks the deployment's own rollback anchor"))
    waiting = declared.get("seek_performed") is True and declared.get("single_film") is True
    clauses.append(check("trial-shaped", waiting,
                         f"seek_performed={declared.get('seek_performed')!r}, "
                         f"single_film={declared.get('single_film')!r}",
                         "both true: one film and one deliberate seek is the only shape in which "
                         "he-seek66's heuristic separates a deep seek from a slow source"))
    failed = [clause["name"] for clause in clauses if clause["ok"] is False]
    if failed:
        return clauses, "no-go: the attestation names " + ", ".join(failed)
    return clauses, ""


# --------------------------------------------------------------------------- clauses

def baseline_clauses(baseline: Optional[dict], trial_start: Optional[float]) -> tuple[list[dict],
                                                                                      str]:
    """The frozen hour: long enough, ending before the trial, and showing a mechanism nobody switched."""
    if baseline is None:
        return ([check("baseline-present", None, "no --baseline-log given",
                       f"≥ {MIN_BASELINE_SECONDS:.0f}s of ticks from before the trial, with mp4_view "
                       "null on every one of them (README §Przed włączeniem 1)")],
                "inconclusive: no baseline window, so the trial has nothing frozen to be compared with")
    viewed, kinds, ticks = baseline["viewed"], baseline["kinds"], baseline["ticks"]
    spans = baseline["spans"]
    cover = coverage(spans)
    procs = restart_bounds(ticks["runs"])
    clauses = [check("baseline-present", bool(spans),
                     f"{ticks['ticks']} dated tick(s) across {len(procs)} run(s), "
                     f"{ticks['undated']} undated", "at least one dated tick")]
    clauses.append(check("baseline-span", cover["covered_seconds"] >= MIN_BASELINE_SECONDS,
                         f"{cover['covered_seconds']:.0f}s covered",
                         f"≥ {MIN_BASELINE_SECONDS:.0f}s"))
    if kinds["block"]:
        clauses.append(check("baseline-off", False,
                             f"{kinds['block']} tick(s) booked a view block in the baseline window",
                             "zero: the baseline was taken with the switch already on, so it measures "
                             "the trial and not the world before it"))
    elif kinds["null"]:
        clauses.append(check("baseline-off", viewed["measured_runs"] == 0,
                             f"{kinds['null']} null tick(s), {viewed['measured_runs']} measured run(s)",
                             "every tick null: a booked block anywhere in the baseline contaminates it"))
    else:
        clauses.append(check("baseline-off", None,
                             f"{kinds['absent']} tick(s) carry no {canary.VIEW_KEY} field at all",
                             "ticks that state the field as null: a release without the tally is not "
                             "proof that the switch was off"))
    verdict = baseline["canary"]
    clauses.append(check("baseline-refused", verdict.get("verdict") != "GO",
                         "canary on the baseline: " + str(verdict.get("verdict"))
                         + (f" ({verdict['refused']})" if verdict.get("refused") else ""),
                         "NO-GO — a GO would mean the flag was already on"))
    reported = baseline["report"]
    if reported is None:
        clauses.append(check("baseline-reported", None, "no --baseline-report given",
                             "the frozen hour needs its own read of the delivered-bytes side, or the "
                             "trial is a number with nothing to be different from"))
    else:
        stated = canary._report_bounds({"window": reported["window"]})
        clauses.append(check("baseline-reported", stated != (None, None)
                             and reported["truncated"] is False,
                             f"window={reported['window']!r}, truncated={reported['truncated']!r}",
                             "a window it names and an untruncated read"))
    if trial_start is not None and spans:
        ends_at = max(end for _, end in spans)
        clauses.append(check("baseline-before-trial", ends_at <= trial_start,
                             f"baseline ends {ends_at:.0f}, trial starts {trial_start:.0f}",
                             "the baseline must end before the trial begins"))
    else:
        clauses.append(check("baseline-before-trial", None, "--trial-since not given",
                             "an ordered pair of windows, not two files someone believes in order"))
    gap = cover["largest_gap_seconds"]
    clauses.append(check("baseline-coverage", gap is not None and gap <= MAX_TICK_GAP_SECONDS,
                         f"{cover['covered_seconds']:.0f}s covered in {cover['intervals']} interval(s), "
                         f"largest gap {gap}s",
                         f"largest gap ≤ {MAX_TICK_GAP_SECONDS:.0f}s"))
    safety = baseline["viewed"]["raw"]
    booked = {name: safety[name] for name in canary.SAFETY_REASONS if safety.get(name)}
    if booked:
        clauses.append(check("baseline-safety", False,
                             ", ".join(f"{name}={count}" for name, count in sorted(booked.items())),
                             "zero: a baseline that booked a safety name was never a baseline"))
        return clauses, "no-go: the baseline window booked safety-named failures"
    if any(clause["ok"] is False for clause in clauses):
        return clauses, "no-go: the baseline is not a valid comparison"
    if any(clause["ok"] is None for clause in clauses):
        return clauses, "inconclusive: the baseline is missing part of what §Przed włączeniem asks for"
    return clauses, ""


def _shape_clauses(viewed: dict, cover: dict, gaps: dict, runs: dict, thresholds: dict,
                   interval: Optional[float]) -> list[dict]:
    """Is the window as long, as whole and as single-process as the procedure claims it is?

    These are the ``pom64`` checklist boxes that can be read out of files instead of ticked by hand.
    A checklist an operator fills in from memory records an intention; these record what the ticks
    did, which is the only thing a promotion can be audited against later.
    """
    span = viewed["window_seconds"]
    denominator = interval if interval else span
    share = (cover["covered_seconds"] / denominator) if denominator else 0.0
    restarts = max(0, len(runs) - 1)
    clauses = [check("measured", True,
                     f"{viewed['measured_runs']} of {viewed['runs']} run(s) published a view block",
                     "≥ 1 measured run"),
               check("window", span is not None and span >= thresholds["min_window_seconds"],
                     f"{span:.0f}s of measured coverage" if span is not None
                     else "no dated measured tick",
                     f"≥ {thresholds['min_window_seconds']:.0f}s"),
               check("coverage", bool(denominator) and share >= MIN_COVERAGE_SHARE
                     and cover["largest_gap_seconds"] is not None
                     and cover["largest_gap_seconds"] <= MAX_TICK_GAP_SECONDS,
                     f"{cover['covered_seconds']:.0f}s covered of {denominator or 0:.0f}s "
                     f"({share:.0%}), largest gap {cover['largest_gap_seconds']}s, "
                     f"{gaps['breaks']} long break(s)",
                     f"≥ {MIN_COVERAGE_SHARE:.0%} of the interval covered with no gap over "
                     f"{MAX_TICK_GAP_SECONDS:.0f}s: a logging outage shortens the evidence, not "
                     "the clock"),
               check("restarts", restarts <= thresholds["max_restarts"],
                     f"{len(runs)} run_id(s) ({restarts} restart(s)): "
                     + ", ".join(f"{bound['run_id']}@{bound['first_tick']:.0f}"
                                 for bound in restart_bounds(runs)),
                     f"≤ {thresholds['max_restarts']}: every restart divides the window, and a "
                     "promotion read across three processes is a different experiment")]
    if restarts and gaps["breaks"]:
        clauses.append(check("restart-cause", False,
                             f"{gaps['breaks']} tick gap(s) over "
                             f"{gaps['expected_period_seconds']:.0f}s inside the window",
                             "a restart must arrive as a new run_id, not as a hole in the ticks: "
                             "an unexplained outage cannot be attributed to a process change"))
    return clauses


def trial_clauses(viewed: dict, verdict: dict, cover: dict, gaps: dict, runs: dict,
                  thresholds: dict, interval: Optional[float],
                  bad_lines: int) -> tuple[list[dict], str, bool]:
    """Evidence state of the trial window: was it measured at all, and is it whole?

    The order is the decision order.  Everything before the canary's own grading is a question about
    the instrument: these answer "did the window ask", and only ``canary-go`` answers "what did it say".
    The third value is whether the log can speak at all, which the report-side and paper groups need:
    grading a report against a window that holds no evidence turns "nobody watched" into a verdict.
    """
    clauses: list[dict] = []
    if not runs:
        clauses.append(check("traffic", None, "no dated transfer_metrics tick falls in this window",
                             "at least one tick: an empty window is no evidence, not a clean one"))
        return clauses, "inconclusive: the window holds no traffic at all", False
    if viewed["measured_runs"] == 0:
        clauses.append(check("measured", None,
                             f"{len(runs)} run(s), and none published an {canary.VIEW_KEY} block",
                             "≥ 1 run with the switch on: null is an absent measurement, not a zero"))
        return clauses, ("inconclusive: the mechanism never measured this window (flag off, or a "
                         "release without the tally)"), False
    if not viewed["usable"]:
        clauses.append(check("series", None, "; ".join(viewed["reasons"]),
                             "one unbroken, monotonic tick series per run_id"))
        return clauses, ("inconclusive: the tick series cannot be trusted, so no counter in it is a "
                         "witness"), False
    clauses.extend(_shape_clauses(viewed, cover, gaps, runs, thresholds, interval))
    if verdict.get("refused"):
        unknown = viewed["unknown_qualify_outcomes"] + viewed["unknown_raw_reasons"]
        if unknown or bad_lines:
            clauses.append(check("instrument-known", None,
                                 ("unknown reason names " + ", ".join(unknown)) if unknown
                                 else f"{bad_lines} unparseable line(s) in the log",
                                 "a release whose every booked name and every log line this protocol "
                                 "can read: an instrument that surprises the reader has not measured "
                                 "the window, it has only failed to describe itself"))
            return clauses, ("inconclusive: this release books names or lines the protocol cannot "
                             "count, so the window is unread rather than unclean"), True
        if viewed["classified"]:
            return clauses, "no-go: the canary refused the window — " + str(verdict["refused"]), True
        return clauses, ("inconclusive: the canary could not grade the window — "
                         + str(verdict["refused"])), True
    failing = [clause["name"] for clause in verdict["checks"] if clause["ok"] is False]
    ungraded = [clause["name"] for clause in verdict["checks"] if clause["ok"] is None]
    clauses.append(check("canary-go", False if failing else None if ungraded else True,
                         f"canary {verdict['verdict']}: failing "
                         + (", ".join(failing) or "none") + ", ungraded "
                         + (", ".join(ungraded) or "none"),
                         "every canary clause ok: a failed one is a result, an ungraded one is a "
                         "cross-check nobody asked for, and this protocol will not build a GO out of "
                         "questions that were not put"))
    broken = [clause["name"] for clause in clauses if clause["ok"] is False]
    if broken:
        return clauses, "no-go: " + ", ".join(broken) + " fell short of the protocol", True
    if failing:
        return clauses, "no-go: the canary graded the window and it failed", True
    if ungraded:
        return clauses, ("inconclusive: the canary left " + ", ".join(ungraded) + " ungraded"), True
    return clauses, "", True


def sid_clauses(facts: Optional[dict], report_bounds: tuple,
                spoke: bool) -> tuple[list[dict], str]:
    """Session coverage, denominators and device share, from the report the operator exported.

    The canary already grades ``session-coverage``; what it cannot grade is whether that coverage
    belongs to a cohort anyone could act on, because the canary reads one ``playback`` row while the
    gate that matters is per platform (``totals.platform_gate``) and per cohort
    (``totals.calibratable_cohorts``).  ROADMAP keeps those questions apart, and so does this.
    """
    if not spoke:
        return ([check("sid-graded", None, "not asked: the log window itself holds no evidence",
                       "a window that measured the view path, before any report is read against it")],
                "inconclusive: the report side was not asked, because the log side never answered")
    if facts is None:
        return ([check("report-present", None, "no --trial-report given",
                       "report_playback_measurement.py JSON for the trial window: session ids, "
                       "delivered events and denominators exist only in it")],
                "inconclusive: no report, so no session, denominator or device question was asked")
    clauses: list[dict] = []
    coverage_value = facts["coverage"]
    clauses.append(check("sid-coverage", coverage_value is not None
                         and coverage_value >= MIN_SESSION_ID_COVERAGE,
                         "session_id_coverage="
                         + (f"{coverage_value}" if coverage_value is not None else "absent"),
                         f"≥ {MIN_SESSION_ID_COVERAGE}: the view binds a session, and an id the report "
                         "cannot follow cannot be reconciled with a decision"))
    no_traffic = facts["events"] == 0
    clauses.append(check("report-traffic", facts["events"] is not None and facts["events"] > 0,
                         (f"{facts['events']} playback event(s) in the report window"
                          if facts["events"] is not None else "events absent"),
                         "> 0: without a viewer the window measured nobody"))
    clauses.append(check("report-complete", facts["truncated"] is False,
                         f"row_counts.truncated={facts['truncated']!r}",
                         "false: a bounded read is a floor and cannot clear a threshold"))
    gate = facts["platform_gate"]
    if gate is None:
        clauses.append(check("cohort-denominators", None,
                            "the report carries no totals.platform_gate",
                            f"≥ {MIN_DENOMINATED_SESSIONS} denominated viewer sessions per platform"))
    else:
        short = [f"{row.get('client_platform')}={row.get('denominated_viewer_sessions')}"
                 for row in gate if isinstance(row, dict) and row.get("at_least_min") is not True]
        clauses.append(check("cohort-denominators", bool(gate) and not short,
                             "all platforms at the gate" if gate and not short
                             else ("no platform rows at all" if not gate
                                   else f"under {MIN_DENOMINATED_SESSIONS}: " + ", ".join(short)),
                             "the report's own at_least_min per platform (ROADMAP „Teraz 1”)"))
    shares = [(float(row["largest_device_share"]), str(row.get("client_platform")))
              for row in facts["cohorts"] if _stated_number(row.get("largest_device_share"))]
    worst = max(shares, default=None)
    clauses.append(check("single-device", worst is not None
                         and worst[0] <= MAX_SINGLE_DEVICE_SHARE,
                         f"largest device share {worst[0]:.2f} on {worst[1]}" if worst
                         else "no cohort states largest_device_share",
                         f"≤ {MAX_SINGLE_DEVICE_SHARE}: one viewer is one device, not a cohort"))
    clauses.append(check("report-window-named", report_bounds != (None, None),
                         f"report window {report_bounds[0]!r}..{report_bounds[1]!r}",
                         "an explicit window in the report, so these counts belong to this trial"))
    if no_traffic:
        return clauses, "inconclusive: the window booked no viewer traffic"
    if any(clause["ok"] is False for clause in clauses):
        return clauses, "no-go: the session side of the window does not hold up"
    if any(clause["ok"] is None for clause in clauses):
        return clauses, "inconclusive: part of the session side was never stated"
    return clauses, ""


def _attribution_state(clauses: list[dict], trial_source: dict,
                       cohorts: Sequence[dict]) -> tuple[str, str]:
    """Grade the stall axes against the booked provider faults, and say what the window then means.

    Returns ``(state, faults_sentence)``; an empty state means the shape was readable and clean.  The
    three branches that pass are the three the released fields can actually distinguish — no waiting,
    waiting on the seek axis with a silent provider, waiting that co-occurs with provider faults.
    Everything else is he-seek66's ambiguous zone, and the protocol's answer there is "instrument it",
    not "guess it".
    """
    seek_ms = _cohort_sum(cohorts, "stalls", "seek_ms")
    delivery_ms = _cohort_sum(cohorts, "stalls", "delivery_ms")
    hidden_ms = _cohort_sum(cohorts, "stalls", "hidden_ms")
    faults = ", ".join(f"{name}={trial_source['faults'][name]:g}"
                       for name in sorted(trial_source["faults"])) or "none"
    axes = sum(1 for value in (seek_ms, delivery_ms, hidden_ms) if value is not None)
    if not axes:
        clauses.append(check("cause-attribution", None,
                             "the report states no stall axis (provider faults: " + faults + ")",
                             "stalls.seek_ms / delivery_ms / hidden_ms: the three axes he-seek66 §1 "
                             "forbids adding together, needed to tell a seek from a stall"))
        return "inconclusive: the client side of the window is unread", faults
    waiting = sum(value for value in (seek_ms, delivery_ms, hidden_ms) if value)
    if waiting == 0:
        clauses.append(check("cause-attribution", True,
                             f"no waiting booked on any axis; provider faults: {faults}",
                             "nothing to attribute: the window states its axes and they are zero"))
        return "", faults
    if not trial_source["faults"] and (seek_ms or 0) > 0 and not (delivery_ms or 0):
        clauses.append(check("cause-attribution", True,
                             f"seek_ms={seek_ms:.0f} with no booked provider fault ({faults})",
                             "a stall on the seek axis alone is a deep seek, which is the effect the "
                             "mechanism is supposed to buy and not a regression"))
        return "", faults
    if trial_source["faults"] and (delivery_ms or 0) > 0:
        clauses.append(check("cause-attribution", True,
                             f"delivery_ms={delivery_ms:.0f} alongside booked faults ({faults})",
                             "waiting that co-occurs with provider faults is source-attributable, which "
                             "is exactly why the faults had to be read instead of assumed"))
        return "", faults
    clauses.append(check("cause-attribution", None,
                         f"waiting on {axes} axis/axes with provider faults: {faults}",
                         "he-seek66 §1 names this the ambiguous zone: the same fields rise for a "
                         "deep seek and for a slow provider, so the protocol refuses to read it as "
                         "either and asks for the view71 fields instead"))
    return "inconclusive: an ambiguous stall shape, which view71 must instrument", faults


def _rebuffer_state(clauses: list[dict], faults: str, cohorts: Sequence[dict],
                    baseline_report: Optional[dict]) -> str:
    """Compare the trial's rebuffer rate with the frozen baseline's, or refuse to invent one."""
    trial_rate = rebuffer_rate_per_hour(cohorts)
    baseline_rate = rebuffer_rate_per_hour(baseline_report["cohorts"]) if baseline_report else None
    if trial_rate is None or baseline_rate is None:
        clauses.append(check("rebuffer-vs-baseline", None,
                             f"trial stalls/hour={trial_rate!r}, baseline stalls/hour={baseline_rate!r}",
                             "both windows stating rebuffer.stalls_per_hour: without the frozen number "
                             "the trial has a rate and no comparison"))
        return "inconclusive: no baseline rebuffer rate to compare against"
    worse = trial_rate > baseline_rate
    clauses.append(check("rebuffer-vs-baseline", not worse,
                         f"trial {trial_rate:.3f}/h against baseline {baseline_rate:.3f}/h "
                         f"(provider faults: {faults})",
                         "not worse than the frozen baseline: an increase with no provider fault is the "
                         "shape a view that costs the viewer bytes leaves behind"))
    if worse:
        return "no-go: rebuffering rose without a provider fault to explain it"
    return ""


def seek_clauses(baseline_source: Optional[dict], trial_source: Optional[dict],
                 baseline_report: Optional[dict], trial_report: Optional[dict],
                 spoke: bool) -> tuple[list[dict], str]:
    """Split "the seek was deep" from "the source was slow" from "the view cost bytes".

    ``he-seek66`` §1 is both the reason this clause exists and the reason it is cautious: no released
    field records an offset, ``post_cancel_bytes`` mixes seek with teardown, and ``first_data_ms_max``
    alone is ambiguous by construction.  A single request therefore cannot be classified, and this tool
    never claims it can.  What can be decided offline is the cohort question — did the window book any
    provider fault, and is the rebuffer rate worse than the frozen baseline — because those two together
    separate a deep seek (stall on the ``seek`` axis, no fault) from a degraded source (faults booked,
    stall co-occurring) from a view that cost the viewer bytes (no fault booked, rate up anyway).
    """
    clauses: list[dict] = []
    if not spoke:
        return clauses, "inconclusive: the provider side was not asked, because the log side never " \
                        "answered"
    if trial_source is None or not trial_source["ticks"]:
        return clauses, "inconclusive: no trial ticks to read the provider side from"
    if not trial_source["ticks_with_source"]:
        clauses.append(check("source-instrumented", None,
                             f"none of the {trial_source['ticks']} tick(s) published a source block",
                             "window-scoped source samples: without them every stall in the window is "
                             "unexplained"))
        return clauses, "inconclusive: the provider side of the window is unread"
    if trial_source["ticks_missing_source"]:
        clauses.append(check("source-instrumented", None,
                             f"{trial_source['ticks_missing_source']} of {trial_source['ticks']} "
                             "tick(s) published no source block",
                             "every tick: a partial read makes the sums a floor, and a floor cannot "
                             "prove that no provider fault happened"))
        return clauses, "inconclusive: only part of the window states its provider samples"
    clauses.append(check("source-instrumented", True,
                         f"{trial_source['ticks_with_source']} tick(s) with source samples, "
                         f"reads={trial_source['reads']:.0f}", "a stated sample on every tick"))
    clauses.append(_source_baseline_clause(baseline_source))
    if trial_report is None:
        clauses.append(check("cause-attribution", None, "no --trial-report given",
                             "the stall axes live in the report, not in the tick lines"))
        return clauses, "inconclusive: no client-side stall axes to attribute"
    cohorts = trial_report["cohorts"]
    state, faults = _attribution_state(clauses, trial_source, cohorts)
    if state:
        return clauses, state
    state = _rebuffer_state(clauses, faults, cohorts, baseline_report)
    if state:
        return clauses, state
    if any(clause["ok"] is None for clause in clauses):
        return clauses, "inconclusive: the provider side of the window is only partly readable"
    return clauses, ""


def _source_baseline_clause(baseline_source: Optional[dict]) -> dict:
    """Whether the frozen hour carries the same provider instrument as the trial."""
    if baseline_source is None or baseline_source["ticks_missing_source"]:
        return check("source-baseline", None,
                     "no source samples in the baseline window" if baseline_source is None
                     else f"{baseline_source['ticks_missing_source']} baseline tick(s) without a "
                     "source block",
                     "the same instrument on both sides: without it 'no fault' is a guess rather than "
                     "a comparison")
    return check("source-baseline", True,
                 f"baseline reads={baseline_source['reads']:.0f}, "
                 f"faults={baseline_source['faults'] or 'none'}",
                 "a baseline provider read to compare against")


def safety_clauses(viewed: dict) -> tuple[list[dict], str]:
    """Every safety-named booking, by name.  Non-zero is a rollback, not a discussion.

    Unknown reason names are not graded here: an instrument this protocol does not own makes the window
    unread rather than unclean, and ``trial_clauses`` reports that once as ``instrument-known``.
    """
    if not viewed["runs"] or not viewed["usable"]:
        return ([check("safety", None,
                       "not graded: no trustworthy tick in this window to book a name",
                       "a readable window: zero bookings in an unreadable one is silence, not "
                       "cleanliness")],
                "inconclusive: the safety question was never answered for this window")
    raw = viewed["raw"]
    booked = {name: raw[name] for name in canary.SAFETY_REASONS if raw.get(name)}
    unjudged = {name: raw[name] for name in canary.UNJUDGED_REASONS if raw.get(name)}
    clauses = [check("safety", not booked,
                     ", ".join(f"{name}={count}" for name, count in sorted(booked.items()))
                     or "no safety name booked in the window",
                     "zero: these names mean the mechanism reached for something it must not, and the "
                     "viewer still got the stored file")]
    clauses.append(check("unjudged", not unjudged,
                         ", ".join(f"{name}={count}" for name, count in sorted(unjudged.items()))
                         or "every qualified read was judged",
                         "zero: a deployment that refused to judge files measured a misconfiguration"))
    if booked:
        return clauses, "no-go: safety-named bookings — stop, roll back, write the alarm file"
    if unjudged:
        return clauses, "no-go: the deployment refused to judge qualified reads"
    return clauses, ""


def qualification_clauses(viewed: dict) -> tuple[list[dict], str]:
    """The view's own arithmetic, restated so the verdict names it even when the canary refused."""
    if not viewed["runs"] or viewed["measured_runs"] == 0 or not viewed["usable"]:
        return ([check("qualified", None,
                       "not graded: this window published no trustworthy measurement",
                       "≥ 1 classified read that qualified and ≥ 1 byte served under a view")],
                "inconclusive: the qualification question was never answered for this window")
    clauses = [check("qualified", viewed["classified"] > 0 and viewed["qualified"] > 0,
                     f"classified={viewed['classified']}, qualifies={viewed['qualified']}, "
                     f"probe={viewed['probes']}",
                     "≥ 1 classified read and ≥ 1 qualified read: a gate that never opened proves the "
                     "gate, not the view"),
               check("served", viewed["viewed"] > 0,
                     f"viewed={viewed['viewed']} of qualifies={viewed['qualified']} "
                     f"(stayed stored={viewed['stayed_stored']}, unserved={viewed['unserved']})",
                     "> 0: a decision that never served a byte is not a served view")]
    if any(clause["ok"] is False for clause in clauses):
        return clauses, "no-go: nothing qualified or nothing was served"
    return clauses, ""


# --------------------------------------------------------------------------- verdict

def combine(states: Sequence[str], clauses: Sequence[dict]) -> str:
    """NO-GO beats INCONCLUSIVE beats GO.

    A window that failed one clause and is missing another is a failure: saying so keeps the rollback
    path in front of the operator instead of burying it under "come back later".  An ungraded clause
    does not decide anything by itself — the group that wrote it reports the answer as a state, and a
    question the protocol genuinely cannot ask here (``n/a`` for a window with no restart, say) must not
    block a GO, exactly as in the canary.  So ``None`` turns the verdict only through ``states``.
    """
    if any(state.startswith("no-go") for state in states) or any(clause["ok"] is False
                                                                for clause in clauses):
        return "NO-GO"
    if any(state.startswith("inconclusive") for state in states):
        return "INCONCLUSIVE"
    return "GO"


def calibration_answer(facts: Optional[dict]) -> dict:
    """ROADMAP's other two questions, answered apart from the view verdict and never as a licence."""
    if facts is None:
        return {"licensed": None, "why": "no report: neither the platform gate nor the cohort shape "
                                         "is readable"}
    gate = facts["platform_gate"]
    if gate is None:
        return {"licensed": None, "why": "totals.platform_gate absent from the report"}
    passing = [row for row in gate if isinstance(row, dict)
               and row.get("at_least_min") is True
               and row.get("single_duration_definition") is True
               and row.get("single_denominator_basis") is True
               and row.get("single_device_risk") is False
               and str(row.get("client_platform")) not in ("", "unknown")
               and str(row.get("client_version")) not in ("", "unknown")]
    return {"licensed": bool(passing),
            "platforms_at_gate": [row.get("client_platform") for row in passing],
            "why": ("cohorts at the platform gate with one duration definition, one denominator basis "
                    "and no single-device risk" if passing else
                    "no cohort qualifies: „Teraz 1” stays open, so buffer calibration remains "
                    "forbidden whatever this verdict says"),
            "calibratable_cohorts": facts["calibratable"]}


def _baseline(args: argparse.Namespace) -> tuple[list, Optional[float], Optional[float], dict]:
    """The frozen baseline's ticks, bounds and parse stats, read from its own log."""
    records, stats = canary.iter_metric_lines(args.baseline_log)
    since = canary.parse_instant(args.baseline_since, "baseline-since")
    until = canary.parse_instant(args.baseline_until, "baseline-until")
    if since is not None and until is not None and since > until:
        raise UsageError("--baseline-since is after --baseline-until")
    return records, since, until, stats


def build_protocol_verdict(args: argparse.Namespace, thresholds: dict) -> dict:
    trial_records, trial_stats = canary.iter_metric_lines(args.trial_log)
    since = canary.parse_instant(args.trial_since, "trial-since")
    until = canary.parse_instant(args.trial_until, "trial-until")
    if since is not None and until is not None and since > until:
        raise UsageError("--trial-since is after --trial-until")
    trial_report = canary.read_report(args.trial_report) if args.trial_report else None
    baseline_report = canary.read_report(args.baseline_report) if args.baseline_report else None
    declared = (_read_json_object(args.declaration, "declaration")
                if args.declaration else None)

    viewed = canary.tally(canary.fold_runs(trial_records, since, until))
    verdict = canary.build_verdict(viewed, thresholds, trial_report, window=(since, until),
                                   bad_lines=int(trial_stats.get("bad_lines") or 0))
    ticks = dated_ticks(trial_records, since, until)
    bounds = restart_bounds(ticks["runs"])
    period = median_tick_period(trial_records)
    cover = coverage(covered_spans(ticks["runs"], period))
    gaps = tick_gaps(ticks["runs"], period)
    restarts = restart_instants(bounds)
    trial_source = source_fold(trial_records, since, until)
    trial_end = until if until is not None else (bounds[-1]["last_tick"] if bounds else None)

    baseline = None
    if args.baseline_log:
        baseline_records, baseline_since, baseline_until, baseline_stats = _baseline(args)
        baseline = read_baseline(baseline_records, baseline_since, baseline_until, thresholds,
                                 baseline_report, baseline_stats)

    trial_facts = report_facts(trial_report)
    clauses: list[dict] = []
    states: list[str] = []
    log_clauses, log_state, spoke = trial_clauses(
        viewed, verdict, cover, gaps, ticks["runs"], thresholds,
        (until - since) if since is not None and until is not None else None,
        int(trial_stats.get("bad_lines") or 0))
    for group in (
        baseline_clauses(baseline, since),
        (log_clauses, log_state),
        qualification_clauses(viewed),
        sid_clauses(trial_facts, canary._report_bounds(trial_report) if trial_report
                    else (None, None), spoke),
        seek_clauses(None if baseline is None else baseline["source"], trial_source,
                     None if baseline is None else baseline["report"], trial_facts, spoke),
        safety_clauses(viewed),
        declaration_clauses(declared, trial_end, spoke),
    ):
        clauses.extend(group[0])
        states.append(group[1])

    bindings = None
    if args.binding_ledger_before and args.binding_ledger_after:
        bindings = binding_survives_restart(read_ledger(args.binding_ledger_before),
                                           read_ledger(args.binding_ledger_after),
                                           restarts["instants"][0] if restarts["instants"] else None)
    if bindings is not None or bounds:
        clauses.append(_binding_clause(bindings, bounds, restarts))
        if len(bounds) > 1:
            if bindings is None:
                states.append("inconclusive: a restart fell in the window and no ledger snapshots were "
                              "given, so nothing shows a binding surviving it")
            elif bindings["verdict"] is False:
                states.append("no-go: " + bindings["detail"])
            elif bindings["verdict"] is None:
                states.append("inconclusive: a restart fell in the window and the ledger snapshots do "
                              "not prove what survived it")
    return {
        "verdict": combine(states, clauses),
        "ok": False,
        "states": [state for state in states if state],
        "clauses": clauses,
        "window": {"trial_since": since, "trial_until": until,
                   "covered_seconds": cover["covered_seconds"],
                   "largest_gap_seconds": cover["largest_gap_seconds"],
                   "runs": bounds, "restart_instants": restarts["instants"],
                   "restart_series_overlap": restarts["unorderable"],
                   "tick_breaks": gaps["breaks"],
                   "median_tick_period_seconds": gaps["expected_period_seconds"]},
        "trial": {"classified": viewed["classified"], "qualified": viewed["qualified"],
                  "viewed": viewed["viewed"], "stayed_stored": viewed["stayed_stored"],
                  "unserved": viewed["unserved"], "probes": viewed["probes"],
                  "registry_max": viewed["gauges"],
                  "source": {"sums": trial_source["sums"], "maxima": trial_source["maxima"],
                             "minima": trial_source["minima"], "faults": trial_source["faults"],
                             "states": trial_source["states"],
                             "ticks_with_source": trial_source["ticks_with_source"],
                             "ticks_missing_source": trial_source["ticks_missing_source"],
                             "unstated": trial_source["unstated"]}},
        "baseline": None if baseline is None else {
            "kinds": baseline["kinds"],
            "measured_runs": baseline["viewed"]["measured_runs"],
            "canary_verdict": baseline["canary"].get("verdict"),
            "canary_refused": baseline["canary"].get("refused"),
            "source_ticks": baseline["source"]["ticks_with_source"],
            "rebuffer_rate_per_hour": rebuffer_rate_per_hour(baseline["report"]["cohorts"])
            if baseline["report"] else None},
        "canary": {"verdict": verdict.get("verdict"), "refused": verdict.get("refused"),
                   "checks": verdict["checks"], "tally": verdict.get("tally"),
                   "not_proven_by_log": verdict["not_proven_by_log"]},
        "bindings": bindings,
        "calibration": calibration_answer(trial_facts),
        "thresholds": thresholds,
        "evidence": {"inputs": digest_inputs(_named_inputs(args)),
                     "trial_lines": trial_stats.get("lines"),
                     "trial_bad_lines": trial_stats.get("bad_lines")},
        "not_proven_by_protocol": list(NOT_PROVEN_BY_PROTOCOL),
    }


def _binding_clause(bindings: Optional[dict], bounds: Sequence[dict], restarts: dict) -> dict:
    """Durability across a restart, or the reason the window cannot claim it.

    With a single process there is nothing to prove and the clause says so as ``n/a`` rather than
    padding the verdict with a free pass; with two or more it is the load-bearing clause of the whole
    protocol, because the switch's own failure mode is a session that restarts into the other
    representation.
    """
    if not bounds:
        return check("binding-across-restart", None, "no ticks in the window",
                     "a window to read at all")
    if len(bounds) == 1:
        return check("binding-across-restart", None,
                     f"one process ({bounds[0]['run_id']}) covered the whole window",
                     "not applicable here: no restart fell inside the window, so the window cannot "
                     "say anything about restarts either way")
    if restarts["unorderable"]:
        return check("binding-across-restart", None,
                     f"{len(bounds)} run_id(s) whose tick series overlap, so no restart instant can be "
                     "named", "one process per log: interleaved run_ids mean the restart time is "
                     "invented, and an invented instant cannot be what durability is checked against")
    if bindings is None:
        return check("binding-across-restart", None,
                     f"{len(bounds) - 1} restart(s) observed, no ledger snapshots given",
                     "--binding-ledger-before/--binding-ledger-after: durability across a restart is "
                     "not readable from a log (the canary lists it under NOT_PROVEN_BY_LOG)")
    return check("binding-across-restart", bindings["verdict"], bindings["detail"],
                 "the same representation on both snapshots for a binding still alive after the "
                 "restart instant")


def _named_inputs(args: argparse.Namespace) -> list[str]:
    paths = list(args.trial_log or []) + list(args.baseline_log or [])
    for name in ("trial_report", "baseline_report", "declaration", "binding_ledger_before",
                 "binding_ledger_after"):
        value = getattr(args, name)
        if value:
            paths.append(value)
    return paths


# --------------------------------------------------------------------------- rendering

def print_verdict(result: dict) -> None:
    print("MP4 View measurement protocol (offline: logs, reports, ledger snapshots, attestation)")
    print(f"  verdict: {result['verdict']}")
    for state in result["states"]:
        print(f"  state: {state}")
    for clause in result["clauses"]:
        mark = {True: "ok  ", False: "FAIL", None: "???? "}[clause["ok"]]
        print(f"  [{mark}] {clause['name']}: {clause['observed']} (required: {clause['required']})")
    canary_verdict = result["canary"]
    print("  canary: " + str(canary_verdict["verdict"])
          + (f" — refused: {canary_verdict['refused']}" if canary_verdict.get("refused") else ""))
    window = result["window"]
    instants = ", ".join(f"{value:.0f}" for value in window["restart_instants"]) or "none named"
    print(f"  window: {window['covered_seconds']}s covered, largest gap "
          f"{window['largest_gap_seconds']}s, {len(window['runs'])} run(s), restart instants: "
          f"{instants}")
    calibration = result["calibration"]
    print(f"  buffer calibration (ROADMAP „Teraz 1”): licensed={calibration['licensed']} — "
          f"{calibration['why']}")
    print("  this protocol still cannot show:")
    for line in result["not_proven_by_protocol"]:
        print(f"    - {line}")


# --------------------------------------------------------------------------- demo fixtures

#: 2026-12-29T16:00:00Z: a fixed instant, because a fixture whose own window drifts with the calendar
#: stops being a test of the six-hour clause.
DEMO_BASE = 1_767_052_800.0
DEMO_PERIOD = 900.0
DEMO_VIEW = "1f2e3d4c5b6a7980"


def _demo_source(reads: float) -> dict:
    """A provider window with nothing wrong in it: reads booked, no silence, no retry, no floodwait."""
    return {"reads": reads, "state": "active" if reads else "no_provider_read",
            "active_s": reads * 12.0, "first_data_reads": 1 if reads else 0,
            "first_data_ms_avg": 120 if reads else None, "first_data_ms_max": 400 if reads else None,
            "silence_episodes": 0, "silence_s_max": 0.0, "silence_aborted": 0,
            "provider_bps": 6_350_000 if reads else None,
            "provider_chunk_bps_min": 5_100_000 if reads else None,
            "disconnects": 0, "cancelled": 0, "retries": 0, "resumes": 0,
            "retry_exhausted": 0, "floodwait_s": 0.0}


def _demo_tick(at: float, run_id: str, seq: int, view: object, source: dict) -> dict:
    return {"run_id": run_id, "seq": seq, "logged_at": at, "uptime_s": abs(at - DEMO_BASE),
            "window_s": DEMO_PERIOD, "source": {"playback": source}, "mp4_view": view}


def _demo_block(qualify: dict, raw: dict) -> dict:
    return {"qualify": qualify, "raw": raw,
            "registry": {"retained_bytes": 12 * 1024 * 1024, "file_views": 2, "pins": 27,
                         "states": {"layout": 2, "pending": 0, "none": 1}}}


def _demo_line(record: dict) -> str:
    return f"resolver[1]: {canary.LOG_MARKER.strip()} {json.dumps(record)}\n"


def _demo_report(start: float, end: float, *, seek_ms: float, stalls_per_hour: float) -> dict:
    """A report shaped like the released producer's, carrying only the fields this tool grades."""
    return {
        "shape": "playback-measurement/3",
        "window": {"start": f"{start:.0f}", "end": f"{end:.0f}"},
        "row_counts": {"truncated": False},
        "totals": {
            "platform_gate": [{"client_platform": "tv", "client_version": "0.1.134-tv",
                               "denominated_viewer_sessions": MIN_DENOMINATED_SESSIONS,
                               "at_least_min": True, "single_device_risk": False,
                               "single_duration_definition": True,
                               "single_denominator_basis": True}],
            "calibratable_cohorts": ["tv/0.1.134-tv"]},
        canary.REPORT_SECTION: {"kinds": {"playback": {
            "events": 40, "overload_requests": 0, "cancelled_requests": 0,
            "session_id_coverage": 0.95}}},
        "cohorts": [{"client_platform": "tv", "client_version": "0.1.134-tv",
                     "largest_device_share": 0.3,
                     "stalls": {"seek_ms": seek_ms, "delivery_ms": 0.0, "hidden_ms": 0.0},
                     "rebuffer": {"count": 0, "duration_ms": 0,
                                  "stalls_per_hour": stalls_per_hour}}],
    }


def demo_files(directory: Path) -> dict:
    """A whole protocol case in one directory, and the argument set that grades it as GO.

    Two sequential processes cover the trial: four ticks of the first, twenty-two of the second, so the
    measured coverage reaches ``MIN_TRIAL_SECONDS`` and one restart has to be explained.  The hour
    before it is all-null ticks: the frozen baseline the procedure demands.  Every rule is exercised by
    a number rather than by a comment, so a regression in any clause changes this fixture's verdict.
    """
    baseline_ticks = [_demo_tick(DEMO_BASE - (5 - index) * DEMO_PERIOD, "run-0", 1 + index, None,
                                 _demo_source(3.0)) for index in range(5)]
    trial_ticks = [_demo_tick(DEMO_BASE + index * DEMO_PERIOD, "run-1", 1 + index,
                              _demo_block({"qualifies": 2 + 2 * index, "probe": 1},
                                          {"pinned-identity": 1 + index, "probe": 1}),
                              _demo_source(9.0 + index)) for index in range(0, 4)]
    trial_ticks += [_demo_tick(DEMO_BASE + 4 * DEMO_PERIOD, "run-2", 1,
                               _demo_block({"qualifies": 2}, {}), _demo_source(5.0))]
    trial_ticks += [_demo_tick(DEMO_BASE + (4 + index) * DEMO_PERIOD, "run-2", 1 + index,
                               _demo_block({"qualifies": 2 + index, "probe": 1},
                                           {"pinned-identity": index, "probe": 1}),
                               _demo_source(4.0 + index)) for index in range(1, 22)]
    trial_end = DEMO_BASE + 25 * DEMO_PERIOD
    files = {"baseline.log": [_demo_line(tick) for tick in baseline_ticks],
             "trial.log": [_demo_line(tick) for tick in trial_ticks]}
    for name, lines in files.items():
        (directory / name).write_text("".join(lines), encoding="utf-8")
    payloads = {
        "baseline-report.json": _demo_report(DEMO_BASE - 4 * DEMO_PERIOD, DEMO_BASE,
                                             seek_ms=0.0, stalls_per_hour=0.0),
        "trial-report.json": _demo_report(DEMO_BASE, trial_end, seek_ms=4200.0,
                                          stalls_per_hour=0.0),
        "bindings-before.json": {"v": 1, "scopes": {"c" * 32: {"d" * 32: [DEMO_VIEW,
                                                                          trial_end + 7 * 3600.0]}}},
        "bindings-after.json": {"v": 1, "scopes": {"c" * 32: {"d" * 32: [DEMO_VIEW,
                                                                         trial_end + 8 * 3600.0]}}},
        "declaration.json": {"release": "0.8.43", "changed_factor": CHANGED_FACTOR,
                             "deadline_utc": f"{trial_end + 3600.0:.0f}", "abort_owner": "operator",
                             "flag_route": "compose", "binding_path_durable": True,
                             "rollback_practiced": True, "seek_performed": True,
                             "single_film": True},
    }
    for name, payload in payloads.items():
        (directory / name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return {"baseline_log": [str(directory / "baseline.log")],
            "trial_log": [str(directory / "trial.log")],
            "baseline_since": f"{DEMO_BASE - 5 * DEMO_PERIOD:.0f}",
            "baseline_until": f"{DEMO_BASE - DEMO_PERIOD:.0f}",
            "trial_since": f"{DEMO_BASE:.0f}", "trial_until": f"{trial_end:.0f}",
            "baseline_report": str(directory / "baseline-report.json"),
            "trial_report": str(directory / "trial-report.json"),
            "binding_ledger_before": str(directory / "bindings-before.json"),
            "binding_ledger_after": str(directory / "bindings-after.json"),
            "declaration": str(directory / "declaration.json")}


# --------------------------------------------------------------------------- CLI

class _Parser(argparse.ArgumentParser):
    """Argument errors are unusable input (3), never the tool's own NO-GO code (2)."""

    def error(self, message: str) -> None:  # pragma: no cover - argparse's own path
        self.print_usage(sys.stderr)
        self.exit(EXIT_UNUSABLE, f"{self.prog}: error: {message}\n")


def build_parser() -> _Parser:
    parser = _Parser(
        prog="mp4_view_measure_protocol.py",
        description="GO / NO-GO / INCONCLUSIVE for the P0 MP4 View measurement window, from files "
                    "only.")
    parser.add_argument("--trial-log", action="append", dest="trial_log", metavar="FILE",
                        help="resolver log with transfer_metrics lines during the trial (repeatable)")
    parser.add_argument("--trial-since", help="trial start (epoch seconds or ISO 8601, UTC)")
    parser.add_argument("--trial-until", help="trial end (epoch seconds or ISO 8601, UTC)")
    parser.add_argument("--trial-report", metavar="FILE",
                        help="report_playback_measurement.py JSON for the trial window")
    parser.add_argument("--baseline-log", action="append", dest="baseline_log", metavar="FILE",
                        help="resolver log from the frozen hour before the trial (repeatable)")
    parser.add_argument("--baseline-since", help="baseline start")
    parser.add_argument("--baseline-until", help="baseline end")
    parser.add_argument("--baseline-report", metavar="FILE",
                        help="report_playback_measurement.py JSON for the baseline window")
    parser.add_argument("--declaration", metavar="FILE",
                        help="operator attestation JSON (" + ", ".join(DECLARATION_FIELDS) + ")")
    parser.add_argument("--binding-ledger-before", metavar="FILE",
                        help="copy of MP4_VIEW_BINDING_PATH taken before the observed restart")
    parser.add_argument("--binding-ledger-after", metavar="FILE",
                        help="copy of MP4_VIEW_BINDING_PATH taken after the observed restart")
    parser.add_argument("--max-file-views", type=int, default=None,
                        help="MP4_VIEW_MAX_FILES as deployed; the canary's own ceiling is the weak "
                             "question")
    parser.add_argument("--max-pins", type=int, default=None,
                        help="MP4_VIEW_MAX_PINS as deployed")
    parser.add_argument("--max-retained-bytes", type=int, default=canary.MAX_RETAINED_BYTES,
                        help=f"retained-bytes ceiling (default {canary.MAX_RETAINED_BYTES}, the code's "
                             "own constant)")
    parser.add_argument("--max-pressure-share", type=float, default=0.25,
                        help="largest share of qualified reads that may decline for capacity")
    parser.add_argument("--min-qualified", type=int, default=1,
                        help="reads that must have qualified (default 1)")
    parser.add_argument("--min-window-seconds", type=float, default=MIN_TRIAL_SECONDS,
                        help=f"trial span floor (default {MIN_TRIAL_SECONDS:.0f}s)")
    parser.add_argument("--max-restarts", type=int, default=1,
                        help="restarts the window may span (default 1; every one of them makes the "
                             "ledger snapshots mandatory)")
    parser.add_argument("--json", dest="json_out", metavar="FILE",
                        help="write the protocol verdict as JSON (atomic; nothing else is written)")
    parser.add_argument("--demo", action="store_true",
                        help="grade a synthetic case built in a temporary directory, then remove it")
    return parser


def thresholds_for(args: argparse.Namespace) -> dict:
    """The canary's thresholds, so a ceiling is configured in exactly one place."""
    thresholds = canary.parse_thresholds(argparse.Namespace(
        max_retained_bytes=args.max_retained_bytes,
        max_file_views=canary.MAX_FILE_VIEWS if args.max_file_views is None else args.max_file_views,
        max_pins=canary.MAX_PINS if args.max_pins is None else args.max_pins,
        max_pressure_share=args.max_pressure_share,
        min_qualified=args.min_qualified,
        min_window_seconds=args.min_window_seconds))
    if args.max_restarts < 0:
        raise UsageError("--max-restarts must be a non-negative number")
    if args.min_window_seconds < MIN_TRIAL_SECONDS:
        raise UsageError(f"--min-window-seconds below {MIN_TRIAL_SECONDS:.0f} is a change of "
                         "criterion, not a detail: ask the ROADMAP, not this tool")
    thresholds["max_restarts"] = args.max_restarts
    if args.max_file_views is None or args.max_pins is None:
        print("  note: --max-file-views/--max-pins not given, so the ceiling clauses ask the weak "
              "question (the registry's own maxima, not the deployed budget)")
    return thresholds


def _write_json(path: str, verdict: dict) -> None:
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(verdict, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)
    print(f"  written: {target}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    holder = None
    try:
        if args.demo:
            holder = TemporaryDirectory(prefix="mp4view-protocol-")
            for name, value in demo_files(Path(holder.name)).items():
                setattr(args, name, value)  # the fixture dies with the holder, so --json is the only way to keep it
        elif not args.trial_log:
            raise UsageError("no --trial-log given (try --demo for a self-check of these rules)")
        result = build_protocol_verdict(args, thresholds_for(args))
    except UsageError as exc:
        print(f"mp4_view_measure_protocol: {exc}", file=sys.stderr)
        return EXIT_UNUSABLE
    finally:
        if holder is not None:
            holder.cleanup()
    result["ok"] = result["verdict"] == "GO"
    print_verdict(result)
    if args.json_out:
        _write_json(args.json_out, result)
    return {"GO": EXIT_GO, "NO-GO": EXIT_NOGO, "INCONCLUSIVE": EXIT_INCONCLUSIVE}[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
