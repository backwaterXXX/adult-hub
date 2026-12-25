"""Import the StashDB performer catalogue into the local matching index."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from common import db
from common.performer_catalog import normalize_name
from common.http_rate_limit import request_with_host_limit
from common.performer_reference_images import replace_reference_images_for_source_people

logger = logging.getLogger("performer_catalog")
ENDPOINT = os.getenv("STASHDB_API_URL", "https://stashdb.org/graphql")
KEY_SYNCED_AT = "performer_catalog_stashdb_synced_at"
PROJECT_TIMEZONE = ZoneInfo("Europe/Warsaw")


def _updated_epoch(value) -> float | None:
    """Convert StashDB's ISO-8601 updated timestamp to the DB epoch API."""
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp()


# The scheduled import walks the male segment of the catalogue only, and that
# scope is deliberate: ``sort: UPDATED_AT`` over the male performers is a page set
# the daily stage can afford to re-read, while the female segment is orders of
# magnitude larger and would turn a scheduled tick into a bulk import.  Profiles
# outside that page set - including every gallery pool profile - are re-verified by
# their own provider id in ``sync.performer_reference_refresh`` instead, which
# never pages through the catalogue.
QUERY = """
query PerformerCatalogue($page: Int!, $perPage: Int!) {
  queryPerformers(input: {gender: MALE, page: $page, per_page: $perPage, sort: UPDATED_AT, direction: DESC}) {
    count
    performers { id name aliases gender updated deleted images { url } }
  }
}
"""


def _last_synced_at(conn: db.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=%s", (KEY_SYNCED_AT,)).fetchone()
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0


def is_catalog_due(conn: db.Connection, *, now: int | float | None = None,
                   interval_seconds: int = 86400) -> bool:
    """True when the StashDB catalogue import should run.

    For the daily gate the comparison is on local calendar dates in the project
    timezone, mirroring ``sync.fansdb_catalog_sync.is_catalog_due``: a run that
    starts a few seconds earlier than yesterday's is still a new day.  Measured on
    2026-12-25, the raw-seconds form of this gate lost the entire day because the
    scheduled start landed six seconds inside the previous interval, and the stage
    reported ``done`` without asking the provider anything.
    """
    last = _last_synced_at(conn)
    if not last:
        return True
    now_ts = int(time.time()) if now is None else int(now)
    if interval_seconds != 86400:
        return (now_ts - last) >= interval_seconds
    last_date = datetime.fromtimestamp(last, tz=PROJECT_TIMEZONE).date()
    now_date = datetime.fromtimestamp(now_ts, tz=PROJECT_TIMEZONE).date()
    return now_date > last_date


def sync_catalog_if_due(conn: db.Connection, *, interval_seconds: int = 86400,
                        now: int | float | None = None) -> tuple[int, int] | None:
    """Refresh at most daily; missing credentials or failed fetch keeps cache usable."""
    if not (os.getenv("STASHDB_API_KEY") or os.getenv("STASH_API_KEY")):
        return None
    now_ts = int(time.time()) if now is None else int(now)
    if not is_catalog_due(conn, now=now_ts, interval_seconds=interval_seconds):
        logger.debug("StashDB performer catalog skipped: not due")
        return None
    people, aliases = sync_catalog(conn)
    with conn:
        conn.execute("""
            INSERT INTO meta(key,value) VALUES(%s,%s)
            ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value
        """, (KEY_SYNCED_AT, str(now_ts)))
    return people, aliases


def _cover_image_url(record: dict) -> str:
    """Return the first provider cover image URL for a catalogue record."""
    images = record.get("images")
    if not isinstance(images, list):
        return ""
    for image in images:
        if isinstance(image, dict):
            url = str(image.get("url") or "").strip()
            if url.startswith("https://"):
                return url
    return ""


def _reference_image_urls(record: dict) -> list[str] | None:
    """Return every StashDB image URL, or None when the field was not returned."""
    images = record.get("images")
    if not isinstance(images, list):
        return None
    return [str(image.get("url") or "").strip()
            for image in images if isinstance(image, dict) and image.get("url")]


def _post(payload, token: str):
    import httpx
    response = request_with_host_limit(
        httpx, "post", ENDPOINT, json=payload, timeout=30,
        headers={"ApiKey": token, "Accept": "application/json"},
    )
    response.raise_for_status()
    return response.json()


def _fetch_catalog_records(request, post, api_key: str, per_page: int, pause: float) -> list:
    """Collect every performer row across pages, pausing between requests."""
    records = []
    page = 1
    expected = None
    while expected is None or len(records) < expected:
        page_rows, expected = _fetch_catalog_page(request, post, api_key, page, per_page)
        records.extend(row for row in page_rows if isinstance(row, dict) and row.get("id") and row.get("name"))
        if not page_rows or len(records) >= expected:
            break
        page += 1
        if pause:
            time.sleep(pause)
    return records


def _fetch_catalog_page(request, post, api_key: str, page: int, per_page: int) -> tuple[list, int]:
    """Return (performer rows on this page, total count reported by StashDB)."""
    payload = {"query": QUERY, "variables": {"page": page, "perPage": per_page}}
    try:
        result = request(payload, api_key) if post is None else request(
            ENDPOINT, json=payload, headers={"ApiKey": api_key}, timeout=30)
    except TypeError:
        result = request(payload)
    if hasattr(result, "json"):
        result = result.json()
    if not isinstance(result, dict) or result.get("errors"):
        raise RuntimeError("StashDB returned an invalid performer catalogue page")
    data = result.get("data", {}).get("queryPerformers", {})
    page_rows = data.get("performers")
    if not isinstance(page_rows, list):
        raise RuntimeError("StashDB response did not include performers")
    return page_rows, int(data.get("count") or 0)


def sync_catalog(conn: db.Connection, *, token: str | None = None,
                 post: Callable | None = None, per_page: int = 100,
                 pause: float = 0.25) -> tuple[int, int]:
    """Fetch every male-performer catalogue page before publishing the records.

    Returns (performers, aliases). Existing local rows survive source errors.
    """
    api_key = (token or os.getenv("STASHDB_API_KEY", "").strip()
               or os.getenv("STASH_API_KEY", "").strip())
    if not api_key and post is None:
        raise RuntimeError("STASHDB_API_KEY is required to import the catalogue")
    request = post or _post
    records = _fetch_catalog_records(request, post, api_key, per_page, pause)

    alias_count = 0
    reference_profiles = []
    with conn:
        for record in records:
            performer_id = "stashdb:" + str(record["id"])
            name = str(record["name"]).strip()
            if not name:
                continue
            conn.execute("""
                INSERT INTO performer_catalog(id,source,source_id,name,updated_at,active,image_url)
                VALUES (%s,'stashdb',%s,%s,%s,%s,%s)
                ON CONFLICT(source,source_id) DO UPDATE SET
                    name=EXCLUDED.name, updated_at=EXCLUDED.updated_at,
                    active=EXCLUDED.active,
                    image_url=CASE WHEN EXCLUDED.image_url <> '' THEN EXCLUDED.image_url ELSE performer_catalog.image_url END
            """, (performer_id, str(record["id"]), name, _updated_epoch(record.get("updated")),
                  not bool(record.get("deleted")), _cover_image_url(record)))
            conn.execute("DELETE FROM performer_catalog_aliases WHERE performer_id=%s AND origin='stashdb'",
                         (performer_id,))
            for alias in dict.fromkeys([name, *(record.get("aliases") or [])]):
                alias = str(alias or "").strip()
                normalized = normalize_name(alias)
                if not normalized:
                    continue
                conn.execute("""
                    INSERT INTO performer_catalog_aliases(performer_id,alias,normalized,origin,approved)
                    VALUES (%s,%s,%s,'stashdb',TRUE)
                    ON CONFLICT(performer_id,normalized,origin) DO UPDATE SET
                        alias=EXCLUDED.alias,approved=TRUE
                """, (performer_id, alias, normalized))
                alias_count += 1
            image_urls = _reference_image_urls(record)
            if image_urls is not None:
                reference_profiles.append((
                    performer_id,
                    str(record["id"]),
                    [] if bool(record.get("deleted")) else image_urls,
                ))
        reference_image_count = replace_reference_images_for_source_people(
            conn, "stashdb", reference_profiles)
    logger.info("StashDB catalogue imported: %d people, %d alias spellings, %d reference images",
                len(records), alias_count, reference_image_count)
    return len(records), alias_count
