"""Per-client playback measurement baseline from the released telemetry tables.

The two released read paths answer other questions than the one ROADMAP "Teraz 1" asks.
``read_playback_sessions`` lists finished sessions out of
``resolver_playback_quality_events`` only, so a session the player never sealed has no row
and no denominator; ``read_playback_progress_summary`` folds the in-playback samples into
one window total with no client axis at all, and nothing in production calls it. The
baseline therefore had to be hand-built from raw ``psql`` exports, which is how
``base-result.md`` ended up with blockers instead of denominators.

This module is that consumer. It is deliberately a pure function over rows:
``fetch_measurement_inputs`` reads the released tables for one named window and
``build_report`` does every calculation in Python, so the whole measurement contract is
testable without a database and reproducible from an export alone.

The rules it exists to enforce, each one a gap named in ``webqa-result.md`` or
``base-result.md``:

* in-playback samples are folded per session, never summed - every sample repeats the
  totals since the session started, so adding the series adds the same minutes again;
* a session is one row of the report whether it came from the sealed report, from samples
  only, or from both, so the final report is never counted twice;
* a quantity nobody measured stays ``None``: an empty cohort says "no data", never a zero
  a later reader would take for a measurement;
* a stored zero is a measurement only where the released report body of that client states the
  counter it zeroes, and a session identifier two devices, films or clients carry is never read
  back as one session - the collision is named, and the bytes no row confirms belong to nobody;
* media, background scans, prewarms and cancellations are counted apart - scans are the
  bulk of the retained bytes and belong in no session denominator;
* cohorts are split by client application version, by report format and by an optional
  release instant, because ``playback_duration_ms`` narrowed at Android 0.1.126 and
  ROADMAP forbids a stalls-per-hour comparison across that line without a version note;
* synthetic traffic is kept out of the viewer baseline instead of averaged into it, and it is
  told apart by the header a client sent rather than by the free-text device name glued in front of
  it - a viewer who named a screen "Roku test box" is a viewer;
* the ROADMAP "Teraz 1" count and the calibration permission are two numbers: a platform reaches
  30 real sessions by counting them, a cohort reaches them by measuring one build, and the first
  never grants what the second withholds;
* the payload carries no device id, session id, IP, user agent, film id or title.

Correlation, platform inference and the stalls-per-hour definition are delegated to the
released ``resolver.playback_session_diagnostics`` helpers rather than restated here, so a
stricter correlation rule landing there tightens this report without a second change.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Iterable, Optional, Sequence

from resolver.playback_session_diagnostics import (
    _SERVER_OVERLOAD_STATUSES,
    _percentile,
    attribute_usage_rows,
    compute_stalls_per_hour,
    infer_client_platform,
    usage_row_ownership,
)

#: Pinned so a re-run of an old export is still recognisable; bump on a shape change.
#: ``/2`` because cohort counters are now summed over every honestly-stated value rather than
#: over a "certified" subset, because a sealed report whose version cannot be recovered is its own
#: ``report_format`` instead of a claimed v2, because ``counters_evidence`` and
#: ``shared_identifier_sessions`` were added and because ``stalls_per_hour`` is ``None`` for a
#: cohort nobody measured.
#: ``/3`` because ``duration_definition`` now follows the version it was derived from (a build
#: retracted to ``unknown`` leaves no ``watched_only`` label behind), because the origin split reads
#: the header frame rather than the free-text login label, and because the two gate questions are
#: published apart: ``totals.clients_at_min`` became ``totals.calibratable_cohorts`` and the
#: per-platform read of ROADMAP "Teraz 1" is the new ``totals.platform_gate``.
REPORT_SHAPE = "playback-measurement/3"

#: ROADMAP "Teraz 1": >=30 sessions with a non-NULL denominator per client, and the stop
#: rule that follows from it ("jeśli w oknie nie uzbiera się >=30 sesji TV, nie kalibrować
#: bufora"). One threshold, two questions: answered per platform in ``totals.platform_gate`` and
#: per cohort in ``totals.calibratable_cohorts``, because a platform can only reach the count by
#: adding builds that were never comparable.
MIN_DENOMINATED_SESSIONS = 30
#: ROADMAP "Następnie 2": >=90 % of playback events carry a session identifier.
MIN_SESSION_ID_COVERAGE = 0.90
#: One device holding half a cohort measures that device, not that client.
MAX_DEVICE_SHARE = 0.50

KIND_PLAYBACK = "playback"
KIND_PREWARM = "prewarm"
KIND_SCAN = "scan"
STATUS_CANCELLED = 499

#: Client rows handed to the builder. Two weeks of viewer telemetry is hundreds of rows,
#: so this is far above any honest production volume, and a window that reaches it is
#: published as truncated instead of quietly under-counted.
FETCH_LIMIT = 20000

#: Columns a progress sample reports as a total since the session started.
SAMPLE_TOTAL_COLUMNS = (
    "first_frame_ms", "playback_duration_ms", "watched_duration_ms", "hidden_duration_ms",
    "rebuffer_count", "rebuffer_duration_ms", "stall_seek_ms", "stall_hidden_ms",
    "seek_resume_count", "seek_instant_count", "dropped_frames",
)
#: A claim about *this instant* rather than about the session, so it comes from the highest
#: sequence number NULL and all: a viewer who finished a seek closed that wait, and an
#: older, larger open stall must not be resurrected over it.
SAMPLE_INSTANT_COLUMNS = ("stall_open_ms", "stall_cause")
SAMPLE_TEXT_COLUMNS = ("client_platform", "error_category")

#: ``counter_evidence`` labels, from strongest claim to weakest.
CONTRACT_STATED_BUILD = "counters_stated"
CONTRACT_PARTLY_STATED = "counters_partly_stated"
CONTRACT_DEFAULT_POSSIBLE = "default_possible"
CONTRACT_SAMPLES_ONLY = "samples_only"
#: ``report_format`` cohort axis. Storage cannot tell v1 from v2 for a sealed report, so the axis
#: says so instead of splitting a fleet on a distinction nobody recorded.
FORMAT_UNRECORDED = "contract_unrecorded"
#: ``ALTER COLUMN ... DROP NOT NULL`` never ran on these (migration 0034), so a zero in one of
#: them is a measurement only where a released body states that column, or a sample reports it.
CERTIFIED_COUNTER_COLUMNS = (
    "rebuffer_count", "rebuffer_duration_ms", "seek_resume_count", "seek_instant_count",
    "dropped_frames", "retry_count",
)
#: Which counter columns a released client's own report body puts on the wire, family by family.
#: This is the only recoverable evidence that a stored 0 was counted rather than defaulted:
#: ``metrics_version`` was never stored (migration 0034 has no such column) and no counter can be
#: NULL there either - the v1 route fills the column default for an omitted counter while the v2
#: route refuses the whole report (``resolver/desktop_api.py``, ``_playback_quality_metrics``) -
#: so a stored row cannot prove which route wrote it, and guessing from the diagnostic fields a
#: row happens to fill is exactly the mistake that certified a desktop v1 row as v2. The shipped
#: sources do say what each body sends:
#:
#: * web 0.2.13 ``static/player.js``: both its bodies build every counter through
#:   ``boundedCount`` (never null; only null latencies are deleted) and the report is suppressed
#:   outright when the dropped-frame sample is missing, so a web 0 was counted;
#: * Android 0.1.121 and TV 0.1.125/0.1.127 ``AdultHubDto.PlaybackQualityReportDto``: the counters
#:   are non-nullable with the Retrofit ``Json { encodeDefaults = true }`` of
#:   ``AdultHubClientManager``, so a 0 is on the wire even when it equals the property default;
#: * Desktop 0.2.104/0.2.105 ``crates/client/src/adult_hub/quality.rs``: ``rebuffer_count``,
#:   ``rebuffer_duration_ms`` and ``seek_resume_count`` are plain integers, but
#:   ``seek_instant_count``, ``dropped_frames`` and ``retry_count`` are ``Option`` with
#:   ``skip_serializing_if = "Option::is_none"``, so an unmeasured one is absent from the body and
#:   arrives as the column default - that 0 is not a measurement, while the first three still are.
#:
#: A family that is not listed (``unknown``, or a row naming no platform at all) proves nothing
#: about its zeros, and none of them is summed. The partial entry is desktop's, and it is the
#: reason the rule is per column: refusing a whole desktop row would also discard the rebuffer
#: zeros that client did count.
RELEASED_V1_STATED_COUNTERS = {
    "web": frozenset(CERTIFIED_COUNTER_COLUMNS),
    "android": frozenset(CERTIFIED_COUNTER_COLUMNS),
    "android_tv": frozenset(CERTIFIED_COUNTER_COLUMNS),
    "desktop": frozenset({"rebuffer_count", "rebuffer_duration_ms", "seek_resume_count"}),
}

#: The number after these tokens is the *application* version. A transport engine (okhttp,
#: Chrome, mpv) is not one, and inventing a version would split cohorts that never differed.
#: The spaced spellings are what the released players actually put on the wire: the Android
#: clients build ``"${CLIENT_NAME}/${VERSION_NAME} (${DEVICE_NAME})"`` with ``CLIENT_NAME``
#: ``"Adult Hub TV"``/``"Adult Hub Mobile"``, and the web gateway forwards the browser UA,
#: which carries no application token at all and therefore stays ``unknown``.
APP_VERSION_TOKENS = ("adulthubtv", "adult-hub-tv", "adult hub tv", "adult hub mobile",
                      "adulthub-desktop", "adult-hub-desktop", "adulthub")
#: Which product each token above names, read off the released sources rather than inferred:
#: ``CLIENT_NAME`` is ``"Adult Hub TV"``/``"Adult Hub Mobile"`` in ``app/build.gradle.kts`` of
#: every tagged ``v0.1.*`` Android release and reaches the wire through
#: ``PlayerManager.setUserAgent``, ``"AdultHub-Desktop"`` is ``playback_quality_user_agent`` of
#: desktop PR #58 and a bare ``"AdultHub"`` is ``QUALITY_USER_AGENT`` of web PR #14 - the two
#: last on the sealed quality report only. No released Android build ever sent a bare
#: ``"AdultHub/"`` (checked with ``git log --all -S``), so a version may only be booked to the
#: family its own name states.
APP_VERSION_FAMILIES = {"adulthubtv": "android_tv", "adult-hub-tv": "android_tv",
                        "adult hub tv": "android_tv", "adult hub mobile": "android",
                        "adulthub-desktop": "desktop", "adult-hub-desktop": "desktop",
                        "adulthub": "web"}
ENGINE_TOKENS = ("okhttp", "chrome", "firefox", "safari", "mpv", "curl", "python-requests",
                 "tauri", "reqwest")
#: The same vocabulary the offline tool and the ``B7.2`` provenance query used, so harness
#: traffic cannot reach the viewer baseline through either path.
SYNTHETIC_TOKENS = ("test", "pytest", "curl", "python", "synthetic", "fixture", "probe",
                    "bot", "automated", "soak", "ffprobe")

#: ROADMAP "Teraz 1", regression column: for ``android_tv`` ``playback_duration_ms`` was
#: the wall clock up to 0.1.125 and a narrower watched total from 0.1.126, so a
#: seconds-per-hour figure is a different quantity on either side of that release.
WALL_CLOCK_DURATION_BEFORE = {"android_tv": (0, 1, 126)}

_VERSION_PARTS = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")
#: The shape a released client build has. Every version a released client ever announced is
#: three dotted numbers: ``versionName`` of all 62 Android tags (0.1.61 … 0.1.128), ``VERSION``
#: of every web tag (0.2.3 … 0.2.13) and ``workspace.package`` of all 75 desktop tags
#: (0.2.5 … 0.2.105). A single number, a bare ``major.minor`` or a non-numeric part is prose,
#: an engine build or a typed-in string, so it must not become a cohort - and the bound keeps
#: ``99999999999999999999.1.1`` out of a release column while leaving real headroom.
_APP_VERSION_SHAPE = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}")


# ----------------------------------------------------------------- scalar helpers

def _num(value: Any) -> Optional[int]:
    """NULL-safe non-negative integer; a bool or a negative is not a measurement."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value >= 0 else None
    return None


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _lower(value: Any) -> str:
    return _text(value).lower()


def _epoch(value: Any) -> Optional[float]:
    """Epoch seconds out of a datetime, an epoch, or an ISO-8601 instant."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        when = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return round(when.timestamp(), 3)
    if isinstance(value, (int, float)):
        return round(float(value), 3)
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    when = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return round(when.timestamp(), 3)


def iso_utc(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def sql_bound(value: Any) -> Optional[datetime]:
    """A window bound shaped the way the released tables can compare against it.

    ``ts`` is ``timestamptz``: an epoch number arrives as ``double precision`` and
    ``ts >= $1`` has no operator, so a bound only becomes usable at the driver boundary. The
    aggregation core keeps its epoch arithmetic.
    """
    epoch = _epoch(value)
    return None if epoch is None else datetime.fromtimestamp(epoch, tz=timezone.utc)


def _sum_stated(values: Iterable[Optional[int]]) -> Optional[int]:
    """Add only what was measured: an all-``None`` input is no data, not zero."""
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _coverage(part: int, whole: int) -> Optional[float]:
    return round(part / whole, 4) if whole > 0 else None


def _ratio(numerator: Optional[float], denominator: Optional[float]) -> Optional[float]:
    if numerator is None or denominator is None or float(denominator) <= 0.0:
        return None
    return round(float(numerator) / float(denominator), 4)


# ------------------------------------------------------------------ attribution

def _stated_ua(user_agent: Any) -> str:
    """Lowercased UA with the ``usage_stats`` device-label frame removed.

    ``record_usage_event`` stores ``"{device_name} · {UA}"`` in the very column the version is
    read from, and ``device_name`` is free text a client picks at login (cross §5 B4). Only what
    follows the last separator can be the transport's own header, so a label cannot donate a
    release. A label carried with no header at all leaves no separator to split on and stays
    unreadable as a version - which is why a claim still has to agree with a second signal.
    """
    return _lower(user_agent).rpartition(" · ")[2]


def _stated_apps(user_agent: Any) -> tuple[frozenset[str], frozenset[str]]:
    """``(families, versions)`` that application tokens name in *user_agent*.

    One owner for the whole reading rule, so a version and the family it belongs to can never
    be parsed apart and disagree about what a header said.
    """
    ua = _stated_ua(user_agent)
    if not ua:
        return frozenset(), frozenset()
    families: set[str] = set()
    versions: set[str] = set()
    for token in APP_VERSION_TOKENS:
        index = ua.find(token)
        while index >= 0:
            # A token is a name, not a fragment: the character before it must delimit a
            # word, or "adulthub" would read the version out of "adulthubtv/…".
            if index == 0 or not (ua[index - 1].isalnum() or ua[index - 1] in "-_"):
                tail = ua[index + len(token):]
                if tail.startswith("/"):
                    candidate = tail[1:].split()[0].strip("(),;")
                    if _APP_VERSION_SHAPE.fullmatch(candidate):
                        families.add(APP_VERSION_FAMILIES[token])
                        versions.add(candidate)
            next_index = ua.find(token, index + 1)
            index = next_index if next_index > index + len(token) else -1
    return frozenset(families), frozenset(versions)


def client_version_of(user_agent: Any) -> tuple[str, str]:
    """``(version, source)``: the released tables carry no version column.

    ``unknown`` with a named source is the honest answer, and it is what keeps a
    before/after split honest - a cohort whose sessions cannot be attributed to a release
    is reported apart rather than pooled into one side of it.
    """
    ua = _stated_ua(user_agent)
    families, versions = _stated_apps(user_agent)
    if len(versions) == 1 and len(families) == 1:
        return next(iter(versions)), "user_agent"
    if versions or families:
        # One header naming two released builds - or two products - is a rewritten or forged
        # UA, not evidence, and no tie-break (newest, majority) may rescue it.
        return "unknown", "conflict"
    return "unknown", "engine_only" if any(t in ua for t in ENGINE_TOKENS) else "absent"


def version_family_of(user_agent: Any) -> Optional[str]:
    """The single product a header names for its version, or ``None`` when it names none."""
    families, versions = _stated_apps(user_agent)
    return next(iter(families)) if len(families) == 1 and len(versions) == 1 else None


def _claim_conflicts(platform: Any, platform_source: Any, user_agent: Any) -> bool:
    """Whether a header's version claim contradicts what else the row says about the product.

    A media row booked to this session by its own identifier is written by the *player*, while
    the session's platform comes from the report's ``client_platform`` field or from a sample -
    independent statements. When they name different products, one session is being described by
    two clients (an identifier reused across apps, or a device label made to look like a build),
    so the version is not known. When the platform itself was read out of the same header there
    is nothing to contradict it, and an unknown platform is not a contradiction either.
    """
    if platform_source == "user_agent" or not platform or platform == "unknown":
        return False
    stated = version_family_of(user_agent)
    return stated is not None and stated != platform


def _version_tuple(version: str) -> Optional[tuple[int, int, int]]:
    match = _VERSION_PARTS.match(version.strip())
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor or 0), int(patch or 0)


def duration_definition(platform: Any, version: Any) -> str:
    """Which quantity ``playback_duration_ms`` is for this cohort, or ``unknown``."""
    floor = WALL_CLOCK_DURATION_BEFORE.get(_lower(platform))
    if floor is None:
        return "unspecified"
    parsed = _version_tuple(_text(version))
    if parsed is None:
        return "unknown"
    return "wall_clock" if parsed < floor else "watched_only"


def origin_of(user_agent: Any) -> str:
    """``synthetic`` for harness traffic, ``viewer`` for a released client, else ``unknown``.

    The user agent is the one provenance signal the released schema keeps, so it is the
    only basis for the split; anything that is neither a known client family nor a known
    harness stays ``unknown`` rather than being assumed real.

    Only the header frame of that column is read, for the same reason a login label may not donate
    a version or a platform (cross-result §5 B4): ``device_name`` is free text a person types at
    login, and a viewer who named a screen "Roku test box" is a viewer. A harness is still
    separated by its own transport - every automation in this repository posts ``python-requests``
    or ``python-httpx``, which survives the split - and a label carried with no header at all
    leaves nothing else to read, so it still classifies on its own wording.
    """
    ua = _stated_ua(user_agent)
    if not ua:
        return "unknown"
    if any(token in ua for token in SYNTHETIC_TOKENS):
        return "synthetic"
    clients = APP_VERSION_TOKENS + ENGINE_TOKENS + ("mozilla",)
    return "viewer" if any(token in ua for token in clients) else "unknown"


def platform_of(explicit: Any, user_agent: Any, sample_platform: Any = None) -> tuple[str, str]:
    """Delegate to the released inference, and say which evidence answered.

    The stored column reads ``"{device_name} · {User-Agent}"`` (``usage_stats.client_from_request``)
    and ``device_name`` is free login text, so only what follows the separator is allowed to file a
    session under a product - otherwise the same label that must not donate a version (cross-result
    §5 B4) would silently move the whole cohort.
    """
    if _lower(explicit):
        return infer_client_platform(explicit, None), "report"
    if _lower(sample_platform):
        return infer_client_platform(sample_platform, None), "sample"
    inferred = infer_client_platform(None, _stated_ua(user_agent))
    return inferred, "user_agent" if inferred != "unknown" else "absent"


# -------------------------------------------------- in-playback sample folding

def _latest_stated(ordered: Sequence[dict[str, Any]], column: str,
                   *, nulls_ok: bool = False) -> Any:
    """Value of the highest ``report_seq`` that stated ``column`` (or of the last row)."""
    for row in reversed(ordered):
        value = row.get(column)
        if nulls_ok or value is not None:
            return value
    return None


def collapse_progress_samples(
    rows: Iterable[dict[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Fold each session's cumulative samples into one set of numbers.

    Keyed on ``(device_id, session_id)`` - the released primary key without the sequence
    number - so a session contributes exactly one entry however many rows landed, in
    whatever order, and however often a client retransmitted one. Nothing is added up and
    nothing is raised to a maximum: a quantity is what the client last stated it to be,
    and a quantity no sample ever stated stays ``None``. A sparse first sample after a
    player restart therefore erases nothing an earlier sample had measured.
    """
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        session_id = _text(row.get("session_id"))
        if not session_id:
            continue
        grouped.setdefault((_text(row.get("device_id")), session_id), []).append(row)

    folded: dict[tuple[str, str], dict[str, Any]] = {}
    for key, samples in grouped.items():
        ordered = sorted(samples, key=lambda row: _num(row.get("report_seq")) or 0)
        stamps = [value for value in (_epoch(row.get("ts")) for row in ordered)
                  if value is not None]
        entry: dict[str, Any] = {
            "samples": len(ordered),
            "report_seq": _num(ordered[-1].get("report_seq")),
            "started": any(bool(row.get("started")) for row in ordered),
            "first_ts_epoch": min(stamps) if stamps else None,
            "ts_epoch": max(stamps) if stamps else None,
        }
        for column in SAMPLE_TOTAL_COLUMNS:
            entry[column] = _num(_latest_stated(ordered, column))
        for column in SAMPLE_TEXT_COLUMNS:
            entry[column] = _lower(_latest_stated(ordered, column)) or None
        for column in SAMPLE_INSTANT_COLUMNS:
            entry[column] = _latest_stated(ordered, column, nulls_ok=True)
        folded[key] = entry
    return folded


# ------------------------------------------------------------ session assembly

def _denominator(sample: Optional[dict[str, Any]],
                 report: Optional[dict[str, Any]]) -> tuple[Optional[int], str]:
    """The honest clock for one session, plus the name of what that clock is.

    A watched total (samples only) beats the wall clock: the wall clock contains pauses
    and hidden-tab time, so seconds of stall measured against it are understated - and the
    report has to say which of the two a reader is looking at.
    """
    watched = _num((sample or {}).get("watched_duration_ms"))
    if watched is not None and watched >= 1000:
        return watched, "watched_only"
    wall = _num((sample or {}).get("playback_duration_ms"))
    if wall is None:
        wall = _num((report or {}).get("playback_duration_ms"))
    if wall is not None and wall >= 1000:
        return wall, "wall_clock"
    return None, "no_data"


def _merge_total(report_value: Any, sample_value: Any) -> Optional[int]:
    """One total since the session started, out of the two places that may state it.

    The larger, never the sum: the sealed report and the last sample repeat the same
    seconds, and the released first-write rule can have left either of them the poorer
    claim about the session.
    """
    values = [value for value in (_num(report_value), _num(sample_value)) if value is not None]
    return max(values) if values else None


def _server_slice(session: dict[str, Any], events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Server-side bytes for one session, with cancellations and prewarms kept apart."""
    media = [row for row in events if row.get("kind") == KIND_PLAYBACK]
    cancelled = [row for row in media if _num(row.get("status")) == STATUS_CANCELLED]
    served = [row for row in media if (_num(row.get("status")) or 0) < 400]
    all_media_bytes = _sum_stated([row.get("bytes_sent") for row in media]) or 0
    return {
        "server_events": len(events),
        "media_requests": len(media),
        "media_bytes": _sum_stated([row.get("bytes_sent") for row in served]) or 0,
        "media_bytes_with_errors": all_media_bytes,
        "cancelled_requests": len(cancelled),
        "cancelled_bytes": _sum_stated([row.get("bytes_sent") for row in cancelled]) or 0,
        "overload_events": sum(1 for row in media if _num(row.get("status"))
                               in _SERVER_OVERLOAD_STATUSES),
        "prewarm_bytes": _sum_stated([row.get("bytes_sent") for row in events
                                      if row.get("kind") == KIND_PREWARM]) or 0,
        "ttfb_max_ms": max((_num(row.get("start_ms")) for row in events
                            if _num(row.get("start_ms")) is not None), default=None),
        "correlated_by": session["correlated_by"],
    }


def _correlated_events(session: dict[str, Any], events: Sequence[dict[str, Any]],
                       *, shared_identifier: bool) -> tuple[list[dict[str, Any]], str]:
    """What one session's attributed rows say about how they were matched.

    The released ``attribute_usage_rows`` is the single rule for the attachment itself: a
    session identifier wins outright, only a row that confirms the session on device or film
    may be attached by proximity, and a row two parallel sessions could both take is booked
    by neither. An attachment made by proximity is still not an identifier-confirmed one, so
    the report names the difference.
    """
    if shared_identifier:
        # More than one session carries this identifier, so a row that names no device and no
        # film cannot be placed after the fact however honestly it was labelled at the time.
        # Only what confirms this session stays; the rest belongs to no session here.
        events = [row for row in events
                  if usage_row_ownership(row, device_id=session["device_id"],
                                         video_id=session.get("video_id")) == "own"]
    identified = [row for row in events if _text(row.get("playback_session_id"))
                  == session["session_id"]]
    label = "_shared" if shared_identifier else ""
    if identified and len(identified) == len(events):
        return events, f"session_id{label}"
    if identified:
        return events, f"session_id_plus_window{label}"
    return events, "window_only" if events else "none"


def _linked_row_evidence(session: dict[str, Any],
                         events: Sequence[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """``(products, versions)`` stated by the media rows booked to *this* session alone.

    A row qualifies only when it states the session's own identifier; a header that names two
    builds or two products contributes the contradiction, not a candidate.
    """
    families: set[str] = set()
    found: set[str] = set()
    own = _text(session.get("session_id"))
    for row in events:
        stated = _text(row.get("playback_session_id"))
        if not stated or stated != own:
            continue
        version, source = client_version_of(row.get("user_agent"))
        if source == "conflict":
            families.add("conflict")
        elif source == "user_agent":
            families.add(version_family_of(row.get("user_agent")) or "unknown")
            found.add(version)
    return families, found


def version_from_linked_usage(session: dict[str, Any],
                              events: Sequence[dict[str, Any]]) -> tuple[str, str]:
    """Version read off the media rows of *this* session, or ``("", ...)`` when there is none.

    A sealed report was the only row ever asked for a version, and no released client puts
    one in it - the Android players state their build on the media request instead
    (``PlayerManager.kt`` sets ``"${CLIENT_NAME}/${VERSION_NAME} (${DEVICE_NAME})"`` on the
    data source). The media row is the released carrier; this reads it, it does not
    look for one.

    A row qualifies only when it was booked for this session alone by ``attribute_usage_rows``
    *and* states this session's identifier - the trusted, consistent ``sid + device`` pair;
    ``_linked_row_evidence`` collects exactly those. A row reached by film, by time window or by
    device alone is never a source: two viewers of one film share those signals, so such a row
    belongs to nobody or to both, and naming a version from it would move sessions between cohorts
    on a guess. Sessions whose identifier more than one owner carries are excluded outright.

    A row that names a *different product* than the session does is not a row of this session's
    client either - it is a contradiction, and it is reported as one instead of being dropped,
    because quietly keeping the surviving rows would turn a reused identifier into a confident
    cohort. Versions that disagree - within one header, across the session's rows, or between
    this session's report and its media rows - stay ``conflict`` rather than being resolved by
    majority, by recency or by preferring the report.
    """
    if session.get("identifier_shared"):
        return "", "identifier_shared"
    families, found = _linked_row_evidence(session, events)
    # The session's platform and its media rows are independent statements about the product;
    # when they name different ones, this is not one client's build but an identifier reused
    # across apps (or a device label made to look like a release).
    platform = session.get("platform")
    foreign = bool(platform and platform != "unknown" and families - {platform})
    stated_by_report = _text(session.get("client_version"))
    if stated_by_report and stated_by_report != "unknown":
        # The sealed report already named a build; media rows can only confirm or contradict it.
        if foreign or (found and found != {stated_by_report}):
            return "unknown", "conflict"
        return "", "report_states"
    if foreign or "conflict" in families or len(found) > 1:
        return "unknown", "conflict"
    if len(found) == 1:
        return found.pop(), "linked_usage"
    return "", "no_stated_app_ua"


#: Which owner each table names beside a session identifier. No released column ties the
#: identifier to any of them - the player invents the string - so the same value carried by two
#: devices, two films or two clients is a collision, not one session, and cannot be read back as
#: one. ``user_agent`` separates two people using one film on one identifier; usage rows do not
#: carry it, and an unstated owner claims nothing.
_OWNER_COLUMNS = ("device_id", "video_id", "user_agent")


def _shared_session_identifiers(*row_sets: Sequence[dict[str, Any]]) -> set[str]:
    """Identifiers that more than one device, film or client carries in this window."""
    claimed: dict[tuple[str, str], set[str]] = {}
    for rows in row_sets:
        for row in rows:
            identifier = _text(row.get("session_id") or row.get("playback_session_id"))
            if not identifier:
                continue
            for column in _OWNER_COLUMNS:
                owner = _text(row.get(column))
                if owner:
                    claimed.setdefault((identifier, column), set()).add(owner)
    return {identifier for (identifier, _), owners in claimed.items() if len(owners) > 1}


#: Totals since the session started, so a second report of one session repeats them and the
#: merge must take the larger number, never the sum.
_QUALITY_TOTAL_COLUMNS = (
    "first_frame_ms", "rebuffer_count", "rebuffer_duration_ms", "seek_resume_count",
    "seek_resume_avg_ms", "seek_instant_count", "dropped_frames", "retry_count",
    "playback_duration_ms", "post_cancel_bytes", "bitrate_bps",
)


def _fold_repeated_reports(rows: Sequence[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """One report per ``(device_id, session_id)``, merged the way the released row merges.

    The table keys on that pair, so an export holding two reports of one session is a replay
    or a re-delivery rather than two sessions. They are folded with the same monotone rules
    ``record_playback_quality_event`` uses - the larger total, the first value that filled a
    gap, ``started`` as the union - so a replayed read can neither double a session nor
    depend on the order the rows arrived in.
    """
    folded: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda item: (_epoch(item.get("ts")) or 0.0,
                                              _text(item.get("session_id")))):
        session_id = _text(row.get("session_id"))
        if not session_id:
            continue
        key = (_text(row.get("device_id")), session_id)
        earlier = folded.get(key)
        if earlier is None:
            folded[key] = dict(row)
            continue
        merged = dict(earlier)
        for name, value in row.items():
            if name in _QUALITY_TOTAL_COLUMNS:
                high, low = (_num(value), _num(merged.get(name)))
                merged[name] = max([v for v in (high, low) if v is not None], default=None)
            elif name == "started":
                merged[name] = bool(value) or bool(merged.get(name))
            elif merged.get(name) is None:
                merged[name] = value
        folded[key] = merged
    return folded


def _recover_session_version(session: dict[str, Any],
                             events: Sequence[dict[str, Any]]) -> None:
    """Book the session's version on the evidence of its own rows, and label which answered.

    Which row answered - the sealed report, this same client's media rows, a conflict between
    them, or nothing at all - travels apart from the version itself, because a version read off a
    media row is a weaker provenance than one the client stated in its own report.
    """
    recovered, provenance = version_from_linked_usage(session, events)
    if session["version_source"] == "conflict":
        # The report's own header already contradicts the product this session is filed under. No
        # recovery pass unmakes that, and a weaker label would hide that the row said two
        # different things about itself.
        recovered, provenance = "unknown", "conflict"
    if provenance == "linked_usage":
        session["client_version"] = recovered
        session["version_source"] = "user_agent"
    elif provenance == "conflict":
        # Two statements about one session name different builds or different products. Reporting
        # the stronger one anyway would put the session in a cohort it may never have been in, so
        # a contradiction leaves the version unknown.
        session["client_version"] = "unknown"
        session["version_source"] = "conflict"
    session["version_provenance"] = provenance
    # Which quantity the denominator measures travels with the build it was read off, so it is
    # recomputed here rather than kept from the label the version still had on entry: a session
    # whose build was retracted to ``unknown`` may not publish ``watched_only``, because that
    # definition is a claim about a release this cohort no longer attributes itself to.
    session["duration_definition"] = duration_definition(
        session["platform"], session["client_version"])


def measurement_sessions(
    quality_rows: Sequence[dict[str, Any]],
    samples: dict[tuple[str, str], dict[str, Any]],
    usage_rows: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """One measurement row per playback session, from the report, the samples, or both."""
    playback_usage = []
    for row in usage_rows:
        # Scans are background traffic and are never attached to a session denominator.
        # The released correlator reads ``ts_epoch``, which the raw table column is not, so
        # a row arriving in table shape is normalised here rather than silently missing its
        # window match.
        if row.get("kind") == KIND_SCAN:
            continue
        if row.get("ts_epoch") is None and row.get("ts") is not None:
            row = {**row, "ts_epoch": _epoch(row["ts"])}
        playback_usage.append(row)
    # ``user_agent`` is read for the version of a session, never as an owner beside an
    # identifier: the media row and the sealed report of one TV legitimately name different
    # clients (the player and the engine that posts the report), and treating that as a
    # collision would silently widen ``identifier_shared`` across the released fleet.
    sampled = [{"session_id": session_id, "device_id": device_id}
               for device_id, session_id in samples]
    shared = _shared_session_identifiers(
        quality_rows, [{key: value for key, value in row.items() if key != "user_agent"}
                       for row in playback_usage], sampled)
    reports = _fold_repeated_reports(quality_rows)
    bases: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for key in sorted(reports):
        bases[key] = _session_base(key, reports[key], samples.get(key),
                                   shared_identifier=key[1] in shared)
        order.append(key)
    for key in sorted(set(samples) - set(bases)):
        # A session the player never got to seal still has a denominator and still
        # belongs in the baseline - leaving it out is how the 27.12 incident went unseen.
        bases[key] = _session_base(key, None, samples[key],
                                   shared_identifier=key[1] in shared)
        order.append(key)
    # One attribution pass over the whole window: a row that two parallel sessions can both
    # name is booked by neither, so one transfer cannot inflate two cohorts.
    attributed = attribute_usage_rows(playback_usage, {
        key: {"session_id": row["session_id"], "device_id": row["device_id"],
              "video_id": row["video_id"], "ended_epoch": row["ts_epoch"],
              "duration_ms": row["denominator_ms"]} for key, row in bases.items()})
    rows: list[dict[str, Any]] = []
    for key in order:
        session = bases[key]
        events, correlated_by = _correlated_events(session, attributed.get(key, []),
                                                   shared_identifier=session["identifier_shared"])
        session["correlated_by"] = correlated_by
        session.update(_server_slice(session, events))
        _recover_session_version(session, events)
        rows.append(session)
    return rows


def _report_contract(platform: Any) -> tuple[str, frozenset[str]]:
    """``(evidence label, counter columns whose stored zero this family's v1 body states)``.

    No version claim is made, because storage cannot support one: see
    ``RELEASED_V1_STATED_COUNTERS``. An unknown family states nothing.
    """
    stated = RELEASED_V1_STATED_COUNTERS.get(_lower(platform))
    if stated is None:
        return CONTRACT_DEFAULT_POSSIBLE, frozenset()
    if stated == frozenset(CERTIFIED_COUNTER_COLUMNS):
        return CONTRACT_STATED_BUILD, stated
    return CONTRACT_PARTLY_STATED, stated


def _session_base(key: tuple[str, str], report: Optional[dict[str, Any]],
                  sample: Optional[dict[str, Any]], *,
                  shared_identifier: bool) -> dict[str, Any]:
    device_id, session_id = key
    report = report or {}
    sample = sample or {}
    user_agent = report.get("user_agent")
    platform, platform_source = platform_of(
        report.get("client_platform"), user_agent, sample.get("client_platform"))
    version, version_source = client_version_of(user_agent)
    if version != "unknown" and _claim_conflicts(platform, platform_source, user_agent):
        # The header named a build of another product than the one this session is filed under.
        version, version_source = "unknown", "conflict"
    report_epoch = _epoch(report.get("ts")) if report else None
    ts_epoch = report_epoch if report_epoch is not None else sample.get("ts_epoch")
    sealed = bool(report)
    contract, stated_columns = _report_contract(platform) if sealed else ("", frozenset())
    # Whether a 0 stored against this session's report was counted by the client or invented by
    # the column default - column by column, because desktop ships one body that states three of
    # these counters and skips the other three.
    untrusted_zeroes = [column for column in CERTIFIED_COUNTER_COLUMNS
                        if sealed and column not in stated_columns
                        and _num(report.get(column)) == 0]
    denominator_ms, denominator_basis = _denominator(sample or None, report or None)

    session: dict[str, Any] = {
        "device_id": device_id,
        "session_id": session_id,
        "video_id": report.get("video_id"),
        "ts_epoch": ts_epoch,
        "has_report": sealed,
        "has_samples": bool(sample),
        "samples": int(sample.get("samples") or 0),
        "report_seq": sample.get("report_seq"),
        "started": bool(report.get("started")) or bool(sample.get("started")),
        "platform": platform,
        "platform_source": platform_source,
        "client_version": version,
        "version_source": version_source,
        # Only a fallback: every session leaves the attribution pass below with its own
        # provenance. A report that states a version needs no media row to name one.
        "version_provenance": "report_states" if version != "unknown" else "no_linked_rows",
        "origin": origin_of(user_agent),
        # A sealed report is labelled by what storage can say about it, which is that the route
        # was never recorded; a session that only ever sampled has no report to attribute.
        "report_format": (FORMAT_UNRECORDED if sealed else "samples_only"),
        "counter_evidence": contract or CONTRACT_SAMPLES_ONLY,
        "identifier_shared": shared_identifier,
        # Which zeros the report refused to treat as measurements, published rather than dropped
        # so a reader can see what a cohort's sums are missing and why.
        "untrusted_zero_columns": untrusted_zeroes,
        # A progress sample states each of its own numbers (the sample route keeps an absent
        # quantity NULL, never a 0), whatever the sealed report of the same session was; a
        # report-only session is certified only where its family's body states every counter.
        "counters_certified": bool(sample) or (sealed and not untrusted_zeroes),
        "denominator_ms": denominator_ms,
        "denominator_basis": denominator_basis,
        "duration_definition": duration_definition(platform, version),
        "video_stated": report.get("video_id") is not None,
        "buffer_profile": _lower(report.get("buffer_profile")) or None,
        "bitrate_bps": _num(report.get("bitrate_bps")),
        # No released player reports this field: the number in the column is the transfer the
        # server booked against the identifier. An identifier two sessions carry therefore
        # cannot say whose transfer it was, and a shared booking must not be read as one
        # session's. A session that owns its identifier keeps the value, a real 0 included.
        "post_cancel_bytes": (None if shared_identifier
                              else _num(report.get("post_cancel_bytes"))),
        "error_category": (_lower(report.get("error_category"))
                           or _lower(sample.get("error_category")) or None),
        "stall_open_ms": _num(sample.get("stall_open_ms")),
        "stall_cause": sample.get("stall_cause"),
    }
    for column in SAMPLE_TEXT_COLUMNS:
        session.setdefault(column, sample.get(column))
    for column in SAMPLE_TOTAL_COLUMNS:
        if column in ("first_frame_ms", "playback_duration_ms"):
            continue
        session[column] = _num(sample.get(column))
    session["first_frame_ms"] = _merge_total(report.get("first_frame_ms"),
                                             sample.get("first_frame_ms"))
    session["seek_resume_avg_ms"] = _num(report.get("seek_resume_avg_ms"))
    for column in CERTIFIED_COUNTER_COLUMNS:
        # A value above zero needs no contract evidence at all: the column default is 0, so only
        # a client that counted something can have written a larger number. Dropping it would
        # throw away a measurement. A zero needs the evidence of its own column, and a
        # sample-stated value always carries it because the sample route stores "not observed" as
        # NULL rather than as 0.
        values = [sample.get(column)] if sample else []
        report_value = _num(report.get(column)) if sealed else None
        if report_value is not None and (report_value > 0 or column in stated_columns):
            values.append(report_value)
        present = [value for value in (_num(item) for item in values) if value is not None]
        session[column] = max(present) if present else None
    rebuffer_ms = session["rebuffer_duration_ms"]
    hidden_stall_ms = session["stall_hidden_ms"]
    session["stall_delivery_ms"] = (
        max(0, rebuffer_ms - (hidden_stall_ms or 0)) if rebuffer_ms is not None else None)
    return session


# ------------------------------------------------------------------ aggregation

def _values(sessions: Sequence[dict[str, Any]], column: str) -> list[int]:
    return [value for value in (_num(row.get(column)) for row in sessions)
            if value is not None]


def _latency(sessions: Sequence[dict[str, Any]], column: str) -> dict[str, Any]:
    """p50/p95 with the count behind them, and ``None`` (never 0) when nothing was measured.

    ``stated_zero`` is published because a v1 row's zero may be the column default rather
    than a measurement: a reader of ``p50 = 0`` has to be able to see that.
    """
    values = _values(sessions, column)
    certified = _values([row for row in sessions if row["counters_certified"]], column)
    return {
        "p50": _percentile(values, 0.5),
        "p95": _percentile(values, 0.95),
        "samples": len(values),
        "samples_certified": len(certified),
        "stated_zero": sum(1 for value in values if value == 0),
        "sessions": len(sessions),
    }


def _stalls(sessions: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Stall seconds on three axes that are never added together, plus their causes.

    ``seek``, ``hidden`` and ``delivery`` answer different questions: waiting for a seek
    the viewer asked for, waiting in a tab nobody was watching, and waiting for bytes on a
    film that was on screen. Summing them reports one number for three causes.
    """
    open_sessions = [row for row in sessions if _num(row.get("stall_open_ms")) is not None]
    causes: dict[str, int] = {}
    for row in open_sessions:
        cause = _text(row.get("stall_cause")) or "unstated"
        causes[cause] = causes.get(cause, 0) + 1
    categories: dict[str, int] = {}
    for row in sessions:
        if row.get("error_category"):
            categories[row["error_category"]] = categories.get(row["error_category"], 0) + 1
    return {
        "seek_ms": _sum_stated(_values(sessions, "stall_seek_ms")),
        "hidden_ms": _sum_stated(_values(sessions, "stall_hidden_ms")),
        "delivery_ms": _sum_stated(_values(sessions, "stall_delivery_ms")),
        "open_sessions": len(open_sessions),
        "open_causes": dict(sorted(causes.items())),
        "error_categories": dict(sorted(categories.items())),
        "rebuffer_sessions": sum(1 for row in sessions if (_num(row.get("rebuffer_count")) or 0) > 0),
    }


def _media(sessions: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Served media against what the reported bitrate and the denominator imply."""
    served = sum(int(row.get("media_bytes") or 0) for row in sessions)
    error_bytes = (sum(int(row.get("media_bytes_with_errors") or 0) for row in sessions)
                   - served)
    correlated = [row for row in sessions if row.get("bitrate_bps") and row.get("denominator_ms")]
    expected = sum(row["bitrate_bps"] * row["denominator_ms"] / 8000.0 for row in correlated)
    excess = served - expected
    return {
        "bytes": served,
        "requests": sum(int(row.get("media_requests") or 0) for row in sessions),
        "bytes_on_error_status": error_bytes,
        "prewarm_bytes": sum(int(row.get("prewarm_bytes") or 0) for row in sessions),
        "overload_requests": sum(int(row.get("overload_events") or 0) for row in sessions),
        "expected_bytes_proxima": round(expected) if correlated else None,
        # A proxima, not a measurement: the provider-side byte counter is only available
        # with the range probe, which is off. ROADMAP names it as such.
        "excess_bytes": round(excess) if correlated else None,
        "excess_ratio": _ratio(excess, expected) if correlated else None,
        "basis": "bitrate_x_denominator_proxima",
        "sessions_with_bitrate": len(correlated),
        "sessions_correlated": sum(1 for row in sessions if row.get("server_events")),
    }


def _cancellation(sessions: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Transfer after cancellation, as the client reported it and as the server saw it."""
    stated = [row for row in sessions if _num(row.get("post_cancel_bytes")) is not None]
    return {
        "sessions_reporting_post_cancel": len(stated),
        "post_cancel_bytes": _sum_stated([row.get("post_cancel_bytes") for row in stated]),
        "cancelled_requests": sum(int(row.get("cancelled_requests") or 0) for row in sessions),
        "cancelled_bytes": sum(int(row.get("cancelled_bytes") or 0) for row in sessions),
        "sessions_with_cancelled_request": sum(1 for row in sessions
                                               if int(row.get("cancelled_requests") or 0)),
    }


def _shape(sessions: Sequence[dict[str, Any]], denominated: int) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for row in sessions:
        counts[row["device_id"]] = counts.get(row["device_id"], 0) + 1
    largest = max(counts.values()) if counts else 0
    share = _ratio(largest, len(sessions))
    return {
        "devices": len(counts),
        "largest_device_share": share,
        # A cohort with no denominated session measured nothing, which fails the criterion
        # rather than leaving it unanswered.
        "denominated_sessions_at_least_min": denominated >= MIN_DENOMINATED_SESSIONS,
        "single_device_risk": None if share is None else share > MAX_DEVICE_SHARE,
    }


def _distribution(values: Iterable[Any]) -> dict[str, int]:
    """How many rows carried each label, smallest label first - a count, never a sample."""
    counts: dict[str, int] = {}
    for value in values:
        label = str(value) if value not in (None, "") else "no_data"
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items()))


def _dominant(values: Sequence[str]) -> str:
    """The one label a cohort shares, or ``mixed`` - a mixed cohort is not comparable."""
    unique = set(values) or {"no_data"}
    return next(iter(unique)) if len(unique) == 1 else "mixed"


def _cohort_block(sessions: list[dict[str, Any]], label: dict[str, Any]) -> dict[str, Any]:
    denominated = [row for row in sessions if row.get("denominator_ms")]
    denominator_ms = _sum_stated([row["denominator_ms"] for row in denominated])
    hours = denominator_ms / 3_600_000.0 if denominator_ms else None
    certified = [row for row in sessions if row["counters_certified"]]
    # Every session value is already the honest one: a counter nobody stated is ``None`` on the
    # row, so the sums must not filter by certification a second time - that would discard the
    # non-zero counters of a row whose contract cannot be recovered, which are measurements.
    rebuffer_count = _sum_stated(_values(sessions, "rebuffer_count"))
    seek_resume = _sum_stated(_values(sessions, "seek_resume_count"))
    seek_instant = _sum_stated(_values(sessions, "seek_instant_count"))
    return {
        **label,
        "sessions": len(sessions),
        "sessions_with_denominator": len(denominated),
        "denominator_basis": _dominant([row["denominator_basis"] for row in sessions]),
        "duration_definition": _dominant([row["duration_definition"] for row in sessions]),
        # Whether this cohort's version came from its own reports or from media rows booked
        # to exactly one session; a cohort mixing the two is named, not silently pooled.
        "version_provenance": _dominant([row.get("version_provenance") or "no_linked_rows"
                                         for row in sessions]),
        "denominator_hours": round(hours, 4) if hours else None,
        "sealed_sessions": sum(1 for row in sessions if row["has_report"]),
        "open_sessions": sum(1 for row in sessions if not row["has_report"]),
        "sampled_sessions": sum(1 for row in sessions if row["has_samples"]),
        "progress_samples": sum(int(row.get("samples") or 0) for row in sessions),
        "started_sessions": sum(1 for row in sessions if row["started"]),
        "counters_certified_sessions": len(certified),
        # Which evidence certified each row, so a reader can see what the cohort's zeros rest
        # on instead of having to trust that the ingest recorded a version it never recorded.
        "counters_evidence": _distribution(row["counter_evidence"] for row in sessions),
        "first_frame": _latency(sessions, "first_frame_ms"),
        "seek_resume_avg": _latency(sessions, "seek_resume_avg_ms"),
        "seek": {"seek_resume_count": seek_resume, "seek_instant_count": seek_instant,
                 "instant_share": _ratio(seek_instant, (seek_instant or 0) + (seek_resume or 0))},
        "rebuffer": {
            "count": rebuffer_count,
            "duration_ms": _sum_stated(_values(sessions, "rebuffer_duration_ms")),
            # A cohort nobody measured has no stalls-per-hour figure; 0.0 would claim a healthy
            # fleet out of columns that were never read.
            "stalls_per_hour": (None if rebuffer_count is None
                                else compute_stalls_per_hour(rebuffer_count, denominator_ms)),
        },
        "dropped_frames": _sum_stated(_values(sessions, "dropped_frames")),
        "retry_count": _sum_stated(_values(sessions, "retry_count")),
        "hidden_duration_ms": _sum_stated(_values(sessions, "hidden_duration_ms")),
        "watched_duration_ms": _sum_stated(_values(sessions, "watched_duration_ms")),
        "stalls": _stalls(sessions),
        "media": _media(sessions),
        "cancellation": _cancellation(sessions),
        "correlation": {
            "by": _dominant([row["correlated_by"] for row in sessions
                             if row.get("server_events")]),
            "sessions_with_server_events": sum(1 for row in sessions if row.get("server_events")),
            # Rows whose session identifier was carried by more than one device or film, so the
            # reader can see how much of the cohort the report could not attribute.
            "shared_identifier_sessions": sum(1 for row in sessions if row["identifier_shared"]),
        },
        "coverage": {
            "denominator": _coverage(len(denominated), len(sessions)),
            "video_id": _coverage(sum(1 for row in sessions if row["video_stated"]), len(sessions)),
            "buffer_profile": _coverage(sum(1 for row in sessions if row["buffer_profile"]),
                                        len(sessions)),
            "counters": _coverage(len(certified), len(sessions)),
        },
        "excluded_counters": {
            "sessions": len(sessions) - len(certified),
            "columns": _distribution(
                name for row in sessions for name in row["untrusted_zero_columns"]),
            "reason": ("ingest never stored metrics_version and a counter cannot be NULL in "
                       "storage, so a stored 0 is only a measurement where the released body of "
                       "that family states that column; a counter above zero is always kept"),
        },
        **_shape(sessions, len(denominated)),
    }


def _release_side(session: dict[str, Any], cutover_epoch: Optional[float]) -> Optional[str]:
    """Which side of the release instant a session falls on, or ``None`` when none was named."""
    if cutover_epoch is None or session.get("ts_epoch") is None:
        return None
    return "after" if session["ts_epoch"] >= cutover_epoch else "before"


def _cohort_label(session: dict[str, Any], cutover_epoch: Optional[float]) -> dict[str, Any]:
    return {
        "client_platform": session["platform"],
        "client_version": session["client_version"],
        "version_source": session["version_source"],
        "origin": session["origin"],
        "report_format": session["report_format"],
        "release_side": _release_side(session, cutover_epoch),
    }


def _cohort_ref(cohort: dict[str, Any]) -> str:
    return "/".join(str(cohort.get(key) or "-") for key in (
        "client_platform", "client_version", "release_side", "origin", "report_format"))


# --------------------------------------------------------------------- background

def background_context(usage_rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Window traffic that is not a viewer session, kept out of every denominator.

    Scans are the majority of the retained bytes; a single bulk download in the same window
    is what made an earlier web cohort read 746 seconds of stall per hour. Counting them
    apart is the difference between a measurement and an artefact.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for row in usage_rows:
        kind = _text(row.get("kind")) or "unknown"
        bucket = buckets.setdefault(kind, {"events": 0, "bytes": 0, "devices": set(),
                                          "cancelled_requests": 0, "cancelled_bytes": 0,
                                          "overload_requests": 0, "error_requests": 0,
                                          "session_id_stated": 0})
        status = _num(row.get("status"))
        sent = _num(row.get("bytes_sent")) or 0
        bucket["events"] += 1
        bucket["bytes"] += sent
        if _text(row.get("device_id")):
            bucket["devices"].add(_text(row.get("device_id")))
        if status == STATUS_CANCELLED:
            bucket["cancelled_requests"] += 1
            bucket["cancelled_bytes"] += sent
        elif status is not None and status >= 400:
            bucket["error_requests"] += 1
        if status in _SERVER_OVERLOAD_STATUSES:
            bucket["overload_requests"] += 1
        if _text(row.get("playback_session_id")):
            bucket["session_id_stated"] += 1
    return _background_view({kind: {**bucket, "devices": len(bucket["devices"])}
                             for kind, bucket in buckets.items()})


def _background_view(buckets: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Shares and coverage over the per-kind totals; a missing kind stays absent."""
    total_bytes = sum(int(bucket["bytes"]) for bucket in buckets.values())
    kinds = {}
    for kind, bucket in sorted(buckets.items()):
        events = int(bucket["events"])
        kinds[kind] = {
            "events": events,
            "bytes": int(bucket["bytes"]),
            "bytes_share": _ratio(bucket["bytes"], total_bytes),
            "devices": int(bucket["devices"]),
            "cancelled_requests": int(bucket["cancelled_requests"]),
            "cancelled_bytes": int(bucket["cancelled_bytes"]),
            "overload_requests": int(bucket["overload_requests"]),
            "error_requests": int(bucket["error_requests"]),
            "session_id_stated": int(bucket["session_id_stated"]),
            "session_id_coverage": _coverage(bucket["session_id_stated"], events),
        }
    playback = kinds.get(KIND_PLAYBACK, {})
    scan = kinds.get(KIND_SCAN, {})
    coverage = playback.get("session_id_coverage")
    return {
        "kinds": kinds,
        "bytes_total": total_bytes,
        # ROADMAP "Teraz 4" is satisfied by zero overload events on playback *while* the
        # background runs, so both halves have to be published together.
        "playback_overload_events": playback.get("overload_requests"),
        "playback_cancelled_requests": playback.get("cancelled_requests"),
        "scan_background_bytes": scan.get("bytes"),
        "scan_share_of_window_bytes": scan.get("bytes_share"),
        "session_id_coverage": coverage,
        "session_id_coverage_at_least_min": (None if coverage is None
                                             else coverage >= MIN_SESSION_ID_COVERAGE),
    }


def _merge_aggregated_background(context: dict[str, Any],
                                 aggregated: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Fold exact per-kind SQL totals over kinds a bounded row read could not cover.

    Only a kind that arrived as an aggregate replaces its row-counted twin, so a scan
    volume of hundreds of thousands of rows is reported exactly and never copied into
    Python at all.
    """
    merged = {kind: {key: value for key, value in entry.items()
                     if key not in ("bytes_share", "session_id_coverage")}
              for kind, entry in context["kinds"].items()}
    for row in aggregated:
        kind = _text(row.get("kind")) or "unknown"
        merged[kind] = {
            "events": int(row.get("events") or 0),
            "bytes": int(row.get("bytes") or 0),
            "devices": int(row.get("devices") or 0),
            "cancelled_requests": int(row.get("cancelled_requests") or 0),
            "cancelled_bytes": int(row.get("cancelled_bytes") or 0),
            "overload_requests": int(row.get("overload_requests") or 0),
            "error_requests": int(row.get("error_requests") or 0),
            "session_id_stated": int(row.get("session_id_stated") or 0),
        }
    return _background_view(merged)


# ------------------------------------------------------------------------ report

def build_report(
    quality_rows: Sequence[dict[str, Any]],
    sample_rows: Sequence[dict[str, Any]],
    usage_rows: Sequence[dict[str, Any]],
    *,
    window_start: Any,
    window_end: Any,
    cutover: Any = None,
    aggregated_background: Optional[Sequence[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Fold the three released tables into the per-client baseline for one window."""
    start = _epoch(window_start)
    end = _epoch(window_end)
    cutover_epoch = _epoch(cutover)
    sessions = measurement_sessions(quality_rows, collapse_progress_samples(sample_rows),
                                    usage_rows)
    inside = [row for row in sessions
              if (start is None or (row.get("ts_epoch") or 0) >= start)
              and (end is None or (row.get("ts_epoch") or 0) < end)]

    grouped: dict[tuple, list[dict[str, Any]]] = {}
    for session in inside:
        label = _cohort_label(session, cutover_epoch)
        key = tuple(label[name] for name in ("client_platform", "client_version", "origin",
                                             "release_side", "report_format"))
        grouped.setdefault(key, []).append(session)
    cohorts = [_cohort_block(rows, _cohort_label(rows[0], cutover_epoch))
               for _, rows in sorted(grouped.items(),
                                     key=lambda item: tuple(str(part) for part in item[0]))]

    context = background_context(usage_rows)
    if aggregated_background:
        context = _merge_aggregated_background(context, aggregated_background)
    return {
        "ok": True,
        "shape": REPORT_SHAPE,
        "window": {"start": iso_utc(start), "end": iso_utc(end),
                   "hours": _ratio(end - start, 3600.0)
                   if start is not None and end is not None else None},
        "cutover": iso_utc(cutover_epoch),
        "criteria": {
            "min_denominated_sessions": MIN_DENOMINATED_SESSIONS,
            "min_session_id_coverage": MIN_SESSION_ID_COVERAGE,
            "max_single_device_share": MAX_DEVICE_SHARE,
            # The two 30s in this report are two different questions, and one number cannot answer
            # both: the roadmap counts a platform's sessions, a buffer parameter needs one
            # comparable cohort. Each is published under its own name.
            "platform_gate": (f"ROADMAP \"Teraz 1\": >= {MIN_DENOMINATED_SESSIONS} real (viewer) "
                              "sessions with a non-NULL denominator per client platform inside one "
                              "release side of this window; answered by totals.platform_gate, which "
                              "is a count and not by itself a licence to calibrate, and which a "
                              "bounded read (row_counts.truncated) reports as a floor"),
            "calibration_rule": (f"a single cohort of >= {MIN_DENOMINATED_SESSIONS} denominated "
                                 "sessions of one client build may calibrate the buffer; a cohort "
                                 "whose client_platform or client_version is the protocol's "
                                 "\"unknown\" names no build and is therefore not licensed even at "
                                 "that count, and it stays visible in cohorts and platform_gate; "
                                 "the sum of "
                                 "several cohorts may not, so totals.calibratable_cohorts stays "
                                 "cohort-shaped"),
            "stop_rule": (f"a client cohort under {MIN_DENOMINATED_SESSIONS} sessions with a "
                          "denominator may not calibrate the buffer or be compared to "
                          "another cohort"),
        },
        "totals": _window_totals(inside, cohorts, quality_rows, sample_rows, cutover_epoch),
        "background": context,
        "cohorts": cohorts,
        "comparability": _comparability(cohorts),
        "privacy": {
            "omitted": ["client_ip", "user_agent", "device_id", "session_id", "video_id",
                        "video_title"],
            "note": ("counts, sums and percentiles only; no ip, user agent or identifier, and no "
                     "client text beyond the vocabularies the ingest API enforces"),
        },
    }


def _platform_gate(sessions: Sequence[dict[str, Any]],
                   cutover_epoch: Optional[float]) -> list[dict[str, Any]]:
    """The ROADMAP "Teraz 1" question, asked the way the roadmap writes it: per platform.

    „≥30 sesji TV i ≥30 web z nie-NULL mianownikiem" counts the sessions of a platform, so a
    platform that split 25/20 across two builds has met it. That is deliberately *not* the
    calibration permission, which lives per cohort in ``totals.calibratable_cohorts``: 45 sessions
    measured on two different quantities is a count, never one figure to read a buffer parameter
    off, and adding cohorts is what would turn it into one.

    Counted off the session rows rather than by summing cohort counters, deduplicated on the
    released ``(device_id, session_id)`` key, held apart by release side so two periods of one
    window are never glued, and restricted to ``viewer`` origin so neither harness traffic nor a
    session whose carrier cannot be read contributes. What the filter dropped is published beside
    the number it dropped.
    """
    grouped: dict[tuple[str, Optional[str]], list[dict[str, Any]]] = {}
    for row in sessions:
        grouped.setdefault((row["platform"], _release_side(row, cutover_epoch)), []).append(row)
    gate = []
    for (platform, side), rows in sorted(grouped.items(),
                                         key=lambda item: (str(item[0][0]), str(item[0][1]))):
        unique = {(_text(row["device_id"]), _text(row["session_id"])): row for row in rows}
        denominated = {key: row for key, row in unique.items() if row.get("denominator_ms")}
        real = {key: row for key, row in denominated.items() if row["origin"] == "viewer"}
        devices: dict[str, int] = {}
        for row in real.values():
            devices[_text(row["device_id"])] = devices.get(_text(row["device_id"]), 0) + 1
        share = _ratio(max(devices.values()) if devices else 0, len(real))
        definitions = _distribution(row["duration_definition"] for row in real.values())
        bases = _distribution(row["denominator_basis"] for row in real.values())
        gate.append({
            "client_platform": platform,
            "release_side": side,
            "sessions": len(unique),
            "denominated_sessions": len(denominated),
            "denominated_viewer_sessions": len(real),
            "min_denominated_sessions": MIN_DENOMINATED_SESSIONS,
            "at_least_min": len(real) >= MIN_DENOMINATED_SESSIONS,
            # How much of the platform's denominator count the viewer rule refused, so a
            # gate that does not pass can be told apart from a window nobody used.
            "denominated_sessions_not_viewer": len(denominated) - len(real),
            "devices": len(devices),
            "largest_device_share": share,
            "single_device_risk": None if share is None else share > MAX_DEVICE_SHARE,
            # The build mix behind the count: the gate is per platform, the cohorts are not.
            "client_versions": _distribution(row["client_version"] for row in real.values()),
            "duration_definitions": definitions,
            "denominator_bases": bases,
            "single_duration_definition": len(definitions) == 1,
            "single_denominator_basis": len(bases) == 1,
        })
    return gate


def _names_one_build(cohort: dict[str, Any]) -> bool:
    """Whether the cohort states one client *and* one released build of that client.

    ``unknown`` is the answer the released protocol gives when nothing was stated: the ingest
    enum for ``client_platform`` (``desktop_api._PLAYBACK_QUALITY_PLATFORMS``) accepts it, and
    ``client_version_of`` returns it for a header that names no build (a pure engine header, or
    one naming two products). A cohort under either sentinel counts sessions but describes no
    release, so thirty of them are not one measurable quantity to read a buffer parameter off.
    Such cohorts stay published in ``cohorts`` and in ``totals.platform_gate`` as description.
    """
    return all(_lower(cohort.get(key)) not in ("", "unknown")
               for key in ("client_platform", "client_version"))


def _window_totals(sessions: Sequence[dict[str, Any]], cohorts: Sequence[dict[str, Any]],
                   quality_rows: Sequence[dict[str, Any]],
                   sample_rows: Sequence[dict[str, Any]],
                   cutover_epoch: Optional[float]) -> dict[str, Any]:
    viewer = [row for row in sessions if row["origin"] != "synthetic"]
    denominator_ms = _sum_stated([row["denominator_ms"] for row in sessions
                                  if row.get("denominator_ms")])
    return {
        "quality_rows": len(quality_rows),
        "sample_rows": len(sample_rows),
        "sessions": len(sessions),
        "sessions_from_samples_only": sum(1 for row in sessions if not row["has_report"]),
        "sessions_with_both": sum(1 for row in sessions
                                  if row["has_report"] and row["has_samples"]),
        "viewer_sessions": len(viewer),
        "synthetic_sessions": len(sessions) - len(viewer),
        "unknown_origin_sessions": sum(1 for row in sessions if row["origin"] == "unknown"),
        "denominated_sessions": sum(1 for row in sessions if row.get("denominator_ms")),
        "denominator_hours": round(denominator_ms / 3_600_000.0, 4) if denominator_ms else None,
        "cohorts": len(cohorts),
        # The roadmap gate, per platform and release side, and the calibration permission, per
        # cohort. Two different numbers on purpose: only the second one licenses a parameter.
        "platform_gate": _platform_gate(sessions, cutover_epoch),
        # Per cohort, per build, and only of real viewers: a harness that flooded one window with
        # 300 sessions of a stated build would pass the count above and is refused here.  The
        # build has to be named: ``unknown`` is a protocol answer for "nothing was stated", so 30
        # such sessions count real viewers without ever describing one released client.
        "calibratable_cohorts": sorted(_cohort_ref(cohort) for cohort in cohorts
                                       if cohort["denominated_sessions_at_least_min"]
                                       and cohort["origin"] == "viewer"
                                       and _names_one_build(cohort)),
    }


def _comparability(cohorts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Which cohort pairs may be compared, and the named barrier when they may not.

    ROADMAP bars a seconds-per-hour comparison across a definition change without a
    version annotation, so the report states the barrier rather than leaving a reader to
    notice it after the fact.
    """
    out = []
    for index, left in enumerate(cohorts):
        for right in cohorts[index + 1:]:
            barriers = []
            if left["client_platform"] != right["client_platform"]:
                barriers.append("client_platform")
            if left["duration_definition"] != right["duration_definition"]:
                barriers.append("duration_definition")
            if left["denominator_basis"] != right["denominator_basis"]:
                barriers.append("denominator_basis")
            if "unknown" in (left["client_version"], right["client_version"]):
                barriers.append("client_version_unknown")
            if "synthetic" in (left["origin"], right["origin"]):
                barriers.append("synthetic")
            out.append({"a": _cohort_ref(left), "b": _cohort_ref(right),
                        "comparable": not barriers, "barriers": barriers})
    return out


def content_sha256(payload: dict[str, Any]) -> str:
    """Hash of the report body, so a re-read can be proven identical or named as changed."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------- released reads

QUALITY_COLUMNS = (
    "ts", "session_id", "device_id", "user_agent", "started", "first_frame_ms",
    "rebuffer_count", "rebuffer_duration_ms", "seek_resume_count", "seek_resume_avg_ms",
    "seek_instant_count", "dropped_frames", "retry_count", "video_id", "client_platform",
    "playback_duration_ms", "post_cancel_bytes", "error_category", "buffer_profile",
    "bitrate_bps",
)
PROGRESS_COLUMNS = (
    "ts", "session_id", "device_id", "report_seq", "client_platform", "started",
    "first_frame_ms", "playback_duration_ms", "watched_duration_ms", "hidden_duration_ms",
    "rebuffer_count", "rebuffer_duration_ms", "stall_open_ms", "stall_cause",
    "stall_seek_ms", "stall_hidden_ms", "seek_resume_count", "seek_instant_count",
    "dropped_frames", "error_category",
)
USAGE_COLUMNS = ("ts", "kind", "video_id", "status", "bytes_sent", "start_ms", "device_id",
                 "playback_session_id", "user_agent")

_SELECT = "SELECT %s FROM resolver_%s WHERE ts >= %%s AND ts < %%s"
_QUALITY_SQL = (_SELECT % (", ".join(QUALITY_COLUMNS), "playback_quality_events")
                + " ORDER BY ts DESC, session_id LIMIT %s")
# Newest first, so a read that hits the limit keeps the samples an aggregate actually
# reads: folding takes the newest stated value per column, so dropping the oldest rows is
# lossless for every number the report publishes, while the reverse order would not be.
_PROGRESS_SQL = (_SELECT % (", ".join(PROGRESS_COLUMNS), "playback_progress_events")
                 + " ORDER BY ts DESC, session_id, report_seq DESC LIMIT %s")
_PLAYBACK_USAGE_SQL = (_SELECT % (", ".join(USAGE_COLUMNS), "usage_events")
                       + " AND kind IN (%s, %s) ORDER BY ts DESC LIMIT %s")
_BACKGROUND_SQL = (
    "SELECT kind, COUNT(*) AS events, COALESCE(SUM(bytes_sent), 0) AS bytes, "
    "COUNT(DISTINCT device_id) AS devices, "
    "COUNT(*) FILTER (WHERE status = %s) AS cancelled_requests, "
    "COALESCE(SUM(bytes_sent) FILTER (WHERE status = %s), 0) AS cancelled_bytes, "
    "COUNT(*) FILTER (WHERE status IN (425, 503)) AS overload_requests, "
    "COUNT(*) FILTER (WHERE status >= 400) AS error_requests, "
    "COUNT(*) FILTER (WHERE COALESCE(playback_session_id, '') <> '') AS session_id_stated "
    "FROM resolver_usage_events WHERE ts >= %s AND ts < %s AND kind = %s GROUP BY kind")
_BACKGROUND_COLUMNS = ("kind", "events", "bytes", "devices", "cancelled_requests",
                      "cancelled_bytes", "overload_requests", "error_requests",
                      "session_id_stated")


def _rows(cursor, columns: Sequence[str]) -> list[dict[str, Any]]:
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def fetch_measurement_inputs(conn, *, window_start: Any, window_end: Any,
                             limit: int = FETCH_LIMIT) -> dict[str, Any]:
    """Read the released tables for one window; every number in the report comes from here.

    Client rows are read in full and scans only ever as one exact ``GROUP BY`` row: the
    background is two orders of magnitude larger than the viewing, so a row read of it
    would be a bounded tail masquerading as a total.

    The window goes to the driver as timestamps, never as the epoch numbers the rest of this
    module counts in, because ``ts`` is ``timestamptz``.
    """
    bounds = (sql_bound(window_start), sql_bound(window_end))
    quality = _rows(conn.execute(_QUALITY_SQL, (*bounds, limit)), QUALITY_COLUMNS)
    samples = _rows(conn.execute(_PROGRESS_SQL, (*bounds, limit)), PROGRESS_COLUMNS)
    playback = _rows(conn.execute(_PLAYBACK_USAGE_SQL, (*bounds, KIND_PLAYBACK, KIND_PREWARM,
                                                        limit)), USAGE_COLUMNS)
    background = _rows(conn.execute(_BACKGROUND_SQL,
                                    (STATUS_CANCELLED, STATUS_CANCELLED, *bounds, KIND_SCAN)),
                       _BACKGROUND_COLUMNS)
    return {
        "quality_rows": quality,
        "sample_rows": samples,
        "usage_rows": playback,
        "aggregated_background": background,
        "truncated": limit in (len(quality), len(samples), len(playback)),
    }


def read_measurement_report(conn, *, window_start: Any = None, window_end: Any = None,
                            cutover: Any = None, hours: int = 168,
                            limit: int = FETCH_LIMIT) -> dict[str, Any]:
    """The per-client baseline of one named window, or of the last ``hours`` of telemetry."""
    end = _epoch(window_end)
    if end is None:
        row = conn.execute(
            "SELECT GREATEST((SELECT MAX(ts) FROM resolver_playback_quality_events), "
            "(SELECT MAX(ts) FROM resolver_playback_progress_events))").fetchone()
        end = _epoch(row[0]) if row and row[0] is not None else datetime.now(timezone.utc).timestamp()
    start = _epoch(window_start)
    if start is None:
        start = end - max(1, min(int(hours), 24 * 365)) * 3600.0
    inputs = fetch_measurement_inputs(conn, window_start=start, window_end=end, limit=limit)
    report = build_report(
        inputs["quality_rows"], inputs["sample_rows"], inputs["usage_rows"],
        window_start=start, window_end=end, cutover=cutover,
        aggregated_background=inputs["aggregated_background"])
    report["row_counts"] = {
        "quality": len(inputs["quality_rows"]),
        "samples": len(inputs["sample_rows"]),
        "usage": len(inputs["usage_rows"]),
        # A bounded read is a floor and not a total; publishing that is what stops a
        # missing number from being read as a zero.
        "truncated": inputs["truncated"],
    }
    report["content_sha256"] = content_sha256(report)
    return report
