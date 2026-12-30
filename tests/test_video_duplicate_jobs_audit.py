import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import sync.duplicate_jobs as duplicate_jobs
from resolver.video_duplicates import enqueue_job
from common.admin_operations import (
    execute_operation,
    preview_audit_repair,
)
from tests.test_video_duplicate_jobs import BaseVideoDuplicateJobsTestCase, sync


class TestVideoDuplicateJobsAudit(BaseVideoDuplicateJobsTestCase):
    def test_full_catalog_audit_queues_both_audits(self):
        job_id = enqueue_job(self.db_url, "catalog_full_audit", {})
        with patch("common.job_queue.enqueue_jobs_batch", return_value=["quality", "consistency"]) as batch:
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        state, raw = self.conn.execute("SELECT state,result FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()
        result = json.loads(raw)
        self.assertEqual(state, "done")
        self.assertEqual(result["audit_job_ids"], ["quality", "consistency"])
        jobs = batch.call_args.args[1]
        self.assertEqual([job[0] for job in jobs], ["metadata_quality_audit", "consistency_audit"])
        self.assertEqual(jobs[0][1]["audit_batch_id"], jobs[1][1]["audit_batch_id"])


    def test_audit_artwork_repair_uses_catalog_thumbnail_and_creates_only_missing_file(self):
        video_id = "telegram:-1001:artwork-repair"
        self._add_video(video_id)
        with self.conn:
            self.conn.execute("UPDATE videos SET thumbnail=%s WHERE id=%s",
                              ("https://images.invalid/catalog-poster.jpg", video_id))
        file_path = self.conn.execute("SELECT file_path FROM synced_files WHERE video_id=%s", (video_id,)).fetchone()[0]
        stream = sync.resolve_media_path(file_path, self.media)
        artwork = stream.with_suffix(".jpg")
        artwork.unlink()
        audit_id = "audit-artwork-repair"
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs (id,action,state,payload,result,created_at,updated_at) "
                "VALUES (%s,'consistency_audit','done','{}','{}',1,1)", (audit_id,)
            )
            finding_id = self.conn.execute(
                "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence) "
                "VALUES (%s,%s,'missing_artwork','open','Missing artwork') RETURNING id",
                (audit_id, video_id),
            ).fetchone()[0]
        plan = preview_audit_repair(self.db_url, audit_id, [int(finding_id)])
        self.assertEqual(plan["outcome"], "previewed")
        queued = execute_operation(self.db_url, plan["plan_id"])
        downloader_calls = []

        def create_only(url, path, *, on_published=None):
            downloader_calls.append((url, path))
            if path.exists():
                return path.read_bytes() == b"restored-artwork"
            path.write_bytes(b"restored-artwork")
            if on_published is not None:
                on_published()
            return True

        with patch.object(sync, "thumbnail_urls", return_value=("https://public.invalid/p.jpg", "https://images.invalid/catalog-poster.jpg")), \
             patch.object(sync, "download_image_if_missing", side_effect=create_only):
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        self.assertEqual(downloader_calls, [("https://images.invalid/catalog-poster.jpg", artwork)])
        self.assertEqual(artwork.read_bytes(), b"restored-artwork")
        self.assertEqual(self.conn.execute("SELECT status FROM admin_audit_items WHERE id=%s", (finding_id,)).fetchone()[0], "resolved")
        result = self.conn.execute("SELECT result FROM video_duplicate_jobs WHERE id=%s",
                                   (queued["jobs"][0]["job_id"],)).fetchone()[0]
        self.assertEqual(json.loads(result)["repaired_artwork_files"], 1)


    def test_consistency_audit_is_read_only_and_recovery_replaces_partial_findings(self):
        from common.job_queue import enqueue_job
        (self.media / "unregistered.jpg").write_bytes(b"orphan artwork")
        with self.conn:
            self.conn.execute(
                "INSERT INTO synced_files (file_path,video_id,category,created_at) VALUES (%s,%s,'',1)",
                ("missing-item.jpg", "orphan:catalog-reference"),
            )
        before_videos = self.conn.execute("SELECT count(*) FROM videos").fetchone()[0]
        job_id = enqueue_job(self.db_path, "consistency_audit", {})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        findings = self.conn.execute(
            "SELECT kind,video_id FROM admin_audit_items WHERE job_id=%s ORDER BY kind", (job_id,)
        ).fetchall()
        self.assertEqual({(row[0], row[1]) for row in findings}, {
            ("catalog_reference_without_video", "orphan:catalog-reference"),
            ("orphan_file", None), ("missing_metadata", self.keeper), ("missing_metadata", self.loser),
        })
        self.assertEqual(self.conn.execute("SELECT count(*) FROM videos").fetchone()[0], before_videos)
        with self.conn:
            self.conn.execute("UPDATE video_duplicate_jobs SET state='queued' WHERE id=%s", (job_id,))
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM admin_audit_items WHERE job_id=%s", (job_id,)).fetchone()[0], 4)


    def test_metadata_quality_audit_scans_all_catalog_videos_without_filesystem_work(self):
        from common.job_queue import enqueue_job
        catalog_only = "telegram:metadata-only-audit"
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id,provider,title,performers,categories,tags) "
                "VALUES (%s,'telegram','','[]','[]','[]')", (catalog_only,),
            )
        expected_total = self.conn.execute("SELECT count(*) FROM videos").fetchone()[0]
        batch_id = "c" * 32
        job_id = enqueue_job(self.db_path, "metadata_quality_audit", {"audit_batch_id": batch_id})
        processed = sync.process_video_duplicate_jobs(self.conn, self.media)
        state, raw_result = self.conn.execute(
            "SELECT state,result FROM video_duplicate_jobs WHERE id=%s", (job_id,),
        ).fetchone()
        self.assertEqual((processed, state), (1, "done"), f"metadata audit worker failed: {raw_result}")
        result = raw_result if isinstance(raw_result, dict) else json.loads(raw_result)
        findings = self.conn.execute(
            "SELECT video_id,kind FROM admin_audit_items WHERE job_id=%s", (job_id,),
        ).fetchall()
        self.assertEqual(result["audit_mode"], "metadata_quality")
        self.assertEqual(result["audit_batch_id"], batch_id)
        self.assertEqual((result["checked"], result["total"]), (expected_total, expected_total))
        self.assertTrue(any(row[0] == catalog_only and row[1] == "missing_metadata" for row in findings))
        self.assertTrue(all(row[1] == "missing_metadata" for row in findings))


    def test_file_consistency_mode_does_not_emit_catalog_missing_metadata_findings(self):
        from common.job_queue import enqueue_job
        with self.conn:
            self.conn.execute("UPDATE videos SET thumbnail='https://images.invalid/poster.jpg' WHERE id=%s",
                              (self.keeper,))
        self.media.joinpath(f"{sync.stable_media_basename(self.keeper)}.jpg").unlink()
        job_id = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        result_row = self.conn.execute("SELECT result FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()
        result = result_row[0] if isinstance(result_row[0], dict) else json.loads(result_row[0])
        kinds = {row[0] for row in self.conn.execute(
            "SELECT kind FROM admin_audit_items WHERE job_id=%s", (job_id,),
        ).fetchall()}
        self.assertEqual(result["audit_mode"], "file_consistency")
        self.assertNotIn("missing_metadata", kinds)
        self.assertIn("missing_artwork", kinds)


    def test_missing_artwork_is_not_reported_for_a_confirmed_dead_video(self):
        from common.job_queue import enqueue_job
        dead_id = "telegram:-1001:dead-stream"
        self._add_video(dead_id)
        with self.conn:
            self.conn.execute("UPDATE videos SET playable=0 WHERE id=%s", (dead_id,))
            self.conn.execute("UPDATE videos SET thumbnail='https://images.invalid/poster.jpg' WHERE id = ANY(%s)",
                              ([self.keeper, dead_id],))
        # Both entries lose their posters; only the live one is a library problem.
        for video_id in (self.keeper, dead_id):
            self.media.joinpath(f"{sync.stable_media_basename(video_id)}.jpg").unlink()

        job_id = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        findings = self.conn.execute(
            "SELECT video_id,kind FROM admin_audit_items WHERE job_id=%s AND kind='missing_artwork'",
            (job_id,),
        ).fetchall()
        self.assertEqual([(row[0], row[1]) for row in findings], [(self.keeper, "missing_artwork")])

    def test_consistency_audit_finds_nested_orphan_artwork_without_following_symlinks(self):
        from common.job_queue import enqueue_job
        nested = self.media / "nested-managed-folder"
        nested.mkdir()
        (nested / "unregistered.jpg").write_bytes(b"artwork")
        outside = self.root / "outside-library"
        outside.mkdir()
        (outside / "must-not-be-scanned.jpg").write_bytes(b"artwork")
        try:
            (self.media / "linked-outside").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Filesystem does not support symlinks: {exc}")

        job_id = enqueue_job(self.db_path, "consistency_audit", {})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        rows = self.conn.execute(
            "SELECT evidence,details FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file' ORDER BY id",
            (job_id,),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Unregistered artwork files share this basename family.")
        details = rows[0][1] if isinstance(rows[0][1], dict) else json.loads(rows[0][1])
        self.assertEqual({item["path"] for item in details["files"]}, {
            "nested-managed-folder/unregistered.jpg",
        })
        self.assertNotIn(str(self.media), json.dumps(details))
        self.assertNotIn("must-not-be-scanned", json.dumps(details))
        result = json.loads(self.conn.execute(
            "SELECT result FROM video_duplicate_jobs WHERE id=%s", (job_id,)
        ).fetchone()[0])
        self.assertEqual(result["library_inventory_status"], "complete")
        self.assertGreater(result["library_inventory_entries"], 0)
        self.assertGreaterEqual(result["library_inventory_directories"], 1)


    def test_consistency_audit_ignores_performer_artwork_registered_under_performers(self):
        """Portraits registered in performer_photos are not catalog artwork orphans."""
        from common.job_queue import enqueue_job
        performers = self.media / "performers"
        performers.mkdir()
        (performers / "known-portrait-ab12cd34ef.jpg").write_bytes(b"artwork")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES (%s, %s, now())",
                ("Known Performer", "performers/known-portrait-ab12cd34ef.jpg"),
            )

        job_id = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        orphans = self.conn.execute(
            "SELECT details FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (job_id,),
        ).fetchall()

        self.assertEqual(orphans, [])

    def test_consistency_audit_still_flags_unregistered_artwork_under_performers(self):
        from common.job_queue import enqueue_job
        performers = self.media / "performers"
        performers.mkdir()
        (performers / "stray-portrait-ffeeddccbb.jpg").write_bytes(b"artwork")

        job_id = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        rows = self.conn.execute(
            "SELECT details FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (job_id,),
        ).fetchall()

        self.assertEqual(len(rows), 1)
        details = rows[0][0] if isinstance(rows[0][0], dict) else json.loads(rows[0][0])
        self.assertEqual([item["path"] for item in details["files"]], [
            "performers/stray-portrait-ffeeddccbb.jpg",
        ])

    def test_consistency_audit_skips_dotfile_artwork_temporaries(self):
        from common.job_queue import enqueue_job
        (self.media / ".artwork-gen-abcd1234.jpg").write_bytes(b"")

        job_id = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        orphans = self.conn.execute(
            "SELECT id FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (job_id,),
        ).fetchall()

        self.assertEqual(orphans, [])

    def test_complete_audit_resolves_orphan_findings_for_files_that_disappeared(self):
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        (stray / "temporary.jpg").write_bytes(b"artwork")
        first_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (first_job,),
        ).fetchone()[0], 1)

        (stray / "temporary.jpg").unlink()
        second_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (second_job,),
        ).fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (first_job,),
        ).fetchone()[0], "resolved")

    def test_a_family_that_survives_the_next_audit_is_not_recorded_twice(self):
        """A persisting orphan is one open finding, not one row per pass."""
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        (stray / "leftover.jpg").write_bytes(b"artwork")

        first_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        second_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        open_rows = self.conn.execute(
            "SELECT job_id,status FROM admin_audit_items WHERE kind='orphan_file' AND status='open'"
        ).fetchall()
        self.assertEqual([(row[0], row[1]) for row in open_rows], [(second_job, "open")])
        for job_id in (first_job, second_job):
            result = json.loads(self.conn.execute(
                "SELECT result FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()[0])
            self.assertEqual(result["findings"], 1, "the pass must still report what it saw")

    def test_a_recurring_orphan_finding_carries_the_newest_evidence(self):
        """Re-stamping keeps the row current instead of opening a second one beside it."""
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        leftover = stray / "leftover.jpg"
        leftover.write_bytes(b"artwork")
        first_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        first = self.conn.execute(
            "SELECT id,checked_at FROM admin_audit_items WHERE job_id=%s AND kind='orphan_file'",
            (first_job,),
        ).fetchone()

        leftover.write_bytes(b"a longer poster than before")
        second_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        rows = self.conn.execute(
            "SELECT id,job_id,checked_at,details FROM admin_audit_items "
            "WHERE kind='orphan_file' AND status='open'").fetchall()
        self.assertEqual([row[0] for row in rows], [first[0]], "the finding was re-stamped, not replaced")
        self.assertEqual(rows[0][1], second_job)
        self.assertGreaterEqual(rows[0][2], first[1])
        details = rows[0][3] if isinstance(rows[0][3], dict) else json.loads(rows[0][3])
        self.assertEqual([item["path"] for item in details["files"]], ["nested-managed-folder/leftover.jpg"])
        self.assertEqual(details["files"][0]["size"], len(b"a longer poster than before"))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM admin_audit_items WHERE kind='orphan_file' AND status='resolved'"
        ).fetchone()[0], 0, "nothing was closed without the library changing")

    def test_the_orphan_backlog_does_not_grow_with_the_number_of_passes(self):
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        for name in ("first.jpg", "second.jpg"):
            (stray / name).write_bytes(b"artwork")
        for _ in range(4):
            enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM admin_audit_items WHERE kind='orphan_file' AND status='open'"
        ).fetchone()[0], 2)

    def test_a_pass_records_the_family_that_stayed_and_closes_only_the_one_that_left(self):
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        (stray / "staying.jpg").write_bytes(b"artwork")
        leaving = stray / "leaving.jpg"
        leaving.write_bytes(b"artwork")
        first_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        leaving.unlink()
        second_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        rows = self.conn.execute(
            "SELECT details->'files'->0->>'path',job_id,status FROM admin_audit_items "
            "WHERE kind='orphan_file' ORDER BY status, details->'files'->0->>'path'").fetchall()
        self.assertEqual([(row[0], row[2]) for row in rows],
                         [("nested-managed-folder/staying.jpg", "open"),
                          ("nested-managed-folder/leaving.jpg", "resolved")])
        self.assertEqual([row[1] for row in rows if row[2] == "open"], [second_job])
        self.assertEqual([row[1] for row in rows if row[2] == "resolved"], [first_job])

    def test_the_orphan_pass_looks_up_open_families_once_for_the_whole_pass(self):
        from sync import duplicate_job_library_audit as audit
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        for index in range(12):
            (stray / f"leftover-{index}.jpg").write_bytes(b"artwork")

        lookups = []
        original = audit._open_orphan_findings

        def counted(conn):
            lookups.append(1)
            return original(conn)

        enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        with patch.object(audit, "_open_orphan_findings", counted):
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        self.assertEqual(len(lookups), 1, "one read per pass, not one per family")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM admin_audit_items WHERE kind='orphan_file' AND status='open'"
        ).fetchone()[0], 12)

    def test_a_row_owned_by_an_audit_that_is_still_alive_is_left_alone(self):
        """Re-stamping is only for passes that cannot write their own row again.

        An operator quarantine plan names its finding by ``(job_id, id)``, so taking a row
        over while its own audit still runs voids a plan that is about to execute - the same
        rows ``common.audit_finding_retention`` refuses to prune. A finished pass has no
        such owner left, so its row is still re-stamped rather than duplicated.
        """
        from sync import duplicate_job_library_audit as audit
        from common.job_queue import enqueue_job
        live = {"files": [{"path": "nested-managed-folder/live.jpg", "size": 7}]}
        finished = {"files": [{"path": "nested-managed-folder/finished.jpg", "size": 7}]}
        with self.conn:
            for job_id, state, lease in (("audit-live-owner", "processing", "live-lease"),
                                         ("audit-finished-owner", "done", None)):
                self.conn.execute(
                    "INSERT INTO video_duplicate_jobs (id,action,state,payload,created_at,"
                    "updated_at,lease_token) VALUES (%s,'consistency_audit',%s,'{}',now(),now(),%s)",
                    (job_id, state, lease))
            for job_id, family in (("audit-live-owner", live), ("audit-finished-owner", finished)):
                self.conn.execute(
                    "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence,details,checked_at)"
                    " VALUES (%s,NULL,'orphan_file','open',%s,%s::jsonb,now())",
                    (job_id, "Filed by the audit that wrote it.", json.dumps(family)))
        mapped = audit._open_orphan_findings(self.conn)
        self.assertEqual(sorted(mapped), ["nested-managed-folder/finished.jpg"],
                         "a row of a live audit is not offered to this pass")

        pass_job = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        ctx = audit._AuditContext(self.conn, pass_job, "file_consistency",
                                  self.media, None, [], None)
        audit._store_orphan_findings(ctx, [live, finished])

        rows = self.conn.execute(
            "SELECT details->'files'->0->>'path',job_id,status,evidence FROM admin_audit_items "
            "WHERE kind='orphan_file' "
            "ORDER BY details->'files'->0->>'path',id").fetchall()
        self.assertEqual([(row[0], row[1]) for row in rows],
                         [("nested-managed-folder/finished.jpg", pass_job),
                          ("nested-managed-folder/live.jpg", "audit-live-owner"),
                          ("nested-managed-folder/live.jpg", pass_job)],
                         "the live row keeps its owner, the finished one is re-stamped")
        self.assertEqual([row[2] for row in rows], ["open", "open", "open"])
        self.assertEqual([row[3] for row in rows if row[1] == "audit-live-owner"],
                         ["Filed by the audit that wrote it."],
                         "the live audit's evidence was not overwritten")
        self.assertEqual(ctx.findings, 2, "both families are still reported by this pass")

    def test_a_family_an_operator_decides_mid_pass_is_still_recorded(self):
        """The write must notice the row it mapped is gone instead of reporting a finding it kept.

        The map is read once per pass, so a decision committed inside the snapshot window
        leaves the UPDATE touching no row. Silently accepting that would make the pass
        report a finding the queue cannot show, and it would overwrite nothing.
        """
        from sync import duplicate_job_library_audit as audit
        from common.job_queue import enqueue_job
        stray = self.media / "nested-managed-folder"
        stray.mkdir()
        (stray / "leftover.jpg").write_bytes(b"artwork")
        first = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        decided = self.conn.execute(
            "SELECT id FROM admin_audit_items WHERE kind='orphan_file' AND job_id=%s",
            (first,)).fetchone()[0]

        original = audit._open_orphan_findings

        def decided_after_the_read(conn):
            mapped = original(conn)
            with conn:
                conn.execute("UPDATE admin_audit_items SET status='resolved',evidence=%s WHERE id=%s",
                             ("Operator quarantined this family.", decided))
            return mapped

        second = enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        with patch.object(audit, "_open_orphan_findings", decided_after_the_read):
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        rows = self.conn.execute(
            "SELECT id,job_id,status FROM admin_audit_items WHERE kind='orphan_file' ORDER BY id"
        ).fetchall()
        self.assertEqual([row[2] for row in rows], ["resolved", "open"])
        self.assertEqual(rows[0][0], decided, "the decided row is the one that was closed")
        self.assertEqual(rows[1][1], second, "this pass recorded the family it still sees")
        self.assertEqual(self.conn.execute(
            "SELECT evidence FROM admin_audit_items WHERE id=%s", (decided,)).fetchone()[0],
            "Operator quarantined this family.", "the decision is not overwritten")
        result = json.loads(self.conn.execute(
            "SELECT result FROM video_duplicate_jobs WHERE id=%s", (second,)).fetchone()[0])
        self.assertEqual(result["findings"], 1, "the report and the queue agree")

    def test_orphan_quarantine_preview_refuses_registered_performer_artwork(self):
        from common.admin_operation_orphan_previews import _safe_orphan_files
        performers = self.media / "performers"
        performers.mkdir()
        portrait = performers / "portrait-ab12cd34ef.jpg"
        portrait.write_bytes(b"artwork")
        info = portrait.stat()
        item = {
            "path": "performers/portrait-ab12cd34ef.jpg", "suffix": ".jpg",
            "size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "dev": info.st_dev, "ino": info.st_ino,
        }

        self.assertEqual(
            len(_safe_orphan_files([item], self.media)), 1,
            "an unregistered portrait stays quarantinable",
        )
        self.assertIsNone(
            _safe_orphan_files([item], self.media, {"performers/portrait-ab12cd34ef.jpg"}),
            "a portrait registered in performer_photos must be refused",
        )

    def test_complete_audit_resolves_catalog_references_that_went_away(self):
        """A library row cleaned up by migration 0077 must not stay open forever."""
        from common.job_queue import enqueue_job
        stale_audit = "audit-stale-reference"
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs (id,action,state,payload,result,created_at,updated_at) "
                "VALUES (%s,'consistency_audit','done','{}','{}',now(),now())", (stale_audit,)
            )
            self.conn.execute(
                "INSERT INTO admin_audit_items (job_id,video_id,kind,status,evidence) "
                "VALUES (%s,'gone-video','catalog_reference_without_video','open','test')",
                (stale_audit,),
            )

        enqueue_job(self.db_path, "consistency_audit", {"mode": "file_consistency"})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)

        self.assertEqual(self.conn.execute(
            "SELECT status FROM admin_audit_items WHERE job_id=%s AND kind='catalog_reference_without_video'",
            (stale_audit,),
        ).fetchone()[0], "resolved")

    def test_partial_walk_still_reports_the_directory_tree_it_reached(self):
        """A tight budget must not stop at the root and hide nested folders."""
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir)
            deep = media / "zz-performers"
            deep.mkdir()
            (deep / "portrait.jpg").write_bytes(b"artwork")
            for index in range(6):
                (media / f"root-{index}.jpg").write_bytes(b"x")

            with patch.object(duplicate_jobs, "_AUDIT_INVENTORY_MAX_ENTRIES", 3):
                orphans, scanned, complete, directories = duplicate_jobs._audit_library_inventory(
                    media, set(),
                )

        self.assertFalse(complete)
        self.assertEqual(scanned, 3)
        self.assertGreaterEqual(directories, 2, "the walk must still reach nested directories")
        paths = [item["path"] for family in orphans for item in family["files"]]
        self.assertNotIn("zz-performers/portrait.jpg", paths)

    def test_consistency_audit_marks_bounded_filesystem_inventory_partial(self):
        from common.job_queue import enqueue_job
        job_id = enqueue_job(self.db_path, "consistency_audit", {})
        with patch.object(duplicate_jobs, "_AUDIT_INVENTORY_MAX_ENTRIES", 1):
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        result = json.loads(self.conn.execute(
            "SELECT result FROM video_duplicate_jobs WHERE id=%s", (job_id,)
        ).fetchone()[0])
        self.assertEqual(result["library_inventory_status"], "partial")
        self.assertLessEqual(result["library_inventory_entries"], 1)


    def test_consistency_audit_completes_inventory_within_configured_bound(self):
        for name in ("one.jpg", "two.jpg", "three.jpg"):
            (self.media / name).write_bytes(b"fixture")
        with patch.object(duplicate_jobs, "_AUDIT_INVENTORY_MAX_ENTRIES", 10):
            _orphans, scanned, complete, _directories = duplicate_jobs._audit_library_inventory(
                self.media, set(),
            )
        self.assertTrue(complete)
        self.assertLessEqual(scanned, 10)


    def test_live_inventory_bound_covers_current_library_headroom(self):
        """The walk must finish on the real library, or every audit stays partial."""

        self.assertGreaterEqual(duplicate_jobs._AUDIT_INVENTORY_MAX_ENTRIES, 250000)

    def test_the_inventory_bound_can_be_raised_from_the_environment(self):
        with patch.dict(os.environ, {"AUDIT_INVENTORY_MAX_ENTRIES": "400000"}):
            self.assertEqual(duplicate_jobs._audit_entry_limit(), 400000)
        with patch.dict(os.environ, {"AUDIT_INVENTORY_MAX_ENTRIES": "nonsense"}):
            self.assertEqual(duplicate_jobs._audit_entry_limit(), 250000)
        with patch.dict(os.environ, {"AUDIT_INVENTORY_MAX_ENTRIES": "0"}):
            self.assertEqual(duplicate_jobs._audit_entry_limit(), 250000)


    def test_consistency_audit_reports_missing_local_artwork_when_source_thumbnail_exists(self):
        from common.job_queue import enqueue_job
        row = self.conn.execute("SELECT file_path FROM synced_files WHERE video_id=%s", (self.keeper,)).fetchone()
        stream = self.media / Path(row[0]).name
        artwork = stream.with_suffix(".jpg")
        artwork.unlink()
        with self.conn:
            self.conn.execute("UPDATE videos SET thumbnail=%s WHERE id=%s",
                              ("https://images.invalid/poster.jpg", self.keeper))
        job_id = enqueue_job(self.db_path, "consistency_audit", {})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        findings = self.conn.execute(
            "SELECT video_id,kind FROM admin_audit_items WHERE job_id=%s", (job_id,)
        ).fetchall()
        self.assertIn((self.keeper, "missing_artwork"), findings)



    def _audit_job(self, job_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs (id,action,state,payload,result,created_at,updated_at) "
                "VALUES (%s,'metadata_quality_audit','done','{}','{}',1,1)", (job_id,)
            )

    def test_a_repeated_audit_refreshes_one_open_finding_per_video(self):
        from sync.duplicate_job_library_audit import _record_missing_metadata

        self._audit_job("audit-one")
        self._audit_job("audit-two")
        _record_missing_metadata(self.conn, "audit-one", self.keeper, ["plot"])
        _record_missing_metadata(self.conn, "audit-two", self.keeper, ["plot", "studio"])

        rows = self.conn.execute(
            "SELECT job_id,details FROM admin_audit_items "
            "WHERE video_id=%s AND kind='missing_metadata' AND status='open'",
            (self.keeper,),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "audit-two")
        self.assertEqual(sorted(json.loads(rows[0][1])["fields"]), ["plot", "studio"])

    def test_a_resolved_finding_does_not_block_a_new_open_one(self):
        from sync.duplicate_job_library_audit import _record_missing_metadata

        self._audit_job("audit-one")
        self._audit_job("audit-two")
        _record_missing_metadata(self.conn, "audit-one", self.loser, ["plot"])
        with self.conn:
            self.conn.execute(
                "UPDATE admin_audit_items SET status='resolved' "
                "WHERE video_id=%s AND kind='missing_metadata'", (self.loser,))
        _record_missing_metadata(self.conn, "audit-two", self.loser, ["plot"])

        open_rows = self.conn.execute(
            "SELECT count(*) FROM admin_audit_items "
            "WHERE video_id=%s AND kind='missing_metadata' AND status='open'", (self.loser,)
        ).fetchone()[0]
        self.assertEqual(open_rows, 1)

if __name__ == "__main__":
    unittest.main()
