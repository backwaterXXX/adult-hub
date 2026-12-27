#!/usr/bin/env python3
"""Offline correctness and leakage tests for the night-2612 SFace evaluator.

Synthetic fixtures only: no catalog, no media bytes, no network, no production
paths, and no reads outside a temporary directory.
Run: PYTHONPATH=. python3 -B -m unittest discover -s tests -p
"test_sface_offline_eval_2612.py"
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import sface_offline_eval_2612 as ev

TOOL = str(Path(__file__).resolve().parents[1] / "tools" / "sface_offline_eval_2612.py")
PERSONS = {"p-a": 0, "p-b": 1, "p-c": 2}


def label_row(face: str = "f1", unit: str = "g-1", person: str = "p-a",
              **overrides) -> dict:
    row = {"unit": unit, "face_ref": face, "person_ref": person, "label": "present",
           "moment": "00:04:00", "face_evidence_ref": "job:7", "annotators": ["ann-1", "ann-2"],
           "reviewed_blind": True, "provenance": "human_review", "derived_from": [],
           "level": "face", "origin": "human_review"}
    row.update(overrides)
    return row


def probe_row(unit: str = "g-1", face: str = "f1", person: str = "p-a",
              role: str = "test") -> dict:
    return {"unit": unit, "face_ref": face, "role": role, "bytes_ref": f"{unit}-{face}",
            "material_ref": f"frame:{unit}:{face}", "embedding": ev._basis(PERSONS[person], 0.9),
            "model_version": "sface-sha256:stub"}


def gallery_row(person: str = "p-a", ref: str = "r1") -> dict:
    return {"person_ref": person, "ref_id": f"{person}-{ref}", "bytes_ref": f"{person}-{ref}",
            "material_ref": f"galref:{person}-{ref}", "provenance": "blind_label_enrollment",
            "embedding": ev._basis(PERSONS[person], 0.6)}


class LabelIndependence(unittest.TestCase):
    def test_blind_two_annotator_face_row_is_usable(self) -> None:
        usable, codes, notes = ev.judge_label_row(label_row(), set(), frozenset())
        self.assertTrue(usable, codes)
        self.assertEqual(codes, [])
        self.assertEqual(notes, [])

    def test_single_annotator_is_rejected(self) -> None:
        usable, codes, _ = ev.judge_label_row(label_row(annotators=["ann-1"]),
                                             set(), frozenset())
        self.assertFalse(usable)
        self.assertIn("single_annotator", codes)

    def test_scene_cast_cannot_label_a_face(self) -> None:
        usable, codes, _ = ev.judge_label_row(
            label_row(origin="declared_cast", support="cast", person_ref="p-a#name"),
            set(), frozenset())
        self.assertFalse(usable)
        for code in ("from_scene_cast", "identity_key_unverified", "origin_not_human"):
            self.assertIn(code, codes)

    def test_model_output_cannot_label_its_own_evaluation(self) -> None:
        usable, codes, _ = ev.judge_label_row(
            label_row(origin="model_face_decision", derived_from=["similarity"]),
            set(), frozenset())
        self.assertFalse(usable)
        self.assertIn("from_model_output", codes)
        self.assertIn("origin_not_human", codes)

    def test_evaluation_gallery_membership_is_not_a_label(self) -> None:
        usable, codes, _ = ev.judge_label_row(label_row(support="gallery"),
                                             set(), frozenset())
        self.assertFalse(usable)
        self.assertIn("from_evaluation_gallery", codes)

    def test_declared_photo_binding_is_not_a_label(self) -> None:
        usable, codes, _ = ev.judge_label_row(label_row(support="declared_photos"),
                                            set(), frozenset())
        self.assertFalse(usable)
        self.assertIn("self_declared_photos", codes)

    def test_non_blind_review_is_rejected(self) -> None:
        usable, codes, _ = ev.judge_label_row(label_row(reviewed_blind=False),
                                             set(), frozenset())
        self.assertFalse(usable)
        self.assertIn("not_blind_to_prediction", codes)

    def test_model_hint_key_breaks_blindness(self) -> None:
        usable, codes, _ = ev.judge_label_row(label_row(model_hint=True),
                                             set(), frozenset())
        self.assertFalse(usable)
        self.assertIn("not_blind_to_prediction", codes)

    def test_missing_face_binding_is_rejected(self) -> None:
        for overrides in ({"face_ref": None}, {"moment": "unknown"},
                          {"face_evidence_ref": ""}, {"level": "file"}):
            usable, codes, _ = ev.judge_label_row(label_row(**overrides), set(), frozenset())
            self.assertFalse(usable, overrides)
            self.assertTrue({"not_face_level", "no_face_binding"} & set(codes), codes)

    def test_shared_account_is_not_an_annotator(self) -> None:
        shared = hashlib.sha256(b"shared_ops").hexdigest()[:12]
        usable, codes, _ = ev.judge_label_row(
            label_row(annotators=["ann-1", shared]), set(), frozenset({shared}))
        self.assertFalse(usable)
        self.assertIn("actor_not_attributable", codes)
        self.assertIn("single_annotator", codes)

    def test_incomplete_row_is_rejected(self) -> None:
        for overrides in ({"label": "maybe"}, {"unit": ""}, {"person_ref": "#id"}):
            usable, codes, _ = ev.judge_label_row(label_row(**overrides), set(), frozenset())
            self.assertFalse(usable, overrides)
            self.assertIn("incomplete_row", codes)

    def test_prior_proposal_is_flagged_not_accepted(self) -> None:
        _, _, notes = ev.judge_label_row(label_row(), {("g-1", "p-a")}, frozenset())
        self.assertEqual(notes, ["prior_proposal_overlap"])

    def test_disagreement_on_one_face_is_a_conflict(self) -> None:
        split = ev.split_labels([label_row(), label_row(person="p-b")], set(), frozenset())
        self.assertEqual(split["conflict_faces"], ["g-1|f1"])
        self.assertEqual(split["accepted"], [])
        self.assertEqual(split["state"], "no_data")

    def test_no_labels_never_becomes_a_zero(self) -> None:
        split = ev.split_labels([], set(), frozenset())
        self.assertEqual(split["accepted"], [])
        self.assertEqual(split["state"], "no_data")
        self.assertEqual(split["reason"], "no_independent_face_labels")

    def test_rate_on_empty_denominator_is_no_data(self) -> None:
        block = ev.rate(0, 0)
        self.assertEqual(block["state"], "no_data")
        self.assertIsNone(block["value"])


class DuplicationAndLeakage(unittest.TestCase):
    def test_repeated_face_reference_counts_once(self) -> None:
        rows = [probe_row(), probe_row(), probe_row(face="f2", person="p-b")]
        probes, stats = ev.dedupe_probes(rows)
        self.assertEqual(stats["duplicate_face_ref"], 1)
        self.assertEqual(len(probes), 2)

    def test_identical_vector_inside_a_unit_is_collapsed(self) -> None:
        rows = [probe_row(face="f1"), probe_row(face="f1b")]
        _, stats = ev.dedupe_probes(rows)
        self.assertEqual(stats["near_duplicate_vector"], 1)

    def test_same_bytes_in_two_units_are_not_two_faces(self) -> None:
        rows = [probe_row(unit="g-1", face="f1"), probe_row(unit="g-2", face="f1",
                                                           person="p-b")]
        rows[1]["bytes_ref"] = rows[0]["bytes_ref"]
        _, stats = ev.dedupe_probes(rows)
        self.assertEqual(stats["duplicate_bytes"], 1)

    def test_empty_embedding_is_reported_not_scored(self) -> None:
        probes, stats = ev.dedupe_probes([{"unit": "g", "face_ref": "f", "embedding": []}])
        self.assertEqual(probes, [])
        self.assertEqual(stats["empty_embedding"], 1)

    def test_gallery_entry_built_from_the_probe_is_dropped(self) -> None:
        probes, _ = ev.dedupe_probes([probe_row()])
        ref = gallery_row()
        ref["bytes_ref"] = probes[0]["bytes_ref"]
        kept, stats = ev.exclude_leakage([ref], probes)
        self.assertEqual(kept, [])
        self.assertEqual(stats["dropped_same_bytes"], 1)

    def test_gallery_entry_from_the_probe_frame_is_dropped(self) -> None:
        probes, _ = ev.dedupe_probes([probe_row()])
        ref = gallery_row()
        ref["material_ref"] = probes[0]["material_ref"]
        kept, stats = ev.exclude_leakage([ref], probes)
        self.assertEqual(kept, [])
        self.assertEqual(stats["dropped_same_material"], 1)

    def test_copied_vector_is_dropped_even_with_fresh_bytes(self) -> None:
        probes, _ = ev.dedupe_probes([probe_row()])
        ref = gallery_row()
        ref["embedding"] = probes[0]["embedding"]
        ref["digest"] = probes[0]["digest"]
        kept, stats = ev.exclude_leakage([ref], probes)
        self.assertEqual(kept, [])
        self.assertEqual(stats["dropped_copied_vector"], 1)

    def test_one_image_bound_to_two_identities_is_dropped(self) -> None:
        rows = [gallery_row("p-a", "shared"), gallery_row("p-b", "shared")]
        for row in rows:
            row["bytes_ref"] = "same-bytes"
        kept, stats = ev.dedupe_gallery(rows)
        self.assertEqual(stats["conflicting_bytes"], 1)
        self.assertEqual(kept, [])

    def test_duplicate_gallery_reference_collapses(self) -> None:
        kept, stats = ev.dedupe_gallery([gallery_row(), gallery_row()])
        self.assertEqual(stats["duplicate_ref"], 1)
        self.assertEqual(len(kept), 1)

    def test_role_split_is_enforced(self) -> None:
        probes, _ = ev.dedupe_probes([probe_row(role="calibration")])
        gates = ev.role_gates(probes, [], {"g-1": "test"})
        self.assertGreater(gates["violation_count"], 0)
        self.assertIn("unit_in_multiple_roles", gates["violations"])

    def test_clean_roles_pass_the_gate(self) -> None:
        probes, _ = ev.dedupe_probes([probe_row(unit="g-1", role="calibration"),
                                     probe_row(unit="g-2", role="test")])
        gates = ev.role_gates(probes, [], {"g-1": "calibration", "g-2": "test"})
        self.assertEqual(gates["violation_count"], 0)


def labelled_fixture() -> dict:
    """Synthetic probe/gallery fixture shared by the scoring and gate tests.

    Deterministic basis vectors only: no model, no media, no catalog reads.
    """
    units = (("g-c1", "calibration", "p-a"), ("g-c2", "calibration", "p-b"),
             ("g-t1", "test", "p-a"), ("g-t2", "test", "p-c"))
    observations = [probe_row(unit, f"{unit}-f1", person, role)
                    for unit, role, person in units]
    observations += [probe_row(unit, f"{unit}-f2", "p-a", role)
                     for unit, role in (("g-t1", "test"), ("g-t2", "test"))]
    for row in observations:
        if row["face_ref"].endswith("f2"):
            row["embedding"] = ev._basis(7, 0.05)
    probes, _ = ev.dedupe_probes(observations)
    gallery, _ = ev.dedupe_gallery([gallery_row(p) for p in PERSONS])
    gallery, leak = ev.exclude_leakage(gallery, probes)
    for probe in probes:
        if probe["face_ref"].endswith("f1"):
            probe["label_person"] = max(PERSONS,
                                        key=lambda p: (ev.cosine(
                                            probe["embedding"], ev._basis(PERSONS[p], 0.9)),
                                            p))
            probe["expect"] = "present"
        else:
            probe["label_person"] = "nobody"
            probe["expect"] = "absent"
    pairs = ev.verification_pairs(probes, gallery)
    selection = ev.select_threshold(pairs["genuine"], pairs["impostor"], 0.0)
    return {"units": units, "probes": probes, "gallery": gallery, "leak": leak,
            "pairs": pairs, "selection": selection}


def clean_labels() -> dict:
    """Accepted face-level label rows for `labelled_fixture`, plus the census around them."""
    rows = [label_row(unit=f"{unit}", face=f"{unit}-f1", person=person)
            for unit, role, person in (("g-c1", "calibration", "p-a"),
                                       ("g-c2", "calibration", "p-b"),
                                       ("g-t1", "test", "p-a"), ("g-t2", "test", "p-c"))]
    return ev.split_labels(rows, set(), frozenset())


def runnable_capability() -> dict:
    """The pinned runtime as it would look on a host that really has cv2 + numpy."""
    return {"state": "runnable", "blockers": [], "models": [{"name": "sface",
                                                             "state": "present"}],
            "modules": dict.fromkeys(ev.RUNTIME_MODULES, True)}


def runtime_stub(root: str) -> tuple[str, str]:
    """A temp directory that makes the interpreter's own module census honest-but-satisfied.

    Synthetic: three empty marker modules plus a weight file and its digest. Nothing is
    installed, imported or loaded, and no real OpenCV is claimed for this host.
    """
    stub = os.path.join(root, "runtime-census-stub")
    os.makedirs(stub, mode=0o700, exist_ok=True)
    for name in ev.RUNTIME_MODULES:
        Path(stub, f"{name}.py").write_text("# census marker only, never imported\n",
                                            encoding="utf-8")
    blob = b"synthetic-pinned-weight"
    weight = os.path.join(stub, "sface.bin")
    Path(weight).write_bytes(blob)
    manifest = os.path.join(stub, "models.json")
    Path(manifest).write_text(json.dumps([{"name": "sface", "weights": "sface.bin",
                                          "sha256": hashlib.sha256(blob).hexdigest()}]),
                              encoding="utf-8")
    return stub, manifest


def cli(argv: list[str], on_path: str = "") -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    if on_path:
        environment["PYTHONPATH"] = os.pathsep.join(
            [on_path, environment.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    return subprocess.run([sys.executable, "-B", TOOL, *argv], capture_output=True,
                          text=True, env=environment)


class Scoring(unittest.TestCase):
    def setUp(self) -> None:
        self.__dict__.update(labelled_fixture())

    def test_threshold_comes_from_calibration_only(self) -> None:
        self.assertEqual(self.selection["state"], "measured")
        self.assertEqual(self.selection["calibration_genuine"], 2)
        self.assertEqual(self.selection["calibration_impostor"], 4)
        self.assertLessEqual(self.selection["calibration_fpr"], 0.0)

    def test_threshold_grid_is_dense_and_ordered(self) -> None:
        self.assertEqual(len(ev.THRESHOLDS), 29)
        self.assertEqual(list(ev.THRESHOLDS), sorted(ev.THRESHOLDS))

    def test_no_calibration_leaves_the_point_unverified(self) -> None:
        only_test = {"genuine": [p for p in self.pairs["genuine"] if p["role"] == "test"],
                     "impostor": [p for p in self.pairs["impostor"] if p["role"] == "test"]}
        picked = ev.select_threshold(only_test["genuine"], only_test["impostor"], 0.0)
        self.assertEqual(picked["state"], "unverified")
        self.assertIsNone(picked["threshold"])
        metrics = ev.verification_metrics(only_test["genuine"], only_test["impostor"],
                                         picked["threshold"], "test")
        self.assertEqual(metrics["state"], "unverified")

    def test_measured_verification_has_intervals(self) -> None:
        metrics = ev.verification_metrics(self.pairs["genuine"], self.pairs["impostor"],
                                          self.selection["threshold"], "test")
        self.assertEqual(metrics["state"], "measured")
        self.assertEqual(metrics["tpr"]["value"], 1.0)
        self.assertEqual(metrics["far_at_threshold"]["value"], 0.0)
        self.assertIsNotNone(metrics["tpr"]["ci95"][1])

    def test_absent_faces_are_scored_as_false_accepts_not_pairs(self) -> None:
        self.assertTrue(all(not p["face_ref"].endswith("f2")
                            for p in self.pairs["genuine"] + self.pairs["impostor"]))
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"], 0.05,
                                 10_000)
        self.assertEqual(ident["by_role"]["test"]["false_accept_absent"]["value"], 0.0)
        self.assertEqual(ident["by_role"]["test"]["rank1"]["value"], 1.0)

    def test_no_data_role_is_not_zero(self) -> None:
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"], 0.05,
                                 10_000)
        pilot = ident["by_role"]["pilot"]
        self.assertEqual(pilot["state"], "no_data")
        self.assertIsNone(pilot["rank1"]["value"])

    def test_margin_rejects_a_close_second(self) -> None:
        loose = ev.identification(self.probes, self.gallery, 0.0, 0.9, 10_000)
        self.assertEqual(loose["by_role"]["test"]["decision_coverage"]["value"], 0.0)

    def test_film_level_uses_exact_bound(self) -> None:
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"], 0.05,
                                 10_000)
        film = ident["film_level"]
        self.assertEqual(film["state"], "measured")
        self.assertEqual(film["upper_method"], "exact_zero_events")
        self.assertGreater(film["upper_95_one_sided"], ev.WRONG_FILM_TARGET)
        self.assertFalse(film["goal_met"])

    def test_one_wrong_unit_moves_the_bound(self) -> None:
        clean = ev.identification(self.probes, self.gallery, self.selection["threshold"], 0.05,
                                 10_000)["film_level"]
        broken = [dict(p) for p in self.probes]
        broken[2]["label_person"] = "p-c"
        dirty = ev.identification(broken, self.gallery, self.selection["threshold"], 0.05,
                                 10_000)["film_level"]
        self.assertGreater(dirty["units_with_wrong_assignment"], 0)
        self.assertGreaterEqual(dirty["upper_95_one_sided"], clean["upper_95_one_sided"])

    def test_cut_gallery_is_reported_as_truncation_and_refuses_the_decision(self) -> None:
        """Synthetic fixture: a capped scan is a lower bound, so it carries no decision."""
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"], 0.0, 1)
        self.assertGreater(ident["truncated_queries"], 0)
        self.assertEqual(ident["eligible_queries"], 0)
        self.assertEqual(ident["film_level"]["decisions"], 0)
        self.assertFalse(ident["film_level"]["goal_met"])
        self.assertEqual(ident["film_level"]["state"], "incomparable")
        self.assertIn("gallery_truncated",
                      ident["by_role"]["test"]["blocked_by"])
        self.assertEqual(ident["by_role"]["test"]["void_queries"],
                         ident["by_role"]["test"]["queries"])
        self.assertIsNone(ident["by_role"]["test"]["rank1"]["value"],
                          "a cut scan must not be scored as a rank claim")
        gate = ev.decision_gate([], self.selection, ident)
        self.assertFalse(gate["authorised"])
        self.assertEqual(gate["state"], "blocked")
        self.assertTrue(any(b.startswith("gallery_truncated") for b in gate["blockers"]),
                        gate["blockers"])
        self.assertFalse(gate["goal_met"])

    def test_roomy_gallery_keeps_the_decision_it_earned(self) -> None:
        """Positive counterpart: the same probes, uncapped, stay measured and authorised."""
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"],
                                  0.05, 10_000)
        self.assertEqual(ident["truncated_queries"], 0)
        self.assertEqual(ident["eligible_queries"], ident["queries"])
        self.assertEqual(ident["film_level"]["state"], "measured")
        self.assertGreater(ident["film_level"]["decisions"], 0)
        gate = ev.decision_gate([], self.selection, ident)
        self.assertEqual(gate["blockers"], [], gate["blockers"])
        self.assertTrue(gate["authorised"])

    def test_coverage_counts_labels_and_units(self) -> None:
        labels = ev.split_labels([label_row(unit="g-t1", face="g-t1-f1")], set(), frozenset())
        cov = ev.coverage(self.probes, labels, {"g-t1": "test"})
        self.assertEqual(cov["faces_with_independent_label"], 1)
        self.assertEqual(cov["unit_coverage"]["denominator"], 1)

    def test_uncertainty_states_the_sample_size_needed(self) -> None:
        labels = ev.split_labels([], set(), frozenset())
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"], 0.05,
                                 10_000)
        unc = ev.uncertainty(labels, ident["film_level"], self.probes)
        self.assertEqual(unc["state"], "no_data")
        self.assertGreater(unc["clean_units_needed_for_1_per_1000"], 2900)


class DecisionGates(unittest.TestCase):
    """Every gate that must refuse a decision: positive and negative case each.

    All fixtures are synthetic basis vectors; nothing here reads a catalog, media or
    model weights.
    """

    def setUp(self) -> None:
        self.__dict__.update(labelled_fixture())
        self.labels = clean_labels()
        self.gates = ev.role_gates(self.probes, self.labels["accepted"],
                                   ev.attested_roles([
                                       {"unit": unit, "role": role}
                                       for unit, role, _ in self.units]))
        self.gallery_stats = ev.dedupe_gallery([gallery_row(p) for p in PERSONS])[1]

    # ---- FPR budget / Youden substitute -------------------------------------------
    def test_a_reachable_budget_still_selects_an_operating_point(self) -> None:
        picked = ev.select_threshold(self.pairs["genuine"], self.pairs["impostor"], 0.5)
        self.assertEqual(picked["state"], "measured")
        self.assertTrue(picked["decides"])
        self.assertIsNotNone(picked["threshold"])
        self.assertEqual(ev.selection_blocker(picked), "")

    def test_unreachable_budget_refuses_instead_of_falling_back_to_youden(self) -> None:
        hostile = [dict(p, cosine=0.99) for p in self.pairs["impostor"]]
        picked = ev.select_threshold(self.pairs["genuine"], hostile, 0.0)
        self.assertEqual(picked["state"], "unverified")
        self.assertEqual(picked["reason"], "fpr_budget_unreachable")
        self.assertIsNone(picked["threshold"])
        self.assertFalse(picked["decides"])
        self.assertEqual(picked["fallback"], "none")
        self.assertEqual(ev.selection_blocker(picked), "fpr_budget_unreachable")
        self.assertEqual(picked["closest_fpr"], 1.0)  # how far off the budget is, unused
        dump = json.dumps(picked).lower()
        self.assertNotIn("youden", dump, "no substitute threshold may be named or used")

    def test_a_refused_point_leaves_accuracy_unverified_not_measured(self) -> None:
        hostile = [dict(p, cosine=0.99) for p in self.pairs["impostor"]]
        picked = ev.select_threshold(self.pairs["genuine"], hostile, 0.0)
        metrics = ev.verification_metrics(self.pairs["genuine"], hostile,
                                         picked["threshold"], "test")
        self.assertEqual(metrics["state"], "unverified")
        self.assertNotIn("tpr", metrics)
        self.assertIn("fpr_budget_unreachable",
                      ev.decision_gate([], picked, ev.identification(
                          self.probes, self.gallery, None, 0.05, 10_000))["blockers"])

    def test_no_calibration_pairs_is_also_a_refusal(self) -> None:
        only_test = [p for p in self.pairs["genuine"] if p["role"] == "test"]
        picked = ev.select_threshold(only_test, self.pairs["impostor"], 0.0)
        self.assertEqual(picked["reason"], "no_calibration_pairs")
        self.assertIsNone(picked["threshold"])

    # ---- roles ----------------------------------------------------------------------
    def test_roles_attested_in_the_state_file_pass(self) -> None:
        self.assertEqual(self.gates["violations"], [], self.gates)
        self.assertEqual(self.gates["state"], "measured")

    def test_roles_without_attestation_are_a_violation(self) -> None:
        census = ev.role_gates(self.probes, self.labels["accepted"], {})
        self.assertIn("roles_not_attested", census["violations"])
        self.assertIn("unit_role_violation:roles_not_attested",
                      ev.run_blockers(self.labels, self.probes, self.gallery, self.leak,
                                      census, runnable_capability(),
                                      ["sface-sha256:stub"], self.gallery_stats))

    def test_a_unit_claiming_a_role_it_was_not_attested_with_is_a_mismatch(self) -> None:
        census = ev.role_gates(self.probes, self.labels["accepted"],
                              {unit: {"test"} for unit, _, _ in self.units})
        self.assertIn("role_claim_mismatch", census["violations"])

    def test_a_unit_recorded_in_two_roles_in_the_states_file_conflicts(self) -> None:
        roles = ev.attested_roles([{"unit": "g-c1", "role": "calibration"},
                                  {"unit": "g-c1", "role": "test"}])
        self.assertEqual(roles, {"g-c1": {"calibration", "test"}})
        self.assertIn("unit_roles_conflict_in_states",
                      ev.role_gates([], self.labels["accepted"], roles)["violations"])

    def test_a_role_list_in_the_states_file_is_read_as_a_set(self) -> None:
        census = ev.role_gates([probe_row("g-c1", "g-c1-f1", "p-a", "calibration")],
                              [], {"g-c1": ["calibration"]})
        self.assertEqual(census["violation_count"], 0)

    def test_an_unlabelled_unit_only_needs_its_role_attested(self) -> None:
        census = ev.role_gates(self.probes, [{"unit": "ghost"}],
                              {unit: role for unit, role, _ in self.units})
        self.assertIn("roles_not_attested", census["violations"])
        self.assertEqual(census["multi_role_units"], 0)

    # ---- model version --------------------------------------------------------------
    def test_one_model_version_needs_no_blocker(self) -> None:
        codes = ev.run_blockers(self.labels, self.probes, self.gallery, self.leak,
                               self.gates, runnable_capability(),
                               ["sface-sha256:stub"], self.gallery_stats)
        self.assertEqual(codes, [], codes)

    def test_two_model_versions_block_the_run(self) -> None:
        mixed = [dict(p) for p in self.probes]
        mixed[0]["model_version"] = "sface-sha256:other"
        versions = sorted({p["model_version"] for p in mixed})
        self.assertEqual(len(versions), 2)
        codes = ev.run_blockers(self.labels, mixed, self.gallery, self.leak, self.gates,
                               runnable_capability(), versions, self.gallery_stats)
        self.assertIn("multiple_model_versions:" + "+".join(versions), codes)

    def test_an_unrecorded_model_version_blocks_the_run(self) -> None:
        codes = ev.run_blockers(self.labels, self.probes, self.gallery, self.leak, self.gates,
                               runnable_capability(), [], self.gallery_stats)
        self.assertIn("model_version_unrecorded", codes)

    # ---- runtime --------------------------------------------------------------------
    def test_a_pinned_runnable_runtime_is_not_a_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blob = b"pinned-sface-weight"
            Path(tmp, "sface.onnx").write_bytes(blob)
            Path(tmp, "models.json").write_text(json.dumps(
                [{"name": "sface", "weights": "sface.onnx",
                  "sha256": hashlib.sha256(blob).hexdigest()}]), encoding="utf-8")
            report = ev.capability_report(os.path.join(tmp, "models.json"),
                                         dict.fromkeys(ev.RUNTIME_MODULES, True))
            self.assertEqual(report["state"], "runnable", report)
            self.assertEqual(report["blockers"], [])

    def test_a_missing_optional_module_alone_does_not_block(self) -> None:
        modules = dict.fromkeys(ev.RUNTIME_MODULES, True)
        modules["PIL"] = False
        report = ev.capability_report("", modules)
        self.assertNotIn("PIL", report["blockers"])

    def test_a_missing_required_module_blocks_the_runtime(self) -> None:
        modules = dict.fromkeys(ev.RUNTIME_MODULES, True)
        modules["cv2"] = False
        report = ev.capability_report("", modules)
        self.assertEqual(report["state"], "not_runnable")
        self.assertIn("cv2", report["blockers"])

    def test_the_runtime_gap_alone_is_enough_to_void_the_decision(self) -> None:
        codes = ev.run_blockers(self.labels, self.probes, self.gallery, self.leak, self.gates,
                               ev.capability_report("", dict.fromkeys(ev.RUNTIME_MODULES, False)),
                               ["sface-sha256:stub"], self.gallery_stats)
        self.assertTrue(any(c.startswith("sface_runtime_not_runnable") for c in codes), codes)
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"],
                                 0.05, 10_000, tuple(codes))
        gate = ev.decision_gate(codes, self.selection, ident)
        self.assertEqual(gate["state"], "blocked")
        self.assertFalse(gate["authorised"])
        self.assertFalse(gate["goal_met"])
        self.assertEqual(ident["film_level"]["decisions"], 0)
        self.assertEqual(ident["by_role"]["test"]["state"], "blocked")

    # ---- leakage --------------------------------------------------------------------
    def test_a_clean_gallery_reports_no_leakage_blocker(self) -> None:
        self.assertEqual(self.leak["dropped_same_bytes"], 0)
        self.assertEqual(self.leak["touched_probes"], [])
        self.assertEqual(self.leak["touched_probe_count"], 0)

    def test_a_gallery_row_built_from_a_probe_voids_that_query(self) -> None:
        gallery, _ = ev.dedupe_gallery([gallery_row(p) for p in PERSONS]
                                      + [{"person_ref": "p-x", "ref_id": "leak-1",
                                          "bytes_ref": self.probes[0]["bytes_ref"],
                                          "material_ref": "galref:leak",
                                          "embedding": ev._basis(5, 0.6)}])
        gallery, leak = ev.exclude_leakage(gallery, self.probes)
        self.assertEqual(leak["touched_probes"], [f"{self.probes[0]['unit']}|"
                                                 f"{self.probes[0]['face_ref']}"])
        codes = ev.run_blockers(self.labels, self.probes, gallery, leak, self.gates,
                               runnable_capability(), ["sface-sha256:stub"],
                               self.gallery_stats)
        self.assertTrue(any(c.startswith("gallery_probe_leakage") for c in codes), codes)
        probes = [dict(p, leaked=(p["unit"], p["face_ref"]) ==
                       (self.probes[0]["unit"], self.probes[0]["face_ref"]))
                  for p in self.probes]
        ident = ev.identification(probes, gallery, self.selection["threshold"], 0.05, 10_000)
        self.assertEqual(ident["leaked_queries"], 1)
        self.assertIn("gallery_leakage_query:1",
                      ev.decision_gate([], self.selection, ident)["blockers"])

    def test_one_image_bound_to_two_people_blocks_the_run(self) -> None:
        rows = [gallery_row("p-a"), gallery_row("p-a", "r2"), gallery_row("p-b"),
                gallery_row("p-c")]
        rows.append({"person_ref": "p-b", "ref_id": "amb-1", "bytes_ref": rows[0]["bytes_ref"],
                    "material_ref": "galref:amb", "embedding": ev._basis(6, 0.6),
                    "provenance": "blind_label_enrollment"})
        gallery, stats = ev.dedupe_gallery(rows)
        self.assertGreater(stats["conflicting_bytes"], 0)
        codes = ev.run_blockers(self.labels, self.probes, gallery, self.leak, self.gates,
                               runnable_capability(), ["sface-sha256:stub"], stats)
        self.assertIn(f"cross_person_bytes:{stats['conflicting_bytes']}", codes)

    # ---- single-person gallery ------------------------------------------------------
    def test_a_one_person_gallery_cannot_be_compared_and_decides_nothing(self) -> None:
        gallery, _ = ev.dedupe_gallery([gallery_row("p-a")])
        ident = ev.identification(self.probes, gallery, self.selection["threshold"], 0.05,
                                 10_000)
        self.assertFalse(ident["gallery_comparable"])
        self.assertEqual(ident["incomparable_queries"], ident["queries"])
        self.assertEqual(ident["film_level"]["decisions"], 0)
        self.assertEqual(ident["film_level"]["state"], "incomparable")
        self.assertFalse(ident["film_level"]["goal_met"])
        gate = ev.decision_gate([], self.selection, ident)
        self.assertIn(f"gallery_incomparable:{ident['gallery_people']}", gate["blockers"])
        self.assertFalse(gate["authorised"])

    # ---- missing data ---------------------------------------------------------------
    def test_no_labels_is_no_data_rather_than_a_zero(self) -> None:
        empty = ev.split_labels([], set(), frozenset())
        codes = ev.run_blockers(empty, self.probes, self.gallery, self.leak, self.gates,
                               runnable_capability(), ["sface-sha256:stub"],
                               self.gallery_stats)
        self.assertIn("no_independent_face_labels", codes)
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"],
                                 0.05, 10_000, tuple(codes))
        gate = ev.decision_gate(codes, self.selection, ident)
        self.assertEqual(gate["state"], "no_data")
        self.assertEqual(gate["no_data_blockers"], ["no_independent_face_labels"])
        self.assertFalse(gate["authorised"])
        self.assertFalse(gate["goal_met"])
        self.assertEqual(gate["goal_state"], "blocked")

    def test_no_probes_and_an_empty_gallery_are_no_data_too(self) -> None:
        codes = ev.run_blockers(self.labels, [], self.gallery, self.leak, self.gates,
                               runnable_capability(), ["sface-sha256:stub"],
                               self.gallery_stats)
        self.assertIn("no_probe_embeddings", codes)
        codes = ev.run_blockers(self.labels, self.probes, [], self.leak, self.gates,
                               runnable_capability(), ["sface-sha256:stub"],
                               self.gallery_stats)
        self.assertIn("empty_gallery_after_dedup", codes)
        for code in ("no_probe_embeddings", "empty_gallery_after_dedup"):
            self.assertIn(code, ev.NO_DATA_CLASS)

    # ---- goal accounting ------------------------------------------------------------
    def test_a_bound_over_undecided_units_never_reads_as_met(self) -> None:
        met, state = ev.goal_assessment((), {f"u{i}" for i in range(3000)}, set(), 0.0003)
        self.assertFalse(met)
        self.assertEqual(state, "incomparable")

    def test_a_bound_with_a_violation_never_reads_as_met(self) -> None:
        self.assertEqual(ev.goal_assessment(("x",), {"u1"}, {"u1"}, 0.0001), (False, "blocked"))

    def test_a_clean_bound_is_still_reported_honestly(self) -> None:
        self.assertEqual(ev.goal_assessment((), {"u1"}, {"u1"}, 0.0001, 0.9), (True, "met"))
        self.assertEqual(ev.goal_assessment((), {"u1"}, {"u1"}, 0.9, 0.001),
                         (False, "not_met"))
        self.assertEqual(ev.goal_assessment((), set(), set(), None), (False, "no_data"))

    # ---- reporting ------------------------------------------------------------------
    def test_a_blocked_run_reports_no_metric_as_measured(self) -> None:
        codes = ("gallery_truncated:8",)
        ident = ev.identification(self.probes, self.gallery, self.selection["threshold"],
                                 0.0, 1, codes)
        payload = {"verification": [ev.verification_metrics(
                       self.pairs["genuine"], self.pairs["impostor"],
                       self.selection["threshold"], "test", codes)],
                   "identification": ident}
        rows = ev.metric_rows(payload)
        self.assertTrue(rows)
        for row in rows:
            self.assertNotEqual(row[2], "measured", row)
        self.assertTrue(any(row[0] == "film_level.goal" and row[3] == "no" for row in rows), rows)

    def test_limitations_name_the_refused_substitute_and_the_blockers(self) -> None:
        hostile = [dict(p, cosine=0.99) for p in self.pairs["impostor"]]
        picked = ev.select_threshold(self.pairs["genuine"], hostile, 0.0)
        ident = ev.identification(self.probes, self.gallery, picked["threshold"], 0.05, 1,
                                 ("gallery_truncated:2",))
        notes = " | ".join(ev.score_limitations(self.labels, ident, ev.coverage(
            self.probes, self.labels, {unit: role for unit, role, _ in self.units}),
            0.0, 0.05, picked, ("gallery_truncated:2",)))
        self.assertIn("Youden", notes)
        self.assertIn("refused", notes)
        self.assertIn("gallery_truncated", notes)
        self.assertIn("--max-gallery-per-query", notes)


class Statistics(unittest.TestCase):
    def test_rule_of_three(self) -> None:
        bound, method = ev.one_sided_upper(0, 300)
        self.assertEqual(method, "exact_zero_events")
        self.assertAlmostEqual(bound, 0.01, delta=5e-4)

    def test_exact_bound_grows_with_errors(self) -> None:
        self.assertGreater(ev.one_sided_upper(1, 40)[0], ev.one_sided_upper(0, 40)[0])
        self.assertGreater(ev.one_sided_upper(2, 40)[0], ev.one_sided_upper(1, 40)[0])

    def test_clopper_pearson_brackets_the_point(self) -> None:
        lower, upper = ev.clopper_pearson(2, 20)
        self.assertLess(lower, 0.1)
        self.assertGreater(upper, 0.1)

    def test_clopper_pearson_endpoints(self) -> None:
        self.assertEqual(ev.clopper_pearson(0, 20), (0.0, ev.clopper_pearson(0, 20)[1]))
        self.assertEqual(ev.clopper_pearson(20, 20)[1], 1.0)

    def test_wilson_interval_stays_in_range(self) -> None:
        for k, n in ((0, 5), (1, 5), (5, 5), (3, 3000)):
            lower, upper = ev.wilson_interval(k, n)
            self.assertGreaterEqual(lower, 0.0)
            self.assertLessEqual(upper, 1.0)
            self.assertLessEqual(lower, upper)

    def test_cdf_is_monotone_decreasing_in_p(self) -> None:
        values = [ev.binom_cdf(2, 20, p / 10) for p in range(11)]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_units_needed_matches_the_target(self) -> None:
        needed = ev.units_needed_for_target()
        self.assertGreater(1 - 0.05 ** (1 / needed), 0.0)
        self.assertLess(1 - 0.05 ** (1 / needed), ev.WRONG_FILM_TARGET)
        self.assertGreaterEqual(1 - 0.05 ** (1 / (needed - 1)), ev.WRONG_FILM_TARGET)


class Capability(unittest.TestCase):
    def test_missing_manifest_is_a_blocker(self) -> None:
        report = ev.capability_report("")
        self.assertEqual(report["state"], "not_runnable")
        self.assertIn("no_models_manifest", report["blockers"])

    def test_absent_weights_are_no_data(self) -> None:
        entry = ev.describe_model({"name": "sface", "path": "/nonexistent/sface.onnx",
                                  "sha256": "0" * 64})
        self.assertEqual(entry["state"], "no_data")
        self.assertEqual(entry["reason"], "weights_absent_or_unpinned")

    def test_digest_mismatch_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "weight.bin")
            Path(path).write_bytes(b"not-the-pinned-weight")
            entry = ev.describe_model({"name": "sface", "path": path, "sha256": "0" * 64})
            self.assertEqual(entry["state"], "digest_mismatch")

    def test_pinned_weight_matches(self) -> None:
        blob = b"pinned-weight"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "weight.bin")
            Path(path).write_bytes(blob)
            entry = ev.describe_model({"name": "sface", "path": path,
                                      "sha256": hashlib.sha256(blob).hexdigest()})
            self.assertEqual(entry["state"], "present")

    def test_env_override_and_relative_pin_resolve(self) -> None:
        blob = b"env-weight"
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "models").mkdir()
            Path(tmp, "models", "sface.onnx").write_bytes(blob)
            entry = ev.describe_model({"name": "sface", "weights": "models/sface.onnx",
                                      "sha256": hashlib.sha256(blob).hexdigest()}, tmp)
            self.assertEqual(entry["state"], "present")
            other = os.path.join(tmp, "elsewhere.bin")
            Path(other).write_bytes(blob)
            os.environ["FACE_RECOGNIZER_MODEL"] = other
            try:
                pinned = ev.describe_model({"name": "sface", "path_env": "FACE_RECOGNIZER_MODEL",
                                           "sha256": hashlib.sha256(blob).hexdigest()}, tmp)
            finally:
                del os.environ["FACE_RECOGNIZER_MODEL"]
            self.assertEqual(pinned["state"], "present")

    def test_blockers_are_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = os.path.join(tmp, "models.json")
            Path(manifest).write_text(json.dumps([
                {"name": "a", "weights": "models/missing-a.onnx", "sha256": "0" * 64},
                {"name": "b", "weights": "models/missing-b.onnx", "sha256": "0" * 64}]),
                encoding="utf-8")
            report = ev.capability_report(manifest)
            self.assertEqual(report["blockers"].count("weights_absent_or_unpinned"), 1)

    def test_capability_never_loads_a_model(self) -> None:
        source = Path(TOOL).read_text(encoding="utf-8")
        self.assertNotIn("import cv2", source)
        self.assertNotIn("FaceRecognizerSF", source)


class SnapshotRuns(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.paths = ev.synthetic_corpus(os.path.join(self.root, "fixture"))
        self.snapshot = os.path.join(self.root, "snapshot")
        os.makedirs(os.path.join(self.snapshot, "blind"), mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(self.snapshot, "inputs"), mode=0o700, exist_ok=True)
        states = [{"unit": "g-1", "role": "calibration", "state": "weak", "claims": 1,
                  "independent_claims": 0},
                  {"unit": "g-2", "role": "test", "state": "unknown", "claims": 0,
                   "independent_claims": 0}]
        self.write(os.path.join(self.snapshot, "claim-ledger.jsonl"),
                   [{"unit": "g-1", "person_ref": "p-1#name", "origin": "declared_cast",
                     "disqualifiers": ["from_scene_cast", "identity_key_unverified",
                                       "not_face_level", "origin_not_human"]}])
        self.write(os.path.join(self.snapshot, "unit-states.jsonl"), states)
        self.write(os.path.join(self.snapshot, "blind", "blind-cards.jsonl"),
                   [{"card_ref": "card-1", "bytes_ref": "b-1",
                     "candidates": ["p-1"], "annotator_slots": []}])
        self.write(os.path.join(self.snapshot, "blind", "keying.jsonl"),
                   [{"card_ref": "card-1", "unit": "g-1", "prior_state": "weak"}])
        self.write(os.path.join(self.snapshot, "inputs", "labels.jsonl"),
                   [label_row(unit="g-1", face="f1", annotators=["ann-1"],
                              reviewed_blind=False, derived_from=["score"])])
        self.write(os.path.join(self.snapshot, "inputs", "references.jsonl"),
                   [{"person_ref": "p-1", "bytes_ref": "x1", "material_ref": "galref:x1",
                     "source_kind": "stashdb", "face_count": 1},
                    {"person_ref": "p-1", "bytes_ref": "x1", "material_ref": "galref:x1",
                     "source_kind": "stashdb", "face_count": 1},
                    {"person_ref": "p-2", "bytes_ref": "x2", "material_ref": "galref:x2",
                     "source_kind": "fansdb", "face_count": 2}])
        self.write(os.path.join(self.snapshot, "inputs", "material.jsonl"),
                   [{"unit": "g-1", "kind": "cover", "bytes_ref": "x1",
                     "material_ref": "cover:x1", "sha256": "a" * 64},
                    {"unit": "g-2", "kind": "frame", "bytes_ref": "y9",
                     "material_ref": "frame:y9", "sha256": "b" * 12}])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, path: str, rows: list[dict]) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True) + "\n")

    def run_cli(self, argv: list[str], on_path: str = "") -> subprocess.CompletedProcess[str]:
        return cli(argv, on_path)

    def test_audit_of_a_metadata_only_snapshot_is_no_data(self) -> None:
        proc = self.run_cli(["audit", "--run-id", "snap", "--out", self.root,
                            "--ledger", f"{self.snapshot}/claim-ledger.jsonl",
                            "--unit-states", f"{self.snapshot}/unit-states.jsonl",
                            "--blind-dir", f"{self.snapshot}/blind",
                            "--inputs-dir", f"{self.snapshot}/inputs"])
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "snap",
                                             "report.json")).read_text())
        self.assertEqual(report["verdict"], "no_data")
        self.assertEqual(report["labels"]["accepted_count"], 0)
        self.assertIn("no_independent_face_labels", report["blockers"])
        self.assertEqual(report["audit"]["material"]["cross_unit_reused_bytes"], 0)
        self.assertEqual(report["audit"]["references"]["duplicate_person_bytes_pairs"], 1)
        self.assertEqual(report["audit"]["references"]["gallery_probe_byte_overlap_rows"], 1)
        self.assertEqual(report["audit"]["blind_trial"]["cards_filled"], 0)

    def test_audit_never_writes_media_paths_or_digests(self) -> None:
        self.run_cli(["audit", "--run-id", "clean", "--out", self.root,
                     "--ledger", f"{self.snapshot}/claim-ledger.jsonl",
                     "--unit-states", f"{self.snapshot}/unit-states.jsonl",
                     "--blind-dir", f"{self.snapshot}/blind",
                     "--inputs-dir", f"{self.snapshot}/inputs"])
        for name in ("report.json", "report.md", "gates.json", "label-decisions.jsonl"):
            text = Path(os.path.join(self.root, "clean", name)).read_text(encoding="utf-8")
            self.assertEqual(ev.privacy_scan(text), [], name)

    def test_audit_is_reproducible(self) -> None:
        argv = ["audit", "--out", self.root, "--ledger", f"{self.snapshot}/claim-ledger.jsonl",
                "--unit-states", f"{self.snapshot}/unit-states.jsonl",
                "--blind-dir", f"{self.snapshot}/blind", "--inputs-dir", f"{self.snapshot}/inputs"]
        first = self.run_cli([*argv, "--run-id", "rep-a"])
        second = self.run_cli([*argv, "--run-id", "rep-b"])
        self.assertEqual(first.returncode, 0, first.stderr[-300:])
        self.assertEqual(second.returncode, 0, second.stderr[-300:])
        left = json.loads(Path(os.path.join(self.root, "rep-a", "report.json")).read_text())
        right = json.loads(Path(os.path.join(self.root, "rep-b", "report.json")).read_text())
        left.pop("run_id"), right.pop("run_id")
        self.assertEqual(json.dumps(left, sort_keys=True), json.dumps(right, sort_keys=True))

    def test_audit_of_a_labelled_snapshot_authorises_no_cast_decision(self) -> None:
        """Synthetic snapshot: labels exist, but the gates still refuse every claim."""
        self.write(os.path.join(self.snapshot, "inputs", "labels.jsonl"),
                   [label_row(unit="g-1", face="f1"), label_row(unit="g-2", face="f9",
                                                                person="p-2")])
        proc = self.run_cli(["audit", "--run-id", "labelled", "--out", self.root,
                            "--ledger", f"{self.snapshot}/claim-ledger.jsonl",
                            "--unit-states", f"{self.snapshot}/unit-states.jsonl",
                            "--blind-dir", f"{self.snapshot}/blind",
                            "--inputs-dir", f"{self.snapshot}/inputs"])
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "labelled", "report.json")).read_text())
        self.assertEqual(report["verdict"], "no_data")
        self.assertEqual(report["labels"]["accepted_count"], 2)
        self.assertFalse(report["decision"]["authorised"])
        self.assertFalse(report["decision"]["goal_met"])
        self.assertEqual(report["decision"]["no_data_blockers"],
                         ["no_probe_embeddings_supplied"])
        self.assertTrue(any(b.startswith("gallery_probe_leakage")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertTrue(any(b.startswith("sface_runtime_not_runnable")
                            for b in report["blockers"]), report["blockers"])
        rows = {row[0]: row for row in report["metric_rows"]}
        self.assertEqual(rows["auto_apply_decision"][2], "no_data")
        self.assertEqual(rows["auto_apply_decision"][3], "no")
        self.assertNotIn("measured", [row[2] for row in report["metric_rows"]
                                     if row[0].startswith(("verification", "identification"))])
        gates = json.loads(Path(os.path.join(self.root, "labelled", "gates.json")).read_text())
        self.assertFalse(gates["decision"]["authorised"])
        self.assertEqual([row for row in report["gate_rows"]
                          if row[0] == "cast_decision_authorised"][0][1], "blocked")

    def test_audit_of_a_clean_snapshot_says_measurable_and_still_refuses_the_write(self) -> None:
        """Positive census path: nothing is violated, yet an audit never authorises a cast."""
        snap = os.path.join(self.root, "clean-snapshot")
        os.makedirs(os.path.join(snap, "blind"), mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(snap, "inputs"), mode=0o700, exist_ok=True)
        self.write(os.path.join(snap, "claim-ledger.jsonl"),
                   [{"unit": "g-1", "person_ref": "p-1", "origin": "human_review",
                     "disqualifiers": []}])
        self.write(os.path.join(snap, "unit-states.jsonl"),
                   [{"unit": "g-1", "role": "calibration", "state": "weak", "claims": 1,
                     "independent_claims": 1},
                    {"unit": "g-2", "role": "test", "state": "unknown", "claims": 0,
                     "independent_claims": 0}])
        self.write(os.path.join(snap, "blind", "blind-cards.jsonl"),
                   [{"card_ref": "card-1", "bytes_ref": "b-1", "candidates": ["p-1", "p-2"],
                     "annotator_slots": ["s-1", "s-2"]}])
        self.write(os.path.join(snap, "blind", "keying.jsonl"),
                   [{"card_ref": "card-1", "unit": "g-1", "prior_state": "weak"}])
        self.write(os.path.join(snap, "inputs", "labels.jsonl"),
                   [label_row(unit="g-1", face="f1"), label_row(unit="g-2", face="f9",
                                                                person="p-2")])
        self.write(os.path.join(snap, "inputs", "references.jsonl"),
                   [{"person_ref": "p-1", "bytes_ref": "x1", "material_ref": "galref:x1",
                     "source_kind": "stashdb", "face_count": 1},
                    {"person_ref": "p-2", "bytes_ref": "x2", "material_ref": "galref:x2",
                     "source_kind": "stashdb", "face_count": 1}])
        self.write(os.path.join(snap, "inputs", "material.jsonl"),
                   [{"unit": "g-1", "kind": "cover", "bytes_ref": "c1",
                     "material_ref": "cover:c1", "sha256": "a" * 12}])
        stub, manifest = runtime_stub(self.root)
        proc = self.run_cli(["audit", "--run-id", "clean-audit", "--out", self.root,
                            "--ledger", f"{snap}/claim-ledger.jsonl",
                            "--unit-states", f"{snap}/unit-states.jsonl",
                            "--blind-dir", f"{snap}/blind", "--inputs-dir", f"{snap}/inputs",
                            "--observations", self.paths["observations.jsonl"],
                            "--models", manifest], stub)
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "clean-audit",
                                             "report.json")).read_text())
        self.assertEqual(report["verdict"], "measurable", report["blockers"])
        self.assertEqual(report["labels"]["accepted_count"], 2)
        self.assertFalse(report["decision"]["authorised"], "an audit is only a census")
        self.assertFalse(report["decision"]["goal_met"])
        self.assertEqual([row for row in report["gate_rows"]
                          if row[0] == "cast_decision_authorised"][0][1], "blocked")

    def test_score_without_labels_stays_no_data(self) -> None:
        proc = self.run_cli(["score", "--run-id", "nolabel", "--out", self.root,
                            "--observations", self.paths["observations.jsonl"],
                            "--gallery", self.paths["gallery.jsonl"]])
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "nolabel", "report.json")).read_text())
        self.assertEqual(report["verdict"], "no_data")
        self.assertEqual(report["threshold_selection"]["state"], "unverified")
        for row in report["metric_rows"]:
            self.assertNotEqual(row[3], "0.0000", row)
        self.assertTrue(any("no_data" in row[2] for row in report["metric_rows"]))
        decision = report["decision"]
        self.assertFalse(decision["authorised"])
        self.assertEqual(decision["state"], "no_data")
        self.assertIn("no_independent_face_labels", decision["no_data_blockers"])
        self.assertFalse(decision["goal_met"])
        self.assertEqual(decision["goal_state"], "blocked")
        self.assertNotIn("measured", [row[2] for row in report["metric_rows"]])

    def test_score_chain_after_prepare_is_blocked_by_the_local_runtime(self) -> None:
        """The synthetic chain scores, but this host has no pinned cv2/numpy: no decision."""
        prepared = self.run_cli(["prepare", "--run-id", "prep", "--out", self.root,
                                "--cards", self.paths["blind-cards.jsonl"],
                                "--keying", self.paths["keying.jsonl"],
                                "--reviews", self.paths["reviews.jsonl"]])
        self.assertEqual(prepared.returncode, 0, prepared.stderr[-400:])
        summary = json.loads(prepared.stdout)
        self.assertEqual(summary["accepted"], 1, prepared.stdout)
        scored = self.run_cli(["score", "--run-id", "chained", "--out", self.root,
                              "--observations", self.paths["observations.jsonl"],
                              "--gallery", self.paths["gallery.jsonl"],
                              "--labels", os.path.join(self.root, "prep", "labels.jsonl"),
                              "--unit-states", self.paths["unit-states.jsonl"]])
        self.assertEqual(scored.returncode, 3, scored.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "chained", "report.json")).read_text())
        self.assertEqual(report["labels"]["accepted_count"], 1)
        self.assertEqual(report["verdict"], "blocked")
        self.assertFalse(report["decision"]["authorised"])
        self.assertTrue(any(b.startswith("sface_runtime_not_runnable")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertEqual(report["identification"]["film_level"]["decisions"], 0)
        self.assertFalse(report["identification"]["film_level"]["goal_met"])
        self.assertEqual(report["coverage"]["faces_with_independent_label"], 1)
        self.assertGreaterEqual(report["identification"]["leaked_queries"], 1)
        self.assertEqual(report["identification"]["film_level"]["units_evaluated"], 0,
                         "the one labelled unit leaked into the gallery, so it carries no claim")
        self.assertNotIn("measured", [row[2] for row in report["metric_rows"]])
        gates = json.loads(Path(os.path.join(self.root, "chained", "gates.json")).read_text())
        self.assertFalse(gates["decision"]["authorised"])

    def clean_gallery(self) -> str:
        """Same synthetic corpus with the planted leakage and cross-person bindings removed."""
        keep, seen = [], set()
        for row in ev.read_jsonl(self.paths["gallery.jsonl"]):
            fingerprint = json.dumps(row, sort_keys=True)
            if (row["bytes_ref"] in ("g-cal1-b1", "shared-bytes")
                    or row["material_ref"].endswith("frame:g-cal1-1") or fingerprint in seen):
                continue
            seen.add(fingerprint)
            keep.append(row)
        self.assertEqual(len({r["person_ref"] for r in keep}), 3)
        path = os.path.join(self.root, "gallery-clean.jsonl")
        self.write(path, keep)
        return path

    def labelled_rows(self) -> str:
        observations = ev.read_jsonl(self.paths["observations.jsonl"])
        labels = []
        for row in observations[:8]:
            person = [p for p, i in PERSONS.items() if ev._basis(i, 0.9) == row["embedding"]]
            labels.append(label_row(unit=row["unit"], face=row["face_ref"],
                                   person_ref=person[0] if person else "nobody",
                                   label="present" if person else "absent"))
        path = os.path.join(self.root, "labels-good.jsonl")
        self.write(path, labels)
        return path

    def score_cli(self, run_id: str, gallery: str, labels: str, stubbed: bool = False,
                  extra: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        stub, manifest = runtime_stub(self.root)
        argv = ["score", "--run-id", run_id, "--out", self.root,
                "--observations", self.paths["observations.jsonl"], "--gallery", gallery,
                "--labels", labels, "--unit-states", self.paths["unit-states.jsonl"]]
        if stubbed:
            argv += ["--models", manifest]
        return self.run_cli([*argv, *(extra or [])], stub if stubbed else "")

    def test_score_with_a_leaky_gallery_stays_blocked_on_a_runnable_runtime(self) -> None:
        """Negative: a satisfied runtime census does not repair a gallery that leaked."""
        scored = self.score_cli("leaky", self.paths["gallery.jsonl"], self.labelled_rows(), stubbed=True)
        self.assertEqual(scored.returncode, 3, scored.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "leaky", "report.json")).read_text())
        self.assertEqual(report["capability"]["state"], "runnable")
        self.assertEqual(report["verdict"], "blocked")
        self.assertTrue(any(b.startswith("gallery_probe_leakage")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertTrue(any(b.startswith("cross_person_bytes")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertEqual(report["identification"]["film_level"]["decisions"], 0)
        self.assertFalse(report["identification"]["film_level"]["goal_met"])
        self.assertNotIn("measured", [row[2] for row in report["metric_rows"]])

    def test_score_measures_when_faces_are_labelled(self) -> None:
        """Positive CLI: clean gallery + attested roles + pinned runtime -> authorised."""
        scored = self.score_cli("measured", self.clean_gallery(), self.labelled_rows(), stubbed=True)
        self.assertEqual(scored.returncode, 0, scored.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "measured", "report.json")).read_text())
        self.assertEqual(report["verdict"], "measured", report["decision"]["blockers"])
        self.assertEqual(report["capability"]["state"], "runnable")
        self.assertTrue(report["decision"]["authorised"])
        self.assertEqual(report["decision"]["blockers"], [])
        self.assertEqual(report["identification"]["by_role"]["test"]["rank1"]["value"], 1.0)
        self.assertEqual(report["identification"]["by_role"]["test"]
                         ["false_accept_absent"]["value"], 0.0)
        self.assertEqual(report["coverage"]["unit_coverage"]["numerator"], 4)
        self.assertLessEqual(report["threshold_selection"]["calibration_fpr"], 0.0)
        self.assertGreater(report["identification"]["film_level"]["decisions"], 0)
        self.assertFalse(report["identification"]["film_level"]["goal_met"],
                         "four units cannot bound 1/1000")
        self.assertEqual(report["identification"]["film_level"]["goal_state"], "not_met")
        self.assertEqual([row for row in report["gate_rows"]
                          if row[0] == "auto_apply_decision"][0][2], "authorised")

    def test_score_with_a_cut_gallery_is_refused_at_the_cli(self) -> None:
        """Negative CLI: --max-gallery-per-query voids the decision, exit 3, verdict blocked."""
        scored = self.score_cli("cut", self.clean_gallery(), self.labelled_rows(),
                               extra=["--max-gallery-per-query", "1"], stubbed=True)
        self.assertEqual(scored.returncode, 3, scored.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "cut", "report.json")).read_text())
        self.assertEqual(report["verdict"], "blocked")
        self.assertGreater(report["identification"]["truncated_queries"], 0)
        self.assertEqual(report["identification"]["film_level"]["decisions"], 0)
        self.assertFalse(report["decision"]["authorised"])
        self.assertTrue(any(b.startswith("gallery_truncated")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertFalse(report["identification"]["film_level"]["goal_met"])
        self.assertNotIn("measured", [row[2] for row in report["metric_rows"]])

    def test_score_with_two_model_versions_is_refused(self) -> None:
        rows = ev.read_jsonl(self.paths["observations.jsonl"])
        rows[3]["model_version"] = "sface-other"
        path = os.path.join(self.root, "observations-mixed.jsonl")
        self.write(path, rows)
        stub, manifest = runtime_stub(self.root)
        scored = self.run_cli(["score", "--run-id", "mixed", "--out", self.root,
                              "--observations", path, "--gallery", self.clean_gallery(),
                              "--labels", self.labelled_rows(),
                              "--unit-states", self.paths["unit-states.jsonl"],
                              "--models", manifest], stub)
        self.assertEqual(scored.returncode, 3, scored.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "mixed",
                                             "report.json")).read_text())
        self.assertTrue(any(b.startswith("multiple_model_versions")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertEqual(report["model_versions"], ["sface-other", "sface-stub"])
        self.assertNotEqual([row for row in report["gate_rows"]
                             if row[0] == "model_version_uniform"][0][1], "measured")

    def test_score_with_a_role_that_was_never_attested_is_refused(self) -> None:
        empty_states = os.path.join(self.root, "states-empty.jsonl")
        self.write(empty_states, [])
        argv = ["score", "--run-id", "unattested", "--out", self.root,
                "--observations", self.paths["observations.jsonl"],
                "--gallery", self.clean_gallery(), "--labels", self.labelled_rows(),
                "--unit-states", empty_states, "--models", runtime_stub(self.root)[1]]
        scored = self.run_cli(argv, runtime_stub(self.root)[0])
        self.assertEqual(scored.returncode, 3, scored.stderr[-400:])
        report = json.loads(Path(os.path.join(self.root, "unattested",
                                             "report.json")).read_text())
        self.assertTrue(any(b.startswith("unit_role_violation")
                            for b in report["decision"]["blockers"]), report["decision"])
        self.assertIn("roles_not_attested", report["gates"]["violations"])
        self.assertEqual([row for row in report["gate_rows"]
                          if row[0] == "unit_role_separation"][0][1], "blocked")

    def test_card_capacity_separates_offered_from_opened(self) -> None:
        cards = [{"card_ref": "c1", "candidates": ["p1", "p2", "p3"],
                  "annotator_slots": ["s1", "s2"], "arbiter_slot": "a1"},
                 {"card_ref": "c2", "candidates": ["p1", "p2"],
                  "annotator_slots": [], "arbiter_slot": None}]
        capacity = ev.card_capacity(cards)
        self.assertEqual(capacity["cards"], 2)
        self.assertEqual(capacity["candidate_slots_offered"], 5)
        self.assertEqual(capacity["annotator_slots_opened"], 2)
        self.assertEqual(capacity["cards_with_arbiter"], 1)

    def test_unopened_trial_is_counted_as_zero_not_missing(self) -> None:
        self.run_cli(["audit", "--run-id", "trial", "--out", self.root,
                     "--ledger", f"{self.snapshot}/claim-ledger.jsonl",
                     "--unit-states", f"{self.snapshot}/unit-states.jsonl",
                     "--blind-dir", f"{self.snapshot}/blind",
                     "--inputs-dir", f"{self.snapshot}/inputs"])
        report = json.loads(Path(os.path.join(self.root, "trial", "report.json")).read_text())
        trial = report["audit"]["blind_trial"]
        self.assertEqual(trial["cards"], 1)
        self.assertEqual(trial["candidate_slots_offered"], 1)
        self.assertEqual(trial["annotator_slots_opened"], 0)
        self.assertEqual(trial["cards_filled"], 0)
        self.assertEqual(trial["state"], "no_data")

    def test_output_dir_modes(self) -> None:
        self.run_cli(["audit", "--run-id", "modes", "--out", self.root,
                     "--ledger", f"{self.snapshot}/claim-ledger.jsonl",
                     "--unit-states", f"{self.snapshot}/unit-states.jsonl",
                     "--blind-dir", f"{self.snapshot}/blind",
                     "--inputs-dir", f"{self.snapshot}/inputs"])
        directory = os.path.join(self.root, "modes")
        self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
        for name in os.listdir(directory):
            self.assertEqual(os.stat(os.path.join(directory, name)).st_mode & 0o777, 0o600, name)


class CliGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self, argv: list[str], on_path: str = "") -> subprocess.CompletedProcess[str]:
        return cli(argv, on_path)

    def test_traversal_run_id_is_refused(self) -> None:
        proc = self.run_cli(["audit", "--run-id", "..", "--out", self.tmp.name, "--ledger",
                            "/dev/null", "--unit-states", "/dev/null", "--blind-dir",
                            "/dev/null", "--inputs-dir", "/dev/null"])
        self.assertEqual(proc.returncode, 4)

    def test_nested_run_id_is_refused(self) -> None:
        proc = self.run_cli(["audit", "--run-id", "a/b", "--out", self.tmp.name, "--ledger",
                            "/dev/null", "--unit-states", "/dev/null", "--blind-dir",
                            "/dev/null", "--inputs-dir", "/dev/null"])
        self.assertEqual(proc.returncode, 4)

    def test_missing_input_exits_two(self) -> None:
        proc = self.run_cli(["score", "--run-id", "r", "--out", self.tmp.name, "--observations",
                            os.path.join(self.tmp.name, "absent.jsonl"), "--gallery",
                            os.path.join(self.tmp.name, "absent2.jsonl")])
        self.assertEqual(proc.returncode, 2)

    def test_capability_reports_not_runnable_for_absent_weights(self) -> None:
        manifest = os.path.join(self.tmp.name, "models.json")
        Path(manifest).write_text(json.dumps({"models": [
            {"name": "sface", "path_env": "FACE_RECOGNIZER_MODEL", "sha256": "0" * 64}]}))
        proc = self.run_cli(["capability", "--run-id", "cap", "--out", self.tmp.name,
                            "--models", manifest])
        self.assertEqual(proc.returncode, 3)
        report = json.loads(Path(os.path.join(self.tmp.name, "cap",
                                             "capability.json")).read_text())
        self.assertEqual(report["state"], "not_runnable")

    def test_unknown_command_is_a_usage_error(self) -> None:
        proc = self.run_cli(["nope"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage", proc.stderr.lower())

    def test_self_test_passes(self) -> None:
        proc = subprocess.run([sys.executable, "-B", TOOL, "--self-test", "--out",
                              self.tmp.name], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout[-600:] + proc.stderr[-300:])
        self.assertIn("OK", proc.stdout)

    def test_source_has_no_manual_exception_handling(self) -> None:
        source = Path(TOOL).read_text(encoding="utf-8")
        forbidden = re.compile(r"^\s*(try:" + r"|exc" + "ept\b)", re.M)
        self.assertIsNone(forbidden.search(source))

    def test_source_is_stdlib_only(self) -> None:
        source = Path(TOOL).read_text(encoding="utf-8")
        imported = {m.split(".")[0] for m in
                    re.findall(r"^\s*(?:import|from)\s+([A-Za-z0-9_.]+)", source, re.M)}
        allowed = {"__future__", "argparse", "base64", "hashlib", "importlib", "json",
                   "math", "os", "re", "struct", "subprocess", "sys"}
        self.assertEqual(sorted(imported - allowed), [])
        self.assertNotIn("FaceDetector", source)

    def test_rules_mirror_the_labels_validator(self) -> None:
        self.assertEqual(ev.ALLOWED_PROVENANCE, frozenset({"human_review"}))
        self.assertEqual(ev.LABEL_VALUES, ("present", "absent", "unresolved"))
        self.assertIn("has_video_face_decision", ev.FORBIDDEN_DERIVATION)
        self.assertEqual(set(ev.INDEPENDENCE_RULES), {
            "origin_not_human", "not_face_level", "no_face_binding",
            "not_blind_to_prediction", "single_annotator", "identity_key_unverified",
            "from_scene_cast", "from_model_output", "from_evaluation_gallery",
            "self_declared_photos", "actor_not_attributable"})


class Privacy(unittest.TestCase):
    def test_absolute_paths_are_detected(self) -> None:
        self.assertIn("absolute_path", ev.privacy_scan('{"p": "/home/user/x.jpg"}'))

    def test_provider_refs_are_detected(self) -> None:
        self.assertIn("provider_ref", ev.privacy_scan("stashdb:123"))

    def test_long_digests_are_detected(self) -> None:
        self.assertIn("full_digest", ev.privacy_scan("z" + "0" * 64))

    def test_emails_and_secrets_are_detected(self) -> None:
        self.assertEqual(sorted(ev.privacy_scan("a@b.pl api_key: x")), ["email", "secret"])

    def test_short_keys_pass(self) -> None:
        self.assertEqual(ev.privacy_scan('{"unit": "g-057a770c59", "bytes_ref": "2701682"}'), [])

    def test_cosine_helper_rejects_mismatched_vectors(self) -> None:
        self.assertEqual(ev.cosine((1.0, 0.0), (1.0,)), -1.0)
        self.assertAlmostEqual(ev.cosine((1.0, 0.0), (1.0, 0.0)), 1.0)
        self.assertAlmostEqual(math.sqrt(sum(v * v for v in ev.parse_embedding(
            {"embedding": [3.0, 4.0]}))), 1.0)


if __name__ == "__main__":
    unittest.main()
