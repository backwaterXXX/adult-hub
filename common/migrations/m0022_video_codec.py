"""Migration 0022: record the video codec of a catalog file."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# Clients decide with this value whether they can decode the film at all: a
# browser plays H.264/AV1/VP9 and nothing else, so a DivX-era MPEG-4 Part 2 file
# has to be visible as such instead of being announced as a generic video/mp4.
STATEMENTS = (
    "ALTER TABLE public.videos ADD COLUMN IF NOT EXISTS video_codec text",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=22,
    name="0022_video_codec",
    description="Store the video codec of a catalog file",
    apply_fn=apply,
)
