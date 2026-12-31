"""Desktop-first API integration slice for Adult Hub Client API v1.

Provides:
- Honest Desktop version and capability discovery (/api/v1/version)
- Authenticated login and single-use refresh token rotation (/api/v1/auth/login, /api/v1/auth/refresh, /api/v1/auth/revoke)
- TV device pairing flow (/api/v1/auth/pair/init, /api/v1/auth/pair/status)
- Authenticated read-only catalog queries:
  - GET /api/v1/catalog/videos (canonical browse and search with filtering)
  - GET /api/v1/catalog/videos/{video_id} (canonical detail with alias resolution)
  - GET /api/v1/catalog/channels (registered Telegram channels catalog)
  - GET /api/v1/catalog/channels/{channel_id} (channel detail)
- Zero metadata leaks: no local filesystem paths or raw Telegram URLs/credentials,
  no internal admin audit fields, no is_admin exposure in client models
- Strict Cache-Control: private, no-store on sensitive endpoints and error paths
- Actual bounded pre-auth HTTP body reads (max 32 KB) and typed string enforcement
- Explicit auth response fields and structured typed DTOs
- One canonical production DB selector and explicit scoped test injection (isolated factory)
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import datetime
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import JSONResponse

from common import db
from common.app_version import __version__ as APP_VERSION
from common.config import parse_bool
from common.client_auth.service import (
    MAX_DEVICE_ID_LEN,
    MAX_DEVICE_NAME_LEN,
    MAX_PASSWORD_LEN,
    MAX_USERNAME_LEN,
    AuthenticationFailed,
    BoundedValidationError,
    RateLimitExceeded,
    _safe_hash_token,
    _validate_bounds,
    _validate_optional_string,
    authenticate_by_password,
    refresh_session_token,
    revoke_session_token,
    verify_access_token,
)
from resolver import artwork_derivatives
from resolver.playback_advice_scope import advice_session, unbound_advice_fields
from resolver.playback_attempts import record_playback_attempt
from resolver.usage_stats import (
    KIND_PLAYBACK,
    KIND_PREWARM,
    bind_playback_session_id,
    client_from_request,
    record_playback_progress_event,
    record_playback_quality_event,
    record_stream_usage,
    record_usage_event,
)
from resolver.catalog_discovery import invalidate_discovery_cache
from resolver.catalog_user_state import lookup_hidden_ids
from resolver.desktop_streaming import (
    _build_playback_descriptor,
    _fetch_telegram_variants,
    _get_stream_candidate_ids,
    _is_video_visible_and_playable,
    _parse_play_id,
)
from resolver.desktop_artwork import (
    _ALLOWED_ARTWORK_ENTITIES,
    _artwork_error_response,
    _artwork_file_etag,
    _artwork_kind_or_error,
    _artwork_not_modified_response,
    _artwork_success_response,
    _locate_artwork_file,
    _resolve_artwork_asset,
    _validate_artwork_id,
    _validate_artwork_width,
)
from resolver.client_catalog import (
    normalize_quality_filter,
    query_catalog_categories,
    query_catalog_channel_detail,
    query_catalog_channels,
    query_catalog_performer_detail,
    query_catalog_performers,
    query_catalog_studios,
    query_catalog_tags,
    query_catalog_video_detail,
    query_catalog_videos,
    query_similar_videos,
    _get_existing_tables,
)

logger = logging.getLogger("adult_hub.desktop_api")

router = APIRouter(tags=["Desktop API"])

MAX_AUTH_BODY_BYTES: int = 32 * 1024  # 32 KB maximum pre-auth payload size
_RENDITION_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_\-\.]{1,64}$")


# ---------------------------------------------------------------------------
# Structured Typed DTOs for Auth Responses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClientUserDTO:
    """Safe user profile representation strictly omitting is_admin and sensitive fields."""

    id: str
    username: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
        }


@dataclass(frozen=True)
class AuthLoginResponseDTO:
    """Explicit wire format for successful password login."""

    access_token: str
    token_type: str
    expires_in: int
    refresh_token: str
    user: ClientUserDTO

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_in": self.expires_in,
            "refresh_token": self.refresh_token,
            "user": self.user.to_dict(),
        }


@dataclass(frozen=True)
class AuthRefreshResponseDTO:
    """Explicit wire format for successful single-use token rotation."""

    access_token: str
    token_type: str
    expires_in: int
    refresh_token: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_in": self.expires_in,
            "refresh_token": self.refresh_token,
        }


@dataclass(frozen=True)
class AuthRevokeResponseDTO:
    """Explicit wire format for successful session revocation."""

    revoked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "revoked": self.revoked,
        }


@dataclass(frozen=True)
class PlaybackRenditionDTO:
    """Safe pre-existing Direct Play rendition choices strictly omitting Telegram URLs and upstream credentials."""

    id: str
    label: str
    mime_type: str | None
    file_size_bytes: int | None
    width: int | None
    height: int | None
    is_default: bool
    stream_path: str
    # The container mime says nothing about the codec inside it: a browser
    # accepts video/mp4 and then fails to decode an MPEG-4 Part 2 film. Null
    # means "not probed yet", never "playable anywhere".
    codec: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "mime_type": self.mime_type or "video/mp4",
            "file_size_bytes": self.file_size_bytes,
            "width": self.width,
            "height": self.height,
            "is_default": self.is_default,
            "stream_path": self.stream_path,
            "codec": self.codec,
        }


@dataclass(frozen=True)
class PlaybackDescriptorDTO:
    """Safe client-facing playback descriptor exposing only canonical ID, safe media metadata, and same-origin stream path."""

    video_id: str
    stream_path: str
    renditions: list[PlaybackRenditionDTO]
    mime_type: str | None = None
    duration_seconds: float | None = None
    file_size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    sources: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "stream_path": self.stream_path,
            "mime_type": self.mime_type or "video/mp4",
            "duration_seconds": self.duration_seconds,
            "file_size_bytes": self.file_size_bytes,
            "width": self.width,
            "height": self.height,
            "renditions": [r.to_dict() for r in self.renditions],
            "sources": self.sources or [],
        }


@dataclass(frozen=True)
class WatchProgressDTO:
    """Explicit wire format for user watch progress matching WatchProgressDto schema."""

    video_id: str
    position_seconds: int
    duration_seconds: int
    played_percentage: float
    is_played: bool
    last_watched_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "position_seconds": self.position_seconds,
            "duration_seconds": self.duration_seconds,
            "played_percentage": self.played_percentage,
            "is_played": self.is_played,
            "last_watched_at": self.last_watched_at,
        }


# ---------------------------------------------------------------------------
# Canonical Database Selector & Explicit Scoped Test Injection
# ---------------------------------------------------------------------------


def _canonical_production_db_url() -> str | None:
    """One canonical production DB selector matching Resolver HUB_DB_URL."""
    from resolver import admin as admin_module

    return (
        getattr(admin_module, "HUB_DB_URL", None)
        or (os.getenv("DATABASE_URL") or os.getenv("STANDALONE_DATABASE_URL") or "").strip()
        or None
    )


def _db_connection_for_app(app: Any) -> db.Connection:
    """Acquire a connection without crossing an isolated app's DB scope."""
    app_state = getattr(app, "state", None)
    if app_state is not None:
        if hasattr(app_state, "db_url"):
            explicit_url = app_state.db_url
            if explicit_url:
                return db.connect(explicit_url)
            raise RuntimeError("Database connection not configured for isolated test app")
        if getattr(app_state, "isolated_desktop_app", False):
            raise RuntimeError("Database connection not configured for isolated test app")

    url = _canonical_production_db_url()
    if url:
        # The long-running API reuses sessions; explicit test URLs above keep a
        # plain connection so a test database can be dropped between cases.
        return db.pooled_connect(url)
    raise RuntimeError("Canonical database URL is not configured")


def _db_connection(request: Request) -> db.Connection:
    """Acquire a database connection via explicit scoped test injection or canonical production selector.

    Isolated test apps without an explicitly configured db_url are strictly prevented
    from implicitly falling back to production connections.
    """
    return _db_connection_for_app(getattr(request, "app", None))


async def _run_in_thread(func, *args, **kwargs):
    """Run synchronous blocking DB queries and CPU-bound scrypt hashing off the asyncio event loop."""
    started = time.perf_counter()
    result = await asyncio.to_thread(func, *args, **kwargs)
    elapsed = time.perf_counter() - started
    if elapsed >= 0.3:
        logger.warning(
            "slow API task %s took %.0f ms",
            getattr(func, "__name__", "callable"),
            elapsed * 1000.0,
        )
    return result


def _extract_client_ip(request: Request) -> str:
    """Extract client peer IP using exclusively the ASGI peer address."""
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def _api_response(
    data: dict[str, Any],
    status_code: int = 200,
    cache_control: str = "private, no-store",
) -> JSONResponse:
    """Helper to return JSON response with specified caching headers."""
    return JSONResponse(
        content=data,
        status_code=status_code,
        headers={"Cache-Control": cache_control},
    )


def _auth_validation_error_response(exc: Exception) -> JSONResponse:
    """Map an AuthenticationFailed to a 401 response and any other auth or validation error to a 400."""
    if isinstance(exc, AuthenticationFailed):
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
    return _api_response(
        {"error": msg},
        status_code=status.HTTP_400_BAD_REQUEST,
        cache_control="private, no-store",
    )


async def _read_bounded_body(request: Request, max_bytes: int = MAX_AUTH_BODY_BYTES) -> bytes:
    """Read request body up to max_bytes.

    Rejects payloads exceeding max_bytes with BoundedValidationError.
    """
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            cl: int | None = int(content_length)
        except (ValueError, TypeError):
            cl = None
        if cl is not None and cl > max_bytes:
            raise BoundedValidationError(f"Request body exceeds maximum size of {max_bytes} bytes")

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise BoundedValidationError(f"Request body exceeds maximum size of {max_bytes} bytes")
    return bytes(body)


async def _parse_json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Parse request body and guarantee it is a bounded JSON object (dict)."""
    try:
        raw_body = await _read_bounded_body(request, max_bytes=MAX_AUTH_BODY_BYTES)
    except BoundedValidationError as exc:
        return None, _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception:
        return None, _api_response(
            {"error": "Failed to read request body"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    if not raw_body or not raw_body.strip():
        return None, _api_response(
            {"error": "Request body must be a valid JSON object"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return None, _api_response(
            {"error": "Request body must be a valid JSON object"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    if not isinstance(data, dict):
        return None, _api_response(
            {"error": "Request body must be a JSON object"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    return data, None


def _require_typed_str(val: Any, field_name: str) -> str:
    """Enforce that a required input value is strictly a string type."""
    if not isinstance(val, str):
        raise BoundedValidationError(f"{field_name} must be a string")
    return val


def _optional_typed_str(val: Any, field_name: str) -> str | None:
    """Enforce that an optional input value is strictly a string or None."""
    if val is None:
        return None
    if not isinstance(val, str):
        raise BoundedValidationError(f"{field_name} must be a string")
    return val


def _clean_str_filter(val: Any, name: str, max_len: int = 255) -> str | None:
    """Validate and clean an optional string query parameter, rejecting NUL bytes and oversized inputs."""
    if val is None:
        return None
    if not isinstance(val, str):
        raise BoundedValidationError(f"{name} must be a string")
    if "\x00" in val:
        raise BoundedValidationError(f"{name} must not contain NUL bytes")
    stripped = val.strip()
    if not stripped:
        return None
    if len(stripped) > max_len:
        raise BoundedValidationError(f"{name} exceeds maximum length of {max_len}")
    return stripped


def _extract_bearer_token(request: Request) -> str:
    """Extract and validate Bearer token from Authorization header before opening DB connections."""
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationFailed("Authorization Bearer token required")
    return token.strip()


def _verify_client_session(conn: db.Connection, token: str) -> dict[str, Any]:
    """Validate Bearer access token against client_sessions and client_users.

    Raises AuthenticationFailed on invalid, expired, or revoked tokens.
    Strictly omits is_admin in client session representations.
    """
    session = verify_access_token(conn, token)
    if not session:
        raise AuthenticationFailed("Invalid or expired access token")
    return session


# ---------------------------------------------------------------------------
# Discovery Endpoint
# ---------------------------------------------------------------------------


def _client_phash_enabled() -> bool:
    """Report the pHash feature flag without failing discovery if env parsing breaks."""
    try:
        from resolver.admin_v2_phash import _phash_upload_enabled

        return bool(_phash_upload_enabled())
    except Exception:
        logger.debug("Could not resolve pHash feature state", exc_info=True)
        return False


@router.get("/api/v1/version")
async def get_version_discovery() -> JSONResponse:
    """Desktop-oriented discovery endpoint advertising implemented v1 capabilities."""
    discovery = {
        "api_version": "1.0.0",
        "supported_versions": ["1.0.0"],
        "server_version": APP_VERSION,
        "status": "ok",
        "capabilities": {
            "desktop_api": True,
            "tv_pairing": True,
            "direct_play": True,
            "user_state": True,
            "similar_videos": True,
            "transcoding": False,
            # Additive 0.8.6 hints: the client uses them to confirm server support
            # before it sends metrics_version=2 or the v1 pHash routes.
            "video_phash": _client_phash_enabled(),
            "playback_quality_metrics_version": PLAYBACK_QUALITY_METRICS_VERSION,
            # A player may only send in-playback samples once this is advertised: an
            # older resolver has no table for them, and its one-row-per-session insert
            # would keep the first sample and drop the final report that follows it.
            "playback_quality_progress": PLAYBACK_QUALITY_PROGRESS_VERSION,
            "adaptive_buffering": True,
            "session_diagnostics": True,
        },
        "endpoints": {
            "auth": "/api/v1/auth",
            "catalog": "/api/v1/catalog",
            "channels": "/api/v1/catalog/channels",
            "playback": "/api/v1/playback",
            "user": "/api/v1/user",
            "artwork": "/api/v1/artwork",
            "video_phash": "/api/v1/video-phash",
        },
    }
    return _api_response(discovery, status_code=200, cache_control="public, max-age=300")


# ---------------------------------------------------------------------------
# Authentication Endpoints (Password & Token Rotation Only - No Pairing)
# ---------------------------------------------------------------------------


@router.post("/api/v1/auth/login")
async def post_login(request: Request) -> JSONResponse:
    """Authenticate with username and password, issuing short-lived access and refresh tokens."""
    if request.query_params:
        return _api_response(
            {"error": "Query parameters are strictly prohibited on authentication endpoints."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    payload, err_resp = await _parse_json_object(request)
    if err_resp:
        return err_resp

    raw_username = payload.get("username")
    raw_password = payload.get("password")
    raw_device_name = payload.get("device_name")
    raw_device_id = payload.get("device_id")
    client_ip = _extract_client_ip(request)

    try:
        username = _require_typed_str(raw_username, "username")
        password = _require_typed_str(raw_password, "password")
        _validate_bounds(username, "Username", 1, MAX_USERNAME_LEN)
        _validate_bounds(password, "Password", 1, MAX_PASSWORD_LEN)
        device_name = _validate_optional_string(
            _optional_typed_str(raw_device_name, "device_name"),
            "device_name",
            MAX_DEVICE_NAME_LEN,
        )
        device_id = _validate_optional_string(
            _optional_typed_str(raw_device_id, "device_id"),
            "device_id",
            MAX_DEVICE_ID_LEN,
        )
    except BoundedValidationError as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            return authenticate_by_password(
                conn,
                username=username,
                password=password,
                device_name=device_name or "",
                device_id=device_id or "",
                client_ip=client_ip,
            )
        finally:
            conn.close()

    try:
        result = await _run_in_thread(_execute)
        user_info = result.get("user") or {}
        user_dto = ClientUserDTO(
            id=str(user_info.get("id", "")),
            username=str(user_info.get("username", "")),
        )
        response_dto = AuthLoginResponseDTO(
            access_token=str(result["access_token"]),
            token_type=str(result.get("token_type", "Bearer")),
            expires_in=int(result.get("expires_in", 900)),
            refresh_token=str(result["refresh_token"]),
            user=user_dto,
        )
        return _api_response(
            response_dto.to_dict(),
            status_code=status.HTTP_200_OK,
            cache_control="private, no-store",
        )
    except RateLimitExceeded as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            cache_control="private, no-store",
        )
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except BoundedValidationError as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error during desktop login: %s", exc)
        return _api_response(
            {"error": "Authentication failed"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


def _refresh_token_from_payload(payload: dict[str, Any]) -> tuple[str | None, JSONResponse | None]:
    """Validate the refresh_token payload field, returning the token or a 400 response."""
    raw_token = payload.get("refresh_token")
    if raw_token is None or raw_token == "":
        return None, _api_response(
            {"error": "refresh_token is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    try:
        refresh_token = _require_typed_str(raw_token, "refresh_token")
        _safe_hash_token(refresh_token, name="refresh_token")
    except BoundedValidationError as exc:
        return None, _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    return refresh_token, None


@router.post("/api/v1/auth/refresh")
async def post_refresh(request: Request) -> JSONResponse:
    """Rotate single-use refresh token and issue new access token."""
    if request.query_params:
        return _api_response(
            {"error": "Query parameters are strictly prohibited on authentication endpoints."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    payload, err_resp = await _parse_json_object(request)
    if err_resp:
        return err_resp

    refresh_token, err_resp = _refresh_token_from_payload(payload)
    if err_resp:
        return err_resp

    def _execute():
        conn = _db_connection(request)
        try:
            return refresh_session_token(conn, refresh_token)
        finally:
            conn.close()

    try:
        result = await _run_in_thread(_execute)
        response_dto = AuthRefreshResponseDTO(
            access_token=str(result["access_token"]),
            token_type=str(result.get("token_type", "Bearer")),
            expires_in=int(result.get("expires_in", 900)),
            refresh_token=str(result["refresh_token"]),
        )
        return _api_response(
            response_dto.to_dict(),
            status_code=status.HTTP_200_OK,
            cache_control="private, no-store",
        )
    except RateLimitExceeded as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            cache_control="private, no-store",
        )
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except BoundedValidationError as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error during desktop token refresh: %s", exc)
        return _api_response(
            {"error": "Token refresh failed"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.post("/api/v1/auth/revoke")
async def post_revoke(request: Request) -> JSONResponse:
    """Explicitly revoke a session family."""
    if request.query_params:
        return _api_response(
            {"error": "Query parameters are strictly prohibited on authentication endpoints."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    payload, err_resp = await _parse_json_object(request)
    if err_resp:
        return err_resp

    raw_token = payload.get("refresh_token")
    if raw_token is None or raw_token == "":
        return _api_response(
            {"error": "refresh_token is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    try:
        refresh_token = _require_typed_str(raw_token, "refresh_token")
        _safe_hash_token(refresh_token, name="refresh_token")
    except BoundedValidationError as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            revoke_session_token(conn, refresh_token)
        finally:
            conn.close()

    try:
        await _run_in_thread(_execute)
        response_dto = AuthRevokeResponseDTO(revoked=True)
        return _api_response(
            response_dto.to_dict(),
            status_code=status.HTTP_200_OK,
            cache_control="private, no-store",
        )
    except BoundedValidationError as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except AuthenticationFailed:
        return _api_response(
            {"error": "Invalid or expired token"},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.warning("Revocation failed: %s", exc)
        return _api_response(
            {"error": "Failed to revoke token"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


# ---------------------------------------------------------------------------
# TV Device Pairing Endpoints
# ---------------------------------------------------------------------------

from resolver.pairing_routes import pairing_router  # noqa: E402

router.include_router(pairing_router)


# ---------------------------------------------------------------------------
# Authenticated Read-Only Catalog Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/v1/catalog/videos")
async def get_catalog_videos(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    sort: str = Query("latest"),
    direction: str | None = Query(None),
    channel_id: str | None = None,
    channel: str | None = None,
    q: str | None = None,
    category: str | None = None,
    tag: str | None = None,
    studio: str | None = None,
    performer: str | None = None,
    performer_id: str | None = None,
    min_duration: int | None = Query(None, ge=0),
    max_duration: int | None = Query(None, ge=0),
    quality: str | None = Query(
        None,
        description="Quality tier filter: low, medium or high, comma separated for several.",
    ),
    is_favorite: bool | None = Query(None),
    hidden_only: bool = False,
    unwatched_only: bool = False,
    watched_only: bool = False,
    year: int | None = Query(None, ge=1900, le=2100),
    min_height: int | None = Query(None, ge=1, le=8640),
    recent_days: int | None = Query(None, ge=1, le=3650),
    seed: str | None = Query(None, max_length=64),
    refresh: bool = False,
    exclude_video_id: str | None = None,
) -> JSONResponse:
    """Browse and search canonical catalog videos with deterministic sorting and filtering."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            user_id = session.get("user_id") if isinstance(session, dict) else None

            if sort not in {"latest", "title", "duration", "random", "last_watched"}:
                raise BoundedValidationError("Invalid sort parameter. Must be 'latest', 'title', 'duration', 'random', or 'last_watched'.")

            clean_direction = direction.lower().strip() if direction is not None else None
            if clean_direction is not None and clean_direction not in {"asc", "desc"}:
                raise BoundedValidationError("Invalid direction parameter. Must be 'asc' or 'desc'.")

            # Validate the tiers before touching the catalog, so a typo comes
            # back as 400 instead of an empty page.
            normalize_quality_filter(quality)

            clean_channel_id = _clean_str_filter(channel_id, "channel_id")
            clean_channel = _clean_str_filter(channel, "channel")
            clean_q = _clean_str_filter(q, "q")
            clean_category = _clean_str_filter(category, "category")
            clean_tag = _clean_str_filter(tag, "tag")
            clean_studio = _clean_str_filter(studio, "studio")
            # `performer` is a display-name filter (contract: name match); `performer_id` is a canonical ID or name: fallback.
            clean_performer_name = _clean_str_filter(performer, "performer")
            clean_performer_id = _clean_str_filter(performer_id, "performer_id")
            if clean_performer_name is not None:
                clean_performer = f"name:{clean_performer_name}"
            else:
                clean_performer = clean_performer_id

            result = query_catalog_videos(
                conn,
                q=clean_q,
                channel_id=clean_channel_id,
                channel=clean_channel,
                category=clean_category,
                tag=clean_tag,
                studio=clean_studio,
                performer_id=clean_performer,
                min_duration=min_duration,
                max_duration=max_duration,
                quality=quality,
                year=year,
                min_height=min_height,
                recent_days=recent_days,
                sort=sort,
                direction=clean_direction,
                offset=offset,
                limit=limit,
                user_id=user_id,
                is_favorite=is_favorite,
                hidden_only=hidden_only,
                unwatched_only=unwatched_only,
                watched_only=watched_only,
                seed=_clean_str_filter(seed, "seed"),
                refresh=refresh,
                exclude_video_id=(
                    _resolve_canonical_video_id(conn, _validate_progress_video_id(exclude_video_id))
                    if exclude_video_id is not None else None
                ),
            )
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog videos: %s", exc)
        return _api_response(
            {"error": "Failed to query catalog videos"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/discover")
async def get_catalog_discover(
    request: Request,
    limit_per_section: int = Query(12, ge=4, le=24),
    seed: str | None = Query(None, max_length=64),
    refresh: bool = False,
) -> JSONResponse:
    """Return curated, cross-deduplicated home discovery sections."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        from resolver.catalog_discovery import query_discovery_sections

        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            user_id = session.get("user_id") if isinstance(session, dict) else None
            return query_discovery_sections(
                conn,
                user_id=user_id,
                limit_per_section=limit_per_section,
                seed=_clean_str_filter(seed, "seed"),
                refresh=refresh,
            )
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)
    except Exception as exc:
        logger.exception("Unexpected error querying discovery sections: %s", exc)
        return _api_response(
            {"error": "Failed to query discovery sections"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


def _fetch_video_detail(request: Request, token: str, clean_vid: str) -> dict[str, Any] | None:
    """Load the video detail payload for an authenticated caller, or None when the video is missing."""
    conn = _db_connection(request)
    try:
        session = _verify_client_session(conn, token)
        user_id = session.get("user_id") if isinstance(session, dict) else None
        item = query_catalog_video_detail(conn, clean_vid, user_id=user_id)
        if item is None:
            return None
        payload = item.to_dict()
        if lookup_hidden_ids(conn, _get_existing_tables(conn), user_id, [item.id]):
            payload["user_state"] = {**(payload.get("user_state") or {}), "is_hidden": True}
        return payload
    finally:
        conn.close()


@router.get("/api/v1/catalog/videos/{video_id}/similar")
async def get_similar_videos(request: Request, video_id: str, limit: int = Query(12, ge=1, le=24)) -> JSONResponse:
    try:
        token = _extract_bearer_token(request)
        clean_vid = _clean_str_filter(video_id, "video_id")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    def _execute():
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            items = query_similar_videos(conn, clean_vid, user_id=session["user_id"], limit=limit)
            return None if items is None else {"items": [item.to_dict() for item in items]}
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        if data is None:
            return _api_response({"error": "Video not found"}, status_code=404, cache_control="private, no-store")
        return _api_response(data, status_code=200, cache_control="private, no-store")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)
    except Exception:
        logger.exception("Unexpected error querying similar videos")
        return _api_response({"error": "Failed to query similar videos"}, status_code=500, cache_control="private, no-store")


@router.get("/api/v1/catalog/videos/{video_id}")
async def get_catalog_video_detail(request: Request, video_id: str) -> JSONResponse:
    """Query video details by canonical ID, resolving duplicate merge aliases."""
    try:
        token = _extract_bearer_token(request)
        clean_vid = _clean_str_filter(video_id, "video_id")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    if not clean_vid:
        return _api_response(
            {"error": "video_id is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    try:
        data = await _run_in_thread(_fetch_video_detail, request, token, clean_vid)
        if data is None:
            return _api_response(
                {"error": "Video not found"},
                status_code=status.HTTP_404_NOT_FOUND,
                cache_control="private, no-store",
            )
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)
    except Exception as exc:
        logger.exception("Unexpected error querying catalog video detail: %s", exc)
        return _api_response(
            {"error": "Failed to query video detail"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/channels")
async def get_catalog_channels(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    sort: str = Query("title"),
    q: str | None = None,
    direction: str | None = None,
) -> JSONResponse:
    """Browse registered Telegram channels catalog with active video counts."""
    if sort not in {"title", "video_count", "latest"}:
        return _api_response(
            {"error": "Invalid sort parameter. Must be 'title', 'video_count', or 'latest'."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    if direction is not None and direction not in {"asc", "desc"}:
        return _api_response({"error": "Invalid direction parameter."}, status_code=400, cache_control="private, no-store")

    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)
            result = query_catalog_channels(
                conn,
                sort=sort,
                q=_clean_str_filter(q, "q"),
                direction=direction,
                offset=offset,
                limit=limit,
            )
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog channels: %s", exc)
        return _api_response(
            {"error": "Failed to query channels"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


def _fetch_channel_detail(request: Request, token: str, clean_cid: str) -> dict[str, Any] | None:
    """Load the channel detail payload for an authenticated caller, or None when the channel is missing."""
    conn = _db_connection(request)
    try:
        _verify_client_session(conn, token)
        item = query_catalog_channel_detail(conn, clean_cid)
        if item is None:
            return None
        return item.to_dict()
    finally:
        conn.close()


@router.get("/api/v1/catalog/channels/{channel_id}")
async def get_catalog_channel_detail(request: Request, channel_id: str) -> JSONResponse:
    """Query channel details and active video counts by channel ID."""
    try:
        token = _extract_bearer_token(request)
        clean_cid = _clean_str_filter(channel_id, "channel_id")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    if not clean_cid:
        return _api_response(
            {"error": "channel_id is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    try:
        data = await _run_in_thread(_fetch_channel_detail, request, token, clean_cid)
        if data is None:
            return _api_response(
                {"error": "Channel not found"},
                status_code=status.HTTP_404_NOT_FOUND,
                cache_control="private, no-store",
            )
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)
    except Exception as exc:
        logger.exception("Unexpected error querying channel detail: %s", exc)
        return _api_response(
            {"error": "Failed to query channel detail"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/categories")
async def get_catalog_categories(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    q: str | None = None,
) -> JSONResponse:
    """List video categories with bounded pagination and distinct movie counts."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)
            clean_q = _clean_str_filter(q, "q")
            result = query_catalog_categories(conn, q=clean_q, offset=offset, limit=limit)
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog categories: %s", exc)
        return _api_response(
            {"error": "Failed to query categories"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/studios")
async def get_catalog_studios(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    q: str | None = None,
    sort: str = Query("video_count"),
    direction: str | None = None,
) -> JSONResponse:
    """List studios with bounded pagination and distinct movie counts."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)
            clean_q = _clean_str_filter(q, "q")
            if sort not in {"name", "video_count"}:
                raise BoundedValidationError("Invalid sort parameter. Must be 'name' or 'video_count'.")
            if direction is not None and direction not in {"asc", "desc"}:
                raise BoundedValidationError("Invalid direction parameter.")
            result = query_catalog_studios(conn, q=clean_q, sort=sort, direction=direction, offset=offset, limit=limit)
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog studios: %s", exc)
        return _api_response(
            {"error": "Failed to query studios"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/tags")
async def get_catalog_tags(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    q: str | None = None,
) -> JSONResponse:
    """List tags with bounded pagination and distinct movie counts."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)
            clean_q = _clean_str_filter(q, "q")
            result = query_catalog_tags(conn, q=clean_q, offset=offset, limit=limit)
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog tags: %s", exc)
        return _api_response(
            {"error": "Failed to query tags"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/performers")
async def get_catalog_performers(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    q: str | None = None,
    letter: str | None = None,
    photo_only: bool = Query(False),
    sort: str = Query("name"),
    direction: str | None = Query(None),
) -> JSONResponse:
    """List performers with bounded pagination, filters, and movie counts."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)

            clean_q = _clean_str_filter(q, "q")
            clean_letter = _clean_str_filter(letter, "letter")

            if sort not in {"name", "video_count", "count", "photo_count"}:
                raise BoundedValidationError("Invalid sort parameter. Must be 'name', 'video_count', 'photo_count', or 'count'.")

            clean_direction = direction.lower().strip() if direction is not None else None
            if clean_direction is not None and clean_direction not in {"asc", "desc"}:
                raise BoundedValidationError("Invalid direction parameter. Must be 'asc' or 'desc'.")

            result = query_catalog_performers(
                conn,
                q=clean_q,
                letter=clean_letter,
                photo_only=photo_only,
                sort=sort,
                direction=clean_direction,
                offset=offset,
                limit=limit,
            )
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog performers: %s", exc)
        return _api_response(
            {"error": "Failed to query performers"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/catalog/performers/{performer_id:path}")
async def get_catalog_performer_detail(
    request: Request,
    performer_id: str,
) -> JSONResponse:
    """Get metadata, movie count, and biographical details for a performer."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)

            clean_pid = _clean_str_filter(performer_id, "performer_id")
            if not clean_pid:
                raise BoundedValidationError("performer_id is required")

            detail = query_catalog_performer_detail(conn, clean_pid)
            if detail is None:
                return None
            return detail.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        if data is None:
            clean_display = performer_id.strip()
            return _api_response(
                {"error": f"Performer '{clean_display}' not found", "code": "PERFORMER_NOT_FOUND"},
                status_code=status.HTTP_404_NOT_FOUND,
                cache_control="private, no-store",
            )
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying catalog performer detail: %s", exc)
        return _api_response(
            {"error": "Failed to query performer detail"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


# ---------------------------------------------------------------------------
# Authenticated Artwork Endpoints
# ---------------------------------------------------------------------------

def _lookup_artwork_asset(
    request: Request,
    token: str,
    entity_type: str,
    raw_id: str,
    kind: str | None,
    if_none_match: str | None,
    width: int | None = None,
) -> tuple[str | None, str | None, str | None, bytes | None, str | None]:
    """Verify the session, validate the request, and load the artwork bytes.

    Returns ``(error, clean_id, not_modified_etag, raw_bytes, file_etag)``.
    A file-backed asset whose cheap identity ETag matches ``If-None-Match``
    answers 304 before any image bytes are read from disk; ``file_etag`` is
    passed through so the full response advertises the same ETag.
    """
    conn = _db_connection(request)
    try:
        _verify_client_session(conn, token)

        clean_entity = str(entity_type or "").strip().lower()
        if clean_entity not in _ALLOWED_ARTWORK_ENTITIES:
            return "ENTITY_NOT_FOUND", None, None, None, None

        err, effective_kind = _artwork_kind_or_error(clean_entity, kind)
        if err is not None:
            return err, None, None, None, None

        clean_id = _validate_artwork_id(raw_id, clean_entity)
        file_etag = None
        try:
            path = _locate_artwork_file(conn, clean_entity, clean_id, effective_kind)
            if path is not None:
                file_etag = _artwork_file_etag(path, width)
        except Exception:
            logger.debug("Ignored exception locating artwork for %s", clean_id, exc_info=True)
        if file_etag is not None and if_none_match and if_none_match.strip() == file_etag:
            return None, clean_id, file_etag, None, None
        raw_bytes = _resolve_artwork_asset(conn, clean_entity, clean_id, effective_kind, request)
        return None, clean_id, None, raw_bytes, file_etag
    finally:
        conn.close()


def _artwork_lookup_error_response(err: str | None, entity_type: str, kind: str | None) -> Response | None:
    """Map a lookup failure to its error response, or return None on success."""
    if err == "ENTITY_NOT_FOUND":
        return _artwork_error_response(
            "Entity Not Found",
            status.HTTP_404_NOT_FOUND,
            f"Unsupported artwork entity type '{entity_type}'",
            "ARTWORK_ENTITY_NOT_FOUND",
        )
    if err == "KIND_NOT_FOUND":
        return _artwork_error_response(
            "Artwork Not Found",
            status.HTTP_404_NOT_FOUND,
            f"Unsupported artwork kind '{kind}' for entity '{entity_type}'",
            "ARTWORK_KIND_NOT_FOUND",
        )
    return None


async def _handle_artwork_request(  # noqa: C901 - auth, 304 ETag, placeholder, and derivative pipeline
    request: Request,
    entity_type: str,
    raw_id: str,
    kind: str | None,
    width: int | None = None,
    fallback: str | None = None,
) -> Response:
    # 1. Bearer token extraction and authentication ALWAYS FIRST
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _artwork_error_response(
            "Unauthorized",
            status.HTTP_401_UNAUTHORIZED,
            str(exc),
            "UNAUTHORIZED",
        )

    # 2. Database session verification, conditional 304, and asset resolution
    try:
        width = _validate_artwork_width(width)
        err, clean_id, not_modified_etag, raw_bytes, file_etag = await _run_in_thread(
            _lookup_artwork_asset, request, token, entity_type, raw_id, kind,
            request.headers.get("if-none-match"), width,
        )
        err_response = _artwork_lookup_error_response(err, entity_type, kind)
        if err_response is not None:
            return err_response
        if not_modified_etag is not None:
            return _artwork_not_modified_response(not_modified_etag)
        if not raw_bytes:
            if entity_type == "video" and fallback == "placeholder":
                from resolver.catalog_presentation import neutral_video_placeholder_svg
                return _artwork_success_response(request, neutral_video_placeholder_svg())
            return _artwork_error_response(
                "Artwork Not Found",
                status.HTTP_404_NOT_FOUND,
                f"Artwork not found for {entity_type}",
                "ARTWORK_NOT_FOUND",
            )

        if width is not None and not raw_bytes.lstrip().startswith(b"<svg"):
            # Derivative generation is CPU-bound and cached on disk; it runs off
            # the event loop and falls back to the original on any failure.
            derivative = await _run_in_thread(
                artwork_derivatives.get_derivative, raw_bytes, width
            )
            if derivative:
                raw_bytes = derivative

        return _artwork_success_response(request, raw_bytes, etag=file_etag)

    except AuthenticationFailed as exc:
        return _artwork_error_response(
            "Unauthorized",
            status.HTTP_401_UNAUTHORIZED,
            str(exc),
            "UNAUTHORIZED",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _artwork_error_response(
            "Invalid Request",
            status.HTTP_400_BAD_REQUEST,
            msg,
            "INVALID_REQUEST",
        )
    except Exception as exc:
        logger.exception("Unexpected error in artwork endpoint: %s", exc)
        return _artwork_error_response(
            "Internal Server Error",
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Failed to serve artwork",
            "INTERNAL_ERROR",
        )


@router.api_route(
    "/api/v1/artwork/video/{video_id:path}/{kind}",
    methods=["GET", "HEAD"],
)
async def get_video_artwork(
    request: Request,
    video_id: str,
    kind: str,
    w: int | None = Query(None),
    fallback: str | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, "video", video_id, kind, width=w, fallback=fallback)


@router.api_route(
    "/api/v1/artwork/performer/{performer_id:path}/{kind}",
    methods=["GET", "HEAD"],
)
async def get_performer_artwork_with_kind(
    request: Request,
    performer_id: str,
    kind: str,
    w: int | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, "performer", performer_id, kind, width=w)


@router.api_route(
    "/api/v1/artwork/performer/{performer_id:path}",
    methods=["GET", "HEAD"],
)
async def get_performer_artwork(
    request: Request,
    performer_id: str,
    w: int | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, "performer", performer_id, None, width=w)


@router.api_route(
    "/api/v1/artwork/channel/{channel_id:path}/{kind}",
    methods=["GET", "HEAD"],
)
async def get_channel_artwork_with_kind(
    request: Request,
    channel_id: str,
    kind: str,
    w: int | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, "channel", channel_id, kind, width=w)


@router.api_route(
    "/api/v1/artwork/channel/{channel_id:path}",
    methods=["GET", "HEAD"],
)
async def get_channel_artwork(
    request: Request,
    channel_id: str,
    w: int | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, "channel", channel_id, None, width=w)


@router.api_route(
    "/api/v1/artwork/{entity_type}/{id:path}/{kind}",
    methods=["GET", "HEAD"],
)
async def get_generic_artwork_with_kind(
    request: Request,
    entity_type: str,
    id: str,
    kind: str,
    w: int | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, entity_type, id, kind, width=w)


@router.api_route(
    "/api/v1/artwork/{entity_type}/{id:path}",
    methods=["GET", "HEAD"],
)
async def get_generic_artwork(
    request: Request,
    entity_type: str,
    id: str,
    w: int | None = Query(None),
) -> Response:
    return await _handle_artwork_request(request, entity_type, id, None, width=w)


# ---------------------------------------------------------------------------
# Direct Play Playback Discovery and Streaming Endpoints
# ---------------------------------------------------------------------------


PLAYBACK_QUALITY_METRICS_VERSION = 2

# Upper bounds double as the contract for every stored metric.
_PLAYBACK_QUALITY_METRIC_LIMITS = {
    "first_frame_ms": 3_600_000,
    "rebuffer_count": 100_000,
    "rebuffer_duration_ms": 43_200_000,
    "seek_resume_count": 100_000,
    "seek_resume_avg_ms": 3_600_000,
    "seek_instant_count": 100_000,
    "dropped_frames": 100_000_000,
    "retry_count": 1_000,
}
# Only these two columns accept "no measurement" at all; the remaining counters are
# NOT NULL DEFAULT 0 in resolver_playback_quality_events (migration 0034), so a v2
# report that leaves one of them out is refused instead of being stored as a zero.
_PLAYBACK_QUALITY_NULLABLE_METRICS = frozenset({"first_frame_ms", "seek_resume_avg_ms"})


def _playback_quality_metrics(payload: dict[str, Any], version: int) -> dict[str, Any]:
    """Pick the metric values out of a report for the requested contract version."""

    def bounded_int(name: str, maximum: int, *, nullable: bool = False) -> int | None:
        value = payload.get(name, None if nullable else 0)
        if nullable and value is None:
            return None
        if type(value) is not int or value < 0 or value > maximum:
            raise BoundedValidationError(f"{name} must be an integer between 0 and {maximum}")
        return value

    metrics: dict[str, Any] = {}
    for name, maximum in _PLAYBACK_QUALITY_METRIC_LIMITS.items():
        if version == 1:
            metrics[name] = bounded_int(
                name, maximum, nullable=name in _PLAYBACK_QUALITY_NULLABLE_METRICS,
            )
        elif name in _PLAYBACK_QUALITY_NULLABLE_METRICS:
            metrics[name] = bounded_int(name, maximum, nullable=True)
        else:
            if name not in payload or payload[name] is None:
                raise BoundedValidationError(
                    f"{name} is required in metrics_version 2: an unmeasured counter "
                    "cannot be stored yet"
                )
            metrics[name] = bounded_int(name, maximum)
    return metrics


_PLAYBACK_QUALITY_OPTIONAL_TEXT = {
    "video_id": 160,
    "buffer_profile": 32,
}
#: One session can never be worth more transfer than this; a number outside it comes
#: from a broken client or a broken counter, and a stored row has to stay readable.
_PLAYBACK_QUALITY_POST_CANCEL_MAX = 10_000_000_000
_PLAYBACK_QUALITY_PLATFORMS = frozenset({"web", "desktop", "android_tv", "android", "unknown"})
_PLAYBACK_QUALITY_ERROR_CATEGORIES = frozenset({"decoder", "network", "http", "none", "unknown"})


def _validated_optional_enum(raw: Any, name: str, allowed: frozenset[str]) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or raw.strip().lower() not in allowed:
        raise BoundedValidationError(f"{name} is invalid")
    return raw.strip().lower()


def _playback_quality_diagnostics(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate additive Stage 4 session fields without altering omitted v1/v2 dicts."""
    out: dict[str, Any] = {}
    int_limits = {
        "playback_duration_ms": 86_400_000,
        "post_cancel_bytes": _PLAYBACK_QUALITY_POST_CANCEL_MAX,
        "bitrate_bps": 500_000_000,
    }
    for name, maximum in int_limits.items():
        val = payload.get(name)
        if val is not None:
            if type(val) is not int or val < 0 or val > maximum:
                raise BoundedValidationError(f"{name} must be an integer between 0 and {maximum}")
            out[name] = val

    for name, max_len in _PLAYBACK_QUALITY_OPTIONAL_TEXT.items():
        val = payload.get(name)
        if val is not None:
            if not isinstance(val, str):
                raise BoundedValidationError(f"{name} must be a string")
            cleaned = val.strip()[:max_len] or None
            if cleaned is not None:
                out[name] = cleaned

    plat = _validated_optional_enum(
        payload.get("client_platform"), "client_platform", _PLAYBACK_QUALITY_PLATFORMS
    )
    if plat is not None:
        out["client_platform"] = plat
    err_cat = _validated_optional_enum(
        payload.get("error_category"), "error_category", _PLAYBACK_QUALITY_ERROR_CATEGORIES
    )
    if err_cat is not None:
        out["error_category"] = err_cat
    return out


def _server_post_cancel_bytes(session_id: str) -> int | None:
    """What the resolver itself measured for this session's abandoned transfer.

    No released player reports ``post_cancel_bytes``, and the transfer the field
    describes is paid for on the server, so the server books its own number.  A session
    with no measured cost answers NULL, which is not the claim of a zero nobody
    measured, and a client that does report the field is never overwritten here.
    """
    try:
        from resolver.providers.telegram_download import _global_stream_manager
    except Exception:
        return None
    reader = getattr(_global_stream_manager, "session_post_cancel_bytes", None)
    if reader is None:
        return None
    try:
        measured = reader(session_id)
    except Exception:
        # Telemetry must not cost a session its whole report.
        return None
    if type(measured) is not int or not 0 < measured <= _PLAYBACK_QUALITY_POST_CANCEL_MAX:
        return None
    return measured


def _validate_playback_quality_payload(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Validate a v1 (complete) or v2 (partial) playback quality report.

    v1 is unchanged: an absent metric falls back to the column default (0), which
    is the historical behaviour older clients rely on.

    v2 is opt-in through ``metrics_version: 2`` and only relaxes the two latencies
    that can honestly be missing (``first_frame_ms``, ``seek_resume_avg_ms``):
    absent or null there is stored as NULL, never as zero.

    A counter cannot be "unmeasured" in storage yet — the columns are
    ``NOT NULL DEFAULT 0`` (migration 0034) — so a v2 report that omits one is
    rejected with a precise message instead of writing a fabricated zero. Storing
    "not measured" for counters needs a migration (``ALTER COLUMN ... DROP NOT
    NULL`` on rebuffer_count, rebuffer_duration_ms, seek_resume_count,
    seek_instant_count, dropped_frames, retry_count, plus a metrics_version
    column); nothing in this release aggregates the table, and any future
    aggregate must use NULL-skipping AVG/COUNT rather than COALESCE(col, 0).
    """
    version = payload.get("metrics_version", 1)
    if type(version) is not int or version not in (1, PLAYBACK_QUALITY_METRICS_VERSION):
        raise BoundedValidationError(
            f"metrics_version must be 1 or {PLAYBACK_QUALITY_METRICS_VERSION}"
        )

    session_id = _require_typed_str(payload.get("session_id"), "session_id").strip()
    if not re.fullmatch(r"[A-Fa-f0-9-]{16,64}", session_id):
        raise BoundedValidationError("session_id must be a UUID-like identifier")
    started = payload.get("started", False)
    if type(started) is not bool:
        raise BoundedValidationError("started must be a boolean")

    metrics: dict[str, Any] = {"started": started}
    metrics.update(_playback_quality_metrics(payload, version))
    metrics.update(_playback_quality_diagnostics(payload))
    return session_id, metrics


# ---------------------------------------------------------------------------
# In-playback telemetry samples (report_kind="progress")
# ---------------------------------------------------------------------------

#: Advertised through ``capabilities.playback_quality_progress``.  A player must
#: treat a missing key as "this resolver cannot store samples" and stay silent: an
#: un-migrated resolver would keep the first sample in
#: ``resolver_playback_quality_events`` (its PK is one row per session) and then
#: drop the real final report on ``ON CONFLICT DO NOTHING``.
PLAYBACK_QUALITY_PROGRESS_VERSION = 1

# Every quantity is a total since the session started, so a retransmitted or late
# sample cannot inflate an aggregate: the reader takes the newest sequence number
# instead of summing.  Absent means "not observed yet" and is stored as NULL; a
# sample must never report 0 buffered seconds for a session that is buffering.
_PROGRESS_INT_LIMITS = {
    "first_frame_ms": 3_600_000,
    "playback_duration_ms": 86_400_000,
    "watched_duration_ms": 86_400_000,
    "hidden_duration_ms": 86_400_000,
    "rebuffer_count": 100_000,
    "rebuffer_duration_ms": 43_200_000,
    "stall_open_ms": 43_200_000,
    "stall_seek_ms": 43_200_000,
    "stall_hidden_ms": 43_200_000,
    "seek_resume_count": 100_000,
    "seek_instant_count": 100_000,
    "dropped_frames": 100_000_000,
}
# Kept in step with common.migrations.m0061_playback_progress_events.STALL_CAUSES
# by tests/test_live_2712_progress.py rather than by an import, so the API layer
# stays free of migration internals.
_PROGRESS_STALL_CAUSES = frozenset({"seek", "hidden", "delivery"})
_PROGRESS_MAX_SEQ = 100_000
_PROGRESS_MIN_INTERVAL_SECONDS = 10.0
#: Eight hours of the fastest honest cadence (one sample every 15 s) is 1 920 rows, so
#: the ceiling sits just above that: high enough to never truncate a real session,
#: low enough that a client in a loop cannot write without end.
_PROGRESS_SESSION_BUDGET = 2_000
_PROGRESS_TRACKED_SESSIONS = 4096
_progress_last_write: "OrderedDict[tuple[str, str], tuple[float, int]]" = OrderedDict()
_progress_lock = threading.Lock()


def _progress_measured_values(payload: dict[str, Any]) -> dict[str, Any]:
    """The quantities a sample actually measured: absent stays absent, never a zero."""
    values: dict[str, Any] = {}
    for name, maximum in _PROGRESS_INT_LIMITS.items():
        value = payload.get(name)
        if value is None:
            continue
        if type(value) is not int or value < 0 or value > maximum:
            raise BoundedValidationError(f"{name} must be an integer between 0 and {maximum}")
        values[name] = value
    return values


def _validate_playback_progress_payload(payload: dict[str, Any]) -> tuple[str, int, dict[str, Any]]:
    """Validate an in-playback sample into ``(session_id, report_seq, values)``."""
    version = payload.get("metrics_version", 1)
    if type(version) is not int or version != PLAYBACK_QUALITY_METRICS_VERSION:
        raise BoundedValidationError(
            f"report_kind 'progress' requires metrics_version {PLAYBACK_QUALITY_METRICS_VERSION}"
        )

    session_id = _require_typed_str(payload.get("session_id"), "session_id").strip()
    if not re.fullmatch(r"[A-Fa-f0-9-]{16,64}", session_id):
        raise BoundedValidationError("session_id must be a UUID-like identifier")

    report_seq = payload.get("report_seq")
    if type(report_seq) is not int or report_seq < 1 or report_seq > _PROGRESS_MAX_SEQ:
        raise BoundedValidationError(
            f"report_seq must be an integer between 1 and {_PROGRESS_MAX_SEQ}"
        )

    started = payload.get("started", False)
    if type(started) is not bool:
        raise BoundedValidationError("started must be a boolean")
    values: dict[str, Any] = {"started": started}
    values.update(_progress_measured_values(payload))

    # An open stall is only worth reading if it says what it is: the whole point of
    # the 27.12 follow-up is that a seek pause and a buffering pause are different
    # events, so a half-reported stall is rejected instead of guessed at.
    cause = _validated_optional_enum(payload.get("stall_cause"), "stall_cause", _PROGRESS_STALL_CAUSES)
    if (cause is not None) != ("stall_open_ms" in values):
        raise BoundedValidationError("stall_cause and stall_open_ms must be reported together")
    if cause is not None:
        values["stall_cause"] = cause

    platform = _validated_optional_enum(
        payload.get("client_platform"), "client_platform", _PLAYBACK_QUALITY_PLATFORMS
    )
    if platform is not None:
        values["client_platform"] = platform
    error_category = _validated_optional_enum(
        payload.get("error_category"), "error_category", _PLAYBACK_QUALITY_ERROR_CATEGORIES
    )
    if error_category is not None:
        values["error_category"] = error_category

    return session_id, report_seq, values


def _progress_write_allowed(device_id: str, session_id: str, *, now: float | None = None) -> bool:
    """Server-side twin of the player's pacing; False means "answer 429".

    The client already spaces its samples, so this exists only to stop a buggy or
    hostile player from turning a telemetry write into an amplifier.  Bookkeeping is
    an LRU with a fixed ceiling, so the guard costs the same on one session as on
    ten thousand, and it never consults the database.
    """
    stamp = time.monotonic() if now is None else now
    key = (device_id or "", session_id)
    with _progress_lock:
        entry = _progress_last_write.get(key)
        if entry is None:
            while len(_progress_last_write) >= _PROGRESS_TRACKED_SESSIONS:
                _progress_last_write.popitem(last=False)
            _progress_last_write[key] = (stamp, 1)
        else:
            last, seen = entry
            if stamp - last < _PROGRESS_MIN_INTERVAL_SECONDS or seen >= _PROGRESS_SESSION_BUDGET:
                return False
            _progress_last_write[key] = (stamp, seen + 1)
        _progress_last_write.move_to_end(key)
    return True


def _reset_playback_progress_throttle() -> None:
    """Drop throttle state (test hook)."""
    with _progress_lock:
        _progress_last_write.clear()


async def _post_playback_progress(
    request: Request, token: str, payload: dict[str, Any]
) -> JSONResponse:
    """Store one sample taken during playback, beside the released final report."""
    try:
        session_id, report_seq, values = _validate_playback_progress_payload(payload)
    except BoundedValidationError as exc:
        return _auth_validation_error_response(exc)

    def _save() -> str:
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            request.state.usage_device_name = session.get("device_name") or None
            device_id = session.get("device_id")
            if not device_id or device_id == "default-device":
                session_db_id = session.get("session_id")
                device_id = (
                    f"session:{hashlib.sha256(session_db_id.encode()).hexdigest()}"
                    if session_db_id else ""
                )
            # This mirrors the final report's derivation instead of refactoring it:
            # the two tables are joined on device_id, so the key has to be identical
            # character for character.  client_ip and user_agent are not resolved at
            # all — a progress row stores neither, which is what keeps the released
            # table the only place that holds them.
            if not _progress_write_allowed(device_id, session_id):
                return "throttled"
            stored = record_playback_progress_event(
                conn,
                session_id=session_id,
                device_id=device_id,
                report_seq=report_seq,
                **values,
            )
            conn.commit()
            return "stored" if stored else "duplicate"
        finally:
            conn.close()

    try:
        outcome = await _run_in_thread(_save)
    except AuthenticationFailed as exc:
        return _auth_validation_error_response(exc)
    except Exception:
        logger.exception("Error storing playback progress sample")
        return _api_response(
            {"error": "Failed to store playback progress sample"}, status_code=500
        )

    if outcome == "throttled":
        return _api_response(
            {
                "ok": False,
                "error": "Playback progress reports are rate limited",
                "retry_after_seconds": int(_PROGRESS_MIN_INTERVAL_SECONDS) + 1,
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    # A retransmitted sample is a success: the server already holds that exact row,
    # which is the deduplication working rather than something having gone wrong.
    return _api_response({"ok": True, "stored": outcome == "stored"})


@router.post("/api/v1/usage/playback-quality")
async def post_playback_quality(request: Request) -> JSONResponse:
    """Store one authenticated player's quality summary for an ended session."""
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _auth_validation_error_response(exc)

    payload, body_error = await _parse_json_object(request)
    if body_error is not None:
        return body_error
    assert payload is not None

    if payload.get("report_kind") == "progress":
        # A sample taken mid-playback.  Only a player that saw the capability key
        # sends this, and the released path below is untouched, so every client that
        # exists today behaves exactly as it did before.
        return await _post_playback_progress(request, token, payload)

    try:
        session_id, metrics = _validate_playback_quality_payload(payload)
    except BoundedValidationError as exc:
        return _auth_validation_error_response(exc)

    def _save() -> None:
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            request.state.usage_device_name = session.get("device_name") or None
            device_id = session.get("device_id")
            if not device_id or device_id == "default-device":
                session_db_id = session.get("session_id")
                device_id = (
                    f"session:{hashlib.sha256(session_db_id.encode()).hexdigest()}"
                    if session_db_id else ""
                )
            client_ip, user_agent = client_from_request(request)
            # Absent stays NULL: a session that cancelled and cost nothing is a different
            # claim from one nobody measured, and a client number is never overwritten.
            metrics.setdefault("post_cancel_bytes", _server_post_cancel_bytes(session_id))
            record_playback_quality_event(
                conn,
                session_id=session_id,
                device_id=device_id,
                client_ip=client_ip,
                user_agent=user_agent,
                **metrics,
            )
            conn.commit()
        finally:
            conn.close()

    try:
        await _run_in_thread(_save)
        return _api_response({"ok": True})
    except AuthenticationFailed as exc:
        return _auth_validation_error_response(exc)
    except Exception:
        logger.exception("Error storing playback quality summary")
        return _api_response({"error": "Failed to store playback quality summary"}, status_code=500)


def _playback_advice_geometry() -> dict[str, object]:
    """The one byte/time geometry a capabilities answer should advertise.

    The endpoint used to announce a fixed ``seek_alignment_bytes`` while the same body carried
    ``reserve_budget.block_bytes`` read from the live transport config, so a client could neither
    line a range request up with the block the resolver actually moves nor turn
    ``target_buffer_seconds`` into a byte window.  Both numbers now come from the single place the
    transport is configured: the running stream manager when there is one, otherwise the exact
    config the manager will be built from, so a poll before the first stream is not a different
    number than the next one.
    """
    block_bytes: "int | None" = None
    idle_ttl: "float | None" = None
    try:
        from resolver.providers.telegram_download import _global_stream_manager
        if _global_stream_manager is not None:
            block_bytes = int(_global_stream_manager.block_size)
            idle_ttl = float(_global_stream_manager.cache_ttl_seconds)
    except Exception:
        logger.debug("Stream manager geometry unavailable, using config", exc_info=True)
        block_bytes = None
        idle_ttl = None
    if block_bytes is None or idle_ttl is None:
        try:
            from resolver.providers.telegram_download import _get_stream_manager_config
            cfg = _get_stream_manager_config()
        except Exception:
            logger.debug("Stream manager config unavailable, using defaults", exc_info=True)
            cfg = {}
        block_bytes = int(cfg.get("block_size", 524288))
        idle_ttl = float(cfg.get("cache_ttl_seconds", 120.0))
    return {"block_bytes": block_bytes, "cache_idle_ttl_seconds": idle_ttl}


def _apply_advice_geometry(capabilities: dict[str, Any], geometry: dict[str, object]) -> None:
    """Publish the geometry inside ``adaptive_buffering`` so advice and transport agree on one number.

    It is written after the advice branch, not inside it: a fallback answer from the governor (or a
    ``reserve_budget`` the manager never filled in) still has to carry the block the client aligns to.
    """
    advice = capabilities.get("adaptive_buffering")
    if isinstance(advice, dict):
        advice["block_bytes"] = geometry["block_bytes"]
        advice["cache_idle_ttl_seconds"] = geometry["cache_idle_ttl_seconds"]


@router.get("/api/v1/playback/capabilities")
async def get_playback_capabilities(request: Request) -> JSONResponse:
    """Discover playback engine streaming capabilities."""
    if request.query_params:
        return _api_response(
            {"error": "Query parameters are strictly prohibited on capabilities endpoint."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            _verify_client_session(conn, token)
        finally:
            conn.close()

    try:
        await _run_in_thread(_execute)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Error checking auth for playback capabilities: %s", exc)
        return _api_response(
            {"error": "Failed to retrieve playback capabilities"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )

    # One byte geometry for the whole document: the block the transport moves, not a literal the
    # operator's TELEGRAM_DOWNLOAD_BLOCK_BYTES has long since left behind.
    geometry = _playback_advice_geometry()
    capabilities = {
        "streaming_protocols": ["http_range_rfc7233"],
        "supported_containers": ["video/mp4", "video/webm", "video/x-matroska"],
        "seek_alignment_bytes": geometry["block_bytes"],
        "pinned_representation_required": True,
        "supports_head_requests": True,
    }
    try:
        from resolver.providers.telegram_download import _global_stream_manager
        if _global_stream_manager is not None and hasattr(_global_stream_manager, "get_adaptive_advice"):
            # The session is what makes the answer this viewer's: the reserve is counted for
            # the film their own session has bytes in and not for whichever key streamed last.
            capabilities["adaptive_buffering"] = _global_stream_manager.get_adaptive_advice(
                playback_session_id=advice_session(request.headers),
            )
        else:
            from common.adaptive_throttle import get_default_governor
            mem_util = get_default_governor().snapshot().get("memory_utilization")
            capabilities["adaptive_buffering"] = {
                "recommended_profile": "low_memory" if (mem_util is not None and mem_util >= 0.85) else "standard",
                "target_buffer_seconds": 8.0 if (mem_util is not None and mem_util >= 0.85) else 20.0,
                "min_buffer_ms": 5_000 if (mem_util is not None and mem_util >= 0.85) else 6_000,
                "max_buffer_ms": 15_000 if (mem_util is not None and mem_util >= 0.85) else 40_000,
                "rebuffer_ms": 2_500 if (mem_util is not None and mem_util >= 0.85) else 2_000,
                "parallel_downloads": 1 if (mem_util is not None and mem_util >= 0.85) else 3,
                "reason": "memory_pressure" if (mem_util is not None and mem_util >= 0.85) else "default",
                "memory_pressure": mem_util,
                # The governor fallback describes the process and no particular viewer, so it
                # publishes the binding it can stand behind rather than leaving that to guess.
                **unbound_advice_fields(),
            }
    except Exception:
        logger.debug("Adaptive buffering advice unavailable", exc_info=True)
    _apply_advice_geometry(capabilities, geometry)
    return _api_response(capabilities, status_code=200, cache_control="private, no-store")


def _unexpected_stream_query_response(request: Request) -> JSONResponse | None:
    """Return a 400 response when a stream request carries any query parameter other than rendition_id."""
    for qkey in request.query_params.keys():
        if qkey not in {"rendition_id", "source_id"}:
            return _api_response(
                {"error": f"Unexpected query parameter '{qkey}'"},
                status_code=status.HTTP_400_BAD_REQUEST,
                cache_control="private, no-store",
            )
    return None


def _parse_stream_request_params(request: Request, video_id: str, rendition_id: str | None) -> tuple[str, str, str | None]:
    """Extract the bearer token, cleaned video ID, and validated rendition ID from a stream request."""
    token = _extract_bearer_token(request)
    clean_id = _clean_str_filter(video_id, "video_id")
    clean_rendition = _clean_str_filter(rendition_id, "rendition_id", max_len=64) if rendition_id else None
    if clean_rendition and not _RENDITION_ID_PATTERN.match(clean_rendition):
        raise BoundedValidationError("rendition_id contains invalid characters")
    return token, clean_id, clean_rendition


def _library_video_id(conn: db.Connection, requested_id: str, candidates: list[str]) -> str:
    """Return the library row id that a requested video belongs to.

    The first playable candidate can be a *source* id: a channel that re-added a
    film keeps its own id in ``video_sources`` and has no ``videos`` row, because
    the library item kept the name of the channel that indexed it first. Playback
    identity and visibility have to stay on the library row, otherwise the player
    asks for a video that does not exist and gets a 404 it cannot recover from.
    """
    from resolver.desktop_streaming import _pick_canonical_stream_id

    fallback = candidates[0] if candidates else requested_id
    try:
        tables = _get_existing_tables(conn)
        canonical_id = str(_pick_canonical_stream_id(conn, requested_id, tables) or "")
        if not canonical_id or "videos" not in tables:
            return fallback
        row = conn.execute("SELECT 1 FROM videos WHERE id = %s", (canonical_id,)).fetchone()
    except Exception:
        logger.debug("Could not resolve the library id for %s", requested_id, exc_info=True)
        return fallback
    return canonical_id if row else fallback


def _valid_source_id(source_id: str) -> bool:
    return (
        bool(re.fullmatch(r"[1-9][0-9]{0,18}", source_id))
        and int(source_id) <= 9_223_372_036_854_775_807
    )


def _load_stream_candidates(
    request: Request, token: str, clean_id: str, source_id: str | None = None,
) -> tuple[str, list[str], bool] | None:
    """Verify once and return the canonical ID, playable candidates, and source-missing flag."""
    conn = _db_connection(request)
    try:
        session = _verify_client_session(conn, token)
        request.state.usage_device_name = session.get("device_name") or None
        device_id = session.get("device_id")
        if not device_id or device_id == "default-device":
            session_id = session.get("session_id")
            device_id = f"session:{hashlib.sha256(session_id.encode()).hexdigest()}" if session_id else None
        request.state.usage_device_id = device_id
        candidates = _get_stream_candidate_ids(clean_id, conn)
        canonical_id = _library_video_id(conn, clean_id, candidates)
        if not _is_video_visible_and_playable(conn, canonical_id):
            return None
        if source_id is not None:
            if "video_sources" not in _get_existing_tables(conn):
                return canonical_id, [], True
            row = conn.execute(
                "SELECT source_id FROM video_sources "
                "WHERE id=%s AND video_id=%s AND provider='telegram' AND is_active=1",
                (int(source_id), canonical_id),
            ).fetchone()
            if not row or row[0] not in candidates:
                return canonical_id, [], True
            candidates = [str(row[0])]
        return canonical_id, candidates, False
    finally:
        conn.close()


def _playback_sources(conn: db.Connection, canonical_id: str, candidates: list[str]) -> list[dict[str, str]]:
    if "video_sources" not in _get_existing_tables(conn):
        return []
    try:
        from common.config import DEFAULT_CONFIG_PATH
        from resolver.admin_data import channel_labels

        labels = channel_labels(os.getenv("CONFIG_PATH", DEFAULT_CONFIG_PATH))
    except Exception:
        labels = {}
    rows = conn.execute(
        "SELECT id, source_id, channel_id FROM video_sources "
        "WHERE video_id=%s AND provider='telegram' AND is_active=1 ORDER BY priority, id",
        (canonical_id,),
    ).fetchall()
    result = []
    label_counts: dict[str, int] = {}
    for row in rows:
        if row[1] not in candidates:
            continue
        channel_id = str(row[2] or "").strip()
        label = labels.get(channel_id) or channel_id or f"Source {row[0]}"
        label_counts[label] = label_counts.get(label, 0) + 1
        if label_counts[label] > 1:
            label = f"{label} #{label_counts[label]}"
        result.append({
            "id": str(row[0]),
            "candidate": str(row[1]),
            "label": label,
        })
    return result


async def _resolve_telegram_stream(tg_prov: Any, raw_id: str, chosen_variant: str | None) -> Any:
    """Ask the Telegram provider for a stream URL, passing the rendition variant when one is requested."""
    if chosen_variant and chosen_variant.lower() != "original":
        return await tg_prov.resolve_stream(raw_id, variant=chosen_variant)
    return await tg_prov.resolve_stream(raw_id)


def _telegram_cache_key(raw_id: str, chosen_variant: str | None) -> str:
    """Build the proxy cache key for a Telegram file, including the rendition variant when one is requested."""
    active_cache_key = f"telegram:{raw_id}"
    if chosen_variant and chosen_variant.lower() != "original":
        active_cache_key = f"{active_cache_key}:variant:{chosen_variant}"
    return active_cache_key


async def _pre_play_telegram_stream(
    candidates: list[str], chosen_variant: str | None,
) -> tuple[str | None, str | None, str | None, Any]:
    """Return the stream URL, cache key, selected source ID, and last error."""
    last_error = None
    for cand_id in candidates:
        try:
            prov_name, raw_id = _parse_play_id(cand_id)
        except Exception as exc:
            last_error = exc
            continue

        if prov_name != "telegram":
            continue

        channel_ref = (raw_id or "").split(":", 1)[0]
        try:
            from resolver.providers import get_provider

            tg_prov = get_provider("telegram")
        except KeyError:
            last_error = HTTPException(status_code=502, detail="Telegram provider not available")
            break

        auth_check = getattr(tg_prov, "is_channel_authorized", None)
        if callable(auth_check) and not auth_check(channel_ref):
            last_error = HTTPException(status_code=403, detail="Telegram channel is not authorized")
            continue

        try:
            cand_stream = await _resolve_telegram_stream(tg_prov, raw_id, chosen_variant)
            if cand_stream:
                return cand_stream, _telegram_cache_key(raw_id, chosen_variant), cand_id, None
        except Exception as exc:
            logger.warning("Pre-play stream resolution failed for candidate %s: %s", cand_id, type(exc).__name__)
            last_error = exc
            continue

    return None, None, None, last_error


def _pre_play_error_response(last_error: Any, chosen_variant: str | None, clean_id: str) -> JSONResponse:
    """Map the last pre-play resolution failure to the client-facing stream error response."""
    if isinstance(last_error, HTTPException):
        if last_error.status_code == 403:
            return _api_response(
                {"error": "Telegram channel is not authorized", "code": "CHANNEL_UNAUTHORIZED"},
                status_code=status.HTTP_403_FORBIDDEN,
                cache_control="private, no-store",
            )
        if last_error.status_code == 404:
            return _api_response(
                {"error": "Stream not found", "code": "NOT_FOUND"},
                status_code=status.HTTP_404_NOT_FOUND,
                cache_control="private, no-store",
            )
    if chosen_variant and chosen_variant.lower() != "original":
        if isinstance(last_error, ValueError) and "not found" in str(last_error).lower():
            return _api_response(
                {"error": f"Rendition '{chosen_variant}' not found for this video", "code": "RENDITION_NOT_FOUND"},
                status_code=status.HTTP_404_NOT_FOUND,
                cache_control="private, no-store",
            )
    return _api_response(
        {
            "type": "https://adulthub.media/errors/video-source-unavailable",
            "title": "Video Source Unavailable",
            "status": 502,
            "detail": f"None of the registered sources for video {clean_id} could be reached.",
            "instance": f"/api/v1/playback/stream/{clean_id}",
            "code": "SOURCE_UNAVAILABLE",
        },
        status_code=status.HTTP_502_BAD_GATEWAY,
        cache_control="private, no-store",
    )


async def _proxy_telegram_stream(request: Request, stream_url: str, active_cache_key: str | None) -> Response:
    """Proxy the resolved Telegram stream to the client with no-store caching."""
    from resolver.providers import get_provider
    from resolver.proxy_utils import _parse_range_request
    from resolver.telegram_proxy import (
        TelegramProxyServices,
        proxy_telegram_response as _proxy_telegram_response_impl,
    )

    services = TelegramProxyServices(
        get_provider=get_provider,
        parse_range_request=_parse_range_request,
        asyncio=asyncio,
        inspect=inspect,
        record_file_size=None,
        # This handler has already authenticated a client playback request:
        # its role comes from the trusted server route, never a client header.
        transfer_role="playback",
    )

    response = await _proxy_telegram_response_impl(
        request, stream_url, active_cache_key, services=services
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _proxy_http_error_response(request: Request, exc: HTTPException) -> Response:
    """Build the response for an HTTPException raised while proxying a stream, with an empty body for HEAD."""
    headers = dict(exc.headers or {})
    headers["Cache-Control"] = "private, no-store"
    if (request.method or "GET").upper() == "HEAD":
        return Response(content=b"", status_code=exc.status_code, headers=headers)
    prob = {
        "type": "https://adulthub.media/errors/playback-error",
        "title": "Range Not Satisfiable" if exc.status_code == 416 else "Playback Error",
        "status": exc.status_code,
        "detail": str(exc.detail),
        "code": "RANGE_NOT_SATISFIABLE" if exc.status_code == 416 else "PLAYBACK_ERROR",
    }
    return JSONResponse(status_code=exc.status_code, content=prob, headers=headers)


def _proxy_failure_response(request: Request) -> Response:
    """Build the 502 response for an unexpected stream proxy failure, with an empty body for HEAD."""
    if (request.method or "GET").upper() == "HEAD":
        return Response(content=b"", status_code=status.HTTP_502_BAD_GATEWAY, headers={"Cache-Control": "private, no-store"})
    return _api_response(
        {
            "type": "https://adulthub.media/errors/playback-error",
            "title": "Stream Delivery Error",
            "status": 502,
            "detail": "Failed to proxy media stream from upstream provider.",
            "code": "STREAM_PROXY_ERROR",
        },
        status_code=status.HTTP_502_BAD_GATEWAY,
        cache_control="private, no-store",
    )


async def _load_stream_candidates_response(
    request: Request, token: str, clean_id: str, source_id: str | None,
) -> tuple[str, list[str], bool] | Response | None:
    try:
        return await _run_in_thread(_load_stream_candidates, request, token, clean_id, source_id)
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)
    except Exception as exc:
        logger.exception("Error verifying auth for stream: %s", exc)
        return _api_response(
            {"error": "Database lookup failed"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


async def _proxy_stream_response(
    request: Request, clean_id: str, stream_url: str, cache_key: str | None,
) -> tuple[Response, Any]:
    try:
        return await _proxy_telegram_stream(request, stream_url, cache_key), None
    except HTTPException as exc:
        return _proxy_http_error_response(request, exc), exc.__cause__
    except Exception as exc:
        logger.warning("Unexpected error proxying stream for %s: %s", clean_id, type(exc).__name__)
        return _proxy_failure_response(request), exc


@router.api_route("/api/v1/playback/stream/{video_id:path}", methods=["GET", "HEAD"])
async def play_stream_direct(
    request: Request,
    video_id: str,
    rendition_id: str | None = Query(None),
    source_id: str | None = Query(None),
) -> Response:
    """Stream video content with RFC 7233 byte-range support and pre-play source fallback."""
    request.state.usage_start = time.monotonic()
    bad_query = _unexpected_stream_query_response(request)
    if bad_query is not None:
        return bad_query

    try:
        token, clean_id, clean_rendition = _parse_stream_request_params(request, video_id, rendition_id)
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    if not clean_id:
        return _api_response(
            {"error": "video_id is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    selected_source_id = source_id
    if selected_source_id is not None and not _valid_source_id(selected_source_id):
        return _api_response({"error": "Invalid source_id"}, status_code=400, cache_control="private, no-store")

    db_res = await _load_stream_candidates_response(request, token, clean_id, selected_source_id)
    if isinstance(db_res, Response):
        return db_res

    if db_res is None:
        record_playback_attempt(request.method, clean_id, 404)
        client_ip, user_agent = client_from_request(request)
        record_usage_event(KIND_PLAYBACK, clean_id, 404, client_ip=client_ip, user_agent=user_agent,
                           device_id=getattr(request.state, "usage_device_id", None),
                           detail="video not found or unavailable",
                           playback_session_id=bind_playback_session_id(request),
                           start_ms=None if request.state.usage_start is None else
                           max(0, round((time.monotonic() - request.state.usage_start) * 1000)))
        return _api_response(
            {"error": "Video not found or unavailable"},
            status_code=status.HTTP_404_NOT_FOUND,
            cache_control="private, no-store",
        )

    canonical_id, candidates, source_missing = db_res
    if source_missing:
        return _api_response({"error": "Source not found or unavailable"}, status_code=404, cache_control="private, no-store")

    chosen_variant = clean_rendition
    stream_url, active_cache_key, resolved_source_id, last_error = await _pre_play_telegram_stream(
        candidates, chosen_variant,
    )
    if not stream_url:
        response = _pre_play_error_response(last_error, chosen_variant, clean_id)
        record_playback_attempt(request.method, canonical_id, response.status_code, error=last_error)
        record_stream_usage(request, response, kind=KIND_PLAYBACK, video_id=canonical_id,
                            detail=str(last_error) if last_error is not None else None)
        return response

    response, error = await _proxy_stream_response(request, clean_id, stream_url, active_cache_key)
    record_playback_attempt(
        request.method, canonical_id, response.status_code, source_id=resolved_source_id, error=error,
    )
    record_stream_usage(request, response, kind=KIND_PLAYBACK, video_id=canonical_id,
                        detail=str(error) if error is not None else None)
    return response


def _prewarm_source_unavailable_response(request: Request, canonical_id: str) -> JSONResponse:
    from common import transfer_priority

    client_ip, user_agent = client_from_request(request)
    record_usage_event(
        KIND_PREWARM, canonical_id, 425, client_ip=client_ip, user_agent=user_agent,
        device_id=getattr(request.state, "usage_device_id", None),
        detail="source_unavailable",
    )
    response = _api_response(
        {"status": "deferred", "video_id": canonical_id},
        status_code=425,
        cache_control="private, no-store",
    )
    for name, value in transfer_priority.deferred_http_headers("source_unavailable").items():
        response.headers[name] = value
    return response


async def _filter_prewarm_candidates(
    request: Request, canonical_id: str, candidates: list[str], connection_factory,
) -> list[str] | JSONResponse:
    from resolver.playback_prewarm import filter_background_candidates

    had_candidates = bool(candidates)
    try:
        filtered = await asyncio.to_thread(
            filter_background_candidates, candidates, connection_factory=connection_factory,
        )
    except Exception as exc:
        logger.warning("Prewarm source recheck failed (%s)", type(exc).__name__)
        return _api_response(
            {"error": "Playback catalog unavailable"},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            cache_control="private, no-store",
        )
    if had_candidates and not filtered:
        return _prewarm_source_unavailable_response(request, canonical_id)
    return filtered


@router.post("/api/v1/playback/prewarm/{video_id:path}")
async def prewarm_playback_stream(request: Request, video_id: str) -> JSONResponse:
    """Warm the Telegram resolve chain for a video before the user presses play.

    Clients fire this when a card gains focus, so the resolve round-trip
    (channel entity, message, file size, DC connection) overlaps with the
    user's decision instead of the first playback byte. The work runs in
    the background and the answer returns immediately, so a slow Telegram
    never blocks the UI. Deduped server-side: repeat calls for a file that
    is already warming (or was warmed moments ago) are free.
    """
    bad_query = _unexpected_stream_query_response(request)
    if bad_query is not None:
        return bad_query

    try:
        token, clean_id, _clean_rendition = _parse_stream_request_params(request, video_id, None)
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    if not clean_id:
        return _api_response(
            {"error": "video_id is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    db_res = await _load_stream_candidates_response(request, token, clean_id, None)
    if isinstance(db_res, Response):
        return db_res

    if db_res is None:
        return _api_response(
            {"error": "Video not found or unavailable"},
            status_code=status.HTTP_404_NOT_FOUND,
            cache_control="private, no-store",
        )

    canonical_id, candidates, source_missing = db_res
    if source_missing:
        return _api_response(
            {"error": "Source not found or unavailable"},
            status_code=status.HTTP_404_NOT_FOUND,
            cache_control="private, no-store",
        )

    from resolver.playback_prewarm import start_prewarm

    # Carry the request app's explicit DB scope into the fire-and-forget task;
    # an isolated app must never fall back to the canonical production DB.
    app = request.app

    def connection_factory():
        return _db_connection_for_app(app)

    filtered = await _filter_prewarm_candidates(request, canonical_id, candidates, connection_factory)
    if isinstance(filtered, Response):
        return filtered
    candidates = filtered

    stream_url, _cache_key, _resolved_source_id, _last_error = await _pre_play_telegram_stream(candidates, None)
    if not stream_url or not stream_url.startswith("tg://"):
        # Nothing Telegram-backed to warm; not an error from the client's view.
        return _api_response(
            {"status": "noop", "video_id": canonical_id},
            status_code=status.HTTP_200_OK,
            cache_control="private, no-store",
        )

    prewarm_state = start_prewarm(
        stream_url[len("tg://"):], canonical_id, source_id=_resolved_source_id,
        connection_factory=connection_factory,
    )
    client_ip, user_agent = client_from_request(request)
    record_usage_event(KIND_PREWARM, canonical_id, status.HTTP_202_ACCEPTED,
                       client_ip=client_ip, user_agent=user_agent,
                       device_id=getattr(request.state, "usage_device_id", None))
    return _api_response(
        {"status": prewarm_state, "video_id": canonical_id},
        status_code=status.HTTP_202_ACCEPTED,
        cache_control="private, no-store",
    )


def _descriptor_meta(conn: db.Connection, canonical_id: str) -> dict[str, Any]:
    """Read duration, file size and codec for a video, or return an empty dict when absent."""
    meta = {}
    if "videos" in _get_existing_tables(conn):
        try:
            row = conn.execute(
                "SELECT duration, file_size_bytes, video_codec FROM videos WHERE id = %s",
                (canonical_id,),
            ).fetchone()
        except Exception:
            # The column arrives with migration 0022, and a failed statement
            # leaves this transaction unusable: describe nothing rather than
            # retry a query that cannot commit.
            logger.debug("Codec column unavailable in the catalog", exc_info=True)
            return {}
        if row:
            codec = str(row[2]).strip() if row[2] is not None else ""
            meta = {
                "duration": float(row[0]) if row[0] is not None else None,
                "file_size": int(row[1]) if row[1] is not None else None,
                "width": None,
                "height": None,
                "codec": codec or None,
            }
    return meta


def _load_descriptor_context(
    request: Request, token: str, clean_id: str, include_sources: bool = False,
    source_id: str | None = None,
) -> tuple[str, list[str], dict[str, Any]] | None:
    """Verify the session and load the canonical ID, candidate sources, and metadata, or None when the video is unavailable."""
    conn = _db_connection(request)
    try:
        _verify_client_session(conn, token)
        candidates = _get_stream_candidate_ids(clean_id, conn)
        canonical_id = _library_video_id(conn, clean_id, candidates)
        if not _is_video_visible_and_playable(conn, canonical_id):
            return None
        meta = _descriptor_meta(conn, canonical_id)
        meta["sources"] = _playback_sources(conn, canonical_id, candidates) if include_sources or source_id else []
        return canonical_id, candidates, meta
    finally:
        conn.close()


async def _first_telegram_variants(candidates: list[str]) -> tuple[Any, Any]:
    """Try Telegram candidates in order and return the first variant metadata found, plus the last error seen."""
    variants_data = None
    last_error = None
    for cand_id in candidates:
        try:
            prov_name, raw_id = _parse_play_id(cand_id)
        except Exception as exc:
            last_error = exc
            continue

        if prov_name != "telegram":
            continue

        vdata, error = await _fetch_telegram_variants(cand_id, raw_id)
        if error is not None:
            last_error = error
        if vdata is not None:
            variants_data = vdata
            break
    return variants_data, last_error


async def _load_descriptor_context_response(
    request: Request, token: str, clean_id: str, include_sources: bool, source_id: str | None,
) -> tuple[str, list[str], dict[str, Any]] | Response | None:
    try:
        return await _run_in_thread(
            _load_descriptor_context, request, token, clean_id, include_sources, source_id,
        )
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)
    except Exception as exc:
        logger.exception("Error verifying auth for playback descriptor: %s", exc)
        return _api_response(
            {"error": "Database lookup failed"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


async def _playback_source_descriptors(
    canonical_id: str,
    sources: list[dict[str, str]],
    meta: dict[str, Any],
    preferred_variants: Any,
) -> list[dict[str, Any]]:
    """Return safe, source-pinned renditions for the combined player selector."""
    preferred_candidate = preferred_variants.get("video_id") if isinstance(preferred_variants, dict) else None

    async def describe(source: dict[str, str]) -> dict[str, Any] | None:
        candidate = source["candidate"]
        if candidate == preferred_candidate:
            variants_data = preferred_variants
        else:
            try:
                _, raw_id = _parse_play_id(candidate)
            except Exception:
                return None
            async with semaphore:
                variants_data, error = await _fetch_telegram_variants(candidate, raw_id)
            if error is not None:
                return None

        renditions = _build_playback_descriptor(canonical_id, variants_data, meta).to_dict()["renditions"]
        for rendition in renditions:
            path = rendition["stream_path"]
            rendition["stream_path"] = f"{path}{'&' if '?' in path else '?'}source_id={source['id']}"
            rendition["id"] = f"source:{source['id']}:{rendition['id']}"
            rendition["source_label"] = source["label"]
            rendition["label"] = f"{source['label']} · {rendition['label']}"
        return {"id": source["id"], "label": source["label"], "renditions": renditions}

    semaphore = asyncio.Semaphore(3)
    described = await asyncio.gather(*(describe(source) for source in sources))
    return [source for source in described if source is not None]


def _descriptor_error_response(last_error: Any, clean_id: str) -> JSONResponse:
    """Map the last Telegram variant lookup failure to the playback descriptor error response."""
    if isinstance(last_error, HTTPException):
        if last_error.status_code == 403:
            return _api_response(
                {"error": "Telegram channel is not authorized", "code": "CHANNEL_UNAUTHORIZED"},
                status_code=status.HTTP_403_FORBIDDEN,
                cache_control="private, no-store",
            )
        if last_error.status_code == 404:
            return _api_response(
                {"error": "Video variants unavailable", "code": "NOT_FOUND"},
                status_code=status.HTTP_404_NOT_FOUND,
                cache_control="private, no-store",
            )
    return _api_response(
        {
            "type": "https://adulthub.media/errors/video-source-unavailable",
            "title": "Video Source Unavailable",
            "status": 502,
            "detail": f"None of the registered sources for video {clean_id} could be reached.",
            "code": "SOURCE_UNAVAILABLE",
        },
        status_code=status.HTTP_502_BAD_GATEWAY,
        cache_control="private, no-store",
    )


async def _playback_descriptor_response(
    canonical_id: str,
    candidates: list[str],
    meta: dict[str, Any],
    clean_id: str,
    source_id: str | None,
) -> JSONResponse:
    source_rows = meta.get("sources", [])
    if source_id is not None:
        selected = next((source["candidate"] for source in source_rows if source["id"] == source_id), None)
        if selected is None:
            return _api_response({"error": "Source not found or unavailable"}, status_code=404, cache_control="private, no-store")
        candidates = [selected]

    variants_data, last_error = await _first_telegram_variants(candidates)
    if variants_data is None and last_error is not None:
        return _descriptor_error_response(last_error, clean_id)

    result = _build_playback_descriptor(canonical_id, variants_data, meta).to_dict()
    if source_id is not None:
        source_rows = [source for source in source_rows if source["id"] == source_id]
        result["stream_path"] += f"{'&' if '?' in result['stream_path'] else '?'}source_id={source_id}"
        for rendition in result["renditions"]:
            path = rendition["stream_path"]
            rendition["stream_path"] = f"{path}{'&' if '?' in path else '?'}source_id={source_id}"
    result["sources"] = await _playback_source_descriptors(canonical_id, source_rows, meta, variants_data)
    return _api_response(result, status_code=status.HTTP_200_OK, cache_control="private, no-store")


@router.get("/api/v1/playback/{video_id:path}")
@router.get("/api/v1/playback/renditions/{video_id:path}")
async def get_playback_descriptor_endpoint(
    request: Request,
    video_id: str,
    source_id: str | None = Query(None),
    include_sources: bool = Query(False),
) -> JSONResponse:
    """Discover playback descriptor and available pre-existing Direct Play renditions."""
    if any(key not in {"source_id", "include_sources"} for key in request.query_params):
        return _api_response(
            {"error": "Unsupported query parameter on playback descriptor endpoint."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )
    try:
        token = _extract_bearer_token(request)
        clean_id = _clean_str_filter(video_id, "video_id")
        if clean_id.startswith("renditions/"):
            clean_id = clean_id[len("renditions/"):]
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    if not clean_id:
        return _api_response(
            {"error": "video_id is required"},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    if source_id is not None and not _valid_source_id(source_id):
        return _api_response({"error": "Invalid source_id"}, status_code=400, cache_control="private, no-store")

    db_res = await _load_descriptor_context_response(request, token, clean_id, include_sources, source_id)
    if isinstance(db_res, Response):
        return db_res

    if db_res is None:
        return _api_response(
            {"error": "Video not found or unavailable"},
            status_code=status.HTTP_404_NOT_FOUND,
            cache_control="private, no-store",
        )

    canonical_id, candidates, meta = db_res
    return await _playback_descriptor_response(canonical_id, candidates, meta, clean_id, source_id)


# ---------------------------------------------------------------------------
# User State: Watch Progress Endpoints
# ---------------------------------------------------------------------------


def _resolve_canonical_video_id(conn: db.Connection, requested_id: str) -> str:
    """Resolve video ID to its canonical keeper ID using active duplicate decisions and video_sources."""
    clean_id = str(requested_id).strip()
    if not clean_id:
        return clean_id
    tables = _get_existing_tables(conn)
    current_id = clean_id
    visited: set[str] = set()
    for _ in range(5):
        if current_id in visited:
            break
        visited.add(current_id)
        next_id = None
        if "video_duplicate_decisions" in tables:
            row = conn.execute(
                "SELECT keeper_id FROM video_duplicate_decisions WHERE loser_id = %s AND state = 'active'",
                (current_id,),
            ).fetchone()
            if row and row[0] and str(row[0]) != current_id:
                next_id = str(row[0])
        if not next_id and "video_sources" in tables:
            row = conn.execute(
                "SELECT video_id FROM video_sources WHERE source_id = %s AND video_id != %s AND is_active = 1",
                (current_id, current_id),
            ).fetchone()
            if row and row[0] and str(row[0]) != current_id:
                next_id = str(row[0])
        if next_id:
            current_id = next_id
        else:
            break
    return current_id


def _get_video_alias_ids(conn: db.Connection, requested_id: str) -> tuple[str, list[str]]:
    """Return canonical ID and all associated alias IDs (keeper, loser, sources)."""
    canonical_id = _resolve_canonical_video_id(conn, requested_id)
    alias_ids = {canonical_id, requested_id.strip()}
    tables = _get_existing_tables(conn)
    if "video_duplicate_decisions" in tables:
        rows = conn.execute(
            "SELECT loser_id FROM video_duplicate_decisions WHERE keeper_id = %s AND state = 'active'",
            (canonical_id,),
        ).fetchall()
        for r in rows:
            if r and r[0]:
                alias_ids.add(str(r[0]))
    if "video_sources" in tables:
        rows = conn.execute(
            "SELECT source_id FROM video_sources WHERE video_id = %s AND is_active = 1",
            (canonical_id,),
        ).fetchall()
        for r in rows:
            if r and r[0]:
                alias_ids.add(str(r[0]))
    return canonical_id, list(alias_ids)


def _validate_progress_video_id(video_id: Any) -> str:
    clean_id = _clean_str_filter(video_id, "video_id", max_len=255)
    if not clean_id or "\x00" in clean_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid video_id parameter.",
        )
    return clean_id


@router.put("/api/v1/user/hidden/{video_id:path}")
@router.delete("/api/v1/user/hidden/{video_id:path}")
async def set_hidden_video(request: Request, video_id: str) -> JSONResponse:
    """Hide or restore a canonical video for the signed-in account."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    hide = request.method == "PUT"

    def execute():
        conn = _db_connection(request)
        try:
            user_id = _verify_client_session(conn, token)["user_id"]
            canonical_id, aliases = _get_video_alias_ids(conn, clean_id)
            if hide:
                row = conn.execute("SELECT id FROM videos WHERE id = %s", (canonical_id,)).fetchone()
                if row is None:
                    return _api_response({"error": "Video not found"}, 404, "private, no-store")
                conn.execute(
                    "INSERT INTO client_user_hidden_videos (user_id, video_id) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING", (user_id, canonical_id),
                )
            else:
                conn.execute(
                    "DELETE FROM client_user_hidden_videos WHERE user_id = %s AND video_id = ANY(%s)",
                    (user_id, aliases),
                )
            conn.commit()
            invalidate_discovery_cache(user_id)
        finally:
            conn.close()
        return _api_response({"ok": True}, 200, "private, no-store")

    try:
        return await _run_in_thread(execute)
    except AuthenticationFailed as exc:
        return _auth_validation_error_response(exc)
    except Exception:
        logger.exception("Could not change hidden catalog videos")
        return _api_response({"error": "Could not change hidden videos"}, 500, "private, no-store")


@router.get("/api/v1/user/watch/{video_id:path}")
@router.get("/api/v1/me/progress/{video_id:path}")
async def get_user_watch_progress(request: Request, video_id: str) -> JSONResponse:
    """Fetch authenticated owner-scoped watch progress for a video, resolving canonical duplicate aliases."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            try:
                session = _verify_client_session(conn, token)
            except AuthenticationFailed as exc:
                return _api_response(
                    {"error": str(exc)},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    cache_control="private, no-store",
                )
            user_id = session["user_id"]
            canonical_id, alias_ids = _get_video_alias_ids(conn, clean_id)

            placeholders = ", ".join(["%s"] * len(alias_ids))
            query = (
                f"SELECT video_id, position_seconds, duration_seconds, played_percentage, is_played, last_watched_at "
                f"FROM client_user_watch_progress "
                f"WHERE user_id = %s AND video_id IN ({placeholders}) "
                f"ORDER BY last_watched_at DESC, played_percentage DESC "
                f"LIMIT 1"
            )
            row = conn.execute(query, [user_id] + alias_ids).fetchone()
            if not row:
                return _api_response(
                    {
                        "type": "https://adulthub.media/errors/not-found",
                        "title": "Watch Progress Not Found",
                        "status": 404,
                        "detail": f"No watch progress recorded for video {clean_id}.",
                        "code": "NOT_FOUND",
                    },
                    status_code=status.HTTP_404_NOT_FOUND,
                    cache_control="private, no-store",
                )

            last_watched = row[5]
            if isinstance(last_watched, (int, float)):
                last_watched_str = datetime.datetime.fromtimestamp(last_watched, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            elif hasattr(last_watched, "isoformat"):
                last_watched_str = last_watched.isoformat().replace("+00:00", "Z")
            else:
                last_watched_str = str(last_watched)
            if not last_watched_str.endswith("Z") and "+" not in last_watched_str[10:]:
                last_watched_str += "Z"

            dto = WatchProgressDTO(
                video_id=canonical_id,
                position_seconds=int(row[1]),
                duration_seconds=int(row[2]),
                played_percentage=float(row[3]),
                is_played=bool(row[4]),
                last_watched_at=last_watched_str,
            )
            return _api_response(dto.to_dict(), status_code=status.HTTP_200_OK, cache_control="private, no-store")
        finally:
            conn.close()

    return await _run_in_thread(_execute)


def _progress_field_error(pos: Any, dur: Any, is_played: Any, pct: Any) -> JSONResponse | None:
    """Return a 400 response for the first invalid watch progress field, or None when every field is valid."""
    if not isinstance(pos, int) or isinstance(pos, bool) or pos < 0:
        return _api_response(
            {"error": "Field 'position_seconds' must be a non-negative integer."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    if not isinstance(dur, int) or isinstance(dur, bool) or dur < 0:
        return _api_response(
            {"error": "Field 'duration_seconds' must be a non-negative integer."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    if not isinstance(is_played, bool):
        return _api_response(
            {"error": "Field 'is_played' must be a boolean."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    if pct is not None:
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or pct < 0.0 or pct > 100.0:
            return _api_response(
                {"error": "Field 'played_percentage' must be a number between 0.0 and 100.0."},
                status_code=status.HTTP_400_BAD_REQUEST,
                cache_control="private, no-store",
            )
    return None


def _upsert_user_watch_progress(
    request: Request,
    token: str,
    clean_id: str,
    pos: int,
    dur: int,
    played_percentage: float,
    is_played: bool,
    last_watched_at: datetime.datetime,
) -> JSONResponse:
    """Upsert watch progress for the session owner under the canonical video ID."""
    conn = _db_connection(request)
    try:
        try:
            session = _verify_client_session(conn, token)
        except AuthenticationFailed as exc:
            return _api_response(
                {"error": str(exc)},
                status_code=status.HTTP_401_UNAUTHORIZED,
                cache_control="private, no-store",
            )
        user_id = session["user_id"]
        canonical_id = _resolve_canonical_video_id(conn, clean_id)

        conn.execute(
            "INSERT INTO client_user_watch_progress ("
            "user_id, video_id, position_seconds, duration_seconds, played_percentage, is_played, last_watched_at, created_at, updated_at"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT (user_id, video_id) DO UPDATE SET "
            "position_seconds = EXCLUDED.position_seconds, "
            "duration_seconds = EXCLUDED.duration_seconds, "
            "played_percentage = EXCLUDED.played_percentage, "
            "is_played = EXCLUDED.is_played, "
            "last_watched_at = EXCLUDED.last_watched_at, "
            "updated_at = CURRENT_TIMESTAMP",
            (user_id, canonical_id, pos, dur, played_percentage, is_played, last_watched_at),
        )
        conn.commit()
        invalidate_discovery_cache(user_id)
        return _api_response({"ok": True}, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    finally:
        conn.close()


@router.put("/api/v1/user/watch/{video_id:path}")
@router.put("/api/v1/me/progress/{video_id:path}")
async def put_user_watch_progress(request: Request, video_id: str) -> JSONResponse:
    """Upsert authenticated owner-scoped watch progress for a video, resolving canonical duplicate aliases."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except (AuthenticationFailed, BoundedValidationError, HTTPException) as exc:
        return _auth_validation_error_response(exc)

    body_dict, err_resp = await _parse_json_object(request)
    if err_resp is not None:
        return err_resp
    assert body_dict is not None

    pos = body_dict.get("position_seconds")
    dur = body_dict.get("duration_seconds")
    is_played = body_dict.get("is_played")
    field_err = _progress_field_error(pos, dur, is_played, body_dict.get("played_percentage"))
    if field_err is not None:
        return field_err
    played_percentage = round(min(100.0, max(0.0, (pos / dur) * 100.0)), 2) if dur > 0 else 0.0

    if "last_watched_at" in body_dict and body_dict["last_watched_at"] is not None:
        raw_stamp = body_dict["last_watched_at"]
        if not isinstance(raw_stamp, str):
            return _api_response(
                {"error": "Field 'last_watched_at' must be an ISO 8601 string."},
                status_code=status.HTTP_400_BAD_REQUEST,
                cache_control="private, no-store",
            )
        try:
            last_watched_at = datetime.datetime.fromisoformat(raw_stamp.replace("Z", "+00:00"))
        except Exception:
            return _api_response(
                {"error": "Invalid 'last_watched_at' datetime format."},
                status_code=status.HTTP_400_BAD_REQUEST,
                cache_control="private, no-store",
            )
    else:
        last_watched_at = datetime.datetime.now(datetime.timezone.utc)

    return await _run_in_thread(
        _upsert_user_watch_progress,
        request,
        token,
        clean_id,
        pos,
        dur,
        played_percentage,
        is_played,
        last_watched_at,
    )


@router.delete("/api/v1/user/watch/{video_id:path}")
@router.delete("/api/v1/me/progress/{video_id:path}")
async def delete_user_watch_progress(request: Request, video_id: str) -> JSONResponse:
    """Clear watch progress for a video and any active duplicate aliases."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            try:
                session = _verify_client_session(conn, token)
            except AuthenticationFailed as exc:
                return _api_response(
                    {"error": str(exc)},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    cache_control="private, no-store",
                )
            user_id = session["user_id"]
            canonical_id, alias_ids = _get_video_alias_ids(conn, clean_id)
            placeholders = ", ".join(["%s"] * len(alias_ids))
            conn.execute(
                f"DELETE FROM client_user_watch_progress WHERE user_id = %s AND video_id IN ({placeholders})",
                [user_id] + alias_ids,
            )
            conn.commit()
            invalidate_discovery_cache(user_id)
            return _api_response({"deleted": True}, status_code=status.HTTP_200_OK, cache_control="private, no-store")
        finally:
            conn.close()

    return await _run_in_thread(_execute)


# ---------------------------------------------------------------------------
# Favorites Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/v1/user/favorites")
async def get_user_favorites(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    sort: str = Query("latest"),
    direction: str | None = Query(None),
) -> JSONResponse:
    """List authenticated user favorites with deterministic pagination and canonical alias resolution."""
    if sort not in {"latest", "title", "duration"}:
        return _api_response(
            {"error": "Invalid sort parameter. Must be 'latest', 'title', or 'duration'."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    clean_direction = direction.lower().strip() if direction is not None else None
    if clean_direction is not None and clean_direction not in {"asc", "desc"}:
        return _api_response(
            {"error": "Invalid direction parameter. Must be 'asc' or 'desc'."},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    try:
        token = _extract_bearer_token(request)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            user_id = session["user_id"]
            result = query_catalog_videos(
                conn,
                user_id=user_id,
                is_favorite=True,
                sort=sort,
                direction=clean_direction,
                offset=offset,
                limit=limit,
            )
            return result.to_dict()
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying user favorites: %s", exc)
        return _api_response(
            {"error": "Failed to query user favorites"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.get("/api/v1/user/favorites/{video_id:path}")
async def get_user_favorite_status(request: Request, video_id: str) -> JSONResponse:
    """Check if video is in authenticated user favorites, resolving canonical duplicate aliases."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            user_id = session["user_id"]
            canonical_id, alias_ids = _get_video_alias_ids(conn, clean_id)
            tables = _get_existing_tables(conn)
            is_fav = False
            if "client_user_favorites" in tables:
                placeholders = ", ".join(["%s"] * len(alias_ids))
                row = conn.execute(
                    f"SELECT 1 FROM client_user_favorites WHERE user_id = %s AND video_id IN ({placeholders}) LIMIT 1",
                    [user_id] + alias_ids,
                ).fetchone()
                is_fav = bool(row)
            return {"video_id": canonical_id, "is_favorite": is_fav}
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error querying favorite status: %s", exc)
        return _api_response(
            {"error": "Failed to query favorite status"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.put("/api/v1/user/favorites/{video_id:path}")
@router.post("/api/v1/user/favorites/{video_id:path}")
async def put_user_favorite(request: Request, video_id: str) -> JSONResponse:
    """Add video to authenticated user favorites, resolving canonical duplicate aliases."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            user_id = session["user_id"]
            canonical_id = _resolve_canonical_video_id(conn, clean_id)
            tables = _get_existing_tables(conn)
            # Verify video exists in catalog
            row = conn.execute("SELECT 1 FROM videos WHERE id = %s", (canonical_id,)).fetchone()
            if not row and "video_sources" in tables:
                row = conn.execute(
                    "SELECT 1 FROM video_sources WHERE source_id = %s OR video_id = %s",
                    (canonical_id, canonical_id),
                ).fetchone()
            if not row:
                return _api_response(
                    {
                        "type": "https://adulthub.media/errors/not-found",
                        "title": "Video Not Found",
                        "status": 404,
                        "detail": f"Video '{clean_id}' was not found.",
                        "code": "NOT_FOUND",
                    },
                    status_code=status.HTTP_404_NOT_FOUND,
                    cache_control="private, no-store",
                )

            if "client_user_favorites" in tables:
                conn.execute(
                    "INSERT INTO client_user_favorites (user_id, video_id, created_at) "
                    "VALUES (%s, %s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (user_id, video_id) DO NOTHING",
                    (user_id, canonical_id),
                )
                conn.commit()
            invalidate_discovery_cache(user_id)
            return {"video_id": canonical_id, "is_favorite": True}
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        if isinstance(data, JSONResponse):
            return data
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error adding favorite: %s", exc)
        return _api_response(
            {"error": "Failed to add favorite"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


@router.delete("/api/v1/user/favorites/{video_id:path}")
async def delete_user_favorite(request: Request, video_id: str) -> JSONResponse:
    """Remove video and any duplicate aliases from authenticated user favorites."""
    try:
        token = _extract_bearer_token(request)
        clean_id = _validate_progress_video_id(video_id)
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except (BoundedValidationError, HTTPException) as exc:
        msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _api_response(
            {"error": msg},
            status_code=status.HTTP_400_BAD_REQUEST,
            cache_control="private, no-store",
        )

    def _execute():
        conn = _db_connection(request)
        try:
            session = _verify_client_session(conn, token)
            user_id = session["user_id"]
            canonical_id, alias_ids = _get_video_alias_ids(conn, clean_id)
            tables = _get_existing_tables(conn)
            if "client_user_favorites" in tables:
                placeholders = ", ".join(["%s"] * len(alias_ids))
                conn.execute(
                    f"DELETE FROM client_user_favorites WHERE user_id = %s AND video_id IN ({placeholders})",
                    [user_id] + alias_ids,
                )
                conn.commit()
            invalidate_discovery_cache(user_id)
            return {"video_id": canonical_id, "is_favorite": False}
        finally:
            conn.close()

    try:
        data = await _run_in_thread(_execute)
        return _api_response(data, status_code=status.HTTP_200_OK, cache_control="private, no-store")
    except AuthenticationFailed as exc:
        return _api_response(
            {"error": str(exc)},
            status_code=status.HTTP_401_UNAUTHORIZED,
            cache_control="private, no-store",
        )
    except Exception as exc:
        logger.exception("Unexpected error removing favorite: %s", exc)
        return _api_response(
            {"error": "Failed to remove favorite"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            cache_control="private, no-store",
        )


# ---------------------------------------------------------------------------
# Testable Integration Seam & Opt-in Staging
# ---------------------------------------------------------------------------


from resolver.playback_handoff import router as playback_handoff_router  # noqa: E402

router.include_router(playback_handoff_router)


def create_desktop_integration_app(db_url: str | None = None) -> FastAPI:
    """Create an isolated FastAPI application mounted with the Desktop API slice.

    Provides a testable integration seam without modifying default production resolver routes.
    Explicit db_url scopes database connection to this app instance only.
    Isolated test apps without an explicit db_url are prevented from connecting to production.
    """
    integration_app = FastAPI(title="Adult-Hub Desktop API", version=APP_VERSION)
    integration_app.state.isolated_desktop_app = True
    integration_app.state.db_url = db_url

    @integration_app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(request: Request, exc: RequestValidationError):
        resp = await request_validation_exception_handler(request, exc)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @integration_app.middleware("http")
    async def _enforce_no_store_on_api_v1(request: Request, call_next):
        response = await call_next(request)
        if (
            request.url.path == "/api/v1"
            or request.url.path.startswith("/api/v1/")
        ):
            # Artwork handlers set their own policy: image bodies are privately
            # cacheable (ETag + max-age), errors stay no-store. The Cache-Control
            # presence check keeps unmatched paths (legacy redirects) enforced.
            if request.url.path.startswith("/api/v1/artwork/") and "Cache-Control" in response.headers:
                return response
            if request.url.path != "/api/v1/version":
                response.headers["Cache-Control"] = "private, no-store"
            elif response.status_code >= 400 or "no-store" in response.headers.get("Cache-Control", ""):
                response.headers["Cache-Control"] = "private, no-store"
        return response

    integration_app.include_router(router)
    return integration_app


def mount_desktop_api(app: FastAPI, *, force: bool = False) -> bool:
    """Mount the Desktop API router on an existing FastAPI app if explicitly opted in.

    Returns True if mounted, False otherwise.
    Ensures mounted routes take precedence over legacy catch-all routes like /api/{rest:path}.
    """
    if force or parse_bool(os.getenv("ADULT_HUB_ENABLE_DESKTOP_API", "false")):
        existing_paths = {getattr(r, "path", None) for r in app.router.routes}
        if "/api/v1/version" in existing_paths:
            return True

        catch_all_idx = None
        for i, r in enumerate(app.router.routes):
            if getattr(r, "path", "") in ("/api/{rest:path}", "/api/{rest}"):
                catch_all_idx = i
                break

        before_count = len(app.router.routes)
        app.include_router(router)
        new_routes = app.router.routes[before_count:]

        if catch_all_idx is not None and catch_all_idx < before_count:
            del app.router.routes[before_count:]
            for r in reversed(new_routes):
                app.router.routes.insert(catch_all_idx, r)
        return True
    return False
