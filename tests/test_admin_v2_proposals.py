"""Admin v2 proposal queue: the panel endpoints answer without touching a database."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from resolver import admin_v2_proposals


# One row of the evidence ledger, in the order common.video_face_evidence selects it:
# run, moment, film, position in the film, box, detector score, bytes, digest, model,
# written at, and the run that wrote it (raport-review59-2612 B1). A rerun is a new run;
# a second moment is a new ordinal in the same run.
_LEDGER_ROW = (1, 1, "telegram:1:2:3", 412.5, 96, 0.93, b"\xff\xd8crop", "a" * 64, "m1", None,
               "run-1")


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
        self.stats = stats or ((1, 0, 0, 0, 0, 1), ((("phash", "pending", 1),)), (("created", 1),))
        self.row_for_update: list[tuple] = []
        self.cast: str | None = None
        self.target: tuple | None = None
        self.reference_url: str | None = None
        self.reference_urls: list[str] = []
        self.catalog_image: str | None = None
        self.evidence: list[tuple] | None = None
        self.poster: bytes | None = None
        self.approved: list[tuple] = []
        self.catalog: dict[str, str] = {}
        self.written: list[tuple] = []
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def _evidence_rows(self, statement: str) -> list[tuple] | None:
        """The queries of the evidence screen, or None when this is another one."""
        if "FROM performer_reference_images" in statement:
            if self.reference_urls:
                return [(url,) for url in self.reference_urls]
            return [] if self.reference_url is None else [(self.reference_url,)]
        if "SELECT image_url FROM performer_catalog" in statement:
            return [] if self.catalog_image is None else [(self.catalog_image,)]
        if "FROM video_phash_thumbnails" in statement:
            return [] if self.poster is None else [(self.poster,)]
        if "FROM video_face_evidence" in statement:
            # one row per certified moment now, and a probe for the newest attempt
            rows = list(self.evidence or ())
            if "max(run_number)" in statement:
                return [(max(row[0] for row in rows) if rows else None,)]
            return rows
        if "SELECT video_id, performer_id, decision_job_id" in statement:
            return [] if self.target is None else [self.target]
        return None

    def _rows(self, statement: str, params) -> list[tuple]:
        evidence = self._evidence_rows(statement)
        if evidence is not None:
            return evidence
        return self._queue_rows(statement, params)

    def _queue_rows(self, statement: str, params) -> list[tuple]:
        if "SELECT performers FROM videos" in statement:
            return [] if self.cast is None else [(self.cast,)]
        if "ORDER BY lower(performer_name)" in statement:
            return self.approved
        if "FROM performer_catalog WHERE id" in statement:
            name = self.catalog.get(str((params or ("",))[0]))
            return [] if name is None else [(name,)]
        if "AS analyses" in statement:
            return [self.overview]
        if "FROM video_cast_proposals" in statement and "GROUP BY source" in statement:
            return self.stats[1]
        if "FROM video_cast_proposal_events" in statement:
            return self.stats[2]
        if "count(*) FILTER" in statement:
            return [self.stats[0]]
        if "UPDATE video_cast_proposals" in statement:
            return self.row_for_update
        if "p.proposal_id" in statement or "SELECT proposal_id" in statement:
            return self.proposals
        return []

    def execute(self, sql, params=None) -> _Cursor:
        statement = " ".join(sql.split())
        if "UPDATE videos SET performers" in statement:
            self.written.append(tuple(params or ()))
            return _Cursor()
        return _Cursor(self._rows(statement, params))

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

    def _write_denied(self, request):
        if self.blocked:
            return JSONResponse({"error": "Matching Origin required."}, status_code=403)
        return None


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
                               "pending", 0.7, {}, None, None, None, None, None,
                               None, None, "p-job-1", "Brother Crush 8")]
        client, _ = _client(self.conn)
        response = client.get("/api/v2/proposals?status=pending")
        self.assertEqual(response.status_code, 200, response.text)
        proposal = response.json()["proposals"][0]
        self.assertEqual(proposal["proposal_id"], "prop-1")
        self.assertEqual(proposal["video_title"], "Brother Crush 8")

    def test_unknown_source_is_a_client_error(self):
        client, _ = _client(self.conn)
        response = client.get("/api/v2/proposals?source=astrology")
        self.assertEqual(response.status_code, 400)

    def test_decision_rejects_an_unknown_status(self):
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/prop-1/decision", json={"status": "maybe"})
        self.assertEqual(response.status_code, 400)

    def test_decision_records_a_skip(self):
        # A reviewer who cannot judge the frame skips it: the proposal leaves the
        # queue without claiming the matcher was wrong.
        self.conn.row_for_update = [("prop-1",)]
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/prop-1/decision",
                               json={"status": "skipped", "actor": "reviewer"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["changed"])
        self.assertTrue(self.conn.committed)

    def test_decision_commits_an_approval(self):
        self.conn.row_for_update = [("prop-1",)]
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/prop-1/decision",
                               json={"status": "approved", "actor": "reviewer"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["changed"])
        self.assertTrue(self.conn.committed)

    def _castable(self):
        self.conn.cast = '["Existing Name"]'
        self.conn.approved = [("prop-1", "stashdb:a", "Adam Awbride", "phash", 0.8, None)]
        self.conn.catalog = {"stashdb:a": "Adam Awbride"}

    def test_apply_requires_a_film(self):
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/apply", json={})
        self.assertEqual(response.status_code, 400)

    def test_apply_dry_run_reports_and_rolls_back(self):
        self._castable()
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/apply",
                               json={"video_id": "telegram:1:2:3", "dry_run": True})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["mode"], "dry_run")
        self.assertEqual(body["added"], ["Adam Awbride"])
        self.assertEqual(body["cast"], ["Existing Name", "Adam Awbride"])
        self.assertEqual(self.conn.written, [])
        self.assertTrue(self.conn.rolled_back)
        self.assertFalse(self.conn.committed)

    def test_apply_writes_the_cast_and_commits(self):
        self._castable()
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/apply",
                               json={"video_id": "telegram:1:2:3", "actor": "admin"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["changed"])
        self.assertEqual(len(self.conn.written), 1)
        self.assertIn("Adam Awbride", self.conn.written[0][0])
        self.assertTrue(self.conn.committed)

    def test_evidence_shows_the_reference_photo_and_the_compared_face(self):
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        self.conn.reference_url = "https://stashdb.org/images/ref.jpg"
        self.conn.evidence = [_LEDGER_ROW]
        client, _ = _client(self.conn)

        response = client.get("/api/v2/proposals/prop-1/evidence")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["reference_url"], "https://stashdb.org/images/ref.jpg")
        self.assertEqual(body["reference_source"], "reference_image")
        self.assertTrue(body["frame"]["image_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(body["frame"]["timestamp_seconds"], 412.5)
        self.assertTrue(body["has_frame"])

    def test_several_reference_photos_are_offered_at_once(self):
        # One photo is rarely enough to recognise somebody, so the screen gets the
        # performer's whole set, newest first, and the first one stays the primary.
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        self.conn.reference_urls = [f"https://stashdb.org/images/ref{index}.jpg"
                                    for index in range(3)]
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["reference_urls"], self.conn.reference_urls)
        self.assertEqual(body["reference_url"], "https://stashdb.org/images/ref0.jpg")
        self.assertTrue(body["has_reference"])

    def test_the_catalogue_artwork_is_the_fallback_reference(self):
        self.conn.target = ("telegram:1:2:3", "stashdb:a", None)
        self.conn.catalog_image = "https://stashdb.org/images/catalog.jpg"
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["reference_source"], "catalog_image")
        self.assertIsNone(body["frame"])
        self.assertFalse(body["has_frame"])

    def test_a_proposal_without_a_kept_crop_shows_the_film_poster(self):
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        self.conn.poster = b"\xff\xd8poster"
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["frame"]["source"], "poster")
        self.assertTrue(body["frame"]["image_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertIsNone(body["frame"]["timestamp_seconds"])

    def test_the_kept_crop_wins_over_the_poster(self):
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        self.conn.poster = b"\xff\xd8poster"
        self.conn.evidence = [_LEDGER_ROW]
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["frame"]["source"], "match")
        self.assertEqual(body["frame"]["timestamp_seconds"], 412.5)

    def test_the_screen_reports_every_moment_the_run_certified(self):
        # One picture is shown, but the claim under review is that the film held the
        # same person at separated moments, so the screen has to say how many there
        # were and which attempt recorded them (raport-face-moments-2512).
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        self.conn.evidence = [
            _LEDGER_ROW,
            (1, 2, "telegram:1:2:3", 780.0, 88, 0.71, None, "b" * 64, "m1", None, "run-1"),
        ]
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["evidence_status"], "recorded")
        self.assertEqual(body["evidence_run"], 1)
        self.assertEqual(body["independent_moments"], 2)
        self.assertEqual([item["moment_ordinal"] for item in body["moments"]], [1, 2])
        self.assertEqual([item["has_crop"] for item in body["moments"]], [True, False])
        self.assertEqual([item["timestamp_seconds"] for item in body["moments"]], [412.5, 780.0])
        self.assertEqual(body["frame"]["source"], "match")

    def test_a_measured_zero_is_not_reported_as_missing_data(self):
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        self.conn.evidence = [(1, 0, "telegram:1:2:3", None, 0, None, None, None, "m1",
                              None, "run-1")]
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["evidence_status"], "zero")
        self.assertEqual(body["independent_moments"], 0)
        self.assertEqual(body["moments"], [])

    def test_a_job_that_recorded_nothing_is_absent_not_zero(self):
        self.conn.target = ("telegram:1:2:3", "stashdb:a", "p-job-1")
        client, _ = _client(self.conn)

        body = client.get("/api/v2/proposals/prop-1/evidence").json()

        self.assertEqual(body["evidence_status"], "absent")
        self.assertIsNone(body["independent_moments"])

    def test_evidence_of_an_unknown_proposal_is_not_found(self):
        client, _ = _client(self.conn)
        response = client.get("/api/v2/proposals/prop-missing/evidence")
        self.assertEqual(response.status_code, 404)

    def test_apply_to_an_unknown_film_is_not_found(self):
        client, _ = _client(self.conn)
        response = client.post("/api/v2/proposals/apply", json={"video_id": "telegram:missing"})
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
