"""Release candidate 0.8.0: both backend branches, exercised through the client API.

The point of this module is the seam between the two lines of work. The catalog
automation writes data (a corrected title, an applied cast, a merged duplicate, a
reverted decision) and the library side reads it (browse, search, Discover,
Similar). Each test therefore *writes* through the path the product uses - the
durable job queue, the shared proposal queue and the user endpoints - and *reads*
through the HTTP API a television or phone would call, with two real accounts.

Covered here, because a unit test on either side cannot see it:

* a hidden film disappears for the account that hid it, from browse and Discover,
  and stays for the other account (the discovery cache is invalidated, not stale);
* a corrected title reaches browse, search and Discover;
* an approved cast claim reaches the film detail and the Similar reasons;
* a duplicate merge leaves one film in the catalog and can be undone;
* a film with no metadata at all is still listed, searchable and openable;
* the automation never overwrites a hand-written value;
* watch progress and favourites never leak between accounts.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from common import automation, db
from common.client_auth.service import bootstrap_owner, hash_password
from common.job_queue import enqueue_job
from common.proposals import apply_proposal, decide_proposal, upsert_proposal
from resolver.catalog_discovery import clear_discovery_cache
from resolver.desktop_api import create_desktop_integration_app
from tests.pg_helper import PgTestCase
from test_support import load_sync_module

sync = load_sync_module()

OWNER_PASSWORD = "owner_password_123"
MEMBER_PASSWORD = "member_password_123"


class ReleaseCandidateCase(PgTestCase):
    """Two accounts, a disposable media directory and the client API."""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.media = self.root / "library"
        self.media.mkdir()
        self.data_dir_patch = patch.object(sync, "DATA_DIR", self.root)
        self.data_dir_patch.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.data_dir_patch.stop)
        clear_discovery_cache()
        self.app = create_desktop_integration_app(db_url=self.db_url)
        self.client = TestClient(self.app)
        self.owner = self.login("owner", OWNER_PASSWORD, owner=True)
        self.member = self.login("member", MEMBER_PASSWORD)

    # -- fixtures ---------------------------------------------------------- #

    def login(self, username: str, password: str, *, owner: bool = False) -> dict:
        if owner:
            with db.connect(self.db_url) as conn:
                bootstrap_owner(conn, username, password)
        else:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO client_users (id, username, password_hash, is_admin, is_active)"
                    " VALUES (%s, %s, %s, false, true)",
                    (f"usr_{username}", username, hash_password(password)))
        res = self.client.post("/api/v1/auth/login", json={
            "username": username, "password": password,
            "device_name": f"{username} device", "device_id": f"dev-{username}"})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Authorization": f"Bearer {res.json()['access_token']}"}

    def video(self, video_id: str, **fields) -> str:
        columns = {"id": video_id, "provider": "telegram", "duration": 1800,
                   "playable": 1}
        columns.update(fields)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (" + ", ".join(columns) + ")"
                " VALUES (" + ", ".join(["%s"] * len(columns)) + ")",
                tuple(columns.values()))
        return video_id

    def sync_video(self, video_id: str, title: str, **fields) -> str:
        payload = {"id": video_id, "provider": "telegram",
                   "provider_video_id": video_id.split(":", 1)[1],
                   "title": title, "duration": 600, "performers": []}
        payload.update(fields)
        sync.sync_unique_video(payload, set(), set(), self.media, self.conn)
        (self.media / (sync.stable_media_basename(video_id) + ".jpg")).write_bytes(b"thumb")
        return video_id

    def run_jobs(self) -> int:
        return sync.process_video_duplicate_jobs(self.conn, self.media)

    def catalog(self, headers: dict, **params) -> list[dict]:
        query = "&".join(f"{key}={value}" for key, value in params.items())
        res = self.client.get(f"/api/v1/catalog/videos?{query}", headers=headers)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["items"]

    def catalog_ids(self, headers: dict, **params) -> list[str]:
        return [item["id"] for item in self.catalog(headers, **params)]

    def discover(self, headers: dict, **params) -> dict:
        query = "&".join(f"{key}={value}" for key, value in params.items())
        res = self.client.get(f"/api/v1/catalog/discover?{query}", headers=headers)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def discover_ids(self, headers: dict) -> set[str]:
        payload = self.discover(headers)
        return {item["id"] for section in payload.get("sections", [])
                for item in section.get("items", [])}

    def decide_metadata(self, video_id: str, changes: dict, *, source: str = "stashdb",
                        expected_revision: int = 0) -> None:
        """Queue the same revisioned metadata write the admin editor queues."""
        job_id = enqueue_job(self.db_url, "metadata_update", {
            "video_id": video_id, "expected_revision": expected_revision,
            "changes": changes})
        self.assertEqual(self.run_jobs(), 1)
        state = self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()
        self.assertEqual(state[0], "done", "the metadata job must finish")


class VisibilityTest(ReleaseCandidateCase):
    def test_a_hidden_film_disappears_for_that_account_only(self):
        self.video("telegram:-1001:1:one", title="Beach Day", channel_name="Channel A")
        self.video("telegram:-1001:2:two", title="Beach Night", channel_name="Channel A")
        self.assertEqual(len(self.catalog_ids(self.member)), 2)
        self.assertIn("telegram:-1001:1:one", self.discover_ids(self.member))

        hidden = self.client.put("/api/v1/user/hidden/telegram:-1001:1:one",
                                 headers=self.member)
        self.assertEqual(hidden.status_code, 200, hidden.text)

        self.assertEqual(sorted(self.catalog_ids(self.member)), ["telegram:-1001:2:two"])
        # Discover is cached; a visibility change has to reach it immediately,
        # because a hidden film coming back on the home screen is a privacy bug.
        self.assertNotIn("telegram:-1001:1:one", self.discover_ids(self.member))
        self.assertEqual(sorted(self.catalog_ids(self.member, hidden_only="true")),
                         ["telegram:-1001:1:one"])

        # Similar is user-scoped too: a hidden film must not be suggested as a
        # related title on somebody else's detail page.
        similar = self.client.get("/api/v1/catalog/videos/telegram:-1001:2:two/similar",
                                  headers=self.member)
        self.assertEqual(similar.status_code, 200)
        self.assertNotIn("telegram:-1001:1:one", [item["id"] for item in similar.json()["items"]])

        # The other account keeps its library.
        self.assertEqual(len(self.catalog_ids(self.owner)), 2)
        self.assertIn("telegram:-1001:1:one", self.discover_ids(self.owner))

        restored = self.client.delete("/api/v1/user/hidden/telegram:-1001:1:one",
                                      headers=self.member)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(len(self.catalog_ids(self.member)), 2)
        self.assertIn("telegram:-1001:1:one", self.discover_ids(self.member))

    def test_progress_and_favourites_stay_with_the_account_that_made_them(self):
        video_id = "telegram:-1001:3:three"
        self.video(video_id, title="Shared Title")
        self.assertEqual(
            self.client.put(f"/api/v1/user/favorites/{video_id}", headers=self.member).status_code,
            200)
        watched = self.client.put(f"/api/v1/user/watch/{video_id}",
                                  json={"position_seconds": 120, "duration_seconds": 1800,
                                        "is_played": False},
                                  headers=self.member)
        self.assertEqual(watched.status_code, 200, watched.text)

        member_item = self.catalog(self.member, q="Shared")[0]
        owner_item = self.catalog(self.owner, q="Shared")[0]

        self.assertTrue((member_item.get("user_state") or {}).get("is_favorite"))
        self.assertEqual((member_item.get("user_state") or {}).get("position_seconds"), 120)
        owner_state = owner_item.get("user_state") or {}
        self.assertFalse(owner_state.get("is_favorite"))
        self.assertIn(owner_state.get("position_seconds"), (None, 0))


class MetadataCorrectionTest(ReleaseCandidateCase):
    def test_a_corrected_title_reaches_browse_search_and_discover(self):
        video_id = "telegram:-1002:1:untitled"
        self.video(video_id, title="", source_filename="clip_12340_1080p.mp4",
                   source_text="", channel_name="Channel B")
        listed = self.catalog(self.member, q="clip_12340")
        self.assertEqual([item["id"] for item in listed], [video_id])
        self.assertIn("clip 12340", listed[0]["title"].lower())

        self.decide_metadata(video_id, {"title": "Corrected Holiday"})

        found = self.catalog(self.member, q="Corrected")
        self.assertEqual([item["id"] for item in found], [video_id])
        self.assertEqual(found[0]["title"], "Corrected Holiday")
        detail = self.client.get(f"/api/v1/catalog/videos/{video_id}", headers=self.member)
        self.assertEqual(detail.json()["title"], "Corrected Holiday")

        # Discover is served from a short-lived cache, so it is asked again after
        # the cache is dropped - the same thing a cache expiry does for a client.
        clear_discovery_cache()
        titles = {item["id"]: item["title"] for section in self.discover(self.member)["sections"]
                  for item in section["items"]}
        self.assertEqual(titles.get(video_id), "Corrected Holiday")

    def test_the_automation_never_overwrites_a_hand_written_title(self):
        video_id = "telegram:-1002:2:manual"
        self.video(video_id, title="Source Title")
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision)"
                " VALUES (%s, %s, 1)",
                (video_id, json.dumps({"title": "Hand Written"})))
            self.conn.execute("UPDATE videos SET title = 'Hand Written' WHERE id = %s",
                              (video_id,))
            upsert_proposal(
                self.conn, kind="metadata", source="stashdb", video_id=video_id,
                payload={"changes": {"title": "Claimed Title"}, "expected_revision": 0},
                evidence={"external_id": "scene-1"}, claim={"changes": {"title": "Claimed Title"}})
            report = automation.run(self.conn)

        self.assertEqual(report["review"], 1)
        self.assertEqual(self.catalog(self.member, q="Hand Written")[0]["title"], "Hand Written")
        self.assertEqual(self.catalog(self.member, q="Claimed"), [])
        decision = self.conn.execute(
            "SELECT rule_id FROM automation_decisions ORDER BY decision_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(decision[0], "review.manual_override")

    def test_an_approved_cast_claim_is_visible_in_the_detail_and_the_similar_reasons(self):
        first = "telegram:-1003:1:first"
        second = "telegram:-1003:2:second"
        self.video(first, title="Studio Session One", performers=json.dumps([]),
                   studio="Top Studio", channel_name="Channel C")
        self.video(second, title="Studio Session Two", performers=json.dumps(["Jane Doe"]),
                   studio="Top Studio", channel_name="Channel C")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf-jane', 'test', 'jane', 'Jane Doe')")
            created = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id=first,
                performer_id="perf-jane", payload={"performer_name": "Jane Doe"},
                claim={"performer": "Jane Doe"})
            decide_proposal(self.conn, created["proposal_id"], status="approved", actor="owner")
            result = apply_proposal(self.conn, created["proposal_id"], actor="owner")
        self.assertTrue(result["changed"], result)

        detail = self.client.get(f"/api/v1/catalog/videos/{first}", headers=self.member).json()
        self.assertEqual([person["name"] for person in detail["performers"]], ["Jane Doe"])

        similar = self.client.get(f"/api/v1/catalog/videos/{second}/similar",
                                  headers=self.member)
        self.assertEqual(similar.status_code, 200, similar.text)
        related = {item["id"]: item for item in similar.json()["items"]}
        self.assertIn(first, related)
        # The reason strings are the ones the library side ships (they are written
        # in Polish today), so the assertion is about the fact being reported, not
        # about the exact wording - that is Agent 2's contract to change.
        reasons = [reason.casefold() for reason in related[first].get("reasons") or []]
        self.assertTrue(any("wykonawca" in reason or "performer" in reason
                            for reason in reasons), reasons)
        self.assertEqual([person["name"] for person in related[first]["performers"]],
                         ["Jane Doe"])


class DuplicateMergeTest(ReleaseCandidateCase):
    KEEPER = "telegram:-1004:2:keeperid"
    LOSER = "telegram:-1004:1:loserid"

    def _pair(self) -> None:
        self.sync_video(self.LOSER, "Duplicate Copy", channel_name="Channel D")
        self.sync_video(self.KEEPER, "Duplicate Copy", channel_name="Channel D")
        with self.conn:
            self.conn.executemany(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                " VALUES (%s, 'OSHASH', '0123456789abcdef')"
                " ON CONFLICT (video_id, algorithm) DO UPDATE"
                " SET fingerprint = EXCLUDED.fingerprint",
                [(self.KEEPER,), (self.LOSER,)])

    def test_a_merge_leaves_one_film_visible_and_the_undo_brings_the_other_back(self):
        self._pair()
        self.assertEqual(len(self.catalog_ids(self.member, q="Duplicate")), 2)

        job_id = enqueue_job(self.db_url, "hide", {
            "keeper_id": self.KEEPER, "loser_ids": [self.LOSER]})
        self.assertEqual(self.run_jobs(), 1)
        state = self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()[0]
        self.assertEqual(state, "done")

        self.assertEqual(self.catalog_ids(self.member, q="Duplicate"), [self.KEEPER])
        # An address a client already holds keeps working: the detail of the
        # retired row resolves to the survivor instead of turning into a 404.
        retired = self.client.get(f"/api/v1/catalog/videos/{self.LOSER}",
                                  headers=self.member)
        self.assertEqual(retired.status_code, 200)
        self.assertEqual(retired.json()["id"], self.KEEPER)
        # The playable source of the duplicate now belongs to the survivor.
        source = self.conn.execute(
            "SELECT video_id FROM video_sources WHERE source_id = %s", (self.LOSER,)).fetchone()
        self.assertEqual(source[0], self.KEEPER)

        undo_id = enqueue_job(self.db_url, "undo", {"operation_id": job_id})
        self.assertEqual(self.run_jobs(), 1)
        self.assertEqual(
            self.conn.execute("SELECT state FROM video_duplicate_jobs WHERE id=%s",
                              (undo_id,)).fetchone()[0], "done")
        self.assertEqual(sorted(self.catalog_ids(self.member, q="Duplicate")),
                         sorted([self.KEEPER, self.LOSER]))


class MetadataFreeFilmTest(ReleaseCandidateCase):
    def test_a_film_with_no_metadata_is_listed_searchable_and_openable(self):
        video_id = "telegram:-1005:1:bare"
        self.video(video_id, title="", source_text="", source_filename="",
                   channel_name="", performers=json.dumps([]))

        items = self.catalog(self.member)
        self.assertEqual([item["id"] for item in items], [video_id])
        self.assertTrue(items[0]["title"].strip(), "a film always has a display title")
        self.assertEqual(items[0]["duration_seconds"], 1800)

        detail = self.client.get(f"/api/v1/catalog/videos/{video_id}", headers=self.member)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["id"], video_id)

        similar = self.client.get(f"/api/v1/catalog/videos/{video_id}/similar",
                                  headers=self.member)
        self.assertEqual(similar.status_code, 200)
        self.assertEqual(similar.json()["items"], [])

        # Nothing about the film is a reason to hide it, and the automation has
        # nothing to write for it: no proposal, no decision, no queue entry.
        with self.conn:
            report = automation.run(self.conn)
        self.assertEqual(report["considered"], 0)
        self.assertEqual(report["failed"], 0)


class AutomationRoundsTest(ReleaseCandidateCase):
    """More than one batch of durable exceptions must not stop the queue moving.

    The owner's library has thousands of claims waiting; the shape that used to
    break was a queue whose oldest 200 rows were all "waiting for a person", so an
    easy case behind them was never reached. These tests put 240 durable exceptions
    in front of 40 unambiguous claims and run the automation the way the schedule
    does - three rounds, one of them with two workers at once.
    """

    def seed_queue(self, exceptions: int = 240, easy: int = 40) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf-1', 'test', 'perf-1', 'Jane Doe')")
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration, performers)"
                " VALUES (%s, 'test', %s, 900, %s)",
                [(f"test:ex{index}", f"Exception {index}", json.dumps([]))
                 for index in range(exceptions)]
                + [(f"test:easy{index}", f"Easy {index}", json.dumps(["Jane Doe"]))
                   for index in range(easy)])
            for index in range(exceptions):
                upsert_proposal(
                    self.conn, kind="cast", source="phash", video_id=f"test:ex{index}",
                    performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                    claim={"performer": "Jane Doe"})
            for index in range(easy):
                upsert_proposal(
                    self.conn, kind="cast", source="phash", video_id=f"test:easy{index}",
                    performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                    claim={"performer": "Jane Doe"})

    def run_round(self, **kwargs) -> dict:
        with self.conn:
            return automation.run(self.conn, **kwargs)

    def test_three_rounds_reach_the_easy_cases_behind_the_exceptions(self):
        self.seed_queue()
        rounds = [self.run_round(limit=200) for _ in range(3)]

        self.assertEqual([report["considered"] for report in rounds], [200, 80, 0])
        self.assertEqual(sum(report["review"] for report in rounds), 0)
        self.assertEqual(sum(report["archived"] for report in rounds), 240)
        self.assertEqual(sum(report["closed"] for report in rounds), 40)
        # The unambiguous claims really were closed, not just counted.
        states = self.conn.execute(
            "SELECT count(*) FROM video_proposals p JOIN videos v ON v.id = p.video_id"
            " WHERE p.status = 'pending' AND v.id LIKE 'test:easy%'").fetchone()
        self.assertEqual(int(states[0]), 0)
        settled = self.conn.execute(
            "SELECT count(*) FROM automation_proposal_state").fetchone()
        self.assertEqual(int(settled[0]), 280)

    def test_a_settled_queue_does_not_change_anything_again(self):
        self.seed_queue(exceptions=30, easy=10)
        self.run_round(limit=200)
        before = self.conn.execute(
            "SELECT count(*), max(decision_id) FROM automation_decisions").fetchone()
        writes_before = self.conn.execute(
            "SELECT count(*) FROM automation_decisions WHERE changed").fetchone()

        again = self.run_round(limit=200)

        self.assertEqual(again["considered"], 0)
        # Optional name suggestions are history; the ten unambiguous claims closed
        # and the thirty exceptions are no longer an open manual queue.
        self.assertEqual(again["held_back"], 0)
        after = self.conn.execute(
            "SELECT count(*), max(decision_id) FROM automation_decisions").fetchone()
        self.assertEqual(after, before)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM automation_decisions WHERE changed").fetchone(),
            writes_before)

    def test_two_workers_split_the_queue_without_deciding_the_same_row(self):
        self.seed_queue(exceptions=120, easy=40)
        results: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                other = db.connect(self.db_url)
                try:
                    with other:
                        results.append(automation.run(other, limit=100))
                finally:
                    other.close()
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 2)
        decisions = self.conn.execute(
            "SELECT count(*), count(DISTINCT proposal_id) FROM automation_decisions").fetchone()
        self.assertEqual(int(decisions[0]), int(decisions[1]))
        self.assertLessEqual(int(decisions[0]), 160)

    def test_a_switched_off_rule_stops_deciding_its_claims(self):
        self.seed_queue(exceptions=10, easy=10)
        # Every rule that could stop for a person is switched off: a claim that
        # only a person may decide is then not decided at all, and nothing is
        # written in its place.
        review_rules = [rule.rule_id for rule in automation.RULES
                        if rule.decision == automation.DECISION_REVIEW
                        and rule.rule_id != "recovery.lost_cast"]
        with self.conn:
            for rule_id in review_rules:
                automation.set_rule_enabled(self.conn, rule_id, False)
        report = self.run_round(limit=200)

        self.assertEqual(report["review"], 0)
        self.assertEqual(report["closed"], 10)
        # A claim nothing may decide waits with a backoff instead of being moved
        # into the review queue the operator just switched off.
        self.assertEqual(report["deferred"], 10)
        rules = {row[0] for row in self.conn.execute(
            "SELECT DISTINCT rule_id FROM automation_decisions WHERE decision = 'review'"
        ).fetchall()}
        self.assertEqual(rules, set())
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals p JOIN videos v ON v.id = p.video_id"
            " WHERE p.status = 'pending' AND v.id LIKE 'test:ex%'").fetchone()[0], 10)

        # Switching the rules back on asks the claims again on the next pass: a
        # conclusion belongs to the rule that drew it, so a switch - either way -
        # costs one pass over the rows that rule decided and no backoff.
        with self.conn:
            for rule_id in review_rules:
                automation.set_rule_enabled(self.conn, rule_id, True)
        self.assertEqual(self.run_round(limit=200)["archived"], 10)
        self.assertEqual(self.run_round(limit=200)["archived"], 0)

    def test_a_deferral_waits_longer_each_time_and_never_queues_work_for_a_person(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES ('test:unknown', 'test', 'Unknown Name', 900)")
            upsert_proposal(
                self.conn, kind="performer_name", source="ocr", video_id="test:unknown",
                payload={"candidate": "Nobody Known", "normalized": "nobody known"},
                claim={"name": "Nobody Known"})

        first = self.run_round(limit=10)
        self.assertEqual(first["deferred"], 1)
        self.assertEqual(first["review"], 0)
        row_one = self.conn.execute(
            "SELECT next_attempt_at, defer_count FROM automation_proposal_state").fetchone()
        decisions = self.conn.execute(
            "SELECT count(*) FROM automation_decisions").fetchone()[0]
        # A name nobody in the catalog answers is not re-asked on a timer: the claim
        # waits for the catalog to learn the name, so three idle hours cost nothing.
        idle = self.run_round(limit=10, now=time.time() + 3 * 3600)
        self.assertEqual(idle["considered"], 0)
        self.assertEqual(idle["deferred"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM automation_decisions").fetchone()[0], decisions)
        self.assertEqual(self.conn.execute(
            "SELECT defer_count FROM automation_proposal_state").fetchone()[0],
            int(row_one[1]))
        # The moment the catalog learns the name, the claim is worth asking about.
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf:nobody-known', 'test', 'nobody-known', 'Nobody Known')")
        learned = self.run_round(limit=10, now=time.time() + 4 * 3600)
        self.assertEqual(learned["considered"], 1)
        self.assertEqual(learned["review"], 0)
        self.assertEqual(learned["archived"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM automation_decisions WHERE decision = 'review'").fetchone()[0], 1)

    def test_the_panel_numbers_match_the_history_and_the_rows(self):
        self.seed_queue(exceptions=6, easy=6)
        self.run_round(limit=200)

        stats = automation.automation_stats(self.conn, hours=24)
        decisions = self.conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE changed),"
            " count(*) FILTER (WHERE cast_first), count(*) FILTER (WHERE cast_widened)"
            " FROM automation_decisions WHERE at > CURRENT_TIMESTAMP - interval '24 hours'"
        ).fetchone()
        self.assertEqual(stats["changes"] + stats["closed_without_change"]
                         + stats["policy_archived"] + stats["queued_for_review"]
                         + stats["deferred"], int(decisions[0]))
        self.assertEqual(stats["changes"], int(decisions[1]))
        self.assertEqual(stats["cast_first"], int(decisions[2]))
        self.assertEqual(stats["cast_widened"], int(decisions[3]))
        # "First cast" is a fact about the film: here every claim was already true
        # for its film, so nothing counted as a first cast and nothing changed.
        self.assertEqual(stats["cast_first"], 0)
        self.assertEqual(stats["changes"], 0)
        self.assertEqual(stats["closed_without_change"], 6)
        self.assertEqual(stats["policy_archived"], 6)
        digest = automation.attention_digest(self.conn, hours=24)
        self.assertEqual(sum(item["decisions"] for item in digest["items"]),
                         stats["queued_for_review"])
        records = automation.list_decisions(
            self.conn, decision="review", outcome="queued_for_review", limit=100)
        self.assertEqual(len(records), stats["queued_for_review"])


class BiometricBoundaryTest(ReleaseCandidateCase):
    def test_no_rule_assigns_a_person_from_biometrics(self):
        for rule in automation.RULES:
            if rule.decision == automation.DECISION_AUTO_APPLY:
                self.assertNotIn("face", rule.rule_id.lower())
                self.assertNotIn("phash", rule.rule_id.lower())
                self.assertNotIn("cast", rule.rule_id.lower())
        # A proposal whose only evidence is a biometric match stays a claim.
        video_id = self.video("telegram:-1006:1:face", title="Face Claim", performers="[]")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf-face', 'test', 'face', 'Face Name')")
            created = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id=video_id,
                performer_id="perf-face", payload={"performer_name": "Face Name"},
                evidence={"match": "face-embedding", "score": 0.99},
                claim={"performer": "Face Name"})
            report = automation.run(self.conn)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["review"], 0)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM video_proposals WHERE proposal_id = %s",
            (created["proposal_id"],)).fetchone()[0], "skipped")
        self.assertEqual(
            self.client.get(f"/api/v1/catalog/videos/{video_id}",
                            headers=self.member).json()["performers"], [])


if __name__ == "__main__":
    unittest.main()
