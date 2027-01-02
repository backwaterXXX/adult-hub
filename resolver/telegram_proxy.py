"""HTTP range proxy for Telegram-backed media streams."""
from __future__ import annotations

import logging
import asyncio
from dataclasses import dataclass
from typing import Any, Callable, Optional
import os

from common.config import get_telegram_metadata_timeout
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect
from common import telegram_playback_activity
from common import transfer_priority
from resolver import playback_view, range_policy, usage_stats
from resolver.providers.telegram_errors import TelegramMessageNotFound

_LOGGER = logging.getLogger(__name__)

# Fire-and-forget size-recording tasks need a reference until they finish.
_pending_size_records: set = set()

# Nginx-style "client closed request": the connection went away before the
# first response byte. It is not a provider or server failure.
_CLIENT_CLOSED_REQUEST = 499


def _extract_playback_session_id(request: Request) -> Optional[str]:
    """The client's session for this request, bound once so rows and streams agree.

    The accepted shape has one owner, `resolver.playback_advice_scope`, and binding it is
    the usage row's job: the advice route, the download window and the row a request is
    booked under cannot drift apart into three definitions of "the same session".
    """
    return usage_stats.bind_playback_session_id(request)


@dataclass(frozen=True)
class TelegramProxyServices:
    get_provider: Any
    parse_range_request: Any
    asyncio: Any
    inspect: Any
    record_file_size: Optional[Callable[[str, int], None]] = None
    # Trusted server-side role: "playback", "background", "probe" or None.
    # None keeps the legacy direct-proxy behaviour for old callers/tests.
    transfer_role: Optional[str] = None


def _heartbeat_interval_seconds() -> float:
    raw = (os.getenv("TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS") or "15").strip()
    try:
        value = float(raw)
    except ValueError:
        return 15.0
    return max(0.05, min(60.0, value))


async def _heartbeat_loop(services: TelegramProxyServices, handle: str, *,
                          disconnect_event=None) -> None:
    """Keep the lease warm while the stream lives, and retire it once the client left.

    The loop is cancelled by the stream's own cleanup; a request that was abandoned
    before that cleanup can run has no other owner, and a renewal that outlives the
    connection parks every background queue for as long as the task lives.
    """
    while True:
        await services.asyncio.sleep(_heartbeat_interval_seconds())
        if disconnect_event is not None and disconnect_event.is_set():
            try:
                await services.asyncio.to_thread(
                    telegram_playback_activity.end_playback, handle)
            except Exception:
                _LOGGER.debug("Ignored exception retiring playback lease", exc_info=True)
            return
        try:
            await services.asyncio.to_thread(telegram_playback_activity.refresh_playback, handle)
        except Exception:
            _LOGGER.debug("Ignored exception refreshing playback lease", exc_info=True)


def _resolve_provider(services: TelegramProxyServices, ref: str):
    try:
        prov = services.get_provider("telegram")
    except KeyError:
        raise HTTPException(status_code=502, detail="Telegram provider not available")
    authorize = getattr(prov, "is_channel_authorized", None)
    if callable(authorize):
        channel_ref = ref.rsplit(":", 2)[0]
        if not authorize(channel_ref):
            raise HTTPException(status_code=403, detail="Telegram channel is not authorized")
    if not callable(getattr(prov, "download_range", None)):
        raise HTTPException(status_code=502, detail="Telegram provider has no download_range")
    return prov


async def _probe_total_size(
    services: TelegramProxyServices, prov, ref: str, *, required: bool = False
) -> Optional[int]:
    fs = getattr(prov, "file_size", None)
    if not callable(fs):
        return None
    try:
        res = fs(ref)
        if services.inspect.isawaitable(res):
            res = await asyncio.wait_for(res, timeout=get_telegram_metadata_timeout())
        return int(res) if res is not None else None
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        _LOGGER.warning("Telegram file_size timeout for %s", ref)
        if required:
            raise HTTPException(status_code=504, detail="Telegram size lookup timed out")
        return None
    except Exception as fs_error:
        _LOGGER.warning("Telegram file_size lookup failed for %s: %s", ref, fs_error)
        if required:
            raise HTTPException(status_code=503, detail=f"Telegram size lookup failed: {fs_error}")
        return None


def _range_headers(offset: int, length: Optional[int], total: int) -> dict:
    """Return 206 headers for a satisfiable range, or raise 416.

    A 206 response requires a complete length in ``Content-Range``. Without a
    known total the caller must answer a truthful 200 instead, never
    ``Content-Range: bytes X-/*``.
    """
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": "application/octet-stream",
    }
    end = (offset + length - 1) if length is not None else (total - 1)
    if end >= total:
        end = total - 1
    if end < offset:
        raise HTTPException(status_code=416, detail="Range not satisfiable",
                            headers={"Content-Range": f"bytes */{total}"})
    headers["Content-Range"] = f"bytes {offset}-{end}/{total}"
    headers["Content-Length"] = str(end - offset + 1)
    return headers


def _head_response(total: Optional[int]) -> Response:
    if total is not None:
        return Response(content=b"", media_type="application/octet-stream",
                        headers={"Accept-Ranges": "bytes",
                                 "Content-Length": str(total),
                                 "Content-Type": "application/octet-stream"})
    resp = Response(content=b"", media_type="application/octet-stream",
                    headers={"Accept-Ranges": "bytes"})
    # Starlette synthesizes Content-Length: 0 from the empty body;
    # without a known size that would be a dishonest size advertisement.
    if "content-length" in resp.headers:
        del resp.headers["content-length"]
    return resp


def _is_worker_request(request: Request) -> bool:
    # pHash reads use this same bounded range endpoint. Exclude only the
    # resolver's loopback worker requests; every client playback remains
    # visible to the cross-container rate controller.
    client_host = getattr(getattr(request, "client", None), "host", "")
    return (
        request.headers.get("x-adult-hub-transfer", "").lower() == "phash"
        and client_host in {"127.0.0.1", "::1"}
    )


async def _begin_playback_lease(services: TelegramProxyServices):
    try:
        return await services.asyncio.to_thread(telegram_playback_activity.begin_playback)
    except Exception:
        # Playback must continue even if the optional activity ledger fails.
        return None


def _schedule_size_record(services: TelegramProxyServices, ref: str, total: Optional[int]) -> None:
    if services.record_file_size is None or total is None:
        return

    async def _record_size(_sink=services.record_file_size, _ref=ref, _total=total):
        try:
            await services.asyncio.to_thread(_sink, _ref, _total)
        except Exception as exc:
            _LOGGER.debug("Playback file-size record failed for %s: %s", _ref, exc)

    task = services.asyncio.create_task(_record_size())
    _pending_size_records.add(task)
    task.add_done_callback(_pending_size_records.discard)


async def _start_playback(services: TelegramProxyServices, ref: str, total: Optional[int]):
    _schedule_size_record(services, ref, total)
    return await _begin_playback_lease(services)


async def _stop_heartbeat(services: TelegramProxyServices, heartbeat_task) -> None:
    if heartbeat_task is None:
        return
    heartbeat_task.cancel()
    try:
        await heartbeat_task
    except services.asyncio.CancelledError:
        pass


async def _close_stream_iterator(iterator) -> None:
    if iterator is None:
        return
    close_iterator = getattr(iterator, "aclose", None)
    if callable(close_iterator):
        try:
            await close_iterator()
        except Exception:
            _LOGGER.debug("Ignored exception in _close_stream_iterator", exc_info=True)


async def _watch_for_disconnect(receive, event: asyncio.Event) -> None:
    """Single reader of the ASGI receive channel for one request.

    Runs for the whole request lifetime (first-chunk wait + streaming) so the
    client going away is detected even before the first byte is sent.  Sets
    ``event`` on ``http.disconnect`` and returns; exactly one task reads
    ``receive`` so no disconnect message is swallowed by a competing reader.
    """
    try:
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                event.set()
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        # A broken receive channel must not hang the request; treat it as a
        # disconnect so pending work is released instead of leaking slots.
        event.set()


class _DisconnectAwareStreamingResponse(StreamingResponse):
    """StreamingResponse sharing the proxy's single ASGI receive reader.

    ``proxy_telegram_response`` starts one disconnect watcher before awaiting
    the first chunk, so a client that abandons the Range before any byte
    arrives is detected immediately.  This response reuses that watcher's
    event instead of starting a second ``receive()`` reader, keeping exactly
    one consumer of the ASGI receive channel for the whole request and handing
    disconnect handling smoothly from the first-chunk phase to streaming.
    """

    def __init__(self, *args, disconnect_event=None, disconnect_task=None,
                 raw_iterator=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._disconnect_event = disconnect_event
        self._disconnect_task = disconnect_task
        self._raw_iterator = raw_iterator

    async def __call__(self, scope, receive, send) -> None:  # noqa: C901 - spec-version branches
        if scope["type"] == "websocket" or self._disconnect_event is None:
            await super().__call__(scope, receive, send)
            return
        try:
            spec_version = tuple(
                int(p) for p in scope.get("asgi", {}).get("spec_version", "2.0").split(".")
            )
            if spec_version >= (2, 4):
                # Server raises on send() to a closed socket; no receive reader.
                try:
                    await self.stream_response(send)
                except OSError:
                    # Confirmed closed transport: expected client disconnect,
                    # not an application failure. Cleanup still runs below.
                    _LOGGER.debug("Client disconnected during streamed response")
            else:
                # Race the body stream against the shared disconnect event.
                # The watcher task (not this response) owns receive().
                stream_task = asyncio.create_task(self.stream_response(send))
                disconnect_wait = asyncio.create_task(self._disconnect_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        {stream_task, disconnect_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if disconnect_wait in done and not stream_task.done():
                        stream_task.cancel()
                    await asyncio.gather(stream_task, return_exceptions=True)
                    if stream_task.cancelled():
                        if self._disconnect_event.is_set():
                            # http.disconnect was observed by the single
                            # receive reader: classify as expected client
                            # disconnect instead of an ASGI error traceback.
                            _LOGGER.debug("Client disconnected during streamed response")
                        else:
                            raise asyncio.CancelledError()
                    else:
                        exc = stream_task.exception()
                        if exc is not None:
                            raise exc
                finally:
                    for t in (stream_task, disconnect_wait):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(stream_task, disconnect_wait,
                                         return_exceptions=True)
        finally:
            # Release both generators and the playback lease deterministically
            # even when the client disconnected while the response was blocked
            # in send() or the provider failed mid-stream. Do not rely on GC
            # finalizers of the response/body generator for cleanup.
            try:
                await _close_stream_iterator(self.body_iterator)
                await _close_stream_iterator(self._raw_iterator)
            finally:
                try:
                    if self.background is not None:
                        await self.background()
                finally:
                    if self._disconnect_task is not None and not self._disconnect_task.done():
                        self._disconnect_task.cancel()
                        await asyncio.gather(self._disconnect_task, return_exceptions=True)


async def _finish_stream(services: TelegramProxyServices, iterator, playback_handle) -> None:
    if playback_handle:
        try:
            await services.asyncio.to_thread(
                telegram_playback_activity.end_playback, playback_handle,
            )
        except Exception:
            _LOGGER.debug("Ignored exception in _tg_gen", exc_info=True)
    await _close_stream_iterator(iterator)


async def _open_first_chunk(  # noqa: C901 - legacy + disconnect-race branches
    services: TelegramProxyServices, stream, ref: str, *,
    disconnect_event: Optional[asyncio.Event] = None,
):
    """Read the first chunk before any response headers are sent.

    ``download_range`` is an async generator, so nothing touches Telegram until the first
    ``__anext__()``. Peeking it here lets a stream that cannot produce a single byte answer
    with a truthful status (404 for a message that no longer exists, 502 otherwise) instead
    of starting a 200/206 response that the client then sees truncated.

    When ``disconnect_event`` is provided, the wait races the first chunk against
    the shared disconnect watcher: a client that abandons the Range before any
    byte arrives is detected now, and the pending ``__anext__()`` is cancelled
    so the provider iterator's cleanup releases its queue tokens immediately
    instead of holding worker slots until the first block completes.
    """
    iterator = stream.__aiter__()
    if disconnect_event is None:
        # Legacy path (no receive channel on the request): unchanged behaviour.
        try:
            return iterator, await iterator.__anext__()
        except StopAsyncIteration:
            # An empty download is still a complete, valid answer.
            return iterator, b""
        except TelegramMessageNotFound as error:
            await _close_stream_iterator(iterator)
            raise HTTPException(status_code=404, detail=str(error)) from error
        except HTTPException:
            await _close_stream_iterator(iterator)
            raise
        except Exception as error:
            await _close_stream_iterator(iterator)
            _LOGGER.warning("Telegram stream failed for %s: %s", ref, error)
            raise HTTPException(status_code=502, detail=f"Telegram download failed: {error}") from error

    first_chunk_task = services.asyncio.create_task(iterator.__anext__())
    disconnect_wait = services.asyncio.create_task(disconnect_event.wait())
    try:
        done, _ = await services.asyncio.wait(
            {first_chunk_task, disconnect_wait},
            return_when=services.asyncio.FIRST_COMPLETED,
        )
        if disconnect_wait in done:
            # Client went away before the first byte; finish the pending
            # operation first, then close its iterator so queue tokens are
            # released.  Never report this as a provider failure.
            if not first_chunk_task.done():
                first_chunk_task.cancel()
            await services.asyncio.gather(first_chunk_task, return_exceptions=True)
            await _close_stream_iterator(iterator)
            raise ClientDisconnect()
        # First chunk arrived first; stop listening for disconnect here (the
        # response phase reuses the same watcher event).
        disconnect_wait.cancel()
        await services.asyncio.gather(disconnect_wait, return_exceptions=True)
        try:
            return iterator, first_chunk_task.result()
        except StopAsyncIteration:
            # An empty download is still a complete, valid answer.
            return iterator, b""
        except TelegramMessageNotFound as error:
            await _close_stream_iterator(iterator)
            raise HTTPException(status_code=404, detail=str(error)) from error
        except HTTPException:
            await _close_stream_iterator(iterator)
            raise
        except Exception as error:
            await _close_stream_iterator(iterator)
            _LOGGER.warning("Telegram stream failed for %s: %s", ref, error)
            raise HTTPException(status_code=502, detail=f"Telegram download failed: {error}") from error
    finally:
        for t in (first_chunk_task, disconnect_wait):
            if not t.done():
                t.cancel()
        await services.asyncio.gather(first_chunk_task, disconnect_wait,
                                      return_exceptions=True)


async def _tg_gen(services: TelegramProxyServices, iterator, ref: str, playback_handle,
                  first_chunk: bytes = b"", *, heartbeat_task=None, role: str = "playback",
                  disconnect_event=None):
    if playback_handle and heartbeat_task is None:
        heartbeat_task = services.asyncio.create_task(
            _heartbeat_loop(services, playback_handle, disconnect_event=disconnect_event))

    try:
        if first_chunk:
            yield first_chunk
        while True:
            try:
                with transfer_priority.transfer_role(role):
                    chunk = await iterator.__anext__()
            except StopAsyncIteration:
                break
            yield chunk
    except services.asyncio.CancelledError:
        raise
    except Exception as e:
        _LOGGER.warning("Telegram stream failed for %s: %s", ref, e)
        raise
    finally:
        await _stop_heartbeat(services, heartbeat_task)
        await _finish_stream(services, iterator, playback_handle)


async def _open_download(services: TelegramProxyServices, prov, ref: str, offset: int, length: Optional[int]):
    try:
        stream = prov.download_range(ref, offset, length)
        if services.inspect.isawaitable(stream):
            stream = await stream
        return stream
    except HTTPException:
        raise
    except Exception as e:
        _LOGGER.warning("Telegram range download failed for %s: %s", ref, e)
        raise HTTPException(status_code=502, detail=f"Telegram download failed: {e}")


def _request_role(request: Request, services: TelegramProxyServices, is_head: bool) -> str:
    if is_head:
        return "probe"
    if services.transfer_role in {"playback", "background", "probe"}:
        return services.transfer_role
    return "background" if _is_worker_request(request) else "playback"


async def _cancel_task(services: TelegramProxyServices, task) -> None:
    if task is None:
        return
    task.cancel()
    try:
        await task
    except services.asyncio.CancelledError:
        pass
    except Exception:
        pass


async def proxy_telegram_response(  # noqa: C901 - lease lifecycle and truthfulness branches
    request: Request, url: str, cache_key: Optional[str] = None,
    *, services: TelegramProxyServices,
):
    """Stream bytes for a ``tg://<ref>`` URL via the telegram provider.

    Contract (implemented by the telegram provider):
    ``async def download_range(self, ref, offset, length)`` -> async iterator
    of bytes, plus optional ``async def file_size(self, ref) -> Optional[int]``.
    No cache and no ``upstream_url_alive`` are used on this path.
    """
    ref = url[len("tg://"):]
    if not ref:
        raise HTTPException(status_code=400, detail="Invalid telegram reference")
    prov = _resolve_provider(services, ref)
    is_head = (request.method or "GET").upper() == "HEAD"
    role = _request_role(request, services, is_head)

    # Trusted background reads yield before they compete for the first block or
    # a metadata lookup.  The client gets an explicit deferred response, never a
    # 502 after waiting, and never creates a playback lease.
    explicit_background = services.transfer_role == "background"
    if explicit_background and not is_head and transfer_priority.priority_enabled()             and transfer_priority.playback_active():
        raise HTTPException(
            status_code=425,
            detail="Background transfer deferred while playback is active",
            headers=transfer_priority.deferred_http_headers(),
        )

    playback_handle = None
    heartbeat_task = None
    lease_transferred = False
    disconnect_event = None
    disconnect_watcher_task = None
    receive = getattr(request, "receive", None)
    if callable(receive) and not is_head:
        # The event exists before the lease so the heartbeat loop can see the
        # client leaving; exactly one reader of the ASGI receive channel is
        # started below, before the first chunk is awaited.
        disconnect_event = services.asyncio.Event()
    try:
        if role == "playback" and not is_head and transfer_priority.priority_enabled():
            # The lease starts before file_size/first block, so startup and a
            # seek are protected before any transfer competes for a slot.
            playback_handle = await _begin_playback_lease(services)
            if playback_handle:
                heartbeat_task = services.asyncio.create_task(
                    _heartbeat_loop(services, playback_handle,
                                    disconnect_event=disconnect_event))

        rng_raw = request.headers.get("range")
        # File-size probe is only required when the client requests a range; normal playback streams safely without it.
        # _probe_total_size bounds the lookup itself. Wrapping it again here would let this outer timer fire first
        # and return 504 even for playback that never needed the size.
        total = await _probe_total_size(services, prov, ref, required=bool(rng_raw))

        # serve38: a playback session bound to a byte-order view of this file has a second, honest
        # identity -- the view digest -- so it can be validated the way any other representation is.
        # A stale If-Range validator means the player is holding a different representation than the
        # one this session is bound to, so the range is dropped and the whole bound representation is
        # answered as 200 rather than splicing two byte orders together.  With no bound view every one
        # of these lines is a no-op and the response is the one 0.8.37 produced.
        playback_session_id = _extract_playback_session_id(request)
        # B5: with the feature on, one playback URL can carry either stored or view bytes per session, so
        # its responses must not be cached or reused across sessions.  A HEAD names the same URL for the
        # same session, so it says the same thing, and it does so without reading a byte.  Flag off (or
        # any other role) leaves the response exactly as 0.8.37 produced it -- the helper adds nothing.
        cache_invisible = playback_view.view_enabled() and (
            role == "playback" or (is_head and playback_session_id is not None))
        # B3/B4: a partial 206 is honest only while the client's If-Range still names the bytes we are about
        # to send.  A mismatch, or a validator we cannot compare because the binding was lost to a restart
        # or an LRU/TTL eviction, falls back to a whole-representation 200 (correct per RFC 9110); a bare
        # 206 onto stale bytes or any 4xx would be the wrong answer.
        #
        # B1: that trade only exists where this module can bind a representation and name it, so it is
        # confined to the route that advertises a validator -- the feature on, a session the request named,
        # a playback (or session-naming HEAD) read.  0.8.37 parsed a Range whatever If-Range said, and a
        # client holding a stale validator with the feature switched off must still get its 206: dropping
        # the range there turned a seek into a whole multi-gigabyte transfer on a code path that serves no
        # view at all.  With no bound view and no validator presented, every line here is a no-op and the
        # response is the one 0.8.37 produced.
        #
        # rollback38: turning the switch off stops this module binding new views; it does not stop a
        # player that was served view bytes before the flip from returning their validator, and a 206 of
        # stored bytes answering that splices the two orders inside one playback -- the failure the whole
        # binding exists to prevent.  So a validator that names view bytes is honoured even off, but only
        # when the durable ledger still vouches for it as *this* session's digest.  A token nobody can
        # account for -- a stale client, another file's digest, a scanner replaying one it once saw -- is
        # not evidence of anything and keeps the 206 B1 demanded, rather than turning a seek into a
        # multi-gigabyte transfer.  A seek that arrives with no session id at all cannot be checked by
        # either route: nothing here can tell whose bytes it is holding, so it is served as 0.8.37 served
        # it, and the rollback procedure (README, item 3 of "Rollback") records that residue as the known limit.
        presented_validator = request.headers.get("if-range")
        bound_etag = None
        if rng_raw and cache_invisible and playback_session_id is not None:
            # Cold out of the registry this answer is a ledger read too, and it sits on the request path
            # of every seek this process serves.
            bound_etag = await services.asyncio.to_thread(
                playback_view.session_etag, ref=ref, total=total,
                session_id=playback_session_id)
            if range_policy.if_range_unsatisfied(presented_validator, bound_etag):
                rng_raw = None
        elif rng_raw and playback_view.names_view_validator(presented_validator):
            # The witness is a record in a file, and a stalled volume must not hold the loop that is
            # serving every other transfer here.  A token this module cannot account for is not evidence
            # of anything, and keeps its 206.
            if await services.asyncio.to_thread(
                    playback_view.confirms_view_validator, ref=ref, total=total,
                    session_id=playback_session_id, validator=presented_validator):
                rng_raw = None

        rng = services.parse_range_request(rng_raw, total)
        if total is None:
            # Without a known file size no truthful 206 Content-Range exists. Ignore
            # the range and serve the whole object as 200; a dishonest 206 would make
            # players seek into a response whose extent they cannot validate.
            offset, length = 0, None
        else:
            offset = rng[0] if rng else 0
            length = rng[1] if rng else None

        partial_headers = None
        if rng is not None and total is not None:
            partial_headers = _range_headers(offset, length, total)
            partial_headers.update(range_policy.playback_response_headers(
                cache_invisible=cache_invisible, etag=bound_etag))
            if is_head:
                # Same truthful headers/status as GET without creating or
                # consuming the download iterator.
                return Response(content=b"", status_code=206, headers=partial_headers,
                                media_type="application/octet-stream")
        elif is_head:
            head = _head_response(total)
            head.headers.update(range_policy.playback_response_headers(
                cache_invisible=cache_invisible, etag=bound_etag))
            return head

        # Download_range is an async generator, so opening it does not contact Telegram. Stalls are
        # bounded per chunk in the download stream instead, so no timeout is applied here.
        #
        # Start the single disconnect watcher BEFORE awaiting the first chunk so
        # a client that abandons the Range before any byte arrives is detected
        # immediately instead of holding queue slots until the first block
        # completes.  The same watcher/event is handed to the streaming response
        # below, keeping exactly one reader of the ASGI receive channel.
        if disconnect_event is not None and callable(receive):
            disconnect_watcher_task = services.asyncio.create_task(
                _watch_for_disconnect(receive, disconnect_event))

        # Binding also writes request.state, so the usage row of this very request
        # reports the session the download window was superseded by.  Already bound above, so
        # this returns the memoised value.
        # view71: the trusted paired-device identifier, taken from the verified client session the
        # authenticated stream handler recorded -- never a client header, user agent or socket address.
        # Absent (a legacy/LAN or unsigned read that carried no paired session) means no device, which
        # the MP4 view cohort gate reads as "not eligible", so nothing new is bound to a view.
        device_id = getattr(getattr(request, "state", None), "usage_device_id", None)
        playback_session_id = _extract_playback_session_id(request)

        with transfer_priority.transfer_role("background" if role in {"background", "probe"} else "playback"), \
             transfer_priority.playback_session_id_context(playback_session_id), \
             transfer_priority.playback_device_id_context(device_id):
            stream = await _open_download(services, prov, ref, offset, length)
            # The first chunk decides whether the response can carry bytes at all: a message that no
            # longer exists must answer 404 here, before the status line and headers are sent.
            iterator, first_chunk = await _open_first_chunk(
                services, stream, ref, disconnect_event=disconnect_event)

        if role == "playback" and transfer_priority.priority_enabled():
            if playback_handle is not None:
                _schedule_size_record(services, ref, total)
            else:
                playback_handle = await _start_playback(services, ref, total)
                if playback_handle:
                    heartbeat_task = services.asyncio.create_task(
                        _heartbeat_loop(services, playback_handle,
                                        disconnect_event=disconnect_event))
        elif role == "playback":
            # Feature disabled: keep the old post-first-chunk lease behaviour.
            playback_handle = await _start_playback(services, ref, total)

        # The read below is what decides a view, so the validator is taken from the registry only now:
        # the request that bound this session to a representation advertises that representation.  A
        # response that is not stated to be session-private must not carry one: its reader could return
        # the token on a later playback seek and be spliced onto bytes it never validated.
        #
        # The registry answers from the durable ledger when its own cache is cold, which is disk I/O, so
        # the question goes to a worker thread: the event loop here is the one every other transfer in
        # this process is served by.  Off the flag or off a named session there is nothing to ask, and
        # no thread is spent.
        view_etag = None
        if cache_invisible and playback_session_id is not None:
            view_etag = await services.asyncio.to_thread(
                playback_view.session_etag, ref=ref, total=total,
                session_id=playback_session_id)
        if partial_headers is not None and cache_invisible and view_etag is not None:
            partial_headers["ETag"] = view_etag

        body = _tg_gen(
            services, iterator, ref, playback_handle, first_chunk,
            heartbeat_task=heartbeat_task, role=role, disconnect_event=disconnect_event,
        )
        response_kwargs = {}
        if disconnect_event is not None:
            response_kwargs = {
                "disconnect_event": disconnect_event,
                "disconnect_task": disconnect_watcher_task,
                "raw_iterator": iterator,
            }
        response_class = (
            _DisconnectAwareStreamingResponse if disconnect_event is not None
            else StreamingResponse
        )
        if partial_headers is not None:
            response = response_class(
                body, status_code=206, headers=partial_headers,
                media_type="application/octet-stream", **response_kwargs)
        else:
            tg_headers = {"Accept-Ranges": "bytes", "Content-Type": "application/octet-stream"}
            tg_headers.update(range_policy.playback_response_headers(
                cache_invisible=cache_invisible, etag=view_etag))
            if total is not None:
                # A full response needs the same known byte length as a range response.
                # Without it, clients such as FFmpeg can treat the response as an
                # open-ended stream and report an ever-growing playback duration.
                tg_headers["Content-Length"] = str(total)
            response = response_class(body, headers=tg_headers,
                                      media_type="application/octet-stream",
                                      **response_kwargs)
        if playback_handle:
            async def _cleanup_lease(_handle=playback_handle, _task=heartbeat_task):
                await _cancel_task(services, _task)
                try:
                    await services.asyncio.to_thread(
                        telegram_playback_activity.end_playback, _handle)
                except Exception:
                    pass

            response.background = BackgroundTask(_cleanup_lease)
        lease_transferred = True
        return response
    except BaseException as exc:
        await _cancel_task(services, heartbeat_task)
        await _cancel_task(services, disconnect_watcher_task)
        if playback_handle and not lease_transferred:
            try:
                await services.asyncio.to_thread(
                    telegram_playback_activity.end_playback, playback_handle)
            except Exception:
                pass
        if (isinstance(exc, ClientDisconnect)
                and disconnect_event is not None
                and disconnect_event.is_set()):
            # Only the shared receive watcher observed http.disconnect can
            # confirm this; a ClientDisconnect without that event stays loud.
            _LOGGER.debug("Client disconnected before stream headers")
            return Response(
                status_code=_CLIENT_CLOSED_REQUEST,
                headers={"Cache-Control": "private, no-store"},
            )
        raise
