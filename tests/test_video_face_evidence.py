"""Database and image tests for the face kept beside a biometric decision.

raport-face-moments-2512: one row used to mean "the one crop this job may keep", so a
film that showed a face at twenty separated instants left one row and the validation
gate could not read the other nineteen back. These tests pin the ledger shape - what
counts as an independent moment, and what a run is allowed to say it saw.
"""

from __future__ import annotations

import hashlib
import io
import threading
import unittest

from PIL import Image

from common import db
from common.face_run_attribution import new_run_token
from common.image_utils import face_crop_jpeg
from common.performer_gallery_matching import MatchSettings, _distinct_moments
from common.video_face_evidence import (
    MAX_EVIDENCE_BYTES,
    MAX_MOMENTS_PER_RUN,
    EvidenceError,
    certify_moments,
    ledger_summary,
    load_evidence,
    load_moment_ledger,
    purge_evidence,
    recorded_moment_timestamps,
    store_evidence,
    store_moments,
)
from pg_helper import PgTestCase

VIDEO = "telegram:-100:9:9001"
JOB = "p-evidence-job"
GAP = MatchSettings().minimum_frame_gap_seconds


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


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


class _SeededJob(PgTestCase):
    """One film, one job: the rows every evidence write has to hang from."""

    def setUp(self):
        super().setUp()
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


class FaceEvidenceTest(_SeededJob):
    def test_the_face_behind_a_decision_comes_back_with_its_numbers(self):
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
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=1.0,
                       box_min_side=10, image_bytes=_jpeg())
        self.conn.commit()

        self.conn.execute("DELETE FROM video_phash_jobs WHERE id = %s", (JOB,))
        self.conn.commit()

        self.assertIsNone(load_evidence(self.conn, JOB))

    def test_purge_keeps_the_decisions_and_drops_old_crops(self):
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=1.0,
                       box_min_side=10, image_bytes=_jpeg())
        self.conn.commit()
        self.conn.execute(
            "UPDATE video_face_evidence SET created_at = now() - interval '200 days'")
        self.conn.commit()

        self.assertEqual(purge_evidence(self.conn, older_than_days=90), 1)
        self.assertIsNone(load_evidence(self.conn, JOB))


class MomentCertificationTest(unittest.TestCase):
    """What may be written down as an independent moment of the film."""

    def _items(self, *stamps, payload=None):
        body = payload if payload is not None else b"different-bytes"
        return [{"timestamp": stamp, "image_sha256": _sha(body + str(stamp).encode())}
                for stamp in stamps]

    def test_two_separated_frames_are_two_moments(self):
        result = certify_moments(self._items(5.0, 20.0), gap=GAP)
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [5.0, 20.0])
        self.assertEqual([item["moment_ordinal"] for item in result["moments"]], [1, 2])
        self.assertEqual(result["dropped"], {})

    def test_the_count_matches_the_support_rule_exactly(self):
        # The ledger and the matcher must not own two definitions of a moment.
        for stamps in ((1.0, 1.4, 9.0), (0.5, 0.6, 0.7), (2.0, 3.0, 4.0), (7.0, 7.0, 30.0)):
            with self.subTest(stamps=stamps):
                items = [{"timestamp": stamp, "image_sha256": _sha(b"x" + str(i).encode())}
                         for i, stamp in enumerate(stamps)]
                certified = len(certify_moments(items, gap=GAP)["moments"])
                self.assertEqual(certified, _distinct_moments(list(stamps), GAP))

    def test_the_same_instant_twice_is_one_moment(self):
        first = {"timestamp": 9.0, "image_sha256": _sha(b"a")}
        again = {"timestamp": 9.0, "image_sha256": _sha(b"b")}
        result = certify_moments([first, again], gap=GAP)
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [9.0])
        self.assertEqual(result["dropped"]["same_instant"], 1)

    def test_the_same_frame_bytes_at_two_stamps_is_one_moment(self):
        digest = _sha(b"one-and-the-same-frame")
        result = certify_moments(
            [{"timestamp": 4.0, "image_sha256": digest},
             {"timestamp": 40.0, "image_sha256": digest}], gap=GAP)
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [4.0])
        self.assertEqual(result["dropped"]["repeated_frame_bytes"], 1)

    def test_the_cover_is_not_a_moment_by_stamp_or_by_bytes(self):
        cover = _sha(b"poster-jpeg")
        result = certify_moments(
            [{"timestamp": 0.0, "image_sha256": _sha(b"a")},
             {"timestamp": 12.0, "image_sha256": cover},
             {"timestamp": 30.0, "image_sha256": _sha(b"b")}], gap=GAP, cover_sha256=cover)
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [30.0])
        self.assertEqual(result["dropped"]["cover_sentinel"], 1)
        self.assertEqual(result["dropped"]["cover_bytes"], 1)

    def test_a_gallery_reference_that_leaked_into_the_film_is_not_evidence(self):
        gallery = _sha(b"reference-photo")
        result = certify_moments(
            [{"timestamp": 6.0, "image_sha256": gallery},
             {"timestamp": 60.0, "image_sha256": _sha(b"film-frame")}],
            gap=GAP, gallery_sha256s=[gallery])
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [60.0])
        self.assertEqual(result["dropped"]["gallery_reference"], 1)

    def test_frames_inside_the_gap_do_not_stack_into_support(self):
        result = certify_moments(self._items(5.0, 5.4, 5.8), gap=GAP)
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [5.0])
        self.assertEqual(result["dropped"]["too_close_to_previous"], 2)

    def test_a_crop_is_not_a_second_moment_of_the_frame_it_was_cut_from(self):
        digest = _sha(b"whole-frame")
        result = certify_moments(
            [{"timestamp": 11.0, "image_sha256": digest},
             {"timestamp": 11.0, "image_sha256": _sha(b"crop-of-that-frame")}], gap=GAP)
        self.assertEqual(len(result["moments"]), 1)
        self.assertEqual(result["dropped"]["same_instant"], 1)

    def test_junk_is_reported_rather_than_stored(self):
        result = certify_moments(
            ["not even a dict", {"image_sha256": _sha(b"no stamp")},
             {"timestamp": float("nan"), "image_sha256": _sha(b"nan")}], gap=GAP)
        self.assertEqual(result["moments"], [])
        self.assertEqual(
            [result["dropped"][key] for key in
             ("not_an_observation", "without_timestamp", "timestamp_not_a_number")], [1, 1, 1])

    def test_the_storage_bound_is_reported_instead_of_hiding_rows(self):
        result = certify_moments(self._items(*[float(step) for step in range(1, 40)]), gap=GAP)
        self.assertEqual(len(result["moments"]), MAX_MOMENTS_PER_RUN)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["dropped"]["beyond_storage_bound"], 1)

    def test_a_zero_gap_keeps_every_stamp(self):
        # A caller that disabled the spacing rule still gets duplicates removed, and
        # the ledger is not the place to reintroduce a threshold of its own.
        result = certify_moments(self._items(2.0, 2.0, 2.5), gap=0.0)
        self.assertEqual([item["timestamp_seconds"] for item in result["moments"]], [2.0, 2.5])


class MomentLedgerTest(_SeededJob):
    def _moments(self, *stamps, with_crop=None):
        """Certified moments of a run: stamps, and at most the one picture it keeps."""
        return [{"timestamp_seconds": stamp, "box_min_side": 90, "detector_score": 0.7,
                 "image_bytes": _jpeg(colour=(index, index, index)) if stamp == with_crop else None}
                for index, stamp in enumerate(stamps, start=1)]

    def test_a_run_records_every_moment_it_certified(self):
        result = store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                               moments=self._moments(5.0, 20.0, 44.0))
        self.conn.commit()
        self.assertEqual(result["status"], "recorded")
        self.assertEqual(result["independent_moment_count"], 3)

        ledger = load_moment_ledger(self.conn, JOB)
        self.assertEqual(recorded_moment_timestamps(self.conn, JOB), [5.0, 20.0, 44.0])
        self.assertEqual([item["moment_ordinal"] for item in ledger["moments"]], [1, 2, 3])
        self.assertEqual(ledger["independent_moment_count"], 3)
        self.assertEqual(ledger["run_number"], result["run_number"])

    def test_the_run_keeps_one_picture_not_one_per_moment(self):
        # Data minimization: the extra moments are stamps and digests of bytes that were
        # already measured in memory, never new face photographs.
        store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                      moments=self._moments(5.0, 20.0, with_crop=20.0))
        self.conn.commit()
        ledger = load_moment_ledger(self.conn, JOB)
        self.assertEqual((ledger["crops_retained"], ledger["crops_missing"]), (1, 1))
        self.assertEqual([item["crop_available"] for item in ledger["moments"]],
                         [False, True])
        self.assertTrue(all(item["image_sha256"] is None or len(item["image_sha256"]) == 64
                            for item in ledger["moments"]))

    def test_a_moment_without_a_picture_is_still_a_moment(self):
        store_moments(self.conn, job_id=JOB, video_id=VIDEO, moments=self._moments(7.5))
        self.conn.commit()
        self.assertEqual(recorded_moment_timestamps(self.conn, JOB), [7.5])
        self.assertIsNone(load_evidence(self.conn, JOB))

    def test_nothing_recorded_is_not_the_same_as_a_measured_zero(self):
        absent = load_moment_ledger(self.conn, JOB)
        self.assertEqual(absent["status"], "absent")
        self.assertIsNone(absent["independent_moment_count"])

        store_moments(self.conn, job_id=JOB, video_id=VIDEO, moments=[])
        self.conn.commit()
        zero = load_moment_ledger(self.conn, JOB)
        self.assertEqual(zero["status"], "zero")
        self.assertEqual(zero["independent_moment_count"], 0)
        self.assertEqual(zero["moments"], [])
        # and the zero row carries no timestamp of its own to be mistaken for a frame
        self.assertEqual(
            self.conn.execute("SELECT moment_ordinal, timestamp_seconds, image_bytes,"
                              " image_sha256 FROM video_face_evidence").fetchone(),
            (0, None, None, None))

    def test_a_recorder_may_decline_to_write_the_zero(self):
        result = store_moments(self.conn, job_id=JOB, video_id=VIDEO, moments=[],
                               recorded_zero=False)
        self.conn.commit()
        self.assertEqual(result["status"], "absent")
        self.assertIsNone(load_moment_ledger(self.conn, JOB)["independent_moment_count"])

    def test_a_retry_replaces_the_ledger_and_says_which_attempt_it_was(self):
        first = store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                              moments=self._moments(5.0, with_crop=5.0))
        self.conn.commit()
        second = store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                               moments=self._moments(9.0, 31.0, with_crop=31.0))
        self.conn.commit()

        self.assertEqual((first["run_number"], second["run_number"]), (1, 2))
        ledger = load_moment_ledger(self.conn, JOB)
        self.assertEqual(recorded_moment_timestamps(self.conn, JOB), [9.0, 31.0])
        self.assertEqual(ledger["run_number"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_face_evidence").fetchone()[0], 2,
            "the previous attempt leaves no orphan rows")
        # an explicit attempt number is honoured rather than invented
        named = store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                              moments=self._moments(12.0, with_crop=12.0), run_number=7)
        self.conn.commit()
        self.assertEqual(named["run_number"], 7)
        self.assertEqual(load_moment_ledger(self.conn, JOB, run_number=7)["run_number"], 7)
        self.assertIsNone(load_moment_ledger(self.conn, JOB, run_number=2)["video_id"])

    def test_two_runs_that_write_at_the_same_time_never_share_one_run(self):
        """raport-review59-2612 B6: the run number is chosen under a lock, not in the dark.

        ``max(run_number) + 1`` is a read, so two writers of one job that both looked before
        either committed landed in run 1 and overwrote each other's ordinals - the ledger
        then held a "run" mixing two attempts, which is exactly what a re-run of the night
        scan had to be able to prove it did not do. Both writers race here on purpose; the
        swap serialises, so the answer is two distinct run numbers and a ledger that belongs
        to whichever of them was last. Only the newest run is kept by design, so the other
        attempt loses its rows - and a reader that asks for it by token is told "absent",
        which is the version of the truth a losing attempt has to accept.
        """
        tokens = [new_run_token(), new_run_token()]
        stamps = [(5.0, 20.0, 44.0), (7.0, 31.0)]
        started = threading.Barrier(3)

        def writer(index: int) -> None:
            conn = db.connect(self.db_url)
            try:
                started.wait(timeout=30)  # both inside store_moments, near-simultaneously
                with conn:
                    results.append(store_moments(
                        conn, job_id=JOB, video_id=VIDEO, run_token=tokens[index],
                        moments=self._moments(*stamps[index])))
                conn.commit()
            finally:
                conn.close()

        results: list[dict] = []
        threads = [threading.Thread(target=writer, args=(index,)) for index in (0, 1)]
        for thread in threads:
            thread.start()
        started.wait(timeout=30)
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "a writer is still holding")

        self.assertEqual(len(results), 2)
        self.assertEqual(sorted(int(result["run_number"]) for result in results), [1, 2],
                         "two concurrent runs cannot be handed the same run number")
        self.assertEqual(sorted(str(result["run_token"]) for result in results),
                         sorted(tokens))
        winner_token = str(self.conn.execute(
            "SELECT run_token FROM video_face_evidence WHERE job_id = %s"
            " ORDER BY run_number DESC, moment_ordinal LIMIT 1", (JOB,)).fetchone()[0])
        rows = self.conn.execute(
            "SELECT run_number, run_token, moment_ordinal, timestamp_seconds"
            " FROM video_face_evidence ORDER BY moment_ordinal").fetchall()
        self.assertEqual({str(row[1]) for row in rows}, {winner_token},
                         "the ledger that is left names one attempt, not a merge of two runs")
        winner = tokens.index(winner_token)
        losing = 1 - winner
        winning = next(result for result in results
                       if str(result["run_token"]) == winner_token)
        self.assertEqual({int(row[0]) for row in rows}, {int(winning["run_number"])},
                         "every surviving row carries the run its writer was told it had")
        self.assertEqual([int(row[2]) for row in rows], list(range(1, len(stamps[winner]) + 1)),
                         "no ordinal of the other attempt survived between these")
        self.assertEqual([float(row[3]) for row in rows], sorted(stamps[winner]))

        ledger = load_moment_ledger(self.conn, JOB)
        self.assertEqual(str(ledger["run_token"]), winner_token)
        self.assertEqual([float(item["timestamp_seconds"]) for item in ledger["moments"]],
                         sorted(stamps[winner]))
        overwritten = load_moment_ledger(self.conn, JOB, run_token=tokens[losing])
        self.assertEqual(
            (overwritten["status"], overwritten["independent_moment_count"],
             overwritten["run_token"]),
            ("absent", None, None),
            "the attempt whose rows were replaced reads back nothing of its own, so it "
            "cannot certify a cast it did not leave")

    def test_a_half_written_run_leaves_the_previous_ledger_alone(self):
        store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                      moments=self._moments(5.0, 20.0, with_crop=20.0))
        self.conn.commit()
        before = recorded_moment_timestamps(self.conn, JOB)

        try:
            with self.conn:
                store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                              moments=[{"timestamp_seconds": 44.0, "image_bytes": b"ok"},
                                       {"box_min_side": 90}])  # no stamp: refuses partway
        except EvidenceError:
            pass
        self.conn.rollback()
        self.assertEqual(recorded_moment_timestamps(self.conn, JOB), before,
                         "the swap is atomic: the film keeps the ledger it had")

    def test_more_moments_than_the_bound_is_refused(self):
        with self.assertRaises(EvidenceError):
            store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                          moments=self._moments(*[float(step) for step in range(1, 34)]))

    def test_the_cover_stamp_can_never_become_a_moment_through_the_single_entry_point(self):
        self.assertFalse(store_evidence(self.conn, job_id=JOB, video_id=VIDEO,
                                        timestamp_seconds=0.0, box_min_side=90,
                                        image_bytes=_jpeg()))
        self.conn.commit()
        self.assertEqual(load_moment_ledger(self.conn, JOB)["status"], "absent")

    def test_the_single_crop_entry_point_lands_on_the_new_key(self):
        store_evidence(self.conn, job_id=JOB, video_id=VIDEO, timestamp_seconds=412.5,
                       box_min_side=96, image_bytes=_jpeg(), detector_score=0.75,
                       model_version="yunet-sface-v1")
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT run_number, moment_ordinal FROM video_face_evidence"
                              " WHERE job_id = %s", (JOB,)).fetchone(), (1, 1))
        ledger = load_moment_ledger(self.conn, JOB)
        self.assertEqual(ledger["status"], "recorded")
        self.assertEqual(ledger["independent_moment_count"], 1)
        self.assertEqual(load_evidence(self.conn, JOB)["timestamp_seconds"], 412.5)

    def test_rows_left_by_the_old_shape_read_as_one_moment(self):
        # An upgrade from v0.8.17 leaves a row with the defaults run 1 / ordinal 1; the
        # reader must treat it as the one moment it is, not as a missing ledger. Since
        # 0059 every ledger row also names the task it came from.
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_face_evidence (job_id, phash_job_id, video_id,"
                " timestamp_seconds, box_min_side, image_bytes, image_sha256,"
                " model_version) VALUES (%s, %s, %s, 88.5, 70, %s, %s, 'buffalo_l')",
                (JOB, JOB, VIDEO, b"legacy-jpeg", _sha(b"legacy-jpeg")))
        ledger = load_moment_ledger(self.conn, JOB)
        self.assertEqual(ledger["status"], "recorded")
        self.assertEqual(ledger["independent_moment_count"], 1)
        self.assertEqual(recorded_moment_timestamps(self.conn, JOB), [88.5])
        self.assertEqual(load_evidence(self.conn, JOB)["moment_ordinal"], 1)

    def test_retention_removes_the_whole_ledger_and_says_how_many_rows(self):
        store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                      moments=self._moments(5.0, 20.0, 44.0, with_crop=44.0))
        self.conn.commit()
        self.conn.execute(
            "UPDATE video_face_evidence SET created_at = now() - interval '200 days'")
        self.conn.commit()
        self.assertEqual(purge_evidence(self.conn, older_than_days=90), 3)
        self.assertEqual(load_moment_ledger(self.conn, JOB)["status"], "absent")

    def test_two_moments_written_in_one_batch_are_still_two_moments(self):
        # Independence is a property of the film, not of the rows: the old table had to
        # lean on created_at, and every crop of a rerun shared one timestamp, which is how
        # a film with separable moments ended up proving nothing (raport-cover-vs-video).
        store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                      moments=self._moments(120.0, 640.0, with_crop=640.0))
        self.conn.commit()
        created = {row[0] for row in self.conn.execute(
            "SELECT created_at FROM video_face_evidence WHERE job_id = %s", (JOB,))}
        self.assertEqual(len(created), 1, "one statement batch, so one creation time")
        self.assertEqual(recorded_moment_timestamps(self.conn, JOB), [120.0, 640.0])
        self.assertEqual(load_moment_ledger(self.conn, JOB)["independent_moment_count"], 2)

    def test_the_ledger_dies_with_its_job(self):
        store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                      moments=self._moments(5.0, 20.0, with_crop=20.0))
        self.conn.commit()
        self.conn.execute("DELETE FROM video_phash_jobs WHERE id = %s", (JOB,))
        self.conn.commit()
        self.assertEqual(load_moment_ledger(self.conn, JOB)["status"], "absent")

    def test_the_summary_counts_moments_without_reading_any_picture(self):
        store_moments(self.conn, job_id=JOB, video_id=VIDEO,
                      moments=self._moments(5.0, 20.0, with_crop=20.0))
        self.conn.commit()
        summary = ledger_summary(self.conn)
        self.assertEqual(summary["jobs"], 1)
        self.assertEqual(summary["moment_rows"], 2)
        self.assertEqual(summary["jobs_with_two_or_more_moments"], 1)
        self.assertEqual(summary["max_moments_for_one_job"], 2)
        self.assertGreater(summary["crop_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
