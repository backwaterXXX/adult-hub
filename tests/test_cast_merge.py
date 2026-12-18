"""A merge may add a name to a film; it may never take one away.

The cast is the part of a duplicate merge a person notices. These tests pin the
rule the owner asked for: the surviving film keeps its own names, a duplicate can
only widen the cast, a hand-written list and a rejection are decisions rather than
gaps, and when the sources disagree the merge files one exception instead of
picking a winner.
"""

from __future__ import annotations

import json
import unittest

from common import automation, cast_merge
from common.proposals import apply_proposal, decide_proposal, upsert_proposal
from pg_helper import PgTestCase


def cast(*names: str) -> str:
    return json.dumps(list(names))


class ResolveCastTest(unittest.TestCase):
    """The rule itself, without a database."""

    def test_a_name_the_surviving_film_holds_survives_a_stronger_source(self):
        # The old merge let this source replace the whole list, which lost a name.
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe", "Ada Lovelace"),
            loser_casts=[cast("Ada Lovelace", "Mia Park")])
        self.assertEqual(outcome["cast"], ["Jane Doe", "Ada Lovelace", "Mia Park"])
        self.assertTrue(outcome["sources_disagree"])
        # Nothing was withheld and nobody wrote the cast by hand, so the union is
        # the whole answer: no exception for a person to clear.
        self.assertFalse(outcome["disagreement"])

    def test_a_name_only_the_duplicate_carries_is_appended_in_source_order(self):
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"),
            loser_casts=[cast("Mia Park"), cast("Zoe Kim", "Mia Park")])
        self.assertEqual(outcome["cast"], ["Jane Doe", "Mia Park", "Zoe Kim"])
        self.assertEqual(outcome["added"], ["Mia Park", "Zoe Kim"])
        self.assertFalse(outcome["disagreement"])
        self.assertTrue(outcome["sources_disagree"])

    def test_case_and_spacing_are_not_a_second_name(self):
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane  Doe"), loser_casts=[cast("jane doe", "JANE DOE")])
        self.assertEqual(outcome["cast"], ["Jane  Doe"])
        self.assertEqual(outcome["added"], [])

    def test_a_rejected_name_is_not_appended_and_is_reported(self):
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")],
            rejected=["mia park"])
        self.assertEqual(outcome["cast"], ["Jane Doe"])
        self.assertEqual(outcome["withheld"], ["Mia Park"])
        self.assertIn(cast_merge.REASON_REJECTED_NAME, outcome["reasons"])
        self.assertTrue(outcome["disagreement"])

    def test_a_hand_written_cast_is_the_base_and_is_never_shortened(self):
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Ada Lovelace"), loser_casts=[cast("Jane Doe")],
            override_cast=cast("Ada Lovelace", "Zoe Kim"))
        self.assertEqual(outcome["cast"], ["Ada Lovelace", "Zoe Kim", "Jane Doe"])
        self.assertIn(cast_merge.REASON_MANUAL_CORRECTION, outcome["reasons"])
        self.assertTrue(outcome["disagreement"])

    def test_an_empty_cast_takes_the_duplicate_cast_without_a_conflict(self):
        outcome = cast_merge.resolve_cast(keeper_cast=None, loser_casts=[cast("Jane Doe")])
        self.assertEqual(outcome["cast"], ["Jane Doe"])
        self.assertFalse(outcome["disagreement"])
        self.assertIsNone(outcome["reason"])

    def test_no_cast_anywhere_writes_nothing(self):
        outcome = cast_merge.resolve_cast(keeper_cast=None, loser_casts=[None, ""])
        self.assertEqual(outcome["cast"], [])
        self.assertFalse(outcome["disagreement"])

    def test_the_provenance_of_every_name_is_reported(self):
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")],
            override_cast=cast("Zoe Kim"))
        self.assertEqual(outcome["origins"][cast_merge.flatten_name("Jane Doe")], "keeper")
        self.assertEqual(outcome["origins"][cast_merge.flatten_name("Zoe Kim")], "manual")
        self.assertEqual(outcome["origins"][cast_merge.flatten_name("Mia Park")], "duplicate")


class _Fixture(PgTestCase):
    """A minimal film, its hand-written cast and its rejected names."""

    def video(self, video_id: str = "test:keeper", performers=None) -> str:
        columns = {"id": video_id, "provider": "test", "title": "Film One"}
        if performers is not None:
            columns["performers"] = cast(*performers)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (" + ", ".join(columns) + ")"
                " VALUES (" + ", ".join(["%s"] * len(columns)) + ")",
                tuple(columns.values()))
        return video_id

    def reject_cast(self, video_id: str, name: str) -> None:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id=video_id,
                payload={"performer_name": name}, claim={"performer": name})
            decide_proposal(self.conn, created["proposal_id"], status="rejected", actor="konrad")

    def write_override(self, video_id: str, performers: list[str]) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision)"
                " VALUES (%s, %s, 1)", (video_id, json.dumps({"performers": performers})))


class CastMergeDatabaseTest(_Fixture):
    def test_a_rejection_for_this_film_is_read_and_others_are_ignored(self):
        self.video("test:keeper")
        other = self.video("test:other")
        self.reject_cast("test:keeper", "Mia Park")
        self.reject_cast(other, "Zoe Kim")
        self.assertEqual(cast_merge.rejected_names(self.conn, "test:keeper"), ["Mia Park"])

    def test_a_hand_written_cast_is_read_from_the_override(self):
        self.video("test:keeper")
        self.assertIsNone(cast_merge.manual_cast(self.conn, "test:keeper"))
        self.write_override("test:keeper", ["Ada Lovelace"])
        self.assertEqual(cast_merge.manual_cast(self.conn, "test:keeper"), ["Ada Lovelace"])

    def test_one_exception_is_filed_for_one_merge(self):
        self.video("test:keeper", ["Jane Doe"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")])
        with self.conn:
            first = cast_merge.file_exception(self.conn, "test:keeper",
                                              loser_ids=["test:one", "test:two"],
                                              outcome=outcome)
            second = cast_merge.file_exception(self.conn, "test:keeper",
                                               loser_ids=["test:two", "test:one"],
                                               outcome=outcome)
        rows = self.conn.execute(
            "SELECT proposal_id, kind, status FROM video_proposals").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], cast_merge.EXCEPTION_KIND)
        self.assertEqual(str(rows[0][0]), str(first["proposal_id"]))
        self.assertEqual(str(rows[0][0]), str(second["proposal_id"]))

    def test_an_exception_a_person_rejected_is_not_filed_again(self):
        self.video("test:keeper", ["Jane Doe"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")])
        with self.conn:
            created = cast_merge.file_exception(self.conn, "test:keeper",
                                                loser_ids=["test:one"], outcome=outcome)
            decide_proposal(self.conn, created["proposal_id"], status="rejected", actor="konrad")
            again = cast_merge.file_exception(self.conn, "test:keeper",
                                              loser_ids=["test:one"], outcome=outcome)
        self.assertTrue(again.get("suppressed"))
        self.assertEqual(again["proposal_id"], created["proposal_id"])

    def test_a_safe_exception_is_archived_as_policy_history_and_writes_nothing(self):
        self.video("test:keeper", ["Jane Doe"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")])
        with self.conn:
            created = cast_merge.file_exception(self.conn, "test:keeper",
                                                loser_ids=["test:one"], outcome=outcome)
            report = automation.run(self.conn)
        status = self.conn.execute(
            "SELECT status FROM video_proposals WHERE proposal_id = %s",
            (created["proposal_id"],)).fetchone()
        self.assertEqual(status[0], "skipped")
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(report["auto_applied"], 0)
        decision = self.conn.execute(
            "SELECT rule_id, decision, details FROM automation_decisions").fetchone()
        self.assertEqual(decision[0], "review.cast_conflict")
        self.assertEqual(decision[1], "review")
        details = decision[2] if isinstance(decision[2], dict) else json.loads(decision[2])
        self.assertEqual(details["conflict"], "true")
        cast_now = self.conn.execute("SELECT performers FROM videos WHERE id = 'test:keeper'"
                                    ).fetchone()[0]
        self.assertEqual(json.loads(cast_now), ["Jane Doe"])

    def test_approval_adds_the_duplicate_names_and_keeps_the_existing_order(self):
        self.video("test:keeper", ["Ada Lovelace", "Jane Doe"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Ada Lovelace", "Jane Doe"), loser_casts=[cast("Mia Park")])
        with self.conn:
            created = cast_merge.file_exception(self.conn, "test:keeper",
                                                loser_ids=["test:one"], outcome=outcome)
            decide_proposal(self.conn, created["proposal_id"], status="approved", actor="konrad")
            result = apply_proposal(self.conn, created["proposal_id"], actor="konrad")
        self.assertTrue(result["changed"])
        self.assertEqual(result["added"], ["Mia Park"])
        stored = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:keeper'").fetchone()[0]
        self.assertEqual(json.loads(stored), ["Ada Lovelace", "Jane Doe", "Mia Park"])

    def test_approval_extends_a_hand_written_cast_list_too(self):
        self.video("test:keeper", ["Ada Lovelace"])
        self.write_override("test:keeper", ["Ada Lovelace"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Ada Lovelace"), loser_casts=[cast("Mia Park")],
            override_cast=cast("Ada Lovelace"))
        with self.conn:
            created = cast_merge.file_exception(self.conn, "test:keeper",
                                                loser_ids=["test:one"], outcome=outcome)
            decide_proposal(self.conn, created["proposal_id"], status="approved", actor="konrad")
            result = apply_proposal(self.conn, created["proposal_id"], actor="konrad")
        self.assertEqual(result["manual_cast_extended"], ["Mia Park"])
        fields, revision = self.conn.execute(
            "SELECT fields, revision FROM video_metadata_overrides WHERE video_id = 'test:keeper'"
        ).fetchone()
        fields = fields if isinstance(fields, dict) else json.loads(fields)
        self.assertEqual(fields["performers"], ["Ada Lovelace", "Mia Park"])
        self.assertEqual(revision, 2)

    def test_applying_twice_changes_nothing_the_second_time(self):
        self.video("test:keeper", ["Jane Doe"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")])
        with self.conn:
            created = cast_merge.file_exception(self.conn, "test:keeper",
                                                loser_ids=["test:one"], outcome=outcome)
            decide_proposal(self.conn, created["proposal_id"], status="approved", actor="konrad")
            apply_proposal(self.conn, created["proposal_id"], actor="konrad")
            second = apply_proposal(self.conn, created["proposal_id"], actor="konrad")
        self.assertEqual(second["reason"], "already_applied")
        stored = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:keeper'").fetchone()[0]
        self.assertEqual(json.loads(stored), ["Jane Doe", "Mia Park"])


class LaterEditTest(_Fixture):
    """What happens when somebody edits the film after the merge wrote it."""

    def test_the_writer_recomputes_the_cast_instead_of_replaying_the_payload(self):
        self.video("test:keeper", ["Jane Doe"])
        outcome = cast_merge.resolve_cast(
            keeper_cast=cast("Jane Doe"), loser_casts=[cast("Mia Park")])
        with self.conn:
            created = cast_merge.file_exception(self.conn, "test:keeper",
                                                loser_ids=["test:one"], outcome=outcome)
            decide_proposal(self.conn, created["proposal_id"], status="approved", actor="konrad")
        # Somebody adds a name while the exception is waiting to be applied.
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = %s WHERE id = 'test:keeper'",
                (cast("Jane Doe", "Zoe Kim"),))
        with self.conn:
            result = apply_proposal(self.conn, created["proposal_id"], actor="konrad")

        stored = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:keeper'").fetchone()[0]
        self.assertEqual(json.loads(stored), ["Jane Doe", "Zoe Kim", "Mia Park"])
        self.assertEqual(result["added"], ["Mia Park"])

    def keeper_state(self, video_id: str = "test:keeper") -> dict:
        from common import db as hub_db

        row = self.conn.execute("SELECT * FROM videos WHERE id = %s", (video_id,)).fetchone()
        columns = hub_db.table_columns(self.conn, "videos")
        return hub_db.writable_row_dict(self.conn, "videos", row, columns)

    def merge_snapshots(self, after_names: list[str]) -> tuple[dict, dict]:
        after = dict(self.keeper_state())
        after["performers"] = cast(*after_names)
        before = dict(after)
        before["performers"] = cast("Jane Doe")
        return before, after

    def test_the_merge_undo_leaves_a_later_manual_cast_alone(self):
        from sync.duplicate_job_undo import _restore_keeper_video_fields

        # The merge left Jane Doe and Mia Park; a person then removed Mia Park.
        self.video("test:keeper", ["Jane Doe"])
        before, after = self.merge_snapshots(["Jane Doe", "Mia Park"])
        current = self.keeper_state()
        with self.conn:
            _restore_keeper_video_fields(self.conn, "test:keeper", current, before, after)

        stored = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:keeper'").fetchone()[0]
        # The film no longer holds what the merge left, so the undo wrote nothing.
        self.assertEqual(json.loads(stored), ["Jane Doe"])

    def test_the_merge_undo_restores_the_cast_when_nothing_moved(self):
        from sync.duplicate_job_undo import _restore_keeper_video_fields

        self.video("test:keeper", ["Jane Doe", "Mia Park"])
        before, after = self.merge_snapshots(["Jane Doe", "Mia Park"])
        current = self.keeper_state()
        with self.conn:
            _restore_keeper_video_fields(self.conn, "test:keeper", current, before, after)

        stored = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:keeper'").fetchone()[0]
        self.assertEqual(json.loads(stored), ["Jane Doe"])


class MergeKeeperTest(_Fixture):
    """The duplicate merge itself: the keeper keeps its cast, the pair gets one exception."""

    def merge(self, keeper_fields, candidates, overrides=()):
        from sync.duplicate_job_merge import (
            _KeeperMerge,
            _apply_list_override_winners,
            _resolve_merged_cast,
        )

        keeper = self.video("test:keeper", keeper_fields.get("performers"))
        if overrides:
            self.write_override("test:keeper", list(overrides))
        merge = _KeeperMerge(self.conn, keeper)
        merge.merged_override_fields = dict(merge.override_fields)
        merge.performer_candidates = list(candidates)
        if overrides:
            merge.list_override_candidates["performers"] = [(5.0, True, json.dumps(list(overrides)))]
        _apply_list_override_winners(merge)
        return merge, _resolve_merged_cast(self.conn, merge, keeper)

    def test_a_fingerprint_source_no_longer_replaces_the_surviving_cast(self):
        _merge, resolved = self.merge(
            {"performers": ["Jane Doe", "Ada Lovelace"]},
            [(100, 1, False, ["Mia Park"]), (10, 2, True, ["Jane Doe", "Ada Lovelace"])])
        self.assertEqual(resolved["cast"], ["Jane Doe", "Ada Lovelace", "Mia Park"])
        self.assertTrue(resolved["sources_disagree"])
        self.assertFalse(resolved["disagreement"])

    def test_an_empty_surviving_cast_is_filled_without_an_exception(self):
        _merge, resolved = self.merge({}, [(100, 1, False, ["Mia Park"])])
        self.assertEqual(resolved["cast"], ["Mia Park"])
        self.assertFalse(resolved["disagreement"])

    def test_the_surviving_films_hand_written_cast_beats_the_duplicates(self):
        merge, resolved = self.merge(
            {"performers": ["Jane Doe"]}, [(100, 1, False, ["Mia Park"])],
            overrides=["Jane Doe"])
        self.assertTrue(merge.performers_override_from_keeper)
        self.assertEqual(resolved["cast"], ["Jane Doe", "Mia Park"])
        self.assertTrue(resolved["disagreement"])
        self.assertEqual(resolved["reason"], cast_merge.REASON_MANUAL_CORRECTION)

    def test_a_duplicate_override_cannot_replace_a_hand_written_cast(self):
        merge, _resolved = self.merge(
            {"performers": ["Jane Doe"]},
            [(100, 1, False, ["Mia Park"]), (1, 1, True, ["Jane Doe"])],
            overrides=["Jane Doe"])
        merge.list_override_candidates["performers"] = [
            (9.0, False, json.dumps(["Mia Park"])), (5.0, True, json.dumps(["Jane Doe"]))]
        from sync.duplicate_job_merge import _apply_list_override_winners
        _apply_list_override_winners(merge)
        self.assertEqual(merge.merged_override_fields.get("performers", ["Jane Doe"]),
                         ["Jane Doe"])
        self.assertEqual(merge.performers_override, ["Jane Doe"])


if __name__ == "__main__":
    unittest.main()
