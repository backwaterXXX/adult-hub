"""Undo journal for performer merges.

A merge rewrites the cast of every film that credits the alias, moves a photo and
a biography to the canonical name and repoints the alias chain. Until now the only
way back was restoring a whole-database dump, which also throws away everything
that happened after the dump - the wrong tool for one mistaken pair of performers.

This module records what a merge replaced, in the same transaction that performs
the merge, so nothing can be merged without a journal row. ``undo_merge`` then puts
the recorded rows back: the previous cast arrays, the previous photo and biography
rows for the names the merge touched, and the previous alias rows.

Two things are deliberate:

* the journal stores previous *state*, not a reverse operation, so an undo does not
  depend on the merge code still working the same way next month;
* the affected names are recorded, so undo can remove rows a merge created without
  touching a row somebody wrote afterwards under an unrelated name.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

def _stamp(value) -> str | None:
    """Render a timestamp column, which this database layer returns as epoch seconds."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc).isoformat()
    return str(value)


def new_merge_id() -> str:
    """A stable identifier for one executed merge batch."""
    return "merge-" + uuid.uuid4().hex


def record_merge(conn, *, alias: str, canonical: str, payload: dict[str, Any],
                 plan_id: str | None = None, actor: str | None = None,
                 merge_id: str | None = None) -> str:
    """Store what a merge replaced, in the caller's transaction."""
    merge_id = merge_id or new_merge_id()
    conn.execute(
        "INSERT INTO performer_merge_journal"
        " (merge_id, plan_id, alias, canonical, actor, payload)"
        " VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
        (merge_id, plan_id, str(alias), str(canonical),
         (str(actor)[:120] if actor else None), json.dumps(payload)),
    )
    return merge_id


def _payload(row) -> dict[str, Any]:
    raw = row[0]
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw or "{}")


def list_merges(conn, *, limit: int = 20, include_undone: bool = False) -> list[dict]:
    """The most recent merges, newest first, without their full payload."""
    where = "" if include_undone else " WHERE undone_at IS NULL"
    rows = conn.execute(
        "SELECT merge_id, plan_id, alias, canonical, actor, created_at, undone_at,"
        "       jsonb_array_length(coalesce(payload->'videos', '[]'::jsonb))"
        " FROM performer_merge_journal" + where +
        " ORDER BY created_at DESC, merge_id LIMIT %s",
        (max(1, min(int(limit), 200)),),
    ).fetchall()
    return [{"merge_id": str(row[0]), "plan_id": row[1], "alias": str(row[2]),
             "canonical": str(row[3]), "actor": row[4],
             "created_at": _stamp(row[5]),
             "undone_at": _stamp(row[6]),
             "videos": int(row[7] or 0)} for row in rows]


def _affected_names(payload: dict[str, Any]) -> list[str]:
    names = {str(row.get("alias")) for row in payload.get("pairs") or []}
    names |= {str(row.get("canonical")) for row in payload.get("pairs") or []}
    names.discard("None")
    return sorted(name for name in names if name)


def _restore_cast(conn, videos: list[dict], *, dry_run: bool) -> int:
    """Put each film's cast back to the array the merge replaced."""
    restored = 0
    for item in videos:
        video_id = str(item.get("video_id") or "")
        cast = item.get("cast")
        if not video_id or not isinstance(cast, list):
            continue
        restored += 1
        if not dry_run:
            conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                         (json.dumps(cast, ensure_ascii=False), video_id))
    return restored


def _restore_profiles(conn, table: str, rows: list[dict], names: list[str],
                      *, dry_run: bool) -> int:
    """Replace the photo or biography rows of every name the merge touched."""
    if dry_run:
        return len(rows)
    if names:
        conn.execute(f"DELETE FROM {table} WHERE name = ANY(%s)", (names,))
    for item in rows:
        columns = [column for column in item if column != "name"]
        placeholders = ", ".join(["%s"] * (len(columns) + 1))
        updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in columns)
        conn.execute(
            f"INSERT INTO {table} (name, {', '.join(columns)}) VALUES ({placeholders})"
            f" ON CONFLICT (name) DO UPDATE SET {updates}",
            (item.get("name"), *(item.get(column) for column in columns)),
        )
    return len(rows)


def _restore_aliases(conn, rows: list[dict], *, dry_run: bool) -> int:
    """Replace the alias rows the merge added or repointed."""
    if dry_run or not rows:
        return len(rows)
    keys = sorted({str(item.get("alias")).lower() for item in rows if item.get("alias")})
    if keys:
        conn.execute("DELETE FROM performer_aliases WHERE lower(alias) = ANY(%s)", (keys,))
    for item in rows:
        if not item.get("alias"):
            continue
        conn.execute(
            "INSERT INTO performer_aliases (alias, canonical) VALUES (%s, %s)"
            " ON CONFLICT (alias) DO UPDATE SET canonical = EXCLUDED.canonical",
            (item.get("alias"), item.get("canonical")),
        )
    return len(rows)


def undo_merge(conn, merge_id: str, *, dry_run: bool = True,
               actor: str | None = None) -> dict[str, Any]:
    """Put back what one merge replaced; returns what changed (or would change)."""
    row = conn.execute(
        "SELECT alias, canonical, payload, undone_at FROM performer_merge_journal"
        " WHERE merge_id = %s" + ("" if dry_run else " FOR UPDATE"),
        (str(merge_id),),
    ).fetchone()
    if row is None:
        return {"ok": False, "reason": "unknown_merge", "merge_id": str(merge_id)}
    alias, canonical, undone_at = str(row[0]), str(row[1]), row[3]
    if undone_at is not None:
        return {"ok": False, "reason": "already_undone", "merge_id": str(merge_id),
                "undone_at": _stamp(undone_at)}
    payload = _payload((row[2],))
    names = _affected_names(payload)
    restored = {
        "videos": _restore_cast(conn, payload.get("videos") or [], dry_run=dry_run),
        "photos": _restore_profiles(conn, "performer_photos", payload.get("photos") or [],
                                    names, dry_run=dry_run),
        "bios": _restore_profiles(conn, "performer_bios", payload.get("bios") or [],
                                  names, dry_run=dry_run),
        "aliases": _restore_aliases(conn, payload.get("aliases") or [], dry_run=dry_run),
    }
    if not dry_run:
        conn.execute(
            "UPDATE performer_merge_journal SET undone_at = CURRENT_TIMESTAMP, undone_by = %s"
            " WHERE merge_id = %s",
            ((str(actor)[:120] if actor else None), str(merge_id)),
        )
    return {"ok": True, "merge_id": str(merge_id), "dry_run": bool(dry_run),
            "alias": alias, "canonical": canonical, "restored": restored,
            "names": names}
