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

    def __init__(self, blocked: bool = False, denied: bool = False) -> None:
        self.blocked = blocked
        self.denied = denied

    def _admin_blocked(self, request) -> bool:
        return self.blocked

    def _write_denied(self, request):
        if self.denied:
            return JSONResponse({"error": "Matching Origin required."}, status_code=403)
        return None


def _client(blocked: bool = False, denied: bool = False) -> TestClient:
    app = FastAPI()
    app.include_router(admin_v2_proposal_queue.build_router(
        _Admin(blocked=blocked, denied=denied)))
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
                                None, "Brother Crush 8", None)]
        response = _client().get("/api/v2/proposal-queue?kind=cast&status=pending")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["proposals"][0]["proposal_id"], "prop-1")
        self.assertEqual(body["proposals"][0]["payload"]["performer_name"], "Adam")
        self.assertEqual(body["proposals"][0]["video_title"], "Brother Crush 8")
        self.assertFalse(body["proposals"][0]["has_writer"],
                         "a kind with no apply path in the registry offers no apply")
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


class ProposalQueueDecisionTests(unittest.TestCase):
    """The decision route: who may write, what it stores, and what it refuses."""

    def setUp(self) -> None:
        self.conn = mock.Mock()
        self.conn.execute.return_value = _Cursor()
        patcher = mock.patch("common.db.connect", return_value=self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, payload, *, denied: bool = False, proposal: str = "prop-1"):
        with mock.patch("common.proposals.decide_proposal", return_value=True) as decide, \
             mock.patch("common.proposals.revert_proposal", return_value="approved") as revert:
            response = _client(denied=denied).post(
                f"/api/v2/proposal-queue/{proposal}/decision", json=payload)
        return response, decide, revert

    def test_approving_records_the_decision_and_names_the_actor(self):
        response, decide, _revert = self._post({"status": "approved", "actor": "konrad"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["changed"])
        self.assertEqual(body["status"], "approved")
        self.assertTrue(decide.called)
        _args, kwargs = decide.call_args
        self.assertEqual(kwargs["status"], "approved")
        self.assertEqual(kwargs["actor"], "konrad")
        self.assertTrue(self.conn.commit.called)

    def test_pending_means_revert_and_reports_what_it_came_back_from(self):
        response, decide, revert = self._post({"status": "pending", "actor": "konrad"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["changed"])
        self.assertEqual(body["previous"], "approved")
        self.assertTrue(revert.called)
        self.assertFalse(decide.called)

    def test_reverting_something_already_pending_changes_nothing(self):
        with mock.patch("common.proposals.revert_proposal", return_value=None):
            response = _client().post("/api/v2/proposal-queue/prop-1/decision",
                                      json={"status": "pending"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["changed"])

    def test_an_unknown_status_is_refused_before_any_write(self):
        with mock.patch("common.proposals.decide_proposal") as decide:
            response = _client().post("/api/v2/proposal-queue/prop-1/decision",
                                      json={"status": "maybe"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(decide.called)
        self.assertFalse(self.conn.commit.called)

    def test_a_body_is_required(self):
        response = _client().post("/api/v2/proposal-queue/prop-1/decision")
        self.assertEqual(response.status_code, 400)

    def test_a_write_without_authorization_never_reaches_the_queue(self):
        response, decide, revert = self._post({"status": "approved"}, denied=True)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(decide.called)
        self.assertFalse(revert.called)
        self.assertFalse(self.conn.commit.called)

    def test_a_failing_database_says_so_instead_of_reports_success(self):
        with mock.patch("common.db.connect", side_effect=OSError("down")):
            response = _client().post("/api/v2/proposal-queue/prop-1/decision",
                                      json={"status": "approved"})
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])


class ProposalQueueApplyTests(unittest.TestCase):
    """Applying a decision writes the consequence, and only after a decision."""

    def setUp(self) -> None:
        self.conn = mock.Mock()
        patcher = mock.patch("common.db.connect", return_value=self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, payload=None, *, denied: bool = False, outcome=None, error=None):
        target = mock.Mock()
        if error is not None:
            target.side_effect = error
        else:
            target.return_value = outcome or {"changed": True, "reason": "applied",
                                              "video_id": "telegram:1:2:3",
                                              "cast": ["Adam Awbride"], "kind": "cast"}
        with mock.patch("common.proposals.apply_proposal", target):
            response = _client(denied=denied).post(
                "/api/v2/proposal-queue/prop-1/apply", json=payload or {})
        return response, target

    def test_an_approved_claim_reaches_the_cast(self):
        response, apply = self._post({"actor": "konrad"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["changed"])
        self.assertEqual(body["cast"], ["Adam Awbride"])
        _args, kwargs = apply.call_args
        self.assertEqual(kwargs["actor"], "konrad")
        self.assertFalse(kwargs["dry_run"])
        self.assertTrue(self.conn.commit.called)

    def test_a_dry_run_is_passed_through_and_still_commits_nothing(self):
        response, apply = self._post({"dry_run": True})
        self.assertEqual(response.status_code, 200, response.text)
        _args, kwargs = apply.call_args
        self.assertTrue(kwargs["dry_run"])

    def test_a_kind_without_a_writer_is_a_conflict_not_a_success(self):
        from common.proposals import NotApplicable

        response, _apply = self._post(error=NotApplicable("no writer for metadata"))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()["ok"])

    def test_an_unapproved_claim_answers_with_the_reason(self):
        response, _apply = self._post(outcome={"changed": False, "reason": "not_approved"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["reason"], "not_approved")

    def test_the_write_never_runs_without_authorization(self):
        response, apply = self._post({"actor": "konrad"}, denied=True)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(apply.called)
        self.assertFalse(self.conn.commit.called)

    def test_a_failing_database_is_not_reported_as_applied(self):
        response, _apply = self._post(error=OSError("down"))
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])


if __name__ == "__main__":
    unittest.main()
