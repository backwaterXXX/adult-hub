"""Unit tests for B1-B5 library discovery, metadata-free presentation, related ranking, and seeded random."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from resolver.catalog_discovery import (
    _section_seed,
    clear_discovery_cache,
    invalidate_discovery_cache,
    query_discovery_sections,
)
from resolver.catalog_presentation import (
    neutral_video_placeholder_svg,
    resolve_display_title,
)
from resolver.catalog_recommendations import (
    diversify_and_rank,
    extract_video_features,
    score_related_candidate,
)
from resolver.client_catalog import (
    PerformerRef,
    VideoItem,
    serialize_client_video,
)
from resolver.desktop_api import create_desktop_integration_app
desktop_test_app = create_desktop_integration_app()
from resolver.desktop_artwork import _resolve_video_artwork
from tests.pg_helper import PgTestCase


class MetadataFreePresentationTest(unittest.TestCase):
    def test_title_fallback_priority_order(self):
        # 1. Explicit title wins
        self.assertEqual(
            resolve_display_title(
                "Confirmed Title",
                source_text="Caption text",
                source_filename="raw_file.mp4",
                duration_seconds=1200,
            ),
            "Confirmed Title",
        )
        # 2. Cleaned source_text when title is empty
        self.assertEqual(
            resolve_display_title(
                "",
                source_text="https://t.me/chan/123\nSummer Beach Trip #hd @channel",
                source_filename="clip_001.mp4",
                duration_seconds=1200,
            ),
            "Summer Beach Trip",
        )
        # 3. Readable filename when title and source_text are empty
        self.assertEqual(
            resolve_display_title(
                None,
                source_text="https://t.me/only_link",
                source_filename="my_vacation_clip_2025_[1080p].mp4",
                duration_seconds=1200,
            ),
            "my vacation clip 2025",
        )
        # 4. Neutral fallback with facts only (no invented studio/cast/plot)
        self.assertEqual(
            resolve_display_title(None, duration_seconds=2520, height=1080),
            "Video · 1080p · 42m",
        )
        self.assertEqual(
            resolve_display_title(None, duration_seconds=0),
            "Library Video",
        )

    def test_serialize_client_video_never_returns_empty_title_or_invents_metadata(self):
        row = {
            "id": "telegram:-1001:1:2",
            "title": "",
            "duration": 1800,
            "source_text": "",
            "source_filename": "unnamed_clip_1080p.mkv",
            "height": 1080,
            "width": 1920,
            "categories": [],
            "tags": [],
            "performers": [],
        }
        item = serialize_client_video(row)
        self.assertEqual(item.title, "unnamed clip")
        self.assertIsNone(item.studio)
        self.assertIsNone(item.plot)
        self.assertEqual(item.performers, [])
        payload = item.to_dict()
        self.assertNotIn("source_text", payload)
        self.assertNotIn("source_filename", payload)

    def test_artwork_uses_phash_thumbnail_when_local_cover_missing(self):
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x11" * 64
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = (fake_png,)
        with patch("resolver.desktop_api._get_video_alias_ids", return_value=("v1", [])), \
             patch("resolver.desktop_artwork._local_video_artwork", return_value=None), \
             patch("resolver.desktop_artwork.db.table_names", return_value={"video_phash_thumbnails"}), \
             patch("common.image_utils.is_black_image", return_value=False):
            art = _resolve_video_artwork(conn, "v1", None, Path("/tmp"))
        self.assertEqual(art, fake_png)

    def test_artwork_endpoint_supports_optional_neutral_svg_placeholder(self):
        client = TestClient(desktop_test_app)
        auth = {"Authorization": "Bearer ah_tok_test_dummy"}
        with patch("resolver.desktop_api._db_connection"), \
             patch("resolver.desktop_api._verify_client_session", return_value={"user_id": "u1"}), \
             patch("resolver.desktop_api._resolve_artwork_asset", return_value=None), \
             patch("resolver.desktop_api._locate_artwork_file", return_value=None):
            res_default = client.get("/api/v1/artwork/video/telegram:vid-1/poster", headers=auth)
            self.assertEqual(res_default.status_code, 404)

            res_placeholder = client.get(
                "/api/v1/artwork/video/telegram:vid-1/poster?fallback=placeholder",
                headers=auth,
            )
            self.assertEqual(res_placeholder.status_code, 200)
            self.assertEqual(res_placeholder.headers.get("content-type"), "image/svg+xml")
            self.assertIn("<svg", res_placeholder.text)
        self.assertIn(b"<svg", neutral_video_placeholder_svg(label="42m"))


class RelatedMoviesRankingTest(unittest.TestCase):
    def test_explainable_reasons_without_percentages_and_works_without_cast(self):
        target = extract_video_features(
            VideoItem(
                id="v0",
                title="Desert Road - Part 1",
                duration_seconds=1800,
                channel_name="Indie Channel",
            )
        )
        same_series = extract_video_features(
            VideoItem(
                id="v1",
                title="Desert Road - Part 2",
                duration_seconds=1850,
                channel_name="Indie Channel",
            )
        )
        duration_only = extract_video_features(
            VideoItem(
                id="v2",
                title="Completely Different Topic",
                duration_seconds=1800,
                channel_name="Other Channel",
            )
        )

        score_series, reasons_series = score_related_candidate(target, same_series)
        self.assertGreater(score_series, 0)
        self.assertIn("Ta sama seria", reasons_series)
        for reason in reasons_series:
            self.assertNotIn("%", reason)

        # Similar duration alone must NOT produce a match
        score_dur, reasons_dur = score_related_candidate(target, duration_only)
        self.assertEqual(score_dur, 0)
        self.assertEqual(reasons_dur, [])

    def test_multi_performer_and_deduplication_and_diversity(self):
        target = extract_video_features(
            VideoItem(
                id="t1",
                title="Main Feature",
                duration_seconds=1800,
                studio="Alpha",
                performers=[PerformerRef(id="p1", name="Alice"), PerformerRef(id="p2", name="Bob")],
                tags=["outdoor"],
            )
        )
        c1 = extract_video_features(
            VideoItem(
                id="c1",
                title="Co-Star Scene",
                duration_seconds=1800,
                studio="Alpha",
                performers=[PerformerRef(id="p1", name="Alice"), PerformerRef(id="p2", name="Bob")],
            )
        )
        c1_dupe = extract_video_features(
            VideoItem(
                id="c1_dupe",
                title="Co-Star Scene",
                duration_seconds=1800,
                studio="Alpha",
                performers=[PerformerRef(id="p1", name="Alice")],
            )
        )
        s1, r1 = score_related_candidate(target, c1)
        s2, r2 = score_related_candidate(target, c1_dupe)
        ranked = diversify_and_rank(
            [
                (False, s1, "2026-12-01", "c1", r1, c1),
                (False, s2, "2026-12-02", "c1_dupe", r2, c1_dupe),
            ],
            limit=5,
        )
        self.assertEqual([vid for vid, _ in ranked], ["c1"])
        self.assertIn("Ten sam wykonawca", ranked[0][1])


class DiscoveryAndSeededRandomTest(unittest.TestCase):
    def test_seeded_random_allows_offset_and_returns_seed(self):
        client = TestClient(desktop_test_app)
        auth = {"Authorization": "Bearer ah_tok_test_dummy"}
        with patch("resolver.desktop_api._db_connection"), \
             patch("resolver.desktop_api._verify_client_session", return_value={"user_id": "u1"}), \
             patch("resolver.desktop_api.query_catalog_videos") as mock_q:
            mock_q.return_value = SimpleNamespace(
                to_dict=lambda: {
                    "items": [],
                    "total_count": 100,
                    "offset": 20,
                    "limit": 20,
                    "has_more": True,
                    "seed": "my-seed",
                }
            )
            res = client.get("/api/v1/catalog/videos?sort=random&offset=20&limit=20&seed=my-seed", headers=auth)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("seed"), "my-seed")
        self.assertEqual(mock_q.call_args.kwargs["offset"], 20)
        self.assertEqual(mock_q.call_args.kwargs["seed"], "my-seed")

    def test_discovery_sections_deduplicate_across_rows_and_work_without_history(self):
        shared = VideoItem(id="v1", title="Shared Video", duration_seconds=900)
        unique_recent = VideoItem(id="v2", title="Recent Clip", duration_seconds=900)
        unique_discover = VideoItem(id="v3", title="Discover Clip", duration_seconds=900)
        unique_short = VideoItem(id="v4", title="Short Clip", duration_seconds=600)

        def fake_query(conn, **kwargs):
            sort = kwargs.get("sort")
            if sort == "latest":
                items = [shared, unique_recent]
            elif kwargs.get("max_duration") == 1200:
                items = [shared, unique_short]
            elif sort == "random":
                items = [shared, unique_discover]
            else:
                items = []
            return SimpleNamespace(items=items, total_count=len(items), offset=0, limit=12, has_more=False, seed="s1")

        with patch("resolver.catalog_discovery.query_catalog_videos", side_effect=fake_query):
            payload = query_discovery_sections(object(), user_id=None, limit_per_section=4, seed="s1")

        all_ids = [item["id"] for sec in payload["sections"] for item in sec["items"]]
        self.assertEqual(len(all_ids), len(set(all_ids)), "Discovery sections must not repeat items across rows")
        section_ids = [sec["id"] for sec in payload["sections"]]
        self.assertNotIn("continue_watching", section_ids)
        self.assertIn("recently_added", section_ids)
        self.assertIn("discover_new", section_ids)

    def test_discover_endpoint_requires_auth(self):
        client = TestClient(desktop_test_app)
        res = client.get("/api/v1/catalog/discover")
        self.assertEqual(res.status_code, 401)

    def test_section_seed_stays_within_64_char_api_limit(self):
        long_seed = "a" * 64
        for suffix in ("discover", "library", "favorites", "short", "long"):
            derived = _section_seed(long_seed, suffix)
            self.assertLessEqual(len(derived), 64)
            self.assertTrue(derived.endswith(f":{suffix}"))

    def test_discover_cache_isolation_invalidation_and_fault_tolerance(self):
        clear_discovery_cache()
        calls = {"u1": 0, "u2": 0}

        def fake_query(conn, **kwargs):
            uid = kwargs.get("user_id")
            calls[uid] = calls.get(uid, 0) + 1
            item = VideoItem(id=f"{uid}-{kwargs.get('sort')}", title=f"Item {uid} {kwargs.get('sort')}", duration_seconds=900)
            return SimpleNamespace(items=[item], total_count=1, offset=0, limit=12, has_more=False, seed="s")

        with patch("resolver.catalog_discovery.query_catalog_videos", side_effect=fake_query), \
             patch("resolver.catalog_discovery._extract_disabled_channel_ids", return_value=set()):
            p1 = query_discovery_sections(object(), user_id="u1", limit_per_section=4, seed="s1")
            self.assertGreater(len(p1["sections"]), 0)
            # Warm cache hit for u1 does not re-query
            before_warm = calls["u1"]
            query_discovery_sections(object(), user_id="u1", limit_per_section=4, seed="s1")
            self.assertEqual(calls["u1"], before_warm)

            # u2 has isolated cache
            query_discovery_sections(object(), user_id="u2", limit_per_section=4, seed="s1")
            before_u2 = calls["u2"]

            # Invalidating u1 drops u1 only, preserving u2
            invalidate_discovery_cache("u1")
            query_discovery_sections(object(), user_id="u2", limit_per_section=4, seed="s1")
            self.assertEqual(calls["u2"], before_u2)
            query_discovery_sections(object(), user_id="u1", limit_per_section=4, seed="s1")
            self.assertGreater(calls["u1"], before_warm)

    def test_continue_watching_passes_in_progress_only_flag(self):
        clear_discovery_cache()
        seen_kwargs = []

        def fake_query(conn, **kwargs):
            seen_kwargs.append(kwargs)
            return SimpleNamespace(items=[], total_count=0, offset=0, limit=12, has_more=False, seed="s")

        with patch("resolver.catalog_discovery.query_catalog_videos", side_effect=fake_query), \
             patch("resolver.catalog_discovery._extract_disabled_channel_ids", return_value=set()):
            query_discovery_sections(object(), user_id="u1", limit_per_section=4, seed="s1")

        cw_calls = [k for k in seen_kwargs if k.get("sort") == "last_watched"]
        self.assertEqual(len(cw_calls), 1)
        self.assertTrue(cw_calls[0].get("in_progress_only"))

    def test_similar_videos_handles_13424_channel_and_older_target_without_404(self):
        # Simulate a library where 13,424 videos exist in one channel and both target
        # and its best performer match are outside the newest 3,000 rows.
        target_row = {
            "id": "v-old-target",
            "title": "Old Target Scene",
            "duration": 1800,
            "studio": "Indie",
            "channel_name": "MegaChannel",
            "performers": ["Anna Alpha"],
            "categories": [],
            "tags": [],
        }
        best_match_row = {
            "id": "v-old-performer-match",
            "title": "Older Performer Match",
            "duration": 1800,
            "studio": "Other",
            "channel_name": "SmallChannel",
            "performers": ["Anna Alpha"],
            "categories": [],
            "tags": [],
        }
        mega_channel_rows = [
            {
                "id": f"v-mega-{i}",
                "title": f"Mega Video {i}",
                "duration": 1800,
                "studio": "MegaStudio",
                "channel_name": "MegaChannel",
                "performers": [],
                "categories": [],
                "tags": [],
            }
            for i in range(5)
        ]

        class FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class FakeConn:
            def execute(self, sql, params=None):
                if "performers" in sql or "performer_name" in sql:
                    return FakeCursor([best_match_row])
                if "channel_name" in sql:
                    return FakeCursor(mega_channel_rows)
                if "ANY" in sql and params and "v-old-target" in str(params):
                    return FakeCursor([target_row, best_match_row])
                return FakeCursor([])

        with patch("resolver.client_catalog._tables_and_columns", return_value=({"videos"}, {"id", "title", "duration", "studio", "channel_name", "performers", "categories", "tags"})), \
             patch("resolver.client_catalog._resolve_video_detail_target", return_value="v-old-target"), \
             patch("resolver.client_catalog._fetch_video_detail_row", return_value=target_row), \
             patch("resolver.client_catalog._lookup_video_performers_catalog", return_value={}), \
             patch("resolver.client_catalog._recent_recommendation_ids", return_value=[]), \
             patch("resolver.client_catalog._extract_disabled_channel_ids", return_value=set()), \
             patch("resolver.client_catalog._build_visibility_conditions", return_value=([], [])), \
             patch("resolver.client_catalog._lookup_performers_catalog", return_value={}), \
             patch("resolver.client_catalog._lookup_user_states", return_value={}), \
             patch("resolver.client_catalog.lookup_hidden_ids", return_value=set()):
            from resolver.client_catalog import query_similar_videos
            result = query_similar_videos(FakeConn(), "v-old-target", user_id="u1", limit=5)

        self.assertIsNotNone(result)
        self.assertEqual(result[0].id, "v-old-performer-match")
        self.assertIn("Ten sam wykonawca", result[0].reasons or [])

    def test_discover_does_not_cache_partial_response_when_section_fails(self):
        clear_discovery_cache()
        fail_short = {"fail": True}

        def fake_query(conn, **kwargs):
            if kwargs.get("max_duration") == 1200 and fail_short["fail"]:
                raise RuntimeError("transient section sql failure")
            item = VideoItem(
                id=f"v-{kwargs.get('sort')}-{kwargs.get('max_duration') or 'all'}",
                title=f"Item {kwargs.get('sort')} {kwargs.get('max_duration') or 'all'}",
                duration_seconds=900,
            )
            return SimpleNamespace(items=[item], total_count=1, offset=0, limit=12, has_more=False, seed="s")

        with patch("resolver.catalog_discovery.query_catalog_videos", side_effect=fake_query), \
             patch("resolver.catalog_discovery._extract_disabled_channel_ids", return_value=set()):
            partial = query_discovery_sections(object(), user_id=None, limit_per_section=4, seed="s-part")
            self.assertNotIn("short_films", [s["id"] for s in partial["sections"]])

            fail_short["fail"] = False
            full = query_discovery_sections(object(), user_id=None, limit_per_section=4, seed="s-part")
            self.assertIn("short_films", [s["id"] for s in full["sections"]])


class TestLibraryDiscoveryPostgresResilience(PgTestCase):
    def test_discover_savepoint_recovers_from_sql_error_without_aborting_transaction(self):
        clear_discovery_cache()
        with self.conn:
            self.conn.execute("""
                INSERT INTO videos (id, provider, title, duration, playable, first_seen)
                SELECT
                    'telegram:-1001:' || i || ':' || i,
                    'telegram',
                    CASE WHEN mod(i, 2) = 0 THEN 'Long Video ' || i ELSE 'Short Video ' || i END,
                    CASE WHEN mod(i, 2) = 0 THEN 3600 ELSE 900 END,
                    1,
                    now() - make_interval(hours => i)
                FROM generate_series(1, 30) AS s(i)
                ON CONFLICT (id) DO NOTHING
            """)

        real_query = __import__("resolver.client_catalog", fromlist=["query_catalog_videos"]).query_catalog_videos
        fail_once = {"flag": True}

        def flaky_query(conn, **kwargs):
            if kwargs.get("max_duration") == 1200 and fail_once["flag"]:
                fail_once["flag"] = False
                conn.execute("SELECT * FROM nonexistent_table_for_b14_savepoint_test")
            return real_query(conn, **kwargs)

        with patch("resolver.catalog_discovery.query_catalog_videos", side_effect=flaky_query):
            res = query_discovery_sections(self.conn, user_id=None, limit_per_section=4, seed="pg-b14")

        section_ids = [s["id"] for s in res["sections"]]
        self.assertIn("recently_added", section_ids)
        self.assertIn("long_films", section_ids)
        # Connection must still be healthy and usable after SQL error inside section
        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)


class TestSearchRegressionsB23(PgTestCase):
    def test_hidden_disabled_or_filtered_literal_hit_never_suppresses_visible_fuzzy_match(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO client_users (id, username, password_hash) VALUES ('u1', 'u1', 'x') ON CONFLICT DO NOTHING"
            )
            self.conn.execute("""
                INSERT INTO videos (id, provider, title, plot, source_text, source_filename, duration, playable, studio)
                VALUES
                    ('telegram:-1001:1:1', 'telegram', 'Other Title', '', 'Sunsat literal in hidden', 'a.mp4', 900, 1, 'Alpha'),
                    ('telegram:-100999:2:2', 'telegram', 'Disabled', 'Sunsat literal in disabled', '', 'b.mp4', 900, 1, 'Alpha'),
                    ('telegram:-1001:3:3', 'telegram', 'Sunsat literal loser', '', '', 'c.mp4', 900, 1, 'Alpha'),
                    ('telegram:-1001:4:4', 'telegram', 'Sunset Boulevard', '', '', 'd.mp4', 900, 1, 'Alpha'),
                    ('telegram:-1001:5:5', 'telegram', '100%_test literal', '', '', 'e.mp4', 900, 1, 'Alpha'),
                    ('telegram:-1001:6:6', 'telegram', '100Xtest nonliteral', '', '', 'f.mp4', 900, 1, 'Alpha'),
                    ('telegram:-1001:7:7', 'telegram', NULL, '', '', 'untitled_unique_clip.mp4', 900, 1, NULL)
                ON CONFLICT (id) DO NOTHING
            """)
            self.conn.execute(
                "INSERT INTO client_user_hidden_videos (user_id, video_id) VALUES ('u1', 'telegram:-1001:1:1') ON CONFLICT DO NOTHING"
            )
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id, state, created_at) VALUES ('telegram:-1001:3:3', 'telegram:-1001:4:4', 'op1', 'active', now()) ON CONFLICT DO NOTHING"
            )

        from resolver.client_catalog import query_catalog_videos

        # Typo "Sunsat" must still find visible "Sunset Boulevard" even when hidden/disabled/loser match literally
        res = query_catalog_videos(
            self.conn, q="Sunsat", user_id="u1", disabled_channel_ids={"-100999"}, limit=20
        )
        self.assertEqual([item.id for item in res.items], ["telegram:-1001:4:4"])
        self.assertEqual(res.total_count, 1)

        # Literal % and _ must be escaped
        pct_res = query_catalog_videos(self.conn, q="100%_test", user_id="u1", limit=20)
        self.assertEqual([item.id for item in pct_res.items], ["telegram:-1001:5:5"])

        # Untitled video searchable by filename
        untitled_res = query_catalog_videos(self.conn, q="untitled_unique_clip", user_id="u1", limit=20)
        self.assertEqual([item.id for item in untitled_res.items], ["telegram:-1001:7:7"])
