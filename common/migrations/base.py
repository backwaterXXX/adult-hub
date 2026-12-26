"""Base models and types for database schema migrations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable


@dataclass(frozen=True)
class MigrationRecord:
    """Applied migration stored in schema_migrations."""

    version: int
    name: str
    applied_at: datetime


@dataclass
class Migration:
    """Executable migration step.

    ``apply_fn`` moves the schema forward and is required. ``revert_fn`` undoes
    exactly that step and is optional: a step that cannot be undone without losing
    data says so by not having one, and ``runner.revert_migrations`` refuses to
    promise a rollback through it.
    """

    version: int
    name: str
    description: str
    apply_fn: Callable[..., None]
    revert_fn: Callable[..., None] | None = None

    def apply(self, conn: Any, **kwargs) -> None:
        self.apply_fn(conn, **kwargs)

    def down(self, conn: Any, **kwargs) -> None:
        if self.revert_fn is None:
            raise RevertUnavailable(
                f"Migration {self.version:04d} ({self.name}) has no rollback")
        self.revert_fn(conn, **kwargs)

    @property
    def is_reversible(self) -> bool:
        return self.revert_fn is not None


class RevertUnavailable(RuntimeError):
    """This release cannot roll the schema back past the step that raised."""


@dataclass(frozen=True)
class MigrationStatus:
    """Current state of database migrations."""

    current_version: int
    applied: list[MigrationRecord]
    pending: list[Migration]
    #: Recorded rows this release does not know (removed chain, renamed steps).
    unknown_versions: tuple[int, ...] = ()
    #: Recorded rows past the end of this chain: a newer release migrated this
    #: database, so this release must neither plan work nor touch the history.
    newer_versions: tuple[int, ...] = ()

    @property
    def is_up_to_date(self) -> bool:
        return len(self.pending) == 0 and not self.newer_versions

    @property
    def schema_is_newer(self) -> bool:
        """True when the database was written by a release newer than this one."""
        return bool(self.newer_versions)
