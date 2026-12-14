"""Database and image tests for the face kept beside a biometric decision."""

from __future__ import annotations

import io
import unittest

from PIL import Image

from common.image_utils import face_crop_jpeg
from common.video_face_evidence import (
    MAX_EVIDENCE_BYTES,
    EvidenceError,
    load_evidence,
    purge_evidence,
    store_evidence,
)
from pg_helper import PgTestCase

VIDEO = "telegram:-100:9:9001"
JOB = "p-evidence-job"


def _jpeg(size=(480, 270), colour=(120, 90, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, format="JPEG")
    return out.getvalue()


class FaceCropTest(unittest.TestCase):
    def test_a_crop_is_a_small_jpeg_of_the_face_area(self):
        crop = face_crop_jpeg(_jpeg(), (100, 40, 80, 80))

        self.assertIsNotNone(crop)
        image = Image.open(io.BytesIO(crop))
        self.assertEqual(image.format, "JPEG")
        self.assertLessEqual(max(image.size), 200)
        # The box plus its margin, not the whole frame.
        self.assertLess(image.width, 480)

    def test_the_crop_keeps_the_head_whole_instead_of_a_square_fragment(self):
        # A square box yields a taller picture: room below the chin and above the
        # eyebrows, which a square tile would cut away.
        crop = face_crop_jpeg(_jpeg(size=(640, 480)), (200, 200, 90, 90))

        image = Image.open(io.BytesIO(crop))
        self.assertGreater(image.height, image.width)
        self.assertGreater(image.height, 90)

    def test_a_crop_survives_a_box_at_the_frame_edge(self):
        crop = face_crop_jpeg(_jpeg(), (460, 250, 80, 80))

        self.assertIsNotNone(crop)

    def test_unusable_input_is_reported_as_missing_not_raised(self):
        self.assertIsNone(face_crop_jpeg(b"not an image", (1, 1, 10, 10)))
        self.assertIsNone(face_crop_jpeg(_jpeg(), (1, 1, 0, 10)))
        self.assertIsNone(face_crop_jpeg(_jpeg(), (1, 1, 10)))
        self.assertIsNone(face_crop_jpeg(_jpeg(), None))


class FaceEvidenceTest(PgTestCase):
    def _video_and_job(self):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title) VALUES (%s, 'telegram', %s)",
            (VIDEO, VIDEO),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind)"
            " VALUES (%s, %s, 'v1', 'resolver-ffmpeg-stash-v2', 3600000000, 'test',"
            "         'done', 'phash')",
            (JOB, VIDEO),
        )
        self.conn.commit()

    def test_the_face_behind_a_decision_comes_back_with_its_numbers(self):
        self._video_and_job()

        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=412.5,
                       box_min_side=96, image_bytes=_jpeg(), detector_score=0.93,
                       model_version="yunet-sface-v1")
        self.conn.commit()

        stored = load_evidence(self.conn, JOB)
        self.assertEqual(stored["video_id"], VIDEO)
        self.assertEqual(stored["timestamp_seconds"], 412.5)
        self.assertEqual(stored["box_min_side"], 96)
        self.assertEqual(stored["detector_score"], 0.93)
        self.assertEqual(len(stored["image_sha256"]), 64)
        self.assertTrue(stored["image_bytes"].startswith(b"\xff\xd8"))

    def test_a_rerun_replaces_the_crop_instead_of_stacking_rows(self):
        self._video_and_job()
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=10.0,
                       box_min_side=80, image_bytes=_jpeg(colour=(10, 10, 10)))
        self.conn.commit()
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=20.0,
                       box_min_side=120, image_bytes=_jpeg(colour=(200, 200, 200)))
        self.conn.commit()

        rows = self.conn.execute("SELECT count(*) FROM video_face_evidence").fetchone()[0]
        stored = load_evidence(self.conn, JOB)
        self.assertEqual(rows, 1)
        self.assertEqual(stored["timestamp_seconds"], 20.0)
        self.assertEqual(stored["box_min_side"], 120)

    def test_missing_evidence_is_not_an_error(self):
        self.assertIsNone(load_evidence(self.conn, "p-unknown"))
        self.assertIsNone(load_evidence(self.conn, ""))

    def test_empty_or_oversized_images_are_refused(self):
        self._video_and_job()
        with self.assertRaises(EvidenceError):
            store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=1,
                           box_min_side=10, image_bytes=b"")
        with self.assertRaises(EvidenceError):
            store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=1,
                           box_min_side=10, image_bytes=b"x" * (MAX_EVIDENCE_BYTES + 1))
        with self.assertRaises(EvidenceError):
            store_evidence(self.conn, job_id="", video_id=VIDEO, timestamp_seconds=1,
                           box_min_side=10, image_bytes=b"jpeg")

    def test_evidence_dies_with_its_job(self):
        self._video_and_job()
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=1.0,
                       box_min_side=10, image_bytes=_jpeg())
        self.conn.commit()

        self.conn.execute("DELETE FROM video_phash_jobs WHERE id = %s", (JOB,))
        self.conn.commit()

        self.assertIsNone(load_evidence(self.conn, JOB))

    def test_purge_keeps_the_decisions_and_drops_old_crops(self):
        self._video_and_job()
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=1.0,
                       box_min_side=10, image_bytes=_jpeg())
        self.conn.commit()
        self.conn.execute(
            "UPDATE video_face_evidence SET created_at = now() - interval '200 days'")
        self.conn.commit()

        self.assertEqual(purge_evidence(self.conn, older_than_days=90), 1)
        self.assertIsNone(load_evidence(self.conn, JOB))


if __name__ == "__main__":
    unittest.main()
