#!/usr/bin/env python3
"""Preview historical candidates for a missing scene-match date - read-only.

Usage:
    python3 tools/preview_scene_date_candidates.py
    python3 tools/preview_scene_date_candidates.py --limit 50 --statement-timeout 30

Stage 9D found keepers whose scene match came from a retired duplicate without
its ``scene_matched_at`` stamp: the merge copied four of the five match fields.
The merge and undo code are fixed for future operations, and the historical
rows are deliberately not repaired here. This tool only previews which keepers
the donor snapshots prove well enough that a later, separate decision could
date the match.

The session runs inside a forced, verified READ ONLY transaction with a
statement timeout. There is no apply mode, nothing writes, no UPDATE is
generated, and the report carries bucket counts plus sha256 fingerprints of
video ids - never titles, urls, names, raw ids or secrets.

Candidate: a live video without a date but with a non-empty source and
external id. Every active donor decision is inspected before qualification,
and each candidate lands in exactly one bucket (in priority order):

  no_active_donor      the keeper has no active donor decision at all
  incomplete_evidence  unparseable snapshot, partial pair, missing date key,
                       or the newest matching donor lacks a complete, well
                       typed keeper_after.video group for the live row
  conflicting_donor    some donor snapshot carries a different scene pair
  no_matching_donor    active donors exist, none carries this scene pair
  protected_later_edit the keeper differs from the newest donor's keeper_after group
  ambiguous_dates      matching donors carry two or more distinct dates
  resolvable           one distinct donor date and the newest matching donors
                       prove a complete keeper_after group equal to the live row
  donor_without_date   every matching donor recorded an explicit NULL date

A missing proof is never read as confirmation: only complete, consistent
keeper_after groups from every newest (equal-timestamp) matching donor can
produce resolvable, and ties must not depend on row order. Older snapshots
are not a fallback for an incomplete newest one.

9D counted 196 candidates, 182 potential recoveries and 14 conflicting
donors on the production database; those are historical reference points,
not an expectation encoded here. The additional checks above may qualify
fewer keepers, and the tool must be run on an isolated test database first.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import psycopg  # noqa: E402 - the checkout is added to sys.path above

MATCH_GROUP_FIELDS = ("scene_match_source", "scene_match_external_id",
                      "scene_match_url", "scene_match_confidence", "scene_matched_at")
DATE_FIELD = "scene_matched_at"
PAIR_FIELDS = ("scene_match_source", "scene_match_external_id")
CHUNK = 200

_CANDIDATE_SQL = """
SELECT id, scene_match_source, scene_match_external_id, scene_match_url, scene_match_confidence
FROM videos
WHERE scene_matched_at IS NULL
  AND coalesce(btrim(scene_match_source), '') <> ''
  AND coalesce(btrim(scene_match_external_id), '') <> ''
ORDER BY id
"""

_DONORS_SQL = """
SELECT keeper_id, loser_id, snapshot, created_at
FROM video_duplicate_decisions
WHERE state = 'active' AND keeper_id = ANY(%s)
"""

_MATRIX_SQL = """
SELECT (scene_matched_at IS NOT NULL),
       coalesce(btrim(scene_match_source), '') <> '',
       coalesce(btrim(scene_match_external_id), '') <> '',
       count(*)
FROM videos
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3
"""


def _fingerprint(video_id: str) -> str:
    return hashlib.sha256(str(video_id).encode()).hexdigest()[:12]


def _snapshot_video(snapshot):
    if not isinstance(snapshot, dict):
        return None, True
    video = snapshot.get('video')
    if not isinstance(video, dict):
        return None, True
    return video, False


_AFTER_COMPLETE = 'complete'
_AFTER_INCOMPLETE = 'incomplete'
_AFTER_PROTECTED = 'protected'

_TEXT_GROUP_FIELDS = ("scene_match_source", "scene_match_external_id", "scene_match_url")


def _valid_group_values(video: dict) -> bool:
    """Every group value is either explicit NULL or a scalar of the right shape.

    A missing key is decided by the caller; an explicit NULL is allowed for any
    field, but a text field carrying a number (or a stamp carrying a string or a
    bool) cannot support any conclusion.
    """
    for field in _TEXT_GROUP_FIELDS:
        if video[field] is not None and not isinstance(video[field], str):
            return False
    for field in ("scene_match_confidence", DATE_FIELD):
        value = video[field]
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
    return True


def _keeper_after_state(candidate: dict, matched_donors: list) -> str:
    """Fold the newest matching donors' keeper_after.video into one verdict.

    The donors created at the newest timestamp are the last record of the keeper
    row after the merges; older snapshots are not a fallback for a missing newest
    proof. Every newest donor must carry a dict keeper_after.video holding all
    five MATCH_GROUP_FIELDS keys with usable types (explicit NULL allowed); any
    gap means incomplete evidence, any difference from the live row means the
    group was edited later. Ties inspect every donor, so the verdict cannot
    depend on row order.
    """
    stamps = [created for created, _snapshot in matched_donors]
    if any(not isinstance(stamp, datetime) for stamp in stamps):
        return _AFTER_INCOMPLETE
    newest = max(stamps)
    current = {
        'scene_match_source': candidate['source'],
        'scene_match_external_id': candidate['ext_id'],
        'scene_match_url': candidate['url'],
        'scene_match_confidence': candidate['conf'],
        DATE_FIELD: None,
    }
    states = []
    for stamp, snapshot in matched_donors:
        if stamp != newest:
            continue
        keeper_after = snapshot.get('keeper_after')
        video = keeper_after.get('video') if isinstance(keeper_after, dict) else None
        if not isinstance(video, dict):
            states.append(_AFTER_INCOMPLETE)
        elif any(field not in video for field in MATCH_GROUP_FIELDS):
            states.append(_AFTER_INCOMPLETE)
        elif not _valid_group_values(video):
            states.append(_AFTER_INCOMPLETE)
        elif any(video[field] != current[field] for field in MATCH_GROUP_FIELDS):
            states.append(_AFTER_PROTECTED)
        else:
            states.append(_AFTER_COMPLETE)
    if _AFTER_INCOMPLETE in states:
        return _AFTER_INCOMPLETE
    if _AFTER_PROTECTED in states:
        return _AFTER_PROTECTED
    return _AFTER_COMPLETE


_INCOMPLETE = 'incomplete'
_NO_CLAIM = 'no-claim'
_CONFLICT = 'conflict'
_MATCH = 'match'


def _read_donor_claim(video: dict, current_pair: tuple) -> tuple:
    """Return ``(verdict, stamp)`` for one donor snapshot row.

    ``stamp`` is the donor's non-NULL date for a matching pair; a missing date
    key is incomplete evidence, an explicit NULL is complete evidence of no
    date, and anything that cannot support a claim (one pair key, a non-numeric
    stamp) is incomplete too.
    """
    has_source = 'scene_match_source' in video
    has_external = 'scene_match_external_id' in video
    if has_source != has_external:
        return _INCOMPLETE, None
    if not has_source:
        return _NO_CLAIM, None  # this donor never carried a scene match
    if (video.get('scene_match_source'), video.get('scene_match_external_id')) != current_pair:
        return _CONFLICT, None
    if DATE_FIELD not in video:
        return _INCOMPLETE, None
    stamp = video.get(DATE_FIELD)
    if stamp is None:
        return _MATCH, None
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return _INCOMPLETE, None
    return _MATCH, stamp


def _evaluate_donors(candidate: dict, donor_rows: list) -> tuple:
    """Fold every active donor snapshot of one keeper into its evidence.

    A donor without a pair claims nothing and is skipped; a donor whose snapshot
    cannot support a claim (broken JSON, one pair key, no date key) marks the
    whole keeper incomplete instead of being ignored.
    """
    current_pair = (candidate['source'], candidate['ext_id'])
    incomplete = False
    conflicting = False
    matched_donors: list = []
    matched_dates: set = set()
    for _loser_id, snapshot_text, created_at in donor_rows:
        try:
            snapshot = json.loads(snapshot_text or '')
        except (TypeError, ValueError):
            incomplete = True
            continue
        video, broken = _snapshot_video(snapshot)
        if broken:
            incomplete = True
            continue
        verdict, stamp = _read_donor_claim(video, current_pair)
        if verdict == _INCOMPLETE:
            incomplete = True
        elif verdict == _CONFLICT:
            conflicting = True
        elif verdict == _MATCH:
            matched_donors.append((created_at, snapshot))
            if stamp is not None:
                matched_dates.add(stamp)
    return incomplete, conflicting, matched_donors, matched_dates


def classify_candidate(candidate: dict, donor_rows: list) -> str:
    """Return the single bucket for one candidate keeper.

    ``donor_rows`` carries ``(loser_id, snapshot_text, created_at)`` for every
    active decision that lists this keeper; all of them are inspected before
    the keeper qualifies. Bucket priority (first match wins): no_active_donor,
    incomplete pair evidence, conflicting_donor, no_matching_donor, incomplete
    keeper_after evidence, protected_later_edit, ambiguous_dates, resolvable,
    donor_without_date.
    """
    if not donor_rows:
        return 'no_active_donor'
    incomplete, conflicting, matched_donors, matched_dates = _evaluate_donors(candidate, donor_rows)
    if incomplete:
        return 'incomplete_evidence'
    if conflicting:
        return 'conflicting_donor'
    if not matched_donors:
        return 'no_matching_donor'
    state = _keeper_after_state(candidate, matched_donors)
    if state == _AFTER_INCOMPLETE:
        return 'incomplete_evidence'
    if state == _AFTER_PROTECTED:
        return 'protected_later_edit'
    if len(matched_dates) == 1:
        return 'resolvable'
    if len(matched_dates) > 1:
        return 'ambiguous_dates'
    return 'donor_without_date'


def _chunks(values: list, size: int):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def collect(conn, *, limit: int) -> dict:
    """Read candidates and donor snapshots; every statement is a SELECT."""
    matrix = {
        f"date={int(bool(row[0]))}/source={int(bool(row[1]))}/external={int(bool(row[2]))}": int(row[3])
        for row in conn.execute(_MATRIX_SQL).fetchall()
    }
    candidates = [
        {"id": str(row[0]), "source": row[1], "ext_id": row[2], "url": row[3], "conf": row[4]}
        for row in conn.execute(_CANDIDATE_SQL).fetchall()
    ]
    donors: dict = {}
    ids = [candidate['id'] for candidate in candidates]
    for chunk in _chunks(ids, CHUNK):
        for row in conn.execute(_DONORS_SQL, (chunk,)).fetchall():
            donors.setdefault(str(row[0]), []).append((str(row[1]), row[2], row[3]))

    buckets: dict = {}
    samples: dict = {}
    for candidate in candidates:
        bucket = classify_candidate(candidate, donors.get(candidate['id'], []))
        buckets[bucket] = buckets.get(bucket, 0) + 1
        samples.setdefault(bucket, []).append(_fingerprint(candidate['id']))

    return {
        "candidates": len(candidates),
        "buckets": buckets,
        "buckets_disjoint": sum(buckets.values()) == len(candidates),
        "bucket_id_fingerprints": {
            bucket: sorted(values)[:limit] for bucket, values in sorted(samples.items())
        },
        "matrix": matrix,
    }


def run(database_url: str, *, limit: int, statement_timeout: int) -> dict:
    """Return the preview report; the transaction is read-only or the run fails."""
    with psycopg.connect(database_url, connect_timeout=10) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{statement_timeout}s",))
            confirmed = str(conn.execute("SHOW transaction_read_only").fetchone()[0]).lower()
            if confirmed != "on":
                raise RuntimeError("PostgreSQL did not confirm a read-only transaction; nothing was read.")
            report = collect(conn, limit=limit)
    report["ok"] = True
    report["read_only_verified"] = True
    report["limit"] = limit
    report["statement_timeout_seconds"] = statement_timeout
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--limit", type=int, default=25,
                        help="id fingerprints listed per bucket (0-500)")
    parser.add_argument("--statement-timeout", type=int, default=30,
                        help="seconds allowed per statement (1-300)")
    args = parser.parse_args(argv)
    database_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
                    or "dbname=adulthub").strip()
    report = run(database_url, limit=max(0, min(int(args.limit), 500)),
                 statement_timeout=max(1, min(int(args.statement_timeout), 300)))
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
