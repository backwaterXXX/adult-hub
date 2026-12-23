"""Regression tests for the artwork provenance recorded by each write path.

The same ``.jpg`` path can hold a Telegram message preview, a generated video
frame or a scene poster over time; each publication must rewrite all four
``synced_files`` artwork columns for exactly that path and video.
"""

from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pg_helper import PgTestCase

from sync.artwork_metadata import (
    ARTWORK_SOURCE_GENERATED_FRAME,
    ARTWORK_SOURCE_SCENE_POSTER,
    ARTWORK_SOURCE_TELEGRAM_PREVIEW,
    ARTWORK_SOURCE_UNKNOWN,
)


def _jpeg_bytes(width: int = 320, height: int = 180, seed: int = 0) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), ((seed * 37) % 256, 40, 200))
    image.putpixel((0, 0), (255, (seed * 13) % 256, (seed * 7) % 256))
    image.putpixel((width - 1, height - 1), ((seed + 90) % 256, 255, (seed + 30) % 256))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def _expect(label: str, data: bytes, width: int, height: int) -> tuple:
    return (label, hashlib.sha256(data).hexdigest(), width, height)


class ProvenanceAcrossWritePathsTests(PgTestCase):
    """One path, every publisher: preview -> generated frame -> scene poster."""

    VIDEO_ID = "telegram:55:1"
    STORED = "adult/telegram/telegram_55_1.jpg"

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        (self.media_dir / "adult" / "telegram").mkdir(parents=True)
        self.dest = self.media_dir / "adult" / "telegram" / "telegram_55_1.jpg"
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, thumbnail)"
                " VALUES (%s, 'telegram', 'Provenance', 600,"
                " '/admin/api/thumb?provider=telegram&ref=-100%%3A55%%3A1')",
                (self.VIDEO_ID,),
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES (%s, %s, 'video')", (self.STORED, self.VIDEO_ID))

    def _row(self, file_path: str = None, video_id: str = None):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s AND video_id = %s",
            (file_path or self.STORED, video_id or self.VIDEO_ID)).fetchone()

    def _publish_generated_frame(self, data: bytes, *, offset_seconds=None,
                                 video_id=None, stored=None, dest=None,
                                 job_id="job-prov") -> dict:
        import sync.duplicate_job_external_handlers as handlers

        captured: dict = {}

        def fake_extract(extract, source_url, target, *, offset=None, timeout=None):
            captured["offset"] = offset
            Path(target).write_bytes(data)
            return True, ""

        payload = {"video_id": video_id or self.VIDEO_ID}
        if offset_seconds is not None:
            payload["offset_seconds"] = offset_seconds
        with mock.patch.object(handlers, "_artwork_destination",
                               return_value=(dest or self.dest, stored or self.STORED)), \
                mock.patch.object(handlers, "_artwork_api_base",
                                  return_value="http://resolver:8090/admin"), \
                mock.patch.object(handlers, "_artwork_variant", return_value=None), \
                mock.patch.object(handlers, "_artwork_already_valid", return_value=False), \
                mock.patch.object(handlers, "_extract_artwork_frame",
                                  side_effect=fake_extract), \
                mock.patch.object(handlers, "_prewarm_artwork_derivatives"):
            result, success = handlers._action_artwork_generate(
                self.conn, job_id, payload, self.media_dir, None)
        self.assertTrue(success, result)
        return captured

    def _publish_scene_poster(self, data: bytes) -> None:
        import sync.scene_artwork_download as scene_artwork_download
        import sync.scene_scraper_media_files as scene_scraper_media_files
        import sync.scene_scraper_text_sources as scene_scraper_text_sources

        def fake_download(poster_url, artwork_path, video_id):
            Path(artwork_path).write_bytes(data)
            return True

        scene = SimpleNamespace(poster_url="https://example.com/poster.jpg", source="stashdb")
        with mock.patch.object(scene_scraper_text_sources, "search_scene_by_exact_title",
                               return_value=scene), \
                mock.patch.object(scene_scraper_media_files, "_download_scene_poster",
                                  side_effect=fake_download), \
                mock.patch.object(scene_artwork_download, "_prewarm_artwork_derivatives"):
            result = scene_artwork_download.download_artwork_for_video(
                self.conn, self.media_dir, self.VIDEO_ID)
        self.assertEqual(result["downloaded"], True)

    def test_preview_then_frame_then_poster_rewrite_every_field(self):
        preview = _jpeg_bytes(320, 180, seed=1)
        frame = _jpeg_bytes(640, 360, seed=2)
        poster = _jpeg_bytes(480, 270, seed=3)

        self.dest.write_bytes(preview)
        self._publish_generated_frame(frame)
        # The frame step replaces the preview file the path held before.
        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_GENERATED_FRAME, frame, 640, 360))

        self._publish_scene_poster(poster)
        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_SCENE_POSTER, poster, 480, 270))

    def test_generated_frame_publishes_from_the_thumbnail_fallback(self):
        """When ffmpeg cannot decode, the stored preview is labelled as a preview."""
        import sync.duplicate_job_external_handlers as handlers

        preview = _jpeg_bytes(400, 300, seed=4)

        class _FakeResponse:
            content = preview

            def raise_for_status(self):
                return None

        class _FakeClient:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def get(self, url, **_kwargs):
                return _FakeResponse()

        with mock.patch.object(handlers, "_core", SimpleNamespace(
                os=mock.Mock(getenv=lambda key, default=None: default),
                time=mock.Mock())), \
                mock.patch("httpx.Client", _FakeClient):
            outcome = handlers._artwork_thumbnail_fallback(
                self.conn, self.VIDEO_ID, self.dest, stored_path=self.STORED)

        self.assertEqual(outcome, "stored")
        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_TELEGRAM_PREVIEW, preview,
                                              400, 300))

    def test_a_reused_preview_keeps_the_metadata_that_describes_it(self):
        """A fallback hit on an already present file must not re-hash or relabel."""
        import sync.duplicate_job_external_handlers as handlers

        old = _jpeg_bytes(320, 180, seed=5)
        self.dest.write_bytes(old)
        self._publish_scene_poster(old)  # path currently labelled scene_poster
        marker = self._row()

        class _FakeResponse:
            content = _jpeg_bytes(320, 180, seed=9)

            def raise_for_status(self):
                return None

        class _FakeClient:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def get(self, url, **_kwargs):
                raise AssertionError("a present preview must not be downloaded again")

        with mock.patch.object(handlers, "_core", SimpleNamespace(
                os=mock.Mock(getenv=lambda key, default=None: default),
                time=mock.Mock())), \
                mock.patch("httpx.Client", _FakeClient):
            outcome = handlers._artwork_thumbnail_fallback(
                self.conn, self.VIDEO_ID, self.dest, stored_path=self.STORED)

        self.assertEqual(outcome, "stored")
        self.assertEqual(self._row(), marker,
                         "a reused file keeps the metadata of the unchanged image")

    def test_a_cleared_replacement_lands_on_unknown_nulls(self):
        """Bytes that cannot be measured must not keep the previous hash."""
        frame = _jpeg_bytes(640, 360, seed=6)
        self._publish_generated_frame(frame)

        self._publish_scene_poster(b"truncated-download")

        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None))

    def test_a_rival_file_appearing_during_the_fallback_gets_no_label(self):
        """A bool True from a foreign file must not be attributed to this download."""
        import sync.duplicate_job_external_handlers as handlers
        import sync.artwork_metadata as artwork_metadata

        old = _jpeg_bytes(320, 180, seed=12)
        artwork_metadata.record_artwork_metadata(
            self.conn, stored_path=self.STORED, video_id=self.VIDEO_ID,
            source=ARTWORK_SOURCE_SCENE_POSTER, data=old)
        self.conn.commit()
        marker = self._row()
        rival = _jpeg_bytes(400, 300, seed=13)

        def rival_get(url, timeout=15.0, **_kwargs):
            # A competing writer publishes the path just before this call links.
            self.dest.write_bytes(rival)
            return rival

        with mock.patch.object(handlers, "_core", SimpleNamespace(
                os=mock.Mock(getenv=lambda key, default=None: default),
                time=mock.Mock())), \
                mock.patch.object(handlers, "_thumbnail_http_get", side_effect=rival_get):
            outcome = handlers._artwork_thumbnail_fallback(
                self.conn, self.VIDEO_ID, self.dest, stored_path=self.STORED)

        self.assertEqual(outcome, "stored")
        self.assertEqual(self._row(), marker,
                         "a file this fallback did not link earns no source label")

    def test_a_manual_offset_label_makes_no_percentage_claim(self):
        """Step 5 finding 4: 450 s inside a 600 s film is 75%, not 30%."""
        frame = _jpeg_bytes(640, 360, seed=41)
        captured = self._publish_generated_frame(frame, offset_seconds=450)

        self.assertEqual(captured["offset"], 450)
        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_GENERATED_FRAME, frame, 640, 360))
        self.assertEqual(self._row()[0], "generated_frame",
                         "the constant label may not assert an offset percentage")

    def test_the_default_offset_label_is_neutral_about_its_share(self):
        """The 60 s floor is 50% of a 120 s film and 10% of a 600 s film."""
        from sync.artwork_schedule import artwork_generation_offset

        self.assertEqual(artwork_generation_offset(120), 60)
        self.assertEqual(artwork_generation_offset(600), 180)
        frame = _jpeg_bytes(640, 360, seed=42)

        captured = self._publish_generated_frame(frame, job_id="job-prov2")

        self.assertEqual(captured["offset"], 60)  # action default when payload omits it
        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_GENERATED_FRAME, frame, 640, 360))
        self.assertEqual(self._row()[0], "generated_frame",
                         "a default offset may not bake any percentage into the label")


class GenerateJobFailureKeepsOldArtworkTests(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        self.dest = self.media_dir / "kept.jpg"
        self.preview = _jpeg_bytes(320, 180, seed=7)
        self.dest.write_bytes(self.preview)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('telegram:56:1', 'telegram', 'Kept Artwork', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('kept.jpg', 'telegram:56:1', 'video')")
        import sync.artwork_metadata as artwork_metadata

        artwork_metadata.record_artwork_metadata(
            self.conn, stored_path="kept.jpg", video_id="telegram:56:1",
            source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, data=self.preview)
        self.conn.commit()

    def _row(self):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'kept.jpg'").fetchone()

    def test_failed_generation_without_replacement_keeps_the_recorded_row(self):
        import sync.duplicate_job_external_handlers as handlers

        with mock.patch.object(handlers, "_artwork_destination",
                               return_value=(self.dest, "kept.jpg")), \
                mock.patch.object(handlers, "_artwork_api_base",
                                  return_value="http://resolver:8090/admin"), \
                mock.patch.object(handlers, "_artwork_variant", return_value=None), \
                mock.patch.object(handlers, "_artwork_already_valid", return_value=False), \
                mock.patch.object(handlers, "_extract_artwork_frame",
                                  return_value=(False, "ffmpeg failed")), \
                mock.patch.object(handlers, "_artwork_thumbnail_fallback",
                                  return_value="missing"), \
                mock.patch("common.artwork_placeholder.write_placeholder_artwork",
                           return_value=False):
            with self.assertRaises(RuntimeError):
                handlers._action_artwork_generate(
                    self.conn, "job-kept", {"video_id": "telegram:56:1"}, self.media_dir, None)
        self.assertEqual(self._row(),
                         _expect(ARTWORK_SOURCE_TELEGRAM_PREVIEW, self.preview, 320, 180),
                         "the old preview file survived, so its metadata must too")

    def test_placeholder_publication_arrives_as_unknown_with_new_bytes(self):
        import sync.duplicate_job_external_handlers as handlers

        placeholder = _jpeg_bytes(640, 360, seed=8)

        def fake_placeholder(dest, **_kwargs):
            Path(dest).write_bytes(placeholder)
            return True

        with mock.patch.object(handlers, "_artwork_destination",
                               return_value=(self.dest, "kept.jpg")), \
                mock.patch.object(handlers, "_artwork_api_base",
                                  return_value="http://resolver:8090/admin"), \
                mock.patch.object(handlers, "_artwork_variant", return_value=None), \
                mock.patch.object(handlers, "_artwork_already_valid", return_value=False), \
                mock.patch.object(handlers, "_extract_artwork_frame",
                                  return_value=(False, "ffmpeg failed")), \
                mock.patch.object(handlers, "_artwork_thumbnail_fallback",
                                  return_value="missing"), \
                mock.patch("common.artwork_placeholder.write_placeholder_artwork",
                           side_effect=fake_placeholder):
            _result, success = handlers._action_artwork_generate(
                self.conn, "job-placeholder", {"video_id": "telegram:56:1"},
                self.media_dir, None)

        self.assertTrue(success)
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN,
                                       hashlib.sha256(placeholder).hexdigest(), 640, 360),
                         "a generated placeholder is none of the three real sources")


class AuditRepairProvenanceTests(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        self.dest = self.media_dir / "repair.jpg"
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('telegram:57:1', 'telegram', 'Repaired', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('adult/telegram/repair.jpg', 'telegram:57:1', 'video')")

    def _target(self):
        from sync.duplicate_job_audit_repairs import _RepairTarget

        return _RepairTarget(
            item={"video_id": "telegram:57:1"},
            artwork_paths=[("adult/telegram/repair.jpg", self.dest)],
            repair_artwork=True,
            thumbnail_url="/admin/api/thumb?provider=telegram&ref=-100%3A57%3A1",
        )

    def _row(self):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'adult/telegram/repair.jpg'").fetchone()

    def _services(self, *, existing: bool = False):
        preview = _jpeg_bytes(500, 300, seed=9)

        def download_image_if_missing(url, target, *, services=None, on_published=None):
            path = Path(target)
            if not path.exists():
                path.write_bytes(preview)
                if on_published is not None:
                    on_published()
            return True

        return SimpleNamespace(
            thumbnail_urls=lambda url: (url, "http://resolver:8090" + url),
            download_image_if_missing=download_image_if_missing,
        ), preview

    def test_a_repaired_preview_is_labelled_as_telegram(self):
        from sync.duplicate_job_audit_repairs import _restore_artwork

        services, preview = self._services()
        with mock.patch("resolver.artwork_derivatives.prewarm_file", return_value=0):
            self.assertEqual(_restore_artwork(self.conn, self._target(), services), 1)

        row = self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'adult/telegram/repair.jpg'").fetchone()
        self.assertEqual(row, _expect(ARTWORK_SOURCE_TELEGRAM_PREVIEW, preview, 500, 300))

    def test_a_reused_file_keeps_its_recorded_provenance(self):
        from sync.duplicate_job_audit_repairs import _restore_artwork
        import sync.artwork_metadata as artwork_metadata

        old = _jpeg_bytes(200, 120, seed=10)
        self.dest.write_bytes(old)
        artwork_metadata.record_artwork_metadata(
            self.conn, stored_path="adult/telegram/repair.jpg", video_id="telegram:57:1",
            source=ARTWORK_SOURCE_GENERATED_FRAME, data=old)
        self.conn.commit()

        services, _preview = self._services()
        with mock.patch("resolver.artwork_derivatives.prewarm_file", return_value=0):
            _restore_artwork(self.conn, self._target(), services)

        row = self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'adult/telegram/repair.jpg'").fetchone()
        self.assertEqual(row, _expect(ARTWORK_SOURCE_GENERATED_FRAME, old, 200, 120))

    def test_a_rival_publication_during_the_repair_gets_no_label(self):
        """Step 5 finding 2: a competitor that wins the os.link race is not ours."""
        import time as _time

        from sync.duplicate_job_audit_repairs import _restore_artwork
        import sync.artwork_metadata as artwork_metadata
        import sync.thumbnails as thumbnails

        marker_data = _jpeg_bytes(200, 120, seed=21)
        artwork_metadata.record_artwork_metadata(
            self.conn, stored_path="adult/telegram/repair.jpg", video_id="telegram:57:1",
            source=ARTWORK_SOURCE_SCENE_POSTER, data=marker_data)
        self.conn.commit()
        marker = self._row()
        rival = _jpeg_bytes(500, 300, seed=22)

        def rival_get(url, timeout=15.0, **_kwargs):
            # A competing writer publishes the path just before this call links.
            self.dest.write_bytes(rival)
            return rival

        svc = SimpleNamespace(http_get=rival_get, logger=mock.Mock(), time=_time,
                              fail_ttl_seconds=0)
        services = SimpleNamespace(
            thumbnail_urls=lambda url: (url, "http://resolver:8090" + url),
            download_image_if_missing=lambda url, target, on_published=None: (
                thumbnails.download_image_if_missing(
                    url, target, services=svc, on_published=on_published)),
        )
        with mock.patch("resolver.artwork_derivatives.prewarm_file", return_value=0):
            self.assertEqual(_restore_artwork(self.conn, self._target(), services), 1)

        self.assertEqual(self.dest.read_bytes(), rival)
        self.assertEqual(self._row(), marker,
                         "bytes the repair did not link earn no telegram_preview label")
        self.assertEqual(self._row()[0], ARTWORK_SOURCE_SCENE_POSTER)

    def test_the_own_publication_still_arrives_as_telegram_preview(self):
        """Guard: passing on_published must not silence the genuine publication case."""
        from sync.duplicate_job_audit_repairs import _restore_artwork
        import sync.artwork_metadata as artwork_metadata

        marker_data = _jpeg_bytes(200, 120, seed=23)
        artwork_metadata.record_artwork_metadata(
            self.conn, stored_path="adult/telegram/repair.jpg", video_id="telegram:57:1",
            source=ARTWORK_SOURCE_SCENE_POSTER, data=marker_data)
        self.conn.commit()
        services, preview = self._services()
        with mock.patch("resolver.artwork_derivatives.prewarm_file", return_value=0):
            _restore_artwork(self.conn, self._target(), services)

        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_TELEGRAM_PREVIEW, preview,
                                             500, 300))


class SceneScraperProvenanceTests(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        self.dest = self.media_dir / "adult" / "telegram" / "scraper.jpg"
        self.dest.parent.mkdir(parents=True)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('telegram:58:1', 'telegram', 'Scraped', 600)")
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('telegram:58:2', 'telegram', 'Neighbour', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('adult/telegram/scraper.jpg', 'telegram:58:1', 'video')")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('other.jpg', 'telegram:58:2', 'video')")
            self.conn.execute(
                "UPDATE synced_files SET artwork_source='scene_poster',"
                " artwork_sha256=%s, artwork_width=10, artwork_height=20"
                " WHERE file_path = 'other.jpg'", ("b" * 64,))

    def test_a_refreshed_scene_poster_labels_only_the_matched_video_row(self):
        from sync.scene_scraper_models import ScrapedScene
        import sync.scene_scraper_media_files as media_files

        poster = _jpeg_bytes(720, 405, seed=11)

        def fake_download(url, jpg_path, video_id, http_client=None):
            Path(jpg_path).write_bytes(poster)
            return True

        matched = ScrapedScene(title="Scraped", poster_url="https://example.test/p.jpg")
        with mock.patch.object(media_files, "_download_scene_poster",
                               side_effect=fake_download):
            saved = media_files._update_media_files(
                self.media_dir, "telegram:58:1", matched, [], conn=self.conn)

        self.assertTrue(saved)
        row = self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'adult/telegram/scraper.jpg'").fetchone()
        self.assertEqual(row, _expect(ARTWORK_SOURCE_SCENE_POSTER, poster, 720, 405))
        other = self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'other.jpg'").fetchone()
        self.assertEqual(other, ("scene_poster", "b" * 64, 10, 20),
                         "the neighbour video's provenance is never touched")


class SqlErrorIsolationTests(PgTestCase):
    """Step 5 finding 3: a caught provenance error must not abort the transaction."""

    FAIL_VIDEO = "telegram:fail:1"
    STORED = "fail.jpg"

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        self.dest = self.media_dir / "fail.jpg"
        self.frame = _jpeg_bytes(640, 360, seed=31)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES (%s, 'telegram', 'Failing Row', 600)", (self.FAIL_VIDEO,))
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES (%s, %s, 'video')", (self.STORED, self.FAIL_VIDEO))
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs (id, action, state, payload, result,"
                " created_at, updated_at)"
                " VALUES ('job-seed', 'artwork_generate', 'running', '{}', '{}', 1, 1)")
            self.conn.execute("DROP TRIGGER IF EXISTS step5_artwork_fail ON synced_files")
            self.conn.execute(
                "CREATE OR REPLACE FUNCTION step5_abort_artwork_update() RETURNS trigger"
                " AS $trg$ BEGIN RAISE EXCEPTION 'forced artwork update failure';"
                " END $trg$ LANGUAGE plpgsql")
            self.conn.execute(
                "CREATE TRIGGER step5_artwork_fail BEFORE UPDATE ON synced_files"
                " FOR EACH ROW WHEN (OLD.video_id = 'telegram:fail:1')"
                " EXECUTE FUNCTION step5_abort_artwork_update()")

    def _row(self):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s", (self.STORED,)).fetchone()

    def _generate(self, job_id="job-sqlfail", *, extract_ok=True, placeholder_bytes=None):
        import sync.duplicate_job_external_handlers as handlers

        def fake_extract(extract, source_url, target, *, offset=None, timeout=None):
            if not extract_ok:
                return False, "ffmpeg failed"
            Path(target).write_bytes(self.frame)
            return True, ""

        def fake_placeholder(dest, **_kwargs):
            Path(dest).write_bytes(placeholder_bytes or self.frame)
            return True

        patches = [
            mock.patch.object(handlers, "_artwork_destination",
                              return_value=(self.dest, self.STORED)),
            mock.patch.object(handlers, "_artwork_api_base",
                              return_value="http://resolver:8090/admin"),
            mock.patch.object(handlers, "_artwork_variant", return_value=None),
            mock.patch.object(handlers, "_artwork_already_valid", return_value=False),
            mock.patch.object(handlers, "_extract_artwork_frame", side_effect=fake_extract),
            mock.patch.object(handlers, "_prewarm_artwork_derivatives"),
        ]
        if not extract_ok:
            patches.append(mock.patch.object(handlers, "_artwork_thumbnail_fallback",
                                             return_value="missing"))
            patches.append(mock.patch("common.artwork_placeholder.write_placeholder_artwork",
                                      side_effect=fake_placeholder))
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            if len(patches) > 6:
                with patches[6], patches[7]:
                    return handlers._action_artwork_generate(
                        self.conn, job_id, {"video_id": self.FAIL_VIDEO},
                        self.media_dir, None)
            return handlers._action_artwork_generate(
                self.conn, job_id, {"video_id": self.FAIL_VIDEO}, self.media_dir, None)

    def test_a_caught_provenance_error_keeps_the_caller_transaction_usable(self):
        import sync.duplicate_job_external_handlers as handlers

        self.conn.execute("SELECT 1")  # the caller's transaction starts here
        self.conn.execute(
            "INSERT INTO videos (id, provider, title)"
            " VALUES ('telegram:early:1', 'telegram', 'Earlier Change')")

        handlers._record_generated_artwork_metadata(  # swallows the SQL error by design
            self.conn, self.dest, self.STORED, self.FAIL_VIDEO,
            ARTWORK_SOURCE_GENERATED_FRAME)

        self.assertEqual(  # an aborted transaction would raise here
            self.conn.execute("SELECT title FROM videos WHERE id='telegram:early:1'"
                              " ").fetchone()[0],
            "Earlier Change", "the caught error must not undo the caller's earlier work")
        self.conn.execute(
            "UPDATE video_duplicate_jobs SET state='done' WHERE id='job-seed'")
        self.conn.commit()
        self.assertEqual(self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id='job-seed'").fetchone()[0], "done")
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "the failed provenance statement itself stays rolled back")

    def test_the_transaction_owner_can_still_roll_the_whole_unit_back(self):
        import sync.duplicate_job_external_handlers as handlers

        self.conn.execute("SELECT 1")
        self.conn.execute(
            "INSERT INTO videos (id, provider, title)"
            " VALUES ('telegram:early:2', 'telegram', 'Doomed')")
        handlers._record_generated_artwork_metadata(
            self.conn, self.dest, self.STORED, self.FAIL_VIDEO,
            ARTWORK_SOURCE_GENERATED_FRAME)
        self.conn.rollback()

        self.assertIsNone(self.conn.execute(
            "SELECT id FROM videos WHERE id='telegram:early:2'").fetchone(),
            "the caller keeps full commit/rollback control of its transaction")

    def test_a_connection_without_an_open_transaction_recovers(self):
        import sync.duplicate_job_external_handlers as handlers

        # setUp committed; nothing is open here. The helper's own failing UPDATE
        # opens a transaction that it must also end before returning.
        handlers._record_generated_artwork_metadata(
            self.conn, self.dest, self.STORED, self.FAIL_VIDEO,
            ARTWORK_SOURCE_GENERATED_FRAME)

        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)

    def test_generation_finishes_and_records_its_result_after_a_metadata_error(self):
        result, success = self._generate(job_id="job-seed")

        self.assertTrue(success, result)
        self.conn.execute(  # the worker writes completion on the same connection
            "UPDATE video_duplicate_jobs SET result='{\"ok\": true}' WHERE id='job-seed'")
        self.conn.commit()
        self.assertEqual(self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id='job-seed'").fetchone()[0],
            "running")  # only the result column changed; the row was still updatable
        self.assertEqual(self.dest.read_bytes(), self.frame,
                         "the published poster stays on disk")
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "provenance stays unknown until a write succeeds")

    def test_a_placeholder_publication_survives_a_metadata_error(self):
        result, success = self._generate(job_id="job-seed", extract_ok=False)

        self.assertTrue(success, result)
        self.assertEqual(result["local_state"], "artwork_placeholder")
        self.conn.execute(
            "UPDATE video_duplicate_jobs SET state='done' WHERE id='job-seed'")
        self.conn.commit()
        self.assertEqual(self.dest.read_bytes(), self.frame)
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None))

    def test_audit_repair_survives_a_failed_metadata_write(self):
        from sync.duplicate_job_audit_repairs import _RepairTarget, _restore_artwork

        def download_image_if_missing(url, target, *, on_published=None):
            path = Path(target)
            if not path.exists():
                path.write_bytes(self.frame)
                if on_published is not None:
                    on_published()
            return True

        services = SimpleNamespace(
            thumbnail_urls=lambda url: (url, "http://resolver:8090" + url),
            download_image_if_missing=download_image_if_missing,
        )
        target = _RepairTarget(
            item={"video_id": self.FAIL_VIDEO},
            artwork_paths=[(self.STORED, self.dest)],
            repair_artwork=True,
            thumbnail_url="/admin/api/thumb?provider=telegram&ref=-100%3A1%3A1",
        )
        self.conn.execute("SELECT 1")  # the repair runs inside the worker's transaction
        with mock.patch("resolver.artwork_derivatives.prewarm_file", return_value=0):
            self.assertEqual(_restore_artwork(self.conn, target, services), 1)

        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)
        self.conn.commit()
        self.assertEqual(self.dest.read_bytes(), self.frame,
                         "the restored bytes stay even though metadata failed")


class ReplacementRecordingFailureTests(PgTestCase):
    """R2: a replacement whose provenance UPDATE fails must not leave the
    replaced file's claim describing the new file's bytes.

    The failure is a real SQL error (a trigger aborting the UPDATE) and the row
    starts from a non-empty published claim, so the forbidden end state is
    "new bytes on disk + old claim in the row".
    """

    VIDEO_ID = "telegram:72:1"
    STORED = "adult/telegram/telegram_72_1.jpg"

    def setUp(self):
        super().setUp()
        # A trigger leaked by an earlier run must not abort this setUp's claim.
        self.conn.execute("DROP TRIGGER IF EXISTS r2_artwork_fail ON synced_files")
        self.addCleanup(self._drop_leaked_trigger)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        (self.media_dir / "adult" / "telegram").mkdir(parents=True)
        self.dest = self.media_dir / "adult" / "telegram" / "telegram_72_1.jpg"
        self.preview = _jpeg_bytes(320, 180, seed=51)
        self.frame = _jpeg_bytes(640, 360, seed=52)
        self.dest.write_bytes(self.preview)
        self.neighbour_marker = (ARTWORK_SOURCE_SCENE_POSTER, "b" * 64, 10, 20)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES (%s, 'telegram', 'Stale Claim', 600)", (self.VIDEO_ID,))
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('telegram:72:2', 'telegram', 'Neighbour', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES (%s, %s, 'video')", (self.STORED, self.VIDEO_ID))
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('adult/telegram/neighbour.jpg', 'telegram:72:2', 'video')")
        from sync.artwork_metadata import record_artwork_metadata

        record_artwork_metadata(
            self.conn, stored_path=self.STORED, video_id=self.VIDEO_ID,
            source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, data=self.preview)
        self.conn.execute(
            "UPDATE synced_files SET artwork_source='scene_poster',"
            " artwork_sha256=%s, artwork_width=10, artwork_height=20"
            " WHERE file_path = 'adult/telegram/neighbour.jpg'", ("b" * 64,))
        self.conn.commit()
        self.marker = self._row()
        self.assertEqual(self.marker[0], ARTWORK_SOURCE_TELEGRAM_PREVIEW,
                         "the regression needs a non-empty old metadata claim")

    def _drop_leaked_trigger(self):
        try:
            self.conn.rollback()  # an errored test may leave an aborted transaction
        except Exception:
            pass
        self.conn.execute("DROP TRIGGER IF EXISTS r2_artwork_fail ON synced_files")

    def _arm_sql_failure_trigger(self):
        """A real SQL error that aborts every UPDATE of the claimed row."""
        self.conn.execute(
            "CREATE OR REPLACE FUNCTION r2_abort_artwork_update() RETURNS trigger"
            " AS $trg$ BEGIN RAISE EXCEPTION 'forced artwork update failure';"
            " END $trg$ LANGUAGE plpgsql")
        self.conn.execute(
            "CREATE TRIGGER r2_artwork_fail BEFORE UPDATE ON synced_files"
            " FOR EACH ROW WHEN (OLD.video_id = 'telegram:72:1')"
            " EXECUTE FUNCTION r2_abort_artwork_update()")

    def _row(self):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s AND video_id = %s",
            (self.STORED, self.VIDEO_ID)).fetchone()

    def _neighbour_row(self):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = 'adult/telegram/neighbour.jpg'").fetchone()

    def _run_generate(self, *, extract_ok=True, placeholder_writer=None):
        import sync.duplicate_job_external_handlers as handlers

        def fake_extract(extract, source_url, target, *, offset=None, timeout=None):
            if not extract_ok:
                return False, "ffmpeg failed"
            Path(target).write_bytes(self.frame)
            return True, ""

        patches = [
            mock.patch.object(handlers, "_artwork_destination",
                              return_value=(self.dest, self.STORED)),
            mock.patch.object(handlers, "_artwork_api_base",
                              return_value="http://resolver:8090/admin"),
            mock.patch.object(handlers, "_artwork_variant", return_value=None),
            mock.patch.object(handlers, "_artwork_already_valid", return_value=False),
            mock.patch.object(handlers, "_extract_artwork_frame", side_effect=fake_extract),
            mock.patch.object(handlers, "_prewarm_artwork_derivatives"),
        ]
        if not extract_ok:
            patches.append(mock.patch.object(handlers, "_artwork_thumbnail_fallback",
                                             return_value="missing"))
            if placeholder_writer is not None:
                patches.append(mock.patch(
                    "common.artwork_placeholder.write_placeholder_artwork",
                    side_effect=placeholder_writer))
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            if len(patches) > 6:
                with patches[6], patches[7]:
                    return handlers._action_artwork_generate(
                        self.conn, "job-r2", {"video_id": self.VIDEO_ID},
                        self.media_dir, None)
            return handlers._action_artwork_generate(
                self.conn, "job-r2", {"video_id": self.VIDEO_ID}, self.media_dir, None)

    def _fail_a_replacement_recording(self):
        """Simulate a published frame whose provenance UPDATE then fails."""
        self.dest.write_bytes(self.frame)
        from sync.artwork_metadata import record_artwork_metadata

        return record_artwork_metadata(
            self.conn, stored_path=self.STORED, video_id=self.VIDEO_ID,
            source=ARTWORK_SOURCE_GENERATED_FRAME,
            data=self.frame, path=self.dest,
            previous_bytes=self.preview, published_bytes=self.frame)

    def test_frame_replacement_with_failed_metadata_does_not_keep_the_old_claim(self):
        self._arm_sql_failure_trigger()

        result, success = self._run_generate()

        self.assertTrue(success, result)
        self.assertFalse(
            self.dest.read_bytes() == self.frame and self._row() == self.marker,
            "forbidden state: the new frame's bytes under the replaced file's claim")
        self.assertEqual(self.dest.read_bytes(), self.preview,
                         "the replaced file comes back when the recording cannot be written")
        self.assertEqual(self._row(), self.marker,
                         "the claim that survived is true for the bytes that survived")

    def test_placeholder_replacement_with_failed_metadata_restores_the_old_file(self):
        self._arm_sql_failure_trigger()
        placeholder = _jpeg_bytes(640, 360, seed=53)

        def fake_placeholder(dest, **_kwargs):
            Path(dest).write_bytes(placeholder)
            return True

        result, success = self._run_generate(extract_ok=False,
                                             placeholder_writer=fake_placeholder)

        self.assertTrue(success, result)
        self.assertFalse(
            self.dest.read_bytes() == placeholder and self._row() == self.marker,
            "forbidden state: placeholder bytes under the replaced file's claim")
        self.assertEqual(self.dest.read_bytes(), self.preview)
        self.assertEqual(self._row(), self.marker)

    def test_the_correct_path_still_records_the_new_claim(self):
        # No trigger armed: the recording succeeds as it always did.
        result, success = self._run_generate()

        self.assertTrue(success, result)
        self.assertEqual(self.dest.read_bytes(), self.frame)
        self.assertEqual(self._row(),
                         _expect(ARTWORK_SOURCE_GENERATED_FRAME, self.frame, 640, 360))

    def test_neighbour_rows_and_later_queries_survive_the_repair(self):
        self._arm_sql_failure_trigger()

        _result, success = self._run_generate()

        self.assertTrue(success)
        self.assertEqual(self._neighbour_row(), self.neighbour_marker,
                         "another owner's claim is never touched by the repair")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM synced_files WHERE video_id = 'telegram:72:2'").fetchone()[0], 1,
            "a subsequent query on the same connection returns the repaired state")
        self.assertEqual(self._row(), self.marker)

    def test_caller_transaction_remains_usable_after_the_repair(self):
        self._arm_sql_failure_trigger()
        self.conn.execute("SELECT 1")  # the caller's transaction starts here
        self.conn.execute(
            "INSERT INTO videos (id, provider, title)"
            " VALUES ('telegram:early:72', 'telegram', 'Earlier Change')")

        self.assertFalse(self._fail_a_replacement_recording())

        self.assertEqual(  # an aborted transaction would raise here
            self.conn.execute(
                "SELECT title FROM videos WHERE id='telegram:early:72'").fetchone()[0],
            "Earlier Change",
            "the caught error must not undo the caller's earlier work")
        self.assertEqual(self.dest.read_bytes(), self.preview)
        self.assertEqual(self._row(), self.marker)
        self.conn.rollback()

    def test_the_caller_can_still_roll_the_whole_unit_back(self):
        """External rollback: the disk-side restore survives it."""
        self._arm_sql_failure_trigger()
        self.conn.execute("SELECT 1")

        self.assertFalse(self._fail_a_replacement_recording())
        self.conn.rollback()

        self.assertEqual(self.dest.read_bytes(), self.preview,
                         "the disk-side restore survives the caller's rollback")
        self.assertEqual(self._row(), self.marker,
                         "the rolled-back claim matches the restored file")

    def test_a_connection_without_an_open_transaction_recovers(self):
        self._arm_sql_failure_trigger()

        self.assertFalse(self._fail_a_replacement_recording())

        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)
        self.assertEqual(self.dest.read_bytes(), self.preview)
        self.assertEqual(self._row(), self.marker)


class AbsentPathAndSwapRepairTests(PgTestCase):
    """R2's absent-path publications and parallel swaps.

    The trigger aborts provenance writes but lets through the writes that clear
    a claim to unknown (the repair's invalidation) and a rival publisher's own
    scene_poster recording.
    """

    VIDEO_ID = "telegram:73:1"
    STORED = "telegram_73_1.jpg"  # write_media_files keys on the bare file name

    def setUp(self):
        super().setUp()
        self.conn.execute("DROP TRIGGER IF EXISTS r2b_artwork_fail ON synced_files")
        self.addCleanup(self._drop_leaked_trigger)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_dir = Path(self.temp.name)
        self.dest = self.media_dir / self.STORED
        self.preview = _jpeg_bytes(400, 300, seed=61)
        self.frame = _jpeg_bytes(640, 360, seed=64)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, thumbnail)"
                " VALUES (%s, 'telegram', 'Swap Claim', 600,"
                " '/admin/api/thumb?provider=telegram&ref=-100%%3A73%%3A1')",
                (self.VIDEO_ID,))
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES (%s, %s, 'video')", (self.STORED, self.VIDEO_ID))
        from sync.artwork_metadata import record_artwork_metadata

        record_artwork_metadata(
            self.conn, stored_path=self.STORED, video_id=self.VIDEO_ID,
            source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, data=self.preview)
        self.conn.commit()
        self.marker = self._row()
        self.assertEqual(self.marker[0], ARTWORK_SOURCE_TELEGRAM_PREVIEW)

    def _drop_leaked_trigger(self):
        try:
            self.conn.rollback()  # an errored test may leave an aborted transaction
        except Exception:
            pass
        self.conn.execute("DROP TRIGGER IF EXISTS r2b_artwork_fail ON synced_files")

    def _arm_sparing_trigger(self):
        self.conn.execute(
            "CREATE OR REPLACE FUNCTION r2b_abort_artwork_update() RETURNS trigger"
            " AS $trg$ BEGIN RAISE EXCEPTION 'forced artwork update failure';"
            " END $trg$ LANGUAGE plpgsql")
        # Fires only when a provenance write changes the claim's bytes or
        # source label: register_media_file's upsert (unchanged claim), the
        # repair's clear to unknown and a rival's scene_poster recording pass.
        self.conn.execute(
            "CREATE TRIGGER r2b_artwork_fail BEFORE UPDATE ON synced_files"
            " FOR EACH ROW WHEN (OLD.video_id = 'telegram:73:1'"
            " AND NEW.artwork_source NOT IN ('unknown', 'scene_poster')"
            " AND (NEW.artwork_sha256 IS DISTINCT FROM OLD.artwork_sha256"
            "      OR NEW.artwork_source IS DISTINCT FROM OLD.artwork_source))"
            " EXECUTE FUNCTION r2b_abort_artwork_update()")

    def _row(self):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s AND video_id = %s",
            (self.STORED, self.VIDEO_ID)).fetchone()

    def _prepared(self):
        return {"comp_id": self.VIDEO_ID, "jpg_file": self.dest,
                "thumb_url": ("http://resolver:8090/admin/api/thumb"
                              "?provider=telegram&ref=-100%3A73%3A1"),
                "genres": set()}

    def test_download_with_failed_metadata_clears_the_stale_claim(self):
        from sync.video_persistence import write_media_files

        published = _jpeg_bytes(500, 300, seed=62)
        self._arm_sparing_trigger()

        def publish(url, path):
            Path(path).write_bytes(published)
            return True

        services = SimpleNamespace(download_image=publish, time_fn=lambda: 1700000000.0)
        write_media_files(services, self._prepared(), self.conn, commit=True)

        self.assertEqual(self.dest.read_bytes(), published)
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "the stale claim is cleared and committed with the batch")

    def test_thumbnail_fallback_with_failed_metadata_clears_the_stale_claim(self):
        import sync.duplicate_job_external_handlers as handlers

        published = _jpeg_bytes(400, 300, seed=63)
        self._arm_sparing_trigger()

        with mock.patch.object(handlers, "_core", SimpleNamespace(
                os=mock.Mock(getenv=lambda key, default=None: default),
                time=mock.Mock())), \
                mock.patch.object(handlers, "_thumbnail_http_get", return_value=published):
            outcome = handlers._artwork_thumbnail_fallback(
                self.conn, self.VIDEO_ID, self.dest, stored_path=self.STORED)

        self.assertEqual(outcome, "stored")
        self.assertEqual(self.dest.read_bytes(), published)
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None))

    def test_record_level_absent_path_failure_invalidates_the_claim(self):
        from sync.artwork_metadata import record_artwork_metadata

        self._arm_sparing_trigger()

        updated = record_artwork_metadata(
            self.conn, stored_path=self.STORED, video_id=self.VIDEO_ID,
            source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, data=self.frame, path=self.dest)

        self.assertFalse(updated, "the failed write reports it did not update the row")
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "the stale claim is cleared inside the helper's own boundary")
        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)

    def test_a_failed_download_leaves_the_row_reset_not_false(self):
        from sync.video_persistence import write_media_files

        self._arm_sparing_trigger()
        services = SimpleNamespace(download_image=lambda url, path: False,
                                   time_fn=lambda: 1700000000.0)
        write_media_files(services, self._prepared(), self.conn, commit=True)

        self.assertFalse(self.dest.exists())
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "an absent path never keeps a claim to bytes it does not hold")

    def _generate_with_prewarm_hook(self, hook):
        import sync.duplicate_job_external_handlers as handlers

        def fake_extract(extract, source_url, target, *, offset=None, timeout=None):
            Path(target).write_bytes(self.frame)
            return True, ""

        with mock.patch.object(handlers, "_artwork_destination",
                               return_value=(self.dest, self.STORED)), \
                mock.patch.object(handlers, "_artwork_api_base",
                                  return_value="http://resolver:8090/admin"), \
                mock.patch.object(handlers, "_artwork_variant", return_value=None), \
                mock.patch.object(handlers, "_artwork_already_valid", return_value=False), \
                mock.patch.object(handlers, "_extract_artwork_frame",
                                  side_effect=fake_extract), \
                mock.patch.object(handlers, "_prewarm_artwork_derivatives", side_effect=hook):
            return handlers._action_artwork_generate(
                self.conn, "job-r2-swap", {"video_id": self.VIDEO_ID},
                self.media_dir, None)

    def test_an_unrecorded_rival_swap_keeps_the_rival_file_and_clears_the_claim(self):
        rival = _jpeg_bytes(400, 300, seed=65)
        self._arm_sparing_trigger()

        def rival_prewarm(dest):
            Path(dest).write_bytes(rival)  # a rival replaces the published frame

        result, success = self._generate_with_prewarm_hook(rival_prewarm)

        self.assertTrue(success, result)
        self.assertEqual(self.dest.read_bytes(), rival,
                         "the rival's file is never overwritten by the repair")
        self.assertEqual(self._row(), (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "no authorship could be confirmed, so the stale claim is cleared")

    def test_a_recorded_rival_swap_is_left_untouched(self):
        from sync.artwork_metadata import record_artwork_metadata

        rival = _jpeg_bytes(400, 300, seed=66)
        self._arm_sparing_trigger()

        def rival_prewarm(dest):
            Path(dest).write_bytes(rival)
            record_artwork_metadata(
                self.conn, stored_path=self.STORED, video_id=self.VIDEO_ID,
                source=ARTWORK_SOURCE_SCENE_POSTER, data=rival)

        result, success = self._generate_with_prewarm_hook(rival_prewarm)

        self.assertTrue(success, result)
        self.assertEqual(self.dest.read_bytes(), rival)
        self.assertEqual(self._row(), _expect(ARTWORK_SOURCE_SCENE_POSTER, rival, 400, 300),
                         "the rival's recorded claim stays true; the repair touches nothing")


if __name__ == "__main__":
    unittest.main()
