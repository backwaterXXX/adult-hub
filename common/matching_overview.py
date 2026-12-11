"""Read-only funnel of the catalog matching strategies shown in Admin v2.

The panel answers one question: for every film that has not been identified
yet, which strategies were tried, how often they succeed, and where are the
films that nobody has looked at. It is deliberately read-only and builds a
small projection so the UI never receives identifiers the operator cannot act
on.
"""

from __future__ import annotations

from typing import Any

from common import db

_UNMATCHED = "v.provider='telegram' AND v.scene_match_external_id IS NULL"

# Media inspection and hash generation record attempts too, but they never
# identify a scene; listing them would crowd out the strategies that do.
_NOT_A_MATCHING_STRATEGY = (
    "telegram_codec",
    "telegram_oshash",
    "telegram_phash_gen",
    "telegram_linked_scene_artwork_by_id_v1",
)


def _has_fingerprint(alias: str, algorithm: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM video_fingerprints f"
        f" WHERE f.video_id={alias}.id AND f.algorithm='{algorithm}')"
    )


def _quarantined(alias: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM telegram_unavailable_quarantine q"
        f" WHERE q.video_id={alias}.id)"
    )


def _rate(found: int, no_match: int) -> float | None:
    attempts = found + no_match
    if attempts <= 0:
        return None
    return round(found / attempts, 4)


def matching_overview(db_url: str, *, channels: int = 8, strategies: int = 12) -> dict[str, Any]:
    """Totals, per-strategy efficiency, and the channels holding the backlog."""
    conn = db.connect(db_url)
    try:
        totals = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE v.scene_match_external_id IS NOT NULL) AS matched,
                   COUNT(*) FILTER (WHERE v.scene_match_external_id IS NULL
                                      AND {_has_fingerprint('v', 'PHASH')}) AS unmatched_with_phash,
                   COUNT(*) FILTER (WHERE v.scene_match_external_id IS NULL
                                      AND {_has_fingerprint('v', 'OSHASH')}) AS unmatched_with_oshash,
                   COUNT(*) FILTER (WHERE v.scene_match_external_id IS NULL
                                      AND {_quarantined('v')}) AS unmatched_quarantined
            FROM videos v
            WHERE v.provider='telegram'
            """
        ).fetchone()

        matches = conn.execute(
            """
            SELECT COALESCE(scene_match_source, 'unknown') AS source, COUNT(*) AS matched
            FROM videos
            WHERE provider='telegram' AND scene_match_external_id IS NOT NULL
            GROUP BY 1
            ORDER BY 2 DESC
            LIMIT %s
            """,
            (max(1, int(strategies)),),
        ).fetchall()

        attempts = conn.execute(
            """
            SELECT a.source,
                   COUNT(*) AS attempts,
                   COUNT(*) FILTER (WHERE a.outcome='found') AS found,
                   COUNT(*) FILTER (WHERE a.outcome='no_match') AS no_match,
                   COUNT(*) FILTER (WHERE a.outcome='error') AS errors,
                   COUNT(*) FILTER (WHERE a.outcome='no_match'
                                      AND a.next_attempt_at > CURRENT_TIMESTAMP) AS in_backoff
            FROM external_metadata_attempts a
            WHERE a.entity_type='video'
              AND EXISTS (SELECT 1 FROM videos v WHERE v.id=a.entity_key AND v.provider='telegram')
              AND a.source <> ALL(%s)
            GROUP BY a.source
            ORDER BY found DESC, attempts DESC
            LIMIT %s
            """,
            (list(_NOT_A_MATCHING_STRATEGY), max(1, int(strategies))),
        ).fetchall()

        throughput = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM video_fingerprints f
                  WHERE f.algorithm='PHASH'
                    AND f.computed_at > CURRENT_TIMESTAMP - interval '1 hour') AS phash_last_hour,
                (SELECT COUNT(*) FROM video_fingerprints f
                  WHERE f.algorithm='PHASH'
                    AND f.computed_at > CURRENT_TIMESTAMP - interval '24 hours') AS phash_last_day,
                (SELECT COUNT(*) FROM videos v
                  WHERE v.provider='telegram'
                    AND v.scene_matched_at > CURRENT_TIMESTAMP - interval '1 hour') AS matches_last_hour,
                (SELECT COUNT(*) FROM videos v
                  WHERE v.provider='telegram'
                    AND v.scene_matched_at > CURRENT_TIMESTAMP - interval '24 hours') AS matches_last_day,
                (SELECT COUNT(*) FROM external_metadata_attempts a
                  WHERE a.entity_type='video' AND a.source='telegram_fingerprint'
                    AND a.last_attempt_at > CURRENT_TIMESTAMP - interval '1 hour') AS lookups_last_hour
            """
        ).fetchone()

        channel_rows = conn.execute(
            f"""
            SELECT COALESCE(NULLIF(v.channel_name, ''), 'unknown') AS channel,
                   COUNT(*) AS unmatched,
                   COUNT(*) FILTER (WHERE {_has_fingerprint('v', 'PHASH')}) AS with_phash,
                   COUNT(*) FILTER (WHERE v.source_text <> '') AS with_caption,
                   COUNT(*) FILTER (WHERE {_quarantined('v')}) AS quarantined
            FROM videos v
            WHERE {_UNMATCHED}
            GROUP BY 1
            ORDER BY 2 DESC
            LIMIT %s
            """,
            (max(1, int(channels)),),
        ).fetchall()
    finally:
        conn.close()

    total, matched, with_phash, with_oshash, quarantined = (int(value or 0) for value in totals)
    phash_last_hour, phash_last_day, matches_last_hour, matches_last_day, lookups_last_hour = (
        throughput or (0, 0, 0, 0, 0)
    )
    return {
        "available": True,
        "videos": {"total": total, "matched": matched, "unmatched": total - matched},
        "unmatched": {
            "with_phash": with_phash,
            "with_oshash": with_oshash,
            "quarantined": quarantined,
        },
        "matches": [
            {"source": str(source), "matched": int(count)} for source, count in matches
        ],
        "attempts": [
            {
                "source": str(source),
                "attempts": int(count),
                "found": int(found),
                "no_match": int(no_match),
                "errors": int(errors),
                "in_backoff": int(in_backoff),
                "hit_rate": _rate(int(found), int(no_match)),
            }
            for source, count, found, no_match, errors, in_backoff in attempts
        ],
        "throughput": {
            "phash_last_hour": int(phash_last_hour or 0),
            "phash_last_day": int(phash_last_day or 0),
            "matches_last_hour": int(matches_last_hour or 0),
            "matches_last_day": int(matches_last_day or 0),
            "lookups_last_hour": int(lookups_last_hour or 0),
        },
        "channels": [
            {
                "channel": str(channel),
                "unmatched": int(unmatched),
                "with_phash": int(with_phash),
                "with_caption": int(with_caption),
                "quarantined": int(quarantined_channel),
            }
            for channel, unmatched, with_phash, with_caption, quarantined_channel in channel_rows
        ],
    }
