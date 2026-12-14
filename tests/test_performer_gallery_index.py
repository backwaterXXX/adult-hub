"""Unit tests for the shared gallery loading (fake database, no models)."""

from __future__ import annotations

import unittest

import numpy as np

from common.performer_gallery_index import (
    decision_inputs,
    load_gallery_photos,
    load_ready_galleries,
    lookalike_exclusions,
)


def _blob(*values: float) -> bytes:
    return np.asarray(values, dtype="<f4").tobytes()


class FakeCursor:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class FakeConn:
    def __init__(self, *, galleries=(), photos=(), audit=(), excluded=()) -> None:
        self.galleries = list(galleries)
        self.photos = list(photos)
        self.audit = list(audit)
        self.excluded = list(excluded)
        self.statements: list[str] = []
        self.params: list = []

    def execute(self, sql: str, params=None) -> FakeCursor:
        self.statements.append(sql)
        self.params.append(params)
        if "performer_lookalike_audits" in sql:
            return FakeCursor(self.audit)
        if "performer_lookalike_exclusions" in sql:
            return FakeCursor(self.excluded)
        if "performer_reference_galleries" in sql:
            return FakeCursor(self.galleries)
        return FakeCursor(self.photos)


def _conn() -> FakeConn:
    return FakeConn(
        galleries=[("alice", "Alice", _blob(1.0, 0.0), 2),
                   ("bob", "Bob", _blob(0.0, 1.0), 2)],
        photos=[("alice", _blob(1.0, 0.0), 2), ("bob", _blob(0.0, 1.0), 2)],
    )


class LoadReadyGalleriesTest(unittest.TestCase):
    def test_returns_ids_names_and_unit_centroids(self) -> None:
        galleries = load_ready_galleries(_conn())
        self.assertEqual([row[0] for row in galleries], ["alice", "bob"])
        self.assertEqual(galleries[0][1], "Alice")
        self.assertAlmostEqual(float(np.linalg.norm(galleries[0][2])), 1.0, places=5)

    def test_empty_result_is_empty_list(self) -> None:
        self.assertEqual(load_ready_galleries(FakeConn()), [])


class LoadGalleryPhotosTest(unittest.TestCase):
    def test_groups_photos_per_performer(self) -> None:
        photos = load_gallery_photos(_conn(), ["alice", "bob"])
        self.assertEqual(sorted(photos), ["alice", "bob"])
        self.assertEqual(photos["alice"].shape, (1, 2))


class LookalikeExclusionsTest(unittest.TestCase):
    def test_identical_galleries_are_excluded(self) -> None:
        ids = ["alice", "bob"]
        centroids = np.asarray([np.asarray([1.0, 0.0], dtype=np.float32),
                                np.asarray([1.0, 0.0], dtype=np.float32)])
        photos = {"alice": np.asarray([[1.0, 0.0]], dtype=np.float32),
                  "bob": np.asarray([[1.0, 0.0]], dtype=np.float32)}
        self.assertEqual(lookalike_exclusions(ids, centroids, photos), {"alice", "bob"})

    def test_distinct_galleries_are_kept(self) -> None:
        ids = ["alice", "bob"]
        centroids = np.asarray([np.asarray([1.0, 0.0], dtype=np.float32),
                                np.asarray([0.0, 1.0], dtype=np.float32)])
        photos = {"alice": np.asarray([[1.0, 0.0]], dtype=np.float32),
                  "bob": np.asarray([[0.0, 1.0]], dtype=np.float32)}
        self.assertEqual(lookalike_exclusions(ids, centroids, photos), set())

    def test_single_gallery_has_no_exclusions(self) -> None:
        centroids = np.asarray([np.asarray([1.0, 0.0], dtype=np.float32)])
        self.assertEqual(lookalike_exclusions(["alice"], centroids, {}), set())


class DecisionInputsTest(unittest.TestCase):
    def test_returns_names_plain_centroids_and_exclusions(self) -> None:
        names, galleries, excluded = decision_inputs(_conn())
        self.assertEqual(names, {"alice": "Alice", "bob": "Bob"})
        self.assertEqual(set(galleries), {"alice", "bob"})
        self.assertIsInstance(galleries["alice"], tuple)
        self.assertEqual(excluded, set())

    def test_empty_database_returns_empty_inputs(self) -> None:
        self.assertEqual(decision_inputs(FakeConn()), ({}, {}, set()))

    def test_stored_audit_is_used_without_comparing_galleries(self) -> None:
        conn = FakeConn(
            galleries=[("alice", "Alice", _blob(1.0, 0.0), 2),
                       ("bob", "Bob", _blob(0.0, 1.0), 2)],
            audit=[("2026-12-14", 2, 1, 2, 0.6, 0.45)],
            excluded=[("alice",)],
        )
        names, galleries, excluded = decision_inputs(conn)
        self.assertEqual(set(names), {"alice", "bob"})
        self.assertEqual(excluded, {"alice"})
        self.assertFalse([sql for sql in conn.statements if "performer_reference_embeddings" in sql])

    def test_untrusted_audit_falls_back_to_comparing_galleries(self) -> None:
        names, galleries, excluded = decision_inputs(_conn())
        self.assertEqual(set(names), {"alice", "bob"})
        self.assertEqual(excluded, set())

    def test_exclusions_are_taken_from_the_caller_when_given(self) -> None:
        conn = _conn()
        _names, _galleries, excluded = decision_inputs(conn, exclusions={"bob"})
        self.assertEqual(excluded, {"bob"})
        self.assertFalse([sql for sql in conn.statements if "performer_lookalike" in sql])


class ReadyGalleryModelFilterTest(unittest.TestCase):
    def test_model_version_is_passed_to_the_query(self) -> None:
        conn = FakeConn(galleries=[("alice", "Alice", _blob(1.0, 0.0), 2)])
        load_ready_galleries(conn, "model-a")
        self.assertIn("model_version = %s", conn.statements[0])
        self.assertEqual(conn.params[0], ("model-a",))

    def test_without_a_model_every_ready_gallery_is_used(self) -> None:
        conn = FakeConn(galleries=[("alice", "Alice", _blob(1.0, 0.0), 2)])
        load_ready_galleries(conn)
        self.assertNotIn("model_version", conn.statements[0])


if __name__ == "__main__":
    unittest.main()
