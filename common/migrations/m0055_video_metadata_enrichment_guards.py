"""Migration 0055: remember which metadata fields an enrichment batch wrote.

Stage 6 §10.2: ``apply`` filled ``videos`` and wrote an audit event, but nothing
durable told a later synchronisation that the value had been approved, so the
next trusted scene match overwrote it. Audit events are pruned after ten days,
so protection needs its own row. One per ``(video_id, field)`` records the exact
value the batch wrote and which batch wrote it; the write paths skip a field
while that value is still present and a rollback deletes only its own rows.
"""

from __future__ import annotations

from common.migrations.base import Migration

GUARD_FIELDS = ("title", "studio", "date_released", "plot", "categories", "tags")


def apply(conn, **_kwargs) -> None:
    fields = ", ".join(f"'{field}'::text" for field in GUARD_FIELDS)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS public.video_metadata_enrichment_guards (
            video_id text NOT NULL,
            field text NOT NULL,
            batch_id text NOT NULL,
            applied_value jsonb NOT NULL,
            created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
            CONSTRAINT video_metadata_enrichment_guards_pkey PRIMARY KEY (video_id, field),
            CONSTRAINT video_metadata_enrichment_guards_field_check
                CHECK (field = ANY (ARRAY[{fields}])),
            CONSTRAINT video_metadata_enrichment_guards_batch_id_check
                CHECK (batch_id <> ''::text),
            CONSTRAINT video_metadata_enrichment_guards_applied_value_check
                CHECK (jsonb_typeof(applied_value) = ANY (ARRAY['string'::text, 'array'::text]))
        )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_metadata_enrichment_guards_batch"
        " ON public.video_metadata_enrichment_guards USING btree (batch_id, video_id)"
    )
    conn.execute("""
        ALTER TABLE public.video_metadata_enrichment_guards
            DROP CONSTRAINT IF EXISTS video_metadata_enrichment_guards_video_id_fkey""")
    conn.execute("""
        ALTER TABLE public.video_metadata_enrichment_guards
            ADD CONSTRAINT video_metadata_enrichment_guards_video_id_fkey
            FOREIGN KEY (video_id) REFERENCES public.videos(id) ON DELETE CASCADE""")


migration = Migration(
    version=55,
    name="0055_video_metadata_enrichment_guards",
    description="Track metadata fields an enrichment batch wrote so sync cannot overwrite them",
    apply_fn=apply,
)
