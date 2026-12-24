"""Shared runtime settings and scheduled pHash-generation face-analysis handoff."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE

logger = logging.getLogger(__name__)

_HEX16 = re.compile(r"^[0-9a-f]{16}\Z")
VALID_AUTO_MODES = ("off", "shadow", "auto")
# Not a mode: the settings could not be read or cannot be trusted. A run that
# sees this must not write anything, because "off" is the manual review that
# legitimately keeps a candidate, a crop and a proposal.
UNKNOWN_MODE = "unknown"


def _flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() == "true"


def _normalize_mode(value: Any) -> str:
    mode = str(value or "off").strip().lower()
    return mode if mode in VALID_AUTO_MODES else "off"


def ml_frames_root() -> str:
    """Shared filesystem directory reachable by both adult-sync and adult-resolver."""
    return os.getenv("PHASH_ML_FRAMES_DIR", "/data/cache/phash-ml-frames")


FRAMES_DIR_PREFIXES = ("sched-", "ml-job-", "ml-frames-")


def allowed_frames_path(path: str | Path | None, root: str | Path | None = None) -> Path | None:
    """The one place that decides which directory this application may delete.

    Frame directories are created by the pipeline under ``PHASH_ML_FRAMES_DIR``
    with a known prefix. Anything else - the root itself, a parent, a relative
    path that walks out of the root, or a directory somebody else created - is
    refused instead of removed: a row in the database is not permission to delete
    an arbitrary path.
    """
    if not path:
        return None
    try:
        target = Path(path).resolve()
        base = Path(root if root is not None else ml_frames_root()).resolve()
    except (OSError, RuntimeError):
        logger.warning("Could not resolve ML frames path %s; refusing to remove it", path)
        return None
    if target == base or not target.is_relative_to(base):
        logger.warning("Refusing to remove a path outside the ML frames root %s: %s", base, path)
        return None
    if not target.name.startswith(FRAMES_DIR_PREFIXES):
        logger.warning("Refusing to remove %s: not an ML frames directory", target)
        return None
    return target


def drop_frames_dir(path: str | Path | None, *, root: str | Path | None = None) -> bool:
    """Best-effort cleanup of an extracted ML frames directory inside the root."""
    target = allowed_frames_path(path, root)
    if target is None or not target.exists():
        return False
    try:
        shutil.rmtree(target, ignore_errors=False)
        return True
    except OSError:
        logger.warning("Could not remove ML frames directory %s", target, exc_info=True)
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()


def _read_db_settings(conn: Any) -> tuple[dict[str, Any] | None, str]:
    if conn is None or not hasattr(conn, "execute"):
        return None, "no_conn"
    try:
        row = conn.execute(
            "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_at, updated_by "
            "FROM face_cast_settings WHERE id = 1"
        ).fetchone()
    except Exception:
        return None, "unavailable"
    if row is None:
        return None, "missing_row"
    if not isinstance(row, (tuple, list)) or len(row) < 5:
        return None, "no_conn"
    return {
        "schedule_analysis_enabled": bool(row[0]),
        "auto_apply_enabled": bool(row[1]),
        "auto_mode": _normalize_mode(row[2]),
        "updated_at": row[3],
        "updated_by": str(row[4]).strip() if row[4] else None,
    }, "ok"


def _resolve_block_reason(
    *,
    biometric_enabled: bool,
    face_shadow_enabled: bool,
    db_status: str,
    mode_wanted: str,
    env_kill_tripped: bool,
    auto_apply_wanted: bool,
) -> str | None:
    if not biometric_enabled:
        return "biometric_disabled"
    if not face_shadow_enabled:
        return "face_shadow_disabled"
    if db_status == "unavailable":
        return "database_unavailable"
    if mode_wanted == "auto" and env_kill_tripped:
        return "kill_switch_off"
    if mode_wanted == "auto" and not auto_apply_wanted:
        return "auto_apply_not_enabled"
    return None


def load_face_cast_settings(conn: Any = None) -> dict[str, Any]:
    """Resolve effective settings honoring strict env kill-switches and DB runtime toggles."""
    from common.face_cast_pilot import DEFAULT_PILOT_STATE, read_pilot_state

    biometric_enabled = _flag("ADULT_HUB_BIOMETRIC_ENABLED", False)
    face_shadow_enabled = _flag("PHASH_FACE_SHADOW_ENABLED", False)
    env_schedule = _flag("PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED", False)
    env_auto_apply = _flag("FACE_CAST_AUTO_APPLY_ENABLED", False)
    env_auto_mode = _normalize_mode(os.getenv("FACE_CAST_AUTO_MODE", "off"))

    db_row, db_status = _read_db_settings(conn)
    has_operator_override = bool(db_row and db_row.get("updated_by"))
    if has_operator_override and db_row is not None:
        schedule_wanted = bool(db_row["schedule_analysis_enabled"])
        auto_apply_wanted = bool(db_row["auto_apply_enabled"])
        mode_wanted = _normalize_mode(db_row["auto_mode"])
        source = "database"
    else:
        schedule_wanted = env_schedule or bool(db_row and db_row["schedule_analysis_enabled"])
        auto_apply_wanted = env_auto_apply or bool(db_row and db_row["auto_apply_enabled"])
        db_mode = _normalize_mode(db_row["auto_mode"]) if db_row else "off"
        mode_wanted = db_mode if db_mode != "off" else env_auto_mode
        source = "database_unavailable" if db_status == "unavailable" else "environment"

    # Independent write kill switch MUST explicitly equal 'true' in env; missing,
    # false, invalid, or DB-unavailable states always keep writes disabled.
    env_kill_tripped = not env_auto_apply
    gates_open = biometric_enabled and face_shadow_enabled and db_status != "unavailable"
    effective_schedule = bool(gates_open and schedule_wanted)
    effective_auto_apply = bool(gates_open and env_auto_apply and auto_apply_wanted)
    effective_mode = mode_wanted if gates_open else "off"
    if effective_mode == "auto" and not effective_auto_apply:
        effective_mode = "off"

    block_reason = _resolve_block_reason(
        biometric_enabled=biometric_enabled,
        face_shadow_enabled=face_shadow_enabled,
        db_status=db_status,
        mode_wanted=mode_wanted,
        env_kill_tripped=env_kill_tripped,
        auto_apply_wanted=auto_apply_wanted,
    )

    return {
        "biometric_enabled": biometric_enabled,
        "face_shadow_enabled": face_shadow_enabled,
        "schedule_analysis_enabled": effective_schedule,
        "schedule_analysis_wanted": schedule_wanted,
        "schedule_analysis_env_enabled": env_schedule,
        "auto_apply_enabled": effective_auto_apply,
        "auto_apply_wanted": auto_apply_wanted,
        "auto_apply_env_enabled": env_auto_apply,
        "auto_mode": effective_mode,
        "auto_mode_wanted": mode_wanted,
        "env_kill_tripped": env_kill_tripped,
        "db_status": db_status,
        "block_reason": block_reason,
        "settings_source": source,
        "updated_at": str(db_row["updated_at"]) if db_row and db_row.get("updated_at") else None,
        "updated_by": db_row.get("updated_by") if db_row else None,
        # Pilot quota (schema 0056). A dead connection is never asked again here:
        # it already failed the base read, so it reports pilot-off defaults. The
        # pre-0056 schema is answered by read_pilot_state's catalog probe, which
        # keeps the transaction usable (raport-face-pilot-review-2412 B3).
        **(dict(DEFAULT_PILOT_STATE) if db_status == "unavailable" else read_pilot_state(conn)),
    }


def schedule_face_analysis_enabled(conn: Any = None) -> bool:
    """Whether scheduled pHash-generation should extract frames and enqueue face analysis."""
    return bool(load_face_cast_settings(conn)["schedule_analysis_enabled"])


def biometric_pipeline_enabled() -> bool:
    """Whether core biometric shadow switches allow face analysis worker execution."""
    return _flag("ADULT_HUB_BIOMETRIC_ENABLED", False) and _flag("PHASH_FACE_SHADOW_ENABLED", False)


def prepare_scheduled_ml_frames_dir(conn: Any, video_id: str) -> tuple[str | None, Path | None]:
    """Create a dedicated shared frames directory when scheduled face analysis is enabled."""
    if not schedule_face_analysis_enabled(conn):
        return None, None
    planned_id = f"sched-{uuid4()}"
    target = Path(ml_frames_root()) / planned_id
    try:
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, 0o700)
    except OSError:
        logger.warning("Failed creating shared ML frames dir for %s at %s", video_id, target, exc_info=True)
        return None, None
    return planned_id, target


def _count_frame_files(frames_dir: Path | None) -> int:
    if frames_dir is None or not frames_dir.is_dir():
        return 0
    return sum(
        1 for entry in frames_dir.iterdir()
        if entry.is_file() and entry.suffix.lower() in {".jpg", ".jpeg", ".png"}
    )


SCHEDULED_PHASH_OWNER = "phash-generation"
# A row in one of these states belongs to whoever queued it. Taking it over would
# finish somebody else's work behind their back, so the scheduled run leaves it alone.
ACTIVE_PHASH_STATES = ("queued", "processing")


def _upsert_scheduled_phash_job(
    conn: Any,
    *,
    planned_job_id: str,
    video_id: str,
    duration: Any,
    phash: str,
    phash_bytes: int,
    run_id: str | None,
) -> str | None:
    """Record the scheduled pHash, but never over a job somebody else is running.

    The upsert used to rewrite whatever row held this video's pHash slot, which
    silently turned an operator's ``processing`` manual job into a finished
    scheduled one: the manual worker's lease no longer matched, its result was
    refused, and the row's provenance was gone. The guard below keeps a foreign
    queued or processing row untouched and reports ``None`` instead.
    """
    duration_us = min(86_400_000_000, max(1, int(duration or 0) * 1_000_000))
    fp_value = phash if _HEX16.fullmatch(str(phash or "")) else None
    bytes_value = max(0, int(phash_bytes or 0))
    row = conn.execute(
        """
        INSERT INTO video_phash_jobs
            (id, video_id, algorithm_version, decoder_profile, duration_us,
             submitted_by_user_id, state, fingerprint, bytes_read, job_kind,
             source_kind, run_id, finished_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, 'phash-generation', 'done', %s, %s, 'phash',
                'phash-generation', %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT (video_id, algorithm_version, decoder_profile, job_kind)
        DO UPDATE SET
            state = 'done',
            submitted_by_user_id = 'phash-generation',
            fingerprint = EXCLUDED.fingerprint,
            bytes_read = EXCLUDED.bytes_read,
            source_kind = 'phash-generation',
            run_id = EXCLUDED.run_id,
            lease_token = NULL,
            lease_until = NULL,
            error_code = NULL,
            error_detail = '',
            finished_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
        WHERE video_phash_jobs.submitted_by_user_id IS NOT DISTINCT FROM 'phash-generation'
           OR video_phash_jobs.state <> ALL (%s)
        RETURNING id
        """,
        (
            planned_job_id,
            str(video_id),
            PHASH_ALGORITHM_VERSION,
            PHASH_DECODER_PROFILE,
            duration_us,
            fp_value,
            bytes_value,
            run_id,
            list(ACTIVE_PHASH_STATES),
        ),
    ).fetchone()
    return str(row[0]) if row is not None else None


def active_foreign_phash_job(conn: Any, video_id: str) -> dict[str, Any] | None:
    """An active pHash job owned by somebody else (e.g. the resolver)."""
    row = conn.execute(
        "SELECT id, state, submitted_by_user_id, source_kind FROM video_phash_jobs"
        " WHERE video_id = %s AND algorithm_version = %s AND decoder_profile = %s"
        "   AND job_kind = 'phash' AND state = ANY(%s)"
        "   AND submitted_by_user_id IS DISTINCT FROM %s LIMIT 1",
        (str(video_id), PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE,
         list(ACTIVE_PHASH_STATES), SCHEDULED_PHASH_OWNER),
    ).fetchone()
    if row is None:
        return None
    return {"job_id": str(row[0]), "state": str(row[1]),
            "submitted_by": str(row[2]) if row[2] else None,
            "source_kind": str(row[3]) if row[3] else None}


def _blocking_phash_job(conn: Any, video_id: str) -> dict[str, Any] | None:
    """The foreign pHash job that kept the scheduled run from taking the slot."""
    row = conn.execute(
        "SELECT id, state, submitted_by_user_id, source_kind FROM video_phash_jobs"
        " WHERE video_id = %s AND algorithm_version = %s AND decoder_profile = %s"
        "   AND job_kind = 'phash'",
        (str(video_id), PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE),
    ).fetchone()
    if row is None:
        return None
    return {"job_id": str(row[0]), "state": str(row[1]),
            "submitted_by": str(row[2]) if row[2] else None,
            "source_kind": str(row[3]) if row[3] else None}


def enqueue_scheduled_face_analysis(
    conn: Any,
    *,
    video_id: str,
    duration: Any,
    phash: str,
    phash_bytes: int,
    planned_job_id: str | None,
    frames_dir: Path | None,
    ml_stats: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Attach a durable face-analysis job to the saved scheduled pHash commit."""
    if not planned_job_id or frames_dir is None:
        return {"queued": False, "skipped_disabled": True}

    if not schedule_face_analysis_enabled(conn):
        drop_frames_dir(frames_dir)
        return {"queued": False, "skipped_disabled": True}

    stats = ml_stats or {}
    file_count = _count_frame_files(frames_dir)
    frame_count = max(int(stats.get("frames_written") or stats.get("frames") or 0), file_count)

    # Savepoint protects the pHash commit if the secondary face-queue insert fails.
    conn.execute("SAVEPOINT scheduled_face_enqueue")
    stale_frames_dir: str | None = None
    try:
        actual_job_id = _upsert_scheduled_phash_job(
            conn,
            planned_job_id=planned_job_id,
            video_id=str(video_id),
            duration=duration,
            phash=phash,
            phash_bytes=phash_bytes,
            run_id=run_id,
        )
        if actual_job_id is None:
            # Somebody else owns this video's pHash slot and is still working on it.
            # Leave their row, their frames and their provenance alone.
            blocking = _blocking_phash_job(conn, str(video_id)) or {}
            conn.execute("RELEASE SAVEPOINT scheduled_face_enqueue")
            drop_frames_dir(frames_dir)
            logger.info(
                "Scheduled face analysis for %s waits: pHash job %s is %s (%s)",
                video_id, blocking.get("job_id"), blocking.get("state"),
                blocking.get("submitted_by"),
            )
            return {"queued": False, "phash_job_busy": True, **blocking}

        old_dir_row = conn.execute(
            "SELECT frames_dir FROM video_face_analysis_jobs WHERE job_id = %s",
            (actual_job_id,),
        ).fetchone()
        if old_dir_row and old_dir_row[0] and str(old_dir_row[0]) != str(frames_dir):
            # Deleting this now would destroy the previous job's frames even when the
            # surrounding transaction rolls back, because files do not roll back.
            # The caller removes it once the commit has actually happened.
            stale_frames_dir = str(old_dir_row[0])

        if file_count <= 0:
            drop_frames_dir(frames_dir)
            reason = str(stats.get("error") or stats.get("reason") or "no_frames_extracted")
            conn.execute(
                """
                INSERT INTO video_face_analysis_jobs
                    (job_id, video_id, frames_dir, state, reason, error,
                     source_kind, run_id, trigger_mode, finished_at, updated_at)
                VALUES (%s, %s, %s, 'skipped', %s, NULL,
                        'phash-generation', %s, 'scheduled', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (job_id) DO UPDATE SET
                    frames_dir = EXCLUDED.frames_dir,
                    state = 'skipped',
                    reason = EXCLUDED.reason,
                    error = NULL,
                    source_kind = EXCLUDED.source_kind,
                    run_id = EXCLUDED.run_id,
                    trigger_mode = EXCLUDED.trigger_mode,
                    started_at = NULL,
                    finished_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (actual_job_id, str(video_id), str(frames_dir), reason, run_id),
            )
            conn.execute("RELEASE SAVEPOINT scheduled_face_enqueue")
            return {"queued": False, "no_frames": True, "job_id": actual_job_id,
                    "reason": reason, "stale_frames_dir": stale_frames_dir}

        conn.execute(
            """
            INSERT INTO video_face_analysis_jobs
                (job_id, video_id, frames_dir, state, attempts, model_version,
                 level, reason, error, source_kind, run_id, trigger_mode,
                 started_at, finished_at, updated_at)
            VALUES (%s, %s, %s, 'queued', 0, NULL, NULL, NULL, NULL,
                    'phash-generation', %s, 'scheduled', NULL, NULL, CURRENT_TIMESTAMP)
            ON CONFLICT (job_id) DO UPDATE SET
                frames_dir = EXCLUDED.frames_dir,
                state = 'queued',
                level = NULL,
                reason = NULL,
                error = NULL,
                source_kind = EXCLUDED.source_kind,
                run_id = EXCLUDED.run_id,
                trigger_mode = EXCLUDED.trigger_mode,
                started_at = NULL,
                finished_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            """,
            (actual_job_id, str(video_id), str(frames_dir), run_id),
        )
        conn.execute("RELEASE SAVEPOINT scheduled_face_enqueue")
        return {
            "queued": True,
            "job_id": actual_job_id,
            "frames": frame_count,
            "stale_frames_dir": stale_frames_dir,
        }
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT scheduled_face_enqueue")
        conn.execute("RELEASE SAVEPOINT scheduled_face_enqueue")
        drop_frames_dir(frames_dir)
        logger.warning(
            "Failed enqueueing scheduled face analysis for %s (%s)",
            video_id, type(exc).__name__, exc_info=True,
        )
        return {"queued": False, "error": type(exc).__name__}


def sync_status_path() -> str:
    """Shared path where adult-sync publishes its own face-analysis env/runtime snapshot."""
    explicit = os.getenv("SYNC_FACE_CAST_STATUS_PATH")
    if explicit:
        return explicit
    cap = os.getenv("ADMIN_WORKER_CAPABILITIES_PATH", "/data/cache/worker-capabilities.json")
    return str(Path(cap).parent / "sync-face-cast-status.json")


def face_worker_status_path() -> str:
    """Shared path where resolver's face_analysis_worker publishes its live heartbeat."""
    return os.getenv(
        "FACE_ANALYSIS_WORKER_STATUS_PATH",
        "/data/cache/face-analysis-worker-status.json",
    )


def _frames_root_status() -> dict[str, Any]:
    root = Path(ml_frames_root())
    return {
        "exists": root.exists(),
        "writable": os.access(root if root.exists() else root.parent, os.W_OK),
    }


def publish_service_status(path: str | Path, payload: dict[str, Any]) -> None:
    """Atomically write a secret-free service status snapshot."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = {"schema_version": 1, "updated_at": float(time.time()), **payload}
    fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def read_service_status(path: str | Path, *, max_age_seconds: int = 30) -> dict[str, Any]:
    """Read a service snapshot; return known=False when missing, malformed, or stale."""
    unknown: dict[str, Any] = {"known": False, "state": "unknown", "updated_at": None, "age_seconds": None}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema_version") != 1:
            return unknown
        updated_at = raw.get("updated_at")
        if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
            return unknown
        age = float(time.time()) - float(updated_at)
        if age < -5 or age > max_age_seconds:
            return {**unknown, "stale": True, "updated_at": float(updated_at), "age_seconds": max(0, int(age))}
        return {**raw, "known": True, "stale": False, "age_seconds": max(0, int(age))}
    except (OSError, ValueError, TypeError, OverflowError):
        return unknown


def publish_sync_face_cast_status(conn: Any = None, *, running: bool = True) -> None:
    """Publish adult-sync's own biometric/schedule flags for Admin V2 without assuming resolver state."""
    settings = load_face_cast_settings(conn)
    fs_state = _frames_root_status()
    publish_service_status(
        sync_status_path(),
        {
            "service": "sync",
            "running": bool(running),
            "biometric_enabled": settings["biometric_enabled"],
            "face_shadow_enabled": settings["face_shadow_enabled"],
            "schedule_analysis_env_enabled": settings["schedule_analysis_env_enabled"],
            "requested_schedule_enabled": settings["schedule_analysis_wanted"],
            "active_schedule_enabled": settings["schedule_analysis_enabled"],
            "settings_source": settings["settings_source"],
            "block_reason": settings["block_reason"],
            "frames_dir_exists": fs_state["exists"],
            "frames_dir_writable": fs_state["writable"],
        },
    )


def publish_face_worker_status(
    conn: Any = None, *, running: bool = True, last_job_at: float | None = None,
) -> None:
    """Publish face_analysis_worker's live configuration and activity heartbeat."""
    settings = load_face_cast_settings(conn)
    queue_flag = _flag("PHASH_FACE_ANALYSIS_QUEUE", False)
    fs_state = _frames_root_status()
    publish_service_status(
        face_worker_status_path(),
        {
            "service": "face_analysis_worker",
            "running": bool(running),
            "queue_flag_enabled": queue_flag,
            "biometric_enabled": settings["biometric_enabled"],
            "face_shadow_enabled": settings["face_shadow_enabled"],
            "auto_mode": settings["auto_mode"],
            "auto_apply_enabled": settings["auto_apply_enabled"],
            "settings_source": settings["settings_source"],
            "block_reason": settings["block_reason"],
            "frames_dir_exists": fs_state["exists"],
            "frames_dir_writable": fs_state["writable"],
            "last_job_at": last_job_at,
        },
    )


def _sync_service_summary(sync_snap: dict[str, Any]) -> dict[str, Any]:
    if not sync_snap.get("known"):
        return {
            "known": False,
            "state": "unknown",
            "requested_schedule_enabled": None,
            "active_schedule_enabled": None,
            "biometric_enabled": None,
            "face_shadow_enabled": None,
            "settings_source": "unknown",
            "block_reason": "sync_status_unconfirmed",
            "frames_dir_writable": None,
            "updated_at": None,
        }
    active = bool(sync_snap.get("active_schedule_enabled"))
    return {
        "known": True,
        "state": "active" if active else "off",
        "requested_schedule_enabled": bool(sync_snap.get("requested_schedule_enabled")),
        "active_schedule_enabled": active,
        "biometric_enabled": bool(sync_snap.get("biometric_enabled")),
        "face_shadow_enabled": bool(sync_snap.get("face_shadow_enabled")),
        "settings_source": str(sync_snap.get("settings_source") or "unknown"),
        "block_reason": sync_snap.get("block_reason"),
        "frames_dir_writable": sync_snap.get("frames_dir_writable"),
        "updated_at": sync_snap.get("updated_at"),
    }


def _resolver_service_summary(
    res_settings: dict[str, Any], worker_snap: dict[str, Any], last_activity: dict[str, Any],
) -> dict[str, Any]:
    queue_flag = _flag("PHASH_FACE_ANALYSIS_QUEUE", False)
    separate_flag = _flag("PHASH_FACE_ANALYSIS_SEPARATE", False)
    fs_state = _frames_root_status()
    worker_known = bool(worker_snap.get("known"))
    return {
        "known": True,
        "state": res_settings["auto_mode"],
        "requested_mode": res_settings["auto_mode_wanted"],
        "active_mode": res_settings["auto_mode"],
        "requested_schedule_enabled": res_settings["schedule_analysis_wanted"],
        "active_schedule_enabled": res_settings["schedule_analysis_enabled"],
        "auto_apply_env_enabled": res_settings["auto_apply_env_enabled"],
        "auto_apply_enabled": res_settings["auto_apply_enabled"],
        "biometric_enabled": res_settings["biometric_enabled"],
        "face_shadow_enabled": res_settings["face_shadow_enabled"],
        "queue_enabled": queue_flag,
        "separate_enabled": separate_flag,
        "settings_source": res_settings["settings_source"],
        "block_reason": res_settings["block_reason"],
        "frames_dir_writable": fs_state["writable"],
        "worker_running": bool(worker_snap.get("running")) if worker_known else None,
        "worker_known": worker_known,
        "last_activity": last_activity,
    }


def build_cross_service_status(conn: Any) -> dict[str, Any]:
    """Assemble honest per-service sync & resolver state without cross-container guesswork."""
    res_settings = load_face_cast_settings(conn)
    sync_snap = read_service_status(sync_status_path())
    worker_snap = read_service_status(face_worker_status_path())

    last_row = conn.execute(
        """
        SELECT
            (SELECT max(updated_at) FROM video_phash_jobs WHERE source_kind = 'phash-generation'),
            (SELECT max(updated_at) FROM video_face_analysis_jobs),
            (SELECT max(created_at) FROM face_cast_decisions_audit)
        """
    ).fetchone()
    last_activity = {
        "scheduled_phash_at": str(last_row[0]) if last_row and last_row[0] else None,
        "face_analysis_at": str(last_row[1]) if last_row and last_row[1] else None,
        "auto_cast_decision_at": str(last_row[2]) if last_row and last_row[2] else None,
    }
    return {
        "sync": _sync_service_summary(sync_snap),
        "resolver": _resolver_service_summary(res_settings, worker_snap, last_activity),
        "last_activity": last_activity,
    }
