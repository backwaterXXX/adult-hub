"""The fate of an unresolved catalog failure: one row per film and cause, capped, un-closed.

The audit used to count its failures and log them, and the count was gone as soon as the next
run replaced the report. These tests pin what becomes of a failure after the log line: which
films it names, how many rows it may hold, where a pass resumes, and that nothing calls it
resolved on its own. Every case runs on a real PostgreSQL database (``pg_helper``), because the
predicate, the ceiling and the cursor are all questions about rows.
"""

from pg_helper import PgTestCase

from common import automation
from common import automation_attention as attention
from common.catalog_audit import (FATE_CAUSES, MAX_SUBJECT_LIMIT, build_report,
                                  failure_subjects, tracked_causes)
from common.automation import (CATALOG_FATE_ACTOR, CATALOG_FATE_CLASS, CATALOG_FATE_CURSOR_KEY,
                               CATALOG_FATE_KIND, CATALOG_FATE_RULE_IDS, catalog_fate_cursor,
                               catalog_fate_line, close_catalog_fate, file_catalog_fates,
                               open_catalog_fate, open_catalog_fate_rows,
                               unresolved_catalog_fates)

SPLIT = "Twin Actor"
GAP = "Unclaimed Nobody"
_ROW_COLUMNS = ("decision_id", "video_id", "proposal_id", "kind", "rule_id", "decision",
                "outcome", "reason", "changed", "actor", "reverted_at", "reverted_by",
                "details")


def _checks(report):
    return {one["key"]: one for one in report["checks"]}


class CatalogFateCase(PgTestCase):
    """Fixtures that produce the two red catalog rules, and nothing else."""

    def _performer(self, canonical_id, name, videos=1, *, search=()):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats (canonical_id, canonical_name, search_names,"
                " video_count, has_photo) VALUES (%s,%s,%s,%s,false)"
                " ON CONFLICT (canonical_id) DO NOTHING",
                (canonical_id, name, list(search), videos))

    def _credit(self, video_id, name, position=None):
        """One credit on one film, at the next free slot.

        ``video_performers_video_id_position_key`` is unique on ``(video_id, position)``,
        so a fixed position would silently swallow a film's second credit.
        """
        with self.conn:
            self.conn.execute("INSERT INTO videos (id) VALUES (%s) ON CONFLICT DO NOTHING",
                              (video_id,))
            if position is None:
                position = int(self.conn.execute(
                    "SELECT COALESCE(max(position), -1) + 1 FROM video_performers"
                    " WHERE video_id = %s", (video_id,)).fetchone()[0])
            self.conn.execute(
                "INSERT INTO video_performers (video_id, performer_name, position)"
                " VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (video_id, name, position))

    def _fresh(self, *, hours_old=0):
        """The snapshot the audit expects: fresh enough, and its row count agrees."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats_meta (id, config_fingerprint, refreshed_at,"
                " row_count) VALUES (TRUE, 'test', now() - make_interval(hours => %s),"
                " (SELECT count(*) FROM performer_stats))"
                " ON CONFLICT (id) DO UPDATE SET"
                " refreshed_at = EXCLUDED.refreshed_at, row_count = EXCLUDED.row_count",
                (hours_old,))

    def _hidden(self, video_id):
        with self.conn:
            self.conn.execute("INSERT INTO dead_streams (video_id, reason) VALUES (%s,'gone')",
                              (video_id,))

    def _split_on(self, *video_ids):
        """One multi-word name held by two identities, showing on these films."""
        self._performer("fansdb:aaa", SPLIT)
        self._performer("stashdb:bbb", SPLIT)
        for video_id in video_ids:
            self._credit(video_id, SPLIT)

    def _gap_on(self, *video_ids):
        for video_id in video_ids:
            self._credit(video_id, GAP)

    def _broken_catalog(self, splits=("fate38-01",), gaps=("fate38-02",)):
        self._split_on(*splits)
        self._gap_on(*gaps)
        self._fresh()
        report = build_report(self.conn)
        self.assertEqual(report["failing"], 2)
        self.assertEqual(sorted(tracked_causes(report)), sorted(CATALOG_FATE_RULE_IDS))
        return report

    def _clean_catalog(self):
        self._performer("fansdb:aaa", "Known Guy", search=("known guy",))
        self._credit("fate38-01", "Known Guy")
        self._fresh()
        return build_report(self.conn)

    def _rows(self, cause, *, open_only=False):
        """Every fate row this cause's rule id holds, as a mapping of the shipped columns."""
        sql = f"SELECT {', '.join(_ROW_COLUMNS)} FROM automation_decisions WHERE rule_id = %s"
        if open_only:
            sql += " AND reverted_at IS NULL"
        return [dict(zip(_ROW_COLUMNS, row)) for row in self.conn.execute(
            sql + " ORDER BY video_id, decision_id", (CATALOG_FATE_RULE_IDS[cause],)).fetchall()]

    def _entry(self, summary, cause):
        return next(one for one in summary["causes"] if one["cause"] == cause)

    def _counters(self):
        """Every table a fate must not have touched, as one comparable snapshot."""
        return {table: int(self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                for table in ("videos", "video_performers", "performer_stats",
                              "video_proposals", "automation_proposal_state",
                              "automation_rules", "performer_catalog", "performer_photos")}


class TestTheAuditNamesItsFilms(CatalogFateCase):
    def test_a_failing_report_names_the_causes_it_carries(self):
        report = self._broken_catalog()
        self.assertEqual(set(tracked_causes(report)), set(CATALOG_FATE_RULE_IDS))
        self.assertEqual(sorted(FATE_CAUSES), ["duplicate_identities", "unresolved_credits"])

    def test_a_clean_report_carries_no_cause(self):
        report = self._clean_catalog()
        self.assertEqual(report["failing"], 0)
        self.assertEqual(tracked_causes(report), ())

    def test_an_info_check_names_no_film(self):
        """``unresolved_credits_inactive`` is INFO: it counts, and it files nothing."""
        self._credit("fate38-01", GAP)
        self._hidden("fate38-01")
        self._fresh()
        report = build_report(self.conn)
        self.assertEqual(_checks(report)["unresolved_credits_inactive"]["count"], 1)
        self.assertEqual(_checks(report)["unresolved_credits"]["count"], 0)
        self.assertEqual(tracked_causes(report), ())
        self.assertEqual(failure_subjects(self.conn, cause="credit_unclaimed", limit=5), [])

    def test_subjects_are_one_row_per_film_holding_the_cause(self):
        self._broken_catalog(splits=("fate38-01", "fate38-02", "fate38-03"))
        subjects = failure_subjects(self.conn, cause="identity_split", limit=MAX_SUBJECT_LIMIT)
        self.assertEqual([one["video_id"] for one in subjects],
                         ["fate38-01", "fate38-02", "fate38-03"])
        self.assertEqual(subjects[0]["names"], [SPLIT])
        self.assertEqual({one["cause"] for one in subjects}, {"identity_split"})

    def test_a_film_with_two_damages_of_one_cause_is_still_one_subject(self):
        self._broken_catalog(splits=("fate38-01",), gaps=("fate38-09",))
        self._performer("fansdb:ccc", "Other Twin")
        self._performer("stashdb:ddd", "Other Twin")
        self._credit("fate38-01", "Other Twin")
        subjects = failure_subjects(self.conn, cause="identity_split", limit=5)
        self.assertEqual([one["video_id"] for one in subjects], ["fate38-01"])
        self.assertEqual(subjects[0]["names"], ["Other Twin", SPLIT])

    def test_a_film_the_catalog_does_not_publish_is_not_a_subject(self):
        self._broken_catalog(splits=("fate38-01", "fate38-02"), gaps=("fate38-03",))
        self._hidden("fate38-02")
        self.assertEqual([one["video_id"] for one in
                          failure_subjects(self.conn, cause="identity_split", limit=5)],
                         ["fate38-01"])

    def test_a_page_starts_behind_the_film_the_last_page_stopped_at(self):
        self._broken_catalog(splits=("fate38-01", "fate38-02", "fate38-03", "fate38-04"),
                             gaps=("fate38-20",))
        first = failure_subjects(self.conn, cause="identity_split", limit=2)
        self.assertEqual([one["video_id"] for one in first], ["fate38-01", "fate38-02"])
        second = failure_subjects(self.conn, cause="identity_split",
                                  after=first[-1]["video_id"], limit=2)
        self.assertEqual([one["video_id"] for one in second], ["fate38-03", "fate38-04"])
        self.assertFalse({one["video_id"] for one in first}
                         & {one["video_id"] for one in second})

    def test_an_unknown_cause_has_no_population(self):
        self._broken_catalog()
        self.assertEqual(failure_subjects(self.conn, cause="made_up_cause", limit=5), [])


class TestAFateRowPerFilmAndCause(CatalogFateCase):
    def setUp(self):
        super().setUp()
        self.report = self._broken_catalog(splits=("fate38-01", "fate38-02"),
                                           gaps=("fate38-03", "fate38-04", "fate38-05"))
        self.summary = file_catalog_fates(self.conn, report=self.report)

    def test_every_failing_cause_files_one_row_per_film_it_sits_on(self):
        self.assertEqual(self.summary["filed"], 5)
        self.assertEqual(len(self._rows("identity_split")), 2)
        self.assertEqual(len(self._rows("credit_unclaimed")), 3)

    def test_the_fate_predicate_is_the_film_and_the_cause(self):
        self.assertIsNotNone(open_catalog_fate(self.conn, video_id="fate38-01",
                                              cause="identity_split"))
        self.assertIsNone(open_catalog_fate(self.conn, video_id="fate38-01",
                                           cause="credit_unclaimed"))
        self.assertIsNone(open_catalog_fate(self.conn, video_id="fate38-02",
                                           cause="credit_unclaimed"))
        self.assertIsNone(open_catalog_fate(self.conn, video_id="fate38-99",
                                           cause="identity_split"))
        self.assertIsNone(open_catalog_fate(self.conn, video_id="fate38-01", cause="unknown"))

    def test_the_cause_is_an_indexed_column_and_not_only_a_json_key(self):
        rows = self._rows("identity_split")
        self.assertEqual({str(row["rule_id"]) for row in rows},
                         {CATALOG_FATE_RULE_IDS["identity_split"]})
        self.assertEqual({str(row["video_id"]) for row in rows}, {"fate38-01", "fate38-02"})
        self.assertNotEqual(CATALOG_FATE_RULE_IDS["identity_split"],
                            CATALOG_FATE_RULE_IDS["credit_unclaimed"])
        for row in rows:
            self.assertEqual(automation._json(row["details"])["cause"], "identity_split")

    def test_a_fate_row_is_a_journal_entry_and_not_a_task(self):
        for row in self._rows("credit_unclaimed"):
            self.assertIsNone(row["proposal_id"])
            self.assertEqual(row["kind"], CATALOG_FATE_KIND)
            self.assertEqual(row["decision"], "defer")
            self.assertEqual(row["outcome"], "closed")
            self.assertFalse(row["changed"])
            self.assertEqual(row["actor"], CATALOG_FATE_ACTOR)
            self.assertIsNone(row["reverted_at"])

    def test_a_fate_reaches_no_queue_and_moves_no_data(self):
        self.assertEqual(attention.required_groups(self.conn), [])
        self.assertEqual(attention.optional_groups(self.conn), [])
        digest = automation.attention_digest(self.conn)
        self.assertFalse(digest["needs_attention"])
        self.assertEqual(digest["failed"], 0)
        self.assertEqual(attention.waiting_total(self.conn), 0)
        before = self._counters()
        again = file_catalog_fates(self.conn, report=build_report(self.conn))
        self.assertEqual(again["filed"], 0)
        self.assertEqual(self._counters(), before)
        self.assertEqual(attention.required_groups(self.conn), [])

    def test_a_fate_names_the_incident_it_came_from(self):
        for row in self._rows("identity_split"):
            details = automation._json(row["details"])
            self.assertEqual(details["check"], "duplicate_identities")
            self.assertEqual(details["class"], CATALOG_FATE_CLASS)
            self.assertEqual(details["reported"], 1)
            self.assertEqual(details["audit_generated_at"], self.report["generated_at"])
            self.assertEqual(details["names"], [SPLIT])
            self.assertGreater(details["recheck_seconds"], 0)
            self.assertLessEqual(len(details["note"]), automation.CATALOG_FATE_NOTE_MAX)

    def test_the_reason_a_person_reads_names_the_next_step(self):
        for row in self._rows("credit_unclaimed"):
            reason = str(row["reason"])
            self.assertIn("Catalog audit filed this as a failure", reason)
            self.assertIn("re-audited on the next pass", reason)
            self.assertIn("add the profile or correct the credit", reason)

    def test_dry_run_plans_without_writing_a_row_or_a_cursor(self):
        """Films nobody filed yet, so the plan has something to plan."""
        before = {cause: len(self._rows(cause)) for cause in CATALOG_FATE_RULE_IDS}
        report = self._broken_catalog(splits=("fate38-31", "fate38-32"),
                                      gaps=("fate38-33", "fate38-34", "fate38-35"))
        with self.conn:
            self.conn.execute("DELETE FROM meta WHERE key = %s", (CATALOG_FATE_CURSOR_KEY,))
        summary = file_catalog_fates(self.conn, report=report, dry_run=True)
        self.assertEqual(summary["filed"], 0)
        self.assertEqual(summary["planned"], 5)
        self.assertTrue(summary["dry_run"])
        self.assertEqual({cause: len(self._rows(cause)) for cause in CATALOG_FATE_RULE_IDS},
                         before)
        self.assertEqual(automation.catalog_fate_cursors(self.conn), {})
        self.assertIsNone(self.conn.execute("SELECT value FROM meta WHERE key = %s",
                                            (CATALOG_FATE_CURSOR_KEY,)).fetchone())


class TestTheSameFailureIsFiledOnce(CatalogFateCase):
    def test_ten_passes_over_the_same_damage_cost_one_row_per_film(self):
        self._broken_catalog(splits=("fate38-01", "fate38-02"), gaps=("fate38-03",))
        for _ in range(10):
            file_catalog_fates(self.conn, report=build_report(self.conn))
        self.assertEqual(len(self._rows("identity_split")), 2)
        self.assertEqual(len(self._rows("credit_unclaimed")), 1)

    def test_a_replay_reports_the_rows_it_found_instead_of_filing_them(self):
        report = self._broken_catalog()
        first = file_catalog_fates(self.conn, report=report)
        second = file_catalog_fates(self.conn, report=report)
        self.assertEqual(first["filed"], 2)
        self.assertEqual(second["filed"], 0)
        for entry in second["causes"]:
            self.assertEqual(entry["scanned"], entry["already"])
            self.assertEqual(entry["filed"], 0)

    def test_the_rows_one_failure_holds_are_capped(self):
        gaps = tuple(f"fate38-0{index}" for index in range(1, 7))
        self._broken_catalog(splits=("fate38-10",), gaps=gaps)
        summaries = [file_catalog_fates(self.conn, report=build_report(self.conn),
                                        batch=2, max_open=3) for _ in range(8)]
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="credit_unclaimed"), 3)
        self.assertEqual(len(self._rows("credit_unclaimed")), 3)
        skipped = [self._entry(one, "credit_unclaimed")["skipped"] for one in summaries]
        self.assertGreater(max(skipped), 0)
        last = self._entry(summaries[-1], "credit_unclaimed")
        self.assertEqual(last["ceiling"], 3)
        self.assertTrue(last["ceiling_hit"])
        self.assertTrue(last["skip_step"])
        self.assertLessEqual(len(self._rows("credit_unclaimed")),
                             automation.CATALOG_FATE_MAX_OPEN)

    def test_the_ceiling_of_one_cause_leaves_the_other_alone(self):
        splits = ("fate38-10", "fate38-11")
        gaps = tuple(f"fate38-0{index}" for index in range(1, 6))
        self._broken_catalog(splits=splits, gaps=gaps)
        for _ in range(6):
            file_catalog_fates(self.conn, report=build_report(self.conn), batch=2, max_open=2)
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="identity_split"), 2)
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="credit_unclaimed"), 2)

    def test_a_full_page_moves_the_cursor_and_a_short_page_returns_it(self):
        splits = tuple(f"fate38-0{index}" for index in range(1, 6))
        self._broken_catalog(splits=splits, gaps=("fate38-20",))
        file_catalog_fates(self.conn, report=build_report(self.conn), batch=2, max_open=2)
        self.assertEqual(catalog_fate_cursor(self.conn, "identity_split"), "fate38-02")
        file_catalog_fates(self.conn, report=build_report(self.conn), batch=2, max_open=2)
        self.assertEqual(catalog_fate_cursor(self.conn, "identity_split"), "fate38-04")
        for _ in range(8):
            file_catalog_fates(self.conn, report=build_report(self.conn), batch=2, max_open=5)
            if (len(self._rows("identity_split")) == 5
                    and not catalog_fate_cursor(self.conn, "identity_split")):
                break
        self.assertEqual(len(self._rows("identity_split")), 5)
        self.assertEqual(catalog_fate_cursor(self.conn, "identity_split"), "")

    def test_each_cause_keeps_its_own_position(self):
        splits = tuple(f"fate38-0{index}" for index in range(1, 5))
        gaps = tuple(f"fate38-2{index}" for index in range(1, 5))
        self._broken_catalog(splits=splits, gaps=gaps)
        file_catalog_fates(self.conn, report=build_report(self.conn), batch=2, max_open=2)
        self.assertEqual(automation.catalog_fate_cursors(self.conn),
                         {"identity_split": "fate38-02", "credit_unclaimed": "fate38-22"})
        for video_id in gaps:
            close_catalog_fate(self.conn, video_id=video_id, cause="credit_unclaimed")
        summary = file_catalog_fates(self.conn, report=build_report(self.conn),
                                     batch=2, max_open=2)
        self.assertEqual(self._entry(summary, "credit_unclaimed")["filed"], 2)
        self.assertEqual(self._entry(summary, "identity_split")["filed"], 0)
        self.assertEqual(automation.catalog_fate_cursors(self.conn),
                         {"identity_split": "fate38-04", "credit_unclaimed": "fate38-24"})
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="identity_split"), 2)
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="credit_unclaimed"), 2)

    def test_the_cursor_row_cannot_grow_with_the_catalog(self):
        films = tuple(f"fate38-0{index}" for index in range(1, 6))
        self._broken_catalog(splits=films, gaps=films)
        for _ in range(4):
            file_catalog_fates(self.conn, report=build_report(self.conn), batch=2, max_open=2)
        stored = self.conn.execute("SELECT value FROM meta WHERE key = %s",
                                   (CATALOG_FATE_CURSOR_KEY,)).fetchone()
        self.assertIsNotNone(stored)
        self.assertIsInstance(stored[0], str)
        self.assertLessEqual(len(automation.catalog_fate_cursors(self.conn)),
                             automation.CATALOG_FATE_CURSOR_CAUSES)

    def test_an_unreadable_cursor_reads_the_head_instead_of_refusing(self):
        report = self._broken_catalog()
        with self.conn:
            self.conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s)"
                              " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                              (CATALOG_FATE_CURSOR_KEY, "not json"))
        self.assertEqual(automation.catalog_fate_cursors(self.conn), {})
        self.assertEqual(catalog_fate_cursor(self.conn, "identity_split"), "")
        self.assertEqual(file_catalog_fates(self.conn, report=report)["filed"], 2)

    def test_an_unreadable_meta_table_is_no_position_rather_than_an_error(self):
        class Broken:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("meta is unreadable")

        self.assertEqual(automation.catalog_fate_cursors(Broken()), {})


class TestNothingCallsAFailureResolved(CatalogFateCase):
    def setUp(self):
        super().setUp()
        self.report = self._broken_catalog(splits=("fate38-01", "fate38-02"),
                                           gaps=("fate38-03",))
        file_catalog_fates(self.conn, report=self.report)

    def test_a_counter_dropping_to_zero_leaves_the_fate_open(self):
        with self.conn:
            self.conn.execute("DELETE FROM video_performers")
            self.conn.execute("DELETE FROM performer_stats")
        report = build_report(self.conn)
        self.assertEqual(tracked_causes(report), ())
        summary = file_catalog_fates(self.conn, report=report)
        self.assertEqual(summary["causes"], [])
        self.assertEqual(summary["filed"], 0)
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="identity_split"), 2)
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="credit_unclaimed"), 1)
        for cause in CATALOG_FATE_RULE_IDS:
            for row in self._rows(cause):
                self.assertIsNone(row["reverted_at"])

    def test_only_an_operator_closes_a_fate(self):
        result = close_catalog_fate(self.conn, video_id="fate38-01", cause="identity_split",
                                    actor="ci-test", reason="merged by hand")
        self.assertEqual(result["closed"], 1)
        closed = [row for row in self._rows("identity_split") if row["reverted_at"] is not None]
        self.assertEqual(len(closed), 1)
        self.assertEqual(str(closed[0]["video_id"]), "fate38-01")
        self.assertIn("ci-test", str(closed[0]["reverted_by"]))
        self.assertIn("catalog-fate:closed", str(closed[0]["reverted_by"]))
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="identity_split"), 1)

    def test_closing_one_film_leaves_the_others_open(self):
        close_catalog_fate(self.conn, video_id="fate38-01", cause="identity_split")
        self.assertIsNotNone(open_catalog_fate(self.conn, video_id="fate38-02",
                                              cause="identity_split"))
        self.assertIsNotNone(open_catalog_fate(self.conn, video_id="fate38-03",
                                              cause="credit_unclaimed"))

    def test_closing_is_idempotent(self):
        first = close_catalog_fate(self.conn, video_id="fate38-01", cause="identity_split")
        again = close_catalog_fate(self.conn, video_id="fate38-01", cause="identity_split")
        self.assertEqual((first["closed"], again["closed"]), (1, 0))
        self.assertEqual(len([row for row in self._rows("identity_split")
                              if row["reverted_at"] is not None]), 1)

    def test_a_closed_fate_is_reachable_again_while_the_damage_remains(self):
        close_catalog_fate(self.conn, video_id="fate38-01", cause="identity_split")
        self.assertIsNone(open_catalog_fate(self.conn, video_id="fate38-01",
                                           cause="identity_split"))
        summary = file_catalog_fates(self.conn, report=build_report(self.conn),
                                     batch=2, max_open=2)
        self.assertEqual(self._entry(summary, "identity_split")["filed"], 1)
        self.assertEqual(open_catalog_fate_rows(self.conn, cause="identity_split"), 2)
        self.assertEqual(len(self._rows("identity_split")), 3)
        reopened = [row for row in self._rows("identity_split") if row["reverted_at"] is None]
        self.assertEqual(sorted(str(row["video_id"]) for row in reopened),
                         ["fate38-01", "fate38-02"])

    def test_closing_needs_a_film(self):
        for blank in ("", "   "):
            with self.assertRaises(ValueError):
                close_catalog_fate(self.conn, video_id=blank, cause="identity_split")


class TestTheLineEndsTheSilence(CatalogFateCase):
    def test_a_failing_audit_now_ends_with_a_decision_per_cause(self):
        report = self._broken_catalog(splits=("fate38-01",), gaps=("fate38-02",))
        summary = file_catalog_fates(self.conn, report=report)
        self.assertEqual(summary["failing"], 2)
        self.assertFalse(summary["changed"])
        line = catalog_fate_line(summary)
        self.assertIn("catalog fate: 2 check(s)", line)
        for cause in CATALOG_FATE_RULE_IDS:
            self.assertIn(f"{cause} filed=1 open=1/25 skipped=0", line)

    def test_the_line_says_the_repair_and_what_a_ceiling_left_behind(self):
        report = self._broken_catalog(splits=("fate38-01", "fate38-02"), gaps=("fate38-03",))
        summary = file_catalog_fates(self.conn, report=report, batch=1, max_open=1)
        entry = self._entry(summary, "identity_split")
        self.assertEqual(entry["retry"]["recheck_seconds"], 48 * 3600)
        self.assertIn("re-audited", entry["retry"]["step"])
        self.assertEqual(entry["class"], CATALOG_FATE_CLASS)
        self.assertTrue(entry["ceiling_hit"])
        self.assertEqual(entry["skip_step"], automation.CATALOG_FATE_STEPS["identity_split"][1])

    def test_a_clean_audit_says_there_is_nothing_to_track(self):
        summary = file_catalog_fates(self.conn, report=self._clean_catalog())
        self.assertEqual(summary["filed"], 0)
        self.assertEqual(catalog_fate_line(summary), "catalog fate: nothing to track")

    def test_a_failure_that_names_no_film_is_said_and_not_invented(self):
        self._performer("fansdb:aaa", SPLIT)
        self._performer("stashdb:bbb", SPLIT)
        self._fresh()
        report = build_report(self.conn)
        self.assertEqual(report["failing"], 1)
        summary = file_catalog_fates(self.conn, report=report)
        entry = self._entry(summary, "identity_split")
        self.assertEqual(entry["scanned"], 0)
        self.assertEqual(entry["filed"], 0)
        self.assertEqual(entry["open_rows"], 0)
        self.assertFalse(entry["ceiling_hit"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM automation_decisions").fetchone()[0], 0)

    def test_a_failure_outside_the_per_film_rules_is_named_as_outside(self):
        self._broken_catalog()
        with self.conn:
            self.conn.execute("DELETE FROM video_performers")
            self.conn.execute("DELETE FROM performer_stats")
        self._fresh(hours_old=999)
        report = build_report(self.conn)
        self.assertEqual(report["failing"], 1)
        self.assertEqual(tracked_causes(report), ())
        self.assertEqual(catalog_fate_line(file_catalog_fates(self.conn, report=report)),
                         "catalog fate: no failing check names a film")

    def test_the_unresolved_view_counts_waits_without_closing_anything(self):
        report = self._broken_catalog(splits=("fate38-01", "fate38-02"), gaps=("fate38-03",))
        file_catalog_fates(self.conn, report=report)
        view = unresolved_catalog_fates(self.conn)
        self.assertEqual(view["open_rows"], 3)
        by_cause = {one["cause"]: one for one in view["causes"]}
        self.assertEqual(by_cause["identity_split"]["films"], 2)
        self.assertEqual(sorted(by_cause["identity_split"]["sample_video_ids"]),
                         ["fate38-01", "fate38-02"])
        self.assertIsNotNone(by_cause["identity_split"]["oldest_at"])
        self.assertIsNotNone(by_cause["identity_split"]["last_at"])
        self.assertFalse(by_cause["identity_split"]["needs_operator"])
        for cause in CATALOG_FATE_RULE_IDS:
            self.assertEqual(open_catalog_fate_rows(self.conn, cause=cause),
                             by_cause[cause]["open_rows"])

    def test_the_unresolved_view_flags_a_ceiling_as_somebody_elses_call(self):
        report = self._broken_catalog(splits=("fate38-01", "fate38-02"), gaps=("fate38-03",))
        file_catalog_fates(self.conn, report=report, max_open=2)
        by_cause = {one["cause"]: one for one in
                    unresolved_catalog_fates(self.conn, max_open=2)["causes"]}
        self.assertTrue(by_cause["identity_split"]["needs_operator"])
        self.assertFalse(by_cause["credit_unclaimed"]["needs_operator"])

    def test_the_view_of_a_catalog_with_no_fates_is_empty_not_wrong(self):
        view = unresolved_catalog_fates(self.conn)
        self.assertEqual(view["open_rows"], 0)
        self.assertEqual([one["open_rows"] for one in view["causes"]], [0, 0])


class TestTheAuditItselfStillOnlyReads(CatalogFateCase):
    def test_building_a_report_writes_no_fate_rows(self):
        self._broken_catalog(splits=("fate38-01", "fate38-02"), gaps=("fate38-03",))
        for _ in range(3):
            build_report(self.conn)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM automation_decisions")
                         .fetchone()[0], 0)
