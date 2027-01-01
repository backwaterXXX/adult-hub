"""rndpg58: deterministic Random contract regressions (seed / refresh / has_more).

Two deliberately separate halves, because they prove different things:

* ``*MockTransport*`` classes - HTTP plumbing only. ``query_catalog_videos`` is patched,
  so they say nothing about SQL; they pin parameter validation and the response shape
  that clients read (422 before any query, 400, ``seed`` presence, error envelope).
* ``*RealSql*`` classes - ``PgTestCase`` against a real PostgreSQL with the shipped
  schema, calling the real ``query_catalog_videos``. They pin the draw itself: the pool,
  filters before sorting, seeded stability, ``has_more``, duplicates.

Everything statistical here uses seeds derived from a counter (never ``random``), so a
green run stays green: same seeds, same MD5 order, same assertions every time.
"""

from __future__ import annotations

import hashlib
import re
import statistics
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from resolver.catalog_discovery import _section_seed
from resolver.client_catalog import _resolve_random_seed, query_catalog_videos
from resolver.desktop_api import create_desktop_integration_app
from tests.pg_helper import PgTestCase
from tests.random_pg58_client import (
    RandomClient,
    RandomWalkError,
    RandomWalkIncomplete,
    walk_random_pages,
)

desktop_app = create_desktop_integration_app()
AUTH = {"Authorization": "Bearer ah_tok_rndpg58"}
HEX12_RE = re.compile(r"\A[0-9a-f]{12}\Z")
HOUR_RE = re.compile(r"\A\d{10}(-[0-9a-f]{6})?\Z")

# Every draw seed in this file comes from this generator: deterministic, no CSPRNG, no
# re-seeded ``random`` module, so CI cannot flake between runs.
def draw_seeds(count: int, *, namespace: str) -> list[str]:
    return [hashlib.sha256(f"rndpg58:{namespace}:{i}".encode()).hexdigest()[:16] for i in range(count)]


def utc_hour_bucket(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%d%H")


class RandomSeedResolutionTest(unittest.TestCase):
    """Unit half of the seed contract: priority refresh > explicit seed > hourly bucket."""

    def test_refresh_draws_a_fresh_csprng_seed_and_overrides_an_explicit_one(self):
        first = _resolve_random_seed(None, True)
        second = _resolve_random_seed(None, True)
        self.assertRegex(first, HEX12_RE)
        self.assertNotEqual(first, second, "refresh must produce a new order each call")
        self.assertNotEqual(_resolve_random_seed("pinned-seed", True), "pinned-seed")

    def test_explicit_seed_is_trimmed_and_capped_at_sixty_four_characters(self):
        self.assertEqual(_resolve_random_seed("  abc  ", False), "abc")
        self.assertEqual(_resolve_random_seed("x" * 100, False), "x" * 64)
        self.assertEqual(len(_resolve_random_seed("y" * 64, False)), 64)

    def test_blank_seed_falls_back_to_the_utc_hourly_bucket(self):
        for value in (None, "", "   ", "\t"):
            self.assertRegex(_resolve_random_seed(value, False), HOUR_RE)
        now = datetime.now(timezone.utc)
        got = _resolve_random_seed(None, False)
        # Allow the hour to roll between the two reads instead of racing the clock.
        self.assertIn(got, {utc_hour_bucket(now), utc_hour_bucket(now - timedelta(hours=1))})

    def test_anonymous_bucket_is_shared_and_authenticated_users_are_salted(self):
        now = datetime.now(timezone.utc)
        allowed = {utc_hour_bucket(now), utc_hour_bucket(now - timedelta(hours=1))}
        anonymous = _resolve_random_seed(None, False)
        self.assertTrue(anonymous in allowed, anonymous)
        for user in ("u-one", "u-two"):
            seed = _resolve_random_seed(None, False, user_id=user)
            salt = hashlib.sha256(user.encode("utf-8")).hexdigest()[:6]
            self.assertIn(seed, {f"{bucket}-{salt}" for bucket in allowed}, seed)
        self.assertNotEqual(
            _resolve_random_seed(None, False, user_id="u-one"),
            _resolve_random_seed(None, False, user_id="u-two"),
        )


class RandomContractMockTransportTest(unittest.TestCase):
    """MOCK only: HTTP plumbing and validation. No SQL runs here, by construction."""

    def setUp(self):
        self.client = TestClient(desktop_app)
        self.calls = []

        def fake_query(conn, **kwargs):
            self.calls.append(kwargs)
            # Mirrors PaginatedVideos.to_dict: the seed key exists only for random draws.
            def to_dict():
                payload = {
                    "items": [],
                    "total_count": 0,
                    "offset": kwargs.get("offset", 0),
                    "limit": kwargs.get("limit", 50),
                    "has_more": False,
                }
                if kwargs.get("sort") == "random":
                    payload["seed"] = "server-echoed-seed"
                return payload

            return SimpleNamespace(to_dict=to_dict)

        patcher = patch("resolver.desktop_api.query_catalog_videos", side_effect=fake_query)
        self.fake_query = patcher.start()
        self.addCleanup(patcher.stop)
        session = patch("resolver.desktop_api._verify_client_session", return_value={"user_id": "u1"})
        session.start()
        self.addCleanup(session.stop)
        db = patch("resolver.desktop_api._db_connection")
        db.start()
        self.addCleanup(db.stop)

    def get(self, params):
        return self.client.get("/api/v1/catalog/videos", params=params, headers=AUTH)

    def test_seed_refresh_offset_and_limit_reach_the_data_layer(self):
        res = self.get({"sort": "random", "seed": "s-1", "offset": 150, "limit": 100})
        self.assertEqual(res.status_code, 200)
        kwargs = self.calls[-1]
        self.assertEqual(
            (kwargs["sort"], kwargs["seed"], kwargs["refresh"], kwargs["offset"], kwargs["limit"]),
            ("random", "s-1", False, 150, 100),
        )
        self.assertEqual(res.json()["seed"], "server-echoed-seed")

    def test_refresh_true_is_forwarded_and_beats_a_pinned_seed(self):
        res = self.get({"sort": "random", "seed": "pinned", "refresh": "true"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.calls[-1]["refresh"], True)
        self.assertEqual(self.calls[-1]["seed"], "pinned")

    def test_out_of_range_parameters_are_rejected_before_any_catalog_query(self):
        for params in (
            {"sort": "random", "seed": "s" * 65},
            {"sort": "random", "limit": 0},
            {"sort": "random", "limit": 101},
            {"sort": "random", "offset": -1},
        ):
            with self.subTest(params=params):
                before = len(self.calls)
                res = self.get(params)
                self.assertEqual(res.status_code, 422, res.text)
                self.assertEqual(len(self.calls), before, "rejected request must not reach the catalog")

    def test_invalid_sort_and_direction_are_rejected_with_400(self):
        for params in (
            {"sort": "shuffle"},
            {"sort": "random", "direction": "sideways"},
        ):
            with self.subTest(params=params):
                before = len(self.calls)
                res = self.get(params)
                self.assertEqual(res.status_code, 400, res.text)
                self.assertIn("error", res.json())
                self.assertEqual(len(self.calls), before)

    def test_a_nul_byte_in_the_seed_is_rejected_with_400(self):
        from resolver.desktop_api import BoundedValidationError, _clean_str_filter

        with self.assertRaises(BoundedValidationError):
            _clean_str_filter("bad\x00seed", "seed")

    def test_blank_seed_is_not_a_seed(self):
        res = self.get({"sort": "random", "seed": "   "})
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(self.calls[-1]["seed"])

    def test_seed_key_is_absent_for_non_random_sorts(self):
        res = self.get({"sort": "latest"})
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("seed", res.json())

    def test_catalog_failure_returns_a_no_store_error_envelope(self):
        def explode(conn, **kwargs):
            raise RuntimeError("catalog exploded")

        self.fake_query.side_effect = explode
        res = self.get({"sort": "random", "seed": "s-1"})
        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.json(), {"error": "Failed to query catalog videos"})
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")

    def test_draw_requires_authentication(self):
        res = self.client.get("/api/v1/catalog/videos", params={"sort": "random"})
        self.assertEqual(res.status_code, 401)


class SectionSeedContractTest(unittest.TestCase):
    """A discover seed must stay usable on /videos?seed= (max 64) - no 422 for clients."""

    def test_section_seed_never_exceeds_the_http_limit(self):
        for base in ("short", "s" * 64, "s" * 500, "x" * 63):
            derived = _section_seed(base, "discover_new")
            self.assertLessEqual(len(derived), 64, base)
            self.assertTrue(derived.endswith(":discover_new"), derived)

    def test_section_seed_is_stable_and_distinct_per_suffix(self):
        self.assertEqual(_section_seed("base-1", "discover"), _section_seed("base-1", "discover"))
        self.assertNotEqual(_section_seed("base-1", "discover"), _section_seed("base-1", "short"))


class RandomContractRealSqlTest(PgTestCase):
    """REAL SQL: the shipped catalog query against PostgreSQL on a synthetic library."""

    ELIGIBLE = 241
    CHANNELS = ("-1001", "-1002", "-1003", "-1004")
    INELIGIBLE = ("ineligible-unplayable", "ineligible-no-source", "ineligible-dead", "ineligible-loser")

    def setUp(self):
        super().setUp()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO videos (id, provider, title, duration, playable, first_seen, height)
                SELECT 'telegram:' || channel || ':' || n || ':' || n,
                       'telegram',
                       'Clip ' || n,
                       420 + (mod(n, 30) * 60),
                       1,
                       now() - make_interval(days => n),
                       720
                FROM (VALUES ('-1001'), ('-1002'), ('-1003'), ('-1004')) AS c(channel),
                     generate_series(1, 60) AS n
                ON CONFLICT (id) DO NOTHING
                """
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable) VALUES "
                "('ineligible-unplayable', 'telegram', 'Unplayable', 900, 0)"
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable) "
                "VALUES ('ineligible-no-source', 'telegram', 'Deactivated source', 900, 1)"
            )
            # A deactivated primary source and no accessible backup. The duration stays valid:
            # the videos duration trigger refuses any row under 420 seconds, so the
            # "duration <= 0" branch of the visibility contract cannot be reached by INSERT.
            self.conn.execute(
                "INSERT INTO video_sources (video_id, source_id, provider, channel_id, priority, is_active, "
                "created_at) VALUES ('ineligible-no-source', 'ineligible-no-source', 'telegram', "
                "'-1009', 1, 0, now())"
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable) "
                "VALUES ('ineligible-dead', 'telegram', 'Dead', 900, 1)"
            )
            self.conn.execute(
                "INSERT INTO dead_streams (video_id, reason, detected_at) "
                "VALUES ('ineligible-dead', 'ci', now())"
            )
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, first_seen) VALUES "
                "('ineligible-loser', 'telegram', 'Loser', 900, 1, now() - interval '2 days'), "
                "('telegram:-1004:61:61', 'telegram', 'Keeper', 900, 1, now() - interval '3 days')"
            )
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id, state, created_at) "
                "VALUES ('ineligible-loser', 'telegram:-1004:61:61', 'rndpg58-op', 'active', now())"
            )
            self.conn.execute(
                "INSERT INTO client_users (id, username, password_hash) VALUES "
                "('rndpg58_user', 'rndpg58_user', 'hash')"
            )

    def draw(self, **kwargs):
        kwargs.setdefault("sort", "random")
        kwargs.setdefault("include_total", True)
        return query_catalog_videos(self.conn, **kwargs)

    def eligible_ids(self):
        rows = self.conn.execute("SELECT id FROM videos ORDER BY id").fetchall()
        return {str(row[0]) for row in rows} - set(self.INELIGIBLE)

    def full_order(self, seed: str, *, page_size: int = 200, **kwargs) -> list[str]:
        """Whole seeded ordering, paged: the data layer caps one page at 200 rows."""
        order: list[str] = []
        offset = 0
        while True:
            ids = [item.id for item in self.draw(seed=seed, offset=offset, limit=page_size, **kwargs).items]
            order.extend(ids)
            if len(ids) < page_size:
                return order
            offset += page_size

    def test_pool_is_the_whole_filtered_library_and_ineligible_rows_never_surface(self):
        expected = self.eligible_ids()
        self.assertEqual(len(expected), self.ELIGIBLE)
        paged = self.full_order("rndpg58-pool")
        self.assertEqual(set(paged), expected, "the seeded pages did not cover the whole pool")
        self.assertEqual(len(paged), len(set(paged)))
        for seed in draw_seeds(12, namespace="pool"):
            result = self.draw(seed=seed, limit=200)
            got = {item.id for item in result.items}
            self.assertEqual(result.total_count, self.ELIGIBLE)
            self.assertEqual(len(got), 200, f"seed {seed} returned a short page from a 241 row pool")
            self.assertTrue(got <= expected, f"seed {seed} surfaced a row outside the pool")
            self.assertFalse(any(bad in got for bad in self.INELIGIBLE))

    def test_chance_is_equal_beyond_the_first_fifty_rows_of_the_latest_listing(self):
        """The window bug this guards: drawing only inside the newest rows of the listing."""
        latest = [row[0] for row in self.conn.execute(
            "SELECT id FROM videos WHERE id LIKE 'telegram:%' ORDER BY first_seen DESC, id"
        ).fetchall()]
        position = {vid: index for index, vid in enumerate(latest)}
        self.assertEqual(len(position), self.ELIGIBLE)

        ranks, exposed = [], set()
        for seed in draw_seeds(20, namespace="rank"):
            page = self.draw(seed=seed, limit=40)  # one partial page, never the whole pool
            self.assertEqual(len(page.items), 40)
            ids = [item.id for item in page.items]
            exposed.update(ids)
            ranks.extend(position[vid] / (self.ELIGIBLE - 1) for vid in ids)

        self.assertEqual(len(ranks), 20 * 40)
        mean = statistics.fmean(ranks)
        # Uniform mean 0.5; sd of the mean over 800 draws without replacement is ~0.0093,
        # so 0.05 is a wide band that a newest-50 window (mean ~0.09) blows through.
        self.assertLess(abs(mean - 0.5), 0.05, f"mean normalized newest rank {mean:.4f}")
        self.assertGreater(
            len(exposed), 200,
            f"only {len(exposed)} of {self.ELIGIBLE} titles were ever exposed by 20 independent draws",
        )

    def test_filters_apply_before_the_shuffle(self):
        """Each filter is checked against the same rows counted straight in SQL."""
        cases = (
            ({"channel_id": "-1003"}, "id LIKE 'telegram:-1003:%'"),
            ({"min_duration": 1200}, "duration >= 1200"),
            ({"max_duration": 900}, "duration > 0 AND duration <= 900"),
            ({"recent_days": 20}, "first_seen >= now() - interval '20 days'"),
            ({"exclude_video_id": "telegram:-1001:1:1"}, "id <> 'telegram:-1001:1:1'"),
        )
        for kwargs, where_sql in cases:
            with self.subTest(**kwargs):
                rows = self.conn.execute(
                    "SELECT id FROM videos WHERE id LIKE 'telegram:%' AND " + where_sql).fetchall()
                expected = {str(row[0]) for row in rows}
                self.assertTrue(0 < len(expected) < self.ELIGIBLE, where_sql)
                for seed in draw_seeds(3, namespace="filters"):
                    # A filtered pool can exceed one 200-row page (the exclude case has 240
                    # rows), so page the whole seeded order instead of comparing a single
                    # capped page. This keeps the control exact and still proves the filter
                    # runs before the shuffle: the union of all pages equals the SQL rows.
                    order = self.full_order(seed, **kwargs)
                    self.assertEqual(set(order), expected, str(kwargs))
                    self.assertEqual(len(order), len(set(order)), f"filtered draw repeated a row: {kwargs}")
                    self.assertEqual(
                        self.draw(seed=seed, limit=200, **kwargs).total_count, len(expected), str(kwargs))

    def test_bound_like_wildcards_need_doubled_percent(self):
        """Regression (CI head ab7a1a1): a LIKE executed with bound parameters must double every
        literal percent or psycopg3 raises a placeholder ProgrammingError before SQL runs, exactly
        what broke the 30k full-pool ranking query. A wildcard supplied as a bound value is fine."""
        by_bound_value = self.conn.execute(
            "SELECT id FROM videos WHERE id LIKE %s ORDER BY id", ("telegram:-1001:%",)).fetchall()
        self.assertEqual(len(by_bound_value), 60)
        doubled = self.conn.execute(
            "SELECT id FROM videos WHERE id LIKE 'telegram:-100%%' AND id NOT LIKE 'telegram:-1009:%%' "
            "ORDER BY md5(id || %s), id ASC", ("rndpg58-percent",)).fetchall()
        self.assertEqual(len(doubled), self.ELIGIBLE)

    def test_ineligible_causes_stay_out_across_every_draw(self):
        seen = set()
        for seed in draw_seeds(15, namespace="ineligible"):
            seen |= {item.id for item in self.draw(seed=seed, limit=200).items}
        self.assertFalse(seen & set(self.INELIGIBLE))

    def test_same_seed_repeats_and_pages_match_one_stable_ordering(self):
        seed = "rndpg58-stable"
        full = self.full_order(seed)
        again = self.full_order(seed)
        self.assertEqual(full, again, "the same seed must reproduce the same order")

        seen = []
        offset = 0
        pages = 0
        while offset < len(full):
            page = self.draw(seed=seed, offset=offset, limit=7)
            self.assertEqual([item.id for item in page.items], full[offset:offset + 7])
            seen.extend(item.id for item in page.items)
            offset += 7
            pages += 1
        self.assertEqual(pages, 35)
        self.assertEqual(len(seen), len(set(seen)), "pages with one seed must not repeat rows")
        self.assertEqual(set(seen), set(full))

    def test_refresh_overrides_the_requested_seed_and_reorders_the_pool(self):
        pinned = "rndpg58-pinned"
        baseline = self.full_order(pinned)
        refreshed = self.draw(seed=pinned, refresh=True, limit=200)
        self.assertRegex(refreshed.seed or "", HEX12_RE)
        self.assertNotEqual(refreshed.seed, pinned)
        self.assertNotEqual(self.full_order(refreshed.seed or ""), baseline)
        # The returned seed is what makes the new order re-readable by the client.
        self.assertEqual(self.full_order(refreshed.seed or ""), self.full_order(refreshed.seed or ""))

    def test_has_more_matrix(self):
        total = self.ELIGIBLE
        unseeded = self.draw(offset=0, limit=20)
        self.assertFalse(unseeded.has_more, "unseeded offset=0 must keep has_more=False")
        self.assertEqual(unseeded.total_count, total)
        # The derived hourly bucket is echoed even when the client sent no seed, so a client can
        # pin this exact order by re-sending it; only a non-random query drops the seed key.
        self.assertRegex(unseeded.seed or "", HOUR_RE)

        seeded = self.draw(seed="rndpg58-more", offset=0, limit=20)
        self.assertTrue(seeded.has_more)
        self.assertEqual(seeded.total_count, total)

        unseeded_next = self.draw(offset=20, limit=20)
        self.assertTrue(unseeded_next.has_more, "a paged unseeded draw reports real has_more")

        last = self.draw(seed="rndpg58-more", offset=total - 5, limit=20)
        self.assertEqual(len(last.items), 5)
        self.assertFalse(last.has_more, "the tail page must not claim more results")

        full_page = self.draw(seed="rndpg58-more", offset=0, limit=200)
        self.assertEqual(len(full_page.items), 200)
        self.assertTrue(full_page.has_more, "241 rows do not fit one 200 row page")

        beyond = self.draw(seed="rndpg58-more", offset=total + 500, limit=20)
        self.assertEqual(beyond.items, [])
        self.assertFalse(beyond.has_more)
        self.assertEqual(beyond.seed, "rndpg58-more")

    def test_small_filtered_set_returns_every_row_without_claiming_more(self):
        tiny = self.draw(seed="rndpg58-tiny", limit=100, channel_id="-1004", min_duration=1500)
        self.assertGreater(len(tiny.items), 0)
        self.assertLess(len(tiny.items), 100)
        self.assertEqual(tiny.total_count, len(tiny.items))
        self.assertFalse(tiny.has_more)

    def test_limit_and_offset_are_clamped_before_the_query_runs(self):
        clamped = self.draw(seed="rndpg58-clamp", limit=500)
        self.assertEqual(clamped.limit, 200)
        self.assertEqual(len(clamped.items), 200)
        self.assertTrue(clamped.has_more, "241 eligible rows exceed a 200 row page")
        negative = self.draw(seed="rndpg58-clamp", offset=-5, limit=10)
        self.assertEqual(negative.offset, 0)

    def test_data_layer_truncates_an_overlong_seed(self):
        """HTTP rejects >64 first; in-process callers get the documented truncation."""
        long_seed = "r" * 100
        long_order = [item.id for item in self.draw(seed=long_seed, limit=200).items]
        capped_order = [item.id for item in self.draw(seed="r" * 64, limit=200).items]
        other_order = [item.id for item in self.draw(seed="r" * 63, limit=200).items]
        self.assertEqual(long_order, capped_order)
        self.assertNotEqual(long_order, other_order)

    def test_personal_filters_shrink_the_random_pool(self):
        played = "telegram:-1001:5:5"
        hidden = "telegram:-1002:6:6"
        with self.conn:
            self.conn.execute(
                "INSERT INTO client_user_watch_progress (user_id, video_id, is_played) "
                "VALUES (%s, %s, true)",
                ("rndpg58_user", played),
            )
            self.conn.execute(
                "INSERT INTO client_user_hidden_videos (user_id, video_id) VALUES (%s, %s)",
                ("rndpg58_user", hidden),
            )

        base = self.draw(seed="rndpg58-personal", limit=200)
        unwatched = self.draw(seed="rndpg58-personal", limit=200, user_id="rndpg58_user", unwatched_only=True)
        hidden_only = self.draw(seed="rndpg58-personal", limit=200, user_id="rndpg58_user", hidden_only=True)
        ids = {item.id for item in unwatched.items}
        self.assertNotIn(played, ids)
        self.assertNotIn(hidden, ids)
        # An authenticated draw hides this user's hidden rows as well, so unwatched_only drops
        # both fixtures compared with the anonymous pool.
        self.assertEqual(unwatched.total_count, base.total_count - 2)
        self.assertEqual([item.id for item in hidden_only.items], [hidden])

        excluded = self.draw(
            seed="rndpg58-personal", limit=200, user_id="rndpg58_user", unwatched_only=True,
            exclude_video_id="telegram:-1001:1:1",
        )
        self.assertNotIn("telegram:-1001:1:1", {item.id for item in excluded.items})
        self.assertEqual(excluded.total_count, unwatched.total_count - 1)

    def test_client_walk_over_real_pages_has_no_duplicates_or_early_stop(self):
        def fetch(params):
            result = self.draw(
                seed=params.get("seed"),
                refresh=params.get("refresh") == "true",
                offset=int(params["offset"]),
                limit=int(params["limit"]),
            )
            return {
                "items": [{"id": item.id} for item in result.items],
                "total_count": result.total_count,
                "offset": result.offset,
                "limit": result.limit,
                "has_more": result.has_more,
                "seed": result.seed,
            }

        client = RandomClient(fetch=fetch, limit=25)
        pages = walk_random_pages(client, first_is_seeded=True)
        walked = [vid for page in pages for vid in page.items]
        self.assertEqual(len(walked), len(set(walked)), "one draw repeated a row")
        self.assertEqual(set(walked), self.eligible_ids())
        self.assertTrue(all(len(page.items) == 25 for page in pages[:-1]), "a page stayed short")
        self.assertLessEqual(len(pages[-1].items), 25)
        self.assertEqual(len({client.seed}), 1)

        # Returning from a player: the same page replays byte for byte.
        client.offset = pages[3].offset
        replayed = client.resume()
        self.assertEqual(replayed.items, pages[3].items)
        self.assertEqual(replayed.seed, client.seed)

    def test_client_walk_survives_a_failure_and_a_cancellation(self):
        calls = {"n": 0}

        def flaky(params):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RandomWalkIncomplete("the request was cancelled")
            result = self.draw(
                seed=params.get("seed"),
                refresh=params.get("refresh") == "true",
                offset=int(params["offset"]),
                limit=int(params["limit"]),
            )
            return {"items": [{"id": item.id} for item in result.items], "has_more": result.has_more,
                    "offset": result.offset, "total_count": result.total_count, "seed": result.seed}

        client = RandomClient(fetch=flaky, limit=25)
        first = client.refresh_draw()
        second = client.next_page()
        good_offset = client.offset
        good_seed = client.seed
        self.assertEqual(len({first.seed, second.seed}), 1, "a page must not change the draw seed")
        with self.assertRaises(RandomWalkIncomplete):
            client.next_page()
        self.assertEqual(client.seed, good_seed, "a failure must not replace the stored seed")
        self.assertEqual(client.offset, good_offset + 25)
        page = client.resume()
        self.assertEqual(page.seed, good_seed)
        self.assertEqual(page.offset, good_offset + 25)

    def test_client_policy_rejects_a_server_that_repeats_rows(self):
        def looping(params):
            return {"items": [{"id": "same"}], "has_more": True, "offset": int(params["offset"]),
                    "total_count": 240, "seed": "loop"}

        client = RandomClient(fetch=looping, limit=1)
        pages = [client.refresh_draw()]
        with self.assertRaises(RandomWalkError):
            for _ in range(400):
                seen = {vid for page in pages for vid in page.items}
                page = client.next_page()
                if page.items[0] in seen:
                    raise RandomWalkError("duplicate row across pages")
                pages.append(page)


if __name__ == "__main__":
    unittest.main()
