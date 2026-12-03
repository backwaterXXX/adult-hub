"""Catalog and metadata migration procedures for the sync service."""

import json
import logging
import os
import shutil
from common import db
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

logger = logging.getLogger(__name__)

from sync.performer_data_migrations import REDUNDANT_PERFORMERS_VERSION  # noqa: E402


CATEGORY_MAPPING_VERSION = 4

@dataclass(frozen=True)
class DataMigrationServices:
    """Dependencies supplied dynamically by the sync.py facade."""

    logger: Any
    resolve_media_path: Callable
    stable_media_basename: Callable
    map_categories: Callable
    prune_redundant_performers: Callable


def _import_map_categories():
    from sync.category_mapping import map_categories as _map_categories
    return _map_categories


def _import_media_helpers():
    from sync.media_files import (
        resolve_media_path as _resolve_media_path,
        stable_media_basename as _stable_media_basename,
    )
    return _resolve_media_path, _stable_media_basename


def _resolve_default_services(services: Optional[DataMigrationServices]) -> DataMigrationServices:
    if services is not None:
        return services
    _map_categories = _import_map_categories()
    _resolve_media_path, _stable_media_basename = _import_media_helpers()

    from common.performers import prune_redundant_performers as _prune_redundant_performers

    return DataMigrationServices(
        logger=logging.getLogger("sync.migrations"),
        resolve_media_path=_resolve_media_path,
        stable_media_basename=_stable_media_basename,
        map_categories=_map_categories,
        prune_redundant_performers=_prune_redundant_performers,
    )


def _copy_sidecar_files(old_path: Path, new_path: Path) -> None:
    source = old_path
    if source.exists() and source != new_path and not new_path.exists():
        tmp_path = new_path.with_suffix(".jpg.tmp")
        try:
            shutil.copy2(source, tmp_path)
            os.replace(tmp_path, new_path)
        finally:
            tmp_path.unlink(missing_ok=True)


def _replace_synced_file_row(conn: db.Connection, old_name, new_path: Path, video_id, category, created_at) -> None:
    with conn:
        conn.execute("DELETE FROM synced_files WHERE file_path = %s", (old_name,))
        conn.execute("""INSERT INTO synced_files
            (file_path, video_id, category, created_at) VALUES (%s, %s, %s, %s)
            ON CONFLICT (file_path) DO UPDATE SET video_id=EXCLUDED.video_id,
                category=EXCLUDED.category, created_at=EXCLUDED.created_at""",
            (new_path.name, video_id, category, created_at))


def remove_owned_legacy_stream_file(path: Path, video_id: str) -> bool:
    """Remove only a registered pointer that still contains its original Adult Hub route."""
    from urllib.parse import urlparse

    if path.is_symlink() or not path.is_file():
        return False
    try:
        parsed = urlparse(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        return False
    if parsed.path == f"/admin/play/{video_id}/stream" and parsed.query in {"", "mode=proxy"}:
        path.unlink()
        return True
    return False


def _legacy_stream_video_id(path: Path) -> str | None:
    """Identify old Adult Hub pointers so unregistered duplicates can be retired too."""
    from urllib.parse import urlparse

    if path.is_symlink() or not path.is_file():
        return None
    try:
        parsed = urlparse(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.query not in {"", "mode=proxy"} or not parsed.path.endswith("/stream"):
        return None
    for prefix in ("/admin/play/", "/play/"):
        if parsed.path.startswith(prefix):
            video_id = parsed.path[len(prefix):-len("/stream")]
            return video_id if video_id and "/" not in video_id else None
    return None


def migrate_synced_files(conn: db.Connection, media_dir: Path, *,
                         services: Optional[DataMigrationServices] = None) -> None:
    """Replace legacy stream-file anchors with stable poster paths and remove owned pointers."""
    svc = _resolve_default_services(services)
    try:
        artwork_migration = conn.execute(
            "SELECT value FROM meta WHERE key='synced_files_artwork_version'"
        ).fetchone()
    except Exception:
        artwork_migration = None
    rows = [] if artwork_migration and artwork_migration[0] == "1" else conn.execute(
        "SELECT sf.file_path, sf.video_id, sf.category, sf.created_at "
        "FROM synced_files sf JOIN videos v ON v.id=sf.video_id"
    ).fetchall()
    for old_name, video_id, category, created_at in rows:
        try:
            old_suffix = Path(str(old_name)).suffix.lower()
            if old_suffix not in {".jpg", ".strm"}:
                continue
            artwork_name = str(old_name) if old_suffix == ".jpg" else str(Path(str(old_name)).with_suffix(".jpg"))
            old_path = svc.resolve_media_path(artwork_name, media_dir)
        except ValueError as e:
            svc.logger.warning("Skipping unsafe media record: %s", e)
            continue
        new_path = media_dir / f"{svc.stable_media_basename(video_id)}.jpg"
        if new_path.is_symlink() or (new_path.exists() and not new_path.is_file()):
            svc.logger.warning("Skipping unsafe artwork target for %s", video_id)
            continue
        _copy_sidecar_files(old_path, new_path)
        if str(old_name) != new_path.name:
            _replace_synced_file_row(conn, old_name, new_path, video_id, category, created_at)
        legacy_stream = old_path.with_suffix(".strm")
        remove_owned_legacy_stream_file(legacy_stream, str(video_id))
        old_artwork = old_path
        if old_artwork != new_path and old_artwork.is_file() and not old_artwork.is_symlink():
            old_artwork.unlink(missing_ok=True)
    if not artwork_migration or artwork_migration[0] != "1":
        with conn:
            conn.execute(
                "INSERT INTO meta (key,value) VALUES ('synced_files_artwork_version','1') "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
            )
    try:
        cleaned = conn.execute(
            "SELECT value FROM meta WHERE key='legacy_stream_cleanup_version'"
        ).fetchone()
        if cleaned and cleaned[0] == "1":
            return
    except Exception:
        pass
    if not media_dir.is_dir():
        return
    try:
        for path in media_dir.rglob("*.strm"):
            video_id = _legacy_stream_video_id(path)
            if video_id:
                remove_owned_legacy_stream_file(path, video_id)
        with conn:
            conn.execute(
                "INSERT INTO meta (key,value) VALUES ('legacy_stream_cleanup_version','1') "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
            )
    except Exception as exc:
        svc.logger.warning("Could not finish legacy stream cleanup: %s", exc)


def _category_mapping_already_applied(conn: db.Connection, category_mapping_version: int,
                                      svc: DataMigrationServices) -> bool:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'category_mapping_version'").fetchone()
        if row and row[0] == str(category_mapping_version):
            svc.logger.debug("migrate_categories: mapping v%s already applied, skipping.", category_mapping_version)
            return True
    except Exception:
        logger.debug("Ignored exception in migrate_categories", exc_info=True)
    return False


def _parse_category_column(cats_val) -> list:
    raw_list = []
    if cats_val:
        if cats_val.startswith("["):
            raw_list = json.loads(cats_val)
        else:
            raw_list = [c.strip() for c in cats_val.split(",") if c.strip()]
    return raw_list


def _recompute_video_categories(cats_val, v_title, svc: DataMigrationServices) -> str:
    raw_list = _parse_category_column(cats_val)
    mapped = svc.map_categories(raw_list, title=v_title)
    return json.dumps(sorted(mapped))


def _migrate_video_category_rows(conn: db.Connection, cur, svc: DataMigrationServices) -> None:
    updates = []
    for vid_id, cats_val, v_title in cur.fetchall():
        try:
            new_val = _recompute_video_categories(cats_val, v_title, svc)
            if new_val != cats_val:
                updates.append((new_val, vid_id))
        except Exception:
            logger.debug("Ignored exception in migrate_categories", exc_info=True)

    if updates:
        conn.executemany("UPDATE videos SET categories = %s WHERE id = %s", updates)
        svc.logger.info("Updated categories for %s videos in database.", len(updates))


def _rebuild_video_categories_junction(conn: db.Connection) -> None:
    conn.execute("DELETE FROM video_categories")
    cur2 = conn.execute("SELECT id, categories FROM videos WHERE categories <> '[]'::jsonb")
    rows = []
    for vid_id, cats_val in cur2.fetchall():
        try:
            for cat in json.loads(cats_val):
                if cat and not cat.startswith("Browse"):
                    rows.append((vid_id, cat))
        except Exception:
            logger.debug("Ignored exception in migrate_categories", exc_info=True)
    if rows:
        conn.executemany(
            "INSERT INTO video_categories (video_id, category) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING",
            rows,
        )


def _sync_synced_files_category_column(conn: db.Connection) -> None:
    cur3 = conn.execute(
        "SELECT sf.file_path, v.categories FROM synced_files sf "
        "LEFT JOIN videos v ON v.id = sf.video_id"
    )
    updates = []
    for f_path, cats_val in cur3.fetchall():
        if not cats_val:
            continue
        try:
            updates.append((", ".join(json.loads(cats_val)), f_path))
        except Exception:
            logger.debug("Ignored exception in migrate_categories", exc_info=True)
    if updates:
        conn.executemany(
            "UPDATE synced_files SET category = %s WHERE file_path = %s",
            updates,
        )


def _record_category_mapping_version(conn: db.Connection, category_mapping_version: int) -> None:
    with conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('category_mapping_version', %s) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (str(category_mapping_version),))


def migrate_categories(conn: db.Connection, media_dir: Path, *,
                       services: Optional[DataMigrationServices] = None,
                       category_mapping_version: int = CATEGORY_MAPPING_VERSION) -> None:
    """Normalize existing DB categories and the junction table to the unified genres."""
    svc = _resolve_default_services(services)
    if _category_mapping_already_applied(conn, category_mapping_version, svc):
        return
    svc.logger.info("Checking database for category migration...")

    # 1-3. Update videos, rebuild the junction table, and sync synced_files, in one transaction
    cur = conn.execute("SELECT id, categories, title FROM videos")
    with conn:
        _migrate_video_category_rows(conn, cur, svc)
        _rebuild_video_categories_junction(conn)
        _sync_synced_files_category_column(conn)

    _record_category_mapping_version(conn, category_mapping_version)


def break_alias_cycles_and_flatten(conn: db.Connection) -> Tuple[int, int]:
    """Compatibility facade for performer alias graph cleanup."""
    from sync.performer_data_migrations import break_alias_cycles_and_flatten as implementation
    return implementation(conn)


def migrate_redundant_performers(
    conn: db.Connection, media_dir: Path, *,
    services: Optional[DataMigrationServices] = None,
    redundant_performers_version: int = REDUNDANT_PERFORMERS_VERSION,
) -> int:
    """Compatibility facade for performer metadata cleanup."""
    from sync.performer_data_migrations import migrate_redundant_performers as implementation
    return implementation(
        conn, media_dir, services=services,
        redundant_performers_version=redundant_performers_version,
    )


