"""Database tests for the copy from the legacy queues into the shared one."""

from __future__ import annotations

import json
import unittest

from common.proposal_backfill import backfill, backfill_all
from common.proposals import list_proposals, upsert_proposal
from pg_helper import PgTestCase

VIDEO = "telegram:-100:2:9201"


class BackfillTest(PgTestCase):
    def _video(self, video_id: str = VIDEO) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename)"
            " VALUES (%s, 'telegram', 'A Film', 'a-film.mp4')"
            " ON CONFLICT (id) DO NOTHING", (video_id,))

    def _cast(self, *, proposal_id: str = "prop-1", status: str = "approved",
              decided: bool = True, video_id: str = VIDEO) -> None:
        self._video(video_id)
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id,"
            " performer_name, source, status, confidence, evidence, created_at, decided_at,"
            " decided_by, applied_at, applied_by, decision_job_id)"
            " VALUES (%s, %s, 'stashdb:a', 'Adam Awbride', 'phash', %s, 0.71, %s::jsonb,"
            " '2026-12-01 10:00+00', %s, %s, NULL, NULL, 'p-job')",
            (proposal_id, video_id, status, json.dumps({"score": 0.71}),
             "2026-12-02 10:00+00" if decided else None, "Konrad" if decided else None))

    def _name(self, *, row_id: int = 1, status: str = "pending", normalised: str = "woodyfox",
              video_id: str = VIDEO) -> None:
        self._video(video_id)
        self.conn.execute(
            "INSERT INTO telegram_performer_proposals (id, video_id, candidate, normalized,"
            " matched_text, source_field, reason, status, performer_id, created_at)"
            " VALUES (%s, %s, 'Woody Fox', %s, 'Woody Fox', 'title',"
            " 'uncatalogued_credit', %s, NULL, '2026-12-03 10:00+00')",
            (row_id, video_id, normalised, status))

    def _metadata(self, *, row_id: int = 1, status: str = "accepted") -> None:
        self._video()
        self.conn.execute(
            "INSERT INTO metadata_review_proposals (id, video_id, candidate_fingerprint,"
            " changes, source, external_id, confidence, expected_revision, status, created_at,"
            " reviewed_at)"
            " VALUES (%s, %s, 'e721', %s::jsonb, 'stashdb:oshash', 'ext-1', 1.0, 3, %s,"
            " '2026-12-04 10:00+00', '2026-12-05 10:00+00')",
            (row_id, VIDEO, json.dumps({"title": "Street Market Score"}), status))

    def test_a_cast_claim_keeps_its_decision_status_and_time(self):
        self._cast()
        self.conn.commit()

        counts = backfill(self.conn, "cast")
        self.assertEqual(counts["inserted"], 1)

        row = list_proposals(self.conn, kind="cast", status="approved")[0]
        self.assertEqual(row["performer_id"], "stashdb:a")
        self.assertEqual(row["payload"]["performer_name"], "Adam Awbride")
        self.assertEqual(row["payload"]["decision_job_id"], "p-job")
        self.assertEqual(row["evidence"], {"score": 0.71})
        self.assertEqual(row["decided_by"], "Konrad")
        self.assertIsNotNone(row["decided_at"])
        actions = [r[0] for r in self.conn.execute(
            "SELECT action FROM video_proposal_events WHERE proposal_id = %s ORDER BY event_id",
            (row["proposal_id"],)).fetchall()]
        self.assertEqual(actions, ["created", "approved"])

    def test_a_second_run_imports_nothing_again(self):
        self._cast()
        self._name()
        self._metadata()
        self.conn.commit()

        first = backfill_all(self.conn)
        self.assertEqual([run["inserted"] for run in first], [1, 1, 1])
        second = backfill_all(self.conn)
        self.assertEqual([run["inserted"] for run in second], [0, 0, 0])
        self.assertEqual([run["kept"] for run in second], [1, 1, 1])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM video_proposals").fetchone()[0], 3)

    def test_accepted_metadata_becomes_approved(self):
        self._metadata(status="accepted")
        self.conn.commit()

        backfill(self.conn, "metadata")
        row = list_proposals(self.conn, kind="metadata")[0]
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["decided_by"], "legacy")
        self.assertEqual(row["payload"]["changes"], {"title": "Street Market Score"})
        self.assertEqual(row["source"], "stashdb")

    def test_a_claim_whose_film_is_gone_is_skipped(self):
        # video_cast_proposals has no foreign key, so a deleted film leaves claims behind.
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id,"
            " performer_name, source, status, confidence, evidence, created_at, decided_at,"
            " decided_by)"
            " VALUES ('prop-ghost', 'telegram:-100:9:0000', 'stashdb:a', 'Ghost', 'phash',"
            " 'approved', 0.5, '{}'::jsonb, '2026-12-01 10:00+00', '2026-12-02 10:00+00',"
            " 'Konrad')")
        self.conn.commit()

        counts = backfill(self.conn, "cast")
        self.assertEqual(counts["skipped_video"], 1)
        self.assertEqual(counts["inserted"], 0)

    def test_a_thesis_a_live_source_already_filed_is_not_imported_twice(self):
        self._name()
        upsert_proposal(self.conn, kind="performer_name", source="title", video_id=VIDEO,
                        payload={"candidate": "Woody Fox", "normalized": "woodyfox"},
                        claim={"normalized": "woodyfox"}, actor="pipeline")
        self.conn.commit()

        counts = backfill(self.conn, "performer_name")
        self.assertEqual(counts["read"], 1)
        self.assertEqual(counts["merged"], 1)
        self.assertEqual(counts["inserted"], 0)
        self.assertEqual(len(list_proposals(self.conn, kind="performer_name")), 1)

    def test_a_live_claim_for_the_same_thesis_is_refreshed_not_duplicated(self):
        self._cast(status="pending", decided=False)
        self.conn.commit()
        backfill(self.conn, "cast")
        imported = list_proposals(self.conn, kind="cast", status="pending")[0]

        upsert_proposal(self.conn, kind="cast", source="phash", video_id=VIDEO,
                        performer_id="stashdb:a", payload={"performer_name": "Adam Awbride"},
                        evidence={"score": 0.9}, confidence=0.9,
                        claim={"performer_id": "stashdb:a"}, exclusive=True,
                        actor="phash-shadow")
        self.conn.commit()

        pending = list_proposals(self.conn, kind="cast", status="pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["proposal_id"], imported["proposal_id"])
        self.assertAlmostEqual(pending[0]["confidence"], 0.9, places=3)


if __name__ == "__main__":
    unittest.main()
