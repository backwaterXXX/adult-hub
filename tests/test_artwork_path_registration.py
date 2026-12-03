"""Artwork path resolution has to survive the registration format change."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from resolver.admin_catalog_serialization import (
    _media_stem,
    _resolve_local_artwork_path,
)


class MediaStemTests(unittest.TestCase):
    def test_a_poster_path_names_its_own_stem(self):
        self.assertEqual(_media_stem("telegram [chan_1_2-abc].jpg"), "telegram [chan_1_2-abc]")

    def test_a_legacy_stream_anchor_names_the_same_poster(self):
        """A catalog deployed before the poster path was stored still holds `.strm`."""
        self.assertEqual(_media_stem("telegram [chan_1_2-abc].strm"), "telegram [chan_1_2-abc]")

    def test_a_path_outside_the_library_is_rejected(self):
        for name in ("../poster.jpg", "sub/poster.jpg", "", ".", "..", "poster.png", None, 7):
            self.assertIsNone(_media_stem(name), name)


class ResolveLocalArtworkPathTests(unittest.TestCase):
    def test_a_legacy_stream_row_still_resolves_its_poster(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (320, 180), (120, 80, 35)).save(root / "telegram [chan_1_2-abc].jpg")

            resolved = _resolve_local_artwork_path(["telegram [chan_1_2-abc].strm"], root)

        self.assertEqual(resolved.name, "telegram [chan_1_2-abc].jpg")

    def test_a_registered_poster_resolves_itself(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (320, 180), (120, 80, 35)).save(root / "telegram [chan_1_2-abc].jpg")

            resolved = _resolve_local_artwork_path(["telegram [chan_1_2-abc].jpg"], root)

        self.assertEqual(resolved.name, "telegram [chan_1_2-abc].jpg")

    def test_a_row_without_a_poster_resolves_to_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(_resolve_local_artwork_path(["telegram [gone].strm"], root))


if __name__ == "__main__":
    unittest.main()
