"""Dead-stream denylisting and resolver CDN probes for availability checks."""

from common import db, transfer_priority
import time as _time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse
import logging

logger = logging.getLogger(__name__)


try:
    import httpx
except ImportError:
    httpx = None


RESOLVER_DEAD_MARKERS: Tuple[str, ...] = (
    # NOTE: deliberately narrow — the generic "failed to resolve stream"
    # wrapper also covers transient network errors, which must never strike.
    "freshly resolved url is dead",
    "could not resolve",
    "upstream playlist unavailable",
    "failed to resolve stream: client error '403",
    "failed to resolve stream: client error '404",
    "failed to resolve stream: client error '410",
    "client error '403 forbidden'",
    "client error '404 not found'",
    "could not resolve playable stream",
)

TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})

# The resolver reports a Telegram ref that it could not look up both as 404 and,
# when a download wrapper re-raises it, as 502.  Neither wording proves the media
# is gone — 297 videos hidden on 25.11 by this signal were re-checked on 28.12 with
# the same "message not found for ref" answer — so it must never become a strike.
REF_UNRESOLVED_MARKERS: Tuple[str, ...] = (
    "message not found for ref",
    "no video found for",
    "video variants are unavailable",
)

UNKNOWN_REF_UNRESOLVED = "unknown:ref_unresolved"


def _ref_lookup_failed(body: str) -> bool:
    lowered = body.lower()
    return any(marker in lowered for marker in REF_UNRESOLVED_MARKERS)


def classify_inconclusive_probe(status: int, chunk: bytes) -> str:
    """Name why a probe answer cannot decide availability.

    Returns a canonical ``unknown`` outcome, optionally with a ``:reason`` suffix so
    the availability register records which class was inconclusive.
    """
    body = chunk.decode("utf-8", errors="ignore")
    if _ref_lookup_failed(body):
        return UNKNOWN_REF_UNRESOLVED
    if status in (404, 410):
        return "unknown:not_reported"
    if status in (200, 206):
        return "unknown:unrecognised_first_chunk"
    return f"unknown:http_{status}"


@dataclass(frozen=True)
class DeadStreamServices:
    """Dependencies supplied dynamically by the sync.py facade."""

    stream_mode_for_provider: Callable
    resolver_api_url: str
    logger: Any
    default_headers: Dict[str, str]
    time: Any = _time
    resolver_timeout: float = 120.0
    denylist_days: int = 90


def denylist_ids(conn: db.Connection, comp_ids: List[str], reason: str, *,
                 time_fn: Optional[Callable[[], float]] = None) -> None:
    """Record proven-dead video IDs so future syncs skip them (no re-add,
    no re-probe) while they are still listed upstream."""
    if not comp_ids:
        return
    try:
        now = int((time_fn or _time.time)())
        with conn:
            for vid in comp_ids:
                try:
                    conn.execute(
                        "INSERT INTO dead_streams (video_id, reason, detected_at)"
                        " VALUES (%s, %s, %s) ON CONFLICT (video_id) DO NOTHING", (vid, reason, now))
                except Exception:
                    logger.debug("Ignored exception in denylist_ids", exc_info=True)
    except Exception:
        logger.debug("Ignored exception in denylist_ids", exc_info=True)


def deadlisted_ids(conn: db.Connection) -> Set[str]:
    """Retrieve all video IDs currently marked in the dead_streams table."""
    try:
        return {r[0] for r in conn.execute("SELECT video_id FROM dead_streams").fetchall()}
    except db.UndefinedTable:
        # Only a missing table reads as "nothing denylisted"; other failures
        # must surface so dead entries can never silently pass the filter.
        return set()


def probe_playlist_url(playlist_url: str, *, user_agent: Optional[str] = None) -> Optional[bool]:
    """Range-probe a (usually signed) playlist URL. True/False/None."""
    if httpx is None or not playlist_url.startswith(("http://", "https://")):
        return None
    ua = user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    try:
        parsed = urlparse(playlist_url)
        referer = f"{parsed.scheme}://{parsed.netloc}/"
        with httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0),
                          follow_redirects=True) as client:
            with client.stream("GET", playlist_url,
                               headers={"User-Agent": ua,
                                        "Referer": referer, "Range": "bytes=0-0"}) as r:
                if r.status_code in (200, 206):
                    return True
                if r.status_code in (404, 410):
                    return False
                return None
    except Exception:
        logger.debug("Ignored exception in probe_playlist_url", exc_info=True)
        return None


def _resolver_play_url(services: DeadStreamServices, comp_id: str, mode: str) -> str:
    url = f"{services.resolver_api_url.rstrip('/')}/admin/play/{comp_id}/stream"
    if mode != "redirect":
        url += "?mode=proxy"
    return url


def probe_stream_via_resolver(comp_id: str, *,
                              services: DeadStreamServices,
                              probe_playlist_fn: Optional[Callable[[str], Optional[bool]]] = None) -> Optional[bool]:
    """Full play-chain probe through the resolver (what the player gets).

    True = playlist serves, False = proven dead upstream, None = unknown
    (timeout / resolver down / unexpected status — never a strike).
    """
    if httpx is None:
        return None
    mode = services.stream_mode_for_provider(comp_id)
    url = _resolver_play_url(services, comp_id, mode)
    probe_fn = probe_playlist_fn or (lambda u: probe_playlist_url(u, user_agent=services.default_headers.get("User-Agent")))
    try:
        with httpx.Client(
            timeout=httpx.Timeout(services.resolver_timeout, connect=10.0),
            follow_redirects=False,
        ) as client:
            with client.stream(
                "GET",
                url,
                headers={"User-Agent": services.default_headers.get("User-Agent", "Mozilla/5.0"),
                         "Range": "bytes=0-4096",
                         **transfer_priority.background_request_headers("probe")},
            ) as r:
                r_status = r.status_code
                r_headers = dict(r.headers)
                chunk = b""
                if r_status != 302:
                    for c in r.iter_bytes(4096):
                        chunk = c
                        break
    except Exception as e:
        services.logger.debug("Stream probe failed for %s: %s", comp_id, e)
        return None
    if mode == "redirect":
        if r_status == 302 and r_headers.get("location"):
            return probe_fn(r_headers["location"])
        text = chunk.decode("utf-8", errors="ignore")
        if r_status == 502 and any(m in text.lower() for m in RESOLVER_DEAD_MARKERS):
            return False
        return None
    body = chunk.decode("utf-8", errors="ignore")
    if r_status in (200, 206) and ("#EXTM3U" in body.upper() or b"ftyp" in chunk[:32]):
        return True
    if r_status == 502 and any(m in body.lower() for m in RESOLVER_DEAD_MARKERS):
        return False
    return None


def _network_failure(exc: Exception) -> bool:
    if httpx is not None and isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    name = type(exc).__name__.lower()
    return any(token in name for token in ("timeout", "connect", "network"))


def _probe_playlist_outcome(url: str, *, user_agent: str) -> str:
    if httpx is None or not url.startswith(("http://", "https://")):
        return "unknown"
    try:
        parsed = urlparse(url)
        with httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0), follow_redirects=True) as client:
            with client.stream("GET", url, headers={"User-Agent": user_agent,
                                                     "Referer": f"{parsed.scheme}://{parsed.netloc}/",
                                                     "Range": "bytes=0-0"}) as response:
                if response.status_code in (200, 206):
                    return "available"
                if response.status_code in (404, 410):
                    return "unavailable"
                if response.status_code in TRANSIENT_HTTP_STATUSES:
                    return "transient_error"
                return "unknown"
    except Exception as exc:
        logger.debug("Ignored exception in _probe_playlist_outcome", exc_info=True)
        return "transient_error" if _network_failure(exc) else "unknown"


def _outcome_from_redirect_mode(services: DeadStreamServices, status: int, location, chunk: bytes) -> str:
    if status == 302 and location:
        return _probe_playlist_outcome(location, user_agent=services.default_headers.get("User-Agent", "Mozilla/5.0"))
    body = chunk.decode("utf-8", errors="ignore")
    if _ref_lookup_failed(body):
        return UNKNOWN_REF_UNRESOLVED
    lowered = body.lower()
    if status == 502 and any(marker in lowered for marker in RESOLVER_DEAD_MARKERS):
        return "unavailable"
    if status in TRANSIENT_HTTP_STATUSES:
        return "transient_error"
    return classify_inconclusive_probe(status, chunk)


def _outcome_from_proxy_mode(status: int, chunk: bytes) -> str:
    body = chunk.decode("utf-8", errors="ignore")
    if status in (200, 206) and ("#EXTM3U" in body.upper() or b"ftyp" in chunk[:32]):
        return "available"
    if _ref_lookup_failed(body):
        return UNKNOWN_REF_UNRESOLVED
    if status == 502 and any(marker in body.lower() for marker in RESOLVER_DEAD_MARKERS):
        return "unavailable"
    if status in TRANSIENT_HTTP_STATUSES:
        return "transient_error"
    return classify_inconclusive_probe(status, chunk)


def probe_stream_via_resolver_outcome(comp_id: str, *, services: DeadStreamServices) -> str:
    """Detailed, bounded probe outcome for the Admin worker."""
    if httpx is None:
        return "unknown"
    mode = services.stream_mode_for_provider(comp_id)
    url = _resolver_play_url(services, comp_id, mode)
    try:
        with httpx.Client(timeout=httpx.Timeout(services.resolver_timeout, connect=10.0),
                          follow_redirects=False) as client:
            with client.stream("GET", url, headers={
                "User-Agent": services.default_headers.get("User-Agent", "Mozilla/5.0"),
                "Range": "bytes=0-4096",
                **transfer_priority.background_request_headers("probe"),
            }) as response:
                status = response.status_code
                location = response.headers.get("location")
                chunk = b""
                if status != 302:
                    for chunk in response.iter_bytes(4096):
                        break
    except Exception as exc:
        services.logger.debug("Detailed stream availability probe failed (%s)", type(exc).__name__)
        return "transient_error" if _network_failure(exc) else "unknown:probe_exception"
    if mode == "redirect":
        return _outcome_from_redirect_mode(services, status, location, chunk)
    return _outcome_from_proxy_mode(status, chunk)


def filter_dead_streams(collected: Dict[str, Dict[str, Any]], conn: db.Connection) -> Set[str]:
    """Remove denylisted IDs from a batch before it is persisted or published."""
    dead = deadlisted_ids(conn)
    if not dead:
        return set()
    removed = {comp_id for comp_id in collected if comp_id in dead}
    for comp_id in removed:
        del collected[comp_id]
    return removed


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def expire_dead_streams(
    conn: db.Connection,
    *,
    providers_succeeded: Optional[Set[str]] = None,
    services: DeadStreamServices,
) -> int:
    """Expire denylist entries older than the policy for checked sources.

    Expiry is a TTL, not an inference from a partial page: an entry is removed
    only when it is older than ``denylist_days`` *and* its provider/channel was
    synchronized successfully in this pass. A source that failed or was
    interrupted keeps every denylist entry, and no page's mere absence can
    resurrect a video.
    """
    if not providers_succeeded:
        return 0
    now = int(services.time.time())
    cutoff = now - services.denylist_days * 86400
    removed = 0
    for source in sorted(providers_succeeded):
        source = (source or "").strip()
        if not source:
            continue
        prefixes = [source + ":"]
        if source.startswith("telegram:") and source.count(":") >= 1:
            channel = source.split(":", 1)[1]
            from common.managed_sources import channel_aliases
            try:
                aliases = channel_aliases(channel)
            except Exception:
                aliases = {channel}
            prefixes = [f"telegram:{alias}:" for alias in sorted(aliases) if alias]
        clauses = " OR ".join("video_id LIKE %s ESCAPE '\\'" for _ in prefixes)
        params = [cutoff, *(_like_prefix(prefix) for prefix in prefixes)]
        try:
            with conn:
                cursor = conn.execute(
                    f"DELETE FROM dead_streams WHERE detected_at < %s AND ({clauses})",
                    tuple(params),
                )
                removed += int(getattr(cursor, "rowcount", 0) or 0)
        except Exception:
            logger.debug("Ignored exception in expire_dead_streams", exc_info=True)
    return removed


def hide_dead_streams(collected: Dict[str, Dict[str, Any]], conn: db.Connection, *,
                      services: DeadStreamServices) -> None:
    """Drop denylisted corpses from a batch before they reach disk.

    This only filters the batch; expiry is a separate, source-gated policy step
    (``expire_dead_streams``). A batch is one page or one channel, never proof
    that an absent video is gone upstream.
    """
    filter_dead_streams(collected, conn)
