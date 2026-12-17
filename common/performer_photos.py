"""Deterministic, metadata-only selection of performer artwork.

The catalogue stores a thumbnail value per performer name in
``performer_photos.thumb``.  Historically the value could be an external URL,
an empty string, a duplicate row under a different letter case, or a local
path whose file has disappeared.  Only a regular non-empty local file inside
the configured media root can ever be served by the artwork route, so every
caller (artwork endpoint, list, detail, stats refresh and audit) uses the
helpers here to agree on what is displayable.

No helper in this module reads image contents.  The artwork route performs its
existing black-frame check only after a candidate has been selected.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from typing import Any, Iterable, Sequence

_URI_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_ALLOWED_FALLBACK_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_FALLBACK_SUBDIRS = (".photos", "photos", "")
_MEDIA_SIGNATURE_DIRS = ("", "performers", ".photos", "photos")


@dataclass(frozen=True)
class PhotoRow:
    """One raw ``performer_photos`` row, kept close to the database shape."""

    name: str
    thumb: str
    updated_at: Any = None


@dataclass(frozen=True)
class ClassifiedPhoto:
    """The metadata classification of one stored thumbnail value."""

    spelling: str
    thumb: str
    updated_at: Any
    status: str
    path: Path | None = None
    resource_key: tuple[Any, ...] | None = None

    @property
    def displayable(self) -> bool:
        return self.status in ("local_ok", "local_unverified") and self.resource_key is not None


def current_media_root() -> Path:
    """Return the media root shared by resolver and sync for the current process.

    An explicit ``MEDIA_DIR``/``MEDIA_PATH`` wins so tests and containers can
    point the same code at an isolated directory.  Otherwise the already
    imported resolver configuration is used, matching ``resolver.admin``.
    """
    raw = (os.environ.get("MEDIA_DIR") or os.environ.get("MEDIA_PATH") or "").strip()
    if not raw:
        admin_module = sys.modules.get("resolver.admin")
        if admin_module is not None:
            raw = str(getattr(admin_module, "MEDIA_DIR", "") or "").strip()
    if not raw:
        raw = "/media/adult" if Path("/media/adult").is_dir() else "./media/adult"
    return Path(raw).resolve()


def media_root_ready(media_root: Path) -> bool:
    """True when the media root is a readable, non-empty directory.

    A missing or empty mount is deliberately treated as unverified rather than
    as "every photo vanished": conservative structural counting keeps existing
    flags instead of mass-marking the library as missing artwork.
    """
    try:
        root = Path(media_root)
        if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
            return False
        with os.scandir(root) as entries:
            return next(entries, None) is not None
    except OSError:
        return False


def media_root_signature(media_root: Path) -> str:
    """Cheap directory metadata signature used to invalidate cached stats.

    Only the root and the few directories performer artwork can live in are
    inspected; the media tree is never scanned recursively.  Adding or
    removing a file changes its parent directory timestamp, which causes the
    next read to rebuild ``performer_stats`` once.
    """
    root = Path(media_root)
    ready = media_root_ready(root)
    if not ready:
        return "unverified"
    parts = [f"ready:{root}"]
    for sub in _MEDIA_SIGNATURE_DIRS:
        directory = (root / sub) if sub else root
        try:
            st = os.stat(directory)
            parts.append(f"{sub or '.'}:{st.st_mtime_ns}:{st.st_ino}:{st.st_mode}")
        except OSError:
            parts.append(f"{sub or '.'}:absent")
    return "|".join(parts)


def normalize_thumb(value: Any) -> str:
    return str(value or "").strip()


def is_external_url(value: Any) -> bool:
    text = normalize_thumb(value)
    return bool(_URI_SCHEME.match(text))


def _safe_relative_parts(value: Any) -> list[str] | None:
    """Split a stored relative thumbnail path, rejecting traversal and absolutes."""
    text = normalize_thumb(value)
    if not text or "\x00" in text or "\\" in text:
        return None
    pure = PurePosixPath(text)
    if pure.is_absolute():
        return None
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return parts


def resolve_local_thumb(media_root: Path, value: Any) -> tuple[Path | None, str]:
    """Validate one local thumbnail path with metadata only.

    Returns ``(resolved_path, status)``.  Any symlink in the path, traversal,
    non-regular file, unreadable file or zero-byte file is rejected.
    """
    return _resolve_local_thumb_from_root(Path(media_root).resolve(), value)


def _lstat_component(
    current: Path,
    *,
    is_dir: bool,
    dir_cache: dict[Path, tuple[str, os.stat_result | None]] | None,
) -> tuple[str, os.stat_result | None]:
    if is_dir and dir_cache is not None:
        cached = dir_cache.get(current)
        if cached is not None:
            return cached
    try:
        current_stat = os.lstat(current)
    except FileNotFoundError:
        result: tuple[str, os.stat_result | None] = ("missing", None)
    except OSError:
        result = ("unreadable", None)
    else:
        if stat.S_ISLNK(current_stat.st_mode):
            result = ("symlink", None)
        elif is_dir and not stat.S_ISDIR(current_stat.st_mode):
            result = ("not_regular", None)
        elif not is_dir and not stat.S_ISREG(current_stat.st_mode):
            result = ("not_regular", None)
        else:
            result = ("ok", current_stat)
    if is_dir and dir_cache is not None:
        dir_cache[current] = result
    return result


def _inspect_local_thumb(
    root: Path,
    value: Any,
    dir_cache: dict[Path, tuple[str, os.stat_result | None]] | None = None,
) -> tuple[Path | None, str, os.stat_result | None]:
    parts = _safe_relative_parts(value)
    if parts is None:
        return None, "unsafe_path", None
    current = root
    final_stat = None
    for index, part in enumerate(parts):
        current = current / part
        status, current_stat = _lstat_component(
            current, is_dir=index < len(parts) - 1, dir_cache=dir_cache,
        )
        if status != "ok":
            return None, status, None
        final_stat = current_stat
    assert final_stat is not None
    # Every component was lstat'ed from the resolved root down and no symlink
    # or traversal part was allowed, so ``current`` is already the safe path.
    if not current.is_relative_to(root):
        return None, "outside_root", None
    try:
        if not os.access(current, os.R_OK):
            return None, "unreadable", None
    except OSError:
        return None, "unreadable", None
    if final_stat.st_size <= 0:
        return None, "zero_bytes", None
    return current, "local_ok", final_stat


def _resolve_local_thumb_from_root(
    root: Path,
    value: Any,
    dir_cache: dict[Path, tuple[str, os.stat_result | None]] | None = None,
) -> tuple[Path | None, str]:
    path, status, _stat_result = _inspect_local_thumb(root, value, dir_cache)
    return path, status


def _updated_sort_key(value: Any) -> tuple[int, float]:
    if value is None:
        return (1, 0.0)
    if hasattr(value, "timestamp"):
        try:
            return (0, float(value.timestamp()))
        except (TypeError, ValueError, OSError):
            return (0, 0.0)
    try:
        return (0, float(value))
    except (TypeError, ValueError):
        return (0, 0.0)


def _candidate_sort_key(canonical_name: str, candidate: ClassifiedPhoto) -> tuple:
    updated_missing, updated_value = _updated_sort_key(candidate.updated_at)
    return (
        0 if candidate.spelling == canonical_name else 1,
        updated_missing,
        -updated_value,
        candidate.spelling,
        candidate.thumb,
    )


def classify_rows(
    rows: Iterable[tuple[Any, Any, Any] | PhotoRow],
    media_root: Path,
    *,
    verify_files: bool,
) -> dict[str, list[ClassifiedPhoto]]:
    """Classify photo rows once and group them by lowercased stored name.

    ``verify_files=False`` is the unmounted-media fallback: URLs and empty or
    unsafe paths are still excluded, while local paths are counted
    structurally so an absent mount never marks the whole library missing.
    """
    root = Path(media_root).resolve()
    path_cache: dict[str, tuple[str, Path | None, tuple[Any, ...] | None]] = {}
    dir_cache: dict[Path, tuple[str, os.stat_result | None]] = {}
    grouped: dict[str, list[ClassifiedPhoto]] = {}
    for row in rows:
        if isinstance(row, PhotoRow):
            spelling, thumb, updated_at = row.name, row.thumb, row.updated_at
        else:
            spelling, thumb, updated_at = row[0], row[1], row[2]
        spelling_text = str(spelling or "")
        thumb_text = normalize_thumb(thumb)
        key = spelling_text.strip().lower()
        if not thumb_text:
            status, path, resource = "empty", None, None
        elif is_external_url(thumb_text):
            status, path, resource = "external_url", None, None
        elif not verify_files:
            parts = _safe_relative_parts(thumb_text)
            if parts is None:
                status, path, resource = "unsafe_path", None, None
            else:
                status = "local_unverified"
                path = None
                resource = ("path", "/".join(parts))
        else:
            cached = path_cache.get(thumb_text)
            if cached is None:
                path, status, file_stat = _inspect_local_thumb(root, thumb_text, dir_cache)
                resource = (
                    (file_stat.st_dev, file_stat.st_ino)
                    if path is not None and file_stat is not None
                    else None
                )
                cached = (status, path, resource)
                path_cache[thumb_text] = cached
            status, path, resource = cached
        grouped.setdefault(key, []).append(
            ClassifiedPhoto(
                spelling=spelling_text,
                thumb=thumb_text,
                updated_at=updated_at,
                status=status,
                path=path,
                resource_key=resource,
            )
        )
    return grouped


def load_photo_rows(conn: Any, names: Sequence[str] | None = None) -> list[tuple[Any, Any, Any]]:
    """Read raw photo rows, optionally bounded to the requested lowercased names."""
    if names is None:
        return conn.execute(
            "SELECT name, thumb, updated_at FROM performer_photos"
        ).fetchall()
    wanted = sorted({str(name or "").strip().lower() for name in names if str(name or "").strip()})
    if not wanted:
        return []
    return conn.execute(
        "SELECT name, thumb, updated_at FROM performer_photos "
        "WHERE lower(name) = ANY(%s)",
        (wanted,),
    ).fetchall()


def load_photo_index(
    conn: Any,
    names: Sequence[str] | None,
    media_root: Path,
    *,
    verify_files: bool | None = None,
) -> dict[str, list[ClassifiedPhoto]]:
    root = Path(media_root)
    if verify_files is None:
        verify_files = media_root_ready(root)
    return classify_rows(load_photo_rows(conn, names), root, verify_files=verify_files)


def displayable_resources(
    index: dict[str, list[ClassifiedPhoto]],
    canonical_name: str,
) -> set[tuple[Any, ...]]:
    """Distinct displayable local resources for one canonical name."""
    rows = index.get(str(canonical_name or "").strip().lower(), [])
    return {
        candidate.resource_key
        for candidate in rows
        if candidate.displayable and candidate.resource_key is not None
    }


def candidate_paths(
    index: dict[str, list[ClassifiedPhoto]],
    canonical_name: str,
) -> list[Path]:
    """Metadata-valid local files for one name in deterministic preference order."""
    rows = index.get(str(canonical_name or "").strip().lower(), [])
    ordered = sorted(rows, key=lambda candidate: _candidate_sort_key(canonical_name, candidate))
    paths: list[Path] = []
    seen_resources: set[tuple[Any, ...]] = set()
    for candidate in ordered:
        if candidate.status != "local_ok" or candidate.path is None:
            continue
        resource = candidate.resource_key
        if resource is not None and resource in seen_resources:
            continue
        if resource is not None:
            seen_resources.add(resource)
        paths.append(candidate.path)
    return paths


def performer_photo_paths(
    conn: Any,
    canonical_name: str,
    media_root: Path,
) -> list[Path]:
    """Return every metadata-valid local performer photo path in preference order."""
    rows = conn.execute(
        "SELECT name, thumb, updated_at FROM performer_photos "
        "WHERE lower(name) = lower(%s)",
        (canonical_name,),
    ).fetchall()
    index = classify_rows(rows, Path(media_root), verify_files=True)
    return candidate_paths(index, canonical_name)


def _safe_fallback_stem(stem: str) -> bool:
    text = str(stem or "")
    if not text or text in (".", "..") or "\x00" in text:
        return False
    return "/" not in text and "\\" not in text


def _dir_entry_names(
    directory: Path,
    dir_cache: dict[Any, Any] | None,
) -> set[str] | None:
    if dir_cache is None:
        return None
    cache_key = ("entries", directory)
    if cache_key in dir_cache:
        return dir_cache[cache_key]
    try:
        with os.scandir(directory) as entries:
            names = {entry.name for entry in entries}
    except OSError:
        names = None
    dir_cache[cache_key] = names
    return names


def _fallback_entries(
    root: Path,
    stem: str,
    dir_cache: dict[Any, Any] | None = None,
) -> list[tuple[Path, tuple[Any, ...]]]:
    if not _safe_fallback_stem(stem):
        return []
    entries: list[tuple[Path, tuple[Any, ...]]] = []
    seen_resources: set[tuple[Any, ...]] = set()
    for sub in _FALLBACK_SUBDIRS:
        directory = (root / sub) if sub else root
        dir_names = _dir_entry_names(directory, dir_cache)
        if dir_cache is not None and dir_names is None:
            continue
        for ext in _ALLOWED_FALLBACK_EXTENSIONS:
            filename = f"{stem}{ext}"
            if dir_names is not None and filename not in dir_names:
                continue
            relative = filename if not sub else f"{sub}/{filename}"
            path, status, file_stat = _inspect_local_thumb(root, relative, dir_cache)
            if path is None or status != "local_ok" or file_stat is None:
                continue
            resource = (file_stat.st_dev, file_stat.st_ino)
            if resource in seen_resources:
                continue
            seen_resources.add(resource)
            entries.append((path, resource))
    return entries


def fallback_photo_paths(
    media_root: Path,
    stem: str,
    dir_cache: dict[Path, tuple[str, os.stat_result | None]] | None = None,
    *,
    resolved_root: bool = False,
) -> list[Path]:
    """Existing name-based fallback search, now safe and exhaustive over candidates."""
    root = Path(media_root) if resolved_root else Path(media_root).resolve()
    return [path for path, _resource in _fallback_entries(root, stem, dir_cache)]


def fallback_displayable_resources(
    media_root: Path,
    canonical_name: str,
    dir_cache: dict[Path, tuple[str, os.stat_result | None]] | None = None,
    *,
    resolved_root: bool = False,
) -> set[tuple[Any, ...]]:
    """Distinct metadata-valid fallback resources for one canonical name.

    Callers check ``media_root_ready`` first (or pass only when it is true) so
    an absent mount never invents or removes fallback artwork.
    """
    root = Path(media_root) if resolved_root else Path(media_root).resolve()
    return {
        resource
        for _path, resource in _fallback_entries(
            root, str(canonical_name or "").strip(), dir_cache,
        )
    }


def conflicting_alias_names(conn: Any, tables: set[str], names: Sequence[str]) -> set[str]:
    """Lowercased names that are approved aliases of more than one active catalog id."""
    wanted = sorted({str(name or "").strip().lower() for name in names if str(name or "").strip()})
    if not wanted or "performer_catalog" not in tables or "performer_catalog_aliases" not in tables:
        return set()
    rows = conn.execute(
        "SELECT lower(a.alias) FROM performer_catalog_aliases a "
        "JOIN performer_catalog c ON c.id = a.performer_id "
        "WHERE c.active = true AND a.approved = true AND lower(a.alias) = ANY(%s) "
        "GROUP BY lower(a.alias) HAVING count(DISTINCT c.id) > 1",
        (wanted,),
    ).fetchall()
    return {str(row[0]).strip().lower() for row in rows}


def shared_canonical_conflicts(conn: Any, tables: set[str], names: Sequence[str]) -> set[str]:
    """Names shared by more than one active/materialised canonical identity."""
    wanted = sorted({str(name or "").strip().lower() for name in names if str(name or "").strip()})
    if not wanted:
        return set()
    conflicts: set[str] = set()
    if "performer_stats" in tables:
        rows = conn.execute(
            "SELECT lower(canonical_name) FROM performer_stats "
            "WHERE lower(canonical_name) = ANY(%s) "
            "GROUP BY lower(canonical_name) HAVING count(DISTINCT canonical_id) > 1",
            (wanted,),
        ).fetchall()
        conflicts.update(str(row[0]).strip().lower() for row in rows)
    if "performer_catalog" in tables:
        rows = conn.execute(
            "SELECT lower(name) FROM performer_catalog "
            "WHERE active = true AND lower(name) = ANY(%s) "
            "GROUP BY lower(name) HAVING count(*) > 1",
            (wanted,),
        ).fetchall()
        conflicts.update(str(row[0]).strip().lower() for row in rows)
    return conflicts


def identity_conflict_for_name(
    conn: Any,
    tables: set[str],
    canonical_name: str,
    *,
    clean_id: str | None = None,
) -> bool:
    """Return True when a name cannot be attributed safely to one identity."""
    name = str(canonical_name or "").strip()
    if not name:
        return False
    if shared_canonical_conflicts(conn, tables, [name]):
        return True
    if clean_id and str(clean_id).startswith("name:"):
        if conflicting_alias_names(conn, tables, [name]):
            return True
    return False
