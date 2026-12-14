"""Build and persist bounded performer reference galleries from provider images."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import time
from urllib.parse import urljoin

import httpx
import numpy as np

from common.performer_reference_images import safe_source_image_url
from resolver.biometric_gallery import (
    DEFAULT_MINIMUM_COVERAGE,
    DEFAULT_SIMILARITY_THRESHOLD,
    ReferenceImage,
    build_reference_gallery,
)


MAX_REFERENCE_IMAGES_PER_PROFILE = 256
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_PROFILE_BYTES = 64 * 1024 * 1024
MAX_REDIRECTS = 5


class ReferenceDownloadError(RuntimeError):
    """A redacted failure to retrieve a provider reference image."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ReferenceSetChanged(RuntimeError):
    """Provider references changed while an image batch was being processed."""


@dataclass(frozen=True)
class GalleryJobResult:
    performer_id: str
    state: str
    reference_images: int
    unique_images: int = 0
    single_face_images: int = 0
    accepted_references: int = 0
    excluded_references: int = 0
    downloaded_bytes: int = 0
    failure_reason: str = ""


def _download_image(client: httpx.Client, source: str, url: str) -> bytes:  # noqa: C901
    current_url = safe_source_image_url(source, url)
    if not current_url:
        raise ReferenceDownloadError("url_rejected")

    for redirect_number in range(MAX_REDIRECTS + 1):
        try:
            with client.stream(
                "GET", current_url,
                headers={"Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8"},
                follow_redirects=False,
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location", "")
                    if not location or redirect_number >= MAX_REDIRECTS:
                        raise ReferenceDownloadError("redirect_limit")
                    target = urljoin(current_url, location)
                    current_url = safe_source_image_url(source, target)
                    if not current_url:
                        raise ReferenceDownloadError("redirect_host_rejected")
                    continue

                if response.status_code < 200 or response.status_code >= 300:
                    raise ReferenceDownloadError(f"http_{response.status_code}")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type in {"text/html", "application/xhtml+xml"}:
                    raise ReferenceDownloadError("non_image_content")
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > MAX_IMAGE_BYTES:
                            raise ReferenceDownloadError("image_too_large")
                    except ValueError:
                        raise ReferenceDownloadError("invalid_content_length")

                payload = bytearray()
                for block in response.iter_bytes():
                    if len(payload) + len(block) > MAX_IMAGE_BYTES:
                        raise ReferenceDownloadError("image_too_large")
                    payload.extend(block)
                if not payload:
                    raise ReferenceDownloadError("empty_image")
                return bytes(payload)
        except ReferenceDownloadError:
            raise
        except httpx.TimeoutException as exc:
            raise ReferenceDownloadError("timeout") from exc
        except httpx.HTTPError as exc:
            raise ReferenceDownloadError("http_error") from exc

    raise ReferenceDownloadError("redirect_limit")


def _vector_bytes(vector: tuple[float, ...] | None) -> tuple[bytes | None, int | None]:
    if vector is None:
        return None, None
    values = np.asarray(vector, dtype="<f4").reshape(-1)
    if values.size == 0 or not np.isfinite(values).all():
        raise ValueError("embedding is empty or non-finite")
    return values.tobytes(order="C"), int(values.size)


def _load_profile_rows(conn, performer_id: str) -> list[tuple]:
    rows = conn.execute(
        "SELECT source,source_person_id,source_image_key,source_url,updated_at "
        "FROM performer_reference_images "
        "WHERE performer_id=%s AND active=TRUE "
        "ORDER BY source,source_person_id,source_image_key",
        (performer_id,),
    ).fetchall()
    conn.commit()
    return rows


def _record_incomplete_gallery(conn, performer_id: str, rows: list[tuple],
                               model_version: str, reason: str) -> bool:
    """Invalidate old vectors and apply a retry delay after an incomplete fetch."""
    source_counts = Counter(str(row[0]) for row in rows)
    reference_set_updated_at = max((row[4] for row in rows), default=None)
    with conn:
        current_rows = conn.execute(
            "SELECT source,source_person_id,source_image_key,source_url,updated_at "
            "FROM performer_reference_images "
            "WHERE performer_id=%s AND active=TRUE "
            "ORDER BY source,source_person_id,source_image_key",
            (performer_id,),
        ).fetchall()
        if current_rows != rows:
            raise ReferenceSetChanged("provider image references changed during processing")
        if not rows:
            conn.execute("DELETE FROM performer_reference_galleries WHERE performer_id=%s", (performer_id,))
            conn.execute("DELETE FROM performer_reference_embeddings WHERE performer_id=%s", (performer_id,))
            return True

        conn.executemany("""
            UPDATE performer_reference_images
            SET content_sha256=NULL,face_count=NULL,processed_model_version=%s,
                processed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
            WHERE performer_id=%s AND source=%s AND source_person_id=%s
              AND source_image_key=%s AND active=TRUE
        """, [
            (model_version, performer_id, row[0], row[1], row[2])
            for row in rows
        ])
        conn.execute("DELETE FROM performer_reference_embeddings WHERE performer_id=%s", (performer_id,))
        conn.execute("""
            INSERT INTO performer_reference_galleries (
                performer_id,model_version,status,centroid,embedding_dimensions,
                reference_image_count,unique_image_count,single_face_count,
                accepted_reference_count,excluded_reference_count,consensus_threshold,
                minimum_support,minimum_coverage,source_counts,reference_set_updated_at,
                retry_after,last_failure,built_at
            ) VALUES (
                %s,%s,'incomplete',NULL,NULL,%s,0,0,0,0,%s,0,%s,%s::jsonb,to_timestamp(%s),
                CURRENT_TIMESTAMP + INTERVAL '6 hours',%s,CURRENT_TIMESTAMP
            )
            ON CONFLICT (performer_id) DO UPDATE SET
                model_version=EXCLUDED.model_version,status='incomplete',centroid=NULL,
                embedding_dimensions=NULL,reference_image_count=EXCLUDED.reference_image_count,
                unique_image_count=0,single_face_count=0,accepted_reference_count=0,
                excluded_reference_count=0,consensus_threshold=EXCLUDED.consensus_threshold,
                minimum_support=0,minimum_coverage=EXCLUDED.minimum_coverage,
                source_counts=EXCLUDED.source_counts,
                reference_set_updated_at=EXCLUDED.reference_set_updated_at,
                retry_after=EXCLUDED.retry_after,last_failure=EXCLUDED.last_failure,
                built_at=CURRENT_TIMESTAMP
        """, (
            performer_id, model_version, len(rows), DEFAULT_SIMILARITY_THRESHOLD,
            DEFAULT_MINIMUM_COVERAGE, json.dumps(dict(source_counts), sort_keys=True),
            reference_set_updated_at, reason,
        ))
    return True


def _persist_gallery(conn, performer_id: str, rows: list[tuple],
                     row_hashes: dict[tuple[str, str, str], str], result,
                     model_version: str) -> None:
    observations = {item.image_sha256: item for item in result.image_observations}
    source_counts = Counter(str(row[0]) for row in rows)
    reference_set_updated_at = max(row[4] for row in rows)
    with conn:
        current_rows = conn.execute(
            "SELECT source,source_person_id,source_image_key,source_url,updated_at "
            "FROM performer_reference_images "
            "WHERE performer_id=%s AND active=TRUE "
            "ORDER BY source,source_person_id,source_image_key",
            (performer_id,),
        ).fetchall()
        if current_rows != rows:
            raise ReferenceSetChanged("provider image references changed during processing")

        image_updates = []
        for source, source_person_id, source_image_key, _url, _updated_at in rows:
            image_hash = row_hashes[(str(source), str(source_person_id), str(source_image_key))]
            observation = observations[image_hash]
            image_updates.append((
                image_hash,
                observation.face_count,
                model_version,
                performer_id, source, source_person_id, source_image_key,
            ))
        conn.executemany("""
            UPDATE performer_reference_images
            SET content_sha256=%s,face_count=%s,processed_model_version=%s,
                processed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
            WHERE performer_id=%s AND source=%s AND source_person_id=%s
              AND source_image_key=%s AND active=TRUE
        """, image_updates)

        conn.execute(
            "DELETE FROM performer_reference_embeddings WHERE performer_id=%s",
            (performer_id,),
        )
        embedding_rows = []
        for observation in result.image_observations:
            if not observation.accepted:
                continue
            embedding_data, embedding_dimensions = _vector_bytes(observation.embedding)
            if embedding_data is None or embedding_dimensions is None or observation.detector_score is None:
                continue
            embedding_rows.append((
                performer_id, model_version, observation.image_sha256,
                embedding_data, embedding_dimensions, observation.detector_score,
                observation.supporting_references,
            ))
        if embedding_rows:
            conn.executemany("""
                INSERT INTO performer_reference_embeddings (
                    performer_id,model_version,content_sha256,embedding,
                    embedding_dimensions,detector_score,supporting_references,
                    created_at,updated_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """, embedding_rows)

        centroid_data, centroid_dimensions = _vector_bytes(result.centroid)
        status = "ready" if centroid_data is not None else "no_vector"
        conn.execute("""
            INSERT INTO performer_reference_galleries (
                performer_id,model_version,status,centroid,embedding_dimensions,
                reference_image_count,unique_image_count,single_face_count,
                accepted_reference_count,excluded_reference_count,consensus_threshold,
                minimum_support,minimum_coverage,source_counts,reference_set_updated_at,built_at
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,to_timestamp(%s),CURRENT_TIMESTAMP
            )
            ON CONFLICT (performer_id) DO UPDATE SET
                model_version=EXCLUDED.model_version,status=EXCLUDED.status,
                centroid=EXCLUDED.centroid,embedding_dimensions=EXCLUDED.embedding_dimensions,
                reference_image_count=EXCLUDED.reference_image_count,
                unique_image_count=EXCLUDED.unique_image_count,
                single_face_count=EXCLUDED.single_face_count,
                accepted_reference_count=EXCLUDED.accepted_reference_count,
                excluded_reference_count=EXCLUDED.excluded_reference_count,
                consensus_threshold=EXCLUDED.consensus_threshold,
                minimum_support=EXCLUDED.minimum_support,
                minimum_coverage=EXCLUDED.minimum_coverage,
                source_counts=EXCLUDED.source_counts,
                reference_set_updated_at=EXCLUDED.reference_set_updated_at,
                retry_after=NULL,last_failure=NULL,
                built_at=CURRENT_TIMESTAMP
        """, (
            performer_id, model_version, status, centroid_data, centroid_dimensions,
            len(rows), result.unique_images,
            sum(1 for item in result.image_observations if item.face_count == 1),
            result.accepted_references, result.excluded_references,
            result.consensus_threshold, result.minimum_support,
            result.minimum_coverage, json.dumps(dict(source_counts), sort_keys=True),
            reference_set_updated_at,
        ))


def build_performer_reference_gallery(  # noqa: C901 - one linear fetch/embed/persist pipeline
    conn, performer_id: str, extractor, client: httpx.Client, *,
    apply: bool = False, pause_seconds: float = 0.25,
) -> GalleryJobResult:
    """Fetch, embed, and optionally persist one bounded source profile gallery.

    Image bytes are held in memory only. Any retrieval failure aborts the whole
    profile so an incomplete set cannot produce a current gallery vector.
    """
    rows = _load_profile_rows(conn, performer_id)
    model_version = str(getattr(extractor, "model_version", "")).strip()
    if not rows:
        if apply:
            with conn:
                still_active = conn.execute(
                    "SELECT 1 FROM performer_reference_images "
                    "WHERE performer_id=%s AND active=TRUE LIMIT 1",
                    (performer_id,),
                ).fetchone()
                if still_active:
                    raise ReferenceSetChanged("provider image references changed during processing")
                conn.execute(
                    "DELETE FROM performer_reference_galleries WHERE performer_id=%s",
                    (performer_id,),
                )
                conn.execute(
                    "DELETE FROM performer_reference_embeddings WHERE performer_id=%s",
                    (performer_id,),
                )
        return GalleryJobResult(performer_id, "no_active_images", 0)
    if len(rows) > MAX_REFERENCE_IMAGES_PER_PROFILE:
        if apply and model_version:
            try:
                _record_incomplete_gallery(conn, performer_id, rows, model_version, "image_limit")
            except ReferenceSetChanged:
                return GalleryJobResult(performer_id, "references_changed", len(rows),
                                        failure_reason="references_changed")
        return GalleryJobResult(performer_id, "image_limit", len(rows), failure_reason="image_limit")

    byte_cache: dict[tuple[str, str], bytes] = {}
    row_hashes: dict[tuple[str, str, str], str] = {}
    images: list[ReferenceImage] = []
    total_bytes = 0
    try:
        for source, source_person_id, image_key, url, _updated_at in rows:
            cache_key = (str(source), str(url))
            payload = byte_cache.get(cache_key)
            if payload is None:
                payload = _download_image(client, str(source), str(url))
                total_bytes += len(payload)
                if total_bytes > MAX_PROFILE_BYTES:
                    raise ReferenceDownloadError("profile_size_limit")
                byte_cache[cache_key] = payload
                images.append(ReferenceImage(source=str(source), image_bytes=payload))
                if pause_seconds > 0:
                    time.sleep(min(float(pause_seconds), 5.0))
            row_hashes[(str(source), str(source_person_id), str(image_key))] = hashlib.sha256(payload).hexdigest()
    except ReferenceDownloadError as exc:
        if apply and model_version:
            try:
                _record_incomplete_gallery(conn, performer_id, rows, model_version, exc.reason)
            except ReferenceSetChanged:
                return GalleryJobResult(
                    performer_id, "references_changed", len(rows),
                    downloaded_bytes=total_bytes, failure_reason="references_changed",
                )
        return GalleryJobResult(
            performer_id, "download_incomplete", len(rows), downloaded_bytes=total_bytes,
            failure_reason=exc.reason,
        )

    result = build_reference_gallery(images, extractor)
    del images, byte_cache
    model_version = str(result.model_version or model_version).strip()
    if not model_version:
        raise ValueError("face extractor did not provide a pinned model version")
    if apply:
        try:
            _persist_gallery(conn, performer_id, rows, row_hashes, result, model_version)
        except ReferenceSetChanged:
            return GalleryJobResult(
                performer_id, "references_changed", len(rows),
                unique_images=result.unique_images, single_face_images=result.images_with_one_face,
                accepted_references=result.accepted_references,
                excluded_references=result.excluded_references, downloaded_bytes=total_bytes,
                failure_reason="references_changed",
            )

    return GalleryJobResult(
        performer_id,
        "written" if apply else ("would_write" if result.centroid else "would_record_no_vector"),
        len(rows), unique_images=result.unique_images,
        single_face_images=result.images_with_one_face,
        accepted_references=result.accepted_references,
        excluded_references=result.excluded_references,
        downloaded_bytes=total_bytes,
    )
