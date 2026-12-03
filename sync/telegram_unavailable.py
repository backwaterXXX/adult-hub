"""Bounded, reversible quarantine for Telegram posts missing from a healthy channel.

A quarantined post keeps its catalog row, its sources, its categories and its
fingerprints: only the local files move aside, and they move back as soon as the
post answers again. Nothing here expires on a timer, and the cleanup paths skip
quarantined rows (``library_cleanup``) and require an enabled, successfully synced
channel before deleting anything (``is_cleanup_allowed``). That is deliberate:
the metadata and pHash of a blocked channel are what let the deduplication pass
recognise the same scene on a channel that still works. See CONFIGURATION.md,
section 6.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote


def _ref(video_id: str):
    if not isinstance(video_id, str) or not video_id.startswith("telegram:"):
        return None
    parts = video_id[len("telegram:"):].rsplit(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[1].isdigit() or not parts[2]:
        return None
    return parts[0], int(parts[1]), parts[2]


def _quarantine_folder(quarantine_dir: Path, video_id: str) -> Path:
    return quarantine_dir / hashlib.sha256(video_id.encode()).hexdigest()


_MANIFEST_NAME = ".quarantine-manifest.json"


def _write_quarantine_manifest(folder: Path, video_id: str, moved: list[dict]) -> None:
    """Atomically journal the move so a crash before/during DB write can be recovered on restart."""
    folder.mkdir(parents=True, exist_ok=True)
    tmp_path = folder / f"{_MANIFEST_NAME}.tmp"
    tmp_path.write_text(
        json.dumps({"video_id": video_id, "files": moved}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_path, folder / _MANIFEST_NAME)


def _clear_quarantine_manifest(folder: Path) -> None:
    try:
        (folder / _MANIFEST_NAME).unlink(missing_ok=True)
    except OSError:
        pass


def _remove_quarantined_legacy_streams(files: Any, video_id: str, quarantine_dir: Path) -> None:
    """Discard only old Adult Hub pointers from the dedicated quarantine area."""
    from sync.data_migrations import remove_owned_legacy_stream_file

    root = Path(quarantine_dir).resolve()
    for item in files or []:
        if not isinstance(item, dict):
            continue
        quarantined = Path(str(item.get("quarantine") or ""))
        if quarantined.suffix.lower() != ".strm" or quarantined.is_symlink():
            continue
        try:
            quarantined.resolve(strict=False).relative_to(root)
        except (OSError, ValueError):
            continue
        remove_owned_legacy_stream_file(quarantined, video_id)


def _safe_quarantine_artwork(media_dir: Path, relative_name: str) -> Path | None:
    """Resolve registered artwork with the same symlink policy as media cleanup."""
    root = media_dir.resolve()
    path = Path(str(relative_name))
    if str(relative_name).startswith("/media/adult/"):
        path = Path(str(relative_name)[len("/media/adult/"):])
    elif path.is_absolute():
        path = Path(path.name)
    lexical = root / path
    if not lexical.is_relative_to(root):
        return None
    cursor = root
    for part in lexical.relative_to(root).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    try:
        resolved = lexical.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root) or resolved.suffix.lower() != ".jpg":
        return None
    return resolved


def _quarantine_files(conn, video_id: str, media_dir: Path, quarantine_dir: Path) -> list[dict]:
    rows = conn.execute(
        "SELECT file_path FROM synced_files WHERE video_id=%s ORDER BY file_path", (video_id,)
    ).fetchall()
    folder = _quarantine_folder(quarantine_dir, video_id)
    moved: list[dict] = []
    try:
        for (relative_name,) in rows:
            artwork = _safe_quarantine_artwork(media_dir, relative_name)
            if artwork is None:
                continue
            for suffix in (".jpg", ".thumb_fail"):
                source = artwork.with_suffix(suffix)
                destination = folder / source.name
                if source.is_symlink():
                    continue
                if not source.is_file():
                    if destination.is_file():
                        moved.append({"source": str(source), "quarantine": str(destination)})
                    continue
                entry = {"source": str(source), "quarantine": str(destination)}
                destination.parent.mkdir(parents=True, exist_ok=True)
                # Write the manifest atomically BEFORE moving the file so a crash
                # between move and DB commit never strands an unindexed file.
                _write_quarantine_manifest(folder, video_id, moved + [entry])
                shutil.move(str(source), str(destination))
                moved.append(entry)
    except Exception:
        _restore_files(moved, video_id, quarantine_dir)
        raise
    if moved:
        _write_quarantine_manifest(folder, video_id, moved)
    return moved


def _recover_orphaned_quarantine(conn, quarantine_dir: Path, logger) -> int:
    """Restore files moved by a run that crashed before recording the quarantine."""
    try:
        folders = list(quarantine_dir.iterdir()) if quarantine_dir.is_dir() else []
    except OSError:
        return 0
    restored = 0
    for folder in folders:
        manifest_path = folder / _MANIFEST_NAME
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            video_id = str(manifest.get("video_id") or "")
            files = manifest.get("files") or []
            if not video_id or not isinstance(files, list):
                continue
            recorded = conn.execute(
                "SELECT 1 FROM telegram_unavailable_quarantine WHERE video_id=%s", (video_id,)
            ).fetchone()
            decided = conn.execute(
                "SELECT 1 FROM video_duplicate_decisions WHERE loser_id=%s AND state='active'",
                (video_id,),
            ).fetchone()
            if recorded or decided:
                _remove_quarantined_legacy_streams(files, video_id, quarantine_dir)
                _clear_quarantine_manifest(folder)
                continue
            _restore_files(files, video_id, quarantine_dir)
            _clear_quarantine_manifest(folder)
            restored += 1
            logger.info("Restored quarantined files left by an interrupted run: %s", video_id)
        except Exception as exc:
            logger.warning("Could not recover orphaned quarantine folder %s: %s", folder, exc)
    return restored


def _restore_files(files: Any, video_id: str | None = None,
                   quarantine_dir: Path | None = None) -> None:
    if isinstance(files, str):
        files = json.loads(files)
    if video_id and quarantine_dir is not None:
        _remove_quarantined_legacy_streams(files, video_id, quarantine_dir)
    for item in files or []:
        source = Path(item["source"])
        quarantined = Path(item["quarantine"])
        if not quarantined.exists():
            continue
        source.parent.mkdir(parents=True, exist_ok=True)
        if source.exists():
            quarantined.unlink()
        else:
            shutil.move(str(quarantined), str(source))
    for folder in {Path(item["quarantine"]).parent for item in files or []}:
        _clear_quarantine_manifest(folder)


def reconcile_telegram_channel(  # noqa: C901
    conn, channel_id: str, media_dir: Path, quarantine_dir: Path,
    resolver_api_url: str, fetch_json_with_retry: Callable, logger: Any,
    *, current_video_ids: set[str] | None = None, limit: int = 20,
    now: int,
) -> dict[str, int]:
    """Check at most ``limit`` exact IDs after caller confirms channel sync success."""
    current_video_ids = current_video_ids or set()
    prefix_a = f"telegram:{channel_id}:%"
    normalized = (channel_id[4:] if channel_id.startswith("-100")
                 else "-100" + channel_id.lstrip("-"))
    prefix_b = f"telegram:{normalized}:%"
    rows = conn.execute("""
        SELECT v.id, q.status, q.miss_count, q.files
        FROM videos v LEFT JOIN telegram_unavailable_quarantine q ON q.video_id=v.id
        WHERE v.provider='telegram' AND (v.id LIKE %s OR v.id LIKE %s)
          AND (q.video_id IS NOT NULL OR NOT (v.id = ANY(%s)))
          AND (q.video_id IS NULL OR q.last_checked_at < to_timestamp(%s) - interval '20 hours')
        ORDER BY COALESCE(q.last_checked_at, v.last_seen, v.first_seen) ASC NULLS FIRST, v.id
        LIMIT %s
    """, (prefix_a, prefix_b, list(current_video_ids), now, max(1, min(int(limit), 50)))).fetchall()
    counts = {"checked": 0, "available": 0, "suspect": 0, "quarantined": 0, "restored": 0, "errors": 0}
    for video_id, old_status, old_misses, old_files in rows:
        ref = _ref(video_id)
        if ref is None:
            continue
        channel_ref, message_id, unique_id = ref
        if video_id in current_video_ids:
            status = "available"
        else:
            url = _exact_message_check_url(resolver_api_url, channel_ref, message_id, unique_id)
            try:
                status = _fetch_message_status(url, fetch_json_with_retry)
            except Exception as exc:
                counts["errors"] += 1
                logger.info("Telegram availability check inconclusive for %s: %s", video_id, exc)
                _retain_inconclusive(conn, video_id, channel_id, message_id, unique_id,
                                     old_status, old_misses, old_files, now, exc, logger)
                continue
        counts["checked"] += 1
        if status == "available":
            _restore_available(conn, video_id, old_status, old_files, quarantine_dir, now, counts, logger)
            continue
        misses = int(old_misses or 0) + 1
        next_status = "quarantined" if misses >= 2 else "suspect"
        files = old_files or []
        has_working_backup = False
        try:
            has_working_backup = _video_has_other_working_source(conn, video_id)
        except Exception:
            has_working_backup = False
        try:
            if next_status == "quarantined" and has_working_backup:
                # Deactivate only the missing source; another active copy still serves this video.
                conn.execute(
                    "UPDATE video_sources SET is_active=0 WHERE video_id=%s AND source_id=%s",
                    (video_id, video_id),
                )
                conn.commit()
                counts["suspect"] += 1
                continue
            if next_status == "quarantined" and old_status != "quarantined":
                files = _quarantine_files(conn, video_id, media_dir, quarantine_dir)
            conn.execute("""
                INSERT INTO telegram_unavailable_quarantine
                    (video_id,channel_id,message_id,file_unique_id,status,miss_count,last_checked_at,files,last_error)
                VALUES (%s,%s,%s,%s,%s,%s,to_timestamp(%s),%s::jsonb,'')
                ON CONFLICT(video_id) DO UPDATE SET status=EXCLUDED.status,
                    miss_count=EXCLUDED.miss_count,last_checked_at=EXCLUDED.last_checked_at,
                    files=EXCLUDED.files,last_error=''
            """, (video_id, channel_id, message_id, unique_id, next_status,
                  misses, now, json.dumps(files)))
            conn.commit()
            counts[next_status] += 1
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if next_status == "quarantined" and old_status != "quarantined":
                try:
                    _restore_files(files, video_id, quarantine_dir)
                except Exception as restore_exc:
                    logger.warning("Could not restore files during failed quarantine of %s: %s", video_id, restore_exc)
            counts["errors"] += 1
            logger.warning("Could not quarantine unavailable Telegram item %s: %s", video_id, exc)
    conn.commit()
    if counts["quarantined"] or counts["restored"] or counts["available"]:
        _notify_cache_clear(resolver_api_url, logger)
    return counts


def _exact_message_check_url(resolver_api_url: str, channel_ref: str, message_id, unique_id: str) -> str:
    return (f"{resolver_api_url.rstrip('/')}/admin/api/telegram/message-check/"
            f"{quote(channel_ref, safe='')}/{message_id}?unique_id={quote(unique_id, safe='')}")


def _fetch_message_status(url: str, fetch_json_with_retry: Callable) -> str:
    result = fetch_json_with_retry(url, timeout=15.0, desc="telegram/exact-message-check")
    status = result.get("status") if isinstance(result, dict) else None
    if status not in {"available", "missing", "mismatch"}:
        raise ValueError("unexpected Telegram message check response")
    return status


def _retain_inconclusive(conn, video_id, channel_id, message_id, unique_id,
                         old_status, old_misses, old_files, now, exc, logger) -> None:
    """Keep the previous quarantine state when the check could not give an answer."""
    retained_status = old_status if old_status in {"suspect", "quarantined"} else "failed"
    try:
        conn.execute("""
            INSERT INTO telegram_unavailable_quarantine
                (video_id,channel_id,message_id,file_unique_id,status,miss_count,last_checked_at,files,last_error)
            VALUES (%s,%s,%s,%s,%s,%s,to_timestamp(%s),%s::jsonb,%s)
            ON CONFLICT(video_id) DO UPDATE SET
                last_checked_at=EXCLUDED.last_checked_at,
                last_error=EXCLUDED.last_error
        """, (video_id, channel_id, message_id, unique_id, retained_status,
              int(old_misses or 0), now, json.dumps(old_files or []), str(exc)[:500]))
        conn.commit()
    except Exception:
        conn.rollback()
        logger.warning("Could not record inconclusive Telegram availability check for %s; "
                       "the quarantine row was not updated", video_id, exc_info=True)


def _notify_cache_clear(resolver_api_url: str | None = None, logger: Any = None) -> None:
    try:
        from resolver.catalog_cache import clear_query_caches
        clear_query_caches()
    except Exception as exc:
        if logger:
            logger.debug("Local catalog cache clear failed: %s", exc)
    base_url = (resolver_api_url or "").strip()
    if base_url:
        try:
            import httpx
            from common.config import get_internal_api_token
            token = get_internal_api_token()
            headers = {"X-Internal-Token": token} if token else {}
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(
                    f"{base_url.rstrip('/')}/admin/internal/catalog/cache/clear",
                    headers=headers,
                )
                if resp.status_code != 200 and logger:
                    logger.warning("Resolver catalog cache clear returned HTTP %s", resp.status_code)
        except Exception as exc:
            if logger:
                logger.debug("Resolver catalog cache clear notification failed: %s", exc)


def _canon_channel(channel_id: str) -> str:
    clean = str(channel_id or "").strip()
    if clean.startswith("-100"):
        return clean[4:]
    return clean.lstrip("-")


def _video_has_other_working_source(conn, video_id: str) -> bool:
    """Return True if video_id has another active Telegram source in a confirmed accessible channel."""
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        ).fetchall()
    }
    if "video_sources" not in tables:
        return False
    has_access_table = "telegram_channel_access" in tables
    access_map: dict[str, str] = {}
    if has_access_table:
        access_map = {
            _canon_channel(r[0]): str(r[1] or "")
            for r in conn.execute("SELECT channel_id, status FROM telegram_channel_access").fetchall()
            if r and r[0]
        }
    rows = conn.execute(
        "SELECT source_id, channel_id FROM video_sources "
        "WHERE video_id=%s AND provider='telegram' AND is_active=1 AND source_id != %s",
        (video_id, video_id),
    ).fetchall()
    for _sid, ch_id in rows:
        canon = _canon_channel(ch_id)
        if has_access_table:
            if access_map.get(canon) == "accessible":
                return True
        else:
            return True
    return False


def reconcile_channel_availability_files(  # noqa: C901
    conn,
    media_dir: Path,
    quarantine_dir: Path,
    logger: Any,
    *,
    now: int,
    resolver_api_url: str | None = None,
) -> dict[str, int]:
    """Quarantine posters when no Telegram source works, and restore them on recovery.

    Crash/restart-safe: recovers any orphaned .quarantine-manifest.json moves first,
    then commits per-video so a mid-loop error never leaves moved files out of sync with DB.
    """
    recovered = _recover_orphaned_quarantine(conn, quarantine_dir, logger)
    counts = {"recovered": recovered, "quarantined": 0, "restored": 0, "errors": 0}
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        ).fetchall()
    }
    if "telegram_channel_access" not in tables:
        return counts

    has_sources = "video_sources" in tables
    unavailable_rows = conn.execute(
        "SELECT channel_id, status, reason_code FROM telegram_channel_access WHERE status IN ('hidden', 'withdrawn')"
    ).fetchall()
    unavailable_info = {_canon_channel(ch): (str(st), rc or "channel_unavailable") for ch, st, rc in unavailable_rows if ch}

    # 1. Restore videos previously quarantined for channel unavailability that now have a working source.
    if "telegram_unavailable_quarantine" in tables:
        q_rows = conn.execute(
            "SELECT video_id, files FROM telegram_unavailable_quarantine "
            "WHERE status='quarantined' AND last_error LIKE 'channel_unavailable:%%'"
        ).fetchall()
        for video_id, files in q_rows:
            ref = _ref(video_id)
            primary_unavailable = bool(ref and _canon_channel(ref[0]) in unavailable_info)
            primary_inactive = False
            if has_sources:
                self_row = conn.execute(
                    "SELECT is_active FROM video_sources WHERE video_id=%s AND source_id=%s",
                    (video_id, video_id),
                ).fetchone()
                primary_inactive = bool(self_row is not None and int(self_row[0] or 0) == 0)
            has_backup = _video_has_other_working_source(conn, video_id)
            if (not primary_unavailable and not primary_inactive) or has_backup:
                try:
                    _restore_files(files, video_id, quarantine_dir)
                    conn.execute(
                        "DELETE FROM telegram_unavailable_quarantine WHERE video_id=%s",
                        (video_id,),
                    )
                    conn.commit()
                    counts["restored"] += 1
                except Exception as exc:
                    conn.rollback()
                    counts["errors"] += 1
                    logger.warning("Could not restore artwork for unavailable video %s: %s", video_id, exc)

    # 2. Quarantine artwork for videos with no working source.
    video_rows = conn.execute(
        "SELECT DISTINCT v.id FROM videos v "
        "JOIN synced_files sf ON sf.video_id = v.id "
        "WHERE v.provider = 'telegram'"
    ).fetchall()
    for (video_id,) in video_rows:
        ref = _ref(video_id)
        if ref is None:
            continue
        canon_ch = _canon_channel(ref[0])
        ch_info = unavailable_info.get(canon_ch)
        primary_inactive = False
        if has_sources:
            self_row = conn.execute(
                "SELECT is_active FROM video_sources WHERE video_id=%s AND source_id=%s",
                (video_id, video_id),
            ).fetchone()
            primary_inactive = bool(self_row is not None and int(self_row[0] or 0) == 0)
        if ch_info is None and not primary_inactive:
            continue
        if _video_has_other_working_source(conn, video_id):
            continue
        already = conn.execute(
            "SELECT status, last_error FROM telegram_unavailable_quarantine WHERE video_id=%s",
            (video_id,),
        ).fetchone()
        ch_status, reason = ch_info if ch_info else ("inactive", "primary_source_missing")
        if already and already[0] == "quarantined":
            if ch_status == "withdrawn" and not str(already[1] or "").startswith("channel_unavailable:"):
                try:
                    conn.execute(
                        "UPDATE telegram_unavailable_quarantine SET last_error=%s WHERE video_id=%s",
                        (f"channel_unavailable:{reason}"[:500], video_id),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
            continue
        try:
            files = _quarantine_files(conn, video_id, media_dir, quarantine_dir)
            conn.execute(
                """
                INSERT INTO telegram_unavailable_quarantine
                    (video_id, channel_id, message_id, file_unique_id, status, miss_count, last_checked_at, files, last_error)
                VALUES (%s, %s, %s, %s, 'quarantined', 2, to_timestamp(%s), %s::jsonb, %s)
                ON CONFLICT (video_id) DO UPDATE SET
                    status='quarantined',
                    last_checked_at=EXCLUDED.last_checked_at,
                    files=EXCLUDED.files,
                    last_error=EXCLUDED.last_error
                """,
                (
                    video_id,
                    ref[0],
                    ref[1],
                    ref[2],
                    now,
                    json.dumps(files),
                    f"channel_unavailable:{reason}"[:500],
                ),
            )
            conn.commit()
            counts["quarantined"] += 1
        except Exception as exc:
            conn.rollback()
            counts["errors"] += 1
            logger.warning("Could not quarantine unavailable video artwork %s: %s", video_id, exc)

    if counts["quarantined"] or counts["restored"] or counts["recovered"]:
        _notify_cache_clear(resolver_api_url, logger)
    return counts


def _restore_available(conn, video_id, old_status, old_files, quarantine_dir, now, counts, logger) -> None:
    """Move files back from quarantine and clear the quarantine row for a Telegram item that answered."""
    try:
        _restore_files(old_files, video_id, quarantine_dir)
        conn.execute("UPDATE videos SET last_seen=GREATEST(COALESCE(last_seen, to_timestamp(%s)), to_timestamp(%s)) WHERE id=%s", (now, now, video_id))
        try:
            conn.execute("UPDATE video_sources SET is_active=1 WHERE video_id=%s AND source_id=%s", (video_id, video_id))
        except Exception:
            pass
        conn.execute("DELETE FROM telegram_unavailable_quarantine WHERE video_id=%s", (video_id,))
        conn.commit()
        counts["available"] += 1
        if old_status == "quarantined":
            counts["restored"] += 1
    except Exception as exc:
        conn.rollback()
        counts["errors"] += 1
        logger.warning("Could not restore Telegram quarantine for %s: %s", video_id, exc)


