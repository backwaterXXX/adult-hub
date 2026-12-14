"""Cache the lookalike groups the decision layer has to abstain on.

Comparing every gallery with every other one costs seconds once the catalog
grows (16 s for 1 172 galleries), so the audit stops running inside the film
worker and its result is stored here by the catalog tool instead. The audits
table keeps one row per run so an audit that found no group is distinguishable
from a database that was never audited.
"""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.performer_lookalike_audits (
            audit_key text NOT NULL DEFAULT 'latest',
            computed_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            gallery_count integer NOT NULL,
            group_count integer NOT NULL,
            member_count integer NOT NULL,
            centroid_threshold real NOT NULL,
            individual_threshold real NOT NULL,
            CONSTRAINT performer_lookalike_audits_pkey PRIMARY KEY (audit_key),
            CONSTRAINT performer_lookalike_audits_key_ck CHECK (audit_key = 'latest'),
            CONSTRAINT performer_lookalike_audits_gallery_count_ck CHECK (gallery_count >= 0),
            CONSTRAINT performer_lookalike_audits_group_count_ck CHECK (group_count >= 0),
            CONSTRAINT performer_lookalike_audits_member_count_ck CHECK (member_count >= 0)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.performer_lookalike_exclusions (
            performer_id text NOT NULL,
            group_label text NOT NULL,
            reasons text[] NOT NULL DEFAULT '{}',
            CONSTRAINT performer_lookalike_exclusions_pkey PRIMARY KEY (performer_id),
            CONSTRAINT performer_lookalike_exclusions_group_ck CHECK (btrim(group_label) <> '')
        )
    """)


migration = Migration(
    version=37,
    name="0037_performer_lookalike_exclusions",
    description="Store the lookalike groups an automatic face match must abstain on",
    apply_fn=apply,
)
