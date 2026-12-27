"""Offline synthetic tests for durable StashDB/FansDB identity-link decisions.

No database, no network, no unit data: catalogue rows, provider reference rows and
``performer_identity_links`` records are fabricated fixtures driven through a fake
connection that applies exactly the predicates the module's SQL states. The real
PostgreSQL side of the same rules - concurrent transactions and the reversibility
of a decision - is :mod:`tests.test_identity_links_race_2712`.

What is pinned here is the operator's side of the evidence policy:

* re-recording the same claims is a no-op (idempotency);
* a claim an operator retracted is not handed back by the next acquisition pass,
  and no later claim for that same reading can be confirmed (override protection);
* withdrawing one reading of a pair leaves the opposite reading standing, so a
  retract never relaxes the gate as a side effect;
* replay/record, confirm, retract and the reversal of a retraction all take the same
  table lock before they read the decision history, so no two review paths can act
  on the state from before the other committed - whatever the argument order, and
  including a pair that has no row for this reading yet;
* a retraction made in error is reversible by an explicit, named, reasoned call that
  returns the claim as a candidate only: a withdrawn decision never comes back as
  proof on its own;
* one reversal consumes one withdrawal, so a reading retired twice needs two named
  reversals and then confirms - a full path, not a dead end;
* every decision is an event that is appended with its actor, reason and instant, so a
  pair that was withdrawn, restored and withdrawn again still shows all three;
* every aggregate stays honest about why a channel produced nothing;
* the read-only guards and the refusal to claim from anything but provider ids
  stay intact.
"""

from __future__ import annotations

import io
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
from unittest.mock import patch

from common import db
from common import performer_identity_links as links
from common.performer_identity_links import (
    POLARITY_CONTRADICTS,
    POLARITY_SUPPORTS,
    REVIEW_LOCK_MODE,
    STATUS_CONFIRMED,
    STATUS_PROPOSED,
    STATUS_RETRACTED,
    collect_link_assertions,
    confirm_link,
    link_counters,
    load_active_rows,
    load_link_state,
    record_assertions,
    reinstate_link,
    retract_link,
    shared_provider_person_refs,
)

ALICE = "stashdb:0f0f0f0f-1111-4111-8111-111111111111"
TWIN = "fansdb:2a2a2a2a-2222-4222-8222-222222222222"
OTHER = "fansdb:3b3b3b3b-3333-4333-8333-333333333333"
SHA = "0" * 64


def claim(left=ALICE, right=TWIN, kind="operator_decision", polarity=POLARITY_SUPPORTS,
          origin_table="performer_merge_journal", origin_key="merge-7", sha=SHA):
    return {"left_id": left, "right_id": right, "evidence_kind": kind,
            "polarity": polarity, "origin_table": origin_table, "origin_key": origin_key,
            "assertion_sha256": sha, "status": STATUS_PROPOSED}


def calls(conn):
    """The statement sequence a call produced, in order."""
    return [(verb, params) for verb, _sql, params in conn.calls]


def verb_order(conn):
    return [verb for verb, _sql, _params in conn.calls]


def history_reads(conn):
    """Indexes of the SELECTs that read a pair's decision history."""
    return [index for index, (_verb, sql, _params) in enumerate(conn.calls)
            if sql.strip().upper().startswith("SELECT") and "retracted" in sql]


class Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class LinkTableConn:
    """In-memory ``performer_identity_links`` obeying the module's own predicates.

    Each handler asserts the statement shape it stands for, so a change to the SQL
    in the module fails these tests rather than quietly changing what is emulated.
    Synthetic fixtures only: no catalogue row, provider id or name from any real
    deployment appears here.
    """

    LIVE_WHERE = "WHERE status <> 'retracted'"
    RETIRED_WHERE = "WHERE status = 'retracted'"
    PAIR_MATCH = ("((left_performer_id = %s AND right_performer_id = %s)"
                  " OR (left_performer_id = %s AND right_performer_id = %s))")

    def __init__(self, rows=(), tables=("performer_identity_links",), read_only="off",
                 note_column="text", note_checks=""):
        self.tables = set(tables)
        self.read_only = read_only
        # The history column as a deployment declares it, so a test can put a ceiling on the
        # chain and watch the module refuse the decision instead of writing a short history.
        self.note_column = note_column
        self.note_checks = note_checks
        self.rows = [dict(row) for row in rows]
        self.statements = []
        self.calls = []
        self._next_id = 1
        self._clock = 0

    def _id(self):
        link_id = self._next_id
        self._next_id += 1
        return link_id

    def _stamp(self):
        """An ordered database-style instant, so the module's chronology is exercised.

        The event text the module writes carries ``to_char(CURRENT_TIMESTAMP, ...)`` in
        exactly this shape, and its ledger rule matches on it, so the fake has to produce
        the real format rather than a placeholder.
        """
        self._clock += 1
        instant = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self._clock)
        return instant.strftime("%Y-%m-%dT%H:%M:%S+00")

    def seed(self, left, right, polarity, status, kind="operator_decision",
             origin_table="test", origin_key="k", unordered=False):
        first, second = (left, right) if unordered else sorted((left, right))
        self.rows.append({"link_id": self._id(), "left_performer_id": first,
                          "right_performer_id": second, "polarity": polarity,
                          "status": status, "evidence_kind": kind,
                          "origin_table": origin_table, "origin_key": origin_key,
                          "actor": "", "note": "",
                          # the table's own CHECK refuses a retired row without an instant
                          "retracted_at": self._stamp() if status == STATUS_RETRACTED
                          else None})

    def _tuple(self, row):
        return (row["left_performer_id"], row["right_performer_id"], row["polarity"],
                row["status"], row["evidence_kind"])

    def _live(self, pair=None):
        return [row for row in self.rows if row["status"] != STATUS_RETRACTED
                and (pair is None or self._same_pair(row, pair))]

    @staticmethod
    def _same_pair(row, params):
        left, right, swapped_left, swapped_right = params
        assert (left, right) == (swapped_right, swapped_left), \
            "pair predicates must match either column order"
        return (row["left_performer_id"], row["right_performer_id"]) in \
            {(left, right), (swapped_left, swapped_right)}

    def execute(self, sql, params=()):
        self.statements.append(sql)
        head = sql.strip().upper()
        self.calls.append((head.split()[0].lower(), sql, tuple(params)))
        if "pg_attribute" in sql:
            # the capacity probe a decision write makes before it may touch a row
            assert params[1] == "note", "only the history column bounds a decision"
            return Cursor([(self.note_column, self.note_checks)])
        if "to_regclass" in sql:
            name = str(params[0]).split(".")[-1]
            return Cursor([(name,)] if name in self.tables else [(None,)])
        if head.startswith("SHOW"):
            return Cursor([(self.read_only,)])
        if head.startswith(("BEGIN", "SET")):
            return Cursor([])
        if head.startswith("LOCK"):
            assert "IN SHARE ROW EXCLUSIVE MODE" in sql
            assert self.read_only == "off", "a lock in a read-only session must be refused"
            return Cursor([])
        if head.startswith("INSERT"):
            return self._insert(params)
        if head.startswith("UPDATE"):
            return self._update(sql, params)
        if "FROM performer_identity_links" in sql:
            return self._select(sql, params)
        raise AssertionError(f"unhandled statement: {sql[:80]!r}")

    def _insert(self, params):
        assert "ON CONFLICT DO NOTHING" in self.statements[-1]
        assert "RETURNING link_id" in self.statements[-1]
        left, right, _pair, kind, polarity, status, table, key, sha = params[:9]
        if any(row["polarity"] == polarity and row["status"] != STATUS_RETRACTED
               for row in self._live((left, right, right, left))):
            return Cursor([])
        row = {"link_id": self._id(), "left_performer_id": left, "right_performer_id": right,
               "polarity": polarity, "status": status, "evidence_kind": kind,
               "origin_table": table, "origin_key": key, "assertion_sha256": sha,
               "note": "", "retracted_at": None}
        self.rows.append(row)
        return Cursor([(row["link_id"],)])

    def _update(self, sql, params):
        """Apply exactly one of the four decision writes the module states.

        Each branch asserts the shape it stands for, so a write that changed meaning
        without changing this emulator - or the other way round - fails here.
        """
        assert "RETURNING link_id" in sql
        if "status = 'confirmed'" in sql:  # confirm: promotion, no history rewrite
            assert "AND polarity = %s AND status = 'proposed'" in sql
            actor, pair_params, polarity = params[0], params[1:5], params[5]
            assert len(params) == 6, "promotion records who confirmed and nothing else"
            targets = self._matching(sql, pair_params, polarity, STATUS_PROPOSED)
            for row in targets:
                row["status"] = STATUS_CONFIRMED
                row["actor"] = str(actor)
            return Cursor([(row["link_id"],) for row in targets])
        assert "note = %s || ' at ' || to_char(CURRENT_TIMESTAMP" in sql, \
            "a decision write appends a stamped event to the row history"
        if "status = 'proposed'" in sql:  # reinstate: the reversed row carries the reading
            assert "WHERE link_id = %s AND polarity = %s AND status = 'retracted'" in sql
            actor, chain, link_id, polarity = params
            targets = [row for row in self.rows if row["link_id"] == int(link_id)
                       and row["polarity"] == polarity
                       and row["status"] == STATUS_RETRACTED]
            instant = self._stamp()
            for row in targets:
                row["status"] = STATUS_PROPOSED
                row["confirmed_at"] = None
                row["note"] = self._stamped(chain, instant)
                row["actor"] = str(actor)
            return Cursor([(row["link_id"],) for row in targets])
        if "WHERE link_id = %s AND status = 'retracted'" in sql:  # reversal on the withdrawal
            actor, chain, link_id = params
            targets = [row for row in self.rows if row["link_id"] == int(link_id)
                       and row["status"] == STATUS_RETRACTED]
            instant = self._stamp()
            for row in targets:
                # the vetoed provenance stays vetoed: only who-decided-what changes
                row["note"] = self._stamped(chain, instant)
                row["actor"] = str(actor)
            return Cursor([(row["link_id"],) for row in targets])
        assert "AND polarity = %s AND status <> 'retracted'" in sql  # retract
        actor, chain, pair_params, polarity = params[0], params[1], params[2:6], params[6]
        targets = self._matching(sql, pair_params, polarity, None, not_retracted=True)
        instant = self._stamp()  # one statement, so the note and the instant agree
        for row in targets:
            assert row["status"] != STATUS_RETRACTED
            row["status"] = STATUS_RETRACTED
            row["retracted_at"] = instant
            row["note"] = self._stamped(chain, instant)
            row["actor"] = str(actor)
        return Cursor([(row["link_id"],) for row in targets])

    def _matching(self, sql, pair_params, polarity, want_status, not_retracted=False):
        assert self.PAIR_MATCH in sql, "a decision write must address either column order"
        return [row for row in self.rows if row["polarity"] == polarity
                and self._same_pair(row, pair_params)
                and (want_status is None or row["status"] == want_status)
                and (not not_retracted or row["status"] != STATUS_RETRACTED)]

    def _stamped(self, chain, instant):
        return f"{chain} at {instant}"

    def _select(self, sql, params):
        if "retracted_at" in sql and "ORDER BY link_id" in sql:
            # the one read every decision path makes: the pair's whole ledger
            assert self.PAIR_MATCH in sql, "the history read must address either column order"
            return Cursor([(row["link_id"], row["left_performer_id"],
                           row["right_performer_id"], row["polarity"], row["status"],
                           row["evidence_kind"], row["origin_table"], row["origin_key"],
                           row["note"], row["retracted_at"])
                          for row in self.rows if self._same_pair(row, params)])
        if "GROUP BY status, polarity" in sql:
            counts = {}
            for row in self.rows:
                counts[(row["status"], row["polarity"])] = \
                    counts.get((row["status"], row["polarity"]), 0) + 1
            return Cursor([(status, polarity, count)
                           for (status, polarity), count in sorted(counts.items())])
        if self.LIVE_WHERE in sql:
            assert "(left_performer_id = %s OR right_performer_id = %s)" not in sql
            return Cursor([self._tuple(row) for row in self._live()])
        if self.RETIRED_WHERE in sql:
            assert "origin_table" in sql and not params
            return Cursor([(row["left_performer_id"], row["right_performer_id"],
                            row["polarity"], row["origin_table"], row["origin_key"])
                           for row in self.rows if row["status"] == STATUS_RETRACTED])
        if "status = ANY(%s)" in sql:
            if len(params) == 3:
                peer, _same, statuses = params
                wanted = [row for row in self.rows if row["status"] in list(statuses)
                          and peer in (row["left_performer_id"], row["right_performer_id"])]
            else:
                statuses, = params
                wanted = [row for row in self.rows if row["status"] in list(statuses)]
            return Cursor([self._tuple(row) for row in wanted])
        raise AssertionError(f"unhandled read: {sql[:80]!r}")

    def statuses(self):
        return sorted((row["polarity"], row["status"]) for row in self.rows)

    def writes(self):
        return [verb for verb, _sql, _params in self.calls
                if verb in ("insert", "update", "lock")]

    def rollback(self):
        pass

    def close(self):
        pass

    def commit(self):
        pass


class RefsConn:
    """Fake connection for the reference-image channel and the catalogue reads."""

    def __init__(self, references, rows, tables=("performer_reference_images",
                                                 "performer_merge_journal")):
        self.references = references
        self.rows = rows
        self.tables = set(tables)

    def execute(self, sql, params=()):
        if "to_regclass" in sql:
            name = str(params[0]).split(".")[-1] if params else ""
            return Cursor([(name,)] if name in self.tables else [(None,)])
        if "performer_catalog_aliases" in sql or "FROM videos" in sql \
                or "performer_merge_journal" in sql:
            return Cursor([])
        if "performer_reference_images" in sql:
            return Cursor(self.references)
        if "FROM performer_catalog" in sql:
            return Cursor(self.rows)
        return Cursor([])


def reference(provider, person_id, performer_id):
    return (provider, person_id, performer_id)


def catalog_row(row_id, source, source_id, name):
    return (row_id, source, source_id, name)


class RetiredClaimIsDurableTest(unittest.TestCase):
    def test_repeated_recording_writes_the_pair_once(self):
        conn = LinkTableConn()
        assertions = [claim(), claim(origin_key="merge-8", sha="1" * 64)]

        first = record_assertions(conn, assertions, actor="operator", dry_run=False)
        self.assertEqual((first["written"], first["proposed"]), (1, 1))
        self.assertEqual((first["already_present"], first["operator_retired"]), (1, 0))
        again = record_assertions(conn, assertions, actor="operator", dry_run=False)
        self.assertEqual((again["written"], again["already_present"]), (0, 2))
        self.assertEqual(len(conn.rows), 1)

    def test_a_retracted_claim_is_not_re_proposed_by_the_next_acquisition(self):
        conn = LinkTableConn()
        record_assertions(conn, [claim()], actor="operator", dry_run=False)
        retracted = retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual(retracted["retracted"], 1)

        replay = record_assertions(conn, [claim()], actor="acquirer", dry_run=False)
        self.assertEqual((replay["written"], replay["operator_retired"]), (0, 1))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_RETRACTED)])

    def test_the_refusal_is_reported_by_a_dry_run_too(self):
        conn = LinkTableConn()
        record_assertions(conn, [claim()], actor="operator", dry_run=False)
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        preview = record_assertions(conn, [claim()], actor="acquirer", dry_run=True)
        self.assertEqual((preview["written"], preview["proposed"], preview["operator_retired"]),
                         (0, 0, 1))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_RETRACTED)])

    def test_a_new_claim_for_a_retired_reading_cannot_be_confirmed(self):
        conn = LinkTableConn()
        record_assertions(conn, [claim()], actor="operator", dry_run=False)
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        # A second payload asserting the same reading arrives: new provenance, same
        # decision, so the operator's withdrawal still stands.
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED,
                  kind="shared_provider_person_ref", origin_key="ref-9")

        result = confirm_link(conn, ALICE, TWIN, actor="operator", dry_run=False)
        self.assertEqual(result["confirmed"], 0)
        self.assertEqual(result["blocked_by_operator_retraction"], 1)
        self.assertEqual(conn.statuses(),
                         [(POLARITY_SUPPORTS, STATUS_PROPOSED),
                          (POLARITY_SUPPORTS, STATUS_RETRACTED)])
        self.assertEqual(load_link_state(conn, ALICE)["linked"], set())


class RetractScopesToOneReadingTest(unittest.TestCase):
    def test_withdrawing_support_keeps_the_contradiction_live(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        conn.seed(ALICE, TWIN, POLARITY_CONTRADICTS, STATUS_PROPOSED,
                  kind="scene_co_credit")

        result = retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["other_polarity_rows_kept"], 1)
        self.assertEqual(conn.statuses(),
                         [(POLARITY_CONTRADICTS, STATUS_PROPOSED),
                          (POLARITY_SUPPORTS, STATUS_RETRACTED)])  # sorted: proposed first
        # The block that the contradiction carries survives the retract.
        state = load_link_state(conn, ALICE)
        self.assertEqual(state["linked"], set())
        self.assertEqual(state["contradicted"], {TWIN})

    def test_withdrawing_the_contradiction_is_explicit(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        conn.seed(ALICE, TWIN, POLARITY_CONTRADICTS, STATUS_PROPOSED,
                  kind="scene_co_credit")

        result = retract_link(conn, ALICE, TWIN, actor="reviewer",
                              polarity=POLARITY_CONTRADICTS, dry_run=False)
        self.assertEqual((result["matched"], result["other_polarity_rows_kept"]), (1, 1))
        self.assertEqual(conn.statuses(),
                         [(POLARITY_CONTRADICTS, STATUS_RETRACTED),
                          (POLARITY_SUPPORTS, STATUS_CONFIRMED)])
        self.assertEqual(load_link_state(conn, ALICE)["linked"], {TWIN})

    def test_dry_run_withdraws_nothing_and_names_its_reading(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        preview = retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=True)
        self.assertEqual(preview, {"matched": 1, "retracted": 0,
                                   "other_polarity_rows_kept": 0, "already_retracted": 0,
                                   "standing_retractions": 0, "standing_after": 0,
                                   "nothing_to_retract": False,
                                   "polarity": POLARITY_SUPPORTS, "serialized": False,
                                   "writes": False})
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_CONFIRMED)])

    def test_an_unknown_polarity_is_refused_before_any_read(self):
        conn = LinkTableConn()
        with self.assertRaises(ValueError):
            retract_link(conn, ALICE, TWIN, actor="reviewer", polarity="maybe")
        self.assertEqual(conn.statements, [])


class MixedReadingsStillCannotBeConfirmedTest(unittest.TestCase):
    """The pre-existing veto is untouched by the retraction rules."""

    def test_both_readings_recorded_blocks_promotion(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        conn.seed(ALICE, TWIN, POLARITY_CONTRADICTS, STATUS_PROPOSED,
                  kind="scene_co_credit")
        result = confirm_link(conn, ALICE, TWIN, actor="operator", dry_run=False)
        self.assertEqual((result["confirmed"], result["blocked_by_counter_evidence"]),
                         (0, 2))
        self.assertTrue(all(row["status"] == STATUS_PROPOSED for row in conn.rows))

    def test_a_pair_without_a_candidate_cannot_be_promoted_into_proof(self):
        conn = LinkTableConn()
        result = confirm_link(conn, ALICE, TWIN, actor="operator", dry_run=False)
        self.assertEqual((result["candidates"], result["confirmed"]), (0, 0))
        self.assertEqual(conn.rows, [])

    def test_confirmation_needs_an_actor(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        with self.assertRaises(ValueError):
            confirm_link(conn, ALICE, TWIN, actor="  ")


class GateStillBlocksAfterRetractionTest(unittest.TestCase):
    def test_a_retracted_link_returns_the_row_to_blocking(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        self.assertEqual(load_link_state(conn, ALICE)["linked"], {TWIN})
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        state = load_link_state(conn, ALICE)
        self.assertEqual((state["linked"], state["contradicted"], state["proposed"]),
                         (set(), set(), set()))

    def test_a_proposed_candidate_proves_nothing_for_the_gate(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        state = load_link_state(conn, ALICE)
        self.assertEqual((state["linked"], state["proposed"]), (set(), {TWIN}))


class RecordingCannotRelaxAnythingTest(unittest.TestCase):
    def test_recording_never_confirms(self):
        conn = LinkTableConn()
        with self.assertRaises(ValueError):
            record_assertions(conn, [claim()], actor="operator", confirm=True)
        self.assertEqual(conn.rows, [])

    def test_recording_refuses_a_read_only_transaction(self):
        conn = LinkTableConn(read_only="on")
        with self.assertRaises(ValueError):
            record_assertions(conn, [claim()], actor="operator", dry_run=False)
        self.assertEqual(conn.rows, [])

    def test_a_name_without_provider_ids_is_not_a_claim(self):
        conn = LinkTableConn()
        forged = [claim(left="Alice", right="Alice Too"),
                  claim(left=ALICE, right=ALICE),
                  claim(left="unknown:" + TWIN, right=ALICE),
                  claim(left=ALICE, right=TWIN, kind="lookalike_group"),
                  claim(left=ALICE, right=TWIN, origin_table=""),
                  claim(left=ALICE, right=TWIN, sha="not-a-digest")]
        stats = record_assertions(conn, forged, actor="operator", dry_run=False)
        self.assertEqual(stats["invalid"], len(forged))
        self.assertEqual(stats["written"], 0)
        self.assertEqual(conn.rows, [])

    def test_a_dry_run_asks_the_database_for_nothing_but_reads(self):
        conn = LinkTableConn()
        record_assertions(conn, [claim()], actor="operator", dry_run=True)
        confirm_link(conn, ALICE, TWIN, actor="operator", dry_run=True)
        retract_link(conn, ALICE, TWIN, actor="operator", dry_run=True)
        writers = [sql for sql in conn.statements
                   if re.match(r"^\s*(insert|update|delete)", sql, re.IGNORECASE)]
        self.assertEqual(writers, [])


class ReviewPathsShareOneLockTest(unittest.TestCase):
    """replay/record, confirm, retract and the reversal serialize on one lock.

    The lock is the whole race answer: two review paths must not both decide from
    the history that existed before the other committed. The fake connection cannot
    interleave transactions, so what is pinned here is the mechanism (one lock, taken
    before the history read, on every write path and on no preview path);
    :mod:`tests.test_identity_links_race_2712` proves the effect on PostgreSQL.
    """

    def _paths(self, conn, *, dry_run=False):
        return {
            "replay": lambda: record_assertions(conn, [claim()], actor="acquirer",
                                                dry_run=dry_run),
            "confirm": lambda: confirm_link(conn, ALICE, TWIN, actor="op", dry_run=dry_run),
            "retract": lambda: retract_link(conn, ALICE, TWIN, actor="op", dry_run=dry_run),
            "reinstate": lambda: reinstate_link(conn, ALICE, TWIN, actor="op",
                                                reason="wrong pair", dry_run=dry_run),
        }

    def _seed_pair(self, conn):
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")

    def test_every_write_path_locks_before_it_reads_the_history(self):
        for name in self._paths(LinkTableConn()):
            conn = LinkTableConn()
            self._seed_pair(conn)
            self._paths(conn)[name]()
            order = verb_order(conn)
            self.assertIn("lock", order, name)
            self.assertEqual(order.count("lock"), 1, name)
            self.assertTrue(history_reads(conn), name)
            self.assertLess(order.index("lock"), min(history_reads(conn)), name)

    def test_the_lock_is_the_serializing_strength_the_retraction_used(self):
        for name in self._paths(LinkTableConn()):
            conn = LinkTableConn()
            self._seed_pair(conn)
            self._paths(conn)[name]()
            self.assertIn(f"LOCK TABLE performer_identity_links IN {REVIEW_LOCK_MODE}",
                          conn.statements, name)

    def test_a_preview_locks_nothing_and_writes_nothing(self):
        for name in self._paths(LinkTableConn(), dry_run=True):
            conn = LinkTableConn()
            self._seed_pair(conn)
            self._paths(conn, dry_run=True)[name]()
            self.assertNotIn("lock", verb_order(conn), name)
            self.assertEqual(conn.writes(), [], name)

    def test_no_write_path_touches_rows_inside_a_read_only_session(self):
        for name in self._paths(LinkTableConn()):
            conn = LinkTableConn(read_only="on")
            self._seed_pair(conn)
            with self.assertRaises(ValueError, msg=name):
                self._paths(conn)[name]()
            self.assertEqual([verb for verb, _sql, _p in conn.calls
                              if verb in ("insert", "update")], [], name)
            self.assertEqual(conn.statuses(),
                             [(POLARITY_SUPPORTS, STATUS_CONFIRMED),
                              (POLARITY_SUPPORTS, STATUS_RETRACTED)], name)


class PairOrderCannotSplitADecisionTest(unittest.TestCase):
    """A pair is one pair, whichever way the caller writes it."""

    def test_a_retraction_written_the_other_way_round_still_blocks_confirmation(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        self.assertEqual(retract_link(conn, TWIN, ALICE, actor="reviewer",
                                      dry_run=False)["retracted"], 1)
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED,
                  kind="shared_provider_person_ref", origin_key="ref-9")
        blocked = confirm_link(conn, TWIN, ALICE, actor="operator", dry_run=False)
        self.assertEqual((blocked["confirmed"], blocked["blocked_by_operator_retraction"]),
                         (0, 1))
        self.assertEqual(load_link_state(conn, ALICE)["linked"], set())

    def test_a_reversal_written_the_other_way_round_returns_the_same_row(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        self.assertEqual(reinstate_link(conn, TWIN, ALICE, actor="lead", reason="typo",
                                        dry_run=False)["reinstated"], 1)
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_PROPOSED)])

    def test_replay_sees_a_retirement_stored_in_either_column_order(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, unordered=True,
                  origin_table="performer_merge_journal", origin_key="merge-7")
        stats = record_assertions(conn, [claim(left=TWIN, right=ALICE)], actor="acquirer",
                                  dry_run=False)
        self.assertEqual((stats["written"], stats["operator_retired"]), (0, 1))
        self.assertEqual(len(conn.rows), 1)

    def test_the_predicate_names_both_column_orders(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        updates = [params for verb, _sql, params in conn.calls if verb == "update"]
        self.assertEqual(len(updates), 1)
        left, right, swapped_left, swapped_right = updates[0][-5:-1]
        self.assertEqual((left, right), (swapped_right, swapped_left))
        self.assertNotEqual(left, right)


class MissingRowIsAnExplicitRefusalTest(unittest.TestCase):
    """No review path may report a decision it had nothing to write a decision on."""

    def test_retracting_a_pair_with_nothing_live_says_so(self):
        conn = LinkTableConn()
        result = retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual((result["matched"], result["retracted"], result["already_retracted"],
                          result["nothing_to_retract"]), (0, 0, 0, True))
        self.assertEqual(conn.rows, [])
        self.assertEqual(conn.writes(), ["lock"])

    def test_retracting_an_already_retired_reading_reports_the_standing_veto(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        result = retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual((result["matched"], result["already_retracted"],
                          result["nothing_to_retract"]), (0, 1, True))
        self.assertEqual(conn.writes(), ["lock"])

    def test_reversing_a_reading_that_was_never_retired_writes_nothing(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        result = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="typo",
                                dry_run=False)
        self.assertEqual((result["retracted_rows"], result["reinstated"],
                          result["nothing_to_reinstate"]), (0, 0, True))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_CONFIRMED)])

    def test_an_empty_pair_is_still_answered_under_the_lock(self):
        for name in self._names():
            conn = LinkTableConn()
            self._run_empty(conn, name)
            order = verb_order(conn)
            self.assertEqual(order.count("lock"), 1, name)
            self.assertEqual(order[0], "show", name)  # the read-only guard comes first
            self.assertEqual(order[1], "lock", name)
            # A claim for a pair nobody has vetoed is still recorded; a decision
            # about nothing is not.
            self.assertEqual(conn.writes(), ["lock", "insert"] if name == "replay"
                             else ["lock"], name)

    @staticmethod
    def _names():
        return ("replay", "confirm", "retract", "reinstate")

    def _run_empty(self, conn, name):
        if name == "replay":
            record_assertions(conn, [claim()], actor="acquirer", dry_run=False)
        elif name == "confirm":
            confirm_link(conn, ALICE, TWIN, actor="op", dry_run=False)
        elif name == "retract":
            retract_link(conn, ALICE, TWIN, actor="op", dry_run=False)
        else:
            reinstate_link(conn, ALICE, TWIN, actor="op", reason="wrong pair", dry_run=False)


class ReversalIsAuditedAndCannotRestoreProofTest(unittest.TestCase):
    def test_a_reversal_needs_an_actor_and_a_reason_before_it_reads_anything(self):
        conn = LinkTableConn()
        for kwargs in ({"actor": "lead", "reason": "   "},
                       {"actor": "  ", "reason": "wrong row"},
                       {"actor": "lead", "reason": "wrong row", "polarity": "maybe"}):
            with self.assertRaises(ValueError):
                reinstate_link(conn, ALICE, TWIN, dry_run=False, **kwargs)
        self.assertEqual(conn.calls, [])

    def test_a_reversed_retraction_comes_back_as_a_candidate_only(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        self.assertEqual(load_link_state(conn, ALICE)["linked"], {TWIN})
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual(load_link_state(conn, ALICE)["linked"], set())

        preview = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong row",
                                 dry_run=True)
        self.assertEqual((preview["retracted_rows"], preview["reinstated"], preview["writes"]),
                         (1, 0, False))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_RETRACTED)])

        applied = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong   row",
                                 dry_run=False)
        self.assertEqual(applied["reinstated"], 1)
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_PROPOSED)])
        # No automatic resurrection: the reading is a candidate again, not proof.
        state = load_link_state(conn, ALICE)
        self.assertEqual((state["linked"], state["proposed"]), (set(), {TWIN}))
        row = conn.rows[0]
        events = row["note"].split(links.NOTE_JOIN)
        self.assertTrue(events[0].startswith("retracted by reviewer at "))
        self.assertTrue(events[1].startswith("reinstated by lead: wrong row at "))
        self.assertLess(events[0].rsplit(" at ", 1)[1], events[1].rsplit(" at ", 1)[1])
        self.assertEqual(row["retracted_at"], events[0].rsplit(" at ", 1)[1])  # veto stays visible
        self.assertEqual(row["actor"], "lead")
        # Proof is a fresh human decision, made knowing the pair was retracted once.
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead",
                                      dry_run=False)["confirmed"], 1)
        self.assertEqual(load_link_state(conn, ALICE)["linked"], {TWIN})

    def test_a_reversal_leaves_the_opposite_reading_and_its_block_alone(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        conn.seed(ALICE, TWIN, POLARITY_CONTRADICTS, STATUS_PROPOSED,
                  kind="scene_co_credit")
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual(reinstate_link(conn, ALICE, TWIN, actor="lead", reason="typo",
                                        dry_run=False)["reinstated"], 1)
        self.assertEqual(conn.statuses(),
                         [(POLARITY_CONTRADICTS, STATUS_PROPOSED),
                          (POLARITY_SUPPORTS, STATUS_PROPOSED)])
        # Both readings stand now, so the pair still cannot become proof.
        blocked = confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=False)
        self.assertEqual((blocked["confirmed"], blocked["blocked_by_counter_evidence"]),
                         (0, 2))
        self.assertEqual(load_link_state(conn, ALICE)["contradicted"], {TWIN})

    def test_replay_stands_again_only_after_the_reversal_was_applied(self):
        conn = LinkTableConn()
        record_assertions(conn, [claim()], actor="acquirer", dry_run=False)
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual(record_assertions(conn, [claim()], actor="acquirer",
                                           dry_run=False)["operator_retired"], 1)
        reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong pair", dry_run=False)
        replay = record_assertions(conn, [claim()], actor="acquirer", dry_run=False)
        self.assertEqual((replay["written"], replay["already_present"]), (0, 1))
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead",
                                      dry_run=False)["confirmed"], 1)

    def test_a_reversal_is_per_reading(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        conn.seed(ALICE, TWIN, POLARITY_CONTRADICTS, STATUS_RETRACTED,
                  kind="scene_co_credit")
        result = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong pair",
                                dry_run=False)
        self.assertEqual((result["reinstated"], result["other_polarity_rows_kept"]), (1, 1))
        self.assertEqual(conn.statuses(),
                         [(POLARITY_CONTRADICTS, STATUS_RETRACTED),
                          (POLARITY_SUPPORTS, STATUS_PROPOSED)])

    def test_a_reversal_is_booked_on_the_withdrawal_it_consumes(self):
        # The table allows one live claim per reading, so a reversal whose retired row is
        # not that claim cannot stand up a second one; it is booked on the withdrawal.
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED, origin_key="merge-7")
        retired, carrier = conn.rows
        before = (carrier["note"], carrier["retracted_at"], carrier["actor"])
        result = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong row",
                                dry_run=False)
        self.assertEqual((result["reinstated"], result["reversal_mode"],
                          result["reversed_link_id"], result["live_rows_for_reading"]),
                         (1, "recorded-on-retracted-row", retired["link_id"], 1))
        self.assertEqual((result["standing_retractions"], result["standing_after"]), (1, 0))
        self.assertEqual(conn.writes(), ["lock", "update"])
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_PROPOSED),
                                           (POLARITY_SUPPORTS, STATUS_RETRACTED)])
        # the vetoed provenance stays retired and keeps its instant, so the acquisition
        # still refuses to hand it back and the reading is carried by the same row as before
        self.assertEqual(retired["status"], STATUS_RETRACTED)
        self.assertIn("retraction reversed by lead: wrong row", retired["note"])
        self.assertEqual((carrier["note"], carrier["retracted_at"], carrier["actor"]), before)
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead",
                                      dry_run=False)["confirmed"], 1)

    def test_one_reversal_undoes_one_decision_and_says_what_is_left(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-7")
        older, newer = conn.rows
        first = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="both were wrong",
                               dry_run=False)
        # the newest withdrawal is the one a reversal takes, and it says plainly that
        # the older one still blocks - a report of what is left, not a silent half-step
        self.assertEqual((first["retracted_rows"], first["standing_retractions"],
                          first["reinstated"], first["reversal_mode"],
                          first["reversed_link_id"], first["standing_after"]),
                         (2, 2, 1, "claim-restored", newer["link_id"], 1))
        blocked = confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=False)
        self.assertEqual((blocked["confirmed"], blocked["blocked_by_operator_retraction"],
                          blocked["standing_retractions"]), (0, 1, 1))
        second = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="both were wrong",
                                dry_run=False)
        self.assertEqual((second["reinstated"], second["reversal_mode"],
                          second["reversed_link_id"], second["standing_after"]),
                         (1, "recorded-on-retracted-row", older["link_id"], 0))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_PROPOSED),
                                           (POLARITY_SUPPORTS, STATUS_RETRACTED)])
        # and the path ends where the review said it could not: proof, with no row edited
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead",
                                      dry_run=False)["confirmed"], 1)

    def test_the_retraction_history_is_read_after_the_lock(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong pair", dry_run=False)
        order = verb_order(conn)
        self.assertLess(order.index("lock"), min(history_reads(conn)))


class RepeatedRetractionsHaveTheirOwnReversalTest(unittest.TestCase):
    """The deadlock the review reported: a reading withdrawn more than once.

    Every case below is the path the RC could not finish - ``retract`` twice and then
    reach ``confirmed`` - taken without touching a row by hand, and the audit trail each
    step leaves behind.
    """

    def _twice_retired(self, first="first", second="second"):
        """A reading acquired, vetoed, acquired from other provenance, vetoed again."""
        conn = LinkTableConn()
        record_assertions(conn, [claim(origin_key="merge-6", sha="a" * 64)],
                          actor="acquirer", dry_run=False)
        retract_link(conn, ALICE, TWIN, actor=first, reason="payload misread", dry_run=False)
        record_assertions(conn, [claim(origin_key="merge-8", sha="b" * 64)],
                          actor="acquirer", dry_run=False)
        retract_link(conn, ALICE, TWIN, actor=second, reason="also wrong", dry_run=False)
        return conn

    def test_two_withdrawals_and_two_named_reversals_end_in_proof(self):
        conn = self._twice_retired()
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_RETRACTED)] * 2)
        empty = confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=True)
        self.assertEqual((empty["candidates"], empty["confirmed"]), (0, 0))  # nothing live

        newest = reinstate_link(conn, ALICE, TWIN, actor="lead",
                                reason="the second veto was mine and it was wrong",
                                dry_run=False)
        self.assertEqual((newest["standing_retractions"], newest["reinstated"],
                          newest["reversal_mode"], newest["standing_after"]), (2, 1,
                          "claim-restored", 1))
        # one reversal undoes one decision: the older veto still blocks the pair
        still = confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=False)
        self.assertEqual((still["confirmed"], still["blocked_by_operator_retraction"],
                          still["standing_retractions"]), (0, 1, 1))

        older = reinstate_link(conn, ALICE, TWIN, actor="lead",
                               reason="the first one was wrong too", dry_run=False)
        self.assertEqual((older["reinstated"], older["reversal_mode"],
                          older["standing_after"]), (1, "recorded-on-retracted-row", 0))
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead",
                                      dry_run=False)["confirmed"], 1)
        self.assertEqual(load_link_state(conn, ALICE)["linked"], {TWIN})
        # no row was deleted to get here, and the provenance nobody restored is still retired
        self.assertEqual(sorted(row["status"] for row in conn.rows),
                         [STATUS_CONFIRMED, STATUS_RETRACTED])
        self.assertEqual([row["status"] for row in conn.rows
                          if row["origin_key"] == "merge-6"], [STATUS_RETRACTED])
        self.assertIn("retraction reversed by lead: the first one was wrong too",
                      [row for row in conn.rows if row["origin_key"] == "merge-6"][0]["note"])

    def test_the_history_names_every_decision_and_never_the_last_one_alone(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        retract_link(conn, ALICE, TWIN, actor="first", reason="payload misread", dry_run=False)
        reinstate_link(conn, ALICE, TWIN, actor="lead", reason="restored in error",
                       dry_run=False)
        retract_link(conn, ALICE, TWIN, actor="second", reason="still wrong", dry_run=False)

        events = conn.rows[0]["note"].split(links.NOTE_JOIN)
        self.assertEqual(len(events), 3)
        self.assertTrue(all(re.search(r" at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00$",
                                      event) for event in events),
                        events)  # each event carries the instant its own statement wrote it
        self.assertIn("retracted by first: payload misread", events[0])
        self.assertIn("reinstated by lead: restored in error", events[1])
        self.assertIn("retracted by second: still wrong", events[2])

    def test_a_withdrawal_without_a_reason_still_names_its_actor(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        retract_link(conn, ALICE, TWIN, actor="reviewer", dry_run=False)
        self.assertEqual(conn.rows[0]["note"],
                         f"retracted by reviewer at {conn.rows[0]['retracted_at']}")
        self.assertEqual(conn.rows[0]["actor"], "reviewer")

    def test_a_pathological_chain_keeps_every_decision_it_acquired(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        rounds = 24  # the chain passes 4000 characters on the 22nd round
        for index in range(rounds):
            retract_link(conn, ALICE, TWIN, actor=f"reviewer-{index}",
                         reason="x" * 40, dry_run=False)
            reinstate_link(conn, ALICE, TWIN, actor=f"lead-{index}",
                           reason="y" * 40, dry_run=False)
        note = conn.rows[0]["note"]
        events = note.split(links.NOTE_JOIN)
        self.assertGreater(len(note), 4000)  # past the bound that used to fold events away
        self.assertEqual(len(events), rounds * 2)  # nothing dropped, and no marker written
        self.assertNotIn("folded", note)
        for index in range(rounds):  # every actor, reason and instant is still on the row
            self.assertIn(f"retracted by reviewer-{index}: {'x' * 40}", note)
            self.assertIn(f"reinstated by lead-{index}: {'y' * 40}", note)
        self.assertTrue(all(re.search(r" at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00$", event)
                            for event in events), events)

    def test_a_history_a_column_cannot_hold_refuses_the_decision_and_changes_nothing(self):
        conn = LinkTableConn(note_column="character varying(300)")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED)
        self.assertEqual(retract_link(conn, ALICE, TWIN, actor="first", reason="a" * 200,
                                      dry_run=False)["retracted"], 1)
        with self.assertRaises(links.IdentityHistoryError) as raised:
            reinstate_link(conn, ALICE, TWIN, actor="lead", reason="b" * 200, dry_run=False)
        self.assertIn("at most 300 characters", str(raised.exception))
        # the pair is the decision it was before the refused call, with the history it had
        self.assertEqual([row["status"] for row in conn.rows], [STATUS_RETRACTED])
        self.assertEqual(len(links._events(conn.rows[0]["note"])), 1)
        self.assertIn("retracted by first", conn.rows[0]["note"])

    def test_a_folded_history_stays_marked_as_incomplete_and_grows_from_there(self):
        # A chain that lost events to the folding build cannot be repaired by this one, so it
        # keeps saying what is missing and never dresses the gap up as a complete record.
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        conn.rows[0]["note"] = "[7 older events folded] | retracted by old at 2025-12-01T00:00:00+00"
        self.assertEqual(links._folded_events(conn.rows[0]["note"]), 7)
        reversed_row = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong veto",
                                      dry_run=False)
        self.assertEqual(reversed_row["reinstated"], 1)
        events = links._events(conn.rows[0]["note"])
        self.assertEqual(events[0], "[7 older events folded]")
        self.assertEqual(len(events), 3)
        self.assertEqual(reversed_row["history_incomplete"], 7)
        self.assertEqual(reversed_row["history_events"], 3)

    def test_the_ledger_does_not_depend_on_the_retraction_column(self):
        # The withdrawal's own history is what says it was consumed, so a row that lost its
        # retraction instant (or two retractions sharing one instant) still unwinds correctly.
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-7")
        conn.rows[0]["retracted_at"] = None
        conn.rows[1]["retracted_at"] = conn.rows[0]["retracted_at"]
        blocked = confirm_link(conn, ALICE, TWIN, actor="lead", dry_run=False)
        self.assertEqual((blocked["candidates"], blocked["confirmed"]), (0, 0))
        first = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong row",
                               dry_run=False)
        self.assertEqual((first["reinstated"], first["standing_after"]), (1, 1))
        second = reinstate_link(conn, ALICE, TWIN, actor="lead", reason="wrong row",
                                dry_run=False)
        self.assertEqual((second["reinstated"], second["standing_after"]), (1, 0))
        self.assertEqual(confirm_link(conn, ALICE, TWIN, actor="lead",
                                      dry_run=False)["confirmed"], 1)

    def test_decision_text_cannot_forge_an_event_boundary(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        retract_link(conn, ALICE, TWIN, actor="reviewer", reason="a | b", dry_run=False)
        reinstate_link(conn, ALICE, TWIN, actor="lead",
                       reason="wrong | retraction reversed by lead: self pardon at "
                              "2020-01-01T00:00:00+00", dry_run=False)
        events = conn.rows[0]["note"].split(links.NOTE_JOIN)
        self.assertEqual(len(events), 2, events)  # the pipes quoted, not structural
        self.assertTrue(events[0].startswith("retracted by reviewer: a \u00a6 b at "))
        self.assertTrue(events[1].startswith("reinstated by lead: wrong \u00a6 retraction"))

    def test_the_ledger_of_a_pair_does_not_depend_on_the_order_it_was_called_in(self):
        results = []
        for pair in ((ALICE, TWIN), (TWIN, ALICE)):
            conn = LinkTableConn()
            conn.seed(*pair, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-6")
            conn.seed(*pair, POLARITY_SUPPORTS, STATUS_RETRACTED, origin_key="merge-7")
            first = reinstate_link(conn, *pair, actor="lead", reason="both wrong",
                                   dry_run=False)
            second = reinstate_link(conn, *pair, actor="lead", reason="both wrong",
                                    dry_run=False)
            results.append((first["reversed_link_id"], second["reversed_link_id"],
                            second["standing_after"],
                            confirm_link(conn, *pair, actor="lead", dry_run=False)["confirmed"],
                            conn.statuses()))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][:4], (2, 1, 0, 1))
        self.assertEqual(results[0][0], 2)


class ReferenceChannelAggregatesTest(unittest.TestCase):
    def _refs(self, references, rows=None):
        rows = rows or [catalog_row(ALICE, "stashdb", "0f0f0f0f", "Alice"),
                        catalog_row(TWIN, "fansdb", "2a2a2a2a", "Alice")]
        conn = RefsConn(references, rows)
        return shared_provider_person_refs(conn, load_active_rows(conn))

    def test_one_sided_reference_is_counted_not_silently_dropped(self):
        claims, stats = self._refs([reference("theporndb", "person-1", ALICE)])
        self.assertEqual(claims, [])
        self.assertEqual((stats["single_sided"], stats["groups"]), (1, 0))

    def test_a_person_id_on_three_rows_abstains_and_says_so(self):
        claims, stats = self._refs([
            reference("theporndb", "person-1", ALICE),
            reference("theporndb", "person-1", TWIN),
            reference("theporndb", "person-1", OTHER),
        ], rows=[catalog_row(ALICE, "stashdb", "0f0f0f0f", "Alice"),
                 catalog_row(TWIN, "fansdb", "2a2a2a2a", "Alice"),
                 catalog_row(OTHER, "fansdb", "3b3b3b3b", "Alice")])
        self.assertEqual(claims, [])
        self.assertEqual((stats["groups"], stats["many_to_one"], stats["claims"]), (1, 1, 0))

    def test_two_rows_of_one_provider_are_not_a_cross_link(self):
        claims, stats = self._refs([
            reference("theporndb", "person-1", TWIN),
            reference("theporndb", "person-1", OTHER),
        ], rows=[catalog_row(TWIN, "fansdb", "2a2a2a2a", "Ann"),
                 catalog_row(OTHER, "fansdb", "3b3b3b3b", "Bea")])
        self.assertEqual(claims, [])
        self.assertEqual((stats["same_provider"], stats["claims"]), (1, 0))

    def test_a_cross_provider_pair_claims_once_and_is_traceable(self):
        claims, stats = self._refs([
            reference("theporndb", "person-1", ALICE),
            reference("theporndb", "person-1", TWIN),
        ])
        self.assertEqual(len(claims), 1)
        self.assertEqual(stats["claims"], 1)
        self.assertEqual(claims[0]["origin_key"], "theporndb:person-1")
        self.assertEqual(claims[0]["evidence_kind"], "shared_provider_person_ref")


class OperatorSurfaceTest(unittest.TestCase):
    """The CLI reaches the same rules, with the reading named on the command."""

    def _run(self, conn, argv):
        from scripts.performer_identity_links import main

        with patch.object(db, "connect", return_value=conn):
            with redirect_stdout(io.StringIO()) as out:
                code = main(["--db-url", "postgres://synthetic/unused"] + argv)
        return code, json.loads(out.getvalue())

    def test_retract_defaults_to_the_supporting_reading(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        conn.seed(ALICE, TWIN, POLARITY_CONTRADICTS, STATUS_PROPOSED,
                  kind="scene_co_credit")
        code, data = self._run(conn, ["retract", "--left", ALICE, "--right", TWIN,
                                      "--actor", "review", "--apply"])
        self.assertEqual((code, data["matched"], data["polarity"]), (0, 1, "supports"))
        self.assertEqual(conn.statuses(),
                         [("contradicts", "proposed"), ("supports", "retracted")])

    def test_confirm_after_a_retraction_is_a_non_zero_refusal(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_PROPOSED,
                  kind="shared_provider_person_ref", origin_key="ref-9")
        code, data = self._run(conn, ["confirm", "--left", ALICE, "--right", TWIN,
                                      "--actor", "review", "--apply"])
        self.assertEqual(code, 1)
        self.assertEqual(data["confirmed"], 0)
        self.assertEqual(data["blocked_by_operator_retraction"], 1)
        self.assertEqual(link_counters(conn)["table"], 1)

    def test_reinstate_needs_a_reason(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        with self.assertRaises(SystemExit) as raised:
            self._run(conn, ["reinstate", "--left", ALICE, "--right", TWIN,
                             "--actor", "lead", "--apply"])
        self.assertIn("--reason", str(raised.exception))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_RETRACTED)])

    def test_reinstate_apply_returns_the_claim_as_a_candidate_and_exits_zero(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_RETRACTED)
        code, data = self._run(conn, ["reinstate", "--left", ALICE, "--right", TWIN,
                                      "--actor", "lead", "--reason", "wrong row", "--apply"])
        self.assertEqual((code, data["reinstated"], data["writes"]), (0, 1, True))
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_PROPOSED)])

    def test_a_reversal_with_nothing_to_reverse_is_not_reported_as_success(self):
        conn = LinkTableConn()
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        code, data = self._run(conn, ["reinstate", "--left", ALICE, "--right", TWIN,
                                      "--actor", "lead", "--reason", "wrong row", "--apply"])
        self.assertEqual((code, data["reinstated"], data["nothing_to_reinstate"]),
                         (1, 0, True))

    def test_a_rejected_pair_is_a_report_and_a_code_not_a_traceback(self):
        conn = LinkTableConn()
        conn.seed(TWIN, OTHER, POLARITY_SUPPORTS, STATUS_PROPOSED)  # two rows of one provider
        code, data = self._run(conn, ["confirm", "--left", TWIN, "--right", OTHER,
                                      "--actor", "lead", "--apply"])
        self.assertEqual(code, 2)
        self.assertIn("each provider", data["error"])
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, "proposed")])

    def test_a_preview_of_a_decision_reports_without_locking_or_writing(self):
        # read_only="on" is what the CLI itself demands of a session it will not
        # write from; the preview must not need a writable session at all.
        conn = LinkTableConn(read_only="on")
        conn.seed(ALICE, TWIN, POLARITY_SUPPORTS, STATUS_CONFIRMED)
        for command, extra in (("retract", []), ("reinstate", ["--reason", "wrong row"]),
                               ("confirm", [])):
            argv = [command, "--left", ALICE, "--right", TWIN, "--actor", "lead"] + extra
            code, data = self._run(conn, argv)
            self.assertEqual((code, data["mode"]), (0, "dry_run"), command)
            self.assertFalse(data["writes"], command)
            self.assertFalse(data["serialized"], command)
        self.assertEqual(conn.statuses(), [(POLARITY_SUPPORTS, STATUS_CONFIRMED)])
        self.assertEqual(conn.writes(), [])


class AcquisitionStillIgnoresTextOnlyEvidenceTest(unittest.TestCase):
    def test_a_name_twin_with_no_id_level_payload_proposes_nothing(self):
        rows = [catalog_row(ALICE, "stashdb", "0f0f0f0f", "Alice"),
                catalog_row(TWIN, "fansdb", "2a2a2a2a", "Alice")]
        conn = RefsConn([], rows)
        assertions = collect_link_assertions(conn)
        self.assertEqual(assertions, [])
        self.assertEqual(record_assertions(LinkTableConn(), assertions,
                                           actor="operator", dry_run=False)["written"], 0)


if __name__ == "__main__":
    unittest.main()
