"""Migration 0048: allow an independent DB-only catalog-automation schedule row."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    "ALTER TABLE public.system_schedules DROP CONSTRAINT IF EXISTS system_schedules_id_check",
    "ALTER TABLE public.system_schedules ADD CONSTRAINT system_schedules_id_check "
    "CHECK (id = ANY (ARRAY['library-sync','database-backup','artwork-generation',"
    "'scene-fingerprints','phash-generation','catalog-audit','catalog-automation']::text[]))",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=48,
    name="0048_system_schedule_catalog_automation",
    description="Allow the independent DB-only catalog-automation system schedule",
    apply_fn=apply,
)
