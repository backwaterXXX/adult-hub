"""Store videos hidden by each client account."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.client_user_hidden_videos (
            user_id text NOT NULL REFERENCES public.client_users(id) ON DELETE CASCADE,
            video_id text NOT NULL,
            PRIMARY KEY (user_id, video_id)
        )
    """)


migration = Migration(
    version=19,
    name="0019_client_hidden_videos",
    description="Account-scoped hidden catalog videos",
    apply_fn=apply,
)
