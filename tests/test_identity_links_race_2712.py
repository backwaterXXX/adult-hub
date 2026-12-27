"""Synthetic identity-link decisions on a real PostgreSQL: serialization and reversal.

Everything here is fabricated: the catalogue row ids, the provenance keys and the
payload digests are invented for the test, and no deployment data is read. The
difference to :mod:`tests.test_identity_links_night_2612` is that the database is
real, so the two properties a fake connection cannot show are the ones this module
pins:

* **serialization** - a replay/record, a confirmation, a retraction and a reversal
  of a retraction cannot both act on the history that existed before the other one
  committed. Each case has one transaction hold the review lock and a second
  transaction attempt the same decision, and the attempt must be refused by the lock
  (sqlstate 55P03) rather than silently racing past it. Then the interleaving is run
  for real from two threads, and a retired provenance must never end up live again;
* **reversibility** - a retraction made in error is undone by an explicit, named,
  reasoned call, which returns the claim as a ``proposed`` candidate and never as
  ``confirmed`` proof, and leaves the opposite reading and the row's own history
  (``retracted_at``, the note chain) in place;
* **one reversal per withdrawal** - a reading retired twice needs two named reversals
  and then confirms, because the ledger of standing withdrawals is the database's own
  chronology, not a count a caller has to keep straight;
* **append-only audit** - every decision adds a stamped event to the row, so a pair
  withdrawn, restored and withdrawn again still names all three decisions.

Needs ``TEST_DATABASE_URL`` pointing at a disposable database; without it the module
skips, and the PostgreSQL evidence for the reviewed IDS paths stays unproven.
"""

from __future__ import annotations

import threading

from common import db
from common import performer_identity_links as links
from common.performer_identity_links import (
    POLARITY_CONTRADICTS,
    POLARITY_SUPPORTS,
    STATUS_CONFIRMED,
    STATUS_PROPOSED,
    STATUS_RETRACTED,
    confirm_link,
    iter_live_links,
    link_counters,
    load_link_state,
    record_assertions,
    reinstate_link,
    retract_link,
)

from tests.pg_helper import PgTestCase, reset_db

LEFT = "stashdb:11111111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RIGHT = "fansdb:22222222-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PEER = "fansdb:33333333-cccc-4ccc-8ccc-cccccccccccc"
DIGEST = "a" * 64
LOCK_WAIT = "4s"

#: The instant ``NOTE_EVENT_SQL`` stamps onto every ledger event with the database's own clock.
#: Two passes of the same decisions, run minutes apart, cannot share these digits, so any
#: comparison of history across passes treats an instant as a shape and never as a value.
INSTANT_PATTERN = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}(?::?\d{2})?)"

# A retired provenance must never appear as a live row again, whatever order the two
# transactions committed in.
RESURRECTION_SQL = """
    SELECT count(*) FROM performer_identity_links a
    WHERE a.status <> 'retracted'
      AND EXISTS (SELECT 1 FROM performer_identity_links b
                  WHERE b.status = 'retracted'
                    AND b.left_performer_id = a.left_performer_id
                    AND b.right_performer_id = a.right_performer_id
                    AND b.polarity = a.polarity
                    AND b.origin_table = a.origin_table
                    AND b.origin_key = a.origin_key)
"""


# The shapes the ledger must never produce, stated in SQL and so checkable after any
# interleaving of the review paths.
LIVE_DUPLICATES_SQL = """
    SELECT count(*) FROM (
        SELECT left_performer_id, right_performer_id, polarity
        FROM performer_identity_links WHERE status <> 'retracted'
        GROUP BY left_performer_id, right_performer_id, polarity HAVING count(*) > 1) doubled
"""

# Proof may only stand once every withdrawal of that reading ends in a reversal event.
# The ledger is read off the retired row's own history, so this checks the same rule the
# module applies without using the module's code.
STANDING_VETO_ON_PROOF_SQL = """
    SELECT count(*) FROM performer_identity_links live
    WHERE live.status = 'confirmed'
      AND EXISTS (SELECT 1 FROM performer_identity_links veto
                  JOIN LATERAL (SELECT event FROM unnest(
                            string_to_array(veto.note, ' | ')) WITH ORDINALITY
                            AS u(event, position)
                        WHERE trim(event) <> ''
                        ORDER BY u.position DESC LIMIT 1) last_event ON true
                  WHERE veto.status = 'retracted'
                    AND veto.left_performer_id = live.left_performer_id
                    AND veto.right_performer_id = live.right_performer_id
                    AND veto.polarity = live.polarity
                    AND last_event.event NOT LIKE 'retraction reversed by%')
"""


def claim(left=LEFT, right=RIGHT, polarity=POLARITY_SUPPORTS, origin_key="merge-1",
          kind="operator_decision"):
    return {"left_id": left, "right_id": right, "evidence_kind": kind, "polarity": polarity,
            "origin_table": "performer_merge_journal", "origin_key": origin_key,
            "assertion_sha256": DIGEST, "status": STATUS_PROPOSED}


class Session:
    """A connection with its own transaction, so two review paths can collide."""

    def __init__(self, url: str, *, lock_wait: str | None = None):
        self.conn = db.connect(url)
        if lock_wait:
            # The first statement opens the transaction SET LOCAL applies to, so a
            # blocked peer reports the timeout instead of waiting the review out.
            self.conn.execute("SELECT 1")
            self.conn.execute(f"SET LOCAL lock_timeout = '{lock_wait}'")

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


class LinkFixture(PgTestCase):
    def session(self, *, lock_wait: str | None = None) -> Session:
        session = Session(self.db_url, lock_wait=lock_wait)
        self.addCleanup(session.close)
        return session

    def write(self, function, *args, **kwargs):
        """Run one write path in its own committed transaction."""
        session = self.session()
        result = function(session.conn, *args, **kwargs)
        session.commit()
        return result

    def replay(self, session: Session, assertions: list[dict] | None = None) -> dict:
        """One replay inside ``session``, left uncommitted so it can be the holder.

        Every other replay goes through :meth:`write`, because a replay that took the
        review lock and never finished would park that lock for the rest of the test.
        """
        return record_assertions(session.conn, assertions or [claim()], actor="acquirer",
                                 dry_run=False)

    def fresh(self):
        """End the reading connection's snapshot so committed states become visible."""
        self.conn.commit()
        return self.conn

    def stamp(self, epoch: int) -> str:
        """The note's instant format rebuilt by the server for a row's epoch seconds."""
        return self.fresh().execute("SELECT to_char(to_timestamp(%s), %s)",
                                    (int(epoch), links.NOTE_EVENT_FORMAT)).fetchone()[0]

    def events(self, note: str) -> list[str]:
        return [event for event in note.split(links.NOTE_JOIN) if event]

    def history(self, note: str) -> list[str]:
        """The ledger's decisions with each server-stamped instant taken back off it."""
        return [event.rsplit(" at ", 1)[0] for event in self.events(note)]

    def rows(self, polarity=POLARITY_SUPPORTS, left=LEFT, right=RIGHT):
        pair = sorted((left, right))
        rows = self.fresh().execute("""
            SELECT status, origin_key, note, retracted_at, actor
            FROM performer_identity_links
            WHERE left_performer_id = %s AND right_performer_id = %s AND polarity = %s
            ORDER BY link_id
        """, (pair[0], pair[1], polarity)).fetchall()
        # Release this session's snapshot: a reader parked mid-transaction would hold a
        # lock across the next session's write and the suite would wait on it forever.
        self.conn.commit()
        return rows


class IdentityLinkRaceTest(LinkFixture):
    """The lock, not the read order, is what keeps a retraction durable."""

    def lock_refused(self, callback) -> None:
        with self.assertRaises(db.OperationalError) as raised:
            callback()
        self.assertEqual(raised.exception.sqlstate, "55P03")

    def test_replay_waits_for_an_in_flight_retraction(self):
        """The reported race: the replay read the retired history unserialized."""
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        holder = self.session()
        retract_link(holder.conn, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.lock_refused(lambda: self.replay(self.session(lock_wait=LOCK_WAIT)))
        holder.commit()
        stats = self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.assertEqual((stats["written"], stats["operator_retired"]), (0, 1))
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED])

    def test_retraction_waits_for_an_in_flight_replay(self):
        """The lock has to cover the other direction too: an uncommitted replay is
        exactly the row a retraction is about to decide on."""
        holder = self.session()
        self.replay(holder)
        self.lock_refused(lambda: retract_link(self.session(lock_wait=LOCK_WAIT).conn,
                                               LEFT, RIGHT, actor="reviewer", dry_run=False))
        holder.commit()
        self.assertEqual(self.write(retract_link, LEFT, RIGHT, actor="reviewer",
                                    dry_run=False)["retracted"], 1)
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED])

    def test_confirm_waits_for_an_in_flight_retraction(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        holder = self.session()
        retract_link(holder.conn, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.lock_refused(lambda: confirm_link(self.session(lock_wait=LOCK_WAIT).conn,
                                              LEFT, RIGHT, actor="operator", dry_run=False))
        holder.commit()
        after = self.write(confirm_link, LEFT, RIGHT, actor="operator", dry_run=False)
        self.assertEqual((after["candidates"], after["confirmed"]), (0, 0))
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED])

    def test_reversal_waits_for_an_in_flight_replay(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        holder = self.session()
        self.replay(holder, [claim(origin_key="merge-2")])
        self.lock_refused(lambda: reinstate_link(
            self.session(lock_wait=LOCK_WAIT).conn, LEFT, RIGHT, actor="lead",
            reason="wrong row", dry_run=False))
        holder.commit()
        # The replay that won left a live claim for this reading behind, and the table
        # allows one, so the reversal is booked on the withdrawal it consumes instead of
        # tripping the unique index: the vetoed provenance stays retired and stops blocking.
        result = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong row",
                            dry_run=False)
        self.assertEqual((result["reinstated"], result["reversal_mode"],
                          result["standing_after"]), (1, "recorded-on-retracted-row", 0))
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED, STATUS_PROPOSED])
        vetoed, carrier = self.rows()
        self.assertIn("retraction reversed by lead: wrong row", vetoed[2])
        self.assertNotIn("retraction reversed", carrier[2])  # the live claim was not rewritten
        self.assertEqual(int(self.fresh().execute(RESURRECTION_SQL).fetchone()[0]), 0)

    def test_concurrent_replay_and_retract_never_resurrect_a_retired_claim(self):
        """Real interleaving: replays of one payload against one retraction."""
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        errors: list[str] = []
        outcome: dict[str, int] = {}
        start = threading.Event()

        def replay(times):
            for _ in range(times):
                session = Session(self.db_url, lock_wait="30s")
                try:
                    record_assertions(session.conn, [claim()], actor="acquirer", dry_run=False)
                    session.commit()
                finally:
                    session.close()

        def replays(times):
            try:
                start.wait(20)
                replay(times)
            except BaseException as exc:  # a thread failure is asserted below
                errors.append(f"replay {type(exc).__name__}: {exc}")

        def retire():
            try:
                start.wait(20)
                session = Session(self.db_url, lock_wait="30s")
                try:
                    outcome["retracted"] = retract_link(
                        session.conn, LEFT, RIGHT, actor="reviewer",
                        dry_run=False)["retracted"]
                    session.commit()
                finally:
                    session.close()
                replay(10)
            except BaseException as exc:  # a thread failure is asserted below
                errors.append(f"retire {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=replays, args=(20,)),
                   threading.Thread(target=retire)]
        for thread in threads:
            thread.start()
        start.set()
        for thread in threads:
            thread.join(90)
            self.assertFalse(thread.is_alive(), thread.name)
        self.assertEqual(errors, [])
        self.assertEqual(outcome.get("retracted"), 1)  # the retraction was not a no-op
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED])
        self.assertEqual(int(self.fresh().execute(RESURRECTION_SQL).fetchone()[0]), 0)
        counters = link_counters(self.fresh())
        self.assertEqual(counters["table"], 1)  # the table is there to be counted
        self.assertEqual(counters[f"{STATUS_RETRACTED}|{POLARITY_SUPPORTS}"], 1)
        self.assertNotIn(f"{STATUS_PROPOSED}|{POLARITY_SUPPORTS}", counters)
        self.assertEqual(iter_live_links(self.fresh(),
                                         statuses=(STATUS_PROPOSED, STATUS_CONFIRMED)), [])
        self.assertEqual(load_link_state(self.fresh(), LEFT)["proposed"], set())

    def test_a_pair_addressed_the_other_way_round_is_the_same_pair(self):
        self.write(record_assertions, [claim(left=RIGHT, right=LEFT)], actor="acquirer",
                   dry_run=False)
        self.assertEqual(self.write(retract_link, RIGHT, LEFT, actor="reviewer",
                                    dry_run=False)["retracted"], 1)
        # the same payload arrives with the arguments swapped: still a retired claim
        stats = self.write(record_assertions, [claim(left=RIGHT, right=LEFT)],
                           actor="acquirer", dry_run=False)
        self.assertEqual((stats["written"], stats["operator_retired"]), (0, 1))
        self.write(record_assertions, [claim(origin_key="merge-9",
                                             kind="shared_provider_person_ref")],
                   actor="acquirer", dry_run=False)
        blocked = self.write(confirm_link, RIGHT, LEFT, actor="operator", dry_run=False)
        self.assertEqual((blocked["confirmed"], blocked["blocked_by_operator_retraction"]),
                         (0, 1))
        self.assertEqual([row[0] for row in self.rows()],
                         [STATUS_RETRACTED, STATUS_PROPOSED])
        self.assertEqual(load_link_state(self.fresh(), LEFT)["linked"], set())

    def test_a_missing_row_leaves_no_decision_behind(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        before = len(self.rows())
        retracted = self.write(retract_link, LEFT, PEER, actor="reviewer", dry_run=False)
        confirmed = self.write(confirm_link, LEFT, PEER, actor="operator", dry_run=False)
        reinstated = self.write(reinstate_link, LEFT, PEER, actor="lead", reason="typo",
                                dry_run=False)
        self.assertTrue(retracted["nothing_to_retract"])
        self.assertEqual(confirmed["candidates"], 0)
        self.assertTrue(reinstated["nothing_to_reinstate"])
        self.assertEqual(len(self.rows()), before)
        self.assertEqual(len(self.rows(left=LEFT, right=PEER)), 0)
        # the untouched pair is still the only row the table holds
        self.assertEqual(int(self.fresh().execute(
            "SELECT count(*) FROM performer_identity_links").fetchone()[0]), before)


class IdentityLinkReversalTest(LinkFixture):
    """An erroneous retraction is reversible, and the reversal is not proof."""

    def test_a_reversal_needs_a_name_and_a_reason(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        for kwargs in ({"actor": "  ", "reason": "wrong row"},
                       {"actor": "lead", "reason": "   "}):
            with self.assertRaises(ValueError):
                reinstate_link(self.session().conn, LEFT, RIGHT, dry_run=False, **kwargs)
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED])

    def test_a_reversal_returns_the_claim_as_a_candidate_and_keeps_its_history(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="operator",
                                    dry_run=False)["confirmed"], 1)
        self.assertEqual(load_link_state(self.fresh(), LEFT)["linked"], {RIGHT})
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.assertEqual(load_link_state(self.fresh(), LEFT),
                         {"linked": set(), "contradicted": set(), "proposed": set()})
        # a retraction with nothing live behind it stays a refusal, and refuses twice
        first = self.write(confirm_link, LEFT, RIGHT, actor="operator", dry_run=False)
        second = self.write(confirm_link, LEFT, RIGHT, actor="operator", dry_run=False)
        self.assertEqual((first["candidates"], first["confirmed"], second["confirmed"]),
                         (0, 0, 0))

        preview = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong   row",
                             dry_run=True)
        self.assertEqual((preview["retracted_rows"], preview["reinstated"], preview["writes"]),
                         (1, 0, False))
        self.assertEqual([row[0] for row in self.rows()], [STATUS_RETRACTED])

        applied = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong   row",
                             dry_run=False)
        self.assertEqual(applied["reinstated"], 1)
        status, _origin, note, retracted_at, actor = self.rows()[0]
        # No automatic resurrection: the reading is a candidate again, not proof, and
        # the row still says it had been withdrawn, by whom, and why it is back.
        self.assertEqual(status, STATUS_PROPOSED)
        self.assertEqual(actor, "lead")
        events = self.events(note)
        self.assertEqual([event.rsplit(" at ", 1)[0] for event in events],
                         ["retracted by reviewer", "reinstated by lead: wrong row"])
        self.assertEqual(events[0].rsplit(" at ", 1)[1], self.stamp(retracted_at))
        # the event text keeps whole seconds, so ordering is only asserted to be consistent
        self.assertLessEqual(events[0].rsplit(" at ", 1)[1], events[1].rsplit(" at ", 1)[1])
        self.assertEqual(load_link_state(self.fresh(), LEFT),
                         {"linked": set(), "contradicted": set(), "proposed": {RIGHT}})
        self.assertEqual(int(self.fresh().execute(
            "SELECT count(*) FROM performer_identity_links WHERE status = 'confirmed'"
        ).fetchone()[0]), 0)
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="lead",
                                    dry_run=False)["confirmed"], 1)
        self.assertEqual(load_link_state(self.fresh(), LEFT)["linked"], {RIGHT})

    def test_a_reversal_touches_only_the_reading_it_names(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        pair = sorted((LEFT, RIGHT))
        # counter-evidence arrives as a confirmed co-credit row, which no gate grants
        self.conn.execute("""
            INSERT INTO performer_identity_links
                (left_performer_id, right_performer_id, provider_pair, evidence_kind, polarity,
                 status, origin_table, origin_key, assertion_sha256, actor, note, confirmed_at)
            VALUES (%s, %s, 'fansdb|stashdb', 'scene_co_credit', 'contradicts', 'confirmed',
                    'videos', 'video-1', %s, 'acquirer', 'co-credit', CURRENT_TIMESTAMP)
        """, (pair[0], pair[1], DIGEST))
        self.conn.commit()
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        result = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong pair",
                            dry_run=False)
        self.assertEqual((result["reinstated"], result["other_polarity_rows_kept"]), (1, 1))
        self.assertEqual([row[0] for row in self.rows(POLARITY_CONTRADICTS)],
                         [STATUS_CONFIRMED])
        state = load_link_state(self.fresh(), LEFT)
        self.assertEqual(state["contradicted"], {RIGHT})  # the harder block is untouched
        self.assertEqual(state["linked"], set())
        blocked = self.write(confirm_link, LEFT, RIGHT, actor="lead", dry_run=False)
        # both readings of the pair are live now, so confirming either side is refused
        # and nothing was promoted to proof
        self.assertEqual((blocked["confirmed"], blocked["blocked_by_counter_evidence"]),
                         (0, 2))
        self.assertEqual([row[0] for row in self.rows(POLARITY_CONTRADICTS)],
                         [STATUS_CONFIRMED])
        self.assertEqual([row[0] for row in self.rows()], [STATUS_PROPOSED])

    def test_a_reversal_of_a_reading_that_was_never_retired_changes_nothing(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        result = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong row",
                            dry_run=False)
        self.assertEqual((result["reinstated"], result["nothing_to_reinstate"]), (0, True))
        self.assertEqual([row[0] for row in self.rows()], [STATUS_PROPOSED])

    def test_a_second_reversal_is_reported_as_blocked_by_the_live_claim_it_left(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.assertEqual(self.write(reinstate_link, LEFT, RIGHT, actor="lead",
                                    reason="wrong row", dry_run=False)["reinstated"], 1)
        again = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong row",
                           dry_run=False)
        self.assertEqual((again["reinstated"], again["nothing_to_reinstate"]), (0, True))
        self.assertEqual([row[0] for row in self.rows()], [STATUS_PROPOSED])

    def test_two_retirements_need_two_named_reversals(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.write(record_assertions, [claim(origin_key="merge-2")], actor="acquirer",
                   dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="other", dry_run=False)
        self.assertEqual([row[0] for row in self.rows()],
                         [STATUS_RETRACTED, STATUS_RETRACTED])

        first = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="both were wrong",
                           dry_run=False)
        # one call reverses one withdrawal, and it says out loud that one is left
        self.assertEqual((first["retracted_rows"], first["standing_retractions"],
                          first["reinstated"], first["reversal_mode"],
                          first["standing_after"]), (2, 2, 1, "claim-restored", 1))
        self.assertEqual([row[0] for row in self.rows()],
                         [STATUS_RETRACTED, STATUS_PROPOSED])
        blocked = self.write(confirm_link, LEFT, RIGHT, actor="lead", dry_run=False)
        self.assertEqual((blocked["confirmed"], blocked["blocked_by_operator_retraction"],
                          blocked["standing_retractions"]), (0, 1, 1))

        second = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="both were wrong",
                            dry_run=False)
        self.assertEqual((second["reinstated"], second["reversal_mode"],
                          second["reversed_link_id"], second["standing_after"]),
                         (1, "recorded-on-retracted-row", 1, 0))
        self.assertEqual([row[0] for row in self.rows()],
                         [STATUS_RETRACTED, STATUS_PROPOSED])
        # the path the review reported as unreachable, with no row edited by hand
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="lead",
                                    dry_run=False)["confirmed"], 1)
        retired, carrier = self.rows()
        self.assertEqual(retired[0], STATUS_RETRACTED)  # the vetoed provenance stayed retired
        self.assertEqual([event.rsplit(" at ", 1)[0] for event in self.events(carrier[2])],
                         ["retracted by other", "reinstated by lead: both were wrong"])
        self.assertEqual([event.rsplit(" at ", 1)[0] for event in self.events(retired[2])],
                         ["retracted by reviewer", "retraction reversed by lead: both were wrong"])
        self.assertEqual(int(self.fresh().execute(RESURRECTION_SQL).fetchone()[0]), 0)
        self.assertEqual(int(self.fresh().execute(LIVE_DUPLICATES_SQL).fetchone()[0]), 0)

    def test_a_retraction_after_a_reversal_is_attributable_again(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="first", reason="misread payload",
                   dry_run=False)
        self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong row",
                   dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="second", reason="still wrong",
                   dry_run=False)
        status, _origin, note, retracted_at, actor = self.rows()[0]
        # The second withdrawal used to erase the first one's actor and reason; the
        # history now shows all three decisions, in order, each with its own instant.
        self.assertEqual((status, actor), (STATUS_RETRACTED, "second"))
        events = self.events(note)
        self.assertEqual([event.rsplit(" at ", 1)[0] for event in events],
                         ["retracted by first: misread payload",
                          "reinstated by lead: wrong row",
                          "retracted by second: still wrong"])
        self.assertEqual(events[-1].rsplit(" at ", 1)[1], self.stamp(retracted_at))
        self.assertEqual(sorted(events, key=lambda event: event.rsplit(" at ", 1)[1]), events)
        # The reading is withdrawn again, so there is nothing to promote - and the second
        # withdrawal is a decision of its own, liftable only by a reversal of its own.
        blocked = self.write(confirm_link, LEFT, RIGHT, actor="lead", dry_run=False)
        self.assertEqual((blocked["candidates"], blocked["confirmed"]), (0, 0))
        lifted = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="a third mistake",
                            dry_run=False)
        self.assertEqual((lifted["standing_retractions"], lifted["standing_after"],
                          lifted["reinstated"]), (1, 0, 1))
        self.assertEqual([event.rsplit(" at ", 1)[0] for event in self.events(self.rows()[0][2])],
                         ["retracted by first: misread payload",
                          "reinstated by lead: wrong row",
                          "retracted by second: still wrong",
                          "reinstated by lead: a third mistake"])

    def test_a_newer_claim_does_not_launder_a_standing_withdrawal(self):
        """Provenance that arrived after the veto cannot outvote it without a reversal."""
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.write(record_assertions, [claim(origin_key="merge-2")], actor="acquirer",
                   dry_run=False)
        blocked = self.write(confirm_link, LEFT, RIGHT, actor="operator", dry_run=False)
        self.assertEqual((blocked["candidates"], blocked["confirmed"],
                          blocked["blocked_by_operator_retraction"],
                          blocked["standing_retractions"]), (1, 0, 1, 1))
        self.assertEqual([row[0] for row in self.rows()],
                         [STATUS_RETRACTED, STATUS_PROPOSED])
        self.assertEqual(int(self.fresh().execute(STANDING_VETO_ON_PROOF_SQL).fetchone()[0]), 0)

    def test_the_ledger_is_the_same_whichever_way_the_pair_is_addressed(self):
        outcomes = []
        for index, pair in enumerate(((LEFT, RIGHT), (RIGHT, LEFT))):
            if index:
                self.conn.commit()  # nothing of ours may still be reading what we truncate
                reset_db(self.db_url)  # the same pair, twice, from the same empty table
            self.write(record_assertions, [claim(left=pair[0], right=pair[1])],
                       actor="acquirer", dry_run=False)
            self.write(retract_link, *pair, actor="reviewer", dry_run=False)
            self.write(record_assertions, [claim(left=pair[0], right=pair[1],
                                                 origin_key="merge-2")],
                       actor="acquirer", dry_run=False)
            self.write(retract_link, *pair, actor="other", dry_run=False)
            reversals = [self.write(reinstate_link, *pair, actor="lead",
                                    reason="both wrong", dry_run=False)["reversal_mode"]
                         for _ in range(2)]
            # The instant each event carries is the database's own clock, so it is required to
            # be well formed here and excluded from the cross-polarity comparison; every other
            # byte of the ledger, the statuses and the confirmation count must still be equal.
            before_confirm = self.rows(left=pair[0], right=pair[1])
            for row in before_confirm:
                for event in self.events(row[2]):
                    self.assertRegex(event, rf" at {INSTANT_PATTERN}$")
            outcomes.append((reversals,
                             [row[:2] + (self.history(row[2]),) for row in before_confirm],
                             self.write(confirm_link, *pair, actor="lead",
                                        dry_run=False)["confirmed"]))
            self.assertEqual([row[0] for row in self.rows(left=pair[0], right=pair[1])],
                             [STATUS_RETRACTED, STATUS_CONFIRMED])
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][0], ["claim-restored", "recorded-on-retracted-row"])
        self.assertEqual(outcomes[0][2], 1)

    def test_a_reversal_books_the_ledger_with_the_databases_own_instant(self):
        """The consuming write is stamped by the server, not by the caller's clock."""
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        vetoed_at = self.rows()[0][3]
        self.write(record_assertions, [claim(origin_key="merge-2")], actor="acquirer",
                   dry_run=False)
        self.assertEqual(self.write(reinstate_link, LEFT, RIGHT, actor="lead",
                                    reason="the veto was mine", dry_run=False)
                         ["reversal_mode"], "recorded-on-retracted-row")
        retired, carrier = self.rows()
        self.assertEqual((retired[0], carrier[0]), (STATUS_RETRACTED, STATUS_PROPOSED))
        self.assertEqual(retired[3], vetoed_at)  # the withdrawal keeps its own instant
        events = self.events(retired[2])
        stamps = [event.rsplit(" at ", 1)[1] for event in events]
        self.assertEqual(stamps[0], self.stamp(vetoed_at))  # the veto's own instant
        self.assertRegex(stamps[1], rf"^{INSTANT_PATTERN}$")  # the server's own offset format
        self.assertIsNotNone(links._REVERSAL_EVENT_RE.match(events[-1]))
        self.assertLessEqual(stamps[0], stamps[1])  # the ledger is stamped no earlier than the veto
        self.assertEqual(load_link_state(self.fresh(), LEFT)["proposed"], {RIGHT})

    def test_two_withdrawals_at_one_instant_still_need_two_reversals(self):
        """The ledger counts decisions, so identical database clocks cannot merge them."""
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.assertEqual(self.fresh().execute("""
            UPDATE performer_identity_links SET status = 'retracted', actor = 'reviewer',
                   retracted_at = TIMESTAMP WITH TIME ZONE '2026-01-01T00:00:00+00'
        """).rowcount, 1)  # one instant, so any timestamp rule would see one decision
        self.conn.commit()
        self.write(record_assertions, [claim(origin_key="merge-2")], actor="acquirer",
                   dry_run=False)
        self.assertEqual(self.fresh().execute("""
            UPDATE performer_identity_links SET status = 'retracted', actor = 'other',
                   retracted_at = TIMESTAMP WITH TIME ZONE '2026-01-01T00:00:00+00'
            WHERE origin_key = 'merge-2'
        """).rowcount, 1)
        self.conn.commit()
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="lead",
                                    dry_run=False)["confirmed"], 0)
        self.assertEqual(self.write(reinstate_link, LEFT, RIGHT, actor="lead",
                                    reason="one of them", dry_run=False)["standing_after"], 1)
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="lead",
                                    dry_run=False)["confirmed"], 0)
        self.assertEqual(self.write(reinstate_link, LEFT, RIGHT, actor="lead",
                                    reason="the other one", dry_run=False)["standing_after"], 0)
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="lead",
                                    dry_run=False)["confirmed"], 1)

    def test_a_retraction_after_a_reversal_blocks_confirmation_again(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="first", dry_run=False)
        self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="wrong row",
                   dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="second", dry_run=False)
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="lead",
                                    dry_run=False)["candidates"], 0)
        self.assertEqual(self.write(record_assertions, [claim()], actor="acquirer",
                                    dry_run=False)["operator_retired"], 1)


class IdentityLinkConcurrentLedgerTest(LinkFixture):
    """The ledger under real interleaving: whoever wins, the invariants hold.

    Each case races two review paths from separate sessions with a long enough
    ``lock_timeout`` that a timeout is a failure of the test rather than an outcome,
    and then reads the table back for the properties the reversal rules promise.
    """

    def twice_retired(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.write(record_assertions, [claim(origin_key="merge-2")], actor="acquirer",
                   dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="other", dry_run=False)

    def race(self, left_target, right_target):
        results: dict[str, object] = {}
        errors: list[str] = []
        start = threading.Event()

        def run(name, target):
            try:
                start.wait(20)
                session = Session(self.db_url, lock_wait="30s")
                try:
                    results[name] = target(session.conn)
                    session.commit()
                finally:
                    session.close()
            except BaseException as exc:  # a thread failure is asserted below
                errors.append(f"{name} {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=run, args=("left", left_target)),
                   threading.Thread(target=run, args=("right", right_target))]
        for thread in threads:
            thread.start()
        start.set()
        for thread in threads:
            thread.join(90)
            self.assertFalse(thread.is_alive(), thread.name)
        self.assertEqual(errors, [])
        return results

    def test_two_reversals_racing_leave_two_reversed_withdrawals(self):
        """Two callers reversing the two vetoes at once must not double-count one of them."""
        self.twice_retired()
        results = self.race(
            lambda conn: reinstate_link(conn, LEFT, RIGHT, actor="lead", reason="first call",
                                        dry_run=False),
            lambda conn: reinstate_link(conn, LEFT, RIGHT, actor="other-lead",
                                        reason="second call", dry_run=False))
        modes = sorted(results[name]["reversal_mode"] for name in ("left", "right"))
        self.assertEqual(modes, ["claim-restored", "recorded-on-retracted-row"])
        self.assertEqual([results[name]["reinstated"] for name in ("left", "right")], [1, 1])
        self.assertEqual(int(self.fresh().execute(LIVE_DUPLICATES_SQL).fetchone()[0]), 0)
        self.assertEqual(int(self.fresh().execute(RESURRECTION_SQL).fetchone()[0]), 0)
        # both withdrawals are now reversed, so the pair can be confirmed by a human
        self.assertEqual(self.write(confirm_link, LEFT, RIGHT, actor="decider",
                                    dry_run=False)["confirmed"], 1)
        # whichever call won the lock, one withdrawal was restored to a claim and the other
        # was booked as reversed on its own retired row, and all four decisions are named
        retired, carrier = self.rows()
        self.assertEqual(retired[0], STATUS_RETRACTED)
        ledger = [event.rsplit(" at ", 1)[0] for row in (retired, carrier)
                  for event in self.events(row[2])]
        self.assertEqual(sorted(event.split(" by ", 1)[1].split(":", 1)[0]
                                for event in ledger if " by " in event),
                         sorted(["reviewer", "other", "lead", "other-lead"]))
        self.assertEqual([sum(event.startswith(mark) for event in ledger)
                          for mark in (links.REVERSAL_MARK, links.REINSTATEMENT_MARK)], [1, 1])
        self.assertEqual(sum("older event" in event for event in ledger), 0)

    def test_a_reversal_and_a_retraction_race_leaves_the_later_decision_standing(self):
        """The lock orders them; whichever way, no veto is silently dropped or invented."""
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        self.write(record_assertions, [claim(origin_key="merge-2")], actor="acquirer",
                   dry_run=False)
        results = self.race(
            lambda conn: reinstate_link(conn, LEFT, RIGHT, actor="lead", reason="wrong veto",
                                        dry_run=False),
            lambda conn: retract_link(conn, LEFT, RIGHT, actor="second", reason="still wrong",
                                      dry_run=False))
        statuses = [row[0] for row in self.rows()]
        # Either order is a legal outcome: the reversal restored the older veto's row and the
        # retraction retired a row again, or the retraction won first and the reversal
        # consumed the older withdrawal. What is not legal is a lost or invented decision.
        self.assertIn(sorted(statuses),
                      [sorted([STATUS_RETRACTED, STATUS_RETRACTED]),
                       sorted([STATUS_RETRACTED, STATUS_PROPOSED])])
        self.assertEqual(int(self.fresh().execute(RESURRECTION_SQL).fetchone()[0]), 0)
        self.assertEqual(int(self.fresh().execute(LIVE_DUPLICATES_SQL).fetchone()[0]), 0)
        # whichever of the two committed first, nothing was promoted and exactly one of the
        # two decisions still stands, so exactly one more named reversal is owed
        blocked = self.write(confirm_link, LEFT, RIGHT, actor="lead", dry_run=False)
        self.assertEqual(blocked["confirmed"], 0)
        owed = self.write(reinstate_link, LEFT, RIGHT, actor="lead", reason="count what stands",
                          dry_run=True)
        self.assertEqual((owed["standing_retractions"], owed["reinstated"], owed["writes"]),
                         (1, 0, False))
        self.assertEqual(results["left"]["reinstated"] + results["right"]["retracted"], 2)
        self.assertEqual(int(self.fresh().execute(STANDING_VETO_ON_PROOF_SQL).fetchone()[0]), 0)

    def test_replay_cannot_reopen_a_withdrawal_a_reversal_is_consuming(self):
        self.write(record_assertions, [claim()], actor="acquirer", dry_run=False)
        self.write(retract_link, LEFT, RIGHT, actor="reviewer", dry_run=False)
        results = self.race(
            lambda conn: reinstate_link(conn, LEFT, RIGHT, actor="lead", reason="wrong veto",
                                        dry_run=False),
            lambda conn: record_assertions(conn, [claim()], actor="acquirer", dry_run=False))
        self.assertEqual(results["left"]["reinstated"], 1)
        replay = results["right"]
        self.assertEqual(replay["written"], 0)  # an acquisition never re-opens a decision
        self.assertEqual(replay["operator_retired"] + replay["already_present"], 1)
        self.assertEqual([row[0] for row in self.rows()], [STATUS_PROPOSED])
        self.assertEqual(int(self.fresh().execute(RESURRECTION_SQL).fetchone()[0]), 0)



if __name__ == "__main__":
    import unittest

    unittest.main()
