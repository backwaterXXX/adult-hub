"""Tests for the cover snapshot generator.

The generator is the only thing allowed to read the private scan artifacts and
the only thing allowed to write the file the panel serves. These tests hold it to
the promises that makes read-only aggregates safe: refuse a scan that did not
finish, refuse numbers that do not close, refuse a row nobody reviewed, keep a
missing measurement missing instead of zero, and keep every identifier, path and
digest out of the output.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

from tools.build_cover_snapshot import (
    FORBIDDEN_KEYS,
    SCHEMA_ID,
    SnapshotError,
    _guard,
    aggregate_rows,
    build_snapshot,
    main,
    require_ready,
    write_snapshot,
)

DETECTORS = "ebafce4e3c118d6554634be5c27ab333b4c047a9a8c3faf1d7cf93101c22f0f0"
RECOGNIZERS = "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"
MODEL_VERSION = (f"yunet-sha256:{DETECTORS};sface-sha256:{RECOGNIZERS};opencv:5.1.0;pipeline:v1")
NOW = "2026-12-25T12:00:00+00:00"


def _row(**overrides):
    """One candidate-shaped row, with the twenty keys SCHEMA.md documents."""
    row = {
        "video_id": "telegram:-1001618765010:1374:5285013762317755798",
        "image_ref": "001da3246e4a111122223333",
        "source": "unknown",
        "band": "480_959",
        "level": "candidate",
        "reason": "single_moment_support",
        "score": 0.701,
        "margin": 0.2549,
        "support": 1,
        "performer_id": "stashdb:887a64e3-8681-48b2-9238-95c8f97d2f77",
        "runner_up_performer_id": "stashdb:70f3fe24-4dd5-4305-9191-5a546623fb05",
        "faces_usable": 1,
        "largest_face_side_px": 72,
        "detector_score": 0.9314,
        "films_sharing_image": 1,
        "independent_evidence": 1,
        "is_evidence_owner": True,
        "in_lookalike_group": False,
        "gallery_size": 2389,
        "lookalike_exclusions": 36,
    }
    row.update(overrides)
    return row


def _summary(**overrides):
    summary = {
        "model_version": MODEL_VERSION,
        "settings": {
            "threshold": 0.65, "margin": 0.05, "minimum_support_frames": 2,
            "minimum_frame_gap_seconds": 30.0, "minimum_face_side": 40,
            "ambiguity_ratio": 0.92,
        },
        "run": {
            "unique_images_analysed": 3, "sface_model_calls": 3,
            "bytes_read_for_detection": 1234567, "wall_seconds": 42.5,
            "process_cpu_seconds": 40.1,
        },
        "levels": {"candidate": 2, "no_result": 2},
        "reasons": {
            "candidate/single_moment_support": 1, "candidate/margin_too_small": 1,
            "no_result/below_threshold": 1, "no_result/lookalike_group": 1,
        },
        "gallery": {
            "ready_centroids": 120, "reference_shas_known": 400,
            "lookalike_exclusions": 36, "embedding_dimensions": [128],
        },
        "gates": {"file_missing": 0, "films_without_path_row": 0,
                  "sha_not_declared": 0, "unsafe_path": 0},
        "consistency": {
            "no_auto_level_from_single_cover": True, "one_row_per_film": True,
            "scored_plus_dropped_is_group": True, "support_never_exceeds_one": True,
            "unique_images_pass_once": True,
        },
        "dropped": 0,
    }
    summary.update(overrides)
    return summary


def _ready(**overrides):
    ready = {
        "status": "verified", "scan": "sface-covers-2512", "schema": "SCHEMA.md",
        "films": 4, "unique_images": 3, "candidates": 2,
        "candidate_independent_images": 1, "auto": 0, "dropped": 0,
        "model_version": MODEL_VERSION,
    }
    ready.update(overrides)
    return ready


def _rows():
    return [
        _row(),
        _row(video_id="telegram:-1001618765010:99:1", image_ref="001da3246e4a111122223333",
             reason="margin_too_small", score=0.68, is_evidence_owner=False,
             films_sharing_image=2, independent_evidence=0),
        _row(video_id="telegram:-1001618765010:77:2", image_ref="bbbbbbbbbbbbbbbbbbbbbbbb",
             level="no_result", reason="below_threshold", score=0.55, band="ge_960",
             source="scene_poster", detector_score=0.81, margin=0.0, is_evidence_owner=False),
        _row(video_id="telegram:-1001618765010:55:3", image_ref="cccccccccccccccccccccccc",
             level="no_result", reason="lookalike_group", score=0.72,
             in_lookalike_group=True, is_evidence_owner=False, source="generated_frame"),
    ]


class ArtifactFixture(unittest.TestCase):
    """Writes a complete, self-consistent scan directory into a temp tree."""

    def setUp(self) -> None:
        # The repository cwd is a checkout, so snapshots have somewhere else to go.
        self._tmp = tempfile.TemporaryDirectory(prefix="adulthub-cover-snapshot-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "sface-covers-2512"
        self.root.mkdir()
        self.ranking_meta = self.root.parent / "ranking.meta.json"
        self.write_artifacts(ready=_ready(), summary=_summary(), rows=_rows(), dropped=[])

    def write_artifacts(self, *, ready=None, summary=None, rows=None, dropped=None,
                        schema=True, meta=None):
        if schema:
            (self.root / "SCHEMA.md").write_text("# rows\n", encoding="utf-8")
        if ready is not None:
            (self.root / "READY").write_text(json.dumps(ready), encoding="utf-8")
        if summary is not None:
            (self.root / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        if rows is not None:
            (self.root / "candidates.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        if dropped is not None:
            (self.root / "dropped.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in dropped), encoding="utf-8")
        self.ranking_meta.write_text(json.dumps(meta or {
            "films_in_scope": 1200, "generated_at_epoch": 1766660000,
            "criteria": {"resolution_floor_px": 480, "high_resolution_px": 960},
        }), encoding="utf-8")

    def build(self, **kwargs):
        params = {"ready": _ready(), "summary": _summary(), "rows": _rows(), "dropped": []}
        params.update(kwargs)
        self.write_artifacts(**params)
        return build_snapshot(covers_dir=self.root, ranking_meta=self.ranking_meta, now=NOW)


class ReadyGateTest(ArtifactFixture):
    def test_a_scan_that_did_not_finish_is_refused(self):
        (self.root / "READY").unlink()
        with self.assertRaises(SnapshotError) as caught:
            require_ready(self.root)
        self.assertIn("did not finish", str(caught.exception))

    def test_a_scan_that_did_not_pass_its_own_check_is_refused(self):
        self.write_artifacts(ready=_ready(status="failed"), summary=_summary(),
                             rows=_rows(), dropped=[])
        with self.assertRaises(SnapshotError) as caught:
            require_ready(self.root)
        self.assertIn("not verified", str(caught.exception))

    def test_a_marker_from_another_scan_is_refused(self):
        self.write_artifacts(ready=_ready(scan="sface-covers-9999"), summary=_summary(),
                             rows=_rows(), dropped=[])
        with self.assertRaises(SnapshotError) as caught:
            require_ready(self.root)
        self.assertIn("different scan", str(caught.exception))

    def test_a_missing_schema_document_is_refused(self):
        self.write_artifacts(ready=_ready(), summary=_summary(), rows=_rows(), dropped=[],
                             schema=False)
        (self.root / "SCHEMA.md").unlink()
        with self.assertRaises(SnapshotError) as caught:
            require_ready(self.root)
        self.assertIn("SCHEMA.md", str(caught.exception))

    def test_a_snapshot_is_refused_until_the_marker_clears_the_gate(self):
        self.write_artifacts(ready=_ready(status="partial"), summary=_summary(),
                             rows=_rows(), dropped=[])
        with self.assertRaises(SnapshotError) as caught:
            build_snapshot(covers_dir=self.root, ranking_meta=self.ranking_meta, now=NOW)
        self.assertIn("partial", str(caught.exception))


class AggregateTest(ArtifactFixture):
    def test_rows_fold_into_counts_without_keeping_a_single_row(self):
        self.write_artifacts(ready=_ready(), summary=_summary(), rows=_rows(), dropped=[])
        rows = aggregate_rows(self.root)
        self.assertEqual(rows["films"], 4)
        self.assertEqual(rows["unique_images"], 3, "two films share one cover image")
        self.assertEqual(rows["images_candidate"], 1, "the shared cover is one image")
        self.assertEqual(rows["images_no_result"], 2)
        self.assertEqual(rows["images_with_candidate"], 1, "only the evidence owner counts")
        self.assertEqual(rows["images_abstained"], 1)
        self.assertEqual(rows["confirmed_by_video"], 0, "a cover never reaches support 2")
        self.assertEqual(rows["shared_cover_max"], 2)
        self.assertEqual(rows["bands"], {"480_959": 3, "ge_960": 1})
        self.assertEqual(rows["sources"], {"unknown": 2, "scene_poster": 1, "generated_frame": 1})

    def test_a_row_with_an_unreviewed_key_refuses_the_whole_snapshot(self):
        rows = _rows()
        rows[0]["note"] = "added by nobody"
        with self.assertRaises(SnapshotError) as caught:
            self.build(rows=rows)
        self.assertIn("SCHEMA.md does not document", str(caught.exception))

    def test_a_row_carrying_a_path_refuses_the_snapshot(self):
        rows = _rows()
        rows[0]["path"] = "/media/covers/private.jpg"
        with self.assertRaises(SnapshotError):
            self.build(rows=rows)

    def test_a_malformed_row_line_is_refused_instead_of_skipped(self):
        self.write_artifacts(ready=_ready(), summary=_summary(), rows=_rows(), dropped=[])
        with (self.root / "candidates.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("{not json}\n")
        with self.assertRaises(SnapshotError) as caught:
            aggregate_rows(self.root)
        self.assertIn("not JSON", str(caught.exception))

    def test_dropped_rows_are_counted_and_never_named(self):
        snapshot = self.build(ready=_ready(dropped=1),
                              dropped=[{"video_id": "telegram:-1:1:1", "reason": "file_missing"}])
        self.assertEqual(snapshot["outcomes"]["dropped_rows"], 1)
        self.assertNotIn("telegram:-1:1:1", json.dumps(snapshot))

    def test_a_declared_drop_count_that_does_not_match_the_file_is_refused(self):
        with self.assertRaises(SnapshotError) as caught:
            self.build(ready=_ready(dropped=3), dropped=[])
        self.assertIn("dropped films", str(caught.exception))


class ConsistencyTest(ArtifactFixture):
    def test_levels_must_add_up_to_the_rows(self):
        ready = _ready(films=5)
        with self.assertRaises(SnapshotError) as caught:
            self.build(ready=ready)
        self.assertIn("READY films 5 != rows read 4", str(caught.exception))

    def test_the_image_buckets_must_close(self):
        # One cover holding both a candidate row and a no_result row makes the
        # per-image buckets overlap, so "candidate + no_result = total" stops being
        # true and the snapshot cannot describe the cohort as partitioned.
        rows = _rows()
        rows[2]["image_ref"] = "001da3246e4a111122223333"
        with self.assertRaises(SnapshotError) as caught:
            self.build(ready=_ready(unique_images=2), rows=rows)
        self.assertIn("image buckets", str(caught.exception))

    def test_an_image_analysed_twice_refuses_the_snapshot(self):
        summary = _summary(run={**_summary()["run"], "sface_model_calls": 9})
        with self.assertRaises(SnapshotError) as caught:
            self.build(summary=summary)
        self.assertIn("model calls 9", str(caught.exception))

    def test_a_source_that_admits_a_broken_invariant_refuses_the_snapshot(self):
        summary = _summary(consistency={**_summary()["consistency"], "one_row_per_film": False})
        with self.assertRaises(SnapshotError) as caught:
            self.build(summary=summary)
        self.assertIn("one_row_per_film", str(caught.exception))

    def test_a_non_zero_integrity_gate_refuses_the_snapshot(self):
        # 17 films lost to a missing file is a different claim than "nothing was
        # dropped", so the aggregate is not allowed to hide it in a snapshot that
        # the panel would read as a clean cohort.
        summary = _summary(gates={**_summary()["gates"], "file_missing": 17})
        with self.assertRaises(SnapshotError) as caught:
            self.build(summary=summary)
        self.assertIn("file_missing rejected 17 films", str(caught.exception))

    def test_summary_levels_that_disagree_with_the_rows_refuse_the_snapshot(self):
        summary = _summary(levels={"candidate": 3, "no_result": 1})
        with self.assertRaises(SnapshotError) as caught:
            self.build(summary=summary)
        self.assertIn("summary levels", str(caught.exception))


class ShapeTest(ArtifactFixture):
    def test_the_snapshot_carries_the_counts_the_panel_needs(self):
        snapshot = self.build()
        self.assertEqual(snapshot["schema"], SCHEMA_ID)
        self.assertEqual(snapshot["scan"], "sface-covers-2512")
        self.assertEqual(snapshot["built_at"], NOW)
        self.assertEqual(snapshot["coverage"]["cohort_films"], 4)
        self.assertEqual(snapshot["coverage"]["cohort_unique_images"], 3)
        self.assertEqual(snapshot["coverage"]["films_scanned"], 1200)
        self.assertEqual(snapshot["coverage"]["duplicate_cover_films"], 1)
        self.assertEqual(snapshot["coverage"]["max_films_sharing_one_cover"], 2)
        self.assertEqual(snapshot["outcomes"]["levels"],
                         {"auto": 0, "candidate": 2, "no_result": 2})
        self.assertEqual(snapshot["outcomes"]["candidate_films"], 2)
        self.assertEqual(snapshot["outcomes"]["candidate_unique_images"], 1)
        self.assertAlmostEqual(snapshot["outcomes"]["candidate_rate"], 0.5, places=4)
        self.assertEqual(snapshot["outcomes"]["unique_images"],
                         {"total": 3, "candidate": 1, "no_result": 2, "of_which_abstained": 1})
        self.assertEqual(snapshot["confirmations"]["images_with_support_at_least_two"], 0)
        self.assertEqual(snapshot["gallery"]["embedding_dimensions"], 128)
        self.assertEqual(snapshot["thresholds"]["similarity"], 0.65)
        self.assertEqual(snapshot["model"], {
            "detector_pin": DETECTORS[:12], "recognizer_pin": RECOGNIZERS[:12],
            "opencv": "5.1.0", "pipeline": "v1"})

    def test_the_near_floor_band_is_measured_against_the_declared_threshold(self):
        # The scan used 0.65, so "near the floor" means 0.60 and above: the raised row
        # counts, the 0.55 row in the default fixture does not.
        rows = _rows()
        rows[2]["score"] = 0.61
        snapshot = self.build(rows=rows)
        self.assertEqual(snapshot["thresholds"]["similarity"], 0.65)
        self.assertEqual(snapshot["outcomes"]["near_floor_margin"], 0.05)
        self.assertEqual(snapshot["outcomes"]["below_threshold_near_floor"], 1)

    def test_the_band_moves_with_the_threshold_instead_of_a_baked_in_number(self):
        # The fixture's one below-threshold cover scored 0.55. Against a 0.57 floor it is
        # near the edge, against a 0.80 floor it is 0.25 under it, so the same rows give
        # different counts and neither count is a hardcoded answer.
        low = self.build(summary=_summary(settings={**_summary()["settings"], "threshold": 0.57}))
        high = self.build(summary=_summary(settings={**_summary()["settings"], "threshold": 0.80}))
        self.assertEqual(low["outcomes"]["below_threshold_near_floor"], 1)
        self.assertEqual(high["outcomes"]["below_threshold_near_floor"], 0)
        self.assertEqual(high["outcomes"]["near_floor_margin"], 0.05)

    def test_a_cover_exactly_on_the_band_edge_counts(self):
        # 0.65 - 0.05 is 0.6000000000000001 in binary floating point, which would drop a
        # cover that sits precisely on the edge the panel describes.
        rows = _rows()
        rows[2]["score"] = 0.60
        snapshot = self.build(rows=rows)
        self.assertEqual(snapshot["outcomes"]["below_threshold_near_floor"], 1)

    def test_an_undeclared_threshold_leaves_the_band_unmeasured(self):
        declared = _summary()["settings"]
        settings = {key: value for key, value in declared.items() if key != "threshold"}
        snapshot = self.build(summary=_summary(settings=settings))
        self.assertIsNone(snapshot["thresholds"]["similarity"])
        self.assertIsNone(snapshot["outcomes"]["near_floor_margin"])
        self.assertIsNone(snapshot["outcomes"]["below_threshold_near_floor"],
                          "no threshold means no band, which is not the same as a zero")

    def test_a_real_zero_is_not_the_same_as_an_unmeasured_value(self):
        snapshot = self.build()
        # Measured and zero: auto level is unreachable for covers, and the count says so.
        self.assertEqual(snapshot["outcomes"]["levels"]["auto"], 0)
        self.assertEqual(snapshot["declares"]["writes_performed_by_the_scan"], 0)
        # Not measured by this artifact at all, so it stays null instead of 0.
        self.assertIsNone(snapshot["outcomes"]["self_match_rejections"])
        self.assertIsNone(snapshot["detections"]["sources"]["telegram_preview"])
        self.assertIsNone(snapshot["outcomes"]["levels"].get("absent"))

    def test_a_missing_provenance_stays_null_instead_of_becoming_a_date(self):
        snapshot = self.build(meta={"films_in_scope": None, "criteria": {}})
        self.assertIsNone(snapshot["coverage"]["films_scanned"])
        self.assertIsNone(snapshot["coverage"]["cohort_share_of_scanned"])
        self.assertIsNone(snapshot["thresholds"]["resolution_floor_px"])
        self.assertIsNone(snapshot["measurement"]["detector_measured_at"])
        self.assertEqual(snapshot["measurement"]["detector_timestamp_source"], "unknown")

    def test_the_measurement_time_is_named_as_coming_from_the_file(self):
        snapshot = self.build()
        self.assertEqual(snapshot["measurement"]["timestamp_source"], "file_mtime")
        self.assertRegex(snapshot["measurement"]["measured_at"],
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")

    def test_an_unrecognised_model_version_refuses_the_snapshot(self):
        summary = _summary(model_version="yunet:v2")
        with self.assertRaises(SnapshotError) as caught:
            self.build(summary=summary)
        self.assertIn("model version", str(caught.exception))

    def test_the_rows_are_fingerprinted_with_a_short_prefix_only(self):
        snapshot = self.build()
        self.assertRegex(snapshot["rows_digest_prefix"], r"^[0-9a-f]{16}$")


class GuardTest(ArtifactFixture):
    def test_the_guard_rejects_identifiers_paths_and_full_digests(self):
        for payload in ({"path": "/home/ferges/x.jpg"}, {"name": "Some Title"},
                        {"video_id": "telegram:-1:1:1"}, {"embedding": [0.1]}):
            with self.subTest(payload=list(payload)[0]):
                with self.assertRaises(SnapshotError):
                    _guard(payload)
        with self.assertRaises(SnapshotError):
            _guard({"note": "file:///home/ferges/media/covers/x.jpg"})
        with self.assertRaises(SnapshotError):
            _guard({"note": "sha " + "0" * 64})

    def test_the_guard_refuses_a_negative_or_infinite_measurement(self):
        with self.assertRaises(SnapshotError):
            _guard({"score": -1})
        with self.assertRaises(SnapshotError):
            _guard({"score": float("nan")})

    def test_a_prose_field_of_the_source_never_reaches_the_snapshot(self):
        # READY carries a note, and summary carries no allowlisted prose: neither may
        # be copied, or the panel would echo whatever the artifact said.
        snapshot = self.build(ready=_ready(note="telegram:-100 secret path /media/x"))
        self.assertNotIn("note", snapshot)
        self.assertNotIn("secret", json.dumps(snapshot))
        for key in FORBIDDEN_KEYS:
            self.assertNotIn(f'"{key}"', json.dumps(snapshot))

    def test_the_snapshot_carries_no_per_film_or_per_image_data(self):
        blob = json.dumps(self.build())
        for token in ("telegram:", "stashdb:", "/home/", "/media/", ".jpg", "image_ref",
                      "video_id", "performer_id"):
            self.assertNotIn(token, blob)
        self.assertEqual(re.findall(r"[0-9a-f]{40,}", blob), [], "no full-length digest")


class OutputTest(ArtifactFixture):
    def test_the_written_file_is_private_complete_and_deterministic(self):
        snapshot = self.build()
        out = self.root.parent / "panel" / "snapshot.json"
        write_snapshot(snapshot, out)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(out.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), snapshot)
        self.assertEqual(list(out.parent.iterdir()), [out], "no temporary file survives")
        write_snapshot(snapshot, out)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), snapshot)

    def test_empty_git_placeholder_is_allowed(self):
        (self.root / ".git").mkdir()
        out = self.root / "panel" / "snapshot.json"
        write_snapshot({}, out)
        self.assertTrue(out.is_file())

    def test_any_other_git_marker_blocks_even_via_a_parent_symlink(self):
        for kind in ("HEAD", "objects", "worktree", "malformed", "dangling", "symlink"):
            with self.subTest(kind=kind):
                checkout = self.root / kind
                checkout.mkdir()
                marker = checkout / ".git"
                if kind in ("HEAD", "objects"):
                    marker.mkdir()
                    (marker / kind).touch()
                elif kind in ("worktree", "malformed"):
                    marker.write_bytes(b"gitdir: ../repo" if kind == "worktree" else b"invalid")
                else:
                    target = checkout / "empty"
                    if kind == "symlink":
                        target.mkdir()
                    marker.symlink_to(target)
                link = self.root / (kind + "-alias")
                link.symlink_to(checkout)
                with self.assertRaises(SnapshotError):
                    write_snapshot({}, link / "panel" / "snapshot.json")
                self.assertFalse((checkout / "panel").exists())

    def test_git_metadata_is_never_an_output_path(self):
        for out in (self.root / ".git", self.root / ".git" / "snapshot.json"):
            with self.assertRaises(SnapshotError):
                write_snapshot({}, out)
        self.assertFalse((self.root / ".git").exists())

    def test_predictable_temp_symlink_is_never_opened_or_removed(self):
        victim = self.root / "keep"
        victim.write_bytes(b"original")
        decoy = self.root / "snapshot.json.tmp"
        decoy.symlink_to(victim)
        out = self.root / "snapshot.json"
        write_snapshot({}, out)
        self.assertEqual(victim.read_bytes(), b"original")
        self.assertTrue(decoy.is_symlink())
        self.assertFalse(out.is_symlink())
        self.assertEqual(json.loads(out.read_bytes()), {})

    def test_a_write_inside_the_project_tree_is_refused(self):
        inside = Path(__file__).resolve().parents[1] / "snapshot.json"
        with self.assertRaises(SnapshotError) as caught:
            write_snapshot(self.build(), inside)
        self.assertIn("refusing to write", str(caught.exception))
        self.assertFalse(inside.exists())

    def test_dry_run_writes_nothing(self):
        out = self.root.parent / "panel" / "snapshot.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = main(["--covers-dir", str(self.root), "--ranking-meta", str(self.ranking_meta),
                         "--out", str(out), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertFalse(out.exists())

    def test_a_refusal_exits_non_zero_and_names_the_reason(self):
        (self.root / "READY").unlink()
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            code = main(["--covers-dir", str(self.root),
                         "--ranking-meta", str(self.ranking_meta),
                         "--out", str(self.root.parent / "panel" / "snapshot.json")])
        self.assertEqual(code, 2)
        self.assertIn("did not finish", captured.getvalue())
        self.assertFalse((self.root.parent / "panel").exists())


if __name__ == "__main__":
    unittest.main()
