#!/usr/bin/env python3
"""Reversible repair of historical scene-match dates: dry-run, apply, rollback.

Usage:
    python3 tools/repair_scene_match_dates.py                       # dry-run (default)
    python3 tools/repair_scene_match_dates.py --batch-size 5
    python3 tools/repair_scene_match_dates.py --mode apply \
        --plan-id <64-hex> --confirm <same-64-hex> --max-rows 5
    python3 tools/repair_scene_match_dates.py --mode rollback --plan-id <64-hex>

Stage 9D/9E found keepers that took a scene match pair over from a retired
duplicate without that match's ``scene_matched_at`` stamp (the historical
merge copied four of the five fields). ``tools/preview_scene_date_candidates.py``
classifies the candidates read-only and stays the classification contract; this
tool re-derives the same evidence, applies one confirmed small batch of
single-field writes (``videos.scene_matched_at`` NULL -> the donor-proven date,
never ``now()``) and can reverse a committed batch without overwriting later
edits. No schema change, no merge/schedule/9C-report logic is touched.

Modes
-----
dry-run: a forced, verified READ ONLY transaction with a statement timeout.
    Recalculates the preview classification from scratch and layers the write
    criteria on top. Prints disjoint counters, exclusion reasons, the proposed
    change count and a deterministic plan id - fingerprints and epochs only,
    never raw catalog data. The batch is the first ``--batch-size`` eligible
    candidates by id; the limit is never stretched to the candidate count.
apply: a separate explicit write mode. Requires ``--plan-id`` and ``--confirm``
    repeating that exact id, plus ``--max-rows`` equal to the dry-run batch
    size. In one short transaction it refuses when a queued/processing
    merge/undo/quarantine job exists, takes the same advisory locks the
    enqueue path uses (plus a repair lock), re-reads and re-validates the whole
    batch with its donors, then writes each row through a guarded conditional
    UPDATE requiring ``rowcount == 1``. Any plan change, conflict, limit
    breach, race or inconsistent rowcount invalidates the entire batch.
rollback: reverses one committed plan (``--plan-id``), all-or-nothing. It
    refuses an unconfirmed plan (crash between commit and journal), an
    already-rolled-back plan, a missing row, a changed scene group, a changed
    date, or a changed donor association; a guarded UPDATE restores NULL only
    while the applied date and the whole four-field guard still stand.

Audit: a private, append-only, fsync'd JSONL journal (default
``data/scene-date-repair.jsonl``, override with ``--journal`` or
``SCENE_DATE_REPAIR_JOURNAL``) separates ``plan`` entries (written before the
database commit) from ``commit`` entries (written only after the commit is
confirmed) and records ``rollback``/``rollback_rejected`` events. It stores no
full snapshots and no secrets. Known gap: a crash between the database commit
and the journal commit entry leaves the plan unconfirmed - the rows carry the
date but automatic rollback refuses and an operator must verify manually.

Exclusion criteria (a candidate is proposed only when all hold):
    E1  the recalculated preview classification is not ``resolvable``
    E2  at write time the row is gone or any of the five scene fields differs
        from the validated plan state (guarded UPDATE, whole-batch abort)
    E3  a donor decision is no longer ``active`` or its evidence changed
        (re-read inside the write transaction, whole-batch abort)
    E4  the proven date is not one positive, finite timestamp older than now
    E5  the newest matching donor's ``keeper_after`` lacks the date key or its
        value differs from the expected NULL (covered by classification)
    E6  matching donors carry two or more distinct dates (``ambiguous_dates``)
    E7  ``keeper_after.video.id`` does not directly name the candidate: a
        repointed donor chain is indirect evidence and is excluded
    E8  a snapshot or pair field has an unusable type (missing proof is never
        confirmation)
    E9  a queued/processing merge/undo job exists at write time (whole batch
        refused, nothing written). Row-count limits are not an E9 refusal: the
        batch is truncated to the first ``--batch-size``/``--max-rows``
        eligible candidates by id (the limit is never stretched to the
        candidate count, and candidates past the limit simply wait for a
        later confirmed plan)
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import psycopg  # noqa: E402 - the checkout is added to sys.path above

from tools import preview_scene_date_candidates as preview_contract  # noqa: E402
from tools.preview_scene_date_candidates import (  # noqa: E402
    _CANDIDATE_SQL,
    _chunks,
    _evaluate_donors,
    _fingerprint,
    _MATCH,
    _read_donor_claim,
    CHUNK,
    classify_candidate,
)

PREVIEW_SOURCE = Path(preview_contract.__file__).resolve()

TOOL_NAME = "repair_scene_match_dates"
DATE_FIELD = "scene_matched_at"
GUARD_FIELDS = ("scene_match_source", "scene_match_external_id",
                "scene_match_url", "scene_match_confidence")
DEFAULT_BATCH_SIZE = 10
MAX_BATCH_SIZE = 50
DEFAULT_JOURNAL = REPO_ROOT / "data" / "scene-date-repair.jsonl"
PLAN_ID_RE = re.compile(r"[0-9a-f]{64}")

# The merge/undo/quarantine worker actions whose jobs mutate the scene match.
MERGE_UNDO_ACTIONS = ("hide", "undo", "quarantine")
# The same advisory keys the enqueue path holds, so no new merge/undo/quarantine
# job can be committed while a write transaction is open. These serialize with
# producers; they are not assumed to stop anything else - the guarded
# conditional UPDATEs and whole-batch aborts are the actual protection.
ENQUEUE_LOCK_KEYS = ("enqueue_job:hide", "enqueue_job:undo", "enqueue_job:quarantine")
REPAIR_LOCK_KEY = "scene-date-repair"

_REPAIR_DONORS_SQL = """
SELECT keeper_id, loser_id, operation_id, snapshot, created_at
FROM video_duplicate_decisions
WHERE state = 'active' AND keeper_id = ANY(%s)
"""

# Defense-in-depth inside the apply transaction only: the shared row locks
# block direct writes to donor decisions that bypass the job advisory locks.
# The advisory locks above still serialize the job paths (E9 plus the same
# enqueue_job:hide/undo/quarantine keys the enqueue takes). dry-run must use
# the unlocked variant: FOR SHARE is illegal in a READ ONLY transaction.
_REPAIR_DONORS_SQL_FOR_SHARE = _REPAIR_DONORS_SQL.rstrip() + "\nFOR SHARE\n"

_ACTIVE_JOBS_SQL = """
SELECT count(*)
FROM video_duplicate_jobs
WHERE state IN ('queued', 'processing') AND action = ANY(%s)
"""

_ROW_SQL = """
SELECT scene_match_source, scene_match_external_id, scene_match_url,
       scene_match_confidence, scene_matched_at
FROM videos WHERE id=%s
"""

_DECISION_SQL = """
SELECT state, created_at, snapshot, operation_id
FROM video_duplicate_decisions
WHERE loser_id=%s AND keeper_id=%s
"""

_APPLY_SQL = """
UPDATE videos
SET scene_matched_at=to_timestamp(%s)
WHERE id=%s
  AND scene_matched_at IS NULL
  AND scene_match_source IS NOT DISTINCT FROM %s
  AND scene_match_external_id IS NOT DISTINCT FROM %s
  AND scene_match_url IS NOT DISTINCT FROM %s
  AND scene_match_confidence IS NOT DISTINCT FROM %s
"""

_ROLLBACK_SQL = """
UPDATE videos
SET scene_matched_at=NULL
WHERE id=%s
  AND scene_matched_at=to_timestamp(%s)
  AND scene_match_source IS NOT DISTINCT FROM %s
  AND scene_match_external_id IS NOT DISTINCT FROM %s
  AND scene_match_url IS NOT DISTINCT FROM %s
  AND scene_match_confidence IS NOT DISTINCT FROM %s
"""


class _Refusal(Exception):
    """One invalidating condition; the whole batch is dropped, nothing written."""

    def __init__(self, reason: str, detail: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_from_epoch(epoch) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


def _datetime_from_epoch(epoch) -> datetime:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc)


def _source_sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@functools.lru_cache(maxsize=1)
def _rules_sha() -> str:
    """Repair tool bytes plus the preview classification contract bytes.

    plan_id must change whenever either file changes: the preview tool owns
    _CANDIDATE_SQL and classify_candidate semantics, so hashing only this tool
    would let an edited contract silently reuse old plan ids.
    """
    combined = "\n".join([_source_sha(Path(__file__)), _source_sha(PREVIEW_SOURCE)])
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


def _valid_stamp(value, now_epoch: float) -> bool:
    """E4: one positive, finite timestamp, strictly older than now."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not math.isfinite(float(value)):
        return False
    return 0 < float(value) < float(now_epoch)


def _text_ok(value) -> bool:
    return value is None or isinstance(value, str)


def _number_ok(value) -> bool:
    return value is None or (not isinstance(value, bool) and isinstance(value, (int, float)))


def _donor_video_types_ok(video: dict) -> bool:
    for field in ("scene_match_source", "scene_match_external_id", "scene_match_url"):
        if not _text_ok(video.get(field)):
            return False
    return _number_ok(video.get("scene_match_confidence"))


def _newest_proof_is_direct(candidate: dict, matched_donors: list) -> bool:
    """E7: the newest matching donor's keeper_after must name the candidate.

    A repointed donor chain records a retired keeper in ``keeper_after``, so the
    no-later-edit proof would only be indirect; the first batch excludes it.
    """
    stamps = [created for created, _snapshot in matched_donors]
    newest = max(stamps)
    for created, snapshot in matched_donors:
        if created != newest:
            continue
        keeper_after = snapshot.get("keeper_after")
        video = keeper_after.get("video") if isinstance(keeper_after, dict) else None
        if not isinstance(video, dict) or video.get("id") != candidate["id"]:
            return False
    return True


def _build_evidence(candidate: dict, donor_rows: list) -> list:
    """The matching donor decisions, with the hashes the write re-verifies."""
    current_pair = (candidate["source"], candidate["ext_id"])
    evidence = []
    for loser, operation_id, snapshot_text, created in donor_rows:
        try:
            snapshot = json.loads(snapshot_text or "")
        except (TypeError, ValueError):
            continue  # classification already proved every snapshot parseable
        video = snapshot.get("video") if isinstance(snapshot, dict) else None
        if not isinstance(video, dict):
            continue
        verdict, stamp = _read_donor_claim(video, current_pair)
        if verdict != _MATCH:
            continue
        evidence.append({
            "loser_id": str(loser),
            "operation_id": str(operation_id),
            "created_at_epoch": int(created.timestamp()),
            "snapshot_sha256": hashlib.sha256((snapshot_text or "").encode()).hexdigest(),
            "stamp": stamp,
        })
    evidence.sort(key=lambda item: (item["loser_id"], item["created_at_epoch"]))
    return evidence


def evaluate_candidate(candidate: dict, donor_rows: list, *, now_epoch: float) -> dict:
    """One candidate -> one disposition: proposed with evidence, or one reason.

    ``donor_rows`` carries ``(loser_id, operation_id, snapshot_text,
    created_at)`` for every active decision listing this keeper. Reason
    priority (first match wins): E1 reclassification away from ``resolvable``,
    E7 indirect evidence through a repointed keeper chain, E4 invalid stamp,
    E8 unusable types. A missing proof is never read as confirmation.
    """
    classify_rows = [(loser, snapshot, created)
                     for loser, _op, snapshot, created in donor_rows]
    bucket = classify_candidate(candidate, classify_rows)
    if bucket != "resolvable":
        return {"status": "excluded", "reason": "E1:" + bucket}
    _incomplete, _conflicting, matched_donors, matched_dates = _evaluate_donors(
        candidate, classify_rows)
    if not _newest_proof_is_direct(candidate, matched_donors):
        return {"status": "excluded", "reason": "E7:indirect_evidence"}
    (applied_epoch,) = matched_dates
    if not _valid_stamp(applied_epoch, now_epoch):
        return {"status": "excluded", "reason": "E4:invalid_stamp"}
    for _created, snapshot in matched_donors:
        if not _donor_video_types_ok(snapshot.get("video") or {}):
            return {"status": "excluded", "reason": "E8:bad_evidence_types"}
    if not _text_ok(candidate["url"]) or not _number_ok(candidate["conf"]):
        return {"status": "excluded", "reason": "E8:bad_evidence_types"}
    return {
        "status": "proposed",
        "applied_epoch": applied_epoch,
        "guard": {field: candidate[key] for field, key in zip(
            GUARD_FIELDS,
            ("source", "ext_id", "url", "conf"))},
        "donors": _build_evidence(candidate, donor_rows),
    }


def _candidate_from_row(row) -> dict:
    return {"id": str(row[0]), "source": row[1], "ext_id": row[2],
            "url": row[3], "conf": row[4]}


def _plan_hash_row(row: dict) -> dict:
    return {
        "video_id": row["video_id"],
        "guard": row["guard"],
        "applied_epoch": row["applied_epoch"],
        "donors": sorted(
            ({"loser_id": d["loser_id"], "operation_id": d["operation_id"],
              "created_at_epoch": d["created_at_epoch"],
              "snapshot_sha256": d["snapshot_sha256"], "stamp": d["stamp"]}
             for d in row["donors"]),
            key=lambda d: (d["loser_id"], d["created_at_epoch"])),
    }


def _plan_id(rows: list, max_rows: int) -> str:
    """Deterministic id binding the exact set, five-field state and evidence."""
    core = {
        "max_rows": int(max_rows),
        "rules_sha256": _rules_sha(),
        "tool": TOOL_NAME,
        "rows": [_plan_hash_row(row)
                 for row in sorted(rows, key=lambda item: item["video_id"])],
    }
    canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_state(conn, *, now_epoch: float, max_rows: int,
                lock_donors: bool = False) -> dict:
    """Recalculate classification, exclusions and the selected batch.

    ``lock_donors`` re-reads the active donor decisions under FOR SHARE; it is
    only legal (and only wanted) inside the apply transaction.
    """
    donors_sql = _REPAIR_DONORS_SQL_FOR_SHARE if lock_donors else _REPAIR_DONORS_SQL
    candidates = [_candidate_from_row(row) for row in conn.execute(_CANDIDATE_SQL).fetchall()]
    donors: dict = {}
    ids = [candidate["id"] for candidate in candidates]
    for chunk in _chunks(ids, CHUNK):
        for row in conn.execute(donors_sql, (chunk,)).fetchall():
            donors.setdefault(str(row[0]), []).append((str(row[1]), row[2], row[3], row[4]))
    buckets: dict = {}
    exclusions: dict = {}
    eligible: list = []
    for candidate in sorted(candidates, key=lambda item: item["id"]):
        rows = donors.get(candidate["id"], [])
        bucket = classify_candidate(
            candidate, [(loser, snapshot, created) for loser, _op, snapshot, created in rows])
        buckets[bucket] = buckets.get(bucket, 0) + 1
        if bucket != "resolvable":
            reason = "E1:" + bucket
            exclusions[reason] = exclusions.get(reason, 0) + 1
            continue
        disposal = evaluate_candidate(candidate, rows, now_epoch=now_epoch)
        if disposal["status"] == "excluded":
            reason = disposal["reason"]
            exclusions[reason] = exclusions.get(reason, 0) + 1
            continue
        eligible.append(dict(video_id=candidate["id"], **disposal))
    selected = eligible[:max_rows]
    return {
        "candidates_total": len(candidates),
        "buckets": dict(sorted(buckets.items())),
        "buckets_disjoint": sum(buckets.values()) == len(candidates),
        "exclusions": dict(sorted(exclusions.items())),
        "eligible_total": len(eligible),
        "plan": {"plan_id": _plan_id(selected, max_rows), "rows": selected,
                 "max_rows": int(max_rows)},
    }


def _public_plan(plan: dict) -> dict:
    """The plan for stdout: fingerprints and epochs, never raw catalog data."""
    rows = []
    for row in plan["rows"]:
        rows.append({
            "video": _fingerprint(row["video_id"]),
            "applied_epoch": row["applied_epoch"],
            "applied_at_utc": _iso_from_epoch(row["applied_epoch"]),
            "donors": [
                {"donor": _fingerprint(d["loser_id"]),
                 "created_at_utc": _iso_from_epoch(d["created_at_epoch"]),
                 "stamp": d["stamp"]}
                for d in row["donors"]
            ],
        })
    return {"plan_id": plan["plan_id"], "max_rows": plan["max_rows"], "rows": rows}


def dry_run(database_url: str, *, batch_size: int, statement_timeout: int) -> dict:
    """READ ONLY recalculation; the transaction is read-only or the run fails."""
    with psycopg.connect(database_url, connect_timeout=10) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('statement_timeout', %s, true)",
                         (f"{statement_timeout}s",))
            confirmed = str(conn.execute("SHOW transaction_read_only").fetchone()[0]).lower()
            if confirmed != "on":
                raise RuntimeError(
                    "PostgreSQL did not confirm a read-only transaction; nothing was read.")
            state = _read_state(conn, now_epoch=time.time(), max_rows=batch_size)
            active_jobs = int(conn.execute(
                _ACTIVE_JOBS_SQL, (list(MERGE_UNDO_ACTIONS),)).fetchone()[0])
    resolvable = state["buckets"].get("resolvable", 0)
    e478 = sum(count for reason, count in state["exclusions"].items()
               if reason.split(":", 1)[0] in {"E4", "E7", "E8"})
    report = dict(state)
    report.update({
        "ok": True,
        "mode": "dry-run",
        "read_only_verified": True,
        "statement_timeout_seconds": statement_timeout,
        "batch_size": batch_size,
        "proposed_count": len(state["plan"]["rows"]),
        "active_merge_undo_jobs": active_jobs,
        "plan": _public_plan(state["plan"]),
        "totals_consistent": (
            state["candidates_total"] == sum(state["buckets"].values())
            and resolvable == state["eligible_total"] + e478
            and len(state["plan"]["rows"]) <= batch_size),
    })
    return report


class _Journal:
    """Private, append-only, fsync'd JSONL journal of repair operations."""

    def __init__(self, path) -> None:
        self.path = Path(path)

    def append(self, event: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            line = json.dumps(event, sort_keys=True, separators=(",", ":"),
                              default=str) + "\n"
            view = memoryview(line.encode("utf-8"))
            while view:
                view = view[os.write(descriptor, view):]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def read(self) -> list:
        if not self.path.exists():
            return []
        entries = []
        for lineno, line in enumerate(
                self.path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"journal line {lineno} is not valid JSON") from exc
            if not isinstance(entry, dict) or not entry.get("event"):
                raise ValueError(f"journal line {lineno} is not a journal event")
            entries.append(entry)
        return entries


def _plan_state(entries: list, plan_id: str) -> dict:
    """Journal state for one plan id: unknown / rolled_back / unconfirmed / committed.

    Orphan ``plan`` entries left by failed applies must not mask the state of
    a later confirmed cycle: the newest plan with a commit and no rollback of
    its own wins; failing that, any completed commit+rollback cycle is
    ``rolled_back``; only a plan that was never committed (and never rolled
    back) leaves the fail-safe ``unconfirmed_plan``.
    """
    plans = [e for e in entries
             if e.get("event") == "plan" and e.get("plan_id") == plan_id]
    commits = {e.get("plan_entry_id"): e for e in entries
               if e.get("event") == "commit" and e.get("plan_id") == plan_id}
    rollbacks = {e.get("plan_entry_id") for e in entries
                 if e.get("event") == "rollback" and e.get("plan_id") == plan_id}
    for plan in reversed(plans):
        entry_id = plan.get("entry_id")
        commit = commits.get(entry_id)
        if commit is not None and entry_id not in rollbacks:
            return {"state": "committed", "plan": plan, "commit": commit}
    if any(entry_id in commits for entry_id in rollbacks):
        return {"state": "rolled_back"}
    if plans:
        return {"state": "unconfirmed_plan", "plan": plans[-1]}
    return {"state": "unknown_plan"}


def _guard_params(row: dict) -> tuple:
    return tuple(row["guard"][field] for field in GUARD_FIELDS)


def _apply_rows(conn, rows: list) -> None:
    """Every write is a guarded conditional UPDATE; rowcount must be exactly 1."""
    for row in rows:
        cursor = conn.execute(_APPLY_SQL,
                              (row["applied_epoch"], row["video_id"], *_guard_params(row)))
        if cursor.rowcount != 1:
            raise _Refusal("rowcount_mismatch",
                           {"video": _fingerprint(row["video_id"]),
                            "rowcount": cursor.rowcount})


def _rollback_rows(conn, rows: list) -> None:
    for row in rows:
        cursor = conn.execute(_ROLLBACK_SQL,
                              (row["video_id"], row["applied_epoch"], *_guard_params(row)))
        if cursor.rowcount != 1:
            raise _Refusal("rowcount_mismatch",
                           {"video": _fingerprint(row["video_id"]),
                            "rowcount": cursor.rowcount})


def _check_donor_associations(conn, row: dict) -> None:
    """E3 at rollback time: every donor decision must stand exactly as planned."""
    for donor in row["donors"]:
        found = conn.execute(_DECISION_SQL,
                             (donor["loser_id"], row["video_id"])).fetchone()
        detail = {"video": _fingerprint(row["video_id"]),
                  "donor": _fingerprint(donor["loser_id"])}
        if found is None or found[0] != "active":
            raise _Refusal("association_changed",
                           dict(detail, reason="decision_missing_or_not_active"))
        if int(found[1].timestamp()) != int(donor["created_at_epoch"]):
            raise _Refusal("association_changed",
                           dict(detail, reason="decision_created_at_changed"))
        if str(found[3]) != donor["operation_id"]:
            raise _Refusal("association_changed",
                           dict(detail, reason="operation_changed"))
        snapshot_sha = hashlib.sha256((found[2] or "").encode("utf-8")).hexdigest()
        if snapshot_sha != donor["snapshot_sha256"]:
            raise _Refusal("association_changed",
                           dict(detail, reason="snapshot_changed"))


def _check_rollback_preconditions(conn, rows: list) -> None:
    for row in rows:
        live = conn.execute(_ROW_SQL, (row["video_id"],)).fetchone()
        if live is None:
            raise _Refusal("row_missing", {"video": _fingerprint(row["video_id"])})
        if tuple(live[:4]) != _guard_params(row):
            raise _Refusal("group_changed", {"video": _fingerprint(row["video_id"])})
        if live[4] != _datetime_from_epoch(row["applied_epoch"]):
            raise _Refusal("date_changed",
                           {"video": _fingerprint(row["video_id"]),
                            "expected_epoch": row["applied_epoch"]})
        _check_donor_associations(conn, row)


@contextmanager
def _write_session(database_url: str, *, statement_timeout: int):
    """One short write transaction: timeout, worker-compatible locks, job check."""
    with psycopg.connect(database_url, connect_timeout=10) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('statement_timeout', %s, true)",
                         (f"{statement_timeout}s",))
            for key in ENQUEUE_LOCK_KEYS:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (REPAIR_LOCK_KEY,))
            active = int(conn.execute(
                _ACTIVE_JOBS_SQL, (list(MERGE_UNDO_ACTIONS),)).fetchone()[0])
            if active:
                raise _Refusal("E9:active_merge_undo_jobs", {"active_jobs": active})
            yield conn


def _journal_rows(plan: dict) -> list:
    """The plan rows a journal entry must carry, structurally validated."""
    rows = plan.get("rows")
    if not isinstance(rows, list):
        raise ValueError("plan entry has no rows list")
    for row in rows:
        if (not isinstance(row, dict)
                or not isinstance(row.get("video_id"), str)
                or not isinstance(row.get("guard"), dict)
                or "applied_epoch" not in row
                or not isinstance(row.get("donors"), list)):
            raise ValueError("plan entry rows are incomplete")
        for donor in row["donors"]:
            if (not isinstance(donor, dict)
                    or not isinstance(donor.get("loser_id"), str)
                    or not isinstance(donor.get("operation_id"), str)
                    or isinstance(donor.get("created_at_epoch"), bool)
                    or not isinstance(donor.get("created_at_epoch"), int)
                    or not isinstance(donor.get("snapshot_sha256"), str)
                    or "stamp" not in donor):
                raise ValueError("plan entry donors are incomplete")
    return rows


def apply(database_url: str, *, plan_id: str, confirm: str, max_rows: int,
          statement_timeout: int, journal_path) -> dict:
    """Write one confirmed plan batch, or invalidate the whole batch."""
    base = {"ok": False, "mode": "apply", "plan_id": str(plan_id or "")}
    if not PLAN_ID_RE.fullmatch(str(plan_id or "")):
        return dict(base, reason="invalid_plan_id")
    if confirm != plan_id:
        return dict(base, reason="confirmation_mismatch",
                    detail="--confirm must repeat the exact plan id from the dry-run")
    journal = _Journal(journal_path)
    try:
        history = _plan_state(journal.read(), plan_id)
    except ValueError as exc:
        return dict(base, reason="journal_corrupt", detail=str(exc))
    if history["state"] == "committed":
        return dict(base, reason="already_applied")
    plan_entry_id = None
    try:
        with _write_session(database_url, statement_timeout=statement_timeout) as conn:
            state = _read_state(conn, now_epoch=time.time(), max_rows=max_rows,
                                lock_donors=True)
            if state["plan"]["plan_id"] != plan_id:
                raise _Refusal("plan_mismatch", {
                    "eligible_total": state["eligible_total"],
                    "recomputed_plan_id": state["plan"]["plan_id"]})
            rows = state["plan"]["rows"]
            if not rows:
                raise _Refusal("empty_plan", {"eligible_total": state["eligible_total"]})
            plan_entry_id = uuid.uuid4().hex
            try:
                journal.append({"event": "plan", "entry_id": plan_entry_id,
                                "plan_id": plan_id, "created_at_utc": _utcnow_iso(),
                                "max_rows": int(max_rows), "rules_sha256": _rules_sha(),
                                "rows": rows})
            except OSError as exc:
                # The journal plan record must exist before the database commit;
                # without it the transaction is dropped and nothing was written.
                raise _Refusal("journal_plan_record_failed", {"detail": str(exc)})
            _apply_rows(conn, rows)
            applied = len(rows)
        try:
            journal.append({"event": "commit", "entry_id": uuid.uuid4().hex,
                            "plan_entry_id": plan_entry_id, "plan_id": plan_id,
                            "applied_at_utc": _utcnow_iso(),
                            "rows_applied": applied})
        except OSError as exc:
            return dict(base, reason="journal_commit_record_failed",
                        detail=(f"the database committed {applied} row(s) but the "
                                f"journal commit entry is missing, so the plan stays "
                                f"unconfirmed: {exc}"),
                        unconfirmed_plan_entry=plan_entry_id, applied_rows=applied)
    except _Refusal as exc:
        return dict(base, reason=exc.reason, detail=exc.detail,
                    unconfirmed_plan_entry=plan_entry_id, applied_rows=0)
    return {"ok": True, "mode": "apply", "plan_id": plan_id,
            "applied_rows": applied, "commit_recorded": True,
            "journal": str(journal_path)}


def rollback(database_url: str, *, plan_id: str, statement_timeout: int,
             journal_path) -> dict:
    """Reverse one committed plan, all-or-nothing, never overwriting later edits."""
    base = {"ok": False, "mode": "rollback", "plan_id": str(plan_id or "")}
    if not PLAN_ID_RE.fullmatch(str(plan_id or "")):
        return dict(base, reason="invalid_plan_id")
    journal = _Journal(journal_path)
    try:
        history = _plan_state(journal.read(), plan_id)
    except ValueError as exc:
        return dict(base, reason="journal_corrupt", detail=str(exc))
    if history["state"] != "committed":
        detail = {"state": history["state"]}
        if history["state"] == "unconfirmed_plan":
            detail["gap"] = ("the database commit is not confirmed by the journal; "
                             "automatic rollback refuses - verify the rows manually")
        return dict(base, reason=history["state"], detail=detail)
    plan = history["plan"]
    try:
        rows = _journal_rows(plan)
    except ValueError as exc:
        return dict(base, reason="journal_corrupt", detail=str(exc))
    if not rows:
        return dict(base, reason="empty_plan", detail={"plan_entry_id": plan.get("entry_id")})
    try:
        with _write_session(database_url, statement_timeout=statement_timeout) as conn:
            _check_rollback_preconditions(conn, rows)
            _rollback_rows(conn, rows)
        try:
            journal.append({"event": "rollback", "entry_id": uuid.uuid4().hex,
                            "plan_entry_id": plan["entry_id"], "plan_id": plan_id,
                            "rolled_back_at_utc": _utcnow_iso(), "rows": len(rows)})
        except OSError as exc:
            return dict(base, reason="journal_rollback_record_failed",
                        detail=(f"the database rolled the batch back but the journal "
                                f"rollback entry is missing: {exc}"),
                        rows_rolled_back=len(rows))
    except _Refusal as exc:
        try:
            journal.append({"event": "rollback_rejected",
                            "entry_id": uuid.uuid4().hex,
                            "plan_entry_id": plan.get("entry_id"),
                            "plan_id": plan_id, "at_utc": _utcnow_iso(),
                            "reason": exc.reason, "detail": exc.detail})
        except OSError:
            pass
        return dict(base, reason=exc.reason, detail=exc.detail, rows_rolled_back=0)
    return {"ok": True, "mode": "rollback", "plan_id": plan_id,
            "rows_rolled_back": len(rows), "journal": str(journal_path)}


def _database_url() -> str:
    return (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
            or "dbname=adulthub").strip()


def _journal_path(override: str) -> str:
    return (override or os.environ.get("SCENE_DATE_REPAIR_JOURNAL")
            or str(DEFAULT_JOURNAL))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--mode", choices=("dry-run", "apply", "rollback"),
                        default="dry-run")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"dry-run: max proposed rows (1-{MAX_BATCH_SIZE})")
    parser.add_argument("--max-rows", type=int, default=DEFAULT_BATCH_SIZE,
                        help="apply: must equal the dry-run batch size "
                             f"(1-{MAX_BATCH_SIZE})")
    parser.add_argument("--plan-id", default="",
                        help="apply/rollback: the deterministic plan id from the dry-run")
    parser.add_argument("--confirm", default="",
                        help="apply: must repeat the exact plan id")
    parser.add_argument("--journal", default="",
                        help="private operation journal "
                             "(default: data/scene-date-repair.jsonl)")
    parser.add_argument("--statement-timeout", type=int, default=30,
                        help="seconds allowed per statement (1-300)")
    args = parser.parse_args(argv)
    database_url = _database_url()
    journal_path = _journal_path(args.journal)
    batch_size = max(1, min(int(args.batch_size), MAX_BATCH_SIZE))
    max_rows = max(1, min(int(args.max_rows), MAX_BATCH_SIZE))
    statement_timeout = max(1, min(int(args.statement_timeout), 300))
    try:
        if args.mode == "dry-run":
            report = dry_run(database_url, batch_size=batch_size,
                             statement_timeout=statement_timeout)
            code = 0
        elif args.mode == "apply":
            report = apply(database_url, plan_id=args.plan_id, confirm=args.confirm,
                           max_rows=max_rows, statement_timeout=statement_timeout,
                           journal_path=journal_path)
            code = 0 if report.get("ok") else 2
        else:
            report = rollback(database_url, plan_id=args.plan_id,
                              statement_timeout=statement_timeout,
                              journal_path=journal_path)
            code = 0 if report.get("ok") else 2
    except psycopg.Error as exc:
        # psycopg error text can carry connection details (host, user, even
        # passwords); only the exception type is safe to surface. The batch
        # never partially applied: every write runs in one rolled-back
        # transaction, so a database failure is a clean refusal.
        report = {"ok": False, "mode": args.mode, "reason": "database_error",
                  "error": f"the database operation failed ({type(exc).__name__})"}
        code = 3
    print(json.dumps(report, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
