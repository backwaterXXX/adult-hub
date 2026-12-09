"""Keep verified client device IDs in usage statistics."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    conn.execute("ALTER TABLE public.resolver_usage_events ADD COLUMN IF NOT EXISTS device_id text NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE public.resolver_usage_daily ADD COLUMN IF NOT EXISTS device_id text NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE public.resolver_usage_daily DROP CONSTRAINT IF EXISTS resolver_usage_daily_pkey")
    conn.execute("ALTER TABLE public.resolver_usage_daily ADD PRIMARY KEY (day, kind, video_id, client_ip, user_agent, status, device_id)")


migration = Migration(version=30, name="0030_usage_device_id", description="Identify usage by client device", apply_fn=apply)
