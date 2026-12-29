"""Configurable supply of face-analysis work, paced by the existing governor.

The measured bottleneck of the face pipeline is not the worker: one worker at the
observed cost per film fits well over a thousand films in a day, and the container was
busy about four percent of the time. What limits results is how many films the schedule
*offers* per run - the standing batch - and the playback gate, which stops claims
outright while a viewer is watching. So this module changes only the supply: how many
films one run asks for.

It deliberately keeps its hands off every limit that protects anything:

* the daily Telegram byte budget, the bytes-per-second ceiling and the per-film byte
  budget are read, never raised; a bigger batch that the remaining budget cannot pay for
  is not offered;
* the playback gate in ``resolver/phash_worker.py`` and ``common/transfer_priority`` is
  untouched - this module only ever offers films for a queue that a gated worker may
  still refuse;
* ``AdaptiveResourceGovernor`` does the throttling and the gradual resume. Its level, its
  telemetry labels and its ``batch_size`` ladder are the inputs and the final scaling
  here; nothing in this module re-implements a threshold;
* a group the governor has deferred holds the base batch too, read from the snapshot's
  ``deferred_groups`` - ``should_defer`` is never called here, because spending its one
  "try anyway" claim belongs to the worker, not to a supply decision;
* the disk floor applies on both branches. With the profile off the caller still gets
  exactly its own configured batch - *unless* the floor holds, which refuses the whole
  pass: the floor is a limit that protects the filesystem, not part of a profile an
  operator can switch off by accident.

Every unknown is treated as hostile: an unavailable governor, an unreadable state file,
a queue that cannot be counted, or a per-film cost never measured all return the batch to
the standing base - the whole climb is given back, not merely stopped where it stood - and
nothing is guessed upward in their absence. The profile is off by default, so the
system behaves exactly as it did before and one switch returns it to that state.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)

# The standing batch, and the ceiling this profile may never propose above.
BASE_BATCH_DEFAULT = 20
MAX_BATCH_CEILING = 100
MIN_BATCH = 1

# A governor level above zero already means the container is loaded or a viewer may be
# watching; the batch must not grow into that, and the governor's own ladder still
# shrinks whatever is handed to it.
IDLE_GOVERNOR_LEVEL = 0
MAX_RAMP_INDEX = MAX_BATCH_CEILING
STATE_VERSION = 1
UNKNOWN_CGROUP_SOURCE = "unavailable"
KNOWN_TELEMETRY = "lease-approximate"
# A batch refused by the disk floor rather than by the profile. Named on both branches:
# the floor holds with the profile off as well, and a zero with no reason reads as a
# ramp that simply had nothing to offer.
DISK_FLOOR_REASON = "disk_floor"


@dataclass(frozen=True)
class PaceSettings:
    """Operator-chosen shape of the profile. Every field is clamped on load."""

    enabled: bool = False
    base_batch: int = BASE_BATCH_DEFAULT
    max_batch: int = MAX_BATCH_CEILING
    step: int = BASE_BATCH_DEFAULT
    raise_after_seconds: float = 900.0
    budget_headroom: float = 0.10
    queue_backlog_limit: int = 300
    state_path: str = "/data/cache/face-pace-state.json"

    @classmethod
    def from_sync(cls, sync: Any) -> "PaceSettings":
        """Read the ``sync`` section, falling back to the defaults it does not carry."""
        return cls(
            enabled=bool(getattr(sync, "face_pace_enabled", False)),
            base_batch=int(getattr(sync, "face_pace_base_batch", BASE_BATCH_DEFAULT)),
            max_batch=int(getattr(sync, "face_pace_max_batch", MAX_BATCH_CEILING)),
            step=int(getattr(sync, "face_pace_step", BASE_BATCH_DEFAULT)),
            raise_after_seconds=float(getattr(sync, "face_pace_raise_after_seconds", 900.0)),
            budget_headroom=float(getattr(sync, "face_pace_budget_headroom", 0.10)),
            queue_backlog_limit=int(getattr(sync, "face_pace_queue_backlog_limit", 300)),
            state_path=str(getattr(sync, "face_pace_state_path", cls.state_path)),
        )


def _plain(value: Any) -> str:
    return str(value)[:120].replace("\n", " ")


def _env_int(name: str, fallback: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return fallback
    try:
        return int(raw)
    except ValueError:
        LOGGER.warning("%s is not an integer (%s); keeping %d", name, _plain(raw), fallback)
        return fallback


def _env_float(name: str, fallback: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return fallback
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning("%s is not a number (%s); keeping %s", name, _plain(raw), fallback)
        return fallback
    return value if math.isfinite(value) else fallback


def _env_bool(name: str, fallback: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return fallback


def clamp_settings(settings: PaceSettings) -> PaceSettings:
    """Bound every operator value; a bad value narrows the profile, never widens it."""
    base = max(MIN_BATCH, min(int(settings.base_batch), MAX_BATCH_CEILING))
    ceiling = max(MIN_BATCH, min(int(settings.max_batch), MAX_BATCH_CEILING))
    return replace(
        settings,
        base_batch=base,
        max_batch=max(base, min(ceiling, MAX_BATCH_CEILING)),
        step=max(MIN_BATCH, min(int(settings.step), MAX_BATCH_CEILING)),
        raise_after_seconds=max(0.0, float(settings.raise_after_seconds)),
        budget_headroom=min(0.95, max(0.0, float(settings.budget_headroom))),
        queue_backlog_limit=max(1, int(settings.queue_backlog_limit)),
    )


def load_settings(sync: Any = None) -> PaceSettings:
    """Settings from the ``sync`` config, with environment overrides on top."""
    if sync is None:
        from common.config_loader import load_config
        try:
            sync = load_config().sync
        except Exception as exc:
            LOGGER.warning("Face pace config unavailable (%s); using defaults",
                           type(exc).__name__)
            sync = None
    settings = clamp_settings(PaceSettings.from_sync(sync) if sync is not None else PaceSettings())
    return clamp_settings(replace(
        settings,
        enabled=_env_bool("FACE_PACE_ENABLED", settings.enabled),
        base_batch=_env_int("FACE_PACE_BASE_BATCH", settings.base_batch),
        max_batch=_env_int("FACE_PACE_MAX_BATCH", settings.max_batch),
        step=_env_int("FACE_PACE_STEP", settings.step),
        raise_after_seconds=_env_float("FACE_PACE_RAISE_AFTER_SECONDS",
                                       settings.raise_after_seconds),
        state_path=(os.getenv("FACE_PACE_STATE_PATH") or "").strip() or settings.state_path,
    ))


@dataclass(frozen=True)
class PaceFacts:
    """What the caller could actually observe. ``None`` always means unknown."""

    snapshot: dict[str, Any] | None = None
    pending_jobs: int | None = None
    avg_bytes_per_film: float | None = None
    remaining_daily_bytes: int | None = None


@dataclass(frozen=True)
class PaceDecision:
    batch: int
    ramp_index: int
    reasons: tuple[str, ...]
    raised: bool
    governed: bool
    telemetry: str
    level: int
    offered: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch": self.batch,
            "offered": self.offered,
            "ramp_index": self.ramp_index,
            "reasons": list(self.reasons),
            "raised": self.raised,
            "governed": self.governed,
            "telemetry": self.telemetry,
            "level": self.level,
        }


def telemetry_is_known(snapshot: dict[str, Any] | None) -> bool:
    """Whether the governor actually measured something, rather than guessed.

    The playback lease is an approximation the governor labels itself; that counts as
    known. A disabled governor, a read error, a missing cgroup, or a missing CPU or
    memory figure does not - and then the profile refuses to be optimistic.
    """
    if not isinstance(snapshot, dict) or not snapshot.get("enabled"):
        return False
    if snapshot.get("playback_telemetry") not in (None, KNOWN_TELEMETRY):
        return False
    if snapshot.get("cgroup_source") == UNKNOWN_CGROUP_SOURCE:
        return False
    if snapshot.get("cpu_utilization") is None or snapshot.get("memory_utilization") is None:
        return False
    if "metrics_partial" in (snapshot.get("reasons") or []):
        return False
    return True


def _batch_for(settings: PaceSettings, ramp_index: int) -> int:
    ceiling = min(settings.max_batch, MAX_BATCH_CEILING)
    index = max(0, min(int(ramp_index), MAX_RAMP_INDEX))
    return max(MIN_BATCH, min(ceiling, settings.base_batch + settings.step * index))


def _as_finite(value: Any) -> float | None:
    """A number the profile may reason about, or ``None`` for anything else.

    ``bool`` is refused on purpose: a flag that reached a slot meant for a count says
    nothing about the backlog, and reading ``True`` as ``1`` would be guessing. So is
    text, even text that looks like a number - a reader that filled these slots with a
    string is a broken reader, which is exactly what must not be reasoned from.
    """
    if value is None or isinstance(value, (bool, str, bytes)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _known_queue_depth(value: Any) -> int | None:
    """The backlog in films, or ``None`` when it was not measured as one.

    A missing count, a negative one, or a non-number is not a shallow queue - it is no
    information about the queue at all, and it must not be reasoned from.
    """
    number = _as_finite(value)
    return None if number is None or number < 0 else int(number)


def _known_cost(value: Any) -> float | None:
    """Bytes per film, only when a measurement produced a positive finite number."""
    number = _as_finite(value)
    return None if number is None or number <= 0 else number


def _known_remaining(value: Any) -> int | None:
    """The day's remaining allowance; a spent day is known, an unreadable ledger is not."""
    number = _as_finite(value)
    return None if number is None else int(number)


def _budget_verdict(settings: PaceSettings, facts: PaceFacts, candidate: int) -> str:
    """Whether the candidate batch fits the *existing* daily transfer budget, and why not.

    An unmeasured cost is not a licence: without a per-film average, or without a
    readable ledger, the ramp loses the climb it had accumulated. The budget itself is
    never touched.
    """
    cost = _known_cost(facts.avg_bytes_per_film)
    remaining = _known_remaining(facts.remaining_daily_bytes)
    if cost is None or remaining is None:
        return "cost_unknown"
    # A negative remainder is not an unknown, it is a spent day: the answer is the same
    # as any other shortfall (step back), not a hold at whatever the ramp happened to be.
    spendable = max(0, remaining) * (1.0 - settings.budget_headroom)
    return "" if cost * candidate <= spendable else "transfer_budget"


def _budget_cap(settings: PaceSettings, facts: PaceFacts, offered: int) -> tuple[int, str]:
    """How many films the day can still pay for, and the reason when that is fewer.

    Only the ramped offer is capped: the base batch is what the system asked for before
    this profile existed, and the transfer ledger keeps the final word either way. An
    unreadable cost or ledger caps nothing here - ``_ramp`` already sent such a look back
    to the base, and a cap must never be the place an unusable number is arithmeticised.
    """
    cost, remaining = _known_cost(facts.avg_bytes_per_film), _known_remaining(
        facts.remaining_daily_bytes)
    if cost is None or remaining is None:
        return offered, ""
    spendable = max(0, remaining) * (1.0 - settings.budget_headroom)
    payable = int(spendable // cost)
    if payable >= offered:
        return offered, ""
    return max(MIN_BATCH, min(payable, offered)), "budget_capped"


def _deferred_group(snapshot: dict[str, Any] | None) -> str:
    """Is the governor deferring this group? Read passively, from the same snapshot.

    ``should_defer`` is deliberately not called here: after ``background_max_defer_seconds``
    it consumes the one "try anyway" allowance, and spending that from a supply decision
    would quietly soften a gate the worker owns. The snapshot only reports the state.
    """
    groups = (snapshot or {}).get("deferred_groups") or ()
    return "governor_deferred" if DEFER_GROUP in set(groups) else ""


def _ramp(settings: PaceSettings, facts: PaceFacts, *, index: int,
          last_raise_at: float | None, now: float) -> tuple[int, list[str]]:
    """Where the ramp moves for one look, and why. Backing off is as cheap as growing.

    A look that learned nothing about the queue or the cost is the one case that gives
    the whole climb back: an uncountable backlog says the supply cannot be checked, so
    the offer goes back to the base the system used before this profile existed.
    """
    reasons: list[str] = []
    candidate = _batch_for(settings, index + 1)
    depth = _known_queue_depth(facts.pending_jobs)
    if depth is None:
        index = 0
        reasons.append("queue_depth_unknown")
    elif depth > settings.queue_backlog_limit:
        # Back off one step rather than merely stop growing: a queue over the limit means
        # the worker is the constraint right now, and offering the ceiling to it would
        # make tomorrow worse. Recovery is one step per dwell again, from wherever it fell.
        index = max(0, index - 1)
        reasons.append("queue_backlog")
    else:
        verdict = _budget_verdict(settings, facts, candidate)
        if verdict == "cost_unknown":
            # No measured cost, or no readable ledger: the day cannot be checked, so this
            # is the same fail-closed case as an uncountable queue, not a licence to hold
            # whatever the ramp had reached while the numbers were still legible.
            index = 0
            reasons.append(verdict)
        elif verdict:
            # The day cannot pay for one more step, so give one back: as the allowance
            # drains the supply walks down with it instead of riding the ramp blind.
            index = max(0, index - 1)
            reasons.append(verdict)
        elif last_raise_at is not None and now - last_raise_at < settings.raise_after_seconds:
            reasons.append("dwell")
        else:
            index += 1
            reasons.append("ramp_up")
    return index, reasons


def decide(
    settings: PaceSettings,
    facts: PaceFacts,
    *,
    ramp_index: int,
    last_raise_at: float | None,
    now: float,
) -> PaceDecision:
    """One pacing step: where the ramp goes, and how many films to ask for.

    Pure - it reads nothing but its arguments, so a day of cron runs can be replayed.
    """
    if not settings.enabled:
        return _held(settings, ramp_index=0, reasons=("profile_off",), telemetry="not-consulted",
                     level=IDLE_GOVERNOR_LEVEL, governed=False)

    snapshot = facts.snapshot if isinstance(facts.snapshot, dict) else None
    if not telemetry_is_known(snapshot):
        return _held(settings, ramp_index=0, reasons=("telemetry_unknown",),
                     telemetry="unknown", level=IDLE_GOVERNOR_LEVEL)

    level = int(snapshot.get("level") or 0)
    telemetry = str(snapshot.get("playback_telemetry") or KNOWN_TELEMETRY)
    if snapshot.get("playback_active_proxy") or level > IDLE_GOVERNOR_LEVEL:
        # Contract immediately; recovery is only ever gradual, and always from the base.
        reason = "viewer_activity" if snapshot.get("playback_active_proxy") else "load_above_idle"
        return _held(settings, ramp_index=0, reasons=(reason,), telemetry=telemetry, level=level)

    deferred = _deferred_group(snapshot)
    if deferred:
        # A batch of 100 must never look like an attempt to push work past a standing defer,
        # so the offer drops to the base and the ramp starts over; recovery is the
        # governor's own, one level at a time.
        return _held(settings, ramp_index=0, reasons=(deferred,), telemetry=telemetry,
                     level=level)

    index, reasons = _ramp(settings, facts, index=max(0, int(ramp_index)),
                           last_raise_at=last_raise_at, now=now)

    offered = _batch_for(settings, index)
    offered, capped = _budget_cap(settings, facts, offered)
    if capped:
        reasons.append(capped)
    return PaceDecision(
        batch=offered, offered=offered, ramp_index=index, reasons=tuple(reasons),
        raised=index > max(0, int(ramp_index)), governed=True, telemetry=telemetry, level=level,
    )


def _held(settings: PaceSettings, *, ramp_index: int, reasons: tuple[str, ...],
          telemetry: str, level: int, governed: bool = True) -> PaceDecision:
    batch = settings.base_batch
    return PaceDecision(
        batch=batch, offered=batch, ramp_index=ramp_index, reasons=reasons, raised=False,
        governed=governed, telemetry=telemetry, level=level,
    )


def read_state(path: str) -> dict[str, Any]:
    """The ramp position, or a fresh one. A damaged file is an unknown, not a crash."""
    fresh = {"version": STATE_VERSION, "ramp_index": 0, "last_raise_at": None}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return fresh
    except (OSError, ValueError) as exc:
        LOGGER.warning("Face pace state unreadable (%s); starting from the base batch",
                       type(exc).__name__)
        return fresh
    if not isinstance(raw, dict):
        return fresh
    try:
        index = max(0, min(int(raw.get("ramp_index", 0)), MAX_RAMP_INDEX))
    except (TypeError, ValueError):
        index = 0
    stamp = raw.get("last_raise_at")
    try:
        stamp = None if stamp is None else float(stamp)
    except (TypeError, ValueError):
        stamp = None
    return {"version": STATE_VERSION, "ramp_index": index, "last_raise_at": stamp}


def write_state(path: str, ramp_index: int, last_raise_at: float | None) -> bool:
    """Persist the ramp position atomically; failure costs the ramp, never the batch."""
    payload = {"version": STATE_VERSION, "ramp_index": int(ramp_index),
               "last_raise_at": last_raise_at}
    directory = os.path.dirname(path) or "."
    temp_path: str | None = None
    try:
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory,
                                         prefix=".face-pace-", delete=False) as handle:
            temp_path = handle.name
            json.dump(payload, handle)
            handle.write("\n")
        os.replace(temp_path, path)
        return True
    except OSError as exc:
        LOGGER.warning("Face pace state could not be written (%s); pacing stays stateless",
                       type(exc).__name__)
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        return False


def governor_snapshot(governor: Any = None) -> dict[str, Any] | None:
    try:
        if governor is None:
            from common.adaptive_throttle import get_default_governor
            governor = get_default_governor()
        snapshot = governor.snapshot()
        return snapshot if isinstance(snapshot, dict) else None
    except Exception as exc:
        LOGGER.warning("Face pace governor unavailable (%s); staying cautious",
                       type(exc).__name__)
        return None


# One film waiting for pHash occupies two job rows (a fingerprint and a thumbnail job), so a
# row count would read the backlog as twice as deep as it is and hold the batch down for
# nothing. The backlog limit is about films, and this is how they are counted.
# The group the worker asks the governor about before any pHash transfer.
DEFER_GROUP = "phash"


PENDING_SQL = """
    SELECT count(DISTINCT video_id) FROM (
        SELECT video_id FROM video_phash_jobs WHERE state IN ('queued', 'processing')
        UNION
        SELECT video_id FROM video_face_analysis_jobs WHERE state = 'queued'
    ) waiting
"""


def pending_jobs(conn) -> int | None:
    """Work already waiting. Unknown when there is no connection or the read fails."""
    if conn is None:
        return None
    try:
        row = conn.execute(PENDING_SQL).fetchone()
        return int(row[0]) if row else None
    except Exception as exc:
        LOGGER.warning("Face pace queue depth unavailable (%s); staying cautious",
                       type(exc).__name__)
        return None


def remaining_daily_bytes() -> int | None:
    try:
        from common.telegram_transfer_budget import budget_usage
        usage = budget_usage()
        if not usage.get("available"):
            return None
        value = usage.get("remaining_bytes")
        return None if value is None else int(value)
    except Exception as exc:
        LOGGER.warning("Face pace transfer budget unavailable (%s); staying cautious",
                       type(exc).__name__)
        return None


def average_bytes_per_film(conn) -> float | None:
    if conn is None:
        return None
    try:
        from common.phash_backfill import history
        value = history(conn, days=30).get("avg_bytes")
        return None if value is None else float(value)
    except Exception as exc:
        LOGGER.warning("Face pace per-film cost unavailable (%s); staying cautious",
                       type(exc).__name__)
        return None


def _with_base(settings: PaceSettings, base_batch: int | None) -> PaceSettings:
    """Anchor the ramp on the caller's standing batch, and never fall below it.

    The schedule and the tool already have a configured batch. The profile widens the
    window above it and returns to it, so switching the profile off is not also a
    downgrade of whatever the operator had chosen.
    """
    if base_batch is None:
        return settings
    try:
        base = max(MIN_BATCH, min(int(base_batch), MAX_BATCH_CEILING))
    except (TypeError, ValueError):
        return settings
    return clamp_settings(replace(settings, base_batch=base,
                                  max_batch=max(base, settings.max_batch)))


def _scale(governor: Any, batch: int) -> int:
    """Let the governor apply its own ladder to whatever the ramp settled on.

    Zero is an answer, not a missing one: the disk floor stops new units by saying
    "no films this pass", and ``tools/face_only_analysis`` and the schedule both run
    with ``max_films=0`` as an immediate stop.  Clamping it back to ``MIN_BATCH``
    would let the floor be crossed a film at a time.
    """
    if governor is None:
        return batch
    try:
        scaled = int(governor.batch_size(batch))
    except Exception as exc:
        LOGGER.warning("Face pace governor scaling unavailable (%s); using the decided batch",
                       type(exc).__name__)
        return batch
    if scaled <= 0:
        return 0
    return max(MIN_BATCH, min(scaled, MAX_BATCH_CEILING))


def standing_decision(settings: PaceSettings, base_batch: int | None) -> PaceDecision:
    """The profile is off: hand back exactly the batch the caller would have used anyway.

    Not even the ceiling is applied here. An operator who configured 5000 gets 5000 with
    the profile off, because that is what the system did before it existed; the ceiling
    only ever binds what the profile itself proposes.

    The disk floor is the one exception, and it is applied by ``refuse_under_floor`` on
    the way out of ``decide_batch`` - it is not part of this profile, so switching the
    profile off must not switch the floor off with it.
    """
    try:
        batch = settings.base_batch if base_batch is None else int(base_batch)
    except (TypeError, ValueError):
        batch = settings.base_batch
    return PaceDecision(batch=batch, offered=batch, ramp_index=0, reasons=("profile_off",),
                        raised=False, governed=False, telemetry="not-consulted",
                        level=IDLE_GOVERNOR_LEVEL)


def disk_floor_holds(governor: Any = None) -> bool:
    """Whether the data filesystem is under its floor. A floor that cannot be read is no floor.

    ``new_background_blocked`` is asked instead of ``batch_size`` because the answer is a
    yes or a no, not a scaled number: the caller's batch stays its own contract, and only
    the disk decision may stop it. The sample is the governor's own - one ``statvfs``
    flight per cadence, outside its lock - so this stays cheap on a nightly schedule.
    """
    if governor is None:
        governor = _default_governor()
    if governor is None:
        return False
    try:
        return bool(governor.new_background_blocked())
    except Exception as exc:
        LOGGER.warning("Disk floor unavailable (%s); keeping the decided batch",
                       type(exc).__name__)
        return False


def refuse_under_floor(decision: PaceDecision, governor: Any = None) -> PaceDecision:
    """Zero the batch the caller was handed, while the disk floor holds.

    The floor is not part of the pace profile, so the branch that keeps the profile from
    changing anything must still respect it: with the profile off - the shape the deployed
    stack runs - a caller that scales on ``batch_for`` would otherwise cross the floor a
    film at a time, and neither the pHash scan nor the nightly face batch would stop.
    Only the disk answer changes the number here; the CPU/memory ladder stays the
    profile's business, and ``reasons`` records why the run was refused.
    """
    if decision.batch < 1 or not disk_floor_holds(governor):
        return decision
    return replace(decision, batch=0, offered=0,
                   reasons=decision.reasons + (DISK_FLOOR_REASON,))


def decide_batch(
    conn=None,
    *,
    base_batch: int | None = None,
    settings: PaceSettings | None = None,
    governor: Any = None,
    clock: Callable[[], float] = time.time,
    state: dict[str, Any] | None = None,
    persist: bool = True,
) -> PaceDecision:
    """The single entry point: how many films this run should be offered."""
    loaded = settings if settings is not None else load_settings()
    if not loaded.enabled:
        return refuse_under_floor(standing_decision(loaded, base_batch), governor)
    resolved = _with_base(loaded, base_batch)

    now = clock()
    current = state if state is not None else read_state(resolved.state_path)
    facts = PaceFacts(
        snapshot=governor_snapshot(governor),
        pending_jobs=pending_jobs(conn),
        avg_bytes_per_film=average_bytes_per_film(conn),
        remaining_daily_bytes=remaining_daily_bytes(),
    )
    decision = decide(resolved, facts, ramp_index=int(current.get("ramp_index") or 0),
                      last_raise_at=current.get("last_raise_at"), now=now)
    if decision.raised:
        LOGGER.info("Face pace ramp %d -> batch %d (%s)", decision.ramp_index,
                    decision.offered, ",".join(decision.reasons))
    if persist and decision.governed:
        write_state(resolved.state_path, decision.ramp_index,
                    now if decision.raised else current.get("last_raise_at"))
    governor = governor if governor is not None else _default_governor()
    scaled = _scale(governor, decision.batch)
    if decision.batch >= 1 and scaled < 1:
        # ``batch_size`` answers zero for exactly one reason - the disk floor holds - and
        # a silent zero would read as an empty ramp to whoever logs the decision.
        return replace(decision, batch=0, reasons=decision.reasons + (DISK_FLOOR_REASON,))
    return replace(decision, batch=scaled)


def _default_governor() -> Any:
    try:
        from common.adaptive_throttle import get_default_governor
        return get_default_governor()
    except Exception:
        return None


def batch_for(conn=None, **kwargs: Any) -> int:
    """The paced and governor-scaled batch, as a plain number for the schedule."""
    return decide_batch(conn, **kwargs).batch


def describe(conn=None, **kwargs: Any) -> dict[str, Any]:
    """Diagnostics for a log line or a report. The panel and its API are not wired here."""
    return decide_batch(conn, **kwargs, persist=False).as_dict()
