"""Shared accent-insensitive matching for titles and vetted performer names."""

import re
import unicodedata
from typing import Any


def _text_match(expression: str, term: str) -> tuple[str, list[Any]]:
    normalized = f"public.catalog_search_normalize({expression})"
    contains = f"{normalized} ILIKE public.catalog_search_normalize(%s)"
    pattern = f"%{term}%"
    if len(term) < 5:
        return contains, [pattern]
    approximate = f"{normalized} %%> public.catalog_search_normalize(%s)"
    params: list[Any] = [pattern, term]
    words = re.findall(r"[^\W_]+", term)
    if len(words) > 1:
        # A shared word such as "title" cannot stand in for the whole query.
        approximate += f""" AND NOT EXISTS (
            SELECT 1 FROM unnest(%s::text[]) AS query_word(value)
            WHERE CASE WHEN length(query_word.value) < 4 THEN
                strict_word_similarity(public.catalog_search_normalize(query_word.value), {normalized}) < 1
            ELSE word_similarity(public.catalog_search_normalize(query_word.value), {normalized}) < 0.33 END
        )"""
        params.append(words)
    return f"({contains} OR ({approximate}))", params


def _title_match(term: str, has_overrides: bool) -> tuple[str, list[Any]]:
    base, params = _text_match("title", term)
    match = f"v.id IN (SELECT id FROM videos WHERE {base})"
    if not has_overrides:
        return match, params
    override, override_params = _text_match("mo.fields->>'title'", term)
    return (
        f"(((mo.fields IS NULL OR NOT (mo.fields ? 'title')) AND {match}) "
        f"OR ((mo.fields ? 'title') AND {override}))",
        params + override_params,
    )


def _performer_match(term: str, tables: set[str], has_overrides: bool) -> tuple[str, list[Any]]:
    name, params = _text_match("name", term)
    matched = f"SELECT id FROM performer_catalog WHERE active AND {name}"
    names = "SELECT lower(name) AS name FROM performer_catalog WHERE id IN (SELECT id FROM matched)"
    if "performer_catalog_aliases" in tables:
        alias, alias_params = _text_match("a.alias", term)
        matched += (
            " UNION SELECT a.performer_id FROM performer_catalog_aliases a "
            f"JOIN performer_catalog c ON c.id = a.performer_id WHERE c.active AND a.approved AND {alias}"
        )
        params += alias_params
        names += (
            " UNION SELECT lower(alias) FROM performer_catalog_aliases "
            "WHERE approved AND performer_id IN (SELECT id FROM matched)"
        )

    credits = "SELECT vp.video_id FROM names JOIN video_performers vp ON lower(vp.performer_name) = names.name"
    if has_overrides:
        credits += """
            WHERE NOT EXISTS (
                SELECT 1 FROM video_metadata_overrides o
                WHERE o.video_id = vp.video_id AND o.fields ? 'performers'
            )
            UNION ALL
            SELECT o.video_id FROM video_metadata_overrides o
            CROSS JOIN LATERAL jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(o.fields->'performers') = 'array'
                     THEN o.fields->'performers' ELSE '[]'::jsonb END
            ) AS credit(name)
            JOIN names ON lower(credit.name) = names.name
        """
    return f"v.id IN (WITH matched AS ({matched}), names AS ({names}) {credits})", params


def append_name_search(
    clauses: list[str], params: list[Any], q: str, tables: set[str], columns: set[str],
    has_overrides: bool, conn: Any,
) -> None:
    """Append tolerant matches without searching private fields in performer JSON."""
    term = unicodedata.normalize("NFC", q.strip())
    if len(term) < 3 or not all(char.isalnum() or char.isspace() or char in "-.'’" for char in term):
        return
    if len(term) >= 5:
        conn.execute("SELECT set_config('pg_trgm.word_similarity_threshold', '0.5', true)")
    if "title" in columns:
        clause, values = _title_match(term, has_overrides)
        clauses.append(clause)
        params.extend(values)
    if {"video_performers", "performer_catalog"} <= tables:
        clause, values = _performer_match(term, tables, has_overrides)
        clauses.append(clause)
        params.extend(values)
