import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image

from common.image_utils import (
    ARTWORK_MIN_LONG_EDGE,
    BUMPER_HASH_CONTRACT,
    DEFAULT_ARTWORK_EXTRACTION_TIMEOUT,
    DEFAULT_FRAME_EXTRACTION_TIMEOUT,
    compute_content_dhash,
    compute_dhash,
    extract_video_frame,
    find_bumper_clusters,
    hamming_distance,
    artwork_too_small,
    is_black_image,
    is_bumper_hash,
    is_poorly_exposed_frame,
    load_bumper_hashes,
    mean_frame_luminance,
    save_bumper_hashes,
)


class TestArtworkSize(unittest.TestCase):
    def test_a_telegram_micro_preview_is_not_artwork(self):
        buffer = io.BytesIO()
        Image.new("RGB", (90, 50), (120, 80, 35)).save(buffer, "JPEG")
        self.assertTrue(artwork_too_small(buffer.getvalue()))

    def test_a_card_sized_poster_is_artwork(self):
        for size in ((320, 180), (180, 320), (1280, 720)):
            buffer = io.BytesIO()
            Image.new("RGB", size, (120, 80, 35)).save(buffer, "JPEG")
            self.assertFalse(artwork_too_small(buffer.getvalue()), size)

    def test_the_threshold_is_the_smallest_preview_clients_draw(self):
        self.assertEqual(ARTWORK_MIN_LONG_EDGE, 320)

    def test_a_missing_file_is_not_judged_here(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(artwork_too_small(Path(directory) / "gone.jpg"))


class TestImageUtils(unittest.TestCase):
    def test_pure_black_image_is_detected(self):
        # Create a pure black image (RGB 0,0,0)
        img = Image.new("RGB", (320, 180), color=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()

        self.assertTrue(is_black_image(img))
        self.assertTrue(is_black_image(data))

    def test_near_black_image_is_detected(self):
        # Create a nearly black image with slight compression noise (RGB 3,3,3)
        img = Image.new("RGB", (100, 100), color=(3, 3, 3))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()

        self.assertTrue(is_black_image(data))

    def test_normal_image_is_not_black(self):
        # Create a colorful / normal image (RGB 128, 64, 200)
        img = Image.new("RGB", (320, 180), color=(128, 64, 200))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()

        self.assertFalse(is_black_image(img))
        self.assertFalse(is_black_image(data))

    def test_grayscale_black_and_white(self):
        black_l = Image.new("L", (100, 100), color=0)
        white_l = Image.new("L", (100, 100), color=255)
        self.assertTrue(is_black_image(black_l))
        self.assertFalse(is_black_image(white_l))

    def test_corrupted_data_returns_false_or_true_safely(self):
        # Empty or non-image bytes return False without throwing exception
        self.assertFalse(is_black_image(b""))
        self.assertFalse(is_black_image(b"x" * 50))
        self.assertFalse(is_black_image(b"x" * 500))


class TestPoorExposure(unittest.TestCase):
    """A legible-but-unusable band: darker than a night scene, brighter than a fade."""

    def test_a_dim_night_frame_is_poorly_exposed(self):
        # Gray 34 is above the all-black threshold but nobody recognizes this card.
        dark = Image.new("RGB", (320, 180), color=(36, 34, 32))
        self.assertLess(mean_frame_luminance(dark), 40.0)
        self.assertTrue(is_poorly_exposed_frame(dark))

    def test_a_washed_out_frame_is_poorly_exposed(self):
        bright = Image.new("RGB", (320, 180), color=(252, 252, 252))
        self.assertGreater(mean_frame_luminance(bright), 220.0)
        self.assertTrue(is_poorly_exposed_frame(bright))

    def test_realistic_frames_stay_usable(self):
        for rgb in [(120, 80, 35), (110, 95, 80), (60, 58, 55)]:
            frame = Image.new("RGB", (320, 180), color=rgb)
            self.assertFalse(is_poorly_exposed_frame(frame), rgb)

    def test_paths_and_garbage_are_handled_safely(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            poster = Path(temp_dir) / "poster.jpg"
            Image.new("RGB", (320, 180), color=(36, 34, 32)).save(poster, format="JPEG")
            self.assertTrue(is_poorly_exposed_frame(str(poster)))
        self.assertIsNone(mean_frame_luminance(b"not an image"))
        self.assertFalse(is_poorly_exposed_frame(b"not an image"))
        self.assertFalse(is_poorly_exposed_frame(Path("/nonexistent/poster.jpg")))

    def test_dhash_computation_and_distance(self):
        img1 = Image.new("RGB", (64, 64), color=(50, 50, 50))
        img2 = Image.new("RGB", (64, 64), color=(50, 50, 50))
        # Draw something in img3
        img3 = Image.new("RGB", (64, 64), color=(0, 0, 0))
        for x in range(32):
            for y in range(64):
                img3.putpixel((x, y), (255, 255, 255))

        h1 = compute_dhash(img1)
        h2 = compute_dhash(img2)
        h3 = compute_dhash(img3)

        self.assertEqual(len(h1), 16)
        self.assertEqual(h1, h2)
        self.assertEqual(hamming_distance(h1, h2), 0)
        self.assertGreater(hamming_distance(h1, h3), 0)

    def test_find_bumper_clusters_exact_and_fuzzy(self):
        # Test clustering where hashes differ by <= 4 bits
        # Base hash: c0d861060f809ccf
        # Variant 1 (dist 1): c0d861060f809cce (differs by last bit)
        # Variant 2 (dist 4): c0d869161f849ccf (real world case for target 2)
        # Unrelated hash (dist >> 4): 0030307070301000
        file_hashes = {
            Path("file1.jpg"): "c0d861060f809ccf",
            Path("file2.jpg"): "c0d861060f809ccf",
            Path("file3.jpg"): "c0d861060f809cce",
            Path("file4.jpg"): "c0d869161f849ccf",
            Path("file5.jpg"): "c0d869161f849ccf",
            Path("unrelated.jpg"): "0030307070301000",
        }

        # With min_count=5 and max_distance=4:
        # The 5 files in the c0d8... family should form one single cluster
        clusters = find_bumper_clusters(file_hashes, max_distance=4, min_count=5)
        self.assertEqual(len(clusters), 1)
        cluster = clusters[0]
        self.assertEqual(cluster["count"], 5)
        self.assertIn(Path("file4.jpg"), cluster["files"])
        self.assertIn("c0d869161f849ccf", cluster["hashes"])
        self.assertIn("c0d861060f809ccf", cluster["hashes"])
        self.assertNotIn(Path("unrelated.jpg"), cluster["files"])

        # With min_count=6, no cluster should be returned
        self.assertEqual(len(find_bumper_clusters(file_hashes, max_distance=4, min_count=6)), 0)

        # With max_distance=0, variants are separated, neither has count >= 5
        self.assertEqual(len(find_bumper_clusters(file_hashes, max_distance=0, min_count=5)), 0)

    def test_is_bumper_hash(self):
        bumper_set = {int("c0d861060f809ccf", 16)}
        # Exact match
        self.assertTrue(is_bumper_hash("c0d861060f809ccf", bumper_set, max_distance=4))
        # Within distance 4
        self.assertTrue(is_bumper_hash("c0d869161f849ccf", bumper_set, max_distance=4))
        # Distance 0 check with different hash fails
        self.assertFalse(is_bumper_hash("c0d869161f849ccf", bumper_set, max_distance=0))
        # Far hash fails
        self.assertFalse(is_bumper_hash("0030307070301000", bumper_set, max_distance=4))
        # String bumper list works
        self.assertTrue(is_bumper_hash("c0d869161f849ccf", ["c0d861060f809ccf"], max_distance=4))

    def test_save_and_load_bumper_hashes(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_file = Path(tmp_dir) / "sub" / "bumper_hashes.json"
            hashes = {"0030307070301000", "c0d861060f809ccf"}
            save_bumper_hashes(cache_file, hashes, metadata={"threshold": 5})

            self.assertTrue(cache_file.is_file())
            loaded = load_bumper_hashes(cache_file)
            self.assertEqual(len(loaded), 2)
            self.assertIn(int("0030307070301000", 16), loaded)
            self.assertIn(int("c0d861060f809ccf", 16), loaded)

            # Test loading non-existent file
            self.assertEqual(load_bumper_hashes(Path(tmp_dir) / "does_not_exist.json"), set())

    def test_content_dhash_ignores_pillarbox_bars(self):
        picture = Image.new("RGB", (240, 360), color=(40, 40, 40))
        for column in range(240):
            for row in range(0, 360, 40):
                picture.putpixel((column, row), (240, 240, 240))
        framed = Image.new("RGB", (640, 360), color=(0, 0, 0))
        framed.paste(picture, (200, 0))

        self.assertEqual(compute_content_dhash(framed), compute_dhash(picture))
        self.assertNotEqual(compute_content_dhash(framed), compute_dhash(framed))

    def test_content_dhash_keeps_the_whole_frame_when_there_are_no_bars(self):
        picture = Image.new("RGB", (320, 180), color=(30, 60, 90))
        for column in range(0, 320, 20):
            picture.putpixel((column, 0), (250, 250, 250))

        self.assertEqual(compute_content_dhash(picture), compute_dhash(picture))

    def test_content_dhash_survives_a_fully_dark_frame(self):
        black = Image.new("RGB", (320, 180), color=(0, 0, 0))

        self.assertEqual(compute_content_dhash(black), compute_dhash(black))

    def test_a_cache_from_another_contract_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_file = Path(tmp_dir) / "bumper_hashes.json"
            save_bumper_hashes(cache_file, {"0030307070301000"})
            payload = cache_file.read_text(encoding="utf-8")
            self.assertIn(BUMPER_HASH_CONTRACT, payload)
            self.assertEqual(len(load_bumper_hashes(cache_file)), 1)

            cache_file.write_text(payload.replace(BUMPER_HASH_CONTRACT, "full-frame-v0"), encoding="utf-8")

            self.assertEqual(load_bumper_hashes(cache_file), set())

    def _write_dummy_jpeg(self, path, color=(128, 64, 200)):
        img = Image.new("RGB", (64, 64), color=color)
        img.save(path, format="JPEG")

    @patch("subprocess.run")
    def test_extract_video_frame_default_timeout_is_20_seconds(self, mock_run):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "output.jpg"

            def fake_run(cmd, **kwargs):
                self._write_dummy_jpeg(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            mock_run.side_effect = fake_run

            success, err = extract_video_frame("http://example.test/stream", dest)
            self.assertTrue(success)
            self.assertEqual(err, "")
            self.assertTrue(dest.exists())
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), DEFAULT_FRAME_EXTRACTION_TIMEOUT)
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 20.0)

    @patch("subprocess.run")
    def test_extract_video_frame_forwards_custom_90s_timeout(self, mock_run):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "output.jpg"

            def fake_run(cmd, **kwargs):
                self._write_dummy_jpeg(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            mock_run.side_effect = fake_run

            success, err = extract_video_frame(
                "http://example.test/stream", dest, timeout=DEFAULT_ARTWORK_EXTRACTION_TIMEOUT
            )
            self.assertTrue(success)
            self.assertEqual(err, "")
            self.assertTrue(dest.exists())
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 90.0)

    @patch("subprocess.run")
    def test_extract_video_frame_retries_a_hung_seek_as_a_non_seekable_read(self, mock_run):
        """A stream that hangs on its keyframe index still yields the frame.

        ffmpeg spends the whole timeout searching for a keyframe over HTTP on those
        documents. Told the input cannot seek, it reads from the start and reaches
        the same offset, so the second attempt must be that one.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "output.jpg"

            def fake_run(cmd, **kwargs):
                if mock_run.call_count == 1:
                    raise subprocess.TimeoutExpired(cmd, 90.0)
                self._write_dummy_jpeg(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            mock_run.side_effect = fake_run

            success, err = extract_video_frame("http://example.test/stream", dest, timeout=90.0)

            self.assertTrue(success)
            self.assertEqual(err, "")
            self.assertTrue(dest.exists())
            self.assertEqual(mock_run.call_count, 2)
            call1, call2 = mock_run.call_args_list
            self.assertEqual(call1.kwargs.get("timeout"), 90.0)
            self.assertEqual(call2.kwargs.get("timeout"), 90.0)
            cmd1 = call1.args[0]
            self.assertNotIn("-seekable", cmd1)
            self.assertLess(cmd1.index("-ss"), cmd1.index("-i"))
            cmd2 = call2.args[0]
            self.assertIn("-seekable", cmd2)
            self.assertEqual(cmd2[cmd2.index("-seekable") + 1], "0")
            self.assertLess(cmd2.index("-ss"), cmd2.index("-i"))

    @patch("subprocess.run")
    def test_extract_video_frame_falls_back_to_sequential_seek_last(self, mock_run):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "output.jpg"

            def fake_run(cmd, **kwargs):
                if "-seekable" in cmd or mock_run.call_count == 1:
                    raise subprocess.TimeoutExpired(cmd, 90.0)
                self._write_dummy_jpeg(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            mock_run.side_effect = fake_run

            success, _err = extract_video_frame("http://example.test/stream", dest, timeout=90.0)

            self.assertTrue(success)
            self.assertEqual(mock_run.call_count, 3)
            cmd3 = mock_run.call_args_list[2].args[0]
            self.assertLess(cmd3.index("-i"), cmd3.index("-ss"))

    @patch("subprocess.run")
    def test_extract_video_frame_every_attempt_timing_out_returns_error(self, mock_run):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "output.jpg"
            mock_run.side_effect = subprocess.TimeoutExpired(["ffmpeg"], 90.0)

            success, err = extract_video_frame("http://example.test/stream", dest, timeout=90.0)
            self.assertFalse(success)
            self.assertEqual(err, "ffmpeg failed to extract a video frame from stream.")
            self.assertFalse(dest.exists())
            self.assertEqual(mock_run.call_count, 3)
            for c in mock_run.call_args_list:
                self.assertEqual(c.kwargs.get("timeout"), 90.0)
            # ffmpeg's placeholder must not survive a failed extraction.
            self.assertEqual(list(Path(tmp_dir).glob(".artwork-gen-*")), [])

    @patch("subprocess.run")
    def test_extract_video_frame_black_image_retry_passes_timeout(self, mock_run):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = Path(tmp_dir) / "output.jpg"

            def fake_run(cmd, **kwargs):
                if mock_run.call_count == 1:
                    # First attempt produces pure black image
                    self._write_dummy_jpeg(cmd[-1], color=(0, 0, 0))
                else:
                    # Retry with offset + 30s produces colorful image
                    self._write_dummy_jpeg(cmd[-1], color=(100, 150, 200))
                return subprocess.CompletedProcess(cmd, 0)

            mock_run.side_effect = fake_run

            success, err = extract_video_frame("http://example.test/stream", dest, timeout=90.0)
            self.assertTrue(success)
            self.assertEqual(err, "")
            self.assertTrue(dest.exists())
            # Fast seek, then retry due to black image
            self.assertEqual(mock_run.call_count, 2)
            call1, call2 = mock_run.call_args_list
            self.assertEqual(call1.kwargs.get("timeout"), 90.0)
            self.assertEqual(call2.kwargs.get("timeout"), 90.0)


if __name__ == "__main__":
    unittest.main()
