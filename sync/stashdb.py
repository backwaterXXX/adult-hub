"""StashDB performer metadata enrichment.

Queries StashDB GraphQL endpoint (https://stashdb.org/graphql)
to enrich performers with birth dates, nationality/country,
aliases, and HD portrait images.
Requires STASHDB_API_KEY or STASH_API_KEY environment variable.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Callable, Dict, Optional, Tuple

try:
    import httpx
except ImportError:
    httpx = None

from common import db
from common.external_metadata import entity_key, record_attempt
from common.http_rate_limit import request_with_host_limit, wait_for_host_slot
from common.performer_catalog import normalize_name
from common.performer_profiles import get_override_fields, lock_profile_enrichment

from sync.provider_common import (
    HttpStatusError,
    decode_http_payload,
    empty_profile_read,
    link_aliases,
    match_by_name_or_alias,
    merge_stored_aliases,
    normalize_provider_uuid,
    pause_between_requests,
    raise_for_status,
    record_failure,
    performer_aliases,
    profile_read_result,
    resolve_api_token,
    store_photo,
)

logger = logging.getLogger("stashdb")

STASHDB_API_URL = os.environ.get("STASHDB_API_URL", "https://stashdb.org/graphql")
USER_AGENT = "AdultHubSync/1.0 (stashdb-enrichment)"
TIMEOUT = 15.0
ENV_TOKEN_KEY = "STASHDB_API_KEY"

GRAPHQL_QUERY = """
query SearchPerformers($name: String!) {
  queryPerformers(input: { names: $name }) {
    performers {
      id
      name
      disambiguation
      aliases
      gender
      birth_date
      country
      ethnicity
      images {
        url
      }
    }
  }
}
"""

FIND_PERFORMER_QUERY = """
query FindPerformerProfile($id: ID!) {
  findPerformer(id: $id) {
    id
    urls {
      url
      type
    }
  }
}
"""


def profile_endpoint() -> str:
    """The StashDB endpoint profile reads use; callers check it before sending."""
    return (os.environ.get("STASHDB_API_URL") or STASHDB_API_URL).strip()


def fetch_performer_profile(source_id: str, token: Optional[str] = None,
                            http_post: Optional[Callable] = None) -> Dict[str, object]:
    """Read one performer's public profile references by StashDB-native id.

    Returns ``{"found", "source_id", "urls", "endpoint", "error"}``.  A failed read
    reports an ``error`` code instead of looking like an absent profile, so the
    caller can fail closed rather than record "no backlink" for a payload it never
    saw.  Only ``id`` and ``urls`` are selected: names, images and biographies are
    irrelevant to an id-level assertion and have no business leaving the hub.
    """
    perf_uuid = normalize_provider_uuid(source_id)
    if not perf_uuid:
        return empty_profile_read(error="invalid_source_id")
    endpoint = profile_endpoint()
    api_token = _api_token(token)
    if not api_token and http_post is None:
        logger.debug("StashDB profile read skipped: %s not set", ENV_TOKEN_KEY)
        return empty_profile_read(endpoint, "no_api_token")

    headers = {
        "User-Agent": USER_AGENT,
        "ApiKey": api_token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {"query": FIND_PERFORMER_QUERY, "variables": {"id": perf_uuid}}
    try:
        data = _post_performer_query(headers, payload, http_post, api_url=endpoint,
                                     follow_redirects=False)
    except Exception as exc:
        logger.debug("StashDB profile read failed (%s)", type(exc).__name__)
        return empty_profile_read(endpoint, f"request_failed:{type(exc).__name__}")
    return profile_read_result(perf_uuid, endpoint, data, logger)


def _decode_http_payload(payload) -> Optional[dict]:
    """Best-effort conversion of an http_post result to parsed JSON."""
    return decode_http_payload(payload, logger)


def _api_token(token: Optional[str]) -> str:
    return resolve_api_token(token, ENV_TOKEN_KEY, "STASH_API_KEY")


def _post_performer_query(headers: dict, payload: dict, http_post: Optional[Callable], *,
                          api_url: Optional[str] = None,
                          follow_redirects: bool = True):
    """POST the GraphQL query and return the decoded JSON response, or None."""
    endpoint = api_url or STASHDB_API_URL
    if http_post is not None:
        wait_for_host_slot(endpoint)
        try:
            raw = http_post(endpoint, headers=headers, json=payload, timeout=TIMEOUT)
        except TypeError:
            try:
                raw = http_post(endpoint, json=payload, timeout=TIMEOUT)
            except TypeError:
                raw = http_post(endpoint, json=payload)
        raise_for_status(raw, "StashDB")
        return _decode_http_payload(raw)
    if httpx is not None:
        resp = request_with_host_limit(
            httpx, "post", endpoint, headers=headers, json=payload,
            timeout=TIMEOUT, follow_redirects=follow_redirects,
        )
        status_code = getattr(resp, "status_code", 200)
        if status_code != 200:
            raise HttpStatusError("StashDB", status_code)
        return resp.json()
    return None


def _performer_photo(perf: dict) -> str:
    images = perf.get("images")
    if isinstance(images, list) and images:
        for img in images:
            if isinstance(img, dict) and img.get("url"):
                return str(img["url"]).strip()
    return ""


def _performer_result(perf: dict, name_clean: str) -> Optional[Dict[str, object]]:
    bio = (perf.get("disambiguation") or "").strip()
    birth = (perf.get("birth_date") or "").strip()
    if birth and "T" in birth:
        birth = birth.split("T")[0].strip()

    nationality = (perf.get("country") or "").strip()
    deduped_aliases = performer_aliases(perf, name_clean)
    photo = _performer_photo(perf)

    if not bio and not birth and not nationality and not deduped_aliases and not photo:
        return None

    perf_id = str(perf.get("id") or "").strip()
    stashdb_url = f"https://stashdb.org/performers/{perf_id}" if perf_id else ""

    return {
        "bio": bio,
        "birth": birth,
        "nationality": nationality,
        "aliases": deduped_aliases,
        "photo": photo,
        "stashdb_id": perf_id,
        "stashdb_url": stashdb_url,
    }


def search_performer(
    name: str,
    token: Optional[str] = None,
    http_post: Optional[Callable] = None,
    *, raise_on_error: bool = False,
) -> Optional[Dict[str, object]]:
    """Search StashDB GraphQL endpoint for performer details.

    Returns dict with bio, birth, nationality, aliases (list), photo (str), or None.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    api_token = _api_token(token)
    if not api_token and http_post is None:
        logger.debug("StashDB search skipped: %s not set", ENV_TOKEN_KEY)
        return None

    headers = {
        "User-Agent": USER_AGENT,
        "ApiKey": api_token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "query": GRAPHQL_QUERY,
        "variables": {"name": name.strip()},
    }

    try:
        data = _post_performer_query(headers, payload, http_post)
    except Exception as e:
        logger.debug("StashDB search_performer(%r) request failed: %s", name, e)
        if raise_on_error:
            raise
        return None

    if not isinstance(data, dict):
        return None

    performers = (
        data.get("data", {})
        .get("queryPerformers", {})
        .get("performers")
    )
    if not isinstance(performers, list) or not performers:
        return None

    name_clean = normalize_name(name)
    perf = match_by_name_or_alias(performers, name_clean)
    if perf is None:
        return None
    return _performer_result(perf, name_clean)


def _candidate_rows(conn: db.Connection, limit: int) -> list:
    return conn.execute(
        """
        SELECT b.name FROM performer_bios b
        LEFT JOIN performer_photos p ON lower(p.name) = lower(b.name)
        LEFT JOIN external_metadata_attempts a
          ON a.entity_type='performer' AND a.entity_key=lower(b.name) AND a.source='stashdb'
        WHERE (b.birth IS NULL OR b.birth = '' OR b.nationality IS NULL OR b.nationality = ''
               OR p.thumb IS NULL OR p.thumb = '')
          AND (a.next_attempt_at IS NULL OR a.next_attempt_at<=CURRENT_TIMESTAMP)
        ORDER BY a.last_attempt_at ASC NULLS FIRST,b.updated_at ASC NULLS FIRST,lower(b.name) ASC
        LIMIT %s
        """,
        (max(0, int(limit)),),
    ).fetchall()


def _update_performer_bio_row(conn: db.Connection, name: str, bio: str, birth: str, nationality: str,
                              stashdb_url: str, merged_aliases: list, locked_fields, now: int) -> None:
    try:
        conn.execute(
            """
            UPDATE performer_bios
            SET bio = CASE WHEN %s THEN bio WHEN (bio IS NULL OR bio = '') AND %s != '' THEN %s ELSE bio END,
                birth = CASE WHEN (birth IS NULL OR birth = '') AND %s != '' THEN %s ELSE birth END,
                nationality = CASE WHEN (nationality IS NULL OR nationality = '') AND %s != '' THEN %s ELSE nationality END,
                stashdb_url = CASE WHEN %s != '' THEN %s ELSE stashdb_url END,
                aliases = CASE WHEN %s THEN aliases WHEN %s != '[]' THEN %s ELSE aliases END,
                updated_at = %s
            WHERE name = %s
            """,
            ("bio" in locked_fields, bio, bio, birth, birth, nationality, nationality,
             stashdb_url, stashdb_url,
             "aliases" in locked_fields,
             json.dumps(merged_aliases, ensure_ascii=False),
             json.dumps(merged_aliases, ensure_ascii=False), now, name),
        )
    except Exception:
        try:
            conn.execute(
                """
                UPDATE performer_bios
                SET bio = CASE WHEN %s THEN bio WHEN (bio IS NULL OR bio = '') AND %s != '' THEN %s ELSE bio END,
                    birth = CASE WHEN (birth IS NULL OR birth = '') AND %s != '' THEN %s ELSE birth END,
                    nationality = CASE WHEN (nationality IS NULL OR nationality = '') AND %s != '' THEN %s ELSE nationality END,
                    aliases = CASE WHEN %s THEN aliases WHEN %s != '[]' THEN %s ELSE aliases END,
                    updated_at = %s
                WHERE name = %s
                """,
                ("bio" in locked_fields, bio, bio, birth, birth, nationality, nationality,
                 "aliases" in locked_fields,
                 json.dumps(merged_aliases, ensure_ascii=False),
                 json.dumps(merged_aliases, ensure_ascii=False), now, name),
            )
        except Exception:
            conn.execute(
                """
                UPDATE performer_bios
                SET bio = CASE WHEN %s THEN bio WHEN (bio IS NULL OR bio = '') AND %s != '' THEN %s ELSE bio END,
                    birth = CASE WHEN (birth IS NULL OR birth = '') AND %s != '' THEN %s ELSE birth END,
                    aliases = CASE WHEN %s THEN aliases WHEN %s != '[]' THEN %s ELSE aliases END,
                    updated_at = %s
                WHERE name = %s
                """,
                ("bio" in locked_fields, bio, bio, birth, birth,
                 "aliases" in locked_fields,
                 json.dumps(merged_aliases, ensure_ascii=False),
                 json.dumps(merged_aliases, ensure_ascii=False), now, name),
            )


def _apply_stashdb_info(conn: db.Connection, name: str, info: dict) -> None:
    """Write one StashDB match into the performer tables and record the successful attempt."""
    bio = info.get("bio") or ""
    birth = info.get("birth") or ""
    nationality = info.get("nationality") or ""
    aliases = info.get("aliases") or []
    photo = info.get("photo") or ""
    stashdb_url = info.get("stashdb_url") or ""
    now = int(time.time())
    lock_profile_enrichment(conn, name)
    locked_fields = get_override_fields(conn, name)
    merged_aliases = merge_stored_aliases(conn, name, aliases, locked_fields)

    with conn:
        _update_performer_bio_row(conn, name, bio, birth, nationality, stashdb_url,
                                  merged_aliases, locked_fields, now)
        link_aliases(conn, name, aliases, locked_fields)
        if photo and "photo" not in locked_fields:
            store_photo(conn, name, photo, now)

    record_attempt(conn, "performer", entity_key(name), "stashdb", "found")


def backfill_stashdb(
    conn: db.Connection,
    limit: int = 15,
    sleep: float = 1.0,
    token: Optional[str] = None,
    fetch: Optional[Callable] = None,
) -> Tuple[int, int]:
    """Enrich performers with missing birth date, nationality, or photos from StashDB.

    Returns (checked, updated).
    """
    api_token = _api_token(token)
    if not api_token and fetch is None:
        logger.debug("backfill_stashdb skipped: no token configured")
        return 0, 0

    try:
        rows = _candidate_rows(conn, limit)
    except Exception as e:
        logger.warning("backfill_stashdb query failed: %s", e)
        return 0, 0

    candidates = [r[0] for r in rows if r and r[0]]
    checked = 0
    updated = 0

    for index, name in enumerate(candidates):
        pause_between_requests(sleep, index, logger, "backfill_stashdb")
        checked += 1
        try:
            info = search_performer(name, token=api_token, http_post=fetch, raise_on_error=True)
            if not info:
                record_attempt(conn, "performer", entity_key(name), "stashdb", "no_match")
                continue

            _apply_stashdb_info(conn, name, info)
            updated += 1
            logger.info("StashDB enriched %s (birth=%s, nat=%s, aliases=%d, photo=%s)",
                        name, bool(info.get("birth") or ""), bool(info.get("nationality") or ""),
                        len(info.get("aliases") or []), bool(info.get("photo") or ""))
        except Exception as e:
            record_failure(logger, conn=conn, entity_type="performer",
                           key=entity_key(name), source="stashdb", error=e,
                           message="backfill_stashdb(%r) failed", args=(name,), record=record_attempt)

    if checked:
        logger.info("StashDB performer backfill: checked=%d enriched=%d", checked, updated)
    return checked, updated
