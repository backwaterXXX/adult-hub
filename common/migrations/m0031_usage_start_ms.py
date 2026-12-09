"""Keep the stream start time (time to first media byte) on usage events."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    conn.execute(
        "ALTER TABLE public.resolver_usage_events ADD COLUMN IF NOT EXISTS start_ms integer"
    )


migration = Migration(
    version=31,
    name="0031_usage_start_ms",
    description="Record stream start latency on usage events",
    apply_fn=apply,
)
