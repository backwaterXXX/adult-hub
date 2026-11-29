"""A frame that is still the channel's start screen is not usable artwork.

Telegram channels put a branded card in front of the film, and the artwork
schedule used to stop at a fixed offset that could land on that card.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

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


class StartScreenRetryTests(unittest.TestCase):
    """The generate action refuses to publish a frame that repeats a start screen."""

    def _run(self, repeats, extract_result=(True, "")):
        conn = _connection(1500)
        core = SimpleNamespace(os=mock.Mock(), time=mock.Mock(), _record_job_progress=mock.Mock())
        extract = mock.Mock(return_value=extract_result)
        dest = Path("/media/adult/item.jpg")
        with mock.patch.object(handlers, "_core", core), \
                mock.patch.object(handlers, "_artwork_destination", return_value=dest), \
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

    def test_the_second_frame_is_kept_when_it_leaves_the_start_screen(self):
        (result, success), extract = self._run([True, False])

        self.assertTrue(success)
        self.assertEqual(result["local_state"], "artwork_generated")
        offsets = [call.kwargs["offset"] for call in extract.call_args_list]
        self.assertEqual(offsets, [450, 900])

    def test_a_frame_that_keeps_repeating_fails_the_job(self):
        with self.assertRaises(RuntimeError) as raised:
            self._run([True, True])

        self.assertIn("Failed to generate artwork", str(raised.exception))

    def test_a_usable_first_frame_is_not_extracted_twice(self):
        (_result, _success), extract = self._run([False])

        self.assertEqual(extract.call_count, 1)


if __name__ == "__main__":
    unittest.main()
