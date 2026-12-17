"""Deterministic performer artwork selection (O7 synthetic regression coverage).

Every fixture uses synthetic names, identifiers, and neutral generated images
inside a temporary media root.  No production profile, file, or source URL is
used.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PIL import Image

from common import performer_photos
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


class PerformerArtworkSelectionCase(PgTestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="ah_o7_media_")
        self.addCleanup(self._tmp.cleanup)
        self.outer = Path(self._tmp.name)
        self.media = self.outer / "media"
        self.media.mkdir()
        (self.media / "performers").mkdir()
        env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media)})
        env.start()
        self.addCleanup(env.stop)

    def _image(self, relative: str, color=(200, 110, 60)) -> Path:
        path = self.media / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_png_bytes(color))
        return path

    def _raw(self, relative: str, content: bytes) -> Path:
        path = self.media / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _catalog(self, performer_id: str, name: str):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) "
                "VALUES (%s, 'synthetic', %s, %s, true)",
                (performer_id, performer_id, name),
            )

    def _photo(self, name: str, thumb: str, updated_at: datetime | None = None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES (%s, %s, %s)",
                (name, thumb, updated_at),
            )


class TestReportedCaseSelection(PerformerArtworkSelectionCase):
    def test_both_local_entries_prefer_canonical_spelling_then_recency(self):
        name = "Dual Local Actor"
        self._catalog("stashdb:synthetic-dual-0002", name)
        old_canonical = self._image("performers/dual-canonical.png", (30, 180, 90))
        newer_case = self._image("performers/dual-case.png", (180, 40, 160))
        self._photo(name, "performers/dual-canonical.png",
                    1577836800.0)
        self._photo(name.upper(), "performers/dual-case.png",
                    1735689600.0)

        self.assertEqual(_performer_thumb_file(self.conn, name, self.media), old_canonical.resolve())
        self.assertEqual(_performer_thumb_artwork(self.conn, name, self.media), old_canonical.read_bytes())

        old_canonical.unlink()
        self.assertEqual(_performer_thumb_file(self.conn, name, self.media), newer_case.resolve())
        self.assertEqual(_performer_thumb_artwork(self.conn, name, self.media), newer_case.read_bytes())

    def test_same_spelling_prefers_newer_then_stable_thumb_tiebreak(self):
        name = "Recency Tie Actor"
        self._catalog("stashdb:synthetic-recency-0003", name)
        older = self._image("performers/recency-older.png", (10, 150, 200))
        newer = self._image("performers/recency-newer.png", (200, 150, 10))
        # The database is keyed by exact spelling, so same-spelling recency and
        # stable tie-break are exercised on the shared selection helper directly.
        rows = [
            performer_photos.PhotoRow(name, "performers/recency-older.png", 1704067200.0),
            performer_photos.PhotoRow(name, "performers/recency-newer.png", 1735689600.0),
        ]
        index = performer_photos.classify_rows(rows, self.media, verify_files=True)
        paths = performer_photos.candidate_paths(index, name)
        self.assertEqual(paths[0], newer.resolve())
        self.assertEqual(paths[1], older.resolve())

        tie_a = self._image("performers/tie-a.png", (90, 90, 190))
        tie_b = self._image("performers/tie-b.png", (190, 90, 90))
        stamp = 1735689600.0
        index = performer_photos.classify_rows([
            performer_photos.PhotoRow(name, "performers/tie-b.png", stamp),
            performer_photos.PhotoRow(name, "performers/tie-a.png", stamp),
        ], self.media, verify_files=True)
        self.assertEqual(performer_photos.candidate_paths(index, name), [tie_a.resolve(), tie_b.resolve()])
        self.assertNotEqual(tie_a.resolve(), tie_b.resolve())


class TestInvalidCandidates(PerformerArtworkSelectionCase):
    def test_invalid_sources_are_filtered_and_next_local_candidate_wins(self):
        name = "Filtered Candidate Actor"
        self._catalog("stashdb:synthetic-filter-0004", name)
        self._image("performers/filtered-good.png", (20, 170, 140))
        self._raw("performers/filtered-zero.png", b"")
        symlink_path = self.media / "performers/filtered-link.png"
        symlink_path.symlink_to(self.media / "performers/filtered-good.png")
        outside = self.outer / "outside.png"
        outside.write_bytes(_png_bytes((150, 150, 50)))
        # Newer invalid entries must never beat an older valid local file.
        stamp = 1769904000.0
        self._photo(name, "https://cdn.invalid/only-url.jpg", stamp)
        self._photo(name.lower(), "performers/filtered-zero.png", stamp)
        self._photo(name.upper(), "performers/missing.png", stamp)
        self._photo("Filtered Candidate actor", "performers/filtered-good.png", 1577836800.0)

        self.assertEqual(_performer_thumb_file(self.conn, name, self.media),
                         (self.media / "performers/filtered-good.png").resolve())
        self.assertEqual(_resolve_performer_artwork(self.conn, "stashdb:synthetic-filter-0004", self.media),
                         (self.media / "performers/filtered-good.png").read_bytes())

    def test_url_only_missing_empty_zero_and_unsafe_have_no_artwork(self):
        name = "No Valid Artwork Actor"
        self._catalog("stashdb:synthetic-none-0005", name)
        self._raw("performers/none-zero.png", b"")
        symlink_path = self.media / "performers/none-link.png"
        symlink_path.symlink_to(self.outer / "outside.png")
        with self.conn:
            self.conn.executemany(
                "INSERT INTO performer_photos (name, thumb) VALUES (%s, %s)",
                [
                    (name, "https://cdn.invalid/none.jpg"),
                    (name.lower(), ""),
                    (name.upper(), "performers/none-missing.png"),
                    ("No valid artwork actor", "performers/none-zero.png"),
                ],
            )
        # The shared classifier also rejects symlinks and traversal attempts.
        rows = [
            performer_photos.PhotoRow(name, "performers/none-link.png"),
            performer_photos.PhotoRow(name, "../outside.png"),
            performer_photos.PhotoRow(name, "/etc/passwd"),
        ]
        index = performer_photos.classify_rows(rows, self.media, verify_files=True)
        self.assertFalse(performer_photos.displayable_resources(index, name))
        self.assertTrue(all(c.status in {"symlink", "unsafe_path"} for c in index["no valid artwork actor"]))
        self.assertIsNone(_performer_thumb_file(self.conn, name, self.media))
        self.assertIsNone(_performer_thumb_artwork(self.conn, name, self.media))
        self.assertIsNone(_resolve_performer_artwork(self.conn, "stashdb:synthetic-none-0005", self.media))

    def test_black_candidate_is_skipped_on_file_and_bytes_paths(self):
        name = "Black Candidate Actor"
        self._catalog("stashdb:synthetic-black-0006", name)
        black = self._image("performers/black-first.png", (0, 0, 0))
        colored = self._image("performers/colored-second.png", (220, 80, 30))
        stamp = 1767225600.0
        self._photo(name, "performers/black-first.png", stamp)
        self._photo(name.lower(), "performers/colored-second.png", 1735689600.0)
        self.assertNotEqual(black.resolve(), colored.resolve())
        self.assertEqual(_performer_thumb_file(self.conn, name, self.media), colored.resolve())
        self.assertEqual(_performer_thumb_artwork(self.conn, name, self.media), colored.read_bytes())
        self.assertEqual(_resolve_performer_artwork(self.conn, "stashdb:synthetic-black-0006", self.media),
                         colored.read_bytes())

    def test_corrupt_bytes_do_not_crash_existing_image_check(self):
        name = "Corrupt Candidate Actor"
        self._catalog("stashdb:synthetic-corrupt-0007", name)
        corrupt = self._raw("performers/corrupt.png", b"not a real image")
        self._photo(name, "performers/corrupt.png")
        # Existing is_black_image treats unreadable input as False; resolution
        # still serves the non-empty file without raising.
        self.assertEqual(_performer_thumb_artwork(self.conn, name, self.media), corrupt.read_bytes())


class TestFallbackAndUnicode(PerformerArtworkSelectionCase):
    def test_fallback_by_name_uses_safe_subdirs_and_skips_black(self):
        name = "Fallback Actor"
        self._catalog("stashdb:synthetic-fallback-0008", name)
        black = self._image(".photos/Fallback Actor.jpg", (0, 0, 0))
        good = self._image("Fallback Actor.png", (70, 190, 120))
        self.assertNotEqual(black, good)
        expected = good.read_bytes()
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
            self.assertEqual(_resolve_performer_artwork(self.conn, "stashdb:synthetic-fallback-0008", self.media),
                             expected)
            self.assertEqual(_locate_artwork_file(self.conn, "performer", "stashdb:synthetic-fallback-0008", "primary"),
                             good.resolve())

    def test_unicode_name_local_row_and_fallback(self):
        name = "Zoë Łódź"
        self._catalog("stashdb:synthetic-unicode-0009", name)
        self._image("performers/Zoë Łódź.png", (110, 60, 200))
        self._photo(name, "performers/Zoë Łódź.png")
        self.assertEqual(_performer_thumb_file(self.conn, name, self.media),
                         (self.media / "performers/Zoë Łódź.png").resolve())
        self.assertEqual(_resolve_performer_artwork(self.conn, "stashdb:synthetic-unicode-0009", self.media),
                         (self.media / "performers/Zoë Łódź.png").read_bytes())

        with self.conn:
            self.conn.execute("DELETE FROM performer_photos")
        fallback = self._image("photos/Zoë Łódź.webp", (40, 210, 170))
        self.assertEqual(_resolve_performer_artwork(self.conn, "stashdb:synthetic-unicode-0009", self.media),
                         fallback.read_bytes())

    def test_unsafe_fallback_stem_cannot_escape_media_root(self):
        self._catalog("stashdb:synthetic-escape-0010", "../outside")
        outside = self.outer / "outside.png"
        outside.write_bytes(_png_bytes((123, 50, 90)))
        self.assertIsNone(_resolve_performer_artwork(self.conn, "stashdb:synthetic-escape-0010", self.media))
        self.assertIsNone(_locate_artwork_file(self.conn, "performer", "stashdb:synthetic-escape-0010", "primary"))


class TestIdentityConflicts(PerformerArtworkSelectionCase):
    def test_shared_canonical_name_between_two_stats_profiles_has_no_artwork(self):
        name = "Shared Canonical Actor"
        self._image("performers/Shared Canonical Actor.png", (80, 200, 80))
        with self.conn:
            self.conn.executemany(
                "INSERT INTO performer_stats (canonical_id, canonical_name, search_names,"
                " video_count, has_photo) VALUES (%s, %s, '{}', 1, true)",
                [("stashdb:synthetic-conflict-a", name),
                 ("stashdb:synthetic-conflict-b", name)],
            )
        self._photo(name, "performers/Shared Canonical Actor.png")
        self.assertIsNone(_resolve_performer_artwork(self.conn, "stashdb:synthetic-conflict-a", self.media))
        self.assertIsNone(_resolve_performer_artwork(self.conn, "stashdb:synthetic-conflict-b", self.media))
        self.assertIsNone(_locate_artwork_file(self.conn, "performer", "stashdb:synthetic-conflict-a", "primary"))
        self.assertIsNone(_performer_thumb_file(self.conn, name, self.media))

    def test_alias_shared_by_two_catalog_identities_is_unresolved_for_name_id(self):
        alias = "Shared Alias Actor"
        self._image("performers/Shared Alias Actor.png", (120, 120, 220))
        self._photo(alias, "performers/Shared Alias Actor.png")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('synthetic-alias-1','synthetic','a1','Alias Person One',true),"
                "('synthetic-alias-2','synthetic','a2','Alias Person Two',true)"
            )
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) VALUES "
                "('synthetic-alias-1', %s, lower(%s), 'synthetic', true),"
                "('synthetic-alias-2', %s, lower(%s), 'synthetic', true)",
                (alias, alias, alias, alias),
            )
        self.assertIsNone(_resolve_performer_artwork(self.conn, f"name:{alias}", self.media))
        self.assertIsNone(_locate_artwork_file(self.conn, "performer", f"name:{alias}", "primary"))
        self.assertFalse(_performer_thumb_artwork(self.conn, alias, self.media, clean_id=f"name:{alias}"))

    def test_case_variant_of_same_catalog_identity_is_not_a_conflict(self):
        name = "Case Identity Actor"
        self._catalog("stashdb:synthetic-case-id-0011", name)
        self._image("performers/case-id.png", (190, 170, 30))
        self._photo(name, "performers/case-id.png")
        self.assertTrue(_performer_thumb_file(self.conn, name, self.media))


class TestMetadataClassification(unittest.TestCase):
    def test_classify_rows_reports_metadata_classes_without_reading(self):
        with tempfile.TemporaryDirectory(prefix="ah_o7_classify_") as tmp:
            root = Path(tmp)
            (root / "performers").mkdir()
            (root / "performers/ok.png").write_bytes(b"x")
            (root / "performers/zero.png").write_bytes(b"")
            rows = [
                performer_photos.PhotoRow("Name", "https://cdn.invalid/a.jpg"),
                performer_photos.PhotoRow("Name", ""),
                performer_photos.PhotoRow("Name", "performers/missing.png"),
                performer_photos.PhotoRow("Name", "performers/zero.png"),
                performer_photos.PhotoRow("Name", "performers/ok.png"),
                performer_photos.PhotoRow("Name", "../escape.png"),
            ]
            index = performer_photos.classify_rows(rows, root, verify_files=True)
            statuses = [candidate.status for candidate in index["name"]]
            self.assertEqual(statuses, [
                "external_url", "empty", "missing", "zero_bytes", "local_ok", "unsafe_path",
            ])
            self.assertEqual(len(performer_photos.displayable_resources(index, "Name")), 1)


if __name__ == "__main__":
    unittest.main()
