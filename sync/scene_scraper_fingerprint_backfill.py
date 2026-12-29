"""OSHASH and pHash backfill flows for Telegram videos."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple
from common import transfer_priority
from common.external_metadata import (
    CAUSE_INACTIVE_SOURCE,
    CAUSE_UNSUPPORTED_MATERIAL,
    RETRY_SLOT_SHARE,
)
from common.telegram_transfer_budget import (
    DailyTelegramTransferBudgetExceeded,
    DailyTelegramTransferBudgetUnavailable,
)
from common.transfer_priority import PlaybackDeferred, SourceUnavailableDeferred

from sync import scene_scrapers as _core


def _telegram_oshash_batch_limit() -> int:
    try:
        return max(1, min(1000, int(_core.os.environ.get("TELEGRAM_OSHASH_BACKFILL_PER_RUN", "500"))))
    except (TypeError, ValueError):
        return 500


def _telegram_fingerprint_batch_limit() -> int:
    try:
        return max(1, min(1000, int(_core.os.environ.get("TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN", "200"))))
    except (TypeError, ValueError):
        return 200


_TELEGRAM_CHANNEL_LABEL = "Telegram"


UNDECODABLE_RETRY_SECONDS = 7 * 86400


def _is_undecodable(exc: BaseException) -> bool:
    """A failure that the next attempt cannot pass either, because it costs a whole film.

    FFmpeg reads the media before it gives up on a frame, and a film larger than
    the per-film byte allowance can never be read inside it, so both retries buy
    the same wasted transfer. They wait a week instead of an hour.
    """
    from sync.video_fingerprints import FingerprintBudgetExceeded

    if isinstance(exc, FingerprintBudgetExceeded):
        return True
    return isinstance(exc, RuntimeError) and "could not extract pHash frame" in str(exc)


def _attempt_cause(exc: BaseException) -> Optional[str]:
    """The class of failure only this layer can see, or None to let the evidence speak.

    `FrameDecodeFailed` says ffmpeg was served the film and still could not read a frame
    from it, which the next attempt cannot pass either - so it is the material, not the
    source. A withdrawn source is the source's own state. Everything else is left
    unlabelled: a transport error is classified from its type, and guessing here would
    be the string matching this module exists to avoid.
    """
    from sync.video_fingerprints import FrameDecodeFailed

    if isinstance(exc, FrameDecodeFailed):
        return CAUSE_UNSUPPORTED_MATERIAL
    if isinstance(exc, SourceUnavailableDeferred):
        return CAUSE_INACTIVE_SOURCE
    return None


def _record_error_attempt(conn: Any, record_id: Any, source: str, exc: BaseException,
                          debug_message: str) -> dict:
    """Store a failed attempt; a failure to store it is only logged at debug level."""
    if not _core.record_attempt:
        return {}
    retry_seconds = UNDECODABLE_RETRY_SECONDS if _is_undecodable(exc) else None
    try:
        return _core.record_attempt(conn, "video", record_id, source, "error", error=exc,
                                    retry_seconds=retry_seconds, cause=_attempt_cause(exc)) or {}
    except Exception:
        _core.logger.debug(debug_message, record_id)
        return {}


def _end_read_transaction(conn: Any) -> None:
    """Close a fetched-row transaction before a possible long playback wait."""
    try:
        conn.commit()
    except Exception:
        pass


def _fetch_missing_oshash_rows(conn: Any, limit: int):
    """Telegram videos that still need an OSHASH. None when the query is unavailable."""
    try:
        if not _core.db.table_exists(conn, "video_fingerprints"):
            return []
        return conn.execute(
            """SELECT v.id
               FROM videos v
               LEFT JOIN video_fingerprints f
                 ON f.video_id=v.id AND f.algorithm='OSHASH'
               LEFT JOIN external_metadata_attempts a
                 ON a.entity_type='video' AND a.entity_key=v.id AND a.source='telegram_oshash'
               WHERE v.provider='telegram' AND f.video_id IS NULL
                 AND (a.entity_key IS NULL OR a.outcome <> 'error'
                      OR a.next_attempt_at <= CURRENT_TIMESTAMP)
               ORDER BY a.last_attempt_at ASC NULLS FIRST,v.first_seen DESC NULLS LAST,v.id DESC
               LIMIT %s""",
            (max(1, min(1000, int(limit))),),
        ).fetchall()
    except Exception as exc:
        _core.logger.warning("Telegram OSHASH backfill query failed (%s)", type(exc).__name__)
        return None


def _store_telegram_oshash(conn: Any, video_id: Any, http_client: Optional[Any]) -> int:
    """Compute and store one OSHASH. Returns 1 once the attempt is recorded as found."""
    oshash_result = _core._telegram_oshash(str(video_id), http_client=http_client)
    fingerprint, _bytes_read = oshash_result
    _core._store_video_fingerprint(
        conn, str(video_id), "OSHASH", fingerprint,
        media_probe=getattr(oshash_result, "media_probe", None),
    )
    if _core.record_attempt:
        _core.record_attempt(conn, "video", str(video_id), "telegram_oshash", "found")
    return 1


def backfill_missing_telegram_oshashes(
    conn: Any,
    limit: int = 200,
    sleep_sec: float = 0.1,
    http_client: Optional[Any] = None,
) -> Tuple[int, int]:
    """Calculate OSHASH only for Telegram videos that do not have one yet."""
    if not conn:
        return 0, 0
    rows = _fetch_missing_oshash_rows(conn, limit)
    if rows is None:
        return 0, 0
    _end_read_transaction(conn)

    checked = computed = 0
    for index, (video_id,) in enumerate(rows):
        if index and sleep_sec > 0:
            _core.time.sleep(sleep_sec)
        checked += 1
        try:
            computed += _store_telegram_oshash(conn, video_id, http_client)
        except PlaybackDeferred:
            _end_read_transaction(conn)
            _core.logger.info(
                "Telegram OSHASH backfill paused while playback is active (%s)", video_id,
            )
            return checked, computed
        except (DailyTelegramTransferBudgetExceeded, DailyTelegramTransferBudgetUnavailable) as exc:
            _record_error_attempt(conn, str(video_id), "telegram_oshash", exc,
                                  "Could not save daily Telegram transfer cap state for %s")
            _core.logger.info(
                "Telegram fingerprint pass paused because the shared transfer budget is exhausted or unavailable (%s)",
                video_id,
            )
            return checked, computed
        except Exception as exc:
            _record_error_attempt(conn, str(video_id), "telegram_oshash", exc,
                                  "Could not save Telegram OSHASH retry state for %s")
            _core.logger.warning("Telegram OSHASH calculation failed for %s (%s)", video_id, type(exc).__name__)
    if rows:
        _core.logger.info("Telegram OSHASH backfill: checked=%d computed=%d", checked, computed)
    return checked, computed


def _fingerprint_feature_enabled(name: str, legacy_name: str = "", *, default: bool = False) -> bool:
    value = _core.os.environ.get(name)
    if value is None and legacy_name:
        value = _core.os.environ.get(legacy_name)
    if value is None:
        value = "true" if default else ""
    return str(value).strip().lower() in {"1", "true", "yes"}


def _fetch_telegram_fingerprint_rows(conn: Any, video_ids: Optional[List[str]], channel_pattern: str,
                                     attempt_source: str, limit: int):
    if video_ids is not None:
        return conn.execute(
            """SELECT v.id,v.title,v.duration,v.studio
               FROM videos v WHERE v.id = ANY(%s) AND v.provider='telegram'
                 AND v.id LIKE %s ORDER BY v.id""",
            (video_ids, channel_pattern),
        ).fetchall()
    return conn.execute(
        """SELECT v.id,v.title,v.duration,v.studio
           FROM videos v
           LEFT JOIN external_metadata_attempts a
             ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s
           WHERE v.provider='telegram' AND v.id LIKE %s
             AND EXISTS (
                 SELECT 1 FROM video_fingerprints f
                 WHERE f.video_id=v.id AND f.algorithm IN ('OSHASH', 'PHASH')
             )
             AND (a.entity_key IS NULL OR a.next_attempt_at <= CURRENT_TIMESTAMP)
           ORDER BY a.last_attempt_at ASC NULLS FIRST,v.first_seen DESC,v.id DESC
           LIMIT %s""",
        (attempt_source, channel_pattern, max(1, int(limit))),
    ).fetchall()


def _oshash_for_video(conn: Any, video_id: Any, http_client: Optional[Any]) -> Tuple[str, int]:
    """Return (fingerprint, bytes read now): the cached OSHASH, or a freshly computed and stored one."""
    fingerprint = _core._cached_video_fingerprint(conn, video_id, "OSHASH")
    if fingerprint:
        _core.logger.info("Using cached %s OSHASH for %s", _TELEGRAM_CHANNEL_LABEL, video_id)
        return fingerprint, 0
    oshash_result = _core._telegram_oshash(video_id, http_client=http_client)
    fingerprint, bytes_read = oshash_result
    _core._store_video_fingerprint(
        conn, video_id, "OSHASH", fingerprint,
        media_probe=getattr(oshash_result, "media_probe", None),
    )
    return fingerprint, bytes_read


def _phash_settings(default_timeout: int) -> Tuple[int, int, int]:
    """(byte budget, timeout seconds, bytes per second) for pHash reads from the environment."""
    configured_budget = int(_core.os.environ.get(
        "TELEGRAM_PHASH_BYTE_BUDGET",
        _core.os.environ.get("LUKAYAN_PHASH_BYTE_BUDGET", str(_core.TELEGRAM_PHASH_BYTE_BUDGET)),
    ))
    configured_timeout = int(_core.os.environ.get(
        "TELEGRAM_PHASH_TIMEOUT_SECONDS",
        _core.os.environ.get("LUKAYAN_PHASH_TIMEOUT_SECONDS", str(default_timeout)),
    ))
    configured_rate = int(_core.os.environ.get(
        "TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND", str(2 * 1024 * 1024),
    ))
    return configured_budget, configured_timeout, configured_rate


def _phash_size_sink(conn: Any, video_id: str) -> Callable[[int], None]:
    def _record_phash_size(size_bytes: int) -> None:
        # pHash learns the true total from Content-Length; use it
        # only when the catalog has no size yet.
        with conn:
            conn.execute(
                "UPDATE videos SET file_size_bytes=%s "
                "WHERE id=%s AND file_size_bytes IS NULL",
                (int(size_bytes), video_id),
            )
    return _record_phash_size


def _phash_match_for_video(conn: Any, video_id: Any, duration: Any, started: float, bytes_read: int,
                           http_client: Optional[Any],
                           observation: Optional[dict] = None) -> Tuple[Any, int]:
    """Return (matched scene or None, bytes read for the pHash).

    ``observation`` collects how close the catalogues came, so a miss can say
    whether the distance threshold rejected the film or nobody has it.
    """
    phash = _core._cached_video_fingerprint(conn, video_id, "PHASH")
    if phash:
        _core.logger.info("Using cached Telegram pHash for %s", video_id)
        matched = _core.search_scene_by_phash(
            phash, http_client=http_client, duration=int(duration or 0),
            max_distance=10, duration_tolerance=2, observation=observation,
        )
        return matched, 0

    # Identification only matches by existing fingerprints; pHash generation is run in a separate task/schedule.
    if not _core._fingerprint_feature_enabled("TELEGRAM_PHASH_GENERATE_ON_IDENTIFY", default=False):
        return None, 0

    from sync.video_fingerprints import DEFAULT_TIMEOUT_SECONDS, telegram_phash
    configured_budget, configured_timeout, configured_rate = _phash_settings(DEFAULT_TIMEOUT_SECONDS)
    remaining_budget = max(0, configured_budget - bytes_read)
    remaining_time = max(1, configured_timeout - int(_core.time.monotonic() - started))
    phash, phash_bytes = telegram_phash(
        video_id, int(duration or 0), byte_budget=remaining_budget,
        timeout_seconds=remaining_time, max_bytes_per_second=configured_rate,
        size_sink=_phash_size_sink(conn, str(video_id)),
    )
    _core._store_video_fingerprint(conn, video_id, "PHASH", phash)
    matched = _core.search_scene_by_phash(
        phash, http_client=http_client, duration=int(duration or 0),
        max_distance=10, duration_tolerance=2, observation=observation,
    )
    return matched, phash_bytes


def _find_telegram_match(conn: Any, video_id: Any, duration: Any,
                         http_client: Optional[Any],
                         observation: Optional[dict] = None) -> Tuple[Any, str, int]:
    """Return (matched scene or None, method name, total bytes read) for one Telegram video.

    ``observation`` is filled in even when nothing matches; the caller records it
    with the attempt so the funnel explains its misses.
    """
    started = _core.time.monotonic()
    fingerprint, bytes_read = _oshash_for_video(conn, video_id, http_client)
    # OSHASH is a useful lookup/candidate signal, not cryptographic proof
    # of identical media. Keep duplicate decisions in the operator's
    # preview/execute flow instead of hiding files during metadata sync.
    matched = None
    if fingerprint:
        matched = _core.search_scene_by_oshash(
            fingerprint, http_client=http_client, duration=int(duration or 0),
            duration_tolerance=2,
        )
    method = "oshash"
    total_bytes = bytes_read
    if (matched is None and _core._fingerprint_feature_enabled(
            "TELEGRAM_PHASH_ENABLED", "LUKAYAN_PHASH_ENABLED", default=True)):
        matched, phash_bytes = _phash_match_for_video(
            conn, video_id, duration, started, bytes_read, http_client, observation,
        )
        total_bytes += phash_bytes
        if matched is not None:
            method = "phash"
    return matched, method, total_bytes


def _observation_note(observation: Optional[dict]) -> str:
    """One short line explaining a miss, stored with the attempt."""
    if not observation:
        return ""
    parts = []
    if "closest_distance" in observation:
        parts.append(f"closest phash distance {observation['closest_distance']} (limit 10)")
    if observation.get("ambiguous"):
        parts.append(f"{observation['ambiguous']} candidates")
    if observation.get("duration_rejected"):
        parts.append(f"{observation['duration_rejected']} rejected on duration")
    if observation.get("theporndb"):
        parts.append(f"theporndb {observation['theporndb']}")
    return ", ".join(parts)


def _backfill_telegram_video(conn: Any, media_dir: Path, video_id: Any, duration: Any,
                             http_client: Optional[Any], attempt_source: str) -> Tuple[int, bool]:
    """Enrich one Telegram video. Returns (scenes applied, True when the transfer budget paused the pass)."""
    updated = 0
    observation: dict = {}
    try:
        matched, method, total_bytes = _find_telegram_match(
            conn, video_id, duration, http_client, observation)
        if matched:
            with conn:
                updated += int(_core._apply_matched_scene(
                    conn, media_dir, str(video_id), matched, http_client=http_client,
                ))
            outcome = "found"
            _core.logger.info("%s %s matched %s as %r (%d bytes read)", _TELEGRAM_CHANNEL_LABEL, method, video_id, matched.title, total_bytes)
        else:
            outcome = "no_match"
            _core.logger.info("%s fingerprints found no catalogue entry for %s (%d bytes read)", _TELEGRAM_CHANNEL_LABEL, video_id, total_bytes)
        if _core.record_attempt:
            _core.record_attempt(conn, "video", video_id, attempt_source, outcome,
                                 detail=_observation_note(observation))
    except PlaybackDeferred:
        _end_read_transaction(conn)
        _core.logger.info(
            "%s fingerprint enrichment paused while playback is active for %s",
            _TELEGRAM_CHANNEL_LABEL, video_id,
        )
        return updated, True
    except (DailyTelegramTransferBudgetExceeded, DailyTelegramTransferBudgetUnavailable) as exc:
        _record_error_attempt(conn, video_id, attempt_source, exc,
                              "Could not save daily Telegram transfer cap state for %s")
        _core.logger.info(
            "Telegram fingerprint pass paused because the shared transfer budget is exhausted or unavailable (%s)",
            video_id,
        )
        return updated, True
    except Exception as exc:
        _record_error_attempt(conn, video_id, attempt_source, exc,
                              "Could not save OSHASH retry state for %s")
        _core.logger.warning("%s OSHASH enrichment failed for %s (%s)", _TELEGRAM_CHANNEL_LABEL, video_id, type(exc).__name__)
    return updated, False


def _batch_fingerprints_map(conn: Any, video_ids: List[str]) -> dict[str, dict[str, str]]:
    if not video_ids:
        return {}
    try:
        rows = conn.execute(
            """SELECT video_id, algorithm, fingerprint
               FROM video_fingerprints
               WHERE video_id = ANY(%s) AND algorithm IN ('OSHASH', 'PHASH')""",
            (video_ids,),
        ).fetchall()
        result: dict[str, dict[str, str]] = {}
        for vid, alg, fp in rows:
            vid_str = str(vid)
            if vid_str not in result:
                result[vid_str] = {}
            if fp:
                result[vid_str][str(alg).upper()] = str(fp)
        return result
    except Exception:
        return {}


def _network_lookup_candidate(
    video_id: str,
    duration: Any,
    oshash: Optional[str],
    phash: Optional[str],
    http_client: Optional[Any],
) -> Tuple[str, Any, str, int, Optional[Exception], dict]:
    observation: dict = {}
    try:
        matched = None
        method = "oshash"
        if oshash:
            matched = _core.search_scene_by_oshash(
                oshash, http_client=http_client, duration=int(duration or 0),
                duration_tolerance=2,
            )
        if matched is None and phash and _core._fingerprint_feature_enabled(
            "TELEGRAM_PHASH_ENABLED", "LUKAYAN_PHASH_ENABLED", default=True
        ):
            matched = _core.search_scene_by_phash(
                phash, http_client=http_client, duration=int(duration or 0),
                max_distance=10, duration_tolerance=2, observation=observation,
            )
            if matched is not None:
                method = "phash"
        return video_id, matched, method, 0, None, observation
    except PlaybackDeferred:
        raise
    except Exception as exc:
        return video_id, None, "error", 0, exc, observation


def _apply_fingerprint_match(
    conn: Any,
    media_dir: Path,
    vid: str,
    matched: Any,
    method: str,
    total_bytes: int,
    attempt_source: str,
    http_client: Optional[Any],
) -> int:
    applied = 0
    try:
        with conn:
            applied = int(_core._apply_matched_scene(
                conn, media_dir, str(vid), matched, http_client=http_client,
            ))
        outcome = "found"
        _core.logger.info(
            "%s %s matched %s as %r (%d bytes read)",
            _TELEGRAM_CHANNEL_LABEL, method, vid, matched.title, total_bytes,
        )
    except Exception as apply_exc:
        outcome = "error"
        _record_error_attempt(
            conn, vid, attempt_source, apply_exc, "Could not apply matched scene for %s"
        )
    if _core.record_attempt:
        _core.record_attempt(conn, "video", vid, attempt_source, outcome)
    return applied


def _handle_parallel_candidate_result(
    conn: Any,
    media_dir: Path,
    result: Tuple[str, Any, str, int, Optional[Exception]],
    attempt_source: str,
    http_client: Optional[Any],
) -> int:
    vid, matched, method, total_bytes, exc, observation = result
    if exc is not None:
        _record_error_attempt(
            conn, vid, attempt_source, exc, "Could not save OSHASH retry state for %s"
        )
        _core.logger.warning(
            "%s OSHASH enrichment failed for %s (%s)",
            _TELEGRAM_CHANNEL_LABEL, vid, type(exc).__name__,
        )
        return 0
    if matched:
        return _apply_fingerprint_match(
            conn, media_dir, vid, matched, method, total_bytes, attempt_source, http_client
        )
    outcome = "no_match"
    _core.logger.info(
        "%s fingerprints found no catalogue entry for %s (%d bytes read)",
        _TELEGRAM_CHANNEL_LABEL, vid, total_bytes,
    )
    if _core.record_attempt:
        _core.record_attempt(conn, "video", vid, attempt_source, outcome,
                             detail=_observation_note(observation))
    return 0


def _run_sequential_fingerprint_loop(
    conn: Any,
    media_dir: Path,
    rows: List[Any],
    sleep_sec: float,
    attempt_source: str,
    http_client: Optional[Any],
    progress_callback: Optional[Callable[[int, int], None]],
) -> Tuple[int, int]:
    checked = 0
    updated = 0
    for idx, (video_id, _old_title, duration, _old_studio) in enumerate(rows):
        if idx and sleep_sec > 0:
            _core.time.sleep(sleep_sec)
        checked += 1
        applied, paused = _backfill_telegram_video(
            conn, media_dir, video_id, duration, http_client, attempt_source
        )
        updated += applied
        if progress_callback:
            progress_callback(checked, len(rows))
        if paused:
            break
    return checked, updated


def _run_parallel_fingerprint_loop(
    conn: Any,
    media_dir: Path,
    rows: List[Any],
    concurrency: int,
    attempt_source: str,
    http_client: Optional[Any],
    progress_callback: Optional[Callable[[int, int], None]],
) -> Tuple[int, int]:
    from concurrent.futures import ThreadPoolExecutor

    video_id_list = [str(r[0]) for r in rows]
    fps_map = _batch_fingerprints_map(conn, video_id_list)

    candidates = [
        (
            str(r[0]),
            r[2],
            fps_map.get(str(r[0]), {}).get("OSHASH"),
            fps_map.get(str(r[0]), {}).get("PHASH"),
        )
        for r in rows
    ]

    checked = 0
    updated = 0

    def _worker(c: Tuple[str, Any, Optional[str], Optional[str]]) -> Tuple[str, Any, str, int, Optional[Exception]]:
        return _network_lookup_candidate(c[0], c[1], c[2], c[3], http_client)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        for res in executor.map(_worker, candidates):
            if isinstance(res[4], PlaybackDeferred):
                _core.logger.info(
                    "Telegram fingerprint enrichment paused while playback is active",
                )
                break
            checked += 1
            updated += _handle_parallel_candidate_result(
                conn, media_dir, res, attempt_source, http_client
            )
            if progress_callback:
                progress_callback(checked, len(rows))
    return checked, updated


def backfill_telegram_fingerprints(
    conn: Any,
    media_dir: Path,
    limit: int = 200,
    sleep_sec: float = 0.5,
    http_client: Optional[Any] = None,
    video_ids: Optional[List[str]] = None,
    channel_id: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> Tuple[int, int]:
    """Enrich Telegram uploads through OSHASH, then duration-gated pHash.

    Numeric filenames and promotional captions have no useful text-search
    signal. OSHASH lookups require an exact hash and a duration match. When no
    catalogue match is found, pHash can match visually similar scenes within
    the configured Hamming-distance and duration limits. Fingerprints are
    cached in the database, so retries can query catalogues without rereading
    the Telegram file. Scheduled callers process every Telegram channel in
    bounded batches; ``channel_id`` only narrows explicit runs.
    """
    if not conn or not media_dir:
        return 0, 0
    if not _core._fingerprint_feature_enabled(
        "TELEGRAM_FINGERPRINTS_ENABLED", "LUKAYAN_FINGERPRINTS_ENABLED", default=True,
    ):
        return 0, 0
    channel_pattern = f"telegram:{channel_id}:%" if channel_id else "telegram:%"
    attempt_source = "telegram_fingerprint"
    rows = _fetch_telegram_fingerprint_rows(conn, video_ids, channel_pattern, attempt_source, limit)
    _end_read_transaction(conn)

    if progress_callback:
        progress_callback(0, len(rows))

    concurrency_raw = _core.os.environ.get("TELEGRAM_FINGERPRINT_WORKERS", "3")
    try:
        concurrency = max(1, min(6, int(concurrency_raw)))
    except (TypeError, ValueError):
        concurrency = 3

    if concurrency <= 1 or len(rows) <= 1:
        return _run_sequential_fingerprint_loop(
            conn, media_dir, rows, sleep_sec, attempt_source, http_client, progress_callback
        )

    return _run_parallel_fingerprint_loop(
        conn, media_dir, rows, concurrency, attempt_source, http_client, progress_callback
    )


def _foreign_phash_job_guard() -> tuple[str, tuple]:
    """Predicate and parameters that skip films a live resolver job already owns."""
    from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
    from common.phash_schedule_face import ACTIVE_PHASH_STATES, SCHEDULED_PHASH_OWNER
    return (
        """
                     AND NOT EXISTS (
                         SELECT 1 FROM video_phash_jobs j
                         WHERE j.video_id = v.id AND j.algorithm_version = %s
                           AND j.decoder_profile = %s AND j.job_kind = 'phash'
                           AND j.state = ANY(%s)
                           AND j.submitted_by_user_id IS DISTINCT FROM %s
                     )""",
        (PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE,
         list(ACTIVE_PHASH_STATES), SCHEDULED_PHASH_OWNER),
    )


def _fetch_phash_candidate_rows(conn: Any, video_ids: Optional[List[str]], batch_limit: int):
    from common import phash_dedup
    if video_ids is not None:
        if phash_dedup.enabled():
            guard, guard_params = _foreign_phash_job_guard()
            return conn.execute(
                f"""SELECT v.id, v.duration
                   FROM videos v
                   LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='PHASH'
                   WHERE v.id = ANY(%s) AND v.provider='telegram' AND v.duration > 0
                     AND f.video_id IS NULL{guard}
                   ORDER BY v.id""",
                (video_ids, *guard_params),
            ).fetchall()
        return conn.execute(
            """SELECT v.id, v.duration
               FROM videos v
               LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='PHASH'
               WHERE v.id = ANY(%s) AND v.provider='telegram' AND v.duration > 0
                 AND f.video_id IS NULL
               ORDER BY v.id""",
            (video_ids,),
        ).fetchall()
    # The pool is drained newest-first among films that were never attempted, so a retry whose
    # backoff expired years ago still sorts behind all of them. Ranking inside each class keeps
    # that order and lets a bounded share of the batch go to the matured retries - and all of it,
    # when there are not enough unattempted films to spend the batch on.
    retry_slots = max(1, int(batch_limit) // RETRY_SLOT_SHARE)
    guard, guard_params = _foreign_phash_job_guard() if phash_dedup.enabled() else ("", ())
    return conn.execute(
        f"""WITH candidates AS (
               SELECT v.id, v.duration,
                      COALESCE(a.outcome = 'error'
                               AND a.next_attempt_at <= CURRENT_TIMESTAMP, false) AS matured,
                      ROW_NUMBER() OVER (
                          PARTITION BY COALESCE(a.outcome = 'error'
                                                AND a.next_attempt_at <= CURRENT_TIMESTAMP, false)
                          ORDER BY a.last_attempt_at ASC NULLS FIRST,
                                   v.first_seen DESC NULLS LAST, v.id DESC
                      ) AS slot
               FROM videos v
               LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='PHASH'
               LEFT JOIN external_metadata_attempts a
                 ON a.entity_type='video' AND a.entity_key=v.id AND a.source='telegram_phash_gen'
               WHERE v.provider='telegram' AND v.duration > 0 AND f.video_id IS NULL{guard}
                 AND (a.entity_key IS NULL OR a.outcome <> 'error'
                      OR a.next_attempt_at <= CURRENT_TIMESTAMP)
           ), pool AS (
               SELECT count(*) FILTER (WHERE NOT matured) AS unattempted FROM candidates
           )
           SELECT c.id, c.duration
           FROM candidates c CROSS JOIN pool p
           WHERE (c.matured AND c.slot <= GREATEST(%s, %s - p.unattempted))
              OR (NOT c.matured AND c.slot <= %s)
           ORDER BY c.matured DESC, c.slot, c.id DESC
           LIMIT %s""",
        (*guard_params, retry_slots, batch_limit, batch_limit, batch_limit),
    ).fetchall()


_UNREACHABLE_EXCEPTIONS = frozenset({"ConnectError", "ConnectTimeout", "ConnectionError",
                                     "ConnectionRefusedError", "NewConnectionError"})


def _resolver_unreachable(exc: BaseException) -> bool:
    """Whether this failure is our own resolver being away, not the video.

    A deploy restarts the resolver for a few seconds. Recording that as a
    per-file error would park a whole batch in retry backoff and leave the
    rounds afterwards with nothing to do, so the batch waits instead.
    """
    seen: set = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ConnectionError) or type(current).__name__ in _UNREACHABLE_EXCEPTIONS:
            return True
        text = str(current).lower()
        if "connection refused" in text or "errno 111" in text:
            return True
        current = current.__cause__ or current.__context__
    return False


def _resolver_retry_seconds() -> float:
    raw = _core.os.environ.get("PHASH_RESOLVER_RETRY_SECONDS", "30")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 30.0


def _record_face_stats(face_stats: Optional[dict[str, int]], outcome: Optional[dict[str, Any]]) -> None:
    if face_stats is None or not isinstance(outcome, dict):
        return
    if outcome.get("dedup_reused"):
        face_stats["dedup_reused"] = int(face_stats.get("dedup_reused", 0)) + 1
    elif outcome.get("dedup_wait_timeout"):
        face_stats["dedup_wait_timeout"] = int(face_stats.get("dedup_wait_timeout", 0)) + 1
    elif outcome.get("queued"):
        face_stats["queued"] = int(face_stats.get("queued", 0)) + 1
    elif outcome.get("no_frames"):
        face_stats["no_frames"] = int(face_stats.get("no_frames", 0)) + 1
    elif outcome.get("phash_job_busy"):
        # The video's pHash slot is held by somebody else's job; nothing was lost.
        face_stats["busy"] = int(face_stats.get("busy", 0)) + 1
    elif outcome.get("skipped_disabled"):
        face_stats["skipped_disabled"] = int(face_stats.get("skipped_disabled", 0)) + 1
    elif outcome.get("error"):
        face_stats["errors"] = int(face_stats.get("errors", 0)) + 1


def _generate_one_telegram_phash(
    conn: Any,
    video_id: Any,
    duration: Any,
    budget: int,
    timeout: int,
    rate: int,
    *,
    run_id: Optional[str] = None,
    face_stats: Optional[dict[str, int]] = None,
) -> Tuple[bool, bool]:
    """Generate and store one pHash. Returns (success, stop_the_batch)."""
    attempts = 2
    failures = 0
    while failures < attempts:
        try:
            outcome = _store_one_telegram_phash(
                conn, video_id, duration, budget, timeout, rate, run_id=run_id,
            )
            _record_face_stats(face_stats, outcome)
            if (outcome.get("dedup_wait_timeout") or outcome.get("dedup_aborted")
                    or outcome.get("skipped_before_download")):
                return False, False
            return True, False
        except PlaybackDeferred:
            # Waiting for a viewer is not an error and consumes no retry; the
            # durable job handler returns this job to the queue untouched.
            _end_read_transaction(conn)
            raise
        except SourceUnavailableDeferred as exc:
            _record_error_attempt(conn, video_id, "telegram_phash_gen", exc,
                                  "Could not save pHash unavailable state for %s")
            _core.logger.info("pHash generation skipped because source is unavailable (%s)", video_id)
            return False, False
        except (DailyTelegramTransferBudgetExceeded, DailyTelegramTransferBudgetUnavailable) as exc:
            _record_error_attempt(conn, video_id, "telegram_phash_gen", exc,
                                  "Could not save daily Telegram transfer cap state for %s")
            _core.logger.info("pHash generation paused because the shared transfer budget is exhausted or unavailable (%s)", video_id)
            return False, True
        except Exception as exc:
            failures += 1
            if _resolver_unreachable(exc) and failures < attempts:
                _core.logger.info("pHash generation waits for the resolver to come back (%s)", video_id)
                _core.time.sleep(_resolver_retry_seconds())
                continue
            if _resolver_unreachable(exc):
                _core.logger.warning("pHash batch stopped because the resolver is unreachable (%s)", video_id)
                return False, True
            # A harness replaces the recorder and answers with nothing, and no verdict is
            # a reason to stay quiet.
            verdict = _record_error_attempt(conn, video_id, "telegram_phash_gen", exc,
                                           "Could not save pHash generation retry state for %s") or {}
            # One outage fails a whole pass, so only the attempt that opened the episode (or
            # ran this film out of retries) is worth more than a debug line.
            log = _core.logger.warning if verdict.get("episode") else _core.logger.debug
            log("pHash generation failed for %s (%s, fate=%s)", video_id, type(exc).__name__,
                verdict.get("fate") or "retry")
            return False, False
    return False, True


def _scheduled_result_usable(conn: Any, video_id: Any, faces_wanted: bool):
    def result_usable(result: dict[str, Any]) -> bool:
        if faces_wanted and not result.get("face_analysis_handled"):
            return False
        try:
            row = conn.execute(
                "SELECT fingerprint FROM video_fingerprints WHERE video_id=%s AND algorithm='PHASH'",
                (str(video_id),),
            ).fetchone()
        except Exception:
            return False
        return bool(row and str(row[0]) == str(result.get("fingerprint")))
    return result_usable


def _dedup_scheduled_reused(conn: Any, video_id: Any, claim: Any) -> Optional[dict[str, Any]]:
    """Report dict when the scheduled pass may reuse the winner's result."""
    if not claim.reused:
        return None
    result = claim.result or {}
    if _core.record_attempt:
        try:
            _core.record_attempt(conn, "video", video_id, "telegram_phash_gen", "found")
        except Exception:
            _core.logger.debug("Could not record reused pHash attempt for %s", video_id, exc_info=True)
    return {
        "queued": False,
        "dedup_reused": True,
        "fingerprint": result.get("fingerprint"),
        "dedup_source": result.get("source"),
        "fingerprint_bytes": int(result.get("bytes_read") or 0),
    }


def _dedup_scheduled_wait(claim: Any) -> Optional[dict[str, Any]]:
    """Report dict (or raise) when the claim never became owned."""
    from common import phash_dedup

    if claim.deferred_playback:
        raise PlaybackDeferred("pHash generation deferred during dedup wait")
    if not (claim.timed_out or claim.aborted):
        return None
    phash_dedup.note("scheduled_dedup_wait_timeout" if claim.timed_out else "scheduled_dedup_wait_aborted")
    return {
        "queued": False,
        "dedup_wait_timeout": bool(claim.timed_out),
        "dedup_aborted": bool(claim.aborted),
    }


def _store_one_telegram_phash(
    conn: Any,
    video_id: Any,
    duration: Any,
    budget: int,
    timeout: int,
    rate: int,
    *,
    run_id: Optional[str] = None,
) -> dict[str, Any]:
    """Compute one pHash and persist it; raises whatever the generator raises."""
    from common import phash_dedup

    if not phash_dedup.enabled():
        return _store_one_telegram_phash_locked(
            conn, video_id, duration, budget, timeout, rate, run_id=run_id,
        )

    from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
    from common.phash_schedule_face import (
        active_foreign_phash_job,
        schedule_face_analysis_enabled,
    )

    try:
        chosen_variant, original_size = phash_dedup.resolve_variant(str(video_id))
    except Exception:
        _core.logger.debug("Variant resolution failed for scheduled pHash %s", video_id, exc_info=True)
        chosen_variant, original_size = None, None
    duration_us = min(86_400_000_000, max(1, int(duration or 0) * 1_000_000))
    identity = phash_dedup.build_identity(
        video_id=str(video_id), duration_us=duration_us,
        algorithm_version=PHASH_ALGORITHM_VERSION,
        decoder_profile=PHASH_DECODER_PROFILE,
        variant=chosen_variant or "original",
        provider="telegram",
    )
    try:
        faces_wanted = bool(schedule_face_analysis_enabled(conn))
    except Exception:
        faces_wanted = False

    with phash_dedup.claim_work(
        identity, role="scheduled", job_id=run_id,
        wait_seconds=phash_dedup.wait_seconds(),
        result_usable=_scheduled_result_usable(conn, video_id, faces_wanted),
    ) as claim:
        reused = _dedup_scheduled_reused(conn, video_id, claim)
        if reused is not None:
            return reused
        waiting = _dedup_scheduled_wait(claim)
        if waiting is not None:
            return waiting
        try:
            active = active_foreign_phash_job(conn, str(video_id))
        except Exception:
            _core.logger.debug("Could not check active pHash jobs for %s", video_id, exc_info=True)
            active = None
        if active:
            claim.release_skipped("resolver_job_active")
            phash_dedup.note("scheduled_skipped_active_resolver_job")
            return {
                "queued": False,
                "phash_job_busy": True,
                "skipped_before_download": True,
                **active,
            }
        return _store_one_telegram_phash_locked(
            conn, video_id, duration, budget, timeout, rate,
            run_id=run_id, claim=claim,
            pin_variant=True, chosen_variant=chosen_variant, original_size=original_size,
        )


def _locked_provenance(conn: Any, video_id: Any, phash: str) -> None:
    # Provenance is optional metadata. A savepoint keeps its failure from
    # aborting the transaction that holds the freshly computed pHash.
    conn.execute("SAVEPOINT phash_provenance")
    try:
        conn.execute(
            """INSERT INTO video_phash_provenance
               (video_id, fingerprint, generator_version, decoder_profile, submitted_by_user_id)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (video_id) DO UPDATE SET
               fingerprint=EXCLUDED.fingerprint, generator_version=EXCLUDED.generator_version,
               submitted_at=CURRENT_TIMESTAMP""",
            (str(video_id), phash,
             "stash-phash-689a6b400625d6da2afb58a7f908c88bcdb6f8ab-v2:resolver-ffmpeg-stash-v2",
             "resolver-ffmpeg-stash-v2", "phash-generator"),
        )
        conn.execute("RELEASE SAVEPOINT phash_provenance")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT phash_provenance")
        _core.logger.debug("Could not record pHash provenance for %s", video_id, exc_info=True)


def _locked_publish(conn: Any, video_id: Any, claim: Optional[Any], phash: str,
                    phash_bytes: Any, face_outcome: dict[str, Any]) -> dict[str, Any]:
    if _core.record_attempt:
        try:
            _core.record_attempt(conn, "video", video_id, "telegram_phash_gen", "found")
        except Exception:
            if claim is None:
                raise
            _core.logger.debug("Could not record pHash attempt for %s", video_id, exc_info=True)
    if claim is not None:
        claim.complete({
            "fingerprint": phash,
            "bytes_read": int(phash_bytes or 0),
            "source": "scheduled",
            "face_analysis_handled": bool(
                face_outcome.get("queued") or face_outcome.get("no_frames")
            ),
            "face_analysis_queued": bool(face_outcome.get("queued")),
            "stored": True,
        })
    return face_outcome


def _store_one_telegram_phash_locked(
    conn: Any,
    video_id: Any,
    duration: Any,
    budget: int,
    timeout: int,
    rate: int,
    *,
    run_id: Optional[str] = None,
    claim: Optional[Any] = None,
    pin_variant: bool = False,
    chosen_variant: Optional[str] = None,
    original_size: Optional[int] = None,
) -> dict[str, Any]:
    """Run the download/store while the caller (if any) holds the dedup claim."""
    from common.phash_schedule_face import (
        drop_frames_dir,
        enqueue_scheduled_face_analysis,
        prepare_scheduled_ml_frames_dir,
    )
    from sync.video_fingerprints import telegram_phash

    planned_job_id, frames_dir = prepare_scheduled_ml_frames_dir(conn, str(video_id))
    ml_stats: dict[str, Any] = {}
    size_sink = _phash_size_sink(conn, str(video_id))
    phash_kwargs: dict[str, Any] = {
        "byte_budget": budget,
        "timeout_seconds": timeout,
        "max_bytes_per_second": rate,
        "size_sink": size_sink,
    }
    if pin_variant:
        phash_kwargs["variant"] = chosen_variant or "original"
        if chosen_variant is not None and original_size and int(original_size) > 0:
            try:
                size_sink(int(original_size))
            except Exception:
                _core.logger.debug("Ignored exception in scheduled pHash size sink", exc_info=True)
    if planned_job_id is not None and frames_dir is not None:
        phash_kwargs["ml_frames_dir"] = frames_dir
        phash_kwargs["ml_keep_frames"] = True
        phash_kwargs["ml_stats_sink"] = ml_stats

    # The directory exists from here on, so every exit path has to account for it.
    # Only the queue row's own frame directory may be deleted, and only after the
    # transaction that recorded it has committed (see drop_frames_dir).
    handed_over = False
    face_outcome: dict[str, Any] = {"queued": False, "skipped_disabled": True}
    try:
        phash, _phash_bytes = telegram_phash(
            video_id, int(duration or 0), **phash_kwargs,
        )
        with conn:
            _core._store_video_fingerprint(conn, video_id, "PHASH", phash)
            _locked_provenance(conn, video_id, phash)
            face_outcome = enqueue_scheduled_face_analysis(
                conn,
                video_id=str(video_id),
                duration=duration,
                phash=phash,
                phash_bytes=int(_phash_bytes or 0),
                planned_job_id=planned_job_id,
                frames_dir=frames_dir,
                ml_stats=ml_stats,
                run_id=run_id,
            )
        # The transaction that names these frames is durable from here on.
        handed_over = True
    except Exception:
        # A failed store, commit or enqueue must not leave the extracted frames
        # behind: nothing in the database points at them.
        if frames_dir is not None and not handed_over:
            drop_frames_dir(frames_dir)
        raise
    stale_frames_dir = face_outcome.get("stale_frames_dir")
    if stale_frames_dir:
        # The previous job's frames are only dead once the new row is committed.
        drop_frames_dir(stale_frames_dir)
    return _locked_publish(conn, video_id, claim, phash, _phash_bytes, face_outcome)


def _init_face_stats(face_stats: Optional[dict[str, int]]) -> None:
    if face_stats is None:
        return
    for key in ("queued", "no_frames", "skipped_disabled", "busy", "errors",
                "dedup_reused", "dedup_wait_timeout"):
        face_stats.setdefault(key, 0)


def generate_telegram_phashes(
    conn: Any,
    limit: int = 20,
    sleep_sec: float = 0.5,
    video_ids: Optional[List[str]] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    *,
    run_id: Optional[str] = None,
    face_stats: Optional[dict[str, int]] = None,
) -> Tuple[int, int]:
    """Generate visual pHash for Telegram videos in bounded batches.

    Generates perceptual hashes for unhashed videos and stores them in
    the database for scene identification and duplicate detection.
    """
    _init_face_stats(face_stats)
    if not conn:
        return 0, 0
    from sync.video_fingerprints import DEFAULT_TIMEOUT_SECONDS

    budget, timeout, rate = _phash_settings(DEFAULT_TIMEOUT_SECONDS)
    batch_limit = max(1, min(1000, int(limit)))
    rows = _fetch_phash_candidate_rows(conn, video_ids, batch_limit)
    _end_read_transaction(conn)

    if not rows:
        return 0, 0

    checked = generated = 0
    if progress_callback:
        progress_callback(0, len(rows))

    for idx, (video_id, duration) in enumerate(rows):
        if idx and sleep_sec > 0:
            _core.time.sleep(sleep_sec)
        if transfer_priority.priority_enabled() and transfer_priority.playback_active():
            raise PlaybackDeferred("pHash generation deferred for active playback")
        checked += 1
        success, paused = _generate_one_telegram_phash(
            conn, video_id, duration, budget, timeout, rate,
            run_id=run_id, face_stats=face_stats,
        )
        if success:
            generated += 1
        if progress_callback:
            progress_callback(checked, len(rows))
        if paused:
            break

    return checked, generated
