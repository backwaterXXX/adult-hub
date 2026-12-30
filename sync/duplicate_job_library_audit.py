"""Library consistency audit and repair job handlers."""
from __future__ import annotations

import json
import time
from pathlib import Path

from common import db
from common.media_registry import performer_artwork_paths
from psycopg.types.json import Jsonb

from sync import duplicate_jobs as _core


def _prune_superseded_findings(conn) -> int:
    """Drop findings of audit passes the quality centre no longer reads."""
    from common.audit_finding_retention import prune_superseded_findings
    return prune_superseded_findings(conn)


def _parse_stored_overrides(overrides) -> dict:
    if isinstance(overrides, str):
        try:
            overrides = json.loads(overrides)
        except (TypeError, ValueError):
            overrides = {}
    return overrides if isinstance(overrides, dict) else {}


def _missing_metadata_fields(effective: dict, source: dict) -> list:
    """Return the catalog fields that are missing *and* obtainable for this item.

    Telegram scenes carry a title and a thumbnail, but the studio, plot and
    performer credits only arrive with an external scene match. Report those
    three only when the item matched something to enrich from: otherwise the gap
    can never be filled and only inflates the quality centre (21 080 plot and
    8 450 performer gaps belonged to unmatched items, and every Telegram-only
    item was reported as missing a studio).
    """
    missing_fields = []
    # A lone scene_matched_at is the October-2026 negative cache ("checked, no
    # match"), not an identification; only a full (source, external_id) pair
    # means there is something to enrich from (raport 9D, Etap 9C).
    enrichable = bool(str(source.get("scene_match_source") or "").strip()) and \
        bool(str(source.get("scene_match_external_id") or "").strip())
    if not str(effective.get("title") or "").strip():
        missing_fields.append("title")
    if enrichable and not effective.get("performers"):
        missing_fields.append("performers")
    if enrichable and not str(effective.get("studio") or "").strip():
        missing_fields.append("studio")
    if enrichable and not str(effective.get("plot") or "").strip():
        missing_fields.append("plot")
    if not str(source.get("thumbnail") or "").strip():
        missing_fields.append("thumbnail")
    return missing_fields


def _record_missing_metadata(conn, job_id: str, video_id, missing_fields: list) -> None:
    with conn:
        conn.execute(
            "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence,details,checked_at) "
            "VALUES (%s,%s,'missing_metadata','open',%s,%s,to_timestamp(%s)) "
            "ON CONFLICT (kind, video_id) WHERE status = 'open' AND video_id IS NOT NULL "
            "DO UPDATE SET job_id=EXCLUDED.job_id,evidence=EXCLUDED.evidence,"
            "details=EXCLUDED.details,checked_at=EXCLUDED.checked_at",
            (job_id, video_id, "Effective catalog metadata is missing one or more fields.",
             Jsonb({"fields": missing_fields}), int(time.time())),
        )


def _metadata_quality_audit(conn, job_id: str, payload: dict | None = None) -> dict:
    """Audit effective catalog metadata without walking files."""
    from common.video_metadata import resolve_metadata

    with conn:
        conn.execute("DELETE FROM admin_audit_items WHERE job_id=%s", (job_id,))
    columns = db.table_columns(conn, "videos")
    rows = conn.execute(
        "SELECT v.*,o.fields FROM videos v "
        "LEFT JOIN video_metadata_overrides o ON o.video_id=v.id ORDER BY v.id"
    ).fetchall()
    total = len(rows)
    findings = 0
    for index, row in enumerate(rows, start=1):
        _core._record_job_progress(conn, job_id, "auditing_metadata", completed=index - 1, total=total)
        source = dict(zip(columns, row[:len(columns)]))
        overrides = _parse_stored_overrides(row[len(columns)])
        effective = resolve_metadata(source, overrides)
        missing_fields = _missing_metadata_fields(effective, source)
        if missing_fields:
            _record_missing_metadata(conn, job_id, source["id"], missing_fields)
            findings += 1
        _core._record_job_progress(conn, job_id, "auditing_metadata", completed=index, total=total)

    # A complete catalog pass resolves prior missing-field findings that were not reproduced.
    with conn:
        conn.execute(
            "UPDATE admin_audit_items old SET status='resolved' WHERE old.job_id<>%s "
            "AND old.status='open' AND old.kind='missing_metadata' AND NOT EXISTS ("
            "SELECT 1 FROM admin_audit_items current WHERE current.job_id=%s "
            "AND current.video_id=old.video_id AND current.kind='missing_metadata' AND current.status='open')",
            (job_id, job_id),
        )
    pruned = _prune_superseded_findings(conn)
    payload = payload if isinstance(payload, dict) else {}
    result = {"local_state": "metadata_quality_audit_completed", "audit_mode": "metadata_quality",
              "checked": total, "total": total, "findings": findings,
              "findings_pruned": pruned}
    if isinstance(payload.get("audit_batch_id"), str):
        result["audit_batch_id"] = payload["audit_batch_id"]
    return result


class _AuditContext:
    """Inputs and running tallies shared by the helpers of one consistency audit pass."""

    def __init__(self, conn, job_id: str, mode: str, media_dir: Path, services, video_columns, resolve_metadata):
        self.conn = conn
        self.job_id = job_id
        self.mode = mode
        self.media_dir = media_dir
        self.services = services
        self.video_columns = video_columns
        self.resolve_metadata = resolve_metadata
        self.checked = 0
        self.findings = 0
        self.missing_metadata_seen: set[str] = set()
        self.open_orphan_findings: dict | None = None


def _index_registered_rows(rows, media_dir: Path, media_root: Path, services) -> set:
    registered_media = set()
    for row in rows:
        stored_path = row[0]
        try:
            media_path = services.resolve_media_path(stored_path, media_dir)
            registered_media.add(media_path.relative_to(media_root).as_posix())
        except (ValueError, OSError):
            pass
    return registered_media


def _record_missing_artwork_if_needed(ctx: _AuditContext, video_id, thumbnail_url, media_path: Path):
    artwork_path = media_path if media_path.suffix.lower() == ".jpg" else media_path.with_suffix(".jpg")
    if artwork_path.is_symlink() or not artwork_path.resolve().is_relative_to(ctx.media_dir.resolve()):
        return "unknown_mapping", "The registered file path could not be safely mapped inside the library.", {}
    if thumbnail_url and not artwork_path.is_file():
        return "missing_artwork", "The catalog has a thumbnail source, but its local artwork file is missing.", {}
    return None, "", {}


def _audit_video_file(ctx: _AuditContext, stored_path, video_id, source: dict, overrides, thumbnail_url) -> tuple:
    kind, evidence, details = None, "", {}
    stored_overrides = _parse_stored_overrides(overrides)
    effective_metadata = ctx.resolve_metadata(source, stored_overrides)
    missing_fields = _missing_metadata_fields(effective_metadata, source) if ctx.mode == "full" else []
    if missing_fields and str(video_id) not in ctx.missing_metadata_seen:
        _record_missing_metadata(ctx.conn, ctx.job_id, video_id, missing_fields)
        ctx.findings += 1
        ctx.missing_metadata_seen.add(str(video_id))
    if source.get("playable") != 0:
        try:
            media_path = ctx.services.resolve_media_path(stored_path, ctx.media_dir)
            kind, evidence, details = _record_missing_artwork_if_needed(ctx, video_id, thumbnail_url, media_path)
        except ValueError:
            kind, evidence = "unknown_mapping", "The registered file path could not be safely mapped inside the library."
        except OSError:
            kind, evidence = "unknown_mapping", "The artwork path is not available at its expected safe library location."
    return kind, evidence, details


def _audit_registered_row(ctx: _AuditContext, index: int, row, total: int) -> None:
    stored_path, video_id = row[0], row[1]
    column_count = len(ctx.video_columns)
    source = dict(zip(ctx.video_columns, row[2:2 + column_count]))
    has_video = bool(source.get("id"))
    overrides = row[2 + column_count]
    thumbnail_url = source.get("thumbnail")
    _core._record_job_progress(ctx.conn, ctx.job_id, "auditing_library", completed=index - 1, total=total)
    kind, evidence, details = None, "", {}
    if not has_video:
        kind, evidence = "catalog_reference_without_video", "A registered library file refers to a missing catalog item."
    else:
        kind, evidence, details = _audit_video_file(ctx, stored_path, video_id, source, overrides, thumbnail_url)
    ctx.checked += 1
    if kind:
        with ctx.conn:
            ctx.conn.execute(
                "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence,details,checked_at) "
                "VALUES (%s,%s,%s,'open',%s,%s,to_timestamp(%s)) "
                "ON CONFLICT (kind, video_id) WHERE status = 'open' AND video_id IS NOT NULL "
                "DO UPDATE SET job_id=EXCLUDED.job_id,evidence=EXCLUDED.evidence,"
                "details=EXCLUDED.details,checked_at=EXCLUDED.checked_at",
                (ctx.job_id, video_id, kind, evidence, Jsonb(details), int(time.time())),
            )
        ctx.findings += 1
    _core._record_job_progress(ctx.conn, ctx.job_id, "auditing_library", completed=index, total=total)


def _open_orphan_findings(conn) -> dict:
    """Map every open orphan family to its newest finding row, keyed the way the sweep keys it.

    An orphan family has no ``video_id``, so the partial unique index that keeps one open
    row per catalog finding cannot cover it. Without this pointer a family that stays on
    disk is written again by every pass and reads as a growing backlog: the library held
    20 families while 160 open rows stood for them, one per retained pass.

    A row of an audit that is still queued or processing is left out of the map: that pass
    writes the row itself, and an operator plan may already name it by ``(job_id, id)``
    (``common/admin_operation_orphan_previews._orphan_finding_state``), so taking it over
    mid-flight would void that plan. A row whose job history has aged out is still adopted,
    because nothing else would ever re-stamp it and the backlog would return.
    """
    rows = conn.execute(
        "SELECT details->'files'->0->>'path',id FROM admin_audit_items WHERE kind='orphan_file' "
        "AND status='open' AND NOT EXISTS (SELECT 1 FROM video_duplicate_jobs j "
        "WHERE j.id=admin_audit_items.job_id AND j.state IN ('queued','processing')) ORDER BY id"
    ).fetchall()
    return {str(row[0]): int(row[1]) for row in rows if row[0]}


def _store_orphan_findings(ctx: _AuditContext, orphan_families) -> None:
    if ctx.open_orphan_findings is None:
        ctx.open_orphan_findings = _open_orphan_findings(ctx.conn)
    timestamp = int(time.time())
    for family in orphan_families:
        files = family.get("files") if isinstance(family, dict) else None
        key = str(files[0]["path"]) if files else ""
        finding_id = ctx.open_orphan_findings.get(key)
        with ctx.conn:
            if finding_id is None:
                ctx.conn.execute(
                    "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence,details,checked_at) "
                    "VALUES (%s,NULL,'orphan_file','open',%s,%s,to_timestamp(%s))",
                    (ctx.job_id, "Unregistered artwork files share this basename family.",
                     Jsonb(family), timestamp),
                )
            else:
                cursor = ctx.conn.execute(
                    "UPDATE admin_audit_items SET job_id=%s,evidence=%s,details=%s,checked_at=to_timestamp(%s) "
                    "WHERE id=%s AND status='open'",
                    (ctx.job_id, "Unregistered artwork files share this basename family.",
                     Jsonb(family), timestamp, finding_id),
                )
                if cursor.rowcount == 0:
                    # The mapped row stopped being open between the read above and this
                    # write - an operator decided the family in that window, or the row was
                    # pruned. Re-stamping nothing would silently drop this pass's finding,
                    # so the family is recorded again and the decided row is left alone.
                    ctx.open_orphan_findings[key] = ctx.conn.execute(
                        "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence,details,checked_at) "
                        "VALUES (%s,NULL,'orphan_file','open',%s,%s,to_timestamp(%s)) RETURNING id",
                        (ctx.job_id, "Unregistered artwork files share this basename family.",
                         Jsonb(family), timestamp),
                    ).fetchone()[0]
        ctx.findings += 1


def _resolve_stale_quality_findings(ctx: _AuditContext) -> None:
    # A complete pass resolves old catalog-quality findings that were not
    # reproduced.
    with ctx.conn:
        ctx.conn.execute(
            "UPDATE admin_audit_items old SET status='resolved' WHERE old.job_id<>%s "
            "AND old.status='open' AND old.video_id IS NOT NULL "
            "AND old.kind=ANY(%s) AND NOT EXISTS ("
            "SELECT 1 FROM admin_audit_items current WHERE current.job_id=%s "
            "AND current.video_id=old.video_id AND current.kind=old.kind AND current.status='open')",
            (ctx.job_id, ["unknown_mapping", "missing_artwork", "missing_stream",
                          "catalog_reference_without_video"]
             + (["missing_metadata"] if ctx.mode == "full" else []), ctx.job_id),
        )
        # Orphan findings carry no video_id, so they need their own pass: a
        # complete inventory that no longer sees the file (a cleaned-up
        # temporary, an adopted avatar) resolves the older finding.
        ctx.conn.execute(
            "UPDATE admin_audit_items old SET status='resolved' WHERE old.job_id<>%s "
            "AND old.status='open' AND old.kind='orphan_file' AND NOT EXISTS ("
            "SELECT 1 FROM admin_audit_items current WHERE current.job_id=%s "
            "AND current.kind='orphan_file' AND current.status='open' "
            "AND current.details->'files'->0->>'path' = old.details->'files'->0->>'path')",
            (ctx.job_id, ctx.job_id),
        )


def _consistency_audit(conn, job_id: str, media_dir: Path, services, payload: dict | None = None) -> dict:
    """Read-only audit of registered poster paths and catalog records."""
    payload = payload if isinstance(payload, dict) else {}
    mode = payload.get("mode", "full")
    if mode not in {"full", "file_consistency"}:
        raise ValueError("Unsupported consistency audit mode.")
    # A restarted worker reuses the same job ID. Drop its partial findings so
    # the durable report represents one complete pass, not duplicate chunks.
    with conn:
        conn.execute("DELETE FROM admin_audit_items WHERE job_id=%s", (job_id,))
    from common.video_metadata import resolve_metadata
    video_columns = db.table_columns(conn, "videos")
    rows = conn.execute(
        "SELECT sf.file_path,sf.video_id,v.*,o.fields FROM synced_files sf "
        "LEFT JOIN videos v ON v.id=sf.video_id "
        "LEFT JOIN video_metadata_overrides o ON o.video_id=v.id ORDER BY sf.file_path"
    ).fetchall()
    media_root = media_dir.resolve()
    registered_artwork = _index_registered_rows(rows, media_dir, media_root, services)
    ctx = _AuditContext(conn, job_id, mode, media_dir, services, video_columns, resolve_metadata)
    for index, row in enumerate(rows, start=1):
        _audit_registered_row(ctx, index, row, len(rows))
    # Inspect only the configured library, with a hard entry/depth limit and no
    # symlink traversal. Store aggregate evidence so paths and titles stay private.
    sidecars = performer_artwork_paths(conn)
    (orphan_families, inventory_entries, inventory_complete,
     inventory_directories) = _core._audit_library_inventory(
        media_dir, registered_artwork, sidecars,
    )
    _store_orphan_findings(ctx, orphan_families)
    if not inventory_complete:
        services.logger.warning("Consistency audit inventory is partial (entry/depth limit or filesystem access)")
    pruned = 0
    if inventory_complete:
        _resolve_stale_quality_findings(ctx)
        pruned = _prune_superseded_findings(conn)
    result = {"local_state": "audit_completed", "checked": ctx.checked, "total": len(rows),
              "audit_mode": mode,
              "findings": ctx.findings,
              "findings_pruned": pruned,
              "library_inventory_status": "complete" if inventory_complete else "partial",
              "library_inventory_entries": inventory_entries,
              "library_inventory_directories": inventory_directories}
    if isinstance(payload.get("audit_batch_id"), str):
        result["audit_batch_id"] = payload["audit_batch_id"]
    return result

def _audit_repair_artwork(conn, job_id: str, payload: dict, media_dir: Path, services) -> dict:
    """Compatibility facade for explicit local stream and artwork repairs."""
    from sync.duplicate_job_audit_repairs import _audit_repair_artwork as implementation
    return implementation(conn, job_id, payload, media_dir, services)



def _orphan_file_operation(conn, job_id: str, payload: dict, media_dir: Path, quarantine_root: Path,
                           services, moved: list[tuple[Path, Path]]) -> dict:
    """Compatibility facade for :mod:`duplicate_job_orphan_files`."""
    from sync.duplicate_job_orphan_files import _orphan_file_operation as implementation
    return implementation(conn, job_id, payload, media_dir, quarantine_root, services, moved)

