"""Offline tests for the SHADOW pre-pilot poster triage tool (synthetic images only)."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tools.preview_artwork_face_quality as preview
from tools.preview_artwork_face_quality import (
    Candidate,
    analyze,
    classify_faces,
    faces_are_ambiguous,
    load_manifest_lines,
    main,
    select_candidates,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "tools" / "preview_artwork_face_quality.py"


def _run_cli(*args, env=None):
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *(str(arg) for arg in args)],
        cwd=REPO_ROOT, capture_output=True, text=True, env=run_env, check=False,
    )


def _jpeg_bytes(width: int, height: int, seed: int = 1) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (width, height), (seed % 256, (seed * 7) % 256, (seed * 13) % 256))
    image.putpixel((0, 0), (250, 5, 245))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


class FakeDetector:
    """Duck-typed stand-in for YunetDetector returning canned boxes per image bytes."""

    def __init__(self, faces_by_sha=None, always_raise=False):
        self.faces_by_sha = faces_by_sha or {}
        self.always_raise = always_raise
        self.calls = []

    def detect(self, image_bytes: bytes):
        self.calls.append(hashlib.sha256(image_bytes).hexdigest())
        if self.always_raise:
            raise RuntimeError("model exploded")
        return self.faces_by_sha.get(hashlib.sha256(image_bytes).hexdigest(), [])


def _face(side: int, x: int = 0, y: int = 0):
    return (x, y, side, side, 0.95)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base = self.root / "media"
        self.base.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def write(self, rel: str, data: bytes) -> Path:
        path = self.base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def record(self, rel: str, data: bytes, *, video_key="film-a", source="telegram_preview",
               width=None, height=None, sha="keep", **overrides):
        image_bytes = data
        measured = hashlib.sha256(image_bytes).hexdigest()
        if width is None or height is None:
            from PIL import Image
            with Image.open(io.BytesIO(image_bytes)) as image:
                width, height = image.size
        declared_sha = measured if sha == "keep" else sha
        record = {
            "video_key": video_key,
            "file_path": rel,
            "artwork_source": source,
            "artwork_sha256": declared_sha,
            "artwork_width": width,
            "artwork_height": height,
            "has_cast": False,
            "has_video_face_decision": False,
        }
        record.update(overrides)
        return record

    def manifest(self, records, name: str = "m.jsonl") -> Path:
        path = self.root / name
        path.write_text("".join(json.dumps(record) + "\n" for record in records),
                        encoding="utf-8")
        return path


class GateTests(Base):
    def test_only_confirmed_preview_without_flags_qualifies(self):
        big = _jpeg_bytes(1280, 720, 1)
        self.write("a.jpg", big)
        records = [
            self.record("a.jpg", big),
            self.record("a.jpg", big, video_key="film-b", source="unknown"),
            self.record("a.jpg", big, video_key="film-c", source="generated_frame"),
            self.record("a.jpg", big, video_key="film-d", source="scene_poster"),
            self.record("a.jpg", big, video_key="film-e", source="telegram_proxy"),
            self.record("a.jpg", big, video_key="film-f", has_cast=True),
            self.record("a.jpg", big, video_key="film-g", has_video_face_decision=True),
            self.record("a.jpg", big, video_key="film-h", has_cast=None),
            self.record("a.jpg", big, video_key="film-i", has_cast="false"),
            self.record("a.jpg", big, video_key="film-j"),
            self.record("a.jpg", big, video_key="film-k", has_video_face_decision=0),
        ]
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        self.assertEqual(selection["exclusions"]["source_not_confirmed_preview"], 3)
        self.assertEqual(selection["exclusions"]["source_historical_proxy"], 1)
        self.assertEqual(selection["exclusions"]["cast_flag_unconfirmed"], 3)
        self.assertEqual(selection["exclusions"]["video_decision_flag_unconfirmed"], 2)
        self.assertEqual(selection["unique"][0].video_key, "film-a")
        # The identical bytes under a second qualified film would dedup, not double-count.

    def test_missing_or_wrong_typed_fields_are_invalid_not_absent_flags(self):
        big = _jpeg_bytes(1000, 600, 2)
        self.write("b.jpg", big)
        sha = hashlib.sha256(big).hexdigest()
        cases = [
            ("no source key", {k: v for k, v in self.record("b.jpg", big).items()
                               if k != "artwork_source"}, "source_not_confirmed_preview"),
            ("bad sha type", self.record("b.jpg", big, artwork_sha256=123), "invalid_record"),
            ("bad width", self.record("b.jpg", big, artwork_width="1000"), "invalid_record"),
            ("null dims", self.record("b.jpg", big, artwork_width=None, artwork_height=None),
             "invalid_record"),
            ("bad video key", self.record("b.jpg", big, video_key=42), "invalid_record"),
            ("non dict", "not-an-object", "invalid_record"),
        ]
        for name, record, stage in cases:
            with self.subTest(name=name):
                selection = select_candidates([record], self.base, max_file_bytes=2 ** 23,
                                              max_pixels=20_000_000, max_side=8192)
                self.assertEqual(selection["exclusions"][stage], 1, name)
                self.assertEqual(selection["unique"], [])
        self.assertTrue(sha)

    def test_path_gates_reject_unsafe_missing_and_symlinked_targets(self):
        big = _jpeg_bytes(960, 540, 3)
        self.write("ok.jpg", big)
        outside = self.root / "outside.jpg"
        outside.write_bytes(big)
        link = self.base / "link.jpg"
        link.symlink_to(outside)
        hidden = self.base / "dir"
        hidden.mkdir()
        (hidden / "inner.jpg").symlink_to(outside)

        records = [
            self.record("/etc/absolute.jpg", big),
            self.record("../escape.jpg", big),
            self.record("missing.jpg", big),
            self.record("link.jpg", big),
            self.record("dir/inner.jpg", big),
        ]
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        # absolute, parent-escape and both symlink forms are refused as unsafe paths
        self.assertEqual(selection["exclusions"]["unsafe_path"], 4)
        self.assertEqual(selection["exclusions"]["file_missing"], 1)
        self.assertEqual(selection["unique"], [])

        good = select_candidates([self.record("./ok.jpg", big)], self.base,
                                 max_file_bytes=2 ** 23, max_pixels=20_000_000, max_side=8192)
        self.assertEqual(len(good["unique"]), 1)

    def test_corrupt_oversize_and_hash_mismatch_are_separate_counters(self):
        good = _jpeg_bytes(960, 540, 4)
        self.write("good.jpg", good)
        corrupt = b"\xff\xd8\xff\xe0not really a jpeg"
        self.write("corrupt.jpg", corrupt)

        ok_records = [self.record("good.jpg", good),
                      self.record("corrupt.jpg", corrupt, width=960, height=540,
                                  artwork_sha256=hashlib.sha256(corrupt).hexdigest(),
                                  artwork_width=960, artwork_height=540)]
        selection = select_candidates(ok_records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        self.assertEqual(selection["exclusions"]["undecodable_image"], 1)
        self.assertEqual(len(selection["unique"]), 1)

        tight = select_candidates([self.record("good.jpg", good)], self.base,
                                  max_file_bytes=32, max_pixels=20_000_000, max_side=8192)
        self.assertEqual(tight["exclusions"]["file_too_large"], 1)

        mismatch = select_candidates([self.record("good.jpg", good, artwork_sha256="0" * 64)],
                                     self.base, max_file_bytes=2 ** 23,
                                     max_pixels=20_000_000, max_side=8192)
        self.assertEqual(mismatch["exclusions"]["sha_mismatch"], 1)

    def test_dimensions_mismatch_and_missing_declared_sha(self):
        image = _jpeg_bytes(960, 540, 6)
        self.write("dims.jpg", image)
        records = [
            self.record("dims.jpg", image, artwork_width=640, artwork_height=360),
            self.record("dims.jpg", image, sha=None),
        ]
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        self.assertEqual(selection["exclusions"]["dimensions_mismatch"], 1)
        self.assertEqual(selection["exclusions"]["sha_not_declared"], 1)
        self.assertEqual(selection["unique"], [])

    def test_pixel_and_side_limits(self):
        wide = _jpeg_bytes(5000, 1, 7)
        self.write("wide.jpg", wide)
        many = _jpeg_bytes(5000, 5000, 8)  # 25 M pixels
        self.write("many.jpg", many)
        side_cut = select_candidates([self.record("wide.jpg", wide)], self.base,
                                     max_file_bytes=2 ** 23, max_pixels=20_000_000,
                                     max_side=4096)
        self.assertEqual(side_cut["exclusions"]["side_too_large"], 1)
        pixel_cut = select_candidates([self.record("many.jpg", many)], self.base,
                                      max_file_bytes=2 ** 23, max_pixels=20_000_000,
                                      max_side=8192)
        self.assertEqual(pixel_cut["exclusions"]["pixel_limit_exceeded"], 1)


class RejectionDiagnosticsTests(Base):
    """Root-cause counters: source rejections must not hide inside invalid_record."""

    def _select(self, records):
        return select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                 max_pixels=20_000_000, max_side=8192)

    def test_legacy_unmeasured_rows_reject_on_source_not_shape(self):
        big = _jpeg_bytes(1280, 720, 5)
        self.write("legacy.jpg", big)
        unmeasured = {
            "video_key": "film-legacy", "file_path": "legacy.jpg",
            "artwork_source": "unknown", "artwork_sha256": None,
            "artwork_width": None, "artwork_height": None,
            "has_cast": False, "has_video_face_decision": False,
        }
        other_labels = self.record("legacy.jpg", big, video_key="film-b",
                                   artwork_width=None, artwork_height=None,
                                   source="scene_poster")
        weird = self.record("legacy.jpg", big, video_key="film-c", source="some-label")
        missing_key = {k: v for k, v in self.record("legacy.jpg", big,
                                                    video_key="film-d").items()
                       if k != "artwork_source"}
        selection = self._select([unmeasured, other_labels, weird, missing_key])
        self.assertEqual(selection["exclusions"]["invalid_record"], 0)
        self.assertEqual(selection["exclusions"]["source_not_confirmed_preview"], 4)
        by_label = selection["diagnostics"]["unconfirmed_source_by_label"]
        self.assertEqual(by_label["unknown"], 1)
        self.assertEqual(by_label["scene_poster"], 1)
        self.assertEqual(by_label["other_label"], 1)
        self.assertEqual(by_label["missing_or_invalid_label"], 1)
        self.assertEqual(sum(by_label.values()), 4)

    def test_confirmed_preview_missing_measurements_stays_invalid_and_flagged(self):
        big = _jpeg_bytes(1000, 600, 6)
        self.write("c.jpg", big)
        record = self.record("c.jpg", big, artwork_width=None, artwork_height=None)
        selection = self._select([record, "not-an-object"])
        self.assertEqual(selection["exclusions"]["invalid_record"], 2)
        diagnostics = selection["diagnostics"]
        self.assertEqual(diagnostics["confirmed_preview_invalid_shape"], 1)
        self.assertEqual(diagnostics["non_object_records"], 1)
        self.assertEqual(sum(diagnostics["unconfirmed_source_by_label"].values()), 0)

    def test_historical_proxy_and_flag_and_below_floor_diagnostics(self):
        big = _jpeg_bytes(1280, 720, 7)
        small = _jpeg_bytes(320, 180, 8)
        self.write("p.jpg", big)
        self.write("s.jpg", small)
        records = [
            self.record("p.jpg", big, video_key="film-h", source="telegram_proxy"),
            self.record("p.jpg", big, video_key="film-c", has_cast=True),
            self.record("p.jpg", big, video_key="film-v",
                        has_video_face_decision="false"),
            self.record("s.jpg", small, video_key="film-s"),
        ]
        selection = self._select(records)
        diagnostics = selection["diagnostics"]
        self.assertEqual(selection["exclusions"]["source_historical_proxy"], 1)
        self.assertEqual(diagnostics["flag_rejections_confirmed_preview"],
                         {"cast": 1, "video_face_decision": 1})
        self.assertEqual(selection["buckets"]["lt_480"], 1)
        self.assertEqual(selection["qualifying_records"], 0)
        report = analyze(records, self.base, mode="validate-only")
        rejection_report = report["rejection_diagnostics"]
        self.assertEqual(rejection_report["historical_proxy_label"], 1)
        self.assertEqual(rejection_report["verified_preview_below_resolution_floor"], 1)
        self.assertTrue(report["totals_consistent"])

    def test_report_never_echoes_raw_source_values(self):
        big = _jpeg_bytes(960, 540, 9)
        self.write("z.jpg", big)
        secret = "secret-label-xyz"
        report = analyze([self.record("z.jpg", big, source=secret)], self.base,
                         mode="validate-only")
        rendered = json.dumps(report, sort_keys=True)
        self.assertNotIn(secret, rendered)
        self.assertEqual(
            report["rejection_diagnostics"]["unconfirmed_source_by_label"]["other_label"],
            1)


class BucketAndDedupTests(Base):
    def test_longer_side_bucket_boundaries_and_lt480_skip(self):
        small = _jpeg_bytes(479, 100, 9)
        mid = _jpeg_bytes(480, 100, 10)
        mid_top = _jpeg_bytes(959, 100, 11)
        high = _jpeg_bytes(960, 100, 12)
        portrait = _jpeg_bytes(100, 320, 13)  # long side 320 -> skipped, not 100
        for rel, data in [("s.jpg", small), ("m.jpg", mid), ("t.jpg", mid_top),
                          ("h.jpg", high), ("p.jpg", portrait)]:
            self.write(rel, data)
        records = [self.record(rel, data, video_key=f"film-{i}")
                   for i, (rel, data) in enumerate(
                       [("s.jpg", small), ("m.jpg", mid), ("t.jpg", mid_top),
                        ("h.jpg", high), ("p.jpg", portrait)])]
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        self.assertEqual(selection["buckets"], {"lt_480": 2, "480_959": 2, "ge_960": 1})
        self.assertEqual({c.bucket for c in selection["unique"]}, {"480_959", "ge_960"})

    def test_180x320_poster_uses_longer_side_and_buckets_below_480(self):
        poster = _jpeg_bytes(180, 320, 24)
        self.write("poster.jpg", poster)
        selection = select_candidates([self.record("poster.jpg", poster)], self.base,
                                      max_file_bytes=2 ** 23, max_pixels=20_000_000,
                                      max_side=8192)
        self.assertEqual(selection["buckets"], {"lt_480": 1, "480_959": 0, "ge_960": 0})
        self.assertEqual(selection["unique"], [])

    def test_dedup_counts_records_films_and_images_separately(self):
        shared = _jpeg_bytes(1280, 720, 14)
        self.write("f1.jpg", shared)
        self.write("f2.jpg", shared)
        self.write("f3.jpg", shared)
        records = [self.record(rel, shared, video_key=f"film-{n}")
                   for n, rel in enumerate(("f1.jpg", "f2.jpg", "f3.jpg"), start=1)]
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        self.assertEqual(len(selection["unique"]), 1)
        self.assertEqual(selection["duplicate_records"], 2)
        self.assertEqual(selection["duplicate_films"], 2)
        self.assertEqual(selection["shared_image_groups"], 1)
        self.assertEqual(selection["records_on_shared_images"], 3)

    def test_ordering_is_high_first_then_key_and_cap_cut_is_deterministic(self):
        mid = _jpeg_bytes(900, 500, 15)
        high = _jpeg_bytes(1920, 1080, 16)
        self.write("mid.jpg", mid)
        self.write("high.jpg", high)
        records = [
            self.record("mid.jpg", mid, video_key="zeta"),
            self.record("high.jpg", high, video_key="alpha"),
            self.record("high.jpg", high, video_key="beta"),
        ]
        # alpha+beta share the high image; zeta has a distinct mid image.
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        ordered = [c.video_key for c in selection["unique"]]
        self.assertEqual(ordered, ["alpha", "zeta"])  # ge_960 group first, then (key) order

        detector = FakeDetector({hashlib.sha256(high).hexdigest(): [_face(200)],
                                 hashlib.sha256(mid).hexdigest(): [_face(200)]})
        first = analyze(records, self.base, detector=detector, max_detections=1)
        second = analyze(records, self.base, detector=FakeDetector(
            {hashlib.sha256(high).hexdigest(): [_face(200)],
             hashlib.sha256(mid).hexdigest(): [_face(200)]}), max_detections=1)
        # Timing is the only field allowed to vary between identical runs.
        self.assertIn("timing", first)
        self.assertIn("timing", second)
        first.pop("timing")
        second.pop("timing")
        self.assertEqual(first, second)
        self.assertEqual(first["analysis"]["buckets_sent_to_detector"],
                         {"480_959": 0, "ge_960": 1})
        self.assertEqual(first["analysis"]["skipped_by_cap"], 1)
        self.assertTrue(first["totals_consistent"])


class FaceRuleTests(Base):
    def test_face_side_is_smaller_box_edge(self):
        boxes = [(0, 0, 300, 50, 0.9)]  # min side 50 < 64
        self.assertEqual(classify_faces(boxes), "below_min_side")

    def test_minimum_side_boundary_63_and_64(self):
        self.assertEqual(classify_faces([_face(63)]), "below_min_side")
        self.assertEqual(classify_faces([_face(64)]), "useful")

    def test_ambiguity_boundary_at_nine_tenths(self):
        # second == 0.9 * largest is ambiguous (>= ratio); just below is not.
        self.assertTrue(faces_are_ambiguous([_face(100), _face(90)]))
        self.assertFalse(faces_are_ambiguous([_face(100), _face(89)]))
        self.assertEqual(classify_faces([_face(100), _face(90)]), "ambiguous")
        self.assertEqual(classify_faces([_face(100), _face(89)]), "useful")
        self.assertEqual(classify_faces([]), "zero_faces")

    def test_detector_errors_separate_from_negative_results(self):
        high = _jpeg_bytes(1000, 700, 17)
        self.write("e.jpg", high)
        records = [self.record("e.jpg", high)]
        crashing = analyze(records, self.base, detector=FakeDetector(always_raise=True))
        self.assertEqual(crashing["detection"]["detector_errors"], 1)
        self.assertEqual(crashing["detection"]["zero_faces"], 0)
        self.assertEqual(crashing["detection"]["useful_images"], 0)
        self.assertEqual(crashing["analysis"]["detector_calls"], 1)

        empty = analyze(records, self.base, detector=FakeDetector({}))
        self.assertEqual(empty["detection"]["detector_errors"], 0)
        self.assertEqual(empty["detection"]["zero_faces"], 1)
        self.assertEqual(empty["detection"]["face_count_distribution"],
                         {"0": 1, "1": 0, "2_plus": 0})

    def test_shared_useful_image_is_reported_once_not_per_film(self):
        shared = _jpeg_bytes(1280, 720, 18)
        sha = hashlib.sha256(shared).hexdigest()
        self.write("s1.jpg", shared)
        self.write("s2.jpg", shared)
        records = [self.record("s1.jpg", shared, video_key="film-1"),
                   self.record("s2.jpg", shared, video_key="film-2")]
        report = analyze(records, self.base,
                         detector=FakeDetector({sha: [_face(300)]}))
        self.assertEqual(report["analysis"]["detector_calls"], 1)
        self.assertEqual(report["detection"]["useful_images"], 1)
        self.assertEqual(report["detection"]["useful_on_shared_images"], 1)
        self.assertTrue(report["totals_consistent"])


class ReportShapeTests(Base):
    def test_output_carries_no_identifiers_hashes_or_paths(self):
        image = _jpeg_bytes(1280, 720, 19)
        sha = hashlib.sha256(image).hexdigest()
        self.write("secret-name.jpg", image)
        report = analyze([self.record("secret-name.jpg", image, video_key="film-xyz",
                                      artwork_sha256=sha)],
                         self.base, detector=FakeDetector({sha: [_face(100)]}))
        text = json.dumps(report)
        self.assertNotIn("secret-name", text)
        self.assertNotIn("film-xyz", text)
        self.assertNotIn(sha, text)
        self.assertTrue(report["totals_consistent"])

    def test_totals_partition_every_record(self):
        good = _jpeg_bytes(1280, 720, 20)
        small = _jpeg_bytes(200, 200, 21)
        self.write("good.jpg", good)
        self.write("small.jpg", small)
        records = [
            self.record("good.jpg", good, video_key="g"),
            self.record("small.jpg", small, video_key="s"),
            self.record("good.jpg", good, video_key="bad", source="unknown"),
            "junk",
        ]
        sha = hashlib.sha256(good).hexdigest()
        report = analyze(records, self.base, detector=FakeDetector({sha: []}))
        self.assertEqual(report["manifest"]["records_total"], 4)
        self.assertEqual(sum(report["exclusions"].values()) + sum(report["verified_buckets"].values()), 4)
        self.assertEqual(report["verified_buckets"], {"lt_480": 1, "480_959": 0, "ge_960": 1})
        self.assertEqual(report["dedup"]["unique_images"], 1)

    def test_validate_only_mode_never_calls_detector(self):
        image = _jpeg_bytes(1280, 720, 22)
        sha = hashlib.sha256(image).hexdigest()
        self.write("v.jpg", image)
        detector = FakeDetector({sha: [_face(200)]})
        report = analyze([self.record("v.jpg", image)], self.base,
                         detector=detector, mode="validate-only")
        self.assertEqual(detector.calls, [])
        self.assertEqual(report["analysis"]["detector_calls"], 0)
        self.assertIsNone(report["detection"])
        self.assertEqual(report["analysis"]["skipped_by_cap"], 1)
        self.assertTrue(report["totals_consistent"])


class CliTests(Base):
    def test_load_manifest_counts_malformed_lines(self):
        path = self.root / "m.jsonl"
        path.write_text('{"a": 1}\nnot json\n\n{"b": 2}\n', encoding="utf-8")
        records, malformed = load_manifest_lines(path)
        self.assertEqual(len(records), 2)
        self.assertEqual(malformed, 1)

    def test_missing_model_fails_loudly_in_detection_mode(self):
        path = self.root / "m.jsonl"
        path.write_text("", encoding="utf-8")
        import contextlib

        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--manifest", str(path), "--base-dir", str(self.base),
                         "--mode", "detection"])
        self.assertEqual(code, 2)
        payload = json.loads(err.getvalue())
        self.assertIn("validate-only", payload["error"])

    def test_cli_validate_only_prints_one_json(self):
        image = _jpeg_bytes(1280, 720, 23)
        self.write("c.jpg", image)
        record = self.record("c.jpg", image)
        manifest = self.root / "m.jsonl"
        manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
        import contextlib

        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = main(["--manifest", str(manifest), "--base-dir", str(self.base),
                         "--mode", "validate-only"])
        self.assertEqual(code, 0)
        payload = json.loads(stream.getvalue())
        self.assertEqual(payload["mode"], "validate-only")
        self.assertEqual(payload["manifest"]["records_verified"], 1)
        self.assertEqual(payload["timing"]["detector"]["wall"]["calls"], 0)


class LimitAndConfigTests(Base):
    def test_analyze_rejects_negative_max_detections_before_reading(self):
        image = _jpeg_bytes(960, 540, 30)
        self.write("a.jpg", image)
        detector = FakeDetector()
        for cap in (-1, -5):
            with self.subTest(cap=cap):
                with mock.patch.object(preview, "_read_verified_bytes",
                                       side_effect=AssertionError("image read attempted")):
                    with self.assertRaises(ValueError):
                        analyze([self.record("a.jpg", image)], self.base,
                                detector=detector, max_detections=cap)
                self.assertEqual(detector.calls, [])

    def test_max_detections_zero_one_equal_and_above_unique_count(self):
        images = [_jpeg_bytes(960, 540, seed) for seed in (31, 32, 33)]
        records = []
        for index, image in enumerate(images):
            rel = f"c{index}.jpg"
            self.write(rel, image)
            records.append(self.record(rel, image, video_key=f"film-{index}"))
        faces = {hashlib.sha256(image).hexdigest(): [_face(200)] for image in images}
        cases = {0: (0, 3), 1: (1, 2), 3: (3, 0), 5: (3, 0)}
        for cap, (expected_calls, expected_deferred) in cases.items():
            with self.subTest(cap=cap):
                detector = FakeDetector(faces)
                report = analyze(records, self.base, detector=detector,
                                 max_detections=cap)
                self.assertEqual(len(detector.calls), expected_calls)
                self.assertEqual(report["analysis"]["detector_calls"], expected_calls)
                self.assertEqual(report["analysis"]["skipped_by_cap"], expected_deferred)
                self.assertEqual(
                    sum(report["analysis"]["buckets_sent_to_detector"].values()),
                    expected_calls)
                self.assertEqual(report["detection"]["useful_images"], expected_calls)
                self.assertTrue(report["totals_consistent"])

    def test_cli_rejects_negative_max_detections_in_both_modes(self):
        image = _jpeg_bytes(960, 540, 36)
        self.write("i.jpg", image)
        manifest = self.manifest([self.record("i.jpg", image)])
        for mode in ("detection", "validate-only"):
            with self.subTest(mode=mode):
                result = _run_cli("--manifest", manifest, "--base-dir", self.base,
                                  "--mode", mode, "--max-detections", "-1")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
                payload = json.loads(result.stderr)
                self.assertIn("max-detections", payload["error"])
                self.assertNotIn("validate-only", payload["error"])

    def test_detection_without_detector_fails_before_analysis_even_when_empty(self):
        image = _jpeg_bytes(960, 540, 34)
        for records in ([], [self.record("never-read.jpg", image)]):
            with self.subTest(record_count=len(records)):
                with mock.patch.object(preview, "_read_verified_bytes",
                                       side_effect=AssertionError("image read attempted")):
                    with self.assertRaises(ValueError) as caught:
                        analyze(records, self.base)
                self.assertIn("detector", str(caught.exception).lower())

    def test_validate_only_runs_without_detector(self):
        image = _jpeg_bytes(1280, 720, 35)
        self.write("v.jpg", image)
        report = analyze([self.record("v.jpg", image)], self.base,
                         mode="validate-only", detector=None)
        self.assertEqual(report["analysis"]["detector_calls"], 0)
        self.assertIsNone(report["detection"])
        self.assertTrue(report["totals_consistent"])
        empty = analyze([], self.base, mode="validate-only", detector=None)
        self.assertEqual(empty["manifest"]["records_total"], 0)
        self.assertTrue(empty["totals_consistent"])


class ManifestAndModelErrorTests(Base):
    def test_cli_invalid_utf8_after_valid_line_is_controlled_json_error(self):
        secret_key = "film-secret-utf8-xyz"
        secret_rel = "secret-utf8-file.jpg"
        image = _jpeg_bytes(960, 540, 37)
        self.write(secret_rel, image)
        valid = json.dumps(self.record(secret_rel, image, video_key=secret_key)).encode("utf-8")
        manifest = self.root / "bad-utf8.jsonl"
        manifest.write_bytes(valid + b"\n" + b'{"video_key":"after-valid",\xff\xfe\x00\n')
        result = _run_cli("--manifest", manifest, "--base-dir", self.base,
                          "--mode", "validate-only")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        payload = json.loads(result.stderr)
        self.assertIn("error", payload)
        for leaked in (secret_key, secret_rel, "after-valid", str(manifest), str(self.base)):
            self.assertNotIn(leaked, result.stderr)

    def test_model_file_errors_do_not_leak_path(self):
        model = self.root / "secret-model-name.onnx"
        model.write_bytes(b"fake model")
        manifest = self.manifest([], name="empty.jsonl")
        original_open = Path.open

        def guarded_open(path_self, *args, **kwargs):
            if path_self == model:
                raise PermissionError(13, "Permission denied", str(model))
            return original_open(path_self, *args, **kwargs)

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(Path, "open", guarded_open), \
                mock.patch.dict(os.environ, {"FACE_DETECTOR_SHA256": "a" * 64}), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--manifest", str(manifest), "--base-dir", str(self.base),
                         "--mode", "detection", "--model", str(model)])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertNotIn("secret-model-name", stderr.getvalue())
        self.assertNotIn(str(model), stderr.getvalue())
        self.assertIn("error", json.loads(stderr.getvalue()))

    def test_cli_raw_cv2_errors_do_not_leak_model_path(self):
        model = self.root / "secret-onnx-model.onnx"
        model.write_bytes(b"fake model")
        manifest = self.manifest([], name="empty.jsonl")
        cases = {
            "create_raises": (
                "class FaceDetectorYN:\n"
                "    @staticmethod\n"
                "    def create(*args, **kwargs):\n"
                f"        raise RuntimeError('raw OpenCV failure loading {model}')\n"
            ),
            "import_raises": f"raise OSError('raw cv2 import failure {model}')\n",
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                fake_site = self.root / f"fake_site_{name}"
                fake_site.mkdir()
                (fake_site / "cv2.py").write_text(source, encoding="utf-8")
                result = _run_cli("--manifest", manifest, "--base-dir", self.base,
                                  "--mode", "detection", "--model", model,
                                  env={"PYTHONPATH": str(fake_site),
                                       "FACE_DETECTOR_SHA256": ""})
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("secret-onnx-model", result.stderr)
                self.assertNotIn("raw OpenCV failure", result.stderr)
                self.assertNotIn("raw cv2 import failure", result.stderr)
                self.assertIn("error", json.loads(result.stderr))

    def test_cli_detection_prints_json_with_fake_cv2_module(self):
        image = _jpeg_bytes(1280, 720, 70)
        self.write("cli.jpg", image)
        manifest = self.manifest([self.record("cli.jpg", image, video_key="film-cli")])
        model = self.root / "model.onnx"
        model.write_bytes(b"fake model")
        fake_site = self.root / "fake_site_ok"
        fake_site.mkdir()
        (fake_site / "cv2.py").write_text(
            "class FaceDetectorYN:\n"
            "    @staticmethod\n"
            "    def create(*args, **kwargs):\n"
            "        return FaceDetectorYN()\n"
            "    def setInputSize(self, size):\n"
            "        self.size = size\n"
            "    def detect(self, image):\n"
            "        return 1, None\n",
            encoding="utf-8",
        )
        cases = {0: (0, 1, 0), 1: (1, 0, 1), 5: (1, 0, 1)}
        for cap, (calls, skipped, zero_faces) in cases.items():
            with self.subTest(cap=cap):
                result = _run_cli("--manifest", manifest, "--base-dir", self.base,
                                  "--mode", "detection", "--model", model,
                                  "--max-detections", str(cap),
                                  env={"PYTHONPATH": str(fake_site),
                                       "FACE_DETECTOR_SHA256": ""})
                self.assertEqual(result.returncode, 0)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["mode"], "detection")
                self.assertEqual(payload["analysis"]["detector_calls"], calls)
                self.assertEqual(payload["analysis"]["skipped_by_cap"], skipped)
                self.assertEqual(payload["detection"]["zero_faces"], zero_faces)
                self.assertTrue(payload["totals_consistent"])
                self.assertNotIn("film-cli", result.stdout)
                self.assertNotIn("cli.jpg", result.stdout)


class _ReadTracker:
    """Patch Path.read_bytes and track liveness of returned byte buffers."""

    def __init__(self):
        self.alive = set()
        self.token = 0
        self.reads = 0
        self.alive_before_read = []
        self._original = Path.read_bytes

    def __enter__(self):
        tracker = self

        class TrackedBytes(bytes):
            def __del__(self):
                tracker.alive.discard(getattr(self, "token", None))

        def read_bytes(path_self):
            tracker.alive_before_read.append(len(tracker.alive))
            raw = tracker._original(path_self)
            tracked = TrackedBytes(raw)
            tracked.token = tracker.token
            tracker.token += 1
            tracker.alive.add(tracked.token)
            tracker.reads += 1
            return tracked

        self._patch = mock.patch.object(Path, "read_bytes", read_bytes)
        self._patch.start()
        return self

    def __exit__(self, *exc_info):
        self._patch.stop()
        return False


class MemoryAndRevalidationTests(Base):
    def analyze_with_mutation(self, records, detector, mutate, **kwargs):
        original = preview.select_candidates

        def selecting(*args, **call_kwargs):
            selection = original(*args, **call_kwargs)
            mutate(selection)
            return selection

        with mock.patch.object(preview, "select_candidates", side_effect=selecting):
            return analyze(records, self.base, detector=detector, **kwargs)

    def swap_second_with_symlink(self, outside: Path):
        target = self.base / "second.jpg"
        target.unlink(missing_ok=True)
        target.symlink_to(outside)

    def test_validate_only_releases_buffers_after_each_record(self):
        records = []
        for index, seed in enumerate(range(40, 44)):
            image = _jpeg_bytes(960, 540, seed)
            rel = f"v{index}.jpg"
            self.write(rel, image)
            records.append(self.record(rel, image, video_key=f"film-{index}"))
        with _ReadTracker() as tracker:
            report = analyze(records, self.base, mode="validate-only")
        self.assertEqual(tracker.reads, len(records))
        self.assertEqual(tracker.alive_before_read, [0] * len(records))
        self.assertEqual(tracker.alive, set())
        self.assertEqual(report["manifest"]["records_verified"], len(records))
        field_names = {field.name for field in dataclasses.fields(Candidate)}
        self.assertNotIn("data", field_names)

    def test_detection_reopens_one_image_at_a_time_after_selection(self):
        images = []
        records = []
        for index, seed in enumerate(range(45, 48)):
            image = _jpeg_bytes(1000, 700, seed)
            rel = f"d{index}.jpg"
            self.write(rel, image)
            images.append(image)
            records.append(self.record(rel, image, video_key=f"film-{index}"))
        faces = {hashlib.sha256(image).hexdigest(): [_face(200)] for image in images}
        observed = []
        with _ReadTracker() as tracker:
            class LivenessDetector(FakeDetector):
                def detect(self, image_bytes):
                    observed.append((frozenset(tracker.alive), image_bytes.token))
                    return super().detect(image_bytes)

            detector = LivenessDetector(faces)
            report = analyze(records, self.base, detector=detector)
        self.assertEqual(tracker.reads, 2 * len(records))
        self.assertEqual(len(observed), len(records))
        self.assertEqual(observed, [({token}, token) for _, token in observed])
        self.assertEqual(tracker.alive_before_read, [0] * (2 * len(records)))
        self.assertEqual(tracker.alive, set())
        self.assertEqual(report["analysis"]["detector_calls"], len(records))
        self.assertEqual(report["detection"]["useful_images"], len(records))
        self.assertTrue(report["totals_consistent"])

    def test_changed_or_removed_file_between_stages_is_an_error_not_other_data(self):
        first = _jpeg_bytes(1280, 720, 50)
        second = _jpeg_bytes(1280, 720, 51)
        replacement = _jpeg_bytes(640, 480, 52)
        self.write("first.jpg", first)
        self.write("second.jpg", second)
        outside = self.root / "outside.jpg"
        outside.write_bytes(replacement)
        records = [self.record("first.jpg", first, video_key="a"),
                   self.record("second.jpg", second, video_key="b")]
        faces = {hashlib.sha256(image).hexdigest(): [_face(200)]
                 for image in (first, second, replacement)}
        max_file_bytes = 200_000

        def write_second(data):
            target = self.base / "second.jpg"
            if target.is_symlink():
                target.unlink()
            target.write_bytes(data)

        mutations = {
            "deleted": lambda selection: (self.base / "second.jpg").unlink(),
            "replaced": lambda selection: write_second(replacement),
            "corrupted": lambda selection: write_second(b"truncated-image"),
            "symlinked": lambda selection: self.swap_second_with_symlink(outside),
            "oversized": lambda selection: write_second(b"\x00" * (max_file_bytes + 1)),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                for rel in ("first.jpg", "second.jpg"):
                    target = self.base / rel
                    if target.is_symlink():
                        target.unlink()
                self.write("first.jpg", first)
                self.write("second.jpg", second)
                detector = FakeDetector(faces)
                report = self.analyze_with_mutation(records, detector, mutate,
                                                    max_file_bytes=max_file_bytes)
                self.assertEqual(detector.calls, [hashlib.sha256(first).hexdigest()])
                self.assertEqual(report["detection"]["detector_errors"], 1)
                self.assertEqual(report["detection"]["useful_images"], 1)
                self.assertEqual(report["detection"]["zero_faces"], 0)
                self.assertEqual(report["analysis"]["detector_calls"], 1)
                self.assertEqual(
                    sum(report["analysis"]["buckets_sent_to_detector"].values()), 1)
                self.assertTrue(report["totals_consistent"])

    def test_revalidation_failure_respects_cap_without_falling_through(self):
        first = _jpeg_bytes(1280, 720, 53)
        second = _jpeg_bytes(1280, 720, 54)
        self.write("a.jpg", first)
        self.write("b.jpg", second)
        records = [self.record("a.jpg", first, video_key="alpha"),
                   self.record("b.jpg", second, video_key="beta")]
        faces = {hashlib.sha256(image).hexdigest(): [_face(200)]
                 for image in (first, second)}
        detector = FakeDetector(faces)
        report = self.analyze_with_mutation(
            records, detector,
            lambda selection: (self.base / "a.jpg").unlink(), max_detections=1)
        self.assertEqual(detector.calls, [])
        self.assertEqual(report["analysis"]["detector_calls"], 0)
        self.assertEqual(report["analysis"]["skipped_by_cap"], 1)
        self.assertEqual(report["analysis"]["buckets_sent_to_detector"],
                         {"480_959": 0, "ge_960": 0})
        self.assertEqual(report["detection"]["detector_errors"], 1)
        self.assertEqual(report["detection"]["zero_faces"], 0)
        self.assertTrue(report["totals_consistent"])

    def test_reversed_manifest_order_is_deterministic(self):
        shared = _jpeg_bytes(1280, 720, 60)
        other = _jpeg_bytes(900, 500, 61)
        high = _jpeg_bytes(1920, 1080, 62)
        self.write("a.jpg", shared)
        self.write("b.jpg", shared)
        self.write("c.jpg", other)
        self.write("d.jpg", high)
        records = [
            self.record("a.jpg", shared, video_key="film-b"),
            self.record("b.jpg", shared, video_key="film-a"),
            self.record("a.jpg", shared, video_key="film-e"),
            self.record("c.jpg", other, video_key="film-c"),
            self.record("d.jpg", high, video_key="film-d"),
        ]
        faces = {hashlib.sha256(image).hexdigest(): [_face(200)]
                 for image in (shared, other, high)}
        forward_detector = FakeDetector(faces)
        forward = analyze(records, self.base, detector=forward_detector)
        reversed_detector = FakeDetector(faces)
        backward = analyze(list(reversed(records)), self.base, detector=reversed_detector)
        self.assertIn("timing", forward)
        self.assertIn("timing", backward)
        forward.pop("timing")
        backward.pop("timing")
        self.assertEqual(json.dumps(forward, sort_keys=True),
                         json.dumps(backward, sort_keys=True))
        self.assertEqual(forward_detector.calls, reversed_detector.calls)
        self.assertEqual(forward["dedup"]["unique_images"], 3)
        self.assertEqual(forward["dedup"]["duplicate_records"], 2)
        self.assertEqual(forward["dedup"]["duplicate_films"], 2)
        self.assertEqual(forward["detection"]["useful_images"], 3)
        self.assertTrue(forward["totals_consistent"])
        validate_forward = analyze(records, self.base, mode="validate-only")
        validate_backward = analyze(list(reversed(records)), self.base,
                                    mode="validate-only")
        validate_forward.pop("timing")
        validate_backward.pop("timing")
        self.assertEqual(validate_forward, validate_backward)


class PlaceholderGateTests(Base):
    def _placeholder_bytes(self, rel: str) -> bytes:
        from common.artwork_placeholder import write_placeholder_artwork

        dest = self.base / rel
        self.assertTrue(write_placeholder_artwork(dest, title="Twin Peaks"))
        return dest.read_bytes()

    def test_placeholder_bytes_rejected_even_under_preview_label(self):
        data = self._placeholder_bytes("ph.jpg")
        records = [
            self.record("ph.jpg", data, video_key="film-ph"),
            self.record("ph.jpg", data, video_key="film-other"),
        ]
        selection = select_candidates(records, self.base, max_file_bytes=2 ** 23,
                                      max_pixels=20_000_000, max_side=8192)
        self.assertEqual(selection["exclusions"]["placeholder_image"], 2)
        self.assertEqual(selection["buckets"], {"lt_480": 0, "480_959": 0, "ge_960": 0})
        self.assertEqual(selection["unique"], [])

    def test_real_640x360_image_is_not_flagged_as_placeholder(self):
        image = _jpeg_bytes(640, 360, 41)
        self.write("r.jpg", image)
        selection = select_candidates([self.record("r.jpg", image)], self.base,
                                      max_file_bytes=2 ** 23, max_pixels=20_000_000,
                                      max_side=8192)
        self.assertEqual(selection["exclusions"]["placeholder_image"], 0)
        self.assertEqual(selection["buckets"], {"lt_480": 0, "480_959": 1, "ge_960": 0})
        self.assertEqual(len(selection["unique"]), 1)

    def test_declared_mismatch_rejects_before_the_placeholder_gate(self):
        # Counters stay mutually exclusive: the first failing gate claims the record.
        data = self._placeholder_bytes("ph2.jpg")
        selection = select_candidates(
            [self.record("ph2.jpg", data, artwork_width=960, artwork_height=540)],
            self.base, max_file_bytes=2 ** 23, max_pixels=20_000_000, max_side=8192)
        self.assertEqual(selection["exclusions"]["dimensions_mismatch"], 1)
        self.assertEqual(selection["exclusions"]["placeholder_image"], 0)


class TimingTests(Base):
    def test_detection_timing_reports_calls_means_and_percentiles(self):
        import time

        class SlowDetector(FakeDetector):
            def detect(self, image_bytes):
                time.sleep(0.002)
                return super().detect(image_bytes)

        images, records = [], []
        for index, seed in enumerate(range(71, 76)):
            image = _jpeg_bytes(1000 + index, 700, seed)
            rel = f"t{index}.jpg"
            self.write(rel, image)
            images.append(image)
            records.append(self.record(rel, image, video_key=f"film-{index}"))
        faces = {hashlib.sha256(image).hexdigest(): [_face(200)] for image in images}
        report = analyze(records, self.base, detector=SlowDetector(faces))
        timing = report["timing"]
        self.assertEqual(timing["unit"], "milliseconds")
        wall = timing["detector"]["wall"]
        cpu = timing["detector"]["cpu"]
        self.assertEqual(wall["calls"], len(records))
        self.assertEqual(cpu["calls"], len(records))
        self.assertEqual(wall["calls"], report["analysis"]["detector_calls"])
        self.assertGreaterEqual(wall["mean_ms"], 1.0)  # the stub sleeps 2 ms per call
        self.assertLessEqual(wall["p50_ms"], wall["p95_ms"])
        self.assertGreaterEqual(wall["total_ms"], wall["p95_ms"])
        self.assertGreaterEqual(wall["p50_ms"], 0.0)
        self.assertGreaterEqual(timing["selection"]["wall_ms"], 0.0)
        self.assertGreaterEqual(timing["run"]["wall_ms"], timing["selection"]["wall_ms"])
        self.assertGreaterEqual(timing["run"]["wall_ms"], wall["total_ms"])

    def test_crashing_detector_calls_are_sampled_in_timing(self):
        image = _jpeg_bytes(1000, 700, 77)
        self.write("x.jpg", image)
        report = analyze([self.record("x.jpg", image)], self.base,
                         detector=FakeDetector(always_raise=True))
        self.assertEqual(report["detection"]["detector_errors"], 1)
        self.assertEqual(report["timing"]["detector"]["wall"]["calls"], 1)

    def test_validate_only_timing_has_no_detector_samples(self):
        image = _jpeg_bytes(1280, 720, 78)
        self.write("vt.jpg", image)
        report = analyze([self.record("vt.jpg", image)], self.base, mode="validate-only")
        wall = report["timing"]["detector"]["wall"]
        self.assertEqual(wall["calls"], 0)
        self.assertIsNone(wall["mean_ms"])
        self.assertIsNone(wall["p50_ms"])
        self.assertGreaterEqual(report["timing"]["selection"]["wall_ms"], 0.0)
        self.assertIsNotNone(report["timing"]["run"]["wall_ms"])

    def test_timing_names_no_identifiers_and_survives_cli(self):
        image = _jpeg_bytes(1280, 720, 79)
        self.write("tt.jpg", image)
        manifest = self.manifest([self.record("tt.jpg", image, video_key="film-timing")])
        import contextlib

        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = main(["--manifest", str(manifest), "--base-dir", str(self.base),
                         "--mode", "validate-only"])
        self.assertEqual(code, 0)
        payload = json.loads(stream.getvalue())
        self.assertIn("timing", payload)
        self.assertNotIn("film-timing", stream.getvalue())
        self.assertNotIn("tt.jpg", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
