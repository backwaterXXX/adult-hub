"""Shared runtime settings and scheduled pHash-generation face-analysis handoff."""

from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4

from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE

logger = logging.getLogger(__name__)

_HEX16 = re.compile(r"^[0-9a-f]{16}\Z")
VALID_AUTO_MODES = ("off", "shadow", "auto")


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


def drop_frames_dir(path: str | Path | None) -> bool:
    """Best-effort cleanup of extracted ML frames directory."""
    if not path:
        return False
    target = Path(path)
    if not target.exists():
        return False
    try:
        shutil.rmtree(target, ignore_errors=False)
        return True
    except OSError:
        logger.warning("Could not remove ML frames directory %s", target, exc_info=True)
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()


def _read_db_settings(conn: Any) -> dict[str, Any] | None:
    if conn is None or not hasattr(conn, "execute"):
        return None
    try:
        row = conn.execute(
            "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_at, updated_by "
            "FROM face_cast_settings WHERE id = 1"
        ).fetchone()
    except Exception:
        return None
    if row is None or not isinstance(row, (tuple, list)) or len(row) < 5:
        return None
    return {
        "schedule_analysis_enabled": bool(row[0]),
        "auto_apply_enabled": bool(row[1]),
        "auto_mode": _normalize_mode(row[2]),
        "updated_at": row[3],
        "updated_by": str(row[4]).strip() if row[4] else None,
    }


def load_face_cast_settings(conn: Any = None) -> dict[str, Any]:
    """Resolve effective settings honoring hard env kill-switches and DB runtime toggles."""
    biometric_enabled = _flag("ADULT_HUB_BIOMETRIC_ENABLED", False)
    face_shadow_enabled = _flag("PHASH_FACE_SHADOW_ENABLED", False)
    env_schedule = _flag("PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED", False)
    env_auto_apply = _flag("FACE_CAST_AUTO_APPLY_ENABLED", False)
    env_auto_mode = _normalize_mode(os.getenv("FACE_CAST_AUTO_MODE", "off"))

    db_row = _read_db_settings(conn)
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
        source = "environment"

    hard_kill_env_off = os.getenv("FACE_CAST_AUTO_APPLY_ENABLED")
    if hard_kill_env_off is not None and hard_kill_env_off.strip().lower() == "false":
        env_kill_tripped = True
    else:
        env_kill_tripped = False

    gates_open = biometric_enabled and face_shadow_enabled
    effective_schedule = bool(gates_open and schedule_wanted)
    effective_auto_apply = bool(gates_open and auto_apply_wanted and not env_kill_tripped)
    effective_mode = mode_wanted if gates_open else "off"
    if effective_mode == "auto" and not effective_auto_apply:
        effective_mode = "off"

    return {
        "biometric_enabled": biometric_enabled,
        "face_shadow_enabled": face_shadow_enabled,
        "schedule_analysis_enabled": effective_schedule,
        "schedule_analysis_wanted": schedule_wanted,
        "auto_apply_enabled": effective_auto_apply,
        "auto_apply_wanted": auto_apply_wanted,
        "auto_mode": effective_mode,
        "auto_mode_wanted": mode_wanted,
        "env_kill_tripped": env_kill_tripped,
        "settings_source": source,
        "updated_at": str(db_row["updated_at"]) if db_row and db_row.get("updated_at") else None,
        "updated_by": db_row.get("updated_by") if db_row else None,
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


def _upsert_scheduled_phash_job(
    conn: Any,
    *,
    planned_job_id: str,
    video_id: str,
    duration: Any,
    phash: str,
    phash_bytes: int,
    run_id: str | None,
) -> str:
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
        ),
    ).fetchone()
    return str(row[0])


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
    frame_count = max(int(stats.get("frames_written") or 0), file_count)

    # Savepoint protects the pHash commit if the secondary face-queue insert fails.
    conn.execute("SAVEPOINT scheduled_face_enqueue")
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
        old_dir_row = conn.execute(
            "SELECT frames_dir FROM video_face_analysis_jobs WHERE job_id = %s",
            (actual_job_id,),
        ).fetchone()
        if old_dir_row and old_dir_row[0] and str(old_dir_row[0]) != str(frames_dir):
            drop_frames_dir(old_dir_row[0])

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
            return {"queued": False, "no_frames": True, "job_id": actual_job_id, "reason": reason}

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
