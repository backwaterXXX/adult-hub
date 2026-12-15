"""Provenance and ranking tests for performer profile reference images."""

from __future__ import annotations

import hashlib
import json
import unittest

from common.performer_reference_images import (
    _image_rows,
    rank_performer_reference_candidates,
    replace_reference_images_for_source_people,
    safe_source_image_url,
)
from pg_helper import PgTestCase
from sync.performer_catalog_sync import sync_catalog


STASHDB_PREFIX = "stashdb:"


def _catalog(conn, performer_id: str, name: str, *, source: str = "stashdb",
             active: bool = True) -> None:
    conn.execute(
        "INSERT INTO performer_catalog (id, source, source_id, name, active) "
        "VALUES (%s, %s, %s, %s, %s)",
        (performer_id, source, performer_id.split(":", 1)[-1], name, active),
    )


def _alias(conn, performer_id: str, alias: str, *, normalized: str,
           origin: str = "stashdb", approved: bool = True) -> None:
    conn.execute(
        "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
        "VALUES (%s, %s, %s, %s, %s)",
        (performer_id, alias, normalized, origin, approved),
    )


def _appearance(conn, performer_name: str, video_count: int) -> None:
    for index in range(video_count):
        video_id = f"v-{performer_name}-{index}"
        conn.execute("INSERT INTO videos (id) VALUES (%s)", (video_id,))
        conn.execute(
            "INSERT INTO video_performers (video_id, performer_name, position) "
            "VALUES (%s, %s, 0)",
            (video_id, performer_name),
        )


def _gallery(conn, performer_id: str, *, model_version: str = "model-a",
             status: str = "no_vector", reference_image_count: int = 0) -> None:
    conn.execute(
        """
        INSERT INTO performer_reference_galleries (
            performer_id, model_version, status, centroid, embedding_dimensions,
            reference_image_count, unique_image_count, single_face_count,
            accepted_reference_count, excluded_reference_count, consensus_threshold,
            minimum_support, minimum_coverage, source_counts, reference_set_updated_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, 0, 0, 0, 0, 0.5, 0, 0.8, %s::jsonb, CURRENT_TIMESTAMP
        )
        """,
        (
            performer_id, model_version, status,
            None, None, reference_image_count, json.dumps({}),
        ),
    )


def _embedding(conn, performer_id: str, content_sha256: str, *,
               model_version: str = "model-a") -> None:
    conn.execute(
        """
        INSERT INTO performer_reference_embeddings (
            performer_id, model_version, content_sha256, embedding,
            embedding_dimensions, detector_score, supporting_references
        ) VALUES (%s, %s, %s, %s, 4, 0.9, 1)
        """,
        (performer_id, model_version, content_sha256, b"\x00" * 16),
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SafeSourceImageUrlTests(unittest.TestCase):
    def test_accepts_registered_hosts_and_strips_the_fragment(self):
        self.assertEqual(
            safe_source_image_url("stashdb", "https://stashdb.org/a.jpg#frag"),
            "https://stashdb.org/a.jpg",
        )
        self.assertEqual(
            safe_source_image_url("stashdb", "https://CDN.StashDB.org/a.jpg"),
            "https://cdn.stashdb.org/a.jpg",
        )
        self.assertEqual(
            safe_source_image_url("theporndb", "https://cdn.theporndb.net/img/1.webp"),
            "https://cdn.theporndb.net/img/1.webp",
        )

    def test_rejects_untrusted_or_ambiguous_targets(self):
        rejected = [
            ("stashdb", "http://stashdb.org/a.jpg"),
            ("stashdb", "https://example.com/a.jpg"),
            ("stashdb", "https://stashdb.org.evil.com/a.jpg"),
            ("stashdb", "https://evilstashdb.org/a.jpg"),
            ("stashdb", "https://user:pass@stashdb.org/a.jpg"),
            ("stashdb", "https://stashdb.org:8443/a.jpg"),
            ("stashdb", "https://stashdb.org/a\x01.jpg"),
            ("stashdb", ""),
            ("theporndb", "https://stashdb.org/a.jpg"),
            ("unknown", "https://stashdb.org/a.jpg"),
        ]
        for source, url in rejected:
            with self.subTest(source=source, url=url):
                self.assertEqual(safe_source_image_url(source, url), "")

    def test_image_rows_deduplicate_urls_and_key_them_by_digest(self):
        rows = _image_rows(
            STASHDB_PREFIX + "abc", "StashDB", "abc",
            [
                "https://stashdb.org/one.jpg",
                "https://stashdb.org/one.jpg#duplicate",
                "https://stashdb.org/two.jpg",
                "http://stashdb.org/insecure.jpg",
            ],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "stashdb")
        self.assertEqual(rows[0][3], _sha("https://stashdb.org/one.jpg"))
        self.assertEqual([row[4] for row in rows],
                         ["https://stashdb.org/one.jpg", "https://stashdb.org/two.jpg"])

    def test_image_rows_require_supported_source_and_identifiers(self):
        with self.assertRaises(ValueError):
            _image_rows(STASHDB_PREFIX + "abc", "fansdb", "abc", ["https://stashdb.org/a.jpg"])
        with self.assertRaises(ValueError):
            _image_rows("", "stashdb", "abc", ["https://stashdb.org/a.jpg"])
        with self.assertRaises(ValueError):
            _image_rows(STASHDB_PREFIX + "abc", "stashdb", "", ["https://stashdb.org/a.jpg"])


class ReplaceReferenceImagesTests(PgTestCase):
    def test_refresh_keeps_provenance_and_deactivates_removed_images(self):
        with self.conn:
            _catalog(self.conn, STASHDB_PREFIX + "abc", "Dato Foland")
        with self.conn:
            replace_reference_images_for_source_people(self.conn, "stashdb", [(
                STASHDB_PREFIX + "abc", "abc",
                ["https://stashdb.org/one.jpg", "https://stashdb.org/two.jpg"],
            )])
        kept_key = _sha("https://stashdb.org/one.jpg")
        dropped_key = _sha("https://stashdb.org/two.jpg")
        with self.conn:
            self.conn.execute(
                "UPDATE performer_reference_images SET content_sha256=%s,face_count=1,"
                "processed_model_version='model-a' WHERE source_image_key=%s",
                ("a" * 64, kept_key),
            )

        with self.conn:
            written = replace_reference_images_for_source_people(self.conn, "stashdb", [(
                STASHDB_PREFIX + "abc", "abc", ["https://stashdb.org/one.jpg"],
            )])

        self.assertEqual(written, 1)
        rows = self.conn.execute(
            "SELECT source_image_key,active,content_sha256,face_count,processed_model_version "
            "FROM performer_reference_images WHERE performer_id=%s "
            "ORDER BY source_image_key", (STASHDB_PREFIX + "abc",)).fetchall()
        kept = next(row for row in rows if row[0] == kept_key)
        dropped = next(row for row in rows if row[0] == dropped_key)
        self.assertTrue(kept[1])
        self.assertEqual(kept[2], "a" * 64)
        self.assertEqual(kept[3], 1)
        self.assertEqual(kept[4], "model-a")
        self.assertFalse(dropped[1])
        self.assertIsNone(dropped[2])
        self.assertIsNone(dropped[3])
        self.assertIsNone(dropped[4])

    def test_changed_image_set_invalidates_gallery_and_embeddings(self):
        with self.conn:
            _catalog(self.conn, STASHDB_PREFIX + "abc", "Dato Foland")
            _catalog(self.conn, STASHDB_PREFIX + "xyz", "Unchanged Person")
            replace_reference_images_for_source_people(self.conn, "stashdb", [
                (STASHDB_PREFIX + "abc", "abc", ["https://stashdb.org/one.jpg"]),
                (STASHDB_PREFIX + "xyz", "xyz", ["https://stashdb.org/other.jpg"]),
            ])
        with self.conn:
            for performer_id in ("stashdb:abc", "stashdb:xyz"):
                _gallery(self.conn, performer_id, reference_image_count=1)
                _embedding(self.conn, performer_id, "b" * 64)

        with self.conn:
            replace_reference_images_for_source_people(self.conn, "stashdb", [
                (STASHDB_PREFIX + "abc", "abc", ["https://stashdb.org/two.jpg"]),
            ])

        galleries = dict(self.conn.execute(
            "SELECT performer_id,status FROM performer_reference_galleries").fetchall())
        embeddings = dict(self.conn.execute(
            "SELECT performer_id,count(*) FROM performer_reference_embeddings "
            "GROUP BY performer_id").fetchall())
        self.assertNotIn(STASHDB_PREFIX + "abc", galleries)
        self.assertNotIn(STASHDB_PREFIX + "abc", embeddings)
        self.assertEqual(galleries[STASHDB_PREFIX + "xyz"], "no_vector")
        self.assertEqual(embeddings[STASHDB_PREFIX + "xyz"], 1)

    def test_profiles_outside_the_batch_keep_their_references(self):
        with self.conn:
            _catalog(self.conn, STASHDB_PREFIX + "abc", "Dato Foland")
            _catalog(self.conn, STASHDB_PREFIX + "xyz", "Untouched Person")
            replace_reference_images_for_source_people(self.conn, "stashdb", [
                (STASHDB_PREFIX + "abc", "abc", ["https://stashdb.org/one.jpg"]),
                (STASHDB_PREFIX + "xyz", "xyz", ["https://stashdb.org/other.jpg"]),
            ])

        with self.conn:
            replace_reference_images_for_source_people(self.conn, "stashdb", [(
                STASHDB_PREFIX + "abc", "abc", ["https://stashdb.org/two.jpg"],
            )])

        untouched = self.conn.execute(
            "SELECT active FROM performer_reference_images WHERE performer_id=%s",
            (STASHDB_PREFIX + "xyz",)).fetchall()
        self.assertEqual([row[0] for row in untouched], [True])


def _page(rows: list[dict]) -> dict:
    return {"data": {"queryPerformers": {"count": len(rows), "performers": rows}}}


class StashdbReferenceSyncTests(PgTestCase):
    """The catalogue sync registers every profile image and its provenance."""

    def _sync(self, rows: list[dict]) -> None:
        def post(endpoint, json=None, headers=None, timeout=None):
            return _page(rows)

        sync_catalog(self.conn, token="test-token", post=post, per_page=100, pause=0)

    def test_catalogue_sync_registers_every_profile_image(self):
        self._sync([{
            "id": "abc",
            "name": "Dato Foland",
            "images": [{"url": "https://stashdb.org/one.jpg"},
                       {"url": "https://stashdb.org/two.jpg"}],
        }, {
            "id": "no-images",
            "name": "Person Without Profile Images",
        }])

        rows = self.conn.execute(
            "SELECT performer_id,source,source_person_id,source_image_key,source_url,active "
            "FROM performer_reference_images ORDER BY source_url").fetchall()
        self.assertEqual([tuple(row[:3]) + (row[4], row[5]) for row in rows], [
            (STASHDB_PREFIX + "abc", "stashdb", "abc", "https://stashdb.org/one.jpg", True),
            (STASHDB_PREFIX + "abc", "stashdb", "abc", "https://stashdb.org/two.jpg", True),
        ])
        self.assertEqual(rows[0][3], _sha("https://stashdb.org/one.jpg"))

    def test_catalogue_sync_without_the_images_field_keeps_known_references(self):
        self._sync([{
            "id": "abc",
            "name": "Dato Foland",
            "images": [{"url": "https://stashdb.org/one.jpg"}],
        }])
        with self.conn:
            _gallery(self.conn, STASHDB_PREFIX + "abc", reference_image_count=1)

        self._sync([{"id": "abc", "name": "Dato Foland"}])

        self.assertEqual(self.conn.execute(
            "SELECT active FROM performer_reference_images").fetchall(), [(True,)])
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM performer_reference_galleries").fetchone())

    def test_unchanged_provider_images_keep_the_derived_gallery(self):
        profile = [{
            "id": "abc",
            "name": "Dato Foland",
            "images": [{"url": "https://stashdb.org/one.jpg"},
                       {"url": "https://stashdb.org/two.jpg"}],
        }]
        self._sync(profile)
        with self.conn:
            _gallery(self.conn, STASHDB_PREFIX + "abc", reference_image_count=2)
            _embedding(self.conn, STASHDB_PREFIX + "abc", "d" * 64)

        self._sync(profile)

        self.assertEqual(self.conn.execute(
            "SELECT status FROM performer_reference_galleries").fetchall(), [("no_vector",)])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_reference_embeddings").fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_reference_images WHERE active=TRUE").fetchone()[0], 2)

    def test_catalogue_sync_drops_references_of_a_deleted_performer(self):
        self._sync([{
            "id": "abc",
            "name": "Dato Foland",
            "images": [{"url": "https://stashdb.org/one.jpg"}],
        }])
        with self.conn:
            _gallery(self.conn, STASHDB_PREFIX + "abc", reference_image_count=1)
            _embedding(self.conn, STASHDB_PREFIX + "abc", "c" * 64)

        self._sync([{
            "id": "abc",
            "name": "Dato Foland",
            "deleted": True,
            "images": [{"url": "https://stashdb.org/one.jpg"}],
        }])

        self.assertEqual(self.conn.execute(
            "SELECT active FROM performer_reference_images").fetchall(), [(False,)])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM performer_reference_galleries").fetchone())
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM performer_reference_embeddings").fetchone())

    def test_changed_provider_images_invalidate_the_derived_gallery(self):
        self._sync([{
            "id": "abc",
            "name": "Dato Foland",
            "images": [{"url": "https://stashdb.org/one.jpg"}],
        }])
        with self.conn:
            _gallery(self.conn, STASHDB_PREFIX + "abc", reference_image_count=1)

        self._sync([{
            "id": "abc",
            "name": "Dato Foland",
            "images": [{"url": "https://stashdb.org/two.jpg"}],
        }])

        rows = dict(self.conn.execute(
            "SELECT source_url,active FROM performer_reference_images").fetchall())
        self.assertEqual(rows, {"https://stashdb.org/one.jpg": False,
                                "https://stashdb.org/two.jpg": True})
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM performer_reference_galleries").fetchone())


class RankReferenceCandidatesTests(PgTestCase):
    def test_orders_source_images_then_library_appearances(self):
        with self.conn:
            _catalog(self.conn, "stashdb:many", "Many Images")
            _catalog(self.conn, "stashdb:few", "Few Images")
            _catalog(self.conn, "stashdb:popular", "Popular Performer")
            _appearance(self.conn, "Many Images", 5)
            _appearance(self.conn, "Few Images", 9)
            _appearance(self.conn, "Popular Performer", 4)
            replace_reference_images_for_source_people(self.conn, "stashdb", [
                ("stashdb:many", "many", ["https://stashdb.org/a.jpg", "https://stashdb.org/b.jpg"]),
                ("stashdb:few", "few", ["https://stashdb.org/c.jpg"]),
                ("stashdb:popular", "popular", ["https://stashdb.org/d.jpg"]),
            ])

        candidates = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=4, limit=10, image_count_mode="source")

        self.assertEqual([item.performer_id for item in candidates],
                         ["stashdb:many", "stashdb:few", "stashdb:popular"])
        self.assertEqual([item.reference_image_count for item in candidates], [2, 1, 1])
        self.assertEqual(candidates[0].library_video_count, 5)

    def test_library_order_leads_with_the_most_credited_performers(self):
        with self.conn:
            _catalog(self.conn, "stashdb:documented", "Well Documented")
            _catalog(self.conn, "stashdb:popular", "Library Regular")
            _appearance(self.conn, "Well Documented", 4)
            _appearance(self.conn, "Library Regular", 12)
            replace_reference_images_for_source_people(self.conn, "stashdb", [
                ("stashdb:documented", "documented",
                 ["https://stashdb.org/a.jpg", "https://stashdb.org/b.jpg",
                  "https://stashdb.org/c.jpg"]),
                ("stashdb:popular", "popular", ["https://stashdb.org/d.jpg"]),
            ])

        by_images = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=4, limit=10, image_count_mode="source")
        by_library = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=4, limit=10, image_count_mode="source",
            order="library")

        self.assertEqual([item.performer_id for item in by_images],
                         ["stashdb:documented", "stashdb:popular"])
        self.assertEqual([item.performer_id for item in by_library],
                         ["stashdb:popular", "stashdb:documented"])
        self.assertEqual(by_library[0].library_video_count, 12)

    def test_library_order_limits_the_popular_segment_first(self):
        with self.conn:
            for index, videos in enumerate((3, 8, 20)):
                performer_id = f"stashdb:p{index}"
                name = f"Performer {index}"
                _catalog(self.conn, performer_id, name)
                _appearance(self.conn, name, videos)
                replace_reference_images_for_source_people(self.conn, "stashdb", [
                    (performer_id, f"p{index}", [f"https://stashdb.org/{index}.jpg"]),
                ])

        top_two = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=1, limit=2, image_count_mode="source",
            order="library")

        self.assertEqual([item.performer_id for item in top_two],
                         ["stashdb:p2", "stashdb:p1"])

    def test_rejects_an_unknown_queue_order(self):
        with self.assertRaises(ValueError):
            rank_performer_reference_candidates(
                self.conn, minimum_library_videos=1, limit=1, image_count_mode="source",
                order="popularity")

    def test_ambiguous_credit_label_is_never_ranked(self):
        with self.conn:
            _catalog(self.conn, "stashdb:one", "Shared Name")
            _catalog(self.conn, "stashdb:two", "Shared Name")
            _appearance(self.conn, "Shared Name", 6)

        candidates = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=1, limit=10, image_count_mode="source")
        self.assertEqual(candidates, [])

    def test_credit_belongs_to_the_profile_actually_named_that_way(self):
        # One profile is called "Johnny Donovan"; another merely carries the
        # string as an approved alias, which used to drop the credit entirely.
        with self.conn:
            _catalog(self.conn, "stashdb:name", "Johnny Donovan")
            _catalog(self.conn, "stashdb:alias", "Other Performer")
            _alias(self.conn, "stashdb:alias", "Johnny Donovan",
                   normalized="johnnydonovan")
            _appearance(self.conn, "Johnny Donovan", 7)

        candidates = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=1, limit=10, image_count_mode="source")
        self.assertEqual([item.performer_id for item in candidates], ["stashdb:name"])
        self.assertEqual(candidates[0].library_video_count, 7)

    def test_approved_alias_maps_a_library_credit_to_one_identity(self):
        with self.conn:
            _catalog(self.conn, "stashdb:one", "Canonical Name")
            _alias(self.conn, "stashdb:one", "Alias Spelling", normalized="aliasspelling")
            _appearance(self.conn, "Alias Spelling", 3)

        candidates = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=3, limit=10, image_count_mode="source")
        self.assertEqual([item.performer_id for item in candidates], ["stashdb:one"])
        self.assertEqual(candidates[0].library_video_count, 3)

    def test_single_face_mode_counts_only_hashed_one_face_images(self):
        with self.conn:
            _catalog(self.conn, "stashdb:abc", "Dato Foland")
            _appearance(self.conn, "Dato Foland", 4)
            replace_reference_images_for_source_people(self.conn, "stashdb", [(
                "stashdb:abc", "abc",
                [
                    "https://stashdb.org/one.jpg",
                    "https://stashdb.org/two.jpg",
                    "https://stashdb.org/three.jpg",
                    "https://stashdb.org/four.jpg",
                ],
            )])
            self.conn.execute(
                "UPDATE performer_reference_images SET content_sha256=%s,face_count=1 "
                "WHERE source_image_key=%s", ("1" * 64, _sha("https://stashdb.org/one.jpg")))
            self.conn.execute(
                "UPDATE performer_reference_images SET content_sha256=%s,face_count=1 "
                "WHERE source_image_key=%s", ("2" * 64, _sha("https://stashdb.org/two.jpg")))
            self.conn.execute(
                "UPDATE performer_reference_images SET content_sha256=%s,face_count=2 "
                "WHERE source_image_key=%s", ("3" * 64, _sha("https://stashdb.org/three.jpg")))

        single_face = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=1, limit=10)
        source = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=1, limit=10, image_count_mode="source")
        self.assertEqual(single_face[0].reference_image_count, 2)
        self.assertEqual(source[0].reference_image_count, 4)

    def test_pending_model_version_selects_only_stale_or_incomplete_galleries(self):
        with self.conn:
            _catalog(self.conn, "stashdb:current", "Current Profile")
            _catalog(self.conn, "stashdb:stale", "Stale Profile")
            for performer_id in ("stashdb:current", "stashdb:stale"):
                _appearance(self.conn, self.conn.execute(
                    "SELECT name FROM performer_catalog WHERE id=%s", (performer_id,)
                ).fetchone()[0], 3)
            replace_reference_images_for_source_people(self.conn, "stashdb", [
                ("stashdb:current", "current", ["https://stashdb.org/a.jpg"]),
                ("stashdb:stale", "stale", ["https://stashdb.org/b.jpg"]),
            ])
            self.conn.execute(
                "UPDATE performer_reference_images SET processed_model_version='model-v2' "
                "WHERE performer_id=ANY(%s)",
                (["stashdb:current", "stashdb:stale"],))
            _gallery(self.conn, "stashdb:current", model_version="model-v2",
                     reference_image_count=1)
            _gallery(self.conn, "stashdb:stale", model_version="model-v1",
                     reference_image_count=1)

        pending = rank_performer_reference_candidates(
            self.conn, minimum_library_videos=1, limit=10, image_count_mode="source",
            pending_model_version="model-v2")

        self.assertEqual([item.performer_id for item in pending], ["stashdb:stale"])

    def test_rejects_unknown_image_count_mode(self):
        with self.assertRaises(ValueError):
            rank_performer_reference_candidates(
                self.conn, minimum_library_videos=1, limit=1, image_count_mode="everything")
