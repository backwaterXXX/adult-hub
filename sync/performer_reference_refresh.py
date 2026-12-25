"""Bounded, metadata-only re-verification of gallery reference profiles.

The scheduled ``performer-catalog`` stage imports the male segment of the StashDB
catalogue on purpose - a page set the daily tick can afford.  The consequence is
that the profiles face galleries are actually built from are never re-read by the
schedule: none of their ids is on that page set, so a pool of several hundred
profiles keeps living on a snapshot taken at build time.  Paging the whole female
catalogue to close that gap is not a fix either: it is a bulk import (hundreds of
GraphQL pages) whose only new knowledge is that a few hundred url sets did not
move, and every profile it re-keys can take a built gallery down with it.

This module reads a bounded set of profiles by the provider id the registry already
holds, one request per profile, and treats the response as evidence rather than as a
command:

* the input is a ``(performer_id, source_person_id)`` pair, never a name lookup, so
  a refresh cannot move references between identities;
* a profile is skipped - never emptied - when the response is missing, deleted,
  ambiguous, or carries no image list, because an incomplete list would deactivate
  references that were simply not returned;
* by default vanished urls are reported and left alone: the registry only gains.
  Removing references needs the explicit ``allow_removals`` decision;
* an unchanged url set touches ``last_seen_at`` and nothing else, so
  ``content_sha256``, ``processed_model_version`` and the gallery row survive and no
  already-processed photo is fetched a second time.

No image bytes are read here: the module exchanges JSON with the provider and rows
with PostgreSQL, and the report it returns is aggregate counts and reason codes.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from common import db
from common.performer_reference_images import (
    replace_reference_images_for_source_people,
    safe_source_image_url,
)
from sync.provider_common import normalize_provider_uuid

logger = logging.getLogger("performer_reference_refresh")

#: Absolute ceiling for one invocation, however the caller asks for it.
MAX_PROFILES_PER_RUN = 200
DEFAULT_PROFILES_PER_RUN = 50

REFERENCE_PROFILE_QUERY = """
query PerformerReferenceRefresh($id: ID!) {
  findPerformer(id: $id) {
    id
    deleted
    updated
    images {
      url
    }
  }
}
"""


@dataclass(frozen=True)
class RegisteredReferenceProfile:
    """One pool profile as the registry currently understands it."""

    performer_id: str
    source_person_id: str
    active_urls: tuple[str, ...]


def pool_reference_profiles(
    conn: db.Connection, *, source: str = "stashdb",
    statuses: Sequence[str] = ("no_vector",), minimum_single_face: int = 3,
    limit: int = DEFAULT_PROFILES_PER_RUN,
) -> list[RegisteredReferenceProfile]:
    """Reference profiles with a stalled gallery and exactly one provider identity.

    Ordering is by ``performer_id`` so repeated bounded runs walk the pool in a
    stable sequence instead of re-reading whichever profile the planner happened to
    pick first.  A profile answering to two active provider ids is left out: which
    one a reference belongs to is an identity decision, not a refresh.
    """
    limit = max(0, min(int(limit), MAX_PROFILES_PER_RUN))
    if limit == 0:
        return []
    rows = conn.execute(
        """
        WITH pool AS (
            SELECT gallery.performer_id
            FROM performer_reference_galleries AS gallery
            WHERE gallery.status = ANY(%s) AND gallery.single_face_count >= %s
        ), identities AS (
            SELECT DISTINCT performer_id, source_person_id
            FROM performer_reference_images
            WHERE source = %s AND active = TRUE
        ), unique_identities AS (
            SELECT identities.performer_id, identities.source_person_id,
                   count(*) OVER (PARTITION BY identities.performer_id) AS identity_count
            FROM identities
        ), chosen AS (
            SELECT pool.performer_id, single.source_person_id
            FROM pool JOIN unique_identities AS single
              ON single.performer_id = pool.performer_id AND single.identity_count = 1
        )
        SELECT chosen.performer_id, chosen.source_person_id,
               array_agg(registration.source_url ORDER BY registration.source_url) AS urls
        FROM chosen JOIN performer_reference_images AS registration
          ON registration.performer_id = chosen.performer_id
         AND registration.source_person_id = chosen.source_person_id
         AND registration.source = %s AND registration.active = TRUE
        GROUP BY chosen.performer_id, chosen.source_person_id
        ORDER BY chosen.performer_id
        LIMIT %s
        """,
        (list(statuses), max(0, int(minimum_single_face)), source, source, limit),
    ).fetchall()
    return [
        RegisteredReferenceProfile(
            performer_id=str(row[0]),
            source_person_id=str(row[1]),
            active_urls=tuple(str(url) for url in (row[2] or ())),
        )
        for row in rows
    ]


def _post_reference_profile(source_person_id: str) -> Optional[dict]:
    """Read one StashDB profile by id through the shared, rate-limited catalogue path."""
    from sync.performer_catalog_sync import _post  # same endpoint, same key, same limiter

    api_key = (os.getenv("STASHDB_API_KEY", "").strip()
               or os.getenv("STASH_API_KEY", "").strip())
    if not api_key:
        raise RuntimeError("STASHDB_API_KEY is required to refresh reference profiles")
    payload = {"query": REFERENCE_PROFILE_QUERY, "variables": {"id": source_person_id}}
    result = _post(payload, api_key)
    if not isinstance(result, dict) or result.get("errors"):
        raise RuntimeError("StashDB returned an invalid reference profile page")
    data = result.get("data")
    performer = data.get("findPerformer") if isinstance(data, dict) else None
    return performer if isinstance(performer, dict) else None


def _returned_urls(source: str, performer: dict) -> Optional[list[str]]:
    """Normalized provider url list, or ``None`` when the response is not complete."""
    images = performer.get("images")
    if not isinstance(images, list):
        return None
    urls: list[str] = []
    for image in images:
        value = image.get("url") if isinstance(image, dict) else image
        if not isinstance(value, str) or not value.strip():
            continue
        safe = safe_source_image_url(source, value)
        if safe:
            urls.append(safe)
    return list(dict.fromkeys(urls))


def _read_provider(fetch: Callable[[str], Optional[dict]], source: str,
                   profile: RegisteredReferenceProfile) -> tuple[str, str, list[str], bool]:
    """``(skip_reason, provider_id, urls, requested)`` for one pool profile.

    An empty reason means the answer is trustworthy enough to act on.  Every other
    branch refuses to write rather than guessing: a response that names a different
    identity would move references between people, and a response without an image
    list would delete references that were merely not returned.
    """
    provider_id = normalize_provider_uuid(profile.source_person_id)
    if not provider_id:
        return "invalid_provider_id", "", [], False
    try:
        performer = fetch(provider_id)
    except Exception as exc:  # one unreachable profile must not empty the run
        logger.debug("Reference profile read failed (%s)", type(exc).__name__)
        return "request_failed", provider_id, [], True
    if performer is None:
        return "not_found", provider_id, [], True
    if normalize_provider_uuid(performer.get("id")) != provider_id:
        return "identity_mismatch", provider_id, [], True
    if performer.get("deleted"):
        return "provider_deleted", provider_id, [], True
    returned = _returned_urls(source, performer)
    if returned is None:
        return "incomplete_response", provider_id, [], True
    return "", provider_id, returned, True


def _tally(profile: RegisteredReferenceProfile, returned: Sequence[str],
           summary: dict) -> tuple[list[str], list[str]]:
    """Record how the provider answer differs from the registered url set."""
    local = list(profile.active_urls)
    listed = set(returned)
    registered = set(local)
    new_urls = [url for url in returned if url not in registered]
    removed = [url for url in local if url not in listed]
    summary["new_urls"] += len(new_urls)
    summary["removed_urls"] += len(removed)
    if new_urls or removed:
        summary["changed"] += 1
    else:
        summary["unchanged"] += 1
    return local, new_urls


def refresh_reference_profiles(
    conn: db.Connection, *, source: str = "stashdb",
    profiles: Optional[Sequence[RegisteredReferenceProfile]] = None,
    statuses: Sequence[str] = ("no_vector",), minimum_single_face: int = 3,
    limit: int = DEFAULT_PROFILES_PER_RUN, pause_seconds: float = 0.25,
    apply: bool = False, fetch: Optional[Callable[[str], Optional[dict]]] = None,
    allow_removals: bool = False,
) -> dict:
    """Re-read up to ``limit`` pool profiles and record what the provider now says.

    Returns aggregate counts only - no identifiers, no urls.  ``applied`` counts
    profiles whose registry rows were written; with ``apply`` false nothing in
    PostgreSQL changes, which is the mode this pool has never been measured in.
    """
    fetch = fetch or _post_reference_profile
    selected = list(profiles) if profiles is not None else pool_reference_profiles(
        conn, source=source, statuses=statuses,
        minimum_single_face=minimum_single_face, limit=limit,
    )
    selected = selected[:max(0, min(int(limit), MAX_PROFILES_PER_RUN))]
    pause_seconds = max(0.0, min(float(pause_seconds), 5.0))

    summary = {
        "source": source,
        "mode": "apply" if apply else "dry_run",
        "profiles_considered": len(selected),
        "requests": 0,
        "unchanged": 0,
        "changed": 0,
        "new_urls": 0,
        "removed_urls": 0,
        "applied": 0,
        "skipped": {},
        "images_downloaded": 0,
    }

    def skip(reason: str) -> None:
        summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1

    for index, profile in enumerate(selected):
        if index and pause_seconds:
            time.sleep(pause_seconds)
        reason, provider_id, returned, requested = _read_provider(fetch, source, profile)
        summary["requests"] += int(requested)
        if reason:
            skip(reason)
            continue
        local, new_urls = _tally(profile, returned, summary)
        if not apply:
            continue
        # Additive by default: the union keeps every registered url active, so an
        # unchanged profile only moves last_seen_at and never re-queues a download.
        written_urls = returned if allow_removals else list(dict.fromkeys(local + new_urls))
        if not written_urls:
            skip("empty_response")
            continue
        with conn:
            replace_reference_images_for_source_people(
                conn, source, [(profile.performer_id, provider_id, written_urls)])
        summary["applied"] += 1
    return summary
