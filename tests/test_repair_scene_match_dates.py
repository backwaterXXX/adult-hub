"""v0.8.15: synthetic coverage for tools/repair_scene_match_dates.py.

Every scenario from the task spec is checked here: single success plus undo,
idempotency, mismatched plans, the E1-E9 exclusions, parallel keeper/donor
changes from a second session, mid-batch failure, later manual edits, and the
absence of any change to the remaining fields. The unit class runs without a
database; the rest run only against the dedicated test PostgreSQL database.
"""

import copy
from datetime import datetime, timezone
import io
import json
import os
from contextlib import redirect_stdout
import hashlib
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

import psycopg
from pg_helper import PgTestCase
from test_support import load_sync_module
from tools import repair_scene_match_dates as repair
from tools.preview_scene_date_candidates import _fingerprint

sync = load_sync_module()

DONOR_DATE = 1730000000
LATER_DATE = 1740000000
STAMP_A = 1700000000
STAMP_B = 1700000001
SOURCE = "stashdb:phash"
EXT_ID = "42"
URL = "https://stash.example/42"
CONF = 0.9

CANDIDATE = {"id": "keeper-1", "source": SOURCE, "ext_id": EXT_ID, "url": URL, "conf": CONF}
AFTER = {"id": "keeper-1", "scene_match_source": SOURCE, "scene_match_external_id": EXT_ID,
         "scene_match_url": URL, "scene_match_confidence": CONF, "scene_matched_at": None}
CREATED = datetime(2023, 1, 1, tzinfo=timezone.utc)
NOW_EPOCH = 1800000000.0


def donor_row(loser="d-1", *, date=DONOR_DATE, created=CREATED, after=None, op="op-1",
              donor_overrides=None):
    """One synthetic donor row: (loser_id, operation_id, snapshot_text, created_at).

    ``after=None`` builds the complete proof naming the candidate; pass an
    explicit dict to test repointed or partial keeper_after groups.
    """
    donor = {"id": loser, "scene_match_source": SOURCE, "scene_match_external_id": EXT_ID,
             "scene_match_url": URL, "scene_match_confidence": CONF, "scene_matched_at": date}
    if donor_overrides:
        donor.update(donor_overrides)
    snapshot = {"video": donor,
                "keeper_after": {"video": copy.deepcopy(AFTER if after is None else after)}}
    return (loser, op, json.dumps(snapshot), created)


def plan_row(video_id="v-1", epoch=DONOR_DATE, **overrides):
    row = {
        "video_id": video_id,
        "guard": {"scene_match_source": "s", "scene_match_external_id": "42",
                  "scene_match_url": "u", "scene_match_confidence": 0.9},
        "applied_epoch": epoch,
        "donors": [{"loser_id": "d-1", "operation_id": "op-1", "created_at_epoch": STAMP_A,
                    "snapshot_sha256": "ab" * 32, "stamp": DONOR_DATE}],
    }
    row.update(overrides)
    return row


class TestRepairUnit(unittest.TestCase):
    """No database: stamp rules, plan determinism, exclusion reasons, journal."""

    def test_valid_stamp_requires_positive_finite_past_timestamp(self):
        self.assertFalse(repair._valid_stamp(True, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(False, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(None, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp("1730000000", NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(0, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(-5, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(NOW_EPOCH, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(NOW_EPOCH + 1, NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(float("inf"), NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(float("-inf"), NOW_EPOCH))
        self.assertFalse(repair._valid_stamp(float("nan"), NOW_EPOCH))
        self.assertTrue(repair._valid_stamp(DONOR_DATE, NOW_EPOCH))
        self.assertTrue(repair._valid_stamp(float(DONOR_DATE), NOW_EPOCH))

    def test_plan_id_is_deterministic_and_binds_every_element(self):
        d1 = {"loser_id": "d-1", "operation_id": "op-1", "created_at_epoch": STAMP_A,
              "snapshot_sha256": "ab" * 32, "stamp": DONOR_DATE}
        d2 = {"loser_id": "d-2", "operation_id": "op-2", "created_at_epoch": STAMP_B,
              "snapshot_sha256": "cd" * 32, "stamp": LATER_DATE}
        two_donors = plan_row("v-1", donors=[d1, d2])
        self.assertEqual(repair._plan_id([two_donors], 1),
                         repair._plan_id([plan_row("v-1", donors=[d2, d1])], 1))
        rows = [plan_row("v-1"), plan_row("v-2", epoch=LATER_DATE)]
        base = repair._plan_id(rows, 2)
        self.assertEqual(base, repair._plan_id(list(reversed(rows)), 2))
        self.assertNotEqual(base, repair._plan_id(rows, 3))
        self.assertNotEqual(base, repair._plan_id([rows[0]], 2))
        self.assertNotEqual(base, repair._plan_id([plan_row("v-1", epoch=LATER_DATE), rows[1]], 2))
        self.assertNotEqual(base, repair._plan_id([
            plan_row("v-1", donors=[]), rows[1]], 2))
        self.assertNotEqual(base, repair._plan_id([
            plan_row("v-1", guard={"scene_match_source": "other", "scene_match_external_id": "42",
                                   "scene_match_url": "u", "scene_match_confidence": 0.9}),
            rows[1]], 2))

    def test_plan_id_binds_the_preview_classification_contract(self):
        rows = [plan_row("v-1")]
        base = repair._plan_id(rows, 1)
        self.assertEqual(
            repair._rules_sha(),
            hashlib.sha256("\n".join([
                repair._source_sha(Path(repair.__file__)),
                repair._source_sha(repair.PREVIEW_SOURCE),
            ]).encode("utf-8")).hexdigest())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        altered = Path(temp.name) / "preview_scene_date_candidates.py"
        altered.write_bytes(repair.PREVIEW_SOURCE.read_bytes() + b"# tampered\n")
        repair._rules_sha.cache_clear()
        self.addCleanup(repair._rules_sha.cache_clear)
        with patch.object(repair, "PREVIEW_SOURCE", altered):
            changed = repair._plan_id(rows, 1)
        self.assertNotEqual(base, changed)

    def test_rules_sha_covers_both_contract_files(self):
        self.assertEqual(
            repair._rules_sha(),
            hashlib.sha256("\n".join([
                repair._source_sha(Path(repair.__file__)),
                repair._source_sha(repair.PREVIEW_SOURCE),
            ]).encode("utf-8")).hexdigest())

    def test_evaluate_candidate_proposes_with_full_evidence(self):
        text = donor_row()[2]
        disposal = repair.evaluate_candidate(CANDIDATE, [donor_row()], now_epoch=NOW_EPOCH)
        self.assertEqual(disposal["status"], "proposed")
        self.assertEqual(disposal["applied_epoch"], DONOR_DATE)
        self.assertEqual(disposal["guard"], {
            "scene_match_source": SOURCE, "scene_match_external_id": EXT_ID,
            "scene_match_url": URL, "scene_match_confidence": CONF})
        self.assertEqual(disposal["donors"], [{
            "loser_id": "d-1", "operation_id": "op-1",
            "created_at_epoch": int(CREATED.timestamp()),
            "snapshot_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "stamp": DONOR_DATE}])

    def test_evaluate_candidate_exclusion_reasons(self):
        cases = [
            ("E1:no_active_donor", [], NOW_EPOCH, CANDIDATE),
            ("E1:conflicting_donor", [donor_row(donor_overrides={"scene_match_external_id": "99"})],
             NOW_EPOCH, CANDIDATE),
            ("E1:incomplete_evidence", [donor_row(date=True)], NOW_EPOCH, CANDIDATE),
            ("E1:incomplete_evidence", [donor_row(date="1730000000")], NOW_EPOCH, CANDIDATE),
            ("E1:ambiguous_dates",
             [donor_row("d-1", date=1600000000),
              donor_row("d-2", date=LATER_DATE)], NOW_EPOCH, CANDIDATE),
            ("E4:invalid_stamp", [donor_row(date=NOW_EPOCH + 100)], NOW_EPOCH, CANDIDATE),
            ("E4:invalid_stamp", [donor_row(date=0)], NOW_EPOCH, CANDIDATE),
            ("E4:invalid_stamp", [donor_row(date=-5)], NOW_EPOCH, CANDIDATE),
            ("E4:invalid_stamp", [donor_row(date=float("inf"))], NOW_EPOCH, CANDIDATE),
            ("E4:invalid_stamp", [donor_row(date=float("nan"))], NOW_EPOCH, CANDIDATE),
            ("E7:indirect_evidence",
             [donor_row(after={**copy.deepcopy(AFTER), "id": "repointed-keeper"})],
             NOW_EPOCH, CANDIDATE),
            ("E7:indirect_evidence",
             [donor_row(after={k: v for k, v in copy.deepcopy(AFTER).items() if k != "id"})],
             NOW_EPOCH, CANDIDATE),
            ("E8:bad_evidence_types",
             [donor_row(donor_overrides={"scene_match_url": 123})], NOW_EPOCH, CANDIDATE),
            ("E8:bad_evidence_types",
             [donor_row(donor_overrides={"scene_match_confidence": True})],
             NOW_EPOCH, CANDIDATE),
        ]
        for expected, rows, now, candidate in cases:
            with self.subTest(reason=expected, rows=len(rows)):
                self.assertEqual(
                    repair.evaluate_candidate(candidate, rows, now_epoch=now)["reason"], expected)

    def test_e7_wins_over_e4_when_both_hold(self):
        rows = [donor_row(date=NOW_EPOCH + 100,
                          after={**copy.deepcopy(AFTER), "id": "repointed-keeper"})]
        self.assertEqual(
            repair.evaluate_candidate(CANDIDATE, rows, now_epoch=NOW_EPOCH)["reason"],
            "E7:indirect_evidence")

    def test_journal_roundtrip_permissions_and_corruption(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "nested" / "journal.jsonl"
        journal = repair._Journal(path)
        journal.append({"event": "plan", "entry_id": "e1", "plan_id": "p1"})
        journal.append({"event": "commit", "plan_entry_id": "e1", "plan_id": "p1"})
        entries = journal.read()
        self.assertEqual([e["event"] for e in entries], ["plan", "commit"])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o077, 0)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("not json\n")
        with self.assertRaises(ValueError):
            journal.read()
        path.write_text('{"no_event": 1}\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            journal.read()

    def test_apply_and_rollbacks_reject_bad_input_without_connecting(self):
        bogus = "postgresql://127.0.0.1:1/none"
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        journal_path = Path(temp.name) / "journal.jsonl"
        report = repair.apply(bogus, plan_id="nope", confirm="nope", max_rows=1,
                              statement_timeout=5, journal_path=journal_path)
        self.assertEqual(report["reason"], "invalid_plan_id")
        report = repair.apply(bogus, plan_id="ab" * 32, confirm="cd" * 32, max_rows=1,
                              statement_timeout=5, journal_path=journal_path)
        self.assertEqual(report["reason"], "confirmation_mismatch")
        self.assertFalse(journal_path.exists())
        report = repair.rollback(bogus, plan_id="nope", statement_timeout=5,
                                 journal_path=journal_path)
        self.assertEqual(report["reason"], "invalid_plan_id")
        report = repair.rollback(bogus, plan_id="cd" * 32, statement_timeout=5,
                                 journal_path=journal_path)
        self.assertEqual(report["reason"], "unknown_plan")
        # A plan entry without a commit entry is the unconfirmed gap.
        repair._Journal(journal_path).append({"event": "plan", "entry_id": "e1",
                                              "plan_id": "cd" * 32, "rows": []})
        report = repair.rollback(bogus, plan_id="cd" * 32, statement_timeout=5,
                                 journal_path=journal_path)
        self.assertEqual(report["reason"], "unconfirmed_plan")
        self.assertIn("gap", report["detail"])


    def test_journal_rows_validate_donor_structure(self):
        self.assertEqual(repair._journal_rows({"rows": [plan_row()]}), [plan_row()])
        broken_donors = [
            {},
            {"loser_id": "d-1"},
            {"loser_id": "d-1", "operation_id": "op-1"},
            {"loser_id": "d-1", "operation_id": "op-1", "created_at_epoch": STAMP_A},
            {"loser_id": "d-1", "operation_id": "op-1", "created_at_epoch": "not-an-int",
             "snapshot_sha256": "ab" * 32, "stamp": DONOR_DATE},
            {"loser_id": 7, "operation_id": "op-1", "created_at_epoch": STAMP_A,
             "snapshot_sha256": "ab" * 32, "stamp": DONOR_DATE},
            None,
        ]
        for donor in broken_donors:
            with self.subTest(donor=type(donor).__name__):
                with self.assertRaises(ValueError):
                    repair._journal_rows({"rows": [plan_row(donors=[donor])]})
        with self.assertRaises(ValueError):
            repair._journal_rows({"rows": [plan_row(donors={"loser_id": "d-1"})]})

    def test_rollback_reports_corrupt_donor_journal_as_journal_corrupt(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        journal_path = Path(temp.name) / "journal.jsonl"
        plan_entry = {"event": "plan", "entry_id": "e1", "plan_id": "cd" * 32,
                      "created_at_utc": "2026-01-01T00:00:00+00:00", "max_rows": 1,
                      "rows": [plan_row(donors=[{"loser_id": "d-1"}])]}
        commit_entry = {"event": "commit", "entry_id": "e2", "plan_entry_id": "e1",
                        "plan_id": "cd" * 32, "applied_at_utc": "2026-01-01T00:00:01+00:00",
                        "rows_applied": 1}
        repair._Journal(journal_path).append(plan_entry)
        repair._Journal(journal_path).append(commit_entry)
        report = repair.rollback("postgresql://127.0.0.1:1/none", plan_id="cd" * 32,
                                 statement_timeout=5, journal_path=journal_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "journal_corrupt")

    def test_main_reports_database_failures_cleanly(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = {"DATABASE_URL": "postgresql://someone:sup3rscret@127.0.0.1:1/none",
               "SCENE_DATE_REPAIR_JOURNAL": str(Path(temp.name) / "journal.jsonl")}
        stdout = io.StringIO()
        with patch.dict(os.environ, env, clear=True):
            with redirect_stdout(stdout):
                code = repair.main(["--mode", "dry-run"])
        self.assertNotEqual(code, 0)
        printed = stdout.getvalue()
        report = json.loads(printed)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "database_error")
        self.assertNotIn("someone", printed)
        self.assertNotIn("sup3rscret", printed)
        stdout = io.StringIO()
        with patch.dict(os.environ, env, clear=True):
            with redirect_stdout(stdout):
                code = repair.main(["--mode", "apply", "--plan-id", "ab" * 32,
                                    "--confirm", "ab" * 32, "--max-rows", "1"])
        self.assertNotEqual(code, 0)
        printed = json.loads(stdout.getvalue())
        self.assertFalse(printed["ok"])
        self.assertEqual(printed["reason"], "database_error")


class RepairDatesTestCase(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir_patch = patch.object(sync, "DATA_DIR", self.root)
        self.data_dir_patch.start()
        self.addCleanup(self.data_dir_patch.stop)
        self.media = self.root / "library"
        self.media.mkdir()
        self.journal_path = self.root / "journal" / "scene-date-repair.jsonl"

    def _add_video(self, video_id):
        sync.sync_unique_video({
            "id": video_id, "provider": "telegram",
            "provider_video_id": video_id[len("telegram:"):],
            "title": video_id, "duration": 600, "performers": [],
        }, set(), set(), self.media, self.conn)
        (self.media / (sync.stable_media_basename(video_id) + ".jpg")).write_bytes(b"thumb")

    def _set_scene(self, video_id, *, source=None, ext_id=None, url=None, conf=None,
                   matched_at=None):
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET scene_match_source=%s, scene_match_external_id=%s, "
                "scene_match_url=%s, scene_match_confidence=%s, scene_matched_at=%s "
                "WHERE id=%s", (source, ext_id, url, conf, matched_at, video_id))

    def _scene(self, video_id):
        row = self.conn.execute(
            "SELECT scene_match_source, scene_match_external_id, scene_match_url, "
            "scene_match_confidence, scene_matched_at FROM videos WHERE id=%s",
            (video_id,)).fetchone()
        return {"source": row[0], "ext_id": row[1], "url": row[2],
                "conf": row[3], "matched_at": row[4]}

    def _row_snapshot(self, video_id):
        columns = [r[0] for r in self.conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='videos' "
            "ORDER BY ordinal_position").fetchall()]
        row = self.conn.execute("SELECT * FROM videos WHERE id=%s", (video_id,)).fetchone()
        return dict(zip(columns, row))

    def _decision(self, keeper_id, loser_id, *, donor_video, keeper_after_video,
                  state="active", created_at=STAMP_A, operation_id=None):
        snapshot = {"video": donor_video, "keeper_after": {"video": keeper_after_video}}
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions "
                "(loser_id,keeper_id,operation_id,state,created_at,snapshot) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (loser_id, keeper_id, operation_id or f"op-{loser_id}", state,
                 created_at, json.dumps(snapshot)))

    def add_candidate(self, video_id, *, source=SOURCE, ext_id=EXT_ID, url=URL, conf=CONF,
                      donor_date=DONOR_DATE, loser_id=None, after_id=None, after_url=None,
                      second_donor=False):
        """A keeper row with the scene group set and one matching active donor."""
        self._add_video(video_id)
        self._set_scene(video_id, source=source, ext_id=ext_id, url=url, conf=conf)
        loser = loser_id or f"donor-{video_id}"
        donor_video = {"id": loser, "scene_match_source": source,
                       "scene_match_external_id": ext_id, "scene_match_url": url,
                       "scene_match_confidence": conf, "scene_matched_at": donor_date}
        after_video = {"id": after_id if after_id is not None else video_id,
                       "scene_match_source": source, "scene_match_external_id": ext_id,
                       "scene_match_url": after_url if after_url is not None else url,
                       "scene_match_confidence": conf, "scene_matched_at": None}
        self._decision(video_id, loser, donor_video=donor_video,
                       keeper_after_video=after_video)
        if second_donor:
            self._decision(video_id, f"donor2-{video_id}", donor_video=donor_video,
                           keeper_after_video=after_video, created_at=STAMP_B,
                           operation_id=f"op2-{loser}")
        return loser

    def _queue_job(self, action, job_id):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs "
                "(id,action,state,payload,created_at,updated_at) "
                "VALUES (%s,%s,'queued','{}',%s,%s)", (job_id, action, STAMP_A, STAMP_A))

    def _session(self):
        conn = psycopg.connect(self.db_url)
        self.addCleanup(conn.close)
        return conn

    def dry(self, batch_size=10):
        return repair.dry_run(self.db_url, batch_size=batch_size, statement_timeout=30)

    def do_apply(self, plan_id, *, confirm=None, max_rows=10):
        return repair.apply(self.db_url, plan_id=plan_id,
                            confirm=plan_id if confirm is None else confirm,
                            max_rows=max_rows, statement_timeout=30,
                            journal_path=self.journal_path)

    def do_rollback(self, plan_id):
        return repair.rollback(self.db_url, plan_id=plan_id, statement_timeout=30,
                               journal_path=self.journal_path)

    def journal_events(self):
        return repair._Journal(self.journal_path).read()


class TestRepairDryRun(RepairDatesTestCase):
    def test_dry_run_disjoint_counters_and_exclusion_reasons(self):
        keeper = "telegram:-1001:5:dry-keeper"
        conflicted = "telegram:-1001:5:dry-conflict"
        repointed = "telegram:-1001:5:dry-repointed"
        future = "telegram:-1001:5:dry-future"
        self.add_candidate(keeper)
        self.add_candidate(conflicted)
        self.add_candidate(repointed, after_id="repointed-other-keeper")
        self.add_candidate(future, donor_date=time.time() + 100000)
        # A second donor decision with a different pair turns the keeper into a
        # conflicting_donor bucket, exactly as the preview classifies it.
        self._decision(conflicted, f"donor2-{conflicted}",
                       donor_video={"id": f"donor2-{conflicted}",
                                    "scene_match_source": "theporndb:phash",
                                    "scene_match_external_id": "99",
                                    "scene_match_url": "https://porndb.example/99",
                                    "scene_match_confidence": 0.5,
                                    "scene_matched_at": DONOR_DATE},
                       keeper_after_video={"id": conflicted, "scene_match_source": SOURCE,
                                           "scene_match_external_id": EXT_ID,
                                           "scene_match_url": URL,
                                           "scene_match_confidence": CONF,
                                           "scene_matched_at": None},
                       created_at=STAMP_B, operation_id="op2-conflict")

        guard = self.conn.execute(
            "SELECT count(*), md5(coalesce(string_agg(snapshot, '' ORDER BY loser_id), '')) "
            "FROM video_duplicate_decisions").fetchone()
        report = self.dry()
        self.assertEqual(report, self.dry())  # deterministic, no timestamps in the report
        self.assertTrue(report["ok"])
        self.assertTrue(report["read_only_verified"])
        self.assertTrue(report["totals_consistent"])
        self.assertTrue(report["buckets_disjoint"])
        self.assertEqual(report["candidates_total"], 4)
        self.assertEqual(report["buckets"], {"conflicting_donor": 1, "resolvable": 3})
        self.assertEqual(report["exclusions"], {
            "E1:conflicting_donor": 1, "E4:invalid_stamp": 1, "E7:indirect_evidence": 1})
        self.assertEqual(report["eligible_total"], 1)
        self.assertEqual(report["proposed_count"], 1)
        self.assertEqual(report["active_merge_undo_jobs"], 0)
        self.assertEqual(report["plan"]["max_rows"], 10)
        self.assertEqual([row["video"] for row in report["plan"]["rows"]],
                         [_fingerprint(keeper)])
        self.assertEqual(report["plan"]["rows"][0]["applied_epoch"], DONOR_DATE)
        self.assertEqual(report["plan"]["rows"][0]["donors"][0]["donor"],
                         _fingerprint(f"donor-{keeper}"))
        self.assertEqual(guard, self.conn.execute(
            "SELECT count(*), md5(coalesce(string_agg(snapshot, '' ORDER BY loser_id), '')) "
            "FROM video_duplicate_decisions").fetchone())
        self.assertIsNone(self._scene(keeper)["matched_at"])

    def test_batch_limit_is_never_stretched_to_the_candidate_count(self):
        ids = [f"telegram:-1001:5:batch-{suffix}" for suffix in ("a", "b", "c")]
        for video_id in ids:
            self.add_candidate(video_id)
        report = self.dry(batch_size=2)
        self.assertEqual(report["eligible_total"], 3)
        self.assertEqual(report["proposed_count"], 2)
        self.assertEqual(report["plan"]["max_rows"], 2)
        self.assertEqual([row["video"] for row in report["plan"]["rows"]],
                         [_fingerprint(ids[0]), _fingerprint(ids[1])])
        report = self.dry(batch_size=10)
        self.assertEqual(report["proposed_count"], 3)
        # A single candidate never raises the recorded batch size to its count.
        lone = "telegram:-1001:5:batch-lone"
        self.add_candidate(lone)
        report = self.dry(batch_size=5)
        self.assertEqual(report["plan"]["max_rows"], 5)

    def test_dry_run_read_only_transaction_rejects_writes(self):
        keeper = "telegram:-1001:5:dry-keeper"
        self.add_candidate(keeper)

        def attempt_write(conn, *, now_epoch, max_rows):
            conn.execute("UPDATE videos SET title=%s WHERE id=%s", ("rewritten", keeper))
            return {}

        with patch.object(repair, "_read_state", side_effect=attempt_write):
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                self.dry()
        self.assertEqual(self.conn.execute(
            "SELECT title FROM videos WHERE id=%s", (keeper,)).fetchone()[0], keeper)

    def test_main_stdout_hides_raw_catalog_data(self):
        keeper = "telegram:-1001:5:main-keeper"
        # A distinctive external id: a short generic one could collide with hex
        # digits inside a printed fingerprint without indicating a leak.
        self.add_candidate(keeper, ext_id="987654321")
        stdout = io.StringIO()
        env = {"DATABASE_URL": self.db_url,
               "SCENE_DATE_REPAIR_JOURNAL": str(self.journal_path)}
        with patch.dict(os.environ, env):
            with redirect_stdout(stdout):
                self.assertEqual(repair.main([]), 0)
        printed = stdout.getvalue()
        report = json.loads(printed)
        self.assertTrue(report["ok"])
        self.assertIn(_fingerprint(keeper), printed)
        for raw in (keeper, SOURCE, "987654321", URL, "stash.example"):
            self.assertNotIn(raw, printed)

    def test_dry_run_reports_active_jobs_but_stays_read_only(self):
        self.add_candidate("telegram:-1001:5:dry-keeper")
        self._queue_job("hide", "job-hide-1")
        self._queue_job("undo", "job-undo-1")
        report = self.dry()
        self.assertTrue(report["ok"])
        self.assertEqual(report["active_merge_undo_jobs"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE state='queued'").fetchone()[0], 2)


class TestRepairApply(RepairDatesTestCase):
    def test_apply_writes_only_the_date_and_audits_plan_and_commit(self):
        keeper = "telegram:-1001:5:apply-keeper"
        loser = self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]
        before = self._row_snapshot(keeper)

        report = self.do_apply(plan_id)
        self.assertTrue(report["ok"])
        self.assertEqual(report["applied_rows"], 1)
        self.assertTrue(report["commit_recorded"])

        after = self._row_snapshot(keeper)
        self.assertEqual({key for key in before if before[key] != after[key]},
                         {"scene_matched_at"})
        self.assertEqual(after["scene_matched_at"], DONOR_DATE)
        self.assertEqual(self._scene(keeper), {"source": SOURCE, "ext_id": EXT_ID,
                                              "url": URL, "conf": CONF,
                                              "matched_at": DONOR_DATE})

        events = self.journal_events()
        self.assertEqual([event["event"] for event in events], ["plan", "commit"])
        plan_entry, commit_entry = events
        self.assertEqual(plan_entry["plan_id"], plan_id)
        self.assertEqual(plan_entry["rows"][0]["video_id"], keeper)
        self.assertEqual(plan_entry["rows"][0]["guard"]["scene_match_source"], SOURCE)
        self.assertEqual(plan_entry["rows"][0]["donors"][0]["loser_id"], loser)
        self.assertEqual(plan_entry["rows"][0]["donors"][0]["operation_id"], f"op-{loser}")
        self.assertEqual(commit_entry["plan_entry_id"], plan_entry["entry_id"])
        self.assertEqual(commit_entry["rows_applied"], 1)
        self.assertTrue(commit_entry["applied_at_utc"].endswith("+00:00"))

    def test_apply_requires_exact_confirmation_and_a_valid_plan_id(self):
        keeper = "telegram:-1001:5:apply-keeper"
        self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]

        report = self.do_apply(plan_id, confirm="cd" * 32)
        self.assertEqual(report["reason"], "confirmation_mismatch")
        report = self.do_apply("nope")
        self.assertEqual(report["reason"], "invalid_plan_id")
        self.assertIsNone(self._scene(keeper)["matched_at"])
        self.assertFalse(self.journal_path.exists())

    def test_apply_rejects_plan_mismatch_after_later_keeper_edit(self):
        keeper = "telegram:-1001:5:apply-keeper"
        self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]

        other = self._session()
        with other:
            other.execute("UPDATE videos SET scene_match_url=%s WHERE id=%s",
                          ("https://edited.example/42", keeper))

        report = self.do_apply(plan_id)
        self.assertEqual(report["reason"], "plan_mismatch")
        self.assertIsNone(self._scene(keeper)["matched_at"])
        self.assertEqual(self._scene(keeper)["url"], "https://edited.example/42")
        self.assertFalse(self.journal_path.exists())

    def test_apply_rejects_plan_mismatch_after_donor_changes(self):
        keeper = "telegram:-1001:5:apply-keeper"
        loser = self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]

        other = self._session()
        with other:
            other.execute("UPDATE video_duplicate_decisions SET state='undone' "
                          "WHERE loser_id=%s", (loser,))
        report = self.do_apply(plan_id)
        self.assertEqual(report["reason"], "plan_mismatch")
        self.assertIsNone(self._scene(keeper)["matched_at"])

        # Restoring the decision but adding a conflicting one must also invalidate.
        other2 = self._session()
        with other2:
            other2.execute("UPDATE video_duplicate_decisions SET state='active' "
                           "WHERE loser_id=%s", (loser,))
            other2.execute(
                "INSERT INTO video_duplicate_decisions "
                "(loser_id,keeper_id,operation_id,state,created_at,snapshot) "
                "VALUES (%s,%s,'op-x','active',to_timestamp(%s),%s)",
                (f"donor-x-{keeper}", keeper, STAMP_B,
                 json.dumps({"video": {"id": f"donor-x-{keeper}",
                                       "scene_match_source": "theporndb:phash",
                                       "scene_match_external_id": "99",
                                       "scene_match_url": None,
                                       "scene_match_confidence": None,
                                       "scene_matched_at": DONOR_DATE},
                             "keeper_after": {"video": {"id": keeper, "scene_match_source": SOURCE,
                                                        "scene_match_external_id": EXT_ID,
                                                        "scene_match_url": URL,
                                                        "scene_match_confidence": CONF,
                                                        "scene_matched_at": None}}})))
        report = self.do_apply(plan_id)
        self.assertEqual(report["reason"], "plan_mismatch")
        self.assertIsNone(self._scene(keeper)["matched_at"])
        self.assertFalse(self.journal_path.exists())

    def test_apply_refuses_while_a_merge_or_undo_job_is_active(self):
        keeper = "telegram:-1001:5:apply-keeper"
        self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]
        for action, job_id in (("hide", "job-hide-1"), ("undo", "job-undo-1"),
                               ("quarantine", "job-quarantine-1")):
            self._queue_job(action, job_id)
            report = self.do_apply(plan_id)
            self.assertFalse(report["ok"])
            self.assertEqual(report["reason"], "E9:active_merge_undo_jobs")
            self.assertIsNone(self._scene(keeper)["matched_at"])
        self.assertFalse(self.journal_path.exists())

    def test_apply_max_rows_must_match_the_confirmed_batch(self):
        first = "telegram:-1001:5:apply-a"
        second = "telegram:-1001:5:apply-b"
        self.add_candidate(first)
        self.add_candidate(second)
        plan_id = self.dry(batch_size=2)["plan"]["plan_id"]
        report = self.do_apply(plan_id, max_rows=1)
        self.assertEqual(report["reason"], "plan_mismatch")
        self.assertIsNone(self._scene(first)["matched_at"])
        self.assertIsNone(self._scene(second)["matched_at"])

    def test_mid_batch_failure_invalidates_the_whole_batch(self):
        first = "telegram:-1001:5:apply-a"
        second = "telegram:-1001:5:apply-b"
        self.add_candidate(first)
        self.add_candidate(second)
        plan_id = self.dry(batch_size=2)["plan"]["plan_id"]
        original = repair._apply_rows

        def flaky(conn, rows):
            original(conn, rows[:1])
            raise repair._Refusal("rowcount_mismatch",
                                  {"video": _fingerprint(rows[1]["video_id"]), "rowcount": 0})

        with patch.object(repair, "_apply_rows", side_effect=flaky):
            report = self.do_apply(plan_id, max_rows=2)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "rowcount_mismatch")
        self.assertIsNone(self._scene(first)["matched_at"])
        self.assertIsNone(self._scene(second)["matched_at"])
        events = self.journal_events()
        self.assertEqual([event["event"] for event in events], ["plan"])
        self.assertEqual(report["unconfirmed_plan_entry"], events[0]["entry_id"])
        self.assertEqual(report["applied_rows"], 0)
        rollback_report = self.do_rollback(plan_id)
        self.assertEqual(rollback_report["reason"], "unconfirmed_plan")

    def test_apply_holds_a_share_lock_on_donor_rows(self):
        keeper = "telegram:-1001:5:apply-keeper"
        loser = self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]
        observed = {}
        original = repair._apply_rows

        def probe(conn, rows):
            other = psycopg.connect(self.db_url)
            self.addCleanup(other.close)
            other.autocommit = True
            other.execute("SET lock_timeout = '300ms'")
            try:
                other.execute("SELECT 1 FROM video_duplicate_decisions "
                              "WHERE loser_id=%s FOR UPDATE", (loser,))
                observed["blocked"] = False
            except psycopg.errors.LockNotAvailable:
                observed["blocked"] = True
            original(conn, rows)

        with patch.object(repair, "_apply_rows", side_effect=probe):
            report = self.do_apply(plan_id)
        self.assertTrue(report["ok"])
        self.assertTrue(observed["blocked"],
                        "apply must hold a row lock (FOR SHARE) on donor decisions")

    def test_dry_run_never_uses_the_locked_donor_query(self):
        # The dry-run transaction is READ ONLY, where FOR SHARE would fail; a
        # successful dry-run therefore proves the unlocked variant is used.
        self.assertNotIn("FOR SHARE", repair._REPAIR_DONORS_SQL)
        self.assertIn("FOR SHARE", repair._REPAIR_DONORS_SQL_FOR_SHARE)
        self.add_candidate("telegram:-1001:5:dry-keeper")
        report = self.dry()
        self.assertTrue(report["ok"])

    def test_second_apply_of_a_committed_plan_is_rejected(self):
        keeper = "telegram:-1001:5:apply-keeper"
        self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]
        self.assertTrue(self.do_apply(plan_id)["ok"])
        report = self.do_apply(plan_id)
        self.assertEqual(report["reason"], "already_applied")
        self.assertEqual(self._scene(keeper)["matched_at"], DONOR_DATE)
        self.assertEqual([event["event"] for event in self.journal_events()],
                         ["plan", "commit"])

    def test_empty_plan_is_refused_at_apply(self):
        conflicted = "telegram:-1001:5:apply-conflict"
        self.add_candidate(conflicted)
        self._decision(conflicted, f"donor2-{conflicted}",
                       donor_video={"id": f"donor2-{conflicted}", "scene_match_source": SOURCE,
                                    "scene_match_external_id": "98",
                                    "scene_match_url": URL, "scene_match_confidence": CONF,
                                    "scene_matched_at": DONOR_DATE},
                       keeper_after_video={"id": conflicted, "scene_match_source": SOURCE,
                                           "scene_match_external_id": EXT_ID,
                                           "scene_match_url": URL,
                                           "scene_match_confidence": CONF,
                                           "scene_matched_at": None},
                       created_at=STAMP_B, operation_id="op2-empty")
        plan_id = self.dry()["plan"]["plan_id"]
        self.assertEqual(self.dry()["proposed_count"], 0)
        report = self.do_apply(plan_id)
        self.assertEqual(report["reason"], "empty_plan")
        self.assertFalse(report["ok"])
        self.assertIsNone(self._scene(conflicted)["matched_at"])

    def test_applied_date_is_utc_with_second_precision(self):
        keeper = "telegram:-1001:5:apply-keeper"
        self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]
        self.assertTrue(self.do_apply(plan_id)["ok"])

        raw = psycopg.connect(self.db_url)
        self.addCleanup(raw.close)
        value = raw.execute("SELECT scene_matched_at FROM videos WHERE id=%s",
                            (keeper,)).fetchone()[0]
        self.assertEqual(value, datetime.fromtimestamp(DONOR_DATE, tz=timezone.utc))
        self.assertEqual(value.microsecond, 0)
        self.assertEqual(value.utcoffset(), timezone.utc.utcoffset(None))
        # The db-layer adapter reads the same instant back as the exact epoch.
        self.assertEqual(self._scene(keeper)["matched_at"], DONOR_DATE)


class TestRepairRollback(RepairDatesTestCase):
    def _applied_plan(self):
        keeper = "telegram:-1001:5:rb-keeper"
        self.add_candidate(keeper)
        plan_id = self.dry()["plan"]["plan_id"]
        self.assertTrue(self.do_apply(plan_id)["ok"])
        return keeper, plan_id

    def test_rollback_restores_null_and_records_the_audit(self):
        keeper, plan_id = self._applied_plan()
        report = self.do_rollback(plan_id)
        self.assertTrue(report["ok"])
        self.assertEqual(report["rows_rolled_back"], 1)
        self.assertIsNone(self._scene(keeper)["matched_at"])
        self.assertEqual(self._scene(keeper)["ext_id"], EXT_ID)
        events = self.journal_events()
        self.assertEqual([event["event"] for event in events], ["plan", "commit", "rollback"])
        self.assertEqual(events[2]["plan_entry_id"], events[0]["entry_id"])
        self.assertEqual(events[2]["rows"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM video_duplicate_decisions WHERE loser_id=%s",
            (f"donor-{keeper}",)).fetchone()[0], "active")

    def test_rollback_refuses_a_later_date_edit(self):
        keeper, plan_id = self._applied_plan()
        other = self._session()
        with other:
            other.execute("UPDATE videos SET scene_matched_at=to_timestamp(%s) WHERE id=%s",
                          (LATER_DATE, keeper))
        report = self.do_rollback(plan_id)
        self.assertEqual(report["reason"], "date_changed")
        self.assertEqual(self._scene(keeper)["matched_at"], LATER_DATE)
        events = self.journal_events()
        self.assertEqual([event["event"] for event in events][-1], "rollback_rejected")
        self.assertEqual(events[-1]["reason"], "date_changed")

    def test_rollback_refuses_a_later_group_edit(self):
        keeper, plan_id = self._applied_plan()
        other = self._session()
        with other:
            other.execute("UPDATE videos SET scene_match_url=%s WHERE id=%s",
                          ("https://edited.example/42", keeper))
        report = self.do_rollback(plan_id)
        self.assertEqual(report["reason"], "group_changed")
        scene = self._scene(keeper)
        self.assertEqual(scene["url"], "https://edited.example/42")
        self.assertEqual(scene["matched_at"], DONOR_DATE)  # the date is not overwritten

    def test_rollback_refuses_a_changed_donor_association(self):
        keeper, plan_id = self._applied_plan()
        other = self._session()
        with other:
            other.execute("UPDATE video_duplicate_decisions SET state='undone' "
                          "WHERE loser_id=%s", (f"donor-{keeper}",))
        report = self.do_rollback(plan_id)
        self.assertEqual(report["reason"], "association_changed")
        self.assertEqual(self._scene(keeper)["matched_at"], DONOR_DATE)

    def test_rollback_refuses_when_the_row_is_gone(self):
        keeper, plan_id = self._applied_plan()
        other = self._session()
        with other:
            other.execute("DELETE FROM videos WHERE id=%s", (keeper,))
        report = self.do_rollback(plan_id)
        self.assertEqual(report["reason"], "row_missing")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM videos WHERE id=%s", (keeper,)).fetchone())

    def test_orphaned_plan_does_not_mask_a_later_rolled_back_plan(self):
        # Regression D3: a failed apply leaves an orphan plan entry in the
        # journal. After a successful apply + rollback of the same plan id, a
        # second rollback must report rolled_back, not unconfirmed_plan.
        first = "telegram:-1001:5:orphan-a"
        second = "telegram:-1001:5:orphan-b"
        self.add_candidate(first)
        self.add_candidate(second)
        plan_id = self.dry(batch_size=2)["plan"]["plan_id"]
        original = repair._apply_rows

        def flaky(conn, rows):
            original(conn, rows[:1])
            raise repair._Refusal("rowcount_mismatch",
                                  {"video": _fingerprint(rows[1]["video_id"]),
                                   "rowcount": 0})

        with patch.object(repair, "_apply_rows", side_effect=flaky):
            failed = self.do_apply(plan_id, max_rows=2)
        self.assertEqual(failed["reason"], "rowcount_mismatch")
        events = self.journal_events()
        self.assertEqual([event["event"] for event in events], ["plan"])
        # Fail-safe kept: an orphan-only journal still refuses automatic rollback.
        self.assertEqual(self.do_rollback(plan_id)["reason"], "unconfirmed_plan")
        self.assertEqual([event["event"] for event in self.journal_events()],
                         ["plan"])
        self.assertTrue(self.do_apply(plan_id, max_rows=2)["ok"])
        self.assertTrue(self.do_rollback(plan_id)["ok"])
        report = self.do_rollback(plan_id)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "rolled_back")

    def test_second_rollback_of_the_same_plan_is_rejected(self):
        _keeper, plan_id = self._applied_plan()
        self.assertTrue(self.do_rollback(plan_id)["ok"])
        report = self.do_rollback(plan_id)
        self.assertEqual(report["reason"], "rolled_back")

    def test_rollback_refuses_while_an_undo_job_is_queued(self):
        keeper, plan_id = self._applied_plan()
        self._queue_job("undo", "job-undo-1")
        report = self.do_rollback(plan_id)
        self.assertEqual(report["reason"], "E9:active_merge_undo_jobs")
        self.assertEqual(self._scene(keeper)["matched_at"], DONOR_DATE)

    def test_reapply_after_rollback_reproduces_the_same_plan(self):
        keeper, plan_id = self._applied_plan()
        self.assertTrue(self.do_rollback(plan_id)["ok"])
        second_plan_id = self.dry()["plan"]["plan_id"]
        self.assertEqual(second_plan_id, plan_id)
        self.assertTrue(self.do_apply(second_plan_id)["ok"])
        self.assertEqual(self._scene(keeper)["matched_at"], DONOR_DATE)
        self.assertEqual([event["event"] for event in self.journal_events()],
                         ["plan", "commit", "rollback", "plan", "commit"])


if __name__ == "__main__":
    unittest.main()
