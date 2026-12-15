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


def _current_cast(conn, video_id: str) -> list:
    row = conn.execute("SELECT performers FROM videos WHERE id = %s", (video_id,)).fetchone()
    if row is None:
        return []
    raw = row[0]
    if isinstance(raw, list):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return []
        return value if isinstance(value, list) else []
    return []


def _cast_diverged(conn, item: dict) -> bool:
    """True when somebody changed this film after the merge wrote its cast.

    A cast that already holds the pre-merge value is not a conflict: that is what a
    retried undo sees after an earlier attempt restored part of the merge, and
    calling it a conflict would make the retry impossible.
    """
    applied = item.get("applied")
    if not isinstance(applied, list):
        return False
    now = _current_cast(conn, str(item.get("video_id") or ""))
    if now == item.get("cast"):
        return False
    return now != applied


def _restore_cast(conn, videos: list[dict], *, dry_run: bool,
                  force: bool = False) -> dict:
    """Put each film's cast back, skipping films edited after the merge.

    ``skipped`` keeps the plain id list it always returned; ``conflicts`` says
    what changed, so an operator can decide whether the later state is the one
    worth keeping instead of guessing from an id.
    """
    restored = 0
    skipped: list[str] = []
    conflicts: list[dict] = []
    for item in videos:
        video_id = str(item.get("video_id") or "")
        cast = item.get("cast")
        if not video_id or not isinstance(cast, list):
            continue
        if not force and _cast_diverged(conn, item):
            skipped.append(video_id)
            conflicts.append({
                "kind": "cast", "video_id": video_id, "reason": "changed_since_merge",
                "would_restore": cast,
                "applied_by_merge": item.get("applied"),
                "now": _current_cast(conn, video_id),
            })
            continue
        restored += 1
        if not dry_run:
            conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                         (json.dumps(cast, ensure_ascii=False), video_id))
    return {"restored": restored, "skipped": skipped, "conflicts": conflicts}


def _rows_now(conn, table: str, names: list[str]) -> list[dict]:
    """Read the photo or biography rows as they are now."""
    rows = conn.execute(f"SELECT * FROM {table} WHERE name = ANY(%s)", (names,)).fetchall()
    columns = [column[0] for column in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_name = %s ORDER BY ordinal_position", (table,)).fetchall()]
    return [dict(zip(columns, row)) for row in rows]


def _profile_conflicts(table: str, applied: list[dict], names: list[str],
                       rows_now: list[dict], target: list[dict] | None = None) -> list[dict]:
    """Which of the rows the merge wrote were changed afterwards, name by name.

    A row that already holds the pre-merge value is left out: a retried undo meets
    its own earlier work there, and that is not a later decision to respect.
    """
    value_key = "thumb" if table.endswith("photos") else "bio"
    wanted = {str(item.get("name")): str(item.get(value_key)) for item in applied}
    restored = {str(item.get("name")): str(item.get(value_key)) for item in (target or [])}
    current = {str(row.get("name")): str(row.get(value_key)) for row in rows_now}
    conflicts = []
    for name in sorted(set(wanted) | set(current)):
        if current.get(name) == restored.get(name):
            continue
        if wanted.get(name) != current.get(name):
            conflicts.append({"kind": table, "name": name, "reason": "changed_since_merge",
                              "applied_by_merge": wanted.get(name),
                              "now": current.get(name),
                              "in_scope": name in names})
    return conflicts


def _restore_profiles(conn, table: str, rows: list[dict], names: list[str],
                      *, dry_run: bool, applied: list[dict] | None = None,
                      force: bool = False) -> dict:
    """Replace the photo or biography rows of every name the merge touched.

    A name whose row was written after the merge keeps its new value: replacing
    the whole table for those names would throw that work away. ``skipped`` keeps
    its historical shape (the reason), and ``conflicts`` names the rows.
    """
    conflicts: list[dict] = []
    if applied is not None:
        conflicts = _profile_conflicts(table, applied, names,
                                       _rows_now(conn, table, names), rows)
        if conflicts and not force:
            return {"restored": 0, "skipped": ["changed_since_merge"],
                    "conflicts": conflicts}
    if dry_run:
        return {"restored": len(rows), "skipped": [], "conflicts": conflicts}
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
    return {"restored": len(rows), "skipped": [], "conflicts": conflicts}


def _aliases_now(conn, keys: list[str]) -> dict[str, str]:
    """The alias rows for the affected spellings, as they are now."""
    if not keys:
        return {}
    rows = conn.execute(
        "SELECT lower(alias), canonical FROM performer_aliases WHERE lower(alias) = ANY(%s)",
        (keys,)).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def _alias_conflicts(applied: list[dict], current: dict[str, str],
                     keys: list[str], target: dict[str, str] | None = None) -> list[dict]:
    """Alias rows a person repointed after the merge, among the ones an undo touches.

    Only the spellings the undo will delete and rewrite are compared. An alias
    somebody added under a different name is untouched by the restore, so it is not
    a conflict - it is simply not part of what the merge replaced.
    """
    wanted = {str(item.get("alias")).lower(): str(item.get("canonical"))
              for item in applied if item.get("alias")}
    restored = {str(key): str(value) for key, value in (target or {}).items()}
    conflicts = []
    for key in sorted(set(keys)):
        if current.get(key) == restored.get(key):
            continue
        if key in wanted and wanted.get(key) != current.get(key):
            conflicts.append({"kind": "performer_aliases", "alias": key,
                              "reason": "changed_since_merge",
                              "applied_by_merge": wanted.get(key),
                              "now": current.get(key)})
    return conflicts


def _restore_aliases(conn, rows: list[dict], *, dry_run: bool,
                     applied: list[dict] | None = None, force: bool = False) -> dict:
    """Replace the alias rows the merge added or repointed.

    An alias somebody wrote after the merge is a later decision, not part of what
    the merge replaced: restoring the recorded rows would delete it, so such a
    case is reported as a conflict and nothing is touched.
    """
    keys = sorted({str(item.get("alias")).lower() for item in rows if item.get("alias")})
    conflicts: list[dict] = []
    if applied is not None:
        target = {str(item.get("alias")).lower(): str(item.get("canonical"))
                  for item in rows if item.get("alias")}
        conflicts = _alias_conflicts(applied, _aliases_now(conn, keys), keys, target)
        if conflicts and not force:
            return {"restored": 0, "skipped": ["changed_since_merge"],
                    "conflicts": conflicts}
    if dry_run or not rows:
        return {"restored": len(rows), "skipped": [], "conflicts": conflicts}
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
    return {"restored": len(rows), "skipped": [], "conflicts": conflicts}


def undo_merge(conn, merge_id: str, *, dry_run: bool = True,
               actor: str | None = None, force: bool = False) -> dict[str, Any]:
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
    applied = payload.get("applied") or {}
    videos = _restore_cast(conn, payload.get("videos") or [], dry_run=dry_run, force=force)
    photos = _restore_profiles(conn, "performer_photos", payload.get("photos") or [], names,
                               dry_run=dry_run, applied=applied.get("photos"), force=force)
    bios = _restore_profiles(conn, "performer_bios", payload.get("bios") or [], names,
                             dry_run=dry_run, applied=applied.get("bios"), force=force)
    aliases = _restore_aliases(conn, payload.get("aliases") or [], dry_run=dry_run,
                               applied=applied.get("aliases"), force=force)
    restored = {"videos": videos["restored"], "photos": photos["restored"],
                "bios": bios["restored"], "aliases": aliases["restored"]}
    skipped = {"videos": videos["skipped"], "photos": photos["skipped"],
               "bios": bios["skipped"], "aliases": aliases["skipped"]}
    conflicts = [*videos["conflicts"], *photos["conflicts"], *bios["conflicts"],
                 *aliases["conflicts"]]
    # An undo is only "done" when nothing was refused. Stamping a partial restore as
    # undone would take away the only way to finish it: the casts would be back, the
    # alias would still point at the survivor, and a second attempt would answer
    # ``already_undone`` while the journal claimed the merge had been reversed.
    complete = not conflicts and not any(skipped.values())
    report = {"restored": restored, "skipped": skipped, "conflicts": conflicts,
              "complete": complete}
    if not dry_run:
        # The report is kept with the journal row either way: "what the undo touched,
        # and what it refused to touch" must outlive the command that produced it.
        if complete:
            conn.execute(
                "UPDATE performer_merge_journal SET undone_at = CURRENT_TIMESTAMP,"
                " undone_by = %s, undo_report = %s::jsonb WHERE merge_id = %s",
                (str(actor)[:120] if actor else None, json.dumps(report, default=str),
                 str(merge_id)),
            )
        else:
            conn.execute(
                "UPDATE performer_merge_journal SET undo_report = %s::jsonb"
                " WHERE merge_id = %s",
                (json.dumps(report, default=str), str(merge_id)),
            )
    return {"ok": True, "merge_id": str(merge_id), "dry_run": bool(dry_run),
            "alias": alias, "canonical": canonical, "restored": restored,
            "skipped": skipped, "conflicts": conflicts,
            "conflict_count": len(conflicts), "complete": complete,
            "retryable": not complete, "force": bool(force), "names": names}
