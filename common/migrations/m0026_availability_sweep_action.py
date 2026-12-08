"""Migration 0026: allow the availability_sweep schedule action."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# The scheduled catalog sweep reuses the availability_check probe path with an
# automatic candidate selection, so the admin_schedules action whitelist gains
# one entry. Recreated rather than altered so the step stays idempotent.
STATEMENTS = (
    "ALTER TABLE public.admin_schedules DROP CONSTRAINT IF EXISTS admin_schedules_action_check",
    "ALTER TABLE public.admin_schedules ADD CONSTRAINT admin_schedules_action_check "
    "CHECK ((action = ANY (ARRAY['availability_check'::text, 'availability_sweep'::text, "
    "'consistency_audit'::text, 'metadata_quality_audit'::text, 'catalog_full_audit'::text, "
    "'backup_create'::text, 'duplicate_reconcile'::text])))",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=26,
    name="0026_availability_sweep_action",
    description="Allow the availability_sweep action on admin schedules",
    apply_fn=apply,
)
