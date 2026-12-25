"""Read-only cover-analysis snapshot for the Admin v2 cover panel.

The panel answers one question: what did the offline cover scan measure, how old
is that measurement, and what does the catalog say about writes today. Two
sources, kept visibly apart —

* ``snapshot`` — a JSON file an operator builds locally with
  ``tools/build_cover_snapshot.py`` from the private scan artifacts. It is never
  committed, deployed or served; this module only reads whatever the configured
  private path happens to hold.
* ``catalog`` — light aggregate counts read live from the database inside one
  confirmed read-only transaction, because the snapshot cannot describe the
  catalog's state after the scan.

Every field below is on an allowlist, and the allowlist is the whole story:
free text, unknown keys and unexpected types are dropped before the response is
assembled. Only counts, ratios, flags, fixed enum labels and validated ISO
timestamps reach a browser, so a hand-edited snapshot cannot put words, paths or
identifiers on screen. A missing, unreadable, incompatible or stale snapshot is
reported as its own state and never rendered as a zero.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from common import db

logger = logging.getLogger(__name__)

SNAPSHOT_SCHEMA = "adult-hub.cover-ml-snapshot/1"
SNAPSHOT_SCAN = "sface-covers-2512"
DEFAULT_MAX_AGE_DAYS = 14
DEFAULT_STATEMENT_TIMEOUT_SECONDS = 5
PATH_ENV = "COVER_ML_SNAPSHOT_PATH"
MAX_AGE_ENV = "COVER_ML_SNAPSHOT_MAX_AGE_DAYS"
DEFAULT_SNAPSHOT_PATH = (Path.home() / ".local" / "state" / "adult-hub"
                         / "cover-ml-panel-2512" / "snapshot.json")

# The panel knows four snapshot states and says which one it is looking at.
STATES = ("fresh", "stale", "missing", "incompatible", "unreadable")
TIMESTAMP_SOURCES = ("artifact_field", "file_mtime", "unknown")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
PIN_RE = re.compile(r"^[0-9a-f]{12}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{16}$")
SEMVER_RE = re.compile(r"^\d+(\.\d+){1,3}$")
PIPELINE_RE = re.compile(r"^v[0-9]+$")

INT = "int"
INT_OR_NULL = "int_or_null"
NUMBER = "number"
RATIO = "ratio"
BOOL = "bool"
DATE_OR_NULL = "date_or_null"


def _labels(*names: str) -> tuple[str, tuple[str, ...]]:
    return "labels", names


def _flags(*names: str) -> tuple[str, tuple[str, ...]]:
    return "flags", names


# ``spec`` mirrors what tools/build_cover_snapshot.py may emit. Anything absent
# here is dropped, including prose the panel would otherwise echo back.
SPEC: dict[str, Any] = {
    "schema": ("const", SNAPSHOT_SCHEMA),
    "built_at": DATE_OR_NULL,
    "scan": ("const", SNAPSHOT_SCAN),
    "rows_digest_prefix": ("digest",),
    "measurement": {
        "measured_at": DATE_OR_NULL,
        "timestamp_source": ("enum", TIMESTAMP_SOURCES),
        "detector_measured_at": DATE_OR_NULL,
        "detector_timestamp_source": ("enum", TIMESTAMP_SOURCES),
    },
    "model": {
        "detector_pin": ("pin",),
        "recognizer_pin": ("pin",),
        "opencv": ("semver",),
        "pipeline": ("pipeline",),
    },
    "thresholds": {
        "similarity": RATIO,
        "margin": RATIO,
        "minimum_support_frames": INT,
        "minimum_frame_gap_seconds": NUMBER,
        "minimum_face_side_px": INT,
        "ambiguity_ratio": RATIO,
        "resolution_floor_px": INT,
        "high_resolution_px": INT,
    },
    "coverage": {
        "films_scanned": INT,
        "cohort_films": INT,
        "cohort_unique_images": INT,
        "images_analysed": INT,
        "cohort_share_of_scanned": RATIO,
        "duplicate_cover_films": INT,
        "max_films_sharing_one_cover": INT,
    },
    "detections": {
        "images_analysed": INT,
        "films_with_usable_face": INT,
        "images_with_usable_face": INT,
        "faces_usable_max": INT,
        "detector_score_min": RATIO,
        "detector_score_median": RATIO,
        "candidate_detector_score_min": RATIO,
        "candidate_detector_score_median": RATIO,
        "model_calls": INT,
        "bytes_read": INT,
        "wall_seconds": NUMBER,
        "cpu_seconds": NUMBER,
        "bands": _labels("480_959", "ge_960"),
        "sources": _labels("unknown", "scene_poster", "generated_frame", "telegram_preview"),
    },
    "outcomes": {
        "levels": _labels("auto", "candidate", "no_result"),
        "reasons": _labels("candidate/single_moment_support", "candidate/margin_too_small",
                           "no_result/below_threshold", "no_result/lookalike_group"),
        "candidate_films": INT,
        "candidate_unique_images": INT,
        "candidate_rate": RATIO,
        "rejected_below_threshold": INT,
        "rejected_lookalike_group": INT,
        "dropped_rows": INT,
        "self_match_rejections": INT_OR_NULL,
        "integrity_gates": _labels("file_missing", "films_without_path_row",
                                   "sha_not_declared", "unsafe_path"),
        "unique_images": _labels("total", "candidate", "no_result", "of_which_abstained"),
        "score_bands": _labels("ge_085", "080_085", "075_080", "070_075", "060_070"),
        "candidate_images_by_band": _labels("480_959", "ge_960"),
        "candidate_images_by_source": _labels("unknown", "scene_poster", "generated_frame",
                                             "telegram_preview"),
        "candidate_images_single_moment": INT,
        "candidate_images_ge_960_single_moment": INT,
        "candidate_images_ge_075": INT,
        "candidate_score_median": RATIO,
        "candidate_score_max": RATIO,
        "below_threshold_score_max": RATIO,
        "below_threshold_near_floor": INT_OR_NULL,
        "near_floor_margin": RATIO,
        "abstained_score_max": RATIO,
    },
    "confirmations": {
        "images_with_support_at_least_two": INT,
        "auto_level_rows": INT,
    },
    "gallery": {
        "ready_centroids": INT,
        "reference_shas_known": INT,
        "lookalike_exclusions": INT,
        "embedding_dimensions": INT,
    },
    "consistency": _flags("no_auto_level_from_single_cover", "one_row_per_film",
                          "scored_plus_dropped_is_group", "support_never_exceeds_one",
                          "unique_images_pass_once"),
    "declares": {
        "individual_data_included": BOOL,
        "snapshot_is_publicable": BOOL,
        "writes_performed_by_the_scan": INT,
    },
}

# Fields whose absence means the file is not a snapshot this panel understands.
REQUIRED_PATHS = (
    "schema", "built_at", "scan",
    "coverage.cohort_films", "coverage.cohort_unique_images",
    "outcomes.levels", "outcomes.candidate_films", "outcomes.candidate_unique_images",
    "confirmations.images_with_support_at_least_two",
)
# These counts carry the headline of the panel: a null here means the file never
# measured the cohort, so the panel must say "no snapshot" rather than print a dash.
REQUIRED_COUNTS = (
    "coverage.cohort_films", "coverage.cohort_unique_images",
    "outcomes.candidate_films", "outcomes.candidate_unique_images",
    "confirmations.images_with_support_at_least_two",
)


# ------------------------------------------------------------------ value types


def _count_value(value: Any) -> Any:
    """A whole, non-negative count, or ``_DROP``. NaN and True are not counts."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _DROP
    if isinstance(value, float) and not math.isfinite(value):
        return _DROP
    number = int(value)
    return number if number >= 0 and float(number) == float(value) else _DROP


def _number_value(value: Any, *, ratio: bool = False) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _DROP
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _DROP
    if not math.isfinite(number) or number < 0:
        return _DROP
    if ratio and number > 1:
        return _DROP
    return round(number, 4)


def _bool_value(value: Any) -> Any:
    return value if isinstance(value, bool) else _DROP


def _date_value(value: Any) -> Any:
    return value if isinstance(value, str) and DATE_RE.match(value) else _DROP


_SCALARS: dict[Any, Any] = {
    BOOL: _bool_value,
    INT: _count_value,
    INT_OR_NULL: _count_value,
    NUMBER: _number_value,
    RATIO: lambda value: _number_value(value, ratio=True),
    DATE_OR_NULL: _date_value,
}
_SHAPES = frozenset({"const", "enum", "labels", "flags", "pin", "digest", "semver", "pipeline"})
_PATTERNS = {"pin": PIN_RE, "digest": DIGEST_RE, "semver": SEMVER_RE, "pipeline": PIPELINE_RE}


def _coerce(kind: Any, value: Any) -> Any:
    """Return the value in the published shape, or ``_DROP`` when it is not valid.

    ``None`` is a measurement the snapshot declined to make, so it passes for every
    numeric, date and label slot: the panel prints an em dash for it and never a zero.
    A flag and a const are different — those have no honest "unknown" rendering.
    """
    if isinstance(kind, tuple) and kind:
        return _coerce_shaped(kind, value) if kind[0] in _SHAPES else _DROP
    if value is None and kind != BOOL:
        return None
    validator = _SCALARS.get(kind)
    return _DROP if validator is None else validator(value)


def _coerce_labels(allowed: tuple[str, ...], value: Any) -> Any:
    if not isinstance(value, dict):
        return _DROP
    cleaned: dict[str, int | None] = {}
    for label in allowed:
        number = _coerce(INT_OR_NULL, value.get(label))
        if number is not _DROP:
            cleaned[label] = number
    return cleaned


def _coerce_flags(allowed: tuple[str, ...], value: Any) -> Any:
    if not isinstance(value, dict):
        return _DROP
    return {flag: value[flag] for flag in allowed if isinstance(value.get(flag), bool)}


def _coerce_shaped(kind: tuple[Any, ...], value: Any) -> Any:
    shape = kind[0]
    if shape == "const":
        return value if value == kind[1] else _DROP
    if shape == "enum":
        return value if value in kind[1] else _DROP
    if value is None:  # a provenance the artifact never recorded stays unknown
        return None
    if shape in _PATTERNS:
        return value if isinstance(value, str) and _PATTERNS[shape].match(value) else _DROP
    if shape == "labels":
        return _coerce_labels(kind[1], value)
    if shape == "flags":
        return _coerce_flags(kind[1], value)
    return _DROP


class _Drop:
    """Sentinel for a value the allowlist refuses to publish."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "<drop>"


_DROP = _Drop()


def _prune(source: Any, spec: dict[str, Any], dropped: list[str],
         prefix: str = "") -> dict[str, Any]:
    """Copy only allowlisted paths, and remember the names that were refused."""
    if not isinstance(source, dict):
        return {}
    result: dict[str, Any] = {}
    for key, value in source.items():
        path = f"{prefix}{key}"
        if key not in spec:
            dropped.append(path)
            continue
        rule = spec[key]
        if isinstance(rule, dict):
            result[key] = _prune(value, rule, dropped, f"{path}.")
            continue
        if isinstance(rule, tuple) and rule and rule[0] in {"labels", "flags"}:
            coerced = _coerce(rule, value)
            if coerced is _DROP:
                dropped.append(path)
            else:
                result[key] = coerced
            # Unknown labels inside a fixed-label block are refused silently by
            # _coerce, so count them too: a snapshot that grew a label is worth
            # telling the operator about.
            if isinstance(value, dict):
                dropped.extend(f"{path}.{name}" for name in value if name not in rule[1])
            continue
        coerced = _coerce(rule, value)
        if coerced is _DROP:
            dropped.append(path)
        else:
            result[key] = coerced
    return result


def _present(payload: dict[str, Any], path: str) -> bool:
    node: Any = payload
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _count(payload: dict[str, Any], path: str) -> bool:
    """True when the path holds a real count, not a null and not an absent key."""
    node: Any = payload
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return isinstance(node, int) and not isinstance(node, bool)


# ------------------------------------------------------------------- freshness


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str) or not DATE_RE.match(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _age_days(value: Any, now: datetime) -> float | None:
    moment = _moment(value)
    if moment is None:
        return None
    return round(max(0.0, (now - moment).total_seconds() / 86400.0), 2)


def snapshot_path() -> Path:
    """Private location of the snapshot; never part of a response."""
    configured = os.environ.get(PATH_ENV, "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_SNAPSHOT_PATH


def max_age_days() -> int:
    try:
        configured = int(os.environ.get(MAX_AGE_ENV, ""))
    except ValueError:
        return DEFAULT_MAX_AGE_DAYS
    return configured if configured > 0 else DEFAULT_MAX_AGE_DAYS


# --------------------------------------------------------------------- snapshot


def read_snapshot(*, now: datetime | None = None) -> dict[str, Any]:
    """Load, allowlist and date-stamp the snapshot without ever naming its path."""
    moment = now or datetime.now(timezone.utc)
    limit = max_age_days()
    path = snapshot_path()
    if not path.is_file():
        return {"state": "missing", "snapshot": None, "dropped_fields": 0,
                "measured_at": None, "built_at": None, "age_days": None, "max_age_days": limit}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A half-written or corrupted file is its own state: the panel must not
        # fall back to zeroes, and the reason text must not reach a browser.
        logger.info("Cover snapshot is present but unreadable")
        return {"state": "unreadable", "snapshot": None, "dropped_fields": 0,
                "measured_at": None, "built_at": None, "age_days": None, "max_age_days": limit}
    if not isinstance(raw, dict):
        return {"state": "incompatible", "snapshot": None, "dropped_fields": 0,
                "measured_at": None, "built_at": None, "age_days": None, "max_age_days": limit}

    dropped: list[str] = []
    payload = _prune(raw, SPEC, dropped)
    missing = [path_name for path_name in REQUIRED_PATHS if not _present(payload, path_name)]
    # A null for a headline count means the cohort was never measured, which is a
    # different file from one that measured it and found nothing.
    missing += [path_name for path_name in REQUIRED_COUNTS if not _count(payload, path_name)]
    if payload.get("built_at") is None and "built_at" not in missing:
        missing.append("built_at")  # an undated file cannot be judged for age
    if missing:
        logger.info("Cover snapshot lacks %d allowlisted field(s)", len(missing))
        return {"state": "incompatible", "snapshot": None, "dropped_fields": len(dropped),
                "measured_at": None, "built_at": None, "age_days": None, "max_age_days": limit}

    built_at = payload.get("built_at")
    measured_at = (payload.get("measurement") or {}).get("measured_at")
    age = _age_days(built_at, moment)
    state = "stale" if age is None or age > limit else "fresh"
    return {"state": state, "snapshot": payload, "dropped_fields": len(dropped),
            "measured_at": measured_at, "built_at": built_at, "age_days": age,
            "max_age_days": limit}


# ---------------------------------------------------------------------- catalog


@contextmanager
def _query(conn: Any, name: str, unavailable: list[str]) -> Iterator[None]:
    """One aggregate read: a failure costs one card, never the whole panel."""
    conn.execute("SAVEPOINT cover_section")
    try:
        yield
    except db.Error as exc:
        conn.execute("ROLLBACK TO SAVEPOINT cover_section")
        logger.debug("Cover panel catalog section %s unavailable", name, exc_info=True)
        unavailable.append(f"{name}:{str(getattr(exc, 'sqlstate', '') or 'database_error')}")
    else:
        conn.execute("RELEASE SAVEPOINT cover_section")


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.isoformat(timespec="seconds")
    return None


def _epoch_or_zero(value: str | None) -> int:
    """Cut-off for the "since the measurement" counts; unknown date means no bound."""
    if not value:
        return 0
    moment = _moment(value)
    return int(moment.timestamp()) if moment else 0


def _catalog_read(db_url: str | None, measured_at: str | None,
                  statement_timeout_seconds: int) -> dict[str, Any]:
    """Aggregate counts the snapshot cannot carry: today's cover base and stored rows."""
    timeout = max(1, min(30, int(statement_timeout_seconds)))
    cutoff = _epoch_or_zero(measured_at)
    if not db_url:
        return {"available": False, "reason": "database_unconfigured"}
    unavailable: list[str] = []
    collected: dict[str, Any] = {}
    try:
        conn = db.connect(db_url)
    except db.Error:
        logger.info("Cover panel could not open a database connection")
        return {"available": False, "reason": "database_unreachable"}
    try:
        conn.row_factory = db.Record
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{timeout}s",))
        confirmed = str(conn.execute("SHOW transaction_read_only").fetchone()[0]).strip().lower()
        if confirmed not in {"on", "true", "1"}:
            raise RuntimeError("PostgreSQL did not confirm a read-only transaction;"
                             " nothing was read.")

        with _query(conn, "covers", unavailable):
            # One pass over the artwork columns: the live denominator for coverage.
            row = conn.execute(
                "SELECT count(*) AS rows_all,"
                " count(DISTINCT video_id) AS films_all,"
                " count(*) FILTER (WHERE GREATEST(artwork_width, artwork_height) >= 480)"
                "   AS rows_480,"
                " count(DISTINCT video_id) FILTER"
                "   (WHERE GREATEST(artwork_width, artwork_height) >= 480) AS films_480,"
                " count(DISTINCT video_id) FILTER"
                "   (WHERE GREATEST(artwork_width, artwork_height) >= 960) AS films_960"
                " FROM synced_files").fetchone()
            collected["films_with_artwork"] = int(row["films_all"] or 0)
            collected["films_cover_ge_480px"] = int(row["films_480"] or 0)
            collected["films_cover_ge_960px"] = int(row["films_960"] or 0)

        with _query(conn, "decisions", unavailable):
            row = conn.execute(
                "SELECT count(*) AS total,"
                " count(*) FILTER (WHERE created_at > to_timestamp(%s)) AS after_measurement,"
                " max(created_at) AS newest,"
                " count(*) FILTER (WHERE level = 'auto') AS auto_level,"
                " count(*) FILTER (WHERE support >= 2) AS multi_moment"
                " FROM video_face_decisions", (cutoff,)).fetchone()
            collected["face_decision_rows"] = int(row["total"] or 0)
            collected["face_decisions_at_auto_level"] = int(row["auto_level"] or 0)
            collected["face_decisions_with_two_moments"] = int(row["multi_moment"] or 0)
            if measured_at:
                collected["face_decisions_since_measurement"] = int(row["after_measurement"] or 0)
            collected["face_decision_newest_at"] = _iso(row["newest"])

        with _query(conn, "proposals", unavailable):
            row = conn.execute(
                "SELECT count(*) AS total,"
                " count(*) FILTER (WHERE created_at > to_timestamp(%s)) AS after_measurement"
                " FROM video_proposals", (cutoff,)).fetchone()
            collected["review_proposal_rows"] = int(row["total"] or 0)
            if measured_at:
                collected["review_proposals_since_measurement"] = int(row["after_measurement"] or 0)

        with _query(conn, "cast", unavailable):
            cast_row = conn.execute("SELECT count(*) FROM video_performers").fetchone()
            collected["cast_rows"] = int(cast_row[0] or 0)
    except Exception:
        logger.warning("Cover panel catalog read failed", exc_info=True)
        return {"available": False, "reason": "catalog_unreadable"}
    finally:
        try:
            conn.rollback()
        except db.Error:
            logger.debug("Cover panel catalog rollback failed", exc_info=True)
        conn.close()

    # The cast table stores no timestamp, so "writes since the measurement" stays
    # unknown here. Saying so is the point: an unmeasurable count is not a zero.
    collected["cast_write_timestamps"] = False
    collected["available"] = True
    collected["unavailable_sections"] = unavailable
    collected["read_only"] = True
    collected["statement_timeout_seconds"] = timeout
    return collected


# ------------------------------------------------------------------ the payload


def cover_statistics(db_url: str | None = None, *,
                     now: datetime | None = None,
                     statement_timeout_seconds: int = DEFAULT_STATEMENT_TIMEOUT_SECONDS,
                     include_catalog: bool = True) -> dict[str, Any]:
    """Assemble the panel payload: snapshot block, live catalog block, provenance."""
    moment = now or datetime.now(timezone.utc)
    snapshot = read_snapshot(now=moment)
    catalog: dict[str, Any] = ({"available": False, "reason": "not_requested"}
                               if not include_catalog else {})
    if include_catalog:
        catalog = _catalog_read(db_url, snapshot.get("measured_at"), statement_timeout_seconds)
        if not catalog.get("available"):
            catalog.setdefault("unavailable_sections", [])
        # A driver error code is a log detail, not a figure the panel needs to repeat.
        catalog["unavailable_sections"] = [str(item).split(":", 1)[0]
                                           for item in catalog.get("unavailable_sections", [])]
        catalog["since"] = "the measurement" if snapshot.get("measured_at") else "an unknown moment"
        if not snapshot.get("measured_at"):
            # Without a measurement time a "since" count cannot be computed at all.
            catalog.pop("face_decisions_since_measurement", None)
            catalog.pop("review_proposals_since_measurement", None)

    return {
        "ok": True,
        "read_at": moment.isoformat(timespec="seconds"),
        "snapshot": snapshot,
        "catalog": catalog,
        "completeness": {
            "read_only": True,
            "snapshot_allowlisted": True,
            "individual_fields_published": 0,
            "catalog_unavailable": list(catalog.get("unavailable_sections", [])),
        },
    }
