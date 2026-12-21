"""Migration 0053: extend playback telemetry for Stage 4 session diagnostics.

Adds nullable per-session diagnostic fields (video_id, client_platform,
playback_duration_ms, post_cancel_bytes, error_category, buffer_profile,
bitrate_bps) to ``resolver_playback_quality_events`` and an optional
``playback_session_id`` column to ``resolver_usage_events`` so client and
server events correlate without breaking v1/v2 quality reports.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS video_id text",
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS client_platform text",
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS playback_duration_ms bigint",
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS post_cancel_bytes bigint",
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS error_category text",
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS buffer_profile text",
    "ALTER TABLE public.resolver_playback_quality_events ADD COLUMN IF NOT EXISTS bitrate_bps bigint",
    "CREATE INDEX IF NOT EXISTS resolver_playback_quality_events_video_ts_idx "
    "ON public.resolver_playback_quality_events (video_id, ts DESC)",
    "ALTER TABLE public.resolver_usage_events ADD COLUMN IF NOT EXISTS playback_session_id text",
    "CREATE INDEX IF NOT EXISTS resolver_usage_events_session_idx "
    "ON public.resolver_usage_events (playback_session_id) WHERE playback_session_id IS NOT NULL",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=53,
    name="0053_playback_session_diagnostics",
    description="Add Stage 4 playback session diagnostics and correlation columns",
    apply_fn=apply,
)
