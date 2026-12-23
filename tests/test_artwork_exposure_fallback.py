"""A frame nobody can recognize is not artwork: try other offsets first."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from sync import duplicate_job_external_handlers as handlers


def _connection(duration):
    conn = mock.Mock()
    conn.execute.return_value.fetchone.return_value = (duration,)
    return conn


class ExposureFallbackTests(unittest.TestCase):
    """The generate action refuses to publish a frame nobody can recognize."""

    def _run_action(self, frames, *, start_screen=False):
        """Run the action with an extractor writing the given frames in order."""
        conn = _connection(1500)
        core = SimpleNamespace(os=mock.Mock(), time=mock.Mock(), _record_job_progress=mock.Mock())
        calls = []

        def fake_extract(_extract, _stream_url, dest, *, offset, timeout):
            calls.append(offset)
            index = min(len(calls) - 1, len(frames) - 1)
            Image.new("RGB", (320, 180), color=frames[index]).save(dest, format="JPEG")
            return True, ""

        with tempfile.TemporaryDirectory() as temp_dir:
            dest = Path(temp_dir) / "item.jpg"
            with mock.patch.object(handlers, "_core", core), \
                    mock.patch.object(handlers, "_artwork_destination", return_value=(dest, dest.name)), \
                    mock.patch.object(handlers, "_artwork_api_base", return_value="http://resolver:8090/admin"), \
                    mock.patch.object(handlers, "_artwork_variant", return_value=None), \
                    mock.patch.object(handlers, "_artwork_already_valid", return_value=False), \
                    mock.patch.object(handlers, "_artwork_repeats_start_screen", return_value=start_screen), \
                    mock.patch.object(handlers, "_prewarm_artwork_derivatives"), \
                    mock.patch.object(handlers, "_extract_artwork_frame", side_effect=fake_extract):
                result = handlers._action_artwork_generate(
                    conn, "job-1", {"video_id": "telegram:1:2", "offset_seconds": 450},
                    Path(temp_dir), None,
                )
            dest_bytes = dest.read_bytes()
        return result, calls, dest_bytes

    def test_a_dark_frame_moves_to_a_better_exposed_offset(self):
        (result, _success), calls, _dest = self._run_action([(36, 34, 32), (120, 90, 70)])

        self.assertEqual(result["local_state"], "artwork_generated")
        self.assertNotIn("artwork_poor_exposure_kept", result)
        # The scheduled offset first, then the first rung of the exposure ladder.
        self.assertEqual(calls, [450, 300])

    def test_a_washed_out_frame_moves_on_too(self):
        (result, _success), calls, _dest = self._run_action([(252, 252, 252), (120, 90, 70)])

        self.assertNotIn("artwork_poor_exposure_kept", result)
        self.assertEqual(calls, [450, 300])

    def test_a_dark_film_walks_the_whole_ladder_and_is_marked(self):
        (result, _success), calls, _dest = self._run_action([(36, 34, 32)] * 4)

        self.assertEqual(calls, [450, 300, 750, 975])
        self.assertTrue(result["artwork_poor_exposure_kept"])

    def test_a_well_exposed_first_frame_is_not_extracted_twice(self):
        (result, _success), calls, _dest = self._run_action([(120, 90, 70)])

        self.assertNotIn("artwork_poor_exposure_kept", result)
        self.assertEqual(calls, [450])

    def test_the_last_ladder_frame_stays_for_a_dark_film(self):
        """Every rung of a dark film is dark; the last attempt still beats the scheduled near-black."""
        _result, calls, dest_bytes = self._run_action(
            [(10, 9, 8), (36, 34, 32), (38, 36, 34), (36, 34, 32)])

        self.assertEqual(calls, [450, 300, 750, 975])
        from common.image_utils import mean_frame_luminance
        self.assertAlmostEqual(mean_frame_luminance(dest_bytes), 34.4, delta=3.0)


if __name__ == "__main__":
    unittest.main()
