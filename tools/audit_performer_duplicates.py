"""Report catalog profiles that describe the same person more than once.

Usage:
    python3 tools/audit_performer_duplicates.py
    python3 tools/audit_performer_duplicates.py --limit 20

One person can be stored several times in ``performer_catalog``: the same name
inside one provider (a duplicate record) or in two providers (fansdb and
stashdb both list them). Both shapes change what the biometric pipeline can do,
so this report separates them:

* duplicates that share a name are one credit: the gallery queue gives the
  profile that already owns a gallery (otherwise the lowest id) the reference
  gallery, and the person is matched once instead of not at all;
* a credit shared by profiles with *different* names is a real ambiguity - one
  of them carries an alias it should not have - and stays unranked, because
  choosing one would be a guess;
* a group where two profiles already own a gallery would split one person's
  frames across two centroids; the count should stay at zero.

Nothing is changed here. The aliases that cause the ambiguity are switched off
with ``approved``, and a duplicate catalog record is removed by a reviewed
migration, not by this tool.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above

SHARED_NAMES_QUERY = """
    WITH per_name AS (
        SELECT regexp_replace(public.unaccent('public.unaccent'::regdictionary,
                                              lower(name)), '[^[:alnum:]]', '', 'g') AS name,
               array_agg(id ORDER BY id) AS ids,
               array_agg(DISTINCT source) AS sources,
               count(*) AS profiles,
               max(array_length(regexp_split_to_array(trim(name), '[[:space:]]+'), 1)) AS words
        FROM performer_catalog WHERE active GROUP BY 1
    )
    SELECT p.name, p.ids, p.sources, p.profiles, p.words,
           (SELECT count(DISTINCT vp.video_id) FROM video_performers vp
             WHERE regexp_replace(
                public.unaccent('public.unaccent'::regdictionary,
                                lower(vp.performer_name)),
                '[^[:alnum:]]', '', 'g') = p.name) AS library_videos,
           (SELECT count(*) FROM performer_reference_galleries g
             WHERE g.performer_id = ANY(p.ids) AND g.status = 'ready') AS galleries
    FROM per_name p
    WHERE p.name <> '' AND p.profiles > 1
    ORDER BY p.name
"""

PROFILE_DETAIL_QUERY = """
    SELECT c.id, c.source, c.name, coalesce(g.status, 'missing'),
           coalesce(g.accepted_reference_count, 0), coalesce(img.images, 0)
    FROM performer_catalog c
    LEFT JOIN performer_reference_galleries g ON g.performer_id = c.id
    LEFT JOIN (
        SELECT performer_id, count(*) AS images FROM performer_reference_images
        WHERE active GROUP BY 1
    ) img ON img.performer_id = c.id
    WHERE c.id = ANY(%s)
"""

LABELS_CTE = """
    WITH active_profiles AS (
        SELECT c.id, regexp_replace(
            public.unaccent('public.unaccent'::regdictionary, lower(c.name)),
            '[^[:alnum:]]', '', 'g') AS primary_normalized
        FROM performer_catalog c WHERE c.source = 'stashdb' AND c.active
    ), labels AS (
        SELECT id, primary_normalized AS normalized, primary_normalized
        FROM active_profiles
        UNION ALL
        SELECT a.performer_id, a.normalized, c.primary_normalized
        FROM performer_catalog_aliases a
        JOIN active_profiles c ON c.id = a.performer_id
        WHERE a.approved AND a.origin = 'stashdb'
    ), shared_labels AS (
        SELECT normalized FROM labels WHERE normalized <> ''
        GROUP BY normalized
        HAVING count(DISTINCT id) > 1 AND count(DISTINCT primary_normalized) > 1
    )
"""


def _totals(conn) -> dict:
    row = conn.execute("""
        SELECT count(*), count(DISTINCT source), count(DISTINCT
            regexp_replace(public.unaccent('public.unaccent'::regdictionary,
                                           lower(name)), '[^[:alnum:]]', '', 'g'))
        FROM performer_catalog WHERE active
    """).fetchone()
    shared = conn.execute("""
        WITH per_name AS (
            SELECT regexp_replace(public.unaccent('public.unaccent'::regdictionary,
                                                  lower(name)), '[^[:alnum:]]', '', 'g') AS name,
                   count(*) AS profiles, count(DISTINCT source) AS sources
            FROM performer_catalog WHERE active GROUP BY 1
        )
        SELECT count(*) FILTER (WHERE sources = 1), count(*) FILTER (WHERE sources > 1),
               coalesce(sum(profiles) FILTER (WHERE sources = 1), 0),
               coalesce(sum(profiles) FILTER (WHERE sources > 1), 0)
        FROM per_name WHERE name <> '' AND profiles > 1
    """).fetchone()
    return {
        "profiles": int(row[0]), "sources": int(row[1]), "names": int(row[2]),
        "duplicate_names_in_one_source": int(shared[0] or 0),
        "duplicate_names_across_sources": int(shared[1] or 0),
        "profiles_in_one_source_duplicates": int(shared[2] or 0),
        "profiles_in_cross_source_duplicates": int(shared[3] or 0),
    }


def _shared_names(conn) -> list[dict]:
    return [{
        "name": str(row[0]),
        "ids": [str(value) for value in row[1]],
        "sources": [str(value) for value in row[2]],
        "profiles": int(row[3]),
        "words": int(row[4] or 0),
        "library_videos": int(row[5]),
        "profiles_with_gallery": int(row[6]),
    } for row in conn.execute(SHARED_NAMES_QUERY).fetchall()]


def _section(groups: list[dict], limit: int) -> dict:
    """Summarise one duplicate shape, split by how identifiable the name is.

    A one-word credit ("Christian", 25 profiles) names several different people,
    so it is not a duplicate to merge - it is a name the catalogue cannot resolve.
    Only a multi-word credit can be the same person stored twice.
    """
    full_names = [item for item in groups if item["words"] >= 2]
    single = [item for item in groups if item["words"] < 2]
    split = [item for item in groups if item["profiles_with_gallery"] > 1]
    worst = sorted(groups, key=lambda item: -item["library_videos"])[:limit]
    return {
        "groups": len(groups),
        "profiles": sum(item["profiles"] for item in groups),
        "multi_word_groups": len(full_names),
        "multi_word_profiles": sum(item["profiles"] for item in full_names),
        "multi_word_groups_with_library_credits": sum(
            1 for item in full_names if item["library_videos"]),
        "single_word_groups": len(single),
        "groups_with_library_credits": sum(1 for item in groups if item["library_videos"]),
        # One person must not answer to two centroids: this stays zero.
        "groups_where_two_profiles_own_a_gallery": len(split),
        "worst": worst,
    }


def _detail(conn, groups: list[dict], limit: int) -> list[dict]:
    """Per-profile evidence for the groups a reviewer could actually merge."""
    mergeable = [item for item in groups if item["words"] >= 2]
    chosen = sorted(mergeable, key=lambda item: -item["library_videos"])[:limit]
    ids = sorted({performer_id for group in chosen for performer_id in group["ids"]})
    if not ids:
        return []
    rows = conn.execute(PROFILE_DETAIL_QUERY, (ids,)).fetchall()
    profiles = {str(row[0]): {"id": str(row[0]), "source": str(row[1]),
                              "name": str(row[2]), "gallery": str(row[3]),
                              "accepted_references": int(row[4]),
                              "reference_images": int(row[5])} for row in rows}
    return [{"name": group["name"], "library_videos": group["library_videos"],
             "suggested_owner": _suggested_owner(group, profiles),
             "profiles": [profiles[performer_id] for performer_id in group["ids"]
                          if performer_id in profiles]}
            for group in chosen]


def _suggested_owner(group: dict, profiles: dict) -> str | None:
    """The profile a merge should keep: the one with a gallery, else the richest."""
    owned = sorted(performer_id for performer_id in group["ids"]
                   if profiles.get(performer_id, {}).get("gallery") == "ready")
    if owned:
        return owned[0]
    ranked = sorted(group["ids"], key=lambda performer_id: (
        -profiles.get(performer_id, {}).get("reference_images", 0), performer_id))
    return ranked[0] if ranked else None


def _ambiguous_credits(conn, limit: int) -> dict:
    """Credits shared by profiles with different names: never ranked by design."""
    total = conn.execute(LABELS_CTE + """
        SELECT count(*) FROM shared_labels
    """).fetchone()
    rows = conn.execute(LABELS_CTE + """
        SELECT s.normalized, count(DISTINCT vp.video_id) AS videos
        FROM shared_labels s
        JOIN video_performers vp ON regexp_replace(
            public.unaccent('public.unaccent'::regdictionary, lower(vp.performer_name)),
            '[^[:alnum:]]', '', 'g') = s.normalized
        GROUP BY s.normalized ORDER BY videos DESC, s.normalized LIMIT %s
    """, (limit,)).fetchall()
    return {"credits": int(total[0] or 0),
            "worst": [{"credit": row[0], "library_videos": int(row[1])} for row in rows]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, help="Rows per section")
    args = parser.parse_args(argv)
    limit = max(1, min(int(args.limit), 100))

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        groups = _shared_names(conn)
        one_source = [item for item in groups if len(item["sources"]) == 1]
        cross_source = [item for item in groups if len(item["sources"]) > 1]
        print(json.dumps({
            "ok": True,
            "totals": _totals(conn),
            "same_name_in_one_source": _section(one_source, limit),
            "same_name_across_sources": _section(cross_source, limit),
            "merge_review": _detail(conn, one_source, min(limit, 20)),
            "credits_shared_by_different_names": _ambiguous_credits(conn, limit),
        }, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
