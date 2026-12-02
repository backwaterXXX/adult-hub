#!/usr/bin/env python3
"""Merge performer spellings into one canonical name.

A credit like "Dato" or "Bromo Dato Foland" is the same actor as "Dato Foland",
but the catalogue stores each spelling separately: the actor appears three times
in the performer list with three different video counts, and bios/photos hang off
whichever spelling the last scrape produced.

The script rewrites the raw credits in ``videos.performers``, moves the bios and
photos onto the canonical name, records the old spelling as an alias so later
scrapes resolve it, and rebuilds the materialised ``performer_stats`` table.

Dry run by default; ``--apply`` writes and takes a database backup first.

``--strip-studio-prefixes`` finds the credits that still carry a studio label and
merges them into the bare actor name, but only when that actor already exists in
the catalogue: turning an unknown "Dragon Rojo" into "Rojo" would invent a name.

Usage:
  python3 scripts/merge_performer_names.py --rename "Dato=Dato Foland"
  python3 scripts/merge_performer_names.py --strip-studio-prefixes --apply
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from common import db
from common.json_helpers import json_list_or_empty
from common.performer_cleanup_support import create_db_backup
from common.performers import strip_studio_prefix

BASE_DIR = Path(__file__).resolve().parent.parent
BACKUP_DIR = BASE_DIR / "data" / "backups"

NAMED_TABLES = ("performer_bios", "performer_photos")


def _database_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    return url


def _parse_renames(values: list[str]) -> dict[str, str]:
    mappings: dict[str, str] = {}
    for value in values:
        old, separator, new = value.partition("=")
        old, new = old.strip(), new.strip()
        if not separator or not old or not new:
            raise SystemExit(f"--rename expects OLD=NEW, got {value!r}")
        if old.lower() == new.lower():
            raise SystemExit(f"--rename maps {old!r} onto itself")
        mappings[old] = new
    if not mappings:
        raise SystemExit("Pass at least one --rename OLD=NEW")
    return mappings


def _merge_list(names: list[str], mappings: dict[str, str]) -> list[str]:
    """Replace mapped spellings and drop only the duplicates that creates.

    The canonical spelling can appear both literally and through a rename, so the
    first occurrence wins. Entries unrelated to the mapping are left exactly as
    they are: two spellings that differ only by case are not this script's
    business.
    """
    lowered = {old.lower(): new for old, new in mappings.items()}
    canonical = {new.lower() for new in mappings.values()}
    out: list[str] = []
    seen_canonical: set[str] = set()
    for name in names:
        text = str(name)
        key = text.strip().lower()
        merged = lowered.get(key)
        if merged is None:
            if key in canonical:
                if key in seen_canonical:
                    continue
                seen_canonical.add(key)
            out.append(text)
            continue
        if merged.lower() in seen_canonical:
            continue
        seen_canonical.add(merged.lower())
        out.append(merged)
    return out


def _merge_videos(conn, mappings: dict[str, str], apply: bool) -> int:
    rows = conn.execute(
        "SELECT id, performers FROM videos WHERE performers <> '[]'::jsonb"
    ).fetchall()
    changes = []
    for video_id, raw in rows:
        old = json_list_or_empty(raw)
        new = _merge_list(old, mappings)
        if new != old:
            changes.append((video_id, old, new))
    print(f"Videos to rewrite: {len(changes)}")
    for video_id, old, new in changes[:5]:
        print(f"  {video_id}: {old} -> {new}")
    if len(changes) > 5:
        print(f"  ... and {len(changes) - 5} more")
    if apply and changes:
        with conn:
            for video_id, _old, new in changes:
                conn.execute(
                    "UPDATE videos SET performers = %s WHERE id = %s",
                    (json.dumps(new, ensure_ascii=False), video_id),
                )
    return len(changes)


def _table_columns(conn, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
        (table,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _row_values(conn, table: str, columns: list[str], name: str) -> dict:
    values = conn.execute(
        f"SELECT {', '.join(columns)} FROM {table} WHERE name = %s", (name,)
    ).fetchone()
    return dict(zip(columns, values))


def _carried_fields(source_row: dict, target_row: dict, columns: list[str]) -> dict:
    """Fields the canonical row still lacks, plus the union of both alias lists."""
    updates: dict[str, object] = {}
    for column in columns:
        if column == "name":
            continue
        if column == "aliases":
            current = json_list_or_empty(target_row[column])
            merged = list(dict.fromkeys([*current, *json_list_or_empty(source_row[column])]))
            if merged != current:
                updates[column] = json.dumps(merged, ensure_ascii=False)
            continue
        if not target_row[column] and source_row[column]:
            updates[column] = source_row[column]
    return updates


def _plan_named_table(
    conn, table: str, columns: list[str], mappings: dict[str, str]
) -> tuple[list[tuple[str, str]], list[tuple[str, str, dict]]]:
    lowered = {old.lower(): new for old, new in mappings.items()}
    names = [str(row[0]) for row in conn.execute(f"SELECT name FROM {table}").fetchall()]
    existing = {name.lower() for name in names}
    moves: list[tuple[str, str]] = []
    merges: list[tuple[str, str, dict]] = []
    for name in names:
        target = lowered.get(name.strip().lower())
        if not target:
            continue
        if target.lower() in existing and target.lower() != name.strip().lower():
            # The canonical row exists: carry over whatever it is still missing
            # instead of overwriting it or dropping the data on the floor.
            source_row = _row_values(conn, table, columns, name)
            target_row = _row_values(conn, table, columns, target)
            merges.append((name, target, _carried_fields(source_row, target_row, columns)))
        else:
            moves.append((name, target))
    return moves, merges


def _write_named_table(
    conn, table: str, moves: list[tuple[str, str]], merges: list[tuple[str, str, dict]]
) -> None:
    with conn:
        for name, target in moves:
            conn.execute(f"UPDATE {table} SET name = %s WHERE name = %s", (target, name))
        for name, target, updates in merges:
            if updates:
                assignments = ", ".join(f"{column} = %s" for column in updates)
                conn.execute(
                    f"UPDATE {table} SET {assignments} WHERE name = %s",
                    (*updates.values(), target),
                )
            conn.execute(f"DELETE FROM {table} WHERE name = %s", (name,))


def _merge_named_table(conn, table: str, mappings: dict[str, str], apply: bool) -> int:
    if table not in db.table_names(conn):
        return 0
    columns = _table_columns(conn, table)
    moves, merges = _plan_named_table(conn, table, columns, mappings)

    print(f"{table}: {len(moves)} renamed, {len(merges)} merged into an existing row")
    for name, target, updates in merges[:3]:
        detail = ", ".join(sorted(updates)) or "nothing to carry over"
        print(f"  {name} -> {target} ({detail})")
    if apply:
        _write_named_table(conn, table, moves, merges)
    return len(moves) + len(merges)


def _record_aliases(conn, mappings: dict[str, str], apply: bool) -> int:
    tables = db.table_names(conn)
    recorded = 0
    if "performer_aliases" in tables:
        print(f"performer_aliases: {len(mappings)} entries recorded")
        recorded += len(mappings)
        if apply:
            with conn:
                for old, new in mappings.items():
                    conn.execute(
                        "INSERT INTO performer_aliases (alias, canonical) VALUES (%s, %s) "
                        "ON CONFLICT (alias) DO UPDATE SET canonical = EXCLUDED.canonical",
                        (old, new),
                    )
    if "performer_catalog" in tables and "performer_catalog_aliases" in tables:
        # The catalogue resolves a raw credit through performer_catalog first and
        # its approved aliases second, so the old spelling has to be registered
        # against the canonical identity or the next sync splits the actor again.
        rows = conn.execute(
            "SELECT id FROM performer_catalog WHERE lower(name) = lower(%s) AND active = TRUE ORDER BY id",
            (next(iter(mappings.values())),),
        ).fetchall()
        ids = [str(row[0]) for row in rows]
        print(f"performer_catalog_aliases: {len(mappings) * len(ids)} entries for {ids}")
        recorded += len(mappings) * len(ids)
        if apply and ids:
            with conn:
                for old in mappings:
                    for performer_id in ids:
                        conn.execute(
                            "INSERT INTO performer_catalog_aliases "
                            "(performer_id, alias, normalized, origin, approved) "
                            "VALUES (%s, %s, lower(%s), 'merge', TRUE) "
                            "ON CONFLICT (performer_id, normalized, origin) DO UPDATE SET approved = TRUE",
                            (performer_id, old, old),
                        )
    return recorded


def _refresh_stats(conn) -> None:
    from resolver.client_catalog import refresh_performer_stats

    rows = refresh_performer_stats(conn)
    print(f"performer_stats rebuilt: {rows} rows")


def _split_identities(conn) -> list[tuple[str, list[str]]]:
    """Return full names that the catalogue lists under more than one identity.

    A mononym ("Angel", "Jesus") is skipped: two rows with that display name are
    two different people far more often than one actor split in two.
    """
    rows = conn.execute(
        """
        SELECT max(canonical_name) AS display, array_agg(canonical_id ORDER BY canonical_id)
        FROM performer_stats
        GROUP BY lower(canonical_name)
        HAVING count(*) > 1
        ORDER BY sum(video_count) DESC
        """
    ).fetchall()
    return [
        (str(display), [str(cid) for cid in ids])
        for display, ids in rows
        if len(str(display).split()) >= 2
    ]


def _repoint_aliases(conn, source_id: str, target_id: str) -> None:
    """Move every alias from one identity to another without breaking the key."""
    conn.execute(
        """
        UPDATE performer_catalog_aliases a SET performer_id = %s
        WHERE a.performer_id = %s
          AND NOT EXISTS (
              SELECT 1 FROM performer_catalog_aliases b
              WHERE b.performer_id = %s AND b.normalized = a.normalized AND b.origin = a.origin
          )
        """,
        (target_id, source_id, target_id),
    )
    conn.execute(
        """
        DELETE FROM performer_catalog_aliases a
        WHERE a.performer_id = %s
          AND EXISTS (
              SELECT 1 FROM performer_catalog_aliases b
              WHERE b.performer_id = %s AND b.normalized = a.normalized AND b.origin = a.origin
          )
        """,
        (source_id, target_id),
    )


def _unify_identities(conn, apply: bool) -> int:
    """Point every alias of a split actor at the identity name matching picks."""
    pairs = _split_identities(conn)
    print(f"Actors listed under more than one identity: {len(pairs)}")
    unified = 0
    for display, ids in pairs:
        preferred, others = ids[0], ids[1:]
        if preferred.startswith("name:"):
            print(f"  {display}: skipped, {preferred} has no catalogue row")
            continue
        print(f"  {display}: {', '.join(ids)} -> {preferred}")
        unified += 1
        if not apply:
            continue
        with conn:
            for other in others:
                _repoint_aliases(conn, other, preferred)
    return unified


def _studio_prefix_mappings(conn) -> dict[str, str]:
    """Map a studio-prefixed credit onto a bare actor that already exists."""
    rows = conn.execute(
        "SELECT performers FROM videos WHERE performers <> '[]'::jsonb"
    ).fetchall()
    credits: set[str] = set()
    for (raw,) in rows:
        credits.update(str(name).strip() for name in json_list_or_empty(raw))
    existing = {name.lower() for name in credits}
    mappings: dict[str, str] = {}
    for name in credits:
        bare = strip_studio_prefix(name)
        if bare and bare != name and bare.lower() in existing:
            mappings[name] = bare
    return mappings


def _collect_mappings(conn, args) -> dict[str, str]:
    """Explicit renames plus, when asked, the credits that still carry a studio."""
    mappings = _parse_renames(args.rename) if args.rename else {}
    if not args.strip_studio_prefixes:
        return mappings
    discovered = _studio_prefix_mappings(conn)
    print(f"Studio-prefixed credits found: {len(discovered)}")
    for old, new in sorted(discovered.items())[:10]:
        print(f"  {old} -> {new}")
    if len(discovered) > 10:
        print(f"  ... and {len(discovered) - 10} more")
    for old, new in discovered.items():
        mappings.setdefault(old, new)
    return mappings


def _apply_mappings(conn, mappings: dict[str, str], apply: bool) -> None:
    _merge_videos(conn, mappings, apply)
    for table in NAMED_TABLES:
        _merge_named_table(conn, table, mappings, apply)
    _record_aliases(conn, mappings, apply)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rename", action="append", default=[], metavar="OLD=NEW")
    parser.add_argument(
        "--strip-studio-prefixes",
        action="store_true",
        help="also merge credits that still carry a studio label into an existing actor",
    )
    parser.add_argument(
        "--unify-split-identities",
        action="store_true",
        help="point the aliases of an actor split across sources at the identity name matching picks",
    )
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = parser.parse_args()

    db_url = _database_url()
    if args.apply:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        print(f"Backup: {create_db_backup(db_url, BACKUP_DIR, 'adulthub-pre-performer-merge')}")

    conn = db.connect(db_url)
    try:
        mappings = _collect_mappings(conn, args)
        if not mappings and not args.unify_split_identities:
            raise SystemExit(
                "Nothing to do; pass --rename, --strip-studio-prefixes or --unify-split-identities"
            )
        if mappings:
            _apply_mappings(conn, mappings, args.apply)
        if args.unify_split_identities:
            _unify_identities(conn, args.apply)
        if args.apply:
            _refresh_stats(conn)
    finally:
        conn.close()
    print("Applied." if args.apply else "Dry run only; pass --apply to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
