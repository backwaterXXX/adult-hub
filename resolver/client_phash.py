"""Client-facing pHash operations shared by the v1 API and the legacy aliases.

The Desktop client owns no admin secret, so the three operations it needs
(generate, job status, thumbnail) are served from the client API surface at
``/api/v1/video-phash/*`` with a regular client session Bearer token.  The
0.8.4/0.8.5 aliases under ``/admin/api/v2/video-phash/*`` keep working through
the very same handlers so that an old client is never presented with a second
implementation that could drift.

Every read re-checks visibility for the authenticated account (canonical
duplicate resolution, hidden channel state, per-user hidden videos), because a
library switch or a sync run can withdraw a video between two poll cycles.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Request, Response

from common import db
from resolver import admin_v2_phash as phash_api
from resolver.admin_v2_errors import V2ErrorRoute
from resolver.catalog_user_state import hidden_video_condition
from resolver.client_catalog import (
    _build_visibility_conditions,
    _get_existing_tables,
    _get_table_columns,
)

logger = logging.getLogger(__name__)

# Legacy Desktop builds authenticate their media requests with an Emby header.
# It is accepted strictly as a *client* token, and only on the alias routes.
EMBY_TOKEN_HEADER = "X-Emby-Token"
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_LEGACY_ALIAS_PREFIX = "/admin/api/v2/video-phash/"
_LEGACY_ALIAS_OPERATIONS = {
    "generate": frozenset({"POST"}),
    "jobs": frozenset({"GET", "HEAD"}),
    "thumbnail": frozenset({"GET", "HEAD"}),
}


def is_legacy_alias_request(path: str, method: str) -> bool:
    """Return True for exactly the three client operations under the admin prefix.

    The admin surface keeps its own token protection; only these operations are
    exempted because they are authenticated by the client session instead.  The
    scope is intentionally narrow: one operation name, one HTTP method, and a
    single non-nested path segment for the job lookup.
    """
    cleaned = str(path or "").rstrip("/")
    if not cleaned.startswith(_LEGACY_ALIAS_PREFIX):
        return False
    operation, _, rest = cleaned[len(_LEGACY_ALIAS_PREFIX):].partition("/")
    methods = _LEGACY_ALIAS_OPERATIONS.get(operation)
    if methods is None or str(method or "").upper() not in methods:
        return False
    if operation == "jobs":
        return bool(rest) and "/" not in rest
    return not rest


def _request_tokens(request: Request, *, allow_emby_header: bool) -> tuple[str, bool]:
    """Return the client token and whether the headers contradicted each other."""
    scheme, _, credential = str(request.headers.get("authorization", "")).partition(" ")
    bearer = credential.strip() if scheme.lower() == "bearer" else ""
    emby = ""
    if allow_emby_header:
        emby = str(request.headers.get(EMBY_TOKEN_HEADER, "")).strip()
    if bearer and emby and bearer != emby:
        return "", True
    return (bearer or emby), False


async def _session(admin, request: Request, *, allow_emby_header: bool):
    """Resolve the client session, or return the error response to send."""
    token, conflict = _request_tokens(request, allow_emby_header=allow_emby_header)
    if conflict:
        return None, admin.JSONResponse(
            {"error": "Conflicting authentication headers."}, status_code=400,
        )
    user = await phash_api._authorized_user(admin, token)
    return user, None


def _lookup_visible(conn, user_id: str, video_id: str) -> bool:
    """Apply the catalog visibility contract to one video for one account."""
    if not video_id:
        return False
    tables = _get_existing_tables(conn)
    if "videos" not in tables:
        return False
    conditions, params = _build_visibility_conditions(
        tables, _get_table_columns(conn, "videos"), table_alias="v", conn=conn,
    )
    hidden, hidden_params = hidden_video_condition(tables, user_id)
    sql = (
        "SELECT 1 FROM videos v WHERE v.id=%s AND v.provider='telegram'"
        + "".join(f" AND ({condition})" for condition in conditions)
        + f" AND ({hidden})"
    )
    row = conn.execute(sql, [video_id, *params, *hidden_params]).fetchone()
    return row is not None


def _already_computed(conn, video_id: str, decoder_profile: str) -> bool:
    try:
        current = conn.execute(
            "SELECT fingerprint,generator_version FROM video_phash_provenance WHERE video_id=%s",
            (video_id,),
        ).fetchone()
        thumbnail = conn.execute(
            "SELECT 1 FROM video_phash_thumbnails WHERE video_id=%s", (video_id,),
        ).fetchone()
    except Exception:
        logger.debug("Could not read pHash provenance", exc_info=True)
        return False
    return bool(
        current and thumbnail
        and current[1] == phash_api.PHASH_ALGORITHM_VERSION + ":" + decoder_profile
        and phash_api._HASH.fullmatch(str(current[0] or ""))
    )


def _video_state(admin, user_id: str, video_id: str, decoder_profile: str) -> tuple[bool, bool]:
    """Return (visible, already_computed) for a generate request."""
    if not phash_api._VIDEO_ID.fullmatch(str(video_id or "")):
        return False, False
    conn = db.connect(admin.HUB_DB_URL)
    try:
        if not _lookup_visible(conn, user_id, video_id):
            return False, False
        return True, _already_computed(conn, video_id, decoder_profile)
    finally:
        conn.close()


class VideoNotVisible(Exception):
    """The account may not see this video, so the sprite does not exist for it."""


def _thumbnail_for(admin, user_id: str, video_id: str) -> bytes | None:
    """Return the stored sprite for a video the account may currently see."""
    conn = db.connect(admin.HUB_DB_URL)
    try:
        visible = _lookup_visible(conn, user_id, video_id)
    finally:
        conn.close()
    if not visible:
        raise VideoNotVisible
    image = phash_api._read_thumbnail(admin, video_id)
    if image is not None:
        return image
    # An older client may still hold a pre-duplicate-resolution identifier.
    from resolver.desktop_api import _resolve_canonical_video_id

    conn = db.connect(admin.HUB_DB_URL)
    try:
        canonical = _resolve_canonical_video_id(conn, video_id)
    finally:
        conn.close()
    if canonical and canonical != video_id:
        return phash_api._read_thumbnail(admin, canonical)
    return None


def _read_visible_job(admin, user_id: str, job_id: str) -> dict | None:
    """Return a job whose video the account may still see.

    The task belongs to the server, not to the account that triggered it: pHash
    jobs are de-duplicated per video, so a second account watching the same film
    must be able to observe the very same job instead of being told it vanished.
    The security boundary is the video, which is re-checked on every read; the
    DTO carries no account identifier (``common.phash_jobs._public_job`` drops the
    submitter), so nothing personal is disclosed.
    """
    from common.phash_jobs import read_job

    job = read_job(admin.HUB_DB_URL, job_id)
    if job is None:
        return None
    conn = db.connect(admin.HUB_DB_URL)
    try:
        if not _lookup_visible(conn, user_id, str(job.get("video_id") or "")):
            return None
    finally:
        conn.close()
    job.update(_deferral_fields(job, datetime.now(timezone.utc)))
    return job


def _as_datetime(value: object) -> datetime | None:
    """Read a timestamp whatever the database layer hands back.

    The hub's ``db`` wrapper returns ``timestamptz`` columns as Unix epoch seconds,
    while other paths may give an aware ``datetime`` or an ISO string.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if abs(value) > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _deferral_fields(job: dict, now: datetime) -> dict:
    """Describe a server-side deferral without inventing data the server lacks.

    A job deferred by the daily transfer budget or by an active playback stays
    ``queued`` with a future ``available_at``; nothing is failed and nothing is
    dropped.  Only a queued job with a readable future timestamp gets the
    optional fields, so a client that ignores them keeps polling as before.
    """
    if str(job.get("state") or "") != "queued":
        return {"deferred": False}
    available_at = _as_datetime(job.get("available_at"))
    if available_at is None:
        return {"deferred": False}
    seconds = math.ceil((available_at - now).total_seconds())
    if seconds <= 0:
        return {"deferred": False}
    return {"deferred": True, "retry_after_seconds": seconds}


def register_routes(router, admin, *, prefix: str, allow_emby_header: bool) -> None:  # noqa: C901
    """Register the three client operations under ``prefix``."""
    base = prefix.rstrip("/")

    @router.post(f"{base}/generate")
    async def generate_phash(request: Request):
        """Durably enqueue Stash-compatible pHash and thumbnail generation."""
        if not phash_api._phash_upload_enabled():
            return admin.JSONResponse({"error": "Fingerprint generation is disabled."}, status_code=404)
        user, error = await _session(admin, request, allow_emby_header=allow_emby_header)
        if error is not None:
            return error
        if user is None:
            return admin.JSONResponse({"error": "Unauthorized."}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            logger.debug("Ignored exception in generate_phash", exc_info=True)
            return admin.JSONResponse({"error": "Invalid generation request."}, status_code=400)
        if not phash_api._valid_generate_request(body):
            return admin.JSONResponse({"error": "Invalid generation request."}, status_code=400)
        if phash_api._SERVER_PROFILE not in phash_api._accepted_profiles():
            return admin.JSONResponse({"error": "Server pHash generation is not enabled."}, status_code=404)
        video_id = body["video_id"]
        try:
            from common import phash_jobs

            user_id = str(user["user_id"])
            visible, _already = await asyncio.to_thread(
                _video_state, admin, user_id, video_id, phash_api._SERVER_PROFILE,
            )
            if not visible:
                return admin.JSONResponse({"error": "Video not found."}, status_code=404)
            result = await asyncio.to_thread(
                phash_jobs.enqueue, admin.HUB_DB_URL,
                video_id=video_id, duration_us=body["duration_us"],
                algorithm_version=phash_api.PHASH_ALGORITHM_VERSION,
                decoder_profile=phash_api._SERVER_PROFILE, user_id=user_id,
            )
            return phash_api._generate_response(admin, result)
        except Exception:
            logger.exception("Could not enqueue client pHash generation")
            return admin.JSONResponse(
                {"error": "Could not queue video fingerprint generation."}, status_code=503,
            )

    @router.get(f"{base}/jobs/{{job_id}}")
    async def get_phash_job(request: Request, job_id: str):
        if not phash_api._phash_upload_enabled():
            return admin.JSONResponse({"error": "Fingerprint generation is disabled."}, status_code=404)
        user, error = await _session(admin, request, allow_emby_header=allow_emby_header)
        if error is not None:
            return error
        if user is None:
            return admin.JSONResponse({"error": "Unauthorized."}, status_code=401)
        if not _JOB_ID.fullmatch(job_id):
            return admin.JSONResponse({"error": "Task not found."}, status_code=404)
        try:
            job = await asyncio.to_thread(_read_visible_job, admin, str(user["user_id"]), job_id)
        except Exception:
            logger.warning("Request failed in get_phash_job", exc_info=True)
            return admin.JSONResponse({"error": "Could not load pHash task."}, status_code=503)
        if job is None:
            return admin.JSONResponse({"error": "Task not found."}, status_code=404)
        return {"ok": True, "job": job}

    @router.get(f"{base}/thumbnail")
    async def get_phash_thumbnail(request: Request, video_id: str):
        if not phash_api._phash_upload_enabled():
            return admin.JSONResponse({"error": "Fingerprint generation is disabled."}, status_code=404)
        user, error = await _session(admin, request, allow_emby_header=allow_emby_header)
        if error is not None:
            return error
        if user is None:
            return admin.JSONResponse({"error": "Unauthorized."}, status_code=401)
        if not phash_api._VIDEO_ID.fullmatch(video_id):
            return admin.JSONResponse({"error": "Video not found."}, status_code=404)
        try:
            image = await asyncio.to_thread(_thumbnail_for, admin, str(user["user_id"]), video_id)
        except VideoNotVisible:
            # Match the catalog: a video the account cannot see does not exist.
            return admin.JSONResponse({"error": "Video not found."}, status_code=404)
        except Exception:
            logger.warning("Request failed in get_phash_thumbnail", exc_info=True)
            return admin.JSONResponse({"error": "Thumbnail service unavailable."}, status_code=503)
        if image is None:
            return admin.JSONResponse({"error": "Thumbnail not found."}, status_code=404)
        return Response(
            content=image, media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )


def build_client_router(admin) -> APIRouter:
    """The 0.8.6 client surface: ``/api/v1/video-phash/*``."""
    router = APIRouter(route_class=V2ErrorRoute)
    register_routes(router, admin, prefix="/api/v1/video-phash", allow_emby_header=False)
    return router


def mount_client_phash_api(app, admin) -> None:
    """Mount the client pHash surface independently of the Desktop API flag.

    pHash stays an optional feature (``PHASH_UPLOAD_ENABLED``); the route being
    present is not a feature switch, so it must not depend on
    ``ADULT_HUB_ENABLE_DESKTOP_API``.
    """
    app.include_router(build_client_router(admin))
