"""The maintenance slice: what it picks up, and when it rebuilds the audit."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np

from common.performer_lookalikes import build_groups
from pg_helper import PgTestCase
from resolver import biometric_maintenance as maintenance
from sync.performer_galleries_schedule import (
    audit_staleness,
    pending_gallery_ids,
    refresh_exclusions,
)


class ScheduleSettingsTest(unittest.TestCase):
    def _env(self, **values):
        return patch.dict("os.environ", values, clear=False)

    def test_the_loop_is_off_unless_both_flags_are_set(self):
        with self._env(BIOMETRIC_MAINTENANCE_ENABLED="true"):
            with patch.dict("os.environ", {"ADULT_HUB_BIOMETRIC_ENABLED": "false"}):
                self.assertFalse(maintenance.maintenance_enabled())

    def test_the_loop_runs_when_both_flags_are_set(self):
        with self._env(BIOMETRIC_MAINTENANCE_ENABLED="true",
                       ADULT_HUB_BIOMETRIC_ENABLED="true"):
            self.assertTrue(maintenance.maintenance_enabled())

    def test_an_interval_is_clamped_to_a_sane_window(self):
        with self._env(BIOMETRIC_MAINTENANCE_INTERVAL_SECONDS="5"):
            self.assertEqual(maintenance.maintenance_interval_seconds(), 60.0)
        with self._env(BIOMETRIC_MAINTENANCE_INTERVAL_SECONDS="nonsense"):
            self.assertEqual(maintenance.maintenance_interval_seconds(), 900.0)

    def test_a_batch_is_bounded(self):
        with self._env(BIOMETRIC_MAINTENANCE_BATCH="500"):
            self.assertEqual(maintenance.maintenance_batch(), 50)
        with self._env(BIOMETRIC_MAINTENANCE_BATCH="0"):
            self.assertEqual(maintenance.maintenance_batch(), 1)


class StalenessTest(PgTestCase):
    def _catalog(self, performer_id: str, name: str) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s, 'stashdb', %s, %s, TRUE)",
            (performer_id, performer_id.split(":", 1)[-1], name))

    def _gallery(self, performer_id: str, *, ready: bool = True) -> None:
        self._catalog(performer_id, performer_id)
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status,"
            " centroid, embedding_dimensions, reference_image_count, unique_image_count,"
            " single_face_count, accepted_reference_count, excluded_reference_count,"
            " consensus_threshold, minimum_support, minimum_coverage, source_counts,"
            " reference_set_updated_at, built_at)"
            " VALUES (%s, 'model-a', %s, %s, %s, 3, 3, 3, 3, 0, 0.5, 0, 0.8, '{}'::jsonb,"
            " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (performer_id, "ready" if ready else "no_vector",
             b"\x00" * 16 if ready else None, 4 if ready else None))

    def _audit(self, computed_seconds_ago: int) -> None:
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count,"
            " group_count, member_count, centroid_threshold, individual_threshold)"
            " VALUES ('latest', now() - make_interval(secs => %s), 1, 0, 0, 0.6, 0.45)",
            (computed_seconds_ago,))

    def test_a_gallery_built_after_the_audit_makes_it_stale(self):
        with self.conn:
            self._audit(3600)
            self._gallery("stashdb:a")
            self._gallery("stashdb:b")

        report = audit_staleness(self.conn)
        self.assertTrue(report["stale"])
        self.assertEqual(report["built_after"], 2)

    def test_an_audit_covering_every_gallery_is_not_stale(self):
        with self.conn:
            self._gallery("stashdb:a")
            self._gallery("stashdb:b")
            self._audit(0)
            self.conn.execute(
                "UPDATE performer_reference_galleries SET built_at = now() - INTERVAL '1 hour',"
                " reference_set_updated_at = now() - INTERVAL '1 hour'")

        report = audit_staleness(self.conn)
        self.assertFalse(report["stale"])

    def test_no_audit_at_all_is_reported_as_not_stale(self):
        with self.conn:
            self._gallery("stashdb:a")

        report = audit_staleness(self.conn)
        self.assertIsNone(report["audited_at"])
        self.assertFalse(report["stale"])

    def test_refreshing_stores_the_groups_the_galleries_imply(self):
        with self.conn:
            self._gallery("stashdb:a")
            self._gallery("stashdb:b")
            for performer_id, vector in (("stashdb:a", (1.0, 0.0, 0.0, 0.0)),
                                         ("stashdb:b", (0.99, 0.01, 0.0, 0.0))):
                self.conn.execute(
                    "UPDATE performer_reference_galleries SET centroid = %s"
                    " WHERE performer_id = %s",
                    (np.asarray(vector, dtype="<f4").tobytes(), performer_id))

        report = refresh_exclusions(self.conn)

        self.assertEqual(report["galleries"], 2)
        self.assertEqual(report["stored_members"], 2)


class PendingSelectionTest(PgTestCase):
    def _image(self, performer_id: str, key: str) -> None:
        self.conn.execute(
            "INSERT INTO performer_reference_images (performer_id, source, source_person_id,"
            " source_image_key, source_url, active)"
            " VALUES (%s, 'stashdb', %s, %s, %s, TRUE)",
            (performer_id, performer_id.split(":", 1)[-1], key,
             f"https://stashdb.org/{key}.jpg"))

    def _catalog(self, performer_id: str, name: str) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s, 'stashdb', %s, %s, TRUE)",
            (performer_id, performer_id.split(":", 1)[-1], name))

    def _appearance(self, name: str, videos: int) -> None:
        for index in range(videos):
            video_id = f"v-{name}-{index}"
            self.conn.execute("INSERT INTO videos (id) VALUES (%s)", (video_id,))
            self.conn.execute(
                "INSERT INTO video_performers (video_id, performer_name, position)"
                " VALUES (%s, %s, 0)", (video_id, name))

    def test_a_profile_without_a_gallery_is_pending(self):
        with self.conn:
            self._catalog("stashdb:new", "New Person")
            self._appearance("New Person", 3)
            self._image("stashdb:new", "a" * 64)

        ids = pending_gallery_ids(self.conn, model_version="model-a", limit=5)
        self.assertEqual(ids, ["stashdb:new"])

    def test_a_profile_with_a_current_gallery_is_not_pending(self):
        with self.conn:
            self._catalog("stashdb:done", "Done Person")
            self._appearance("Done Person", 3)
            self._image("stashdb:done", "b" * 64)
            self.conn.execute(
                "INSERT INTO performer_reference_galleries (performer_id, model_version,"
                " status, centroid, embedding_dimensions, reference_image_count,"
                " unique_image_count, single_face_count, accepted_reference_count,"
                " excluded_reference_count, consensus_threshold, minimum_support,"
                " minimum_coverage, source_counts, reference_set_updated_at, built_at)"
                " VALUES ('stashdb:done', 'model-a', 'ready', %s, 4, 1, 1, 1, 3, 0, 0.5, 0,"
                " 0.8, '{}'::jsonb, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                (b"\x00" * 16,))
            self.conn.execute(
                "UPDATE performer_reference_images SET processed_model_version = 'model-a'"
                " WHERE performer_id = 'stashdb:done'")

        ids = pending_gallery_ids(self.conn, model_version="model-a", limit=5)
        self.assertEqual(ids, [])


class GroupingTest(unittest.TestCase):
    def test_a_pair_above_the_threshold_forms_one_group(self):
        pairs = [{"a": "x", "b": "y", "centroid_cosine": 0.9, "individual_median": None}]
        groups = build_groups(["x", "y"], pairs, centroid_threshold=0.6,
                              individual_threshold=0.45)
        self.assertEqual([sorted(group["members"]) for group in groups], [["x", "y"]])


if __name__ == "__main__":
    unittest.main()
