"""Preview and execution of fuzzy performer merges."""

import hashlib
import logging
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)


def preview_performer_merge(db_url, alias, canonical, *, _core):
    """Describe the effects of merging one alias into a canonical name, read-only.

    Mirrors ``execute_performer_merges`` matching (case-insensitive exact names)
    so the reported counts match what a queued merge would actually change.
    """
    alias_c = (alias or "").strip()
    canonical_c = (canonical or "").strip()
    result: Dict[str, Any] = {
        "alias": alias_c, "canonical": canonical_c,
        "valid_canonical": False, "safe_alias": False,
        "alias_videos": 0, "canonical_videos": 0,
        "resolved_canonical": canonical_c, "aliases_affected": 0,
        "has_photo": False, "canonical_has_photo": False,
        "has_bio": False, "canonical_has_bio": False,
        "manual_overrides": [],
        "warnings": [],
    }
    if not alias_c or not canonical_c or alias_c == canonical_c:
        result["warnings"].append("Alias and canonical must be two distinct, non-empty names.")
        return result
    result["valid_canonical"] = _core["is_valid_performer_name"](canonical_c)
    if not result["valid_canonical"]:
        result["warnings"].append(f"'{canonical_c}' is not a valid canonical performer name.")
    result["safe_alias"] = _core["is_safe_alias"](alias_c, canonical_c)
    if not result["safe_alias"]:
        result["warnings"].append("The alias is too generic; it will not be recorded for future syncs.")

    path = db_url or _core["DB_URL"] or None
    alias_key, canonical_key = alias_c.lower(), canonical_c.lower()
    conn = _core["connect"](path)
    try:
        tables = _core["table_names"](conn)
        if "video_performers" in tables:
            _count_preview_video_mentions(conn, alias_key, canonical_key, result)
        mapping = _load_alias_mapping(conn, tables)
        existing = mapping.get(alias_key)
        if existing and existing.lower() != canonical_key:
            result["warnings"].append(
                f"'{alias_c}' is already mapped to '{existing}'; the merge follows that chain.")
        resolved = _resolve_alias_chain(canonical_c, mapping)
        result["resolved_canonical"] = resolved
        result["aliases_affected"] = 1 if _core["is_safe_alias"](alias_c, resolved) else 0
        _fill_preview_name_presence(conn, tables, alias_c, canonical_c, result, _core)
        from common.performer_profiles import merge_override_names
        result["manual_overrides"] = merge_override_names(conn, alias_c, resolved)
        if result["manual_overrides"]:
            result["warnings"].append(
                "Reset manual performer profile overrides before merging these identities."
            )
        result["revision"] = _core["performer_merge_revision"](conn, alias_c, resolved)
    finally:
        conn.close()
    _append_preview_notices(result)
    return result


def _count_preview_video_mentions(conn, alias_key: str, canonical_key: str, result: Dict[str, Any]) -> None:
    """Count videos whose performer list contains the alias and the canonical name.

    The trigger-maintained ``video_performers`` junction holds the same raw
    string entries as the JSON lists (blank and non-string entries are dropped
    on both sides), so two indexed counts replace the full catalog JSON scan.
    """
    for name_key, field in ((alias_key, "alias_videos"), (canonical_key, "canonical_videos")):
        result[field] = int(conn.execute(
            "SELECT count(DISTINCT video_id) FROM video_performers "
            "WHERE lower(performer_name) = %s", (name_key,),
        ).fetchone()[0])


def _load_alias_mapping(conn, tables) -> Dict[str, str]:
    """Return the stored alias -> canonical mapping keyed by lowercase alias."""
    mapping: Dict[str, str] = {}
    if "performer_aliases" in tables:
        for stored_alias, stored_canonical in conn.execute("SELECT alias, canonical FROM performer_aliases"):
            mapping[(stored_alias or "").strip().lower()] = (stored_canonical or "").strip()
    return mapping


def _resolve_alias_chain(canonical_c: str, mapping: Dict[str, str]) -> str:
    """Follow stored alias mappings from the canonical name until the chain ends or loops."""
    resolved, seen = canonical_c, set()
    while resolved.lower() in mapping and resolved.lower() not in seen:
        seen.add(resolved.lower())
        resolved = mapping[resolved.lower()]
    return resolved


def _fill_preview_name_presence(conn, tables, alias_c: str, canonical_c: str, result: Dict[str, Any], _core) -> None:
    """Record whether the alias and canonical names already have photo and bio rows."""
    if "performer_photos" in tables:
        result["has_photo"] = _core["_name_exists"](conn, "performer_photos", alias_c)
        result["canonical_has_photo"] = _core["_name_exists"](conn, "performer_photos", canonical_c)
    if "performer_bios" in tables:
        result["has_bio"] = _core["_name_exists"](conn, "performer_bios", alias_c)
        result["canonical_has_bio"] = _core["_name_exists"](conn, "performer_bios", canonical_c)


def _append_preview_notices(result: Dict[str, Any]) -> None:
    """Add the warnings that depend on counts gathered from the database."""
    if result["alias_videos"] == 0:
        result["warnings"].append("No videos currently reference the alias; only metadata may change.")
    if result["has_photo"] and not result["canonical_has_photo"]:
        result["warnings"].append("The alias photo will become the canonical photo.")
    if result["has_bio"] and not result["canonical_has_bio"]:
        result["warnings"].append("The alias biography will become the canonical biography.")


def performer_merge_revision(conn, alias, canonical, *, _core, legacy=False):
    """Fingerprint the catalog, people metadata, alias map and file registry a merge may change."""
    tables = _core["table_names"](conn)
    alias_key, canonical_key = alias.strip().lower(), canonical.strip().lower()
    payload: Dict[str, Any] = {"alias": alias_key, "canonical": canonical_key}
    if "performer_profile_overrides" in tables:
        payload["profile_overrides"] = conn.execute(
            "SELECT name,fields,revision FROM performer_profile_overrides "
            "WHERE lower(name) IN (%s,%s) ORDER BY lower(name)", (alias_key, canonical_key)
        ).fetchall()
    if "performer_aliases" in tables:
        payload["aliases"] = _revision_alias_rows(conn, alias_key, canonical_key, legacy)
    impacted_ids, video_rows = _collect_revision_videos(conn, tables, alias_key, canonical_key, _core)
    payload["videos"] = video_rows
    _add_revision_people_tables(conn, tables, alias_key, canonical_key, payload)
    if "synced_files" in tables and impacted_ids:
        payload["files"] = conn.execute(
            "SELECT file_path,video_id FROM synced_files WHERE video_id=ANY(%s) ORDER BY video_id,file_path",
            (impacted_ids,),
        ).fetchall()
    payload_json = _core["json"].dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    return digest if legacy else "v2:" + digest


def _revision_alias_rows(conn, alias_key: str, canonical_key: str, legacy: bool) -> list:
    """Return the alias mapping rows that feed the revision fingerprint."""
    mapping = conn.execute("SELECT alias,canonical FROM performer_aliases ORDER BY lower(alias),alias").fetchall()
    if legacy:
        return mapping
    # Only mappings that the merge reads or rewrites affect this pair.
    return [tuple(row) for row in mapping
            if str(row[0] or "").strip().lower() in {alias_key, canonical_key}
            or str(row[1] or "").strip().lower() == alias_key]


def _collect_revision_videos(conn, tables, alias_key: str, canonical_key: str, _core) -> Tuple[List[str], list]:
    """Return ids and (id, performers) rows of videos that mention either name."""
    impacted_ids = []
    video_rows = []
    if "videos" in tables:
        for video_id, raw in conn.execute(
                "SELECT id,performers FROM videos WHERE performers <> '[]'::jsonb ORDER BY id"):
            try:
                performers = _core["_json_list"](raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(performers, list):
                continue
            names = {str(name).strip().lower() for name in performers if isinstance(name, str)}
            if alias_key in names or canonical_key in names:
                impacted_ids.append(str(video_id))
                video_rows.append((str(video_id), performers))
    return impacted_ids, video_rows


def _add_revision_people_tables(conn, tables, alias_key: str, canonical_key: str, payload: Dict[str, Any]) -> None:
    """Add the name-filtered rows of the people metadata tables to the fingerprint payload."""
    for table, columns in (("performer_photos", "name,thumb,updated_at"),
                           ("performer_bios", "name,bio,birth,aliases,updated_at")):
        if table not in tables:
            continue
        records = conn.execute(
            f"SELECT {columns} FROM {table} WHERE lower(name) IN (%s,%s) "
            "ORDER BY lower(name),name",
            (alias_key, canonical_key),
        ).fetchall()
        payload[table] = [tuple(row) for row in records]


def _name_exists(conn, table, name, *, _core):
    return conn.execute(
        f"SELECT 1 FROM {table} WHERE lower(name)=lower(%s) LIMIT 1", (name,)).fetchone() is not None


def _merge_alias_values(existing, incoming, *, _core):
    """Union two ``performer_bios.aliases`` values, canonical entries first."""
    merged: List[str] = []
    seen = set()
    for value in (existing, incoming):
        for name in _core["_json_list"](value):
            if not isinstance(name, str):
                continue
            key = name.strip().casefold()
            if key and key not in seen:
                seen.add(key)
                merged.append(name)
    return _core["json"].dumps(merged)


def _clean_merge_pairs(merges, _core) -> Dict[str, str]:
    """Strip and deduplicate input alias/canonical pairs, keeping only valid canonical names."""
    clean_merges: Dict[str, str] = {}
    for alias, canonical in merges:
        alias_c = (alias or "").strip()
        canon_c = (canonical or "").strip()
        if alias_c and canon_c and alias_c != canon_c and _core["is_valid_performer_name"](canon_c):
            clean_merges[alias_c] = canon_c
    return clean_merges


def _resolve_merge_chains(clean_merges: Dict[str, str]) -> Dict[str, str]:
    """Resolve merge chains (A -> B and B -> C ==> A -> C) to their final canonical name."""
    resolved_merges: Dict[str, str] = {}
    for alias, canon in clean_merges.items():
        curr = canon
        visited = {alias}
        while curr in clean_merges and curr not in visited:
            visited.add(curr)
            curr = clean_merges[curr]
        resolved_merges[alias] = curr
    return resolved_merges


FUZZY_MERGE_BACKUP_REUSE_HOURS = 6.0


def _merge_backup_reuse_seconds() -> float:
    """Return how long a pre-merge dump stays usable as the rollback point."""
    import os

    try:
        hours = float(os.getenv("FUZZY_MERGE_BACKUP_REUSE_HOURS",
                                FUZZY_MERGE_BACKUP_REUSE_HOURS))
    except (TypeError, ValueError):
        hours = FUZZY_MERGE_BACKUP_REUSE_HOURS
    return max(hours, 0.0) * 3600


def _reusable_merge_backup(directory, max_age_seconds: float):
    """Return the newest verified pre-merge dump inside the reuse window."""
    import time
    from pathlib import Path

    if max_age_seconds <= 0:
        return None
    cutoff = time.time() - max_age_seconds
    newest = None
    for path in Path(directory).glob("adulthub-pre-fuzzy-merge-*.dump.gz"):
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_size <= 0 or info.st_mtime < cutoff:
            continue
        if not path.with_name(path.name + ".sha256").is_file():
            continue
        if newest is None or info.st_mtime > newest[0]:
            newest = (info.st_mtime, path)
    return newest[1] if newest else None


def _make_merge_backup(db_url, _core) -> str:
    """Create - or reuse a recent - pre-merge database backup and log its path.

    A burst of queued merges used to dump the whole database once per batch: the
    archive is about 370 MB, and the worker produced one every half minute. The
    dump is a rollback point for the whole merge window rather than for a single
    batch, so a fresh archive is reused until it ages out.
    """
    from common.backup import backup_directory

    directory = backup_directory()
    reusable = _reusable_merge_backup(directory, _merge_backup_reuse_seconds())
    if reusable is not None:
        _core["logger"].info("Reusing pre-merge database backup: %s", reusable)
        return str(reusable)
    backup_path = str(_core["make_backup"](db_url))
    _core["logger"].info("Database backup created: %s", backup_path)
    return backup_path


def _assert_no_profile_overrides(conn, tables, resolved_merges: Dict[str, str]) -> None:
    """Refuse to merge names that still carry manual performer profile overrides."""
    # Profile ownership and reset snapshots are name-bound. Do not silently
    # discard or retarget a hand-edited profile during identity merging.
    if "performer_profile_overrides" in tables:
        from common.performer_profiles import merge_override_names
        for alias, canon in resolved_merges.items():
            protected = merge_override_names(conn, alias, canon)
            if protected:
                raise ValueError(
                    "Reset manual performer profile overrides before merging: "
                    + ", ".join(protected[:4])
                )


def _merge_performer_list(arr, resolved_merges: Dict[str, str], resolved_merges_lower: Dict[str, str]) -> Tuple[bool, List[Any]]:
    """Rewrite one video's performer list through the merge map; return (changed, new_list)."""
    changed = False
    new_list = []
    seen = set()
    for p in arr:
        target = resolved_merges.get(p) or resolved_merges_lower.get(str(p).lower(), p)
        if target and target not in seen:
            seen.add(target)
            new_list.append(target)
        if target != p or len(new_list) != len(arr):
            changed = True
    return changed, new_list


def _update_video_performers(conn, tables, resolved_merges: Dict[str, str], _core) -> List[Tuple[str, List[str], List[str]]]:
    """Step 1: rewrite videos.performers; return (video, previous cast, new cast)."""
    video_updates: List[Tuple[str, List[str], List[str]]] = []
    if "videos" not in tables:
        return video_updates
    resolved_merges_lower = {k.lower(): v for k, v in resolved_merges.items()}
    rows = conn.execute(
        "SELECT id, performers FROM videos WHERE performers <> '[]'::jsonb"
    ).fetchall()
    for vid_id, raw_json in rows:
        try:
            arr = _core["_json_list"](raw_json)
            if not arr:
                continue
        except Exception:
            logger.debug("Ignored exception in execute_performer_merges", exc_info=True)
            continue

        changed, new_list = _merge_performer_list(arr, resolved_merges, resolved_merges_lower)
        if changed and new_list != arr:
            # The previous array is kept for the undo journal: the cast is the only
            # copy of what this film credited before the merge.
            video_updates.append((vid_id, list(arr), new_list))

    for vid_id, _previous, new_list in video_updates:
        conn.execute(
            "UPDATE videos SET performers = %s WHERE id = %s",
            (_core["json"].dumps(new_list), vid_id),
        )
    return video_updates


def _migrate_photos(conn, tables, resolved_merges: Dict[str, str], _core) -> int:
    """Step 2: move alias photos to the canonical name; return how many were migrated."""
    photos_migrated = 0
    if "performer_photos" not in tables:
        return photos_migrated
    photo_rows = dict(
        conn.execute("SELECT name, thumb FROM performer_photos").fetchall()
    )
    photo_rows_lower = {k.lower(): (k, v) for k, v in photo_rows.items()}
    now_ts = int(_core["time"].time())
    for alias, canon in resolved_merges.items():
        if alias.lower() in photo_rows_lower:
            orig_alias, alias_thumb = photo_rows_lower[alias.lower()]
            canon_thumb = photo_rows.get(canon, "")
            if alias_thumb and not canon_thumb:
                conn.execute(
                    "INSERT INTO performer_photos (name, thumb, updated_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (name) DO UPDATE SET thumb=EXCLUDED.thumb, updated_at=EXCLUDED.updated_at",
                    (canon, alias_thumb, now_ts),
                )
                photos_migrated += 1
            conn.execute(
                "DELETE FROM performer_photos WHERE lower(name) = lower(%s)", (alias,)
            )
    return photos_migrated


def _migrate_bios(conn, tables, resolved_merges: Dict[str, str], _core) -> int:
    """Step 3: move alias biographies to the canonical name; return how many were migrated."""
    bios_migrated = 0
    if "performer_bios" not in tables:
        return bios_migrated
    bio_rows = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT name, bio, birth, aliases, updated_at FROM performer_bios"
        ).fetchall()
    }
    bio_rows_lower = {k.lower(): (k, v) for k, v in bio_rows.items()}
    for alias, canon in resolved_merges.items():
        if alias.lower() in bio_rows_lower:
            orig_alias, (raw_bio, raw_birth, raw_aliases, raw_updated_at) = bio_rows_lower[alias.lower()]
            if canon not in bio_rows:
                conn.execute(
                    "INSERT INTO performer_bios (name, bio, birth, aliases, updated_at) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (name) DO UPDATE SET bio=EXCLUDED.bio, birth=EXCLUDED.birth, "
                    "aliases=EXCLUDED.aliases, updated_at=EXCLUDED.updated_at",
                    (canon, raw_bio, raw_birth, raw_aliases, raw_updated_at),
                )
                bios_migrated += 1
            else:
                base_bio, base_birth, base_aliases, _ = bio_rows[canon]
                if (not base_bio and raw_bio) or (not base_birth and raw_birth):
                    # Fill the gaps but keep the canonical profile's
                    # own aliases; the merged name joins them.
                    conn.execute(
                        "INSERT INTO performer_bios (name, bio, birth, aliases, updated_at) VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT (name) DO UPDATE SET bio=EXCLUDED.bio, birth=EXCLUDED.birth, "
                        "aliases=EXCLUDED.aliases, updated_at=EXCLUDED.updated_at",
                        (
                            canon,
                            base_bio or raw_bio,
                            base_birth or raw_birth,
                            _merge_alias_values(base_aliases, raw_aliases, _core=_core),
                            raw_updated_at,
                        ),
                    )
                    bios_migrated += 1
            conn.execute("DELETE FROM performer_bios WHERE lower(name) = lower(%s)", (alias,))
    return bios_migrated


def _migrate_aliases(conn, tables, resolved_merges: Dict[str, str], _core) -> int:
    """Step 4: register safe aliases in performer_aliases; return how many were added."""
    aliases_added = 0
    if "performer_aliases" not in tables:
        return aliases_added
    for alias, canon in resolved_merges.items():
        if not _core["is_safe_alias"](alias, canon):
            continue
        conn.execute("DELETE FROM performer_aliases WHERE lower(alias) = lower(%s)", (canon,))
        conn.execute("UPDATE performer_aliases SET canonical = %s WHERE lower(canonical) = lower(%s)", (canon, alias))
        conn.execute(
            "INSERT INTO performer_aliases (alias, canonical) VALUES (%s, %s) "
            "ON CONFLICT(alias) DO UPDATE SET canonical = excluded.canonical",
            (alias.lower(), canon),
        )
        aliases_added += 1
    return aliases_added


def _journal_before(conn, tables, resolved_merges: Dict[str, str]) -> Dict[str, list]:
    """Read the rows a merge is about to replace, so an undo can put them back.

    Only the names involved are read: a profile the merge never touches stays
    outside the journal, which keeps one entry small enough to keep for months.
    """
    names = sorted({name for pair in resolved_merges.items() for name in pair})
    lowered = [name.lower() for name in names]
    before: Dict[str, list] = {"photos": [], "bios": [], "aliases": []}
    if "performer_photos" in tables:
        before["photos"] = [
            {"name": row[0], "thumb": row[1]}
            for row in conn.execute(
                "SELECT name, thumb FROM performer_photos"
                " WHERE lower(name) = ANY(%s)", (lowered,)).fetchall()]
    if "performer_bios" in tables:
        before["bios"] = [
            {"name": row[0], "bio": row[1], "birth": row[2], "aliases": row[3],
             "updated_at": row[4]}
            for row in conn.execute(
                "SELECT name, bio, birth, aliases, updated_at FROM performer_bios"
                " WHERE lower(name) = ANY(%s)", (lowered,)).fetchall()]
    if "performer_aliases" in tables:
        before["aliases"] = [
            {"alias": row[0], "canonical": row[1]}
            for row in conn.execute(
                "SELECT alias, canonical FROM performer_aliases"
                " WHERE lower(alias) = ANY(%s) OR lower(canonical) = ANY(%s)",
                (lowered, lowered)).fetchall()]
    return before


def _journal_after(conn, tables, resolved_merges: Dict[str, str],
                   video_updates: list) -> Dict[str, list]:
    """Read what the merge left behind, so an undo can tell later edits apart."""
    names = sorted({name for pair in resolved_merges.items() for name in pair})
    lowered = [name.lower() for name in names]
    after: Dict[str, list] = {"videos": [], "photos": [], "bios": [], "aliases": []}
    for video_id, _previous, _new in video_updates:
        row = conn.execute("SELECT performers FROM videos WHERE id = %s",
                           (video_id,)).fetchone()
        after["videos"].append({"video_id": video_id,
                                "cast": _core_json_list(row[0]) if row else []})
    if "performer_photos" in tables:
        after["photos"] = [
            {"name": row[0], "thumb": row[1]}
            for row in conn.execute(
                "SELECT name, thumb FROM performer_photos"
                " WHERE lower(name) = ANY(%s)", (lowered,)).fetchall()]
    if "performer_bios" in tables:
        after["bios"] = [
            {"name": row[0], "bio": row[1], "birth": row[2], "aliases": row[3],
             "updated_at": row[4]}
            for row in conn.execute(
                "SELECT name, bio, birth, aliases, updated_at FROM performer_bios"
                " WHERE lower(name) = ANY(%s)", (lowered,)).fetchall()]
    if "performer_aliases" in tables:
        after["aliases"] = [
            {"alias": row[0], "canonical": row[1]}
            for row in conn.execute(
                "SELECT alias, canonical FROM performer_aliases"
                " WHERE lower(alias) = ANY(%s) OR lower(canonical) = ANY(%s)",
                (lowered, lowered)).fetchall()]
    return after


def _core_json_list(raw) -> list:
    """Read a performers column whatever the driver returned for it."""
    import json as _json

    if isinstance(raw, list):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        try:
            value = _json.loads(raw)
        except ValueError:
            return []
        return value if isinstance(value, list) else []
    return []


def _journal_record(conn, resolved_merges: Dict[str, str], before: Dict[str, list],
                    after: Dict[str, list], video_updates: list) -> list[str]:
    """Write one journal row per merged pair, inside the merge transaction."""
    from common.performer_merge_journal import new_merge_id, record_merge

    batch_id = new_merge_id()
    merge_ids: list[str] = []
    applied = {item["video_id"]: item["cast"] for item in after.get("videos") or []}
    for alias, canonical in resolved_merges.items():
        payload = {
            "pairs": [{"alias": alias, "canonical": canonical}],
            "videos": [{"video_id": video_id, "cast": previous,
                        "applied": applied.get(video_id)}
                       for video_id, previous, _new in video_updates],
            "photos": before.get("photos") or [],
            "bios": before.get("bios") or [],
            "aliases": before.get("aliases") or [],
            "applied": {"photos": after.get("photos") or [],
                        "bios": after.get("bios") or [],
                        "aliases": after.get("aliases") or []},
        }
        merge_ids.append(record_merge(
            conn, alias=alias, canonical=canonical, payload=payload,
            merge_id=f"{batch_id}-{len(merge_ids) + 1}",
        ))
    return merge_ids


def execute_performer_merges(db_url, media_dir, merges, skip_backup=False, *, _core):
    """Merge alias and canonical pairs in the database.

    ``media_dir`` is kept in the signature for the callers that pass a library
    path; merging only rewrites catalog rows.
    """
    # Clean and deduplicate input pairs
    clean_merges = _clean_merge_pairs(merges, _core)

    # Resolve merge chains (A -> B and B -> C ==> A -> C)
    resolved_merges = _resolve_merge_chains(clean_merges)

    if not resolved_merges:
        return {"ok": True, "message": "No changes to apply.", "videos_updated": 0}

    backup_path = None
    if not skip_backup:
        try:
            backup_path = _make_merge_backup(db_url, _core)
        except Exception as e:
            return {"ok": False, "error": f"Could not back up database: {e}"}

    conn = _core["connect"](db_url or _core["DB_URL"] or None)
    try:
        tables = _core["table_names"](conn)

        _assert_no_profile_overrides(conn, tables, resolved_merges)

        # Steps 1-4 and the undo journal share one transaction: a crash must not
        # leave a half-merged identity, nor a merge nobody can take back.
        with conn:
            before = _journal_before(conn, tables, resolved_merges)
            video_updates = _update_video_performers(conn, tables, resolved_merges, _core)
            photos_migrated = _migrate_photos(conn, tables, resolved_merges, _core)
            bios_migrated = _migrate_bios(conn, tables, resolved_merges, _core)
            aliases_added = _migrate_aliases(conn, tables, resolved_merges, _core)
            after = _journal_after(conn, tables, resolved_merges, video_updates)
            merge_ids = _journal_record(conn, resolved_merges, before, after, video_updates)

        return {
            "ok": True,
            "backup": backup_path,
            "merge_ids": merge_ids,
            "videos_updated": len(video_updates),
            "photos_migrated": photos_migrated,
            "bios_migrated": bios_migrated,
            "aliases_added": aliases_added,
            "message": (
                f"Merged {len(resolved_merges)} performers "
                f"({len(video_updates)} videos updated)."
            ),
        }

    finally:
        conn.close()
