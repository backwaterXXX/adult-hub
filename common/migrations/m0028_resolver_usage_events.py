"""Migration 0028: persisted resolver usage events."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# Every resolver request that moves bytes -- client playback, prewarms, and the
# internal scan traffic (artwork extraction, fingerprints, probes) -- lands here
# as one row per request. Unlike the in-memory playback-attempt panel or the
# per-container stdout logs, these survive deploys and cover the direct
# :8090 path, so usage statistics can be queried from the database at any time.
STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS public.resolver_usage_events (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        kind TEXT NOT NULL,
        video_id TEXT NOT NULL,
        client_ip TEXT,
        user_agent TEXT,
        status INT NOT NULL,
        bytes_sent BIGINT NOT NULL DEFAULT 0,
        detail TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS resolver_usage_events_ts_idx ON public.resolver_usage_events (ts)",
    "CREATE INDEX IF NOT EXISTS resolver_usage_events_kind_ts_idx ON public.resolver_usage_events (kind, ts)",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=28,
    name="0028_resolver_usage_events",
    description="Persist playback, prewarm, and internal scan usage events for statistics",
    apply_fn=apply,
)
