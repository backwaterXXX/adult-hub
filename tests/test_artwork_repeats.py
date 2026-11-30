"""Repeated posters are folded into the bumper cache without an operator run.

Telegram channels attach one branded start screen as the preview of a whole
channel, so those posters repeat across the library and are not frames of the
films they illustrate.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from common.image_utils import compute_content_dhash, load_bumper_hashes, save_bumper_hashes
from sync import artwork_repeats


def _write_poster(path: Path, *, stripe: int = 0) -> Path:
    """Write a deterministic gradient so every poster has a distinct dHash."""
    image = Image.new("RGB", (64, 64))
    for x in range(64):
        for y in range(64):
            value = (x * 3 + y * 2 + stripe * 37) % 256
            image.putpixel((x, y), (value, (value * 2) % 256, 255 - value))
    image.save(path)
    return path


class RepeatedArtworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.bumper_cache = self.root / "cache" / "bumper_dhashes.json"
        self.bumper_cache.parent.mkdir()
        env = mock.patch.dict(os.environ, {"BUMPER_CACHE_FILE": str(self.bumper_cache)})
        env.start()
        self.addCleanup(env.stop)

    def _write_repeated(self, count: int, *, stripe: int = 0, prefix: str = "shared") -> str:
        for index in range(count):
            _write_poster(self.media / f"{prefix}-{index}.jpg", stripe=stripe)
        return compute_content_dhash(self.media / f"{prefix}-0.jpg")

    def test_a_poster_that_repeats_across_the_library_becomes_a_bumper(self):
        repeated = self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT)
        _write_poster(self.media / "unique.jpg", stripe=5)

        result = artwork_repeats.refresh_repeated_artwork(self.media)

        self.assertFalse(result["skipped"])
        self.assertEqual(result["scanned"], artwork_repeats.REPEATED_ARTWORK_MIN_COUNT + 1)
        known = load_bumper_hashes(self.bumper_cache)
        self.assertIn(int(repeated, 16), known)
        self.assertNotIn(int(compute_content_dhash(self.media / "unique.jpg"), 16), known)

    def test_a_single_poster_is_not_a_bumper(self):
        _write_poster(self.media / "one.jpg")
        _write_poster(self.media / "two.jpg", stripe=3)

        result = artwork_repeats.refresh_repeated_artwork(self.media)

        self.assertEqual(result["hashes"], 0)
        self.assertEqual(load_bumper_hashes(self.bumper_cache), set())

    def test_an_unchanged_library_is_not_rescanned(self):
        self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT)
        first = artwork_repeats.refresh_repeated_artwork(self.media)

        with mock.patch.object(artwork_repeats, "compute_content_dhash") as hashing:
            second = artwork_repeats.refresh_repeated_artwork(self.media)

        self.assertFalse(first["skipped"])
        hashing.assert_not_called()
        self.assertTrue(second["skipped"])
        self.assertEqual(second["hashes"], first["hashes"])

    def test_only_the_posters_that_changed_are_hashed_again(self):
        stamp = 1_000_000.0
        self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT, stripe=1, prefix="old")
        artwork_repeats.refresh_repeated_artwork(self.media, now=stamp)

        self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT, stripe=8, prefix="new")
        result = artwork_repeats.refresh_repeated_artwork(self.media, now=stamp + 60)

        self.assertEqual(result["hashed"], artwork_repeats.REPEATED_ARTWORK_MIN_COUNT)
        self.assertEqual(result["reused"], artwork_repeats.REPEATED_ARTWORK_MIN_COUNT)
        self.assertGreaterEqual(result["clusters"], 1)

    def test_the_cache_is_refreshed_again_after_a_day(self):
        self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT, stripe=2, prefix="only")
        stamp = 2_000_000.0
        artwork_repeats.refresh_repeated_artwork(self.media, now=stamp)

        reread = artwork_repeats.refresh_repeated_artwork(
            self.media, now=stamp + artwork_repeats.REPEAT_REFRESH_INTERVAL_SECONDS + 1,
        )

        self.assertFalse(reread["skipped"])
        self.assertEqual(reread["hashed"], 0)

    def test_hashes_from_an_operator_run_survive_the_refresh(self):
        save_bumper_hashes(self.bumper_cache, {"0011223344556677"},
                           metadata={"threshold": 5, "total_bumper_files": 9})
        self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT, stripe=3, prefix="card")

        artwork_repeats.refresh_repeated_artwork(self.media)

        known = load_bumper_hashes(self.bumper_cache)
        self.assertIn(int("0011223344556677", 16), known)
        self.assertGreater(len(known), 1)
        payload = json.loads(self.bumper_cache.read_text(encoding="utf-8"))
        self.assertEqual(payload["source"], "artwork_repeats")

    def test_a_cache_written_under_another_version_is_rehashed(self):
        self._write_repeated(artwork_repeats.REPEATED_ARTWORK_MIN_COUNT, stripe=4, prefix="old")
        artwork_repeats.refresh_repeated_artwork(self.media)
        cache_file = artwork_repeats.hash_cache_path(self.bumper_cache)
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        payload["version"] = artwork_repeats.HASH_CACHE_VERSION - 1
        for entry in payload["files"].values():
            entry[2] = "0000000000000000"
        cache_file.write_text(json.dumps(payload), encoding="utf-8")

        result = artwork_repeats.refresh_repeated_artwork(self.media)

        self.assertEqual(result["hashed"], artwork_repeats.REPEATED_ARTWORK_MIN_COUNT)
        self.assertEqual(result["reused"], 0)
        self.assertGreaterEqual(result["clusters"], 1)

    def test_a_missing_media_directory_leaves_the_cache_alone(self):
        result = artwork_repeats.refresh_repeated_artwork(self.root / "absent")

        self.assertTrue(result["skipped"])
        self.assertFalse(self.bumper_cache.exists())

    def test_the_hash_cache_lives_beside_the_bumper_cache(self):
        self.assertEqual(artwork_repeats.hash_cache_path(self.bumper_cache).parent,
                         self.bumper_cache.parent)

    def test_identical_posters_share_one_repeated_hash(self):
        first = _write_poster(self.media / "a.jpg")
        second = _write_poster(self.media / "b.jpg")
        shared = compute_content_dhash(first)
        hashes = {"a.jpg": shared, "b.jpg": compute_content_dhash(second)}

        repeated = artwork_repeats.repeated_artwork_hashes(hashes, min_count=2)

        self.assertEqual(repeated, {shared})


if __name__ == "__main__":
    unittest.main()
