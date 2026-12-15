"""Let the queue remember which proposals it has already settled.

``automation_proposal_state`` stores the last conclusion for a proposal, but the
pass that decides them selects the oldest ``pending`` rows and asked for exactly
the same batch again on the next run: a review row stays pending, so a queue with
more than one batch of them never reached the rows behind them. The state row now
also carries what the decision was made against, in a form the database itself can
compare:

``payload_hash``
    the fingerprint of the proposal's inputs as PostgreSQL computes it, so the
    selection and the write cannot drift apart the way two hand-written hashes do.
``rules_epoch``
    the sum of every rule version at decision time. Bumping one rule invalidates
    the earlier conclusions without touching a single state row.

Both are nullable on purpose: a row written before this migration has no
fingerprint, compares as different, and is therefore evaluated exactly once more
before it joins the settled set.
"""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

STATEMENTS = (
    "ALTER TABLE public.automation_proposal_state"
    " ADD COLUMN IF NOT EXISTS payload_hash text",
    "ALTER TABLE public.automation_proposal_state"
    " ADD COLUMN IF NOT EXISTS rules_epoch bigint",
)


def apply(conn: Any, **_kwargs) -> None:
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=46,
    name="0046_automation_settled_rows",
    description="Fingerprint of the inputs and the rules epoch behind one evaluation",
    apply_fn=apply,
)
