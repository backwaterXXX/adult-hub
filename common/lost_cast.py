"""Find cast that a rebuild took away, and put it back without losing anything.

One historical rebuild rewrote the cast of 2 186 Telegram films and kept what it
replaced in ``telegram_performer_rebuild_backup``. That table is the only record
of the credits the rebuild dropped: for 434 rows the old list held names the new
one does not, and for 94 films the rebuild emptied the cast completely.

Recovering it is not "write the old list back". Two things make that unsafe:

* the film may have been edited since, and the old list would destroy that work;
* a name may have been removed on purpose later, and restoring it would undo a
  decision a person made.

So the safe path is additive and refuses to guess: only names the rebuild dropped
are added, only where the film still holds exactly what the rebuild left, and
never a name somebody rejected for that film. A second run finds nothing left to
do, which is how idempotency shows itself.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

LOST_PREFIX = "lost:"


def _names(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(name).strip() for name in raw if str(name or "").strip()]
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            value = json.loads(raw)
        except ValueError:
            return []
        return _names(value)
    return []


def _flatten(value: str) -> str:
    import re
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    ascii_only = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", ascii_only.lower())


def _rejected_names(conn, video_ids: Iterable[str]) -> dict[str, set[str]]:
    """Names a person rejected for these films, so a restore does not undo it."""
    wanted = [str(video_id) for video_id in video_ids]
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT video_id, kind, performer_id, payload FROM video_proposals"
        " WHERE status = 'rejected' AND video_id = ANY(%s)"
        "   AND kind IN ('cast', 'performer_name')",
        (wanted,),
    ).fetchall()
    rejected: dict[str, set[str]] = {}
    for video_id, _kind, performer_id, payload in rows:
        payload = payload if isinstance(payload, dict) else json.loads(payload or "{}")
        name = payload.get("performer_name") or payload.get("candidate") or payload.get("normalized")
        if not name and performer_id:
            row = conn.execute("SELECT name FROM performer_catalog WHERE id = %s",
                               (str(performer_id),)).fetchone()
            name = row[0] if row else None
        if name:
            rejected.setdefault(str(video_id), set()).add(_flatten(name))
    return rejected


def lost_cast_report(conn, *, run_id: str | None = None, limit: int = 50) -> dict[str, Any]:
    """What the rebuild dropped, and whether each film is safe to recover."""
    clauses, params = [], []
    if run_id:
        clauses.append("b.run_id = %s")
        params.append(str(run_id))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        "SELECT b.run_id, b.video_id, b.old_performers, b.new_performers, v.performers,"
        "       v.title, b.created_at"
        " FROM telegram_performer_rebuild_backup b"
        " LEFT JOIN videos v ON v.id = b.video_id" + where +
        " ORDER BY b.created_at DESC, b.video_id",
        tuple(params) or None,
    ).fetchall()

    rejected = _rejected_names(conn, [str(row[1]) for row in rows])
    videos: dict[str, dict[str, Any]] = {}
    runs: set[str] = set()
    for row in rows:
        merge_run, video_id = str(row[0]), str(row[1])
        runs.add(merge_run)
        old, new, current = _names(row[2]), _names(row[3]), _names(row[4])
        old_keys, new_keys = {_flatten(name) for name in old}, {_flatten(name) for name in new}
        lost = [name for name in old if _flatten(name) not in new_keys]
        if not lost:
            continue
        blocked = rejected.get(video_id, set())
        restorable = [name for name in lost if _flatten(name) not in blocked]
        if row[4] is None:
            state = "video_gone"
        elif {_flatten(name) for name in current} == old_keys:
            state = "already_restored"
        elif {_flatten(name) for name in current} == new_keys:
            state = "restorable"
        else:
            state = "changed_since_rebuild"
        entry = videos.setdefault(video_id, {
            "video_id": video_id, "title": row[5], "runs": [], "lost_names": [],
            "current": current, "rebuilt_to": new, "state": state,
            "rejected_names": sorted(name for name in lost if _flatten(name) in blocked),
            "restorable_names": restorable,
        })
        entry["runs"].append(merge_run)
        entry["lost_names"].extend(name for name in lost
                                   if _flatten(name) not in {_flatten(item)
                                                             for item in entry["lost_names"]})
        # A film with several backup rows is only as safe as its least safe row.
        rank = {"video_gone": 3, "changed_since_rebuild": 2, "restorable": 1,
                "already_restored": 0}
        if rank[state] > rank[entry["state"]]:
            entry["state"] = state
            entry["restorable_names"] = restorable

    ordered = sorted(videos.values(), key=lambda item: (item["state"] != "restorable",
                                                        -len(item["lost_names"])))
    summary = {
        "runs": sorted(runs),
        "rows": len(rows),
        "videos_with_lost_cast": len(ordered),
        "lost_credits": sum(len(item["lost_names"]) for item in ordered),
        "states": {},
        "recoverable_videos": sum(1 for item in ordered if item["state"] == "restorable"),
        "recoverable_names": sum(len(item["restorable_names"]) for item in ordered
                                 if item["state"] == "restorable"),
        "blocked_by_rejection": sum(1 for item in ordered if item["rejected_names"]),
    }
    for item in ordered:
        summary["states"][item["state"]] = summary["states"].get(item["state"], 0) + 1
    return {"summary": summary, "videos": ordered[:max(1, min(int(limit), 500))],
            "truncated": len(ordered) > max(1, min(int(limit), 500))}


def _additions(current: list[str], candidates: list[str]) -> list[str]:
    """The names that are not on the film yet, in the order they were dropped."""
    present = {_flatten(name) for name in current}
    return [name for name in candidates if _flatten(name) not in present]


def _write_recovery(conn, item: dict[str, Any], additions: list[str], *,
                    force: bool, actor: str) -> bool:
    """Add the names to one film, unless somebody wrote to it since the report."""
    row = conn.execute("SELECT performers FROM videos WHERE id = %s FOR UPDATE",
                       (item["video_id"],)).fetchone()
    if row is None:
        return False
    now_names = _names(row[0])
    if not force and {_flatten(name) for name in now_names} not in (
            {_flatten(name) for name in item["current"]},
            {_flatten(name) for name in item["rebuilt_to"]}):
        return False
    merged = list(now_names) + _additions(now_names, additions)
    conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                 (json.dumps(merged, ensure_ascii=False), item["video_id"]))
    conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id,"
        " rule_version, decision, outcome, reason, changed, details, actor)"
        " VALUES (NULL, %s, 'cast', 'recovery.lost_cast', 1, 'review', 'applied',"
        "         %s, true, %s::jsonb, %s)",
        (item["video_id"], "cast restored from the rebuild backup",
         json.dumps({"added": additions, "before": now_names, "after": merged},
                    default=str), str(actor)[:120]),
    )
    return True


def _skip_reason(item: dict[str, Any], *, force: bool) -> str | None:
    """Why this film is not recovered now, or None when it is."""
    if not item["restorable_names"]:
        return "nothing_restorable"
    if item["state"] in ("video_gone", "already_restored"):
        return item["state"]
    if item["state"] == "changed_since_rebuild" and not force:
        return "changed_since_rebuild"
    return None


def restore_lost_cast(conn, *, run_id: str | None = None,
                      video_ids: Iterable[str] | None = None, dry_run: bool = True,
                      force: bool = False, limit: int = 500,
                      actor: str = "recovery") -> dict[str, Any]:
    """Add back only the names a rebuild dropped, where that cannot lose data.

    ``dry_run`` is the default and computes exactly what would be written. The
    write is additive: the film's current cast keeps its order and its names, and
    only the dropped ones are appended. A film edited after the rebuild is
    reported as a conflict and left alone unless ``force`` says otherwise; a name
    a person rejected for that film is never brought back.
    """
    report = lost_cast_report(conn, run_id=run_id, limit=10_000)
    wanted = {str(video_id) for video_id in video_ids} if video_ids else None
    result: dict[str, Any] = {"dry_run": bool(dry_run), "considered": 0, "restored": 0,
                              "names_added": 0, "skipped": [], "changes": [],
                              "truncated": False}
    budget = max(1, min(int(limit), 10_000))
    for item in report["videos"]:
        if wanted is not None and item["video_id"] not in wanted:
            continue
        reason = _skip_reason(item, force=force)
        if reason is not None:
            result["skipped"].append({"video_id": item["video_id"], "reason": reason,
                                      "current": item.get("current"),
                                      "rebuilt_to": item.get("rebuilt_to")})
            continue
        result["considered"] += 1
        if result["restored"] >= budget:
            result["truncated"] = True
            break
        additions = _additions(item["current"], item["restorable_names"])
        if not additions:
            continue
        result["changes"].append({"video_id": item["video_id"], "added": additions,
                                  "cast": list(item["current"]) + additions})
        result["restored"] += 1
        result["names_added"] += len(additions)
        if dry_run:
            continue
        written = _write_recovery(conn, item, additions, force=force, actor=actor)
        if not written:
            result["skipped"].append({"video_id": item["video_id"],
                                      "reason": "changed_while_running"})
            result["changes"].pop()
            result["restored"] -= 1
            result["names_added"] -= len(additions)
    if report["truncated"]:
        result["truncated"] = True
    return result
