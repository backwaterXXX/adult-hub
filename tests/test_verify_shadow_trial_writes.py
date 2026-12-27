#!/usr/bin/env python3
"""Database-backed regression for ``read_writes`` (raport-pilot822-2612 §6.1).

The stub fixtures in ``test_verify_shadow_trial.py`` never bind a time parameter, and the
empty-job short-circuit used to return before touching SQL, so the pilot's first non-empty
trial was the only thing that ever executed ``created_at >= %s`` through ``common.db`` -
where it died as ``to_timestamp(timestamp with time zone)`` (SQLSTATE 42883). These tests
replay exactly that read against the real schema, on both sides of the boundary.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pg_helper import PgTestCase  # setUpClass skips without TEST_DATABASE_URL
from tools import verify_shadow_trial as trial

SINCE = datetime(2026, 12, 26, 21, 1, 9, tzinfo=timezone.utc)
FILM = "telegram:-1001112223334:9001:7"
JOB = "pilot822r1-job-1"
RUN = "pilot822r1"
TOKEN = "67a1f0d0" + "0" * 16


class ReadWritesRealSchemaTests(PgTestCase):
    """One closed trial row, then the window reads that used to raise UndefinedFunction."""

    def seed_trial(self):
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, duration) VALUES (%s, 600)", (FILM,))
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, state, attempts,"
                " trigger_mode, source_kind, run_id, frames_dir, created_at)"
                " VALUES (%s,%s,'done',0,'schedule','telegram',%s,'/frames/j1',%s)",
                (JOB, FILM, RUN, SINCE.timestamp() + 4))
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, video_id, analysis_job_id,"
                " model_version, threshold, required_margin, level, reason, support, frames_in,"
                " frames_without_face, frames_multiple_faces, frames_small_face,"
                " frames_invalid, faces_usable, run_token, created_at)"
                " VALUES (%s,%s,%s,'v3',0.55,0.12,'auto','unambiguous',3,25,20,0,2,0,3,%s,%s)",
                (JOB, FILM, JOB, TOKEN, SINCE.timestamp() + 91))

    def seed_proposal(self, *, when, linked, name):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_name,"
                " source, status, decision_job_id, created_at)"
                " VALUES (%s,%s,%s,'phash','pending',%s,%s)",
                (f"prop-{name}", FILM, name, JOB if linked else None, when.timestamp()))
            self.conn.execute(
                "INSERT INTO video_cast_proposal_events (proposal_id, action, to_status,"
                " actor, created_at) VALUES (%s,'created','pending','system',%s)",
                (f"prop-{name}", when.timestamp()))

    def seed_automation(self, *, at, changed):
        with self.conn:
            self.conn.execute(
                "INSERT INTO automation_decisions (kind, rule_id, decision, outcome, reason,"
                " actor, changed, cast_first, cast_widened, at)"
                " VALUES ('tag','t2','auto_apply','applied','r','system',%s,false,false,%s)",
                (changed, at))

    def test_non_empty_trial_window_is_readable(self):
        self.seed_trial()
        self.seed_proposal(when=SINCE + timedelta(seconds=80), linked=True, name="X")
        self.seed_automation(at=SINCE + timedelta(seconds=60), changed=True)
        writes = trial.read_writes(self.conn, [JOB], SINCE)
        self.assertEqual(writes["proposals_total"], 1)
        self.assertEqual(writes["proposals_from_trial"], 1)
        self.assertEqual(writes["proposal_events"].get("created->pending"), 1)
        self.assertEqual(writes["automation_rows"], 1)
        self.assertEqual(writes["automation_changed"], 1)

    def test_window_boundary_is_inclusive_and_epoch_safe(self):
        self.seed_trial()
        self.seed_proposal(when=SINCE - timedelta(seconds=1), linked=False, name="X")
        self.seed_proposal(when=SINCE, linked=False, name="Y")
        self.seed_automation(at=SINCE - timedelta(seconds=2), changed=False)
        self.seed_automation(at=SINCE, changed=True)
        writes = trial.read_writes(self.conn, [JOB], SINCE)
        self.assertEqual(writes["proposals_total"], 1)  # >= includes the boundary instant
        self.assertEqual(writes["proposals_from_trial"], 0)
        self.assertEqual(writes["automation_rows"], 1)
        self.assertEqual(writes["automation_changed"], 1)

    def test_aware_and_naive_since_mean_the_same_instant(self):
        # normalise_since resolves a naive stamp in the machine's zone; read_writes must
        # honour that instant, not re-anchor the epoch (UTC trap of the pilot window).
        self.seed_trial()
        self.seed_proposal(when=SINCE - timedelta(minutes=31), linked=False, name="X")
        self.assertEqual(trial.read_writes(self.conn, [JOB], SINCE)["proposals_total"], 0)
        self.assertEqual(
            trial.read_writes(self.conn, [JOB], SINCE - timedelta(minutes=32))["proposals_total"],
            1)

    def test_a_naive_since_is_read_in_the_zone_named_not_as_utc(self):
        """raport-step5-rc823-2712 P2-4: the naive half of the claim, with the zone pinned.

        The rows go in as absolute instants, so a boundary that meant the same moment has
        to answer the same way - in the machine's zone and in a zone twelve hours away.
        Re-anchoring a naive stamp at UTC instead of at the zone would move this boundary
        by hours and silently move the window with it.
        """
        self.seed_trial()
        self.seed_proposal(when=SINCE - timedelta(minutes=31), linked=False, name="X")
        self.seed_proposal(when=SINCE + timedelta(minutes=5), linked=False, name="Y")
        for zone in ("UTC", "Pacific/Kiritimati", "Pacific/Midway"):
            with patch.dict(os.environ, {"TZ": zone}):
                time.tzset()
                try:
                    # The same instant the aware SINCE names, spoken as local wall clock.
                    naive = datetime.fromtimestamp(SINCE.timestamp())
                    self.assertFalse(naive.tzinfo, f"{zone}: the case is about a naive stamp")
                    self.assertEqual(
                        trial.read_writes(self.conn, [JOB], SINCE)["proposals_total"],
                        trial.read_writes(self.conn, [JOB], naive)["proposals_total"],
                        f"{zone}: naive boundary disagreed with the aware one")
                    self.assertEqual(
                        trial.read_writes(self.conn, [JOB], naive - timedelta(minutes=32))
                        ["proposals_total"], 2, f"{zone}: the earlier row fell out of the window")
                finally:
                    time.tzset()

    def test_an_empty_job_list_still_audits_the_window(self):
        """raport-step5-rc823-2712 P3-1: no named jobs is not the same as no writes.

        The short-circuit used to hand back zeros without reading anything, so a post whose
        runs had aged out reported an untouched window. The window is read; only the
        per-trial attribution is unavailable, and it comes back as not-checked.
        """
        self.seed_trial()
        self.seed_proposal(when=SINCE + timedelta(seconds=1), linked=False, name="X")
        self.seed_automation(at=SINCE + timedelta(seconds=2), changed=True)
        writes = trial.read_writes(self.conn, [], SINCE)
        self.assertFalse(writes["job_scoped"])
        self.assertIsNone(writes["proposals_from_trial"])
        self.assertEqual(writes["proposals_total"], 1)
        self.assertEqual(writes["proposal_events"].get("created->pending"), 1)
        self.assertEqual((writes["automation_rows"], writes["automation_changed"]), (1, 1))
        self.assertEqual(trial.read_writes(self.conn, [JOB], SINCE)["proposals_from_trial"], 0)


if __name__ == "__main__":
    unittest.main()
