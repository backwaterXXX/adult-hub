"""Migration 0021: let the sync worker own a catalog audit schedule row."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# The schedule table only accepts the ids the worker knows how to run, so a new
# system task needs the constraint widened in the same release that seeds it.
STATEMENTS = (
    "ALTER TABLE public.system_schedules DROP CONSTRAINT IF EXISTS system_schedules_id_check",
    "ALTER TABLE public.system_schedules ADD CONSTRAINT system_schedules_id_check "
    "CHECK (id = ANY (ARRAY['library-sync','database-backup','artwork-generation',"
    "'scene-fingerprints','phash-generation','catalog-audit']::text[]))",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=21,
    name="0021_system_schedule_catalog_audit",
    description="Allow the catalog audit system schedule",
    apply_fn=apply,
)
