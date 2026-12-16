"""The automation view over HTTP: counts, exceptions, one switch and one undo.

The panel reads a decision and a change as two different numbers, so these tests
assert the shape that makes that possible rather than the exact query text.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from resolver import admin_v2_automation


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


#: What the panel asked, and the one row set it gets back. A query is recognised by a
#: phrase only it contains, so the fake says "this is what the database would answer"
#: instead of re-implementing SQL. Order matters: the first phrase wins.
_ANSWERS: tuple[tuple[tuple[str, ...], tuple], ...] = (
    (("count(*) FILTER (WHERE outcome = 'applied')",
      "FROM automation_decisions"),
     ((2, 3, 1, 0, 1, 0, 0, 2, 1, 1, 2, 1),)),
    # The classifier asks its own questions. An empty answer means "nothing is stuck",
    # which is what this fixture asserts through the older keys.
    (("performer_merge_journal",), ()),
    (("WHERE outcome = 'failed' AND at >",), ()),
    (("defer.stale_audit",), ()),
    (("review.manual_override",), ()),
    (("s.rule_id = ANY(%s)",), ()),
    # The digest the panel has always read: one row per rule that stopped.
    (("array_agg(proposal_id",),
     (("review.identity_assignment", "review", 5, 4, "2026-12-15T19:00:00", "p1"),)),
    (("SELECT count(*) FROM automation_proposal_state",), ((4,),)),
    (("FROM automation_proposal_state",), (("defer", 4, 4),)),
    (("FROM automation_decisions", "GROUP BY rule_id"),
     (("auto_apply.already_satisfied", "auto_apply", 3, 0),)),
    (("FROM processing_state",), (("title_performers", "no_match", 10, 0, 0),)),
    (("FROM automation_rules",), ()),
)


class _Conn:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False
        self.closed = False
        self.statements: list[str] = []

    def execute(self, statement, params=None):
        self.statements.append(" ".join(str(statement).split()))
        sql = self.statements[-1]
        for needles, rows in _ANSWERS:
            if all(needle in sql for needle in needles):
                return _Cursor(rows)
        if sql.startswith("SELECT count(*)"):
            return _Cursor([(1,)])
        return _Cursor([])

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

    def __init__(self, blocked: bool = False, denied: bool = False) -> None:
        self.blocked = blocked
        self.denied = denied

    def _admin_blocked(self, request) -> bool:
        return self.blocked

    def _write_denied(self, request):
        if self.denied:
            return JSONResponse({"ok": False, "error": "Matching Origin required."},
                                status_code=403)
        return None

    def _capabilities(self):
        return {"worker": {"available": True, "worker_version": "0.7.8",
                           "updated_at": "2026-12-15T19:00:00", "age_seconds": 3,
                           "actions": ["hide", "metadata_update"]},
                "worker_ready": True}


def _client(blocked: bool = False, denied: bool = False) -> TestClient:
    app = FastAPI()
    app.include_router(admin_v2_automation.build_router(
        _Admin(blocked=blocked, denied=denied)))
    return TestClient(app)


class AutomationRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _Conn()
        patcher = mock.patch("common.db.connect", return_value=self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = _client()

    def test_the_overview_separates_decisions_from_writes(self):
        response = self.client.get("/api/v2/automation/overview")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        stats = body["stats"]
        self.assertEqual(stats["applied"], 2)
        self.assertEqual(stats["closed_without_change"], 3)
        self.assertEqual(stats["cast_first"], 1)
        self.assertEqual(stats["cast_widened"], 1)
        self.assertEqual(stats["conflicts"], 1)
        self.assertIn("rules", body)
        self.assertIn("gallery_audit", body)
        self.assertIn("transfer", body)
        self.assertIn("worker", body)
        self.assertTrue(self.conn.rolled_back)

    def test_the_attention_digest_lists_only_exceptions(self):
        response = self.client.get("/api/v2/automation/attention")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["needs_attention"])
        self.assertEqual(body["items"][0]["rule_id"], "review.identity_assignment")
        self.assertEqual(body["items"][0]["decisions"], 5)
        # The same rows are also returned split into problems and suggestions, and
        # the older keys are untouched so a client that only knows them keeps working.
        self.assertIn("required", body)
        self.assertIn("optional", body)
        self.assertIn("waiting", body)
        self.assertEqual(body["required"]["total"], 0)
        self.assertFalse(body["required"]["needs_attention"])
        self.assertEqual(body["waiting"]["total"], 4)

    def test_the_rule_list_carries_the_switch_and_the_reason(self):
        response = self.client.get("/api/v2/automation/rules")

        self.assertEqual(response.status_code, 200, response.text)
        rules = response.json()["rules"]
        self.assertTrue(rules)
        self.assertTrue(all("reason" in entry for entry in rules))
        self.assertTrue(all("enabled" in entry for entry in rules))

    def test_switching_a_rule_off_is_a_write_and_is_checked(self):
        denied = _client(denied=True).post(
            "/api/v2/automation/rules/auto_apply.already_satisfied/enabled",
            json={"enabled": False})
        self.assertEqual(denied.status_code, 403)

        bad_shape = self.client.post(
            "/api/v2/automation/rules/auto_apply.already_satisfied/enabled",
            json={"enabled": "no"})
        self.assertEqual(bad_shape.status_code, 400)

        extra = self.client.post(
            "/api/v2/automation/rules/auto_apply.already_satisfied/enabled",
            json={"enabled": True, "oops": 1})
        self.assertEqual(extra.status_code, 400)

    def test_an_unknown_rule_is_a_404_not_a_silent_success(self):
        with mock.patch("common.automation.set_rule_enabled",
                        return_value={"found": False}):
            response = self.client.post(
                "/api/v2/automation/rules/nope.nope/enabled", json={"enabled": True})
        self.assertEqual(response.status_code, 404)

    def test_a_known_rule_switch_commits(self):
        with mock.patch("common.automation.set_rule_enabled",
                        return_value={"found": True, "rule_id": "defer.stale_audit",
                                      "enabled": False}):
            response = self.client.post(
                "/api/v2/automation/rules/defer.stale_audit/enabled",
                json={"enabled": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["enabled"])
        self.assertTrue(self.conn.committed)

    def test_the_history_rejects_an_unknown_decision(self):
        response = self.client.get("/api/v2/automation/decisions?decision=maybe")
        self.assertEqual(response.status_code, 400)

    def test_the_history_answers_with_rows(self):
        response = self.client.get("/api/v2/automation/decisions?limit=10")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["decisions"], [])
        self.assertEqual(body["limit"], 10)

    def test_a_revert_is_a_dry_run_by_default(self):
        with mock.patch("common.automation.revert_decision",
                        return_value={"ok": True, "decision_id": 7,
                                      "would_restore": ["A"]}) as revert:
            response = self.client.post("/api/v2/automation/decisions/7/revert",
                                        json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(revert.call_args.kwargs["dry_run"])
        self.assertTrue(self.conn.rolled_back)

    def test_a_revert_that_finds_a_conflict_is_a_409(self):
        with mock.patch("common.automation.revert_decision",
                        return_value={"ok": False, "reason": "changed_since_automation"}):
            response = self.client.post("/api/v2/automation/decisions/7/revert",
                                        json={"dry_run": False})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "changed_since_automation")

    def test_an_unknown_decision_is_a_404(self):
        with mock.patch("common.automation.revert_decision",
                        return_value={"ok": False, "reason": "unknown_decision"}):
            response = self.client.post("/api/v2/automation/decisions/99/revert",
                                        json={"dry_run": False})
        self.assertEqual(response.status_code, 404)

    def test_a_blocked_panel_reads_nothing(self):
        blocked = _client(blocked=True)
        for path in ("/api/v2/automation/overview",
                     "/api/v2/automation/attention",
                     "/api/v2/automation/rules",
                     "/api/v2/automation/decisions"):
            self.assertEqual(blocked.get(path).status_code, 403, path)

    def test_every_route_is_under_the_v2_prefix(self):
        paths = [route.path for route in
                 admin_v2_automation.build_router(_Admin()).routes]
        self.assertTrue(paths)
        for path in paths:
            self.assertTrue(path.startswith("/api/v2/automation"), path)


if __name__ == "__main__":
    unittest.main()
