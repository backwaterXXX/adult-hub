"""Allow a reviewer to say "not sure" without inventing a decision.

A binary approve/reject forces a guess when a reference photo is ambiguous: the
person leaves the row alone and the queue quietly fills with claims nobody dares
to judge. ``skipped`` is a real outcome - it takes the row out of the pending
queue, keeps it out of the cast, and stays visible in history so it can be
revisited when a better picture arrives.

The events table uses the same vocabulary, so a skip is visible in the audit trail
next to approvals and rejections.
"""

from __future__ import annotations

from common.migrations.base import Migration

STATUSES = ("pending", "approved", "rejected", "withdrawn", "skipped")
ACTIONS = ("created", "approved", "rejected", "reverted", "withdrawn", "skipped")


def _sql_array(values: tuple[str, ...]) -> str:
    return "ARRAY[" + ", ".join(f"'{value}'::text" for value in values) + "]"


def apply(conn, **_kwargs) -> None:
    conn.execute(
        "ALTER TABLE public.video_cast_proposals DROP CONSTRAINT IF EXISTS video_cast_proposals_status_ck"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposals ADD CONSTRAINT video_cast_proposals_status_ck"
        f" CHECK (status = ANY ({_sql_array(STATUSES)}))"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposal_events DROP CONSTRAINT IF EXISTS"
        " video_cast_proposal_events_action_ck"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposal_events ADD CONSTRAINT"
        f" video_cast_proposal_events_action_ck CHECK (action = ANY ({_sql_array(ACTIONS)}))"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposal_events DROP CONSTRAINT IF EXISTS"
        " video_cast_proposal_events_to_status_ck"
    )
    conn.execute(
        "ALTER TABLE public.video_cast_proposal_events ADD CONSTRAINT"
        f" video_cast_proposal_events_to_status_ck CHECK (to_status = ANY ({_sql_array(STATUSES)}))"
    )


migration = Migration(
    version=41,
    name="0041_cast_proposal_skipped",
    description="Let a reviewer mark a claim as unsure instead of guessing",
    apply_fn=apply,
)
