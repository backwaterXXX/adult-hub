"""Durable scheduler scope and fair decision paging for the scheduled catalog pass.

Two NO-GO causes from ``docs/local/after832.M3XvP1BV/castgate-result.md``, reproduced on a
real PostgreSQL and pinned here after the fix:

* the scope of the scheduled pass was a call argument, so the slot returned to the general
  policy on the next restart and one unrestricted batch moved foreign rows. The scope is
  now a stored row the scheduler entry reads back on every cycle, and a stored scope that
  cannot be honoured runs nothing instead of falling back to the whole pass;
* a narrowed pass re-read the same page while rows it must not decide filled the window,
  so a claim filed behind a backlog longer than one batch was unreachable at any limit.
  A narrowed pass now carries its own queue position and steps over such a page.

What did not change is the default: nothing stored is still the released full pass, and
the rule stays switched off in the registry until an operator enables it. Synthetic data
only; an isolated TEST_DATABASE_URL is required.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
from unittest import mock

from common import automation
from common import catalog_automation_control as control
from common import db
from tests.test_castonly_scope_2812 import ACTOR, LEGACY_ROWS, NAME, RULE, ScopeBase

FOREIGN = "phash"
OTHER_RULE = "auto_apply.canonical_credit_spelling"
SNAPSHOT_KEYS = ("legacy", "legacy_meta", "metadata", "claims", "cast", "decisions",
                 "states", "registry", "films")


class CastFixBase(ScopeBase):
    """The engine call the scheduler makes, plus the pieces of state it stores."""

    def backlog(self, count=40):
        """A credit claim sitting behind a page of claims this scope must not decide."""
        self.credit_case()
        self.legacy_pending(count)
        self.foreign_proposals(count)
        self.legacy_count = count
        with self.conn:
            self.conn.execute("UPDATE video_proposals SET created_at ="
                              " created_at - interval '2 hours' WHERE source = %s",
                              (FOREIGN,))
        self.enable()

    def meta_row(self, key):
        row = self.conn.execute("SELECT value FROM meta WHERE key = %s", (key,)).fetchone()
        if row is None or row[0] is None:
            return None
        return (row[0].decode("utf-8") if isinstance(row[0], (bytes, bytearray))
                else str(row[0]))

    def write_meta(self, key, value):
        with self.conn:
            self.conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s)"
                              " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                              (key, value))

    def positions(self):
        return automation.stored_decision_cursors(self.conn)

    def scheduled(self, *, limit=25, dry_run=False, rule_ids=None):
        """The scheduled entry point, not the engine call, so the stored scope applies."""
        with self.conn:
            return automation.scheduled_pass(self.conn, limit=limit, dry_run=dry_run,
                                             actor=ACTOR, explicit_rule_ids=rule_ids)

    def snapshot(self):
        state = self.fingerprint()
        return {key: state[key] for key in SNAPSHOT_KEYS}

    def declare(self, rule_ids=(RULE,)):
        with self.conn:
            return control.set_scheduler_scope(self.conn, list(rule_ids), actor=ACTOR)

    def cycle(self, *, per_run=25):
        """One real daemon cycle. The entry opens its own connection, so the only thing a
        later cycle can inherit is what the database holds - which is the point."""
        from sync import runner, sync_settings

        for name in ("_automation_empty_streak", "_automation_fail_streak"):
            self.addCleanup(setattr, runner, name, getattr(runner, name))
        with mock.patch.object(runner, "DB_URL", self.db_url), \
                mock.patch.object(sync_settings, "CATALOG_AUTOMATION_PER_RUN", per_run):
            return runner._run_independent_catalog_automation()

    def restart(self):
        """A new session on the same database: what is not stored is not remembered."""
        other = db.connect(self.db_url)
        self.addCleanup(other.close)
        return other

    def foreign_rows(self):
        return self.conn.execute(
            "SELECT status, coalesce(decided_by, '') FROM video_proposals"
            " WHERE source = %s", (FOREIGN,)).fetchall()

    def exact_position(self, proposal_id):
        row = self.conn.execute(
            "SELECT extract(epoch FROM created_at) * 1000000 FROM video_proposals"
            " WHERE proposal_id = %s", (proposal_id,)).fetchone()
        return int(row[0]) if row else None


class StoredScopeSurvivesARestart(CastFixBase):
    def test_nothing_stored_is_still_the_released_full_pass(self):
        self.credit_case()
        self.legacy_pending()
        self.enable()

        summary = control.scope_summary(self.conn)
        self.assertFalse(summary["stored"]["declared"])
        self.assertEqual((summary["error"], summary["source"]), (None, "stored"))
        self.assertFalse(summary["next_pass_is_scoped"])

        report = self.scheduled(limit=25)
        self.assertIsNone(report["scope"]["requested"])
        self.assertEqual(report["scope"]["skipped_stages"], [])
        self.assertNotIn("skipped", report["legacy_policy"])
        self.assertEqual(report["legacy_policy"]["deferred"], LEGACY_ROWS,
                         "the scheduled default still runs the general policy")
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))

    def test_a_stored_scope_answers_after_the_connection_that_set_it_is_gone(self):
        self.backlog(5)
        self.declare()

        other = self.restart()
        with other:
            report = automation.scheduled_pass(other, limit=25, actor=ACTOR)
        self.assertEqual(report["scope"]["requested"], [RULE])
        self.assertEqual(report["scene_credit_claims"]["skipped"], "")
        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(self.cast_of(), [NAME])
        for stage in ("cast_corrections", "legacy_policy"):
            self.assertEqual(report[stage]["skipped"], "outside_rule_scope", stage)

    def test_the_real_scheduler_cycle_keeps_the_scope_for_many_cycles(self):
        self.backlog(5)
        self.declare()

        self.assertEqual(self.cycle()[:2], (True, False))
        self.assertEqual(self.cast_of(), [NAME], "cycle one is scoped, not general")
        settled = self.snapshot()
        for _ in range(4):
            success, overlap, delay = self.cycle()
            self.assertTrue(success)
            self.assertFalse(overlap)
            self.assertGreater(delay, 0)
        self.assertEqual(self.snapshot(), settled, "a settled queue stays settled")
        self.assertEqual(len(self.journals()), 1)
        self.assertEqual({str(row[0]) for row in self.foreign_rows()}, {"pending"})

    def test_the_facade_the_library_sync_stage_calls_reads_the_same_row(self):
        from sync import sync as sync_core

        self.backlog(5)
        self.declare()
        with self.conn:
            report = sync_core.run_catalog_automation(self.conn, limit=25)
        self.assertEqual(report["scope"]["requested"], [RULE])
        self.assertEqual(report["legacy_policy"]["skipped"], "outside_rule_scope")
        self.assertEqual(self.cast_of(), [NAME])

    def test_releasing_the_scope_is_an_explicit_operator_act(self):
        self.backlog(5)
        self.declare()
        with self.conn:
            state = control.clear_scheduler_scope(self.conn, actor=ACTOR)
        self.assertFalse(state["declared"])
        self.assertEqual([entry["action"] for entry in state["history"]],
                         ["declare", "clear"], "the release stays in the audit trail")

        report = self.scheduled(limit=25)
        self.assertIsNone(report["scope"]["requested"])
        self.assertEqual(report["legacy_policy"]["deferred"], self.legacy_count,
                         "a clear really returns the slot to the general policy")

    def test_declaring_the_same_scope_twice_changes_nothing(self):
        first = self.declare()
        again = self.declare()
        self.assertEqual(first, again)
        self.assertEqual(len(again["history"]), 1)
        self.declare([RULE, OTHER_RULE])
        grown = control.load_scheduler_scope(self.conn)[0]
        self.assertEqual(grown["rule_ids"], sorted([RULE, OTHER_RULE]))
        self.assertEqual([entry["action"] for entry in grown["history"]],
                         ["declare", "declare"])

    def test_the_default_off_rule_is_not_switched_on_by_a_scope(self):
        self.credit_case()
        self.legacy_pending()
        with self.conn:
            automation.ensure_rules(self.conn)
        self.declare()
        enabled = self.conn.execute("SELECT enabled FROM automation_rules WHERE rule_id = %s",
                                    (RULE,)).fetchone()[0]
        self.assertFalse(bool(enabled), "binding the scope is not enabling the rule")
        report = self.scheduled(limit=25)
        self.assertEqual(report["scene_credit_claims"]["skipped"], "rule_disabled")
        self.assertEqual(self.cast_of(), [])
        self.assertEqual(report["legacy_policy"]["skipped"], "outside_rule_scope")


class ABrokenScopeRunsNothing(CastFixBase):
    CORRUPT = {
        "not json": "confirmed scene credit",
        "a list": "[]",
        "an empty scope": '{"declared": true, "rule_ids": []}',
        "an unknown rule": '{"declared": true, "rule_ids": ["auto_apply.nope"]}',
        "no declared flag": '{"rule_ids": ["auto_apply.confirmed_scene_credit"]}',
        "rules of the wrong type": '{"declared": true, "rule_ids": 5}',
        "a bare string": '"confirmed"',
        "a null row": "null",
    }

    def assert_general_policy_did_not_run(self, before, report):
        self.assertTrue(report["scope_refused"], report)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["considered"], 0)
        self.assertEqual(self.cast_of(), [])
        self.assertEqual(self.journals(), [])
        self.assertEqual(self.positions(), {}, "a refused pass holds no queue position")
        self.assertEqual(self.snapshot(), before)

    def test_each_unusable_stored_scope_stops_the_pass(self):
        self.backlog(5)
        for label, value in self.CORRUPT.items():
            with self.subTest(label):
                self.write_meta(control.SCHEDULER_SCOPE_KEY, value)
                before = self.snapshot()
                report = self.scheduled(limit=25)
                self.assertTrue(report["scope_error"], report)
                self.assertEqual(report["scope_source"], "stored")
                self.assert_general_policy_did_not_run(before, report)

    def test_the_scheduler_cycle_refuses_rather_than_widening(self):
        self.backlog(5)
        self.write_meta(control.SCHEDULER_SCOPE_KEY,
                        '{"declared": true, "rule_ids": ["auto_apply.nope"]}')
        before = self.snapshot()
        success, overlap, delay = self.cycle()
        self.assertFalse(success, "the slot reports a failure it can be paged for")
        self.assertFalse(overlap)
        self.assertGreater(delay, 0, "and it backs off instead of spinning on the same row")
        with self.conn:
            report = automation.scheduled_pass(self.conn, limit=25, actor=ACTOR)
        self.assert_general_policy_did_not_run(before, report)
        deferred = int(self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals"
            " WHERE status = 'deferred'").fetchone()[0])
        self.assertEqual(deferred, 0, "the general policy did not run in its place")

    def test_an_unreadable_scope_row_is_reported_not_guessed(self):
        class Unreadable:
            def execute(self, *args, **kwargs):
                raise RuntimeError("db down")

        state, error = control.load_scheduler_scope(Unreadable())
        self.assertIsNone(state)
        self.assertEqual(error, "read_failed:RuntimeError")
        resolved = control.resolve_scheduler_scope(Unreadable())
        self.assertIsNone(resolved["rule_ids"])
        self.assertEqual((resolved["source"], resolved["error"]),
                         ("stored", "read_failed:RuntimeError"))
        state, error = control.load_scheduler_scope(None)
        self.assertEqual((state["declared"], error), (False, None))

    def test_an_argument_scope_is_validated_before_anything_runs(self):
        self.backlog(5)
        before = self.snapshot()
        report = self.scheduled(limit=25, rule_ids=["auto_apply.nope"])
        self.assertEqual((report["scope_error"], report["scope_source"]),
                         ("unknown_rule:auto_apply.nope", "argument"))
        self.assert_general_policy_did_not_run(before, report)

    def test_writing_an_unusable_scope_is_refused_at_the_door(self):
        self.backlog(5)
        for value, reason in (([], "empty_scope"), (["auto_apply.nope"], "unknown_rule"),
                              (["  "], "empty_scope"), (None, "invalid_rule_ids"),
                              (RULE, "invalid_rule_ids")):
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                with self.conn:
                    control.set_scheduler_scope(self.conn, value, actor=ACTOR)
            self.assertIn(reason, str(caught.exception))
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))
        with self.assertRaises(ValueError):
            with self.conn:
                control.set_scheduler_scope(self.conn, [RULE], actor="  ")
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))


class DecisionsPageFairly(CastFixBase):
    def scoped_backlog(self, count):
        """Stepping over a page is what a narrowed pass does, so the scope is stored."""
        self.backlog(count)
        self.declare()

    def test_a_full_page_of_foreign_claims_is_stepped_over_not_re_read(self):
        self.scoped_backlog(40)
        first = self.scheduled(limit=25)
        self.assertEqual((first["considered"], first["out_of_scope"], first["auto_applied"]),
                         (25, 25, 0))
        entry = self.positions()[automation.scope_signature([RULE])]
        self.assertEqual(entry["proposal_id"], first["decision_cursor"]["after_proposal_id"])
        self.assertEqual(entry["at_us"], self.exact_position(entry["proposal_id"]),
                         "the position is the row's own time, not a truncated second")
        self.assertFalse(first["decision_cursor"]["rewound"])

        second = self.scheduled(limit=25)
        self.assertEqual((second["considered"], second["out_of_scope"]), (16, 15))
        self.assertEqual(second["auto_applied"], 1, "the claim behind the backlog is reached")
        self.assertEqual(self.cast_of(), [NAME])
        self.assertEqual(second["decision_cursor"]["before"], entry["at_us"])
        self.assertEqual(self.positions(), {}, "a page that held work needs no position")

    def test_the_position_survives_a_restart_so_the_walk_continues(self):
        self.scoped_backlog(40)
        self.scheduled(limit=25)
        stored = self.positions()
        self.assertTrue(stored)

        other = self.restart()
        with other:
            report = automation.scheduled_pass(other, limit=25, actor=ACTOR)
        self.assertEqual(report["decision_cursor"]["before"],
                         stored[automation.scope_signature([RULE])]["at_us"],
                         "the new session picked the walk up where the old one stopped")
        self.assertEqual(report["considered"], 16)
        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(self.positions(), {}, "the page that held work needs no position")

    def test_the_ring_returns_to_the_head_without_repeating_a_decision(self):
        self.scoped_backlog(40)
        self.scheduled(limit=25)
        position = self.positions()[automation.scope_signature([RULE])]["at_us"]
        second = self.scheduled(limit=25)
        self.assertEqual(second["decision_cursor"]["before"], position)
        self.assertEqual(self.positions(), {})

        third = self.scheduled(limit=25)
        self.assertIsNone(third["decision_cursor"]["before"], "the walk starts over")
        self.assertEqual((third["considered"], third["out_of_scope"], third["auto_applied"]),
                         (25, 25, 0))
        self.assertEqual(len(self.journals()), 1, "the ring does not re-decide the credit")
        self.assertEqual(self.cast_of(), [NAME])

    def test_a_longer_backlog_is_crossed_in_a_bounded_number_of_cycles(self):
        self.scoped_backlog(60)
        reached = 0
        for index in range(1, 6):
            report = self.scheduled(limit=25)
            self.assertLessEqual(report["considered"], 25, "a batch stays a batch")
            if report["auto_applied"]:
                reached = index
                break
        self.assertEqual(reached, 3, "one page per cycle, so ceil(60 / 25) + 1")
        self.assertEqual(self.cast_of(), [NAME])

    def test_dry_run_reads_from_the_head_and_moves_nothing(self):
        self.scoped_backlog(40)
        before = self.snapshot()
        report = self.scheduled(limit=25, dry_run=True)
        self.assertEqual(report["considered"], 25)
        self.assertEqual((report["decision_cursor"]["before"],
                          report["decision_cursor"]["after"]), (None, None))
        self.assertEqual(self.positions(), {})
        self.assertIsNone(self.meta_row(automation.DECISION_CURSOR_KEY))
        self.assertEqual(self.snapshot(), before)

        real = self.scheduled(limit=25)
        self.assertIsNone(real["decision_cursor"]["before"],
                          "a dry run did not consume the page it reported")

    def test_an_unscoped_pass_never_holds_a_decision_position(self):
        self.backlog(40)
        report = self.scoped(dry_run=False, limit=25, rule_ids=None)
        self.assertNotIn("decision_cursor", report, "the released report shape is unchanged")
        self.assertIsNone(self.meta_row(automation.DECISION_CURSOR_KEY))
        self.assertEqual(self.positions(), {})
        self.assertGreater(report["legacy_policy"]["deferred"], 0,
                           "the general pass still works the whole queue")

    def test_two_scopes_carry_their_own_positions(self):
        self.scoped_backlog(40)
        signature = automation.scope_signature([RULE])
        other = automation.scope_signature([OTHER_RULE])

        self.scheduled(limit=25)
        position = self.positions()[signature]
        self.scheduled(limit=25, rule_ids=[OTHER_RULE])
        self.assertEqual(self.positions()[signature], position,
                         "another scope walked its own queue, not this one")
        self.assertIn(other, self.positions())

        resumed = self.scheduled(limit=25)
        self.assertEqual(resumed["considered"], 16, "the credit scope resumed its own walk")
        self.assertEqual(resumed["auto_applied"], 1)
        self.assertEqual(list(self.positions()), [other])
        self.assertEqual(self.cast_of(), [NAME])

    def test_stepping_over_a_page_leaves_every_foreign_row_alone(self):
        self.scoped_backlog(40)
        before = self.snapshot()
        self.scheduled(limit=25)
        second = self.scheduled(limit=25)
        self.assertEqual((second["failed"], second["scope_untouched_errors"]), (0, 0))
        stateful = int(self.conn.execute(
            "SELECT count(*) FROM automation_proposal_state s"
            " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
            " WHERE p.source = %s", (FOREIGN,)).fetchone()[0])
        self.assertEqual(stateful, 0, "no deferral or backoff written to step over a row")
        self.assertEqual({str(row[0]) for row in self.foreign_rows()}, {"pending"})
        after = self.snapshot()
        self.assertEqual(after["claims"], before["claims"])
        self.assertEqual(after["legacy"], before["legacy"])
        self.assertEqual(after["metadata"], before["metadata"])
        self.assertEqual(after["registry"], before["registry"])

    def test_a_human_decision_and_a_rollback_survive_the_walk(self):
        self.scoped_backlog(40)
        with self.conn:
            self.conn.execute("UPDATE telegram_performer_proposals SET status = 'approved',"
                              " performer_id = 'stashdb:synthetic-credit'"
                              " WHERE id = (SELECT min(id) FROM telegram_performer_proposals)")
            self.conn.execute("UPDATE video_proposals SET status = 'rejected',"
                              " decided_by = 'human:reviewer'"
                              " WHERE proposal_id = (SELECT min(proposal_id)"
                              " FROM video_proposals WHERE source = %s)", (FOREIGN,))
        before = self.snapshot()
        self.scheduled(limit=25)
        self.scheduled(limit=25)
        self.assertEqual(self.cast_of(), [NAME])

        decision = self.journals()[0]
        with self.conn:
            back = automation.revert_decision(self.conn, decision, dry_run=False, actor=ACTOR)
        self.assertTrue(back["ok"], back)
        self.assertEqual(self.cast_of(), [])
        after = self.scheduled(limit=25)
        self.assertEqual(after["auto_applied"], 0, "a rollback is not quietly undone")
        self.assertEqual(self.cast_of(), [])
        self.assertEqual(len(self.conn.execute(
            "SELECT 1 FROM telegram_performer_proposals WHERE status = 'approved'"
            " AND performer_id = 'stashdb:synthetic-credit'").fetchall()), 1,
            "the operator's own answer is still there")
        self.assertEqual([list(row) for row in self.conn.execute(
            "SELECT status, decided_by FROM video_proposals"
            " WHERE decided_by = 'human:reviewer'").fetchall()],
            [["rejected", "human:reviewer"]])
        self.assertEqual(self.snapshot()["legacy"], before["legacy"])


class SchedulerScopeTool(CastFixBase):
    def setUp(self):
        super().setUp()
        self.tool = importlib.import_module("tools.catalog_automation")
        opened = []

        def connect():
            conn = db.connect(self.db_url)
            opened.append(conn)
            return conn

        original = self.tool._connect
        self.tool._connect = connect
        self.addCleanup(setattr, self.tool, "_connect", original)

        def close_all():
            for conn in opened:
                conn.rollback()
                conn.close()

        self.addCleanup(close_all)
        self.stdout = io.StringIO()

    def run_tool(self, argv):
        self.stdout.seek(0)
        self.stdout.truncate(0)
        with contextlib.redirect_stdout(self.stdout):
            code = self.tool.main(argv)
        return code, json.loads(self.stdout.getvalue())

    def test_reading_the_scope_writes_nothing(self):
        self.backlog(5)
        code, payload = self.run_tool(["--scheduler-scope"])
        self.assertEqual((code, payload["ok"]), (0, True))
        self.assertEqual(payload["mode"], "scheduler_scope")
        self.assertFalse(payload["applied"])
        self.assertFalse(payload["scope"]["declared"])
        self.assertFalse(payload["scope"]["next_pass_is_scoped"])
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))

    def test_writing_the_scope_needs_apply(self):
        self.backlog(5)
        code, payload = self.run_tool(["--set-scheduler-scope", RULE, "--actor", ACTOR])
        self.assertEqual((code, payload["ok"]), (2, False))
        self.assertEqual(payload["would_write"], [RULE])
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))

        code, payload = self.run_tool(["--set-scheduler-scope", RULE, "--apply",
                                       "--actor", ACTOR])
        self.assertEqual((code, payload["ok"]), (0, True))
        self.assertTrue(payload["applied"])
        self.assertTrue(payload["declared"])
        self.assertEqual(payload["scope"]["next_pass_rule_ids"], [RULE])
        self.assertEqual(self.positions(), {})

        report = self.scheduled(limit=25)
        self.assertEqual(report["scope"]["requested"], [RULE])
        self.assertEqual(self.cast_of(), [NAME], "what the tool stored is what runs")

    def test_the_tool_reports_a_scope_it_cannot_honour(self):
        self.backlog(5)
        self.write_meta(control.SCHEDULER_SCOPE_KEY, '{"declared": true, "rule_ids": []}')
        code, payload = self.run_tool(["--scheduler-scope"])
        self.assertEqual((code, payload["ok"]), (3, False))
        self.assertEqual(payload["scope"]["error"], "empty_scope")
        self.assertFalse(payload["scope"]["next_pass_is_scoped"])
        before = self.snapshot()
        report = self.scheduled(limit=25)
        self.assertTrue(report["scope_refused"])
        self.assertEqual(self.snapshot(), before, "and nothing ran in its place")

    def test_opposites_and_a_foreign_scope_are_refused(self):
        self.backlog(5)
        code, payload = self.run_tool(["--set-scheduler-scope", RULE,
                                       "--clear-scheduler-scope", "--apply"])
        self.assertEqual((code, payload["ok"]), (2, False))
        self.assertIn("opposites", payload["error"])
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))

        code, payload = self.run_tool(["--rule", RULE, "--scheduler-scope"])
        self.assertEqual(code, 2, "--rule is a scope of its own")
        self.assertEqual(payload["mode"], "scope_refused")

        code, payload = self.run_tool(["--set-scheduler-scope", "auto_apply.nope",
                                       "--apply", "--actor", ACTOR])
        self.assertEqual((code, payload["ok"]), (2, False))
        self.assertIsNone(self.meta_row(control.SCHEDULER_SCOPE_KEY))

    def test_the_status_line_shows_the_scope_and_the_stop_separately(self):
        self.backlog(5)
        self.declare()
        code, payload = self.run_tool(["--status"])
        self.assertEqual((code, payload["ok"]), (0, True))
        status = payload["status"]
        self.assertEqual(status["stop_state"], "running")
        self.assertIsNone(status["error"], "the stop answer stays about the stop")
        self.assertEqual(status["scheduler_scope"]["next_pass_rule_ids"], [RULE])
        self.assertIsNone(status["scope_error"])

        with self.conn:
            control.set_stop_state(self.conn, True, actor=ACTOR, reason="synthetic")
        code, payload = self.run_tool(["--status"])
        self.assertTrue(payload["status"]["effective_stopped"])
        self.assertEqual(payload["status"]["scheduler_scope"]["next_pass_rule_ids"], [RULE],
                         "stopping the writes does not forget the scope")
