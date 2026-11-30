"""Migration 0018: accent-insensitive title and performer name search."""

from common.migrations.base import Migration

STATEMENTS = (
    "CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public",
    # Keep the dictionary fixed so the normalization remains safe in an expression index.
    """
    CREATE OR REPLACE FUNCTION public.catalog_search_normalize(value text)
    RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
        SELECT lower(public.unaccent('public.unaccent'::regdictionary, normalize(value)))
    $$
    """,
    "CREATE INDEX IF NOT EXISTS idx_videos_normalized_title_trgm "
    "ON public.videos USING gin (public.catalog_search_normalize(title) gin_trgm_ops)",
)


def apply(conn, **_kwargs):
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=18,
    name="0018_catalog_name_search",
    description="Accent-insensitive title and performer name search",
    apply_fn=apply,
)
