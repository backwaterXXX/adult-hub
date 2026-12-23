"""Duplicate-job merge steps: keeper selection, loser merge and keeper metadata.

Moved verbatim from duplicate_job_worker.py. Shared state still comes from the
duplicate_jobs facade through ``_core``, so test patches on the facade keep applying.
"""

from __future__ import annotations

import logging

from common import cast_merge
from sync import duplicate_jobs as _core

logger = logging.getLogger(__name__)


def _epoch(value):
    if value is None:
        return 0.0
    return float(value.timestamp()) if hasattr(value, 'timestamp') else float(value)


def _iso_timestamp(value):
    if value is None:
        return None
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return _core.time.strftime('%Y-%m-%dT%H:%M:%SZ', _core.time.gmtime(float(value)))


def _parse_list_field(val):
    if not val:
        return []
    if isinstance(val, list):
        return val
    try:
        if isinstance(val, str) and val.startswith('['):
            parsed = _core.json.loads(val)
            return parsed if isinstance(parsed, list) else []
        return [x.strip() for x in str(val).split(',') if x.strip()]
    except Exception:
        logger.debug("Ignored exception in _parse_list_field", exc_info=True)
        return []


def _performer_priority(video):
    resolution = video.get('performer_resolution') or {}
    if isinstance(resolution, str):
        try:
            resolution = _core.json.loads(resolution)
        except (TypeError, ValueError):
            resolution = {}
    source = str(video.get('scene_match_source') or '').casefold()
    return (100 if any(token in source for token in ('oshash', 'phash', 'fingerprint'))
            else 70 if source else int((resolution or {}).get('priority') or 10))


class _KeeperMerge:
    """Keeper row and metadata candidates gathered while losers are merged into it."""

    def __init__(self, conn, keeper: str) -> None:
        self.k_row = conn.execute('SELECT * FROM videos WHERE id=%s', (keeper,)).fetchone()
        self.k_cols = _core.db.table_columns(conn, 'videos')
        self.k_vid = (_core.db.writable_row_dict(conn, 'videos', self.k_row, self.k_cols)
                       if self.k_row else {})
        self.override_row = conn.execute(
            'SELECT fields,updated_at FROM video_metadata_overrides WHERE video_id=%s',
            (keeper,),
        ).fetchone()
        self.override_fields = (_core.json.loads(self.override_row[0])
                                if self.override_row and isinstance(self.override_row[0], str)
                                else dict(self.override_row[0] or {}) if self.override_row else {})
        self.before = {
            'video': dict(self.k_vid),
            'overrides': self.override_fields,
            'override_updated_at': _epoch(self.override_row[1]) if self.override_row else None,
        }
        self.merged_cats = set(_parse_list_field(self.k_vid.get('categories')))
        self.merged_tags = set(_parse_list_field(self.k_vid.get('tags')))
        self.k_studio = (self.k_vid.get('studio') or '').strip()
        self.metadata_fields = ('title', 'plot', 'studio', 'date_released')
        self.metadata_candidates = {field: [] for field in self.metadata_fields}
        self.scene_match_taken = False
        self.list_override_candidates = {'performers': [], 'tags': []}
        self.performer_candidates = []
        # A hand-written cast list on the keeper, and whether the keeper owns it:
        # a duplicate's list may only be inherited when the keeper has none.
        self.performers_override = None
        self.performers_override_from_keeper = False
        self.merged_override_fields = None
        keeper_performers = _parse_list_field(self.k_vid.get('performers'))
        if keeper_performers:
            self.performer_candidates.append((_performer_priority(self.k_vid), len(keeper_performers),
                                              True, keeper_performers))
        self.override_time = _epoch(self.override_row[1]) if self.override_row else 0.0
        for field in self.list_override_candidates:
            if field in self.override_fields:
                self.list_override_candidates[field].append((self.override_time, True,
                                                             self.override_fields[field]))
        for field in self.metadata_fields:
            value = self.k_vid.get(field)
            if value not in (None, ''):
                self.metadata_candidates[field].append((10, 0.0, True, str(value)))


def _attach_keeper_source(conn, keeper: str, now) -> None:
    keeper_channel = keeper.split(':')[1] if ':' in keeper and len(keeper.split(':')) >= 2 else ''
    created_ts = _epoch(now)
    conn.execute('INSERT INTO video_sources\n                        (video_id, source_id, provider, provider_ref, source_url, channel_id, priority, is_active, created_at)\n                        VALUES (%s, %s, %s, %s, %s, %s, 1, 1, %s)\n                        ON CONFLICT (source_id) DO NOTHING', (keeper, keeper, 'telegram', keeper, f"https://t.me/c/{(keeper_channel[4:] if keeper_channel.startswith('-100') else keeper_channel.lstrip('-'))}" if keeper_channel else '', keeper_channel, created_ts))


def _collect_loser_candidates(merge: _KeeperMerge, l_vid: dict, loser_overrides: dict,
                              loser_override_time: float) -> None:
    source_priority = _performer_priority(l_vid)
    for field in merge.metadata_fields:
        value = l_vid.get(field)
        if value not in (None, ''):
            merge.metadata_candidates[field].append((source_priority, 0.0, False, str(value)))
    for field, value in loser_overrides.items():
        if field in merge.metadata_candidates:
            merge.metadata_candidates[field].append((1000, loser_override_time, False, str(value)))
        elif field in merge.list_override_candidates:
            merge.list_override_candidates[field].append((loser_override_time, False, value))
    loser_performers = _parse_list_field(l_vid.get('performers'))
    if loser_performers:
        merge.performer_candidates.append((_performer_priority(l_vid), len(loser_performers),
                                           False, loser_performers))
    for field, value in merge.override_fields.items():
        if field in merge.metadata_candidates:
            merge.metadata_candidates[field].append((1000, merge.override_time, True, str(value)))


def _copy_scene_match_and_thumbnail(k_vid: dict, l_vid: dict) -> bool:
    """Take over the donor's scene match as one group; report whether it happened.

    The stamp belongs to the match, not to the row: copying the identity fields
    without the date is what produced keepers with a scene match that no report
    can date. A donor without a stamp carries a NULL over; that is the match's
    real state, not something to fill with the current time.
    """
    taken = False
    if (not k_vid.get('scene_match_external_id') and l_vid.get('scene_match_external_id')):
        k_vid['scene_match_source'] = l_vid.get('scene_match_source')
        k_vid['scene_match_external_id'] = l_vid.get('scene_match_external_id')
        k_vid['scene_match_url'] = l_vid.get('scene_match_url')
        k_vid['scene_match_confidence'] = l_vid.get('scene_match_confidence')
        k_vid['scene_matched_at'] = l_vid.get('scene_matched_at')
        taken = True
    if not k_vid.get('thumbnail') and l_vid.get('thumbnail'):
        k_vid['thumbnail'] = l_vid.get('thumbnail')
    return taken


def _attach_loser_source(conn, keeper: str, loser: str, now) -> None:
    conn.execute(
        'UPDATE video_sources '
        'SET video_id=%s, '
        '    priority=CASE WHEN priority < 2 THEN 2 ELSE priority END '
        'WHERE video_id=%s',
        (keeper, loser),
    )
    l_channel = loser.split(':')[1] if ':' in loser and len(loser.split(':')) >= 2 else ''
    created_ts = _epoch(now)
    conn.execute(
        'INSERT INTO video_sources '
        '    (video_id, source_id, provider, provider_ref, source_url, channel_id, priority, is_active, created_at) '
        'VALUES (%s, %s, %s, %s, %s, %s, 2, 1, %s) '
        'ON CONFLICT (source_id) DO UPDATE SET '
        '    video_id=EXCLUDED.video_id, '
        '    priority=CASE WHEN video_sources.priority < 2 THEN 2 ELSE video_sources.priority END',
        (keeper, loser, 'telegram', loser,
         f"https://t.me/c/{(l_channel[4:] if l_channel.startswith('-100') else l_channel.lstrip('-'))}" if l_channel else '',
         l_channel, created_ts),
    )


def _merge_loser_sets(merge: _KeeperMerge, l_vid: dict) -> None:
    merge.merged_cats.update(_parse_list_field(l_vid.get('categories')))
    merge.merged_tags.update(_parse_list_field(l_vid.get('tags')))
    l_studio = (l_vid.get('studio') or '').strip()
    if l_studio and l_studio != merge.k_studio:
        merge.merged_tags.add(l_studio)
    if not merge.k_studio and l_studio:
        merge.k_studio = l_studio


def _pick_metadata_winners(merge: _KeeperMerge) -> None:
    merge.merged_override_fields = dict(merge.override_fields)
    for field, candidates in merge.metadata_candidates.items():
        if not candidates:
            continue
        candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        winner = candidates[0][3]
        if field in {'title', 'plot', 'studio', 'date_released'}:
            merge.k_vid[field] = winner
        if candidates[0][0] >= 1000:
            merge.merged_override_fields[field] = winner
    merge.k_studio = merge.k_vid.get('studio') or ''


def _retire_loser_rows(conn, keeper: str, loser: str, job_id, snapshot: dict, now, payload: dict) -> None:
    conn.execute('DELETE FROM video_categories WHERE video_id=%s', (loser,))
    conn.execute('DELETE FROM synced_files WHERE video_id=%s', (loser,))
    conn.execute('DELETE FROM videos WHERE id=%s', (loser,))
    repointed_aliases = conn.execute(
        "SELECT loser_id,keeper_id FROM video_duplicate_decisions "
        "WHERE keeper_id=%s AND state='active' AND loser_id<>%s",
        (loser, keeper),
    ).fetchall()
    snapshot['repointed_aliases'] = [
        {'loser_id': row[0], 'keeper_id': row[1]} for row in repointed_aliases
    ]
    # The loser may itself be the keeper of earlier merges; those alias decisions
    # would keep pointing at a retired video. Detail and stream alias resolution
    # follow a single hop, so repoint them to the surviving keeper now.
    conn.execute(
        "UPDATE video_duplicate_decisions SET keeper_id=%s "
        "WHERE keeper_id=%s AND state='active' AND loser_id<>%s",
        (keeper, loser, keeper),
    )
    evidence = str(payload.get('evidence') or '')
    conn.execute(
        "INSERT INTO video_duplicate_decisions (loser_id,keeper_id,operation_id,state,created_at,snapshot,rules_version,evidence) "
        "VALUES (%s,%s,%s,'active',%s,%s,%s,%s) "
        "ON CONFLICT (loser_id) DO UPDATE SET "
        "keeper_id=EXCLUDED.keeper_id, operation_id=EXCLUDED.operation_id, "
        "state=EXCLUDED.state, snapshot=EXCLUDED.snapshot, rules_version=EXCLUDED.rules_version, evidence=EXCLUDED.evidence",
        (loser, keeper, job_id, now, _core.json.dumps(snapshot, ensure_ascii=False), payload.get('rules_version'), evidence),
    )


def _check_source_inventory(conn, loser: str, snapshot: dict) -> list[dict]:
    vs_cols = _core.db.table_columns(conn, 'video_sources')
    source_rows = conn.execute(
        'SELECT * FROM video_sources WHERE video_id=%s ORDER BY priority, source_id',
        (loser,),
    ).fetchall()
    clean_sources = []
    for r in source_rows:
        d = dict(zip(vs_cols, r))
        if d.get('created_at') is not None:
            d['created_at'] = _iso_timestamp(d['created_at'])
        clean_sources.append(d)
    if 'sources' in snapshot and snapshot.get('sources') is not None:
        snap_sources = snapshot.get('sources') or []
        snap_by_id = {str(s.get('source_id')): s for s in snap_sources if s.get('source_id')}
        live_by_id = {str(s.get('source_id')): s for s in clean_sources if s.get('source_id')}
        if set(snap_by_id) != set(live_by_id):
            raise ValueError(
                f"Source inventory changed after snapshot for item '{loser}'; "
                "operation requires a new plan."
            )
        stable_fields = ('video_id', 'provider', 'provider_ref', 'source_url', 'channel_id', 'priority', 'is_active')
        for s_id, snap_s in snap_by_id.items():
            live_s = live_by_id[s_id]
            for field in stable_fields:
                snap_val = str(snap_s.get(field) or '') if field not in ('priority', 'is_active') else int(snap_s.get(field) or 0)
                live_val = str(live_s.get(field) or '') if field not in ('priority', 'is_active') else int(live_s.get(field) or 0)
                if snap_val != live_val:
                    raise ValueError(
                        f"Source inventory changed after snapshot for item '{loser}'; "
                        "operation requires a new plan."
                    )
    return clean_sources


def _merge_loser(conn, merge: _KeeperMerge, keeper: str, job_id, payload: dict, snapshot: dict, now) -> None:
    loser = snapshot['video']['id']
    l_vid = snapshot.get('video') or {}
    snapshot['keeper_before'] = merge.before
    if payload.get('automatic'):
        snapshot['automatic'] = True
        snapshot['duplicate_evidence'] = str(payload.get('evidence') or '')[:40]
    loser_override_row = conn.execute(
        'SELECT fields,updated_at,revision FROM video_metadata_overrides WHERE video_id=%s',
        (loser,),
    ).fetchone()
    loser_overrides = (_core.json.loads(loser_override_row[0])
                       if loser_override_row and isinstance(loser_override_row[0], str)
                       else dict(loser_override_row[0] or {}) if loser_override_row else {})
    if loser_override_row:
        snapshot['metadata_overrides'] = {
            'fields': loser_overrides,
            'updated_at': _iso_timestamp(loser_override_row[1]),
            'revision': int(loser_override_row[2]),
        }
    loser_override_time = _epoch(loser_override_row[1]) if loser_override_row else 0.0
    _collect_loser_candidates(merge, l_vid, loser_overrides, loser_override_time)
    if _copy_scene_match_and_thumbnail(merge.k_vid, l_vid):
        merge.scene_match_taken = True
    if conn.execute('SELECT 1 FROM videos WHERE id=%s', (loser,)).fetchone():
        clean_sources = _check_source_inventory(conn, loser, snapshot)
        if 'sources' not in snapshot:
            snapshot['sources'] = clean_sources
    _attach_loser_source(conn, keeper, loser, now)
    _merge_loser_sets(merge, l_vid)
    _pick_metadata_winners(merge)
    _retire_loser_rows(conn, keeper, loser, job_id, snapshot, now, payload)


def _apply_list_override_winners(merge: _KeeperMerge) -> None:
    """Carry hand-written list overrides over, keeping a person's cast intact.

    A tag or category list is a set a person added to, so the newest override wins
    outright. The cast is different: it is the list a person reads on the film, and
    letting a duplicate's override replace the surviving film's own hand-written
    list is exactly a silent loss of a decision. The keeper's own list therefore
    always wins, and a duplicate's list is only inherited when the keeper has none.
    """
    for field, candidates in merge.list_override_candidates.items():
        if not candidates:
            continue
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        winner = candidates[0]
        if field == 'performers':
            keeper_owned = [item for item in candidates if item[1]]
            merge.performers_override_from_keeper = bool(keeper_owned)
            if keeper_owned:
                winner = max(keeper_owned, key=lambda item: item[0])
            else:
                merge.merged_override_fields[field] = winner[2]
            merge.performers_override = _parse_list_field(winner[2])
            continue
        merge.merged_tags = set(_parse_list_field(winner[2]))
        merge.merged_override_fields[field] = winner[2]


def _resolve_merged_cast(conn, merge: _KeeperMerge, keeper: str) -> dict:
    """Decide what the merged cast may be: additive, never a replacement.

    The strongest source used to replace the whole list, which lost names on the
    surviving film. The merge now keeps every name the keeper had, appends what
    only the duplicates carried, and reports a disagreement instead of choosing a
    winner - see ``common/cast_merge.py``.
    """
    resolved = cast_merge.resolve_cast(
        keeper_cast=merge.k_vid.get('performers'),
        loser_casts=[values for priority, _length, is_keeper, values
                     in sorted(merge.performer_candidates, key=lambda item: item[0], reverse=True)
                     if not is_keeper],
        override_cast=merge.performers_override,
        rejected=cast_merge.rejected_names(conn, keeper),
    )
    return resolved


def _file_cast_exception(conn, keeper: str, snapshots, resolved: dict) -> None:
    """At most one exception per merge, filed in the shared proposal queue."""
    if not resolved.get('disagreement'):
        return
    loser_ids = [str((snapshot.get('video') or {}).get('id') or '') for snapshot in snapshots or []]
    cast_merge.file_exception(
        conn, keeper, loser_ids=[item for item in loser_ids if item], outcome=resolved,
        sources={'sources': [{'video_id': item} for item in loser_ids if item]})


def _finalize_keeper_row(conn, merge: _KeeperMerge, keeper: str, job_id, snapshots) -> None:
    k_vid = merge.k_vid
    merge.merged_tags.update(_parse_list_field(k_vid.get('tags')))
    merge.merged_cats.update(_parse_list_field(k_vid.get('categories')))
    _apply_list_override_winners(merge)
    resolved = _resolve_merged_cast(conn, merge, keeper)
    cast = resolved['cast']
    assignments = ('title=%s,plot=%s,studio=%s,date_released=%s,thumbnail=%s,performers=%s,'
                   'categories=%s,tags=%s,scene_match_source=%s,scene_match_external_id=%s,'
                   'scene_match_url=%s,scene_match_confidence=%s')
    params = [k_vid.get('title'), k_vid.get('plot'), k_vid.get('studio'),
              k_vid.get('date_released'), k_vid.get('thumbnail'),
              _core.json.dumps(cast, ensure_ascii=False),
              _core.json.dumps(sorted(merge.merged_cats), ensure_ascii=False),
              _core.json.dumps(sorted(merge.merged_tags), ensure_ascii=False),
              k_vid.get('scene_match_source'), k_vid.get('scene_match_external_id'),
              k_vid.get('scene_match_url'), k_vid.get('scene_match_confidence')]
    if merge.scene_match_taken:
        # Only a taken-over match moves the stamp; without one the keeper's own
        # date must stay byte-identical, not be rewritten from the seconds-rounded
        # value the snapshot read carries.
        assignments += ',scene_matched_at=%s'
        params.append(k_vid.get('scene_matched_at'))
    conn.execute(f'UPDATE videos SET {assignments} WHERE id=%s', (*params, keeper))
    if merge.merged_override_fields:
        conn.execute('INSERT INTO video_metadata_overrides (video_id,fields,revision,updated_at) VALUES (%s,%s,1,CURRENT_TIMESTAMP) ON CONFLICT (video_id) DO UPDATE SET fields=EXCLUDED.fields,revision=video_metadata_overrides.revision+1,updated_at=CURRENT_TIMESTAMP',
                     (keeper, _core.json.dumps(merge.merged_override_fields, ensure_ascii=False)))
    keeper_after_row = conn.execute('SELECT * FROM videos WHERE id=%s', (keeper,)).fetchone()
    keeper_after = (_core.db.writable_row_dict(conn, 'videos', keeper_after_row, merge.k_cols)
                    if keeper_after_row else {})
    after_override = conn.execute(
        'SELECT fields FROM video_metadata_overrides WHERE video_id=%s', (keeper,),
    ).fetchone()
    keeper_after_overrides = (after_override[0] if after_override else {})
    if isinstance(keeper_after_overrides, str):
        keeper_after_overrides = _core.json.loads(keeper_after_overrides)
    conn.execute(
        "UPDATE video_duplicate_decisions SET snapshot=(jsonb_set(snapshot::jsonb,'{keeper_after}',%s::jsonb,TRUE)::text) "
        "WHERE operation_id=%s AND state='active'",
        (_core.json.dumps({'video': keeper_after, 'overrides': keeper_after_overrides}, ensure_ascii=False), job_id),
    )
    for snapshot in snapshots:
        snapshot['keeper_after'] = {'video': keeper_after, 'overrides': keeper_after_overrides}
    # One exception at most: the merge kept the cast, and a person decides whether
    # the duplicate's names belong on the surviving film.
    _file_cast_exception(conn, keeper, snapshots, resolved)
    for cat in merge.merged_cats:
        conn.execute('INSERT INTO video_categories (video_id, category) VALUES (%s, %s) ON CONFLICT DO NOTHING', (keeper, cat))


def _merge_keeper_metadata(conn, keeper, job_id, payload, snapshots, media_dir, services, now) -> None:
    """Attach losers as sources of the keeper, merge their metadata into it, and record decisions."""
    _attach_keeper_source(conn, keeper, now)
    merge = _KeeperMerge(conn, keeper)
    for snapshot in snapshots:
        _merge_loser(conn, merge, keeper, job_id, payload, snapshot, now)
    if merge.k_row:
        _finalize_keeper_row(conn, merge, keeper, job_id, snapshots)
