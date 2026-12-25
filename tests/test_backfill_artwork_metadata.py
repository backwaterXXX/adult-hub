"""Tests for tools/backfill_artwork_metadata.py (synthetic images only).

Two layers, mirroring the tool's own separation:
- gate and classification tests run without any database on synthetic files;
- the scan/apply contract tests run on the dedicated isolated PostgreSQL test
  database (``TEST_DATABASE_URL``) and assert that dry runs never write, that
  apply only fills missing measurements of ``unknown`` rows, and that every
  plan/apply divergence (file swap, owner change, state change, database
  error) is a reported conflict instead of an overwrite.

The 8B contract check confirms that an ``unknown`` row with a correct SHA-256
and resolution is still rejected by the SHADOW triage tool: measurement
backfill never extends ML qualification.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pg_helper import PgTestCase

import tools.backfill_artwork_metadata as backfill
import tools.preview_artwork_face_quality as preview
from tools.backfill_artwork_metadata import (
    MeasurementLimits,
    build_plan,
    classify_row,
    measure_artwork_file,
    run_apply,
    run_scan,
)

DEFAULT_LIMITS = MeasurementLimits(max_file_bytes=8 * 1024 * 1024,
                                   max_pixels=20_000_000, max_side=8192)
NO_KNOWN_BUMPERS = set()


def _jpeg_bytes(width: int = 320, height: int = 180, seed: int = 0) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), ((seed * 37) % 256, 40, 200))
    image.putpixel((0, 0), (255, (seed * 13) % 256, (seed * 7) % 256))
    image.putpixel((width - 1, height - 1), ((seed + 90) % 256, 255, (seed + 30) % 256))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _MediaDirMixin:
    def _make_media_dir(self) -> Path:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        media_dir = Path(temp.name) / "media"
        media_dir.mkdir()
        return media_dir

    def _write(self, media_dir: Path, relative: str, data: bytes) -> Path:
        target = media_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target


class MeasurementGateTests(_MediaDirMixin, unittest.TestCase):
    """File-level rejection gates, no database involved."""

    def setUp(self):
        self.media_dir = self._make_media_dir()

    def _measure(self, stored: str, data: bytes, **limits):
        return measure_artwork_file(stored, self.media_dir, limits=limits or DEFAULT_LIMITS,
                                    bumper_hashes=NO_KNOWN_BUMPERS)

    def test_valid_image_is_measured_from_the_final_bytes(self):
        data = _jpeg_bytes(640, 360, seed=7)
        self._write(self.media_dir, "poster.jpg", data)
        reason, measurement = self._measure("poster.jpg", data)
        self.assertIsNone(reason)
        self.assertEqual(measurement["sha256"], _sha(data))
        self.assertEqual((measurement["width"], measurement["height"]), (640, 360))

    def test_corrupt_image_is_rejected(self):
        self._write(self.media_dir, "broken.jpg", b"this is not a JPEG at all")
        reason, measurement = self._measure("broken.jpg", b"")
        self.assertEqual(reason, "corrupt_image")
        self.assertIsNone(measurement)

    def test_missing_file_is_rejected(self):
        reason, _ = self._measure("absent.jpg", b"")
        self.assertEqual(reason, "file_missing")

    def test_directory_is_a_special_file(self):
        (self.media_dir / "dir.jpg").mkdir()
        reason, _ = self._measure("dir.jpg", b"")
        self.assertEqual(reason, "special_file")

    def test_fifo_is_a_special_file_and_never_opened(self):
        os.mkfifo(self.media_dir / "pipe.jpg")
        reason, _ = self._measure("pipe.jpg", b"")
        self.assertEqual(reason, "special_file")

    def test_symlink_is_unsafe(self):
        outside = Path(tempfile.mkdtemp()) / "outside.jpg"
        outside.write_bytes(_jpeg_bytes())
        os.symlink(outside, self.media_dir / "link.jpg")
        reason, _ = self._measure("link.jpg", b"")
        self.assertEqual(reason, "unsafe_path")

    def test_escape_path_is_unsafe(self):
        reason, _ = self._measure("../../outside.jpg", b"")
        self.assertEqual(reason, "unsafe_path")

    def test_size_limit_is_enforced(self):
        self._write(self.media_dir, "big.jpg", _jpeg_bytes())
        limits = MeasurementLimits(max_file_bytes=10, max_pixels=20_000_000, max_side=8192)
        reason, _ = measure_artwork_file("big.jpg", self.media_dir, limits=limits,
                                         bumper_hashes=NO_KNOWN_BUMPERS)
        self.assertEqual(reason, "file_too_large")

    def test_side_and_pixel_limits_are_enforced(self):
        self._write(self.media_dir, "wide.jpg", _jpeg_bytes(1280, 720, seed=3))
        side_limits = MeasurementLimits(max_file_bytes=8 * 1024 * 1024,
                                        max_pixels=20_000_000, max_side=640)
        reason, _ = measure_artwork_file("wide.jpg", self.media_dir, limits=side_limits,
                                         bumper_hashes=NO_KNOWN_BUMPERS)
        self.assertEqual(reason, "side_too_large")
        pixel_limits = MeasurementLimits(max_file_bytes=8 * 1024 * 1024,
                                         max_pixels=1000, max_side=8192)
        reason, _ = measure_artwork_file("wide.jpg", self.media_dir, limits=pixel_limits,
                                         bumper_hashes=NO_KNOWN_BUMPERS)
        self.assertEqual(reason, "pixel_limit_exceeded")

    def test_placeholder_poster_is_rejected(self):
        from common.artwork_placeholder import write_placeholder_artwork

        dest = self._write(self.media_dir, "placeholder.jpg", b"")
        self.assertTrue(write_placeholder_artwork(dest, title="AB Test"))
        reason, _ = self._measure("placeholder.jpg", b"")
        self.assertEqual(reason, "placeholder_image")

    def test_black_frame_is_rejected(self):
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (64, 48), (0, 0, 0)).save(buffer, "JPEG", quality=92)
        data = buffer.getvalue()
        self._write(self.media_dir, "black.jpg", data)
        reason, _ = self._measure("black.jpg", data)
        self.assertEqual(reason, "black_image")

    def test_known_bumper_is_rejected(self):
        from common.image_utils import compute_content_dhash, load_bumper_hashes

        data = _jpeg_bytes(seed=11)
        self._write(self.media_dir, "bumper.jpg", data)
        cache = Path(tempfile.mkdtemp()) / "bumper_dhashes.json"
        cache.write_text(json.dumps([compute_content_dhash(data)]), encoding="utf-8")
        hashes = load_bumper_hashes(cache)
        self.assertTrue(hashes)
        reason, _ = measure_artwork_file("bumper.jpg", self.media_dir,
                                         limits=DEFAULT_LIMITS, bumper_hashes=hashes)
        self.assertEqual(reason, "known_bumper")

    def test_missing_bumper_cache_fails_closed(self):
        data = _jpeg_bytes(seed=12)
        self._write(self.media_dir, "unknown_bumper.jpg", data)
        reason, _ = measure_artwork_file("unknown_bumper.jpg", self.media_dir,
                                         limits=DEFAULT_LIMITS, bumper_hashes=None)
        self.assertEqual(reason, "bumper_cache_unavailable")

    def test_empty_bumper_cache_does_not_reject(self):
        data = _jpeg_bytes(seed=13)
        self._write(self.media_dir, "clean.jpg", data)
        reason, measurement = measure_artwork_file("clean.jpg", self.media_dir,
                                                   limits=DEFAULT_LIMITS,
                                                   bumper_hashes=set())
        self.assertIsNone(reason)
        self.assertEqual(measurement["sha256"], _sha(data))


class ClassificationTests(_MediaDirMixin, unittest.TestCase):
    """Row verdicts for the historical unknown population, no database."""

    def setUp(self):
        self.media_dir = self._make_media_dir()

    def _classify(self, row: tuple) -> dict:
        return classify_row(row, media_dir=self.media_dir, limits=DEFAULT_LIMITS,
                            bumper_hashes=NO_KNOWN_BUMPERS)

    def test_unknown_without_measurements_is_a_plan_candidate(self):
        data = _jpeg_bytes(seed=21)
        self._write(self.media_dir, "a.jpg", data)
        outcome = self._classify(("a.jpg", "telegram:21:1", "unknown", None, None, None))
        self.assertEqual(outcome["verdict"], "plan")
        self.assertEqual(outcome["measured"]["sha256"], _sha(data))

    def test_partial_measurements_go_to_review_without_reading(self):
        outcome = self._classify(("absent.jpg", "telegram:22:1", "unknown",
                                  "a" * 64, None, None))
        self.assertEqual(outcome["verdict"], "review")
        self.assertEqual(outcome["reason"], "partial_measurements")

    def test_existing_measurements_matching_the_bytes_are_left_alone(self):
        data = _jpeg_bytes(seed=23)
        self._write(self.media_dir, "c.jpg", data)
        outcome = self._classify(("c.jpg", "telegram:23:1", "unknown",
                                  _sha(data), 320, 180))
        self.assertEqual(outcome["verdict"], "skip")
        self.assertEqual(outcome["reason"], "measurements_consistent")
        self.assertEqual((outcome["width"], outcome["height"]), (320, 180))

    def test_eligibility_bands_use_the_longer_side_at_the_pilot_floor(self):
        band = backfill._eligibility_band
        self.assertEqual(band(180, 320), "lt_480")
        self.assertEqual(band(479, 300), "lt_480")
        self.assertEqual(band(480, 270), "480_959")
        self.assertEqual(band(640, 360), "480_959")
        self.assertEqual(band(959, 200), "480_959")
        self.assertEqual(band(960, 540), "ge_960")

    def test_existing_measurements_conflicting_with_the_bytes_go_to_review(self):
        self._write(self.media_dir, "d.jpg", _jpeg_bytes(seed=24))
        outcome = self._classify(("d.jpg", "telegram:24:1", "unknown",
                                  "b" * 64, 640, 360))
        self.assertEqual(outcome["verdict"], "review")
        self.assertEqual(outcome["reason"], "measurements_conflict")

    def test_unverifiable_existing_measurements_go_to_review(self):
        self._write(self.media_dir, "e.jpg", b"corrupt bytes")
        outcome = self._classify(("e.jpg", "telegram:25:1", "unknown",
                                  "b" * 64, 640, 360))
        self.assertEqual(outcome["verdict"], "review")
        self.assertEqual(outcome["reason"], "existing_unverifiable")

    def test_labeled_source_is_never_a_candidate(self):
        data = _jpeg_bytes(seed=26)
        self._write(self.media_dir, "f.jpg", data)
        outcome = self._classify(("f.jpg", "telegram:26:1", "telegram_preview",
                                  _sha(data), 320, 180))
        self.assertEqual(outcome["verdict"], "skip")
        self.assertEqual(outcome["reason"], "labeled_source")

    def test_labeled_source_without_measurements_goes_to_review(self):
        outcome = self._classify(("absent.jpg", "telegram:27:1", "generated_frame",
                                  None, None, None))
        self.assertEqual(outcome["verdict"], "review")
        self.assertEqual(outcome["reason"], "labeled_without_measurements")

    def test_labeled_row_is_never_measured_even_if_values_disagree(self):
        # A5 behaviour lock: labeled rows short-circuit before any file read,
        # so stored values that disagree with the bytes are NOT reviewed.
        data = _jpeg_bytes(seed=28)
        self._write(self.media_dir, "g.jpg", data)
        outcome = self._classify(("g.jpg", "telegram:28:1", "scene_poster",
                                  "b" * 64, 999, 999))
        self.assertEqual(outcome["verdict"], "skip")
        self.assertEqual(outcome["reason"], "labeled_source")


class BackfillDbTests(_MediaDirMixin, PgTestCase):
    """Scan/apply contract on the isolated dedicated test database."""

    def setUp(self):
        super().setUp()
        self.media_dir = self._make_media_dir()
        with self.conn:
            self.conn.execute("DROP TRIGGER IF EXISTS bf_artwork_fail ON synced_files")
        self.addCleanup(self._drop_leaked_trigger)

    def _drop_leaked_trigger(self):
        try:
            self.conn.rollback()
        except Exception:
            pass
        self.conn.execute("DROP TRIGGER IF EXISTS bf_artwork_fail ON synced_files")

    def _seed(self, video_id: str, file_path: str, *, data: bytes | None = None,
              source: str = "unknown", sha: str | None = None,
              width: int | None = None, height: int | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES (%s, 'telegram', 'Backfill', 600)", (video_id,))
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, artwork_source,"
                " artwork_sha256, artwork_width, artwork_height)"
                " VALUES (%s, %s, 'video', %s, %s, %s, %s)",
                (file_path, video_id, source, sha, width, height))
        if data is not None:
            self._write(self.media_dir, file_path, data)

    def _row(self, file_path: str) -> tuple:
        return self.conn.execute(
            "SELECT video_id, artwork_source, artwork_sha256, artwork_width,"
            " artwork_height FROM synced_files WHERE file_path = %s",
            (file_path,)).fetchone()

    def _scan(self, *, limit: int = 500, max_rows: int = 0,
              cursor_after: str = "") -> tuple:
        report, entries, cursor = run_scan(
            self.db_url, self.media_dir, limits=DEFAULT_LIMITS,
            bumper_hashes=NO_KNOWN_BUMPERS, limit=limit, max_rows=max_rows,
            cursor_after=cursor_after, statement_timeout=30)
        return report, entries, cursor

    def _apply(self, entries: list, *, limit: int = 25) -> dict:
        plan = build_plan(self.media_dir, entries, "")
        return run_apply(self.db_url, self.media_dir, plan=plan,
                         plan_id=plan["plan_id"], limit=limit, limits=DEFAULT_LIMITS,
                         bumper_hashes=NO_KNOWN_BUMPERS, statement_timeout=30)

    def test_unknown_without_evidence_is_measured_and_stays_unknown(self):
        data = _jpeg_bytes(seed=31)
        self._seed("telegram:31:1", "one.jpg", data=data)
        report, entries, _ = self._scan()
        self.assertTrue(report["ok"] and report["read_only_verified"])
        self.assertTrue(report["totals_consistent"])
        self.assertEqual(report["rows"]["planned"], 1)
        self.assertEqual(report["source_resolution"]["sources_with_evidence"], 0)
        applied = self._apply(entries)
        self.assertEqual(applied["outcomes"]["applied"], 1)
        self.assertTrue(applied["totals_consistent"])
        video_id, source, sha, width, height = self._row("one.jpg")
        self.assertEqual(video_id, "telegram:31:1")
        self.assertEqual(source, "unknown")
        self.assertEqual(sha, _sha(data))
        self.assertEqual((width, height), (320, 180))

    def test_labeled_rows_are_never_touched(self):
        data = _jpeg_bytes(seed=32)
        self._seed("telegram:32:1", "labeled.jpg", data=data,
                   source="telegram_preview", sha=_sha(data), width=320, height=180)
        report, entries, _ = self._scan()
        self.assertEqual(report["rows"]["skip_reasons"]["labeled_source"], 1)
        self.assertEqual(entries, [])
        applied = self._apply(entries)
        self.assertEqual(applied["processed"], 0)
        row = self._row("labeled.jpg")
        self.assertEqual(row[1], "telegram_preview")
        self.assertEqual(row[2], _sha(data))

    def test_partial_measurements_are_flagged_and_not_written(self):
        self._seed("telegram:33:1", "partial.jpg", data=_jpeg_bytes(seed=33),
                   sha=_sha(_jpeg_bytes(seed=34)), width=None, height=None)
        report, entries, _ = self._scan()
        self.assertEqual(report["rows"]["review_reasons"]["partial_measurements"], 1)
        self.assertEqual(entries, [])
        row = self._row("partial.jpg")
        self.assertEqual(row[2], _sha(_jpeg_bytes(seed=34)))
        self.assertIsNone(row[3])
        self.assertIsNone(row[4])

    def test_conflicting_measurements_are_flagged_and_not_written(self):
        self._write(self.media_dir, "conflict.jpg", _jpeg_bytes(seed=35))
        self._seed("telegram:35:1", "conflict.jpg",
                   sha=_sha(_jpeg_bytes(seed=36)), width=640, height=360)
        report, entries, _ = self._scan()
        self.assertEqual(report["rows"]["review_reasons"]["measurements_conflict"], 1)
        self.assertEqual(entries, [])
        row = self._row("conflict.jpg")
        self.assertEqual(row[2], _sha(_jpeg_bytes(seed=36)))

    def test_missing_file_is_skipped(self):
        self._seed("telegram:37:1", "absent.jpg")
        report, entries, _ = self._scan()
        self.assertEqual(report["rows"]["skip_reasons"]["file_missing"], 1)
        self.assertEqual(entries, [])
        row = self._row("absent.jpg")
        self.assertIsNone(row[2])

    def test_duplicates_are_separated_into_batch_and_run_uniqueness(self):
        data = _jpeg_bytes(seed=38)
        self._seed("telegram:38:1", "dup_a.jpg", data=data)
        self._seed("telegram:38:2", "dup_b.jpg", data=data)
        report, entries, _ = self._scan(limit=1)
        self.assertEqual(report["rows"]["planned"], 2)
        self.assertEqual(report["content"]["unique_contents_batch"], 1)
        self.assertEqual(report["content"]["unique_contents_run"], 1)
        self.assertEqual(report["content"]["duplicate_records"], 1)
        self.assertEqual(report["content"]["shared_image_groups"], 1)
        self.assertEqual(len(entries), 2)

    def test_eligibility_preview_counts_verified_unknown_source_measurements_only(self):
        big = _jpeg_bytes(1280, 720, seed=91)     # unknown, already measured
        mid = _jpeg_bytes(640, 360, seed=92)      # unknown, planned by this scan
        small = _jpeg_bytes(320, 180, seed=94)    # unknown, planned, below the floor
        labeled = _jpeg_bytes(1920, 1080, seed=95)  # labeled large - never counted
        self._seed("telegram:91:1", "one.jpg", data=big,
                   sha=_sha(big), width=1280, height=720)
        self._seed("telegram:92:1", "two.jpg", data=mid)
        self._seed("telegram:93:1", "three.jpg", data=mid)  # identical bytes
        self._seed("telegram:94:1", "four.jpg", data=small)
        self._seed("telegram:95:1", "five.jpg", data=labeled,
                   source="telegram_preview", sha=_sha(labeled),
                   width=1920, height=1080)
        report, _entries, _ = self._scan()
        preview = report["eligibility_preview"]
        self.assertEqual(preview["records_by_band"],
                         {"lt_480": 1, "480_959": 2, "ge_960": 1})
        self.assertEqual(preview["unique_contents_by_band"],
                         {"lt_480": 1, "480_959": 1, "ge_960": 1})
        self.assertEqual(preview["records_ge_floor"], 3)
        self.assertEqual(preview["unique_contents_ge_floor"], 2)
        self.assertIn("never", preview["note"])
        self.assertEqual(report["source_resolution"]["sources_with_evidence"], 0)
        self.assertEqual(report["source_resolution"]["source_changes_planned"], 0)
        self.assertTrue(report["totals_consistent"])

    def test_eligibility_preview_excludes_unverified_rows_and_missing_files(self):
        data = _jpeg_bytes(1280, 720, seed=96)
        self._seed("telegram:96:1", "six.jpg", data=data,
                   sha="c" * 64, width=1280, height=720)  # conflict -> review
        self._seed("telegram:97:1", "seven.jpg")  # unknown row, no file on disk
        report, _entries, _ = self._scan()
        preview = report["eligibility_preview"]
        self.assertEqual(sum(preview["records_by_band"].values()), 0)
        self.assertEqual(preview["records_ge_floor"], 0)
        self.assertEqual(preview["unique_contents_ge_floor"], 0)

    def test_limit_and_cursor_resume_cover_every_row_exactly_once(self):
        for index in range(1, 4):
            self._seed(f"telegram:39:{index}", f"row_{index}.jpg",
                       data=_jpeg_bytes(seed=39 + index))
        first_report, first_entries, cursor = self._scan(limit=2, max_rows=2)
        self.assertFalse(first_report["cursor"]["complete"])
        self.assertEqual(len(first_entries), 2)
        second_report, second_entries, second_cursor = self._scan(limit=2,
                                                                  cursor_after=cursor)
        self.assertTrue(second_report["cursor"]["complete"])
        self.assertEqual(len(second_entries), 1)
        covered = [entry["file_path"] for entry in first_entries + second_entries]
        self.assertEqual(sorted(covered), ["row_1.jpg", "row_2.jpg", "row_3.jpg"])
        self.assertNotEqual(first_report["cursor"]["fingerprint"],
                            second_report["cursor"]["fingerprint"])
        self.assertEqual(second_cursor, "row_3.jpg")

    def test_dry_run_writes_nothing(self):
        data = _jpeg_bytes(seed=40)
        self._seed("telegram:40:1", "dry.jpg", data=data)
        before = self._row("dry.jpg")
        report, entries, _ = self._scan()
        self.assertEqual(report["rows"]["planned"], 1)
        self.assertEqual(self._row("dry.jpg"), before)
        self.assertEqual(before[2], None)
        self.assertTrue(entries)

    def test_file_swap_between_plan_and_apply_is_a_conflict(self):
        self._seed("telegram:41:1", "swap.jpg", data=_jpeg_bytes(seed=41))
        _, entries, _ = self._scan()
        self._write(self.media_dir, "swap.jpg", _jpeg_bytes(seed=42))
        applied = self._apply(entries)
        self.assertEqual(applied["conflicts"], {"file_changed": 1})
        self.assertEqual(applied["outcomes"]["applied"], 0)
        self.assertIsNone(self._row("swap.jpg")[2])

    def test_owner_reassignment_between_plan_and_apply_is_a_conflict(self):
        self._seed("telegram:43:1", "owner.jpg", data=_jpeg_bytes(seed=43))
        _, entries, _ = self._scan()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('telegram:43:2', 'telegram', 'New owner', 600)")
            self.conn.execute(
                "UPDATE synced_files SET video_id = 'telegram:43:2'"
                " WHERE file_path = 'owner.jpg'")
        applied = self._apply(entries)
        self.assertEqual(applied["conflicts"], {"owner_changed": 1})
        row = self._row("owner.jpg")
        self.assertEqual(row[0], "telegram:43:2")
        self.assertIsNone(row[2])

    def test_state_changed_by_a_concurrent_publication_is_a_conflict(self):
        self._seed("telegram:44:1", "race.jpg", data=_jpeg_bytes(seed=44))
        _, entries, _ = self._scan()
        rival = _sha(_jpeg_bytes(seed=45))
        with self.conn:
            self.conn.execute(
                "UPDATE synced_files SET artwork_sha256 = %s, artwork_width = 8, "
                "artwork_height = 9 WHERE file_path = 'race.jpg'", (rival,))
        applied = self._apply(entries)
        self.assertEqual(applied["conflicts"], {"state_changed": 1})
        row = self._row("race.jpg")
        self.assertEqual(row[2], rival)
        self.assertEqual((row[3], row[4]), (8, 9))

    def test_apply_is_idempotent(self):
        data = _jpeg_bytes(seed=46)
        self._seed("telegram:46:1", "idem.jpg", data=data)
        _, entries, _ = self._scan()
        first = self._apply(entries)
        self.assertEqual(first["outcomes"]["applied"], 1)
        row_after_first = self._row("idem.jpg")
        second = self._apply(entries)
        self.assertEqual(second["outcomes"]["applied"], 0)
        self.assertEqual(second["outcomes"]["already_applied"], 1)
        self.assertEqual(self._row("idem.jpg"), row_after_first)

    def test_row_missing_is_a_conflict(self):
        self._seed("telegram:47:1", "gone.jpg", data=_jpeg_bytes(seed=47))
        _, entries, _ = self._scan()
        with self.conn:
            self.conn.execute("DELETE FROM synced_files WHERE file_path = 'gone.jpg'")
        applied = self._apply(entries)
        self.assertEqual(applied["conflicts"], {"row_missing": 1})

    def test_database_error_rolls_back_only_the_failing_entry(self):
        self._seed("telegram:48:1", "boom.jpg", data=_jpeg_bytes(seed=48))
        self._seed("telegram:48:2", "fine.jpg", data=_jpeg_bytes(seed=49))
        _, entries, _ = self._scan()
        with self.conn:
            self.conn.execute(
                "CREATE OR REPLACE FUNCTION bf_abort_artwork_update() RETURNS trigger"
                " AS $trg$ BEGIN RAISE EXCEPTION 'forced artwork update failure';"
                " END $trg$ LANGUAGE plpgsql")
            self.conn.execute(
                "CREATE TRIGGER bf_artwork_fail BEFORE UPDATE ON synced_files"
                " FOR EACH ROW WHEN (OLD.video_id = 'telegram:48:1')"
                " EXECUTE FUNCTION bf_abort_artwork_update()")
        applied = self._apply(entries)
        self.assertEqual(applied["conflicts"], {"database_error": 1})
        self.assertEqual(applied["outcomes"]["applied"], 1)
        self.assertIsNone(self._row("boom.jpg")[2])
        self.assertEqual(self._row("fine.jpg")[2], _sha(_jpeg_bytes(seed=49)))

    def test_scan_report_carries_no_raw_media_paths(self):
        # Regression A1: stdout/report cursor is a fingerprint only.
        self._seed("telegram:53:1", "private_name.jpg", data=_jpeg_bytes(seed=53))
        report, _entries, cursor = self._scan()
        printed = json.dumps(report, sort_keys=True)
        self.assertNotIn("private_name.jpg", printed)
        self.assertNotIn("after", report["cursor"])
        self.assertEqual(set(report["cursor"]), {"fingerprint", "complete"})
        self.assertEqual(report["cursor"]["fingerprint"],
                         hashlib.sha256(cursor.encode()).hexdigest()[:12])

    def test_max_rows_is_a_hard_cap_on_rows_fetched_and_measured(self):
        # Regression A2: with --limit above --max-rows the tool must fetch no
        # more than the cap and measure no more rows than the cap.
        for index in range(1, 6):
            self._seed(f"telegram:54:{index}", f"cap_{index}.jpg",
                       data=_jpeg_bytes(seed=54 + index))
        fetches = []
        original = backfill._fetch_batch

        def spy(conn, cursor_after, limit, statement_timeout):
            fetches.append(limit)
            return original(conn, cursor_after, limit, statement_timeout)

        with mock.patch.object(backfill, "_fetch_batch", side_effect=spy):
            report, entries, cursor = self._scan(limit=5, max_rows=2)
        self.assertEqual(report["rows"]["rows_scanned"], 2)
        self.assertEqual(report["rows"]["files_measured"], 2)
        self.assertEqual(len(entries), 2)
        self.assertEqual(fetches, [2])  # min(--limit, remaining cap), never more
        self.assertFalse(report["cursor"]["complete"])
        self.assertEqual(cursor, "cap_2.jpg")  # keyset order preserved

    def test_apply_guards_plan_id_limit_and_media_dir(self):
        self._seed("telegram:50:1", "guard.jpg", data=_jpeg_bytes(seed=50))
        _, entries, _ = self._scan()
        plan = build_plan(self.media_dir, entries, "")
        with self.assertRaises(ValueError):
            run_apply(self.db_url, self.media_dir, plan=plan, plan_id="f" * 64,
                      limit=25, limits=DEFAULT_LIMITS,
                      bumper_hashes=NO_KNOWN_BUMPERS, statement_timeout=30)
        with self.assertRaises(ValueError):
            run_apply(self.db_url, self.media_dir, plan=plan, plan_id=plan["plan_id"],
                      limit=26, limits=DEFAULT_LIMITS,
                      bumper_hashes=NO_KNOWN_BUMPERS, statement_timeout=30)
        with self.assertRaises(ValueError):
            run_apply(self.db_url, self.media_dir, plan=plan, plan_id=plan["plan_id"],
                      limit=0, limits=DEFAULT_LIMITS,
                      bumper_hashes=NO_KNOWN_BUMPERS, statement_timeout=30)
        other_media = self._make_media_dir()
        with self.assertRaises(ValueError):
            run_apply(self.db_url, other_media, plan=plan, plan_id=plan["plan_id"],
                      limit=25, limits=DEFAULT_LIMITS,
                      bumper_hashes=NO_KNOWN_BUMPERS, statement_timeout=30)
        tampered = dict(plan)
        tampered["entries"] = entries + [{"file_path": "extra.jpg", "video_id": "x",
                                          "expected": {}, "measured": {}}]
        with self.assertRaises(ValueError):
            run_apply(self.db_url, self.media_dir, plan=tampered,
                      plan_id=plan["plan_id"], limit=25, limits=DEFAULT_LIMITS,
                      bumper_hashes=NO_KNOWN_BUMPERS, statement_timeout=30)

    def test_apply_defers_entries_beyond_the_limit(self):
        for index in range(1, 4):
            self._seed(f"telegram:51:{index}", f"cap_{index}.jpg",
                       data=_jpeg_bytes(seed=51 + index))
        _, entries, _ = self._scan()
        applied = self._apply(entries, limit=2)
        self.assertEqual(applied["processed"], 2)
        self.assertEqual(applied["deferred"], 1)
        self.assertEqual(applied["outcomes"]["applied"], 2)
        filled = [row[2] for row in (self._row("cap_1.jpg"), self._row("cap_2.jpg"),
                                     self._row("cap_3.jpg"))]
        self.assertIsNotNone(filled[0])
        self.assertIsNotNone(filled[1])
        self.assertIsNone(filled[2])

    def test_unknown_with_valid_sha_still_fails_the_8b_gate(self):
        data = _jpeg_bytes(640, 360, seed=52)
        self._seed("telegram:52:1", "pilot.jpg", data=data)
        _, entries, _ = self._scan()
        applied = self._apply(entries)
        self.assertEqual(applied["outcomes"]["applied"], 1)
        row = self._row("pilot.jpg")
        self.assertEqual(row[1], "unknown")
        base_record = {
            "video_key": "telegram:52:1",
            "file_path": "pilot.jpg",
            "artwork_sha256": row[2],
            "artwork_width": row[3],
            "artwork_height": row[4],
            "has_cast": False,
            "has_video_face_decision": False,
        }
        unknown_record = dict(base_record, artwork_source="unknown")
        report = preview.analyze([unknown_record], self.media_dir, mode="validate-only")
        self.assertEqual(report["exclusions"]["source_not_confirmed_preview"], 1)
        self.assertEqual(report["manifest"]["records_verified"], 0)
        confirmed_record = dict(base_record, artwork_source="telegram_preview")
        control = preview.analyze([confirmed_record], self.media_dir,
                                  mode="validate-only")
        self.assertEqual(control["manifest"]["records_verified"], 1)


class PlanEntryValidationTests(_MediaDirMixin, unittest.TestCase):
    """Regression A4: malformed plan entries fail cleanly, never KeyError."""

    def setUp(self):
        self.media_dir = self._make_media_dir()

    def _apply(self, entries: list) -> dict:
        plan = build_plan(self.media_dir, entries, "")
        return run_apply("postgresql://unused@127.0.0.1:1/none", self.media_dir,
                         plan=plan, plan_id=plan["plan_id"], limit=25,
                         limits=DEFAULT_LIMITS, bumper_hashes=NO_KNOWN_BUMPERS,
                         statement_timeout=30)

    def test_well_formed_entries_pass_the_structure_gate(self):
        entry = {"file_path": "ok.jpg", "video_id": "telegram:61:1",
                 "expected": {}, "measured": {"sha256": "a" * 64,
                                              "width": 320, "height": 180}}
        backfill._validate_plan_entries([entry])
        try:
            self._apply([entry])
        except KeyError as exc:
            self.fail(f"valid entry must not hit KeyError: {exc}")
        except ValueError as exc:
            self.fail(f"valid entry must not be rejected: {exc}")
        except Exception:
            pass  # the unused URL fails to connect: expected, and not a crash
        else:
            self.fail("expected a database connection error")

    def test_deformed_entries_raise_value_error_not_key_error(self):
        deformed = [
            "not-an-object",
            {},
            {"video_id": "telegram:61:1", "measured": {"sha256": "a" * 64,
                                                       "width": 320, "height": 180}},
            {"file_path": "secret_name.jpg",
             "measured": {"sha256": "a" * 64, "width": 320, "height": 180}},
            {"file_path": "secret_name.jpg", "video_id": "telegram:61:1"},
            {"file_path": "secret_name.jpg", "video_id": "telegram:61:1",
             "measured": "a" * 64},
            {"file_path": "secret_name.jpg", "video_id": "telegram:61:1",
             "measured": {"sha256": 5, "width": 320, "height": 180}},
            {"file_path": "secret_name.jpg", "video_id": "telegram:61:1",
             "measured": {"width": 320, "height": 180}},
            {"file_path": "secret_name.jpg", "video_id": "telegram:61:1",
             "measured": {"sha256": "a" * 64, "width": "320", "height": 180}},
            {"file_path": "secret_name.jpg", "video_id": "telegram:61:1",
             "measured": {"sha256": "a" * 64, "width": 0, "height": 180}},
            {"file_path": "secret_name.jpg", "video_id": "",
             "measured": {"sha256": "a" * 64, "width": 320, "height": 180}},
        ]
        for entry in deformed:
            with self.subTest(entry=str(entry)[:40]):
                with self.assertRaises(ValueError) as caught:
                    self._apply([entry])
                if isinstance(entry, dict) and entry.get("file_path"):
                    self.assertNotIn("secret_name.jpg", str(caught.exception))

    def test_cli_apply_with_deformed_plan_exits_cleanly(self):
        entry = {"file_path": "secret_name.jpg", "video_id": "telegram:61:1",
                 "expected": {}}
        plan = build_plan(self.media_dir, [entry], "")
        plan_path = self.media_dir / "plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as stderr, \
                contextlib.redirect_stdout(io.StringIO()):
            code = backfill.main(["apply", "--media-dir", str(self.media_dir),
                                  "--database-url",
                                  "postgresql://unused@127.0.0.1:1/none",
                                  "--plan", str(plan_path),
                                  "--plan-id", plan["plan_id"]])
        self.assertEqual(code, 2)
        payload = json.loads(stderr.getvalue())
        self.assertIn("error", payload)
        self.assertNotIn("secret_name.jpg", stderr.getvalue())


class CliContractTests(_MediaDirMixin, unittest.TestCase):
    """The command line never falls back to application connections or .env."""

    def setUp(self):
        self.media_dir = self._make_media_dir()

    def _run_main(self, argv: list) -> int:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
                io.StringIO()):
            return backfill.main(argv)

    def test_missing_database_url_is_refused(self):
        env = {key: value for key, value in os.environ.items()
               if key != backfill.DATABASE_URL_ENV}
        with mock.patch.dict(os.environ, env, clear=True):
            code = self._run_main(["scan", "--media-dir", str(self.media_dir)])
        self.assertEqual(code, 2)

    def test_missing_media_dir_is_refused(self):
        code = self._run_main(["scan", "--media-dir", "/nonexistent/media/dir",
                               "--database-url", "postgresql://unused@localhost/none"])
        self.assertEqual(code, 2)

    def test_apply_requires_plan_and_plan_id(self):
        code = self._run_main(["apply", "--media-dir", str(self.media_dir),
                               "--database-url", "postgresql://unused@localhost/none"])
        self.assertEqual(code, 2)

    def test_unreadable_plan_is_refused(self):
        code = self._run_main(["apply", "--media-dir", str(self.media_dir),
                               "--database-url", "postgresql://unused@localhost/none",
                               "--plan", "/nonexistent/plan.json", "--plan-id", "a" * 64])
        self.assertEqual(code, 2)

    def test_unreachable_database_reports_without_leaking_the_url(self):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = self._run_main(["scan", "--media-dir", str(self.media_dir),
                                   "--database-url",
                                   "postgresql://someone@127.0.0.1:1/none"])
        self.assertIn(code, (2, 3))
        self.assertNotIn("someone", stderr.getvalue())


class CliScanApplyE2ETests(_MediaDirMixin, PgTestCase):
    """The documented CLI path: scan -> plan file -> apply, on real bytes."""

    def setUp(self):
        super().setUp()
        self.media_dir = self._make_media_dir()

    def _seed(self, video_id: str, file_path: str, data: bytes) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES (%s, 'telegram', 'Backfill', 600)", (video_id,))
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES (%s, %s, 'video')", (file_path, video_id))
        target = self.media_dir / file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def _row(self, file_path: str) -> tuple:
        return self.conn.execute(
            "SELECT video_id, artwork_source, artwork_sha256, artwork_width,"
            " artwork_height FROM synced_files WHERE file_path = %s",
            (file_path,)).fetchone()

    def test_cli_scan_then_apply_fills_only_the_plan_batch(self):
        data = _jpeg_bytes(seed=60)
        self._seed("telegram:60:1", "e2e.jpg", data)
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        plan_path = work / "plan.json"
        cursor_path = work / "cursor.txt"
        cache_path = work / "bumper_dhashes.json"
        cache_path.write_text("[]", encoding="utf-8")
        base = ["--database-url", self.db_url, "--media-dir", str(self.media_dir),
                "--bumper-cache", str(cache_path), "--statement-timeout", "30"]
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = backfill.main(["scan", *base, "--limit", "10",
                                  "--plan-out", str(plan_path),
                                  "--cursor-out", str(cursor_path)])
        self.assertEqual(code, 0)
        printed = stdout.getvalue()
        report = json.loads(printed)
        # Regression A1: stdout carries the cursor fingerprint, never the path.
        self.assertNotIn("e2e.jpg", printed)
        self.assertNotIn("after", report["cursor"])
        self.assertEqual(report["rows"]["planned"], 1)
        self.assertIsNone(self._row("e2e.jpg")[2])  # dry run wrote nothing
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["plan_version"], backfill.PLAN_VERSION)
        self.assertEqual(plan["cursor_after"], cursor_path.read_text(encoding="utf-8"))
        self.assertEqual(oct(plan_path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(cursor_path.stat().st_mode & 0o777), "0o600")
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = backfill.main(["apply", *base, "--plan", str(plan_path),
                                  "--plan-id", plan["plan_id"], "--apply-limit", "25"])
        self.assertEqual(code, 0)
        applied = json.loads(stdout.getvalue())
        self.assertEqual(applied["outcomes"]["applied"], 1)
        row = self._row("e2e.jpg")
        self.assertEqual(row[1], "unknown")
        self.assertEqual(row[2], _sha(data))
        self.assertEqual((row[3], row[4]), (320, 180))

    def test_cli_cursor_file_resume_covers_each_row_exactly_once(self):
        # Regression A1 companion: dropping the raw cursor from stdout must
        # not break the documented resume path (--cursor-out/--after-cursor,
        # file mode 0600); every row is fetched and measured exactly once.
        for index in range(1, 4):
            self._seed(f"telegram:62:{index}", f"res_{index}.jpg",
                       _jpeg_bytes(seed=62 + index))
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        cache_path = work / "bumper_dhashes.json"
        cache_path.write_text("[]", encoding="utf-8")
        cursor_path = work / "cursor.txt"
        base = ["--database-url", self.db_url, "--media-dir", str(self.media_dir),
                "--bumper-cache", str(cache_path)]
        first_plan = work / "plan1.json"
        second_plan = work / "plan2.json"
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = backfill.main(["scan", *base, "--limit", "2", "--max-rows", "2",
                                  "--plan-out", str(first_plan),
                                  "--cursor-out", str(cursor_path)])
        self.assertEqual(code, 0)
        self.assertNotIn("res_2.jpg", stdout.getvalue())
        self.assertEqual(cursor_path.read_text(encoding="utf-8"), "res_2.jpg")
        self.assertEqual(oct(cursor_path.stat().st_mode & 0o777), "0o600")
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = backfill.main(["scan", *base, "--limit", "2",
                                  "--after-cursor", str(cursor_path),
                                  "--plan-out", str(second_plan),
                                  "--cursor-out", str(cursor_path)])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(stdout.getvalue())["cursor"]["complete"])
        covered = []
        for plan_path in (first_plan, second_plan):
            covered += [entry["file_path"]
                        for entry in json.loads(plan_path.read_text())["entries"]]
        self.assertEqual(sorted(covered), ["res_1.jpg", "res_2.jpg", "res_3.jpg"])

    def test_cli_apply_ignores_scan_limit_and_enforces_apply_limit_cap(self):
        # Regression A3: apply reads --apply-limit (default and hard max 25),
        # never the scan-side --limit flag.
        for index in range(1, 27):
            self._seed(f"telegram:63:{index}", f"big_{index:02d}.jpg",
                       _jpeg_bytes(seed=100 + index))
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        plan_path = work / "plan.json"
        cache_path = work / "bumper_dhashes.json"
        cache_path.write_text("[]", encoding="utf-8")
        base = ["--database-url", self.db_url, "--media-dir", str(self.media_dir),
                "--bumper-cache", str(cache_path)]
        with contextlib.redirect_stdout(io.StringIO()):
            code = backfill.main(["scan", *base, "--limit", "500",
                                  "--plan-out", str(plan_path)])
        self.assertEqual(code, 0)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(len(plan["entries"]), 26)
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = backfill.main(["apply", *base, "--plan", str(plan_path),
                                  "--plan-id", plan["plan_id"], "--limit", "100"])
        self.assertEqual(code, 0)
        applied = json.loads(stdout.getvalue())
        self.assertEqual(applied["limit"], backfill.MAX_APPLY_LIMIT)
        self.assertEqual(applied["processed"], 25)
        self.assertEqual(applied["deferred"], 1)
        self.assertEqual(applied["outcomes"]["applied"], 25)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = backfill.main(["apply", *base, "--plan", str(plan_path),
                                  "--plan-id", plan["plan_id"], "--apply-limit", "30"])
        self.assertEqual(code, 2)
        self.assertIn("error", json.loads(stderr.getvalue()))
        filled = self.conn.execute(
            "SELECT count(*) FROM synced_files WHERE artwork_sha256 IS NOT NULL"
        ).fetchone()[0]
        self.assertEqual(filled, 25)
