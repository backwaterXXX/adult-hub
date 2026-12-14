"""Admin v2 proposal queue: the panel endpoints answer without touching a database."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from resolver import admin_v2_proposals


class _Cursor:
    def __init__(self, rows=()) -> None:
        self._rows = list(rows)
        self.rowcount = len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, overview=(1, 2, 3), proposals=(), stats=None) -> None:
        self.overview = overview
        self.proposals = list(proposals)
        self.stats = stats or ((1, 0, 0, 0, 1), ((("phash", "pending", 1),)), (("created", 1),))
        self.row_for_update: list[tuple] = []
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def execute(self, sql, params=None) -> _Cursor:
        statement = " ".join(sql.split())
        if "AS analyses" in statement:
            return _Cursor([self.overview])
        if "FROM video_cast_proposals" in statement and "GROUP BY source" in statement:
            return _Cursor(self.stats[1])
        if "FROM video_cast_proposal_events" in statement:
            return _Cursor(self.stats[2])
        if "count(*) FILTER" in statement:
            return _Cursor([self.stats[0]])
        if "UPDATE video_cast_proposals" in statement:
            return _Cursor(self.row_for_update)
        if "SELECT proposal_id" in statement:
            return _Cursor(self.proposals)
        return _Cursor()

    def commit(self) -> None:
        self.committed = True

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


def _client(conn: _Conn, *, blocked: bool = False) -> TestClient:
    app = FastAPI()
    app.include_router(admin_v2_proposals.build_router(_Admin(blocked=blocked)))
    return TestClient(app), conn


class ProposalPanelTests(unittest.TestCase):
    def setUp(self):
        self.conn = _Conn()
        patcher = mock.patch("common.db.connect", return_value=self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_overview_reports_analyses_errors_and_sources(self):
        client, _ = _client(self.conn)
        response = client.get("/api/v2/proposals/overview?hours=48")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["analyses"], 1)
        self.assertEqual(body["errors"], 2)
        self.assertEqual(body["totals"]["pending"], 1)
        self.assertEqual(body["by_source"][0]["source"], "phash")
        self.assertEqual(body["since_hours"], 48)

    def test_overview_is_refused_when_admin_is_not_local(self):
        client, _ = _client(self.conn, blocked=True)
        response = client.get("/api/v2/proposals/overview")
        self.assertEqual(response.status_code, 403)

    def test_queue_returns_the_proposals_it_was_given(self):
        self.conn.proposals = [("prop-1", "telegram:1:2:3", "stashdb:a", "Adam", "phash",
                               "pending", 0.7, {}, None, None, None, None, None)]
        client, _ = _client(self.conn)
        response = client.get("/api/v2/proposals?status=pending")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["proposals"][0]["proposal_id"], "prop-1")

    def test_unknown_source_is_a_client_error(self):
        client, _ = _client(self.conn)
        response = client.get("/api/v2/proposals?source=astrology")
        self.assertEqual(response.status_code, 400)

    def test_decision_rejects_an_unknown_status(self):
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/prop-1/decision", json={"status": "maybe"})
        self.assertEqual(response.status_code, 400)

    def test_decision_commits_an_approval(self):
        self.conn.row_for_update = [("prop-1",)]
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/prop-1/decision",
                               json={"status": "approved", "actor": "reviewer"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["changed"])
        self.assertTrue(self.conn.committed)


if __name__ == "__main__":
    unittest.main()
