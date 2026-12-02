"""Store receiver presence and the current handoff for each client session."""

from common.migrations.base import Migration

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS public.client_playback_receivers (
    session_id text PRIMARY KEY REFERENCES public.client_sessions(id) ON DELETE CASCADE,
    name text NOT NULL,
    available_until timestamptz NOT NULL,
    busy boolean NOT NULL DEFAULT false,
    request_id uuid UNIQUE,
    sender_id text REFERENCES public.client_sessions(id) ON DELETE SET NULL,
    video_id text,
    position_seconds integer,
    request_expires_at timestamptz,
    status text CHECK (status IN ('pending', 'claimed', 'started', 'failed'))
);
"""


def apply(conn, **_kwargs):
    conn.execute(CREATE_TABLE)


migration = Migration(20, "0020_playback_handoffs", "Client playback receivers and handoffs", apply)
