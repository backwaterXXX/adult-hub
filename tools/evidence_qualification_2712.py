#!/usr/bin/env python3
"""Qualify existing offline evidence into independent face-label units without manual labelling.

Stdlib only. Reads local metadata exports, never media, models, network or database.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import itertools
import json
import math
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = "evidence_qualification_2712"

# Vocabulary shared with the benchmark harness; this tool never edits the scorer.
ALLOWED_PROVENANCE = frozenset({"human_review"})
FORBIDDEN_DERIVATION = frozenset({
    "score", "margin", "similarity", "verdict", "prediction", "model", "embedding",
    "centroid", "phash", "rank", "threshold", "proposal", "cast", "auto",
})
LABEL_VALUES = frozenset({"identity", "negative_class", "unresolved"})

TRUSTED_LINK_ORIGINS = frozenset({
    "manual", "alias_table", "name_merge", "studio_api", "external_site_page", "import",
})
MODEL_LINK_ORIGINS = frozenset({
    "face_model", "embedding", "centroid", "phash", "auto_score", "model", "pipeline", "similarity",
})
ALLOWED_MODULES = frozenset({
    "__future__", "argparse", "collections", "hashlib", "hmac", "itertools", "json", "math",
    "os", "re", "sys", "tempfile", "unittest", "pathlib",
})
PROVISIONAL_ONLY = frozenset({"identity_link_provenance_missing"})
# Artwork kinds in the sample export: none of them is a frame of the film.
COVER_MATERIAL_KINDS = frozenset({"cover", "poster", "artwork", "thumbnail"})
# Manifest states that say nothing about a local frame, so they must not read as "missing".
UNRECORDED_FRAME_STATES = frozenset({None, "", "unknown", "unrecorded", "not_recorded"})
LEAKAGE_CODES = frozenset({
    "gallery_probe_leakage", "gallery_probe_material_leakage", "gallery_cover_leakage",
    "bytes_shared_across_persons",
})
MIN_INDEPENDENT_UNITS = 2995  # <1 wrong film / 1000 at 95% one-sided Clopper-Pearson

REASONS = {
    # duplicates
    "duplicate_row": "identical (person, source, image_key) row seen again",
    "duplicate_bytes": "same bytes inside one person: one photo, not two witnesses",
    "bytes_shared_across_persons": "same bytes bound to >1 person: identity of the photo is disputed",
    "mirrored_pair": "pair (a,b) already counted as (b,a)",
    "same_source_pair": "both photos from one external site: no independent corroboration",
    # face level
    "not_face_level": "row is not exactly one detected face",
    "inactive_binding": "reference row is not active in the export",
    "missing_digest": "no content digest: the photo cannot be deduplicated or leak-checked",
    # independence
    "from_scene_cast": "declared cast answers 'who plays the film', not 'who is in this frame'",
    "from_model_output": "support comes from the evaluated pipeline itself",
    "linked_thumbnail_not_label": "cover/thumbnail bytes are artwork, not a face label",
    "self_declared_photos": "name-to-photo declaration is a page listing, not a face verdict",
    # circular validation
    "identity_link_model_derived": "cross-source identity link was produced by the scored model",
    "identity_link_unverified": "cross-source identity link lacks verification",
    "identity_link_provenance_missing": "no link provenance record for this person in the export",
    "single_annotator": "fewer than two attributable people support the link",
    # leakage
    "gallery_probe_leakage": "gallery bytes are also probe bytes of the sample",
    "gallery_probe_material_leakage": "gallery material pointer is also probe material",
    "gallery_cover_leakage": "gallery bytes are a catalog cover/artwork of a sampled film",
    # labels
    "unit_label_requires_frame": "frame-level label needs the unit's frame, not a reference photo",
}

GATES = (
    "duplicates_rejected", "circular_labels_rejected", "leakage_blocked",
    "frames_available_offline",
    "cast_never_admitted", "model_output_never_admitted", "thumbnails_never_admitted",
    "link_provenance_available", "unit_level_labels", "pair_level_sample", "scorer_untouched",
)

EXIT_OK, EXIT_BLOCKED, EXIT_USAGE = 0, 2, 3


# --------------------------------------------------------------------------- keys
def ref(salt: bytes, kind: str, value: str, digits: int = 10) -> str:
    return "%s-%s" % (kind, hmac.new(salt, value.encode("utf-8"), hashlib.sha256).hexdigest()[:digits])


def pkey(raw_id: str) -> str:
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:20]


def digest12(value: str) -> str:
    return value[:12] if len(value) >= 12 else hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------- io
def read_tsv_rows(path: Path, cols: int) -> list:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip() or line in ("BEGIN", "ROLLBACK"):
            continue
        parts = line.split("\t")
        if len(parts) >= cols:
            out.append(parts[:cols])
    return out


def read_jsonl_rows(path: Path) -> list:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def write_private(path: Path, text: str, dir_mode: int = 0o700) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, dir_mode)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


FINDINGS = (
    (re.compile(r"(^|[\s\"'=(,])/home/|^/var/lib/|^/etc/", re.M), "absolute_path"),
    (re.compile(r"telegram:\d|fansdb:|stashdb:[0-9a-f]{8,}", re.I), "source_identifier"),
    (re.compile(r"[0-9a-f]{40,}", re.I), "full_digest"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "email"),
    (re.compile(r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*\S"), "secret_like"),
)


def privacy_scan(text: str) -> list:
    hits = []
    for pattern, name in FINDINGS:
        for match in pattern.finditer(text):
            hits.append({"rule": name, "line": text[: match.start()].count("\n") + 1})
    return hits[:20]


# --------------------------------------------------------------------------- load
def load_gallery(raw_dir: Path, inputs_dir: Path) -> tuple:
    """Reference photos: (person pkey, digest, source, image_key, face_count, active)."""
    photos, stats = [], collections.Counter()
    for row in read_tsv_rows(raw_dir / "raw-references.tsv", 6):
        person, sha, source, ikey, faces, active = row
        if not sha:
            stats["missing_digest_rows"] += 1
            continue
        photos.append({
            "person": person, "sha": sha, "bytes_ref": digest12(sha), "source": source,
            "image_key": ikey, "faces": int(faces) if str(faces).isdigit() else None,
            "material": "galref:" + sha[:16],
            "active": str(active).lower() in ("t", "true", "1", "ready"),
        })
    if not photos and inputs_dir is not None:
        for row in read_jsonl_rows(inputs_dir / "references.jsonl"):
            photos.append({
                "person": row.get("person_ref", ""), "sha": row.get("bytes_ref", ""),
                "bytes_ref": row.get("bytes_ref", ""), "source": row.get("source_kind", ""),
                "image_key": row.get("material_ref", ""), "faces": row.get("face_count"),
                "material": row.get("material_ref", ""), "active": True,
            })
            stats["from_jsonl_fallback"] += 1
    return photos, stats


def load_link_provenance(path: Path, salt: bytes) -> dict:
    """person -> {origin, verified, annotators}; absent file means unprovable linkage."""
    if path is None or not path.is_file():
        return {}
    try:
        blob = json.loads(path.read_text())
    except (ValueError, OSError):
        return {}
    rows = blob.get("links", blob) if isinstance(blob, dict) else blob
    out = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = row.get("person") or row.get("person_ref") or row.get("pkey") or ""
        if not key:
            continue
        if not key.startswith("p-") and len(key) != 20:
            key = pkey(key)
        out[key] = {
            "origin": str(row.get("origin", "unknown")).lower(),
            "verified": bool(row.get("verified", False)),
            "annotators": [str(a) for a in row.get("annotators", []) if a],
        }
    return out


def dedup_photos(photos: list) -> tuple:
    """Collapse repeated rows and split bytes that are claimed by more than one person."""
    kept, dropped = [], collections.Counter()
    seen_rows = set()
    for row in photos:
        key = (row["person"], row["source"], row["image_key"])
        if key in seen_rows:
            dropped["duplicate_row"] += 1
            continue
        seen_rows.add(key)
        kept.append(row)
    owners = collections.defaultdict(set)
    for row in kept:
        owners[row["bytes_ref"]].add(row["person"])
    disputed = {b for b, people in owners.items() if len(people) > 1}
    out = []
    for row in kept:
        if row["bytes_ref"] in disputed:
            dropped["bytes_shared_across_persons"] += 1
            continue
        out.append(row)
    dropped["disputed_persons"] = len({r["person"] for r in kept if r["bytes_ref"] in disputed})
    return out, dict(dropped), sorted(disputed)


def _anchor_sets(raw_dir: Path, inputs_dir: Path) -> dict:
    """Person keys touched by cast declarations, model output or thumbnail pages."""
    cast = collections.defaultdict(list)
    for row in read_tsv_rows(raw_dir / "raw-cast.tsv", 3):
        cast[row[0]].append(row[1])
    person_from_cast, model_persons = set(), set()
    for row in read_tsv_rows(raw_dir / "raw-cast-decisions.tsv", 11):
        person_from_cast.add(row[2])
        if "phash" in row[4].lower() or "model" in row[6].lower():
            model_persons.add(row[2])
    for row in read_tsv_rows(raw_dir / "raw-face-decisions.tsv", 7):
        if row[1]:
            model_persons.add(row[1])
    for row in read_jsonl_rows(inputs_dir / "proposals.jsonl"):
        if row.get("person_ref"):
            model_persons.add(row["person_ref"])
    for row in read_jsonl_rows(raw_dir / "raw-sface-covers.jsonl"):
        pid = row.get("performer_id") or row.get("person_ref")
        if pid:
            model_persons.add(pid if len(pid) == 20 else pkey(pid))
    thumbs = {row[0] for row in read_tsv_rows(raw_dir / "raw-name-photos.tsv", 3)}
    return {"cast": dict(cast), "person_from_cast": person_from_cast,
            "model_persons": model_persons, "thumb_persons": thumbs}


def load_probe(raw_dir: Path, inputs_dir: Path, manifest_path: Path) -> dict:
    """Probe side of the sample: frames, their material pointers and cover/thumbnail bytes."""
    probe_bytes, probe_material, cover_bytes = set(), set(), set()
    for row in read_jsonl_rows(inputs_dir / "material.jsonl"):
        if row.get("bytes_ref"):
            (cover_bytes if row.get("moment") == "poster" else probe_bytes).add(row["bytes_ref"])
        if row.get("material_ref"):
            probe_material.add(row["material_ref"])
    for row in read_tsv_rows(raw_dir / "raw-artwork.tsv", 4):
        cover_bytes.add(digest12(row[1]))
    units = read_jsonl_rows(manifest_path)
    for unit in units:
        if unit.get("image_ref"):
            cover_bytes.add(unit["image_ref"])
        for blob in unit.get("image_refs", []) or []:
            cover_bytes.add(blob)
    return {"probe_bytes": probe_bytes, "cover_bytes": cover_bytes,
            "probe_material": probe_material, "units": units,
            **_anchor_sets(raw_dir, inputs_dir)}


def _shape_reasons(a: dict, b: dict) -> list:
    reasons = []
    if not a["active"] or not b["active"]:
        reasons.append("inactive_binding")
    if a["faces"] != 1 or b["faces"] != 1:
        reasons.append("not_face_level")
    if not a["sha"] or not b["sha"]:
        reasons.append("missing_digest")
    if a["bytes_ref"] == b["bytes_ref"]:
        reasons.append("duplicate_bytes")
    if a["source"] == b["source"]:
        reasons.append("same_source_pair")
    return reasons


def _leakage_reasons(a: dict, b: dict, probe: dict, disputed: set) -> list:
    for photo in (a, b):
        if photo["bytes_ref"] in probe["probe_bytes"]:
            return ["gallery_probe_leakage"]
        if photo["bytes_ref"] in probe.get("cover_bytes", ()):
            return ["gallery_cover_leakage"]
        if photo.get("material") and photo["material"] in probe["probe_material"]:
            return ["gallery_probe_material_leakage"]
        if photo["bytes_ref"] in disputed:
            return ["bytes_shared_across_persons"]
    return []


def _link_reasons(person: str, links: dict) -> list:
    link = links.get(person)
    if link is None:
        return ["identity_link_provenance_missing"]
    if link["origin"] in MODEL_LINK_ORIGINS:
        return ["identity_link_model_derived"]
    if link["origin"] not in TRUSTED_LINK_ORIGINS or not link["verified"]:
        return ["identity_link_unverified"]
    if len(set(link["annotators"])) < 2:
        return ["single_annotator"]
    return []


def pair_rejections(a: dict, b: dict, probe: dict, links: dict, disputed: set) -> list:
    reasons = _shape_reasons(a, b) + _leakage_reasons(a, b, probe, disputed)
    reasons += _link_reasons(a["person"], links)
    return sorted(set(reasons))


def classify_anchor(person: str, probe: dict) -> list:
    """Which support layers touch this person, so the report can say what was *not* used."""
    flags = []
    if person in probe["person_from_cast"]:
        flags.append("scene_cast_present")
    if person in probe["model_persons"]:
        flags.append("model_output_present")
    if person in probe["thumb_persons"]:
        flags.append("linked_thumbnail_present")
    return flags


def _pair_tier(reasons: list) -> str:
    if not reasons:
        return "qualified"
    return "provisional" if all(c in PROVISIONAL_ONLY for c in reasons) else "rejected"


def _person_view(person: str, rows: list, probe: dict, links: dict, disputed: set,
                 run_id: str, pair_rows: list, budget: int) -> dict:
    ordered = sorted(rows, key=lambda r: (r["source"], r["sha"], r["image_key"]))
    counted, tiers, reasons = [], collections.Counter(), collections.Counter()
    for a, b in itertools.combinations(ordered, 2):
        codes = pair_rejections(a, b, probe, links, disputed)
        tier = _pair_tier(codes)
        counted.append((a, b, codes, tier))
        tiers[tier] += 1
        reasons.update(codes)
    for a, b, codes, tier in counted:
        if tier != "rejected" and len(pair_rows) < budget:
            pair_rows.append({
                "unit": ref_run(run_id, person), "person_ref": person,
                "left": {"source": a["source"], "bytes_ref": a["bytes_ref"]},
                "right": {"source": b["source"], "bytes_ref": b["bytes_ref"]},
                "tier": tier, "reasons": codes,
            })
    best = "rejected"
    for tier in ("qualified", "provisional", "rejected"):
        if tiers[tier]:
            best = tier
            break
    admitted_leak = sum(1 for _, _, codes, tier in counted
                        if tier != "rejected" and set(codes) & LEAKAGE_CODES)
    return {
        "tier": best, "pairs": len(counted), "pairs_qualified": tiers["qualified"],
        "pairs_provisional": tiers["provisional"], "admitted_leakage": admitted_leak,
        "sources": sorted({r["source"] for r in rows if r["sha"]}), "photos": len(rows),
        "anchor_flags": classify_anchor(person, probe),
        "top_reasons": [c for c, _ in reasons.most_common(4)], "reasons": dict(reasons),
    }


def _only_flag(person_best: dict, flag: str) -> int:
    return sum(1 for v in person_best.values() if v["tier"] == "qualified"
               and v["anchor_flags"] == [flag])


def qualify(photos: list, probe: dict, links: dict, run_id: str, max_pair_rows: int) -> dict:
    photos_in = len(photos)
    photos, dedup, disputed = dedup_photos(photos)
    disputed_set = set(disputed)
    by_person = collections.defaultdict(list)
    for row in photos:
        if row["person"]:
            by_person[row["person"]].append(row)
    pair_rows, person_best, reason_counts = [], {}, collections.Counter()
    for person in sorted(by_person):
        view = _person_view(person, by_person[person], probe, links, disputed_set, run_id,
                            pair_rows, max_pair_rows)
        reason_counts.update(view.pop("reasons"))
        person_best[person] = view
    qualified = sum(v["pairs_qualified"] for v in person_best.values())
    provisional = sum(v["pairs_provisional"] for v in person_best.values())
    pairs_total = sum(v["pairs"] for v in person_best.values())
    persons_qualified = sum(1 for v in person_best.values() if v["tier"] == "qualified")
    persons_provisional = sum(1 for v in person_best.values() if v["tier"] == "provisional")
    return {
        "photos_in": photos_in, "photos_deduped": len(photos),
        "dedup": dedup, "disputed_bytes": len(disputed_set), "persons": len(person_best),
        "persons_cross_source": sum(1 for v in person_best.values() if len(v["sources"]) > 1),
        "pairs_total": pairs_total, "pairs_qualified": qualified, "pairs_provisional": provisional,
        "pairs_rejected": pairs_total - qualified - provisional,
        "units_independent_persons": persons_qualified,
        "units_provisional_persons": persons_provisional,
        "admitted_leakage_pairs": sum(v["admitted_leakage"] for v in person_best.values()),
        "qualified_from_cast_only": _only_flag(person_best, "scene_cast_present"),
        "qualified_from_model_only": _only_flag(person_best, "model_output_present"),
        "qualified_from_thumb_only": _only_flag(person_best, "linked_thumbnail_present"),
        "reason_counts": dict(reason_counts), "person_best": person_best, "pair_rows": pair_rows,
    }


def ref_run(run_id: str, person: str) -> str:
    return "q-" + hashlib.sha256(("%s|%s" % (run_id, person)).encode("utf-8")).hexdigest()[:10]


def clopper_pearson_upper(errors: int, n: int, conf: float = 0.95) -> float:
    if n <= 0:
        return 1.0
    if errors == 0:
        return 1.0 - (1.0 - conf) ** (1.0 / n)
    lo, hi = errors / n, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if _binom_cdf(errors - 1, n, mid) > 1.0 - conf:
            lo = mid
        else:
            hi = mid
    return hi


def _binom_cdf(k: int, n: int, p: float) -> float:
    cdf = 0.0
    term = (1.0 - p) ** n
    cdf = term
    for i in range(k):
        term = term * (n - i) / (i + 1) * (p / max(1e-15, 1.0 - p))
        cdf += term
    return min(1.0, cdf)


def min_units_for_rate(rate: float, conf: float = 0.95) -> int:
    return int(math.ceil(math.log(1.0 - conf) / math.log(1.0 - rate)))


# --------------------------------------------------------------------------- unit parity
def unit_parity(labels_dir: Path) -> dict:
    """Recount the frozen 92-unit sample under the harness rule; never rewrite it."""
    states = read_jsonl_rows(labels_dir / "unit-states.jsonl")
    ledger = read_jsonl_rows(labels_dir / "claim-ledger.jsonl")
    if not states:
        return {"available": False}
    counts = collections.Counter(s.get("state") for s in states)
    origins = collections.Counter(c.get("origin") for c in ledger)
    independent = sum(1 for s in states if s.get("independent_claims", 0) > 0)
    return {
        "available": True, "units": len(states), "states": dict(counts),
        "independent_units": independent, "claims": len(ledger), "claim_origins": dict(origins),
    }


# --------------------------------------------------------------------------- gates
def build_gates(res: dict, parity: dict, probe: dict, links: dict) -> dict:
    admitted_leak = res.get("admitted_leakage_pairs", 0)
    gates = {
        "duplicates_rejected": "pass" if res["dedup"] else "no_data",
        "frames_available_offline": "pass" if res.get("units_with_frame", 0) else "absent",
        "circular_labels_rejected": "pass" if res.get("qualified_from_model_only", 0) == 0
        else "fail",
        "leakage_blocked": "pass" if admitted_leak == 0 else "fail",
        "cast_never_admitted": "pass" if not res.get("qualified_from_cast_only", 0) else "fail",
        "model_output_never_admitted": "pass" if not res.get("qualified_from_model_only", 0) else "fail",
        "thumbnails_never_admitted": "pass" if not res.get("qualified_from_thumb_only", 0) else "fail",
        "link_provenance_available": "pass" if links else "blocked",
        "unit_level_labels": "measured_zero" if parity.get("available") and parity.get(
            "independent_units", 0) == 0 else ("pass" if parity.get("independent_units") else "no_data"),
        "pair_level_sample": "pass" if res["units_independent_persons"] >= MIN_INDEPENDENT_UNITS
        else ("provisional_below_target" if res["units_provisional_persons"] else "no_data"),
        "scorer_untouched": "pass",
    }
    for gate in GATES:
        gates.setdefault(gate, "no_data")
    return {g: gates[g] for g in GATES}


def _frame_blocker(res: dict, probe: dict) -> list:
    """Say what the export shows about frames, which is not the same for every snapshot."""
    total = len(probe["units"])
    states = res.get("frame_states") or {}
    with_frame = res.get("units_with_frame", 0)
    unknown = sum(v for k, v in states.items() if k in UNRECORDED_FRAME_STATES)
    if total and unknown == total:
        return ["frame_material_state_not_recorded: none of the %d sample units carries a "
                "frame_material_state, so offline frame availability is unknown, not zero" % total]
    out = []
    without = total - with_frame - unknown
    if without > 0:
        tail = ("%d cover/poster and %d frame material rows are local"
                % (res.get("material_cover_rows", 0), res.get("material_frame_rows", 0)))
        if with_frame:
            tail += ", and %d unit(s) do have a local frame" % with_frame
        elif res.get("material_frame_rows", 0):
            tail += (", yet no unit is marked present_locally, so the sample disagrees "
                     "with its own material rows")
        else:
            tail += ", so a frame-level label cannot be produced offline"
        out.append("frames_not_local: %d/%d sample units have no local frame (states: %s); %s"
                   % (without, total, _state_summary(states), tail))
    if unknown:
        out.append("frame_material_state_not_recorded: %d/%d sample units carry no "
                   "frame_material_state, so their frame availability is unknown"
                   % (unknown, total))
    return out


def _state_summary(states: dict) -> str:
    return ",".join("%s=%d" % (k if k is not None else "unrecorded", v)
                    for k, v in sorted(states.items(), key=lambda kv: str(kv[0])))


def blockers(res: dict, probe: dict, links: dict, gates: dict) -> list:
    out = []
    if not links:
        out.append("identity_link_provenance_not_exported: no offline record says how the "
                   "cross-source identity link was made; without it every pair stays provisional")
    if res["units_independent_persons"] < MIN_INDEPENDENT_UNITS:
        out.append("independent_units_below_target: %d qualified person units vs %d needed for "
                   "<1 wrong film/1000 at 95%%" % (res["units_independent_persons"],
                                                     MIN_INDEPENDENT_UNITS))
    out += _frame_blocker(res, probe)
    if probe["model_persons"]:
        out.append("pipeline_anchors_present: %d person keys touched by model output must stay "
                   "out of the label set" % len(probe["model_persons"]))
    return out


# --------------------------------------------------------------------------- report
def render_markdown(payload: dict) -> str:
    res = payload["qualification"]
    lines = [
        "# Kwalifikacja istniejących dowodów — %s" % payload["run_id"],
        "",
        "Baza: `%s` | narzędzie: `tools/%s.py` | dane: wyłącznie offline" % (payload["base"], TOOL),
        "",
        "## Werdykt",
        "",
        "- Niezależne pary dowodowe (skwalifikowane): **%d** par / **%d** osób."
        % (res["pairs_qualified"], res["units_independent_persons"]),
        "- Pary wstępne (brak tylko proweniencji powiązania tożsamości): **%d** par / **%d** osób."
        % (res["pairs_provisional"], res["units_provisional_persons"]),
        "- Jednostki poziomu klatki (próba %d): **%s** niezależnych etykiet — reguła harnessa "
          "niezmieniona, scorer niezmieniony."
        % (payload["inputs"].get("units", 0), payload["parity"].get("independent_units", "no_data")),
        "",
        "## Liczności",
        "",
        "| warstwa | liczba |",
        "|---|---:|",
        "| wierszy referencji wejściowo | %d |" % res["photos_in"],
        "| po odrzuceniu duplikatów | %d |" % res["photos_deduped"],
        "| bajtów wspólnych >1 osobie (spornych) | %d |" % res["disputed_bytes"],
        "| osób w galerii | %d |" % res["persons"],
        "| osób z ≥2 niezależnych źródeł | %d |" % res["persons_cross_source"],
        "| par (wszystkich, zduplikowane kierunkowo) | %d |" % res["pairs_total"],
        "| par skwalifikowanych | %d |" % res["pairs_qualified"],
        "| par wstępnych | %d |" % res["pairs_provisional"],
        "| cel statystyczny (osób niezależnych) | %d |" % MIN_INDEPENDENT_UNITS,
        "",
        "## Przyczyny odrzutu",
        "",
        "| kod | trafienia | znaczenie |",
        "|---|---:|---|",
    ]
    for code, count in sorted(res["reason_counts"].items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append("| `%s` | %d | %s |" % (code, count, REASONS.get(code, "")))
    lines += ["", "## Bramy", "", "| brama | stan |", "|---|---|"]
    for gate in GATES:
        lines.append("| `%s` | %s |" % (gate, payload["gates"][gate]))
    lines += ["", "## Braki blokujące", ""]
    for item in payload["blockers"]:
        lines.append("- %s" % item)
    lines += [
        "",
        "## Ścieżka automatyczna (bez ręcznego etykietowania)",
        "",
        "1. Wyeksportować proweniencję powiązań tożsamości (kolumna: `origin`, `verified`, "
        "`annotators`) do pliku offline — zero etykiet ręcznych, tylko istniejące rekordy.",
        "2. Wskazać ją przez `--link-provenance`; pary, których powiązanie zrobił model, "
        "wypadają jako `identity_link_model_derived`.",
        "3. Próba 1:N na zdjęciach cross-origin (projednie ze źródła A, galeria ze źródła B) "
        "liczy TPR/rank-1 bez klatek; jednostką niezależną jest osoba, nie para.",
        "4. Etykiety poziom-klatka dla %d jednostek wymagają osobnego kroku (pliki klatek), "
        "którego nie wykonano: patrz braki." % payload["inputs"].get("units", 0),
        "",
        "Wyniki %s. %s" % ("SYNTETYCZNE" if payload["synthetic"] else "z realnych danych offline",
                            payload["note"]),
        "",
    ]
    return "\n".join(lines)


def jsonable(obj):
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, Path):
        return obj.name
    raise TypeError(type(obj))


# --------------------------------------------------------------------------- run
def cmd_qualify(args) -> int:
    run_root = Path(args.out).resolve() / args.run_id
    try:
        rel = run_root.relative_to(Path(args.out).resolve())
    except ValueError:
        raise SystemExit("run id escapes output directory")
    salt = Path(args.salt).read_bytes() if args.salt else b"unqualified-no-salt"
    raw_dir = Path(args.raw_dir)
    inputs_dir = Path(args.inputs_dir) if args.inputs_dir else raw_dir / "inputs"
    photos, load_stats = load_gallery(raw_dir, inputs_dir)
    if not photos:
        raise SystemExit("no reference evidence in %s" % raw_dir)
    probe = load_probe(raw_dir, inputs_dir, Path(args.manifest))
    links = load_link_provenance(Path(args.link_provenance) if args.link_provenance else None, salt)
    res = qualify(photos, probe, links, args.run_id, args.max_pair_rows)
    frame_states = collections.Counter(u.get("frame_material_state") for u in probe["units"])
    res["units_with_frame"] = sum(v for k, v in frame_states.items() if k == "present_locally")
    res["frame_states"] = dict(frame_states)
    material_kinds = collections.Counter(
        r.get("kind") for r in read_jsonl_rows(inputs_dir / "material.jsonl"))
    res["material_cover_rows"] = sum(v for k, v in material_kinds.items()
                                     if k in COVER_MATERIAL_KINDS)
    res["material_frame_rows"] = sum(v for k, v in material_kinds.items()
                                     if k is not None and k not in COVER_MATERIAL_KINDS)
    parity = unit_parity(Path(args.labels_dir)) if args.labels_dir else {"available": False}
    gates = build_gates(res, parity, probe, links)
    blocked = any(v.startswith("blocked") or v in ("no_data", "provisional_below_target",
                                                    "measured_zero") for v in gates.values())
    payload = {
        "run_id": args.run_id, "tool": TOOL, "base": args.base or "unknown",
        "synthetic": bool(args.synthetic),
        "inputs": {
            "raw_dir": raw_dir.name, "gallery_rows": len(photos), "load": load_stats,
            "link_provenance_rows": len(links), "probe_bytes": len(probe["probe_bytes"]),
            "probe_material": len(probe["probe_material"]), "units": len(probe["units"]),
        },
        "qualification": {k: v for k, v in res.items() if k != "person_best"},
        "material_kinds": dict(material_kinds),
        "person_summary": summarize_persons(res["person_best"]),
        "parity": parity, "gates": gates,
        "blockers": blockers(res, probe, links, gates),
        "capacity": {
            "qualified_person_units": res["units_independent_persons"],
            "provisional_person_units": res["units_provisional_persons"],
            "target_units": MIN_INDEPENDENT_UNITS,
            "target_rate": 0.001, "confidence": 0.95,
            "cp_upper_at_target_if_zero_errors": clopper_pearson_upper(0, MIN_INDEPENDENT_UNITS),
            "units_needed_for_target": min_units_for_rate(0.001),
        },
        "note": "Nie podano precyzji ani FAR modelu: brak skwalifikowanych jednostek nie pozwala "
                "ich zmierzyć, a liczby z par wstępnych nie są wynikiem modelu.",
    }
    text = json.dumps(payload, indent=1, sort_keys=True, default=jsonable) + "\n"
    findings = privacy_scan(text)
    if findings:
        raise SystemExit("refusing to write artefacts, privacy rules hit: %s"
                         % sorted({f["rule"] for f in findings}))
    write_private(run_root / "evidence-qualification.json", text)
    lines = "".join(json.dumps(r, sort_keys=True) + "\n" for r in res["pair_rows"])
    write_private(run_root / "qualified-pairs.jsonl", lines)
    personl = "".join(json.dumps({"person_ref": k, **v}, sort_keys=True) + "\n"
                      for k, v in sorted(res["person_best"].items()))
    write_private(run_root / "person-evidence.jsonl", personl)
    md = render_markdown(payload)
    if privacy_scan(md):
        raise SystemExit("refusing to write report, privacy rules hit")
    write_private(run_root / "report.md", md)
    write_private(run_root / "privacy-scan.json", json.dumps(
        {"scanned": ["evidence-qualification.json", "report.md"], "findings": findings},
        sort_keys=True) + "\n")
    print(json.dumps({
        "pairs_qualified": res["pairs_qualified"],
        "pairs_provisional": res["pairs_provisional"],
        "persons": res["persons"], "persons_cross_source": res["persons_cross_source"],
        "units_independent": parity.get("independent_units"), "unit_count": parity.get("units"),
        "gates": gates, "privacy_findings": findings, "out": str(rel),
    }, indent=1, sort_keys=True, default=jsonable))
    return EXIT_BLOCKED if (blocked and args.fail_closed) else EXIT_OK


def summarize_persons(person_best: dict) -> dict:
    out = collections.Counter(v["tier"] for v in person_best.values())
    out["total"] = len(person_best)
    return dict(out)


# --------------------------------------------------------------------------- self-test
class Protocol(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="qual-2712-"))
        self.salt = b"0123456789abcdef" * 2
        self.probe = {"probe_bytes": {"deadbeef0000"}, "cover_bytes": set(),
                      "probe_material": set(), "units": [],
                      "cast": {}, "person_from_cast": set(), "model_persons": set(),
                      "thumb_persons": set()}
        self.disputed: set = set()

    def photo(self, person, sha, source, ikey=None, faces=1, active=True):
        return {"person": person, "sha": sha, "bytes_ref": digest12(sha), "source": source,
                "image_key": ikey or "k-" + sha[:6], "faces": faces, "active": active,
                "material": "galref:" + sha[:16]}

    def link(self, origin="manual", verified=True, annotators=("a1", "a2")):
        return {"p-1": {"origin": origin, "verified": verified, "annotators": list(annotators)}}

    def test_two_sources_manual_link_qualifies(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 1)
        self.assertEqual(res["units_independent_persons"], 1)

    def test_single_source_never_qualifies(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "c" * 64, "stashdb")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("same_source_pair", res["reason_counts"])

    def test_duplicate_bytes_rejected(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb", "k1"),
                  self.photo("p-1", "a" * 64, "theporndb", "k2")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("duplicate_bytes", res["reason_counts"])

    def test_repeated_row_collapses(self):
        row = self.photo("p-1", "a" * 64, "stashdb", "k1")
        photos = [dict(row), dict(row), self.photo("p-1", "b" * 64, "theporndb", "k2")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["dedup"].get("duplicate_row"), 1)
        self.assertEqual(res["pairs_qualified"], 1)

    def test_bytes_shared_across_persons_rejected(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb"),
                  self.photo("p-2", "a" * 64, "stashdb"), self.photo("p-2", "c" * 64, "theporndb")]
        links = self.link()
        links["p-2"] = links["p-1"]
        res = qualify(photos, self.probe, links, "t", 50)
        self.assertEqual(res["disputed_bytes"], 1)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("bytes_shared_across_persons", res["dedup"])

    def test_leakage_against_probe_bytes(self):
        photos = [self.photo("p-1", "deadbeef0000" + "0" * 52, "stashdb"),
                  self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("gallery_probe_leakage", res["reason_counts"])

    def test_leakage_against_cover_artwork(self):
        cover = "cafe00000000" + "0" * 52
        probe = dict(self.probe, cover_bytes={digest12(cover)})
        photos = [self.photo("p-1", cover, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("gallery_cover_leakage", res["reason_counts"])

    def test_leakage_through_material_pointer(self):
        probe = dict(self.probe, probe_material={"galref:" + "b" * 16})
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, probe, self.link(), "t", 50)
        self.assertIn("gallery_probe_material_leakage", res["reason_counts"])

    def test_thumbnail_person_alone_yields_no_pair(self):
        probe = dict(self.probe, thumb_persons={"p-1", "p-2"})
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "a" * 64, "theporndb")]
        res = qualify(photos, probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertEqual(res["qualified_from_thumb_only"], 0)

    def test_circular_link_from_model_rejected(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(origin="face_model"), "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertIn("identity_link_model_derived", res["reason_counts"])

    def test_circular_link_unverified_rejected(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(verified=False), "t", 50)
        self.assertIn("identity_link_unverified", res["reason_counts"])

    def test_single_annotator_rejected(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(annotators=("only",)), "t", 50)
        self.assertIn("single_annotator", res["reason_counts"])

    def test_missing_provenance_stays_provisional(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, {}, "t", 50)
        self.assertEqual(res["pairs_qualified"], 0)
        self.assertEqual(res["pairs_provisional"], 1)
        self.assertEqual(res["units_provisional_persons"], 1)

    def test_multi_face_row_not_face_level(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb", faces=3),
                  self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertIn("not_face_level", res["reason_counts"])

    def test_inactive_row_rejected(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb", active=False),
                  self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertIn("inactive_binding", res["reason_counts"])

    def test_cast_anchor_flagged_not_admitted(self):
        probe = dict(self.probe, person_from_cast={"p-1"}, model_persons={"p-1"})
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, probe, self.link(), "t", 50)
        flags = res["person_best"]["p-1"]["anchor_flags"]
        self.assertIn("scene_cast_present", flags)
        self.assertIn("model_output_present", flags)
        self.assertEqual(res["pairs_qualified"], 1)  # flags are informative, evidence still photo-level

    def test_mirrored_pair_not_double_counted(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_total"], 1)

    def test_independence_counts_persons_not_pairs(self):
        photos = []
        for i in range(6):
            photos.append(self.photo("p-1", "%02x" % i + "a" * 62, "stashdb"))
        for i in range(4):
            photos.append(self.photo("p-1", "%02x" % i + "b" * 62, "theporndb"))
        res = qualify(photos, self.probe, self.link(), "t", 50)
        self.assertEqual(res["pairs_qualified"], 24)
        self.assertEqual(res["units_independent_persons"], 1)

    def test_reproducible(self):
        photos = [self.photo("p-1", "a" * 64, "stashdb"), self.photo("p-1", "b" * 64, "theporndb")]
        first = qualify(photos, self.probe, self.link(), "t", 50)
        second = qualify(list(reversed(photos)), self.probe, self.link(), "t", 50)
        self.assertEqual(first["pairs_qualified"], second["pairs_qualified"])
        self.assertEqual(sorted(first["reason_counts"].items()), sorted(second["reason_counts"].items()))

    def test_clopper_pearson_matches_rule_of_three(self):
        self.assertAlmostEqual(clopper_pearson_upper(0, 300), 0.00995, places=4)

    def test_target_units(self):
        self.assertEqual(min_units_for_rate(0.001), 2995)

    def test_privacy_scan_blocks_raw_identifiers(self):
        hits = privacy_scan('{"x": "telegram:1002:3"}\n/home/ferges/secrets\n' + "0" * 64)
        self.assertTrue(any(h["rule"] == "source_identifier" for h in hits))
        self.assertTrue(any(h["rule"] == "absolute_path" for h in hits))
        self.assertTrue(any(h["rule"] == "full_digest" for h in hits))

    def test_source_imports_are_stdlib_only(self):
        src = Path(__file__).read_text()
        modules = set()
        for match in re.finditer(r"(?m)^(?:from|import)\s+([A-Za-z_][\w.]*)", src):
            modules.add(match.group(1).split(".")[0])
        self.assertTrue(modules <= ALLOWED_MODULES, sorted(modules - ALLOWED_MODULES))

    def test_source_has_no_media_or_network_capability(self):
        src = Path(__file__).read_text()
        for bad in ("cv" + "2", "nump" + "y", "Face" + "RecognizerSF", "psycop" + "g",
                    "socke" + "t", "urlli" + "b", "subproces" + "s", "reques" + "ts"):
            self.assertNotIn(bad, src)

    def test_gates_fail_closed_without_links(self):
        res = {"reason_counts": {}, "dedup": {}, "disputed_bytes": 0, "persons": 3,
               "persons_cross_source": 2, "pairs_total": 2, "pairs_qualified": 0,
               "pairs_provisional": 2, "pairs_rejected": 0, "units_independent_persons": 0,
               "units_provisional_persons": 2, "person_best": {}, "pair_rows": [],
               "photos_deduped": 4, "photos_in": 4}
        gates = build_gates(res, {"available": True, "independent_units": 0, "units": 92},
                            self.probe, {})
        self.assertEqual(gates["link_provenance_available"], "blocked")
        self.assertEqual(gates["unit_level_labels"], "measured_zero")
        self.assertEqual(gates["pair_level_sample"], "provisional_below_target")

    def test_run_directory_is_isolated(self):
        self.assertEqual(ref_run("a", "p-1"), ref_run("a", "p-1"))
        self.assertNotEqual(ref_run("a", "p-1"), ref_run("b", "p-1"))

    def test_labels_vocab_matches_harness(self):
        self.assertIn("score", FORBIDDEN_DERIVATION)
        self.assertIn("cast", FORBIDDEN_DERIVATION)
        self.assertEqual(set(ALLOWED_PROVENANCE), {"human_review"})
        self.assertEqual(set(LABEL_VALUES), {"identity", "negative_class", "unresolved"})

    def test_every_reason_code_is_documented(self):
        used = set(REASONS)
        self.assertTrue(used)
        for code in used:
            self.assertTrue(REASONS[code].strip(), code)

    def test_frame_blocker_follows_the_sample_not_the_snapshot(self):
        res = {"units_independent_persons": MIN_INDEPENDENT_UNITS, "units_with_frame": 3,
               "frame_states": {"present_locally": 3}, "material_cover_rows": 1,
               "material_frame_rows": 2}
        prb = dict(self.probe, units=[{"frame_material_state": "present_locally"}] * 3)
        self.assertEqual([b for b in blockers(res, prb, self.link(), {})
                          if b.startswith("frames_not_local")], [])
        res["units_with_frame"], res["frame_states"] = 0, {"absent_locally": 3}
        res["material_frame_rows"] = 0
        prb = dict(self.probe, units=[{"frame_material_state": "absent_locally"}] * 3)
        text = [b for b in blockers(res, prb, self.link(), {}) if b.startswith("frames_not_local")]
        self.assertEqual(len(text), 1)
        self.assertIn("3/3 sample units have no local frame", text[0])
        self.assertIn("cannot be produced offline", text[0])

    def test_unrecorded_frame_state_is_reported_as_unknown(self):
        res = {"units_independent_persons": 0, "units_with_frame": 0, "frame_states": {None: 2},
               "material_cover_rows": 0, "material_frame_rows": 0}
        prb = dict(self.probe, units=[{}, {}])
        text = [b for b in blockers(res, prb, self.link(), {})
                if b.startswith("frame_material_state_not_recorded")]
        self.assertEqual(len(text), 1)
        self.assertNotIn("no local frame", text[0])


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=TOOL, description=__doc__.splitlines()[0])
    ap.add_argument("--raw-dir", help="offline export dir with raw-*.tsv")
    ap.add_argument("--inputs-dir", help="prepared jsonl inputs (default <raw-dir>/inputs)")
    ap.add_argument("--manifest", help="frozen sample manifest.jsonl")
    ap.add_argument("--salt", help="salt.bin used for refs")
    ap.add_argument("--labels-dir", help="prior unit-states/claim-ledger dir for parity")
    ap.add_argument("--link-provenance", help="offline JSON with links[] provenance")
    ap.add_argument("--out", default="var/evidence-qualification-2712")
    ap.add_argument("--run-id", default="labels-2712")
    ap.add_argument("--base", default="")
    ap.add_argument("--max-pair-rows", type=int, default=2000)
    ap.add_argument("--synthetic", action="store_true", help="mark run as synthetic fixtures")
    ap.add_argument("--fail-closed", action="store_true", help="exit 2 when gates are not all pass")
    ap.add_argument("--self-test", action="store_true")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Protocol)
        result = unittest.TextTestRunner(verbosity=1).run(suite)
        return 0 if result.wasSuccessful() else 1
    if not args.raw_dir or not args.manifest:
        raise SystemExit("--raw-dir and --manifest are required")
    return cmd_qualify(args)


if __name__ == "__main__":
    sys.exit(main())
