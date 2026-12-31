"""Correlated client + server playback session diagnostics for Admin V2 (Stage 4)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

VALID_ROOT_CAUSES = frozenset({
    "healthy",
    "source_delay",
    "server_overload",
    # The governor held background work back inside the session's own window.  Kept apart
    # from ``server_overload`` because a yield and a saturated box are two different
    # failures with two different fixes.
    "queue_backpressure",
    "network_issue",
    "decoding_issue",
    "unknown",
})

_UPSTREAM_FAILURE_STATUSES = frozenset({429, 502, 504})
_SERVER_OVERLOAD_STATUSES = frozenset({425, 503})
#: Utilisations at or above this are the machine running out, whatever the governor level says.
_SATURATION_UTILIZATION = 0.85
#: The governor's own level scale is 0..3 (``adaptive_throttle._set_level_locked``).
_GOVERNOR_LEVEL_MAX = 3
#: Kinds that are not the viewer's own delivery.  A refusal on one of them says the resolver
#: turned *background* work away; it does not say the session's stream was refused.
_BACKGROUND_EVENT_KINDS = frozenset({"prewarm", "scan", "probe"})

# Compact, additive, event-time server-load record written into the existing
# resolver_usage_events.detail column at the moment the event happens (no schema
# change).  Only non-personal scalars plus a UTC timestamp are stored so the
# historical root cause can be anchored on the state that was available during
# the session rather than the state of the server when an admin opens the panel.
_EVENT_LOAD_MARKER = " srv1:"
# Seconds and a zone are required: a minute- or second-truncated value is what the
# column cap leaves behind, and half a date must never be published as an instant.
_RECORDING_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$"
)

# The queue dimension of the same instant: which background groups the governor was holding
# back while this event was served.  A *separate* marker written ahead of ``srv1:``, because the
# load record is pinned by its readers (shape, byte budget, "the token ends the row") and must
# keep parsing byte-for-byte what it did before.
_EVENT_QUEUE_MARKER = " q1:"
#: A group is a short vocabulary token (``face``, ``phash``, ``sync``), never free text: the
#: detail column also carries error reasons, and nothing readable-by-a-client rides along here.
_QUEUE_GROUP_RE = re.compile(r"^[a-z][a-z0-9_-]{0,15}$")
_QUEUE_GROUP_LIMIT = 4
#: Both bounds together keep the token inside the 96 characters a load token is allowed, so a
#: row can never grow past the column cap at the expense of the timestamp.
_QUEUE_TOKEN_LIMIT = 96
#: What a deferred background row says about itself (``deferred_playback_active``,
#: ``source_unavailable``), matched case-insensitively inside ``detail``.
_DEFERRAL_DETAIL_HINTS = ("defer", "source_unavailable")


def _clean_scalar(value: Any, *, as_int: bool = False) -> Optional[float]:
    """Coerce a telemetry scalar, treating blank/null sentinels as unknown."""
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in {"null", "none", "nan"}:
        return None
    try:
        return int(round(float(text))) if as_int else float(text)
    except (TypeError, ValueError):
        return None


def _compact_load(snapshot: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Reduce a governor snapshot to privacy-safe load scalars, or None when unreliable."""
    snap = snapshot or {}
    level = _clean_scalar(snap.get("level"), as_int=True)
    cpu = _clean_scalar(snap.get("cpu_utilization"))
    mem = _clean_scalar(snap.get("memory_utilization"))
    if level is None and cpu is None and mem is None:
        return None
    return {
        "level": level if level is not None else 0,
        "cpu_utilization": cpu,
        "memory_utilization": mem,
    }


def _format_iso_utc(when: Any) -> str:
    if isinstance(when, datetime):
        if when.tzinfo is None:
            return when.isoformat() + "Z"
        return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(when)


def build_event_load_token(snapshot: Optional[dict[str, Any]], *, when: Any = None) -> str:
    """Serialize the *available* server load at event time; '' when nothing reliable."""
    load = _compact_load(snapshot)
    if load is None:
        return ""
    stamp = _format_iso_utc(when if when is not None else datetime.now(timezone.utc))
    cpu = load["cpu_utilization"]
    mem = load["memory_utilization"]
    def num(v):
        return "null" if v is None else f"{round(float(v), 3)}"
    return f"{_EVENT_LOAD_MARKER}lvl={load['level']},cpu={num(cpu)},mem={num(mem)},t={stamp}"


def _apply_load_field(out: dict[str, Any], key: str, raw: str) -> None:
    if key == "lvl":
        level = _clean_scalar(raw, as_int=True)
        if level is not None:
            out["level"] = level
    elif key == "cpu":
        out["cpu_utilization"] = _clean_scalar(raw)
    elif key == "mem":
        out["memory_utilization"] = _clean_scalar(raw)
    elif key == "t":
        # Rows written before the detail-budget fix carry a timestamp that the
        # column cap sliced off mid-value; keep the load scalars but refuse to
        # publish half a date as if it were a time.
        if _RECORDING_TS_RE.match(raw):
            out["recorded_at"] = raw


def parse_event_load(detail: Any) -> Optional[dict[str, Any]]:
    """Recover an event-time load record from a usage-event detail, if present."""
    if not detail:
        return None
    text = str(detail)
    idx = text.rfind(_EVENT_LOAD_MARKER)
    if idx < 0:
        return None
    out: dict[str, Any] = {}
    for part in text[idx + len(_EVENT_LOAD_MARKER):].split(","):
        if "=" not in part:
            continue
        key, raw = part.split("=", 1)
        _apply_load_field(out, key.strip(), raw.strip())
    return out or None


def event_time_server_load(
    server_events: list[dict[str, Any]],
    server_snapshot: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Worst-case server load evidenced *during the session*, never at read time.

    An explicit ``server_snapshot`` is treated as an already event-scoped record
    (used by direct callers/tests).  Otherwise the load is rebuilt only from
    tokens persisted on the correlated events; absent those, load stays unknown.
    """
    if server_snapshot:
        return _compact_load(server_snapshot)
    records = [
        parsed for parsed in (parse_event_load(ev.get("detail")) for ev in server_events) if parsed
    ]
    if not records:
        return None
    best = dict(records[0])
    for parsed in records[1:]:
        best["level"] = max(best.get("level") or 0, parsed.get("level") or 0)
        for key in ("cpu_utilization", "memory_utilization"):
            a, b = best.get(key), parsed.get(key)
            if b is not None:
                best[key] = b if a is None else max(a, b)
    # The maxima above can come from different instants, so the record only keeps a
    # timestamp when every contributing event names the same one; otherwise the panel
    # would show a time that did not produce the load it displays.
    stamps = [rec.get("recorded_at") for rec in records]
    if len(records) > 1 and (any(s is None for s in stamps) or len(set(stamps)) > 1):
        best.pop("recorded_at", None)
    return best


def _clean_deferred_groups(value: Any) -> list[str]:
    """Governor group names, bounded to a short safe vocabulary; empty when nothing is named."""
    if isinstance(value, str):
        items: list[Any] = value.replace(",", "+").split("+")
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    for item in items:
        name = str(item).strip().lower()
        if _QUEUE_GROUP_RE.match(name) and name not in out:
            out.append(name)
        if len(out) >= _QUEUE_GROUP_LIMIT:
            break
    return out


def _compact_queue(snapshot: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The queue part of a governor snapshot, or None when the snapshot names no group.

    A level alone is not a queue: the same level caps one process's background and describes
    an idle machine in another.  A *named* group is the governor saying it held that work back,
    so an unnamed record is refused here rather than inferred later.
    """
    snap = snapshot or {}
    groups = _clean_deferred_groups(snap.get("deferred_groups"))
    if not groups:
        return None
    level = _clean_scalar(snap.get("level"), as_int=True)
    return {
        "level": max(0, min(_GOVERNOR_LEVEL_MAX, int(level))) if level is not None else 0,
        "deferred_groups": groups,
    }


def build_event_queue_token(snapshot: Optional[dict[str, Any]]) -> str:
    """Serialize the groups held back at event time; '' when the governor named none.

    No timestamp of its own: it is written in the same breath as the load token, which
    carries the instant, and two dates on one event could disagree about which one it was.
    """
    queue = _compact_queue(snapshot)
    if queue is None:
        return ""
    head = f"{_EVENT_QUEUE_MARKER}lvl={queue['level']},grp="
    groups: list[str] = []
    for name in queue["deferred_groups"]:
        if len(head) + len("+".join(groups + [name])) > _QUEUE_TOKEN_LIMIT:
            break
        groups.append(name)
    return head + "+".join(groups) if groups else ""


def _apply_queue_field(out: dict[str, Any], key: str, raw: str) -> None:
    if key == "lvl":
        level = _clean_scalar(raw, as_int=True)
        if level is not None:
            out["level"] = max(0, min(_GOVERNOR_LEVEL_MAX, level))
    elif key == "grp":
        groups = _clean_deferred_groups(raw)
        if groups:
            out["deferred_groups"] = groups


def parse_event_queue(detail: Any) -> Optional[dict[str, Any]]:
    """Recover an event-time queue record from a usage-event detail, if present."""
    if not detail:
        return None
    text = str(detail)
    idx = text.rfind(_EVENT_QUEUE_MARKER)
    if idx < 0:
        return None
    # The record ends at the first space: on a row written by both publishers the load token
    # follows the queue token, and those fields belong to ``parse_event_load``, not here.
    tail = text[idx + len(_EVENT_QUEUE_MARKER):].split(" ", 1)[0]
    out: dict[str, Any] = {}
    for part in tail.split(","):
        if "=" not in part:
            continue
        key, raw = part.split("=", 1)
        _apply_queue_field(out, key.strip(), raw.strip())
    return out or None


def event_time_server_queue(
    server_events: list[dict[str, Any]],
    server_snapshot: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Worst-case queue evidence *during the session*, never at read time.

    The level is the highest a record names and the groups are their union: a group held back
    at any instant inside the window is a fact about that window.  No instant is published,
    for the same reason the load aggregate gives up its timestamp when maxima are gathered
    from different rows.
    """
    if server_snapshot:
        direct = _compact_queue(server_snapshot)
        records = [direct] if direct else []
    else:
        records = [
            parsed for parsed in (parse_event_queue(ev.get("detail")) for ev in server_events)
            if parsed
        ]
    groups: list[str] = []
    for record in records:
        for name in record.get("deferred_groups") or ():
            if name not in groups:
                groups.append(name)
    if not groups:
        return None
    return {
        "level": max(int(record.get("level") or 0) for record in records),
        "deferred_groups": sorted(groups),
    }


def event_is_viewer_delivery(row: Mapping[str, Any]) -> bool:
    """Whether one usage row is the viewer's own stream rather than traffic kept apart.

    A row that states no kind stays with the viewer: the released session read always labels
    its rows, and a row that cannot be shown to be background must not lose the attribution it
    already carries.
    """
    return str(row.get("kind") or "").strip().lower() not in _BACKGROUND_EVENT_KINDS


def background_deferred_in_window(server_events: list[dict[str, Any]]) -> bool:
    """Whether the window shows the resolver turning *background* work away, by name.

    The status alone is not enough: a 425 on prewarm traffic is the yielding policy, and its
    ``detail`` is the only place the resolver records which gate fired.
    """
    return any(
        not event_is_viewer_delivery(ev)
        and int(ev.get("status") or 0) in _SERVER_OVERLOAD_STATUSES
        and any(hint in str(ev.get("detail") or "").lower() for hint in _DEFERRAL_DETAIL_HINTS)
        for ev in server_events
    )


def _queue_backpressure_reason(queue: dict[str, Any]) -> str:
    """The cause sentence: it has to name the level and the groups the evidence states."""
    groups = ", ".join(queue["deferred_groups"])
    return (f"Resolver held background work back during the session "
            f"(governor level {int(queue.get('level') or 0)}; deferred: {groups})")


def infer_client_platform(explicit: Optional[str], user_agent: Optional[str]) -> str:
    """Normalize client platform from explicit tag or User-Agent without exposing IPs."""
    clean = str(explicit or "").strip().lower()
    if clean in {"web", "desktop", "android_tv", "android"}:
        return clean
    ua = str(user_agent or "").lower()
    if not ua:
        return "unknown"
    # The released players name themselves with spaces in the media UA
    # ("Adult Hub TV/…" / "Adult Hub Mobile/…"), which hyphen-only matching missed. The name
    # answers before any transport token: a mobile build posting through okhttp is still mobile,
    # and letting "okhttp" decide first would merge the two products into one cohort.
    if "adult hub tv" in ua or "adult-hub-tv" in ua or "adulthubtv" in ua:
        return "android_tv"
    if "adult hub mobile" in ua:
        return "android"
    if "androidtv" in ua or "google tv" in ua or "exoplayer" in ua or "okhttp" in ua:
        return "android_tv"
    if "android" in ua:
        return "android"
    if "adulthub-desktop" in ua or "mpv" in ua or "rust" in ua or "tauri" in ua or "reqwest" in ua:
        return "desktop"
    if "adulthub/" in ua:
        # The web client signs its quality report "AdultHub/<version>" (no hyphen, no suffix),
        # which is a product name, not a browser token, and must not fall through to unknown.
        return "web"
    if "mozilla/" in ua or "chrome/" in ua or "firefox/" in ua or "safari/" in ua:
        return "web"
    return "unknown"


def compute_stalls_per_hour(rebuffer_count: int, playback_duration_ms: Optional[int]) -> Optional[float]:
    if playback_duration_ms is None or playback_duration_ms < 1000:
        return None
    return round((max(0, int(rebuffer_count)) * 3_600_000.0) / float(playback_duration_ms), 2)


def classify_session_root_cause(
    session: dict[str, Any],
    server_events: list[dict[str, Any]],
    server_snapshot: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Classify the primary bottleneck cleanly, defaulting to 'unknown' without evidence."""
    started = bool(session.get("started", False))
    rebuffer_count = int(session.get("rebuffer_count") or 0)
    retry_count = int(session.get("retry_count") or 0)
    dropped_frames = int(session.get("dropped_frames") or 0)
    first_frame_ms = session.get("first_frame_ms")
    error_cat = str(session.get("error_category") or "").strip().lower()

    statuses = [int(ev.get("status") or 0) for ev in server_events]
    start_times = [int(ev["start_ms"]) for ev in server_events if ev.get("start_ms") is not None]
    max_start_ms = max(start_times) if start_times else None

    # Server saturation must be evidenced *during the session*: an overload status
    # captured on the correlated events, or a load token persisted at event time.
    # The live governor snapshot is deliberately NOT consulted here, otherwise a
    # historical cause would silently track whatever the server is doing when the
    # admin panel reads it.  When no reliable event-time load exists this stays
    # unknown and only hard statuses (425/503) can assert server_overload.
    load = event_time_server_load(server_events, server_snapshot) or {}
    queue = event_time_server_queue(server_events, server_snapshot)
    gov_level = int(load.get("level") or 0)
    cpu_util = load.get("cpu_utilization")
    mem_util = load.get("memory_utilization")
    saturated = (
        (cpu_util is not None and float(cpu_util) >= _SATURATION_UTILIZATION)
        or (mem_util is not None and float(mem_util) >= _SATURATION_UTILIZATION)
    )
    # A refusal of this stream is the viewer's own problem; the same status on prewarm or scan
    # traffic is the yielding policy working, and must not be read as this session overloading.
    viewer_refused = any(
        int(ev.get("status") or 0) in _SERVER_OVERLOAD_STATUSES
        for ev in server_events if event_is_viewer_delivery(ev)
    )
    strained = bool(
        not started or rebuffer_count > 0 or retry_count > 0 or (max_start_ms or 0) >= 1500
    )

    # 1. Client decoding failure or heavy frame drops without upstream/server stall
    if error_cat == "decoder" or (dropped_frames >= 30 and rebuffer_count == 0 and retry_count == 0):
        return "decoding_issue", "Client decoder error or excessive dropped frames"

    # 2. Queue backpressure: the governor named groups it was holding back at event time while
    #    this session was strained, and the machine was not itself out of CPU/RAM nor this
    #    stream refused.  Ahead of the overload rule on purpose - a level raised by yielding has
    #    to stay readable as yielding, which is the dimension the panel could not see before.
    if queue and strained and not (saturated or viewer_refused):
        return "queue_backpressure", _queue_backpressure_reason(queue)

    # 3. Server overload (CPU/RAM saturation, a load level raised by it, or 425/503 on this
    #    viewer's own requests)
    server_saturated = saturated or gov_level >= 2 or viewer_refused
    if server_saturated and strained:
        return "server_overload", "Resolver CPU/memory saturation or 425/503 throttling during session"

    # 4. Upstream source delay (502/504/429 or slow upstream TTFB)
    upstream_fail = any(s in _UPSTREAM_FAILURE_STATUSES for s in statuses)
    if upstream_fail or (max_start_ms is not None and max_start_ms >= 2500):
        return "source_delay", "Upstream Telegram latency, timeout, or FloodWait during session"

    # 5. A window whose only server-side deferral is background traffic says nothing about this
    #    stream, so it is named as unexplained rather than blamed on the client's network.
    if background_deferred_in_window(server_events) and strained:
        return "unknown", ("Background traffic was deferred during the session without "
                           "event-time governor state for this stream")

    # 6. Network delivery issue between resolver and client
    has_degradation = (
        rebuffer_count > 0
        or retry_count > 0
        or error_cat in {"network", "http"}
        or any(s == 499 for s in statuses)
    )
    if has_degradation:
        fast_server = bool(server_events) and (max_start_ms is None or max_start_ms < 1000) and not upstream_fail
        if fast_server or error_cat in {"network", "http"}:
            return "network_issue", "Client rebuffering, retries, or network error while server delivery was healthy"
        return "unknown", "Stalls or retries occurred without correlated server delivery telemetry"

    # 7. Clean started session
    if started and first_frame_ms is not None:
        return "healthy", "Playback started cleanly with no stalls or upstream errors"

    return "unknown", "Insufficient telemetry to attribute playback outcome"


def _stated(value: Any) -> str:
    """What a row actually names, and the empty string for what it does not."""
    return "" if value is None else str(value).strip()


def usage_row_ownership(row: dict[str, Any], *, device_id: Any, video_id: Any) -> str:
    """Whether one usage row confirms, contradicts or cannot tell a session apart.

    ``playback_session_id`` is a string the *player* chose, so two devices, two films or two
    people can carry the same one.  A row that names this session's device or film and nothing
    contradicting it belongs to it; a row naming a different device or a different film is
    somebody else's traffic even when it also names this device, because the two claims cannot
    both be about one session; a row naming neither is only attributable while nothing
    contradicts, since handing it to every claimant would book the same bytes to each of them.
    """
    wanted_device, wanted_video = _stated(device_id), _stated(video_id)
    stated_device, stated_video = _stated(row.get("device_id")), _stated(row.get("video_id"))
    if ((wanted_device and stated_device and stated_device != wanted_device)
            or (wanted_video and stated_video and stated_video != wanted_video)):
        return "foreign"
    if (wanted_device and stated_device == wanted_device) or (
            wanted_video and stated_video == wanted_video):
        return "own"
    return "unstated"


def _identifier_claimed_indexes(
    usage_rows: Sequence[dict[str, Any]],
    *,
    session_id: str,
    device_id: str,
    video_id: Optional[str],
) -> list[int]:
    """Rows naming this identifier, narrowed to the ones no other carrier can claim.

    An empty answer means the identifier proves nothing here and the proximity rule below
    still gets its chance; it never means "attach everything".
    """
    claimed = [index for index, row in enumerate(usage_rows)
               if _stated(row.get("playback_session_id")) == session_id]
    if not claimed:
        return []
    owners = [usage_row_ownership(usage_rows[index], device_id=device_id, video_id=video_id)
              for index in claimed]
    if "foreign" not in owners:
        # Nothing in the window says these rows are anybody else's, so the identifier still
        # answers on its own and no session loses its traffic.
        return claimed
    # A second session carries this identifier too, so only the rows that confirm this one are
    # attached; the contradicted rows and the ones naming nothing are left out rather than
    # counted twice.
    return [index for index, owner in zip(claimed, owners) if owner == "own"]


def _claimed_row_indexes(
    usage_rows: Sequence[dict[str, Any]],
    *,
    session_id: str,
    device_id: str,
    video_id: Optional[str],
    ended_epoch: float,
    duration_ms: Optional[int],
) -> list[int]:
    """Positions in ``usage_rows`` this one session could take, blind to the other sessions."""
    wanted = _stated(session_id)
    if wanted:
        attributed = _identifier_claimed_indexes(
            usage_rows, session_id=wanted, device_id=device_id, video_id=video_id)
        if attributed:
            return attributed
    window_s = max(120.0, min(14400.0, float(duration_ms or 0) / 1000.0 + 30.0))
    win_start = ended_epoch - window_s
    win_end = ended_epoch + 15.0
    out = []
    for index, row in enumerate(usage_rows):
        ts_val = row.get("ts_epoch")
        if ts_val is None or ts_val < win_start or ts_val > win_end:
            continue
        # A row that names a *different* session is that session's, however close it sits:
        # proximity is a fallback for traffic nobody labelled, not a way to share it out.
        stated_session = _stated(row.get("playback_session_id"))
        if wanted and stated_session and stated_session != wanted:
            continue
        if device_id and row.get("device_id") and row.get("device_id") != device_id:
            continue
        if video_id and row.get("video_id") and row.get("video_id") != video_id:
            continue
        # The window is anchored on the report's own timestamp, which is the instant
        # it *arrived*: a set-top that replayed its film days earlier, or a box that
        # queued the report offline, would otherwise borrow whatever another viewer
        # did at that moment.  So proximity alone never matches - the row has to
        # confirm the session it is being attached to, on device or on film.
        confirmed = (
            bool(device_id) and row.get("device_id") == device_id
        ) or (
            bool(video_id) and row.get("video_id") == video_id
        )
        if confirmed:
            out.append(index)
    return out


def _session_identity(session_id: Any, device_id: Any, key: Any) -> tuple:
    """The claimant a session entry stands for: two entries of one stored session are one."""
    stated_session, stated_device = _stated(session_id), _stated(device_id)
    return (stated_session, stated_device) if stated_session else ("entry", key)


def attribute_usage_rows(
    usage_rows: Sequence[dict[str, Any]],
    sessions: Mapping[Any, Mapping[str, Any]],
) -> dict[Any, list[dict[str, Any]]]:
    """Usage rows per session, with every row booked by at most one of them.

    Each session is offered the rows it may take on the rule above, and a row that more than one
    of them takes is booked to nobody.  Such a row states no device and no identifier of its own:
    it says only "this film", or repeats a player-chosen string two viewers carry, which is a
    signal two parallel sessions answer to equally - and handing it to each of them is what put
    1 800 000 B of one 900 000 B transfer into a single cohort.  Left unattributed, the row stays
    in the window's background: uncounted here, never counted twice, and never read as a zero.
    A row only one session can take keeps its attribution, so a lone viewer that names no device
    still gets its traffic and a client that names its device never loses any.

    ``sessions`` maps a caller's own key to ``session_id``, ``device_id``, ``video_id``,
    ``ended_epoch`` and ``duration_ms``; the answer is indexed by that key, and an empty list
    means the session had no traffic it could claim on its own.
    """
    claims = {key: _claimed_row_indexes(
        usage_rows,
        session_id=_stated(ctx.get("session_id")),
        device_id=_stated(ctx.get("device_id")),
        video_id=ctx.get("video_id"),
        ended_epoch=float(ctx.get("ended_epoch") or 0.0),
        duration_ms=ctx.get("duration_ms"),
    ) for key, ctx in sessions.items()}
    identities = {key: _session_identity(ctx.get("session_id"), ctx.get("device_id"), key)
                  for key, ctx in sessions.items()}
    claimants: dict[int, set[tuple]] = {}
    for key, indexes in claims.items():
        for index in indexes:
            claimants.setdefault(index, set()).add(identities[key])
    return {
        key: [usage_rows[index] for index in indexes
              if len(claimants.get(index, ())) <= 1 or claimants[index] == {identities[key]}]
        for key, indexes in claims.items()
    }


def _iso_timestamp(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _percentile(values: list[int], pct: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * pct)))
    return int(ordered[idx])


def _current_server_snapshot() -> dict[str, Any]:
    snap: dict[str, Any] = {}
    try:
        from common.adaptive_throttle import get_default_governor
        snap = dict(get_default_governor().snapshot())
    except Exception:
        snap = {}
    try:
        from resolver.providers.telegram_download import _global_stream_manager
        if _global_stream_manager is not None and hasattr(_global_stream_manager, "get_adaptive_advice"):
            snap["stream_advice"] = _global_stream_manager.get_adaptive_advice()
    except Exception:
        pass
    return snap


def read_playback_sessions(
    conn: Any,
    *,
    limit: int = 50,
    offset: int = 0,
    root_cause: Optional[str] = None,
    client_platform: Optional[str] = None,
    server_snapshot: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Read correlated client+server playback session history from PostgreSQL."""
    bounded_limit = max(1, min(int(limit), 100))
    bounded_offset = max(0, int(offset))
    # Live snapshot is kept only for the panel's *current* buffer advice header.
    # It is intentionally never fed into per-session root-cause classification,
    # which must rely on state recorded during the session itself.
    live_snap = server_snapshot if server_snapshot is not None else _current_server_snapshot()

    quality_rows = conn.execute(
        "SELECT q.ts, EXTRACT(EPOCH FROM q.ts), q.session_id, q.device_id, q.user_agent, "
        "q.started, q.first_frame_ms, q.rebuffer_count, q.rebuffer_duration_ms, "
        "q.seek_resume_count, q.seek_resume_avg_ms, q.seek_instant_count, "
        "q.dropped_frames, q.retry_count, q.video_id, q.client_platform, "
        "q.playback_duration_ms, q.post_cancel_bytes, q.error_category, "
        "q.buffer_profile, q.bitrate_bps, COALESCE(v.title, '') "
        "FROM resolver_playback_quality_events q "
        "LEFT JOIN videos v ON v.id = q.video_id "
        "WHERE q.ts >= NOW() - interval '14 days' "
        "ORDER BY q.ts DESC LIMIT 250"
    ).fetchall()

    usage_rows_raw = conn.execute(
        "SELECT EXTRACT(EPOCH FROM ts), kind, video_id, status, bytes_sent, "
        "start_ms, device_id, playback_session_id, detail "
        "FROM resolver_usage_events "
        "WHERE kind IN ('playback', 'prewarm') AND ts >= NOW() - interval '14 days' "
        "ORDER BY ts DESC LIMIT 1000"
    ).fetchall()

    usage_rows = [
        {
            "ts_epoch": float(r[0]) if r[0] is not None else None,
            "kind": r[1],
            "video_id": r[2],
            "status": int(r[3]) if r[3] is not None else 0,
            "bytes_sent": int(r[4] or 0),
            "start_ms": int(r[5]) if r[5] is not None else None,
            "device_id": r[6] or "",
            "playback_session_id": r[7],
            "detail": r[8],
        }
        for r in usage_rows_raw
    ]

    enriched: list[dict[str, Any]] = []
    cause_counts: dict[str, int] = dict.fromkeys(VALID_ROOT_CAUSES, 0)
    # One pass over the whole window, so a byte a second parallel session can also name is
    # booked by neither rather than by both.
    attributed = attribute_usage_rows(usage_rows, {
        position: {"session_id": row[2], "device_id": row[3], "video_id": row[14],
                   "ended_epoch": float(row[1] or 0.0), "duration_ms": row[16]}
        for position, row in enumerate(quality_rows)})
    for position, row in enumerate(quality_rows):
        session_dict = {
            "recorded_at": _iso_timestamp(row[0]),
            "session_id": row[2],
            "device_label": (str(row[4] or "")[:80] or (str(row[3] or "")[:24] or "Unknown device")),
            "started": bool(row[5]),
            "first_frame_ms": int(row[6]) if row[6] is not None else None,
            "rebuffer_count": int(row[7] or 0),
            "rebuffer_duration_ms": int(row[8] or 0),
            "seek_resume_count": int(row[9] or 0),
            "seek_resume_avg_ms": int(row[10]) if row[10] is not None else None,
            "seek_instant_count": int(row[11] or 0),
            "dropped_frames": int(row[12] or 0),
            "retry_count": int(row[13] or 0),
            "video_id": row[14],
            "video_title": row[21] or row[14] or None,
            "client_platform": infer_client_platform(row[15], row[4]),
            "playback_duration_ms": int(row[16]) if row[16] is not None else None,
            "post_cancel_bytes": int(row[17]) if row[17] is not None else None,
            "error_category": row[18],
            "buffer_profile": row[19],
            "bitrate_bps": int(row[20]) if row[20] is not None else None,
        }
        matched_server = attributed.get(position, [])
        cause, reason = classify_session_root_cause(session_dict, matched_server)
        stalls_h = compute_stalls_per_hour(session_dict["rebuffer_count"], session_dict["playback_duration_ms"])
        server_start_ms = [ev["start_ms"] for ev in matched_server if ev.get("start_ms") is not None]
        # Expose the event-time server state used for attribution, with its own
        # timestamp; None means no reliable load was recorded for this session.
        event_load = event_time_server_load(matched_server, None)
        event_queue = event_time_server_queue(matched_server, None)
        # The viewer's own delivery and the traffic kept apart from it are two counts, because
        # one blended count is what let a prewarm refusal be read as a session overload.
        viewer_rows = [ev for ev in matched_server if event_is_viewer_delivery(ev)]
        prewarm_rows = [ev for ev in matched_server
                        if str(ev.get("kind") or "").strip().lower() == "prewarm"]
        session_dict.update({
            "root_cause": cause,
            "root_cause_reason": reason,
            "stalls_per_hour": stalls_h,
            "server_events_count": len(matched_server),
            "server_bytes_sent": sum(ev["bytes_sent"] for ev in matched_server),
            "server_ttfb_max_ms": max(server_start_ms) if server_start_ms else None,
            "server_statuses": sorted({ev["status"] for ev in matched_server if ev["status"] >= 400}),
            "server_load_at_event": event_load,
            "server_queue_at_event": event_queue,
            "server_events_viewer": len(viewer_rows),
            "server_events_prewarm": len(prewarm_rows),
        })
        cause_counts[cause] = cause_counts.get(cause, 0) + 1
        enriched.append(session_dict)

    filtered = enriched
    if root_cause and root_cause in VALID_ROOT_CAUSES:
        filtered = [s for s in filtered if s["root_cause"] == root_cause]
    if client_platform and client_platform in {"web", "desktop", "android_tv", "android", "unknown"}:
        filtered = [s for s in filtered if s["client_platform"] == client_platform]

    ff_vals = [s["first_frame_ms"] for s in filtered if s["first_frame_ms"] is not None]
    seek_vals = [s["seek_resume_avg_ms"] for s in filtered if s["seek_resume_avg_ms"] is not None]
    # No released client reports post_cancel_bytes at all, so an all-NULL window is the
    # normal state, not an empty one. Summing NULL as 0 here would print "0 B" on the
    # admin card for a fleet that never measured the number.
    post_cancel_vals = [s["post_cancel_bytes"] for s in filtered if s["post_cancel_bytes"] is not None]
    total_dur_ms = sum(s["playback_duration_ms"] or 0 for s in filtered)
    total_rebuffers = sum(s["rebuffer_count"] for s in filtered)
    total_rebuffer_ms = sum(s["rebuffer_duration_ms"] for s in filtered)

    return {
        "ok": True,
        "total": len(filtered),
        "limit": bounded_limit,
        "offset": bounded_offset,
        "summary": {
            "sessions": len(filtered),
            "first_frame_p50_ms": _percentile(ff_vals, 0.5),
            "first_frame_p95_ms": _percentile(ff_vals, 0.95),
            "seek_resume_avg_ms": int(round(sum(seek_vals) / len(seek_vals))) if seek_vals else None,
            "stalls_per_hour": compute_stalls_per_hour(total_rebuffers, total_dur_ms),
            "rebuffer_count": total_rebuffers,
            "rebuffer_duration_ms": total_rebuffer_ms,
            "post_cancel_bytes": sum(post_cancel_vals) if post_cancel_vals else None,
            "cause_counts": cause_counts,
        },
        "server_buffer_advice": live_snap.get("stream_advice"),
        "sessions": filtered[bounded_offset:bounded_offset + bounded_limit],
    }
