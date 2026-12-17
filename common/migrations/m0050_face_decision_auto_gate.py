"""Migration 0050: the SHADOW verdict belongs to the decision, not to a person.

SHADOW wrote its "would have applied" result into the auto-cast audit, which also
holds the candidate id, the person's name and the cast list. A measurement run
therefore kept a permanent record of who the matcher thought it saw, for every
film, without a proposal and without any cast change.

The verdict is now a code on the existing decision row (level, reason, score and
the frame counters, no face data), which is what a pilot needs to count results
and reasons. Nothing in this table names a person or a candidate.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

# A closed list keeps the column countable; the reason is a code, never free text.
GATE_VALUES = ("would_apply", "already_in_cast", "blocked", "failed")

STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE public.video_face_decisions ADD COLUMN IF NOT EXISTS auto_gate text",
    "ALTER TABLE public.video_face_decisions ADD COLUMN IF NOT EXISTS auto_gate_reason text",
    "ALTER TABLE public.video_face_decisions DROP CONSTRAINT IF EXISTS video_face_decisions_auto_gate_ck",
    f"ALTER TABLE public.video_face_decisions ADD CONSTRAINT video_face_decisions_auto_gate_ck"
    f" CHECK (auto_gate IS NULL OR auto_gate = ANY (ARRAY[{', '.join(repr(value) for value in GATE_VALUES)}]::text[]))",
    "ALTER TABLE public.video_face_decisions DROP CONSTRAINT IF EXISTS video_face_decisions_auto_gate_reason_ck",
    "ALTER TABLE public.video_face_decisions ADD CONSTRAINT video_face_decisions_auto_gate_reason_ck"
    " CHECK (auto_gate_reason IS NULL OR auto_gate_reason ~ '^[a-z0-9_]{1,64}$')",
    "CREATE INDEX IF NOT EXISTS video_face_decisions_auto_gate_idx"
    " ON public.video_face_decisions (auto_gate, created_at DESC)"
    " WHERE auto_gate IS NOT NULL",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=50,
    name="0050_face_decision_auto_gate",
    description="Record the auto-cast verdict on the anonymous face decision instead of the audit",
    apply_fn=apply,
)
