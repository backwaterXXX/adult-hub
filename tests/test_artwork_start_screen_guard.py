"""A frame that is still the channel's start screen is not usable artwork.

Telegram channels put a branded card in front of the film, and the artwork
schedule used to stop at a fixed offset that could land on that card.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from common.image_utils import compute_content_dhash, compute_dhash, save_bumper_hashes
from sync import duplicate_job_external_handlers as handlers


def _connection(duration):
    conn = mock.Mock()
    conn.execute.return_value.fetchone.return_value = (duration,)
    return conn


class DeeperOffsetTests(unittest.TestCase):
    def test_the_retry_moves_deeper_into_the_film(self):
        self.assertEqual(handlers._deeper_artwork_offset(_connection(1500), "telegram:1:2", 450), 900)

    def test_a_short_film_leaves_no_room_for_a_retry(self):
        self.assertIsNone(handlers._deeper_artwork_offset(_connection(80), "telegram:1:2", 60))

    def test_an_unknown_duration_still_moves_the_offset(self):
        self.assertEqual(handlers._deeper_artwork_offset(_connection(None), "telegram:1:2", 60), 120)

    def test_the_offset_never_runs_past_the_end_of_the_film(self):
        self.assertEqual(handlers._deeper_artwork_offset(_connection(600), "telegram:1:2", 400), 570)


class OffsetLadderTests(unittest.TestCase):
    def test_the_ladder_walks_deeper_through_the_film(self):
        self.assertEqual(
            handlers._artwork_offset_ladder(_connection(1500), "telegram:1:2", 450),
            [675, 900, 1125],
        )

    def test_the_ladder_never_repeats_the_offset_that_already_matched(self):
        self.assertNotIn(450, handlers._artwork_offset_ladder(_connection(1500), "telegram:1:2", 450))

    def test_an_unknown_duration_keeps_the_single_deeper_step(self):
        self.assertEqual(handlers._artwork_offset_ladder(_connection(None), "telegram:1:2", 60), [120])

    def test_the_ladder_stays_a_margin_away_from_the_end(self):
        ladder = handlers._artwork_offset_ladder(_connection(700), "telegram:1:2", 400)

        self.assertTrue(ladder)
        self.assertLessEqual(max(ladder), 700 - handlers.ARTWORK_FRAME_EDGE_MARGIN_SECONDS)

    def test_a_short_film_leaves_no_rung(self):
        self.assertEqual(handlers._artwork_offset_ladder(_connection(80), "telegram:1:2", 60), [])


class StartScreenRetryTests(unittest.TestCase):
    """The generate action refuses to publish a frame that repeats a start screen."""

    def _run(self, repeats, extract_result=(True, "")):
        conn = _connection(1500)
        core = SimpleNamespace(os=mock.Mock(), time=mock.Mock(), _record_job_progress=mock.Mock())
        extract = mock.Mock(return_value=extract_result)
        dest = Path("/media/adult/item.jpg")
        with mock.patch.object(handlers, "_core", core), \
                mock.patch.object(handlers, "_artwork_destination", return_value=(dest, dest.name)), \
                mock.patch.object(handlers, "_artwork_api_base", return_value="http://resolver:8090/admin"), \
                mock.patch.object(handlers, "_artwork_variant", return_value=None), \
                mock.patch.object(handlers, "_artwork_already_valid", return_value=False), \
                mock.patch.object(handlers, "_artwork_repeats_start_screen", side_effect=repeats), \
                mock.patch.object(handlers, "_prewarm_artwork_derivatives"), \
                mock.patch.object(handlers, "_extract_artwork_frame", extract):
            result = handlers._action_artwork_generate(
                conn, "job-1", {"video_id": "telegram:1:2", "offset_seconds": 450},
                Path("/media/adult"), None,
            )
        return result, extract

    def test_the_first_deeper_frame_that_leaves_the_start_screen_is_kept(self):
        (result, success), extract = self._run([True, False])

        self.assertTrue(success)
        self.assertEqual(result["local_state"], "artwork_generated")
        offsets = [call.kwargs["offset"] for call in extract.call_args_list]
        self.assertEqual(offsets, [450, 675])

    def test_a_long_intro_is_walked_to_the_end_of_the_ladder(self):
        (result, success), extract = self._run([True, True, True, False])

        self.assertTrue(success)
        offsets = [call.kwargs["offset"] for call in extract.call_args_list]
        self.assertEqual(offsets, [450, 675, 900, 1125])

    def test_a_frame_that_keeps_repeating_fails_the_job(self):
        with self.assertRaises(RuntimeError) as raised:
            self._run([True, True, True, True])

        message = str(raised.exception)
        self.assertIn("Failed to generate artwork", message)
        self.assertIn("675s, 900s, 1125s", message)

    def test_an_undecodable_stream_reports_the_extraction_error(self):
        with self.assertRaises(RuntimeError) as raised:
            self._run([True], extract_result=(False, "ffmpeg failed to extract a video frame from stream."))

        self.assertIn("ffmpeg failed", str(raised.exception))

    def test_a_usable_first_frame_is_not_extracted_twice(self):
        (_result, _success), extract = self._run([False])

        self.assertEqual(extract.call_count, 1)


class StartScreenClassificationTests(unittest.TestCase):
    """A pillarboxed film frame is not a start screen, even when its hash collides.

    Frames with black side bars put most of the dHash grid on black, so their
    whole-frame hash sits within a few bits of every other bar-heavy poster. The
    guard hashes the picture instead, which is why the collision below is ignored.
    """

    def setUp(self) -> None:
        from sync import thumbnails

        # The loader caches by mtime, and every test here writes a fresh cache in
        # the same second, so start each one from an empty cache.
        thumbnails._BUMPER_HASHES_CACHE = None
        thumbnails._BUMPER_HASHES_MTIME = 0.0

    def _film_frame(self, path: Path) -> None:
        picture = Image.new("RGB", (240, 360), color=(50, 40, 30))
        for column in range(0, 240, 30):
            for row in range(0, 360, 30):
                picture.putpixel((column, row), (235, 200, 190))
        framed = Image.new("RGB", (640, 360), color=(0, 0, 0))
        framed.paste(picture, (200, 0))
        framed.save(path, format="JPEG")

    def test_a_colliding_whole_frame_hash_does_not_reject_the_frame(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            poster = root / "poster.jpg"
            self._film_frame(poster)
            cache = root / "bumper_dhashes.json"
            save_bumper_hashes(cache, {compute_dhash(poster)})
            with mock.patch.dict(os.environ, {"BUMPER_CACHE_FILE": str(cache)}):
                self.assertFalse(handlers._artwork_repeats_start_screen(poster))

    def test_a_picture_that_really_repeats_is_still_a_start_screen(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            poster = root / "poster.jpg"
            self._film_frame(poster)
            cache = root / "bumper_dhashes.json"
            save_bumper_hashes(cache, {compute_content_dhash(poster)})
            with mock.patch.dict(os.environ, {"BUMPER_CACHE_FILE": str(cache)}):
                self.assertTrue(handlers._artwork_repeats_start_screen(poster))


if __name__ == "__main__":
    unittest.main()
