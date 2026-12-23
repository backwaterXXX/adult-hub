"""Provenance helper: byte-derived metadata, URL labels and row-keyed writes."""

import hashlib
import io
import unittest
from pathlib import Path
from unittest import mock

from pg_helper import PgTestCase

from sync.artwork_metadata import (
    ARTWORK_SOURCE_GENERATED_FRAME,
    ARTWORK_SOURCE_SCENE_POSTER,
    ARTWORK_SOURCE_TELEGRAM_PREVIEW,
    ARTWORK_SOURCE_UNKNOWN,
    artwork_metadata_from_bytes,
    download_source_for_url,
    is_telegram_preview_url,
    record_artwork_metadata,
)


def _jpeg_bytes(width: int = 320, height: int = 180) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), (10, (width * 7) % 256, (height * 3) % 256))
    image.putpixel((0, 0), (200, 30, 90))
    image.putpixel((width - 1, height - 1), (40, 220, (width + height) % 256))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


class BytesMetadataTests(unittest.TestCase):
    def test_hash_and_both_dimensions_come_from_the_final_bytes(self):
        data = _jpeg_bytes(320, 180)

        metadata = artwork_metadata_from_bytes(data)

        self.assertEqual(metadata, {
            "sha256": hashlib.sha256(data).hexdigest(),
            "width": 320,
            "height": 180,
        })

    def test_undecodable_or_empty_bytes_have_no_metadata(self):
        self.assertIsNone(artwork_metadata_from_bytes(b"not-an-image"))
        self.assertIsNone(artwork_metadata_from_bytes(b""))
        self.assertIsNone(artwork_metadata_from_bytes(None))

    def test_a_png_is_measured_like_any_other_final_file(self):
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (64, 48), (10, 200, 30)).save(buffer, "PNG")
        data = buffer.getvalue()

        metadata = artwork_metadata_from_bytes(data)

        self.assertEqual((metadata["width"], metadata["height"]), (64, 48))
        self.assertEqual(metadata["sha256"], hashlib.sha256(data).hexdigest())


class UrlLabelTests(unittest.TestCase):
    def test_only_the_telegram_preview_proxy_is_a_preview(self):
        self.assertTrue(is_telegram_preview_url(
            "http://resolver:8090/admin/api/thumb?provider=telegram&ref=-100%3A1%3A2"))
        self.assertTrue(is_telegram_preview_url(
            "/admin/api/thumb?provider=telegram&video_id=telegram%3A1%3A2"))
        self.assertFalse(is_telegram_preview_url(
            "http://resolver:8090/admin/api/thumb?provider=stashdb"))
        self.assertFalse(is_telegram_preview_url(
            "https://cdn.example.test/poster.jpg"))
        self.assertFalse(is_telegram_preview_url(""))
        self.assertFalse(is_telegram_preview_url(None))

    def test_download_source_never_infers_the_provider_from_an_external_url(self):
        self.assertEqual(
            download_source_for_url("https://cdn.example.test/telegram-ish.jpg"),
            ARTWORK_SOURCE_UNKNOWN)
        self.assertEqual(
            download_source_for_url("http://resolver:8090/admin/api/thumb?provider=telegram"),
            ARTWORK_SOURCE_TELEGRAM_PREVIEW)

    def test_no_published_label_claims_a_frame_percentage(self):
        self.assertEqual(ARTWORK_SOURCE_GENERATED_FRAME, "generated_frame")
        from sync.artwork_metadata import ARTWORK_SOURCES
        self.assertEqual(len(ARTWORK_SOURCES), 4)
        for label in ARTWORK_SOURCES:
            with self.subTest(label=label):
                self.assertNotIn("pct", label)
                self.assertNotIn("%", label)


class RecordMetadataTests(PgTestCase):
    def setUp(self):
        super().setUp()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('prov:1', 'telegram', 'Provenance One', 600)")
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('prov:2', 'telegram', 'Provenance Two', 600)")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('adult/telegram/prov-1.jpg', 'prov:1', 'video')")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category)"
                " VALUES ('adult/telegram/prov-2.jpg', 'prov:2', 'video')")

    def _row(self, file_path: str):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s", (file_path,)).fetchone()

    def test_all_four_columns_are_written_for_the_keyed_row(self):
        data = _jpeg_bytes(400, 225)

        updated = record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
            source=ARTWORK_SOURCE_SCENE_POSTER, data=data)
        self.conn.commit()

        self.assertTrue(updated)
        self.assertEqual(self._row("adult/telegram/prov-1.jpg"),
                         (ARTWORK_SOURCE_SCENE_POSTER, hashlib.sha256(data).hexdigest(),
                          400, 225))

    def test_the_write_is_keyed_on_the_bound_video_id(self):
        """A path rebound to another video must not receive this write."""
        record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
            source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, data=_jpeg_bytes(110, 60))
        self.conn.commit()

        record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="other:9",
            source=ARTWORK_SOURCE_SCENE_POSTER, data=_jpeg_bytes())
        self.conn.commit()

        self.assertEqual(self._row("adult/telegram/prov-1.jpg")[0],
                         ARTWORK_SOURCE_TELEGRAM_PREVIEW)

    def test_an_unknown_source_label_falls_back_to_unknown(self):
        data = _jpeg_bytes(800, 600)

        record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
            source="generated_frame_90pct", data=data)
        self.conn.commit()

        self.assertEqual(self._row("adult/telegram/prov-1.jpg"),
                         (ARTWORK_SOURCE_UNKNOWN, hashlib.sha256(data).hexdigest(),
                          800, 600))

    def test_undecodable_replacement_clears_the_row(self):
        record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
            source=ARTWORK_SOURCE_GENERATED_FRAME, data=_jpeg_bytes())
        self.conn.commit()

        record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
            source=ARTWORK_SOURCE_SCENE_POSTER, data=b"corrupted")
        self.conn.commit()

        self.assertEqual(self._row("adult/telegram/prov-1.jpg"),
                         (ARTWORK_SOURCE_UNKNOWN, None, None, None))

    def test_bytes_are_read_from_the_published_path(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prov-1.jpg"
            data = _jpeg_bytes(100, 50)
            path.write_bytes(data)

            record_artwork_metadata(
                self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
                source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, path=path)
            self.conn.commit()

            self.assertEqual(self._row("adult/telegram/prov-1.jpg"),
                             (ARTWORK_SOURCE_TELEGRAM_PREVIEW,
                              hashlib.sha256(data).hexdigest(), 100, 50))

    def test_a_symlinked_target_is_not_read(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / "real.jpg"
            real.write_bytes(_jpeg_bytes(100, 50))
            link = Path(directory) / "link.jpg"
            link.symlink_to(real)

            record_artwork_metadata(
                self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
                source=ARTWORK_SOURCE_SCENE_POSTER, path=link)
            self.conn.commit()

            self.assertEqual(self._row("adult/telegram/prov-1.jpg"),
                             (ARTWORK_SOURCE_UNKNOWN, None, None, None))

    def test_an_open_caller_transaction_is_not_committed(self):
        self.conn.execute("SELECT 1")  # open a caller transaction first

        record_artwork_metadata(
            self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
            source=ARTWORK_SOURCE_TELEGRAM_PREVIEW, data=_jpeg_bytes())

        self.assertTrue(self.conn.in_transaction,
                        "the helper must not commit a transaction it did not open")
        self.conn.rollback()

        self.assertEqual(self._row("adult/telegram/prov-1.jpg"),
                         (ARTWORK_SOURCE_UNKNOWN, None, None, None),
                         "the provenance write rolls back with the caller's transaction")

    def test_the_statement_carries_all_five_parameters(self):
        data = _jpeg_bytes(120, 60)

        with mock.patch.object(self.conn, "execute",
                               wraps=self.conn.execute) as execute:
            record_artwork_metadata(
                self.conn, stored_path="adult/telegram/prov-1.jpg", video_id="prov:1",
                source=ARTWORK_SOURCE_GENERATED_FRAME, data=data)
        sql, params = execute.call_args.args
        self.assertIn("UPDATE synced_files", sql)
        self.assertIn("WHERE file_path = %s AND video_id = %s", sql)
        self.assertEqual(params[0], ARTWORK_SOURCE_GENERATED_FRAME)
        self.assertEqual(params[1], hashlib.sha256(data).hexdigest())
        self.assertEqual(params[2:4], (120, 60))
        self.assertEqual(params[4:], ("adult/telegram/prov-1.jpg", "prov:1"))
        self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
