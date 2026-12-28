"""Cast credits a provider stated for the exact scene this film is.

A confirmed fingerprint scene match is not an inference about a film: the provider
publishes the scene id, the people in it, and its own id for each of them. That
statement is what ``videos.performer_resolution`` keeps
(``sync/scene_scraper_apply.py``), and this module is the only reader that turns it
into cast claims:

* the film must still carry the scene id the credit was read from, and the
  resolution must say ``status=resolved`` with ``source=fingerprint_scene`` - the
  same two facts the released face-cast gate requires. A text or title match is a
  different claim and stays with a person;
* a credit counts only when the provider's own performer id names exactly one
  active catalogue row. A credit that carries no id, or an id the catalogue does
  not know, is a name and names nobody, so it is left alone;
* the provider's name for that id must be the catalogue's spelling of that person.
  Two different spellings of the same id is a contradiction, not a match;
* nothing here adds, merges, renames or removes a person, and nothing here writes a
  cast. Claims are filed through :func:`common.proposals.upsert_proposal` and the
  automation engine writes them through its own approved-cast writer, which only
  ever appends and journals ``cast_before``/``cast_after`` so
  :func:`common.automation.revert_decision` can take the entry back.

The rule switch (``auto_apply.confirmed_scene_credit``) is off by default, and this
module reads that switch before queueing anything: a disabled rule queues nothing,
so the operator's off really means off.
"""

from __future__ import annotations

import json
from typing import Any

from common import db
from common.cast_merge import SCENE_CAST_EVIDENCE_KEY, cast_names, flatten_name

RULE_ID = "auto_apply.confirmed_scene_credit"
SOURCE = "scene_credit"
#: The providers whose scene payload reports its own performer ids, which is what
#: makes a credit an identity instead of a name. Same set the writer uses.
CREDIT_PROVIDERS = frozenset({"stashdb", "theporndb", "fansdb"})
#: Only a fingerprint match proves it is this exact scene.
PROVEN_SCENE_SOURCE = "fingerprint_scene"
DEFAULT_LIMIT = 200
MAX_LIMIT = 2000


def _json(value: Any, fallback: Any = None) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (str, bytes)) and str(value).strip():
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return fallback
    return fallback


def _provider_key(source: Any) -> str:
    """``stashdb:phash`` -> ``stashdb``, for a provider that states cast ids."""
    text = str(source or "").strip().casefold()
    if not text:
        return ""
    provider = text.split(":", 1)[0].strip()
    return provider if provider in CREDIT_PROVIDERS else ""


def rule_enabled(conn) -> bool:
    """The operator's switch for this rule; no row yet means not switched on."""
    try:
        row = conn.execute("SELECT enabled FROM automation_rules WHERE rule_id = %s",
                           (RULE_ID,)).fetchone()
    except Exception:
        return False
    return bool(row[0]) if row is not None else False


def enable_rule(conn, enabled: bool = True) -> dict[str, Any]:
    """Switch this rule through the registry, so the audit trail has one actor."""
    from common.automation import set_rule_enabled

    return set_rule_enabled(conn, RULE_ID, bool(enabled))


def credited_positions(movie: dict[str, Any]) -> list[dict[str, Any]]:
    """The positions of one film's scene credit that carry a provider performer id.

    Returns ``[]`` for anything that is not a self-consistent statement about the
    scene this film is linked to: the recorded scene id, the recording provider and
    the film's own link must all agree, and the id must be the provider's own.
    """
    provider = _provider_key(movie.get("scene_match_source"))
    scene_id = str(movie.get("scene_match_external_id") or "").strip()
    resolution = _json(movie.get("performer_resolution"), {})
    if not provider or not scene_id or not isinstance(resolution, dict):
        return []
    if (resolution.get("status") != "resolved"
            or resolution.get("source") != PROVEN_SCENE_SOURCE
            or _provider_key(resolution.get("method")) != provider
            or str(resolution.get("external_id") or "").strip() != scene_id):
        return []
    names = resolution.get(SCENE_CAST_EVIDENCE_KEY)
    refs = resolution.get("external_ids")
    if not isinstance(names, list) or not isinstance(refs, list) or len(refs) != len(names):
        return []
    internal = resolution.get("performer_ids")
    internal = internal if isinstance(internal, list) and len(internal) == len(names) else []

    positions: list[dict[str, Any]] = []
    for index, (raw_name, raw_ref) in enumerate(zip(names, refs)):
        name = str(raw_name or "").strip()
        credit_provider, _, source_id = str(raw_ref or "").strip().partition(":")
        credit_provider = credit_provider.strip().casefold()
        source_id = source_id.strip()
        if not name or credit_provider != provider or not source_id:
            continue
        bound = str(internal[index] or "") if internal else ""
        positions.append({"position": index, "name": name, "provider": credit_provider,
                          "source_id": source_id, "bound_performer_id": bound})
    return positions


def provider_identity(conn, provider: str, source_id: str) -> str:
    """The id of the one active catalogue row the provider's reference names.

    Resolved through ``(source, source_id)`` - the columns the provider wrote - and
    empty for zero or several rows, because guessing which of two people a provider
    id means is exactly the ambiguity this path must never write.
    """
    if not provider or not source_id:
        return ""
    rows = conn.execute(
        "SELECT id FROM performer_catalog WHERE active = TRUE AND source = %s"
        " AND source_id = %s LIMIT 2", (provider, source_id)).fetchall()
    return str(rows[0][0]) if len(rows) == 1 else ""


def catalog_name(conn, performer_id: str) -> str:
    """Today's catalogue spelling of an active person, or ``""``."""
    row = conn.execute("SELECT name FROM performer_catalog WHERE id = %s AND active = TRUE",
                       (str(performer_id),)).fetchone()
    return str(row[0] or "").strip() if row is not None else ""


def confirmed_credits(conn, movie: dict[str, Any]) -> list[dict[str, Any]]:
    """The film's scene credits that name exactly one known, active catalogue person.

    Each entry is ``{position, credited_name, performer_name, performer_id, provider,
    source_id}`` with ``performer_name`` the catalogue's own spelling of the person
    the provider id resolves to. Contradictory spellings, unknown ids and ambiguous
    ids are dropped, so a caller can only ever see a credit it may append.
    """
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in credited_positions(movie):
        performer_id = provider_identity(conn, entry["provider"], entry["source_id"])
        if not performer_id or performer_id in seen_ids:
            continue
        if entry["bound_performer_id"] and entry["bound_performer_id"] != performer_id:
            continue
        name = catalog_name(conn, performer_id)
        if not name or flatten_name(name) != flatten_name(entry["name"]):
            continue
        seen_ids.add(performer_id)
        out.append({**entry, "performer_id": performer_id, "performer_name": name})
    return out


def _missing_from_cast(movie: dict[str, Any], credits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    present = {flatten_name(name) for name in cast_names(movie.get("performers"))}
    return [entry for entry in credits if flatten_name(entry["performer_name"]) not in present]


def _has_cast_override(conn, video_id: str) -> bool:
    """Whether a person set this film's cast by hand - then the catalog is theirs."""
    from common.automation import _manual_override_fields

    return "performers" in _manual_override_fields(conn, video_id)


_COLUMNS = ("id", "performers", "scene_match_source", "scene_match_external_id",
            "performer_resolution")

#: Where the sweep parks itself between passes, in the key/value table the automation
#: switch already uses. Newest-first cannot be a paging key: the films a pass looked at
#: are not the films with the greatest ids, so the next pass re-reads some of them and
#: never reaches the rest.
CURSOR_KEY = "scene_credit_scan_after"


def _candidate_rows(conn, cursor: str, batch: int) -> list[Any]:
    sql = ("SELECT id, performers, scene_match_source, scene_match_external_id,"
           " performer_resolution FROM videos"
           " WHERE scene_match_source IS NOT NULL AND scene_match_external_id IS NOT NULL"
           "   AND performer_resolution ? %s"
           "   AND coalesce(performer_resolution->>'status', '') = 'resolved'"
           "   AND coalesce(performer_resolution->>'source', '') = %s")
    params: list[Any] = [SCENE_CAST_EVIDENCE_KEY, PROVEN_SCENE_SOURCE]
    if cursor:
        sql += " AND id > %s"
        params.append(cursor)
    sql += " ORDER BY id ASC LIMIT %s"
    params.append(batch)
    return conn.execute(sql, tuple(params)).fetchall()


def stored_cursor(conn) -> str:
    """Where the last pass stopped; unreadable or absent means start at the beginning."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = %s", (CURSOR_KEY,)).fetchone()
    except Exception:
        return ""
    return str(row[0] or "") if row is not None else ""


def _store_cursor(conn, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s)"
                 " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (CURSOR_KEY, str(value or "")))


def _foreign_claim_blocks(conn, movie: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Whether filing this credit would reopen a row another source owns.

    A policy archive of a *foreign* claim - a cast question some other source filed and
    the triage closed - is reopened to ``pending`` by the shared upsert. That is a status
    change outside this rule, so the credit is left unfiled instead. A closed claim this
    source filed itself is still reopened: that is the rule's own queue.
    """
    from common.proposals import POLICY_ACTOR_PREFIX

    row = conn.execute(
        "SELECT 1 FROM video_proposals WHERE kind = 'cast'"
        " AND video_id IS NOT DISTINCT FROM %s AND performer_id IS NOT DISTINCT FROM %s"
        "   AND status = 'skipped' AND decided_by LIKE %s AND source <> %s"
        " LIMIT 1",
        (str(movie["id"]), entry["performer_id"], POLICY_ACTOR_PREFIX + "%",
         SOURCE)).fetchone()
    return row is not None


def _file_claim(conn, movie: dict[str, Any], entry: dict[str, Any], *,
                actor: str) -> str:
    """Queue one deterministic credit; returns how the queue took it.

    The pass is not the only writer of this queue: a manual ``--apply`` can overlap
    the nightly loop, and the pending-claim index is unique, so the later filer is
    blocked and then refused instead of duplicating the row. That refusal is the
    ordinary case, not a failure - the committed row is the very same claim - so the
    write happens behind a savepoint and retries once, which refreshes the row a
    racing pass had just filed. A second refusal still raises: two live rows for one
    claim is a contradiction the pass must not walk over.
    """
    from common.proposals import upsert_proposal

    arguments = {
        "kind": "cast", "source": SOURCE, "video_id": str(movie["id"]),
        "performer_id": entry["performer_id"],
        "payload": {"performer_name": entry["performer_name"]},
        "evidence": {
            "scene_match_source": str(movie.get("scene_match_source") or ""),
            "scene_match_external_id": str(movie.get("scene_match_external_id") or ""),
            "scene_credit_provider": entry["provider"],
            "scene_credit_source_id": entry["source_id"],
            "scene_credit_position": entry["position"],
            "credited_name": entry["name"]},
        "confidence": 1.0, "source_ref": f"{entry['provider']}:{entry['source_id']}",
        "claim": {"performer_name": entry["performer_name"]}, "actor": actor}
    conn.execute("SAVEPOINT scene_credit_claim")
    try:
        try:
            result = upsert_proposal(conn, **arguments)
        except db.IntegrityError:
            conn.execute("ROLLBACK TO SAVEPOINT scene_credit_claim")
            result = upsert_proposal(conn, **arguments)
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT scene_credit_claim")
        raise
    finally:
        conn.execute("RELEASE SAVEPOINT scene_credit_claim")
    if result.get("suppressed"):
        return "suppressed"
    return "queued" if result.get("created") else "refreshed"


def _appendable_credits(conn, movie: dict[str, Any]) -> list[dict[str, Any]]:
    """The credits this film still lacks; a cast a person set by hand lacks nothing."""
    if _has_cast_override(conn, str(movie["id"])):
        return []
    return _missing_from_cast(movie, confirmed_credits(conn, movie))


def _file_page(conn, rows: list[Any], *, dry_run: bool, actor: str, cap: int | None,
               report: dict[str, Any]) -> tuple[str, bool]:
    """File one page of claims; returns the last film looked at and whether capped.

    A film whose credits would overshoot the cap is left whole for the next pass: the
    cursor parks before it, so bounding a batch never strands part of a scene credit.
    """
    examined = ""
    handled = 0
    for raw in rows:
        movie = dict(zip(_COLUMNS, raw))
        missing = _appendable_credits(conn, movie)
        if cap is not None and handled + len(missing) > cap:
            return examined, True
        report["scanned"] += 1
        examined = str(movie["id"])
        if not missing:
            continue
        report["films"] += 1
        report["credits"] += len(missing)
        for entry in missing:
            if _foreign_claim_blocks(conn, movie, entry):
                report["foreign_left_alone"] += 1
                handled += 1
                continue
            if dry_run:
                report["would_queue"] += 1
            else:
                report[_file_claim(conn, movie, entry, actor=actor)] += 1
            handled += 1
    return examined, False


def queue_confirmed_credits(conn, *, dry_run: bool = True, limit: int = DEFAULT_LIMIT,
                            after_id: str | None = None, actor: str = "automation",
                            max_claims: int | None = None,
                            respect_switch: bool = True) -> dict[str, Any]:
    """File the deterministic scene credits the cast does not hold yet.

    Bounded, resumable, idempotent. The scan is a keyset page over ``videos.id`` and
    its resume position is kept in :data:`CURSOR_KEY`, so a periodic caller with a
    small ``limit`` walks the whole catalogue instead of rereading the same films: a
    pass that reaches the end of a sweep parks the cursor at the start again, and
    ``next_after``/``capped`` say where the page ended. ``max_claims`` bounds how much
    one pass may file rather than how much it may look at, which is what keeps a first
    batch small while the scan still covers the catalogue.

    One claim per (film, person) through the shared queue, so a rerun refreshes the
    live row instead of stacking a second question, and a claim a person rejected stays
    suppressed rather than being re-filed. The pass writes no cast - the engine's
    ``auto_apply`` decision does, with its journal entry - and refuses films a person
    edited by hand. ``dry_run`` reports the claims without filing any of them and
    without moving the stored cursor, and a credit whose only queue row is another
    source's closed claim is counted in ``foreign_left_alone`` rather than reopened:
    this pass moves no row it does not own.
    """
    from common import catalog_automation_control

    report: dict[str, Any] = {"dry_run": bool(dry_run), "rule_id": RULE_ID,
                              "rule_enabled": rule_enabled(conn), "scanned": 0,
                              "films": 0, "credits": 0, "queued": 0, "refreshed": 0,
                              "suppressed": 0, "would_queue": 0,
                              "foreign_left_alone": 0, "skipped": "",
                              "next_after": "", "has_more": False, "capped": False,
                              "resumed_after": "", "cursor": ""}
    if respect_switch and not report["rule_enabled"]:
        report["skipped"] = "rule_disabled"
        return report
    if catalog_automation_control.stop_blocks(conn)[0]:
        report["skipped"] = "automation_stopped"
        return report

    batch = max(1, min(int(limit), MAX_LIMIT))
    cap = None if max_claims is None else max(0, int(max_claims))
    cursor = str(after_id or "") or stored_cursor(conn)
    report["resumed_after"] = cursor
    rows = _candidate_rows(conn, cursor, batch)
    report["has_more"] = len(rows) >= batch
    report["next_after"] = str(rows[-1][0]) if rows else ""

    examined, capped = _file_page(conn, rows, dry_run=bool(dry_run), actor=actor,
                                  cap=cap, report=report)
    report["capped"] = capped
    if capped:
        report["cursor"] = examined or cursor
    elif report["has_more"]:
        report["cursor"] = report["next_after"]
    else:
        report["cursor"] = ""
    if not dry_run:
        _store_cursor(conn, report["cursor"])
    return report


def _citation(record: dict[str, Any]) -> dict[str, str] | None:
    """What a claim says it came from, or ``None`` when it says nothing usable.

    Only the claims this path files: a row from another source can carry the same
    evidence keys after a copy or a merge, and a lookalike match is not a credit the
    provider published, so it stays a person's decision whatever its payload says.
    """
    if str(record.get("source") or "") != SOURCE:
        return None
    evidence = record.get("evidence") or {}
    payload = record.get("payload") or {}
    cited = {
        "claimed": str(payload.get("performer_name")
                       or evidence.get("credited_name") or "").strip(),
        "provider": str(evidence.get("scene_credit_provider") or "").strip().casefold(),
        "source_id": str(evidence.get("scene_credit_source_id") or "").strip(),
        # The claim cites the scene it came from, and the film must still be that scene.
        "scene": str(evidence.get("scene_match_external_id") or "").strip(),
        "scene_source": str(evidence.get("scene_match_source") or "").strip()}
    return cited if all(cited.values()) else None


def credit_claim_is_deterministic(conn, record: dict[str, Any],
                                  performer_name: str) -> dict[str, Any] | None:
    """Whether one cast claim is a stated credit of the scene this film is linked to.

    The engine asks this before it would write a person onto a film on its own
    authority. ``None`` abstains, which leaves the claim where it always was: a
    person's decision. The film is re-read, so a sync that relinked it to another
    scene - or a credit that no longer resolves to one known person - stops the
    write instead of endorsing it.
    """
    cited = _citation(record)
    if cited is None or flatten_name(cited["claimed"]) != flatten_name(performer_name):
        return None
    provider, source_id = cited["provider"], cited["source_id"]
    cited_scene, cited_source = cited["scene"], cited["scene_source"]
    row = conn.execute(
        "SELECT id, scene_match_source, scene_match_external_id, performer_resolution"
        " FROM videos WHERE id = %s", (str(record.get("video_id") or ""),)).fetchone()
    if row is None:
        return None
    movie = {"id": row[0], "scene_match_source": row[1], "scene_match_external_id": row[2],
             "performer_resolution": row[3]}
    if (str(movie["scene_match_external_id"] or "").strip() != cited_scene
            or str(movie["scene_match_source"] or "").strip() != cited_source):
        return None
    for entry in confirmed_credits(conn, movie):
        if entry["provider"] != provider or entry["source_id"] != source_id:
            continue
        if flatten_name(entry["performer_name"]) != flatten_name(performer_name):
            continue
        if record.get("performer_id") and str(record["performer_id"]) != entry["performer_id"]:
            continue
        return {"provider": provider, "source_id": source_id, "position": entry["position"],
                "performer_id": entry["performer_id"], "performer_name": entry["performer_name"],
                "scene_match_source": cited_source, "scene_match_external_id": cited_scene}
    return None
