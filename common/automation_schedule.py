"""One shared answer to "which path runs catalog automation right now?".

Catalog automation has two possible owners: the stage inside a library-sync pass
and the independent, database-only system schedule. Both callers used to decide
on their own, so an operator could switch the schedule off in Admin while the
configuration still asked for it and no path ran at all; the daemon also wrote a
successful result for work the global switch had turned off. Resolving the mode
in one place keeps the worker, the daemon and the Admin panel in agreement.

The precedence is deliberate and documented in ``CONFIGURATION.md``:

1. the global switch in the configuration turns the whole feature off;
2. an enabled schedule row owns cyclic runs (unless the sync stage is off);
3. a missing row falls back to the library-sync stage, which always exists;
4. a row the operator disabled in Admin keeps the library-sync stage;
5. a row still disabled from its initial install (``revision = 1``) belongs to
   the configuration, so it also falls back to the library-sync stage until a
   restart or an Admin edit enables the row.
"""

from __future__ import annotations

from dataclasses import dataclass

SCHEDULE_ID = "catalog-automation"
# The stage lives inside the library-sync pass, so the stage switch is read there.
STAGE_PARENT_ID = "library-sync"
STAGE_ID = "catalog-automation"

MODE_OFF = "off"
MODE_INDEPENDENT = "independent"
MODE_LIBRARY_SYNC = "library-sync"

REASON_GLOBAL_OFF = "global_switch_off"
REASON_STOP_OVERRIDE = "automation_stop"
REASON_STOP_UNREADABLE = "automation_stop_unreadable"
REASON_INDEPENDENT = "independent_schedule_enabled"
REASON_ROW_MISSING = "schedule_row_missing"
REASON_ADMIN_DISABLED = "independent_schedule_disabled_by_admin"
REASON_CONFIG_UNARMED = "config_wants_independent_row_disabled"
REASON_DISABLED = "independent_schedule_disabled"
REASON_STAGE_OFF = "library_sync_stage_disabled"

REASON_TEXT = {
    REASON_GLOBAL_OFF: "Catalog automation is switched off in the configuration.",
    REASON_STOP_OVERRIDE: (
        "Catalog automation writes are stopped by the emergency stop switch."
    ),
    REASON_STOP_UNREADABLE: (
        "The emergency stop state could not be read; automation writes are refused."
    ),
    REASON_INDEPENDENT: "The independent database-only schedule owns it.",
    REASON_ROW_MISSING: "The schedule row does not exist yet, so the library sync runs it.",
    REASON_ADMIN_DISABLED: (
        "The independent schedule is disabled in Admin, so the library sync runs it."
    ),
    REASON_CONFIG_UNARMED: (
        "The configuration asks for the independent schedule, but its row is still disabled; "
        "the library sync runs it until a restart or an Admin edit enables the row."
    ),
    REASON_DISABLED: (
        "The independent schedule is disabled, so the library sync runs it."
    ),
    REASON_STAGE_OFF: (
        "Nothing runs it: the library-sync stage is switched off in Admin and the independent "
        "schedule is not enabled."
    ),
}


@dataclass(frozen=True)
class AutomationMode:
    """Resolved owner of catalog automation, with the reason it was chosen."""

    mode: str
    reason: str
    row_enabled: bool | None = None
    row_revision: int | None = None
    stage_enabled: bool = True

    @property
    def independent(self) -> bool:
        return self.mode == MODE_INDEPENDENT

    @property
    def library_sync(self) -> bool:
        return self.mode == MODE_LIBRARY_SYNC

    @property
    def off(self) -> bool:
        return self.mode == MODE_OFF

    @property
    def describes_absence(self) -> bool:
        """True when no path runs the work, which the Admin panel shows as a problem."""
        return self.mode == MODE_OFF and self.reason != REASON_GLOBAL_OFF

    def describe(self) -> str:
        return REASON_TEXT.get(self.reason, self.reason)

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "reason": self.reason,
            "reason_text": self.describe(),
            "row_enabled": self.row_enabled,
            "row_revision": self.row_revision,
            "stage_enabled": self.stage_enabled,
        }


def _schedule_row(conn) -> tuple[bool, int] | None:
    """Return (enabled, revision) for the catalog-automation row, or None when absent."""
    if conn is None or not hasattr(conn, "execute"):
        return None
    try:
        row = conn.execute(
            "SELECT enabled, revision FROM system_schedules WHERE id = %s", (SCHEDULE_ID,)
        ).fetchone()
    except Exception:
        # A database that predates the schedules table behaves like a missing row.
        return None
    if not row:
        return None
    return bool(row[0]), int(row[1] or 1)


def _stage_allowed(conn) -> bool:
    """True unless an operator switched the catalog-automation stage off."""
    if conn is None or not hasattr(conn, "execute"):
        return True
    try:
        from common import schedule_stages
        return bool(schedule_stages.stage_enabled(conn, STAGE_PARENT_ID, STAGE_ID))
    except Exception:
        return True


def resolve_mode(conn, *, global_enabled: bool, independent_flag: bool) -> AutomationMode:
    """Return the single owner of catalog automation for the current state.

    ``conn`` may be a live database connection or ``None``; without one the
    resolver assumes the row is missing and the stage is on, which is what a
    fresh installation looks like. ``independent_flag`` is the configuration
    value and only explains *why* a disabled row falls back.
    """
    row = _schedule_row(conn)
    stage_enabled = _stage_allowed(conn)
    row_enabled = row[0] if row else None
    row_revision = row[1] if row else None

    if not global_enabled:
        return AutomationMode(MODE_OFF, REASON_GLOBAL_OFF, row_enabled, row_revision, stage_enabled)
    if conn is not None and hasattr(conn, "execute"):
        from common import catalog_automation_control

        stopped, stop_error = catalog_automation_control.stop_blocks(conn)
        if stopped:
            reason = REASON_STOP_UNREADABLE if stop_error else REASON_STOP_OVERRIDE
            return AutomationMode(MODE_OFF, reason, row_enabled, row_revision, stage_enabled)

    if row is None:
        if stage_enabled:
            return AutomationMode(MODE_LIBRARY_SYNC, REASON_ROW_MISSING,
                                  row_enabled, row_revision, stage_enabled)
        return AutomationMode(MODE_OFF, REASON_STAGE_OFF, row_enabled, row_revision, stage_enabled)

    if row_enabled:
        # The independent path does not run inside a sync pass, so switching the
        # library-sync stage off must not take it down with it.
        return AutomationMode(MODE_INDEPENDENT, REASON_INDEPENDENT,
                              row_enabled, row_revision, stage_enabled)

    if not stage_enabled:
        return AutomationMode(MODE_OFF, REASON_STAGE_OFF, row_enabled, row_revision, stage_enabled)

    reason = (
        REASON_CONFIG_UNARMED if independent_flag and row_revision == 1
        else REASON_ADMIN_DISABLED if row_revision != 1
        else REASON_DISABLED
    )
    return AutomationMode(MODE_LIBRARY_SYNC, reason, row_enabled, row_revision, stage_enabled)


def resolve_mode_for_url(db_url, *, global_enabled: bool, independent_flag: bool) -> AutomationMode:
    """Resolve the mode against ``db_url``; falls back to the offline resolution on error."""
    from common import db

    conn = None
    try:
        conn = db.connect(db_url)
        return resolve_mode(conn, global_enabled=global_enabled, independent_flag=independent_flag)
    except Exception:
        return resolve_mode(None, global_enabled=global_enabled, independent_flag=independent_flag)
    finally:
        if conn is not None:
            conn.close()
