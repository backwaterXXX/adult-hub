"""Trigram indexes for the fields that still find a film without a title.

A film without a usable title is only findable through the text the source gave
it: the caption or description (``source_text``), the file name
(``source_filename``) and the channel label (``channel_name``). The client catalog
searches those three columns with ``ILIKE '%...%'``, and without a trigram index
each of those arms is a sequential scan of the whole ``videos`` table - the exact
shape that gets slower every time the catalog grows.

Why trigram indexes rather than ``pg_trgm`` on a normalized expression: the
client searches the raw values, so an index on a normalized expression would not be
used. ``gin_trgm_ops`` answers a case-insensitive ``%contains%`` predicate directly.

Why not ``CREATE INDEX CONCURRENTLY``: the migration runner applies every step
inside one transaction, where ``CONCURRENTLY`` is not allowed. On this catalog the
build is short (the table is tens of thousands of rows, and roughly 6 MB of index at
100 000 films), but the step still documents that a large installation may prefer to
build the same three indexes by hand while the service is idle, because a plain
``CREATE INDEX`` holds a write lock on ``videos`` for the duration of the build.

The extension itself is already required by migration 0010 (``idx_videos_title_trgm``
and friends), so this step only depends on it and does not install anything new.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# The three columns the client catalog searches textually when a film has no title
# worth matching. The names are the ones migration 0018/0010 already use for the
# same reason, so an operator reading `\di` sees one naming scheme.
INDEXES = (
    ("idx_videos_source_text_trgm", "source_text"),
    ("idx_videos_source_filename_trgm", "source_filename"),
    ("idx_videos_channel_name_trgm", "channel_name"),
)

STATEMENTS = tuple(
    f"CREATE INDEX IF NOT EXISTS {name} ON public.videos USING gin ({column} gin_trgm_ops)"
    for name, column in INDEXES
) + ("ANALYZE public.videos",)


def apply(conn: Any, **_kwargs) -> None:
    # The extension is installed by migration 0010; asking again is cheap and makes
    # this step safe to run on a database whose baseline predates it.
    conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=47,
    name="0047_videos_source_text_trgm_indexes",
    description="Trigram indexes for searching films without a usable title",
    apply_fn=apply,
)
