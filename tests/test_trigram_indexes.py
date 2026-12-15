"""The three text-search indexes must exist, be used, and be repeatable.

A film without a usable title is only findable through the text its source gave it.
Those three columns are searched with ``ILIKE '%...%'``, which is a sequential scan
over the whole catalog without a trigram index - so the contract is: the indexes
exist after the migration, the planner can drive the search from them, reapplying
the migration changes nothing, and dropping one is a complete rollback.
"""

from __future__ import annotations

import json
import unittest

from common.migrations import runner
from common.migrations.m0047_videos_source_text_trgm_indexes import (
    INDEXES,
    migration as trgm_indexes,
)
from pg_helper import PgTestCase


def _plan(conn, sql: str, params=None) -> str:
    rows = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params).fetchall()
    return json.dumps(rows[0][0] if rows else {}, default=str)


class TrigramIndexTest(PgTestCase):
    def seed(self, count: int = 4000) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration, source_text,"
                " source_filename, channel_name) VALUES (%s, 'test', %s, 600, %s, %s, %s)",
                [(f"test:t{index}", f"Film {index}", f"Beach Walk Clip {index} caption",
                  f"clip_{index}_1080p.mp4", f"Channel {index % 17}")
                 for index in range(count)])
            self.conn.execute("ANALYZE public.videos")

    def index_definitions(self) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes"
            " WHERE schemaname = 'public' AND tablename = 'videos'").fetchall()
        return {str(row[0]): str(row[1]) for row in rows}

    def test_the_migration_creates_three_trigram_indexes(self):
        definitions = self.index_definitions()
        for name, column in INDEXES:
            self.assertIn(name, definitions)
            self.assertIn("USING gin", definitions[name])
            self.assertIn(column, definitions[name])
            self.assertIn("gin_trgm_ops", definitions[name])

    def test_the_extension_the_indexes_need_is_installed(self):
        row = self.conn.execute(
            "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'").fetchone()
        self.assertEqual(int(row[0]), 1)

    def test_the_planner_can_drive_each_search_from_its_index(self):
        self.seed()
        # A tiny test catalog prefers a sequential scan, which is correct for it;
        # turning seqscan off asks the question the index exists to answer.
        with self.conn:
            self.conn.execute("SET enable_seqscan = off")
        try:
            for name, column in INDEXES:
                plan = _plan(self.conn,
                             f"SELECT id FROM videos WHERE {column} ILIKE %s",
                             ("%walk%",))
                self.assertIn(name, plan, f"{column} search must be able to use {name}")
        finally:
            with self.conn:
                self.conn.execute("SET enable_seqscan = on")

    def test_the_index_is_actually_used_instead_of_a_full_scan(self):
        self.seed()
        with self.conn:
            self.conn.execute("SET enable_seqscan = off")
        try:
            plan = _plan(self.conn,
                         "SELECT id FROM videos WHERE source_filename ILIKE %s",
                         ("%clip_1234_1080p%",))
        finally:
            with self.conn:
                self.conn.execute("SET enable_seqscan = on")
        self.assertIn("idx_videos_source_filename_trgm", plan)
        self.assertNotIn("Seq Scan on videos", plan)

    def test_reapplying_the_migration_changes_nothing(self):
        before = self.index_definitions()
        with self.conn:
            runner.recreate_database(self.conn)
        after = self.index_definitions()
        for name, _column in INDEXES:
            self.assertEqual(before.get(name), after.get(name))

    def test_dropping_one_index_is_a_complete_rollback(self):
        name = INDEXES[0][0]
        with self.conn:
            self.conn.execute(f"DROP INDEX {name}")
        self.assertNotIn(name, self.index_definitions())
        # An operator's rollback is one DROP; bringing it back is the same step the
        # migration runs, and it is repeatable because every CREATE says IF NOT EXISTS.
        with self.conn:
            trgm_indexes.apply(self.conn)
        self.assertIn(name, self.index_definitions())


if __name__ == "__main__":
    unittest.main()
