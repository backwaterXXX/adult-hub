"""Regression: a confirmed duplicate loser never reaches the face-analysis queue.

Synthetic films only. The database class needs ``TEST_DATABASE_URL`` pointing at a
disposable cluster (it skips otherwise); the rest needs neither a database nor a network.

What is pinned here, in order of the harm it prevents:

* the skip happens *before* ``LIMIT``, so a batch is full of reachable films instead of
  being short by however many films the dedup pass retired;
* only ``common.material_relation`` calls two rows the same material, so a near
  fingerprint, another cut, a clip, a retired keeper, a self-referencing quarantine and a
  decision a person undid all leave the film in the queue;
* a film the operator named is read whatever the decision table says;
* the verdict arrives as data, so the queue read keeps the plan it had before.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import common.face_only_analysis as face_only
import common.material_relation as relation
import common.phash_backfill as phash_backfill
from common.duplicate_evidence import VISUAL_POLICY

try:
    from tests.pg_helper import PgTestCase
except ImportError:  # the suite also runs with tests/ on sys.path
    from pg_helper import PgTestCase

GENERATOR = f"{phash_backfill.PHASH_ALGORITHM_VERSION}:{phash_backfill.PHASH_DECODER_PROFILE}"
DECODER_PROFILE = "resolver-ffmpeg-stash-v2"
# Fingerprints far enough apart that no fixture film is accidentally identical to another:
# ``active_duplicate_pairs`` only ever reads pairs the decision table names, so what matters
# is that a pair this module was not told about cannot look like proof.
PHASH_POOL = ("0000000000000000", "ffffffffffffffff", "0f0f0f0f0f0f0f0f",
              "f0f0f0f0f0f0f0f0")


def phash_at_distance(bits: int) -> str:
    """A fingerprint exactly ``bits`` differing bits away from all zeros."""
    return f"{(1 << bits) - 1:016x}"


def distance(left: str, right: str) -> int:
    return (int(left, 16) ^ int(right, 16)).bit_count()


class RecordingConn:
    """Captures the statement and parameters a selection sent, and answers nothing."""

    def __init__(self):
        self.statements = []
        self.params = []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(str(sql).split()))
        self.params.append(list(params) if params is not None else None)
        return RecordingResult()


class RecordingResult:
    columns = ("id",)

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class SelectionStatementTests(unittest.TestCase):
    """The shape of the read, with no database in the way."""

    def test_an_empty_verdict_adds_no_placeholder(self):
        # A predicate with nothing behind it would ask for one parameter more than the
        # caller passes: the queue would fail on every run before a decision existed.
        conn = RecordingConn()
        face_only.cohort(conn, confirmed_duplicates=[])
        self.assertEqual(len(conn.statements), 1)
        self.assertNotIn("NOT (v.id = ANY(%s))", conn.statements[0])

    def test_a_verdict_is_passed_as_data_and_not_as_a_join(self):
        conn = RecordingConn()
        face_only.cohort(conn, confirmed_duplicates=["synthetic:b", "synthetic:a"])
        self.assertIn("NOT (v.id = ANY(%s))", conn.statements[0])
        self.assertNotIn("video_duplicate_decisions", conn.statements[0])
        self.assertEqual(conn.params[0][-2], ["synthetic:a", "synthetic:b"])

    def test_named_films_are_never_filtered(self):
        conn = RecordingConn()
        face_only.cohort(conn, video_ids=["synthetic:loser"],
                         confirmed_duplicates=["synthetic:loser"])
        self.assertNotIn("NOT (v.id = ANY(%s))", conn.statements[0])
        self.assertIn("v.id = ANY(%s)", conn.statements[0])

    def test_the_backfill_selection_takes_the_same_verdict_as_data(self):
        conn = RecordingConn()
        phash_backfill.candidates(conn, confirmed_duplicates=[])
        self.assertNotIn("AND NOT (v.id = ANY(%s))", conn.statements[0])
        self.assertNotIn("video_duplicate_decisions", conn.statements[0])
        conn = RecordingConn()
        phash_backfill.candidates(conn, confirmed_duplicates=["synthetic:b", "synthetic:a"])
        self.assertIn("AND NOT (v.id = ANY(%s))", conn.statements[0])
        self.assertEqual(conn.params[0][2], ["synthetic:a", "synthetic:b"])

    def test_a_selection_module_never_classifies_material_itself(self):
        # If a queue predicate started to name a relation, it would be a second, quietly
        # diverging answer to ``material_relation``.
        for module in (face_only, phash_backfill):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotIn("classify(", source)
            self.assertNotIn("PHASH_NEAR_DISTANCE", source)
            self.assertIn("material_relation", source)


class EvidenceReadingTests(unittest.TestCase):
    """Only the proof the decision was entitled to record is taken on trust."""

    def test_visual_sequence_evidence_is_the_one_classify_cannot_rederive(self):
        for evidence, expected in (
                (json.dumps({"type": "visual_sequence", "policy": VISUAL_POLICY}), True),
                (json.dumps({"type": "visual_sequence", "policy": "older-policy"}), False),
                (json.dumps({"type": "oshash"}), False),
                (json.dumps({"type": "phash", "distance": 1}), False),
                ("not json at all", False),
                ("", False),
                (None, False)):
            with self.subTest(evidence=evidence):
                self.assertEqual(relation._decision_is_visually_confirmed(evidence), expected)

    def test_a_visual_proof_alone_does_not_make_two_runtimes_one_film(self):
        scene = {"scene_match_source": "tg", "scene_match_external_id": "1"}
        verdict = relation.classify({"duration": 600, **scene}, {"duration": 900, **scene},
                                    visual_confirmed=True)
        self.assertEqual(verdict["relation"], relation.EDITION)


class DuplicateLoserQueueTests(PgTestCase):
    """The real queue, on synthetic films: who is read, who is skipped, and why."""

    def setUp(self):
        super().setUp()
        self.next_id = 0

    def film(self, *, scene=None, phash=None, duration=600, provenance=True,
             title="synthetic film"):
        """One telegram film: fingerprinted, so the face-only route may speak for it."""
        self.next_id += 1
        video_id = f"synthetic:queue:{self.next_id}"
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable,"
                " file_size_bytes, scene_match_source, scene_match_external_id)"
                " VALUES (%s,'telegram',%s,%s,1,55000000,%s,%s)",
                (video_id, title, duration, scene,
                 None if scene is None else f"scene-{scene}"))
            fingerprint = phash if phash is not None else PHASH_POOL[self.next_id % len(PHASH_POOL)]
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                " VALUES (%s,'PHASH',%s) ON CONFLICT DO NOTHING", (video_id, fingerprint))
            if provenance:
                self.conn.execute(
                    "INSERT INTO video_phash_provenance (video_id, fingerprint,"
                    " generator_version, decoder_profile, submitted_by_user_id)"
                    " VALUES (%s,%s,%s,%s,'synthetic')",
                    (video_id, fingerprint, GENERATOR, DECODER_PROFILE))
        return video_id

    def hide(self, loser, keeper, *, evidence="", state="active"):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id,"
                " state, created_at, snapshot, evidence)"
                " VALUES (%s,%s,'synthetic-op',%s,CURRENT_TIMESTAMP,'{}',%s)"
                " ON CONFLICT (loser_id) DO UPDATE SET keeper_id=EXCLUDED.keeper_id,"
                " state=EXCLUDED.state, evidence=EXCLUDED.evidence",
                (loser, keeper, state, evidence))
        return loser

    def pairs(self):
        return {pair["loser_id"]: pair for pair in relation.active_duplicate_pairs(self.conn)}

    def ids(self, **kwargs):
        return [str(row["id"]) for row in face_only.cohort(self.conn, **{"limit": 50, **kwargs})]

    # --- the skip itself ------------------------------------------------------

    def test_the_fixture_fingerprints_are_not_accidental_proof(self):
        # Nothing a fixture happens to share may look like identity proof: two distinct
        # pool values sit outside the near band, so only a pair the test names can match.
        for left in PHASH_POOL:
            for right in PHASH_POOL:
                if left == right:
                    self.assertEqual(distance(left, right), 0)
                else:
                    self.assertGreater(distance(left, right), relation.PHASH_NEAR_DISTANCE)

    def test_identical_material_loser_leaves_the_cohort(self):
        keeper = self.film(scene="shared")
        loser = self.film(scene="shared")
        unique = self.film()
        self.hide(loser, keeper)
        found = self.ids()
        self.assertIn(keeper, found)
        self.assertIn(unique, found)
        self.assertNotIn(loser, found)


    def test_the_limit_is_spent_on_reachable_films(self):
        # The same two batch slots, before and after: unfiltered they download hidden
        # films, filtered they cannot, because the skip runs while the window is cut.
        keeper = self.film(scene="shared")
        hidden = [self.hide(self.film(scene="shared"), keeper) for _ in range(3)]
        self.film()
        found = self.ids(limit=2)
        self.assertEqual(len(found), 2)
        self.assertFalse(set(found) & set(hidden))
        unfiltered = self.ids(limit=2, skip_confirmed_duplicates=False)
        self.assertTrue(set(unfiltered) & set(hidden))
        # And the whole reachable half of the fixture is still on the list.
        self.assertEqual(len(self.ids(skip_confirmed_duplicates=False)), 5)
        self.assertEqual(len(self.ids()), 2)

    def test_an_explicit_video_id_overrides_the_skip(self):
        keeper = self.film(scene="shared")
        loser = self.film(scene="shared")
        self.hide(loser, keeper)
        self.assertNotIn(loser, self.ids())
        self.assertEqual(self.ids(video_ids=[loser]), [loser])

    def test_an_operator_opt_out_restores_the_old_backlog(self):
        keeper = self.film(scene="shared")
        loser = self.film(scene="shared")
        self.hide(loser, keeper)
        self.assertIn(loser, self.ids(skip_confirmed_duplicates=False))

    # --- what must NOT be skipped --------------------------------------------

    def test_a_near_fingerprint_is_not_identical_material(self):
        keeper = self.film(phash="0" * 16)
        loser = self.film(phash=phash_at_distance(6))
        self.hide(loser, keeper)
        self.assertEqual(self.pairs()[loser]["relation"], relation.SIMILAR)
        self.assertIn(loser, self.ids())

    def test_an_identical_fingerprint_at_the_same_runtime_is(self):
        keeper = self.film(phash="0" * 16)
        loser = self.film(phash=phash_at_distance(2))
        self.hide(loser, keeper)
        self.assertEqual(self.pairs()[loser]["relation"], relation.IDENTICAL)
        self.assertNotIn(loser, self.ids())

    def test_a_fingerprint_without_a_current_generation_proves_nothing(self):
        # The loser's fingerprint exists, but no provenance row ties it to the generator
        # the duplicate evidence was collected against, so the pair is unconfirmed.
        keeper = self.film(phash="0" * 16)
        loser = self.film(phash="0" * 16, provenance=False)
        self.hide(loser, keeper)
        self.assertEqual(self.pairs()[loser]["relation"], relation.UNRELATED)
        self.assertIn(loser, self.ids(complete_only=False))

    def test_another_cut_of_the_same_scene_is_kept(self):
        keeper = self.film(scene="shared", duration=600)
        loser = self.film(scene="shared", duration=900)
        self.hide(loser, keeper)
        self.assertEqual(self.pairs()[loser]["relation"], relation.EDITION)
        self.assertIn(loser, self.ids())

    def test_a_quarantined_row_never_stands_for_itself(self):
        film = self.film(scene="shared")
        self.hide(film, film)
        self.assertNotIn(film, self.pairs())
        self.assertIn(film, self.ids())

    def test_a_retired_keeper_qualified_its_losers_again(self):
        keeper = self.film(scene="shared")
        loser = self.film(scene="shared")
        self.hide(loser, keeper)
        self.assertNotIn(loser, self.ids())
        with self.conn:
            self.conn.execute("DELETE FROM videos WHERE id = %s", (keeper,))
        self.assertNotIn(loser, self.pairs())
        self.assertIn(loser, self.ids())

    def test_an_undone_decision_qualified_its_film_again(self):
        keeper = self.film(scene="shared")
        loser = self.film(scene="shared")
        self.hide(loser, keeper)
        self.assertNotIn(loser, self.ids())
        self.hide(loser, keeper, state="undone")
        self.assertIn(loser, self.ids())

    def test_a_merge_repoint_is_read_against_the_surviving_keeper(self):
        # ``_retire_loser_rows`` deletes the middle keeper and points its losers at the
        # surviving one. The pair that matters afterwards is loser/new keeper, and here
        # that pair shares nothing, so the film comes back.
        middle = self.film(scene="shared", phash="0" * 16)
        survivor = self.film(phash="f" * 16)
        loser = self.film(scene="shared", phash="0" * 16)
        self.hide(loser, middle)
        self.hide(middle, survivor)
        self.assertNotIn(loser, self.ids())
        with self.conn:
            self.conn.execute(
                "UPDATE video_duplicate_decisions SET keeper_id = %s"
                " WHERE keeper_id = %s AND state = 'active' AND loser_id <> %s",
                (survivor, middle, survivor))
            self.conn.execute("DELETE FROM videos WHERE id = %s", (middle,))
        pairs = self.pairs()
        self.assertEqual(pairs[loser]["keeper_id"], survivor)
        self.assertEqual(pairs[loser]["relation"], relation.UNRELATED)
        self.assertIn(loser, self.ids())

    # --- reporting ------------------------------------------------------------

    def test_the_plan_names_the_films_it_declined(self):
        keeper = self.film(scene="shared")
        for _ in range(2):
            self.hide(self.film(scene="shared"), keeper)
        self.film()
        plan = face_only.plan(self.conn, limit=50)
        self.assertEqual(plan["duplicate_losers_skipped"], 2)
        self.assertEqual(plan["films_scanned"], 2)
        self.assertEqual(plan["eligible"], 2)

    def test_a_plan_without_duplicates_reports_nothing_extra(self):
        self.film()
        plan = face_only.plan(self.conn, limit=50)
        self.assertEqual(plan.get("duplicate_losers_skipped", 0), 0)
        self.assertEqual(plan["films_scanned"], 1)

    def test_the_plan_stays_aggregates_only(self):
        keeper = self.film(scene="shared")
        loser = self.film(scene="shared")
        self.hide(loser, keeper)
        payload = face_only.aggregates_only(face_only.plan(self.conn, limit=50))
        self.assertEqual(payload["duplicate_losers_skipped"], 1)
        self.assertNotIn("candidates", payload)
        printed = json.dumps(payload, sort_keys=True)
        self.assertNotIn(loser, printed)
        self.assertNotIn("synthetic:", printed)

    def test_relations_are_counted_apart_and_not_lumped_together(self):
        keeper = self.film(scene="shared")
        self.hide(self.film(scene="shared"), keeper)
        near_keeper = self.film(phash="0" * 16)
        self.hide(self.film(phash=phash_at_distance(6)), near_keeper)
        counts = relation.duplicate_relation_counts(self.conn)
        self.assertEqual(counts.get(relation.IDENTICAL), 1)
        self.assertEqual(counts.get(relation.SIMILAR), 1)
        self.assertEqual(len(relation.confirmed_duplicate_loser_ids(self.conn)), 1)

    def test_a_visual_proof_at_the_same_runtime_is_identical(self):
        # The one fact the decision is trusted to carry: a strict visual sequence was
        # confirmed. No fingerprint here points that way, so only the proof can.
        keeper = self.film(duration=600, phash="0" * 16)
        loser = self.film(duration=600, phash="f" * 16)
        self.hide(loser, keeper,
                  evidence=json.dumps({"type": "visual_sequence", "policy": VISUAL_POLICY}))
        self.assertEqual(self.pairs()[loser]["relation"], relation.IDENTICAL)
        self.assertNotIn(loser, self.ids())

    def test_a_visual_proof_on_another_cut_still_is_not_identical(self):
        keeper = self.film(duration=600, phash="0" * 16)
        loser = self.film(duration=900, phash="f" * 16)
        self.hide(loser, keeper,
                  evidence=json.dumps({"type": "visual_sequence", "policy": VISUAL_POLICY}))
        self.assertEqual(self.pairs()[loser]["relation"], relation.UNRELATED)
        self.assertIn(loser, self.ids())

    def test_a_near_phash_beside_a_visual_proof_is_still_not_identical(self):
        keeper = self.film(duration=600, phash="0" * 16)
        loser = self.film(duration=900, phash=phash_at_distance(9))
        self.hide(loser, keeper,
                  evidence=json.dumps({"type": "visual_sequence", "policy": VISUAL_POLICY}))
        self.assertNotEqual(self.pairs()[loser]["relation"], relation.IDENTICAL)
        self.assertIn(loser, self.ids())

    # --- the scheduled route --------------------------------------------------

    def test_the_backfill_selection_skips_the_same_films(self):
        # Nothing here has a current-generation provenance, which is what makes the
        # scheduled route want them at all; identity can only come from the scene.
        keeper = self.film(scene="shared", provenance=False)
        loser = self.film(scene="shared", provenance=False)
        unique = self.film(provenance=False)
        self.hide(loser, keeper)
        planned = [str(film["video_id"]) for film in phash_backfill.candidates(self.conn, limit=10)]
        self.assertIn(keeper, planned)
        self.assertIn(unique, planned)
        self.assertNotIn(loser, planned)
        unfiltered = [str(film["video_id"]) for film in phash_backfill.candidates(
            self.conn, limit=10, skip_confirmed_duplicates=False)]
        self.assertIn(loser, unfiltered)

    def test_the_backfill_plan_reports_the_waste_it_avoided(self):
        keeper = self.film(scene="shared", provenance=False)
        for _ in range(2):
            self.hide(self.film(scene="shared", provenance=False), keeper)
        self.film(provenance=False)
        report = phash_backfill.plan(self.conn, limit=4)
        self.assertEqual(report["duplicate_losers_known"], 2)
        self.assertEqual(report["duplicate_losers_in_window"], 2)
        self.assertEqual(report["films"], 2)

    def tearDown(self):
        self.conn.rollback()
        super().tearDown()


if __name__ == "__main__":
    unittest.main()
