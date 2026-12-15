"""Switch off approved aliases that belong to somebody else's name.

Usage:
    python3 tools/clean_foreign_catalog_aliases.py --dry-run
    python3 tools/clean_foreign_catalog_aliases.py --apply

A credit resolves to a catalogue identity when the catalogue answers with one
name. A calculator of aliases gets in the way: when "Eli Taylor" carries "Eli
Hunter" as an approved alias, every film credited to Eli Hunter is answered by
two different names and the reviewer is asked about a claim nobody can settle.

The safe part of the fix is a name carried by exactly one active StashDB profile
and only *aliased* by others. For a full name ("Dillon Smith" on Charlie
Pattinson, "Mike Hard" on Benito Moss) that alias cannot be a spelling variant,
so it is switched off here: ``approved = FALSE`` keeps the row, the reason and
the history, and the change is one UPDATE to undo.

The test is the name the alias copies, not how the alias is spelled: fansdb
writes "tylersaint" as one token, but the name it copies is "Tyler Saint".
A single word is different - "Devonte" on "Devontea Swaanng", "Marky" on "Dom
Ully" may well be the same person stored twice - so those rows are only
reported. ``--include-single-word`` applies them too, for a reviewer who has
looked at the list and decided.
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

CONFLICT_ROWS = """
    WITH active_profiles AS (
        SELECT c.id, c.name,
               regexp_replace(public.unaccent('public.unaccent'::regdictionary,
                                              lower(c.name)), '[^[:alnum:]]', '', 'g')
                   AS normalized
        FROM performer_catalog c
        WHERE c.active
    ), named AS (
        SELECT DISTINCT normalized, min(name) AS owner_name
        FROM active_profiles WHERE normalized <> '' GROUP BY normalized
    )
    SELECT a.id, a.alias, a.normalized, o.owner_name,
           c.id AS holder_id, c.name AS holder_name, a.origin
    FROM performer_catalog_aliases a
    JOIN named o ON o.normalized = a.normalized
    JOIN active_profiles c ON c.id = a.performer_id
    WHERE a.approved AND c.normalized <> a.normalized
    ORDER BY a.id
"""


def name_words(name: str) -> int:
    """How many real words a name has; an initial ("Leo N") is not a word."""
    return sum(1 for token in str(name or "").split() if len(token) >= 2)


def conflict_rows(conn) -> list[dict]:
    """Every approved alias that copies the name of another profile."""
    return [{
        "alias_id": int(row[0]),
        "alias": str(row[1]),
        "normalized": str(row[2]),
        "owner_name": str(row[3]),
        "holder_id": str(row[4]),
        "holder_name": str(row[5]),
        "origin": str(row[6] or ""),
        "words": name_words(str(row[3])),
    } for row in conn.execute(CONFLICT_ROWS).fetchall()]


def select_aliases(rows: list[dict], *, min_words: int = 2) -> list[dict]:
    """Rows a cleanup may switch off; a one-word alias is a possible variant."""
    return [row for row in rows if row["words"] >= min_words]


def apply_aliases(conn, rows: list[dict], *, dry_run: bool = True) -> int:
    """Switch the selected aliases off, or only count them when dry running."""
    ids = sorted({row["alias_id"] for row in rows})
    if not ids:
        return 0
    if dry_run:
        return int(conn.execute(
            "SELECT count(*) FROM performer_catalog_aliases WHERE id = ANY(%s) AND approved",
            (ids,)).fetchone()[0])
    with conn:
        cursor = conn.execute(
            "UPDATE performer_catalog_aliases SET approved = FALSE"
            " WHERE id = ANY(%s) AND approved", (ids,))
    return int(cursor.rowcount or 0)


def _summary(rows: list[dict], selected: list[dict], limit: int) -> dict:
    names = sorted({row["normalized"] for row in rows})
    origins: dict[str, int] = {}
    for row in rows:
        origins[row["origin"]] = origins.get(row["origin"], 0) + 1
    return {
        "conflicting_rows": len(rows),
        "conflicting_labels": len(names),
        "holders": len({row["holder_id"] for row in rows}),
        "by_origin": dict(sorted(origins.items())),
        "full_name_rows": len(selected),
        "full_name_labels": len({row["normalized"] for row in selected}),
        "one_word_rows": len(rows) - len(selected),
        "samples": [{"alias": row["alias"], "owner": row["owner_name"],
                     "holder": row["holder_name"]} for row in selected[:limit]],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="Write the change; without it nothing is modified")
    parser.add_argument("--include-single-word", action="store_true",
                        help="Also switch off one-word aliases (review them first)")
    parser.add_argument("--limit", type=int, default=10, help="Samples in the report")
    args = parser.parse_args(argv)

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        rows = conflict_rows(conn)
        selected = select_aliases(rows, min_words=1 if args.include_single_word else 2)
        changed = apply_aliases(conn, selected, dry_run=not args.apply)
        print(json.dumps({
            "ok": True, "applied": bool(args.apply), "changed": changed,
            **_summary(rows, selected, max(1, min(int(args.limit), 100))),
        }, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
