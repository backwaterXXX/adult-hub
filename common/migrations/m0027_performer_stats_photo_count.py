"""Migration 0027: photo counts in the materialised performer stats."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# The performers directory gains a photo-count sort. The materialised stats
# table stores the count next to has_photo so ordering reads a small table
# instead of counting performer_photos per request. The backfill fills the
# new column immediately with the same name-matching the refresh uses; the
# periodic refresh keeps it current afterwards.
STATEMENTS = (
    "ALTER TABLE public.performer_stats ADD COLUMN IF NOT EXISTS photo_count integer NOT NULL DEFAULT 0",
)
BACKFILL = (
    "UPDATE public.performer_stats ps SET photo_count = COALESCE(("
    "SELECT count(*) FROM public.performer_photos ph "
    "WHERE lower(ph.name) = ANY(ps.search_names) "
    "AND ph.thumb IS NOT NULL AND ph.thumb <> ''"
    "), 0)"
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)
    conn.execute(BACKFILL)


migration = Migration(
    version=27,
    name="0027_performer_stats_photo_count",
    description="Count performer photos in the materialised stats for sorting",
    apply_fn=apply,
)
