"""The Stage 5.2 observation report: window handling and query wiring only."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from tools import observe_face_shadow


class _Description:
    def __init__(self, names: list[str]) -> None:
        self._names = names

    def __iter__(self):
        return iter([type("Column", (), {"name": name})() for name in self._names])


class _Cursor:
    def __init__(self, names: list[str], rows: list[tuple]) -> None:
        self.description = _Description(names)
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows


class _Conn:
    def __init__(self) -> None:
        self.params: list[tuple] = []
        self.rolled_back = False
        self.closed = False

    def execute(self, sql: str, params=None) -> _Cursor:
        self.params.append(params)
        if "video_face_decisions" in sql and "GROUP BY level" in sql:
            return _Cursor(["level", "reason", "decisions"],
                           [("auto", "unambiguous", 3), ("no_result", "skipped:MlTimeout", 1)])
        if "GROUP BY auto_gate" in sql:
            return _Cursor(["auto_gate", "auto_gate_reason", "films", "decisions"],
                           [("would_apply", "shadow_simulated", 2, 2),
                            ("blocked", "material_not_opted_in", 1, 1)])
        if "GROUP BY analysed" in sql:
            return _Cursor(["analysed", "jobs", "p50_ms"],
                           [(True, 4, 1200.0), (False, 10, 1100.0)])
        return _Cursor(["value"], [])

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


class ObserveFaceShadowTests(unittest.TestCase):
    def _run(self, argv: list[str], conn: _Conn) -> dict:
        out = io.StringIO()
        with mock.patch.object(observe_face_shadow.db, "connect", return_value=conn), \
                redirect_stdout(out):
            code = observe_face_shadow.main(argv)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_clamps_the_window_to_a_sane_range(self):
        conn = _Conn()
        report = self._run(["--since-hours", "100000"], conn)
        self.assertEqual(report["window_hours"], 8760)
        self.assertTrue(all(params == (8760,) for params in conn.params))

    def test_reports_decisions_jobs_and_cost(self):
        conn = _Conn()
        report = self._run(["--since-hours", "24"], conn)
        self.assertEqual(report["decisions"][0]["level"], "auto")
        self.assertEqual(report["cost"][0]["analysed"], True)
        self.assertIn("phash_jobs", report)
        self.assertIn("frame_shape", report)

    def test_reports_shadow_verdicts_and_never_a_person(self):
        """A pilot is measured by codes: would apply, blocked, and why."""
        conn = _Conn()
        report = self._run(["--since-hours", "24"], conn)
        verdicts = report["shadow_verdicts"]
        self.assertEqual(verdicts[0]["auto_gate"], "would_apply")
        self.assertEqual(verdicts[0]["films"], 2)
        self.assertEqual(verdicts[1]["auto_gate_reason"], "material_not_opted_in")
        self.assertNotIn("performer", json.dumps(verdicts).lower())
        self.assertNotIn("cast", json.dumps(verdicts).lower())

    def test_is_read_only(self):
        conn = _Conn()
        self._run(["--since-hours", "1"], conn)
        self.assertTrue(conn.rolled_back)
        self.assertTrue(conn.closed)


if __name__ == "__main__":
    unittest.main()
