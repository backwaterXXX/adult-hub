"""Independent verification of the cast-write fix, beyond castfix's own suite.

These cases are authored for the castqa re-verification. They stress scenarios
the shipped ``test_cast_write_atomicity`` does NOT cover:

* three appends of one film inside a single batch (B1 chain, not just two);
* reverting an append after an out-of-band manual cast edit (must refuse,
  must not clobber the human's name);
* a genuine concurrent relink attempted WHILE the pass holds the film row
  (proves the lock actually serialises, not merely that a pre-committed
  relink is noticed);
* re-sync with a changed scene-credit list (adds exactly the new person, no
  duplicates) and the idempotent second pass;
* cyclic reachability with the satisfied films placed BEFORE the missing one
  (the true starvation ordering), proving the cursor still reaches it.

Synthetic data only; an isolated TEST_DATABASE_URL is required.
"""

from __future__ import annotations

import json
import threading
import unittest
from contextlib import closing

from common import automation, db, scene_credits
from common.proposals import upsert_proposal
from pg_helper import PgTestCase

SCENE = "synthetic-scene"
RELINKED = "different-scene"
NAME = "Synthetic One"
OTHER = "Synthetic Two"
THIRD = "Synthetic Three"
FOURTH = "Synthetic Four"
HUMAN = "Hand Edited Person"
FILM = "telegram:-100:9:1"
MISSING = "telegram:-100:9:5"
SAT_A = "telegram:-100:9:2"
SAT_B = "telegram:-100:9:4"
ACTOR = "synthetic-castqa"


def resolution(names, refs, scene=SCENE):
    return json.dumps({
        "status": "resolved", "method": "stashdb:phash", "source": "fingerprint_scene",
        "external_id": scene, "scene_performers": names, "external_ids": refs,
        "priority": 100, "version": 1})


def as_list(value):
    raw = json.loads(value) if isinstance(value, (str, bytes)) else value
    return list(raw or [])


class CastQaBase(PgTestCase):
    def _film(self, video_id, *, cast, names, refs, matched_now=True):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, performers, categories,"
            " tags, scene_match_source, scene_match_external_id, performer_resolution,"
            " scene_matched_at) VALUES (%s,'telegram','Synthetic film',900,%s::jsonb,"
            " '[]'::jsonb,'[]'::jsonb,'stashdb:phash',%s,%s::jsonb,"
            " CURRENT_TIMESTAMP)",
            (video_id, json.dumps(cast), SCENE, resolution(names, refs)))
        if not matched_now:
            self.conn.execute("UPDATE videos SET scene_matched_at ="
                              " CURRENT_TIMESTAMP - interval '1 day' WHERE id = %s",
                              (video_id,))

    def _catalog(self, source_id, name):
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s,'stashdb',%s,%s,true)",
            (f"stashdb:{source_id}", source_id, name))

    def _credit(self, film, source_id, name, position):
        upsert_proposal(
            self.conn, kind="cast", source="scene_credit", video_id=film,
            performer_id=f"stashdb:{source_id}", payload={"performer_name": name},
            evidence={"scene_match_source": "stashdb:phash",
                      "scene_match_external_id": SCENE,
                      "scene_credit_provider": "stashdb",
                      "scene_credit_source_id": source_id,
                      "scene_credit_position": position, "credited_name": name},
            confidence=1.0, source_ref=f"stashdb:{source_id}",
            claim={"performer_name": name}, actor=ACTOR)

    def _switch(self):
        automation.ensure_rules(self.conn)
        automation.set_rule_enabled(self.conn, scene_credits.RULE_ID, True)

    def run_engine(self, *, limit=10):
        with self.conn:
            return automation.run(self.conn, actor=ACTOR, limit=limit)

    def cast(self, video_id=FILM):
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (video_id,)).fetchone()
        return as_list(row[0])

    def journals(self):
        rows = self.conn.execute(
            "SELECT decision_id, details->'cast'->'before', details->'cast'->'after'"
            " FROM automation_decisions WHERE rule_id = %s AND changed"
            " ORDER BY decision_id", (scene_credits.RULE_ID,)).fetchall()
        return [(int(r[0]), as_list(r[1]), as_list(r[2])) for r in rows]


class ThreeAppendChainAndRevert(CastQaBase):
    def setUp(self):
        super().setUp()
        with self.conn:
            self._film(FILM, cast=[THIRD], names=[NAME, OTHER, FOURTH],
                       refs=["stashdb:synthetic-one", "stashdb:synthetic-two",
                             "stashdb:synthetic-four"])
            for sid, nm in (("synthetic-one", NAME), ("synthetic-two", OTHER),
                            ("synthetic-four", FOURTH)):
                self._catalog(sid, nm)
            self._switch()
            for i, (sid, nm) in enumerate((("synthetic-one", NAME),
                                           ("synthetic-two", OTHER),
                                           ("synthetic-four", FOURTH))):
                self._credit(FILM, sid, nm, i)

    def test_three_appends_in_one_batch_journal_a_chain(self):
        report = self.run_engine()
        self.assertEqual(report["auto_applied"], 3)
        journals = self.journals()
        self.assertEqual(len(journals), 3)
        # Each append's before must equal the previous append's after: a chain, not
        # three copies of the batch snapshot.
        self.assertEqual(journals[0][1], [THIRD])
        self.assertEqual(journals[1][1], journals[0][2])
        self.assertEqual(journals[2][1], journals[1][2])
        self.assertEqual(sorted(self.cast()), sorted([THIRD, NAME, OTHER, FOURTH]))

    def test_revert_reverse_order_keeps_all_earlier_appends(self):
        self.run_engine()
        journals = self.journals()
        # The last decision (highest id) added exactly one name; undoing it must
        # return the film to the second-to-last decision's result, keeping the
        # other two appends. Asserted order-independently.
        last_id, last_before, last_after = journals[2]
        added = [n for n in last_after if n not in last_before]
        self.assertEqual(len(added), 1, "one decision journals one append")
        done_last = self._revert(last_id)
        self.assertTrue(done_last["ok"], done_last)
        self.assertEqual(sorted(self.cast()), sorted(last_before))
        self.assertEqual(sorted(self.cast()), sorted(journals[1][2]))
        # Undo the middle: back to the first append's result.
        done_mid = self._revert(journals[1][0])
        self.assertTrue(done_mid["ok"], done_mid)
        self.assertEqual(sorted(self.cast()), sorted(journals[0][2]))
        # Undo the first: back to the original cast.
        done_first = self._revert(journals[0][0])
        self.assertTrue(done_first["ok"], done_first)
        self.assertEqual(self.cast(), [THIRD])

    def test_revert_after_manual_edit_refuses_and_preserves(self):
        self.run_engine()
        journals = self.journals()
        last = journals[2][0]
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = performers || %s::jsonb WHERE id = %s",
                (json.dumps([HUMAN]), FILM))
        result = self._revert(last)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "changed_since_automation")
        # The human's name must survive; nothing is restored over it.
        self.assertEqual(sorted(self.cast()),
                         sorted([THIRD, NAME, OTHER, FOURTH, HUMAN]))

    def _revert(self, decision_id):
        with self.conn:
            return automation.revert_decision(self.conn, decision_id, dry_run=False,
                                              actor=ACTOR)


class ConcurrentRelinkHoldsTheLock(CastQaBase):
    """Prove the pass serialises against a relink, not merely notices a past one."""

    def setUp(self):
        super().setUp()
        with self.conn:
            self._film(FILM, cast=[THIRD], names=[NAME], refs=["stashdb:synthetic-one"])
            self._catalog("synthetic-one", NAME)
            self._switch()
            self._credit(FILM, "synthetic-one", NAME, 0)

    def test_relink_attempted_while_film_is_locked_blocks_the_writer(self):
        original = automation._reheld_cast_write
        entered, release = threading.Event(), threading.Event()
        calls = []

        def hooked(conn, record, evaluation, **kw):
            out = original(conn, record, evaluation, **kw)
            if not calls and str(record.get("kind")) == "cast":
                calls.append(1)
                entered.set()
                if not release.wait(15):
                    raise TimeoutError("test never released the pause")
            return out

        automation._reheld_cast_write = hooked
        self.addCleanup(setattr, automation, "_reheld_cast_write", original)

        reports, failures = [], []
        relink_done = threading.Event()

        def worker():
            try:
                with closing(db.connect(self.db_url)) as conn, conn:
                    reports.append(automation.run(conn, actor=ACTOR, limit=10))
            except BaseException as exc:
                failures.append(exc)

        def relink():
            try:
                with closing(db.connect(self.db_url)) as conn, conn:
                    conn.execute("UPDATE videos SET scene_match_external_id = %s"
                                 " WHERE id = %s", (RELINKED, FILM))
            except BaseException as exc:
                failures.append(exc)
            finally:
                relink_done.set()

        thread = threading.Thread(target=worker, daemon=True)
        racer = threading.Thread(target=relink, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        try:
            self.assertTrue(entered.wait(15), "the pass never reached the held lock")
            racer.start()
            # While the pass holds the film row FOR UPDATE, the relink cannot commit.
            self.assertFalse(relink_done.wait(2.5),
                             "the relink slipped through while the film should be held")
        finally:
            release.set()
        thread.join(30)
        racer.join(30)
        self.assertFalse(thread.is_alive())
        self.assertFalse(racer.is_alive())
        self.assertEqual([str(e) for e in failures], [])
        self.conn.rollback()
        # After release both writes land (append committed under the lock, relink
        # after); the point is the relink never interleaved inside decide->write.
        self.assertEqual(reports[0]["auto_applied"], 1, reports[0])
        self.assertEqual(self.conn.execute(
            "SELECT scene_match_external_id FROM videos WHERE id = %s",
            (FILM,)).fetchone()[0], RELINKED)


class ResyncAndIdempotency(CastQaBase):
    def setUp(self):
        super().setUp()
        with self.conn:
            self._film(FILM, cast=[THIRD], names=[NAME, OTHER],
                       refs=["stashdb:synthetic-one", "stashdb:synthetic-two"])
            for sid, nm in (("synthetic-one", NAME), ("synthetic-two", OTHER)):
                self._catalog(sid, nm)
            self._switch()
            self._credit(FILM, "synthetic-one", NAME, 0)
            self._credit(FILM, "synthetic-two", OTHER, 1)

    def _queue(self, limit=10):
        with self.conn:
            return scene_credits.queue_confirmed_credits(
                self.conn, dry_run=False, limit=limit, actor=ACTOR)

    def _pending(self):
        return int(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE video_id = %s AND status='pending'",
            (FILM,)).fetchone()[0])

    def test_resync_same_list_is_idempotent(self):
        self.run_engine()
        cast_after_first = self.cast()
        decisions = len(self.journals())
        self._queue()  # re-sync the same scene credits
        second = self.run_engine()
        self.assertEqual(second["auto_applied"], 0, second)
        self.assertEqual(self.cast(), cast_after_first)
        self.assertEqual(len(self.journals()), decisions)

    def test_resync_with_new_credit_adds_only_the_new_person(self):
        self.run_engine()
        before = sorted(self.cast())
        self.assertEqual(before, sorted([THIRD, NAME, OTHER]))
        with self.conn:
            # The scene now also credits Synthetic Four.
            self.conn.execute(
                "UPDATE videos SET performer_resolution = %s::jsonb WHERE id = %s",
                (resolution([NAME, OTHER, FOURTH],
                            ["stashdb:synthetic-one", "stashdb:synthetic-two",
                             "stashdb:synthetic-four"]), FILM))
            self._catalog("synthetic-four", FOURTH)
            self._queue()
        third = self.run_engine()
        self.assertEqual(third["auto_applied"], 1, third)
        self.assertEqual(sorted(self.cast()), sorted([THIRD, NAME, OTHER, FOURTH]))
        newest = self.journals()[-1]
        self.assertEqual(sorted(newest[1]), sorted([THIRD, NAME, OTHER]),
                         "the new append did not journal the cast it actually found")


class CycleReachability(CastQaBase):
    """Satisfied films ordered BEFORE the missing one - the true starvation case."""

    def setUp(self):
        super().setUp()
        with self.conn:
            self._film(SAT_A, cast=[NAME], names=[NAME], refs=["stashdb:synthetic-one"])
            self._film(SAT_B, cast=[NAME, OTHER], names=[NAME, OTHER],
                       refs=["stashdb:synthetic-one", "stashdb:synthetic-two"])
            self._catalog("synthetic-one", NAME)
            self._catalog("synthetic-two", OTHER)
            self._switch()

    def test_missing_film_behind_two_satisfied_is_reached_by_the_cursor(self):
        # MISSING sorts after both satisfied rows (id 9:5 > 9:2, 9:4), so the first
        # small pages only scan satisfied films; the stored cursor must still walk
        # forward until it reaches the missing one.
        with self.conn:
            self._film(MISSING, cast=[THIRD], names=[NAME, OTHER],
                       refs=["stashdb:synthetic-one", "stashdb:synthetic-two"])
        reached = 0
        for _ in range(4):
            report = self._queue_once(limit=1)
            reached += report["queued"]
        self.assertGreaterEqual(reached, 2,
                                "the cyclic small page never reached the missing film")
        with self.conn:
            pending = int(self.conn.execute(
                "SELECT count(*) FROM video_proposals WHERE video_id = %s"
                " AND status='pending'", (MISSING,)).fetchone()[0])
        self.assertEqual(pending, 2)

    def _queue_once(self, limit):
        with self.conn:
            return scene_credits.queue_confirmed_credits(
                self.conn, dry_run=False, limit=limit, actor=ACTOR)


if __name__ == "__main__":
    unittest.main()
