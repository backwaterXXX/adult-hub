"""Durable, id-level cross-provider identity links (alias-fix-2512).

The face-cast alias gate blocks whenever another active catalogue row shares a
name or an alias. Most of those blocks are structural: the same person exists
once per provider synchronizer, so a row that *is* provably the same identity is
still refused. The gate has nothing to attribute a conflict to, because no
persisted record says "StashDB row A and FansDB row B are one person" - the
merge journal binds names, not rows, and profile backlinks bind one id to a
name.

This table is that record. It stores a claim about two catalogue rows together
with the payload that asserted it, so a reviewer can re-check the proof instead
of trusting a report:

* ``left_performer_id`` / ``right_performer_id`` are catalogue row ids, ordered,
  and both sides must be provider-native rows - a link is never written from a
  name similarity;
* ``origin_table`` / ``origin_key`` / ``assertion_sha256`` point at the persisted
  provider payload (or operator decision) the claim was acquired from;
* ``polarity`` separates a claim that the rows are one person from a claim that
  they are two people (a scene crediting both), so counter-evidence survives;
* ``status`` is the whole safety story: ``proposed`` rows are candidates that no
  gate reads, and only an ``actor``-attributed ``confirmed`` row may relax a
  block. Nothing in the application confirms a link by itself.

No foreign keys on purpose: proof must outlive the catalogue churn it describes,
and a cascading delete would silently drop an operator's decision.
"""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.performer_identity_links (
            link_id bigint NOT NULL,
            left_performer_id text NOT NULL,
            right_performer_id text NOT NULL,
            provider_pair text NOT NULL,
            evidence_kind text NOT NULL,
            polarity text NOT NULL DEFAULT 'supports',
            status text NOT NULL DEFAULT 'proposed',
            origin_table text NOT NULL,
            origin_key text NOT NULL,
            assertion_sha256 text NOT NULL,
            actor text,
            note text DEFAULT ''::text NOT NULL,
            confirmed_at timestamp with time zone,
            retracted_at timestamp with time zone,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT performer_identity_links_pkey PRIMARY KEY (link_id),
            CONSTRAINT performer_identity_links_pair_ck CHECK (
                left_performer_id < right_performer_id),
            CONSTRAINT performer_identity_links_provider_pair_ck CHECK (
                provider_pair ~ '^[a-z]+\\|[a-z]+$'),
            CONSTRAINT performer_identity_links_evidence_ck CHECK (
                evidence_kind = ANY (ARRAY['scene_co_credit'::text,
                                          'profile_backlink_id'::text,
                                          'operator_decision'::text,
                                          'shared_provider_person_ref'::text])),
            CONSTRAINT performer_identity_links_polarity_ck CHECK (
                polarity = ANY (ARRAY['supports'::text, 'contradicts'::text])),
            CONSTRAINT performer_identity_links_status_ck CHECK (
                status = ANY (ARRAY['proposed'::text, 'confirmed'::text,
                                    'retracted'::text])),
            CONSTRAINT performer_identity_links_origin_ck CHECK (
                btrim(origin_table) <> '' AND btrim(origin_key) <> ''),
            CONSTRAINT performer_identity_links_sha_ck CHECK (
                assertion_sha256 ~ '^[0-9a-f]{64}$'),
            CONSTRAINT performer_identity_links_confirm_ck CHECK (
                (status = 'confirmed' AND confirmed_at IS NOT NULL
                 AND btrim(coalesce(actor, '')) <> '')
                OR status <> 'confirmed'),
            CONSTRAINT performer_identity_links_retract_ck CHECK (
                (status = 'retracted' AND retracted_at IS NOT NULL)
                OR status <> 'retracted')
        )
        """
    )
    # A database arriving from 0056 has the plain bigint column written by the
    # pre-squash definition and needs the conversion, so callers never supply
    # link_id. The squashed baseline already creates the column GENERATED ALWAYS,
    # and Postgres refuses a second identity definition, so the upgrade is
    # catalog-guarded rather than unconditional.
    conn.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = 'public.performer_identity_links'::regclass
                  AND attname = 'link_id'
                  AND attidentity <> ''
            ) THEN
                ALTER TABLE public.performer_identity_links
                    ALTER COLUMN link_id ADD GENERATED ALWAYS AS IDENTITY;
            END IF;
        END $$;
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS performer_identity_links_live_pair"
        " ON public.performer_identity_links (left_performer_id, right_performer_id, polarity)"
        " WHERE status <> 'retracted'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS performer_identity_links_left"
        " ON public.performer_identity_links (left_performer_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS performer_identity_links_right"
        " ON public.performer_identity_links (right_performer_id)"
    )


migration = Migration(
    version=57,
    name="0057_performer_identity_links",
    description="Persist id-level cross-provider identity claims with their provenance",
    apply_fn=apply,
)
