"""Record the real video codec of Telegram films.

Browsers decode H.264, AV1 and VP9 and nothing else, so a film encoded as MPEG-4
Part 2 ("DivX") is a black player with an error panel while the catalog happily
announces *every* rendition as ``video/mp4``. The catalog cannot ask the client
to guess: the codec has to be recorded once per file, from the file itself.

The probe is the bounded head of the resolver stream — a few hundred kilobytes
per film, the same order as the OSHASH ranges — and it never re-runs for a row
that already carries a codec.

The probe is indexer work, not a viewer.  It therefore names the trusted probe
role in its URL: without it the prioritisation layer reads an unmarked play
request as a 90 s playback lease, which both inflates the "someone is watching"
signal and makes the worker defer its own background actions.  A probe that
cannot get an answer (a viewer became active, or an older resolver rejects the
role) is a deferral, never a broken film.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from typing import Any, Optional

from common import transfer_priority
from common.external_metadata import record_attempt

logger = logging.getLogger(__name__)

DEFAULT_CODEC_BACKFILL_PER_RUN = 200
CODEC_PROBE_TIMEOUT_SECONDS = 60
# Enough of the file for ffprobe to reach the sample description without
# pulling the whole film; the same bound the artwork fallback uses.
CODEC_PROBE_SIZE_BYTES = 400_000
CODEC_PROBE_ANALYSE_MICROSECONDS = 2_000_000
CODEC_ATTEMPT_SOURCE = "telegram_codec"
# The play route classifies a request by the role it declares.  ``probe`` is the
# trusted non-viewer role: the resolver answers it, but it neither opens nor
# renews a playback lease, and it is never deferred with a 425.
CODEC_PROBE_ROLE_QUERY = "usage=probe"
# ffprobe reports an HTTP-level rejection (425 deferral, 422 unsupported role,
# proxy 4xx/5xx) with this wording.  It says nothing about the film itself.
_HTTP_REJECTION_MARKERS = ("server returned 4", "server returned 5")


class CodecProbeRejected(RuntimeError):
    """The probe request itself was refused; the film was never examined."""


def codec_backfill_limit() -> int:
    """Return the bounded number of films probed in one sync pass."""
    try:
        return max(1, min(1000, int(os.environ.get(
            "TELEGRAM_CODEC_BACKFILL_PER_RUN", str(DEFAULT_CODEC_BACKFILL_PER_RUN)))))
    except (TypeError, ValueError):
        return DEFAULT_CODEC_BACKFILL_PER_RUN


def _play_url(video_id: str) -> str:
    """The probe URL: the shared play route plus an explicit non-viewer role."""
    from sync.scene_scraper_oshash import _telegram_play_url

    url = _telegram_play_url(video_id)
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{CODEC_PROBE_ROLE_QUERY}"


def _playback_active() -> bool:
    """Whether a real viewer is streaming right now.

    Fail open: a broken lease ledger must not stop the codec backfill forever.
    """
    try:
        return transfer_priority.priority_enabled() and transfer_priority.playback_active()
    except Exception:
        return False


def _probe_video_stream(url: str, ffprobe: str, *, timeout: float) -> Optional[dict]:
    """Run ffprobe on the stream and return the first video stream, or None."""
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error",
             "-probesize", str(CODEC_PROBE_SIZE_BYTES),
             "-analyzeduration", str(CODEC_PROBE_ANALYSE_MICROSECONDS),
             "-show_entries", "stream=codec_name,codec_type,profile",
             "-of", "json", url],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("Codec probe failed to run for %s", url, exc_info=True)
        return None
    if result.returncode != 0:
        stderr = str(getattr(result, "stderr", "") or "").lower()
        if any(marker in stderr for marker in _HTTP_REJECTION_MARKERS):
            raise CodecProbeRejected(
                "resolver refused the probe request: "
                f"{stderr.strip().splitlines()[-1][:160] if stderr.strip() else 'no detail'}"
            )
        return None
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return None
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list):
        return None
    for stream in streams:
        if isinstance(stream, dict) and stream.get("codec_type") == "video":
            return stream
    return None


def probe_video_codec(video_id: str, *, ffprobe: Optional[str] = None,
                      timeout: float = CODEC_PROBE_TIMEOUT_SECONDS) -> Optional[str]:
    """Return the codec name of a film's video stream, or None when unreadable."""
    if not isinstance(video_id, str) or not video_id.startswith("telegram:"):
        raise ValueError("Codec probing requires a Telegram video identifier")
    binary = ffprobe or os.environ.get("FFPROBE_PATH", "/usr/bin/ffprobe")
    if not shutil.which(binary):
        raise RuntimeError("ffprobe is unavailable")
    stream = _probe_video_stream(_play_url(video_id), binary, timeout=timeout)
    codec = str((stream or {}).get("codec_name") or "").strip().lower()
    return codec or None


def _dead_stream_filter(conn: Any) -> str:
    """Skip denylisted corpses: they have no stream left to probe."""
    try:
        from common import db

        if "dead_streams" not in db.table_names(conn):
            return ""
    except Exception:
        return ""
    return "AND NOT EXISTS (SELECT 1 FROM dead_streams ds WHERE ds.video_id=v.id) "


def _candidate_ids(conn: Any, limit: int) -> list[str]:
    """Telegram films without a recorded codec, newest first."""
    try:
        rows = conn.execute(
            "SELECT v.id FROM videos v "
            "LEFT JOIN external_metadata_attempts a "
            "ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s "
            "WHERE v.provider='telegram' AND v.video_codec IS NULL "
            "AND COALESCE(v.playable, 1) != 0 "
            f"{_dead_stream_filter(conn)}"
            "AND (a.entity_key IS NULL OR a.outcome <> 'error' "
            "OR a.next_attempt_at <= CURRENT_TIMESTAMP) "
            "ORDER BY v.first_seen DESC NULLS LAST, v.id DESC LIMIT %s",
            (CODEC_ATTEMPT_SOURCE, max(1, int(limit))),
        ).fetchall()
    except Exception as exc:
        logger.warning("Codec backfill query failed (%s)", type(exc).__name__)
        return []
    return [str(row[0]) for row in rows if row and row[0]]


def _store_codec(conn: Any, video_id: str, codec: str) -> None:
    with conn:
        conn.execute("UPDATE videos SET video_codec=%s WHERE id=%s", (codec, video_id))


def backfill_missing_video_codecs(conn: Any, limit: Optional[int] = None, *,
                                  sleep_sec: float = 0.05,
                                  stop_requested: Optional[Any] = None) -> tuple[int, int]:
    """Probe a bounded batch of films and store the codec it really carries.

    Returns ``(checked, updated)``. A film whose probe fails keeps no codec and
    is retried with the shared backoff, so one unreadable stream cannot burn a
    slot in every pass.
    """
    batch = codec_backfill_limit() if limit is None else max(1, min(1000, int(limit)))
    checked = 0
    updated = 0
    for video_id in _candidate_ids(conn, batch):
        if callable(stop_requested) and stop_requested():
            break
        if _playback_active():
            # Yield to the viewer without touching the queue: the rows stay
            # codec-less and the next pass picks them up where this one stopped.
            logger.debug("Codec backfill paused: a viewer is active")
            break
        checked += 1
        try:
            codec = probe_video_codec(video_id)
        except CodecProbeRejected as exc:
            logger.warning("Codec backfill paused: %s", exc)
            break
        except Exception as exc:
            logger.debug("Codec probe error for %s (%s)", video_id, type(exc).__name__)
            codec = None
        if codec:
            _store_codec(conn, video_id, codec)
            record_attempt(conn, "video", video_id, CODEC_ATTEMPT_SOURCE, "found")
            updated += 1
        elif _playback_active():
            # A viewer appeared while the probe ran: no verdict from this attempt.
            logger.debug("Codec backfill paused after a probe: a viewer is active")
            break
        else:
            record_attempt(conn, "video", video_id, CODEC_ATTEMPT_SOURCE, "error",
                           error=RuntimeError("codec probe found no video stream"))
        if sleep_sec:
            time.sleep(sleep_sec)
    if updated:
        logger.info("Recorded the video codec of %s of %s probed films", updated, checked)
    return checked, updated
