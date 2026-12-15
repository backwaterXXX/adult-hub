"""Bounded, repeating biometric maintenance: galleries first, audit second.

Two jobs were run by hand and both decay the moment nobody runs them:

* the reference gallery queue - 2 800 profiles with a gallery still to build, each
  a download and an embedding;
* the lookalike audit - it describes the galleries as they were when it ran, so a
  gallery built afterwards was never compared with its peers and a lookalike pair
  introduced later is not excluded.

``run_maintenance`` does one bounded slice of both: build up to ``limit`` pending
galleries, then rebuild the exclusions when any gallery was built or re-referenced
after the last audit. It is idempotent - a slice with nothing pending does nothing -
and it never writes a cast entry, only reference data and the exclusion list.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from common.performer_gallery_index import (
    load_gallery_photos,
    load_ready_galleries,
    scored_pairs,
)
from common.performer_lookalikes import build_groups, store_exclusions
from common.performer_reference_images import rank_performer_reference_candidates

LOGGER = logging.getLogger(__name__)

DEFAULT_BATCH = 10
DEFAULT_MINIMUM_VIDEOS = 1


def audit_staleness(conn) -> dict[str, Any]:
    """How far the stored audit is behind the galleries it is supposed to cover."""
    row = conn.execute(
        "WITH a AS (SELECT max(computed_at) AS t FROM performer_lookalike_audits)"
        " SELECT count(*) FILTER (WHERE g.built_at > a.t),"
        "        count(*) FILTER (WHERE g.reference_set_updated_at > a.t),"
        "        (SELECT count(*) FROM performer_reference_galleries WHERE status = 'ready'),"
        "        a.t"
        " FROM performer_reference_galleries g, a WHERE g.status = 'ready'"
        " GROUP BY a.t").fetchone()
    if not row:
        return {"audited_at": None, "built_after": 0, "updated_after": 0,
                "ready_galleries": 0, "stale": False}
    built_after, updated_after, ready, audited_at = (
        int(row[0] or 0), int(row[1] or 0), int(row[2] or 0), row[3])
    return {"audited_at": audited_at, "built_after": built_after,
            "updated_after": updated_after, "ready_galleries": ready,
            "stale": bool(audited_at and (built_after or updated_after))}


def pending_gallery_ids(conn, *, model_version: str | None, limit: int,
                        minimum_library_videos: int = DEFAULT_MINIMUM_VIDEOS) -> list[str]:
    """Profiles whose gallery is missing or stale, most credited first."""
    candidates = rank_performer_reference_candidates(
        conn, minimum_library_videos=max(1, int(minimum_library_videos)),
        limit=max(1, int(limit)), image_count_mode="source",
        pending_model_version=model_version, order="library")
    return [candidate.performer_id for candidate in candidates[:max(1, int(limit))]]


def refresh_exclusions(conn, *, centroid_threshold: float = 0.60,
                       individual_threshold: float = 0.45) -> dict[str, Any]:
    """Rebuild the lookalike groups from the galleries stored right now."""
    galleries = load_ready_galleries(conn)
    if len(galleries) < 2:
        return {"galleries": len(galleries), "groups": 0, "stored_members": 0}
    performer_ids = [row[0] for row in galleries]
    centroids = np.asarray([row[2] for row in galleries], dtype=np.float32)
    photos = load_gallery_photos(conn, performer_ids)
    groups = build_groups(performer_ids, scored_pairs(performer_ids, centroids, photos),
                          centroid_threshold=centroid_threshold,
                          individual_threshold=individual_threshold)
    stored = store_exclusions(conn, groups, centroid_threshold=centroid_threshold,
                             individual_threshold=individual_threshold,
                             gallery_count=len(performer_ids))
    conn.commit()
    return {"galleries": len(performer_ids), "groups": len(groups), "stored_members": stored}


def build_batch(conn, *, extractor, client, limit: int, minimum_library_videos: int,
                apply: bool = True) -> dict[str, Any]:
    """Build the next galleries in the queue and report what each one did."""
    from sync.performer_reference_gallery import build_performer_reference_gallery

    model_version = str(getattr(extractor, "model_version", "") or "") or None
    ids = pending_gallery_ids(conn, model_version=model_version, limit=limit,
                              minimum_library_videos=minimum_library_videos)
    results = []
    for performer_id in ids:
        try:
            result = build_performer_reference_gallery(
                conn, performer_id, extractor, client, apply=apply)
        except Exception as exc:  # one unusable profile must not stop the batch
            conn.rollback()
            results.append({"performer_id": performer_id, "state": "failed",
                            "failure": type(exc).__name__})
            continue
        results.append({"performer_id": performer_id, "state": result.state,
                        "accepted_references": int(getattr(result, "accepted_references", 0))})
    return {"pending": len(ids), "results": results,
            "written": sum(1 for item in results if item["state"] == "written")}


def run_maintenance(conn, *, extractor, client, limit: int = DEFAULT_BATCH,
                    minimum_library_videos: int = DEFAULT_MINIMUM_VIDEOS,
                    refresh_audit: bool = True) -> dict[str, Any]:
    """One slice: build what is pending, then refresh the audit if it went stale."""
    batch = build_batch(conn, extractor=extractor, client=client, limit=limit,
                        minimum_library_videos=minimum_library_videos)
    staleness = audit_staleness(conn)
    refreshed = None
    if refresh_audit and staleness["stale"]:
        refreshed = refresh_exclusions(conn)
    return {"batch": batch, "audit_before": staleness, "audit_refresh": refreshed}
