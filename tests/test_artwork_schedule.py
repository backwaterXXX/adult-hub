"""Bounded selection for the daily artwork generation schedule."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from pg_helper import PgTestCase

from common.artwork_parking import ARTWORK_POOR_EXPOSURE_LIMIT
from common.image_utils import compute_dhash
from sync import artwork_schedule
from sync.artwork_schedule import (
    ARTWORK_FRAME_FAILURE_LIMIT,
    ARTWORK_GENERATION_OFFSET_SECONDS,
    MAX_ARTWORK_GENERATION_ITEMS,
    artwork_generation_offset,
    artwork_needs_generation,
    build_artwork_generation_jobs,
    resolve_stale_artwork_findings,
)


class FakeConnection:
    def __init__(self, rows, tables=("videos", "synced_files")):
        self.rows = rows
        self.tables = tables
        self.sql = ""
        self._last_sql = ""

    def execute(self, sql, _params=None):
        self.sql = sql
        self._last_sql = sql
        return self

    def fetchall(self):
        if "pg_catalog.pg_tables" in self._last_sql:
            return [(name,) for name in self.tables]
        return self.rows


class ArtworkScheduleTests(unittest.TestCase):
    def test_missing_black_and_known_studio_images_are_selected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            rows = []
            for video_id, name in (("telegram:1", "missing"), ("telegram:2", "black"),
                                   ("telegram:3", "studio"), ("telegram:4", "valid")):
                rows.append((video_id, 600, f"{name}.jpg"))

            Image.new("RGB", (320, 180), (0, 0, 0)).save(media / "black.jpg")
            studio_path = media / "studio.jpg"
            Image.new("RGB", (320, 180), (40, 100, 180)).save(studio_path)
            studio_hash = int(compute_dhash(studio_path), 16)
            valid = Image.new("RGB", (320, 180))
            for x in range(320):
                for y in range(180):
                    value = 255 - x // 4
                    valid.putpixel((x, y), (value, value, value))
            valid.save(media / "valid.jpg")

            jobs = build_artwork_generation_jobs(
                FakeConnection(rows), media, bumper_hashes={studio_hash},
            )

        self.assertEqual([payload["video_id"] for _action, payload in jobs],
                         ["telegram:1", "telegram:2", "telegram:3"])
        self.assertTrue(all(action == "artwork_generate" for action, _payload in jobs))
        self.assertTrue(all(payload["only_if_artwork_invalid"] for _action, payload in jobs))

    def test_the_frame_offset_skips_a_branded_intro(self):
        """A fixed offset landed on the channel card, so the frame comes from deeper."""
        self.assertEqual(artwork_generation_offset(0), ARTWORK_GENERATION_OFFSET_SECONDS)
        self.assertEqual(artwork_generation_offset(None), ARTWORK_GENERATION_OFFSET_SECONDS)
        self.assertEqual(artwork_generation_offset(120), ARTWORK_GENERATION_OFFSET_SECONDS)
        self.assertEqual(artwork_generation_offset(1503), 450)

    def test_jobs_ask_for_a_frame_from_inside_the_film(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)

            jobs = build_artwork_generation_jobs(
                FakeConnection([("telegram:1", 1500, "missing.jpg")]), media,
                limit=5, bumper_hashes=set(),
            )

        self.assertEqual(jobs[0][1]["offset_seconds"], 450)

    def test_limit_is_hard_capped_at_the_batch_size(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            rows = []
            for index in range(MAX_ARTWORK_GENERATION_ITEMS + 7):
                name = f"item-{index}"
                rows.append((f"telegram:{index}", 600, f"{name}.jpg"))
            jobs = build_artwork_generation_jobs(FakeConnection(rows), media, limit=1000,
                                                  bumper_hashes=set())

        self.assertEqual(len(jobs), MAX_ARTWORK_GENERATION_ITEMS)

    def test_artwork_detector_does_not_classify_a_symlink_as_replaceable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            target = media / "valid.jpg"
            Image.new("RGB", (320, 180), (120, 80, 35)).save(target)
            link = media / "linked.jpg"
            link.symlink_to(target)
            self.assertFalse(artwork_needs_generation(link, bumper_hashes=set()))

    def test_a_telegram_preview_too_small_for_a_card_is_regenerated(self):
        """A 90x50 message preview is the only thumb some uploads carry."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            preview = media / "preview.jpg"
            Image.new("RGB", (90, 50), (120, 80, 35)).save(preview)

            self.assertTrue(artwork_needs_generation(preview, bumper_hashes=set()))

    def test_a_portrait_poster_keeps_its_short_edge(self):
        """Portrait artwork is drawn from its long edge, so 180x320 stays usable."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            portrait = media / "portrait.jpg"
            Image.new("RGB", (180, 320), (120, 80, 35)).save(portrait)

            self.assertFalse(artwork_needs_generation(portrait, bumper_hashes=set()))

    def test_the_batch_replaces_a_preview_below_the_card_size(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            Image.new("RGB", (90, 50), (120, 80, 35)).save(media / "preview.jpg")
            conn = FakeConnection([("telegram:preview", 600, "preview.jpg")])

            jobs = build_artwork_generation_jobs(conn, media, bumper_hashes=set())

        self.assertEqual([payload["video_id"] for _action, payload in jobs], ["telegram:preview"])


    def test_dead_and_unplayable_videos_are_skipped(self):
        """Denylisted and unplayable videos must not consume a generation slot."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = FakeConnection(
                [("telegram:1", 600, "missing.jpg")],
                tables=("videos", "synced_files", "dead_streams"),
            )

            jobs = build_artwork_generation_jobs(conn, media, limit=5, bumper_hashes=set())

        self.assertIn("COALESCE(v.playable, 1) != 0", conn.sql)
        self.assertIn("NOT EXISTS (SELECT 1 FROM dead_streams", conn.sql)
        self.assertEqual(len(jobs), 1)

    def test_dead_stream_filter_is_optional_for_older_schemas(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = FakeConnection([("telegram:1", 600, "missing.jpg")], tables=("videos",))

            build_artwork_generation_jobs(conn, media, limit=5, bumper_hashes=set())

        self.assertIn("COALESCE(v.playable, 1) != 0", conn.sql)
        self.assertNotIn("dead_streams", conn.sql)

    def test_repeated_frame_failures_are_excluded_from_the_batch(self):
        """A stream ffmpeg cannot decode must not be re-queued forever."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = FakeConnection(
                [("telegram:1", 600, "missing.jpg")],
                tables=("videos", "synced_files", "video_duplicate_jobs"),
            )

            build_artwork_generation_jobs(conn, media, limit=5, bumper_hashes=set())

        self.assertIn("artwork_frame_extraction_failed", conn.sql)
        self.assertIn(f"HAVING COUNT(*) >= {ARTWORK_FRAME_FAILURE_LIMIT}", conn.sql)

    def test_frame_failure_filter_is_optional_for_older_schemas(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = FakeConnection([("telegram:1", 600, "missing.jpg")], tables=("videos",))

            build_artwork_generation_jobs(conn, media, limit=5, bumper_hashes=set())

        self.assertNotIn("artwork_frame_extraction_failed", conn.sql)

    def test_a_poorly_exposed_frame_is_regenerated(self):
        """A night-scene frame above the black thresholds still makes a card nobody can recognize."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            night = media / "night.jpg"
            Image.new("RGB", (320, 180), (36, 34, 32)).save(night)

            self.assertTrue(artwork_needs_generation(night, bumper_hashes=set()))

    def test_a_washed_out_frame_is_regenerated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            washed = media / "washed.jpg"
            Image.new("RGB", (320, 180), (252, 252, 252)).save(washed)

            self.assertTrue(artwork_needs_generation(washed, bumper_hashes=set()))

    def test_a_dim_but_legible_frame_is_kept(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            dim = media / "dim.jpg"
            Image.new("RGB", (320, 180), (60, 58, 55)).save(dim)

            self.assertFalse(artwork_needs_generation(dim, bumper_hashes=set()))

    def test_dark_films_stop_re_queuing_after_two_marked_passes(self):
        """A film whose every frame is too dark must not burn batch slots forever."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = FakeConnection(
                [("telegram:1", 600, "missing.jpg")],
                tables=("videos", "synced_files", "video_duplicate_jobs"),
            )

            build_artwork_generation_jobs(conn, media, limit=5, bumper_hashes=set())

        self.assertIn("artwork_poor_exposure_kept", conn.sql)
        self.assertIn(f"HAVING COUNT(*) >= {ARTWORK_POOR_EXPOSURE_LIMIT}", conn.sql)

class ArtworkBatchWiringTests(unittest.TestCase):
    """Repeated posters are refreshed into the bumper cache before the batch runs."""

    def _queue(self, refresh):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = mock.Mock()
            with mock.patch("common.db.connect", return_value=conn), \
                    mock.patch("common.job_queue.enqueue_jobs_batch", return_value=["job-1"]), \
                    mock.patch("sync.artwork_repeats.refresh_repeated_artwork",
                               side_effect=refresh) as refresh_mock, \
                    mock.patch.object(artwork_schedule, "build_artwork_generation_jobs",
                                      return_value=[("artwork_generate", {})]) as build, \
                    mock.patch.object(artwork_schedule, "resolve_stale_artwork_findings",
                                      return_value=2), \
                    mock.patch.object(artwork_schedule, "_default_bumper_hashes",
                                      return_value={7}):
                result = artwork_schedule.queue_artwork_generation_batch("db", media, limit=5)
        return result, refresh_mock, build, conn

    def test_the_batch_uses_the_refreshed_bumper_hashes(self):
        result, refresh, build, conn = self._queue(
            lambda _media: {"hashes": 12, "clusters": 3, "known": 40},
        )

        refresh.assert_called_once()
        self.assertEqual(build.call_args.kwargs["bumper_hashes"], {7})
        self.assertEqual(result["candidates"], 1)
        self.assertEqual(result["artwork_findings_resolved"], 2)
        self.assertEqual(result["repeated_artwork_hashes"], 12)
        self.assertEqual(result["repeated_artwork_clusters"], 3)
        conn.close.assert_called_once()

    def test_a_failing_scan_does_not_block_the_batch(self):
        result, refresh, build, _conn = self._queue(RuntimeError("unreadable volume"))

        refresh.assert_called_once()
        self.assertTrue(build.called)
        self.assertEqual(result["repeated_artwork_hashes"], 0)


class ArtworkScheduleDatabaseTests(PgTestCase):
    """Selection against a real schema, where the failure history lives."""

    def _seed(self, media: Path, video_id: str, failures: int,
              failure_code: str = "artwork_frame_extraction_failed") -> None:
        name = video_id.replace(":", "-")
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, title, duration, playable) VALUES (%s, %s, 600, 1)",
                (video_id, video_id),
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id) VALUES (%s, %s)",
                (f"{name}.jpg", video_id),
            )
            for index in range(failures):
                payload = json.dumps({"video_id": video_id, "offset_seconds": 60})
                result = json.dumps({"error": "boom", "failure_code": failure_code})
                self.conn.execute(
                    "INSERT INTO video_duplicate_jobs "
                    "(id, action, state, payload, result, created_at, updated_at) "
                    "VALUES (%s, 'artwork_generate', 'failed', %s, %s, now(), now())",
                    (f"job-{name}-{failure_code}-{index}", payload, result),
                )

    def test_video_with_the_full_failure_budget_is_parked(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            self._seed(media, "telegram:parked", ARTWORK_FRAME_FAILURE_LIMIT)

            jobs = build_artwork_generation_jobs(self.conn, media, limit=5, bumper_hashes=set())

        self.assertEqual(jobs, [])

    def test_one_failure_below_the_budget_keeps_the_video(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            self._seed(media, "telegram:trying", ARTWORK_FRAME_FAILURE_LIMIT - 1)

            jobs = build_artwork_generation_jobs(self.conn, media, limit=5, bumper_hashes=set())

        self.assertEqual([payload["video_id"] for _action, payload in jobs], ["telegram:trying"])

    def test_transient_failures_never_park_a_video(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            self._seed(media, "telegram:transient", ARTWORK_FRAME_FAILURE_LIMIT + 2,
                       failure_code="artwork_stream_unavailable")

            jobs = build_artwork_generation_jobs(self.conn, media, limit=5, bumper_hashes=set())

        self.assertEqual([payload["video_id"] for _action, payload in jobs], ["telegram:transient"])


class _OrderedConnection(FakeConnection):
    """Fake connection that honours the two selection passes."""

    def __init__(self, oldest_rows, newest_rows, tables=("videos", "synced_files")):
        super().__init__(newest_rows, tables=tables)
        self.oldest_rows = oldest_rows

    def fetchall(self):
        if "pg_catalog.pg_tables" in self._last_sql:
            return [(name,) for name in self.tables]
        if "first_seen ASC" in self._last_sql:
            return self.oldest_rows
        return self.rows


class BacklogShareTest(unittest.TestCase):
    """The legacy gap cohort must not be starved by newest-first selection."""

    def test_half_of_the_batch_is_reserved_for_the_oldest_gaps(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            oldest = []
            newest = []
            for index in range(6):
                oldest.append((f"telegram:old-{index}", 600, f"old-{index}.jpg"))
                newest.append((f"telegram:new-{index}", 600, f"new-{index}.jpg"))
            conn = _OrderedConnection(oldest, newest)

            jobs = build_artwork_generation_jobs(conn, media, limit=6, bumper_hashes=set())

        ids = [payload["video_id"] for _action, payload in jobs]
        self.assertEqual(len(ids), 6)
        self.assertEqual(ids[:3], ["telegram:old-0", "telegram:old-1", "telegram:old-2"])
        self.assertEqual(ids[3:], ["telegram:new-0", "telegram:new-1", "telegram:new-2"])

    def test_overlapping_scans_do_not_queue_a_video_twice(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            rows = []
            for index in range(4):
                rows.append((f"telegram:item-{index}", 600, f"item-{index}.jpg"))
            conn = _OrderedConnection(rows, rows)

            jobs = build_artwork_generation_jobs(conn, media, limit=4, bumper_hashes=set())

        ids = [payload["video_id"] for _action, payload in jobs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 4)

    def test_recent_pass_fills_the_batch_when_the_backlog_is_clean(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            Image.new("RGB", (320, 180), (120, 80, 35)).save(media / "old-done.jpg")
            newest = []
            for index in range(3):
                newest.append((f"telegram:new-{index}", 600, f"new-{index}.jpg"))
            conn = _OrderedConnection([("telegram:old-done", 600, "old-done.jpg")], newest)

            jobs = build_artwork_generation_jobs(conn, media, limit=3, bumper_hashes=set())

        ids = [payload["video_id"] for _action, payload in jobs]
        self.assertEqual(ids, ["telegram:new-0", "telegram:new-1", "telegram:new-2"])


class _AuditConnection:
    """Minimal connection double: records statements and serves the finding rows."""

    def __init__(self, rows):
        self.rows = rows
        self.statements: list[tuple[str, object]] = []
        self._last = ""

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        self._last = sql
        return self

    def fetchall(self):
        return self.rows if "FROM admin_audit_items" in self._last else []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def resolved_ids(self):
        updates = [params for sql, params in self.statements
                   if "UPDATE admin_audit_items" in sql]
        return updates[0][0] if updates else []


class ResolveStaleArtworkFindingsTest(unittest.TestCase):
    """The audit snapshot has to follow the library, not the audit history."""

    def _seed(self, media: Path, name: str, *, artwork: bool) -> None:
        if artwork:
            Image.new("RGB", (320, 180), (120, 80, 35)).save(media / f"{name}.jpg")

    def test_findings_with_artwork_are_resolved(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            self._seed(media, "fixed", artwork=True)
            conn = _AuditConnection([("telegram:fixed", "fixed.jpg")])

            resolved = resolve_stale_artwork_findings(conn, media, bumper_hashes=set())

        self.assertEqual(resolved, 1)
        self.assertEqual(conn.resolved_ids(), ["telegram:fixed"])

    def test_findings_without_artwork_stay_open(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            self._seed(media, "still-missing", artwork=False)
            conn = _AuditConnection([("telegram:still-missing", "still-missing.jpg")])

            resolved = resolve_stale_artwork_findings(conn, media, bumper_hashes=set())

        self.assertEqual(resolved, 0)
        self.assertEqual(conn.resolved_ids(), [])

    def test_black_artwork_is_not_treated_as_fixed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            Image.new("RGB", (80, 80), (0, 0, 0)).save(media / "black.jpg")
            conn = _AuditConnection([("telegram:black", "black.jpg")])

            resolved = resolve_stale_artwork_findings(conn, media, bumper_hashes=set())

        self.assertEqual(resolved, 0)
        self.assertEqual(conn.resolved_ids(), [])

    def test_missing_artwork_keeps_its_finding_open(self):
        """A stale missing-artwork finding stays open until a usable poster exists."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            conn = _AuditConnection([("telegram:gone", "gone.jpg")])

            resolved = resolve_stale_artwork_findings(conn, media, bumper_hashes=set())

        self.assertEqual(resolved, 0)
        self.assertEqual(conn.resolved_ids(), [])

    def test_only_usable_rows_are_sent_to_the_update(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            self._seed(media, "ok", artwork=True)
            self._seed(media, "empty", artwork=False)
            conn = _AuditConnection([
                ("telegram:ok", "ok.jpg"),
                ("telegram:empty", "empty.jpg"),
                ("telegram:gone", "gone.jpg"),
            ])

            resolved = resolve_stale_artwork_findings(conn, media, bumper_hashes=set())

        self.assertEqual(resolved, 1)
        self.assertEqual(conn.resolved_ids(), ["telegram:ok"])


if __name__ == "__main__":
    unittest.main()
