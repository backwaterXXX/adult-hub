"""Migration 0024: trigram indexes for tolerant performer name matching."""

from common.migrations.base import Migration

STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_performer_catalog_normalized_name_trgm "
    "ON public.performer_catalog USING gin (public.catalog_search_normalize(name) gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_performer_aliases_normalized_trgm "
    "ON public.performer_catalog_aliases USING gin (public.catalog_search_normalize(alias) gin_trgm_ops) "
    "WHERE approved",
)


def apply(conn, **_kwargs):
    for statement in STATEMENTS:
        conn.execute(statement)


migration = Migration(
    version=24,
    name="0024_performer_name_trgm_indexes",
    description="Trigram indexes for tolerant performer name matching",
    apply_fn=apply,
)
