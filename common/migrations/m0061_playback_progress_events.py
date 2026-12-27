"""Migration 0061: cumulative in-playback quality reports (live telemetry).

The released contract writes exactly one row per playback session:
``resolver_playback_quality_events`` is keyed on ``(device_id, session_id)`` and
``record_playback_quality_event`` inserts ``ON CONFLICT DO NOTHING``.  A session
therefore appears in the database only after the player has already finished it,
which is the gap the 27.12 incident fell into.  The last web film was still
playing when the report was requested, so it had no row at all; the film before
it was a single row claiming 97 rebuffer events / 448,7 s of stall with no time
axis, so *where* those stalls sat inside the session could not be read.

This table stores the snapshots the player takes **while** it plays: one row per
``(device_id, session_id, report_seq)``, every row a cumulative total since the
session started, never a delta.  That shape is what keeps the aggregates honest
without a rule anyone has to remember:

* a retransmission (network retry, a browser replaying a queued request) carries
  the same ``report_seq`` and collides on the primary key, so it writes nothing;
* reordering is not a special case either - an aggregate reads the highest
  ``report_seq`` of a session, so an old sample that lands late cannot move the
  answer, and summing across samples would be the only way to double-count time;
* the final report keeps living in the released table, and the two are joined on
  ``(device_id, session_id)`` so a completed session counts once
  (``resolver.usage_stats.read_playback_progress_summary``).

Nothing here touches the released table: no column is added, renamed or relaxed,
so every existing client, panel query and aggregate keeps its exact behaviour.

Privacy is deliberately narrower than the quality table.  There is no
``client_ip``, no ``user_agent``, no ``video_id``, no token, no title: a progress
row is counters against the anonymous per-attempt identifier the player already
mints, which is why free-text columns are absent here too.

The stall columns answer the question the incident could not: *what was the viewer
waiting for*.  They are separate axes and are never added together:

* ``stall_seek_ms`` - cumulative time spent waiting for a seek to resume.  The player
  refuses to date a resume it could not observe, so this is waiting a viewer actually
  experienced, and a pending seek never opens a rebuffer window, so the two do not
  overlap.
* ``stall_hidden_ms`` - the part of ``rebuffer_duration_ms`` the tab spent hidden.  A
  subset of that same column on purpose, so ``rebuffer - hidden`` is the buffering a
  viewer saw and no ordering rule is needed to keep it honest.
* ``hidden_duration_ms`` - something else entirely: total time the tab was hidden.
* ``stall_open_ms`` with ``stall_cause`` - the window that is still open at sample
  time and which of ``seek`` / ``hidden`` / ``delivery`` it is.  An open window without
  its cause is refused by the API rather than guessed at.
"""

from __future__ import annotations

from common.migrations.base import Migration

TABLE = "resolver_playback_progress_events"

#: Vocabulary of ``stall_cause``, enforced by the API rather than by a CHECK: a
#: rejected report costs the client nothing, while a row that raises on insert
#: turns a telemetry write into a 500.  ``error_category`` in the released quality
#: table is handled the same way.
STALL_CAUSES = ("seek", "hidden", "delivery")

_STATEMENTS = (
    f"""
    CREATE TABLE IF NOT EXISTS public.{TABLE} (
        ts timestamp with time zone NOT NULL DEFAULT NOW(),
        session_id text NOT NULL,
        device_id text NOT NULL DEFAULT '',
        report_seq integer NOT NULL,
        client_platform text,
        started boolean NOT NULL DEFAULT true,
        first_frame_ms integer,
        playback_duration_ms bigint,
        watched_duration_ms bigint,
        hidden_duration_ms bigint,
        rebuffer_count integer,
        rebuffer_duration_ms bigint,
        stall_open_ms bigint,
        stall_cause text,
        stall_seek_ms bigint,
        stall_hidden_ms bigint,
        seek_resume_count integer,
        seek_instant_count integer,
        dropped_frames integer,
        error_category text,
        CONSTRAINT {TABLE}_pkey PRIMARY KEY (device_id, session_id, report_seq),
        CONSTRAINT {TABLE}_report_seq_ck CHECK (report_seq > 0)
    )
    """,
    # Retention walks the table by time and every windowed aggregate starts here.
    f"CREATE INDEX IF NOT EXISTS {TABLE}_ts_idx ON public.{TABLE} (ts)",
    # The per-session aggregate asks for the newest sample of each session; this
    # index is exactly that lookup, so the window scan never sorts the table.
    f"CREATE INDEX IF NOT EXISTS {TABLE}_session_seq_idx "
    f"ON public.{TABLE} (device_id, session_id, report_seq DESC)",
)


def apply(conn, **_kwargs) -> None:
    for statement in _STATEMENTS:
        conn.execute(statement)


def down(conn, **_kwargs) -> None:
    # The table is the whole feature and every row in it is a client report, so
    # dropping it loses only telemetry this release never had.  Nothing else
    # references it, and no other table gained a column here.
    conn.execute(f"DROP TABLE IF EXISTS public.{TABLE}")


migration = Migration(
    version=61,
    name="0061_playback_progress_events",
    description="Store cumulative in-playback quality samples, one row per session and sequence number",
    apply_fn=apply,
    revert_fn=down,
)
