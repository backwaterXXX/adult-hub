"""Keep daily usage after individual events expire."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.resolver_usage_daily (
            day date NOT NULL,
            kind text NOT NULL,
            video_id text NOT NULL,
            client_ip text NOT NULL,
            user_agent text NOT NULL,
            status integer NOT NULL,
            requests bigint NOT NULL,
            bytes_sent bigint NOT NULL,
            last_seen timestamp with time zone NOT NULL,
            PRIMARY KEY (day, kind, video_id, client_ip, user_agent, status)
        )
    """)


migration = Migration(
    version=29,
    name="0029_resolver_usage_daily",
    description="Preserve daily resolver usage aggregates",
    apply_fn=apply,
)
