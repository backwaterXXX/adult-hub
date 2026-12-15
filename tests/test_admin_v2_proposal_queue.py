"""The shared proposal queue answers through Admin v2, without a browser."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from resolver import admin_v2_proposal_queue


class _Cursor:
    def __init__(self, rows=()) -> None:
        self._rows = list(rows)
        self.rowcount = len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _Conn:
    def __init__(self, proposals=(), totals=(1, 0, 0, 0, 0, 1)) -> None:
        self.proposals = list(proposals)
        self.totals = totals
        self.rolled_back = False
        self.closed = False
        self.statements: list[str] = []

    def execute(self, statement, params=None):
        self.statements.append(" ".join(statement.split()))
        if "count(*) FILTER" in statement:
            return _Cursor([self.totals])
        if "FROM video_proposals" in statement:
            return _Cursor(self.proposals)
        return _Cursor([])

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


class _Admin:
    JSONResponse = JSONResponse
    asyncio = asyncio
    HUB_DB_URL = "dbname=unused"

    def __init__(self, blocked: bool = False) -> None:
        self.blocked = blocked

    def _admin_blocked(self, request) -> bool:
        return self.blocked


def _client(blocked: bool = False) -> TestClient:
    app = FastAPI()
    app.include_router(admin_v2_proposal_queue.build_router(_Admin(blocked=blocked)))
    return TestClient(app)


class ProposalQueueApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _Conn()
        patcher = mock.patch("common.db.connect", return_value=self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_queue_answers_with_rows_and_no_connection_left_open(self):
        self.conn.proposals = [("prop-1", "cast", "telegram:1:2:3", "stashdb:a", "phash",
                                None, {"performer_name": "Adam"}, {"score": 0.7}, 0.7,
                                "pending", "key-1", None, None, None, None, None, None,
                                None, "Brother Crush 8")]
        response = _client().get("/api/v2/proposal-queue?kind=cast&status=pending")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["proposals"][0]["proposal_id"], "prop-1")
        self.assertEqual(body["proposals"][0]["payload"]["performer_name"], "Adam")
        self.assertEqual(body["proposals"][0]["video_title"], "Brother Crush 8")
        self.assertEqual(body["limit"], 50)
        self.assertTrue(self.conn.closed)
        self.assertTrue(self.conn.rolled_back, "reading must not leave a transaction open")

    def test_an_unknown_status_is_a_client_error(self):
        response = _client().get("/api/v2/proposal-queue?status=maybe")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_paging_is_explicit_in_the_answer(self):
        response = _client().get("/api/v2/proposal-queue?offset=100&limit=25")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["offset"], body["limit"]), (100, 25))
        self.assertTrue(any("LIMIT %s OFFSET %s" in statement
                            for statement in self.conn.statements))

    def test_the_overview_reports_kinds_the_queue_understands(self):
        response = _client().get("/api/v2/proposal-queue/overview?hours=24")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["since_hours"], 24)
        self.assertEqual(body["totals"]["pending"], 1)
        self.assertIn("cast", body["kinds"])
        self.assertIn("metadata", body["kinds"])

    def test_a_remote_caller_is_refused(self):
        response = _client(blocked=True).get("/api/v2/proposal-queue")
        self.assertEqual(response.status_code, 403)

    def test_a_failed_read_says_so_instead_of_raising(self):
        patcher = mock.patch("common.db.connect", side_effect=OSError("down"))
        patcher.start()
        self.addCleanup(patcher.stop)
        response = _client().get("/api/v2/proposal-queue")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])


if __name__ == "__main__":
    unittest.main()
