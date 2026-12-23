import json
import hashlib
import io
import tempfile
import unittest
from pathlib import Path


from pg_helper import PgTestCase
from sync.category_mapping import map_categories
from common.performers import prune_redundant_performers
from sync.data_migrations import (
    CATEGORY_MAPPING_VERSION,
    REDUNDANT_PERFORMERS_VERSION,
    DataMigrationServices,
    _cleanup_unregistered_legacy_streams,
    _legacy_stream_video_id_from_url,
    _resolve_default_services,
    migrate_categories,
    migrate_redundant_performers,
    migrate_synced_files,
)
from sync.media_files import resolve_media_path, stable_media_basename


def _jpeg_bytes(width: int = 320, height: int = 180, seed: int = 0) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), ((seed * 37) % 256, 40, 200))
    image.putpixel((0, 0), (255, (seed * 13) % 256, (seed * 7) % 256))
    image.putpixel((width - 1, height - 1), ((seed + 90) % 256, 255, (seed + 30) % 256))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


class TestDataMigrations(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.media = self.root / "media"
        self.media.mkdir()

        self.services = DataMigrationServices(
            logger=type("DummyLogger", (), {
                "debug": lambda *a, **k: None,
                "info": lambda *a, **k: None,
                "warning": lambda *a, **k: None,
                "error": lambda *a, **k: None,
            })(),
            resolve_media_path=resolve_media_path,
            stable_media_basename=stable_media_basename,
            map_categories=map_categories,
            prune_redundant_performers=prune_redundant_performers,
            resolver_public_urls=("http://resolver",),
        )

    def test_resolve_default_services(self):
        resolved = _resolve_default_services(None)
        self.assertIsNotNone(resolved.logger)
        self.assertTrue(callable(resolved.resolve_media_path))
        self.assertTrue(callable(resolved.stable_media_basename))
        self.assertTrue(callable(resolved.map_categories))
        self.assertTrue(callable(resolved.prune_redundant_performers))

    def test_migrate_synced_files_does_not_create_stream_files(self):
        migrate_synced_files(self.conn, self.media, services=self.services)
        self.assertEqual(list(self.media.glob("*.strm")), [])

    def test_migrate_synced_files_renames_legacy_files(self):
        vid_id = "sample:video1"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Old Name"

        # Insert record into videos and synced_files
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title) VALUES (%s, %s, %s)",
                (vid_id, "sample", "Legacy Old Name"),
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at) VALUES (%s, %s, %s, %s)",
                (f"{legacy_base}.strm", vid_id, "solo", 1700000000),
            )

        (self.media / f"{legacy_base}.strm").write_text(
            f"http://resolver/admin/play/{vid_id}/stream\n", encoding="utf-8")
        (self.media / f"{legacy_base}.jpg").write_bytes(b"image")

        migrate_synced_files(self.conn, self.media, services=self.services)

        self.assertFalse((self.media / f"{legacy_base}.strm").exists())
        self.assertFalse((self.media / f"{legacy_base}.jpg").exists())

        self.assertTrue((self.media / f"{stable_base}.jpg").exists())
        self.assertFalse((self.media / f"{stable_base}.strm").exists())

        row = self.conn.execute("SELECT file_path FROM synced_files WHERE video_id = %s", (vid_id,)).fetchone()
        self.assertEqual(row[0], f"{stable_base}.jpg")

    def test_a_renamed_poster_keeps_its_recorded_provenance(self):
        vid_id = "sample:video2"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Provenance"

        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title) VALUES (%s, %s, %s)",
                (vid_id, "sample", legacy_base),
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at) VALUES (%s, %s, %s, %s)",
                (f"{legacy_base}.strm", vid_id, "solo", 1700000000),
            )
            self.conn.execute(
                "UPDATE synced_files SET artwork_source = 'telegram_preview',"
                " artwork_sha256 = %s, artwork_width = 640, artwork_height = 360"
                " WHERE file_path = %s",
                ("c" * 64, f"{legacy_base}.strm"),
            )

        (self.media / f"{legacy_base}.strm").write_text(
            f"http://resolver/admin/play/{vid_id}/stream\n", encoding="utf-8")
        (self.media / f"{legacy_base}.jpg").write_bytes(b"image")

        migrate_synced_files(self.conn, self.media, services=self.services)

        row = self.conn.execute(
            "SELECT file_path, artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE video_id = %s", (vid_id,)).fetchone()
        self.assertEqual(row[0], f"{stable_base}.jpg")
        self.assertEqual(row[1:], ("telegram_preview", "c" * 64, 640, 360),
                         "renaming the path must not lose or reset the bytes it still holds")

    def _seed_legacy_row(self, vid_id, legacy_base, provenance):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title) VALUES (%s, %s, %s)",
                (vid_id, "sample", legacy_base),
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at)"
                " VALUES (%s, %s, %s, %s)",
                (f"{legacy_base}.strm", vid_id, "solo", 1700000000),
            )
            if provenance is not None:
                self.conn.execute(
                    "UPDATE synced_files SET artwork_source=%s, artwork_sha256=%s,"
                    " artwork_width=%s, artwork_height=%s WHERE file_path=%s",
                    (provenance[0], provenance[1], provenance[2], provenance[3],
                     f"{legacy_base}.strm"))
        (self.media / f"{legacy_base}.strm").write_text(
            f"http://resolver/admin/play/{vid_id}/stream\n", encoding="utf-8")

    def _row_for(self, file_path):
        return self.conn.execute(
            "SELECT artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s", (file_path,)).fetchone()

    def test_a_preexisting_target_image_earns_no_inherited_provenance(self):
        """Step 5 finding 1: the copy was skipped, so A's label must not move to B."""
        vid_id = "sample:video3"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Clash"
        a = _jpeg_bytes(320, 180, seed=3)
        b = _jpeg_bytes(400, 240, seed=4)
        self._seed_legacy_row(vid_id, legacy_base,
                              ("telegram_preview", hashlib.sha256(a).hexdigest(), 320, 180))
        (self.media / f"{legacy_base}.jpg").write_bytes(a)
        target = self.media / f"{stable_base}.jpg"
        target.write_bytes(b)  # another image occupies the path before the migration

        migrate_synced_files(self.conn, self.media, services=self.services)

        self.assertEqual(target.read_bytes(), b, "the migration must not overwrite B")
        self.assertEqual(self._row_for(target.name),
                         ("unknown", hashlib.sha256(b).hexdigest(), 400, 240),
                         "B keeps unknown origin plus its own measurements, not A's label")

    def test_identical_target_bytes_keep_the_recorded_provenance(self):
        vid_id = "sample:video4"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Twin"
        a = _jpeg_bytes(320, 180, seed=5)
        sha = hashlib.sha256(a).hexdigest()
        self._seed_legacy_row(vid_id, legacy_base, ("telegram_preview", sha, 320, 180))
        (self.media / f"{legacy_base}.jpg").write_bytes(a)
        (self.media / f"{stable_base}.jpg").write_bytes(a)  # same bytes already published

        migrate_synced_files(self.conn, self.media, services=self.services)

        self.assertEqual(self._row_for(f"{stable_base}.jpg"),
                         ("telegram_preview", sha, 320, 180),
                         "a hash match confirms the target holds A's bytes")

    def test_a_registered_target_row_keeps_its_own_provenance(self):
        vid_id = "sample:video5"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Registered"
        a = _jpeg_bytes(320, 180, seed=6)
        b = _jpeg_bytes(220, 124, seed=7)
        self._seed_legacy_row(vid_id, legacy_base,
                              ("telegram_preview", hashlib.sha256(a).hexdigest(), 320, 180))
        (self.media / f"{legacy_base}.jpg").write_bytes(a)
        with self.conn:
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at)"
                " VALUES (%s, %s, %s, %s)", (f"{stable_base}.jpg", vid_id, "video", 1700000100))
            self.conn.execute(
                "UPDATE synced_files SET artwork_source='scene_poster', artwork_sha256=%s,"
                " artwork_width=%s, artwork_height=%s WHERE file_path=%s",
                (hashlib.sha256(b).hexdigest(), 220, 124, f"{stable_base}.jpg"))
        (self.media / f"{stable_base}.jpg").write_bytes(b)

        migrate_synced_files(self.conn, self.media, services=self.services)

        self.assertEqual(self._row_for(f"{stable_base}.jpg"),
                         ("scene_poster", hashlib.sha256(b).hexdigest(), 220, 124),
                         "the registered target's own metadata is never overwritten")

    def test_copied_bytes_replace_the_targets_stale_provenance(self):
        """Step 5 finding R1: after a real copy the target row must describe A's bytes."""
        vid_id = "sample:video7"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Copy"
        a = _jpeg_bytes(320, 180, seed=8)
        b = _jpeg_bytes(400, 240, seed=9)
        sha_a = hashlib.sha256(a).hexdigest()
        self._seed_legacy_row(vid_id, legacy_base,
                              ("telegram_preview", sha_a, 320, 180))
        (self.media / f"{legacy_base}.jpg").write_bytes(a)
        with self.conn:
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at)"
                " VALUES (%s, %s, %s, %s)", (f"{stable_base}.jpg", vid_id, "video", 1700000100))
            self.conn.execute(
                "UPDATE synced_files SET artwork_source='scene_poster', artwork_sha256=%s,"
                " artwork_width=%s, artwork_height=%s WHERE file_path=%s",
                (hashlib.sha256(b).hexdigest(), 400, 240, f"{stable_base}.jpg"))
        # No target file on disk: the migration must actually copy A's bytes there.

        migrate_synced_files(self.conn, self.media, services=self.services)

        target = self.media / f"{stable_base}.jpg"
        self.assertEqual(target.read_bytes(), a,
                         "the copy must place A's bytes at the stable target path")
        row = self.conn.execute(
            "SELECT video_id, artwork_source, artwork_sha256, artwork_width, artwork_height"
            " FROM synced_files WHERE file_path = %s", (target.name,)).fetchone()
        self.assertEqual(row, (vid_id, "telegram_preview", sha_a, 320, 180),
                         "provenance must describe the copied bytes, not B's stale metadata")
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM synced_files WHERE file_path = %s",
                (f"{legacy_base}.strm",)).fetchone(),
            "the legacy entry must be removed after the copy")
        self.assertFalse((self.media / f"{legacy_base}.jpg").exists(),
                         "the legacy image must not survive the copy")

    def test_copied_bytes_without_legacy_metadata_clear_the_targets_stale_values(self):
        """A copy from a row without provenance must not leave B's label behind."""
        vid_id = "sample:video8"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Bare"
        a = _jpeg_bytes(320, 180, seed=10)
        b = _jpeg_bytes(400, 240, seed=11)
        self._seed_legacy_row(vid_id, legacy_base, None)
        (self.media / f"{legacy_base}.jpg").write_bytes(a)
        with self.conn:
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at)"
                " VALUES (%s, %s, %s, %s)", (f"{stable_base}.jpg", vid_id, "video", 1700000100))
            self.conn.execute(
                "UPDATE synced_files SET artwork_source='scene_poster', artwork_sha256=%s,"
                " artwork_width=%s, artwork_height=%s WHERE file_path=%s",
                (hashlib.sha256(b).hexdigest(), 400, 240, f"{stable_base}.jpg"))

        migrate_synced_files(self.conn, self.media, services=self.services)

        self.assertEqual((self.media / f"{stable_base}.jpg").read_bytes(), a)
        self.assertEqual(self._row_for(f"{stable_base}.jpg"), ("unknown", None, None, None),
                         "stale B values must give way to unknown/NULL after the copy")

    def test_a_migration_without_the_legacy_file_records_no_provenance(self):
        vid_id = "sample:video6"
        stable_base = stable_media_basename(vid_id)
        legacy_base = "Legacy Missing"
        self._seed_legacy_row(vid_id, legacy_base,
                              ("telegram_preview", "f" * 64, 320, 180))
        # No legacy .jpg on disk and no target file: nothing was ever confirmed.

        migrate_synced_files(self.conn, self.media, services=self.services)

        self.assertEqual(self._row_for(f"{stable_base}.jpg"),
                         ("unknown", None, None, None),
                         "provenance describing a missing file must not survive the rename")

    def test_migrate_categories_and_meta_tracking(self):
        vid_id = "sample:vid_cat"
        stable_base = stable_media_basename(vid_id)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, categories) VALUES (%s, %s, %s, %s)",
                (vid_id, "sample", "Muscle Stud", '["bareback", "solo"]'),
            )
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, created_at) VALUES (%s, %s, %s, %s)",
                (f"{stable_base}.jpg", vid_id, "bareback", 1700000000),
            )

        migrate_categories(self.conn, self.media, services=self.services, category_mapping_version=CATEGORY_MAPPING_VERSION)

        meta_ver = self.conn.execute("SELECT value FROM meta WHERE key = 'category_mapping_version'").fetchone()
        self.assertEqual(meta_ver[0], str(CATEGORY_MAPPING_VERSION))

        # Check DB update
        v_row = self.conn.execute("SELECT categories FROM videos WHERE id = %s", (vid_id,)).fetchone()
        cats = json.loads(v_row[0])
        self.assertIn("Bareback & Breeding", cats)

        # Check junction table
        junction = [r[0] for r in self.conn.execute("SELECT category FROM video_categories WHERE video_id = %s", (vid_id,)).fetchall()]
        self.assertIn("Bareback & Breeding", junction)


    def test_migrate_redundant_performers(self):
        vid_id = "sample:red_perf"
        # "Colombiano Alex Smith" is redundant when "Alex Smith" is present
        perfs = ["Colombiano Alex Smith", "Alex Smith"]
        with self.conn:
            self.conn.execute(
                """INSERT INTO videos (id, provider, title, slug, duration,
                                      performers, categories, tags, first_seen)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (vid_id, "sample", "Alex Smith", "slug", 600,
                 json.dumps(perfs), '["Solo"]', '["tag1"]', 1700000000),
            )
            # Create performer_bios table if needed and insert stopword
            self.conn.execute("CREATE TABLE IF NOT EXISTS performer_bios (name TEXT PRIMARY KEY)")
            self.conn.execute("INSERT INTO performer_bios (name) VALUES ('fucking')")
            self.conn.execute("INSERT INTO performer_bios (name) VALUES ('black')")
            self.conn.execute("INSERT INTO performer_bios (name) VALUES ('Jordan')")

        updated = migrate_redundant_performers(self.conn, self.media, services=self.services, redundant_performers_version=REDUNDANT_PERFORMERS_VERSION)
        self.assertEqual(updated, 1)

        # Stopword bio purged
        bio_row = self.conn.execute("SELECT 1 FROM performer_bios WHERE name = 'fucking'").fetchone()
        self.assertIsNone(bio_row)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM performer_bios WHERE name = 'black'").fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM performer_bios WHERE name = 'Jordan'").fetchone())

        # Video performers pruned to just Alex Smith
        v_row = self.conn.execute("SELECT performers FROM videos WHERE id = %s", (vid_id,)).fetchone()
        self.assertEqual(json.loads(v_row[0]), ["Alex Smith"])

        # Running again should skip due to meta version
        self.assertEqual(migrate_redundant_performers(self.conn, self.media, services=self.services, redundant_performers_version=REDUNDANT_PERFORMERS_VERSION), 0)

    def test_performer_cleanup_never_empties_a_cast(self):
        """A cast of untidy names is still a cast: the cleanup must not erase it."""
        vid_id = "sample:only_junk"
        with self.conn:
            self.conn.execute(
                """INSERT INTO videos (id, provider, title, slug, duration,
                                      performers, categories, tags, first_seen)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (vid_id, "sample", "Andolini XXL", "slug", 600,
                 json.dumps(["Andolini XXL"]), '["Solo"]', '["tag1"]', 1700000000),
            )

        migrate_redundant_performers(self.conn, self.media, services=self.services,
                                     redundant_performers_version=REDUNDANT_PERFORMERS_VERSION)

        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                               (vid_id,)).fetchone()
        self.assertEqual(json.loads(row[0]), ["Andolini XXL"],
                          "the film keeps the name it had")

    def test_performer_cleanup_keeps_a_name_the_catalogue_holds(self):
        """The validator guessed wrong: the catalogue knows this person exists."""
        vid_id = "sample:catalog_name"
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                " VALUES ('stashdb:xxl', 'stashdb', 'xxl', 'Jack XXL', TRUE)"
                " ON CONFLICT (id) DO NOTHING"
            )
            self.conn.execute(
                """INSERT INTO videos (id, provider, title, slug, duration,
                                      performers, categories, tags, first_seen)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (vid_id, "sample", "Some Scene", "slug", 600,
                 json.dumps(["Jack XXL", "fucking"]), '["Solo"]', '["tag1"]', 1700000000),
            )

        migrate_redundant_performers(self.conn, self.media, services=self.services,
                                     redundant_performers_version=REDUNDANT_PERFORMERS_VERSION)

        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                               (vid_id,)).fetchone()
        self.assertEqual(json.loads(row[0]), ["Jack XXL"],
                          "the catalogue name stays, the stopword goes")

    def test_break_alias_cycles_and_flatten(self):
        from sync.data_migrations import break_alias_cycles_and_flatten

        with self.conn:
            self.conn.execute("CREATE TABLE IF NOT EXISTS performer_aliases (alias TEXT PRIMARY KEY, canonical TEXT NOT NULL)")
            # 2-cycle
            self.conn.execute("INSERT INTO performer_aliases (alias, canonical) VALUES ('apolo adri', 'Apolo Adrii') ON CONFLICT (alias) DO UPDATE SET canonical=EXCLUDED.canonical")
            self.conn.execute("INSERT INTO performer_aliases (alias, canonical) VALUES ('apolo adrii', 'Apolo Adri') ON CONFLICT (alias) DO UPDATE SET canonical=EXCLUDED.canonical")
            # chain: a -> b -> c
            self.conn.execute("INSERT INTO performer_aliases (alias, canonical) VALUES ('apolo a', 'Apolo Adri') ON CONFLICT (alias) DO UPDATE SET canonical=EXCLUDED.canonical")
            # self-reference
            self.conn.execute("INSERT INTO performer_aliases (alias, canonical) VALUES ('samuel', 'Samuel') ON CONFLICT (alias) DO UPDATE SET canonical=EXCLUDED.canonical")

        broken, flattened = break_alias_cycles_and_flatten(self.conn)
        self.assertGreaterEqual(broken, 1)

        # Self-reference gone
        self.assertIsNone(self.conn.execute("SELECT 1 FROM performer_aliases WHERE alias = 'samuel' AND canonical = 'Samuel'").fetchone())

        # Cycle broken: apolo adri -> Apolo Adrii exists, reverse deleted
        rows = dict(self.conn.execute("SELECT alias, canonical FROM performer_aliases").fetchall())
        self.assertEqual(rows.get("apolo adri"), "Apolo Adrii")
        self.assertNotIn("apolo adrii", rows)
        # Chain flattened: apolo a points directly to Apolo Adrii
        self.assertEqual(rows.get("apolo a"), "Apolo Adrii")


class LegacyStreamRetirementTests(PgTestCase):
    """Retiring .strm pointers must survive a single malformed file."""

    RESOLVER_URLS = ("https://adult.example.test",)

    def test_an_out_of_range_port_never_matches_the_resolver(self):
        self.assertIsNone(_legacy_stream_video_id_from_url(
            "http://host:99999/admin/play/telegram:a:1:1/stream", self.RESOLVER_URLS))
        self.assertIsNone(_legacy_stream_video_id_from_url(
            "https://adult.example.test:99999/admin/play/telegram:a:1:1/stream", self.RESOLVER_URLS))

    def test_a_matching_pointer_is_still_recognized(self):
        self.assertEqual(
            _legacy_stream_video_id_from_url(
                "https://adult.example.test/admin/play/telegram%3Aa%3A1%3A1/stream?mode=proxy",
                self.RESOLVER_URLS,
            ),
            "telegram:a:1:1",
        )

    def test_one_broken_pointer_does_not_abort_the_sweep(self):
        import logging

        media = Path(self.temp_media())
        (media / "good.strm").write_text(
            "https://adult.example.test/admin/play/telegram%3Aa%3A1%3A1/stream?mode=proxy\n")
        (media / "broken.strm").write_text("http://host:99999/admin/play/x/stream\n")
        (media / "foreign.strm").write_text("https://other.example.test/admin/play/y/stream\n")

        svc = DataMigrationServices(
            resolve_media_path=resolve_media_path,
            stable_media_basename=stable_media_basename,
            map_categories=map_categories,
            prune_redundant_performers=prune_redundant_performers,
            resolver_public_urls=self.RESOLVER_URLS,
            logger=logging.getLogger("test"),
        )
        _cleanup_unregistered_legacy_streams(self.conn, media, svc)

        self.assertFalse((media / "good.strm").exists(), "owned pointer must be removed")
        self.assertTrue((media / "broken.strm").exists(), "unparseable pointer stays untouched")
        self.assertTrue((media / "foreign.strm").exists(), "foreign pointer stays untouched")

    def temp_media(self) -> str:
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(directory, ignore_errors=True))
        return directory



if __name__ == "__main__":
    unittest.main()
