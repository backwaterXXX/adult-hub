"""Durable protection for metadata an enrichment batch actually wrote (stage 6, §10.2).

``metadata_enrichment apply`` fills empty ``videos`` columns from identical
material and writes an audit event, but the audit log is pruned after ten days
and no synchronisation path can tell an enrichment value from a value the
catalog still owns. The next trusted scene match therefore overwrote what the
operator had just approved.

This table is that missing fact: one row per ``(video_id, field)`` holding the
exact value the batch wrote, plus the batch that wrote it. A write path asks
whether a field is still guarded, and skips it; a rollback deletes only the rows
its own batch installed.

Protection is deliberately *value-bound* rather than absolute. A guard counts as
live only while the column still carries what was written (scalar equality for
text fields, jsonb containment for ``categories``/``tags`` so an additive later
edit keeps it). Once an operator replaces the value the guard is inert, which
preserves today's behaviour for unguarded fields and for fields the operator has
moved on from.
"""

from __future__ import annotations

from typing import Any, Iterable

GUARD_TABLE = "public.video_metadata_enrichment_guards"

#: Scalar columns compare on the exact text that was written.
SCALAR_GUARD_FIELDS: tuple[str, ...] = ("title", "studio", "date_released", "plot")
#: List columns stay protected while every written entry is still present.
LIST_GUARD_FIELDS: tuple[str, ...] = ("categories", "tags")
GUARD_FIELDS: tuple[str, ...] = SCALAR_GUARD_FIELDS + LIST_GUARD_FIELDS


def _scalar_live(row: str, field: str) -> str:
    return (
        f"btrim(coalesce(g.applied_value #>> '{{}}', '')) <> ''"
        f" AND lower(btrim(coalesce(g.applied_value #>> '{{}}', '')))"
        f" = lower(btrim(coalesce({row}.{field}, '')))"
    )


def _list_live(row: str, field: str) -> str:
    return (
        f"jsonb_typeof(g.applied_value) = 'array'"
        f" AND jsonb_typeof(coalesce({row}.{field}, '[]'::jsonb)) = 'array'"
        f" AND jsonb_array_length(g.applied_value) > 0"
        f" AND g.applied_value <@ coalesce({row}.{field}, '[]'::jsonb)"
    )


def live_predicate(row: str = "videos", fields: Iterable[str] = GUARD_FIELDS) -> str:
    """SQL boolean for one row alias: does any live guard cover ``fields``?

    ``row`` and ``fields`` are call-site constants (column names come from
    ``GUARD_FIELDS``), never operator or request input.
    """
    clauses = []
    for field in fields:
        if field in SCALAR_GUARD_FIELDS:
            test = _scalar_live(row, field)
        elif field in LIST_GUARD_FIELDS:
            test = _list_live(row, field)
        else:
            raise ValueError(f"Unprotected metadata field: {field!r}")
        clauses.append(f"(g.field = '{field}' AND {test})")
    return " OR ".join(clauses)


def live_guard_sql(field: str, *, row: str = "videos") -> str:
    """SQL boolean: this row's ``field`` still holds an enrichment-written value."""
    if field not in GUARD_FIELDS:
        raise ValueError(f"Unprotectable metadata field: {field!r}")
    return (
        f"EXISTS (SELECT 1 FROM {GUARD_TABLE} g"
        f" WHERE g.video_id = {row}.id AND {live_predicate(row, (field,))})"
    )


def guarded_exists(field: str, video_id_ref: str) -> str:
    """Self-contained EXISTS for statements that do not see the ``videos`` row.

    ``video_id_ref`` is the SQL expression holding the video id in the outer
    statement (for example ``vc.video_id`` on a junction delete).
    """
    if field not in GUARD_FIELDS:
        raise ValueError(f"Unprotectable metadata field: {field!r}")
    return (
        f"EXISTS (SELECT 1 FROM {GUARD_TABLE} g"
        f" JOIN public.videos v ON v.id = g.video_id"
        f" WHERE g.video_id = {video_id_ref} AND {live_predicate('v', (field,))})"
    )


def live_guard_map(conn, video_ids: Iterable[str]) -> dict[str, set[str]]:
    """Map each video to the fields a live guard still protects."""
    ids = [str(vid) for vid in video_ids if vid]
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT g.video_id, g.field FROM {GUARD_TABLE} g"
        f" JOIN public.videos v ON v.id = g.video_id"
        f" WHERE g.video_id = ANY(%s) AND ({live_predicate('v')})",
        (ids,),
    ).fetchall()
    result: dict[str, set[str]] = {}
    for video_id, field in rows:
        result.setdefault(str(video_id), set()).add(str(field))
    return result


def live_guard_fields(conn, video_id: str) -> set[str]:
    """Live guard fields for a single video."""
    return live_guard_map(conn, [video_id]).get(str(video_id), set())


def install_guards(conn, *, batch_id: str, video_id: str,
                   values: dict[str, Any]) -> dict[str, str]:
    """Record the fields this batch wrote; report per-field protection outcome.

    An existing row is another batch's claim: it is left untouched so that a
    rollback here cannot silently release protection the other batch still needs.
    """
    entries = sorted(
        (field, values[field]) for field in GUARD_FIELDS
        if field in values and values[field] not in (None, "", [], {})
    )
    if not entries:
        return {}
    # One statement so the write and its RETURNING set stay atomic and ordered.
    placeholders = ", ".join(["(%s, %s, %s, %s)"] * len(entries))
    params: list[Any] = []
    for field, value in entries:
        params.extend((video_id, field, batch_id, _json_value(value)))
    installed = {
        str(row[0]) for row in conn.execute(
            f"INSERT INTO {GUARD_TABLE} (video_id, field, batch_id, applied_value)"
            f" VALUES {placeholders}"
            " ON CONFLICT (video_id, field) DO NOTHING RETURNING field",
            params,
        ).fetchall()
    }
    outcome = dict.fromkeys(installed, "installed")
    contested = sorted({field for field, _value in entries if field not in installed})
    if contested:
        owners = conn.execute(
            f"SELECT field, batch_id FROM {GUARD_TABLE}"
            " WHERE video_id = %s AND field = ANY(%s)",
            (video_id, contested),
        ).fetchall()
        by_field = {str(field): str(owner) for field, owner in owners}
        for field in contested:
            outcome[field] = f"guarded_by_batch:{by_field.get(field, 'unknown')}"
    return outcome


def release_guards(conn, *, batch_id: str, video_id: str,
                   fields: Iterable[str]) -> tuple[list[str], list[str]]:
    """Delete only this batch's guard rows; return ``(released, held_by_others)``."""
    requested = sorted({str(field) for field in fields if field in GUARD_FIELDS})
    if not requested:
        return [], []
    released = sorted(
        str(row[0]) for row in conn.execute(
            f"DELETE FROM {GUARD_TABLE}"
            " WHERE video_id = %s AND batch_id = %s AND field = ANY(%s) RETURNING field",
            (video_id, batch_id, requested),
        ).fetchall()
    )
    remaining = [field for field in requested if field not in released]
    if not remaining:
        return released, []
    held = sorted(
        str(row[0]) for row in conn.execute(
            f"SELECT field FROM {GUARD_TABLE} WHERE video_id = %s AND field = ANY(%s)",
            (video_id, remaining),
        ).fetchall()
    )
    return released, held


def _json_value(value: Any) -> Any:
    from psycopg.types.json import Jsonb

    return Jsonb(value)
