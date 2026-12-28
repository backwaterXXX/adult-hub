"""The deterministic cast path: a provider credit for the exact scene, and nothing else.

These tests are the contract the operator switch grants: a credit the provider published
for the scene this film is proven to be is appended through the official proposal service
and journaled, so it can be taken back; anything weaker - a name, a text match, an unknown
or ambiguous provider id, a hand-set cast, a rejected claim, a relinked film - is not
written, and no performer is created, merged or removed.
"""

from __future__ import annotations

import json
import unittest

from common import automation, catalog_automation_control, scene_credits
from common.proposals import decide_proposal, upsert_proposal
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
              external: str = "synthetic-one") -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind="cast", source="scene_credit", video_id=video_id,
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


if __name__ == "__main__":
    unittest.main()
