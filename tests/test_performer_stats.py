"""The client performer list reads a materialised table refreshed by sync."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from resolver import client_catalog, desktop_artwork
from resolver.client_catalog import (
    PerformerRef,
    performer_stats_state,
    query_catalog_performers,
    refresh_performer_stats,
)
from tests.pg_helper import PgTestCase


def _items(page) -> list[tuple[str, str, int]]:
    return [(item.id, item.name, item.video_count) for item in page.items]


class PerformerStatsTestCase(PgTestCase):
    def setUp(self):
        super().setUp()
        self._media_tmp = tempfile.TemporaryDirectory(prefix="ah_stats_media_")
        self.addCleanup(self._media_tmp.cleanup)
        self.media_root = Path(self._media_tmp.name)
        (self.media_root / "performers").mkdir()
        (self.media_root / "performers" / "anna.png").write_bytes(b"neutral synthetic image")
        env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media_root)})
        env.start()
        self.addCleanup(env.stop)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('perf-anna', 'stashdb', 'anna', 'Anna Alpha', true),"
                "('perf-bella', 'stashdb', 'bella', 'Bella Beta', true)"
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES "
                "('Anna Alpha', 'performers/anna.png'),"
                "('Bella Beta', 'https://cdn.example.test/bella.webp')"
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) VALUES "
                "('telegram:-100123:1:1', 'telegram', 'One', 900, 1, '[\"Anna Alpha\"]'::jsonb),"
                "('telegram:-100123:2:2', 'telegram', 'Two', 900, 1, '[\"Anna Alpha\", \"Bella Beta\"]'::jsonb),"
                "('telegram:-100123:3:3', 'telegram', 'Three', 900, 1, '[\"Bella Beta\"]'::jsonb),"
                "('telegram:-100123:4:4', 'telegram', 'Four', 900, 1, '[\"Anna Alpha\"]'::jsonb)"
            )


class TestRefresh(PerformerStatsTestCase):
    def test_refresh_materialises_counts_names_and_local_photo_flag(self):
        self.assertEqual(refresh_performer_stats(self.conn), 2)

        rows = {
            row[0]: row
            for row in self.conn.execute(
                "SELECT canonical_id, canonical_name, search_names, video_count, has_photo "
                "FROM performer_stats"
            ).fetchall()
        }
        self.assertEqual(set(rows), {"perf-anna", "perf-bella"})
        anna = rows["perf-anna"]
        self.assertEqual(anna[1], "Anna Alpha")
        self.assertEqual(anna[2], ["anna alpha"])
        self.assertEqual(anna[3], 3)
        self.assertTrue(anna[4])
        # Only displayable local artwork counts: an upstream URL the artwork
        # route never proxies is not a photo.
        self.assertFalse(rows["perf-bella"][4])

        state = performer_stats_state(self.conn)
        self.assertEqual(state["row_count"], 2)
        self.assertTrue(state["config_fingerprint"])

    def test_refresh_ignores_known_studio_and_channel_labels(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) VALUES "
                "('telegram:-100123:5:5', 'telegram', 'Five', 900, 1, "
                "'[\"Naughty\", \"Anna Alpha\"]'::jsonb)"
            )

        refresh_performer_stats(self.conn)
        names = {
            row[0] for row in self.conn.execute(
                "SELECT canonical_name FROM performer_stats"
            ).fetchall()
        }
        self.assertEqual(names, {"Anna Alpha", "Bella Beta"})

    def test_refresh_replaces_previous_rows(self):
        refresh_performer_stats(self.conn)
        with self.conn:
            self.conn.execute("DELETE FROM videos WHERE id='telegram:-100123:3:3'")

        self.assertEqual(refresh_performer_stats(self.conn), 2)
        bella = self.conn.execute(
            "SELECT video_count FROM performer_stats WHERE canonical_id='perf-bella'"
        ).fetchone()
        self.assertEqual(bella[0], 1)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM performer_stats").fetchone()[0], 2
        )


class TestListReadsTheTable(PerformerStatsTestCase):
    def setUp(self):
        super().setUp()
        refresh_performer_stats(self.conn)

    def test_default_page_is_name_sorted_with_local_photo_urls(self):
        page = query_catalog_performers(self.conn, limit=50)

        self.assertEqual(page.total_count, 2)
        self.assertEqual(_items(page), [
            ("perf-anna", "Anna Alpha", 3),
            ("perf-bella", "Bella Beta", 2),
        ])
        with_photo = {item.name: item.photo_url for item in page.items}
        self.assertEqual(with_photo["Anna Alpha"], "/api/v1/artwork/performer/perf-anna")
        self.assertIsNone(with_photo["Bella Beta"])

    def test_search_letter_photo_and_count_sort(self):
        self.assertEqual(_items(query_catalog_performers(self.conn, q="bella")),
                         [("perf-bella", "Bella Beta", 2)])
        self.assertEqual(_items(query_catalog_performers(self.conn, letter="a")),
                         [("perf-anna", "Anna Alpha", 3)])
        # photo_only follows displayable local artwork, so the upstream-only
        # thumbnail does not qualify.
        self.assertEqual(_items(query_catalog_performers(self.conn, photo_only=True)),
                         [("perf-anna", "Anna Alpha", 3)])
        self.assertEqual(
            _items(query_catalog_performers(self.conn, sort="video_count", direction="asc")),
            [("perf-bella", "Bella Beta", 2), ("perf-anna", "Anna Alpha", 3)],
        )

    def test_pagination_reports_has_more(self):
        first = query_catalog_performers(self.conn, limit=1)
        second = query_catalog_performers(self.conn, limit=1, offset=1)

        self.assertEqual(first.total_count, 2)
        self.assertTrue(first.has_more)
        self.assertFalse(second.has_more)

    def test_changed_configuration_refreshes_before_the_page_is_served(self):
        with mock.patch.object(client_catalog, "_extract_disabled_channel_ids",
                               return_value={"-100123"}):
            page = query_catalog_performers(self.conn, limit=50)

        # The only channel is now disabled, so no performer has a visible video.
        self.assertEqual(page.total_count, 0)
        self.assertEqual(performer_stats_state(self.conn)["row_count"], 0)


class TestLegacyParity(PerformerStatsTestCase):
    def test_materialised_page_matches_the_legacy_query(self):
        refresh_performer_stats(self.conn)
        from_stats = query_catalog_performers(self.conn, limit=50)

        with mock.patch.object(client_catalog, "PERFORMER_STATS_TABLE", "performer_stats_absent"):
            legacy = query_catalog_performers(self.conn, limit=50)

        self.assertEqual(_items(from_stats), _items(legacy))
        self.assertEqual(from_stats.total_count, legacy.total_count)
        self.assertEqual(
            [item.photo_url for item in from_stats.items],
            [item.photo_url for item in legacy.items],
        )

    def test_legacy_query_still_serves_when_the_table_is_absent(self):
        with mock.patch.object(client_catalog, "PERFORMER_STATS_TABLE", "performer_stats_absent"):
            page = query_catalog_performers(self.conn, limit=50)

        self.assertEqual(page.total_count, 2)
        self.assertIsInstance(page.items[0], PerformerRef)



class TestArtworkStatsConsistency(PgTestCase):
    def setUp(self):
        super().setUp()
        self._media_tmp = tempfile.TemporaryDirectory(prefix="ah_stats_consistency_")
        self.addCleanup(self._media_tmp.cleanup)
        self.media_root = Path(self._media_tmp.name)
        (self.media_root / "performers").mkdir()
        (self.media_root / "photos").mkdir()
        self._env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media_root)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._seed()

    def _image(self, relative: str, content: bytes = b"neutral synthetic image") -> Path:
        path = self.media_root / relative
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

    def _video(self, video_id: str, performer_names: list[str]):
        import json

        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) "
                "VALUES (%s, 'telegram', 'Synthetic Video', 900, 1, %s::jsonb)",
                (video_id, json.dumps(performer_names)),
            )

    def _photo(self, name: str, thumb: str, updated_at=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES (%s, %s, %s)",
                (name, thumb, updated_at),
            )

    def _seed(self):
        profiles = [
            ("perf-dedup", "Dedup Star", "telegram:-100123:11:11"),
            ("perf-zero", "Zero Star", "telegram:-100123:12:12"),
            ("perf-missing", "Missing Star", "telegram:-100123:13:13"),
            ("perf-empty", "Empty Star", "telegram:-100123:14:14"),
            ("perf-fallback", "Fallback Star", "telegram:-100123:15:15"),
            ("perf-case", "Case Star", "telegram:-100123:16:16"),
        ]
        for performer_id, name, video_id in profiles:
            self._catalog(performer_id, name)
            self._video(video_id, [name])

        self._image("performers/dedup-a.png")
        self._image("performers/zero.png", b"")
        self._image("performers/case-local.png")
        self._image("photos/Fallback Star.png")
        self._image("performers/twin.png")

        self._photo("Dedup Star", "performers/dedup-a.png", 1767312000.0)
        self._photo("dedup star", "performers/dedup-a.png", 1767225600.0)
        self._photo("Zero Star", "performers/zero.png")
        self._photo("Missing Star", "performers/missing.png")
        self._photo("Empty Star", "")
        self._photo("Case Star", "https://cdn.invalid/case-star.png", 1769904000.0)
        self._photo("case star", "performers/case-local.png", 1767225600.0)

    def test_displayable_counts_dedupe_exclusions_and_list_detail_parity(self):
        refresh_performer_stats(self.conn)
        rows = {
            row[0]: (bool(row[1]), int(row[2]))
            for row in self.conn.execute(
                "SELECT canonical_id, has_photo, photo_count FROM performer_stats"
            ).fetchall()
        }
        self.assertEqual(rows["perf-dedup"], (True, 1))
        self.assertEqual(rows["perf-zero"], (False, 0))
        self.assertEqual(rows["perf-missing"], (False, 0))
        self.assertEqual(rows["perf-empty"], (False, 0))
        self.assertEqual(rows["perf-fallback"], (True, 1))
        self.assertEqual(rows["perf-case"], (True, 1))

        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("list must not read image bytes")):
            page = query_catalog_performers(self.conn, limit=50)
            detail_dedup = client_catalog.query_catalog_performer_detail(self.conn, "perf-dedup")
            detail_fallback = client_catalog.query_catalog_performer_detail(self.conn, "perf-fallback")
            detail_missing = client_catalog.query_catalog_performer_detail(self.conn, "perf-missing")

        by_name = {item.name: item for item in page.items}
        self.assertIsNotNone(by_name["Dedup Star"].photo_url)
        self.assertIsNotNone(by_name["Fallback Star"].photo_url)
        self.assertIsNotNone(by_name["Case Star"].photo_url)
        self.assertIsNone(by_name["Zero Star"].photo_url)
        self.assertIsNone(by_name["Missing Star"].photo_url)
        self.assertIsNone(by_name["Empty Star"].photo_url)
        self.assertEqual(detail_dedup.photo_url, by_name["Dedup Star"].photo_url)
        self.assertEqual(detail_fallback.photo_url, by_name["Fallback Star"].photo_url)
        self.assertIsNone(detail_missing.photo_url)
        self.assertNotIn("performers/", str([item.to_dict() for item in page.items]))
        self.assertNotIn(str(self.media_root), str([item.to_dict() for item in page.items]))

        filtered = query_catalog_performers(self.conn, photo_only=True, limit=50)
        self.assertEqual(
            sorted(item.name for item in filtered.items),
            ["Case Star", "Dedup Star", "Fallback Star"],
        )
        desc = query_catalog_performers(self.conn, sort="photo_count", direction="desc", limit=50)
        asc = query_catalog_performers(self.conn, sort="photo_count", direction="asc", limit=50)
        self.assertEqual(
            [item.name for item in desc.items],
            ["Case Star", "Dedup Star", "Fallback Star",
             "Empty Star", "Missing Star", "Zero Star"],
        )
        self.assertEqual(
            [item.name for item in asc.items],
            ["Empty Star", "Missing Star", "Zero Star",
             "Case Star", "Dedup Star", "Fallback Star"],
        )

        first = query_catalog_performers(self.conn, photo_only=True, sort="photo_count",
                                         direction="desc", limit=2, offset=0)
        second = query_catalog_performers(self.conn, photo_only=True, sort="photo_count",
                                          direction="desc", limit=2, offset=2)
        self.assertEqual(first.total_count, 3)
        self.assertTrue(first.has_more)
        self.assertFalse(second.has_more)
        self.assertEqual([i.name for i in first.items], ["Case Star", "Dedup Star"])
        self.assertEqual([i.name for i in second.items], ["Fallback Star"])

        searched = query_catalog_performers(self.conn, q="dedup", photo_only=True, limit=50)
        self.assertEqual([i.name for i in searched.items], ["Dedup Star"])
        letter = query_catalog_performers(self.conn, letter="F", photo_only=True, limit=50)
        self.assertEqual([i.name for i in letter.items], ["Fallback Star"])

        with mock.patch.object(client_catalog, "PERFORMER_STATS_TABLE", "performer_stats_absent"):
            legacy_photo = query_catalog_performers(self.conn, photo_only=True, limit=50)
            legacy_desc = query_catalog_performers(self.conn, sort="photo_count",
                                                   direction="desc", limit=50)
            legacy_page = query_catalog_performers(self.conn, photo_only=True, sort="photo_count",
                                                   direction="desc", limit=2, offset=2)
        self.assertEqual([i.id for i in legacy_photo.items], [i.id for i in filtered.items])
        self.assertEqual([i.id for i in legacy_desc.items], [i.id for i in desc.items])
        self.assertEqual([i.name for i in legacy_page.items], ["Fallback Star"])

    def test_stats_list_does_not_scan_photo_table_on_each_request(self):
        refresh_performer_stats(self.conn)
        statements: list[str] = []

        inner = self.conn

        class CountingConn:
            def __getattr__(self, name):
                return getattr(inner, name)

            def execute(self, sql, params=None):
                statements.append(sql)
                return inner.execute(sql, params)

        page = query_catalog_performers(CountingConn(), photo_only=True, sort="photo_count", limit=2)
        self.assertEqual(page.total_count, 3)
        self.assertFalse(any("FROM performer_photos" in sql for sql in statements))

    def test_file_removal_and_fallback_addition_refresh_stats_without_restart(self):
        refresh_performer_stats(self.conn)
        first = query_catalog_performers(self.conn, q="Fallback Star", limit=5)
        self.assertEqual([i.name for i in first.items], ["Fallback Star"])
        self.assertIsNotNone(first.items[0].photo_url)

        time.sleep(0.02)
        (self.media_root / "performers" / "case-local.png").unlink()
        after_removal = query_catalog_performers(self.conn, q="Case Star", limit=5).items[0]
        self.assertIsNone(after_removal.photo_url)
        detail = client_catalog.query_catalog_performer_detail(self.conn, "perf-case")
        self.assertIsNone(detail.photo_url)

        fallback_path = self.media_root / "photos" / "Case Star.png"
        fallback_path.write_bytes(b"neutral synthetic fallback")
        time.sleep(0.02)
        os.utime(self.media_root / "photos", None)
        after_addition = query_catalog_performers(self.conn, q="Case Star", limit=5).items[0]
        self.assertIsNotNone(after_addition.photo_url)
        detail = client_catalog.query_catalog_performer_detail(self.conn, "perf-case")
        self.assertIsNotNone(detail.photo_url)

    def test_unmounted_media_root_keeps_structural_local_counts(self):
        refresh_performer_stats(self.conn)
        before = {r[0]: (bool(r[1]), int(r[2])) for r in self.conn.execute(
            "SELECT canonical_id, has_photo, photo_count FROM performer_stats"
        ).fetchall()}
        self.assertEqual(before["perf-dedup"], (True, 1))
        absent = self.media_root / "not-mounted"
        with mock.patch.dict(os.environ, {"MEDIA_DIR": str(absent)}):
            page = query_catalog_performers(self.conn, limit=50)
            after = {r[0]: (bool(r[1]), int(r[2])) for r in self.conn.execute(
                "SELECT canonical_id, has_photo, photo_count FROM performer_stats"
            ).fetchall()}
            detail = client_catalog.query_catalog_performer_detail(self.conn, "perf-dedup")
        by_name = {i.name: i for i in page.items}
        self.assertTrue(after["perf-dedup"][0])
        self.assertEqual(after["perf-dedup"][1], 1)
        self.assertFalse(after["perf-zero"][0])
        self.assertFalse(after["perf-missing"][0])
        self.assertFalse(after["perf-empty"][0])
        self.assertIsNotNone(by_name["Dedup Star"].photo_url)
        self.assertIsNone(by_name["Zero Star"].photo_url)
        self.assertIsNotNone(detail.photo_url)

    def test_shared_canonical_name_removes_photo_from_stats_list_detail_and_artwork(self):
        from resolver.desktop_artwork import _resolve_performer_artwork

        name = "Twin Name"
        self._video("telegram:-100123:21:21", [name])
        self._video("telegram:-100123:22:22", [name.lower()])
        self._photo(name, "performers/twin.png")
        refresh_performer_stats(self.conn)
        rows = {
            r[0]: (bool(r[1]), int(r[2])) for r in self.conn.execute(
                "SELECT canonical_id, has_photo, photo_count FROM performer_stats "
                "WHERE lower(canonical_name) = lower(%s)", (name,)
            ).fetchall()
        }
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(state == (False, 0) for state in rows.values()))
        filtered = query_catalog_performers(self.conn, photo_only=True, limit=50)
        self.assertNotIn(name.lower(), [i.name.lower() for i in filtered.items])
        for lower_name, canonical_id in ((name, f"name:{name}"), (name.lower(), f"name:{name.lower()}")):
            self.assertFalse(client_catalog._performer_has_photo(
                self.conn, lower_name, canonical_id=canonical_id, media_root=self.media_root))
            self.assertIsNone(_resolve_performer_artwork(self.conn, canonical_id, self.media_root))


class TestSyncRefreshHook(unittest.TestCase):
    """The sync pass rebuilds the list and never fails because of it."""

    def _logger(self):
        events = []

        def record(kind):
            return lambda *args, **kwargs: events.append(
                (kind, " ".join(str(arg) for arg in args[1:]))
            )

        return mock.Mock(info=record("info"), warning=record("warning")), events

    def test_success_is_logged_and_failure_only_warns(self):
        from sync import sync_orchestration

        logger, events = self._logger()
        conn = mock.Mock()
        with mock.patch.object(sync_orchestration, "_core", mock.Mock(logger=logger)), \
                mock.patch("resolver.client_catalog.refresh_performer_stats", return_value=6699):
            sync_orchestration._refresh_catalog_caches(conn)
        self.assertEqual(events[0][0], "info")

        logger, events = self._logger()
        with mock.patch.object(sync_orchestration, "_core", mock.Mock(logger=logger)), \
                mock.patch("resolver.client_catalog.refresh_performer_stats",
                           side_effect=RuntimeError("database is gone")):
            sync_orchestration._refresh_catalog_caches(conn)
        self.assertEqual(events[0][0], "warning")
        self.assertIn("database is gone", events[0][1])


class TestColdRefreshSerialisation(unittest.TestCase):
    """A cold performer list is materialised once, not once per waiting request."""

    def test_concurrent_cold_reads_refresh_only_once(self):
        refreshed = threading.Event()
        calls: list[int] = []

        def state(_conn):
            return {"config_fingerprint": "fp"} if refreshed.is_set() else None

        def refresh(_conn):
            calls.append(1)
            refreshed.set()

        with mock.patch.object(client_catalog, "performer_stats_state", side_effect=state), \
                mock.patch.object(client_catalog, "_performer_stats_fingerprint", return_value="fp"), \
                mock.patch.object(client_catalog, "refresh_performer_stats", side_effect=refresh):
            threads = [threading.Thread(target=client_catalog._ensure_performer_stats, args=(None,))
                       for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(calls), 1)

    def test_a_failed_refresh_reports_no_state(self):
        with mock.patch.object(client_catalog, "performer_stats_state", return_value=None), \
                mock.patch.object(client_catalog, "_performer_stats_fingerprint", return_value="fp"), \
                mock.patch.object(client_catalog, "refresh_performer_stats",
                                  side_effect=RuntimeError("database is gone")):
            self.assertIsNone(client_catalog._ensure_performer_stats(None))


class TestDisplayNameSharedByTwoIdentities(PerformerStatsTestCase):
    """A second active catalog row reusing a display name makes the artwork route refuse it.

    ``performer_stats.has_photo`` only records that a file was indexed, so the materialised list
    kept advertising ``/api/v1/artwork/performer/<id>`` for an identity the route answers with 404:
    the client could only ever paint a broken tile.  The list has to use the same attribution rule
    as the route and as the detail endpoint, which already reports no photo here.
    """

    def setUp(self):
        super().setUp()
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('fansdb:anna-shadow', 'fansdb', 'anna-2', 'Anna Alpha', true)"
            )
        self.assertEqual(refresh_performer_stats(self.conn), 2)
        # The production shape: one row carries the shared name, keyed by whichever identity the
        # videos are attributed to, so the second catalog row never reaches the materialised rows
        # and the refresh cannot count it.  ``has_photo`` stays true on top of that.
        shared = self.conn.execute(
            "SELECT canonical_id, video_count, has_photo FROM performer_stats "
            "WHERE lower(canonical_name) = 'anna alpha'"
        ).fetchall()
        self.assertEqual(len(shared), 1, "the shared name is materialised exactly once")
        self.shared_id, self.shared_videos, self.shared_has_photo = shared[0]
        self.assertGreaterEqual(self.shared_videos, 1, "the row is a listed performer, not a blank")
        self.assertTrue(self.shared_has_photo, "the flag only speaks about the indexed file")

    def photo_urls(self) -> dict[str, str | None]:
        return {
            item.name: item.photo_url
            for item in query_catalog_performers(self.conn, limit=50).items
        }

    def test_route_refuses_the_shared_name_and_the_list_stops_offering_it(self):
        for performer_id in ("perf-anna", "fansdb:anna-shadow"):
            self.assertIsNone(
                desktop_artwork._resolve_performer_artwork(self.conn, performer_id, self.media_root),
                "neither identity may serve a photo the name cannot be attributed to",
            )
            self.assertIsNone(
                desktop_artwork._locate_artwork_file(self.conn, "performer", performer_id, "photo")
            )
        detail = client_catalog.query_catalog_performer_detail(self.conn, self.shared_id)
        self.assertIsNotNone(detail)
        self.assertIsNone(detail.photo_url)

        # The inconsistency this fixes: the table says there is a photo (pinned in ``setUp``), the
        # route refuses it, so the list has to withhold the URL instead of sending the client after
        # a guaranteed 404.
        self.assertIsNone(self.photo_urls()["Anna Alpha"])

    def test_a_name_one_identity_holds_keeps_its_artwork_url(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('perf-carla', 'stashdb', 'carla', 'Carla Solo', true)"
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES ('Carla Solo', 'performers/anna.png')"
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) VALUES "
                "('telegram:-100123:9:9', 'telegram', 'Nine', 900, 1, '[\"Carla Solo\"]'::jsonb)"
            )
        refresh_performer_stats(self.conn)

        urls = self.photo_urls()
        self.assertEqual(urls["Carla Solo"], "/api/v1/artwork/performer/perf-carla")
        self.assertIsNone(urls["Anna Alpha"])


class TestSharedNameAttributionCost(PerformerStatsTestCase):
    """The list re-reads the attribution rule once per page, about the names that page shows.

    ``_query_performers_from_stats`` asks ``shared_canonical_conflicts`` so a materialised
    ``has_photo`` cannot advertise artwork the route refuses.  Asked per row that becomes an N+1 on
    the hottest catalog endpoint; asked for the whole table it lets a conflict on one page silence
    artwork that loads fine on the next.
    """

    def setUp(self):
        super().setUp()
        with self.conn:
            # One display name under two active identities, spelled differently: the route refuses
            # the name, so the list has to refuse it whatever casing got materialised.
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('fansdb:anna-shadow', 'fansdb', 'anna-2', 'ANNA ALPHA', true),"
                "('perf-carla', 'stashdb', 'carla', 'Carla Solo', true),"
                "('perf-zoe', 'stashdb', 'zoe', 'Zoe Only', true)"
            )
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES "
                "('Carla Solo', 'performers/anna.png'),"
                "('Zoe Only', 'performers/anna.png')"
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) VALUES "
                "('telegram:-100123:9:9', 'telegram', 'Nine', 900, 1, '[\"Carla Solo\"]'::jsonb),"
                "('telegram:-100123:10:10', 'telegram', 'Ten', 900, 1, '[\"Zoe Only\"]'::jsonb)"
            )
        refresh_performer_stats(self.conn)
        # Both identities of the shared name exist in the catalog; which one owns the single
        # materialised row is the resolver's choice, so the fixture is pinned by name.
        self.assertEqual(
            {str(row[0]).strip().lower() for row in self.conn.execute(
                "SELECT canonical_name FROM performer_stats"
            ).fetchall()},
            {"anna alpha", "bella beta", "carla solo", "zoe only"},
        )

    def measured_page(self, **kwargs):
        """Return ``(page, statements, attribution statements)`` for one list request."""
        with mock.patch.object(self.conn, "execute", wraps=self.conn.execute) as execute:
            page = query_catalog_performers(self.conn, **kwargs)
        statements = [str(call.args[0]) for call in execute.call_args_list if call.args]
        # ``HAVING count`` exists only in the attribution queries of common/performer_photos.py.
        return page, len(statements), [sql for sql in statements if "HAVING count" in sql]

    def asked_names(self, **kwargs):
        """Return ``(page, names the page asked the attribution rule about)``."""
        with mock.patch.object(
            client_catalog.performer_photo_files, "shared_canonical_conflicts",
            wraps=client_catalog.performer_photo_files.shared_canonical_conflicts,
        ) as lookup:
            page = query_catalog_performers(self.conn, **kwargs)
        self.assertEqual(lookup.call_count, 1, "one attribution ask per page")
        return page, [str(name) for name in lookup.call_args.args[2]]

    def test_the_attribution_cost_is_flat_in_the_rows_on_the_page(self):
        self.measured_page(limit=50)  # settle the materialised state outside the measurement
        thin, thin_total, thin_attr = self.measured_page(limit=1)
        wide, wide_total, wide_attr = self.measured_page(limit=50)
        self.assertEqual(len(thin.items), 1)
        self.assertGreater(len(wide.items), 1, "the wide page really carries more rows")
        self.assertEqual(len(thin_attr), len(wide_attr), "a bounded pair of asks, not one per row")
        self.assertEqual(thin_total, wide_total, "a fuller page must not cost more statements")

    def test_only_the_names_on_the_page_are_asked_about(self):
        self.asked_names(limit=50)
        first, first_names = self.asked_names(limit=2, offset=0)
        second, second_names = self.asked_names(limit=2, offset=2)
        self.assertEqual([item.name for item in first.items], first_names)
        self.assertEqual([item.name for item in second.items], second_names)
        self.assertFalse(set(first_names) & set(second_names), "pages must not ask about each other")

    def test_the_shared_name_is_refused_whatever_the_casing(self):
        urls = {item.name.strip().lower(): item.photo_url
                for item in query_catalog_performers(self.conn, limit=50).items}
        self.assertIsNone(urls["anna alpha"], "the catalog spells the duplicate 'ANNA ALPHA'")
        self.assertEqual(urls["carla solo"], "/api/v1/artwork/performer/perf-carla")
        self.assertEqual(urls["zoe only"], "/api/v1/artwork/performer/perf-zoe")
        for performer_id in ("perf-anna", "fansdb:anna-shadow"):
            self.assertIsNone(
                desktop_artwork._resolve_performer_artwork(self.conn, performer_id, self.media_root),
                "neither identity may serve artwork for a name two active rows share",
            )
            detail = client_catalog.query_catalog_performer_detail(self.conn, performer_id)
            self.assertIsNotNone(detail, "the identity itself is still a profile")
            self.assertIsNone(detail.photo_url, "the profile must not offer what the route refuses")

    def test_every_offered_artwork_url_can_actually_load(self):
        """The invariant behind the fix: a URL on the list is a URL the route serves."""
        for kwargs in ({}, {"photo_only": True}):
            with self.subTest(**kwargs):
                offered = [item for item in query_catalog_performers(self.conn, limit=50, **kwargs).items
                           if item.photo_url is not None]
                self.assertTrue(offered, "the fixture has artwork to offer, so the check cannot pass empty")
                for item in offered:
                    self.assertIsNotNone(
                        desktop_artwork._resolve_performer_artwork(self.conn, item.id, self.media_root),
                        f"the list offered artwork for {item.name!r}, which the route then refuses",
                    )


if __name__ == "__main__":
    unittest.main()
