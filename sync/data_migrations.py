"""Catalog and metadata migration procedures for the sync service."""

import json
import logging
import os
import shutil
from urllib.parse import unquote, urlparse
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
    resolver_public_urls: tuple[str, ...] = ()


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
        resolver_public_urls=_configured_resolver_public_urls(),
    )


def _copy_sidecar_files(old_path: Path, new_path: Path) -> bool:
    """Copy the poster bytes; True only when this call actually moved them."""
    source = old_path
    if source.exists() and source != new_path and not new_path.exists():
        tmp_path = new_path.with_suffix(".jpg.tmp")
        try:
            shutil.copy2(source, tmp_path)
            os.replace(tmp_path, new_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return True
    return False


def _target_provenance(new_path: Path, provenance: tuple) -> tuple:
    """Metadata for a target this migration did not write.

    A pre-existing file may hold someone else's image: only a hash match
    confirms the moved label describes these bytes. Otherwise the row gets
    ``unknown`` plus measurements of the file that is really there.
    """
    from sync.artwork_metadata import artwork_metadata_from_bytes

    if not new_path.is_file() or new_path.is_symlink():
        return ("unknown", None, None, None)
    try:
        data = new_path.read_bytes()
    except OSError:
        return ("unknown", None, None, None)
    measured = artwork_metadata_from_bytes(data)
    if measured is None:
        return ("unknown", None, None, None)
    if str(provenance[1] or "") == measured["sha256"]:
        return tuple(provenance[:4])
    return ("unknown", measured["sha256"], measured["width"], measured["height"])


def _replace_synced_file_row(conn: db.Connection, old_name, new_path: Path, video_id, category,
                             created_at, *, copied: bool = True) -> None:
    # A poster whose bytes this migration just copied keeps its provenance;
    # a pre-existing target is re-verified before any label moves to it, and
    # an already-registered target row keeps its own metadata untouched.
    provenance = conn.execute(
        "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height "
        "FROM synced_files WHERE file_path = %s", (old_name,)
    ).fetchone()
    if provenance is None:
        provenance = ("unknown", None, None, None)
    if not copied:
        provenance = _target_provenance(new_path, provenance)
    with conn:
        conn.execute("DELETE FROM synced_files WHERE file_path = %s", (old_name,))
        if copied:
            # The bytes now under new_path are the ones this call copied: the
            # target row's artwork metadata must be replaced, including with
            # unknown/NULL when the source had no recorded provenance.
            conn.execute("""INSERT INTO synced_files
                (file_path, video_id, category, created_at,
                 artwork_source, artwork_sha256, artwork_width, artwork_height)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (file_path) DO UPDATE SET video_id=EXCLUDED.video_id,
                    category=EXCLUDED.category, created_at=EXCLUDED.created_at,
                    artwork_source=EXCLUDED.artwork_source,
                    artwork_sha256=EXCLUDED.artwork_sha256,
                    artwork_width=EXCLUDED.artwork_width,
                    artwork_height=EXCLUDED.artwork_height""",
                (new_path.name, video_id, category, created_at,
                 str(provenance[0] or "unknown"), provenance[1], provenance[2], provenance[3]))
        else:
            conn.execute("""INSERT INTO synced_files
                (file_path, video_id, category, created_at,
                 artwork_source, artwork_sha256, artwork_width, artwork_height)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (file_path) DO UPDATE SET video_id=EXCLUDED.video_id,
                    category=EXCLUDED.category, created_at=EXCLUDED.created_at""",
                (new_path.name, video_id, category, created_at,
                 str(provenance[0] or "unknown"), provenance[1], provenance[2], provenance[3]))


def _configured_resolver_public_urls(values: tuple[str, ...] | None = None) -> tuple[str, ...]:
    if values:
        return tuple(value for value in values if value)
    try:
        from sync.sync_settings import RESOLVER_PUBLIC_URL
        return tuple(dict.fromkeys(filter(None, (RESOLVER_PUBLIC_URL, os.getenv("STREAM_PUBLIC_URL_TELEGRAM")))))
    except Exception:
        return tuple(filter(None, (os.getenv("RESOLVER_PUBLIC_URL"), os.getenv("STREAM_PUBLIC_URL_TELEGRAM"))))


def _resolver_path_prefixes(parsed, resolver_public_urls: tuple[str, ...] | None) -> tuple[str, ...]:
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        return ()
    try:
        # Accessing .port raises for an out-of-range port, and such a URL can
        # never name this resolver, so it must not fall back to the default.
        parsed_port = parsed.port
    except ValueError:
        return ()
    parsed_port = parsed_port or (443 if parsed.scheme == "https" else 80)
    prefixes = []
    for configured_url in _configured_resolver_public_urls(resolver_public_urls):
        try:
            configured = urlparse(configured_url)
            configured_port = configured.port or (443 if configured.scheme == "https" else 80)
        except ValueError:
            continue
        if (configured.scheme in {"http", "https"} and not configured.username and not configured.password
                and bool(parsed.hostname) and bool(configured.hostname)
                and parsed.scheme.lower() == configured.scheme.lower()
                and parsed.hostname.lower() == configured.hostname.lower()
                and parsed_port == configured_port):
            prefixes.append(configured.path.rstrip("/"))
    return tuple(prefixes)


def _legacy_stream_video_id_from_url(url: str, resolver_public_urls: tuple[str, ...] | None) -> str | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.query not in {"", "mode=proxy"} or parsed.fragment:
        return None
    for base_path in _resolver_path_prefixes(parsed, resolver_public_urls):
        path = parsed.path
        if base_path:
            if not path.startswith(f"{base_path}/"):
                continue
            path = path[len(base_path):]
        for route_prefix in ("/admin/play/", "/play/"):
            if path.startswith(route_prefix) and path.endswith("/stream"):
                video_id = unquote(path[len(route_prefix):-len("/stream")])
                return video_id if video_id and "/" not in video_id and "\\" not in video_id else None
    return None


def remove_owned_legacy_stream_file(
    path: Path, video_id: str, resolver_public_urls: tuple[str, ...] | None = None,
) -> bool:
    """Remove only a registered pointer that still contains its original Adult Hub route."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        url = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return False
    if _legacy_stream_video_id_from_url(url, resolver_public_urls) == video_id:
        try:
            path.unlink()
            return True
        except OSError:
            return False
    return False


def _legacy_stream_video_id(path: Path, resolver_public_urls: tuple[str, ...] | None = None) -> str | None:
    """Identify old Adult Hub pointers so unregistered duplicates can be retired too."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        url = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return _legacy_stream_video_id_from_url(url, resolver_public_urls)


def _safe_legacy_stream_path(stored_path: str, media_dir: Path) -> Path | None:
    if stored_path.startswith("/media/adult/"):
        relative = Path(stored_path[len("/media/adult/"):])
    else:
        candidate = Path(stored_path)
        relative = Path(candidate.name) if candidate.is_absolute() else candidate
    try:
        root = media_dir.resolve()
        path = root / relative
        if not path.resolve(strict=False).is_relative_to(root):
            return None
    except (OSError, RuntimeError):
        return None
    cursor = root
    for part in path.relative_to(root).parts:
        cursor /= part
        if cursor.is_symlink():
            return None
    return path


def _migrate_synced_file_row(conn: db.Connection, media_dir: Path, svc: DataMigrationServices,
                            row: tuple[Any, Any, Any, Any]) -> None:
    old_name, video_id, category, created_at = row
    try:
        old_suffix = Path(str(old_name)).suffix.lower()
        if old_suffix not in {".jpg", ".strm"}:
            return
        artwork_name = str(old_name) if old_suffix == ".jpg" else str(Path(str(old_name)).with_suffix(".jpg"))
        old_path = svc.resolve_media_path(artwork_name, media_dir)
    except ValueError as e:
        svc.logger.warning("Skipping unsafe media record: %s", e)
        return
    new_path = media_dir / f"{svc.stable_media_basename(video_id)}.jpg"
    if new_path.is_symlink() or (new_path.exists() and not new_path.is_file()):
        svc.logger.warning("Skipping unsafe artwork target for %s", video_id)
        return
    copied = _copy_sidecar_files(old_path, new_path)
    if str(old_name) != new_path.name:
        _replace_synced_file_row(conn, old_name, new_path, video_id, category, created_at,
                                 copied=copied)
    remove_owned_legacy_stream_file(old_path.with_suffix(".strm"), str(video_id), svc.resolver_public_urls)
    if old_path != new_path and old_path.is_file() and not old_path.is_symlink():
        old_path.unlink(missing_ok=True)


def _remove_orphan_synced_stream_rows(conn: db.Connection, media_dir: Path,
                                      svc: DataMigrationServices) -> None:
    rows = conn.execute(
        "SELECT sf.file_path, sf.video_id FROM synced_files sf "
        "LEFT JOIN videos v ON v.id=sf.video_id "
        "WHERE v.id IS NULL AND lower(sf.file_path) LIKE '%.strm'"
    ).fetchall()
    for stored_path, video_id in rows:
        legacy_path = _safe_legacy_stream_path(str(stored_path), media_dir)
        if legacy_path is None:
            continue
        remove_owned_legacy_stream_file(legacy_path, str(video_id), svc.resolver_public_urls)
        with conn:
            conn.execute(
                "DELETE FROM synced_files sf WHERE sf.file_path=%s AND sf.video_id=%s "
                "AND NOT EXISTS (SELECT 1 FROM videos v WHERE v.id=sf.video_id)",
                (stored_path, video_id),
            )


def _cleanup_unregistered_legacy_streams(conn: db.Connection, media_dir: Path,
                                         svc: DataMigrationServices) -> None:
    try:
        cleaned = conn.execute(
            "SELECT value FROM meta WHERE key='legacy_stream_cleanup_version'"
        ).fetchone()
        if cleaned and cleaned[0] == "2":
            return
    except Exception:
        pass
    if not _configured_resolver_public_urls(svc.resolver_public_urls):
        svc.logger.warning("Skipping legacy stream cleanup: RESOLVER_PUBLIC_URL is not configured")
        return
    try:
        for root, dirs, filenames in os.walk(media_dir, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for name in filenames:
                if Path(name).suffix.lower() != ".strm":
                    continue
                path = Path(root) / name
                try:
                    video_id = _legacy_stream_video_id(path, svc.resolver_public_urls)
                except Exception as exc:
                    # One unreadable pointer must not abort the whole sweep.
                    svc.logger.debug("Skipping unreadable legacy stream %s: %s", name, exc)
                    continue
                if video_id:
                    remove_owned_legacy_stream_file(path, video_id, svc.resolver_public_urls)
        with conn:
            conn.execute(
                "INSERT INTO meta (key,value) VALUES ('legacy_stream_cleanup_version','2') "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
            )
    except Exception as exc:
        svc.logger.warning("Could not finish legacy stream cleanup: %s", exc)


def migrate_synced_files(conn: db.Connection, media_dir: Path, *,
                         services: Optional[DataMigrationServices] = None) -> None:
    """Replace legacy stream-file anchors with stable poster paths and remove owned pointers."""
    svc = _resolve_default_services(services)
    if media_dir.is_symlink() or not media_dir.is_dir():
        svc.logger.warning("Skipping media migration: media directory is unavailable or unsafe: %s", media_dir)
        return
    try:
        artwork_migration = conn.execute(
            "SELECT value FROM meta WHERE key='synced_files_artwork_version'"
        ).fetchone()
    except Exception:
        artwork_migration = None
    rows = [] if artwork_migration and artwork_migration[0] == "2" else conn.execute(
        "SELECT sf.file_path, sf.video_id, sf.category, sf.created_at "
        "FROM synced_files sf JOIN videos v ON v.id=sf.video_id"
    ).fetchall()
    for row in rows:
        _migrate_synced_file_row(conn, media_dir, svc, row)
    if not artwork_migration or artwork_migration[0] != "2":
        with conn:
            conn.execute(
                "INSERT INTO meta (key,value) VALUES ('synced_files_artwork_version','2') "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
            )
    _remove_orphan_synced_stream_rows(conn, media_dir, svc)
    _cleanup_unregistered_legacy_streams(conn, media_dir, svc)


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


