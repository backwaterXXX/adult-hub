#!/usr/bin/env python3
"""Offline SFace evaluation harness with independent-label gates (night-2612).

Reads metadata and precomputed embeddings only: no media bytes, no database, no
network, no model loading. Every metric carries an explicit `state`, so a missing
label or a missing checkpoint stays `no_data` instead of becoming a zero, and a
measured number is never mixed with a substituted one.

Runs:
  audit      independence, duplication and leakage census of the local snapshot
  prepare    blind review cards -> face-level label rows (no manual labelling)
  score      1:1 and 1:N SFace metrics from probe embeddings + label rows
  capability whether the pinned SFace runtime could run on this host at all
  --self-test deterministic synthetic checks for every rule below

Exit codes: 0 report written and no claim overstated (the run either has an authorised
decision or honestly says `no_data`), 1 self-test failed, 2 unreadable input or dirty privacy
scan, 3 a protocol gate was violated so the decision is `blocked` (for `capability`: the
pinned runtime cannot run here), 4 output path escapes the run-id jail. A `no_data` verdict is
never a zero and a blocked run keeps its raw counts but reports no metric as `measured`, never
claims `goal_met` and authorises no cast decision.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import math
import os
import re
import struct
import subprocess
import sys

RUN_ROOT = "var/sface-night-2612"
TASK_ID = "sface-night-2612"

# Mirrors tools/label_provenance_validator_2612.py and the frozen benchmark
# harness, so a label accepted here cannot be rejected there as independent.
ALLOWED_PROVENANCE = frozenset({"human_review"})
LABEL_VALUES = ("present", "absent", "unresolved")
FORBIDDEN_DERIVATION = frozenset({
    "score", "margin", "similarity", "verdict", "prediction", "model", "level",
    "reason", "rank", "detector_score", "has_cast", "cast", "auto_apply",
    "has_video_face_decision", "performer_id",
})
ORIGIN_RULES = {
    "declared_cast": ["from_scene_cast", "not_face_level", "identity_key_unverified",
                      "origin_not_human"],
    "model_face_decision": ["from_model_output", "origin_not_human"],
    "model_shadow_scan": ["from_model_output", "origin_not_human"],
    "evaluation_gallery": ["from_evaluation_gallery", "not_face_level", "origin_not_human"],
    "photo_declaration": ["self_declared_photos", "not_face_level", "origin_not_human"],
    "human_review": [],
}
NON_PERSON_ACTORS = frozenset(
    hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] for value in
    ("", "admin", "shared_admin", "system", "\\N", "None", "null", "unknown"))
MODEL_KEY_HINTS = ("model_hint", "model_referenced", "suggestion_shown", "prediction_shown")

INDEPENDENCE_RULES = {
    "origin_not_human": "claim does not come from a human review record",
    "not_face_level": "claim is about the artwork or the file, not one detected face",
    "no_face_binding": "no evidence pointer ties the claim to one specific face",
    "not_blind_to_prediction": "the reviewer saw the model output or the suggestion",
    "single_annotator": "fewer than two distinct attributable annotators on this claim",
    "identity_key_unverified": "person key is a declared name with no verified link",
    "from_scene_cast": "declared scene cast is not evidence about a face",
    "from_model_output": "the tested pipeline cannot label its own evaluation",
    "from_evaluation_gallery": "gallery membership is not a face assignment",
    "self_declared_photos": "photo-to-person binding comes from an external declaration",
    "actor_not_attributable": "recorded actor is a shared account, not a named annotator",
}

THRESHOLDS = tuple(round(0.05 + 0.025 * i, 3) for i in range(29))
MIN_GALLERY_PEOPLE = 2
RUNTIME_MODULES = ("cv2", "numpy", "PIL")
RUNTIME_REQUIRED = ("cv2", "numpy")
NEAR_DUPLICATE_COSINE = 0.9999
IDENTICAL_PROBE_COSINE = 1.0 - 1e-9
Z_95 = 1.959963984540054
Z_ONE_SIDED_95 = 1.6448536269514722
WRONG_FILM_TARGET = 1.0 / 1000.0
ALPHA = 0.05

PRIVACY_PATTERNS = [
    ("absolute_path", re.compile(r"(^|[\s\"'])/(home|app|var|mnt|media|srv)/")),
    ("provider_ref", re.compile(r"telegram:|stashdb:|fansdb:", re.I)),
    ("full_digest", re.compile(r"[0-9a-f]{40,}")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+")),
    ("secret", re.compile(r"(api[_-]?key|passwd|password|token)\s*[:=]", re.I)),
]


# ---------------------------------------------------------------------------- io
def read_jsonl(path: str) -> list[dict]:
    if not os.path.isfile(path):
        sys.stderr.write(f"input file is missing: {path}\n")
        sys.exit(2)
    rows: list[dict] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def read_text(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def file_digest(path: str) -> str:
    if not path or not os.path.isfile(path):
        return ""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()[:12]


def short(value: object) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


def privacy_scan(text: str) -> list[str]:
    return [name for name, pattern in PRIVACY_PATTERNS if pattern.search(text)]


def resolve_run_dir(out_root: str, run_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", run_id) or run_id.startswith("."):
        sys.stderr.write("run-id must be a single safe path component\n")
        sys.exit(4)
    root = os.path.abspath(out_root)
    target = os.path.abspath(os.path.join(root, run_id))
    if os.path.commonpath([root, target]) != root or target == root:
        sys.stderr.write("output path escapes the run-id isolation directory\n")
        sys.exit(4)
    return target


def write_artifact(directory: str, name: str, text: str) -> str:
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)
    return path


def dump_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def r4(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, 4)


def fmt(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


# ----------------------------------------------------------------------- labels
def person_key(person_ref: object) -> tuple[str, str]:
    raw = str(person_ref or "")
    if "#" in raw:
        base, suffix = raw.split("#", 1)
        return base, suffix
    return raw, ""


def add_missing(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def face_key(row: dict) -> str:
    return f"{row.get('unit')}|{row.get('face_ref')}"


def origin_codes(row: dict) -> list[str]:
    """Provenance that cannot speak about a face is disqualified by construction."""
    origin = str(row.get("origin") or row.get("provenance") or "")
    codes = list(ORIGIN_RULES.get(origin, ["origin_not_human"]))
    if row.get("provenance") not in ALLOWED_PROVENANCE:
        add_missing(codes, "origin_not_human")
    return codes


def binding_codes(row: dict) -> list[str]:
    """The claim must be about one detected face and carry a pointer to its evidence."""
    codes: list[str] = []
    if str(row.get("level") or "face") != "face" or not row.get("face_ref"):
        codes.append("not_face_level")
    if row.get("moment") in (None, "", "unknown") or not row.get("face_evidence_ref"):
        add_missing(codes, "no_face_binding")
    if not person_key(row.get("person_ref"))[0] or not row.get("unit") \
            or row.get("label") not in LABEL_VALUES:
        add_missing(codes, "incomplete_row")
    return codes


def derivation_codes(row: dict) -> list[str]:
    """Anything the scored pipeline touched, and any non-face support, is out."""
    codes: list[str] = []
    raw = row.get("derived_from")
    derivation = ({str(d).lower() for d in raw}
                  if isinstance(raw, (list, tuple, set)) else set())
    if raw is True or derivation & FORBIDDEN_DERIVATION:
        codes.append("from_model_output")
    if not row.get("reviewed_blind") or any(hint in row for hint in MODEL_KEY_HINTS):
        add_missing(codes, "not_blind_to_prediction")
    if "cast" in derivation or row.get("support") == "cast":
        add_missing(codes, "from_scene_cast")
    if row.get("support") in ("gallery", "evaluation_gallery"):
        add_missing(codes, "from_evaluation_gallery")
    if row.get("support") in ("declared_photos", "photo_declaration"):
        add_missing(codes, "self_declared_photos")
    return codes


def annotator_codes(row: dict, shared_accounts: frozenset[str]) -> list[str]:
    """Two attributable people, and a person key that is not just a declared name."""
    codes: list[str] = []
    declared = {str(a) for a in (row.get("annotators") or []) if str(a).strip()}
    attributable = {a for a in declared if a not in NON_PERSON_ACTORS
                    and a not in shared_accounts and not a.startswith("shared")}
    if declared - attributable:
        codes.append("actor_not_attributable")
    if len(attributable) < 2:
        add_missing(codes, "single_annotator")
    if person_key(row.get("person_ref"))[1] == "name" \
            and row.get("identity_key_verified") is not True:
        add_missing(codes, "identity_key_unverified")
    return codes


def judge_label_row(row: dict, proposals: set[tuple[str, str]],
                    shared_accounts: frozenset[str]) -> tuple[bool, list[str], list[str]]:
    """One face-level label row -> (usable, disqualifiers, advisory notes)."""
    codes = (origin_codes(row) + binding_codes(row) + derivation_codes(row)
             + annotator_codes(row, shared_accounts))
    notes: list[str] = []
    if (row.get("unit"), row.get("person_ref")) in proposals:
        notes.append("prior_proposal_overlap")
    return not codes, sorted(set(codes)), sorted(set(notes))


def conflicting_faces(accepted: list[dict]) -> set[str]:
    by_face: dict[str, set[str]] = {}
    for row in accepted:
        by_face.setdefault(face_key(row), set()).add(str(row.get("person_ref")))
    return {key for key, persons in by_face.items() if len(persons) > 1}


def split_labels(rows: list[dict], proposals: set[tuple[str, str]],
                 shared_accounts: frozenset[str]) -> dict:
    accepted: list[dict] = []
    rejected: list[dict] = []
    hits: dict[str, int] = {}
    for row in rows:
        usable, codes, notes = judge_label_row(row, proposals, shared_accounts)
        for code in codes:
            hits[code] = hits.get(code, 0) + 1
        record = {"unit": row.get("unit"), "face_ref": row.get("face_ref"),
                  "bytes_ref": row.get("bytes_ref"),
                  "person_ref": row.get("person_ref"), "label": row.get("label"),
                  "moment": row.get("moment"), "annotators": sorted(
                      str(a) for a in (row.get("annotators") or [])),
                  "disqualifiers": codes, "advisory_notes": notes}
        (accepted if usable else rejected).append(record)
    conflicts = conflicting_faces(accepted)
    scored = [r for r in accepted if face_key(r) not in conflicts]
    return {"accepted": scored, "rejected": rejected,
            "conflict_faces": sorted(conflicts),
            "disqualifier_hits": dict(sorted(hits.items())),
            "rule_meaning": INDEPENDENCE_RULES,
            "state": "measured" if scored else "no_data",
            "reason": "" if scored else "no_independent_face_labels"}


# ------------------------------------------------------------------ embeddings
def parse_embedding(row: dict) -> tuple[float, ...]:
    vector: list[float] = []
    if isinstance(row.get("embedding"), (list, tuple)):
        vector = [float(v) for v in row["embedding"]]
    elif isinstance(row.get("embedding_b64"), str):
        raw = base64.b64decode(row["embedding_b64"])
        vector = list(struct.unpack(f"<{len(raw) // 4}f", raw[:len(raw) - len(raw) % 4]))
    norm = math.sqrt(sum(v * v for v in vector))
    if not vector or norm <= 0 or not all(math.isfinite(v) for v in vector):
        return ()
    return tuple(v / norm for v in vector)


def cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    return sum(x * y for x, y in zip(a, b))


def embedding_digest(vector: tuple[float, ...]) -> str:
    if not vector:
        return ""
    payload = struct.pack(f"<{len(vector)}f", *[round(v, 6) for v in vector])
    return hashlib.sha256(payload).hexdigest()[:12]


def dedupe_probes(rows: list[dict]) -> tuple[list[dict], dict]:
    """Collapse repeated observations of one face (same ref, same bytes, same
    vector inside a unit) so a single face can never vote more than once."""
    stats = {"input_rows": len(rows), "duplicate_face_ref": 0, "duplicate_bytes": 0,
             "near_duplicate_vector": 0, "empty_embedding": 0, "kept": 0}
    seen_refs: set[str] = set()
    seen_bytes: set[str] = set()
    per_unit: dict[str, list[tuple[float, ...]]] = {}
    kept: list[dict] = []
    for row in rows:
        key = f"{row.get('unit')}|{row.get('face_ref')}"
        if not row.get("unit") or not row.get("face_ref") or key in seen_refs:
            stats["duplicate_face_ref"] += 1
            continue
        vector = parse_embedding(row)
        if not vector:
            stats["empty_embedding"] += 1
            continue
        bytes_ref = str(row.get("bytes_ref") or "")
        if bytes_ref and bytes_ref in seen_bytes:
            stats["duplicate_bytes"] += 1
            continue
        if any(cosine(vector, other) >= NEAR_DUPLICATE_COSINE
               for other in per_unit.get(str(row["unit"]), ())):
            stats["near_duplicate_vector"] += 1
            continue
        seen_refs.add(key)
        if bytes_ref:
            seen_bytes.add(bytes_ref)
        per_unit.setdefault(str(row["unit"]), []).append(vector)
        kept.append({"unit": str(row["unit"]), "face_ref": str(row["face_ref"]),
                     "role": str(row.get("role") or "unassigned"), "bytes_ref": bytes_ref,
                     "material_ref": str(row.get("material_ref") or ""),
                     "embedding": vector, "digest": embedding_digest(vector),
                     "model_version": str(row.get("model_version") or "")})
    stats["kept"] = len(kept)
    return kept, stats


def dedupe_gallery(rows: list[dict]) -> tuple[list[dict], dict]:
    stats = {"input_rows": len(rows), "missing_person_or_embedding": 0,
             "duplicate_ref": 0, "conflicting_bytes": 0, "kept": 0}
    kept: dict[str, dict] = {}
    key_of_bytes: dict[str, str] = {}
    owner_of_bytes: dict[str, str] = {}
    for row in rows:
        person, _ = person_key(row.get("person_ref"))
        vector = parse_embedding(row)
        ref_id = str(row.get("ref_id") or row.get("bytes_ref") or "")
        if not person or not vector or not ref_id:
            stats["missing_person_or_embedding"] += 1
            continue
        bytes_ref = str(row.get("bytes_ref") or "")
        owner = owner_of_bytes.get(bytes_ref, "")
        key = f"{person}|{ref_id}"
        if bytes_ref and owner and owner != person:
            stats["conflicting_bytes"] += 1
            kept.pop(key_of_bytes.get(bytes_ref, ""), None)
            kept.pop(key, None)
            owner_of_bytes.pop(bytes_ref, None)
            key_of_bytes.pop(bytes_ref, None)
            continue
        if key in kept:
            stats["duplicate_ref"] += 1
            continue
        if bytes_ref:
            owner_of_bytes[bytes_ref] = person
            key_of_bytes[bytes_ref] = key
        kept[key] = {"person": person, "ref_id": ref_id, "bytes_ref": bytes_ref,
                     "material_ref": str(row.get("material_ref") or ""),
                     "embedding": vector, "digest": embedding_digest(vector),
                     "provenance": str(row.get("provenance") or "")}
    ordered = sorted(kept.values(), key=lambda r: (r["person"], r["ref_id"]))
    stats["kept"] = len(ordered)
    return ordered, stats


def exclude_leakage(gallery: list[dict], probes: list[dict]) -> tuple[list[dict], dict]:
    """A gallery reference that IS the probe (same bytes, same material, same
    vector) proves nothing: drop it, count the drop and name the probe it came
    from, so the affected query cannot be decided either."""
    stats = {"gallery_before": len(gallery), "dropped_same_bytes": 0,
             "dropped_same_material": 0, "dropped_copied_vector": 0, "gallery_after": 0,
             "touched_probes": []}
    owners: dict[str, dict[str, set[str]]] = {"bytes": {}, "material": {}, "digest": {}}
    field_of = {"bytes": "bytes_ref", "material": "material_ref", "digest": "digest"}
    for probe in probes:
        key = f"{probe['unit']}|{probe['face_ref']}"
        for reason, field in field_of.items():
            value = str(probe.get(field) or "")
            if value:
                owners[reason].setdefault(value, set()).add(key)
    probe_vectors = [p["embedding"] for p in probes]
    kept: list[dict] = []
    touched: set[str] = set()
    for ref in gallery:
        reason = ""
        if ref["bytes_ref"] and ref["bytes_ref"] in owners["bytes"]:
            stats["dropped_same_bytes"] += 1
            reason = "bytes"
        elif ref["material_ref"] and ref["material_ref"] in owners["material"]:
            stats["dropped_same_material"] += 1
            reason = "material"
        elif ref["digest"] in owners["digest"]:
            stats["dropped_copied_vector"] += 1
            reason = "digest"
        elif any(cosine(ref["embedding"], vector) >= IDENTICAL_PROBE_COSINE
                 for vector in probe_vectors):
            stats["dropped_copied_vector"] += 1
            reason = "vector"
        else:
            kept.append(ref)
            continue
        if reason == "vector":
            touched |= {f"{p['unit']}|{p['face_ref']}" for p in probes
                        if cosine(ref["embedding"], p["embedding"]) >= IDENTICAL_PROBE_COSINE}
        else:
            touched |= owners[reason].get(str(ref.get(field_of[reason]) or ""), set())
    stats["touched_probes"] = sorted(touched)
    stats["touched_probe_count"] = len(touched)
    return kept, stats


def _probe_role_claims(probes: list[dict], attested: dict[str, set[str]]) -> tuple[
        dict[str, set[str]], set[str], set[str]]:
    """Roles each probe row asserts, plus unattested units and rows that dispute the state."""
    claimed: dict[str, set[str]] = {}
    unattested: set[str] = set()
    mismatched: set[str] = set()
    for row in probes:
        roles = attested.get(row["unit"])
        want = str(row["role"])
        if roles is None:
            unattested.add(row["unit"])
            roles = {want}
        elif want not in roles:
            mismatched.add(row["unit"])
        claimed.setdefault(row["unit"], set()).update(roles | {want})
    return claimed, unattested, mismatched


def _label_role_claims(labels: list[dict],
                       attested: dict[str, set[str]]) -> tuple[dict[str, set[str]], set[str]]:
    """Roles carried by label rows; an unattested unit still enters the tally, with no roles."""
    claimed: dict[str, set[str]] = {}
    unattested: set[str] = set()
    for row in labels:
        unit = str(row.get("unit"))
        roles = attested.get(unit)
        if roles is None:
            unattested.add(unit)
            claimed.setdefault(unit, set())
            continue
        claimed.setdefault(unit, set()).update(roles)
    return claimed, unattested


def role_gates(probes: list[dict], labels: list[dict], units_roles: dict) -> dict:
    """A unit sits in exactly one attested role, and calibration never shares a unit
    with test. A role that only the observations file asserts for itself is not attested.
    """
    attested = {unit: roles_of(roles) for unit, roles in units_roles.items()}
    unit_roles: dict[str, set[str]] = {unit: set(roles) for unit, roles in attested.items()}
    probe_roles, unattested, mismatched = _probe_role_claims(probes, attested)
    label_roles, label_unattested = _label_role_claims(labels, attested)
    unattested |= label_unattested
    for part in (probe_roles, label_roles):
        for unit, roles in part.items():
            unit_roles.setdefault(unit, set()).update(roles)
    multi_role = sorted(u for u, roles in unit_roles.items() if len(roles) > 1)
    calib = {u for u, roles in unit_roles.items() if "calibration" in roles}
    test = {u for u, roles in unit_roles.items() if "test" in roles}
    overlap = sorted(calib & test)
    conflicts = sorted(u for u, roles in attested.items() if len(roles) > 1)
    violations = []
    if multi_role:
        violations.append("unit_in_multiple_roles")
    if overlap:
        violations.append("calibration_test_unit_overlap")
    if conflicts:
        violations.append("unit_roles_conflict_in_states")
    if mismatched:
        violations.append("role_claim_mismatch")
    if unattested:
        violations.append("roles_not_attested")
    return {"state": "measured" if unit_roles else "no_data", "units": len(unit_roles),
            "multi_role_units": len(multi_role), "calibration_units": len(calib),
            "test_units": len(test), "unattested_units": len(unattested),
            "mismatched_role_units": len(mismatched), "conflicting_state_units": len(conflicts),
            "violations": sorted(set(violations)), "violation_count": len(set(violations))}


def attested_roles(states_rows: list[dict]) -> dict[str, set[str]]:
    """Every role a unit was ever recorded with; a unit with two roles is a conflict."""
    roles: dict[str, set[str]] = {}
    for row in states_rows:
        if row.get("unit"):
            roles.setdefault(str(row["unit"]), set()).add(str(row.get("role") or "unassigned"))
    return roles


def roles_of(value: object) -> set[str]:
    if isinstance(value, (set, list, tuple)):
        return {str(item) for item in value}
    return {str(value)}


# ------------------------------------------------------------------- statistics
def wilson_interval(k: int, n: int, z: float = Z_95) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 1.0)
    phat = k / n
    denom = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def binom_cdf(k: int, n: int, p: float) -> float:
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    logs = [log_comb(n, i) + i * math.log(p) + (n - i) * math.log1p(-p)
            for i in range(k + 1)]
    peak = max(logs)
    return min(1.0, sum(math.exp(value - peak) for value in logs) * math.exp(peak))


def bisect_cdf(target: float, k: int, n: int, lo: float, hi: float) -> float:
    """Solve binom_cdf(k, n, p) = target for p; the CDF falls as p grows."""
    for _ in range(80):
        mid = (lo + hi) / 2
        if binom_cdf(k, n, mid) > target:
            lo = mid
        else:
            hi = mid
    return hi


def clopper_pearson(k: int, n: int, alpha: float = ALPHA) -> tuple[float, float]:
    """Exact binomial interval by bisection on the CDF; no special functions."""
    if n <= 0:
        return (0.0, 1.0)
    lower = 0.0 if k <= 0 else bisect_cdf(1 - alpha / 2, k - 1, n, 0.0, k / n)
    upper = 1.0 if k >= n else bisect_cdf(alpha / 2, k, n, k / n, 1.0)
    return (lower, upper)


def one_sided_upper(k: int, n: int, alpha: float = ALPHA) -> tuple[float | None, str]:
    """95% one-sided upper bound on a rate: exact where tractable, else Wilson."""
    if n <= 0:
        return (None, "no_data")
    if k == 0:
        return (round(1 - alpha ** (1 / n), 6), "exact_zero_events")
    if n <= 400:
        return (round(bisect_cdf(alpha, k, n, 0.0, 1.0), 6), "clopper_pearson")
    return (round(wilson_interval(k, n, Z_ONE_SIDED_95)[1], 6), "wilson")


def rate(k: int, n: int) -> dict:
    if n <= 0:
        return {"state": "no_data", "numerator": 0, "denominator": 0, "value": None,
                "ci95": [None, None], "reason": "empty_denominator"}
    lo, hi = wilson_interval(k, n)
    return {"state": "measured", "numerator": k, "denominator": n, "value": r4(k / n),
            "ci95": [r4(lo), r4(hi)]}


def units_needed_for_target(alpha: float = ALPHA, target: float = WRONG_FILM_TARGET) -> int:
    """Clean units with zero wrong assignments needed to bound the per-film rate."""
    n = 1
    while n < 200000:
        if 1 - alpha ** (1 / n) < target:
            return n
        n += 1
    return -1


# ----------------------------------------------------------------------- scoring
def verification_pairs(probes: list[dict], gallery: list[dict]) -> dict:
    """Genuine = probe face against its labelled person's references, impostor =
    against every other person. `absent` labels are excluded: they are scored as
    false accepts in identification, not as verification pairs."""
    by_person: dict[str, list[dict]] = {}
    for ref in gallery:
        by_person.setdefault(ref["person"], []).append(ref)
    genuine: list[dict] = []
    impostor: list[dict] = []
    for probe in probes:
        person = probe.get("label_person")
        if not person or probe.get("expect") == "absent":
            continue
        for other, refs in by_person.items():
            for ref in refs:
                pair = {"unit": probe["unit"], "role": probe["role"],
                        "face_ref": probe["face_ref"],
                        "cosine": cosine(probe["embedding"], ref["embedding"])}
                (genuine if other == person else impostor).append(pair)
    return {"genuine": genuine, "impostor": impostor}


def roc_counts(pairs: list[dict], threshold: float) -> tuple[int, int]:
    hit = sum(1 for p in pairs if p["cosine"] >= threshold)
    return hit, len(pairs) - hit


def select_threshold(genuine: list[dict], impostor: list[dict],
                     fpr_budget: float) -> dict:
    """Operating point that respects the FPR budget, on calibration pairs only.

    When no grid point meets the budget there is no operating point: the run is
    `unverified` and emits no threshold. A best-separation (Youden) substitute is
    forbidden because it silently trades the stated false-accept budget for a number.
    """
    cal_g = [p for p in genuine if p["role"] == "calibration"]
    cal_i = [p for p in impostor if p["role"] == "calibration"]
    base = {"threshold": None, "grid_points": len(THRESHOLDS), "fallback": "none",
            "calibration_genuine": len(cal_g), "calibration_impostor": len(cal_i),
            "calibration_tpr": None, "calibration_fpr": None, "closest_fpr": None,
            "decides": False, "fpr_budget": fpr_budget}
    if not cal_g or not cal_i:
        return {**base, "state": "unverified", "reason": "no_calibration_pairs"}
    best: tuple[float, float, float] | None = None
    closest: tuple[float, float, float] | None = None
    for threshold in THRESHOLDS:
        tp, _ = roc_counts(cal_g, threshold)
        fp, _ = roc_counts(cal_i, threshold)
        tpr, fpr = tp / len(cal_g), fp / len(cal_i)
        if closest is None or fpr < closest[2] - 1e-12 or (
                abs(fpr - closest[2]) < 1e-12 and threshold > closest[0]):
            closest = (threshold, tpr, fpr)
        if fpr <= fpr_budget and (best is None or tpr > best[1] or
                                  (abs(tpr - best[1]) < 1e-12 and threshold > best[0])):
            best = (threshold, tpr, fpr)
    if best is None:
        return {**base, "state": "unverified", "reason": "fpr_budget_unreachable",
                "closest_fpr": r4(closest[2]) if closest else None,
                "note": "no grid point meets the budget; a substitute threshold is refused"}
    return {**base, "state": "measured", "reason": "", "decides": True,
            "threshold": best[0], "calibration_tpr": r4(best[1]),
            "calibration_fpr": r4(best[2]),
            "closest_fpr": r4(min(best[2], closest[2]) if closest else best[2])}


def selection_blocker(selection: dict) -> str:
    """Gate code for a threshold selection that cannot carry a decision."""
    if selection["state"] == "measured":
        return ""
    return str(selection.get("reason") or "no_operating_point")


def verification_metrics(genuine: list[dict], impostor: list[dict],
                         threshold: float | None, role: str,
                         blockers: tuple[str, ...] = ()) -> dict:
    scope_g = [p for p in genuine if p["role"] == role]
    scope_i = [p for p in impostor if p["role"] == role]
    out = {"role": role, "genuine_pairs": len(scope_g), "impostor_pairs": len(scope_i),
           "threshold": threshold, "blocked_by": sorted(blockers)}
    if not scope_g or not scope_i:
        out.update({"state": "no_data", "reason": f"no_{role}_verification_pairs"})
        return out
    if blockers:
        out.update({"state": "blocked", "reason": "decision_gate_violated", "decides": False})
        return out
    if threshold is None:
        out.update({"state": "unverified", "reason": "no_threshold_selected"})
        return out
    tp, _ = roc_counts(scope_g, threshold)
    fp, _ = roc_counts(scope_i, threshold)
    out.update({"state": "measured", "decides": True, "tpr": rate(tp, len(scope_g)),
                "fnr": rate(len(scope_g) - tp, len(scope_g)),
                "far_at_threshold": rate(fp, len(scope_i))})
    return out


def score_limitations(labels: dict, ident: dict, cov: dict, fpr_budget: float,
                      margin: float, selection: dict | None = None,
                      blockers: tuple[str, ...] = ()) -> list[str]:
    needed = units_needed_for_target()
    notes = [
        "a label counts only when blind, face-level, backed by >=2 attributable "
        "annotators, and free of any derivation from a scored field",
        "gallery references sharing bytes, material or vector with a probe are dropped "
        "before scoring, and every query whose own face leaked into the gallery loses its "
        "decision and its rank claim",
        "a face whose accepted labels disagree is a conflict: excluded, never resolved",
        f"the operating point comes from calibration only (FPR budget {fpr_budget}, "
        f"identification margin {margin})",
        "a cut gallery scan, a gallery with fewer than "
        f"{MIN_GALLERY_PEOPLE} people and a run without an operating point void the "
        "decision of the affected query instead of scoring it as zero",
        "no media bytes and no model weights were read by this run",
    ]
    if not labels["accepted"]:
        notes.append("0 independent labels -> every accuracy metric is no_data, not 0.0")
    if selection is not None and selection["state"] != "measured":
        notes.append(f"no operating point ({selection['reason']}): a substitute threshold "
                     "(Youden / best separation) is refused, so accuracy stays unverified "
                     "instead of being measured at an unstated false-accept rate")
    if ident["film_level"]["units_evaluated"] < needed:
        notes.append(f"bounding the per-film wrong-assignment rate below 1/1000 needs >= "
                     f"{needed} clean units with zero wrong assignments; today "
                     f"{ident['film_level']['units_evaluated']} eligible units, "
                     f"{ident['film_level']['decisions']} of them decided")
    if ident["truncated_queries"]:
        notes.append(f"{ident['truncated_queries']} queries hit --max-gallery-per-query: "
                     "their scores are a lower bound, they carry no decision, and the run "
                     "is blocked rather than measured")
    if blockers:
        notes.append("decision blocked by " + ", ".join(blockers))
    if cov["unresolved_labels"]:
        notes.append(f"{cov['unresolved_labels']} accepted label rows are `unresolved`: "
                     "outside accuracy, inside coverage")
    return notes


def gallery_scores(probe: dict, by_person: dict[str, list[dict]], people: list[str],
                   cap: int) -> tuple[dict[str, float], bool]:
    """Best cosine per gallery person, capped so one run stays bounded."""
    scores: dict[str, float] = {}
    compared = 0
    truncated = False
    for person in people:
        if truncated:
            break
        for ref in by_person[person]:
            if compared >= cap:
                truncated = True
                break
            compared += 1
            value = cosine(probe["embedding"], ref["embedding"])
            if value > scores.get(person, -1.0):
                scores[person] = value
    return scores, truncated


def role_block(rows: list[dict], role: str, blockers: tuple[str, ...] = ()) -> dict:
    """Ranking and decision counts for one role, over queries the gates still allow.

    A void query (cut gallery, single-person gallery, leaked reference) carries no
    ranking claim at all, so it leaves the denominator instead of becoming a zero.
    """
    scope_all = [r for r in rows if r["role"] == role]
    scope = [r for r in scope_all if r["eligible"]]
    present = [r for r in scope if r["expect"] == "present"]
    absent = [r for r in scope if r["expect"] == "absent"]
    decided_present = [r for r in present if r["decided"]]
    correct = [r for r in decided_present if r["best_person"] == r["label_person"]]
    state = "no_data"
    reason = f"no_{role}_queries_with_independent_labels"
    if scope_all:
        state = "blocked" if blockers else ("measured" if any(r["decided"] for r in scope)
                                            else "incomparable")
        reason = (", ".join(sorted(blockers)) if blockers else
                  "" if any(r["decided"] for r in scope)
                  else "no_query_in_this_role_could_be_decided")
    return {"queries": len(scope_all), "eligible_queries": len(scope),
            "void_queries": len(scope_all) - len(scope),
            "present_queries": len(present),
            "absent_queries": len(absent),
            "unresolved_queries": len([r for r in scope if r["expect"] == "unresolved"]),
            "decided_queries": len([r for r in scope_all if r["decided"]]),
            "rank1": rate(len([r for r in present if r["rank1_hit"]]), len(present)),
            "precision_at_1": rate(len(correct), len(decided_present)),
            "decision_coverage": rate(len(decided_present), len(present)),
            "false_accept_absent": rate(len([r for r in absent if r["decided"]]), len(absent)),
            "wrong_assignments": len([r for r in scope if r["wrong"]]),
            "blocked_by": sorted(set(blockers) | {code for r in scope_all
                                                  for code in r["void_reasons"]}),
            "state": state, "reason": reason}


VOID_REASONS = {"truncated": "gallery_truncated", "incomparable": "gallery_incomparable",
                "leaked": "gallery_probe_leakage"}


def goal_assessment(blockers: tuple[str, ...], units: set[str], decided_units: set[str],
                    upper: float | None, target: float = WRONG_FILM_TARGET) -> tuple[bool, str]:
    """Whether the per-film bound may be called met. A bound over units that produced no
    decision, or over a run with any gate violation, never is, however small it looks."""
    if not units or upper is None:
        return (False, "no_data")
    if blockers:
        return (False, "blocked")
    if decided_units != units:
        return (False, "incomparable")
    return (upper < target, "met" if upper < target else "not_met")


def identification(probes: list[dict], gallery: list[dict], threshold: float | None,
                   margin: float, max_gallery_per_query: int,
                   blockers: tuple[str, ...] = ()) -> dict:
    """1:N ranking and film-level exposure. `blockers` voids every decision in the run.

    A query whose gallery scan was cut, whose gallery cannot separate two people, or
    whose own vector leaked into the gallery never becomes a decision or a rank claim,
    and `goal_met` is only reachable when the run has decisions and no gate violation.
    """
    by_person: dict[str, list[dict]] = {}
    for ref in gallery:
        by_person.setdefault(ref["person"], []).append(ref)
    people = sorted(by_person)
    comparable = len(people) >= MIN_GALLERY_PEOPLE
    rows: list[dict] = []
    for probe in probes:
        if probe.get("expect") not in LABEL_VALUES or not people:
            continue
        scores, truncated = gallery_scores(probe, by_person, people, max_gallery_per_query)
        if not scores:
            continue
        void = []
        if truncated:
            void.append("truncated")
        if not comparable:
            void.append("incomparable")
        if probe.get("leaked"):
            void.append("leaked")
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        best_person, best_score = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else None
        eligible = not void
        decided = bool(eligible and threshold is not None and not blockers
                       and best_score >= threshold
                       and (second is None or best_score - second >= margin))
        rows.append({"unit": probe["unit"], "role": probe["role"], "expect": probe["expect"],
                     "label_person": probe.get("label_person"),
                     "best_person": best_person if decided else None,
                     "best_cosine": r4(best_score),
                     "margin_gap": r4(best_score - second if second is not None else None),
                     "decided": decided, "eligible": eligible,
                     "void_reasons": [VOID_REASONS[v] for v in void],
                     "rank1_hit": best_person == probe.get("label_person") if eligible else False,
                     "wrong": bool(decided and (probe.get("expect") != "present"
                                                or best_person != probe.get("label_person"))),
                     "truncated": truncated})
    eligible_rows = [r for r in rows if r["eligible"]]
    per_unit: dict[str, list[dict]] = {}
    for row in eligible_rows:
        per_unit.setdefault(row["unit"], []).append(row)
    decided_units = {r["unit"] for r in eligible_rows if r["decided"]}
    wrong_units = sorted(u for u, r in per_unit.items() if any(x["wrong"] for x in r))
    upper, method = one_sided_upper(len(wrong_units), len(per_unit))
    decisions = len([r for r in eligible_rows if r["decided"]])
    goal_met, goal_state = goal_assessment(tuple(blockers), set(per_unit), decided_units, upper)
    truncated = len([r for r in rows if "gallery_truncated" in r["void_reasons"]])
    return {"queries": len(rows),
            "by_role": {role: role_block(rows, role, blockers)
                        for role in ("calibration", "test", "pilot", "hard_pilot")},
            "film_level": {"units_evaluated": len(per_unit),
                           "units_with_decision": len(decided_units),
                           "units_with_wrong_assignment": len(wrong_units),
                           "decisions": decisions,
                           "observed_rate": rate(len(wrong_units), len(per_unit)),
                           "upper_95_one_sided": upper, "upper_method": method,
                           "target": r4(WRONG_FILM_TARGET),
                           "goal_met": goal_met, "goal_state": goal_state,
                           "blocked_by": sorted(set(blockers)),
                           "state": ("blocked" if blockers else "no_data" if not rows else
                                     "measured" if decisions else "incomparable"),
                           "reason": (", ".join(sorted(blockers)) if blockers else
                                      "" if per_unit and decisions else
                                      "every_query_was_voided_by_a_gallery_gate"
                                      if rows else "no_decisions_on_independent_labels")},
            "eligible_queries": len(eligible_rows),
            "truncated_queries": truncated,
            "incomparable_queries": len([r for r in rows
                                         if "gallery_incomparable" in r["void_reasons"]]),
            "leaked_queries": len([r for r in rows
                                   if "gallery_probe_leakage" in r["void_reasons"]]),
            "gallery_people": len(people), "gallery_comparable": comparable}


def run_blockers(labels: dict, probes: list[dict], gallery: list[dict], leakage: dict,
                 gates: dict, capability: dict, model_versions: list[str],
                 gallery_stats: dict) -> list[str]:
    """Everything that voids a decision before a single cosine is compared."""
    codes: list[str] = []
    if not labels["accepted"]:
        codes.append("no_independent_face_labels")
    if not probes:
        codes.append("no_probe_embeddings")
    if not gallery:
        codes.append("empty_gallery_after_dedup")
    if leakage["dropped_same_bytes"] + leakage["dropped_same_material"] \
            + leakage["dropped_copied_vector"]:
        codes.append("gallery_probe_leakage:"
                     f"{leakage['dropped_same_bytes']}b+{leakage['dropped_same_material']}m"
                     f"+{leakage['dropped_copied_vector']}v")
    if gallery_stats["conflicting_bytes"]:
        codes.append(f"cross_person_bytes:{gallery_stats['conflicting_bytes']}")
    if gates["violations"]:
        codes.append("unit_role_violation:" + "+".join(gates["violations"]))
    if len(model_versions) > 1:
        codes.append("multiple_model_versions:" + "+".join(model_versions))
    if not model_versions:
        codes.append("model_version_unrecorded")
    if capability["state"] != "runnable":
        codes.append("sface_runtime_not_runnable:" + "+".join(capability["blockers"]))
    return sorted(set(codes))


NO_DATA_CLASS = ("no_independent_face_labels", "no_probe_embeddings",
                 "empty_gallery_after_dedup", "no_probe_embeddings_supplied")


def decision_gate(pre: list[str], selection: dict, ident: dict) -> dict:
    """The single answer a downstream consumer is allowed to read."""
    blockers = list(pre)
    if selection_blocker(selection):
        blockers.append(selection_blocker(selection))
    if ident["truncated_queries"]:
        blockers.append(f"gallery_truncated:{ident['truncated_queries']}")
    if ident["incomparable_queries"]:
        blockers.append(f"gallery_incomparable:{ident['gallery_people']}")
    if ident["leaked_queries"]:
        blockers.append(f"gallery_leakage_query:{ident['leaked_queries']}")
    if not ident["film_level"]["decisions"]:
        blockers.append("no_decisions")
    blockers = sorted(set(blockers))
    missing = [c for c in blockers if c in NO_DATA_CLASS]
    state = ("no_data" if missing else "blocked" if blockers else "measured")
    return {"authorised": state == "measured", "state": state, "blockers": blockers,
            "no_data_blockers": missing,
            "goal_met": bool(ident["film_level"]["goal_met"] and not blockers),
            "goal_state": ident["film_level"]["goal_state"] if not blockers
            else "blocked",
            "note": "an unauthorised run may still show its raw counts, but no metric "
                    "state is `measured` and no `goal_met` is claimed"}


def coverage(probes: list[dict], labels: dict, units_roles: dict[str, str]) -> dict:
    labeled = {face_key(r) for r in labels["accepted"]}
    units_with_labels = {r["unit"] for r in labels["accepted"]}
    return {"probe_faces": len(probes), "faces_with_independent_label": len(labeled),
            "label_coverage": rate(len(labeled), len(probes)),
            "units_in_sample": len(units_roles),
            "units_with_independent_label": len(units_with_labels),
            "unit_coverage": rate(len(units_with_labels), len(units_roles)),
            "rejected_label_rows": len(labels["rejected"]),
            "conflict_faces": len(labels["conflict_faces"]),
            "unresolved_labels": len([r for r in labels["accepted"]
                                      if r["label"] == "unresolved"])}


def uncertainty(labels: dict, film_level: dict, probes: list[dict]) -> dict:
    independent = len(labels["accepted"])
    return {"independent_label_rows": independent, "probe_faces": len(probes),
            "units_evaluated": film_level["units_evaluated"],
            "interval_method": "Wilson 95% on every rate; exact one-sided "
                               "Clopper-Pearson (rule of three at k=0) on the per-film "
                               "wrong-assignment rate",
            "clean_units_needed_for_1_per_1000": units_needed_for_target(),
            "state": "measured" if independent else "no_data",
            "note": "intervals on 0 labelled rows carry no information; accuracy stays "
                    "no_data until blind face labels exist"}


# ------------------------------------------------------------------- capability
def candidate_paths(raw: str, manifest_dir: str) -> list[str]:
    if os.path.isabs(raw):
        return [raw]
    here = os.path.join(manifest_dir, raw)
    parent = os.path.join(manifest_dir, "..", raw)
    workspace = os.path.join(manifest_dir, "..", "..", raw)
    return [here, parent, workspace, os.path.join(".", raw)]


def describe_model(entry: dict, manifest_dir: str = "") -> dict:
    """One pinned checkpoint: existence plus a SHA-256 match. Nothing is loaded.

    Path and digest follow the runtime override order (environment first) so that the
    same pin can be checked in a container and on a workstation. Only the file is
    hashed; no model is parsed, imported, or executed.
    """
    raw = os.getenv(str(entry.get("path_env") or ""), "").strip() or str(
        entry.get("weights") or entry.get("path") or "")
    env_digest = os.getenv(str(entry.get("digest_env") or ""), "").strip().lower()
    expected = env_digest or str(entry.get("sha256") or "").lower()
    name = str(entry.get("name") or "unnamed")
    found = next((c for c in candidate_paths(raw, manifest_dir) if raw and os.path.isfile(c)), "")
    if not found:
        return {"name": name, "state": "no_data", "reason": "weights_absent_or_unpinned",
                "expected_bytes": entry.get("size_bytes")}
    digest = hashlib.sha256()
    with open(found, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    matched = bool(expected) and digest.hexdigest() == expected
    return {"name": name, "state": "present" if matched else "digest_mismatch",
            "reason": "" if matched else "pinned_digest_mismatch",
            "size_bytes": os.path.getsize(found)}


def capability_report(models_json: str = "",
                      modules: dict[str, bool] | None = None) -> dict:
    """Whether the pinned SFace runtime could run here. Never imports OpenCV and
    never loads a model: it only checks module availability and a file digest.

    `modules` lets a test state the interpreter's module census; production callers
    leave it empty and get the real `find_spec` probe.
    """
    if modules is None:
        modules = {name: importlib.util.find_spec(name) is not None
                   for name in RUNTIME_MODULES}
    manifest_dir = os.path.dirname(os.path.abspath(models_json)) if models_json else ""
    models: list[dict] = []
    if models_json:
        if os.path.isfile(models_json):
            with open(models_json, encoding="utf-8") as handle:
                payload = json.loads(handle.read())
            entries = payload if isinstance(payload, list) else payload.get("models", [])
            models = [describe_model(entry, manifest_dir) for entry in entries]
        else:
            models = [{"name": os.path.basename(models_json), "state": "no_data",
                       "reason": "models_manifest_missing"}]
    blockers = [name for name, ok in modules.items()
                if not ok and name in RUNTIME_REQUIRED]
    missing = [model for model in models if model["state"] != "present"]
    if models and missing:
        blockers.extend(model["reason"] for model in missing)
    if not models:
        blockers.append("no_models_manifest")
    unique = [reason for index, reason in enumerate(blockers) if reason not in blockers[:index]]
    return {"modules": modules, "models": models, "blockers": unique,
            "state": "runnable"
            if all(modules.get(name) for name in RUNTIME_REQUIRED) and models and not missing
            else "not_runnable",
            "note": "this harness scores embeddings; detection and embedding must come "
                    "from the pinned runtime, never from a substitute checkpoint"}


# ------------------------------------------------------------------------ audit
def reference_census(references: list[dict], material: list[dict]) -> dict:
    persons = {person_key(r.get("person_ref"))[0] for r in references if r.get("person_ref")}
    owners: dict[str, set[str]] = {}
    for row in references:
        owners.setdefault(str(row.get("bytes_ref") or ""), set()).add(
            person_key(row.get("person_ref"))[0])
    pairs = {(person_key(r.get("person_ref"))[0], str(r.get("bytes_ref") or ""))
             for r in references}
    ref_bytes = {str(r.get("bytes_ref") or "") for r in references if r.get("bytes_ref")}
    ref_material = {str(r.get("material_ref") or "") for r in references
                    if r.get("material_ref")}
    probe_bytes = {str(r.get("bytes_ref") or "") for r in material}
    probe_material = {str(r.get("material_ref") or "") for r in material}
    source_kinds: dict[str, int] = {}
    face_counts: dict[str, int] = {}
    for row in references:
        kind = str(row.get("source_kind") or "unspecified")
        source_kinds[kind] = source_kinds.get(kind, 0) + 1
        key = str(row.get("face_count"))
        face_counts[key] = face_counts.get(key, 0) + 1
    return {"rows": len(references), "distinct_persons": len(persons),
            "distinct_bytes": len(owners),
            "duplicate_person_bytes_pairs": len(references) - len(pairs),
            "bytes_bound_to_multiple_persons": len([b for b, o in owners.items() if len(o) > 1]),
            "source_kinds": dict(sorted(source_kinds.items())),
            "declared_face_count_histogram": dict(sorted(face_counts.items())),
            "gallery_probe_byte_overlap_rows": len(ref_bytes & probe_bytes),
            "gallery_probe_material_overlap_rows": len(ref_material & probe_material),
            "usable_as_independent_labels": 0,
            "independence": "external declarations bind a photo to a name, not one "
                            "detected face to one person: they cannot label a probe"}


def material_census(material: list[dict]) -> dict:
    kinds: dict[str, int] = {}
    by_bytes: dict[str, set[str]] = {}
    for row in material:
        kind = str(row.get("kind") or "unspecified")
        kinds[kind] = kinds.get(kind, 0) + 1
        key = str(row.get("sha256") or row.get("bytes_ref") or row.get("material_ref"))
        by_bytes.setdefault(key, set()).add(str(row.get("unit")))
    return {"rows": len(material), "kinds": dict(sorted(kinds.items())),
            "distinct_bytes": len(by_bytes),
            "cross_unit_reused_bytes": len([k for k, u in by_bytes.items() if len(u) > 1]),
            "units": len({str(r.get("unit")) for r in material}), "bytes_read": 0,
            "note": "paths were used only as opaque keys; no media bytes were read"}


def audit_snapshot(ledger_path: str, states_path: str, blind_dir: str,
                   inputs_dir: str) -> dict:
    ledger = read_jsonl(ledger_path)
    states = read_jsonl(states_path)
    cards_path = os.path.join(blind_dir, "blind-cards.jsonl")
    keying_path = os.path.join(blind_dir, "keying.jsonl")
    cards = read_jsonl(cards_path) if os.path.isfile(cards_path) else []
    keying = read_jsonl(keying_path) if os.path.isfile(keying_path) else []
    labels_path = os.path.join(inputs_dir, "labels.jsonl")
    refs_path = os.path.join(inputs_dir, "references.jsonl")
    material_path = os.path.join(inputs_dir, "material.jsonl")
    proposals_path = os.path.join(inputs_dir, "proposals.jsonl")
    labels = read_jsonl(labels_path) if os.path.isfile(labels_path) else []
    references = read_jsonl(refs_path) if os.path.isfile(refs_path) else []
    material = read_jsonl(material_path) if os.path.isfile(material_path) else []
    proposals = read_jsonl(proposals_path) if os.path.isfile(proposals_path) else []

    proposal_pairs = {(p.get("unit"), p.get("person_ref")) for p in proposals}
    judged = split_labels(labels, proposal_pairs, frozenset())
    by_origin: dict[str, dict] = {}
    for row in ledger:
        origin = str(row.get("origin") or "unspecified")
        bucket = by_origin.setdefault(origin, {"claims": 0, "disqualifier_hits": {}})
        bucket["claims"] += 1
        for code in row.get("disqualifiers") or ["missing_disqualifiers"]:
            bucket["disqualifier_hits"][code] = bucket["disqualifier_hits"].get(code, 0) + 1
    for bucket in by_origin.values():
        bucket["disqualifier_hits"] = dict(sorted(bucket["disqualifier_hits"].items()))

    states_by_role: dict[str, dict] = {}
    for row in states:
        role = str(row.get("role") or "unassigned")
        bucket = states_by_role.setdefault(role, {"units": 0, "independent": 0, "weak": 0,
                                                 "unknown": 0, "conflict": 0})
        bucket["units"] += 1
        key = str(row.get("state"))
        bucket[key] = bucket.get(key, 0) + 1
    declared_only = len([s for s in states if s.get("independent_claims", 0) == 0
                         and (s.get("claims") or 0) > 0])
    filled = len([c for c in cards if c.get("annotator_slots")])
    return {
        "verdict": "no_data" if not judged["accepted"] else "measurable",
        "role_gate": role_gates([], judged["accepted"], attested_roles(states)),
        "independent_label_rows": len(judged["accepted"]),
        "independent_units": len({r["unit"] for r in judged["accepted"]}),
        "label_gate": {"state": judged["state"], "reason": judged["reason"],
                       "accepted": len(judged["accepted"]),
                       "rejected": len(judged["rejected"]),
                       "conflict_faces": len(judged["conflict_faces"]),
                       "disqualifier_hits": judged["disqualifier_hits"],
                       "rejected_rows": judged["rejected"]},
        "rule_meaning": INDEPENDENCE_RULES,
        "unit_states": {"total": len(states), "by_role": dict(sorted(states_by_role.items())),
                        "independent_total": sum(b.get("independent", 0)
                                                 for b in states_by_role.values()),
                        "declared_cast_only_units": declared_only},
        "claim_ledger": {"claims": len(ledger), "by_origin": dict(sorted(by_origin.items()))},
        "blind_trial": {**card_capacity(cards), "cards_filled": filled, "keyed": len(keying),
                        "candidates_per_card": sorted({len(c.get("candidates") or [])
                                                       for c in cards}),
                        "state": "no_data" if not filled else "measured",
                        "reason": "" if filled else "blind_cards_unfilled"},
        "references": reference_census(references, material),
        "material": material_census(material),
        "face_vs_cast": {
            "cast_is_never_face_evidence": True,
            "units_where_declared_cast_is_the_only_support": declared_only,
            "faces_with_a_verified_identity_key": len(judged["accepted"]),
            "note": "the cast answers who plays the film; only a blind face-level "
                    "review answers who is in this frame"},
        "input_digests": {"ledger": file_digest(ledger_path), "states": file_digest(states_path),
                          "labels": file_digest(labels_path),
                          "references": file_digest(refs_path),
                          "material": file_digest(material_path),
                          "cards": file_digest(cards_path), "keying": file_digest(keying_path)},
    }


# ----------------------------------------------------------------------- report
def metric_rows(payload: dict) -> list[list[str]]:
    rows: list[list[str]] = []

    def emit(name: str, block: dict, role: str) -> None:
        state = str(block.get("state", "no_data"))
        if not block:
            rows.append([name, role, "no_data", "-", "-", "0"])
            return
        for key in ("tpr", "far_at_threshold", "precision_at_1", "rank1",
                    "decision_coverage", "false_accept_absent"):
            inner = block.get(key)
            if isinstance(inner, dict):
                ci = inner.get("ci95") or [None, None]
                row_state = state if state != "measured" else str(inner.get("state", state))
                rows.append([f"{name}.{key}", role, row_state,
                             fmt(inner.get("value")), f"[{fmt(ci[0])}, {fmt(ci[1])}]",
                             str(inner.get("denominator", 0))])
        if "observed_rate" in block:
            inner = block["observed_rate"]
            ci = inner.get("ci95") or [None, None]
            rows.append([f"{name}.wrong_per_film", role, state, fmt(inner.get("value")),
                         f"[{fmt(ci[0])}, {fmt(ci[1])}]", str(inner.get("denominator", 0))])
            rows.append([f"{name}.upper95", role, state, fmt(block.get("upper_95_one_sided")),
                         "-", str(block.get("units_evaluated", 0))])
            rows.append([f"{name}.goal", role, str(block.get("goal_state", state)),
                         "yes" if block.get("goal_met") else "no",
                         f"target {fmt(block.get('target'))}", str(block.get("decisions", 0))])
        if state in ("no_data", "unverified") and len(rows) == 0:
            rows.append([name, role, state, "-", "-", "0"])

    for entry in payload.get("verification", []):
        emit("verification", entry, str(entry.get("role", "-")))
    for role, block in sorted(payload.get("identification", {}).get("by_role", {}).items()):
        emit("identification", block, role)
    emit("film_level", payload.get("identification", {}).get("film_level", {}), "all")
    if str(payload.get("verdict", "")) == "blocked":
        rows = [[name, role, "blocked" if state == "measured" else state, value, ci, n]
                for name, role, state, value, ci, n in rows]
    return rows


def render_markdown(payload: dict) -> str:
    audit = payload.get("audit") or {}
    labels = payload["labels"]
    decision = payload.get("decision") or {}
    lines = [f"# {TASK_ID} — ocena offline SFace ({payload['command']})", "",
             f"**Werdykt: `{payload['verdict']}`** — {payload['headline']}", "",
             f"- decyzja: `{decision.get('state', 'not-evaluated')}`, autoryzowana: "
             f"`{decision.get('authorised', False)}`, goal_met: "
             f"`{decision.get('goal_met', False)}`",
             f"- blokery decyzji: "
             f"{', '.join(decision.get('blockers', []) or []) or 'brak'}",
             f"- uruchomienie: `{payload['invocation']}`, run-id `{payload['run_id']}`",
             f"- odciski wejść: {payload['input_digests']}",
             f"- etykiety: accept {labels['accepted_count']}, reject "
             f"{labels['rejected_count']}, konflikty {labels['conflict_faces']}",
             f"- duplikaty: {payload['dedup']}",
             f"- przeciek galeria↔próba: {payload['leakage']}",
             f"- pokrycie: {json.dumps(payload['coverage'], ensure_ascii=False, sort_keys=True)}",
             ""]
    if audit:
        lines += ["## Niezależność etykiet (przeliczone lokalnie)", "",
                  "- stany jednostek: " + json.dumps(audit["unit_states"]["by_role"], sort_keys=True),
                  f"- roszczenia: {audit['claim_ledger']['claims']} w originach "
                  f"{sorted(audit['claim_ledger']['by_origin'])}",
                  f"- kody dyskwalifikacji w wierszach etykiet: "
                  f"{json.dumps(labels['disqualifier_hits'], sort_keys=True)}",
                  f"- ślepe karty: wypełnione {audit['blind_trial']['cards_filled']}/"
                  f"{audit['blind_trial']['cards']} ({audit['blind_trial']['state']})",
                  f"- twarz vs obsada: obsada jest jedynym wsparciem w "
                  f"{audit['face_vs_cast']['units_where_declared_cast_is_the_only_support']} "
                  f"jednostkach; {audit['face_vs_cast']['note']}", ""]
    lines += ["## Metryki", "", "| metryka | rola | stan | wartość | 95% CI | n |",
              "|---|---|---|---|---|---|"]
    lines += ["| " + " | ".join(row) + " |" for row in payload["metric_rows"]]
    lines += ["", "## Bramy protokołu", ""]
    lines += [f"- `{name}`: {state} — {note}" for name, state, note in payload.get("gate_rows", [])]
    lines += ["", "## Zdolność uruchomienia", "",
              f"- stan: `{payload['capability']['state']}`",
              f"- moduły: {json.dumps(payload['capability']['modules'], sort_keys=True)}",
              f"- blokery: {payload['capability']['blockers']}", "", "## Ograniczenia", ""]
    lines += [f"- {note}" for note in payload["limitations"]]
    lines += ["", ""]
    return "\n".join(lines)


def write_report(out_dir: str, payload: dict, rejected_rows: list[dict]) -> int:
    markdown = render_markdown(payload)
    blob = dump_json(payload)
    findings = privacy_scan(blob + markdown)
    if findings:
        sys.stderr.write(f"privacy scan blocked the write: {findings}\n")
        return 2
    write_artifact(out_dir, "report.json", blob)
    write_artifact(out_dir, "report.md", markdown)
    write_artifact(out_dir, "gates.json", dump_json({"gates": payload["gates"],
                                                     "rows": payload["gate_rows"],
                                                     "decision": payload.get("decision", {})}))
    write_artifact(out_dir, "label-decisions.jsonl", "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rejected_rows))
    sys.stdout.write(f"{payload['command']} {payload['verdict']} -> {out_dir}/report.md\n")
    return 0


def redact_invocation(args: argparse.Namespace) -> str:
    parts = [f"python3 -B tools/sface_offline_eval_2612.py {args.command}", "--out <root>"]
    for flag in ("observations", "gallery", "labels", "unit_states", "proposals",
                 "models", "ledger", "blind_dir", "inputs_dir", "cards", "keying",
                 "reviews", "shared_accounts"):
        value = getattr(args, flag, "")
        if value:
            parts.append(f"--{flag.replace('_', '-')} <{os.path.basename(str(value))}>")
    return " ".join(parts)


# ----------------------------------------------------------------------- runs
def cmd_audit(args: argparse.Namespace) -> int:
    out_dir = resolve_run_dir(args.out, args.run_id)
    audit = audit_snapshot(args.ledger, args.unit_states, args.blind_dir, args.inputs_dir)
    capability = capability_report(args.models)
    roles = audit["role_gate"]
    leakage = audit["references"]
    blockers: list[str] = []
    if audit["independent_label_rows"] == 0:
        blockers.append("no_independent_face_labels")
    if audit["blind_trial"]["cards_filled"] == 0:
        blockers.append("blind_cards_unfilled")
    if capability["state"] != "runnable":
        blockers.append("sface_runtime_not_runnable:" + "+".join(capability["blockers"]))
    if not args.observations:
        blockers.append("no_probe_embeddings_supplied")
    if roles["violations"]:
        blockers.append("unit_role_violation:" + "+".join(roles["violations"]))
    if leakage["gallery_probe_byte_overlap_rows"] + \
            leakage["gallery_probe_material_overlap_rows"]:
        blockers.append("gallery_probe_leakage:"
                        f"{leakage['gallery_probe_byte_overlap_rows']}b"
                        f"+{leakage['gallery_probe_material_overlap_rows']}m")
    if leakage["bytes_bound_to_multiple_persons"]:
        blockers.append("cross_person_bytes:"
                        f"{leakage['bytes_bound_to_multiple_persons']}")
    blockers = sorted(set(blockers))
    missing = [c for c in blockers if c in NO_DATA_CLASS]
    verdict = ("no_data" if missing else "blocked" if blockers else "measurable")
    rejected = audit["label_gate"]["rejected_rows"]
    payload = {
        "task_id": TASK_ID, "command": "audit", "run_id": args.run_id,
        "verdict": verdict,
        "decision": {"authorised": False, "state": verdict, "blockers": blockers,
                     "no_data_blockers": missing, "goal_met": False,
                     "note": "audit is a census of the snapshot; it never authorises a "
                             "cast write, and a `measurable` verdict only says that "
                             "independent labels exist to score"},
        "headline": (f"trafność SFace nie jest mierzalna na lokalnych danych: "
                     f"{len(blockers)} blokady, {audit['independent_label_rows']} niezależnych "
                     f"etykiet poziom-twarz") if verdict != "measurable" else
                    f"{audit['independent_label_rows']} niezależnych etykiet i sprawne bramy: "
                    f"dalej liczy je `score`, nie ten census",
        "invocation": redact_invocation(args),
        "input_digests": audit["input_digests"], "audit": audit, "blockers": blockers,
        "labels": {"accepted_count": audit["independent_label_rows"],
                   "rejected_count": len(rejected),
                   "conflict_faces": audit["label_gate"]["conflict_faces"],
                   "disqualifier_hits": audit["label_gate"]["disqualifier_hits"],
                   "independent_units": audit["independent_units"]},
        "verification": [], "identification": {"by_role": {}, "film_level": {}},
        "coverage": {"label_coverage": f"0/{audit['unit_states']['total']}",
                     "units_in_sample": audit["unit_states"]["total"],
                     "faces_with_independent_label": 0,
                     "faces_total_exported": audit["material"]["rows"]},
        "uncertainty": {"independent_label_rows": audit["independent_label_rows"],
                        "units_evaluated": 0,
                        "clean_units_needed_for_1_per_1000": units_needed_for_target(),
                        "interval_method": "exact one-sided Clopper-Pearson; "
                                           "Wilson elsewhere", "state": "no_data"},
        "leakage": {"gallery_probe_byte_overlap_rows":
                    audit["references"]["gallery_probe_byte_overlap_rows"],
                    "gallery_probe_material_overlap_rows":
                    audit["references"]["gallery_probe_material_overlap_rows"],
                    "cross_person_shared_bytes_refs":
                    audit["references"]["bytes_bound_to_multiple_persons"],
                    "dropped_same_bytes": 0, "dropped_same_material": 0,
                    "dropped_copied_vector": 0,
                    "note": "no probe embeddings to compare; overlap measured on metadata"},
        "dedup": audit["material"],
        "gates": {**roles, "leakage": leakage,
                  "label_disqualifiers": audit["label_gate"]["disqualifier_hits"]},
        "capability": capability,
        "limitations": [
            "obsada sceny, wyjście modelu, galeria ewaluacyjna i deklarowane zdjęcia "
            "są z konstrukcji odruchem dyskwalifikowanym jako dowód o twarzy",
            "jeden aktor ludzki nie spełnia reguły dwóch przypisywalnych etykietujących",
            "brak wag SFace i runtime'u OpenCV lokalnie: nawet pełne etykiety nie dałyby "
            "wyniku bez przypiętego checkpointu",
            f"granica 1 błędny film na 1000 przy 95% pewności wymaga ≥ "
            f"{units_needed_for_target()} czystych jednostek, dziś 0 oznaczalnych",
            "liczby dotyczą zamrożonej migawki próby, nie całej biblioteki",
        ],
    }
    payload["gate_rows"] = [
        ["independent_labels", audit["label_gate"]["state"],
         str(audit["independent_label_rows"])],
        ["blind_cards_filled", audit["blind_trial"]["state"],
         f"{audit['blind_trial']['cards_filled']}/{audit['blind_trial']['cards']}"],
        ["unit_role_separation", "blocked" if roles["violations"] else roles["state"],
         ", ".join(roles["violations"]) or f"{roles['units']} units with an attested role"],
        ["cast_as_face_evidence", "measured",
         f"{audit['face_vs_cast']['units_where_declared_cast_is_the_only_support']} units"],
        ["gallery_probe_leakage",
         "blocked" if any(b.startswith(("gallery_probe_leakage", "cross_person_bytes"))
                          for b in blockers) else "measured",
         f"{leakage['gallery_probe_byte_overlap_rows']} byte rows, "
         f"{leakage['gallery_probe_material_overlap_rows']} material rows, "
         f"{leakage['bytes_bound_to_multiple_persons']} refs bound to >1 person"],
        ["duplicate_bindings", "measured",
         f"{leakage['duplicate_person_bytes_pairs']} person+bytes, "
         f"{audit['material']['cross_unit_reused_bytes']} cross-unit"],
        ["sface_runtime", capability["state"], ", ".join(capability["blockers"]) or "ok"],
        ["cast_decision_authorised", "blocked",
         "an audit is a census: only `score` can authorise a decision, and never from here"],
    ]
    payload["metric_rows"] = metric_rows(payload)
    payload["metric_rows"].insert(0, ["independent_face_labels", "all",
                                      audit["label_gate"]["state"],
                                      str(audit["independent_label_rows"]), "-",
                                      str(audit["unit_states"]["total"])])
    payload["metric_rows"].insert(1, ["auto_apply_decision", "all", verdict, "no", "-", "0"])
    code = write_report(out_dir, payload, rejected)
    return code if code else (3 if verdict == "blocked" else 0)


def cmd_score(args: argparse.Namespace) -> int:
    out_dir = resolve_run_dir(args.out, args.run_id)
    observations = read_jsonl(args.observations)
    gallery_raw = read_jsonl(args.gallery)
    label_rows = read_jsonl(args.labels) if args.labels else []
    states_raw = read_jsonl(args.unit_states) if args.unit_states else []
    proposals = read_jsonl(args.proposals) if args.proposals else []
    shared = frozenset()
    if args.shared_accounts and os.path.isfile(args.shared_accounts):
        shared = frozenset(str(r.get("actor")) for r in read_jsonl(args.shared_accounts))
    attested = attested_roles(states_raw)
    proposal_pairs = {(p.get("unit"), p.get("person_ref")) for p in proposals}
    capability = capability_report(args.models)

    labels = split_labels(label_rows, proposal_pairs, shared)
    probes, dedup_stats = dedupe_probes(observations)
    gallery, gallery_stats = dedupe_gallery(gallery_raw)
    gallery, leakage_stats = exclude_leakage(gallery, probes)
    gates = role_gates(probes, labels["accepted"], attested)
    leaked_keys = set(leakage_stats["touched_probes"])

    by_face = {face_key(r): r for r in labels["accepted"]}
    by_bytes = {f"{r['unit']}|{r.get('bytes_ref')}": r for r in labels["accepted"]
                if r.get("bytes_ref")}
    model_versions = sorted({p["model_version"] for p in probes if p["model_version"]})
    for probe in probes:
        probe["leaked"] = f"{probe['unit']}|{probe['face_ref']}" in leaked_keys
        roles = attested.get(probe["unit"])
        if roles and len(roles) == 1:
            probe["role"] = next(iter(roles))
        hit = by_face.get(f"{probe['unit']}|{probe['face_ref']}") \
            or by_bytes.get(f"{probe['unit']}|{probe['bytes_ref']}")
        if hit:
            probe["label_person"] = person_key(hit["person_ref"])[0]
            probe["expect"] = hit["label"]
    pre = run_blockers(labels, probes, gallery, leakage_stats, gates, capability,
                       model_versions, gallery_stats)
    pairs = verification_pairs(probes, gallery)
    selection = select_threshold(pairs["genuine"], pairs["impostor"], args.fpr_budget)
    threshold = selection["threshold"]
    scoring = tuple(pre + ([selection_blocker(selection)] if selection_blocker(selection)
                           else []))
    verification = [verification_metrics(pairs["genuine"], pairs["impostor"], threshold,
                                        role, scoring)
                    for role in ("calibration", "test")]
    ident = identification(probes, gallery, threshold, args.margin,
                           args.max_gallery_per_query, scoring)
    gate = decision_gate(pre, selection, ident)
    cov = coverage(probes, labels, attested)
    unc = uncertainty(labels, ident["film_level"], probes)
    unc["blocked_by"] = gate["blockers"]
    if gate["authorised"]:
        headline = ("metryki 1:1 i 1:N policzone na niezależnych, ślepych etykietach; "
                    "decyzja autoryzowana")
    elif gate["state"] == "no_data":
        headline = ("brak niezależnych etykiet poziom-twarz albo brak wejść; metryki "
                    "trafności zostają no_data, nie zero")
    else:
        headline = "decyzja zablokowana: " + ", ".join(gate["blockers"])
    payload = {
        "task_id": TASK_ID, "command": "score", "run_id": args.run_id,
        "verdict": gate["state"], "decision": gate,
        "headline": headline,
        "invocation": redact_invocation(args),
        "input_digests": {"observations": file_digest(args.observations),
                          "gallery": file_digest(args.gallery),
                          "labels": file_digest(args.labels) if args.labels else "",
                          "unit_states": file_digest(args.unit_states) if args.unit_states
                          else ""},
        "model_versions": model_versions,
        "threshold_selection": selection, "verification": verification,
        "identification": ident, "coverage": cov, "uncertainty": unc,
        "labels": {"accepted_count": len(labels["accepted"]),
                   "rejected_count": len(labels["rejected"]),
                   "conflict_faces": len(labels["conflict_faces"]),
                   "disqualifier_hits": labels["disqualifier_hits"],
                   "independent_units": len({r["unit"] for r in labels["accepted"]})},
        "leakage": {**leakage_stats,
                    "gallery_dedup": gallery_stats,
                    "probe_faces": len(probes), "gallery_refs": len(gallery),
                    "gallery_people": len({g["person"] for g in gallery})},
        "dedup": dedup_stats,
        "gates": {**gates, "leakage": leakage_stats, "dedup": dedup_stats,
                  "gallery": gallery_stats,
                  "label_disqualifiers": labels["disqualifier_hits"],
                  "operating_point": selection["state"],
                  "gallery_people": ident["gallery_people"],
                  "truncated_queries": ident["truncated_queries"],
                  "decisions": ident["film_level"]["decisions"],
                  "single_model_version": len(model_versions) <= 1,
                  "blocked_by": gate["blockers"]},
        "capability": capability,
        "limitations": score_limitations(labels, ident, cov, args.fpr_budget, args.margin,
                                        selection, tuple(gate["blockers"])),
    }
    role_state = "blocked" if gates["violations"] else gates["state"]
    leak_dropped = (leakage_stats["dropped_same_bytes"]
                    + leakage_stats["dropped_same_material"]
                    + leakage_stats["dropped_copied_vector"])
    payload["gate_rows"] = [
        ["unit_role_separation", role_state,
         ", ".join(gates["violations"]) or f"{gates['units']} units attested"],
        ["calibration_test_disjoint", role_state,
         "overlap" if "calibration_test_unit_overlap" in gates["violations"] else "clean"],
        ["model_version_uniform", "blocked" if len(model_versions) != 1 else "measured",
         "+".join(model_versions) or "model_version_unrecorded"],
        ["operating_point", "measured" if selection["state"] == "measured" else "unverified",
         f"threshold {fmt(selection['threshold'])} ({selection['reason'] or 'budget met'})"],
        ["gallery_truncation", "blocked" if ident["truncated_queries"] else "measured",
         f"{ident['truncated_queries']} of {ident['queries']} queries cut"],
        ["gallery_probe_leakage", "blocked" if leak_dropped else "measured",
         f"dropped {leakage_stats['dropped_same_bytes'] + leakage_stats['dropped_same_material']}"
         f" + {leakage_stats['dropped_copied_vector']} copied vectors, "
         f"{len(leakage_stats['touched_probes'])} probes voided"],
        ["duplicate_probes", "measured",
         f"{dedup_stats['duplicate_face_ref'] + dedup_stats['duplicate_bytes'] + dedup_stats['near_duplicate_vector']} collapsed"],
        ["labels_from_evaluated_system", "measured",
         str(labels["disqualifier_hits"].get("from_model_output", 0))],
        ["cast_as_face_evidence", "measured",
         str(labels["disqualifier_hits"].get("from_scene_cast", 0))],
        ["sface_runtime", capability["state"], ", ".join(capability["blockers"]) or "ok"],
        ["auto_apply_decision", gate["state"],
         "authorised" if gate["authorised"] else ", ".join(gate["blockers"])],
    ]
    payload["metric_rows"] = metric_rows(payload)
    code = write_report(out_dir, payload, labels["rejected"])
    return code if code else (3 if gate["state"] == "blocked" else 0)


def card_capacity(cards: list[dict]) -> dict:
    """Blind-trial capacity read straight off the cards, independent of any review.

    The labels-2612 card schema carries `annotator_slots` and `arbiter_slot`; an empty
    list means the trial was never opened, which is a different fact from an opened
    slot that was left unanswered.
    """
    opened = sum(len(c.get("annotator_slots") or []) for c in cards)
    return {"cards": len(cards),
            "candidate_slots_offered": sum(len(c.get("candidates") or []) for c in cards),
            "annotator_slots_opened": opened,
            "cards_with_arbiter": sum(1 for c in cards if c.get("arbiter_slot"))}


def cmd_prepare(args: argparse.Namespace) -> int:
    """Blind review cards + filled review rows -> face-level label rows."""
    out_dir = resolve_run_dir(args.out, args.run_id)
    card_rows = read_jsonl(args.cards)
    cards = {str(c.get("card_ref")): c for c in card_rows}
    keying = {str(k.get("card_ref")): k for k in read_jsonl(args.keying)
              if os.path.isfile(args.keying)}
    reviews = read_jsonl(args.reviews)
    rows: list[dict] = []
    summary = {"reviews": len(reviews), "cards": len(cards),
               "disagreement": 0, "unknown_card": 0, "single_slot": 0,
               "saw_model_output": 0, "not_listed": 0, "slots_total": 0}
    for review in reviews:
        card_ref = str(review.get("card_ref") or "")
        card = cards.get(card_ref)
        if not card:
            summary["unknown_card"] += 1
            continue
        unit = str((keying.get(card_ref) or {}).get("unit") or "")
        offered = review.get("slots") or review.get("annotator_slots") or []
        slots = [s for s in offered if str(s.get("annotator") or "").strip()]
        summary["slots_total"] += len(slots)
        if len(slots) < 2:
            summary["single_slot"] += 1
        candidates = {str(c) for c in (card.get("candidates") or [])}
        by_annotator: dict[str, dict] = {}
        for slot in slots:
            actor = str(slot.get("annotator"))
            if actor in NON_PERSON_ACTORS or actor.startswith("shared"):
                continue
            by_annotator[actor] = slot
        distinct = list(by_annotator.values())
        choices = {str(s.get("identity")) for s in distinct}
        agreed = len(choices) == 1
        choice = sorted(choices)[0] if agreed else "unresolved"
        if choice == "not_listed":
            summary["not_listed"] += 1
        if not agreed:
            summary["disagreement"] += 1
        person = choice if choice in candidates else f"{short(choice)}#name"
        evidence = str(distinct[0].get("face_evidence_ref") or "") if distinct else ""
        saw_model = any(bool(s.get("saw_model_output")) for s in distinct)
        if saw_model:
            summary["saw_model_output"] += 1
        rows.append({"unit": unit, "face_ref": f"{card_ref}|{card.get('bytes_ref')}",
                     "bytes_ref": str(card.get("bytes_ref") or ""),
                     "person_ref": person,
                     "label": (str(distinct[0].get("label")) if agreed and distinct and
                               distinct[0].get("label") in LABEL_VALUES else "unresolved"),
                     "moment": str(distinct[0].get("moment") or "") if distinct else "",
                     "face_evidence_ref": evidence,
                     "annotators": sorted(by_annotator),
                     "reviewed_blind": not saw_model, "provenance": "human_review",
                     "derived_from": [], "level": "face", "origin": "human_review",
                     "identity_key_verified": choice in candidates,
                     "card_ref": card_ref, "agreeing_annotators": len(distinct) if agreed else 1})
    judged = split_labels(rows, set(), frozenset())
    text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    findings = privacy_scan(text)
    if findings:
        sys.stderr.write(f"privacy scan blocked labels: {findings}\n")
        return 2
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    write_artifact(out_dir, "labels.jsonl", text)
    summary.update(card_capacity(card_rows))
    summary.update({"accepted": len(judged["accepted"]), "rejected": len(judged["rejected"]),
                    "conflict_faces": len(judged["conflict_faces"]),
                    "disqualifier_hits": judged["disqualifier_hits"],
                    "out": "labels.jsonl", "state": judged["state"]})
    write_artifact(out_dir, "prepare-summary.json", dump_json(summary))
    write_artifact(out_dir, "prepare-rejections.jsonl", "".join(
        json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
        for r in judged["rejected"]))
    print(dump_json(summary), end="")
    return 0


def cmd_capability(args: argparse.Namespace) -> int:
    out_dir = resolve_run_dir(args.out, args.run_id)
    report = capability_report(args.models)
    report.update({"task_id": TASK_ID, "command": "capability", "run_id": args.run_id,
                   "verdict": report["state"]})
    text = dump_json(report)
    if privacy_scan(text):
        return 2
    write_artifact(out_dir, "capability.json", text)
    print(report["state"])
    return 0 if report["state"] == "runnable" else 3


# ------------------------------------------------------------------- self-test
def _basis(index: int, spread: float) -> list[float]:
    values = [0.0] * 8
    values[index % 8] = 1.0
    values[(index + 1) % 8] = spread
    norm = math.sqrt(sum(v * v for v in values))
    return [round(v / norm, 6) for v in values]


def synthetic_corpus(dirn: str) -> dict:
    os.makedirs(dirn, mode=0o700, exist_ok=True)
    persons = {"p-a": 0, "p-b": 1, "p-c": 2}
    units = (("g-cal1", "calibration", "p-a"), ("g-cal2", "calibration", "p-b"),
             ("g-test1", "test", "p-a"), ("g-test2", "test", "p-c"))
    observations: list[dict] = []
    for unit, role, person in units:
        observations.append({"unit": unit, "face_ref": f"{unit}-f1", "role": role,
                            "bytes_ref": f"{unit}-b1", "material_ref": f"frame:{unit}-1",
                            "embedding": _basis(persons[person], 0.9),
                            "model_version": "sface-stub"})
        observations.append({"unit": unit, "face_ref": f"{unit}-f2", "role": role,
                            "bytes_ref": f"{unit}-b2", "material_ref": f"frame:{unit}-2",
                            "embedding": _basis(7, 0.05), "model_version": "sface-stub"})
    observations += [dict(observations[0]), dict(observations[1])]
    observations.append({**observations[2], "face_ref": "g-cal1-f1-copy",
                         "bytes_ref": "g-cal1-copy-bytes"})
    gallery = [{"person_ref": person, "ref_id": f"{person}-r1", "bytes_ref": f"{person}-rb",
                "material_ref": f"galref:{person}", "provenance": "blind_label_enrollment",
                "embedding": _basis(index, 0.6)} for person, index in sorted(persons.items())]
    gallery.append({"person_ref": "p-a", "ref_id": "leak-1", "bytes_ref": "g-cal1-b1",
                    "material_ref": "frame:g-cal1-1", "provenance": "blind_label_enrollment",
                    "embedding": _basis(0, 0.6)})
    gallery.append(dict(gallery[0]))
    gallery.append({"person_ref": "p-b", "ref_id": "amb-1", "bytes_ref": "shared-bytes",
                    "material_ref": "galref:amb1", "provenance": "blind_label_enrollment",
                    "embedding": _basis(3, 0.6)})
    gallery.append({"person_ref": "p-c", "ref_id": "amb-2", "bytes_ref": "shared-bytes",
                    "material_ref": "galref:amb2", "provenance": "blind_label_enrollment",
                    "embedding": _basis(4, 0.6)})
    unit_states = [{"unit": unit, "role": role, "state": "unknown", "claims": 0,
                    "independent_claims": 1} for unit, role, _ in units]
    labels = [{"unit": row["unit"], "face_ref": row["face_ref"],
               "person_ref": ("nobody" if row["face_ref"].endswith("f2") else
                              [p for p, i in persons.items()
                               if _basis(i, 0.9) == row["embedding"]][0]),
               "label": "absent" if row["face_ref"].endswith("f2") else "present",
               "moment": "00:12:04", "face_evidence_ref": f"job:{row['unit']}:1",
               "annotators": ["annot-1", "annot-2"], "reviewed_blind": True,
               "provenance": "human_review", "derived_from": [], "level": "face",
               "origin": "human_review"} for row in observations[:8]]
    labels += [
        {"unit": "g-cal1", "face_ref": "g-cal1-f1", "person_ref": "p-a#name",
         "label": "present", "moment": "poster", "face_evidence_ref": "x",
         "annotators": ["annot-1", "annot-2"], "reviewed_blind": True,
         "provenance": "human_review", "derived_from": ["cast"], "level": "file",
         "origin": "declared_cast"},
        {"unit": "g-cal2", "face_ref": "g-cal2-f1", "person_ref": "p-b", "label": "present",
         "moment": "00:01", "face_evidence_ref": "y", "annotators": ["annot-1"],
         "reviewed_blind": True, "provenance": "human_review", "derived_from": [],
         "level": "face", "origin": "human_review"},
        {"unit": "g-test1", "face_ref": "g-test1-f1", "person_ref": "p-a", "label": "present",
         "moment": "00:01", "face_evidence_ref": "z", "annotators": ["annot-1", "annot-2"],
         "reviewed_blind": False, "provenance": "model_face_decision", "derived_from": ["score"],
         "level": "face", "origin": "model_face_decision"},
        {"unit": "g-test2", "face_ref": "g-test2-f1", "person_ref": "p-c", "label": "present",
         "moment": "00:01", "face_evidence_ref": "w",
         "annotators": [hashlib.sha256(b"admin").hexdigest()[:12], "annot-2"],
         "reviewed_blind": True, "provenance": "human_review", "derived_from": [],
         "level": "face", "origin": "human_review"},
    ]
    card_bytes = [row["bytes_ref"] for row in observations if row["face_ref"].endswith("-f1")]
    cards = [{"card_ref": f"card-{i}", "bytes_ref": card_bytes[i - 1],
              "candidates": ["p-a", "p-b", "p-c"]} for i in range(1, 5)]
    keying = [{"card_ref": f"card-{i}", "unit": unit, "prior_state": "weak"}
              for i, (unit, _, _) in enumerate(units, start=1)]
    shared_actor = hashlib.sha256(b"admin").hexdigest()[:12]
    def slot(actor: str, identity: str, label: str = "present") -> dict:
        return {"annotator": actor, "identity": identity, "label": label,
                "moment": "00:03:00", "face_evidence_ref": f"job:{identity}:frame",
                "saw_model_output": False}
    reviews = [
        {"card_ref": "card-1", "slots": [slot("a-1", "p-a"), slot("a-2", "p-a")]},
        {"card_ref": "card-2", "slots": [slot("a-1", "p-b"), slot("a-2", "p-c")]},
        {"card_ref": "card-3", "slots": [slot("a-1", "p-c"), slot(shared_actor, "p-c")]},
        {"card_ref": "card-4", "slots": [slot("a-1", "p-a"),
                                        {**slot("a-2", "p-a"), "saw_model_output": True}]},
    ]
    proposals = [{"unit": "g-test2", "person_ref": "p-c"}]
    paths: dict[str, str] = {}
    for name, rows in (("observations.jsonl", observations), ("gallery.jsonl", gallery),
                       ("labels.jsonl", labels), ("unit-states.jsonl", unit_states),
                       ("proposals.jsonl", proposals), ("blind-cards.jsonl", cards),
                       ("keying.jsonl", keying), ("reviews.jsonl", reviews)):
        path = os.path.join(dirn, name)
        with open(path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        os.chmod(path, 0o600)
        paths[name] = path
    return paths


def run_self_test(root: str) -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    work = os.path.join(root, "selftest")
    paths = synthetic_corpus(work)
    observations = read_jsonl(paths["observations.jsonl"])
    gallery_raw = read_jsonl(paths["gallery.jsonl"])
    label_rows = read_jsonl(paths["labels.jsonl"])
    unit_states = read_jsonl(paths["unit-states.jsonl"])
    units_roles = {str(s["unit"]): str(s.get("role")) for s in unit_states}

    judged = split_labels(label_rows, {("g-test2", "p-c")}, frozenset())
    rejected = judged["rejected"]
    check("cast label rejected", any("from_scene_cast" in r["disqualifiers"] for r in rejected))
    check("file-level claim rejected",
          any("not_face_level" in r["disqualifiers"] for r in rejected))
    check("single annotator rejected",
          any("single_annotator" in r["disqualifiers"] for r in rejected))
    check("model-derived rejected",
          any("from_model_output" in r["disqualifiers"] for r in rejected))
    check("non-blind rejected",
          any("not_blind_to_prediction" in r["disqualifiers"] for r in rejected))
    check("shared account not attributable",
          any("actor_not_attributable" in r["disqualifiers"] for r in rejected),
          str([r["disqualifiers"] for r in rejected]))
    check("name key unverified",
          any("identity_key_unverified" in r["disqualifiers"] for r in rejected))
    check("prior proposal flagged",
          any("prior_proposal_overlap" in r["advisory_notes"] for r in rejected))
    check("independent labels accepted", len(judged["accepted"]) == 8,
          str(len(judged["accepted"])))
    check("empty label set is no_data",
          split_labels([], set(), frozenset())["state"] == "no_data")
    check("gallery membership is not a label",
          judge_label_row({**label_rows[0], "support": "gallery"}, set(), frozenset())[0]
          is False)
    check("declared photos are not a label",
          judge_label_row({**label_rows[0], "support": "declared_photos"},
                          set(), frozenset())[0] is False)

    probes, dedup = dedupe_probes(observations)
    check("duplicate face_ref collapsed", dedup["duplicate_face_ref"] == 2, str(dedup))
    check("near duplicate vector collapsed", dedup["near_duplicate_vector"] == 1, str(dedup))
    check("probe count after dedup", len(probes) == 8, str(len(probes)))
    check("embeddings normalised", all(abs(math.sqrt(sum(v * v for v in p["embedding"])) - 1)
                                      < 1e-6 for p in probes))
    check("empty embedding dropped", dedupe_probes(
        [{"unit": "g", "face_ref": "f", "embedding": []}])[1]["empty_embedding"] == 1)
    check("base64 vector parsed", len(parse_embedding(
        {"embedding_b64": base64.b64encode(struct.pack("<8f", *[1.0] * 8)).decode()})) == 8)

    gal, gstats = dedupe_gallery(gallery_raw)
    check("duplicate gallery ref collapsed", gstats["duplicate_ref"] == 1, str(gstats))
    check("bytes on two identities dropped", gstats["conflicting_bytes"] == 1, str(gstats))
    keep, leak = exclude_leakage(gal, probes)
    check("probe-identical ref dropped", leak["dropped_same_bytes"] == 1, str(leak))
    check("gallery intact after leakage", len(keep) == 3, str(len(keep)))
    check("leakage never silent", sum(v for k, v in leak.items() if k.startswith("dropped")) > 0)

    by_face = {r["face_ref"]: r for r in judged["accepted"]}
    for probe in probes:
        hit = by_face[probe["face_ref"]]
        probe["label_person"] = person_key(hit["person_ref"])[0]
        probe["expect"] = hit["label"]
        probe["role"] = units_roles.get(probe["unit"], probe["role"])
    pairs = verification_pairs(probes, keep)
    check("genuine pairs found", len(pairs["genuine"]) > 0)
    check("impostor pairs found", len(pairs["impostor"]) > 0)
    check("absent faces leave verification",
          all(not p["face_ref"].endswith("-f2")
              for p in pairs["genuine"] + pairs["impostor"]))
    check("genuine beats best impostor",
          min(p["cosine"] for p in pairs["genuine"]) >
          max(p["cosine"] for p in pairs["impostor"]),
          f"{min(p['cosine'] for p in pairs['genuine'])} vs "
          f"{max(p['cosine'] for p in pairs['impostor'])}")
    selection = select_threshold(pairs["genuine"], pairs["impostor"], 0.0)
    check("threshold selected on calibration only",
          selection["calibration_genuine"] == len([p for p in pairs["genuine"]
                                                  if p["role"] == "calibration"]))
    check("budget respected", selection["calibration_fpr"] <= 0.0, str(selection))
    check("no calibration -> unverified",
          select_threshold([], pairs["impostor"], 0.0)["state"] == "unverified")
    verif_test = verification_metrics(pairs["genuine"], pairs["impostor"],
                                      selection["threshold"], "test")
    check("test verification measured", verif_test["state"] == "measured", str(verif_test))
    check("separable stub has tpr 1", verif_test["tpr"]["value"] == 1.0, str(verif_test["tpr"]))
    check("separable stub has far 0",
          verif_test["far_at_threshold"]["value"] == 0.0, str(verif_test["far_at_threshold"]))
    check("threshold None stays unverified",
          verification_metrics(pairs["genuine"], pairs["impostor"], None, "test")["state"]
          == "unverified")
    check("empty role stays no_data",
          verification_metrics([], pairs["impostor"], selection["threshold"],
                               "pilot")["state"] == "no_data")

    ident = identification(probes, keep, selection["threshold"], 0.05, 10_000)
    block = ident["by_role"]["test"]
    check("rank1 correct on stub", block["rank1"]["value"] == 1.0, str(block["rank1"]))
    check("precision at 1 measured", block["precision_at_1"]["state"] == "measured")
    check("absent faces never accepted", block["false_accept_absent"]["value"] == 0.0,
          str(block["false_accept_absent"]))
    check("film level bound present", ident["film_level"]["upper_95_one_sided"] is not None)
    check("goal not claimed on tiny sample",
          ident["film_level"]["goal_met"] is False, str(ident["film_level"]))
    no_point = identification(probes, keep, None, 0.05, 10_000)["film_level"]
    check("no threshold -> no decisions and no rate claim",
          no_point["decisions"] == 0 and no_point["state"] == "incomparable"
          and no_point["goal_met"] is False and no_point["goal_state"] == "incomparable",
          str(no_point))
    check("empty identification is no_data",
          identification([], keep, selection["threshold"], 0.05,
                         10_000)["film_level"]["state"] == "no_data")
    check("gallery cap is visible", identification(
        probes, keep, selection["threshold"], 0.0, 1)["truncated_queries"] > 0)

    # --- decision gates: unreachable budget, cut gallery, roles, versions, runtime, leaks
    tight_g = [{"role": "calibration", "cosine": 0.90}]
    tight_i = [{"role": "calibration", "cosine": 0.80}]
    refused = select_threshold(tight_g, tight_i, 0.0)
    check("unreachable far budget refuses the point",
          refused["state"] == "unverified" and refused["reason"] == "fpr_budget_unreachable"
          and refused["threshold"] is None, str(refused))
    check("refusal never decides", refused["decides"] is False
          and refused["fallback"] == "none", str(refused))
    check("refusal keeps no substitute threshold",
          dump_json(refused).count('"threshold": null') == 1, dump_json(refused))
    check("no youden substitute is named or used", "youden" not in dump_json(refused).lower())
    roomy = select_threshold(tight_g, tight_i + [{"role": "calibration", "cosine": 0.10}], 0.5)
    check("reachable budget still selects", roomy["state"] == "measured"
          and roomy["decides"] is True and roomy["threshold"] is not None, str(roomy))
    check("measured selection carries no blocker", selection_blocker(roomy) == "")
    check("refused selection blocks the run",
          selection_blocker(refused) == "fpr_budget_unreachable")
    check("blocked verification is not measured",
          verification_metrics(pairs["genuine"], pairs["impostor"], selection["threshold"],
                               "test", ("sface_runtime_not_runnable:x",))["state"] == "blocked")

    cut = identification(probes, keep, selection["threshold"], 0.0, 1)
    check("cut gallery voids every decision", cut["film_level"]["decisions"] == 0
          and cut["film_level"]["goal_met"] is False, str(cut["film_level"]))
    check("cut gallery leaves no rank claim",
          all(b["rank1"]["denominator"] == 0 for b in cut["by_role"].values()
              if b["queries"]), str({k: v["rank1"] for k, v in cut["by_role"].items()}))
    check("cut gallery blocks the run", any(b.startswith("gallery_truncated")
                                           for b in decision_gate([], roomy, cut)["blockers"]))
    open_scan = identification(probes, keep, selection["threshold"], 0.05, 10_000)
    check("full scan still authorises", decision_gate([], selection, open_scan)["authorised"]
          is True, str(decision_gate([], selection, open_scan)))
    check("full scan still ranks", open_scan["by_role"]["test"]["rank1"]["denominator"] > 0)
    one_person = [r for r in keep if r["person"] == keep[0]["person"]]
    single = identification([dict(probes[0])], one_person, selection["threshold"], 0.0, 10_000)
    check("one-person gallery is incomparable, not perfect",
          single["gallery_comparable"] is False and single["incomparable_queries"] > 0
          and single["film_level"]["decisions"] == 0, str(single["film_level"]))
    check("incomparable gallery blocks the run",
          any(b.startswith("gallery_incomparable")
              for b in decision_gate([], selection, single)["blockers"]))
    leaked_run = identification([dict(p, leaked=True) for p in probes], keep,
                                selection["threshold"], 0.05, 10_000)
    check("a probe that leaked loses its own ranking claim",
          leaked_run["leaked_queries"] == leaked_run["queries"]
          and leaked_run["film_level"]["decisions"] == 0, str(leaked_run["leaked_queries"]))
    check("leakage names the probe it came from", leak["touched_probes"] == ["g-cal1|g-cal1-f1"],
          str(leak["touched_probes"]))
    check("goal needs decisions on every unit",
          goal_assessment((), {f"u{i}" for i in range(3000)}, set(), 0.0003)[0] is False)
    check("blockers void the goal", goal_assessment(("x",), {"u1"}, {"u1"}, 0.0001)
          == (False, "blocked"))
    check("clean bound still can be met", goal_assessment((), {"u1"}, {"u1"}, 0.0001, 0.9)
          == (True, "met"))
    check("goal state travels with the gate",
          decision_gate(["unit_role_violation:role_claim_mismatch"], selection,
                        open_scan)["goal_met"] is False)
    check("role census demands an attested role",
          role_gates(probes, judged["accepted"], {})["violations"] == ["roles_not_attested"],
          str(role_gates(probes, judged["accepted"], {})["violations"]))
    check("attested roles leave the census clean",
          not role_gates(probes, judged["accepted"],
                         attested_roles(unit_states))["violations"],
          str(role_gates(probes, judged["accepted"], attested_roles(unit_states))))
    check("an unattested label unit is counted, not called multi-role",
          role_gates([], [{"unit": "solo", "person_ref": "p-a"}],
                     {})["multi_role_units"] == 0)
    check("two roles in the state file conflict",
          "unit_roles_conflict_in_states" in role_gates(
              [], judged["accepted"], attested_roles(
                  [{"unit": "g-cal1", "role": "calibration"},
                   {"unit": "g-cal1", "role": "test"}]))["violations"])
    check("states file is read as a role census", attested_roles(
        [{"unit": "g-1", "role": "test"}, {"unit": "g-1", "role": "test"}]) == {"g-1": {"test"}})

    cov = coverage(probes, judged, units_roles)
    check("coverage counts labels", cov["faces_with_independent_label"] == 8, str(cov))
    check("unit coverage measured", cov["unit_coverage"]["denominator"] == 4, str(cov))
    unc = uncertainty(judged, ident["film_level"], probes)
    check("sample advice above 2000 units", unc["clean_units_needed_for_1_per_1000"] > 2000,
          str(unc["clean_units_needed_for_1_per_1000"]))
    check("rule of three at zero errors", abs(one_sided_upper(0, 300)[0] - 0.01) < 5e-4,
          str(one_sided_upper(0, 300)))
    check("exact bound grows with errors", one_sided_upper(1, 40) > one_sided_upper(0, 40))
    check("exact interval brackets the point",
          clopper_pearson(2, 20)[0] < 0.1 < clopper_pearson(2, 20)[1],
          str(clopper_pearson(2, 20)))
    check("interval endpoints behave",
          clopper_pearson(0, 20) == (0.0, 1.0) or clopper_pearson(0, 20)[0] == 0.0,
          str(clopper_pearson(0, 20)))
    check("wilson never negative", wilson_interval(0, 5)[0] == 0.0)
    check("rate on empty denominator is no_data", rate(0, 0)["state"] == "no_data")

    gates = role_gates(probes, judged["accepted"], units_roles)
    check("stub roles are clean", gates["violation_count"] == 0, str(gates))
    check("role overlap detected", role_gates(
        [dict(probes[0], role="test")], judged["accepted"],
        {"g-cal1": "calibration"})["violation_count"] > 0)

    cap = capability_report("")
    check("capability lists blockers", "no_models_manifest" in cap["blockers"], str(cap))
    check("capability state machine", cap["state"] in ("runnable", "not_runnable"))
    check("capability does not touch weights", cap["models"] == [])
    check("absent weights reported no_data",
          describe_model({"name": "sface", "path": os.devnull, "sha256": "0" * 64})["state"]
          in ("no_data", "digest_mismatch"))

    pin_dir = os.path.join(work, "pins")
    os.makedirs(os.path.join(pin_dir, "models"), exist_ok=True)
    blob = b"pinned-sface-weight"
    with open(os.path.join(pin_dir, "models", "sface.onnx"), "wb") as handle:
        handle.write(blob)
    with open(os.path.join(pin_dir, "models.json"), "w", encoding="utf-8") as handle:
        json.dump([{"name": "sface", "weights": "models/sface.onnx",
                    "sha256": hashlib.sha256(blob).hexdigest()},
                   {"name": "yunet", "weights": "models/missing.onnx", "sha256": "0" * 64}],
                  handle)
    pinned = capability_report(os.path.join(pin_dir, "models.json"))
    check("pinned weight matches its digest",
          pinned["models"][0]["state"] == "present", str(pinned["models"][0]))
    check("missing weight is no_data, not zero",
          pinned["models"][1]["state"] == "no_data", str(pinned["models"][1]))
    check("blockers carry no duplicate reason",
          pinned["blockers"].count("weights_absent_or_unpinned") == 1, str(pinned["blockers"]))
    check("capability names a source of truth, never a substitute",
          "never from a substitute checkpoint" in pinned["note"])

    with open(os.path.join(pin_dir, "models", "yunet.onnx"), "wb") as handle:
        handle.write(b"pinned-yunet-weight")
    full_manifest = os.path.join(pin_dir, "models-full.json")
    with open(full_manifest, "w", encoding="utf-8") as handle:
        json.dump([{"name": "sface", "weights": "models/sface.onnx",
                    "sha256": hashlib.sha256(blob).hexdigest()},
                   {"name": "yunet", "weights": "models/yunet.onnx",
                    "sha256": hashlib.sha256(b"pinned-yunet-weight").hexdigest()}], handle)
    able = capability_report(full_manifest, modules={"cv2": True, "numpy": True, "PIL": True})
    check("every weight pinned and modules present is runnable",
          able["state"] == "runnable" and able["blockers"] == [], str(able))
    check("a missing optional module does not block the runtime",
          capability_report(full_manifest, modules={"cv2": True, "numpy": True,
                                                   "PIL": False})["state"] == "runnable")
    check("a missing required module blocks the runtime",
          capability_report(full_manifest, modules={"cv2": False, "numpy": True,
                                                   "PIL": True})["state"] == "not_runnable")
    gstats = {"conflicting_bytes": 0, "duplicate_ref": 0, "kept": len(keep),
              "input_rows": len(gallery_raw), "missing_person_or_embedding": 0}
    clean_pre = run_blockers(judged, probes, keep, dict(leak, **dict.fromkeys(
        ("dropped_same_bytes", "dropped_same_material", "dropped_copied_vector"), 0)), role_gates(probes, judged["accepted"],
        units_roles), able, ["sface-stub"], gstats)
    check("clean run has no pre blockers", clean_pre == [], str(clean_pre))
    check("two model versions block", any(b.startswith("multiple_model_versions")
        for b in run_blockers(judged, probes, keep, leak, gates, able,
                              ["sface-a", "sface-b"], gstats)))
    check("unrecorded model version blocks", "model_version_unrecorded" in run_blockers(
        judged, probes, keep, leak, gates, able, [], gstats))
    check("runtime not runnable blocks", any(b.startswith("sface_runtime_not_runnable")
        for b in run_blockers(judged, probes, keep, leak, gates, cap, ["sface-stub"], gstats)))
    check("leaked gallery ref blocks", any(b.startswith("gallery_probe_leakage")
        for b in run_blockers(judged, probes, keep, leak, gates, able, ["sface-stub"], gstats)))
    check("one image on two identities blocks", any(b.startswith("cross_person_bytes")
        for b in run_blockers(judged, probes, keep, leak, gates, able, ["sface-stub"],
                             dict(gstats, conflicting_bytes=2))))
    check("role violation blocks", any(b.startswith("unit_role_violation")
        for b in run_blockers(judged, probes, keep, leak, role_gates(
            probes, judged["accepted"], {}), able, ["sface-stub"], gstats)))
    empty_pre = run_blockers(split_labels([], set(), frozenset()), probes, keep, leak,
                             gates, able, ["sface-stub"], gstats)
    check("missing labels are a no_data blocker",
          "no_independent_face_labels" in empty_pre
          and decision_gate(empty_pre, selection, open_scan)["state"] == "no_data", str(empty_pre))
    check("no probes or no gallery are no_data too",
          decision_gate(["no_probe_embeddings"], selection, open_scan)["state"] == "no_data"
          and decision_gate(["empty_gallery_after_dedup"], selection, open_scan)["state"]
          == "no_data")
    blocked_ident = identification(probes, keep, selection["threshold"], 0.05, 10_000,
                                   ("sface_runtime_not_runnable:x",))
    blocked_rows = metric_rows({"verification": [], "identification": blocked_ident})
    check("blocked run reports no measured metric",
          blocked_rows and all(r[2] != "measured" for r in blocked_rows), str(blocked_rows[:4]))
    check("blocked run carries the goal row",
          any(r[0] == "film_level.goal" and r[3] == "no" for r in blocked_rows))
    silent_rows = metric_rows({"verification": [verif_test], "identification": open_scan,
                              "verdict": "blocked"})
    check("a blocked verdict downgrades every measured row",
          silent_rows and all(r[2] != "measured" for r in silent_rows)
          and any(r[2] == "blocked" for r in silent_rows), str(silent_rows[:3]))
    check("limitations name the refused threshold", any(
        "substitute threshold" in n for n in score_limitations(
            judged, cut, coverage(probes, judged, units_roles), 0.0, 0.05, refused)))
    check("limitations name the blockers", any("decision blocked by" in n for n in
        score_limitations(judged, open_scan, coverage(probes, judged, units_roles),
                          0.0, 0.05, selection, ("gallery_truncated:8",))))
    cut_cli = subprocess.run([sys.executable, "-B", os.path.abspath(__file__), "score",
                              "--run-id", "selftest-cut", "--out", work,
                              "--observations", paths["observations.jsonl"],
                              "--gallery", paths["gallery.jsonl"],
                              "--labels", paths["labels.jsonl"],
                              "--unit-states", paths["unit-states.jsonl"],
                              "--max-gallery-per-query", "1"],
                             capture_output=True, text=True)
    check("cli cut gallery exits 3", cut_cli.returncode == 3,
          f"{cut_cli.returncode} {cut_cli.stderr[-200:]}")
    cut_report = json.loads(read_text(os.path.join(work, "selftest-cut", "report.json")))
    check("cli cut gallery blocks the verdict",
          cut_report["verdict"] == "blocked"
          and cut_report["decision"]["goal_met"] is False
          and not cut_report["decision"]["authorised"], str(cut_report["decision"]))
    check("cli cut gallery leaves no measured identification metric",
          all(r[2] != "measured" for r in cut_report["metric_rows"]
              if r[0].startswith("identification")))
    clean_cli = subprocess.run([sys.executable, "-B", os.path.abspath(__file__), "score",
                                "--run-id", "selftest-clean", "--out", work,
                                "--observations", paths["observations.jsonl"],
                                "--gallery", paths["gallery.jsonl"],
                                "--labels", paths["labels.jsonl"],
                                "--unit-states", paths["unit-states.jsonl"]],
                               capture_output=True, text=True)
    clean_report = json.loads(read_text(os.path.join(work, "selftest-clean", "report.json")))
    check("cli runtime gap alone blocks the decision",
          clean_cli.returncode == 3 and any(b.startswith("sface_runtime_not_runnable")
          for b in clean_report["decision"]["blockers"]), str(clean_report["decision"]))
    check("gates artifact carries the decision",
          "decision" in json.loads(read_text(os.path.join(work, "selftest-cut",
                                                          "gates.json"))))

    stub_dir = os.path.join(work, "census-stub")
    os.makedirs(stub_dir, mode=0o700, exist_ok=True)
    for name in RUNTIME_MODULES:
        with open(os.path.join(stub_dir, name + ".py"), "w", encoding="utf-8") as handle:
            handle.write("# availability marker only, never imported\n")
    blob = b"synthetic-pinned-weight"
    with open(os.path.join(stub_dir, "sface.bin"), "wb") as handle:
        handle.write(blob)
    stub_manifest = os.path.join(stub_dir, "models.json")
    with open(stub_manifest, "w", encoding="utf-8") as handle:
        handle.write(json.dumps([{"name": "sface", "weights": "sface.bin",
                                 "sha256": hashlib.sha256(blob).hexdigest()}]))
    clean_gallery_path = os.path.join(work, "gallery-clean.jsonl")
    seen: set[str] = set()
    with open(clean_gallery_path, "w", encoding="utf-8") as handle:
        for row in gallery_raw:
            if row["bytes_ref"] in ("g-cal1-b1", "shared-bytes"):
                continue
            fingerprint = json.dumps(row, sort_keys=True)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            handle.write(fingerprint + "\n")
    authorised_cli = subprocess.run(
        [sys.executable, "-B", os.path.abspath(__file__), "score",
         "--run-id", "selftest-authorised", "--out", work,
         "--observations", paths["observations.jsonl"], "--gallery", clean_gallery_path,
         "--labels", paths["labels.jsonl"], "--unit-states", paths["unit-states.jsonl"],
         "--models", stub_manifest],
        capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": stub_dir})
    authorised_report = json.loads(read_text(os.path.join(work, "selftest-authorised",
                                                          "report.json")))
    check("cli positive path authorises once every gate is satisfied",
          authorised_cli.returncode == 0
          and authorised_report["verdict"] == "measured"
          and authorised_report["decision"]["authorised"] is True
          and authorised_report["decision"]["blockers"] == []
          and authorised_report["identification"]["film_level"]["decisions"] > 0,
          f"{authorised_cli.returncode} {authorised_report['decision']}")
    check("cli positive path still refuses a vacuous goal",
          authorised_report["identification"]["film_level"]["goal_met"] is False
          and authorised_report["identification"]["film_level"]["goal_state"] == "not_met",
          str(authorised_report["identification"]["film_level"]))

    jail = subprocess.run([sys.executable, os.path.abspath(__file__), "audit",
                           "--run-id", "..", "--out", root, "--ledger", "/dev/null",
                           "--unit-states", "/dev/null", "--blind-dir", "/dev/null",
                           "--inputs-dir", "/dev/null"],
                          capture_output=True, text=True)
    check("run-id jail rejects traversal", jail.returncode == 4, str(jail.returncode))
    missing = subprocess.run([sys.executable, os.path.abspath(__file__), "score",
                             "--run-id", "selftest-missing", "--out", root,
                             "--observations", os.devnull, "--gallery", os.devnull],
                             capture_output=True, text=True)
    check("unreadable input exits 2", missing.returncode == 2, str(missing.returncode))

    payload = {"task_id": TASK_ID, "command": "self-test", "verdict": "measured",
               "headline": "synthetic", "run_id": "selftest", "invocation": "self-test",
               "input_digests": {"observations": file_digest(paths["observations.jsonl"])},
               "labels": {"accepted_count": len(judged["accepted"]),
                          "rejected_count": len(judged["rejected"]),
                          "conflict_faces": len(judged["conflict_faces"]),
                          "disqualifier_hits": judged["disqualifier_hits"]},
               "verification": [verif_test], "identification": ident, "coverage": cov,
               "uncertainty": unc, "leakage": leak, "dedup": dedup, "gates": gates,
               "decision": decision_gate([], selection, ident),
               "capability": cap, "limitations": score_limitations(
                   judged, ident, cov, 0.0, 0.05, selection)}
    payload["metric_rows"] = metric_rows(payload)
    rendered = render_markdown(payload)
    check("metrics rendered", "verification.tpr" in rendered)
    check("markdown surfaces the decision gate", "decyzja:" in rendered, rendered[:160])
    blocked_md = render_markdown(dict(payload, verdict="blocked", identification=cut,
                                      metric_rows=metric_rows(
                                          {"verification": [], "identification": cut}),
                                      decision=decision_gate(["gallery_truncated:8"],
                                                             roomy, cut)))
    check("markdown names the blocker", "gallery_truncated" in blocked_md, blocked_md[:160])
    check("report privacy clean", privacy_scan(rendered) == [], str(privacy_scan(rendered)))
    check("json privacy clean", privacy_scan(dump_json(payload)) == [],
          str(privacy_scan(dump_json(payload))))
    written = write_artifact(os.path.join(work, "out"), "sample.md", rendered)
    mode = os.stat(written).st_mode & 0o777
    check("artifacts are 0600", mode == 0o600, oct(mode))
    check("no manual exception handling",
          not re.search(r"^\s*(try:|" + "exc" + "ept)", SOURCE_TEXT, re.M))
    check("stdlib only imports", not re.search(
        r"^\s*(import|from)\s+(cv2|numpy|PIL|requests|psycopg|socket)", SOURCE_TEXT, re.M))
    check("privacy patterns active", privacy_scan("/home/x/y mail@a.pl " + "0" * 40)
          == ["absolute_path", "full_digest", "email"])

    conflicts = split_labels(label_rows + [{**label_rows[0], "person_ref": "p-b"}],
                            set(), frozenset())
    check("disagreement on one face is a conflict", len(conflicts["conflict_faces"]) == 1,
          str(conflicts["conflict_faces"]))

    prepared = subprocess.run([sys.executable, os.path.abspath(__file__), "prepare",
                               "--run-id", "selftest-prepare", "--out", work,
                               "--cards", paths["blind-cards.jsonl"],
                               "--keying", paths["keying.jsonl"],
                               "--reviews", paths["reviews.jsonl"]],
                              capture_output=True, text=True)
    summary = json.loads(prepared.stdout) if prepared.stdout.strip() else {}
    check("prepare ran", prepared.returncode == 0, prepared.stderr[-200:])
    check("prepare agrees card-1", summary.get("accepted", 0) >= 1, str(summary))
    check("prepare flags disagreement", summary.get("disagreement") == 1, str(summary))
    check("prepare counts every slot", summary.get("slots_total") == 8, str(summary))
    check("shared account is not an annotator", summary.get("accepted") == 1, str(summary))
    prepared_labels = read_jsonl(os.path.join(work, "selftest-prepare", "labels.jsonl"))
    check("prepared rows are gated downstream",
          len(split_labels(prepared_labels, set(), frozenset())["accepted"]) == 1,
          str(prepared_labels))
    check("card capacity separates offered from opened",
          card_capacity([{"candidates": ["p1", "p2"], "annotator_slots": [],
                         "arbiter_slot": None}])["annotator_slots_opened"] == 0
          and card_capacity([{"candidates": ["p1"], "annotator_slots": ["s1"]}]) ==
          {"cards": 1, "candidate_slots_offered": 1, "annotator_slots_opened": 1,
           "cards_with_arbiter": 0}, "capacity counters")
    check("non-blind review stays non-blind",
          any(r["reviewed_blind"] is False for r in prepared_labels))

    failed = [name for name, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        line = f"{'ok  ' if ok else 'FAIL'} {name}"
        if detail and not ok:
            line += f" — {detail}"
        print(line)
    print(f"Ran {len(checks)}, {'OK' if not failed else 'FAILED: ' + ', '.join(failed)}")
    return 0 if not failed else 1


# ------------------------------------------------------------------------ main
def build_parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    top.add_argument("--self-test", action="store_true", dest="self_test",
                     help="synthetic checks, reads nothing outside --out")
    top.add_argument("--out", default=RUN_ROOT)
    sub = top.add_subparsers(dest="command")

    audit_cmd = sub.add_parser("audit")
    for flag, kw in (("ledger", True), ("unit_states", True), ("blind_dir", True),
                     ("inputs_dir", True), ("observations", False), ("models", False)):
        audit_cmd.add_argument(f"--{flag.replace('_', '-')}", dest=flag,
                               required=kw, default="")
    audit_cmd.add_argument("--run-id", dest="run_id", required=True)
    audit_cmd.add_argument("--out", default=RUN_ROOT)

    score_cmd = sub.add_parser("score")
    for flag, kw in (("observations", True), ("gallery", True), ("labels", False),
                     ("unit_states", False), ("proposals", False),
                     ("shared_accounts", False), ("models", False)):
        score_cmd.add_argument(f"--{flag.replace('_', '-')}", dest=flag,
                               required=kw, default="")
    score_cmd.add_argument("--fpr-budget", dest="fpr_budget", type=float, default=0.0)
    score_cmd.add_argument("--margin", type=float, default=0.05)
    score_cmd.add_argument("--max-gallery-per-query", dest="max_gallery_per_query",
                           type=int, default=20000)
    score_cmd.add_argument("--run-id", dest="run_id", required=True)
    score_cmd.add_argument("--out", default=RUN_ROOT)

    prepare_cmd = sub.add_parser("prepare")
    for flag in ("cards", "keying", "reviews"):
        prepare_cmd.add_argument(f"--{flag}", required=True)
    prepare_cmd.add_argument("--run-id", dest="run_id", required=True)
    prepare_cmd.add_argument("--out", default=RUN_ROOT)

    cap_cmd = sub.add_parser("capability")
    cap_cmd.add_argument("--models", required=True)
    cap_cmd.add_argument("--run-id", dest="run_id", required=True)
    cap_cmd.add_argument("--out", default=RUN_ROOT)
    return top


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test(os.path.abspath(args.__dict__.get("out") or RUN_ROOT))
    if args.command == "audit":
        return cmd_audit(args)
    if args.command == "score":
        return cmd_score(args)
    if args.command == "prepare":
        return cmd_prepare(args)
    if args.command == "capability":
        return cmd_capability(args)
    raise SystemExit("unknown command; use audit, prepare, score, capability or --self-test")


SOURCE_TEXT = open(os.path.abspath(__file__), encoding="utf-8").read()

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
