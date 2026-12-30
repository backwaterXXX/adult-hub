"""Subprocess entry point for pHash / thumbnail generation.

Spawned by ``resolver.phash_worker._compute``; communicates over stdin/stdout
with JSON so the main worker process stays free for streaming.  Running as a
separate process isolates native library crashes from the resolver.
"""

from __future__ import annotations

import base64
import json
import signal
import sys

from common import extraction_causes
from common import range_probe
from common.phash_endpoint import EndpointError, admin_base
from common.telegram_transfer_budget import (
    DailyTelegramTransferBudgetExceeded,
    DailyTelegramTransferBudgetUnavailable,
)
from common.telegram_playback_activity import has_active_playback
from common.transfer_priority import PlaybackDeferred, SourceUnavailableDeferred
from resolver.face_shadow import make_shadow_callback
from sync.fingerprint_mp4 import IncompleteMediaRead, MediaAllowanceExhausted
from sync.video_fingerprints import (
    FingerprintBudgetExceeded,
    cleanup_active_ml_dirs,
    telegram_phash,
)


def _handle_sigterm(_signum, _frame) -> None:
    cleanup_active_ml_dirs()
    raise SystemExit(128 + signal.SIGTERM)


def _ml_kwargs(payload: dict, kind: str) -> tuple[dict, dict | None]:
    if kind == "thumbnail" or not payload.get("ml_frames_dir"):
        shadow_state = {"status": "skipped", "reason": "ml_frames_disabled"} if payload.get("face_shadow") else None
        return {}, shadow_state
    kwargs: dict = {"ml_frames_dir": payload["ml_frames_dir"]}
    for key in ("ml_frame_width", "ml_max_bytes", "ml_max_frames", "ml_extra_samples",
                "ml_keep_frames"):
        if key in payload:
            kwargs[key] = payload[key]
    shadow_state = None
    if payload.get("face_shadow"):
        callback, shadow_state = make_shadow_callback(
            video_id=str(payload.get("video_id") or ""))
        if callback is not None:
            kwargs["ml_frame_callback"] = callback
            # The stats sink is the only report of a detection step that was cut
            # short (its own deadline or the wall-clock backstop), so keep it: the
            # parent turns it into a recorded "skipped" reason instead of losing
            # the attempt.
            stats: dict = {}

            def _collect(stats_payload: dict) -> None:
                stats.update(stats_payload)

            kwargs["ml_stats_sink"] = _collect
            shadow_state["_stats"] = stats
    return kwargs, shadow_state


def _final_shadow_state(shadow_state: dict | None) -> dict | None:
    """Fold the ML stats into the payload: a cut-short analysis keeps its reason."""
    if shadow_state is None:
        return None
    state = {key: value for key, value in shadow_state.items() if not key.startswith("_")}
    stats = shadow_state.get("_stats") or {}
    error = stats.get("error")
    # An analysis that kept frames can be decided even if a later step complained:
    # only an attempt with nothing to look at is recorded as skipped.
    if error and not int(stats.get("frames") or 0):
        state["status"] = "skipped"
        state["reason"] = str(error)
        state["frames"] = {
            "frames_in": int(stats.get("frames") or 0),
            "frames_skipped_deadline": int(stats.get("skipped") or 0),
            "faces_usable": int((state.get("frames") or {}).get("faces_usable") or 0),
        }
    return state


def _success_response(output: tuple, kind: str, shadow_state: dict | None) -> dict:
    fingerprint, bytes_read = output[:2]
    thumbnail = output[2] if kind != "phash" else None
    if kind != "phash" and not thumbnail:
        raise ValueError("thumbnail_missing")
    response = {
        "ok": True,
        "fingerprint": fingerprint,
        "bytes_read": bytes_read,
        "thumbnail": base64.b64encode(thumbnail).decode("ascii") if thumbnail else None,
    }
    final_state = _final_shadow_state(shadow_state)
    if final_state is not None:
        response["face_shadow"] = final_state
    return response


def _run_phash_payload(payload: dict) -> dict:
    def phash_transfer_rate():
        return (payload["playback_bytes_per_second"] if has_active_playback()
                else payload["idle_bytes_per_second"])

    kind = payload["job_kind"]
    ml_kwargs, shadow_state = _ml_kwargs(payload, kind)
    kwargs = {
        "byte_budget": payload["byte_budget"], "timeout_seconds": payload["timeout_seconds"],
        # The address belongs to the container running this process: loopback inside
        # the resolver, the stack address inside sync. A fixed loopback URL made every
        # sync-side extraction fail without a reason (raport-night-release-0820 4.9).
        "resolver_url": admin_base(payload.get("resolver_url")),
        "max_bytes_per_second": phash_transfer_rate,
        "allow_rate_above_configured": True,
        "cache_dir": payload["cache_dir"], "cache_id": payload["cache_id"],
        "include_thumbnail": (kind != "phash"), "thumbnail_only": (kind == "thumbnail"),
    }
    if payload.get("variant") is not None:
        kwargs["variant"] = payload["variant"]
    output = telegram_phash(
        payload["video_id"], payload["duration_us"] / 1000000,
        **kwargs, **ml_kwargs)
    return _success_response(output, kind, shadow_state)


# Every failure the extraction can raise, in the answer the parent expects. The order is
# significant: TimeoutError is a subclass of OSError, so it has to be named first.
_FAILURES = (
    (DailyTelegramTransferBudgetExceeded, "daily_transfer_budget_exhausted", False),
    (DailyTelegramTransferBudgetUnavailable, "transfer_budget_unavailable", False),
    (PlaybackDeferred, "playback_deferred", False),
    (SourceUnavailableDeferred, "source_unavailable", False),
    (FingerprintBudgetExceeded, "byte_budget_exhausted", False),
    # An MP4 structure read that stopped for lack of bytes says something about the
    # transfer, not about the film, so it must not fall through to ``invalid_video``
    # (raport-nocny-skan-2812: 8 failures on 4 films, one of them condemned outright).
    (MediaAllowanceExhausted, "byte_budget_exhausted", False),
    (IncompleteMediaRead, "incomplete_media_read", True),
    (TimeoutError, "timeout", True),
    (OSError, "source_unavailable", True),
    (ValueError, "invalid_video", False),
)


def _failure_answer(exc: BaseException) -> dict:
    if isinstance(exc, EndpointError):
        # A misconfiguration is not a film's fault: it is not retryable, and the reason
        # is a token describing the address rather than the address itself.
        return {"ok": False, "error_code": exc.reason, "retryable": False}
    for error_type, code, retryable in _FAILURES:
        if isinstance(exc, error_type):
            return {"ok": False, "error_code": code, "retryable": retryable}
    return {
        "ok": False, "error_code": "generation_failed", "retryable": True,
        # A token from a closed vocabulary, so a batch can say what broke without
        # repeating an exception that names the film, the path or the address.
        "error_cause": extraction_causes.from_exception(exc),
        "error_detail": extraction_causes.sanitize_detail(f"{type(exc).__name__}: {exc}"),
    }


def main() -> None:
    # This child is the resolver paying for the bytes even though the gateway it
    # calls lives in ``sync/``; the tag is fixed before any fetch (0.8.37).
    range_probe.declare_process_role("resolver")
    signal.signal(signal.SIGTERM, _handle_sigterm)
    payload = json.load(sys.stdin)
    try:
        print(json.dumps(_run_phash_payload(payload)))
    except Exception as exc:
        print(json.dumps(_failure_answer(exc)))


if __name__ == "__main__":
    main()
