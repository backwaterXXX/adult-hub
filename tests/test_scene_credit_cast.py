"""The deterministic cast path: a provider credit for the exact scene, and nothing else.

These tests are the contract the operator switch grants: a credit the provider published
for the scene this film is proven to be is appended through the official proposal service
and journaled, so it can be taken back; anything weaker - a name, a text match, an unknown
or ambiguous provider id, a hand-set cast, a rejected claim, a relinked film - is not
written, and no performer is created, merged or removed.
"""

from __future__ import annotations

import json
import threading
import time
import unittest

from common import automation, catalog_automation_control, db, scene_credits
from common.proposals import apply_proposal, decide_proposal, dedupe_key, upsert_proposal
from pg_helper import PgTestCase

SCENE = "sc-2812"
NAME = "Synthetic One"
OTHER = "Synthetic Two"
PERFORMER = "stashdb:synthetic-one"
FILM = "telegram:-100:1:1"


def resolution(**overrides):
    body = {"status": "resolved", "method": "stashdb:phash", "source": "fingerprint_scene",
            "external_id": SCENE, "scene_performers": [NAME],
            "external_ids": ["stashdb:synthetic-one"], "priority": 100, "version": 1}
    body.update(overrides)
    return json.dumps(body)


class SceneCreditTests(PgTestCase):
    def film(self, video_id: str = FILM, *, cast: list[str] | None = None,
             body: str | None = None, source: str = "stashdb:phash",
             scene_id: str = SCENE) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, performers, categories,"
                " tags, scene_match_source, scene_match_external_id, performer_resolution)"
                " VALUES (%s,'telegram','Synthetic film',900,%s::jsonb,'[]'::jsonb,"
                " '[]'::jsonb,%s,%s,%s::jsonb)",
                (video_id, json.dumps(cast or []), source, scene_id,
                 body if body is not None else resolution()))

    def performer(self, performer_id: str, source: str, source_id: str, name: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                " VALUES (%s,%s,%s,%s,true)", (performer_id, source, source_id, name))

    def known_performer(self) -> None:
        self.performer(PERFORMER, "stashdb", "synthetic-one", NAME)

    def override_cast(self, video_id: str = FILM) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, updated_at)"
                " VALUES (%s, '{\"performers\": []}'::jsonb, CURRENT_TIMESTAMP)"
                " ON CONFLICT (video_id)"
                " DO UPDATE SET fields = EXCLUDED.fields, updated_at = CURRENT_TIMESTAMP",
                (video_id,))

    def enable(self, *, on: bool = True) -> None:
        with self.conn:
            automation.ensure_rules(self.conn)
            automation.set_rule_enabled(self.conn, scene_credits.RULE_ID, on)

    def claim(self, video_id: str = FILM, *, name: str = NAME,
              performer_id: str | None = PERFORMER, scene_id: str = SCENE,
              source: str = "stashdb:phash", provider: str = "stashdb",
              external: str = "synthetic-one",
              claim_source: str = "scene_credit") -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind="cast", source=claim_source, video_id=video_id,
                performer_id=performer_id, payload={"performer_name": name},
                evidence={"scene_match_source": source, "scene_match_external_id": scene_id,
                          "scene_credit_provider": provider,
                          "scene_credit_source_id": external, "scene_credit_position": 0,
                          "credited_name": name},
                claim={"performer_name": name}, actor="test")
        return str(created["proposal_id"])

    def run_engine(self, **kwargs) -> dict:
        with self.conn:
            return automation.run(self.conn, actor="test", limit=50, **kwargs)

    def cast(self, video_id: str = FILM) -> list[str]:
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (video_id,)).fetchone()
        raw = row[0]
        names = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or [])
        return [str(name) for name in names]

    def junction(self, video_id: str = FILM) -> list[str]:
        rows = self.conn.execute(
            "SELECT performer_name FROM video_performers WHERE video_id = %s"
            " ORDER BY position", (video_id,)).fetchall()
        return [str(row[0]) for row in rows]

    def decisions(self, rule_id: str | None = None) -> list[dict]:
        rows = self.conn.execute(
            "SELECT decision_id, rule_id, decision, outcome, changed, details"
            " FROM automation_decisions WHERE rule_id = %s ORDER BY decision_id",
            (rule_id or scene_credits.RULE_ID,)).fetchall()
        out = []
        for row in rows:
            details = row[5]
            if isinstance(details, (str, bytes)):
                details = json.loads(details or "{}")
            out.append({"decision_id": int(row[0]), "rule_id": row[1], "decision": row[2],
                        "outcome": row[3], "changed": bool(row[4]), "details": details or {}})
        return out

    def proposal_status(self, proposal_id: str) -> str:
        row = self.conn.execute("SELECT status FROM video_proposals WHERE proposal_id = %s",
                                (proposal_id,)).fetchone()
        return str(row[0])

    # ---------------------------------------------------------------- writes

    def test_a_credited_performer_is_appended_and_journaled(self):
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[OTHER])
        proposal = self.claim()
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(report["cast_widened"], 1)
        self.assertEqual(self.cast(), [OTHER, NAME])
        self.assertEqual(self.junction(), [OTHER, NAME])
        self.assertEqual(self.proposal_status(proposal), "approved")
        rows = self.decisions()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["changed"])
        self.assertEqual(rows[0]["details"]["cast"]["before"], [OTHER])
        self.assertEqual(rows[0]["details"]["cast"]["after"], [OTHER, NAME])
        self.assertEqual(rows[0]["details"]["provider"], "stashdb")

    def test_a_first_cast_entry_is_recorded_as_such(self):
        self.known_performer()
        self.film(cast=[])
        self.claim()
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["cast_first"], 1)
        self.assertEqual(self.cast(), [NAME])

    def test_nothing_is_written_while_the_rule_is_off(self):
        self.known_performer()
        self.film(cast=[])
        self.claim()
        with self.conn:
            automation.ensure_rules(self.conn)
        self.assertFalse(automation.load_rules(self.conn)[scene_credits.RULE_ID]["enabled"],
                         "the exception ships switched off")
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["changes"], 0)
        self.assertEqual(self.cast(), [])
        self.assertEqual(self.decisions("review.identity_assignment")[0]["decision"], "review")

    def test_the_pass_is_idempotent(self):
        self.known_performer()
        self.film(cast=[])
        self.claim()
        self.enable()
        first = self.run_engine()
        second = self.run_engine()

        self.assertEqual(first["changes"], 1)
        self.assertEqual(second["changes"], 0)
        self.assertEqual(second["considered"], 0)
        self.assertEqual(self.cast(), [NAME])
        self.assertEqual(self.junction(), [NAME])
        self.assertEqual(len(self.decisions()), 1)

    def test_a_credit_the_cast_holds_is_closed_rather_than_rewritten(self):
        self.known_performer()
        self.film(cast=[NAME])
        self.claim()
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["closed"], 1)
        self.assertEqual(self.decisions("auto_apply.already_satisfied")[0]["decision"],
                         "auto_apply")
        self.assertEqual(self.cast(), [NAME])

    def test_every_credit_of_a_multi_credit_scene_is_appended_once(self):
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[], body=resolution(
            scene_performers=[NAME, OTHER],
            external_ids=["stashdb:synthetic-one", "stashdb:synthetic-two"]))
        self.claim()
        self.claim(name=OTHER, performer_id="stashdb:synthetic-two", external="synthetic-two")
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 2)
        self.assertEqual(sorted(self.cast()), sorted([NAME, OTHER]))
        self.assertEqual(sorted(self.junction()), sorted([NAME, OTHER]))

    # ------------------------------------------------------------- refusals

    def test_a_credit_without_a_provider_id_stays_a_persons_decision(self):
        self.known_performer()
        self.film(cast=[], body=resolution(external_ids=[""]))
        self.claim(external="")
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])

    def test_a_name_only_claim_is_not_written(self):
        # The film's credit does carry a provider id; the claim cites none, so the
        # claim rests on a name alone and stays with a person.
        self.known_performer()
        self.film(cast=[])
        self.claim(provider="", external="")
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])
        self.assertEqual(self.decisions("review.identity_assignment")[0]["decision"], "review")

    def test_a_provider_id_the_catalogue_does_not_know_is_not_written(self):
        self.film(cast=[])
        self.claim()
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])
        # A reference that answers to nobody is not an identity; the queue predicate
        # is the schema's unique (source, source_id), so one id cannot mean two people.
        self.assertEqual(scene_credits.provider_identity(self.conn, "stashdb", "nobody"), "")
        self.conn.rollback()

    def test_a_catalogue_name_that_disagrees_with_the_credit_is_not_written(self):
        # One id, two different people: the statement contradicts itself, so the
        # catalog's spelling is not the credited name and nothing is appended.
        self.performer(PERFORMER, "stashdb", "synthetic-one", "Somebody Else")
        self.film(cast=[])
        self.claim()
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])
        self.assertEqual(self.decisions("review.identity_assignment")[0]["decision"], "review")

    def test_a_hand_set_cast_blocks_the_write(self):
        self.known_performer()
        self.film(cast=[OTHER])
        self.claim()
        self.enable()
        self.override_cast()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [OTHER])
        self.assertEqual(self.decisions("review.identity_assignment")[0]["decision"], "review")

    def test_a_rejected_claim_is_neither_refiled_nor_written(self):
        self.known_performer()
        self.film(cast=[])
        proposal = self.claim()
        self.enable()
        with self.conn:
            decide_proposal(self.conn, proposal, status="rejected", actor="admin", note="no")
        with self.conn:
            queued = scene_credits.queue_confirmed_credits(self.conn, dry_run=False, limit=10)
        report = self.run_engine()

        self.assertEqual(queued["queued"], 0)
        self.assertEqual(queued["suppressed"], 1)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])

    def test_a_text_scene_match_is_not_the_exact_scene(self):
        self.known_performer()
        self.film(cast=[], source="stashdb:title_exact", scene_id="sc-text",
                  body=resolution(source="catalog_scene", priority=70, external_id="sc-text"))
        self.claim(scene_id="sc-text", source="stashdb:title_exact")
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])

    def test_a_relinked_film_stops_the_write(self):
        # Resilience to sync: the claim cites one scene id, the film now says another,
        # so the credit that was published for the old link proves nothing.
        self.known_performer()
        self.film(cast=[])
        self.claim()
        self.enable()
        with self.conn:
            self.conn.execute("UPDATE videos SET scene_match_external_id = 'sc-other'"
                              " WHERE id = %s", (FILM,))
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])

    def test_no_performer_is_created_merged_or_removed(self):
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[OTHER])
        self.claim()
        self.enable()
        self.run_engine()

        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_catalog").fetchone()[0], 2)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_identity_links").fetchone()[0], 0)
        self.assertIn(OTHER, self.cast())
        self.assertEqual(self.cast(), [OTHER, NAME])

    def test_a_claim_from_another_source_is_not_written(self):
        # A pHash match borrows the shape of this evidence: the row cites the scene
        # and an id, but it was not filed from a stated credit, so the rule abstains.
        self.known_performer()
        self.film(cast=[])
        self.claim(claim_source="phash")
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])
        self.assertEqual(self.decisions("review.identity_assignment")[0]["decision"], "review")

    def test_a_credit_already_bound_to_another_person_is_not_written(self):
        # The payload maps its own id to one catalogue row and binds the credit to a
        # different person: two statements about one position, so neither is taken.
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[], body=resolution(performer_ids=["stashdb:synthetic-two"]))
        self.claim()
        self.enable()
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])

    # ------------------------------------------------------------------- races

    def test_two_racing_passes_file_the_claim_once(self):
        # The queue can be filled by the nightly loop and by an operator at the same
        # time. One of them is refused by the pending index; it must recover the live
        # row instead of aborting the pass or leaving a second claim behind.
        self.known_performer()
        self.film(cast=[])
        self.enable()
        barrier = threading.Barrier(2, timeout=15)
        outcomes: list[dict] = []
        failures: list[BaseException] = []

        def file() -> None:
            conn = db.connect(self.db_url)
            try:
                barrier.wait()
                with conn:
                    outcomes.append(scene_credits.queue_confirmed_credits(
                        conn, dry_run=False, limit=10))
            except BaseException as exc:  # reported on the main thread
                conn.rollback()
                failures.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=file) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.conn.rollback()

        self.assertEqual([str(exc) for exc in failures], [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sum(item["queued"] for item in outcomes), 1)
        self.assertEqual(sum(item["refreshed"] for item in outcomes), 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE source = %s AND kind = 'cast'",
            (scene_credits.SOURCE,)).fetchone()[0], 1)

    def test_two_racing_writes_leave_each_name_exactly_once(self):
        # Two approved claims for one film, written from two sessions at once: the
        # writer locks the film, so the second read sees the first append rather than
        # overwriting it. Without that lock this fixture loses one of the two names.
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[])
        first = self.claim()
        second = self.claim(name=OTHER, performer_id="stashdb:synthetic-two",
                            external="synthetic-two")
        self.enable()
        with self.conn:
            for proposal in (first, second):
                decide_proposal(self.conn, proposal, status="approved", actor="test")
        barrier = threading.Barrier(2, timeout=15)
        failures: list[BaseException] = []

        def write(proposal: str) -> None:
            conn = db.connect(self.db_url)
            try:
                with conn:
                    barrier.wait()
                    apply_proposal(conn, proposal, actor="test", dry_run=False)
            except BaseException as exc:  # reported on the main thread
                conn.rollback()
                failures.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=write, args=(proposal,))
                   for proposal in (first, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.conn.rollback()

        self.assertEqual([str(exc) for exc in failures], [])
        cast = self.cast()
        self.assertEqual(sorted(cast), sorted([NAME, OTHER]))
        self.assertEqual(len(cast), len({name.casefold() for name in cast}))
        self.assertEqual(sorted(self.junction()), sorted([NAME, OTHER]))

    def test_a_claim_a_committed_rival_filed_first_is_refreshed(self):
        # The forced version of that race: the rival's row is still uncommitted while
        # this pass reads the queue, so the pass inserts, is blocked by the unique
        # pending index, and is refused when the rival commits. It must take the
        # committed row as its own and finish, not abort on the violation.
        self.known_performer()
        self.film(cast=[])
        self.enable()
        # The pass opens its session before the rival transaction exists on purpose:
        # a backend started while another session holds an open transaction parks in
        # `starting` waiting for it, so the fixture would measure session startup
        # instead of the contested write.
        rival = db.connect(self.db_url)
        self.addCleanup(rival.close)
        passing_pid = int(rival.execute("SELECT pg_backend_pid()").fetchone()[0])
        rival.commit()
        self.conn.execute(
            "INSERT INTO video_proposals (proposal_id, kind, video_id, performer_id,"
            " source, payload, evidence, confidence, status, dedupe_key)"
            " VALUES ('rival2812', 'cast', %s, %s, 'phash', %s::jsonb, '{}'::jsonb, 0.4,"
            " 'pending', %s)",
            (FILM, PERFORMER, json.dumps({"performer_name": NAME}),
             dedupe_key("cast", video_id=FILM, performer_id=PERFORMER,
                        claim={"performer_name": NAME})))
        outcome: list[dict] = []
        failures: list[BaseException] = []

        def file() -> None:
            try:
                with rival:
                    outcome.append(scene_credits.queue_confirmed_credits(
                        rival, dry_run=False, limit=10))
            except BaseException as exc:  # reported on the main thread
                rival.rollback()
                failures.append(exc)

        thread = threading.Thread(target=file)
        thread.start()
        # Release the rival only once the pass is provably waiting on its insert, so
        # the collision is the fixture and not a coincidence of scheduling. The lock
        # table is what proves the wait: a blocked backend still reports the statement
        # it last *started* in pg_stat_activity, so the query text cannot be the test.
        blocked_pid = int(self.conn.execute("SELECT pg_backend_pid()").fetchone()[0])
        deadline = time.time() + 30
        waiting = 0
        while time.time() < deadline and not waiting:
            waiting = int(self.conn.execute(
                "SELECT count(*) FROM pg_locks"
                " WHERE pid = %s AND locktype = 'transactionid' AND NOT granted"
                "   AND %s = ANY(pg_blocking_pids(pid))"
                "   AND EXISTS (SELECT 1 FROM pg_locks reached"
                "               WHERE reached.pid = pg_locks.pid"
                "                 AND reached.locktype = 'relation'"
                "                 AND reached.relation"
                "                     = 'video_proposals_live_claim'::regclass)",
                (passing_pid, blocked_pid)).fetchone()[0])
            time.sleep(0.05)
        self.conn.commit()
        thread.join(60)

        self.assertTrue(waiting, "the pass never reached the contested insert")
        self.assertEqual([str(exc) for exc in failures], [])
        self.assertEqual(len(outcome), 1)
        self.assertEqual(outcome[0]["queued"], 0)
        self.assertEqual(outcome[0]["refreshed"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE kind = 'cast'").fetchone()[0], 1)
        self.conn.rollback()

    # ------------------------------------------------------------- after a sync

    def test_a_second_sync_of_the_same_scene_adds_nothing(self):
        self.known_performer()
        self.film(cast=[])
        self.enable()
        with self.conn:
            first = automation.run_with_advisory_lock(self.conn, limit=50, actor="test")
        self.assertEqual(first["scene_credit_claims"]["queued"], 1)
        self.assertEqual(first["changes"], 1)
        self.conn.commit()

        # The next round rewrites the resolution for the same scene id, as a refresh
        # of the match does; the film keeps one entry and no new decision is filed.
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performer_resolution = %s::jsonb,"
                " scene_matched_at = CURRENT_TIMESTAMP WHERE id = %s",
                (resolution(), FILM))
            second = automation.run_with_advisory_lock(self.conn, limit=50, actor="test")

        self.assertEqual(second["scene_credit_claims"]["queued"], 0)
        self.assertEqual(second["changes"], 0)
        self.assertEqual(self.cast(), [NAME])
        self.assertEqual(self.junction(), [NAME])
        self.assertEqual(len(self.decisions()), 1)

    def test_a_credit_a_later_sync_adds_is_appended_once(self):
        # Sync learns the scene was a two-person shoot: the first name is already on
        # the film, the second is appended, and neither appears twice.
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[])
        self.enable()
        with self.conn:
            automation.run_with_advisory_lock(self.conn, limit=50, actor="test")
        self.conn.commit()
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performer_resolution = %s::jsonb WHERE id = %s",
                (resolution(scene_performers=[NAME, OTHER],
                            external_ids=[PERFORMER, "stashdb:synthetic-two"]), FILM))
            second = automation.run_with_advisory_lock(self.conn, limit=50, actor="test")

        self.assertEqual(second["scene_credit_claims"]["queued"], 1)
        self.assertEqual(second["changes"], 1)
        self.assertEqual(sorted(self.cast()), sorted([NAME, OTHER]))
        self.assertEqual(sorted(self.junction()), sorted([NAME, OTHER]))
        self.assertEqual(len([row for row in self.decisions() if row["changed"]]), 2)

    # ---------------------------------------------------------------- revert

    def test_reverting_the_decision_restores_the_cast(self):
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(cast=[OTHER])
        self.claim()
        self.enable()
        self.run_engine()
        decision_id = self.decisions()[0]["decision_id"]
        self.assertEqual(self.cast(), [OTHER, NAME])

        preview = automation.revert_decision(self.conn, decision_id, actor="test")
        self.conn.rollback()
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["would_restore"], [OTHER])
        self.assertEqual(self.cast(), [OTHER, NAME])

        with self.conn:
            done = automation.revert_decision(self.conn, decision_id, dry_run=False,
                                              actor="test")
        self.assertTrue(done["ok"])
        self.assertTrue(done["changed"])
        self.assertEqual(self.cast(), [OTHER])
        self.assertEqual(self.junction(), [OTHER])
        self.assertTrue(self.conn.execute(
            "SELECT reverted_at FROM automation_decisions WHERE decision_id = %s",
            (decision_id,)).fetchone()[0])

    def test_a_revert_refuses_a_film_somebody_edited_afterwards(self):
        self.known_performer()
        self.film(cast=[])
        self.claim()
        self.enable()
        self.run_engine()
        decision_id = self.decisions()[0]["decision_id"]
        with self.conn:
            self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                              (json.dumps([NAME, "Hand Added"]), FILM))

        with self.conn:
            report = automation.revert_decision(self.conn, decision_id, dry_run=False,
                                                actor="test")
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "changed_since_automation")
        self.assertEqual(self.cast(), [NAME, "Hand Added"])

    def test_a_reverted_append_is_not_written_again(self):
        self.known_performer()
        self.film(cast=[])
        self.claim()
        self.enable()
        self.run_engine()
        decision_id = self.decisions()[0]["decision_id"]
        with self.conn:
            automation.revert_decision(self.conn, decision_id, dry_run=False, actor="test")
        report = self.run_engine()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast(), [])

    def test_reverting_one_batch_restores_every_film_it_touched(self):
        # The rollback the operator holds is per decision, so a batch is taken back by
        # reverting its own decisions and nothing else: films the batch never touched
        # keep their cast, and the reverted rows stay reverted across another pass.
        self.known_performer()
        self.film(FILM, cast=[])
        self.film("telegram:-100:1:9", cast=[OTHER])
        self.film("telegram:-100:1:8", cast=[OTHER])
        self.claim()
        self.claim(video_id="telegram:-100:1:9")
        self.enable()
        report = self.run_engine()
        self.assertEqual(report["changes"], 2)
        touched = self.conn.execute(
            "SELECT video_id, details->'cast'->'before' FROM automation_decisions"
            " WHERE rule_id = %s AND changed ORDER BY video_id",
            (scene_credits.RULE_ID,)).fetchall()
        self.assertEqual([row[0] for row in touched], [FILM, "telegram:-100:1:9"])
        untouched_before = self.cast("telegram:-100:1:8")

        for row in self.decisions():
            with self.conn:
                done = automation.revert_decision(self.conn, row["decision_id"],
                                                  dry_run=False, actor="test")
            self.assertTrue(done["ok"], done)

        self.assertEqual(self.cast(), [])
        self.assertEqual(self.cast("telegram:-100:1:9"), [OTHER])
        self.assertEqual(self.junction("telegram:-100:1:9"), [OTHER])
        self.assertEqual(self.cast("telegram:-100:1:8"), untouched_before)
        self.assertEqual(self.run_engine()["changes"], 0)

    # -------------------------------------------------------- the queue source

    def test_the_queueing_pass_files_only_deterministic_credits(self):
        self.known_performer()
        self.performer("stashdb:synthetic-two", "stashdb", "synthetic-two", OTHER)
        self.film(FILM, cast=[])                                        # to append
        self.film("telegram:-100:1:2", cast=[NAME])                     # already there
        self.film("telegram:-100:1:3", body=resolution(external_ids=[""]))   # name only
        self.film("telegram:-100:1:4", cast=[])                         # hand-set cast
        self.override_cast("telegram:-100:1:4")
        self.enable()

        preview = scene_credits.queue_confirmed_credits(self.conn, dry_run=True, limit=50)
        self.conn.rollback()
        self.assertEqual(preview["scanned"], 4)
        self.assertEqual(preview["films"], 1)
        self.assertEqual(preview["would_queue"], 1)
        self.assertEqual(preview["queued"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals").fetchone()[0], 0)

        with self.conn:
            filed = scene_credits.queue_confirmed_credits(self.conn, dry_run=False, limit=50)
        self.assertEqual(filed["queued"], 1)
        self.assertEqual(filed["credits"], 1)

        again = scene_credits.queue_confirmed_credits(self.conn, dry_run=False, limit=50)
        self.conn.rollback()
        self.assertEqual(again["queued"], 0)
        self.assertEqual(again["refreshed"], 1)

    def test_the_queueing_pass_sleeps_while_the_rule_is_off(self):
        self.known_performer()
        self.film(cast=[])
        with self.conn:
            automation.ensure_rules(self.conn)
        report = scene_credits.queue_confirmed_credits(self.conn, dry_run=False, limit=10)
        self.conn.rollback()

        self.assertEqual(report["skipped"], "rule_disabled")
        self.assertEqual(report["queued"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals").fetchone()[0], 0)

    def test_a_stopped_automation_queues_nothing(self):
        self.known_performer()
        self.film(cast=[])
        self.enable()
        with self.conn:
            catalog_automation_control.set_stop_state(
                self.conn, True, actor="test", reason="paused")
        report = scene_credits.queue_confirmed_credits(self.conn, dry_run=False, limit=10)
        self.conn.rollback()

        self.assertEqual(report["skipped"], "automation_stopped")
        self.assertEqual(report["queued"], 0)

    def test_one_nightly_pass_files_and_appends_the_credit(self):
        self.known_performer()
        self.film(cast=[])
        self.enable()

        with self.conn:
            report = automation.run_with_advisory_lock(self.conn, limit=50, actor="test")
        self.assertEqual(report["scene_credit_claims"]["queued"], 1)
        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(self.cast(), [NAME])
        self.assertEqual(self.junction(), [NAME])
        self.conn.commit()

        second = automation.run_with_advisory_lock(self.conn, limit=50, actor="test")
        self.conn.rollback()
        self.assertEqual(second["scene_credit_claims"]["queued"], 0)
        self.assertEqual(second["changes"], 0)
        self.assertEqual(self.cast(), [NAME])


    # ---------------------------------------------------------------- the sweep

    def file(self, **kwargs) -> dict:
        with self.conn:
            return scene_credits.queue_confirmed_credits(self.conn, dry_run=False, **kwargs)

    def films(self, count: int, *, eligible: list[int] | None = None) -> list[str]:
        """Films whose ids sort 01..NN, credited except at the ``eligible`` positions."""
        ids = [f"telegram:-100:1:{index:02d}" for index in range(1, count + 1)]
        wanted = set(range(1, count + 1)) if eligible is None else set(eligible)
        for position, video_id in enumerate(ids, start=1):
            self.film(video_id, cast=[] if position in wanted else [NAME])
        return ids

    def stored_cursor(self) -> str:
        return scene_credits.stored_cursor(self.conn)

    def test_a_deep_claim_is_reached_by_a_later_pass_not_the_same_one(self):
        # A pass is bounded, so a credit deeper in the catalogue than its page must not
        # be invisible forever: the sweep resumes where the last pass stopped.
        self.known_performer()
        ids = self.films(6, eligible=[6])
        self.enable()

        first = self.file(limit=2)
        self.assertEqual((first["resumed_after"], first["queued"], first["scanned"]),
                         ("", 0, 2))
        self.assertEqual(first["cursor"], ids[1])
        second = self.file(limit=2)
        self.assertEqual((second["resumed_after"], second["queued"]), (ids[1], 0))
        third = self.file(limit=2)
        self.assertEqual((third["resumed_after"], third["queued"]), (ids[3], 1))
        self.assertEqual(third["cursor"], ids[5])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE source = 'scene_credit'").fetchone()[0], 1)

        fourth = self.file(limit=2)
        self.assertEqual((fourth["scanned"], fourth["cursor"]), (0, ""))
        # Rewound, so the next sweep starts at film 01 again: the claim it reaches at
        # film 06 is the row it filed before, refreshed rather than stacked.
        wrapped = self.file(limit=6)
        self.assertEqual((wrapped["resumed_after"], wrapped["scanned"], wrapped["queued"],
                          wrapped["refreshed"]), ("", 6, 0, 1))

    def test_repeated_small_passes_cover_every_film_exactly_once(self):
        # The page is ordered by the same key it filters on, so a sweep can neither
        # re-file a film nor walk past one that was never examined.
        self.known_performer()
        ids = self.films(6)
        self.enable()

        filed = [self.file(limit=2)["queued"] for _ in range(3)]
        self.assertEqual(filed, [2, 2, 2])
        rows = self.conn.execute(
            "SELECT video_id, count(*) FROM video_proposals WHERE source = 'scene_credit'"
            " GROUP BY video_id ORDER BY video_id").fetchall()
        self.assertEqual([str(row[0]) for row in rows], ids)
        self.assertEqual([int(row[1]) for row in rows], [1] * 6)
        self.assertEqual(self.file(limit=2)["queued"], 0)

    def test_the_claim_cap_bounds_a_batch_without_blinding_the_scan(self):
        # A first batch has to be small while the scan still sees the catalogue, so the
        # bound is on claims filed, not on films looked at.
        self.known_performer()
        ids = self.films(4)
        self.enable()

        one = self.file(limit=50, max_claims=1)
        self.assertEqual((one["queued"], one["scanned"], one["capped"], one["cursor"]),
                         (1, 1, True, ids[0]))
        two = self.file(limit=50, max_claims=2)
        self.assertEqual((two["queued"], two["scanned"], two["capped"], two["cursor"]),
                         (2, 2, True, ids[2]))
        three = self.file(limit=50, max_claims=5)
        self.assertEqual((three["queued"], three["capped"], three["cursor"]), (1, False, ""))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE source = 'scene_credit'").fetchone()[0], 4)

    def test_a_preview_leaves_the_sweep_position_alone(self):
        self.known_performer()
        ids = self.films(4, eligible=[3, 4])
        self.enable()

        preview = scene_credits.queue_confirmed_credits(self.conn, dry_run=True, limit=2)
        self.conn.rollback()
        self.assertEqual((preview["queued"], preview["would_queue"]), (0, 0))
        self.assertEqual(self.stored_cursor(), "")

        with self.conn:
            scene_credits.queue_confirmed_credits(self.conn, dry_run=False, limit=2)
        self.assertEqual(self.stored_cursor(), ids[1])
        again = scene_credits.queue_confirmed_credits(self.conn, dry_run=True, limit=2)
        self.conn.rollback()
        self.assertEqual(again["resumed_after"], ids[1])
        self.assertEqual(self.stored_cursor(), ids[1])

    def test_a_film_that_becomes_eligible_later_is_still_reached(self):
        self.known_performer()
        self.film("telegram:-100:1:01", cast=[])
        self.enable()
        self.assertEqual((self.file(limit=5)["queued"], self.stored_cursor()), (1, ""))

        self.film("telegram:-100:1:02", cast=[])          # synced after the sweep
        report = self.file(limit=5)
        self.assertEqual((report["resumed_after"], report["queued"]), ("", 1))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE source = 'scene_credit'").fetchone()[0], 2)

    def test_the_nightly_loop_reaches_a_credit_beyond_its_page(self):
        self.known_performer()
        self.films(5, eligible=[5])
        self.enable()
        deep = "telegram:-100:1:05"

        for _ in range(2):
            with self.conn:
                report = automation.run_with_advisory_lock(self.conn, limit=2, actor="test")
            self.assertEqual(report["scene_credit_claims"]["queued"], 0)
            self.conn.commit()
            self.assertEqual(self.cast(deep), [])

        with self.conn:
            report = automation.run_with_advisory_lock(self.conn, limit=2, actor="test")
        self.assertEqual(report["scene_credit_claims"]["queued"], 1)
        self.assertEqual(report["auto_applied"], 1)
        self.conn.commit()
        self.assertEqual(self.cast(deep), [NAME])
        self.assertEqual(self.junction(deep), [NAME])


if __name__ == "__main__":
    unittest.main()
