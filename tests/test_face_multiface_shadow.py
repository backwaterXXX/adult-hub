"""Multiface SHADOW: aggregation, ledger and wiring into the shadow decision.

Offline only: synthetic embeddings, fake detectors, a temp-dir ledger. No
database, no media, no network.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from common.face_multiface_shadow import (
    evaluate_multiface_faces,
    format_multiface_summary,
    multiface_limits,
    multiface_shadow_enabled,
    record_multiface_ledger,
)
from common.performer_gallery_matching import MatchSettings
import resolver.face_shadow as face_shadow
import resolver.face_analysis_entry as face_analysis_entry


def mf_face(timestamp: float, frame_index: int, embedding, *, side: int = 120,
            face_index: int = 0, score: float = 0.9) -> dict:
    return {"timestamp": timestamp, "frame_index": frame_index, "face_index": face_index,
            "embedding": list(embedding), "detector_score": score, "box_min_side": side}


GALLERIES = {
    "performer-a": (1.0, 0.0),
    "performer-b": (0.342, 0.940),   # cos to a: 0.342
}
A = (1.0, 0.0)
B = (0.342, 0.940)
MARGIN_WEAK = (0.866, 0.5)   # cos a=0.866, cos b=0.766 -> margin 0.10 < 0.20
UNKNOWN_FACE = (-1.0, 0.0)   # cos a=-1, cos b=-0.342 -> below threshold


class AggregationTest(unittest.TestCase):
    def test_no_faces_yields_zero_groups(self) -> None:
        outcome = evaluate_multiface_faces([], GALLERIES, counters={"frames_in": 4})
        metrics = outcome["metrics"]
        self.assertEqual(metrics["frames"]["frames_in"], 4)
        self.assertEqual(metrics["faces"]["faces_named"], 0)
        self.assertFalse(outcome["aborted"])

    def test_below_threshold_and_uncertain_margin_are_rejected(self) -> None:
        faces = [mf_face(1.0, 0, MARGIN_WEAK), mf_face(3.0, 1, UNKNOWN_FACE)]
        metrics = evaluate_multiface_faces(faces, GALLERIES)["metrics"]
        self.assertEqual(metrics["faces"]["faces_uncertain_margin"], 1)
        self.assertEqual(metrics["faces"]["faces_below_threshold"], 1)
        self.assertEqual(metrics["faces"]["faces_named"], 0)
        self.assertEqual(metrics["candidates"]["performers_named"], 0)

    def test_lookalike_exclusion_is_abstention_not_a_match(self) -> None:
        faces = [mf_face(1.0, 0, A), mf_face(3.0, 1, A)]
        metrics = evaluate_multiface_faces(
            faces, GALLERIES, excluded_performers={"performer-a"})["metrics"]
        self.assertEqual(metrics["faces"]["faces_lookalike_excluded"], 2)
        self.assertEqual(metrics["faces"]["faces_named"], 0)
        self.assertEqual(metrics["candidates"]["performers_supported"], 0)

    def test_two_moments_support_one_frame_is_one_moment(self) -> None:
        faces = [mf_face(1.0, 0, A), mf_face(3.0, 1, A)]
        metrics = evaluate_multiface_faces(faces, GALLERIES)["metrics"]
        self.assertEqual(metrics["candidates"]["performers_supported"], 1)

    def test_duplicate_faces_in_one_frame_do_not_double_support(self) -> None:
        """Same frame, same person twice: one sighting, not two moments."""
        faces = [mf_face(1.0, 0, A, face_index=0), mf_face(1.0, 0, A, face_index=1)]
        metrics = evaluate_multiface_faces(faces, GALLERIES)["metrics"]
        self.assertEqual(metrics["faces"]["faces_named"], 2)
        self.assertEqual(metrics["candidates"]["performers_supported"], 0)
        self.assertEqual(metrics["candidates"]["conflicting_frames"], 0)

    def test_different_people_in_one_frame_are_a_conflict(self) -> None:
        faces = [mf_face(1.0, 0, A, face_index=0), mf_face(1.0, 0, B, face_index=1)]
        metrics = evaluate_multiface_faces(faces, GALLERIES)["metrics"]
        self.assertEqual(metrics["candidates"]["conflicting_frames"], 1)
        self.assertEqual(metrics["candidates"]["conflict"], 1)
        # Two distinct tracks; neither merges the other's faces.
        self.assertEqual(metrics["candidates"]["performers_named"], 2)

    def test_two_people_across_frames_are_not_a_conflict(self) -> None:
        faces = [mf_face(1.0, 0, A), mf_face(3.0, 1, B)]
        metrics = evaluate_multiface_faces(faces, GALLERIES)["metrics"]
        self.assertEqual(metrics["candidates"]["conflicting_frames"], 0)
        self.assertEqual(metrics["candidates"]["conflict"], 0)
        self.assertEqual(metrics["candidates"]["performers_named"], 2)

    def test_child_counters_are_folded_in(self) -> None:
        counters = {"frames_in": 9, "frames_multi_face": 4, "faces_detected": 12,
                    "faces_over_frame_limit": 2, "legacy_frames_multiple_faces": 3}
        metrics = evaluate_multiface_faces([mf_face(1.0, 0, A)], GALLERIES,
                                           counters=counters)["metrics"]
        self.assertEqual(metrics["frames"]["frames_multi_face"], 4)
        self.assertEqual(metrics["skipped"]["faces_over_frame_limit"], 2)
        self.assertEqual(metrics["skipped"]["legacy_ambiguous_frames"], 3)

    def test_scoring_abort_counts_unscored_faces(self) -> None:
        faces = [mf_face(float(i) * 2, i, A) for i in range(80)]

        class AlwaysCancelled:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self) -> bool:
                self.calls += 1
                return self.calls > 1   # let one chunk through, then stop

        metrics = evaluate_multiface_faces(faces, GALLERIES,
                                           cancel=AlwaysCancelled())["metrics"]
        self.assertEqual(metrics["cost"]["aborted"], 1)
        self.assertEqual(metrics["faces"]["faces_scored"], 32)
        self.assertEqual(metrics["skipped"]["faces_not_scored"], 48)
        self.assertEqual(metrics["skipped"]["faces_received"], 80)

    def test_deadline_abort(self) -> None:
        import time
        faces = [mf_face(float(i) * 2, i, A) for i in range(80)]
        metrics = evaluate_multiface_faces(faces, GALLERIES,
                                           deadline=time.monotonic() - 1)["metrics"]
        self.assertEqual(metrics["cost"]["aborted"], 1)
        self.assertEqual(metrics["faces"]["faces_scored"], 0)

    def test_no_galleries_skips_scoring(self) -> None:
        outcome = evaluate_multiface_faces([mf_face(1.0, 0, A)], {})
        self.assertEqual(outcome["metrics"]["skipped"]["faces_not_scored"], 1)
        self.assertEqual(outcome["scored"], 0)

    def test_metrics_contain_no_identity_and_no_vectors(self) -> None:
        faces = [mf_face(1.0, 0, A), mf_face(1.0, 0, MARGIN_WEAK, face_index=1)]
        metrics = evaluate_multiface_faces(faces, GALLERIES)["metrics"]
        dumped = json.dumps(metrics)
        self.assertNotIn("performer-a", dumped)
        self.assertNotIn("embedding", dumped)
        for group in metrics.values():
            for value in group.values():
                self.assertIsInstance(value, int)
        self.assertIn("faces_named", format_multiface_summary(metrics))


class FlagsTest(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(multiface_shadow_enabled())

    def test_enabled_only_on_explicit_true(self) -> None:
        with patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_ENABLED": "TRUE"}):
            self.assertTrue(multiface_shadow_enabled())
        with patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_ENABLED": "1"}):
            self.assertFalse(multiface_shadow_enabled())

    def test_limits_clamped(self) -> None:
        with patch.dict(os.environ, {"FACE_MULTIFACE_MAX_FACES_PER_FRAME": "999",
                                     "FACE_MULTIFACE_MAX_FACES_PER_VIDEO": "0"}):
            self.assertEqual(multiface_limits(), (32, 1))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(multiface_limits(), (8, 120))


class LedgerTest(unittest.TestCase):
    def test_ledger_accumulates_and_holds_no_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "metrics.json")
            first = evaluate_multiface_faces(
                [mf_face(1.0, 0, A), mf_face(3.0, 1, A)], GALLERIES)["metrics"]
            self.assertTrue(record_multiface_ledger(first, path=path))
            second = evaluate_multiface_faces([mf_face(1.0, 0, MARGIN_WEAK)],
                                              GALLERIES)["metrics"]
            self.assertTrue(record_multiface_ledger(second, path=path))
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(data["runs"], 2)
            self.assertEqual(data["totals"]["faces"]["faces_named"], 2)
            self.assertEqual(data["totals"]["faces"]["faces_uncertain_margin"], 1)
            self.assertEqual(data["totals"]["candidates"]["performers_supported"], 1)
            dumped = json.dumps(data)
            for secret in ("performer-a", "performer-b", "telegram"):
                self.assertNotIn(secret, dumped)

    def test_broken_ledger_never_raises(self) -> None:
        self.assertFalse(record_multiface_ledger(
            {"frames": {"frames_in": 1}}, path="/proc/definitely-not-writable/x.json"))


@dataclass(frozen=True)
class FakeFace:
    box_xywh: tuple[int, int, int, int]
    detector_score: float
    embedding: tuple[float, ...]


# The writers below are stubs, so nothing really lands in a table. The consequences
# (auto-cast, proposal) are gated on the read-back, and this module measures the order of
# the calls - so the read-back is answered the way a run that wrote everything answers it.
_LEDGER_WRITTEN = {"decision": True, "decision_level": "auto",
                   "decision_video_id": "telegram:-100:9:1", "decision_run_token": "run-1",
                   "evidence": "recorded", "stored_moments": 2,
                   "evidence_video_id": "telegram:-100:9:1", "evidence_run_token": "run-1",
                   "run_token": "run-1", "unreadable": False, "job_id": "job-1"}


class _FakeConn:
    def __init__(self, performer_name: str | None = "Jane") -> None:
        self.performer_name = performer_name

    def execute(self, _sql, _params=None):
        name = self.performer_name
        return SimpleNamespace(fetchone=lambda: (name,) if name else None,
                               fetchall=lambda: [])

    def rollback(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass


BASE_PAYLOAD = {
    "status": "ok",
    "video_id": "telegram:-100:9:1",
    "model_version": "fake",
    "frames": {"frames_in": 2, "faces_usable": 2},
    "observations": [
        {"timestamp": 1.0, "embedding": [1.0, 0.0], "detector_score": 0.9, "box_min_side": 128},
        {"timestamp": 3.0, "embedding": [1.0, 0.0], "detector_score": 0.9, "box_min_side": 128},
    ],
}
MULTIFACE = {
    "counters": {"frames_in": 2, "frames_multi_face": 1, "faces_detected": 4,
                 "faces_kept": 4, "legacy_frames_multiple_faces": 0},
    "faces": [mf_face(1.0, 0, A), mf_face(1.0, 0, B, face_index=1),
              mf_face(3.0, 1, A), mf_face(3.0, 1, UNKNOWN_FACE, face_index=1)],
}


class EvaluateWiringTest(unittest.TestCase):
    """The multiface step measures only: legacy writes stay exactly as they were."""

    def setUp(self) -> None:
        face_shadow._GALLERY_CACHE["inputs"] = None
        face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
        face_shadow._GALLERY_CACHE["model_version"] = ""
        self.addCleanup(lambda: (face_shadow._GALLERY_CACHE.__setitem__("inputs", None),
                                 face_shadow._GALLERY_CACHE.__setitem__("loaded_at", 0.0)))

    def _run(self, payload: dict, mode: str = "off") -> tuple[list[str], dict]:
        calls: list[str] = []
        captured: dict = {}
        with tempfile.TemporaryDirectory() as directory:
            env = {"FACE_MULTIFACE_SHADOW_METRICS_PATH": os.path.join(directory, "m.json")}
            with patch.object(face_shadow, "resolve_auto_mode", return_value=mode), \
                 patch.object(face_shadow, "store_decision",
                              side_effect=lambda *a, **k: calls.append("decision")), \
                 patch.object(face_shadow, "store_evidence",
                              side_effect=lambda *a, **k: calls.append("evidence")), \
                 patch.object(face_shadow, "record_decision_proposal",
                              side_effect=lambda *a, **k: calls.append("proposal")), \
                 patch.object(face_shadow, "apply_auto_cast_if_enabled",
                              side_effect=lambda *a, **k: calls.append("auto")), \
                 patch.object(face_shadow, "ledger_state",
                              side_effect=lambda *a, **k: dict(_LEDGER_WRITTEN)), \
                 patch("resolver.face_shadow.db.connect", return_value=_FakeConn()), \
                 patch.dict(os.environ, env, clear=False):
                result = face_shadow.evaluate_face_shadow(
                    "postgresql://unused", "job-1", payload,
                    gallery_loader=lambda _conn: (GALLERIES, set()))
            captured["calls"] = calls
            captured["result"] = result
            ledger = Path(env["FACE_MULTIFACE_SHADOW_METRICS_PATH"])
            captured["ledger"] = json.loads(ledger.read_text(encoding="utf-8")) \
                if ledger.exists() else None
        return captured["calls"], captured

    def test_payload_without_multiface_is_the_untouched_legacy_flow(self) -> None:
        calls, captured = self._run(dict(BASE_PAYLOAD))
        self.assertEqual(calls, ["decision", "evidence", "auto", "proposal"])
        self.assertNotIn("multiface", captured["result"])
        self.assertIsNone(captured["ledger"])

    def test_payload_with_multiface_adds_counters_without_new_writes(self) -> None:
        payload = dict(BASE_PAYLOAD, multiface=MULTIFACE)
        calls, captured = self._run(payload)
        self.assertEqual(calls, ["decision", "evidence", "auto", "proposal"])
        metrics = captured["result"]["multiface"]
        self.assertEqual(metrics["faces"]["faces_named"], 3)      # A twice, B once
        self.assertEqual(metrics["faces"]["faces_below_threshold"], 1)
        self.assertEqual(metrics["candidates"]["conflicting_frames"], 1)
        self.assertEqual(metrics["frames"]["frames_multi_face"], 1)
        ledger = captured["ledger"]
        self.assertEqual(ledger["runs"], 1)
        self.assertEqual(ledger["totals"]["faces"]["faces_named"], 3)

    def test_multiface_never_reaches_the_decision_row(self) -> None:
        """store_decision still receives only the legacy frame summary."""
        seen: dict = {}

        def fake_store(db_url, job_id, shadow_payload, summary, **_kwargs):
            seen["frames"] = summary.get("frames")
            seen["performer_id"] = summary.get("performer_id")

        payload = dict(BASE_PAYLOAD, multiface=MULTIFACE)
        with patch.object(face_shadow, "resolve_auto_mode", return_value="shadow"), \
             patch.object(face_shadow, "store_decision", side_effect=fake_store), \
             patch("resolver.face_shadow.db.connect", return_value=_FakeConn()), \
             patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_METRICS_PATH": "/tmp/mf-test.json"},
                        clear=False):
            result = face_shadow.evaluate_face_shadow(
                "postgresql://unused", "job-1", payload,
                gallery_loader=lambda _conn: (GALLERIES, set()))
        self.addCleanup(lambda: Path("/tmp/mf-test.json").unlink(missing_ok=True))
        self.assertNotIn("multiface", seen["frames"])
        # Shadow mode: the caller's result and the stored row keep no performer
        # link; the in-flight summary still carries the candidate for the gates,
        # and store_decision drops it via include_performer_id (covered in
        # test_phash_face_shadow).
        self.assertIsNone(result.get("performer_id"))
        self.assertIn("multiface", result)

    def test_failing_multiface_step_does_not_fail_the_job(self) -> None:
        payload = dict(BASE_PAYLOAD, multiface=MULTIFACE)
        with patch.object(face_shadow, "resolve_auto_mode", return_value="off"), \
             patch.object(face_shadow, "store_decision"), \
             patch.object(face_shadow, "_multiface_shadow_step",
                          side_effect=RuntimeError("ledger exploded")), \
             patch("resolver.face_shadow.db.connect", return_value=_FakeConn()):
            result = face_shadow.evaluate_face_shadow(
                "postgresql://unused", "job-1", payload,
                gallery_loader=lambda _conn: (GALLERIES, set()))
        self.assertEqual(result["level"], "auto")
        self.assertNotIn("multiface", result)


class CollectPayloadTest(unittest.TestCase):
    """collect_shadow_observations on synthetic bytes: same frames, one pass."""

    def _write_frames(self, directory: str) -> list[dict]:
        paths = []
        for name, marker in (("f1.jpg", b"a"), ("f2.jpg", b"b")):
            path = os.path.join(directory, name)
            Path(path).write_bytes(marker)
            paths.append({"path": path, "timestamp": float(len(paths))})
        return paths

    def _detector(self) -> SimpleNamespace:
        faces = {
            b"a": [FakeFace((0, 0, 200, 200), 0.9, (1.0, 0.0)),
                   FakeFace((300, 0, 100, 100), 0.8, (0.0, 1.0))],
            b"b": [FakeFace((0, 0, 120, 120), 0.9, (1.0, 0.0))],
        }
        return SimpleNamespace(extract=lambda data: list(faces.get(data, [])),
                               model_version="fake")

    def test_flag_off_payload_matches_legacy_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            frames = self._write_frames(directory)
            detector = self._detector()
            with patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_ENABLED": "false"}):
                payload = face_shadow.collect_shadow_observations(
                    frames, detector, settings=MatchSettings())
        self.assertNotIn("multiface", payload)
        self.assertEqual(payload["frames"]["faces_usable"], 2)

    def test_flag_on_payload_carries_faces_without_crops(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            frames = self._write_frames(directory)
            detector = self._detector()
            with patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_ENABLED": "true"}):
                payload = face_shadow.collect_shadow_observations(
                    frames, detector, settings=MatchSettings())
        self.assertEqual(payload["frames"], {
            "frames_in": 2, "frames_without_face": 0, "frames_multiple_faces": 0,
            "frames_small_face": 0, "frames_invalid": 0, "frames_skipped_deadline": 0,
            "frames_skipped_cancelled": 0, "faces_usable": 2,
        })
        multiface = payload["multiface"]
        self.assertEqual(multiface["counters"]["frames_multi_face"], 1)
        self.assertEqual(multiface["counters"]["legacy_frames_multiple_faces"], 0)
        self.assertEqual(len(multiface["faces"]), 3)
        for item in multiface["faces"]:
            self.assertNotIn("crop_base64", item)
        # The legacy observations are identical to what the flag-off path stored.
        self.assertEqual([round(item["timestamp"], 3) for item in payload["observations"]],
                         [0.0, 1.0])

    def test_entry_analyses_with_multiface_without_extra_reads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            frames = self._write_frames(directory)
            manifest = os.path.join(directory, "frames.json")
            with open(manifest, "w", encoding="utf-8") as handle:
                json.dump({"frames": frames}, handle)
            detector = self._detector()
            calls: list[bytes] = []

            def counting_extract(data: bytes):
                calls.append(data)
                return detector.extract(data)

            fake = SimpleNamespace(extract=counting_extract, model_version="fake")
            with patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_ENABLED": "true"}), \
                 patch("resolver.face_analysis_entry.ml_frame_manifest_path",
                       return_value=manifest):
                result = face_analysis_entry.analyse({"video_id": "v1",
                                                      "frames_dir": directory},
                                                     detector_factory=lambda: fake)
        self.assertEqual(len(calls), 2)   # one pass, two frames
        self.assertIn("multiface", result)
        self.assertEqual(result["multiface"]["counters"]["faces_detected"], 3)


if __name__ == "__main__":
    unittest.main()
