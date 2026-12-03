"""Migration 0023: register posters by their artwork path."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# The sync stopped writing stream anchors (`.strm`) and registers the poster
# itself (`.jpg`), and the resolver only reads poster paths. A catalog that
# still holds anchors therefore has no artwork at all until a sync pass
# converts it, so the conversion runs here, at startup, next to the schema.
# Both suffixes name the same item, so the anchor is simply renamed; when a
# poster row already exists the anchor is dropped instead, because
# `file_path` is the primary key.
STATEMENTS = (
    """
    DELETE FROM public.synced_files anchor
    WHERE anchor.file_path LIKE '%.strm'
      AND EXISTS (
          SELECT 1 FROM public.synced_files poster
          WHERE poster.file_path = left(anchor.file_path, -5) || '.jpg'
      )
    """,
    """
    UPDATE public.synced_files
    SET file_path = left(file_path, -5) || '.jpg'
    WHERE file_path LIKE '%.strm'
    """,
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=23,
    name="0023_synced_files_poster_paths",
    description="Register catalog media by its poster path instead of the legacy stream anchor",
    apply_fn=apply,
)
