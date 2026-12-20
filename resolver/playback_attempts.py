"""Last stream-opening result per video for the admin detail panel."""

from collections import OrderedDict
from threading import Lock
from time import time

from resolver.providers.telegram_errors import TelegramMessageNotFound

_MAX_ATTEMPTS = 2048
# shortcut: diagnostics reset with the single Resolver process, persist when multi-worker or restart history is needed
_attempts: OrderedDict[str, dict] = OrderedDict()
_lock = Lock()

_FAILURES = {
    400: "Invalid playback request",
    403: "Source is not authorized",
    404: "Video or source is unavailable",
    416: "Requested byte range is outside the file",
    429: "Source rate limit reached",
    499: "Client disconnected before playback started",
    500: "Playback lookup failed",
    503: "Playback service is unavailable",
    504: "Source timed out",
}


def record_playback_attempt(method, video_id, status, *, source_id=None, error=None):
    if method != "GET":
        return
    reason = None
    if status >= 400:
        if isinstance(error, TelegramMessageNotFound):
            reason = "Telegram post is missing"
        elif isinstance(error, TimeoutError):
            reason = "Source timed out"
        else:
            reason = _FAILURES.get(status, "Source could not deliver the stream")
    with _lock:
        _attempts[video_id] = {
            "at": time(),
            "status": status,
            "reason": reason,
            "source_id": source_id,
        }
        _attempts.move_to_end(video_id)
        if len(_attempts) > _MAX_ATTEMPTS:
            _attempts.popitem(last=False)


def last_playback_attempt(video_id):
    with _lock:
        attempt = _attempts.get(video_id)
        return dict(attempt) if attempt is not None else None
