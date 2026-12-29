import os
import time
import asyncio
import faulthandler
import inspect
import signal
from contextlib import asynccontextmanager
from common import db
from common.job_queue import ALL_ACTIONS
from common.logging_setup import configure_logging
import ipaddress
import socket
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlparse, urljoin
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import RedirectResponse, StreamingResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx

from resolver.providers import (
    get_provider,
    list_providers,
    ensure_config_providers_registered,
)
from resolver.providers._http import get_shared_client, aclose_shared_client
from resolver import admin as admin_module
from resolver.admin import router as admin_router
from resolver.admin_v2_errors import configure_activity_database, v2_error_response
from resolver.pairing_routes import admin_pairing_router
from common.app_version import __version__ as APP_VERSION
from resolver.metrics import resolver_metrics
from resolver.playback_attempts import record_playback_attempt
from resolver import play_signing
from resolver import client_api_access
from resolver import client_rate_limit
from resolver.client_phash import (
    is_legacy_alias_request as _is_client_phash_alias,
    mount_client_phash_api,
)
from common import transfer_priority
from common.client_auth.service import verify_access_token
from resolver.usage_stats import (
    KIND_SCAN,
    KIND_PLAYBACK,
    bind_playback_session_id,
    client_from_request,
    record_stream_usage,
    record_usage_event,
    usage_summary,
)
from resolver.catalog_api import (
    router as catalog_api_router,
)
from resolver.proxy_utils import looks_like_playlist, _parse_range_request, rewrite_m3u8_playlist  # noqa: F401
from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response as _proxy_telegram_response_impl
from resolver.stream_cache import (
    PersistentLRUCache,
    cache_ttl_for_provider,
)

logger = configure_logging("resolver")
class AdminStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-store"
        return response


app = FastAPI(title="Adult-Hub Resolver", version=APP_VERSION)
WORKER_METRIC_ACTIONS = frozenset(ALL_ACTIONS)
WORKER_METRIC_STATES = frozenset({"queued", "processing", "done", "failed", "cancelled"})
configure_activity_database(lambda: admin_module.HUB_DB_URL)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(request: Request, exc: RequestValidationError):
    # FastAPI raises parameter validation errors outside APIRoute's handler wrapper.
    # Keep v1's standard response while presenting the documented v2 contract.
    if request.url.path.startswith("/admin/api/v2/"):
        return v2_error_response(400, "Invalid request parameters.")
    if request.url.path.startswith("/api/v1/"):
        resp = await request_validation_exception_handler(request, exc)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp
    return await request_validation_exception_handler(request, exc)


@app.middleware("http")
async def prevent_admin_v2_api_caching(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/admin/api/v2/"):
        if request.url.path.startswith("/admin/api/v2/pairing/") or "private" in response.headers.get("Cache-Control", ""):
            response.headers["Cache-Control"] = "private, no-store"
        else:
            response.headers["Cache-Control"] = "no-store"
    elif request.url.path == "/api/v1" or request.url.path.startswith("/api/v1/"):
        # Artwork handlers set their own policy: image bodies are privately
        # cacheable (ETag + max-age), errors stay no-store. The Cache-Control
        # presence check keeps unmatched paths (legacy redirects) enforced.
        if request.url.path.startswith("/api/v1/artwork/") and "Cache-Control" in response.headers:
            pass
        elif request.url.path != "/api/v1/version":
            response.headers["Cache-Control"] = "private, no-store"
        elif response.status_code >= 400 or "no-store" in response.headers.get("Cache-Control", ""):
            response.headers["Cache-Control"] = "private, no-store"
    return response


@app.middleware("http")
async def require_client_session_for_legacy_api(request: Request, call_next):
    """Require a paired session on the legacy client endpoints once configured.

    Private peers (loopback, LAN, tailnet) keep working exactly as today under the
    default policy, so nothing changes for home clients; a public peer must
    present a Bearer token before it can browse the catalog or start a stream.
    """
    if client_api_access.requires_session(request.url.path, client_api_access.client_ip(request)):
        token = ""
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            token = credential.strip()
        authorized = False
        if token:
            def _verify() -> bool:
                conn = db.connect(admin_module.HUB_DB_URL)
                try:
                    return verify_access_token(conn, token) is not None
                finally:
                    conn.close()
            try:
                authorized = await asyncio.to_thread(_verify)
            except Exception:
                logger.warning("Client session check failed", exc_info=True)
        if not authorized:
            return JSONResponse(
                {"error": "Pair this device to use the catalog.", "code": "client_session_required"},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="Adult Hub"', "Cache-Control": "no-store"},
            )
    return await call_next(request)


@app.middleware("http")
async def limit_client_requests(request: Request, call_next):
    """Cap how much playback one public client can start per minute.

    Every uncached stream start costs a Telegram reference resolution and the
    account's flood guard is shared with the sync pipeline, so a public client
    spends a budget instead of an unlimited allowance. Private peers are exempt:
    the household must not be throttled mid-film.
    """
    kind = client_rate_limit.request_class(request.url.path)
    if kind is None or client_rate_limit.budget(kind) == 0:
        return await call_next(request)
    host = client_api_access.client_ip(request) or ""
    if not host or client_rate_limit.is_exempt(host):
        return await call_next(request)

    def _count() -> bool:
        conn = db.connect(admin_module.HUB_DB_URL)
        try:
            return client_rate_limit.allows(conn, kind, host)
        finally:
            conn.close()

    try:
        allowed = await asyncio.to_thread(_count)
    except Exception:
        # A limiter outage must not stop playback: let the request through.
        logger.warning("Client rate limit check failed", exc_info=True)
        return await call_next(request)

    if not allowed:
        logger.warning("Client rate limit exceeded: %s on %s", host, kind)
        return JSONResponse(
            {"error": "Too many requests.", "code": "rate_limited"},
            status_code=429,
            headers={"Retry-After": str(client_rate_limit.WINDOW_SECONDS),
                     "Cache-Control": "no-store"},
        )
    return await call_next(request)


@app.middleware("http")
async def require_optional_admin_token(request: Request, call_next):
    path = request.url.path.rstrip("/")
    token = admin_module.ADMIN_ACCESS_TOKEN
    # The three client pHash operations that legacy clients call through the admin
    # prefix authenticate with their own client session, never with the admin
    # secret.  Only those exact method/path pairs skip this middleware; the rest of
    # the admin API (including /video-phash/status and /video-phash/frames) stays
    # protected.
    # /admin/usage/summary answers the admin panel's Usage section and names client
    # accounts, addresses and user agents, so it belongs behind the same secret even
    # though it predates the /admin/api/v2 prefix.
    panel_paths = {"/admin", "/admin/v2", "/admin/usage/summary"}
    if token and (path in panel_paths or path.startswith("/admin/api/v2/")) \
            and not _is_client_phash_alias(request.url.path, request.method):
        if admin_module._admin_blocked(request):
            return JSONResponse({"error": "Admin access denied."}, status_code=403,
                                headers={"Cache-Control": "no-store"})
        if request.method in {"GET", "HEAD"} and request.url.path in {"/admin", "/admin/v2", "/admin/v2/"}:
            return RedirectResponse("/admin/", headers={"Cache-Control": "no-store"})
        if not admin_module.admin_security.valid_access_token(request.headers.get("authorization", ""), token):
            return JSONResponse({"error": "Admin token required."}, status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="Adult Hub Admin", charset="UTF-8"',
                                         "Cache-Control": "no-store"})
    return await call_next(request)


@app.middleware("http")
async def observe_http_requests(request: Request, call_next):
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        route = request.scope.get("route")
        route_name = getattr(route, "path", "unmatched")
        resolver_metrics.record_request(request.method, route_name, 500,
                                        time.perf_counter() - started)
        raise

    route = request.scope.get("route")
    route_name = getattr(route, "path", "unmatched")
    stream = "/play/" in route_name and route_name.endswith("/stream")
    body_iterator = response.body_iterator

    async def observed_body():
        try:
            async for chunk in body_iterator:
                yield chunk
        finally:
            resolver_metrics.record_request(
                request.method, route_name, response.status_code,
                time.perf_counter() - started, stream=stream,
            )

    response.body_iterator = observed_body()
    return response


app.include_router(admin_router)
app.include_router(admin_pairing_router)
app.mount(
    "/admin/assets-v2",
    AdminStaticFiles(directory=Path(__file__).parent / "static" / "admin-v2", check_dir=False),
    name="admin-assets-v2",
)

# Load configuration and initialize provider addresses (Telegram-only).
# Telegram is always registered by the providers package. A config that
# enables a provider which is not registered fails fast here.
app_config = None
try:
    from common.config_loader import load_config, ConfigError
    app_config = load_config()
    for prov_name, src in app_config.sources.items():
        if src.address:
            try:
                p = get_provider(prov_name)
                p.set_address(src.address)
                logger.info("Initialized provider '%s' with address %s", prov_name, src.address)
            except KeyError:
                pass
    ensure_config_providers_registered(app_config)
except ConfigError as ce:
    logger.critical("FATAL CONFIG ERROR: %s", ce)
    raise SystemExit(f"FATAL CONFIG ERROR: {ce}")
except (RuntimeError, ValueError) as ext_e:
    logger.critical("FATAL PROVIDER ERROR: %s", ext_e)
    raise
except SystemExit:
    raise
except Exception as e:
    logger.critical("FATAL CONFIG ERROR: configuration loader failed unexpectedly: %s", e)
    raise SystemExit(1)

# All resolver endpoints live under /admin (panel, api, play, px).
# Caddy forwards /admin* directly here (without stripping), and direct access
# on :8090 works identically. Legacy paths (/health, /api/*, /play/*, /px)
# return 307 -> /admin/* for older clients.
api = APIRouter(prefix="/admin")
api.include_router(catalog_api_router)


def _process_health() -> dict:
    """Liveness state built from process memory only; performs no I/O."""
    return {
        "status": "ok",
        "version": APP_VERSION,
        "providers": list(list_providers().keys()),
    }


def _provider_health() -> dict:
    """Provider health including the persisted stream-cache size.

    ``len(cache)`` opens a PostgreSQL connection when the persistent cache is
    enabled, so event-loop callers run this through ``asyncio.to_thread``.
    """
    return {**_process_health(), "cache_entries": len(cache)}


def _admin_extra():
    return _provider_health()


def _admin_cache_clear() -> int:
    """Clear the resolver cache and return its unique live entry count."""
    return cache.clear()


app.state.admin_extra = _admin_extra
app.state.admin_cache_clear = _admin_cache_clear


async def _on_shutdown():
    """Shutdown cleanup: close all resources. Called by lifespan and directly in tests."""
    try:
        await aclose_shared_client()
    except Exception:
        logger.debug("Ignored exception closing shared HTTP client")
    # Bounded parallel Telegram streaming (v1, opt-in): let the provider
    # close its own resources (including the shared stream manager, if one
    # was created). provider.close() creates nothing; never fail shutdown.
    try:
        tg_prov = get_provider("telegram")
        _close = getattr(tg_prov, "close", None)
        if callable(_close):
            try:
                _res = _close()
                if inspect.isawaitable(_res):
                    await asyncio.wait_for(_res, timeout=5.0)
            except Exception:
                logger.debug("Ignored exception closing Telegram provider")
    except Exception:
        logger.debug("Ignored exception in _on_shutdown")
    try:
        cache.close()
    except Exception:
        logger.debug("Ignored exception closing stream cache")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Application lifespan: clean up resources on shutdown (H-7: replaces deprecated on_event)."""
    _enable_stall_dump()
    watchdog = _start_connection_watchdog()
    maintenance = _start_biometric_maintenance()
    transfer_metrics_log = _start_transfer_metrics_log()
    yield
    await _stop_transfer_metrics_log(transfer_metrics_log)
    await _stop_biometric_maintenance(maintenance)
    await _stop_connection_watchdog(watchdog)
    await _on_shutdown()


def _start_transfer_metrics_log():
    """Start the single periodic transfer-metrics log task, or None if off."""
    try:
        from resolver.transfer_metrics import start_transfer_metrics_log

        return start_transfer_metrics_log()
    except Exception:
        logger.debug("Transfer metrics logger could not start", exc_info=True)
        return None


async def _stop_transfer_metrics_log(task) -> None:
    try:
        from resolver.transfer_metrics import stop_transfer_metrics_log

        await stop_transfer_metrics_log(task)
    except Exception:
        logger.debug("Ignored exception stopping transfer metrics logger")


def _start_biometric_maintenance():
    """Start the gallery/audit slice loop, or None when it is switched off."""
    try:
        from resolver.biometric_maintenance import start_maintenance

        return start_maintenance()
    except Exception:
        logger.debug("Biometric maintenance could not start", exc_info=True)
        return None


async def _stop_biometric_maintenance(task) -> None:
    from resolver.biometric_maintenance import stop_maintenance

    await stop_maintenance(task)


def _start_connection_watchdog():
    """Start the Telegram connection watchdog, or None when it is unavailable."""
    try:
        from resolver.telegram_watchdog import start_telegram_watchdog

        return start_telegram_watchdog()
    except Exception:
        logger.debug("Telegram connection watchdog could not start", exc_info=True)
        return None


async def _stop_connection_watchdog(watchdog) -> None:
    """Cancel the watchdog task so shutdown does not wait on its sleep."""
    if watchdog is None:
        return
    watchdog.cancel()
    try:
        await watchdog
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("Ignored exception stopping the Telegram connection watchdog")


def _enable_stall_dump() -> None:
    """Dump every thread's stack on SIGUSR1 so a stalled loop can be diagnosed.

    The supervisor sends SIGUSR1 when its health checks keep failing, which
    turns a silent restart into a log entry naming the frame that blocked the
    event loop. Registering also keeps the signal from terminating the process.
    """
    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)
    except (AttributeError, OSError, ValueError, RuntimeError):
        logger.debug("Stack dump on SIGUSR1 is unavailable on this platform")


app.router.lifespan_context = _lifespan

# Concurrency limit for upstream stream resolutions (#28)
RESOLVER_CONCURRENCY_LIMIT = int(os.getenv("RESOLVER_CONCURRENCY_LIMIT", "10"))
_stream_semaphore = asyncio.Semaphore(RESOLVER_CONCURRENCY_LIMIT)

cache = PersistentLRUCache()

def _looks_like_legacy_telegram_id(text: str) -> bool:
    """A prefixless historical Telegram ref: channel:message:unique."""
    parts = text.split(":")
    return (
        len(parts) >= 3
        and bool(parts[0]) and parts[0].lstrip("-").isdigit()
        and bool(parts[-2]) and parts[-2].isdigit()
        and bool(parts[-1])
    )


def parse_composite_id(video_id: str) -> Tuple[str, str]:
    """Split a ``provider:id`` composite on the FIRST colon.

    - Prefix registered -> ``(provider, rest)`` (rest keeps any further
      colons, e.g. ``telegram:ch:42:uniq`` -> ``("telegram", "ch:42:uniq")``).
    - No prefix -> Telegram-only ``("telegram", video_id)``.
    - Prefixless historical Telegram refs (``-100123:42:uniq`` or
      ``123:42:uniq``) also map to Telegram, keeping their full raw id.
    - Any other unknown prefix -> ``ValueError`` (play endpoint maps it to
      HTTP 400).

    Empty input maps to ``("telegram", "")`` and fails downstream.
    """
    if not video_id:
        return "telegram", ""
    text = video_id.strip()
    if ":" in text:
        prov, raw_id = text.split(":", 1)
        if prov in list_providers():
            return prov, raw_id
        if _looks_like_legacy_telegram_id(text):
            return "telegram", text
        raise ValueError(
            f"Unknown provider prefix '{prov}' in id {video_id!r}. "
            f"Available: {sorted(list_providers().keys())}"
        )
    return "telegram", text

def validate_proxy_url(url: str):
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid stream URL")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise HTTPException(status_code=400, detail="Local stream URLs are not allowed")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(addr.split("%", 1)[0]).is_global for addr in addresses):
            raise HTTPException(status_code=400, detail="Non-public stream addresses are not allowed")
    except HTTPException:
        raise
    except (OSError, ValueError):
        raise HTTPException(status_code=400, detail="Could not validate stream host")


async def _validate_proxy_url_async(url: str):
    """Run blocking DNS validation outside the ASGI event loop."""
    await asyncio.to_thread(validate_proxy_url, url)


_REDIRECT_CODES = {301, 302, 303, 307, 308}


async def _close_ctx(ctx) -> None:
    """Close a manually-managed httpx streaming context, swallowing errors (H-10)."""
    try:
        await ctx.__aexit__(None, None, None)
    except Exception:
        logger.debug("Ignored exception closing upstream stream context")


def _public_peer_address(response) -> str | None:
    """Best-effort peer address of the connection httpx actually opened."""
    stream = (getattr(response, "extensions", None) or {}).get("network_stream")
    getter = getattr(stream, "get_extra_info", None)
    if not callable(getter):
        return None
    try:
        address = getter("server_addr")
    except Exception:
        return None
    if isinstance(address, tuple):
        address = address[0] if address else None
    return str(address) if address else None


async def _safe_proxy_stream(client, url: str, *, headers: dict, timeout: "float | httpx.Timeout | None", method: str = "GET"):
    """Open a streaming request, checking every redirect before following it."""
    current = url
    for _ in range(6):
        await _validate_proxy_url_async(current)
        context = client.stream(method, current, headers=headers, timeout=timeout, follow_redirects=False)
        response = await context.__aenter__()
        peer = _public_peer_address(response)
        if peer is not None:
            try:
                public_peer = ipaddress.ip_address(peer.split("%", 1)[0]).is_global
            except ValueError:
                public_peer = False
            if not public_peer:
                # DNS can answer with a public address during validation and a
                # private one for the real connection. The validation decision
                # must match the socket that was actually opened.
                await _close_ctx(context)
                raise HTTPException(status_code=400, detail="Non-public stream addresses are not allowed")
        if response.status_code not in _REDIRECT_CODES:
            return context, response
        location = response.headers.get("location")
        await _close_ctx(context)
        if not location:
            raise HTTPException(status_code=502, detail="Invalid upstream redirect")
        current = urljoin(current, location)
    raise HTTPException(status_code=502, detail="Too many upstream redirects")

@api.get("/health")
async def health_check():
    return await asyncio.to_thread(_provider_health)


@api.get("/health/live")
async def health_liveness():
    """Process liveness; deliberately independent of the database."""
    return _process_health()


def _check_database_ready() -> None:
    conn = db.connect(admin_module.HUB_DB_URL)
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()


_WARNED_DB_NOT_READY: bool = False


@api.get("/health/ready")
async def health_readiness():
    """Readiness for requests that depend on the shared catalog database."""
    global _WARNED_DB_NOT_READY
    try:
        await asyncio.to_thread(_check_database_ready)
        if _WARNED_DB_NOT_READY:
            _WARNED_DB_NOT_READY = False
            logger.info("Database connection restored in health_readiness")
    except Exception as exc:
        if not _WARNED_DB_NOT_READY:
            _WARNED_DB_NOT_READY = True
            logger.warning("Database unavailable in health_readiness: %s", exc)
        else:
            logger.debug("Database unavailable in health_readiness: %s", exc)
        return JSONResponse({"status": "not_ready", "database": "unavailable"}, status_code=503)
    return {**(await asyncio.to_thread(_provider_health)), "database": "ok"}


@api.get("/usage/summary")
async def admin_usage_summary(
    request: Request,
    days: int = Query(14, ge=1, le=3650),
    include_internal: bool = Query(False, alias="internal"),
):
    """Persisted usage statistics: playback, prewarms, and internal scan traffic.

    The panel route sits outside the ``/admin/api/v2`` no-store middleware, so the
    answer opts out of caching here: a stale summary would silently restate
    yesterday's traffic as current.
    """
    no_store = {"Cache-Control": "no-store"}
    if admin_module._admin_blocked(request):
        return Response(status_code=404, headers=no_store)
    def _summary():
        conn = db.connect(admin_module.HUB_DB_URL)
        try:
            return usage_summary(conn, days=days, include_internal=include_internal)
        finally:
            conn.close()
    try:
        return JSONResponse(await asyncio.to_thread(_summary), headers=no_store)
    except Exception:
        logger.warning("Usage summary failed", exc_info=True)
        return JSONResponse({"error": "usage summary unavailable"}, status_code=503,
                            headers=no_store)


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    """Expose aggregate operational metrics without identifiers or credentials."""
    if admin_module._admin_blocked(request):
        return Response(status_code=404)
    lines = [resolver_metrics.render().rstrip()]
    sync_status = admin_module._sync_status()
    lines.extend([
        "# HELP adult_hub_sync_running Whether the sync runner is currently active.",
        "# TYPE adult_hub_sync_running gauge",
        f'adult_hub_sync_running {1 if sync_status.get("running") is True else 0}',
    ])
    if isinstance(sync_status.get("last_success"), bool):
        lines.extend([
            "# HELP adult_hub_sync_last_success Whether the most recent sync succeeded.",
            "# TYPE adult_hub_sync_last_success gauge",
            f'adult_hub_sync_last_success {1 if sync_status["last_success"] else 0}',
        ])
    if isinstance(sync_status.get("updated_at"), (int, float)):
        lines.extend([
            "# HELP adult_hub_sync_status_updated_timestamp_seconds Last sync status update time.",
            "# TYPE adult_hub_sync_status_updated_timestamp_seconds gauge",
            f'adult_hub_sync_status_updated_timestamp_seconds {float(sync_status["updated_at"]):.3f}',
        ])
    try:
        history = admin_module._sync_history(1).get("runs", [])
        if history and isinstance(history[0].get("duration_seconds"), (int, float)):
            lines.extend([
                "# HELP adult_hub_sync_last_duration_seconds Duration of the latest completed sync.",
                "# TYPE adult_hub_sync_last_duration_seconds gauge",
                f'adult_hub_sync_last_duration_seconds {float(history[0]["duration_seconds"]):.3f}',
            ])
    except Exception:
        logger.debug("Ignored exception in prometheus_metrics", exc_info=True)
    try:
        def read_job_counts():
            conn = db.connect(admin_module.HUB_DB_URL)
            try:
                return conn.execute(
                    "SELECT action,state,count(*) FROM video_duplicate_jobs GROUP BY action,state"
                ).fetchall()
            finally:
                conn.close()
        job_rows = await asyncio.to_thread(read_job_counts)
        lines.extend([
            "# HELP adult_hub_jobs Number of durable jobs grouped by action and state.",
            "# TYPE adult_hub_jobs gauge",
        ])
        for action, state, count in job_rows:
            if str(action) in WORKER_METRIC_ACTIONS and str(state) in WORKER_METRIC_STATES:
                lines.append(
                    f'adult_hub_jobs{{action="{action}",state="{state}"}} {int(count)}'
                )
        lines.extend([
            "# HELP adult_hub_jobs_database_available Whether durable job counts were read successfully.",
            "# TYPE adult_hub_jobs_database_available gauge",
            "adult_hub_jobs_database_available 1",
        ])
    except Exception:
        lines.extend([
            "# HELP adult_hub_jobs_database_available Whether durable job counts were read successfully.",
            "# TYPE adult_hub_jobs_database_available gauge",
            "adult_hub_jobs_database_available 0",
        ])
    return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")










def _performer_bio_payload(wanted: str) -> dict:
    """Blocking performer lookup; the endpoint runs it off the event loop."""
    import json as _json

    conn = db.connect(os.getenv("DATABASE_URL"))
    try:
        tables = db.table_names(conn)
        canonical = wanted
        if "performer_aliases" in tables:
            alias_row = conn.execute(
                "SELECT canonical FROM performer_aliases WHERE lower(alias) = lower(%s)",
                (wanted,),
            ).fetchone()
            if alias_row:
                canonical = alias_row[0]
        cols = set(db.table_columns(conn, "performer_bios")) if "performer_bios" in tables else set()
        nat_col = "nationality" if "nationality" in cols else "''"
        row = (conn.execute(
            f"SELECT bio, birth, aliases, updated_at, {nat_col} FROM performer_bios "
            "WHERE lower(name) = lower(%s)", (canonical,)).fetchone()
            if "performer_bios" in tables else None)
        aliases = ([r[0] for r in conn.execute(
            "SELECT alias FROM performer_aliases WHERE lower(canonical) = lower(%s)",
            (canonical,)).fetchall()] if "performer_aliases" in tables else [])
        photo = (conn.execute(
            "SELECT thumb FROM performer_photos WHERE lower(name) = lower(%s)",
            (canonical,)).fetchone() if "performer_photos" in tables else None)
    finally:
        conn.close()
    if row is None and (photo is None or not photo[0]):
        raise HTTPException(status_code=404, detail=f"No info for performer '{wanted}'")
    bio, birth, aliases_raw, updated_at, nationality = row if row else (None, None, None, None, "")
    try:
        stored_aliases = _json.loads(aliases_raw) if aliases_raw else []
    except Exception:
        stored_aliases = []
    return {
        "name": canonical,
        "bio": bio or "",
        "birth": birth or "",
        "nationality": nationality or "",
        "aliases": sorted({*(stored_aliases if isinstance(stored_aliases, list) else []),
                           *aliases}),
        "photo_url": photo[0] if photo and photo[0] else "",
        "updated_at": updated_at or 0,
    }


@api.get("/api/performer-bio")
async def performer_bio(request: Request, name: str = ""):
    """Performer information from PBC, StashDB, and local photos.

    Populated by sync (backfill_pbc, backfill_tpdb, backfill_stashdb); resolver
    only reads (DATABASE_URL). Missing row -> 404. Profile data is admin-only,
    so a request blocked from the admin surface must not read it either.
    """
    if admin_module._admin_blocked(request):
        return JSONResponse({"error": "Admin is only available locally."}, status_code=403)
    wanted = (name or "").strip()
    if not wanted:
        raise HTTPException(status_code=404, detail="Missing performer name")
    try:
        return await asyncio.to_thread(_performer_bio_payload, wanted)
    except HTTPException:
        raise
    except Exception as exc:
        # Drivers can echo hosts, credentials or SQL in their messages.
        logger.warning("Performer bio lookup failed (%s).", type(exc).__name__)
        raise HTTPException(status_code=502, detail="HUB DB lookup failed.")


def _parse_play_id_or_400(video_id: str) -> Tuple[str, str]:
    """parse_composite_id mapped to HTTP errors: unknown prefix -> 400."""
    try:
        return parse_composite_id(video_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# Original common.db.connect, kept so test patches of ``db.connect`` (outage
# simulations) keep working while production borrows pooled sessions.
_DEFAULT_DB_CONNECT = db.connect


def _playback_db_connect():
    """Open the catalog session for a play request, reusing the shared pool."""
    if db.connect is not _DEFAULT_DB_CONNECT or not hasattr(db, "pooled_connect"):
        return db.connect(os.getenv("DATABASE_URL"))
    return db.pooled_connect(os.getenv("DATABASE_URL"))


def _filter_background_candidates(conn, candidates: list[str]) -> list[str]:
    """Recheck each Telegram source without changing manual playback policy."""
    from common.telegram_access_guard import (
        TelegramAccessDeferred,
        assert_telegram_channel_read_allowed,
    )

    allowed: list[str] = []
    for candidate in candidates:
        try:
            provider_name, raw_id = _parse_play_id_or_400(candidate)
        except Exception:
            # Background work fails closed for an unparseable source; manual
            # playback never calls this filter.
            continue
        if provider_name == "telegram":
            channel_ref = (raw_id or "").split(":", 1)[0]
            try:
                assert_telegram_channel_read_allowed(conn, channel_ref, config=app_config)
            except TelegramAccessDeferred:
                continue
        allowed.append(candidate)
    return allowed


def _get_stream_candidate_ids(requested_id: str) -> list[str]:
    """Look up canonical video ID and all active failover sources from the database."""
    try:
        conn = _playback_db_connect()
        try:
            canonical_id = requested_id
            tables = db.table_names(conn)
            if "video_sources" in tables:
                alias_row = conn.execute(
                    "SELECT video_id FROM video_sources WHERE source_id=%s AND video_id!=%s AND is_active=1",
                    (requested_id, requested_id)).fetchone()
                if alias_row and alias_row[0]:
                    canonical_id = alias_row[0]
            if canonical_id == requested_id and "video_duplicate_decisions" in tables:
                dec_row = conn.execute(
                    "SELECT keeper_id FROM video_duplicate_decisions WHERE loser_id=%s AND state='active'",
                    (requested_id,)).fetchone()
                if dec_row and dec_row[0]:
                    canonical_id = dec_row[0]

            candidates = [canonical_id]
            if "video_sources" in tables:
                sources = conn.execute(
                    "SELECT source_id FROM video_sources WHERE video_id=%s AND is_active=1 ORDER BY priority ASC, id ASC",
                    (canonical_id,)).fetchall()
                for (s,) in sources:
                    if s and s not in candidates:
                        candidates.append(s)
            if requested_id not in candidates:
                candidates.append(requested_id)
            from common.managed_sources import filter_playable_telegram_candidates
            return filter_playable_telegram_candidates(conn, canonical_id, candidates, tables)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Source candidate lookup error for %s: %s", requested_id, exc)
        raise HTTPException(status_code=503, detail="Playback catalog unavailable") from exc


async def _background_candidate_allowed(candidate: str) -> bool:
    """Recheck one background source without rescanning the candidate catalog."""
    try:
        provider_name, _raw_id = _parse_play_id_or_400(candidate)
    except Exception:
        return False
    if provider_name != "telegram":
        return True

    def check() -> bool:
        conn = _playback_db_connect()
        try:
            if candidate not in _filter_background_candidates(conn, [candidate]):
                return False
            row = conn.execute(
                "SELECT is_active FROM video_sources WHERE source_id=%s",
                (candidate,),
            ).fetchone()
            # Canonical video IDs need not have a video_sources row.  If a row
            # exists, however, a concurrent deactivation must win immediately.
            return not row or bool(row[0])
        finally:
            conn.close()

    try:
        return await asyncio.to_thread(check)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Background source recheck failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Playback catalog unavailable") from exc


async def _telegram_variants(cand_id: str, raw_id: str):
    """Ask the Telegram provider for variants. Returns ``(variants, error)``.

    ``variants`` is None when this candidate should be skipped. ``error`` is
    set when the candidate failed and should be reported if nothing else works.
    """
    channel_ref = (raw_id or "").split(":", 1)[0]
    try:
        tg_prov = get_provider("telegram")
    except KeyError:
        return None, HTTPException(status_code=502, detail="Telegram provider not available")

    auth_check = getattr(tg_prov, "is_channel_authorized", None)
    if callable(auth_check) and not auth_check(channel_ref):
        return None, HTTPException(status_code=403, detail="Telegram channel is not authorized")

    variants_fn = getattr(tg_prov, "get_video_variants", None)
    if not callable(variants_fn):
        return None, None

    try:
        res = await variants_fn(raw_id)
        res["video_id"] = cand_id
        orig = next((v for v in res.get("variants", []) if v.get("is_original")), None)
        orig_size = orig.get("file_size") if orig else None
        if isinstance(orig_size, int) and orig_size > 0:
            try:
                from resolver.providers.telegram_filesize import schedule_db_file_size_save

                schedule_db_file_size_save(raw_id, orig_size)
            except Exception:
                logger.debug("Could not schedule file size save for %s", raw_id, exc_info=True)
        return res, None
    except HTTPException as exc:
        return None, exc
    except ValueError:
        return None, HTTPException(status_code=404, detail="Video variants are unavailable")
    except Exception as exc:
        logger.warning("Failed to fetch variants for %s: %s", cand_id, exc)
        return None, exc


@api.get("/play/{video_id:path}/variants")
async def get_video_variants(
    request: Request,
    video_id: str,
    usage: Optional[str] = Query(None, pattern="^(playback|background|probe)$"),
):
    """Get available video variants/qualities.

    Returns the variant contract for Android and desktop clients.
    Distinguishes:
      - 'ready': alternatives available
      - 'original_only': recognition finished, only original available
      - 'processing': Telegram server transcoding in progress
    """
    internal_peer = transfer_priority.request_is_internal(request)
    background_access_check = (
        (usage in {"background", "probe"} and internal_peer)
        or transfer_priority.request_has_explicit_background_marker(request)
    )
    candidates = await asyncio.to_thread(_get_stream_candidate_ids, video_id)
    last_error = None
    if background_access_check and not candidates:
        last_error = HTTPException(
            status_code=425,
            detail="No background source is currently available",
            headers=transfer_priority.deferred_http_headers("source_unavailable"),
        )

    for cand_id in candidates:
        if background_access_check and not await _background_candidate_allowed(cand_id):
            last_error = HTTPException(
                status_code=425,
                detail="Background source is withdrawn, disabled or cooling down",
                headers=transfer_priority.deferred_http_headers("source_unavailable"),
            )
            continue
        try:
            provider_name, raw_id = _parse_play_id_or_400(cand_id)
        except Exception:
            logger.debug("Ignored exception in get_video_variants", exc_info=True)
            continue

        if provider_name != "telegram":
            continue
        res, error = await _telegram_variants(cand_id, raw_id)
        if error is not None:
            last_error = error
        if res is not None:
            return res

    if last_error is not None:
        if isinstance(last_error, HTTPException):
            raise last_error
        logger.error("Failed to resolve variants for %s: %s", video_id, last_error)
        raise HTTPException(status_code=502, detail="Failed to resolve video variants")

    raise HTTPException(status_code=404, detail=f"No video found for {video_id}")


@api.get("/api/videos/{video_id:path}/variants")
async def get_video_variants_legacy(video_id: str):
    """Legacy variants URL — 301 redirect to the canonical endpoint."""
    return RedirectResponse(url=f"/admin/play/{video_id}/variants", status_code=301)


def _telegram_channel_unauthorized(raw_id: Optional[str]) -> bool:
    channel_ref = (raw_id or "").split(":", 1)[0]
    try:
        tg_prov = get_provider("telegram")
    except KeyError:
        return False
    auth_check = getattr(tg_prov, "is_channel_authorized", None)
    return bool(callable(auth_check) and not auth_check(channel_ref))


async def _live_cached_stream(cache_key: str) -> Optional[str]:
    """Return the cached stream URL if it is usable, otherwise None."""
    cand_stream = await asyncio.to_thread(cache.get, cache_key)
    if not cand_stream or cand_stream.startswith("tg://"):
        return cand_stream or None
    if await upstream_url_alive(cand_stream) is False:
        logger.info("Cached stream for %s is dead, re-resolving", cache_key)
        await asyncio.to_thread(cache.invalidate, cache_key)
        return None
    return cand_stream


async def _resolve_play_candidate(cand_id: str, chosen_variant: Optional[str]):
    """Resolve one failover candidate.

    Returns ``(cache_key, stream_url, error)``. ``cache_key`` is None when the
    candidate id cannot be parsed. ``stream_url`` is None when the candidate
    should be skipped, and ``error`` then carries the reason if one is known.
    """
    try:
        provider_name, raw_id = _parse_play_id_or_400(cand_id)
    except Exception:
        logger.debug("Ignored exception in play_stream", exc_info=True)
        return None, None, None
    cache_key = f"{provider_name}:{raw_id}"
    if chosen_variant and chosen_variant.lower() != "original":
        cache_key = f"{cache_key}:variant:{chosen_variant}"

    if provider_name == "telegram" and _telegram_channel_unauthorized(raw_id):
        return cache_key, None, HTTPException(status_code=403, detail="Channel not authorized")

    use_cache = (provider_name != "telegram")
    cand_stream = await _live_cached_stream(cache_key) if use_cache else None
    if cand_stream:
        return cache_key, cand_stream, None

    try:
        async with _stream_semaphore:
            if use_cache:
                cand_stream = await asyncio.to_thread(cache.get, cache_key)
            if not cand_stream:
                cand_stream = await _resolve_fresh_stream(
                    provider_name, raw_id, cache_key, chosen_variant, use_cache,
                )
    except HTTPException as e:
        logger.warning("Failed to resolve %s: %s", cache_key, e)
        return cache_key, None, e
    except Exception as e:
        logger.warning("Failed to resolve %s: %s", cache_key, e)
        if chosen_variant and "not found" in str(e).lower() and (
            isinstance(e, ValueError)
            or (isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404)
        ):
            return cache_key, None, HTTPException(status_code=404, detail="Video not found")
        return cache_key, None, e
    return cache_key, cand_stream, None


async def _resolve_fresh_stream(provider_name: str, raw_id: str, cache_key: str,
                                chosen_variant: Optional[str], use_cache: bool) -> str:
    prov = get_provider(provider_name)
    if chosen_variant:
        cand_stream = await prov.resolve_stream(raw_id, variant=chosen_variant)
    else:
        cand_stream = await prov.resolve_stream(raw_id)
    if not cand_stream:
        raise ValueError(f"Empty stream URL resolved for {cache_key}")
    if cand_stream.startswith("tg://"):
        logger.info("Resolved new telegram stream for %s", cache_key)
        return cand_stream
    if await upstream_url_alive(cand_stream) is False:
        raise ValueError(f"Freshly resolved URL is dead for {cache_key}")
    if use_cache:
        await asyncio.to_thread(cache.set, cache_key, cand_stream, ttl_seconds=cache_ttl_for_provider(provider_name))
    logger.info("Resolved new stream for %s", cache_key)
    return cand_stream


def _playback_signature_error(request: Request, video_id: str, variant: Optional[str], mode: str):
    """Reject an unsigned playback URL once signatures are enforced."""
    if not play_signing.signature_required():
        return None
    reason = play_signing.rejection_reason(
        video_id, exp=request.query_params.get("exp"), sig=request.query_params.get("sig"),
        variant=variant, mode=mode,
    )
    if reason is None:
        return None
    return JSONResponse({"error": reason, "code": "playback_link_invalid"}, status_code=403,
                        headers={"Cache-Control": "no-store"})


@api.api_route("/play/{video_id:path}/stream", methods=["GET", "HEAD"])
async def play_stream(  # noqa: C901 - request classification and failover route
    request: Request,
    video_id: str,
    mode: str = Query("redirect", pattern="^(redirect|proxy)$"),
    variant: Optional[str] = Query(None),
    variant_id: Optional[str] = Query(None),
    usage: Optional[str] = Query(None, pattern="^(playback|background|probe)$"),
):
    """
    Resolve stream and redirect client (302) or proxy.
    video_id format: '<provider>:<id>' or just '<id>' (Telegram-only).
    Supports multi-source failover from video_sources.
    Supports variant selection for alternative video qualities.
    """
    chosen_variant = (variant or variant_id or "").strip() or None
    signature_error = _playback_signature_error(request, video_id, chosen_variant, mode)
    if signature_error is not None:
        return signature_error
    request.state.usage_start = time.monotonic()
    internal_peer = transfer_priority.request_is_internal(request)
    if (request.method or "GET").upper() == "HEAD":
        transfer_role = "probe"
    elif usage == "playback":
        # Explicit viewer intent (admin player/legacy clients) can only add
        # protection; it must never be demoted by an internal-client fallback.
        transfer_role = "playback"
    elif usage == "probe" and internal_peer:
        transfer_role = "probe"
    elif ((usage == "background" and internal_peer)
          or transfer_priority.request_is_trusted_background(request)):
        transfer_role = "background"
    elif transfer_priority.request_is_trusted_probe(request):
        transfer_role = "probe"
    else:
        # Legacy /admin/play is a playback-facing route by default.  Trusted
        # client routes pass their role explicitly and never enter this branch.
        transfer_role = "playback"
    request.state.transfer_role = transfer_role
    method_name = (request.method or "GET").upper()
    explicit_background_request = (
        (usage == "background" and internal_peer)
        or transfer_priority.request_has_explicit_background_marker(request)
    )
    background_access_check = (
        explicit_background_request
        or (transfer_role == "probe" and method_name != "HEAD")
    )
    usage_kind = KIND_PLAYBACK if usage == "playback" and transfer_role == "playback" else KIND_SCAN
    if transfer_role == "background" and transfer_priority.priority_enabled() \
            and transfer_priority.playback_active():
        client_ip, user_agent = client_from_request(request)
        record_usage_event(
            KIND_SCAN, video_id, 425, client_ip=client_ip, user_agent=user_agent,
            detail="deferred_playback_active",
            start_ms=0,
        )
        raise HTTPException(
            status_code=425,
            detail="Background transfer deferred while playback is active",
            headers=transfer_priority.deferred_http_headers(),
        )
    try:
        candidates = await asyncio.to_thread(_get_stream_candidate_ids, video_id)
    except HTTPException as exc:
        record_playback_attempt(request.method, video_id, exc.status_code)
        client_ip, user_agent = client_from_request(request)
        record_usage_event(usage_kind, video_id, exc.status_code, client_ip=client_ip,
                           user_agent=user_agent, detail=str(exc.__cause__ or exc.detail),
                           playback_session_id=bind_playback_session_id(request))
        raise
    last_error = None
    if background_access_check and not candidates:
        last_error = HTTPException(
            status_code=425,
            detail="No background source is currently available",
            headers=transfer_priority.deferred_http_headers("source_unavailable"),
        )

    async def background_allowed(cand_id: str) -> bool:
        try:
            return await _background_candidate_allowed(cand_id)
        except HTTPException as exc:
            record_playback_attempt(
                request.method, video_id, exc.status_code, source_id=cand_id, error=exc.__cause__,
            )
            client_ip, user_agent = client_from_request(request)
            record_usage_event(
                usage_kind, video_id, exc.status_code, client_ip=client_ip,
                user_agent=user_agent, detail=str(exc.__cause__ or exc.detail),
            )
            raise

    for cand_id in candidates:
        if background_access_check and not await background_allowed(cand_id):
            last_error = HTTPException(
                status_code=425,
                detail="Background source is withdrawn, disabled or cooling down",
                headers=transfer_priority.deferred_http_headers("source_unavailable"),
            )
            continue
        cache_key, cand_stream, error = await _resolve_play_candidate(cand_id, chosen_variant)
        if error is not None:
            last_error = error
        if not cand_stream:
            continue
        if (background_access_check and cand_stream.startswith("tg://")
                and not await background_allowed(cand_id)):
            last_error = HTTPException(
                status_code=425,
                detail="Background source became unavailable before download",
                headers=transfer_priority.deferred_http_headers("source_unavailable"),
            )
            continue
        try:
            response = await _open_play_candidate(request, cand_stream, cache_key, mode)
        except HTTPException as exc:
            if not cand_stream.startswith("tg://") or exc.status_code != 404:
                record_playback_attempt(
                    request.method, video_id, exc.status_code, source_id=cand_id, error=exc.__cause__,
                )
                raise
            last_error = exc
            continue
        if cand_id != video_id:
            logger.info("Multi-source failover active for %s: playing fallback %s", video_id, cand_id)
        record_playback_attempt(request.method, video_id, response.status_code, source_id=cand_id)
        record_stream_usage(request, response, kind=usage_kind, video_id=video_id, detail=chosen_variant)
        return response

    if isinstance(last_error, HTTPException):
        record_playback_attempt(
            request.method, video_id, last_error.status_code, error=last_error.__cause__,
        )
        client_ip, user_agent = client_from_request(request)
        record_usage_event(usage_kind, video_id, last_error.status_code, client_ip=client_ip,
                           user_agent=user_agent, detail=str(last_error.__cause__ or last_error.detail),
                           playback_session_id=bind_playback_session_id(request))
        raise last_error
    logger.error("Failed to resolve stream for %s: %s", video_id, last_error)
    record_playback_attempt(request.method, video_id, 502, error=last_error)
    client_ip, user_agent = client_from_request(request)
    record_usage_event(usage_kind, video_id, 502, client_ip=client_ip, user_agent=user_agent,
                       detail=str(last_error) if last_error is not None else "no candidate resolved",
                       playback_session_id=bind_playback_session_id(request))
    raise HTTPException(status_code=502, detail="Failed to resolve stream")


async def _open_play_candidate(request: Request, stream_url: str, cache_key: str, mode: str):
    if stream_url.startswith("tg://"):
        return await proxy_fetch_response(request, stream_url, cache_key)
    if mode == "redirect":
        return RedirectResponse(url=stream_url, status_code=302)

    await _validate_proxy_url_async(stream_url)
    return await proxy_fetch_response(request, stream_url, cache_key)


def _peer_is_global(resp) -> Optional[bool]:
    """Return True if peer IP is global (or unknown), False if non-global, None if invalid."""
    peer = _public_peer_address(resp)
    if peer is None:
        return True
    try:
        return ipaddress.ip_address(peer.split("%", 1)[0]).is_global
    except ValueError:
        return None


async def upstream_url_alive(url: str) -> Optional[bool]:
    """Check whether a cached upstream URL still serves content.

    Returns True (alive: final 200/206), False (dead: 401/403/404/410, or
    502/504 = the upstream file is gone at the edge) or None (unknown:
    network error/timeout/other 5xx/redirect loop — caller should keep using
    the cached URL). Redirects are followed explicitly so a 301/302 is never
    mistaken for proof that the bytes still exist.
    """
    try:
        client = await get_shared_client()
        current = url
        for _ in range(6):
            await _validate_proxy_url_async(current)
            parsed = urlparse(current)
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Range": "bytes=0-0",
            }
            if parsed.netloc:
                # Neutral: referer derives from the checked URL itself, no
                # hardcoded provider domains.
                headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
            async with client.stream("GET", current, headers=headers, timeout=5.0,
                                     follow_redirects=False) as resp:
                peer_ok = _peer_is_global(resp)
                if peer_ok is not True:
                    return peer_ok
                status = resp.status_code
                if status in (200, 206):
                    return True
                if status in (401, 403, 404, 410, 502, 504):
                    return False
                if status in _REDIRECT_CODES:
                    location = resp.headers.get("location")
                    if not location:
                        return None
                    current = urljoin(current, location)
                    continue
                return None
        return None
    except Exception as e:
        logger.debug("Stream liveness check failed (treating as unknown): %s", e)
        return None








def _record_playback_file_size(ref: str, size_bytes: int) -> None:
    """Best-effort fill of videos.file_size_bytes learned while proxying playback."""
    try:
        from resolver.providers.telegram_filesize import (
            save_db_file_size,
            set_cached_file_size,
        )

        set_cached_file_size(ref, int(size_bytes))
        save_db_file_size(ref, int(size_bytes))
    except Exception as exc:
        logger.debug("Playback file-size fill skipped for %s: %s", ref, exc)


async def _proxy_telegram_response(request: Request, url: str, cache_key: Optional[str] = None):
    """Compatibility facade for the Telegram HTTP range proxy."""
    is_variant = bool(cache_key and ":variant:" in cache_key)
    role = getattr(getattr(request, "state", None), "transfer_role", None)
    services = TelegramProxyServices(
        get_provider=get_provider,
        parse_range_request=_parse_range_request,
        asyncio=asyncio,
        inspect=inspect,
        record_file_size=(None if is_variant else _record_playback_file_size),
        transfer_role=role,
    )
    return await _proxy_telegram_response_impl(request, url, cache_key, services=services)

async def _open_upstream(request: Request, url: str, cache_key: Optional[str]):
    """Open the upstream response, returning ``(stream_context, response)``."""
    await _validate_proxy_url_async(url)
    parsed = urlparse(url)
    if looks_like_playlist(url):
        raise HTTPException(status_code=502, detail="HLS proxying is not supported")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if parsed.netloc:
        headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
    client = await get_shared_client()

    client_range = request.headers.get("range")
    if client_range:
        headers["Range"] = client_range
    try:
        ctx, sresp = await _safe_proxy_stream(
            client, url, headers=headers, timeout=httpx.Timeout(None, connect=10.0, pool=5.0),
            method="HEAD" if (request.method or "GET").upper() == "HEAD" else "GET",
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Upstream fetch failed: {e}")

    if sresp.status_code >= 400:
        await _close_ctx(ctx)
        if sresp.status_code in (502, 504) and cache_key:
            await asyncio.to_thread(cache.invalidate, cache_key)
        raise HTTPException(status_code=502, detail=f"Upstream fetch failed (HTTP {sresp.status_code})")
    return ctx, sresp


def _upstream_framing_headers(sresp) -> dict:
    # Keep the upstream's framing and media type visible to media players/FFmpeg.
    # In particular, a known Content-Length makes a finite media resource
    # distinguishable from an open-ended stream for arbitrary containers.
    out_headers = {}
    for name in ("Content-Range", "Accept-Ranges", "Content-Length", "Content-Type"):
        value = sresp.headers.get(name)
        if value is not None:
            out_headers[name] = value
    return out_headers


async def _relay_upstream_body(ctx, sresp):
    try:
        async for chunk in sresp.aiter_bytes(chunk_size=65536):
            yield chunk
    except asyncio.CancelledError:
        raise
    finally:
        await _close_ctx(ctx)


async def proxy_fetch_response(request: Request, url: str, cache_key: Optional[str] = None):
    """Fetch a supported upstream stream, or a Telegram range stream."""
    if (url or "").startswith("tg://"):
        return await _proxy_telegram_response(request, url, cache_key)
    ctx, sresp = await _open_upstream(request, url, cache_key)
    out_headers = _upstream_framing_headers(sresp)
    media_type = sresp.headers.get("content-type", "application/octet-stream")

    if (request.method or "GET").upper() == "HEAD":
        await _close_ctx(ctx)
        return Response(status_code=sresp.status_code, headers=out_headers, media_type=media_type)

    return StreamingResponse(_relay_upstream_body(ctx, sresp), status_code=sresp.status_code,
                             headers=out_headers, media_type=media_type)


app.include_router(api)

# Client pHash surface (/api/v1/video-phash/*). Optional per deployment through
# PHASH_UPLOAD_ENABLED, but never gated by the Desktop API flag: the three
# operations are client operations, not part of the Desktop catalog slice.
mount_client_phash_api(app, admin_module)

# Explicit opt-in staging for Desktop API slice (disabled by default)
from resolver.desktop_api import mount_desktop_api  # noqa: E402

mount_desktop_api(app)


def _legacy_redirect(request: Request, new_path: str):
    qs = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=new_path + qs, status_code=307)


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def root_redirect():
    return RedirectResponse(url="/admin", status_code=307)


@app.get("/health", include_in_schema=False)
async def legacy_health():
    return RedirectResponse(url="/admin/health", status_code=307)


@app.get("/api/{rest:path}", include_in_schema=False)
async def legacy_api(request: Request, rest: str):
    return _legacy_redirect(request, f"/admin/api/{rest}")


@app.api_route("/play/{rest:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def legacy_play(request: Request, rest: str):
    return _legacy_redirect(request, f"/admin/play/{rest}")
