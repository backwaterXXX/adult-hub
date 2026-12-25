"""Targeted tests for the read-only fact collector, on synthetic data only.

The collector is the only part of this task that speaks to production, so the tests
pin the two properties the task demands: the declared cover path can never escape
the media base, and a frame directory is only counted when it could be listed.
"""

from hashlib import sha256
import os
from pathlib import Path
import tempfile
from unittest import mock
import unittest

from tools import cover_priority_facts as facts


class ArtworkPathTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="cp2512-facts-"))
        self.addCleanup(lambda: os.removedirs(self.work) if not any(self.work.iterdir()) else None)

    def entry(self, name, body=b"cover", declared=None):
        return {"file_path": name, "artwork_sha256": declared or sha256(body).hexdigest(),
                "image_ref": (declared or sha256(body).hexdigest())[:12], "_body": body}

    def test_a_matching_cover_passes_every_integrity_fact(self):
        media = self.work / "media"
        media.mkdir()
        (media / "cover.jpg").write_bytes(b"cover")
        got = facts.artwork_facts(self.entry("cover.jpg"), media)
        self.assertTrue(got["exists"])
        self.assertTrue(got["sha_matches"])
        self.assertTrue(got["ref_matches"])
        self.assertEqual(got["bytes"], 5)

    def test_altered_bytes_are_drift_not_a_missing_file(self):
        media = self.work / "media2"
        media.mkdir()
        (media / "cover.jpg").write_bytes(b"different")
        got = facts.artwork_facts(self.entry("cover.jpg"), media)
        self.assertTrue(got["exists"])
        self.assertFalse(got["sha_matches"])

    def test_an_escaping_path_is_refused_before_any_read(self):
        media = self.work / "media3"
        media.mkdir()
        for name in ("../outside.jpg", "/etc/hostname", "a/../../b.jpg"):
            with self.subTest(path=name):
                got = facts.artwork_facts(self.entry(name), media)
                self.assertEqual(got["error"], "unsafe_path")
                self.assertFalse(got["exists"])

    def test_a_missing_cover_is_reported_as_missing_not_unsafe(self):
        media = self.work / "media4"
        media.mkdir()
        got = facts.artwork_facts(self.entry("absent.jpg"), media)
        self.assertFalse(got["exists"])
        self.assertNotIn("error", got)


class FrameProbeTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="cp2512-frames-"))
        self.addCleanup(lambda: os.removedirs(self.work) if not any(self.work.iterdir()) else None)

    def test_no_directory_recorded_means_no_frames(self):
        self.assertEqual(facts.probe_frames(None, None),
                         {"probed": True, "present": False, "frame_files": 0, "distinct_moments": 0})

    def test_a_listed_directory_counts_one_moment_per_frame_name(self):
        root = self.work / "frames"
        (root / "job7").mkdir(parents=True)
        for name in ("000001.5.jpg", "000003.0.jpg", "notes.txt"):
            (root / "job7" / name).write_bytes(b"x")
        got = facts.probe_frames("job7", root)
        self.assertEqual((got["probed"], got["present"], got["frame_files"], got["distinct_moments"]),
                         (True, True, 2, 2))

    def test_an_unreadable_directory_is_unknown_and_never_frames(self):
        root = self.work / "locked"
        root.mkdir()
        got = facts.probe_frames("locked", root)
        self.assertFalse(got["probed"])
        self.assertEqual(got["error"], "unreadable")
        self.assertEqual(got["distinct_moments"], 0)

    def test_every_statement_runs_inside_one_verified_read_only_transaction(self):
        captured = []
        original = facts.subprocess.run

        def fake(command, **kwargs):
            captured.append(kwargs["input"])
            return original(["/bin/echo", ""], **{k: v for k, v in kwargs.items() if k != "input"})

        facts.subprocess.run = fake
        try:
            with self.assertRaises(SystemExit):
                facts.run_readonly("SELECT 1")
        finally:
            facts.subprocess.run = original
        script = captured[0]
        self.assertTrue(script.startswith("BEGIN READ ONLY;"))
        self.assertIn("SET LOCAL statement_timeout=", script)
        self.assertIn("SHOW transaction_read_only;", script)
        self.assertTrue(script.rstrip().endswith("ROLLBACK;"))
        self.assertIn("SELECT 1;", script)
        self.assertNotIn("COMMIT", script)

    def test_a_confirmation_other_than_on_aborts_before_any_row_is_parsed(self):
        class Stub:
            returncode, stdout, stderr = 0, "BEGIN\nSET\noff\n1\nROLLBACK\n", ""

        with mock.patch.object(facts.subprocess, "run", return_value=Stub()):
            with self.assertRaises(SystemExit):
                facts.run_readonly("SELECT 1")

