#!/usr/bin/env python3
"""Duplicate, circular-validation and leakage tests for the evidence qualification tool.

Synthetic fixtures only: no catalog access, no media, no network, no production paths.
Run: PYTHONPATH=. python3 -B -m unittest discover -s tests -p "test_evidence_qualification_2712.py"
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import evidence_qualification_2712 as eq

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
SHA_D = "d" * 64


def photo(person, sha, source, ikey=None, faces=1, active=True):
    return {
        "person": person, "sha": sha, "bytes_ref": eq.digest12(sha), "source": source,
        "image_key": ikey or "k-" + sha[:6], "faces": faces, "material": "galref:" + sha[:16],
        "active": active,
    }


def probe(**over):
    base = {"probe_bytes": set(), "cover_bytes": set(), "probe_material": set(), "units": [],
            "cast": {}, "person_from_cast": set(), "model_persons": set(), "thumb_persons": set()}
    base.update(over)
    return base


def links(person="p-1", origin="manual", verified=True, annotators=("ann-1", "ann-2")):
    return {person: {"origin": origin, "verified": verified, "annotators": list(annotators)}}


def run(photos, prb=None, lks=None, budget=100):
    return eq.qualify(photos, prb or probe(), lks if lks is not None else links(), "t", budget)


class DuplicateRejection(unittest.TestCase):
    def test_identical_row_is_counted_once(self):
        row = photo("p-1", SHA_A, "stashdb", "k1")
        res = run([dict(row), dict(row), photo("p-1", SHA_B, "theporndb", "k2")])
        self.assertEqual(res["dedup"]["duplicate_row"], 1)
        self.assertEqual(res["pairs_total"], 1)
        self.assertEqual(res["pairs_qualified"], 1)

    def test_same_bytes_in_two_sources_is_not_two_witnesses(self):
        res = run([photo("p-1", SHA_A, "stashdb", "k1"), photo("p-1", SHA_A, "theporndb", "k2")])
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("duplicate_bytes", res["reason_counts"])

    def test_bytes_claimed_by_two_persons_are_dropped_before_pairing(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb"),
                   photo("p-2", SHA_A, "stashdb"), photo("p-2", SHA_C, "theporndb")],
                  lks=dict(links(), **{"p-2": links()["p-1"]}))
        self.assertEqual(res["disputed_bytes"], 1)
        self.assertEqual(res["dedup"]["bytes_shared_across_persons"], 2)
        self.assertEqual(res["pairs_qualified"], 0)

    def test_reverse_order_input_gives_same_result(self):
        photos = [photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb"),
                  photo("p-2", SHA_C, "stashdb"), photo("p-2", SHA_D, "theporndb")]
        lks = dict(links(), **{"p-2": links()["p-1"]})
        forward, backward = run(photos, lks=lks), run(list(reversed(photos)), lks=lks)
        self.assertEqual(forward["reason_counts"], backward["reason_counts"])
        self.assertEqual(forward["pairs_qualified"], backward["pairs_qualified"])

    def test_pair_not_double_counted_in_both_directions(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")])
        self.assertEqual(res["pairs_total"], 1)

    def test_independent_unit_is_the_person_not_the_pair(self):
        photos = [photo("p-1", "%02x" % i + "a" * 62, "stashdb") for i in range(6)]
        photos += [photo("p-1", "%02x" % i + "b" * 62, "theporndb") for i in range(4)]
        res = run(photos)
        self.assertEqual(res["pairs_total"], 45)  # C(10,2): same-source pairs are counted then rejected
        self.assertEqual(res["pairs_qualified"], 24)  # 6 x 4 cross-origin combinations
        self.assertEqual(res["units_independent_persons"], 1)

    def test_same_source_never_forms_a_pair(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "stashdb")])
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("same_source_pair", res["reason_counts"])

    def test_dedup_runs_before_pairing_so_dupes_cannot_qualify(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_A, "stashdb"),
                   photo("p-1", SHA_B, "theporndb")])
        self.assertEqual(res["pairs_total"], 1)
        self.assertEqual(res["pairs_qualified"], 1)

    def test_repeated_digest_rows_in_export_are_collapsed(self):
        tmp = Path(tempfile.mkdtemp(prefix="qual-dup-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        rows = ["BEGIN",
                "\t".join(["p-1", SHA_A, "stashdb", "k1", "1", "t"]),
                "\t".join(["p-1", SHA_A, "stashdb", "k1", "1", "t"]),
                "\t".join(["p-1", SHA_B, "theporndb", "k2", "1", "t"]),
                "ROLLBACK"]
        (tmp / "raw-references.tsv").write_text("\n".join(rows) + "\n")
        photos, stats = eq.load_gallery(tmp, tmp / "inputs")
        res = run(photos)
        self.assertEqual(res["dedup"]["duplicate_row"], 1)
        self.assertEqual(stats, {})


class CircularValidation(unittest.TestCase):
    def test_link_made_by_face_model_is_rejected(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")],
                  lks=links(origin="face_model"))
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("identity_link_model_derived", res["reason_counts"])

    def test_every_model_flavoured_origin_is_rejected(self):
        for origin in ("embedding", "centroid", "phash", "auto_score", "similarity", "pipeline"):
            res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")],
                      lks=links(origin=origin))
            self.assertIn("identity_link_model_derived", res["reason_counts"], origin)

    def test_unverified_link_is_not_admitted(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")],
                  lks=links(verified=False))
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("identity_link_unverified", res["reason_counts"])

    def test_single_annotator_link_is_not_admitted(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")],
                  lks=links(annotators=("one-person",)))
        self.assertIn("single_annotator", res["reason_counts"])

    def test_missing_provenance_fails_closed_to_provisional(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")], lks={})
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertEqual(res["units_independent_persons"], 0)
        self.assertEqual(res["units_provisional_persons"], 1)
        self.assertIn("identity_link_provenance_missing", res["reason_counts"])

    def test_model_anchored_person_keeps_informative_flags_only(self):
        prb = probe(person_from_cast={"p-1"}, model_persons={"p-1"}, thumb_persons={"p-1"})
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")], prb)
        self.assertEqual(sorted(res["person_best"]["p-1"]["anchor_flags"]),
                         ["linked_thumbnail_present", "model_output_present", "scene_cast_present"])
        self.assertEqual(res["qualified_from_cast_only"], 0)
        self.assertEqual(res["qualified_from_model_only"], 0)

    def test_admission_never_rests_on_cast_model_or_thumbnail_alone(self):
        photos = [photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb"),
                  photo("p-2", SHA_C, "stashdb"), photo("p-2", SHA_D, "theporndb")]
        prb = probe(person_from_cast={"p-1", "p-2"}, model_persons={"p-1"}, thumb_persons={"p-2"})
        lks = dict(links(), **{"p-2": links()["p-1"]})
        res = run(photos, prb, lks)
        self.assertEqual(res["qualified_from_model_only"], 0)  # p-1 carries three flags, none is its only anchor
        self.assertEqual(res["qualified_from_cast_only"], 0)
        self.assertEqual(res["qualified_from_thumb_only"], 0)

    def test_gate_bites_when_the_only_anchor_is_model_output(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")],
                  probe(model_persons={"p-1"}), links())
        self.assertEqual(res["qualified_from_model_only"], 1)
        gates = eq.build_gates(res, {"available": True, "independent_units": 0, "units": 92},
                               probe(), links())
        self.assertEqual(gates["model_output_never_admitted"], "fail")

    def test_harness_label_vocabulary_is_shared_not_redefined(self):
        self.assertEqual(set(eq.ALLOWED_PROVENANCE), {"human_review"})
        self.assertTrue({"score", "cast", "verdict", "phash"} <= eq.FORBIDDEN_DERIVATION)
        self.assertEqual(set(eq.LABEL_VALUES), {"identity", "negative_class", "unresolved"})

    def test_frozen_labels_derived_from_score_and_cast_are_not_independent(self):
        tmp = Path(tempfile.mkdtemp(prefix="qual-parity-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "unit-states.jsonl").write_text(json.dumps({
            "unit": "g-1", "state": "weak", "independent_claims": 0, "role": "calibration",
            "disqualifiers": ["from_scene_cast", "not_face_level"]}) + "\n")
        (tmp / "claim-ledger.jsonl").write_text(json.dumps({
            "unit": "g-1", "person_ref": "p-1", "origin": "declared_cast",
            "disqualifiers": ["from_scene_cast"]}) + "\n")
        parity = eq.unit_parity(tmp)
        self.assertEqual(parity["independent_units"], 0)
        self.assertEqual(parity["claim_origins"]["declared_cast"], 1)

    def test_source_does_not_gain_model_capability(self):
        src = Path(eq.__file__).read_text()
        for bad in ("cv" + "2", "nump" + "y", "psycop" + "g", "socke" + "t", "urlli" + "b",
                    "subproces" + "s", "Face" + "Recognizer"):
            self.assertNotIn(bad, src)


class Leakage(unittest.TestCase):
    def test_gallery_bytes_equal_to_probe_frame(self):
        frame = "f" * 64
        prb = probe(probe_bytes={eq.digest12(frame)})
        res = run([photo("p-1", frame, "stashdb"), photo("p-1", SHA_B, "theporndb")], prb)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("gallery_probe_leakage", res["reason_counts"])

    def test_gallery_bytes_equal_to_film_cover(self):
        cover = "e" * 64
        prb = probe(cover_bytes={eq.digest12(cover)})
        res = run([photo("p-1", cover, "stashdb"), photo("p-1", SHA_B, "theporndb")], prb)
        self.assertIn("gallery_cover_leakage", res["reason_counts"])

    def test_gallery_material_pointer_equal_to_probe_material(self):
        prb = probe(probe_material={"galref:" + SHA_B[:16]})
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")], prb)
        self.assertIn("gallery_probe_material_leakage", res["reason_counts"])

    def test_name_photo_page_person_without_reference_rows_cannot_be_a_label(self):
        prb = probe(thumb_persons={"p-1"})
        res = run([photo("p-1", SHA_A, "stashdb")], prb)
        self.assertEqual(res["pairs_total"], 0)
        self.assertEqual(res["pairs_qualified"], 0)

    def test_leakage_rejected_pairs_do_not_count_as_admitted_leak(self):
        frame = "f" * 64
        prb = probe(probe_bytes={eq.digest12(frame)})
        res = run([photo("p-1", frame, "stashdb"), photo("p-1", SHA_B, "theporndb")], prb)
        self.assertEqual(res["admitted_leakage_pairs"], 0)
        gates = eq.build_gates(res, {"available": True, "independent_units": 0, "units": 92}, prb,
                               links())
        self.assertEqual(gates["leakage_blocked"], "pass")

    def test_gate_fails_when_a_leaking_pair_is_admitted(self):
        res = run([photo("p-1", SHA_A, "stashdb"), photo("p-1", SHA_B, "theporndb")])
        res["admitted_leakage_pairs"] = 3
        gates = eq.build_gates(res, {"available": True, "independent_units": 0, "units": 92},
                               probe(), links())
        self.assertEqual(gates["leakage_blocked"], "fail")

    def test_cli_end_to_end_on_synthetic_export(self):
        tmp = Path(tempfile.mkdtemp(prefix="qual-cli-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        raw = tmp / "private"
        raw.mkdir()
        (raw / "inputs").mkdir()
        (raw / "raw-references.tsv").write_text("\n".join([
            "BEGIN",
            "\t".join(["p-1", SHA_A, "stashdb", "k1", "1", "t"]),
            "\t".join(["p-1", SHA_B, "theporndb", "k2", "1", "t"]),
            "\t".join(["p-1", SHA_C, "theporndb", "k3", "3", "t"]),
            "ROLLBACK"]) + "\n")
        (raw / "raw-artwork.tsv").write_text("BEGIN\nvid-1\t" + SHA_D + "\tcover\tc.jpg\nROLLBACK\n")
        (raw / "raw-name-photos.tsv").write_text("BEGIN\np-1\t1\tperformers/nick-1.jpg\nROLLBACK\n")
        (raw / "raw-cast.tsv").write_text("BEGIN\nvid-1\tp-1\t0\nROLLBACK\n")
        (raw / "raw-cast-decisions.tsv").write_text(
            "BEGIN\nprop-1\tvid-1\tp-1\tapproved\tphash\t0.6\tmodel_referenced\tann-1\t2026-12-14\t2"
            "\tann-1,ann-2\nROLLBACK\n")
        (raw / "raw-face-decisions.tsv").write_text(
            "BEGIN\nvid-1\tp-9\t0.7\t0.1\t1\tcandidate\tmv1\nROLLBACK\n")
        (raw / "raw-sface-covers.jsonl").write_text(json.dumps(
            {"video_id": "vid-1", "performer_id": "p-1", "level": "candidate"}) + "\n")
        (raw / "inputs" / "material.jsonl").write_text(json.dumps(
            {"unit": "g-1", "kind": "cover", "moment": "poster", "bytes_ref": eq.digest12(SHA_D),
             "material_ref": "mat-1", "sha256": SHA_D, "path": "/secret/media/x.jpg"}) + "\n")
        (raw / "inputs" / "proposals.jsonl").write_text(json.dumps(
            {"unit": "g-1", "person_ref": "p-1", "model": "sface-pipeline", "similarity": 0.67}) + "\n")
        (raw / "manifest.jsonl").write_text(json.dumps(
            {"group_ref": "g-1", "role": "calibration", "frame_material_state": "absent_locally",
             "image_ref": eq.digest12(SHA_D)}) + "\n")
        (raw / "salt.bin").write_bytes(b"0123456789abcdef" * 2)
        prior = tmp / "prior"
        prior.mkdir()
        (prior / "unit-states.jsonl").write_text(json.dumps(
            {"unit": "g-1", "role": "calibration", "state": "weak",
             "independent_claims": 0}) + "\n")
        (prior / "claim-ledger.jsonl").write_text(json.dumps(
            {"unit": "g-1", "person_ref": "p-1", "origin": "human_review",
             "disqualifiers": ["not_blind_to_prediction", "single_annotator"]}) + "\n")
        out = tmp / "out"
        argv = ["--raw-dir", str(raw), "--manifest", str(raw / "manifest.jsonl"),
                "--salt", str(raw / "salt.bin"), "--labels-dir", str(prior),
                "--out", str(out), "--run-id", "cli-1",
                "--base", "origin/main/test"]
        with redirect_stdout(io.StringIO()) as cap:
            code = eq.main(argv)
        first = cap.getvalue()
        self.assertEqual(code, 0)
        payload = json.loads((out / "cli-1" / "evidence-qualification.json").read_text())
        printed = json.loads(first)
        self.assertEqual(printed["privacy_findings"], [])
        self.assertEqual(printed["gates"]["link_provenance_available"], "blocked")
        self.assertEqual(printed["gates"]["unit_level_labels"], "measured_zero")
        self.assertEqual(printed["privacy_findings"], [])
        self.assertEqual(payload["qualification"]["pairs_qualified"], 0)
        self.assertEqual(payload["qualification"]["photos_in"], 3)
        self.assertEqual(payload["inputs"]["link_provenance_rows"], 0)
        self.assertEqual(payload["qualification"]["frame_states"], {"absent_locally": 1})
        self.assertEqual(payload["qualification"]["units_with_frame"], 0)
        self.assertEqual(payload["gates"]["frames_available_offline"], "absent")
        self.assertEqual(payload["material_kinds"], {"cover": 1})
        self.assertTrue((out / "cli-1" / "privacy-scan.json").is_file())
        self.assertTrue((out / "cli-1" / "person-evidence.jsonl").is_file())
        self.assertTrue((out / "cli-1" / "report.md").is_file())
        self.assertEqual(oct((out / "cli-1" / "evidence-qualification.json").stat().st_mode)[-3:],
                         "600")
        self.assertNotIn("/secret/media", (out / "cli-1" / "evidence-qualification.json").read_text())
        self.assertEqual(payload["parity"]["independent_units"], 0)
        self.assertEqual(payload["parity"]["claim_origins"], {"human_review": 1})
        with redirect_stdout(io.StringIO()) as again:
            eq.main(argv)
        self.assertEqual(again.getvalue(), first)


class FrameGapReporting(unittest.TestCase):
    """P2-3: the frame blocker must follow the export, not one frozen snapshot."""

    def blockers_for(self, states, cover=0, frames=0, with_frame=None):
        res = {"units_independent_persons": 0, "units_provisional_persons": 0,
               "units_with_frame": (states.get("present_locally", 0)
                                    if with_frame is None else with_frame),
               "frame_states": states, "material_cover_rows": cover,
               "material_frame_rows": frames, "dedup": {}, "admitted_leakage_pairs": 0,
               "pairs_qualified": 0, "pairs_provisional": 0, "qualified_from_model_only": 0,
               "qualified_from_cast_only": 0, "qualified_from_thumb_only": 0}
        prb = probe(units=[{"frame_material_state": state}
                           for state, count in states.items() for _ in range(count)])
        return eq.blockers(res, prb, links(), {}), res

    def texts(self, out):
        return [item for item in out if item.startswith("frames_not_local")
                or item.startswith("frame_material_state_not_recorded")]

    def test_no_frame_blocker_when_every_unit_has_a_frame(self):
        out, _ = self.blockers_for({"present_locally": 3}, cover=1, frames=2, with_frame=3)
        self.assertEqual(self.texts(out), [])

    def test_blocker_counts_only_the_units_without_a_frame(self):
        out, _ = self.blockers_for({"present_locally": 2, "absent_locally": 1},
                                   cover=1, frames=0, with_frame=2)
        self.assertEqual(len(self.texts(out)), 1)
        self.assertIn("1/3 sample units have no local frame", self.texts(out)[0])
        self.assertIn("absent_locally=1", self.texts(out)[0])

    def test_frame_material_is_not_reported_as_covers(self):
        out, _ = self.blockers_for({"present_locally": 2, "absent_locally": 1},
                                   cover=1, frames=4, with_frame=2)
        self.assertIn("1 cover/poster and 4 frame material rows", self.texts(out)[0])
        self.assertNotIn("cannot be produced offline", self.texts(out)[0])

    def test_cover_only_snapshot_keeps_the_informative_sentence(self):
        out, _ = self.blockers_for({"absent_locally": 3}, cover=5, frames=0, with_frame=0)
        self.assertIn("cannot be produced offline", self.texts(out)[0])
        self.assertIn("3/3 sample units have no local frame", self.texts(out)[0])

    def test_unrecorded_state_is_unknown_not_missing(self):
        out, res = self.blockers_for({None: 3}, cover=0, frames=0, with_frame=0)
        self.assertEqual(len(self.texts(out)), 1)
        self.assertTrue(self.texts(out)[0].startswith("frame_material_state_not_recorded"))
        self.assertNotIn("no local frame", self.texts(out)[0])
        gates = eq.build_gates(res, {"available": False}, probe(units=[{}, {}, {}]), links())
        self.assertEqual(gates["frames_available_offline"], "absent")

    def test_partly_recorded_sample_reports_both_numbers_separately(self):
        out, _ = self.blockers_for({"present_locally": 1, "absent_locally": 1, None: 1},
                                   cover=1, frames=1, with_frame=1)
        self.assertIn("1/3 sample units have no local frame", self.texts(out)[0])
        self.assertEqual([item for item in out
                          if item.startswith("frame_material_state_not_recorded")][0],
                         "frame_material_state_not_recorded: 1/3 sample units carry no "
                         "frame_material_state, so their frame availability is unknown")


class Statistics(unittest.TestCase):
    def test_clopper_pearson_zero_errors_matches_rule_of_three(self):
        self.assertAlmostEqual(eq.clopper_pearson_upper(0, 300), 0.00995, places=4)

    def test_target_unit_count_for_one_in_a_thousand(self):
        self.assertEqual(eq.min_units_for_rate(0.001), 2995)

    def test_no_interval_is_claimed_without_data(self):
        self.assertEqual(eq.clopper_pearson_upper(0, 0), 1.0)


if __name__ == "__main__":
    unittest.main()
