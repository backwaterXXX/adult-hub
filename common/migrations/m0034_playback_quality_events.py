"""Persist aggregate playback quality reports from authenticated clients."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.resolver_playback_quality_events (
            ts timestamp with time zone NOT NULL DEFAULT NOW(),
            session_id text NOT NULL,
            device_id text NOT NULL DEFAULT '',
            client_ip text,
            user_agent text,
            started boolean NOT NULL DEFAULT false,
            first_frame_ms integer,
            rebuffer_count integer NOT NULL DEFAULT 0,
            rebuffer_duration_ms bigint NOT NULL DEFAULT 0,
            seek_resume_count integer NOT NULL DEFAULT 0,
            seek_resume_avg_ms integer,
            seek_instant_count integer NOT NULL DEFAULT 0,
            dropped_frames integer NOT NULL DEFAULT 0,
            retry_count integer NOT NULL DEFAULT 0,
            PRIMARY KEY (device_id, session_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS resolver_playback_quality_events_ts_idx "
        "ON public.resolver_playback_quality_events (ts)"
    )


migration = Migration(
    version=34,
    name="0034_playback_quality_events",
    description="Persist per-device playback quality metrics",
    apply_fn=apply,
)
