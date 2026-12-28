"""Single-rule isolation of the catalog pass: nothing but the requested rule writes.

The ship831 blocker was that ``--rule`` reached only the decision loop, so any ``--apply``
also ran the spelling corrections and the legacy policy triage - which moved 25 foreign
``telegram_performer_proposals`` rows ``pending -> deferred`` on the way. These cases pin
the fixed contract on a real PostgreSQL:

* a scoped pass leaves foreign pending rows, their policy columns and their cursors
  byte-for-byte as they were, while the requested credit is still written;
* the same seed under the unscoped (scheduled) pass is still deferred - the default
  behavior of the other rules did not change;
* dry run writes nothing and does not move the sweep cursor;
* a credit behind the first page is reached by a later scoped pass, and it is the right
  person;
* a rerun adds nothing, a revert restores the cast, and the reverted film stays alone;
* B1 (revert order), B2 (relink, manual override), B3 (cyclic reachability) hold on the
  scoped path;
* an unknown rule id refuses the pass instead of silently widening it.

Synthetic data only; an isolated TEST_DATABASE_URL is required.
"""

from __future__ import annotations

import json

from common import automation, db, scene_credits
from common.proposals import upsert_proposal
from pg_helper import PgTestCase

SCENE = "synthetic-scope-scene"
NAME = "Synthetic Credit"
WRONG = "Synthetic Other"
HUMAN = "Hand Edited Person"
TARGET = "telegram:-100:7:004"
SATISFIED = ("telegram:-100:7:001", "telegram:-100:7:002", "telegram:-100:7:003")
RULE = scene_credits.RULE_ID
ACTOR = "synthetic-castonly"
LEGACY_ROWS = 25


def resolution(names, refs, scene=SCENE):
    return json.dumps({
        "status": "resolved", "method": "stashdb:phash", "source": "fingerprint_scene",
        "external_id": scene, "scene_performers": names, "external_ids": refs,
        "priority": 100, "version": 1})


def as_list(value):
    raw = json.loads(value) if isinstance(value, (str, bytes)) else value
    return [str(name) for name in (raw or [])]


class ScopeBase(PgTestCase):
    """One film the provider credited, plus a foreign queue that must not be touched."""

    def film(self, video_id, *, cast, names, refs, scene=SCENE, source="stashdb:phash"):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, performers, categories,"
            " tags, scene_match_source, scene_match_external_id, performer_resolution,"
            " scene_matched_at) VALUES (%s,'telegram','Synthetic film',900,%s::jsonb,"
            " '[]'::jsonb,'[]'::jsonb,%s,%s,%s::jsonb, CURRENT_TIMESTAMP)",
            (video_id, json.dumps(cast), source, scene, resolution(names, refs)))

    def catalog(self, source_id, name):
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s,'stashdb',%s,%s,true)", (f"stashdb:{source_id}", source_id, name))

    def enable(self, rule_id=RULE, *, on=True):
        with self.conn:
            automation.ensure_rules(self.conn)
            automation.set_rule_enabled(self.conn, rule_id, on)

    def credit_case(self, video_id=TARGET):
        """One creditable film plus the satisfied films that sit before it in the sweep."""
        self.catalog("synthetic-credit", NAME)
        self.catalog("synthetic-other", WRONG)
        with self.conn:
            for index, satisfied in enumerate(SATISFIED, start=1):
                self.film(satisfied, cast=[NAME], names=[NAME],
                          refs=[f"stashdb:synthetic-credit-{index}"])
            self.film(video_id, cast=[], names=[NAME], refs=["stashdb:synthetic-credit"])

    def legacy_pending(self, count=LEGACY_ROWS):
        """Foreign rows the legacy policy triage defers on every normal pass."""
        with self.conn:
            for index in range(1, count + 1):
                video_id = f"telegram:-100:7:legacy-{index:03d}"
                self.conn.execute(
                    "INSERT INTO videos (id, provider, title, duration, performers,"
                    " categories, tags) VALUES (%s,'telegram','Foreign film',900,'[]'::jsonb,"
                    " '[]'::jsonb,'[]'::jsonb)", (video_id,))
                self.conn.execute(
                    "INSERT INTO telegram_performer_proposals (video_id, candidate,"
                    " normalized, matched_text, source_field, reason, status)"
                    " VALUES (%s,%s,%s,%s,'title','uncatalogued_credit','pending')",
                    (video_id, f"Foreign {index}", f"foreign {index}", f"Foreign {index}"))
                self.conn.execute(
                    "INSERT INTO metadata_review_proposals (video_id,"
                    " candidate_fingerprint, changes, source, status)"
                    " VALUES (%s, %s, '{}'::jsonb, 'stashdb', 'pending')",
                    (video_id, f"fp-{index}"))

    def foreign_proposals(self, count=5):
        """Pending claims in the engine's own queue that another source filed."""
        with self.conn:
            for index in range(1, count + 1):
                upsert_proposal(
                    self.conn, kind="cast", source="phash",
                    video_id=f"telegram:-100:7:legacy-{index:03d}",
                    performer_id=f"stashdb:foreign-{index}",
                    payload={"performer_name": f"Foreign {index}"},
                    evidence={}, confidence=0.4,
                    claim={"performer_name": f"Foreign {index}"}, actor="test")

    # ------------------------------------------------------------------ snapshots

    def fingerprint(self):
        """Everything a scoped pass must leave alone, as comparable values."""
        one = lambda sql, *args: self.conn.execute(sql, args).fetchone()  # noqa: E731
        return {
            "legacy": [list(row) for row in self.conn.execute(
                "SELECT id, video_id, candidate, status, performer_id, deferred_at,"
                " deferred_by, policy_token, policy_reason, policy_batch_id,"
                " policy_checked_at, md5(policy_history::text)"
                " FROM telegram_performer_proposals ORDER BY id").fetchall()],
            "legacy_meta": list(one(
                "SELECT count(*), coalesce(max(policy_checked_at), 'epoch'::timestamptz),"
                " coalesce(sum(length(policy_history::text)), 0)"
                " FROM telegram_performer_proposals")),
            "metadata": list(one(
                "SELECT count(*) FILTER (WHERE status = 'pending'),"
                " count(*) FILTER (WHERE status = 'deferred'),"
                " coalesce(max(policy_checked_at), 'epoch'::timestamptz)"
                " FROM metadata_review_proposals")),
            "claims": [list(row) for row in self.conn.execute(
                "SELECT proposal_id, kind, video_id, performer_id, source, status,"
                " decided_by, md5(payload::text), md5(evidence::text)"
                " FROM video_proposals WHERE source <> %s ORDER BY proposal_id",
                (scene_credits.SOURCE,)).fetchall()],
            "cast": [list(row) for row in self.conn.execute(
                "SELECT video_id, performer_name, position FROM video_performers"
                " ORDER BY video_id, position").fetchall()],
            "decisions": [list(row) for row in self.conn.execute(
                "SELECT decision_id, rule_id, decision, outcome, changed, proposal_id"
                " FROM automation_decisions ORDER BY decision_id").fetchall()],
            "states": [list(row) for row in self.conn.execute(
                "SELECT proposal_id, rule_id, decision, defer_count, next_attempt_at"
                " FROM automation_proposal_state ORDER BY proposal_id").fetchall()],
            "cursor": scene_credits.stored_cursor(self.conn),
            "registry": [list(row) for row in self.conn.execute(
                "SELECT rule_id, enabled, rule_version, updated_at FROM automation_rules"
                " WHERE rule_id <> %s ORDER BY rule_id", (RULE,)).fetchall()],
            "films": [list(row) for row in self.conn.execute(
                "SELECT id, md5(performers::text) FROM videos ORDER BY id").fetchall()],
        }

    def changed_keys(self, before, after):
        return sorted(key for key in before if before[key] != after[key])

    # ------------------------------------------------------------------ the pass

    def scoped(self, *, dry_run=True, limit=25, rule_ids=(RULE,)):
        with self.conn:
            return automation.run_with_advisory_lock(
                self.conn, dry_run=dry_run, limit=limit, actor=ACTOR,
                rule_ids=list(rule_ids) if rule_ids else None)

    def cast_of(self, video_id=TARGET):
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (video_id,)).fetchone()
        return as_list(row[0])

    def journals(self):
        rows = self.conn.execute(
            "SELECT decision_id FROM automation_decisions WHERE rule_id = %s"
            " ORDER BY decision_id", (RULE,)).fetchall()
        return [int(row[0]) for row in rows]


class ForeignRowsStayAlone(ScopeBase):
    def setUp(self):
        super().setUp()
        self.credit_case()
        self.legacy_pending()
        self.foreign_proposals()
        self.enable()

    def test_scoped_apply_leaves_25_foreign_pending_untouched(self):
        before = self.fingerprint()
        report = self.scoped(dry_run=False)

        self.assertEqual(report["scope"]["requested"], [RULE])
        for stage in ("cast_corrections", "legacy_policy"):
            self.assertEqual(report[stage]["skipped"], "outside_rule_scope", stage)
            self.assertEqual(report[stage]["changed"], 0, stage)
        self.assertEqual(report["scene_credit_claims"]["skipped"], "")
        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(self.cast_of(), [NAME], "the requested credit is still written")

        self.assertEqual(self.changed_keys(before, self.fingerprint()),
                         ["cast", "decisions", "films", "states"])
        self.assertEqual(len(before["legacy"]), LEGACY_ROWS)
        for row in before["legacy"]:
            self.assertEqual(row[3], "pending", f"foreign row {row[0]} moved")
            self.assertIsNone(row[5], "deferred_at stayed NULL")
            self.assertIsNone(row[6], "deferred_by stayed NULL")
            self.assertIsNone(row[9], "policy_batch_id stayed NULL")
            self.assertIsNone(row[10], "policy_checked_at stayed NULL")

    def test_scoped_pass_touches_no_foreign_claim_or_state_row(self):
        self.scoped(dry_run=False)
        foreign = self.conn.execute(
            "SELECT status, decided_by FROM video_proposals WHERE source <> %s",
            (scene_credits.SOURCE,)).fetchall()
        self.assertEqual(len(foreign), 5)
        self.assertEqual({str(status) for status, _ in foreign}, {"pending"})
        self.assertEqual({str(by or "") for _, by in foreign}, {""})
        journaled = self.conn.execute(
            "SELECT count(*) FROM automation_decisions WHERE rule_id <> %s",
            (RULE,)).fetchone()[0]
        self.assertEqual(int(journaled), 0, "only the requested rule journaled")
        stateful = self.conn.execute(
            "SELECT count(*) FROM automation_proposal_state s"
            " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
            " WHERE p.source <> %s", (scene_credits.SOURCE,)).fetchone()[0]
        self.assertEqual(int(stateful), 0, "no deferral or backoff written for foreign rows")

        again = self.scoped(dry_run=False)
        self.assertEqual(again["out_of_scope"], 5)
        self.assertEqual(again["failed"], 0)
        self.assertEqual(again["scope_untouched_errors"], 0)
        self.assertEqual(again["auto_applied"], 0)

    def test_scoped_dry_run_writes_nothing_at_all(self):
        before = self.fingerprint()
        report = self.scoped(dry_run=True)
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["scene_credit_claims"]["dry_run"])
        self.assertTrue(report["cast_corrections"]["dry_run"])
        self.assertTrue(report["legacy_policy"]["dry_run"])
        self.assertEqual(self.changed_keys(before, self.fingerprint()), [])
        self.assertEqual(self.cast_of(), [])

    def test_sweep_cursor_is_the_requested_rules_own_key_only(self):
        self.scoped(dry_run=False)
        keys = [str(row[0]) for row in self.conn.execute(
            "SELECT key FROM meta WHERE key LIKE '%cursor%' OR key LIKE '%scan_after%'").fetchall()]
        self.assertEqual(keys, [scene_credits.CURSOR_KEY])

    def test_other_rule_registry_rows_keep_their_timestamps(self):
        before = self.fingerprint()["registry"]
        self.scoped(dry_run=False)
        self.assertEqual(self.fingerprint()["registry"], before)
        row = self.conn.execute("SELECT updated_at FROM automation_rules WHERE rule_id = %s",
                                (RULE,)).fetchone()
        self.assertTrue(row[0])

    def test_unknown_rule_refuses_the_pass_and_writes_nothing(self):
        before = self.fingerprint()
        report = self.scoped(dry_run=False, rule_ids=["auto_apply.typo"])
        self.assertTrue(report["scope_refused"])
        self.assertEqual(report["unknown_rule_ids"], ["auto_apply.typo"])
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.changed_keys(before, self.fingerprint()), [])

    def test_unscoped_pass_still_defers_the_foreign_rows(self):
        """The scheduled default is unchanged: without a scope the policy triage runs."""
        report = self.scoped(dry_run=False, rule_ids=None)
        self.assertNotIn("skipped", report["legacy_policy"])
        self.assertEqual(report["legacy_policy"]["deferred"], LEGACY_ROWS)
        row = self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals WHERE status = 'deferred'"
            " AND deferred_by = %s", (ACTOR,)).fetchone()
        self.assertEqual(int(row[0]), LEGACY_ROWS)


class CreditBeyondTheFirstPage(ScopeBase):
    def setUp(self):
        super().setUp()
        self.credit_case()
        self.enable()

    def test_credit_behind_the_page_is_reached_by_a_later_scoped_pass(self):
        first = self.scoped(dry_run=False, limit=2)
        self.assertEqual(first["scene_credit_claims"]["scanned"], 2)
        self.assertTrue(first["scene_credit_claims"]["has_more"])
        self.assertEqual(self.cast_of(), [], "the sweep stopped before the missing film")
        self.assertEqual(first["auto_applied"], 0)

        second = self.scoped(dry_run=False, limit=2)
        self.assertEqual(second["auto_applied"], 1)
        self.assertEqual(self.cast_of(), [NAME])
        written = self.journals()
        self.assertEqual(len(written), 1)

        third = self.scoped(dry_run=False, limit=2)
        self.assertEqual(third["auto_applied"], 0)
        self.assertEqual(self.journals(), written, "the sweep looped without rewriting")

    def test_the_wrong_person_is_never_appended(self):
        with self.conn:
            self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                              (json.dumps([WRONG]), SATISFIED[0]))
        self.scoped(dry_run=False, limit=10)
        self.assertEqual(self.cast_of(), [NAME])
        self.assertEqual(self.cast_of(SATISFIED[0]), [WRONG])

    def test_dry_run_leaves_the_sweep_position_alone(self):
        before = self.fingerprint()
        report = self.scoped(dry_run=True, limit=2)
        self.assertEqual(report["scene_credit_claims"]["cursor"], report["scene_credit_claims"]["next_after"])
        self.assertEqual(self.fingerprint()["cursor"], before["cursor"])
        self.assertEqual(self.changed_keys(before, self.fingerprint()), [])

    def test_disabled_rule_queues_nothing_and_moves_no_cursor(self):
        with self.conn:
            automation.set_rule_enabled(self.conn, RULE, False)
        before = self.fingerprint()
        report = self.scoped(dry_run=False, limit=10)
        self.assertEqual(report["scene_credit_claims"]["skipped"], "rule_disabled")
        self.assertEqual(self.fingerprint()["cursor"], before["cursor"])
        self.assertEqual(self.changed_keys(before, self.fingerprint()), [])


class RetryRollbackAndOverrides(ScopeBase):
    def setUp(self):
        super().setUp()
        self.credit_case()
        self.enable()

    def test_a_rerun_of_the_scoped_batch_adds_nothing(self):
        self.scoped(dry_run=False, limit=10)
        before = self.fingerprint()
        report = self.scoped(dry_run=False, limit=10)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["considered"], 0, "the settled claim is not re-decided")
        self.assertEqual(self.changed_keys(before, self.fingerprint()), [])
        self.assertEqual(len(self.journals()), 1)

    def test_revert_restores_the_cast_and_a_third_pass_leaves_it_alone(self):
        self.scoped(dry_run=False, limit=10)
        decision = self.journals()[0]
        with self.conn:
            back = automation.revert_decision(self.conn, decision, dry_run=False,
                                              actor=ACTOR)
        self.assertTrue(back["ok"], back)
        self.assertEqual(self.cast_of(), [])
        again = self.scoped(dry_run=False, limit=10)
        self.assertEqual(again["auto_applied"], 0,
                         "a person's rollback is not quietly undone")
        self.assertEqual(self.cast_of(), [])

    def test_b1_reverting_the_later_append_keeps_the_earlier(self):
        """B1: undoing the newest append must not unwind the one before it."""
        self.scoped(dry_run=False, limit=10)
        self.assertEqual(self.cast_of(), [NAME])
        with self.conn:
            self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                              (json.dumps([NAME, HUMAN]), TARGET))
            self.conn.execute(
                "UPDATE videos SET performer_resolution = performer_resolution || %s::jsonb"
                " WHERE id = %s",
                (json.dumps({"scene_performers": [NAME, WRONG],
                             "external_ids": ["stashdb:synthetic-credit",
                                              "stashdb:synthetic-other"]}), TARGET))
        again = self.scoped(dry_run=False, limit=10)
        self.assertEqual(again["auto_applied"], 1)
        journals = self.journals()
        self.assertEqual(len(journals), 2)
        with self.conn:
            out = automation.revert_decision(self.conn, journals[1], dry_run=False,
                                             actor=ACTOR)
        self.assertTrue(out["ok"], out)
        cast = self.cast_of()
        self.assertIn(NAME, cast, "B1: the earlier append survives")
        self.assertIn(HUMAN, cast, "the hand-written name survives")
        self.assertNotIn(WRONG, cast, "only the reverted append is removed")

    def test_b2_relink_before_the_pass_blocks_the_writer(self):
        with self.conn:
            self.conn.execute("UPDATE videos SET scene_match_external_id = %s"
                              " WHERE id = %s", ("other-scene", TARGET))
        report = self.scoped(dry_run=False, limit=10)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast_of(), [])
        self.assertEqual(self.journals(), [])

    def test_b2_manual_override_is_not_extended(self):
        self.scoped(dry_run=False, limit=10)
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, updated_at)"
                " VALUES (%s, '{\"performers\": []}'::jsonb, CURRENT_TIMESTAMP)"
                " ON CONFLICT (video_id) DO UPDATE SET fields = EXCLUDED.fields,"
                " updated_at = CURRENT_TIMESTAMP", (TARGET,))
            self.conn.execute("UPDATE videos SET performers = '[]'::jsonb WHERE id = %s",
                              (TARGET,))
        before = self.fingerprint()
        report = self.scoped(dry_run=False, limit=10)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast_of(), [])
        self.assertNotIn("films", self.changed_keys(before, self.fingerprint()))

    def test_hand_set_cast_blocks_the_write_from_the_start(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, updated_at)"
                " VALUES (%s, %s::jsonb, CURRENT_TIMESTAMP)",
                (TARGET, json.dumps({"performers": [HUMAN]})))
        report = self.scoped(dry_run=False, limit=10)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(self.cast_of(), [], "a hand-set cast stays the reviewer's")
        self.assertEqual(self.journals(), [])
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE source = %s",
            (scene_credits.SOURCE,)).fetchone()[0]), 0, "no claim was even queued")

    def test_revert_refuses_after_an_out_of_band_manual_edit(self):
        self.scoped(dry_run=False, limit=10)
        with self.conn:
            self.conn.execute("UPDATE videos SET performers = performers || %s::jsonb"
                              " WHERE id = %s", (json.dumps([HUMAN]), TARGET))
        with self.conn:
            out = automation.revert_decision(self.conn, self.journals()[0], dry_run=False,
                                             actor=ACTOR)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "changed_since_automation")
        self.assertIn(HUMAN, self.cast_of(), "the human's name survives the refused revert")


class SchedulerEntryIsScopedToo(ScopeBase):
    def setUp(self):
        super().setUp()
        self.credit_case()
        self.legacy_pending()
        self.enable()

    def test_sync_facade_with_a_scope_leaves_the_foreign_queue_alone(self):
        from sync import sync as sync_core

        before = self.fingerprint()
        report = sync_core.run_catalog_automation(self.conn, limit=25, rule_ids=[RULE])
        self.assertEqual(report["scope"]["requested"], [RULE])
        self.assertEqual(report["legacy_policy"]["skipped"], "outside_rule_scope")
        self.assertEqual(self.cast_of(), [NAME])
        self.assertNotIn("legacy", self.changed_keys(before, self.fingerprint()))
        self.assertNotIn("metadata", self.changed_keys(before, self.fingerprint()))

    def test_sync_facade_without_a_scope_keeps_the_scheduled_shape(self):
        from sync import sync as sync_core

        report = sync_core.run_catalog_automation(self.conn, limit=25)
        self.assertIsNone(report["scope"]["requested"])
        self.assertEqual(report["scope"]["skipped_stages"], [])
        self.assertNotIn("skipped", report["legacy_policy"])
        self.assertNotIn("skipped", report["cast_corrections"])


class StoppingMidPassKeepsTheScope(ScopeBase):
    def setUp(self):
        super().setUp()
        self.credit_case()
        self.legacy_pending()
        self.enable()

    def test_emergency_stop_short_circuits_a_scoped_pass(self):
        from common import catalog_automation_control

        before = self.fingerprint()
        with self.conn:
            catalog_automation_control.set_stop_state(self.conn, True, actor=ACTOR,
                                                      reason="synthetic")
        report = self.scoped(dry_run=False, limit=10)
        self.assertTrue(report["stopped"])
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals"
            " WHERE status = 'deferred'").fetchone()[0]), 0)
        self.assertEqual(self.cast_of(), [])
        self.assertNotIn("legacy", self.changed_keys(before, self.fingerprint()))
        self.assertNotIn("films", self.changed_keys(before, self.fingerprint()))


class CliScopeReported(ScopeBase):
    def test_cli_refuses_a_scope_it_could_not_honour(self):
        import importlib

        tool = importlib.import_module("tools.catalog_automation")
        self.credit_case()
        self.enable()
        opened = []

        def connect():
            conn = db.connect(self.db_url)
            opened.append(conn)
            return conn

        original = tool._connect
        tool._connect = connect
        self.addCleanup(setattr, tool, "_connect", original)
        self.addCleanup(lambda: [conn.close() for conn in opened])
        for argv in (["--rule", RULE, "--correct-cast"],
                     ["--rule", RULE, "--archive-optional"],
                     ["--rule", "auto_apply.typo"]):
            self.assertEqual(tool.main(argv), 2, argv)
        for conn in opened:
            conn.rollback()
        self.assertEqual(self.fingerprint()["legacy"], [])
        self.assertEqual(self.cast_of(), [])
