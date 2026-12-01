"""Explicitly remove one Telegram channel and its catalog data."""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from common import db

logger = logging.getLogger(__name__)


def _channel_ids(channel_id: str) -> set[str]:
    if not isinstance(channel_id, str) or not channel_id.strip():
        raise ValueError("Channel removal requires a valid Telegram channel ID.")
    clean = channel_id.strip()
    try:
        from common.managed_sources import channel_aliases
        raw = channel_aliases(clean)
    except ImportError:
        raw = {clean}
        if clean.startswith("-100"):
            raw.add(clean[4:])
        else:
            raw.add("-100" + clean.lstrip("-"))
    return {str(cid).strip() for cid in raw if str(cid).strip()}


def _escape_like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _source_matches(value, channel_ids: set[str]) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip().removeprefix("telegram:").strip()
    return candidate in {str(cid).strip() for cid in channel_ids}


def _acquire_channel_removal_lock(channel_id: str, timeout: float = 30.0):
    """Acquire a channel-scoped lock so this channel cannot be concurrently removed or re-added."""
    if not isinstance(channel_id, str) or not channel_id.strip():
        raise ValueError("Channel removal requires a valid Telegram channel ID.")
    channel_id = channel_id.strip()
    from common.managed_sources import channel_lock_path

    target = channel_lock_path(channel_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        f = target.open("a+b")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except (BlockingIOError, OSError):
            f.close()
            if time.monotonic() >= deadline:
                raise RuntimeError("Could not acquire channel removal lock; another removal is in progress.")
            time.sleep(0.1)


def _release_channel_removal_lock(lock_file):
    if lock_file is not None:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lock_file.close()
        except OSError:
            pass


def _verify_channel_not_configured(channel_id: str, timeout: float = 30.0) -> None:
    """Verify that the channel is disabled/removed in effective config within a bounded timeout."""
    if not isinstance(channel_id, str) or not channel_id.strip():
        raise ValueError("Channel removal requires a valid Telegram channel ID.")
    channel_id = channel_id.strip()
    from common.config_loader import find_config_file, read_base_config
    from common.managed_sources import apply_overrides, config_lock, overrides_path, read_overrides

    aliases = _channel_ids(channel_id)
    target = overrides_path()
    deadline = time.monotonic() + timeout
    while True:
        try:
            with config_lock(target, timeout=min(5.0, max(0.5, deadline - time.monotonic()))):
                # find_config_file() raises when no config exists; read_base_config(None) would treat that as {}.
                base = read_base_config(find_config_file())
                effective = apply_overrides(base, read_overrides(target))
                telegram = next((source for source in effective.get("sources", [])
                                 if source.get("provider") == "telegram"), {})
                still_configured = any(
                    isinstance(item, dict) and str(item.get("id", "")).strip() in aliases
                    for item in telegram.get("channels", [])
                )
                if not still_configured:
                    return
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError("Channel remains configured; no videos or history were deleted.") from exc
        if time.monotonic() >= deadline:
            raise RuntimeError("Channel remains configured; no videos or history were deleted.")
        time.sleep(0.1)


def _remove_sync_history(channel_id: str) -> tuple[int, int]:
    aliases = _channel_ids(channel_id)
    path = Path(os.getenv("SYNC_HISTORY_FILE", "/data/cache/sync_history.json"))
    if not path.exists():
        return 0, 0
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Sync history could not be read; channel deletion is incomplete.") from exc
    if not isinstance(report, dict) or not isinstance(report.get("runs"), list):
        raise RuntimeError("Sync history has an invalid structure; channel deletion is incomplete.")

    retained = []
    removed_runs = 0
    removed_source_rows = 0
    for run in report["runs"]:
        if not isinstance(run, dict):
            retained.append(run)
            continue
        if _source_matches(run.get("source_filter"), aliases):
            removed_runs += 1
            continue
        sources = run.get("sources")
        if isinstance(sources, list):
            filtered = [item for item in sources
                        if not isinstance(item, dict) or not _source_matches(item.get("source"), aliases)]
            removed_source_rows += len(sources) - len(filtered)
            if len(filtered) != len(sources):
                updated_run = dict(run)
                updated_run["sources"] = filtered
                retained.append(updated_run)
                continue
        retained.append(run)

    if removed_runs or removed_source_rows:
        updated_report = dict(report)
        updated_report["runs"] = retained
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(updated_report, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    return removed_runs, removed_source_rows


def _source_match_clause(aliases, prefixes):
    """SQL condition and parameters selecting ``video_sources`` rows owned by the channel."""
    source_conditions = ["TRIM(channel_id) = ANY(%s)"]
    source_params: list[Any] = [aliases]
    for prefix in prefixes:
        source_conditions.append("source_id LIKE %s ESCAPE '\\'")
        source_params.append(_escape_like_prefix(prefix))
    return " OR ".join(source_conditions), source_params


def _direct_video_ids(conn, prefixes) -> set[str]:
    conditions = ["id LIKE %s ESCAPE '\\'" for _ in prefixes]
    params = [_escape_like_prefix(prefix) for prefix in prefixes]
    direct_rows = conn.execute(
        "SELECT id FROM videos WHERE provider='telegram' AND (" + " OR ".join(conditions) + ")",
        params,
    ).fetchall()
    return {str(row[0]) for row in direct_rows}


def _target_edges(conn, tables, aliases, prefixes) -> list:
    if "video_sources" not in tables:
        return []
    clause, params = _source_match_clause(aliases, prefixes)
    return conn.execute(
        "SELECT video_id, source_id FROM video_sources WHERE provider='telegram' AND (" + clause + ")",
        params,
    ).fetchall()


def _deletable_videos(conn, tables, candidate_ids, target_source_ids, aliases) -> tuple[list[str], int]:
    """Split candidate videos into ones safe to delete and ones kept for another active source."""
    deletable_ids: list[str] = []
    preserved_shared = 0
    if not candidate_ids:
        return deletable_ids, preserved_shared

    existing_rows = conn.execute(
        "SELECT id FROM videos WHERE id = ANY(%s)",
        (candidate_ids,),
    ).fetchall()
    existing_ids = {str(row[0]) for row in existing_rows}

    video_sources_map: dict[str, list[tuple]] = {}
    if "video_sources" in tables and existing_ids:
        source_rows = conn.execute(
            "SELECT video_id, source_id, provider, channel_id, is_active "
            "FROM video_sources WHERE video_id = ANY(%s)",
            (list(existing_ids),),
        ).fetchall()
        for s_row in source_rows:
            v_id = str(s_row[0])
            video_sources_map.setdefault(v_id, []).append(s_row)

    aliases_set = {str(a).strip() for a in aliases}
    for video_id in sorted(existing_ids):
        other_active = False
        if "video_sources" in tables:
            rows = video_sources_map.get(video_id, [])
            other_active = any(
                bool(row[4]) and not (
                    str(row[1]) in target_source_ids
                    or (str(row[2]) == "telegram" and str(row[3] or "").strip() in aliases_set)
                )
                for row in rows
            )
        if other_active:
            preserved_shared += 1
        else:
            deletable_ids.append(video_id)
    return deletable_ids, preserved_shared


def _files_by_video(conn, tables, deletable_ids) -> dict[str, list[str]]:
    video_files_map: dict[str, list[str]] = {}
    if deletable_ids and "synced_files" in tables:
        file_rows = conn.execute(
            "SELECT video_id, file_path FROM synced_files WHERE video_id = ANY(%s) ORDER BY file_path",
            (deletable_ids,),
        ).fetchall()
        for row in file_rows:
            v_id = str(row[0])
            video_files_map.setdefault(v_id, []).append(str(row[1]))
    return video_files_map


def _validate_catalog_paths(services, media_dir: Path, video_id_list, video_files_map) -> None:
    """Check every file path before any destructive action (W6)."""
    for video_id in video_id_list:
        for stored_path in video_files_map.get(video_id, []):
            try:
                services.resolve_media_path(stored_path, media_dir)
            except ValueError as exc:
                services.logger.warning("Refusing unsafe channel-removal path for %s", video_id)
                raise RuntimeError(
                    "A catalog file path failed safety checks; no catalog row was deleted."
                ) from exc


def _managed_files(paths, media_dir: Path, services):
    for stored_path in paths:
        stream_path = services.resolve_media_path(stored_path, media_dir)
        for suffix in (".strm", ".jpg", ".thumb_fail"):
            yield stream_path.with_suffix(suffix)


def _finish_file_removal(folder, paths, media_dir, services, *, restore):
    count = 0
    for index, original in enumerate(_managed_files(paths, media_dir, services)):
        staged = folder / str(index)
        if not (staged.exists() or staged.is_symlink()):
            continue
        if restore:
            if original.exists() or original.is_symlink():
                raise RuntimeError("Cannot restore a staged file over an existing file.")
            os.replace(staged, original)
        else:
            staged.unlink()
        count += 1
    (folder / "manifest.json").unlink(missing_ok=True)
    (folder / "manifest.tmp").unlink(missing_ok=True)
    folder.rmdir()
    return count


def _recover_file_removals(conn, root, media_dir, services):
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir():
            raise RuntimeError("Invalid channel-removal staging directory.")
        manifest = folder / "manifest.json"
        if not manifest.exists():
            # A crash before publishing the manifest cannot have moved files.
            (folder / "manifest.tmp").unlink(missing_ok=True)
            folder.rmdir()
            continue
        if manifest.is_symlink():
            raise RuntimeError("Invalid channel-removal manifest.")
        video_id, paths = json.loads(manifest.read_text(encoding="utf-8"))
        exists = conn.execute("SELECT id FROM videos WHERE id = ANY(%s)", ([video_id],)).fetchone()
        _finish_file_removal(folder, paths, media_dir, services, restore=bool(exists))


def _stage_file_removal(folder, video_id, paths, media_dir, services):
    folder.mkdir(mode=0o700)
    tmp = folder / "manifest.tmp"
    tmp.write_text(json.dumps([video_id, paths]), encoding="utf-8")
    # Publish the mapping before moving files so a retry can recover either commit outcome.
    os.replace(tmp, folder / "manifest.json")
    try:
        for index, original in enumerate(_managed_files(paths, media_dir, services)):
            if original.exists() or original.is_symlink():
                os.replace(original, folder / str(index))
    except OSError:
        _finish_file_removal(folder, paths, media_dir, services, restore=True)
        raise


def _remove_channel_video(conn, tables, video_id, paths, staging, media_dir, services):
    from sync.catalog_deletion import delete_video_rows

    folder = staging / hashlib.sha256(video_id.encode()).hexdigest()
    if paths:
        _stage_file_removal(folder, video_id, paths, media_dir, services)
    with conn:
        deleted_synced_files = delete_video_rows(conn, tables, video_id)
    try:
        deleted_files = _finish_file_removal(folder, paths, media_dir, services, restore=False) if paths else 0
    except OSError as exc:
        raise RuntimeError("The catalog deletion committed but staged files could not be purged.") from exc
    return deleted_synced_files, deleted_files


def _delete_channel_sources(conn, tables, aliases, prefixes) -> None:
    if "video_sources" not in tables:
        return
    clause, params = _source_match_clause(aliases, prefixes)
    with conn:
        conn.execute(
            "DELETE FROM video_sources WHERE provider='telegram' AND (" + clause + ")",
            params,
        )


def remove_telegram_channel(conn, media_dir: Path, channel_id: str, job_id: str, services,
                            record_progress) -> dict:
    """Delete channel-owned videos, their managed files, and source sync history.

    The source-config lock prevents the same channel from being re-added while
    its catalog data is being removed. The queue worker also holds the global
    sync lock, so history writes and catalog syncs cannot overlap this cleanup.
    """
    if not isinstance(channel_id, str) or not channel_id.strip() or len(channel_id.strip()) > 256:
        raise ValueError("Channel removal requires a valid Telegram channel ID.")
    channel_id = channel_id.strip()

    channel_lock = _acquire_channel_removal_lock(channel_id)
    try:
        _verify_channel_not_configured(channel_id)

        aliases = sorted(_channel_ids(channel_id))
        prefixes = [f"telegram:{value}:" for value in aliases]
        tables = set(db.table_names(conn))
        from common.managed_sources import canonical_channel_id

        staging = media_dir / (".source-removal-" + hashlib.sha256(
            canonical_channel_id(channel_id).encode()).hexdigest())
        if staging.is_symlink():
            raise RuntimeError("Invalid channel-removal staging directory.")
        staging.mkdir(mode=0o700, exist_ok=True)
        _recover_file_removals(conn, staging, media_dir, services)

        direct_ids = _direct_video_ids(conn, prefixes)
        target_edges = _target_edges(conn, tables, aliases, prefixes)
        target_source_ids = {str(row[1]) for row in target_edges}
        candidate_ids = sorted(direct_ids | {str(row[0]) for row in target_edges})

        deletable_ids, preserved_shared = _deletable_videos(
            conn, tables, candidate_ids, target_source_ids, aliases)
        video_files_map = _files_by_video(conn, tables, deletable_ids)
        _validate_catalog_paths(services, media_dir, deletable_ids, video_files_map)

        record_progress(conn, job_id, "removing_source_data", completed=0,
                        total=len(deletable_ids))

        deleted_videos = 0
        deleted_files = 0
        deleted_synced_files = 0
        for index, video_id in enumerate(deletable_ids, start=1):
            try:
                synced_count, file_count = _remove_channel_video(
                    conn, tables, video_id, video_files_map.get(video_id, []), staging, media_dir, services)
            except OSError as exc:
                raise RuntimeError(
                    f"A managed video file could not be removed; catalog cleanup stopped after deleting {deleted_videos} videos and {deleted_files} files."
                ) from exc
            deleted_videos += 1
            deleted_synced_files += synced_count
            deleted_files += file_count
            record_progress(conn, job_id, "removing_source_data", completed=index,
                            total=len(deletable_ids))

        _delete_channel_sources(conn, tables, aliases, prefixes)
        if "telegram_unavailable_quarantine" in tables:
            rows = conn.execute(
                "SELECT files FROM telegram_unavailable_quarantine WHERE channel_id = ANY(%s)",
                (aliases,),
            ).fetchall()
            for (files_data,) in rows:
                if files_data:
                    from sync.telegram_unavailable import _restore_files
                    _restore_files(files_data)
            with conn:
                conn.execute(
                    "DELETE FROM telegram_unavailable_quarantine WHERE channel_id = ANY(%s)",
                    (aliases,),
                )
        if "telegram_channel_state" in tables:
            with conn:
                conn.execute("DELETE FROM telegram_channel_state WHERE channel_id = ANY(%s)", (aliases,))

        removed_runs, removed_source_rows = _remove_sync_history(channel_id)
        staging.rmdir()
        return {
            "local_state": "source_removed",
            "channel_id": channel_id,
            "videos_deleted": deleted_videos,
            "files_deleted": deleted_files,
            "synced_files_deleted": deleted_synced_files,
            "shared_videos_preserved": preserved_shared,
            "history_runs_removed": removed_runs,
            "history_source_rows_removed": removed_source_rows,
        }
    finally:
        _release_channel_removal_lock(channel_lock)
