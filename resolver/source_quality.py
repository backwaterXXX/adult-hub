"""Telegram provider quality as the admin Usage panel sees it (TGBRIDGE2812).

The periodic ``transfer_metrics`` line carries the TGMON2812 ``source`` section, but
nothing on the operator's side read it: the Usage panel answers from
``GET /usage/summary`` alone, and the stall attribution built on top of it can only
name a ``server`` or a ``client`` cause once provider-side evidence exists at all.
This module is that missing read path — one bounded, identifier-free block inside
the existing summary, from counters that already exist, at zero query cost.

What the block deliberately is not:

* not a range aggregate — these numbers never span the panel's ``days`` window, so
  they are shipped with their own age (``window_age_s``, ``windows_closed``) instead
  of inheriting ``days`` from the request;
* not per session — a class total cannot be pushed back onto one viewer, so the
  classifier keeps ``per_session_transfer`` as ``not_collected`` and must not read
  this block as session evidence;
* not a verdict — silence, aborts, retries and flood waits are reported with the
  denominator they belong to. An empty window is "not measured": the fields stay
  null (the ``SourceQuality`` rule) and nothing here degrades into a zero, a
  threshold breach, or an alarm, because a quiet resolver is normal operation.
"""

from __future__ import annotations

from typing import Dict, Optional

# The panel must still answer when the measurement layer cannot be imported (a
# trimmed image, an import-time failure): same shape, ``ok`` False, no numbers.
try:
    from resolver.transfer_metrics import (
        get_transfer_metrics,
        transfer_log_enabled,
        transfer_log_interval_seconds,
    )

    _IMPORT_ERROR: Optional[str] = None
except Exception as exc:
    _IMPORT_ERROR = type(exc).__name__

    def get_transfer_metrics():
        raise RuntimeError("transfer metrics unavailable")

    def transfer_log_enabled() -> bool:
        return False

    def transfer_log_interval_seconds() -> float:
        return 0.0


# Stable ids: the panel renders them, so they are a contract rather than prose.
_COVERAGE = {
    "classes_summed": False,
    "spans_requested_range": False,
    "per_session_transfer": "not_collected",
    "cross_process_merge": "not_collected",
}

# Keys a reader must not mistake for a rate: they are null exactly when nothing was
# sampled, and the panel renders null as "no data", never as 0.
_UNMEASURED_KEYS = ("provider_bps", "provider_chunk_bps_min", "first_data_ms_avg")


def _class_view(record: Dict[str, object]) -> Dict[str, object]:
    """One traffic class, ready to render: state, samples, and nothing invented."""
    # ``state`` only answers "was a provider read open here". Coverage is a
    # separate question: a read that never produced a byte is open but unmeasured,
    # and saying "sampled" about it would let the panel claim evidence it lacks.
    unmeasured = [key for key in _UNMEASURED_KEYS if record.get(key) is None]
    view = dict(record)
    view["sampled"] = record.get("state") == "active" and len(unmeasured) < len(
        _UNMEASURED_KEYS
    )
    # A class with no sample has silence figures of 0 by construction. Those zeros
    # are arithmetic, not evidence, so say so where a human (or the classifier)
    # would otherwise read "no stalls happened".
    view["unmeasured"] = unmeasured
    return view


def telegram_source_summary() -> dict:
    """Bounded Usage block: provider samples per traffic class, with their provenance.

    Reads process-local counters under the metrics lock — no SQL, no new endpoint,
    no allocation that grows with traffic — and never closes a window, so the
    periodic log keeps its own boundaries.
    """
    if _IMPORT_ERROR is not None:
        return _unavailable("metrics_unimportable")
    try:
        state = get_transfer_metrics().source_state()
    except Exception:
        return _unavailable("metrics_unreadable")
    window = state["window"]
    since_start = state["since_start"]
    classes = {
        cls: {
            "window": _class_view(window[cls]),
            "since_start": _class_view(since_start[cls]),
        }
        for cls in window
    }
    # "Quiet since the last record" and "the logger never ran" are different
    # statements; only the first lets a consumer treat the window as a window.
    basis = "since_last_record" if state["windows_closed"] else "since_process_start"
    return {
        "ok": True,
        "reason": None,
        "scope": "process_local",
        "run_id": state["run_id"],
        "uptime_s": state["uptime_s"],
        "window_age_s": state["window_age_s"],
        "window_basis": basis,
        "windows_closed": state["windows_closed"],
        "periodic_log": {
            "enabled": transfer_log_enabled(),
            "interval_s": transfer_log_interval_seconds(),
        },
        "classes": classes,
        # Any sample anywhere: false means "this process has not waited on the
        # provider yet", which is a coverage statement, not a healthy one.
        "sampled": any(node["since_start"]["sampled"] for node in classes.values()),
        "coverage": dict(_COVERAGE),
    }


def _unavailable(reason: str) -> dict:
    """Same keys, no numbers — the panel shows "no data", never 0 or a fault."""
    return {
        "ok": False,
        "reason": reason,
        "scope": "process_local",
        "run_id": None,
        "uptime_s": None,
        "window_age_s": None,
        "window_basis": None,
        "windows_closed": None,
        "periodic_log": None,
        "classes": {},
        "sampled": False,
        "coverage": dict(_COVERAGE),
    }
