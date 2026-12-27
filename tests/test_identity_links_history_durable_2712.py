"""Durability regressions for the IDS decision history (idshist-r5-2712).

B2 of ``raport-revrc2-r4-2712`` was that a row's ``note`` chain folded its own past: past a fixed
4000-character bound the oldest events were replaced by a count, and the actor, the reason and the
instant of every folded decision were gone for good. That chain is the audit trail of a manual
identity decision - the only trail that survives the next decision - and folding it was wrong
whatever ``FACE_CAST_AUTO_MODE`` says, because retract and reinstate are operator calls.

The rules pinned here are the ones the fix has to keep:

* a chain grows and is never shortened: every event keeps its actor, its reason, the instant the
  database stamped on it, its position in the sequence and the mark naming which decision it was;
* nothing is invented: a chain that already lost events to the folding build keeps its marker and
  reports itself incomplete, and the decisions that follow are appended to it whole;
* a history the row cannot hold refuses the *whole* decision - the pair keeps its status and its
  chain - instead of writing a shorter one, and the operator's CLI rolls back and reports a refusal
  rather than committing half a decision;
* the bound is the column's own, discovered from that database's catalog (``text`` as migration
  0057 created it, a declared length or a length CHECK if a deployment narrowed it), stated in
  characters *and* octets so a non-Latin history is neither clipped nor refused for bytes it has
  room for;
* one input stays bounded (one actor name, one reason) while the record of many inputs does not;
* AUTO being off changes none of this, and no path here writes a cast decision.

Offline cases drive :class:`tests.test_identity_links_night_2612.LinkTableConn`, the fake connection
that applies exactly the predicates the module states; the PostgreSQL cases run the same rules
against a real disposable database built from the managed schema, with the cast flags pinned off.
Synthetic fixtures only: no catalogue row, provider id, name or reason from any deployment appears.
"""

from __future__ import annotations

import io
import json
import os
import re
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from common import db
from common import performer_identity_links as links
from common.performer_identity_links import (
    IdentityHistoryError,
    POLARITY_SUPPORTS,
    STATUS_CONFIRMED,
    STATUS_PROPOSED,
    STATUS_RETRACTED,
    confirm_link,
    record_assertions,
    reinstate_link,
    retract_link,
)

from tests.pg_helper import PgTestCase
from tests.test_identity_links_night_2612 import (
    ALICE,
    TWIN,
    Cursor,
    LinkTableConn,
    claim,
)

LONG_REASON = "powód cofnięcia identyfikujący parę oraz kampanię przeglądów" * 2
STAMPED = re.compile(r" at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}(:?\d{2})?)$")
# The shipped defaults of the cast flags: an operator decision has to be durable with AUTO off.
CAST_FLAGS_OFF = {"FACE_CAST_AUTO_MODE": "off", "FACE_CAST_AUTO_APPLY_ENABLED": "false",
                  "FACE_CAST_IDENTITY_LINK_EVIDENCE": "false"}
# One round of retract+reinstate is roughly 350 characters, so 12 rounds stay under the old
# bound and 25 rounds cross it - the difference the tests are about.
UNDER_BOUND, OVER_BOUND = 8, 25


def decisions(conn, rounds, *, actor="reviewer", reason=LONG_REASON):
    """Retract and reinstate one reading ``rounds`` times, oldest decision first."""
    for index in range(rounds):
        retract_link(conn, ALICE, TWIN, actor=f"{actor}-{index}", reason=reason, dry_run=False)
        reinstate_link(conn, ALICE, TWIN, actor=f"{actor}-undo-{index}",
                       reason=f"reversal {index}: {reason}", dry_run=False)


def width_after(conn, event):
    """(characters, octets) the column needs for the chain that ``event`` would produce."""
    chain = links._append_note(conn.rows[0]["note"], event)
    return (len(chain) + links.NOTE_STAMP_CHARS,
            len(chain.encode("utf-8")) + links.NOTE_STAMP_CHARS)


class Measured:
    """One next decision, and exactly how wide it makes the row that carries it."""

    def __init__(self, conn, actor="late", reason="z" * 60):
        self.actor, self.reason = actor, reason
        self.event = f"{links.RETRACTION_MARK} {actor}: {reason}"
        self.chars, self.octets = width_after(conn, self.event)


class ChainNeverShortensTest(unittest.TestCase):
    """The whole point of the chain is that every decision stays readable."""

    def test_a_history_past_the_old_bound_keeps_actor_reason_instant_and_order(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        decisions(conn, OVER_BOUND)

        note = conn.rows[0]["note"]
        events = links._events(note)
        self.assertGreater(len(note), 4000, "the bound that used to fold events is crossed")
        self.assertEqual(len(events), OVER_BOUND * 2,
                         "one event per decision, none folded into a count")
        self.assertNotIn("folded", note, "this build never writes a fold marker")
        for index in range(OVER_BOUND):  # position in the chain is the chronology, so it is checked
            self.assertIn(f"retracted by reviewer-{index}: {LONG_REASON}", events[index * 2])
            self.assertIn(f"reinstated by reviewer-undo-{index}: reversal {index}",
                          events[index * 2 + 1])
        self.assertTrue(all(STAMPED.search(event) for event in events),
                        "every event carries the instant that wrote it")

    def test_the_oldest_decision_survives_and_still_names_its_actor(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        decisions(conn, OVER_BOUND, actor="the-first-one", reason="misread payload")

        events = links._events(conn.rows[0]["note"])
        self.assertGreater(len(links.NOTE_JOIN.join(events)), 4000)
        self.assertEqual(len(events), OVER_BOUND * 2)
        self.assertTrue(events[0].startswith("retracted by the-first-one-0: misread payload"),
                        events[0])
        self.assertIn("reinstated by the-first-one-undo-24", events[-1])

    def test_a_unicode_history_is_stored_as_written_and_stays_one_event_per_decision(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        reason = "この二人は同一人物 · مع same ‍person · 🎬 „Zażół”"
        operators = ("renata", "iván", "josé", "joão", "미영", "λina")
        for actor in operators:
            retract_link(conn, ALICE, TWIN, actor=actor, reason=reason, dry_run=False)
            reinstate_link(conn, ALICE, TWIN, actor=f"{actor}-undo", reason=reason,
                           dry_run=False)

        events = links._events(conn.rows[0]["note"])
        self.assertEqual(len(events), 2 * len(operators))
        self.assertTrue(all(STAMPED.search(event) for event in events), events)
        for position, actor in enumerate(operators):
            self.assertTrue(events[2 * position].startswith(f"retracted by {actor}: {reason}"),
                            events[2 * position])  # the name survived, in its event, in order
        self.assertGreater(sum(len(event.encode("utf-8")) for event in events),
                           sum(len(event) for event in events),
                           "the chain is multi-byte, so a byte bound is not a character bound")

    def test_a_pipe_inside_one_input_stays_inside_one_event(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        retract_link(conn, ALICE, TWIN, actor="a|b", reason="one | two | three", dry_run=False)
        first = links._events(conn.rows[0]["note"])[0]
        self.assertEqual(first, "retracted by a\u00a6b: one \u00a6 two \u00a6 three"
                               f" at {conn.rows[0]['retracted_at']}")
        reinstate_link(conn, ALICE, TWIN, actor="a|b", reason="two | one", dry_run=False)
        decisions(conn, OVER_BOUND)

        events = links._events(conn.rows[0]["note"])
        self.assertEqual(len(events), 2 + 2 * OVER_BOUND,
                         "a quoted pipe must not read as two decisions")
        self.assertEqual(events[0], first, "the quoted event stayed one event, whole and in place")
        self.assertNotIn("|", events[1], events[1])

    def test_one_input_stays_bounded_while_the_record_of_many_does_not(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        retract_link(conn, ALICE, TWIN, actor="x" * 400, reason="y" * 4000, dry_run=False)

        first = links._events(conn.rows[0]["note"])[0]
        self.assertLessEqual(len(first), links.ACTOR_LIMIT + links.REASON_LIMIT + 80,
                             "one actor name and one reason keep their own limits")
        self.assertIn("x" * links.ACTOR_LIMIT, first)
        self.assertNotIn("y" * (links.REASON_LIMIT + 1), first)
        self.assertEqual(conn.rows[0]["actor"], "x" * links.ACTOR_LIMIT)

        decisions(conn, 20)
        self.assertGreater(sum(len(event) for event in links._events(conn.rows[0]["note"])), 4000,
                           "the record of many bounded inputs is not itself capped")


class LegacyFoldedChainsStayHonestTest(unittest.TestCase):
    """What the folding build destroyed stays destroyed, and the row keeps saying so."""

    def test_a_folded_chain_keeps_its_marker_and_grows_whole_from_there(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        conn.rows[0]["note"] = ("[9 older events folded] | retracted by early at "
                                "2025-12-01T00:00:00+00")
        decisions(conn, OVER_BOUND)

        events = links._events(conn.rows[0]["note"])
        self.assertEqual(events[0], "[9 older events folded]",
                         "the loss stays stated instead of a gap reading as a whole past")
        self.assertIn("retracted by early", events[1])
        self.assertEqual(len(events), 2 + 2 * OVER_BOUND)
        self.assertGreater(len(links.NOTE_JOIN.join(events)), 4000)

    def test_a_folded_chain_still_decides_from_what_it_actually_shows(self):
        # A withdrawal is consumed by the reversal event on its own row, so a chain that lost
        # events must keep blocking rather than read as a withdrawal nobody overruled.
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED, origin_key="merge-7")
        conn.rows[0]["note"] = ("[4 older events folded] | retracted by early at "
                                "2025-12-01T00:00:00+00")

        blocked = confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=False)
        self.assertEqual((blocked["candidates"], blocked["confirmed"],
                          blocked["standing_retractions"]), (1, 0, 1))

        reversal = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong veto",
                                  dry_run=False)
        self.assertEqual((reversal["reinstated"], reversal["reversal_mode"],
                          reversal["history_incomplete"], reversal["history_events"]),
                         (1, "recorded-on-retracted-row", 4, 3))
        self.assertEqual(links._events(conn.rows[0]["note"])[0], "[4 older events folded]")
        self.assertEqual(links._events(conn.rows[1]["note"]), [],
                         "the reversal is written where it is true, not on the live claim")
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=False)
                         ["confirmed"], 1)

    def test_a_replay_leaves_the_history_of_a_retired_claim_alone(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED,
                  origin_table="performer_merge_journal", origin_key="merge-7")
        conn.rows[0]["note"] = ("[2 older events folded] | retracted by early at "
                                "2025-12-01T00:00:00+00")
        before = conn.rows[0]["note"]

        replay = record_assertions(conn, [claim()], actor="acquirer", dry_run=False)
        self.assertEqual((replay["written"], replay["operator_retired"]), (0, 1))
        self.assertEqual(conn.rows[0]["note"], before, "an acquisition appends no decision")


class ColumnBoundsRefuseInsteadOfLosingTest(unittest.TestCase):
    """A chain the column cannot hold is a refused decision, never a clipped one."""

    def fixture(self, *, column="text", checks="", rounds=UNDER_BOUND):
        conn = LinkTableConn(note_column=column, note_checks=checks)
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        decisions(conn, rounds)
        self.assertLess(len(conn.rows[0]["note"]), 4000, "the fixture stays under the old bound")
        return conn

    def test_a_column_with_room_for_the_decision_writes_the_whole_chain(self):
        conn = self.fixture(column="character varying(9000)")
        probe = Measured(conn)
        result = retract_link(conn, ALICE, TWIN, actor=probe.actor, reason=probe.reason,
                              dry_run=False)

        self.assertEqual(result["retracted"], 1)
        self.assertEqual(result["history_events"], len(links._events(conn.rows[0]["note"])))
        self.assertIn(probe.reason, links._events(conn.rows[0]["note"])[-1])

    def test_a_narrower_character_column_refuses_and_changes_nothing(self):
        conn = self.fixture(column="character varying(9000)")
        probe = Measured(conn)
        conn.note_column = f"character varying({probe.chars - 1})"
        before, status = conn.rows[0]["note"], conn.rows[0]["status"]

        with self.assertRaises(IdentityHistoryError) as raised:
            retract_link(conn, ALICE, TWIN, actor=probe.actor, reason=probe.reason,
                         dry_run=False)
        self.assertIn(f"at most {probe.chars - 1} characters", str(raised.exception))
        self.assertEqual((conn.rows[0]["note"], conn.rows[0]["status"]), (before, status))

    def test_a_length_check_refuses_at_its_bound_and_only_there(self):
        conn = self.fixture(checks="CHECK ((char_length(note) <= 9000))")
        probe = Measured(conn)
        conn.note_checks = f"CHECK ((char_length(note) <= {probe.chars - 1}))"
        with self.assertRaises(IdentityHistoryError) as raised:
            retract_link(conn, ALICE, TWIN, actor=probe.actor, reason=probe.reason,
                         dry_run=False)
        self.assertIn("characters", str(raised.exception))

        # the identical decision one character wider is written, CHECK and all
        room = self.fixture(checks="CHECK ((length(note) >= 0 AND char_length(note) <= 9000))")
        wide = Measured(room)
        room.note_checks = f"CHECK ((length(note) >= 0 AND char_length(note) <= {wide.chars}))"
        self.assertEqual(retract_link(room, ALICE, TWIN, actor=wide.actor, reason=wide.reason,
                                      dry_run=False)["retracted"], 1)

    def test_an_octet_check_refuses_bytes_a_character_check_would_allow(self):
        conn = self.fixture(checks="CHECK ((octet_length(note) <= 9000))")
        probe = Measured(conn, reason="żółw" * 15)
        conn.note_checks = f"CHECK ((octet_length(note) <= {probe.octets - 1}))"
        with self.assertRaises(IdentityHistoryError) as raised:
            retract_link(conn, ALICE, TWIN, actor=probe.actor, reason=probe.reason,
                         dry_run=False)
        self.assertIn("octets", str(raised.exception))

        # the same decision fits a character bound of the very same number: four octets per glyph
        fits = self.fixture(checks=f"CHECK ((char_length(note) <= {probe.octets - 1}))")
        self.assertEqual(retract_link(fits, ALICE, TWIN, actor=probe.actor, reason=probe.reason,
                                      dry_run=False)["retracted"], 1)

    def test_both_reversal_modes_refuse_before_touching_either_row(self):
        for mode, with_live in (("claim-restored", False), ("recorded-on-retracted-row", True)):
            conn = LinkTableConn(note_column="character varying(70)")
            conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")
            if with_live:
                # a live claim carrying the reading puts the reversal on the retired row instead
                conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED, origin_key="merge-7")
            conn.rows[0]["note"] = "retracted by first: veto at 2025-12-01T00:00:00+00"
            before = [dict(row) for row in conn.rows]

            with self.assertRaises(IdentityHistoryError, msg=mode):
                reinstate_link(conn, ALICE, TWIN, actor="lead", reason="the veto was wrong",
                               dry_run=False)
            self.assertEqual(conn.rows, before, mode)

    def test_a_column_this_probe_cannot_read_is_verified_after_the_write(self):
        # No catalog answer is no known bound, so the write is attempted and the stored row is
        # read back: a column that clips without complaining is refused all the same, and the
        # caller's rollback is what puts the row back - pinned on PostgreSQL by
        # :meth:`HistoryDurabilityOnPostgres.test_a_narrowed_column_leaves_the_pair_untouched`.
        conn = ClipToMarkerConn(LinkTableConn())
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        conn.inner.rows[0]["note"] = "retracted by early: an older veto at 2025-12-01T00:00:00+00"
        with self.assertRaises(IdentityHistoryError) as raised:
            retract_link(conn, ALICE, TWIN, actor="first", reason="a" * 30, dry_run=False)
        self.assertIn("stored 1 of 2 decision events", str(raised.exception))


class ClipToMarkerConn:
    """A table that answers no catalog probe and clips the history it is handed."""

    def __init__(self, inner):
        self.inner = inner

    def execute(self, sql, params=()):
        if "pg_attribute" in sql:
            return Cursor([])  # the probe sees nothing: no declared type, no CHECK, no promise
        rows = self.inner.execute(sql, params)
        if sql.strip().upper().startswith("UPDATE"):
            for row in self.inner.rows:  # what a silent clip looks like from the outside
                row["note"] = links.NOTE_JOIN.join(links._events(row["note"])[:1])
        return rows

    def seed(self, *args, **kwargs):
        self.inner.seed(*args, **kwargs)


class CliConn(LinkTableConn):
    """The fake table, with the operator CLI's transaction decisions recorded."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.transactions = []

    def commit(self):
        self.transactions.append("commit")

    def rollback(self):
        self.transactions.append("rollback")


class OperatorSurfaceKeepsTheWholeHistoryTest(unittest.TestCase):
    """The CLI an operator runs refuses a lost history instead of committing it."""

    def run_cli(self, conn, argv):
        from scripts.performer_identity_links import main

        with patch.object(db, "connect", return_value=conn):
            with redirect_stdout(io.StringIO()) as out:
                code = main(["--db-url", "postgres://synthetic/unused"] + argv)
        return code, json.loads(out.getvalue())

    def test_a_long_manual_history_is_written_and_reported_whole(self):
        conn = CliConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        decisions(conn, OVER_BOUND)

        code, data = self.run_cli(conn, ["retract", "--left", ALICE, "--right", TWIN,
                                         "--actor", "lead", "--reason", "still wrong",
                                         "--apply"])
        self.assertEqual(code, 0)
        self.assertEqual((data["retracted"], data["history_events"],
                          data["history_incomplete"]), (1, 1 + 2 * OVER_BOUND, 0))
        self.assertGreater(len(conn.rows[0]["note"]), 4000)
        self.assertEqual(conn.transactions, ["commit"])

    def test_a_refused_manual_decision_is_rolled_back_and_reported_as_an_error(self):
        conn = CliConn(note_column="character varying(9000)")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        decisions(conn, 9)
        probe = Measured(conn)
        conn.note_column = f"character varying({probe.chars - 1})"
        before = (conn.rows[0]["note"], conn.rows[0]["status"], conn.rows[0]["actor"])

        code, data = self.run_cli(conn, ["retract", "--left", ALICE, "--right", TWIN,
                                         "--actor", "lead", "--reason", probe.reason,
                                         "--apply"])
        self.assertEqual(code, 2, "a report and a code, not a traceback")
        self.assertIn("performer_identity_links.note", data["error"])
        self.assertIn("refusing to write a history", data["error"])
        self.assertEqual(conn.transactions, ["rollback"], "nothing of it is committed")
        self.assertEqual((conn.rows[0]["note"], conn.rows[0]["status"], conn.rows[0]["actor"]),
                         before, "the refused decision changed nothing the operator can read")


class HistoryDurabilityOnPostgresTest(PgTestCase):
    """The same chain on the real column: PostgreSQL stamps, stores and refuses for itself."""

    @classmethod
    def setUpClass(cls):
        # An operator decision must not depend on the AUTO mode, so the whole class runs with the
        # cast flags pinned off and no cast writer in sight.
        flags = patch.dict(os.environ, CAST_FLAGS_OFF)
        flags.start()
        cls.addClassCleanup(flags.stop)
        super().setUpClass()

    def acquire(self, origin_key="merge-7"):
        record_assertions(self.conn, [claim(origin_key=origin_key)], actor="acquirer",
                          dry_run=False)
        self.conn.commit()

    def notes(self):
        """This pair's decision chains, keyed by the provenance that made each row."""
        rows = self.conn.execute(
            "SELECT origin_key, note FROM performer_identity_links ORDER BY link_id").fetchall()
        self.conn.commit()  # release the snapshot, so no other session waits on this one
        return {str(row[0]): str(row[1]) for row in rows}

    def setUp(self):
        super().setUp()
        # Sessions this class had to open again after changing the history column underneath them.
        self.extra_sessions = []
        self.addCleanup(self.close_extra_sessions)

    def close_extra_sessions(self):
        for session in self.extra_sessions:
            session.close()

    def alter_note_column(self, declaration):
        """Re-declare the history column, then start a clean session.

        A driver caches the statements it prepared for a column whose type just changed, so the
        session that ran the ALTER is not the session a deployment would decide in. Closing and
        reconnecting is both the honest shape and the only way to keep the read paths working.
        """
        self.conn.rollback()
        self.conn.execute(f"ALTER TABLE performer_identity_links ALTER COLUMN note"
                          f" TYPE {declaration}")
        self.conn.commit()
        self.conn.close()
        self.conn = db.connect(self.db_url)
        self.extra_sessions.append(self.conn)

    def narrow_note_column(self, chars):
        """Narrow the history column the way a deployment might, and promise to undo it.

        PostgreSQL refuses a narrowing that would clip a stored value, so the fixture narrows a
        chain that still fits and lets the *next* decision be the one that does not. Undoing it is
        cleanup because the managed schema the rest of the suite reads has to stay as migration
        0057 made it: unbounded ``text``.
        """
        self.alter_note_column(f"character varying({int(chars)})")
        self.addCleanup(self.reset_note_column)

    def reset_note_column(self):
        self.alter_note_column("text")

    def test_the_managed_history_column_is_text_and_binds_nothing_to_it(self):
        # The fix deliberately ships no migration, which is safe only while the real column is
        # unbounded text. Read that from the catalog of a database built from the managed schema.
        declared, checks = self.conn.execute(
            links.NOTE_CAPACITY_SQL, ("public.performer_identity_links", "note")).fetchone()
        self.conn.commit()
        self.assertEqual(declared, "text")
        self.assertEqual([check for check in checks.split(" AND ") if "note" in check], [])
        self.assertEqual(links._note_capacity(self.conn),
                         (links.PG_OCTET_LIMIT, links.PG_OCTET_LIMIT))

    def test_a_manual_chain_past_the_old_bound_is_stored_whole_with_auto_off(self):
        self.assertEqual(os.environ["FACE_CAST_AUTO_MODE"], "off")
        self.acquire()
        decisions(self.conn, OVER_BOUND)
        self.conn.commit()

        note = self.notes()["merge-7"]
        events = links._events(note)
        self.assertGreater(len(note), 4000)
        self.assertEqual(len(events), 2 * OVER_BOUND)
        self.assertNotIn("folded", note)
        for index in range(OVER_BOUND):
            self.assertIn(f"retracted by reviewer-{index}: {LONG_REASON}", events[index * 2])
            self.assertTrue(STAMPED.search(events[index * 2]), events[index * 2])
        # the instants the server stamped are non-decreasing, so the chain carries its chronology
        instants = [event.rsplit(" at ", 1)[1] for event in events]
        self.assertEqual(instants, sorted(instants), instants)

        state = self.conn.execute("SELECT status, count(*) FROM performer_identity_links"
                                  " GROUP BY status").fetchall()
        self.conn.commit()
        self.assertEqual([tuple(row) for row in state], [(STATUS_PROPOSED, 1)])

    def test_unicode_reasons_round_trip_through_the_column_byte_for_byte(self):
        self.acquire()
        reason = "同一人物です · مع ‍نفس ‏الشخص · 🎬 „Zażół”"
        operators = ("miłosz", "조명", "renée")
        for actor in operators:
            retract_link(self.conn, ALICE, TWIN, actor=actor, reason=reason, dry_run=False)
            reinstate_link(self.conn, ALICE, TWIN, actor=f"{actor}-undo", reason=reason,
                           dry_run=False)
        self.conn.commit()

        stored, chars, octets = self.conn.execute(
            "SELECT note, char_length(note), octet_length(note)"
            " FROM performer_identity_links").fetchone()
        self.conn.commit()
        events = links._events(str(stored))
        self.assertGreater(octets, chars, "the stored chain really is multi-byte")
        self.assertEqual(len(events), 2 * len(operators))
        for position, actor in enumerate(operators):
            self.assertIn(f"retracted by {actor}: {reason}", events[2 * position])
            self.assertTrue(STAMPED.search(events[2 * position]), events[2 * position])

    def test_a_legacy_folded_chain_stays_marked_and_keeps_every_new_event(self):
        self.acquire()
        self.conn.execute("UPDATE performer_identity_links SET note = %s",
                          ("[6 older events folded] | retracted by early at "
                           "2025-12-01T00:00:00+00",))
        self.conn.commit()

        decisions(self.conn, OVER_BOUND)
        self.conn.commit()
        events = links._events(self.notes()["merge-7"])

        self.assertEqual(events[0], "[6 older events folded]")
        self.assertEqual(len(events), 2 + 2 * OVER_BOUND, "the six lost events are not conjured")
        self.assertIn("retracted by reviewer-0", events[2])
        self.assertIn("reinstated by reviewer-undo-24", events[-1])

    def test_repeated_undos_and_a_replay_leave_one_claim_and_one_full_history(self):
        self.acquire()
        decisions(self.conn, UNDER_BOUND)
        self.conn.commit()

        preview = confirm_link(self.conn, ALICE, TWIN, actor="lead", dry_run=True)
        self.assertEqual((preview["matched"], preview["confirmed"],
                          preview["standing_retractions"]), (1, 0, 0))
        replay = record_assertions(self.conn, [claim(), claim(origin_key="merge-8")],
                                   actor="acquirer", dry_run=False)
        self.conn.commit()

        self.assertEqual((replay["written"], replay["already_present"]), (0, 2))
        self.assertEqual(sorted(self.notes()), ["merge-7"])  # a replay created no second claim
        events = links._events(self.notes()["merge-7"])
        self.assertEqual(len(events), 2 * UNDER_BOUND)
        self.assertIn("retracted by reviewer-0", events[0])
        self.assertIn("reinstated by reviewer-undo-7", events[-1])

    def test_a_reversal_on_a_retired_row_keeps_that_rows_whole_history(self):
        self.acquire(origin_key="merge-6")
        decisions(self.conn, OVER_BOUND)
        self.conn.commit()
        # retire the claim that carries the long history, then let a fresh claim carry the reading:
        # the reversal of that veto is written on the retired row, which already passes the bound.
        retract_link(self.conn, ALICE, TWIN, actor="vetoer", reason="co-credited scene",
                     dry_run=False)
        self.conn.commit()
        self.acquire(origin_key="merge-8")

        reversal = reinstate_link(self.conn, ALICE, TWIN, actor="lead", reason="wrong veto",
                                  dry_run=False)
        self.conn.commit()
        self.assertEqual(reversal["reversal_mode"], "recorded-on-retracted-row")
        self.assertEqual(reversal["history_events"], 2 + 2 * OVER_BOUND)

        retired = links._events(self.notes()["merge-6"])
        self.assertGreater(len(links.NOTE_JOIN.join(retired)), 4000)
        self.assertEqual(len(retired), 2 + 2 * OVER_BOUND)
        self.assertIn(f"retracted by reviewer-0: {LONG_REASON}", retired[0])
        self.assertIn("reinstated by reviewer-undo-24", retired[-3])
        self.assertIn("retracted by vetoer: co-credited scene", retired[-2])
        self.assertEqual(retired[-1].rsplit(" at ", 1)[0],
                         "retraction reversed by lead: wrong veto")
        self.assertTrue(all(STAMPED.search(event) for event in retired), retired[-1])
        self.assertEqual(self.notes()["merge-8"], "")  # the live claim is left exactly as it was

    def test_a_narrowed_column_refuses_the_decision_and_leaves_the_pair_untouched(self):
        self.acquire()
        decisions(self.conn, 6)
        self.conn.commit()
        stored = self.notes()["merge-7"]
        room = len(stored) + 20  # wide enough for what is stored, not for the next decision

        self.narrow_note_column(room)
        self.assertEqual(links._note_capacity(self.conn), (room, links.PG_OCTET_LIMIT))

        with self.assertRaises(IdentityHistoryError) as raised:
            retract_link(self.conn, ALICE, TWIN, actor="late", reason="z" * 200, dry_run=False)
        self.assertIn(f"performer_identity_links.note stores at most {room} characters",
                      str(raised.exception))
        self.assertIn("refusing to write a history", str(raised.exception))

        self.conn.rollback()  # what the operator CLI does with a refusal it reports
        self.assertEqual(self.notes()["merge-7"], stored)
        self.assertEqual(self.conn.execute("SELECT status FROM performer_identity_links"
                                           " WHERE origin_key = 'merge-7'").fetchone()[0],
                         STATUS_PROPOSED)

    def test_a_refused_decision_leaves_nothing_behind_and_the_pair_is_still_decidable(self):
        self.acquire()
        decisions(self.conn, 6)
        self.conn.commit()
        link_id = self.conn.execute("SELECT link_id FROM performer_identity_links").fetchone()[0]
        self.conn.commit()
        stored = self.notes()["merge-7"]

        self.narrow_note_column(len(stored) + 20)
        with self.assertRaises(IdentityHistoryError):
            retract_link(self.conn, ALICE, TWIN, actor="late", reason="z" * 200, dry_run=False)
        self.conn.rollback()  # the refusal is the whole answer: no event, no status change

        self.assertEqual(self.notes()["merge-7"], stored)
        self.assertEqual(len(links._events(stored)), 2 * 6)

        self.alter_note_column("text")  # an operator who made room can make this decision after all
        result = retract_link(self.conn, ALICE, TWIN, actor="late", reason="z" * 200,
                              dry_run=False)
        self.conn.commit()
        self.assertEqual((result["retracted"], result["history_events"]), (1, 2 * 6 + 1))
        status = self.conn.execute("SELECT status FROM performer_identity_links"
                                   " WHERE link_id = %s", (link_id,)).fetchone()[0]
        self.conn.commit()
        self.assertEqual(status, STATUS_RETRACTED)
        self.assertIn("retracted by late: " + "z" * 200,
                      links._events(self.notes()["merge-7"])[-1])


if __name__ == "__main__":
    unittest.main()
