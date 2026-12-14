"""The stored lookalike audit: writes, reads and the empty-audit case."""

from __future__ import annotations

import unittest

from common.performer_lookalikes import load_exclusions, store_exclusions


class RecordingCursor:
    def __init__(self, rows=()) -> None:
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class RecordingConn:
    def __init__(self, *, audit=(), members=()) -> None:
        self.audit = list(audit)
        self.members = list(members)
        self.calls: list[tuple[str, object]] = []

    def execute(self, sql: str, params=None) -> RecordingCursor:
        self.calls.append((" ".join(sql.split()), params))
        if "FROM performer_lookalike_audits" in sql:
            return RecordingCursor(self.audit)
        if "FROM performer_lookalike_exclusions" in sql:
            return RecordingCursor(self.members)
        return RecordingCursor()

    def statements(self) -> list[str]:
        return [sql for sql, _params in self.calls]

    def inserts(self) -> list[object]:
        return [params for sql, params in self.calls if sql.startswith("INSERT INTO performer_lookalike_exclusions")]


class StoreExclusionsTests(unittest.TestCase):
    def test_writes_one_row_per_group_member(self) -> None:
        conn = RecordingConn()
        groups = [{"members": ["a", "b"], "reasons": ["centroid>=0.6"]},
                  {"members": ["c"], "reasons": ["individual_median>=0.45"]}]

        written = store_exclusions(conn, groups, centroid_threshold=0.6,
                                   individual_threshold=0.45, gallery_count=12)

        self.assertEqual(written, 3)
        self.assertEqual([params[0] for params in conn.inserts()], ["a", "b", "c"])
        self.assertEqual(conn.inserts()[0][1], "group-1")
        self.assertEqual(conn.inserts()[2][1], "group-2")

    def test_an_audit_without_groups_is_still_recorded(self) -> None:
        conn = RecordingConn()

        written = store_exclusions(conn, [], centroid_threshold=0.6,
                                   individual_threshold=0.45, gallery_count=12)

        self.assertEqual(written, 0)
        self.assertIn("INSERT INTO performer_lookalike_audits", " ".join(conn.statements()))
        self.assertIn("DELETE FROM performer_lookalike_exclusions", conn.statements())

    def test_previous_members_are_cleared_before_the_new_ones(self) -> None:
        conn = RecordingConn()

        store_exclusions(conn, [{"members": ["a"], "reasons": []}],
                         centroid_threshold=0.6, individual_threshold=0.45,
                         gallery_count=3)

        statements = conn.statements()
        self.assertLess(statements.index("DELETE FROM performer_lookalike_exclusions"),
                        statements.index(
                            "INSERT INTO performer_lookalike_exclusions (performer_id, "
                            "group_label, reasons) VALUES (%s, %s, %s)"))


class LoadExclusionsTests(unittest.TestCase):
    def test_unaudited_database_reports_nothing(self) -> None:
        self.assertEqual(load_exclusions(RecordingConn()), (set(), {}))

    def test_audit_metadata_and_members_are_returned(self) -> None:
        conn = RecordingConn(
            audit=[("2026-12-14 16:40:00+00", 1172, 1, 3, 0.6, 0.45)],
            members=[("alice",), ("bob",), ("carol",)],
        )

        excluded, meta = load_exclusions(conn)

        self.assertEqual(excluded, {"alice", "bob", "carol"})
        self.assertEqual(meta["gallery_count"], 1172)
        self.assertEqual(meta["group_count"], 1)
        self.assertEqual(meta["member_count"], 3)
        self.assertEqual(meta["centroid_threshold"], 0.6)

    def test_zero_group_audit_is_not_a_missing_audit(self) -> None:
        conn = RecordingConn(audit=[("2026-12-14 16:40:00+00", 1172, 0, 0, 0.6, 0.45)])

        excluded, meta = load_exclusions(conn)

        self.assertEqual(excluded, set())
        self.assertEqual(meta["group_count"], 0)


if __name__ == "__main__":
    unittest.main()
