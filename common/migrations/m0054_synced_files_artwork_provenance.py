"""Migration 0054: record artwork provenance on registered posters.

Adds four columns to ``synced_files`` so a poster path that was reused by
different publication flows (Telegram preview, generated frame, scene poster)
can still be told apart later: ``artwork_source`` labels where the currently
published bytes came from, and ``artwork_sha256``/``artwork_width``/
``artwork_height`` describe those exact bytes. Existing rows keep their files
and read as ``unknown`` with NULL measurements; the hash is deliberately not
unique because several videos may publish identical poster bytes.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    "ALTER TABLE public.synced_files ADD COLUMN IF NOT EXISTS artwork_source text NOT NULL DEFAULT 'unknown'",
    "ALTER TABLE public.synced_files ADD COLUMN IF NOT EXISTS artwork_sha256 text",
    "ALTER TABLE public.synced_files ADD COLUMN IF NOT EXISTS artwork_width integer",
    "ALTER TABLE public.synced_files ADD COLUMN IF NOT EXISTS artwork_height integer",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=54,
    name="0054_synced_files_artwork_provenance",
    description="Add artwork provenance columns to synced_files",
    apply_fn=apply,
)
