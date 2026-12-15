"""Report catalog aliases that cannot be a person's name.

Usage:
    python3 tools/audit_catalog_aliases.py
    python3 tools/audit_catalog_aliases.py --limit 20

A caption is a poor place to look for a name: it also holds the studio, the brand
and ordinary words. Those become catalog aliases, and then the extractor either
guesses with a brand or asks a reviewer about a word nobody can decide. This tool
lists the four shapes that went wrong in practice, and only reads PostgreSQL:

* an alias that is also a studio name in the library;
* one short word shared by several performers - the noise that buried the queue;
* profiles whose alias set is identical to another profile's, which is how a
  duplicate catalogue entry looks before anybody notices;
* how many review proposals the ambiguous aliases still produce.

Nothing is changed here. ``performer_catalog_aliases.approved`` is the switch that
takes an alias out of matching, and it is set by hand after reading this report.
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

SHORT_WORD = 6


def _totals(conn) -> dict:
    row = conn.execute(
        "SELECT count(*), count(DISTINCT normalized),"
        " count(*) FILTER (WHERE approved),"
        " count(DISTINCT normalized) FILTER (WHERE approved)"
        " FROM performer_catalog_aliases").fetchone()
    return {"aliases": int(row[0]), "distinct": int(row[1]),
            "approved": int(row[2]), "approved_distinct": int(row[3])}


def _studio_names(conn, limit: int) -> dict:
    rows = conn.execute("""
        SELECT a.normalized, count(DISTINCT a.performer_id) AS performers,
               count(DISTINCT a.performer_id) FILTER (WHERE a.approved) AS approved_performers
        FROM performer_catalog_aliases AS a
        JOIN (SELECT DISTINCT regexp_replace(lower(coalesce(studio, '')), '[^[:alnum:]]', '', 'g')
                AS normalized FROM videos WHERE coalesce(studio, '') <> '') AS s
          ON s.normalized = a.normalized
        GROUP BY a.normalized ORDER BY performers DESC, a.normalized LIMIT %s
    """, (limit,)).fetchall()
    total = conn.execute("""
        SELECT count(*) FROM performer_catalog_aliases AS a
        JOIN (SELECT DISTINCT regexp_replace(lower(coalesce(studio, '')), '[^[:alnum:]]', '', 'g')
                AS normalized FROM videos WHERE coalesce(studio, '') <> '') AS s
          ON s.normalized = a.normalized
        WHERE a.approved
    """).fetchone()[0]
    return {"approved_alias_rows": int(total),
            "worst": [{"alias": str(row[0]), "performers": int(row[1]),
                       "approved_performers": int(row[2])} for row in rows]}


def _short_words(conn, limit: int) -> dict:
    rows = conn.execute("""
        SELECT a.normalized, count(DISTINCT a.performer_id) AS performers,
               count(DISTINCT a.performer_id) FILTER (WHERE a.approved) AS approved_performers
        FROM performer_catalog_aliases AS a
        WHERE length(a.normalized) < %s
        GROUP BY a.normalized HAVING count(DISTINCT a.performer_id) > 1
        ORDER BY performers DESC, a.normalized LIMIT %s
    """, (SHORT_WORD, limit)).fetchall()
    total = conn.execute("""
        SELECT count(*) FROM (SELECT normalized FROM performer_catalog_aliases
          WHERE approved AND length(normalized) < %s
          GROUP BY normalized HAVING count(DISTINCT performer_id) > 1) AS shared
    """, (SHORT_WORD,)).fetchone()[0]
    return {"short_word": int(SHORT_WORD), "ambiguous_approved_values": int(total),
            "worst": [{"alias": str(row[0]), "performers": int(row[1]),
                       "approved_performers": int(row[2])} for row in rows]}


def _twin_profiles(conn, limit: int) -> dict:
    """Profiles that carry exactly the same approved aliases as another profile.

    A provider often stores one person twice - once per site record - and the alias
    set is copied with it. Identical sets are therefore the cheapest duplicate
    signal there is, before any embedding is compared.
    """
    rows = conn.execute("""
        WITH sets AS (
            SELECT performer_id, string_agg(normalized, ',' ORDER BY normalized) AS fingerprint,
                   count(*) AS aliases
            FROM performer_catalog_aliases WHERE approved GROUP BY performer_id
            HAVING count(*) >= 3
        )
        SELECT s.fingerprint, count(*) AS profiles, min(s.aliases) AS aliases,
               array_agg(s.performer_id ORDER BY s.performer_id) AS performers
        FROM sets AS s
        GROUP BY s.fingerprint HAVING count(*) > 1
        ORDER BY count(*) DESC, min(s.aliases) DESC LIMIT %s
    """, (limit,)).fetchall()
    total = conn.execute("""
        WITH sets AS (
            SELECT performer_id, string_agg(normalized, ',' ORDER BY normalized) AS fingerprint
            FROM performer_catalog_aliases WHERE approved GROUP BY performer_id
            HAVING count(*) >= 3
        )
        SELECT count(*) FROM (SELECT fingerprint FROM sets
          GROUP BY fingerprint HAVING count(*) > 1) AS shared
    """).fetchone()[0]
    return {"shared_sets": int(total),
            "worst": [{"profiles": int(row[1]), "aliases": int(row[2]),
                       "performers": [str(value) for value in row[3]][:4],
                       "sample_aliases": str(row[0]).split(",")[:4]} for row in rows]}


def _queue_cost(conn, days: int, limit: int) -> dict:
    """Which claims the ambiguous aliases actually produced."""
    rows = conn.execute("""
        SELECT coalesce(nullif(payload->>'normalized', ''), payload->>'candidate') AS claim,
               count(*) AS proposals, count(*) FILTER (WHERE status = 'pending') AS pending
        FROM video_proposals
        WHERE kind = 'performer_name' AND payload->>'reason' = 'ambiguous_catalog_alias'
          AND created_at > CURRENT_TIMESTAMP - make_interval(days => %s)
        GROUP BY 1 ORDER BY proposals DESC LIMIT %s
    """, (max(1, int(days)), limit)).fetchall()
    row = conn.execute("""
        SELECT count(*), count(*) FILTER (WHERE status = 'pending')
        FROM video_proposals
        WHERE kind = 'performer_name' AND payload->>'reason' = 'ambiguous_catalog_alias'
          AND created_at > CURRENT_TIMESTAMP - make_interval(days => %s)
    """, (max(1, int(days)),)).fetchone()
    return {"days": int(days), "proposals": int(row[0]), "pending": int(row[1]),
            "worst_claims": [{"claim": str(item[0]), "proposals": int(item[1]),
                              "pending": int(item[2])} for item in rows]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, help="Rows per section")
    parser.add_argument("--days", type=int, default=30,
                        help="Window for the proposals these aliases produced")
    args = parser.parse_args(argv)
    limit = max(1, min(int(args.limit), 100))

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        print(json.dumps({
            "ok": True,
            "totals": _totals(conn),
            "aliases_that_are_studio_names": _studio_names(conn, limit),
            "short_words_shared_by_several_people": _short_words(conn, limit),
            "profiles_with_an_identical_alias_set": _twin_profiles(conn, limit),
            "queue_cost": _queue_cost(conn, args.days, limit),
        }, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
