"""Bounded, metadata-only re-verification of the gallery reference pool."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import unittest
from unittest.mock import patch

from pg_helper import PgTestCase
from sync import performer_reference_refresh as refresh
from sync.performer_reference_refresh import (
    MAX_PROFILES_PER_RUN,
    RegisteredReferenceProfile,
    pool_reference_profiles,
    refresh_reference_profiles,
)

ONE = "11111111-1111-1111-1111-111111111111"
TWO = "22222222-2222-2222-2222-222222222222"
THREE = "33333333-3333-3333-3333-333333333333"
FOUR = "44444444-4444-4444-4444-444444444444"
SPLIT = "55555555-5555-5555-5555-555555555555"
SPLIT_OTHER = "66666666-6666-6666-6666-666666666666"

#: created_at/updated_at go through the shared epoch-seconds API in common.db,
#: so the seeded row states its age as an epoch and reads back as one.
SEEDED_EPOCH = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
SEEDED_AT = datetime.fromtimestamp(SEEDED_EPOCH, tz=timezone.utc).isoformat()
SHA = "c" * 64
MODEL = "face-model-1"


def image(name: str) -> str:
    return f"https://stashdb.org/images/{name}.jpg"


def _key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _catalog(conn, person_id: str) -> None:
    conn.execute(
        "INSERT INTO performer_catalog (id, source, source_id, name, active) "
        "VALUES (%s, 'stashdb', %s, %s, TRUE)",
        (f"stashdb:{person_id}", person_id, f"performer-{person_id[:4]}"),
    )


def _register(conn, person_id: str, urls, *, processed=True, active=True,
              source_person_id=None) -> None:
    source_person_id = person_id if source_person_id is None else source_person_id
    for url in urls:
        conn.execute(
            """
            INSERT INTO performer_reference_images (
                performer_id, source, source_person_id, source_image_key, source_url,
                content_sha256, face_count, processed_model_version, processed_at,
                active, last_seen_at, created_at, updated_at
            ) VALUES (%s, 'stashdb', %s, %s, %s, %s, 1, %s, to_timestamp(%s), %s,
                      to_timestamp(%s), CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (f"stashdb:{person_id}", source_person_id, _key(url), url,
             SHA if processed else None, MODEL if processed else None,
             SEEDED_EPOCH if processed else None, active, SEEDED_EPOCH),
        )


def _gallery(conn, person_id: str, *, status="no_vector", single_face_count=4) -> None:
    centroid = os.urandom(4 * 512) if status == "ready" else None
    conn.execute(
        """
        INSERT INTO performer_reference_galleries (
            performer_id, model_version, status, centroid, embedding_dimensions,
            reference_image_count, unique_image_count, single_face_count,
            accepted_reference_count, excluded_reference_count, consensus_threshold,
            minimum_support, minimum_coverage, source_counts, reference_set_updated_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0.5, 0, 0.8,
                  '{}'::jsonb, CURRENT_TIMESTAMP)
        """,
        (f"stashdb:{person_id}", MODEL, status, centroid,
         512 if centroid else None, single_face_count, single_face_count,
         single_face_count, 3 if status == "ready" else 0),
    )


def _registry(conn, performer_id):
    rows = conn.execute(
        """
        SELECT source_url, active, content_sha256, processed_model_version, last_seen_at
        FROM performer_reference_images WHERE performer_id = %s ORDER BY source_url
        """,
        (performer_id,),
    ).fetchall()
    return {url: {"active": active, "sha": sha, "model": model, "seen": seen}
            for url, active, sha, model, seen in rows}


def _profile(person_id, urls) -> RegisteredReferenceProfile:
    return RegisteredReferenceProfile(performer_id=f"stashdb:{person_id}",
                                      source_person_id=person_id,
                                      active_urls=tuple(sorted(urls)))


def _provider(person_id, urls, **extra):
    payload = {"id": person_id, "deleted": False, "updated": SEEDED_AT,
               "images": [{"url": url} for url in urls]}
    payload.update(extra)
    return payload


def _fetcher(responses):
    """A fetch stub plus the ordered list of provider ids it was asked for."""
    asked = []

    def fetch(provider_id):
        asked.append(provider_id)
        outcome = responses[provider_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    fetch.asked = asked
    return fetch


class RecordingConn:
    """Forwards to a real connection while recording the LIMIT it was given."""

    def __init__(self, conn):
        self.conn = conn
        self.limits = []

    def execute(self, query, params=None):
        if "LIMIT %s" in query:
            self.limits.append(params[-1])
        return self.conn.execute(query, params)


class PoolFixture(PgTestCase):
    """Seeding helpers shared by the selection, write and skip suites."""

    def _seed(self, person_id=ONE, urls=(image("one-a"),)):
        _catalog(self.conn, person_id)
        _register(self.conn, person_id, list(urls))
        _gallery(self.conn, person_id)
        return _profile(person_id, list(urls))

    def _gallery_exists(self, performer_id=f"stashdb:{ONE}") -> bool:
        return self.conn.execute(
            "SELECT 1 FROM performer_reference_galleries WHERE performer_id = %s",
            (performer_id,)).fetchone() is not None


class PoolSelectionTests(PoolFixture):
    def _seed_pool(self):
        for person_id in (ONE, TWO, THREE, FOUR, SPLIT):
            _catalog(self.conn, person_id)
        _register(self.conn, ONE, [image("one-a"), image("one-b")])
        _register(self.conn, TWO, [image("two-a")])
        _register(self.conn, THREE, [image("three-a")])
        _register(self.conn, FOUR, [image("four-a")])
        _register(self.conn, SPLIT, [image("split-a")])
        _register(self.conn, SPLIT, [image("split-b")], source_person_id=SPLIT_OTHER)
        _gallery(self.conn, ONE, status="no_vector", single_face_count=4)
        _gallery(self.conn, TWO, status="ready", single_face_count=9)
        _gallery(self.conn, THREE, status="no_vector", single_face_count=2)
        _gallery(self.conn, FOUR, status="incomplete", single_face_count=6)
        _gallery(self.conn, SPLIT, status="no_vector", single_face_count=4)

    def test_only_stalled_single_identity_profiles_are_queued(self):
        self._seed_pool()
        selected = pool_reference_profiles(self.conn)
        self.assertEqual([profile.performer_id for profile in selected], [f"stashdb:{ONE}"])
        self.assertEqual(selected[0].source_person_id, ONE)
        self.assertEqual(selected[0].active_urls, (image("one-a"), image("one-b")))

    def test_requested_statuses_and_floor_widen_the_sample(self):
        self._seed_pool()
        selected = pool_reference_profiles(self.conn, statuses=("no_vector", "incomplete"),
                                           minimum_single_face=1)
        self.assertEqual([profile.performer_id for profile in selected],
                         [f"stashdb:{ONE}", f"stashdb:{THREE}", f"stashdb:{FOUR}"])

    def test_selection_is_bounded_and_deterministic(self):
        self._seed_pool()
        self.assertEqual(pool_reference_profiles(self.conn, limit=0), [])
        everything = pool_reference_profiles(self.conn, minimum_single_face=1, limit=9)
        self.assertEqual([profile.performer_id for profile in everything],
                         [f"stashdb:{ONE}", f"stashdb:{THREE}"])  # ready, thin and split stay out
        clipped = pool_reference_profiles(self.conn, minimum_single_face=1, limit=1)
        self.assertEqual([profile.performer_id for profile in clipped], [f"stashdb:{ONE}"])
        first = pool_reference_profiles(self.conn, minimum_single_face=1, limit=9)
        second = pool_reference_profiles(self.conn, minimum_single_face=1, limit=9)
        self.assertEqual([profile.performer_id for profile in first],
                         [profile.performer_id for profile in second])

    def test_limit_above_the_ceiling_is_clipped(self):
        self._seed_pool()
        recorder = RecordingConn(self.conn)
        pool_reference_profiles(recorder, limit=9_000)
        self.assertEqual(recorder.limits, [MAX_PROFILES_PER_RUN])
        self.assertLessEqual(MAX_PROFILES_PER_RUN, 200)


class RefreshReportingTests(PoolFixture):
    def test_reports_are_aggregate_counts_only(self):
        profile = self._seed()
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, [image("one-a"), image("one-b")]),
            pause_seconds=0)
        blob = json.dumps(summary, sort_keys=True)
        for identifier in (ONE, image("one-a"), image("one-b"), "performer-1111"):
            self.assertNotIn(identifier, blob)
        self.assertEqual(summary["profiles_considered"], 1)
        self.assertEqual(summary["requests"], 1)
        self.assertEqual(summary["changed"], 1)
        self.assertEqual(summary["new_urls"], 1)
        self.assertEqual(summary["removed_urls"], 0)
        self.assertEqual(summary["unchanged"], 0)
        self.assertEqual(summary["images_downloaded"], 0)
        self.assertEqual(summary["applied"], 0)

    def test_dry_run_is_the_default_and_writes_nothing(self):
        profile = self._seed()
        before = _registry(self.conn, f"stashdb:{ONE}")
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, []), pause_seconds=0)
        self.assertEqual(summary["mode"], "dry_run")
        self.assertEqual(summary["applied"], 0)
        self.assertEqual(summary["removed_urls"], 1)
        self.assertEqual(_registry(self.conn, f"stashdb:{ONE}"), before)

    def test_bound_holds_for_an_explicit_profile_list(self):
        profiles = []
        responses = {}
        for index in range(4):
            person_id = f"aaaaaaaa-0000-4000-8000-00000000000{index}"
            profiles.append(self._seed(person_id, [image(f"bulk-{index}")]))
            responses[person_id] = _provider(person_id, [image(f"bulk-{index}-new")])
        fetch = _fetcher(responses)
        summary = refresh_reference_profiles(self.conn, profiles=profiles, fetch=fetch,
                                             limit=2, pause_seconds=0)
        self.assertEqual(len(fetch.asked), 2)
        self.assertEqual(summary["profiles_considered"], 2)
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["new_urls"], 2)


class RefreshWriteTests(PoolFixture):
    def test_unchanged_profile_keeps_markers_gallery_and_embeddings(self):
        profile = self._seed(ONE, [image("one-a"), image("one-b")])
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_reference_embeddings (performer_id, model_version, "
                "content_sha256, embedding, embedding_dimensions, detector_score, "
                "supporting_references) VALUES (%s, %s, %s, %s, 512, 0.9, 2)",
                (f"stashdb:{ONE}", MODEL, SHA, os.urandom(4 * 512)))

        # Same set, reordered, with a host-case and a fragment difference: the
        # normalization in safe_source_image_url makes this an unchanged profile.
        moved = "https://StashDB.org/images/one-b.jpg#v2"
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, [moved, image("one-a")]),
            pause_seconds=0, apply=True)
        self.assertEqual(summary["unchanged"], 1)
        self.assertEqual(summary["changed"], 0)
        self.assertEqual(summary["applied"], 1)

        rows = _registry(self.conn, f"stashdb:{ONE}")
        self.assertEqual(set(rows), {image("one-a"), image("one-b")})
        for row in rows.values():
            self.assertTrue(row["active"])
            self.assertEqual(row["sha"], SHA)  # already-processed photos stay done
            self.assertEqual(row["model"], MODEL)
            self.assertGreater(row["seen"], SEEDED_EPOCH)
        self.assertTrue(self._gallery_exists())
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM performer_reference_embeddings WHERE performer_id = %s",
            (f"stashdb:{ONE}",)).fetchone())

    def test_added_url_keeps_old_markers_and_retires_the_stale_gallery(self):
        profile = self._seed(ONE, [image("one-a")])
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, [image("one-a"), image("one-b")]),
            pause_seconds=0, apply=True)
        self.assertEqual(summary["applied"], 1)
        self.assertEqual(summary["new_urls"], 1)
        rows = _registry(self.conn, f"stashdb:{ONE}")
        self.assertEqual(set(rows), {image("one-a"), image("one-b")})
        self.assertEqual(rows[image("one-a")]["sha"], SHA)
        self.assertEqual(rows[image("one-a")]["model"], MODEL)
        self.assertIsNone(rows[image("one-b")]["sha"])  # only the new photo needs work
        self.assertIsNone(rows[image("one-b")]["model"])
        self.assertFalse(self._gallery_exists())

    def test_vanished_urls_are_reported_and_kept_by_default(self):
        profile = self._seed(ONE, [image("one-a"), image("one-b")])
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, [image("one-a")]),
            pause_seconds=0, apply=True)
        self.assertEqual(summary["removed_urls"], 1)
        self.assertEqual(summary["applied"], 1)
        rows = _registry(self.conn, f"stashdb:{ONE}")
        self.assertEqual(set(rows), {image("one-a"), image("one-b")})
        for row in rows.values():
            self.assertTrue(row["active"])
            self.assertEqual(row["sha"], SHA)
        self.assertTrue(self._gallery_exists())

    def test_removals_need_an_explicit_decision(self):
        profile = self._seed(ONE, [image("one-a"), image("one-b")])
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, [image("one-a")]),
            pause_seconds=0, apply=True, allow_removals=True)
        self.assertEqual(summary["applied"], 1)
        rows = _registry(self.conn, f"stashdb:{ONE}")
        self.assertTrue(rows[image("one-a")]["active"])
        self.assertFalse(rows[image("one-b")]["active"])
        self.assertIsNone(rows[image("one-b")]["sha"])
        self.assertIsNone(rows[image("one-b")]["model"])
        self.assertFalse(self._gallery_exists())

    def test_an_empty_image_list_never_empties_a_profile(self):
        profile = self._seed(ONE, [image("one-a")])
        additive = refresh_reference_profiles(
            self.conn, profiles=[profile], fetch=lambda _pid: _provider(ONE, []),
            pause_seconds=0, apply=True)
        self.assertEqual(additive["applied"], 1)
        self.assertNotIn("empty_response", additive["skipped"])
        self.assertTrue(_registry(self.conn, f"stashdb:{ONE}")[image("one-a")]["active"])

        destructive = refresh_reference_profiles(
            self.conn, profiles=[profile], fetch=lambda _pid: _provider(ONE, []),
            pause_seconds=0, apply=True, allow_removals=True)
        self.assertEqual(destructive["applied"], 0)
        self.assertEqual(destructive["skipped"], {"empty_response": 1})
        rows = _registry(self.conn, f"stashdb:{ONE}")
        self.assertTrue(rows[image("one-a")]["active"])
        self.assertEqual(rows[image("one-a")]["sha"], SHA)
        self.assertTrue(self._gallery_exists())

    def test_malformed_provider_urls_are_dropped_instead_of_registered(self):
        profile = self._seed(ONE, [image("one-a")])
        summary = refresh_reference_profiles(
            self.conn, profiles=[profile],
            fetch=lambda _pid: _provider(ONE, [
                image("one-a"), "https://evil.example/x.jpg", "http://stashdb.org/plain.jpg",
                "https://stashdb.org.evil.example/tricky.jpg", "https://stashdb.org/a\nb.jpg",
                "   "]),
            pause_seconds=0, apply=True)
        self.assertEqual(summary["unchanged"], 1)
        self.assertEqual(summary["new_urls"], 0)
        self.assertEqual(set(_registry(self.conn, f"stashdb:{ONE}")), {image("one-a")})


class RefreshSkipTests(PoolFixture):
    def test_unparsable_provider_id_is_skipped_without_a_request(self):
        profile = RegisteredReferenceProfile(performer_id="stashdb:local-only",
                                            source_person_id="not a uuid",
                                            active_urls=(image("one-a"),))
        fetch = _fetcher({})
        summary = refresh_reference_profiles(self.conn, profiles=[profile], fetch=fetch,
                                             pause_seconds=0, apply=True)
        self.assertEqual(summary["skipped"], {"invalid_provider_id": 1})
        self.assertEqual(summary["requests"], 0)
        self.assertEqual(summary["applied"], 0)
        self.assertEqual(fetch.asked, [])

    def test_each_untrustworthy_response_is_skipped_without_writing(self):
        cases = {
            "not_found": lambda person: (lambda _pid: None),
            "identity_mismatch": lambda person: (lambda _pid: _provider(ONE, [image("other")])),
            "provider_deleted": lambda person: (lambda _pid: _provider(person, [], deleted=True)),
            "incomplete_response": lambda person: (lambda _pid: {"id": person, "deleted": False}),
        }
        seeded = (ONE, TWO, THREE, FOUR)
        for index, (reason, build) in enumerate(cases.items()):
            with self.subTest(reason=reason):
                person = seeded[index]
                profile = self._seed(person, [image("one-a")])
                fetch = build(person)
                summary = refresh_reference_profiles(self.conn, profiles=[profile],
                                                     fetch=fetch, pause_seconds=0,
                                                     apply=True)
                self.assertEqual(summary["skipped"], {reason: 1})
                self.assertEqual(summary["applied"], 0)
                self.assertEqual(summary["changed"], 0)
                self.assertEqual(summary["unchanged"], 0)
                self.assertEqual(summary["new_urls"], 0)
                self.assertEqual(summary["removed_urls"], 0)
                rows = _registry(self.conn, profile.performer_id)
                self.assertEqual(set(rows), {image("one-a")})
                self.assertTrue(rows[image("one-a")]["active"])
                self.assertEqual(rows[image("one-a")]["sha"], SHA)
                self.assertIsNotNone(self.conn.execute(
                    "SELECT 1 FROM performer_reference_galleries WHERE performer_id = %s",
                    (profile.performer_id,)).fetchone())

    def test_one_unreachable_profile_does_not_end_the_run(self):
        first = self._seed(ONE, [image("one-a")])
        second = self._seed(TWO, [image("two-a")])
        fetch = _fetcher({ONE: RuntimeError("connection reset"),
                          TWO: _provider(TWO, [image("two-a")])})
        summary = refresh_reference_profiles(self.conn, profiles=[first, second],
                                             fetch=fetch, pause_seconds=0, apply=True)
        self.assertEqual(summary["skipped"], {"request_failed": 1})
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["unchanged"], 1)
        self.assertEqual(summary["applied"], 1)
        self.assertEqual(len(fetch.asked), 2)
        self.assertTrue(_registry(self.conn, f"stashdb:{ONE}")[image("one-a")]["active"])


class ProviderReadTests(PoolFixture):
    def test_read_targets_one_profile_and_never_pages_the_catalogue(self):
        captured = {}

        def post(payload, token):
            captured["payload"] = payload
            captured["token"] = token
            return {"data": {"findPerformer": _provider(ONE, [image("one-a")])}}

        with patch.dict(os.environ, {"STASHDB_API_KEY": "test-key"}), \
                patch("sync.performer_catalog_sync._post", side_effect=post):
            performer = refresh._post_reference_profile(ONE)
        query = captured["payload"]["query"]
        self.assertIn("findPerformer(id: $id)", query)
        self.assertIn("images", query)
        self.assertNotIn("queryPerformers", query)
        self.assertEqual(captured["payload"]["variables"], {"id": ONE})
        self.assertEqual(captured["token"], "test-key")
        self.assertEqual(performer["id"], ONE)

    def test_missing_credentials_are_an_error_not_an_empty_read(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("sync.performer_catalog_sync._post") as post:
            with self.assertRaises(RuntimeError):
                refresh._post_reference_profile(ONE)
        post.assert_not_called()

    def test_provider_errors_are_raised_so_the_caller_records_a_skip(self):
        responses = (
            {"errors": [{"message": "rate limited"}]},
            {"data": None},
            "not-a-dict",
        )
        for result in responses:
            with self.subTest(result=str(result)[:20]):
                with patch.dict(os.environ, {"STASHDB_API_KEY": "test-key"}), \
                        patch("sync.performer_catalog_sync._post", return_value=result):
                    if isinstance(result, dict) and result.get("errors"):
                        with self.assertRaises(RuntimeError):
                            refresh._post_reference_profile(ONE)
                    elif isinstance(result, dict):
                        self.assertIsNone(refresh._post_reference_profile(ONE))
                    else:
                        with self.assertRaises(RuntimeError):
                            refresh._post_reference_profile(ONE)


class ToolGuardTests(PoolFixture):
    def test_removals_are_refused_without_apply(self):
        from tools.refresh_performer_reference_pool import main
        with patch.dict(os.environ, {"DATABASE_URL": self.db_url}):
            with patch("builtins.print") as echoed:
                self.assertEqual(main(["--allow-removals", "--limit", "5"]), 2)
        payload = json.loads(echoed.call_args[0][0])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_type"], "removals_require_apply")

    def test_tool_reports_scope_and_writes_nothing_without_apply(self):
        from tools.refresh_performer_reference_pool import main
        profile = self._seed(ONE, [image("one-a")])
        with self.conn:
            self.conn.execute("SELECT 1")  # commit the fixture for a second connection
        self.assertEqual(profile.performer_id, f"stashdb:{ONE}")
        def stub(person_id):
            return _provider(person_id, [image("one-a"), image("one-b")])
        with patch.object(refresh, "_post_reference_profile", stub), \
                patch.dict(os.environ, {"DATABASE_URL": self.db_url}), \
                patch("builtins.print") as echoed:
            self.assertEqual(main(["--limit", "5", "--pause-seconds", "0"]), 0)
        line = echoed.call_args[0][0]
        payload = json.loads(line)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "dry_run")
        self.assertEqual(payload["pool_selected"], 1)
        self.assertEqual(payload["requests"], 1)
        self.assertEqual(payload["new_urls"], 1)
        self.assertEqual(payload["applied"], 0)
        self.assertEqual(payload["images_downloaded"], 0)
        self.assertIn("no image bytes", payload["scope"])
        self.assertNotIn(ONE, line)
        self.assertEqual(set(_registry(self.conn, f"stashdb:{ONE}")), {image("one-a")})


if __name__ == "__main__":
    unittest.main()
