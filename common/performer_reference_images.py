"""Local provenance registry and ranking helpers for performer reference images."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlparse

from common.performer_catalog import normalize_name


SOURCE_IMAGE_HOSTS = {
    "stashdb": ("stashdb.org",),
    "theporndb": ("theporndb.net",),
}


@dataclass(frozen=True)
class PerformerReferenceCandidate:
    """One unambiguously mapped performer ordered for gallery construction."""

    performer_id: str
    name: str
    reference_image_count: int
    library_video_count: int


def safe_source_image_url(source: str, value: str) -> str:
    source = str(source or "").strip().casefold()
    url = str(value or "").strip()
    if not url or any(ord(character) < 0x20 for character in url):
        return ""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return ""
    host = str(parsed.hostname or "").casefold().rstrip(".")
    allowed_hosts = SOURCE_IMAGE_HOSTS.get(source, ())
    if (parsed.scheme.casefold() != "https" or not host or parsed.username or parsed.password
            or port not in (None, 443)
            or not any(host == domain or host.endswith("." + domain) for domain in allowed_hosts)):
        return ""
    # Normalize scheme and host so a case-only provider change cannot look like
    # a new image and invalidate a derived gallery.
    netloc = host if port is None else f"{host}:{port}"
    return parsed._replace(scheme="https", netloc=netloc, fragment="").geturl()


def _image_rows(performer_id: str, source: str, source_person_id: str,
                urls: Iterable[str]) -> list[tuple]:
    source = str(source or "").strip().casefold()
    performer_id = str(performer_id or "").strip()
    source_person_id = str(source_person_id or "").strip()
    if source not in SOURCE_IMAGE_HOSTS:
        raise ValueError("unsupported performer reference source")
    if not performer_id or not source_person_id:
        raise ValueError("performer and source identifiers are required")

    rows = []
    seen: set[str] = set()
    for candidate in urls:
        url = safe_source_image_url(source, candidate)
        if not url or url in seen:
            continue
        seen.add(url)
        image_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        rows.append((performer_id, source, source_person_id, image_key, url))
    return rows


def upsert_reference_images(conn, performer_id: str, source: str,
                            source_person_id: str, urls: Iterable[str]) -> int:
    """Replace one provider profile's references with its latest complete image list."""
    return replace_reference_images_for_source_people(
        conn, source, [(performer_id, source_person_id, urls)])


def replace_reference_images_for_source_people(
    conn,
    source: str,
    profiles: Iterable[tuple[str, str, Iterable[str]]],
) -> int:
    """Refresh a complete provider page set without dropping source provenance.

    Only source-person IDs included in ``profiles`` are deactivated first.
    Callers must pass a complete response for those profiles; missing data must
    be omitted instead of passed as an empty image list.
    """
    source = str(source or "").strip().casefold()
    if source not in SOURCE_IMAGE_HOSTS:
        raise ValueError("unsupported performer reference source")

    source_person_ids = set()
    expected_source_person_ids = []
    expected_performer_ids = []
    expected_image_keys = []
    rows = []
    for performer_id, source_person_id, urls in profiles:
        performer_id = str(performer_id or "").strip()
        source_person_id = str(source_person_id or "").strip()
        if not performer_id or not source_person_id:
            continue
        source_person_ids.add(source_person_id)
        profile_rows = _image_rows(performer_id, source, source_person_id, urls)
        rows.extend(profile_rows)
        for row in profile_rows:
            expected_performer_ids.append(row[0])
            expected_source_person_ids.append(source_person_id)
            expected_image_keys.append(row[3])

    rows_by_key = {
        (row[0], row[1], row[2], row[3]): row
        for row in rows
    }
    rows = list(rows_by_key.values())
    if rows:
        expected_performer_ids = [row[0] for row in rows]
        expected_source_person_ids = [row[2] for row in rows]
        expected_image_keys = [row[3] for row in rows]

    source_person_ids = sorted(source_person_ids)
    changed_performer_ids: set[str] = set()
    if source_person_ids:
        deactivated = conn.execute(
            "UPDATE performer_reference_images AS current SET active=FALSE,"
            "processed_model_version=NULL,processed_at=NULL,content_sha256=NULL,face_count=NULL,"
            "updated_at=CURRENT_TIMESTAMP "
            "WHERE current.source=%s AND current.source_person_id = ANY(%s) AND current.active=TRUE "
            "AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[],%s::text[],%s::text[]) "
            "AS expected(performer_id,person_id,image_key) "
            "WHERE expected.performer_id=current.performer_id "
            "AND expected.person_id=current.source_person_id "
            "AND expected.image_key=current.source_image_key) "
            "RETURNING current.performer_id",
            (source, source_person_ids, expected_performer_ids,
             expected_source_person_ids, expected_image_keys),
        ).fetchall()
        changed_performer_ids.update(str(row[0]) for row in deactivated)
    if rows:
        upserted = conn.execute("""
            INSERT INTO performer_reference_images
                (performer_id,source,source_person_id,source_image_key,source_url,
                 active,last_seen_at,updated_at)
            SELECT incoming.performer_id,%s,incoming.source_person_id,
                   incoming.source_image_key,incoming.source_url,
                   TRUE,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP
            FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[])
                 AS incoming(performer_id,source_person_id,source_image_key,source_url)
            ON CONFLICT (performer_id,source,source_person_id,source_image_key)
            DO UPDATE SET source_url=EXCLUDED.source_url,active=TRUE,
                          content_sha256=NULL,face_count=NULL,
                          processed_model_version=NULL,processed_at=NULL,
                          last_seen_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
            WHERE performer_reference_images.source_url IS DISTINCT FROM EXCLUDED.source_url
               OR performer_reference_images.active IS DISTINCT FROM TRUE
            RETURNING performer_id
        """, (
            source,
            [row[0] for row in rows],
            [row[2] for row in rows],
            [row[3] for row in rows],
            [row[4] for row in rows],
        )).fetchall()
        changed_performer_ids.update(str(row[0]) for row in upserted)
        conn.execute("""
            UPDATE performer_reference_images AS current
            SET last_seen_at=CURRENT_TIMESTAMP
            FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[],%s::text[])
                 AS expected(performer_id,source,person_id,image_key,source_url)
            WHERE current.performer_id=expected.performer_id
              AND current.source=expected.source
              AND current.source_person_id=expected.person_id
              AND current.source_image_key=expected.image_key
              AND current.source_url=expected.source_url
              AND current.active=TRUE
        """, (
            [row[0] for row in rows],
            [row[1] for row in rows],
            [row[2] for row in rows],
            [row[3] for row in rows],
            [row[4] for row in rows],
        ))
    if changed_performer_ids:
        changed_ids = sorted(changed_performer_ids)
        conn.execute(
            "DELETE FROM performer_reference_galleries WHERE performer_id=ANY(%s)",
            (changed_ids,),
        )
        conn.execute(
            "DELETE FROM performer_reference_embeddings WHERE performer_id=ANY(%s)",
            (changed_ids,),
        )
    return len(rows)


def exact_stashdb_performer_id(conn, name: str) -> str | None:
    """Return one active StashDB catalog ID for an exact approved name/alias."""
    alias_norm = normalize_name(name)
    if not alias_norm:
        return None
    rows = conn.execute("""
        SELECT DISTINCT c.id
        FROM performer_catalog c
        LEFT JOIN performer_catalog_aliases a
            ON a.performer_id=c.id AND a.approved=TRUE AND a.origin='stashdb'
        WHERE c.source='stashdb' AND c.active=TRUE
          AND (lower(c.name)=lower(%s) OR a.normalized=%s)
        ORDER BY c.id
    """, (str(name or "").strip(), alias_norm)).fetchall()
    if len(rows) != 1:
        return None
    return str(rows[0][0])


def rank_performer_reference_candidates(
    conn, *, minimum_library_videos: int = 10, limit: int = 100,
    image_count_mode: str = "single_face", pending_model_version: str | None = None,
    order: str = "images",
) -> list[PerformerReferenceCandidate]:
    """Rank profiles by usable unique images (or raw source refs), then appearances.

    A normalized performer credit is resolved to exactly one active StashDB
    catalog identity, or to the one identity that is actually *named* that way
    when the others merely carry the same string as an approved alias: a credit
    spelled like a catalogue name belongs to whoever owns the name. Two profiles
    answering the same credit with the same spelling stay unranked, because one
    word ("Josh", "Christian") is shared by dozens of different people and
    picking one would be a guess. The default threshold keeps the first gallery
    batch focused on performers with repeated library appearances.
    ``image_count_mode='source'`` is for selecting an initial extraction queue;
    the default counts content hashes from exactly-one-face images. When
    ``pending_model_version`` is set, only stale or incomplete galleries are
    returned. ``order='library'`` leads with the performers already credited in
    the most library videos and uses the image count only as a tie-break, which
    is what a popularity-ordered rollout needs.
    """
    minimum_library_videos = max(1, int(minimum_library_videos))
    limit = max(0, min(int(limit), 10_000))
    image_count_mode = str(image_count_mode or "").strip().casefold()
    if image_count_mode not in {"source", "single_face"}:
        raise ValueError("image_count_mode must be 'source' or 'single_face'")
    order = str(order or "").strip().casefold()
    if order not in {"images", "library"}:
        raise ValueError("order must be 'images' or 'library'")
    order_by = (
        "a.video_count DESC,COALESCE(i.image_count,0) DESC,lower(c.name),c.id"
        if order == "library" else
        "COALESCE(i.image_count,0) DESC,a.video_count DESC,lower(c.name),c.id"
    )
    image_count = (
        "CAST(count(DISTINCT source_image_key) FILTER (WHERE active=TRUE) AS integer)"
        if image_count_mode == "source" else
        "CAST(count(DISTINCT content_sha256) FILTER (WHERE active=TRUE AND content_sha256 IS NOT NULL AND face_count=1) AS integer)"
    )
    pending_cte = ""
    pending_join = ""
    params: list[object] = []
    if pending_model_version is not None:
        pending_cte = """, pending_profiles AS (
            SELECT COALESCE(s.performer_id,g.performer_id) AS performer_id
            FROM (
                SELECT performer_id,count(*)::integer AS reference_image_count,
                       bool_or(processed_model_version IS DISTINCT FROM %s) AS has_unprocessed
                FROM performer_reference_images
                WHERE active=TRUE
                GROUP BY performer_id
            ) s
            FULL OUTER JOIN performer_reference_galleries g ON g.performer_id=s.performer_id
            WHERE ((g.status IS DISTINCT FROM 'incomplete' OR g.retry_after IS NULL
                    OR g.retry_after <= CURRENT_TIMESTAMP)
                   OR s.performer_id IS NULL
                   OR s.reference_image_count <> g.reference_image_count
                   OR s.has_unprocessed)
              AND (g.performer_id IS NULL OR s.performer_id IS NULL
                   OR g.model_version IS DISTINCT FROM %s
                   OR s.reference_image_count <> g.reference_image_count
                   OR s.has_unprocessed)
        )"""
        pending_join = "JOIN pending_profiles p ON p.performer_id=c.id"
        params.extend([pending_model_version, pending_model_version])
    rows = conn.execute("""
        WITH active_profiles AS (
            SELECT id,name,regexp_replace(
                public.unaccent('public.unaccent'::regdictionary, lower(name)),
                '[^[:alnum:]]', '', 'g') AS primary_normalized
            FROM performer_catalog
            WHERE source='stashdb' AND active=TRUE
        ), labels AS (
            SELECT id,primary_normalized AS normalized,primary_normalized
            FROM active_profiles
            UNION ALL
            SELECT a.performer_id,a.normalized,c.primary_normalized
            FROM performer_catalog_aliases a
            JOIN active_profiles c ON c.id=a.performer_id
            WHERE a.approved=TRUE AND a.origin='stashdb'
        ), unique_labels AS (
            SELECT normalized,
                   COALESCE(min(id) FILTER (WHERE primary_normalized=normalized),
                            min(id)) AS performer_id
            FROM labels WHERE normalized<>''
            GROUP BY normalized
            HAVING count(DISTINCT id)=1
                OR count(DISTINCT id) FILTER (WHERE primary_normalized=normalized)=1
        ), appearances AS (
            SELECT u.performer_id,count(DISTINCT vp.video_id)::integer AS video_count
            FROM unique_labels u
            JOIN video_performers vp ON regexp_replace(
                public.unaccent('public.unaccent'::regdictionary, lower(vp.performer_name)),
                '[^[:alnum:]]', '', 'g')=u.normalized
            GROUP BY u.performer_id
        ), image_counts AS (
            SELECT performer_id,""" + image_count + """ AS image_count
            FROM performer_reference_images
            GROUP BY performer_id
        )""" + pending_cte + """
        SELECT c.id,c.name,COALESCE(i.image_count,0),a.video_count
        FROM active_profiles c
        JOIN appearances a ON a.performer_id=c.id
        """ + pending_join + """
        LEFT JOIN image_counts i ON i.performer_id=c.id
        WHERE a.video_count >= %s
        ORDER BY """ + order_by + """
        LIMIT %s
    """, (*params, minimum_library_videos, limit)).fetchall()
    return [PerformerReferenceCandidate(
        performer_id=str(row[0]), name=str(row[1]),
        reference_image_count=int(row[2]), library_video_count=int(row[3]),
    ) for row in rows]


def purge_reference_data(conn, performer_ids: list[str]) -> dict[str, int]:
    """Delete every stored trace of the given performers' reference data.

    Reference images never leave a copy on disk (``local_path`` stays NULL) and the
    embeddings and galleries live only in PostgreSQL, so this is the whole
    withdrawal: rows in ``performer_reference_images``, the photo-level vectors in
    ``performer_reference_embeddings`` and the gallery centroid. Used when a
    performer asks for their biometric reference data to be removed.
    """
    ids = sorted({str(performer_id).strip() for performer_id in performer_ids
                  if str(performer_id).strip()})
    if not ids:
        return {"performers": 0, "images": 0, "embeddings": 0, "galleries": 0}
    counts = {"performers": len(ids)}
    for name, table in (("images", "performer_reference_images"),
                        ("embeddings", "performer_reference_embeddings"),
                        ("galleries", "performer_reference_galleries")):
        cursor = conn.execute(f"DELETE FROM {table} WHERE performer_id = ANY(%s)", (ids,))
        counts[name] = int(getattr(cursor, "rowcount", 0) or 0)
    return counts
