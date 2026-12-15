"""A merge records what it replaced, and one call puts it back."""

from __future__ import annotations

import json
import unittest

from common import db
from common.performer_merge_journal import list_merges, undo_merge
from pg_helper import PgTestCase, TEST_URL
from common.fuzzy_performers import execute_performer_merges

MERGE = [("BostonJock", "Boston Jock")]


class MergeJournalTest(PgTestCase):
    def _seed(self) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, performers)"
                " VALUES ('test:j1', 'test', 'Film One', %s)",
                (json.dumps(["BostonJock", "Another Guy"]),))
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, performers)"
                " VALUES ('test:j2', 'test', 'Film Two', %s)",
                (json.dumps(["BostonJock"]),))
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at)"
                " VALUES ('BostonJock', 'http://img/bj.jpg', 123)")
            self.conn.execute(
                "INSERT INTO performer_bios (name, bio, birth, aliases, updated_at)"
                " VALUES ('BostonJock', 'A bio', '1990', '[]', 123)")
            self.conn.execute(
                "INSERT INTO performer_aliases (alias, canonical) VALUES ('bjnick', 'BostonJock')")

    def _merge(self) -> str:
        result = execute_performer_merges(TEST_URL, None, MERGE, skip_backup=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["merge_ids"]), 1)
        return result["merge_ids"][0]

    def test_the_journal_keeps_the_cast_each_film_had(self):
        self._seed()
        merge_id = self._merge()

        entries = list_merges(self.conn)
        self.assertEqual([entry["merge_id"] for entry in entries], [merge_id])
        self.assertEqual(entries[0]["videos"], 2)
        payload = self.conn.execute(
            "SELECT payload FROM performer_merge_journal WHERE merge_id = %s",
            (merge_id,)).fetchone()[0]
        payload = payload if isinstance(payload, dict) else json.loads(payload)
        casts = {item["video_id"]: item["cast"] for item in payload["videos"]}
        self.assertEqual(casts["test:j1"], ["BostonJock", "Another Guy"])
        self.assertEqual(casts["test:j2"], ["BostonJock"])

    def test_undo_puts_the_cast_the_photo_and_the_alias_back(self):
        self._seed()
        merge_id = self._merge()

        report = undo_merge(self.conn, merge_id, dry_run=False, actor="test")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["restored"]["videos"], 2)

        cast = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:j1'").fetchone()[0]
        self.assertEqual(json.loads(cast), ["BostonJock", "Another Guy"])
        photo = self.conn.execute(
            "SELECT thumb FROM performer_photos WHERE name = 'BostonJock'").fetchone()
        self.assertEqual(photo[0], "http://img/bj.jpg")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM performer_photos WHERE name = 'Boston Jock'").fetchone())
        alias = self.conn.execute(
            "SELECT canonical FROM performer_aliases WHERE alias = 'bjnick'").fetchone()
        self.assertEqual(alias[0], "BostonJock")

    def test_a_dry_run_reports_the_work_and_changes_nothing(self):
        self._seed()
        merge_id = self._merge()

        report = undo_merge(self.conn, merge_id, dry_run=True)
        self.assertTrue(report["ok"])
        self.assertEqual(report["restored"]["videos"], 2)
        cast = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:j1'").fetchone()[0]
        self.assertEqual(json.loads(cast), ["Boston Jock", "Another Guy"])
        self.assertIsNone(self.conn.execute(
            "SELECT undone_at FROM performer_merge_journal WHERE merge_id = %s",
            (merge_id,)).fetchone()[0])

    def test_an_undo_cannot_run_twice(self):
        self._seed()
        merge_id = self._merge()
        undo_merge(self.conn, merge_id, dry_run=False)

        again = undo_merge(self.conn, merge_id, dry_run=False)
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "already_undone")

    def test_an_unknown_entry_is_reported_not_guessed(self):
        report = undo_merge(self.conn, "merge-does-not-exist", dry_run=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "unknown_merge")

    def test_each_pair_of_a_batch_gets_its_own_entry(self):
        self._seed()
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, performers)"
                " VALUES ('test:j3', 'test', 'Film Three', %s)",
                (json.dumps(["OtherAlias"]),))
        result = execute_performer_merges(
            TEST_URL, None, [("BostonJock", "Boston Jock"), ("OtherAlias", "Other Alias")],
            skip_backup=True)

        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["merge_ids"]), 2)
        self.assertEqual(len(list_merges(self.conn)), 2)


class LaterEditsTest(PgTestCase):
    """An undo must not overwrite what somebody changed after the merge."""

    def _seed_and_merge(self) -> str:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, performers)"
                " VALUES ('test:e1', 'test', 'Film One', %s)",
                (json.dumps(["BostonJock"]),))
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at)"
                " VALUES ('BostonJock', 'http://img/bj.jpg', 123)")
        result = execute_performer_merges(TEST_URL, None, MERGE, skip_backup=True)
        self.assertTrue(result["ok"], result)
        return result["merge_ids"][0]

    def test_a_film_edited_after_the_merge_is_left_alone(self):
        merge_id = self._seed_and_merge()
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = %s WHERE id = 'test:e1'",
                (json.dumps(["Boston Jock", "Somebody New"]),))

        report = undo_merge(self.conn, merge_id, dry_run=False)

        self.assertEqual(report["skipped"]["videos"], ["test:e1"])
        self.assertEqual(report["restored"]["videos"], 0)
        cast = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:e1'").fetchone()[0]
        self.assertEqual(json.loads(cast), ["Boston Jock", "Somebody New"])

    def test_force_restores_the_film_anyway(self):
        merge_id = self._seed_and_merge()
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = %s WHERE id = 'test:e1'",
                (json.dumps(["Boston Jock", "Somebody New"]),))

        report = undo_merge(self.conn, merge_id, dry_run=False, force=True)

        self.assertEqual(report["restored"]["videos"], 1)
        cast = self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:e1'").fetchone()[0]
        self.assertEqual(json.loads(cast), ["BostonJock"])

    def test_a_photo_replaced_after_the_merge_keeps_its_new_value(self):
        merge_id = self._seed_and_merge()
        with self.conn:
            self.conn.execute(
                "UPDATE performer_photos SET thumb = 'http://img/new.jpg'"
                " WHERE name = 'Boston Jock'")

        report = undo_merge(self.conn, merge_id, dry_run=False)

        self.assertEqual(report["skipped"]["photos"], ["changed_since_merge"])
        thumb = self.conn.execute(
            "SELECT thumb FROM performer_photos WHERE name = 'Boston Jock'").fetchone()[0]
        self.assertEqual(thumb, "http://img/new.jpg")


class SchemaTest(unittest.TestCase):
    def test_the_journal_table_is_part_of_the_migrated_schema(self):
        conn = db.connect(TEST_URL)
        try:
            columns = {row[0] for row in conn.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'performer_merge_journal'")}
        finally:
            conn.close()
        self.assertIn("payload", columns)
        self.assertIn("undone_at", columns)


if __name__ == "__main__":
    unittest.main()
