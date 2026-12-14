"""Register all provider images available for a performer reference gallery."""

from __future__ import annotations

from common.migrations.base import Migration


def apply(conn, **_kwargs) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.performer_reference_images (
            performer_id text NOT NULL,
            source text NOT NULL,
            source_person_id text NOT NULL,
            source_image_key text NOT NULL,
            source_url text NOT NULL,
            content_sha256 text,
            local_path text,
            face_count smallint,
            processed_model_version text,
            processed_at timestamp with time zone,
            active boolean NOT NULL DEFAULT TRUE,
            last_seen_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT performer_reference_images_source_ck
                CHECK (source = ANY (ARRAY['stashdb'::text, 'theporndb'::text])),
            CONSTRAINT performer_reference_images_source_person_ck
                CHECK (btrim(source_person_id) <> ''),
            CONSTRAINT performer_reference_images_key_ck
                CHECK (source_image_key ~ '^[0-9a-f]{64}$'),
            CONSTRAINT performer_reference_images_url_ck
                CHECK (source_url ~ '^https://'),
            CONSTRAINT performer_reference_images_content_sha256_ck
                CHECK (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$'),
            CONSTRAINT performer_reference_images_face_count_ck
                CHECK (face_count IS NULL OR face_count >= 0),
            CONSTRAINT performer_reference_images_processed_model_ck
                CHECK (processed_model_version IS NULL OR btrim(processed_model_version) <> ''),
            CONSTRAINT performer_reference_images_pkey
                PRIMARY KEY (performer_id, source, source_person_id, source_image_key),
            CONSTRAINT performer_reference_images_performer_id_fkey
                FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_performer_reference_images_active "
        "ON public.performer_reference_images (performer_id, source) WHERE active=TRUE"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_performer_reference_images_content_sha256 "
        "ON public.performer_reference_images (content_sha256) WHERE content_sha256 IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_performer_reference_images_source_person "
        "ON public.performer_reference_images (source,source_person_id) WHERE active=TRUE"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.performer_reference_embeddings (
            performer_id text NOT NULL,
            model_version text NOT NULL,
            content_sha256 text NOT NULL,
            embedding bytea NOT NULL,
            embedding_dimensions smallint NOT NULL,
            detector_score real NOT NULL,
            supporting_references smallint NOT NULL,
            created_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT performer_reference_embeddings_sha_ck
                CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
            CONSTRAINT performer_reference_embeddings_model_ck
                CHECK (btrim(model_version) <> ''),
            CONSTRAINT performer_reference_embeddings_dimensions_ck
                CHECK (embedding_dimensions > 0
                    AND octet_length(embedding) = embedding_dimensions * 4),
            CONSTRAINT performer_reference_embeddings_detector_score_ck
                CHECK (detector_score >= 0 AND detector_score <= 1),
            CONSTRAINT performer_reference_embeddings_support_ck
                CHECK (supporting_references >= 0),
            CONSTRAINT performer_reference_embeddings_pkey
                PRIMARY KEY (performer_id, model_version, content_sha256),
            CONSTRAINT performer_reference_embeddings_performer_id_fkey
                FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_performer_reference_embeddings_model "
        "ON public.performer_reference_embeddings (performer_id,model_version)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS public.performer_reference_galleries (
            performer_id text PRIMARY KEY,
            model_version text NOT NULL,
            status text NOT NULL,
            centroid bytea,
            embedding_dimensions smallint,
            reference_image_count integer NOT NULL,
            unique_image_count integer NOT NULL,
            single_face_count integer NOT NULL,
            accepted_reference_count integer NOT NULL,
            excluded_reference_count integer NOT NULL,
            consensus_threshold real NOT NULL,
            minimum_support smallint NOT NULL,
            minimum_coverage real NOT NULL,
            source_counts jsonb NOT NULL DEFAULT '{}'::jsonb,
            reference_set_updated_at timestamp with time zone NOT NULL,
            retry_after timestamp with time zone,
            last_failure text,
            built_at timestamp with time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT performer_reference_galleries_status_ck
                CHECK (status = ANY (ARRAY['ready'::text, 'no_vector'::text, 'incomplete'::text])),
            CONSTRAINT performer_reference_galleries_dimensions_ck
                CHECK (embedding_dimensions IS NULL OR embedding_dimensions > 0),
            CONSTRAINT performer_reference_galleries_centroid_ck
                CHECK (centroid IS NULL OR (embedding_dimensions IS NOT NULL
                    AND octet_length(centroid) = embedding_dimensions * 4)),
            CONSTRAINT performer_reference_galleries_counts_ck
                CHECK (reference_image_count >= 0 AND unique_image_count >= 0
                    AND single_face_count >= 0 AND accepted_reference_count >= 0
                    AND excluded_reference_count >= 0),
            CONSTRAINT performer_reference_galleries_threshold_ck
                CHECK (consensus_threshold >= 0 AND consensus_threshold <= 1
                    AND minimum_coverage > 0 AND minimum_coverage <= 1
                    AND minimum_support >= 0),
            CONSTRAINT performer_reference_galleries_status_vector_ck
                CHECK ((status = 'ready' AND centroid IS NOT NULL
                        AND accepted_reference_count >= 3)
                    OR (status IN ('no_vector','incomplete') AND centroid IS NULL)),
            CONSTRAINT performer_reference_galleries_sources_ck
                CHECK (jsonb_typeof(source_counts) = 'object'),
            CONSTRAINT performer_reference_galleries_performer_id_fkey
                FOREIGN KEY (performer_id) REFERENCES public.performer_catalog(id) ON DELETE CASCADE
        )
    """)


migration = Migration(
    version=35,
    name="0035_performer_reference_images",
    description="Track multi-image performer references from licensed profile APIs",
    apply_fn=apply,
)
