import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from pg_helper import PgTestCase


from sync.scene_scrapers import (
    ScrapedScene,
    backfill_scenes,
    backfill_telegram_fingerprints,
    _telegram_fingerprint_batch_limit,
    _telegram_oshash,
)


class TestOshashAlgorithm(unittest.TestCase):
    def test_keeps_full_tail_block_when_blocks_overlap(self):
        class Response:
            status_code = 206

            def __init__(self, start, end, total):
                self.headers = {"content-range": f"bytes {start}-{end}/{total}"}
                self.data = bytes([1]) * (end - start + 1)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_bytes(self):
                yield self.data

        class Client:
            def __init__(self):
                self.ranges = []

            def stream(self, method, url, *, headers, timeout):
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                self.ranges.append((start, end))
                return Response(start, end, 86_193)

        client = Client()
        fingerprint, bytes_read = _telegram_oshash(
            "telegram:-1001234567890:42:999", http_client=client,
        )
        self.assertEqual(client.ranges, [(0, 65535), (20_657, 86_192)])
        self.assertEqual(bytes_read, 131_072)
        expected = (86_193 + int.from_bytes(bytes([1]) * 8, "little") * 16_384) & 0xFFFFFFFFFFFFFFFF
        self.assertEqual(fingerprint, f"{expected:016x}")


class TestBackfillScenes(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_dir = Path(self.temp_dir.name)

    def test_trusted_proposals_are_applied_once_and_preserve_overrides(self):
        from common.metadata_review import store_metadata_review_proposal
        from sync.scene_scraper_backfill import apply_pending_fingerprint_proposals
        video_id = 'telegram:-1001:99:999'
        self.conn.execute("INSERT INTO videos (id,provider,title,plot,studio,first_seen,last_seen,scene_match_source,scene_match_external_id) VALUES (%s,'telegram','Old','Old plot','Old studio',1,1,'stashdb:phash','scene-1')", (video_id,))
        self.conn.execute("INSERT INTO video_metadata_overrides (video_id,fields,revision) VALUES (%s,%s::jsonb,1)", (video_id, json.dumps({'studio': 'My studio'})))
        store_metadata_review_proposal(self.conn, video_id, {'plot': 'New plot', 'studio': 'New studio'}, source='stashdb:phash', external_id='scene-1', source_url='', confidence=0.9)
        self.conn.commit()
        with patch('sync.scene_scrapers._update_media_files'):
            self.assertEqual(apply_pending_fingerprint_proposals(self.conn, self.media_dir), (1, 1))
            self.assertEqual(apply_pending_fingerprint_proposals(self.conn, self.media_dir), (0, 0))
        row = self.conn.execute('SELECT plot,studio FROM videos WHERE id=%s', (video_id,)).fetchone()
        self.assertEqual(tuple(row), ('New plot', 'Old studio'))
        self.assertEqual(self.conn.execute('SELECT status FROM metadata_review_proposals WHERE video_id=%s', (video_id,)).fetchone()[0], 'accepted')

    def test_text_proposals_apply_but_do_not_replace_hash_matches(self):
        from common.metadata_review import store_metadata_review_proposal
        from sync.scene_scraper_backfill import apply_pending_fingerprint_proposals
        for suffix, source in [('101', 'stashdb:title_exact'), ('102', 'stashdb:phash')]:
            video_id = f'telegram:-1001:{suffix}:999'
            self.conn.execute("INSERT INTO videos (id,provider,title,plot,first_seen,last_seen,scene_match_source,scene_match_external_id) VALUES (%s,'telegram','Old','Old plot',1,1,%s,'scene-1')", (video_id, source))
            store_metadata_review_proposal(self.conn, video_id, {'plot': 'New plot'}, source='stashdb:title_exact', external_id='scene-1', source_url='', confidence=0.9)
        self.conn.commit()
        with patch('sync.scene_scrapers._update_media_files'):
            self.assertEqual(apply_pending_fingerprint_proposals(self.conn, self.media_dir), (2, 1))
        rows = self.conn.execute("SELECT v.plot,p.status FROM videos v JOIN metadata_review_proposals p ON p.video_id=v.id ORDER BY v.id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [('New plot', 'accepted'), ('Old plot', 'rejected')])

    def test_performer_duration_proposals_auto_apply_below_hash_matches(self):
        from common.metadata_review import store_metadata_review_proposal
        from sync.scene_scraper_backfill import apply_pending_fingerprint_proposals
        # The performer+duration strategy is trusted for its own scene identity...
        first = 'telegram:-1001:105:999'
        self.conn.execute(
            "INSERT INTO videos (id,provider,title,plot,first_seen,last_seen,scene_match_source,scene_match_external_id) "
            "VALUES (%s,'telegram','Old','Old plot',1,1,'stashdb:performer_duration_v1','scene-3')", (first,))
        self.conn.execute("INSERT INTO synced_files (file_path,video_id) VALUES ('first.jpg',%s)", (first,))
        store_metadata_review_proposal(self.conn, first, {'plot': 'New plot'}, source='stashdb:performer_duration_v1', external_id='scene-3', source_url='', confidence=0.9)
        # ...but never outranks a hash-based match on the same video.
        second = 'telegram:-1001:106:999'
        self.conn.execute(
            "INSERT INTO videos (id,provider,title,plot,first_seen,last_seen,scene_match_source,scene_match_external_id) "
            "VALUES (%s,'telegram','Old','Old plot',1,1,'stashdb:phash','scene-3')", (second,))
        self.conn.execute("INSERT INTO synced_files (file_path,video_id) VALUES ('second.jpg',%s)", (second,))
        store_metadata_review_proposal(self.conn, second, {'plot': 'New plot'}, source='stashdb:performer_duration_v1', external_id='scene-3', source_url='', confidence=0.9)
        self.conn.commit()
        with patch('sync.scene_scrapers._update_media_files'):
            self.assertEqual(apply_pending_fingerprint_proposals(self.conn, self.media_dir), (2, 1))
        rows = self.conn.execute("SELECT v.plot,p.status FROM videos v JOIN metadata_review_proposals p ON p.video_id=v.id ORDER BY v.id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [('New plot', 'accepted'), ('Old plot', 'rejected')])

    def test_pending_proposal_without_registered_media_is_deferred(self):
        from common.metadata_review import store_metadata_review_proposal
        from sync.scene_scraper_backfill import apply_pending_fingerprint_proposals
        video_id = 'telegram:-1001:104:999'
        self.conn.execute("INSERT INTO videos (id,provider,title,plot,first_seen,last_seen,scene_match_source,scene_match_external_id) VALUES (%s,'telegram','Old','Old plot',1,1,'stashdb:title_exact','scene-2')", (video_id,))
        store_metadata_review_proposal(self.conn, video_id, {'plot': 'New plot'}, source='stashdb:title_exact', external_id='scene-2', source_url='', confidence=0.9)
        self.conn.commit()
        self.assertEqual(apply_pending_fingerprint_proposals(self.conn, self.media_dir), (0, 0))
        proposal = self.conn.execute('SELECT status,attempt_count FROM metadata_review_proposals WHERE video_id=%s', (video_id,)).fetchone()
        self.assertEqual(tuple(proposal), ('pending', 1))
        self.assertEqual(self.conn.execute('SELECT plot FROM videos WHERE id=%s', (video_id,)).fetchone()[0], 'Old plot')

    def test_pending_proposal_applies_when_registered_media_exists(self):
        from common.metadata_review import store_metadata_review_proposal
        from sync.scene_scraper_backfill import apply_pending_fingerprint_proposals
        video_id = 'telegram:-1001:103:999'
        self.conn.execute("INSERT INTO videos (id,provider,title,plot,first_seen,last_seen,scene_match_source,scene_match_external_id) VALUES (%s,'telegram','Old','Old plot',1,1,'stashdb:title_exact','scene-1')", (video_id,))
        for name in ('first', 'second'):
            self.conn.execute('INSERT INTO synced_files (file_path,video_id) VALUES (%s,%s)', (name + '.jpg', video_id))
        store_metadata_review_proposal(self.conn, video_id, {'plot': 'New plot'}, source='stashdb:title_exact', external_id='scene-1', source_url='', confidence=0.9)
        self.conn.commit()
        self.assertEqual(apply_pending_fingerprint_proposals(self.conn, self.media_dir), (1, 1))
        self.assertEqual(self.conn.execute('SELECT status FROM metadata_review_proposals WHERE video_id=%s', (video_id,)).fetchone()[0], 'accepted')
        self.assertEqual(self.conn.execute('SELECT plot FROM videos WHERE id=%s', (video_id,)).fetchone()[0], 'New plot')

    def test_backfill_scenes_enriches_db(self):
        vid_id = "telegram:-1001:42:999"
        self.conn.execute(
            """
            INSERT INTO videos (id, provider, title, slug, duration, performers, studio, first_seen, last_seen, source_text)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (vid_id, "telegram", "Summer Buddies", "999", 780, json.dumps(["Aiden Shaw"]), "Falcon Studios", 1000, 1000,
             "Title: Summer Buddies\nCast: Aiden Shaw"),
        )
        self.conn.commit()

        self.conn.execute(
            "INSERT INTO performer_bios (name, bio, updated_at, stashdb_url, pbc_url) VALUES (%s, %s, %s, %s, %s)",
            ("Aiden Shaw", "bio", 100, "https://stashdb.org/performers/aiden", "https://pbc.xxx/wiki/Aiden_Shaw"),
        )
        self.conn.commit()

        mock_scene = ScrapedScene(
            title="Summer Buddies",
            plot="Sweaty gym jocks action.",
            date="2006-06-01",
            duration=783,
            poster_url="",
            performers=["Aiden Shaw", "Alec Campbell"],
            tags=["Anal"],
            studio="Falcon Studios",
            confidence=0.95,
            source="stashdb",
            external_id="stash-uuid-12345",
            url="https://stashdb.org/scenes/stash-uuid-12345",
        )

        with patch("sync.scene_scraper_text_sources.search_scene_by_exact_title", return_value=mock_scene), \
             patch("sync.scene_scrapers.backfill_telegram_fingerprints", return_value=(0, 0)), \
             patch("sync.scene_scrapers.backfill_missing_telegram_oshashes", return_value=(0, 0)):
            checked, updated = backfill_scenes(self.conn, self.media_dir, limit=10, sleep_sec=0)

        # The title lookup and official performer-alias pass both inspect this row.
        self.assertEqual((checked, updated), (2, 1))

        # Check DB update
        row = self.conn.execute("SELECT plot, date_released, performers, scene_matched_at FROM videos WHERE id = %s", (vid_id,)).fetchone()
        self.assertEqual(row[0], "Sweaty gym jocks action.")
        self.assertEqual(row[1], "2006-06-01")
        self.assertEqual(json.loads(row[2]), ["Aiden Shaw", "Alec Campbell"])
        self.assertGreater(row[3], 0)
        proposal = self.conn.execute(
            "SELECT changes FROM metadata_review_proposals WHERE video_id=%s AND status='pending'", (vid_id,),
        ).fetchone()
        self.assertIsNone(proposal)

    def test_telegram_fingerprint_match_fills_blanks_and_stages_existing_values(self):
        vid_id = "telegram:-1001234567890:42:999"
        other_id = "telegram:-1001234567890:43:998"
        self.conn.execute(
            """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
               VALUES (%s,'telegram','Example Scene #42',600,'[]','Example Studio',1000,1000)""",
            (vid_id,),
        )
        self.conn.execute(
            """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
               VALUES (%s,'telegram','Different upload',600,'[]','Example Studio',1000,1000)""",
            (other_id,),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) VALUES (%s,'OSHASH',%s)",
            (other_id, "0123456789abcdef"),
        )
        self.conn.commit()
        scene = ScrapedScene(
            title="Scene from exact hash", plot="Scene description", date="2020-01-02",
            performers=["Performer One"], tags=["Drama"], studio="Known Studio",
            poster_url="", external_id="scene-1",
        )
        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINTS_ENABLED": "true"}), \
             patch("sync.scene_scrapers._telegram_oshash", return_value=("0123456789abcdef", 131072)), \
             patch("sync.scene_scrapers._search_tpdb_scene_by_oshash", return_value=scene):
            self.assertEqual(backfill_telegram_fingerprints(
                self.conn, self.media_dir, limit=1, sleep_sec=0, video_ids=[vid_id],
            ), (1, 1))
        row = self.conn.execute(
            "SELECT title,plot,date_released,performers,tags,studio FROM videos WHERE id=%s", (vid_id,)
        ).fetchone()
        self.assertEqual(row[0:3], ("Example Scene #42", "Scene description", "2020-01-02"))
        self.assertEqual(json.loads(row[3]), ["Performer One"])
        self.assertEqual(json.loads(row[4]), ["Drama"])
        self.assertEqual(row[5], "Example Studio")
        proposal = self.conn.execute(
            "SELECT changes FROM metadata_review_proposals WHERE video_id=%s AND status='pending'", (vid_id,),
        ).fetchone()
        changes = json.loads(proposal[0])
        self.assertEqual(changes["title"], "Scene from exact hash")
        self.assertEqual(changes["studio"], "Known Studio")
        state = self.conn.execute(
            "SELECT outcome FROM external_metadata_attempts WHERE entity_key=%s AND source='telegram_fingerprint'",
            (vid_id,),
        ).fetchone()
        self.assertEqual(state[0], "found")
        cached_hash = self.conn.execute(
            "SELECT fingerprint FROM video_fingerprints WHERE video_id=%s AND algorithm='OSHASH'",
            (vid_id,),
        ).fetchone()
        self.assertEqual(cached_hash[0], "0123456789abcdef")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE action='hide'",
        ).fetchone()[0], 0)

    def test_catalog_scene_match_replaces_provider_title(self):
        vid_id = "telegram:-1001234567890:42:999"
        self.conn.execute(
            """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
               VALUES (%s,'telegram','Provider Caption #42',600,'[]','Example Studio',1000,1000)""",
            (vid_id,),
        )
        self.conn.commit()
        self.conn.execute("INSERT INTO synced_files (file_path,video_id) VALUES (%s,%s)", ("Example 42.jpg", vid_id))
        self.conn.commit()
        scene = ScrapedScene(
            title="Catalog Scene Title", plot="Scene description", date="2020-01-02",
            performers=["Performer One"], tags=["Drama"], studio="Known Studio",
            poster_url="", external_id="stash-uuid-1",
            url="https://stashdb.org/scenes/stash-uuid-1", source="stashdb:phash",
        )
        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINTS_ENABLED": "true"}), \
             patch("sync.scene_scrapers._telegram_oshash", return_value=("0123456789abcdef", 131072)), \
             patch("sync.scene_scrapers._search_stashdb_scene_by_fingerprint", return_value=scene):
            self.assertEqual(backfill_telegram_fingerprints(
                self.conn, self.media_dir, limit=1, sleep_sec=0, video_ids=[vid_id],
            ), (1, 1))
        row = self.conn.execute(
            "SELECT title,scene_match_source,scene_match_external_id FROM videos WHERE id=%s", (vid_id,)
        ).fetchone()
        self.assertEqual(row[0], "Catalog Scene Title")
        self.assertEqual(row[1], "stashdb:phash")
        self.assertEqual(row[2], "stash-uuid-1")

    def test_telegram_fingerprint_backfill_covers_all_channels(self):
        video_ids = [
            "telegram:-1001234567890:420:999",
            "telegram:-1001234567891:421:998",
        ]
        for index, video_id in enumerate(video_ids):
            self.conn.execute(
                """INSERT INTO videos (id,provider,title,duration,performers,first_seen,last_seen)
                   VALUES (%s,'telegram',%s,600,'[]',1000,1000)""",
                (video_id, f"Untitled upload {index}"),
            )
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) VALUES (%s,'OSHASH',%s)",
                (video_id, f"{index + 1:016x}"),
            )
        self.conn.commit()

        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINTS_ENABLED": "true", "TELEGRAM_PHASH_ENABLED": "false"}), \
             patch("sync.scene_scrapers.search_scene_by_oshash", return_value=None):
            self.assertEqual(backfill_telegram_fingerprints(
                self.conn, self.media_dir, limit=10, sleep_sec=0,
            ), (2, 0))

        attempts = self.conn.execute(
            """SELECT entity_key,source,outcome FROM external_metadata_attempts
               WHERE entity_key = ANY(%s) ORDER BY entity_key""",
            (video_ids,),
        ).fetchall()
        self.assertEqual(attempts, [
            (video_ids[0], "telegram_fingerprint", "no_match"),
            (video_ids[1], "telegram_fingerprint", "no_match"),
        ])


    def test_uses_only_exact_head_and_tail_ranges(self):
        class Response:
            def __init__(self, start, end, total):
                self.status_code = 206
                self.headers = {"content-range": f"bytes {start}-{end}/{total}"}
                self.data = bytes([1]) * (end - start + 1)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_bytes(self):
                yield self.data

        class Client:
            def __init__(self):
                self.ranges = []

            def stream(self, method, url, *, headers, timeout):
                self.assertions = (method, url, timeout)
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                self.ranges.append((start, end))
                return Response(start, end, 300_000)

        client = Client()
        fingerprint, bytes_read = _telegram_oshash(
            "telegram:-1001234567890:42:999", http_client=client,
        )
        self.assertEqual(client.ranges, [(0, 65535), (234464, 299999)])
        self.assertEqual(bytes_read, 131072)
        expected = (300_000 + int.from_bytes(bytes([1]) * 8, "little") * (65536 // 8) * 2) & 0xFFFFFFFFFFFFFFFF
        self.assertEqual(fingerprint, f"{expected:016x}")

    def test_no_match_advances_the_bounded_daily_queue(self):
        for suffix, title, seen in (("1", "No listing for Alice", 1000),
                                    ("2", "No listing for Bob", 2000),
                                    ("3", "No listing for Carol", 3000)):
            self.conn.execute(
                "INSERT INTO videos (id,provider,title,studio,performers,first_seen,last_seen,source_text) "
                "VALUES (%s,'telegram',%s,'Unknown Studio','[]',%s,%s,%s)",
                (f"telegram:-1001:{suffix}:unique", title, seen, seen, f"Title: {title}"))
        self.conn.commit()
        titles = []

        def no_match(title, **_kwargs):
            titles.append(title)
            return None

        with patch("sync.scene_scraper_text_sources.search_scene_by_exact_title", side_effect=no_match), \
             patch("sync.scene_scrapers.backfill_telegram_fingerprints", return_value=(0, 0)), \
             patch("sync.scene_scrapers.backfill_missing_telegram_oshashes", return_value=(0, 0)):
            # The caption-title stage and its fuzzy retry each advance their own
            # bounded attempt queue for the same video in one pass.
            self.assertEqual(backfill_scenes(self.conn, self.media_dir, limit=1, sleep_sec=0), (2, 0))
            self.assertEqual(backfill_scenes(self.conn, self.media_dir, limit=1, sleep_sec=0), (2, 0))
        self.assertEqual(titles, ["No listing for Alice", "No listing for Bob"])
        states = self.conn.execute(
            "SELECT entity_key,outcome FROM external_metadata_attempts "
            "WHERE entity_type='video' AND source='telegram_caption_title_exact_v1' ORDER BY entity_key"
        ).fetchall()
        self.assertEqual(len(states), 2)
        self.assertTrue(all(row[1] == "no_match" for row in states))
        fuzzy_states = self.conn.execute(
            "SELECT entity_key,outcome FROM external_metadata_attempts "
            "WHERE entity_type='video' AND source='telegram_caption_title_fuzzy_v1' ORDER BY entity_key"
        ).fetchall()
        self.assertEqual(len(fuzzy_states), 2)
        self.assertTrue(all(row[1] == "no_match" for row in fuzzy_states))

    def test_telegram_fingerprint_batch_limit_default_and_env(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN", None)
            self.assertEqual(_telegram_fingerprint_batch_limit(), 200)

            os.environ["TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN"] = "50"
            self.assertEqual(_telegram_fingerprint_batch_limit(), 50)

            os.environ["TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN"] = "invalid"
            self.assertEqual(_telegram_fingerprint_batch_limit(), 200)

            os.environ["TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN"] = "2000"
            self.assertEqual(_telegram_fingerprint_batch_limit(), 1000)

            os.environ["TELEGRAM_FINGERPRINT_BACKFILL_PER_RUN"] = "-5"
            self.assertEqual(_telegram_fingerprint_batch_limit(), 1)

    def test_identification_does_not_generate_phash_when_missing(self):
        vid_id = "telegram:-1001234567890:501:999"
        self.conn.execute(
            """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
               VALUES (%s,'telegram','Scene Without Phash',600,'[]','Studio',1000,1000)""",
            (vid_id,),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) VALUES (%s,'OSHASH','0123456789abcdef')",
            (vid_id,),
        )
        self.conn.commit()

        mock_phash = MagicMock()
        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINTS_ENABLED": "true", "TELEGRAM_PHASH_ENABLED": "true"}), \
             patch("sync.scene_scrapers.search_scene_by_oshash", return_value=None), \
             patch("sync.video_fingerprints.telegram_phash", mock_phash):
            checked, updated = backfill_telegram_fingerprints(
                self.conn, self.media_dir, limit=10, sleep_sec=0, video_ids=[vid_id],
            )
            self.assertEqual(checked, 1)
            self.assertEqual(updated, 0)
            mock_phash.assert_not_called()

    def test_identification_uses_cached_phash(self):
        from sync.scene_scrapers import ScrapedScene
        vid_id = "telegram:-1001234567890:502:999"
        self.conn.execute(
            """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
               VALUES (%s,'telegram','Scene With Cached Phash',600,'[]','Studio',1000,1000)""",
            (vid_id,),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) VALUES (%s,'OSHASH','0123456789abcdef')",
            (vid_id,),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) VALUES (%s,'PHASH','abcdef0123456789')",
            (vid_id,),
        )
        self.conn.commit()

        matched_scene = ScrapedScene(
            title="Matched via Cached pHash", plot="Scene desc", date="2022-01-01",
            performers=["Performer"], tags=[], studio="Studio", poster_url="",
            external_id="scene-phash-1", source="theporndb:phash",
        )
        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINTS_ENABLED": "true", "TELEGRAM_PHASH_ENABLED": "true"}), \
             patch("sync.scene_scrapers.search_scene_by_oshash", return_value=None), \
             patch("sync.scene_scrapers.search_scene_by_phash", return_value=matched_scene), \
             patch("sync.scene_scrapers._apply_matched_scene", return_value=True):
            checked, updated = backfill_telegram_fingerprints(
                self.conn, self.media_dir, limit=10, sleep_sec=0, video_ids=[vid_id],
            )
            self.assertEqual(checked, 1)
            self.assertEqual(updated, 1)

    def test_generate_telegram_phashes_batch(self):
        from sync.scene_scrapers import generate_telegram_phashes
        vid_id = "telegram:-1001234567890:503:999"
        self.conn.execute(
            """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
               VALUES (%s,'telegram','Video For pHash Gen',600,'[]','Studio',1000,1000)""",
            (vid_id,),
        )
        self.conn.commit()

        progress_calls = []
        with patch("sync.video_fingerprints.telegram_phash", return_value=("fedcba9876543210", 2048)):
            checked, generated = generate_telegram_phashes(
                self.conn, limit=5, sleep_sec=0, video_ids=[vid_id],
                progress_callback=lambda c, t: progress_calls.append((c, t)),
            )
            self.assertEqual(checked, 1)
            self.assertEqual(generated, 1)
            self.assertIn((1, 1), progress_calls)

        row = self.conn.execute(
            "SELECT fingerprint FROM video_fingerprints WHERE video_id=%s AND algorithm='PHASH'", (vid_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "fedcba9876543210")

    def test_fingerprint_feature_enabled_optional_legacy_name(self):
        from sync.scene_scrapers import _fingerprint_feature_enabled
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(_fingerprint_feature_enabled("SOME_VAR", default=False))
            self.assertTrue(_fingerprint_feature_enabled("SOME_VAR", default=True))
        with patch.dict(os.environ, {"SOME_VAR": "true"}):
            self.assertTrue(_fingerprint_feature_enabled("SOME_VAR"))
        with patch.dict(os.environ, {"LEGACY_VAR": "1"}):
            self.assertTrue(_fingerprint_feature_enabled("SOME_VAR", "LEGACY_VAR"))

    def test_parallel_fingerprint_matching(self):
        from sync.scene_scrapers import ScrapedScene

        vids = ["telegram:-1001234567890:601:999", "telegram:-1001234567890:602:999"]
        for vid in vids:
            self.conn.execute(
                """INSERT INTO videos (id,provider,title,duration,performers,studio,first_seen,last_seen)
                   VALUES (%s,'telegram','Parallel Scene',600,'[]','Studio',1000,1000)""",
                (vid,),
            )
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) VALUES (%s,'OSHASH','0123456789abcdef')",
                (vid,),
            )
        self.conn.commit()

        matched_scene = ScrapedScene(
            title="Matched Scene", plot="Scene desc", date="2022-01-01",
            performers=["Performer"], tags=[], studio="Studio", poster_url="",
            external_id="scene-parallel-1", source="theporndb:oshash",
        )
        progress = []
        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINTS_ENABLED": "true", "TELEGRAM_FINGERPRINT_WORKERS": "2"}), \
             patch("sync.scene_scrapers.search_scene_by_oshash", return_value=matched_scene), \
             patch("sync.scene_scrapers._apply_matched_scene", return_value=True):
            checked, updated = backfill_telegram_fingerprints(
                self.conn, self.media_dir, limit=10, sleep_sec=0, video_ids=vids,
                progress_callback=lambda c, t: progress.append((c, t)),
            )
            self.assertEqual(checked, 2)
            self.assertEqual(updated, 2)
            self.assertIn((2, 2), progress)


class TestPhashMissTelemetry(unittest.TestCase):
    """A miss has to say how close the catalogue came, or the threshold is a guess."""

    def test_a_near_miss_records_its_distance(self):
        from sync.scene_scraper_fingerprint_sources import _stashdb_candidates

        scene = {
            "title": "Somebody",
            "duration": 1200,
            "fingerprints": [{"algorithm": "PHASH", "hash": "0000000000003fff"}],
        }
        observation = {}
        candidates = _stashdb_candidates(
            [scene], "0000000000000000", "PHASH", max_distance=10,
            duration=1200, duration_tolerance=2, observation=observation,
        )
        self.assertEqual(candidates, [], "fourteen bits away is outside the threshold")
        self.assertEqual(observation["closest_distance"], 14)
        self.assertEqual(observation["considered"], 1)

    def test_a_duration_mismatch_is_counted_separately(self):
        from sync.scene_scraper_fingerprint_sources import _stashdb_candidates

        scene = {"title": "Too short", "duration": 60,
                 "fingerprints": [{"algorithm": "PHASH", "hash": "0000000000000000"}]}
        observation = {}
        _stashdb_candidates([scene], "0000000000000000", "PHASH", max_distance=10,
                            duration=1200, duration_tolerance=2, observation=observation)
        self.assertEqual(observation["duration_rejected"], 1)
        self.assertNotIn("closest_distance", observation)

    def test_the_scrapers_facade_forwards_the_observation(self):
        """Every proxy between the backfill and the catalogue has to relay it.

        Missing one turned the whole phash lookup into a TypeError in production,
        so the facade is checked end to end rather than at the leaves.
        """
        import sync.scene_scrapers as scrapers

        seen = {}

        def fake_source(fingerprint, algorithm, **kwargs):
            seen.update(kwargs)
            return None

        observation = {}
        with patch.object(scrapers._fingerprint_source_module(), "search_stashdb_scene_by_fingerprint", fake_source):
            with patch.object(scrapers, "request_with_host_limit", lambda *a, **k: None, create=True):
                try:
                    scrapers.search_scene_by_phash("0000000000000000", duration=600, observation=observation)
                except TypeError as exc:
                    self.fail(f"the phash lookup raised instead of reporting a miss: {exc}")

        self.assertIs(seen.get("observation"), observation)

    def test_the_note_names_the_threshold_and_the_catalogue_state(self):
        from sync.scene_scraper_fingerprint_backfill import _observation_note

        note = _observation_note({"closest_distance": 13, "theporndb": "no_entry",
                                  "duration_rejected": 2})
        self.assertIn("closest phash distance 13 (limit 10)", note)
        self.assertIn("theporndb no_entry", note)
        self.assertIn("2 rejected on duration", note)
        self.assertEqual(_observation_note({}), "")


if __name__ == "__main__":
    unittest.main()


class TestResolverOutageIsNotAFileError(unittest.TestCase):
    """A deploy restarts the resolver; that must not park a batch in backoff."""

    def test_connection_refused_marks_the_batch_stopped_not_the_file(self):
        from sync.scene_scraper_fingerprint_backfill import _generate_one_telegram_phash

        recorded = []
        sleeps = []
        with patch("sync.video_fingerprints.telegram_phash",
                   side_effect=ConnectionRefusedError(111, "Connection refused")), \
             patch("sync.scene_scraper_fingerprint_backfill._record_error_attempt",
                   lambda *args, **kwargs: recorded.append(args)), \
             patch("sync.scene_scraper_fingerprint_backfill._core.time.sleep", sleeps.append):
            success, stop = _generate_one_telegram_phash(object(), "telegram:1:2:3", 600, 1 << 20, 60, 1000)

        self.assertFalse(success)
        self.assertTrue(stop, "the batch must stop so the round is retried later")
        self.assertEqual(recorded, [], "an outage must not write a per-file retry state")
        self.assertEqual(len(sleeps), 1, "the resolver gets one more chance before the batch stops")

    def test_a_real_failure_still_records_the_file(self):
        from sync.scene_scraper_fingerprint_backfill import _generate_one_telegram_phash

        recorded = []
        with patch("sync.video_fingerprints.telegram_phash", side_effect=ValueError("unreadable media")), \
             patch("sync.scene_scraper_fingerprint_backfill._record_error_attempt",
                   lambda *args, **kwargs: recorded.append(args)):
            success, stop = _generate_one_telegram_phash(object(), "telegram:1:2:4", 600, 1 << 20, 60, 1000)

        self.assertFalse(success)
        self.assertFalse(stop)
        self.assertEqual(len(recorded), 1)

    def test_the_unreachable_detector_reads_wrapped_errors(self):
        from sync.scene_scraper_fingerprint_backfill import _resolver_unreachable

        class ConnectError(Exception):
            pass

        try:
            try:
                raise ConnectionRefusedError(111, "Connection refused")
            except OSError as inner:
                raise ConnectError("All connection attempts failed") from inner
        except ConnectError as wrapped:
            self.assertTrue(_resolver_unreachable(wrapped))
        self.assertTrue(_resolver_unreachable(ConnectError("boom")))
        self.assertFalse(_resolver_unreachable(ValueError("duration missing")))
        self.assertFalse(_resolver_unreachable(RuntimeError("ffmpeg exited with 1")))


if __name__ == "__main__":
    unittest.main()
