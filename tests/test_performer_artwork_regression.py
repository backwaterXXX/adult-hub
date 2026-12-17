"""Regression for the reported case: URL row first, case-variant local row second.

Synthetic records only. This test intentionally imports nothing introduced by the
fix, so it runs and fails on the base commit before passing on the branch.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PIL import Image

from resolver.desktop_artwork import (
    _locate_artwork_file,
    _performer_thumb_artwork,
    _performer_thumb_file,
    _resolve_performer_artwork,
)
from tests.pg_helper import PgTestCase


def _png_bytes(color: tuple[int, int, int] = (200, 110, 60)) -> bytes:
    from io import BytesIO

    stream = BytesIO()
    Image.new("RGB", (32, 32), color).save(stream, format="PNG")
    return stream.getvalue()


class TestReportedCaseRegression(PgTestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="ah_o7_reported_")
        self.addCleanup(self._tmp.cleanup)
        self.media = Path(self._tmp.name) / "media"
        (self.media / "performers").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media)})
        env.start()
        self.addCleanup(env.stop)

    def test_url_row_first_then_case_variant_local_row_serves_artwork(self):
        performer_id = "stashdb:synthetic-case-0001"
        name = "Case Report Actor"
        image = self.media / "performers" / "case-report.png"
        expected = _png_bytes()
        image.write_bytes(expected)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) "
                "VALUES (%s, 'synthetic', %s, %s, true)",
                (performer_id, performer_id, name),
            )
            later = 1767312000.0
            earlier = 1767225600.0
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) "
                "VALUES (%s, 'https://cdn.invalid/case-report.png', %s)",
                (name, later),
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) "
                "VALUES (%s, 'performers/case-report.png', %s)",
                (name.lower(), earlier),
            )

        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
            self.assertEqual(_performer_thumb_file(self.conn, name, self.media), image.resolve())
            self.assertEqual(_performer_thumb_artwork(self.conn, name, self.media), expected)
            self.assertEqual(_resolve_performer_artwork(self.conn, performer_id, self.media), expected)
            located = _locate_artwork_file(self.conn, "performer", performer_id, "primary")
            self.assertEqual(located, image.resolve())


if __name__ == "__main__":
    unittest.main()
