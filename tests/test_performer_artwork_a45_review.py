"""A45 regression suite covering edge cases, empty stats conflicts, unmount/remount, and parity."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from PIL import Image

from common import performer_photos as performer_photo_files
from resolver import client_catalog, desktop_artwork
from tests.pg_helper import PgTestCase


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    from io import BytesIO

    stream = BytesIO()
    Image.new("RGB", (32, 32), color).save(stream, format="PNG")
    return stream.getvalue()


class PerformerArtworkA45ReviewTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="ah_agy_a45_")
        self.addCleanup(self._tmp.cleanup)
        self.outer = Path(self._tmp.name)
        self.media = self.outer / "media"
        (self.media / "performers").mkdir(parents=True)
        (self.media / ".photos").mkdir()
        (self.media / "photos").mkdir()
        self._env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _seed_video(self, video_id: str, perf_name: str, perf_id: str | None = None) -> None:
        import json

        payload = [perf_name]
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) "
                "VALUES (%s, 'telegram', 'Synthetic Video', 600, 1, %s::jsonb)",
                (video_id, json.dumps(payload)),
            )

    def test_empty_performer_stats_still_catches_catalog_canonical_conflicts(self) -> None:
        name = "Duplicate Empty Stats"
        img = self.media / "performers" / "dup-empty.png"
        img.write_bytes(_png_bytes((20, 180, 90)))
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('stashdb:dup-1', 'stashdb', '1', %s, true), "
                "('fansdb:dup-2', 'fansdb', '2', %s, true)",
                (name, name),
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) "
                "VALUES (%s, 'performers/dup-empty.png', to_timestamp(100.0))",
                (name,),
            )
        self._seed_video("telegram:dup1", name, "stashdb:dup-1")
        # Deliberately keep performer_stats empty (0 rows) and trigger legacy fallback
        self.assertEqual(self.conn.execute("SELECT count(*) FROM performer_stats").fetchone()[0], 0)
        self.assertIsNone(desktop_artwork._locate_artwork_file(self.conn, "performer", "stashdb:dup-1", "primary"))
        self.assertIsNone(desktop_artwork._resolve_performer_artwork(self.conn, "stashdb:dup-1", self.media))
        self.assertFalse(client_catalog._performer_has_photo(self.conn, name, canonical_id="stashdb:dup-1"))
        with mock.patch.object(client_catalog, "PERFORMER_STATS_TABLE", "performer_stats_absent"):
            page = client_catalog.query_catalog_performers(self.conn, photo_only=True)
            self.assertEqual(page.total_count, 0)

    def test_black_photo_row_falls_back_to_dot_photos_on_both_paths_and_hardlink_dedups(self) -> None:
        name = "Black Row Fallback"
        (self.media / "performers" / "black.png").write_bytes(_png_bytes((0, 0, 0)))
        valid_dot = self.media / ".photos" / f"{name}.png"
        valid_bytes = _png_bytes((90, 140, 220))
        valid_dot.write_bytes(valid_bytes)

        # Hardlink second copy to verify inode deduplication keeps photo_count == 1
        hardlink_copy = self.media / "performers" / "valid-real.png"
        good_multi = _png_bytes((210, 70, 50))
        hardlink_copy.write_bytes(good_multi)
        hardlink_alias = self.media / "performers" / "valid-real-copy.png"
        os.link(hardlink_copy, hardlink_alias)

        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('stashdb:black-fb', 'stashdb', 'b1', %s, true), "
                "('stashdb:hl', 'stashdb', 'h1', 'Hardlink Star', true)",
                (name,),
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES "
                "(%s, 'performers/black.png', to_timestamp(200.0)), "
                "('Hardlink Star', 'performers/valid-real.png', to_timestamp(200.0)), "
                "('hardlink star', 'performers/valid-real-copy.png', to_timestamp(100.0))",
                (name,),
            )
        self._seed_video("telegram:bf1", name, "stashdb:black-fb")
        self._seed_video("telegram:hl1", "Hardlink Star", "stashdb:hl")

        located = desktop_artwork._locate_artwork_file(self.conn, "performer", "stashdb:black-fb", "primary")
        self.assertEqual(located, valid_dot.resolve())
        served = desktop_artwork._resolve_performer_artwork(self.conn, "stashdb:black-fb", self.media)
        self.assertEqual(served, valid_bytes)

        client_catalog.refresh_performer_stats(self.conn, self.media)
        hl_count = self.conn.execute(
            "SELECT photo_count FROM performer_stats WHERE canonical_id = 'stashdb:hl'"
        ).fetchone()[0]
        self.assertEqual(hl_count, 1)

    def test_intermediate_symlink_directory_outside_media_root_is_rejected(self) -> None:
        outside_dir = self.outer / "outside_photos"
        outside_dir.mkdir()
        (outside_dir / "escape.png").write_bytes(_png_bytes((200, 30, 30)))
        link_dir = self.media / "performers" / "linked_dir"
        link_dir.symlink_to(outside_dir)
        path, status = performer_photo_files.resolve_local_thumb(self.media, "performers/linked_dir/escape.png")
        self.assertIsNone(path)
        self.assertEqual(status, "symlink")

    def test_unmount_remount_and_v2_upgrade_preserve_consistency_across_list_and_detail(self) -> None:
        good = self.media / "performers" / "good.png"
        good.write_bytes(_png_bytes((40, 200, 120)))
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('stashdb:good', 'stashdb', 'g1', 'Good Star', true), "
                "('stashdb:miss', 'stashdb', 'm1', 'Missing Star', true), "
                "('stashdb:url', 'stashdb', 'u1', 'Url Star', true)",
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES "
                "('Good Star', 'performers/good.png', to_timestamp(100.0)), "
                "('Missing Star', 'performers/absent.png', to_timestamp(100.0)), "
                "('Url Star', 'https://cdn.invalid/u.jpg', to_timestamp(100.0))",
            )
        self._seed_video("telegram:g1", "Good Star", "stashdb:good")
        self._seed_video("telegram:m1", "Missing Star", "stashdb:miss")
        self._seed_video("telegram:u1", "Url Star", "stashdb:url")

        # Simulate pre-O6 v0.8.0 performer_stats rows (stats_schema=2 fingerprint)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats (canonical_id, canonical_name, search_names, video_count, has_photo, photo_count) VALUES "
                "('stashdb:good', 'Good Star', '{good star}', 1, true, 1), "
                "('stashdb:miss', 'Missing Star', '{missing star}', 1, true, 1), "
                "('stashdb:url', 'Url Star', '{url star}', 1, true, 1)"
            )
            self.conn.execute(
                "INSERT INTO performer_stats_meta (config_fingerprint, refreshed_at, row_count) VALUES ('legacy-v2', now(), 3)"
            )

        # First read under upgrade triggers one refresh and cleans Missing & Url
        upgraded = client_catalog.query_catalog_performers(self.conn, sort="photo_count", direction="desc")
        self.assertEqual([i.id for i in upgraded.items], ["stashdb:good", "stashdb:miss", "stashdb:url"])
        self.assertIsNotNone(upgraded.items[0].photo_url)
        self.assertIsNone(upgraded.items[1].photo_url)
        self.assertIsNone(upgraded.items[2].photo_url)

        # Now simulate temporary unmount (absent media_root): Good stays true, Missing stays false
        absent_media = self.outer / "unmounted_media"
        with mock.patch.dict(os.environ, {"MEDIA_DIR": str(absent_media)}):
            unmounted_page = client_catalog.query_catalog_performers(self.conn, sort="photo_count", direction="desc")
            by_id = {i.id: i for i in unmounted_page.items}
            self.assertIsNotNone(by_id["stashdb:good"].photo_url)
            self.assertIsNone(by_id["stashdb:miss"].photo_url)
            self.assertIsNone(by_id["stashdb:url"].photo_url)
            # Detail agrees conservatively with stats when media_root is absent
            self.assertFalse(client_catalog._performer_has_photo(self.conn, "Missing Star", canonical_id="stashdb:miss"))

        # Remount original media_root: signature differs from "unverified", triggers automatic refresh
        remounted_page = client_catalog.query_catalog_performers(self.conn, photo_only=True)
        self.assertEqual([i.id for i in remounted_page.items], ["stashdb:good"])

    def test_inplace_file_overwrite_without_dir_mtime_updates_endpoint_immediately(self) -> None:
        img = self.media / "performers" / "inplace.png"
        v1 = _png_bytes((20, 40, 220))
        v2 = _png_bytes((220, 200, 30))
        img.write_bytes(v1)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) "
                "VALUES ('stashdb:ip', 'stashdb', 'ip', 'Inplace Star', true)"
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) "
                "VALUES ('Inplace Star', 'performers/inplace.png', to_timestamp(100.0))"
            )
        self._seed_video("telegram:ip1", "Inplace Star", "stashdb:ip")
        client_catalog.refresh_performer_stats(self.conn, self.media)
        dir_stat_before = os.stat(self.media / "performers").st_mtime_ns
        etag_before = desktop_artwork._artwork_file_etag(img.resolve())

        time.sleep(0.02)
        # Truncate and overwrite in place without unlink/create (dir mtime unchanged)
        with img.open("r+b") as handle:
            handle.seek(0)
            handle.write(v2)
            handle.truncate()
        self.assertEqual(os.stat(self.media / "performers").st_mtime_ns, dir_stat_before)
        # Artwork endpoint reflects new file bytes/ETag immediately
        etag_after = desktop_artwork._artwork_file_etag(img.resolve())
        self.assertNotEqual(etag_before, etag_after)
        self.assertEqual(desktop_artwork._resolve_performer_artwork(self.conn, "stashdb:ip", self.media), v2)

    def test_legacy_vs_stats_parity_across_filters_sorts_and_empty_offset(self) -> None:
        (self.media / "performers" / "a1.png").write_bytes(_png_bytes((100, 50, 50)))
        (self.media / "performers" / "b1.png").write_bytes(_png_bytes((50, 100, 50)))
        (self.media / "performers" / "b2.png").write_bytes(_png_bytes((50, 50, 100)))
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('stashdb:a', 'stashdb', 'a', 'Alpha One', true), "
                "('stashdb:b', 'stashdb', 'b', 'Beta Two', true), "
                "('stashdb:c', 'stashdb', 'c', 'Gamma Zero', true)"
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES "
                "('Alpha One', 'performers/a1.png', to_timestamp(100.0)), "
                "('Beta Two', 'performers/b1.png', to_timestamp(100.0)), "
                "('beta two', 'performers/b2.png', to_timestamp(200.0))"
            )
        self._seed_video("telegram:p1", "Alpha One", "stashdb:a")
        self._seed_video("telegram:p2", "Beta Two", "stashdb:b")
        self._seed_video("telegram:p3", "Gamma Zero", "stashdb:c")

        client_catalog.refresh_performer_stats(self.conn, self.media)
        queries = [
            {"photo_only": True, "sort": "photo_count", "direction": "desc"},
            {"photo_only": True, "sort": "photo_count", "direction": "asc"},
            {"photo_only": False, "sort": "photo_count", "direction": "desc"},
            {"photo_only": False, "sort": "photo_count", "direction": "asc"},
            {"photo_only": False, "sort": "name", "direction": "asc", "letter": "B"},
            {"photo_only": False, "sort": "name", "direction": "desc", "offset": 50},
        ]
        for kwargs in queries:
            stats_res = client_catalog.query_catalog_performers(self.conn, **kwargs)
            with mock.patch.object(client_catalog, "PERFORMER_STATS_TABLE", "performer_stats_absent"):
                legacy_res = client_catalog.query_catalog_performers(self.conn, **kwargs)
            self.assertEqual(
                [(i.id, i.name, i.photo_url, i.video_count) for i in stats_res.items],
                [(i.id, i.name, i.photo_url, i.video_count) for i in legacy_res.items],
                msg=f"Mismatch for {kwargs}",
            )
            self.assertEqual(stats_res.total_count, legacy_res.total_count)
            self.assertEqual(stats_res.has_more, legacy_res.has_more)


if __name__ == "__main__":
    unittest.main()
