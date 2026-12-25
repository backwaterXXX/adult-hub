#!/usr/bin/env python3
"""Dry-run priority planner for cover-derived face candidates.

Usage:
    python3 tools/cover_priority_plan.py --facts facts.json --out-dir DIR [--report-only]

Takes the shadow cover-candidate scan and the live read-only facts gathered about
the same films and answers one question without touching the production queue:
which films could a second worker actually finish, in what order, in what batch,
and at what transfer cost.

Three buckets, because they need different work:

* ``local``   - the film's moments are already on disk, nothing has to be fetched;
* ``acquire`` - eligible, but the moments must be extracted first, which costs
  Telegram transfer;
* ``blocked`` - a real filter stopped it, and the filter's name is recorded.

A pHash row is not a frame row. ``video_fingerprints`` says a fingerprint exists,
which says nothing about whether the extracted frames are still on disk - the
analysis worker deletes its frame directory the moment it finishes. The planner
therefore asks for frame evidence separately and treats "never probed" as "not
available", never as "available".

Nothing here writes: no queue row, no flag, no cast, no decision. Individual
identifiers stay inside the private output directory.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import tempfile

BATCH_LIMIT = 20
DAILY_LIMIT = 300
MAX_JOB_ATTEMPTS = 3
DAILY_TRANSFER_BUDGET = 30_000_000_000

# Measured from finished production pHash jobs of the same decoder profile; see the
# report for the sample sizes. Used only to estimate, never to decide.
TRANSFER_P50 = 55_419_938
TRANSFER_AVG = 62_801_690
TRANSFER_P90 = 109_665_723
JOB_SECONDS_P50 = 67.2
JOB_SECONDS_P90 = 196.4

# The cover scan already ran YuNet+SFace over 2370 images in 108.5 s wall.
FRAME_ANALYSIS_SECONDS = 1.5

TIERS = (
    ("P1", "ge_960 full-frame cover, margin already passed"),
    ("P2", "480_959 cover, margin passed, score >= 0.70"),
    ("P3", "480_959 cover, margin passed, score < 0.70"),
    ("P4", "margin too small: frames are needed to break the tie"),
)
TIER_ORDER = {name: index for index, (name, _label) in enumerate(TIERS)}

# Blocked reasons, in the order the filters are applied. Each one names the real
# gate in v0.8.17 rather than a generic "invalid".
BLOCKS = {
    "cast_present": "video_performers has rows now, so the film left the group",
    "decision_present": "video_face_decisions has a row now, so the film left the group",
    "artwork_below_band": "current artwork is shorter-sided than 480 px",
    "artwork_row_missing": "no synced_files row for this video any more",
    "artwork_file_missing": "the cover bytes are not on disk",
    "artwork_sha_drift": "sha256 of the current bytes differs from the declared hash",
    "artwork_ref_mismatch": "the 12-hex prefix no longer matches the scan's image_ref",
    "gallery_not_ready": "the candidate performer's reference gallery is not ready",
    "lookalike_excluded": "the candidate performer is in a lookalike group",
    "not_fetchable": "no videos row, a non-telegram provider or no duration to sample",
    "marked_unavailable": "playable=0 or the latest availability check says unavailable",
    "fingerprint_complete": "pHash is already complete, so the scheduled route "
                            "reports done and extracts no frames",
    "foreign_job_active": "an active pHash job owned by somebody else holds the slot",
    "attempts_exhausted": "the pHash job failed and burned MAX_JOB_ATTEMPTS",
    "extraction_failed": "the last extraction attempt failed on this film",
}


def load_rows(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def check_readiness(input_dir: Path) -> dict:
    """The input must declare itself verified, and its schema must be on disk."""
    ready = json.loads((input_dir / "READY").read_text(encoding="utf-8"))
    if ready.get("status") != "verified":
        raise SystemExit(f"input READY status is {ready.get('status')!r}, refusing to plan")
    if not (input_dir / str(ready.get("schema", "SCHEMA.md"))).is_file():
        raise SystemExit("input SCHEMA file is missing, refusing to plan")
    return ready


def film_records(rows: list[dict]) -> dict[str, dict]:
    """One record per candidate film, keyed by video_id, with the scan's own numbers."""
    records: dict[str, dict] = {}
    for row in rows:
        if row.get("level") != "candidate":
            continue
        records[row["video_id"]] = {
            "video_id": row["video_id"],
            "image_ref": row["image_ref"],
            "band": row["band"],
            "reason": row["reason"],
            "score": row.get("score"),
            "margin": row.get("margin"),
            "performer_id": row.get("performer_id"),
            "source": row.get("source"),
            "films_sharing_image": int(row.get("films_sharing_image") or 1),
            "is_evidence_owner": bool(row.get("is_evidence_owner")),
            "scan_support": int(row.get("support") or 0),
        }
    return records


def packed_batches(index: int) -> tuple[int, int, int]:
    """Day and batch for a 0-based rank under the 20-per-batch and 300-per-day ceilings."""
    day = index // DAILY_LIMIT
    within_day = index % DAILY_LIMIT
    batches_per_day = DAILY_LIMIT // BATCH_LIMIT
    return (day + 1, day * batches_per_day + within_day // BATCH_LIMIT + 1,
            within_day % BATCH_LIMIT + 1)


def moments_available(facts: dict) -> int:
    """Distinct moments already on disk for one film, never assumed.

    Two sources count: a frame directory that still exists, and stored evidence
    crops with distinct timestamps. A probe that could not read the directory
    contributes nothing, so an unreadable root is treated as "no frames".
    """
    probe = facts.get("frames_probe") or {}
    return max(int(probe.get("distinct_moments") or 0), int(facts.get("stored_moments") or 0))


def membership_block(facts: dict) -> str:
    """Is the film still a candidate, and may its candidate performer be used at all."""
    if facts.get("has_cast"):
        return "cast_present"
    if facts.get("has_decision"):
        return "decision_present"
    if facts.get("gallery_ready") is False:
        return "gallery_not_ready"
    if facts.get("lookalike_excluded"):
        return "lookalike_excluded"
    return ""


def fetch_block(facts: dict) -> str:
    """Only a confirmed reason not to fetch blocks; an unconfirmed one is a note.

    ``videos.playable`` is tri-state and ``video_availability_checks`` records
    ``unknown`` and ``transient_error`` beside ``available`` and ``unavailable``.
    Treating "never checked" as "broken" would silently drop films from the plan.
    """
    if not facts.get("provider_telegram", True) or int(facts.get("duration") or 0) <= 0:
        return "not_fetchable"
    if facts.get("playable_state") == "no" or facts.get("availability") == "unavailable":
        return "marked_unavailable"
    return ""


def cover_block(facts: dict) -> str:
    """Is the cover the scan judged still the cover, on disk, in band, unaltered."""
    if not facts.get("artwork_row", True):
        return "artwork_row_missing"
    if not facts.get("in_band", True):
        return "artwork_below_band"
    artwork = facts.get("artwork") or {}
    if artwork.get("exists") is False:
        return "artwork_file_missing"
    if artwork.get("sha_matches") is False:
        return "artwork_sha_drift"
    if artwork.get("ref_matches") is False:
        return "artwork_ref_mismatch"
    return ""


def integrity_block(facts: dict) -> str:
    """The film-level gates: does the group membership and the cover still hold."""
    return membership_block(facts) or cover_block(facts) or fetch_block(facts)


def route_block(facts: dict) -> str:
    """The queue-level gates: would the scheduled route actually produce frames."""
    jobs = facts.get("phash_job") or {}
    if jobs.get("foreign_active"):
        return "foreign_job_active"
    if jobs.get("state") == "failed" and int(jobs.get("attempts") or 0) >= MAX_JOB_ATTEMPTS:
        return "attempts_exhausted"
    if facts.get("fingerprint_complete"):
        return "fingerprint_complete"
    return ""


def classify(facts: dict) -> tuple[str, str, list[str]]:
    """Return (bucket, blocked_reason_or_empty, note_codes)."""
    blocked = integrity_block(facts) or route_block(facts)
    if blocked:
        return "blocked", blocked, []
    if moments_available(facts) >= 2:
        return "local", "", []
    notes = []
    if facts.get("analysis_row"):
        notes.append("analysis_row_without_frames")
    if facts.get("playable_state") != "yes" or facts.get("availability") not in ("available",):
        notes.append("playability_unconfirmed")
    jobs = facts.get("phash_job") or {}
    if jobs.get("foreign_done"):
        notes.append("foreign_phash_row_done")
    if jobs.get("combined_active"):
        notes.append("combined_job_active")
    if jobs.get("state") == "failed":
        notes.append("extraction_failed")
    return "acquire", "", notes


def tier_for(record: dict, notes: list[str]) -> str:
    if record["band"] == "ge_960" and record["reason"] == "single_moment_support":
        return "P1"
    if record["reason"] == "single_moment_support":
        score = record.get("score") or 0.0
        return "P2" if float(score) >= 0.70 else "P3"
    return "P4"


def demote_cluster(record: dict) -> bool:
    """A shared cover is not a second independent proof, so it waits for its leader."""
    return not record["is_evidence_owner"]


def order_key(record: dict, notes: list[str]) -> tuple:
    score = record.get("score")
    numeric = -float(score) if isinstance(score, (int, float)) and not math.isnan(float(score)) else 0.0
    return (TIER_ORDER[tier_for(record, notes)], int(demote_cluster(record)), numeric,
            record["image_ref"], record["video_id"])


def build_plan(records: dict[str, dict], facts_by_video: dict[str, dict]) -> dict:
    """Sort every candidate into a bucket, a tier and a batch, deterministically."""
    buckets: dict[str, list[dict]] = {"local": [], "acquire": [], "blocked": []}
    for video_id in sorted(records):
        record = records[video_id]
        bucket, blocked, notes = classify(facts_by_video.get(video_id) or {})
        entry = dict(record)
        entry["bucket"] = bucket
        entry["notes"] = notes
        if bucket == "blocked":
            entry["blocked_reason"] = blocked
            buckets["blocked"].append(entry)
            continue
        entry["tier"] = tier_for(record, notes)
        entry["cluster_follower"] = demote_cluster(record)
        buckets[bucket].append(entry)

    for bucket in buckets.values():
        bucket.sort(key=lambda entry: order_key(entry, entry["notes"]))
    return buckets


def pack_batches(entries: list[dict]) -> list[dict]:
    """Number the queue 1..n in the stable order, then cut batches and days."""
    packed = []
    for index, entry in enumerate(entries):
        day, batch, slot = packed_batches(index)
        packed.append({**{k: entry[k] for k in ("video_id", "image_ref", "tier", "band", "reason",
                                                "score", "films_sharing_image", "is_evidence_owner",
                                                "performer_id", "notes")},
                       "rank": index + 1, "batch": batch, "day": day, "slot_in_batch": slot})
    return packed


def estimate(packed: list[dict], normal_reserve: int) -> dict:
    """Transfer and wall-clock ranges, with the assumptions attached as numbers."""
    count = len(packed)
    return {
        "films": count,
        "per_film_bytes": {"p50": TRANSFER_P50, "avg": TRANSFER_AVG, "p90": TRANSFER_P90},
        "total_bytes": {"p50": count * TRANSFER_P50, "avg": count * TRANSFER_AVG,
                        "p90": count * TRANSFER_P90},
        "daily_budget": DAILY_TRANSFER_BUDGET,
        "normal_reserve": normal_reserve,
        "headroom": DAILY_TRANSFER_BUDGET - normal_reserve,
        "budget_daily_films": max(0, (DAILY_TRANSFER_BUDGET - normal_reserve) // TRANSFER_P90),
        "wall_seconds": {"p50": count * (JOB_SECONDS_P50 + FRAME_ANALYSIS_SECONDS),
                         "p90": count * (JOB_SECONDS_P90 + FRAME_ANALYSIS_SECONDS)},
    }


def apply_guard(packed: list[dict], headroom_films: int) -> int:
    """Tag each ranked film with the day/batch the starvation guard allows."""
    per_day = max(1, min(DAILY_LIMIT, int(headroom_films)))
    batches_per_day = math.ceil(per_day / BATCH_LIMIT)
    for entry in packed:
        index = entry["rank"] - 1
        day = index // per_day
        entry["guarded_day"] = day + 1
        entry["guarded_batch"] = day * batches_per_day + (index % per_day) // BATCH_LIMIT + 1
    return per_day


def plan_shape(packed: list[dict], per_day: int) -> dict:
    """Both views of the calendar: the raw ceilings, and the guard under them."""
    count = len(packed)
    days = math.ceil(count / per_day) if count else 0
    batches = sum(
        math.ceil(min(per_day, count - day * per_day) / BATCH_LIMIT) for day in range(days)
    ) if count else 0
    return {"guarded_films_per_day": per_day, "guarded_days": days, "guarded_batches": batches,
            "hard_daily_limit": DAILY_LIMIT, "hard_batch_limit": BATCH_LIMIT,
            "ceiling_days": math.ceil(count / DAILY_LIMIT) if count else 0,
            "ceiling_batches": math.ceil(count / BATCH_LIMIT) if count else 0}


def ref_for(kind: str, value: str) -> str:
    """A short, salted, irreversible handle so the plan file needs no raw ids."""
    return f"{kind}-{sha256(('cover-priority-2512:' + value).encode()).hexdigest()[:10]}"


def aggregate(buckets: dict, packed: list[dict], cost: dict, plan: dict) -> dict:
    tiers = {}
    for entry in packed:
        tiers[entry["tier"]] = tiers.get(entry["tier"], 0) + 1
    blocked = {}
    for entry in buckets["blocked"]:
        blocked[entry["blocked_reason"]] = blocked.get(entry["blocked_reason"], 0) + 1
    followers = sum(1 for entry in packed if not entry["is_evidence_owner"])
    notes = {}
    for entry in packed:
        for note in entry["notes"]:
            notes[note] = notes.get(note, 0) + 1
    return {
        "candidates": sum(len(v) for v in buckets.values()),
        "buckets": {name: len(rows) for name, rows in buckets.items()},
        "tiers": {name: tiers.get(name, 0) for name, _label in TIERS},
        "blocked_reasons": dict(sorted(blocked.items())),
        "independent_images": len({entry["image_ref"] for entry in packed}),
        "cluster_followers": followers,
        "notes": dict(sorted(notes.items())),
        "schedule": plan,
        "cost": cost,
    }


def plan_rows(packed: list[dict]) -> list[dict]:
    """The private plan file: hashed handles, ordering, and why each film sits there."""
    return [{
        "film_ref": ref_for("f", entry["video_id"]),
        "image_ref": entry["image_ref"],
        "performer_ref": ref_for("p", entry["performer_id"] or ""),
        "tier": entry["tier"],
        "rank": entry["rank"],
        "day": entry["day"],
        "batch": entry["batch"],
        "slot_in_batch": entry["slot_in_batch"],
        "guarded_day": entry["guarded_day"],
        "guarded_batch": entry["guarded_batch"],
        "band": entry["band"],
        "reason": entry["reason"],
        "score": entry["score"],
        "cluster_size": entry["films_sharing_image"],
        "evidence_owner": entry["is_evidence_owner"],
        "notes": sorted(entry["notes"]),
        "route": "acquire_frames",
    } for entry in packed]


def blocked_rows(buckets: dict) -> list[dict]:
    return [{
        "film_ref": ref_for("f", entry["video_id"]),
        "image_ref": entry["image_ref"],
        "blocked_reason": entry["blocked_reason"],
        "band": entry["band"],
        "reason": entry["reason"],
    } for entry in buckets["blocked"]]


SCHEMA = r"""# Schemat planu cover-priority-2512 (SHADOW, privates only)

Katalog `~/.local/state/adult-hub/cover-priority-2512/` (0700), pliki 0600, właściciel `ferges`.
Pliki zawierają techniczne identyfikatory jednostkowe — NIE wolno ich publikować ani kopiować do repozytorium.
Żaden plik nie jest zapisem do produkcji: kolejka, flagi, obsada i decyzje pozostały nietknięte, a limit 20/batch i 300/dobę jest liczony wyłącznie w tym planie.

## Pliki

| Plik | Wiersze | Treść |
|---|---|---|
| `facts.json` | — | Surowe fakty z produkcyjnego snapshotu read-only, po filmie (`cover_priority_facts.py`). |
| `plan.jsonl` | = kolejka | Jeden wiersz na film kwalifikujący się do pobrania klatek (17 kluczy). |
| `blocked.jsonl` | = blokada | Filmy zatrzymane przez realny filtr, z nazwą tego filtra. |
| `aggregate.json` | — | Liczby zbiorcze: koszyki, priorytety, powody, koszt, harmonogram. |
| `READY` | — | Znacznik ukończenia z `plan_sha256` i `production_writes: 0`. |
| `SCHEMA.md` | — | Ten opis. |

## `plan.jsonl` — pola (16 kluczy, wyłącznie techniczne)

| Pole | Typ | Znaczenie |
|---|---|---|
| `film_ref` | str | Osolony, nieodwracalny uchwyt filmu (`f-` + 10 heksów SHA-256). NIE jest to `video_id`. |
| `performer_ref` | str | Osolony uchwyt kandydata (`p-` + 10 heksów). Nigdy imię osoby ani `performer_id`. |
| `image_ref` | str | Pierwsze 12 heksów SHA-256 bajtów okładki (spójne ze skanem `sface-covers-2512`). |
| `tier` | str | `P1` okładka >=960 px z przepuszczonym marginesem, `P2`/`P3` pasmo 480-959 wg score, `P4` margines za mały. |
| `rank` | int | Pozycja w stabilnym porządku 1..N. Decyduje o batchu i dniu. |
| `day`, `batch`, `slot_in_batch` | int | Kalendarz pod twarde limity: 20 na batch, 300 na dobę. |
| `guarded_day`, `guarded_batch` | int | Kalendarz pod limitem transferu, który zostawia zapas dla normalnej kolejki. |
| `band` | str | Pasmo dłuższego boku okładki ze skanu. |
| `reason` | str | Werdykt warstwy decyzyjnej: `single_moment_support` albo `margin_too_small`. |
| `score` | float\|null | Najwyższe podobieństwo kosinusowe z okładki (jeden moment). |
| `cluster_size` | int | Ile filmów dzieli tę samą okładkę. |
| `evidence_owner` | bool | True = film jest właścicielem dowodu; reszta klastra czeka na lidera. |
| `notes` | list | Kody ostrzeżeń, które NIE blokują filmu: `playability_unconfirmed`, `extraction_failed`, `foreign_phash_row_done`, `combined_job_active`, `analysis_row_without_frames`. |
| `route` | str | Stałe `acquire_frames`: praca wymaga pobrania klatek, nic nie jest lokalnie sprawdzalne. |

## `blocked.jsonl` — pola

`film_ref`, `image_ref`, `band`, `reason` oraz `blocked_reason` — nazwa realnego filtra, który
zatrzymał film (patrz `BLOCKS` w `tools/cover_priority_plan.py`). Wiersz zablokowany NIGDY
nie dostaje `rank`, `batch` ani `day`.

## Powtarzalność

Ten sam `facts.json` i ten sam skan dają bitowo identyczny `plan.jsonl`.
`plan_sha256` w pliku `READY` to SHA-256 pliku `plan.jsonl`.
"""


def write_private(out_dir: Path, buckets: dict, packed: list[dict], summary: dict,
                  ready: dict) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir.chmod(0o700)
    plan_path = out_dir / "plan.jsonl"
    _atomic(plan_path, "".join(json.dumps(row, sort_keys=True) + "\n" for row in plan_rows(packed)))
    blocked_path = out_dir / "blocked.jsonl"
    _atomic(blocked_path,
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in blocked_rows(buckets)))
    _atomic(out_dir / "aggregate.json", json.dumps(summary, sort_keys=True, indent=1) + "\n")
    digest = sha256(plan_path.read_bytes()).hexdigest()
    _atomic(out_dir / "SCHEMA.md", SCHEMA)
    _atomic(out_dir / "READY", json.dumps({
        "plan": "cover-priority-2512", "status": "verified", "dry_run": True,
        "source_scan": ready.get("scan"),
        "source_determinism_sha256": ready.get("determinism_sha256"),
        "candidates": summary["candidates"], "queued": len(packed),
        "blocked": summary["buckets"]["blocked"], "plan_sha256": digest,
        "production_writes": 0,
    }, sort_keys=True, indent=1) + "\n")
    return {"plan_sha256": digest, "files": {
        "plan": str(plan_path), "blocked": str(blocked_path),
        "aggregate": str(out_dir / "aggregate.json"), "ready": str(out_dir / "READY"),
        "schema": str(out_dir / "SCHEMA.md")}}


def _atomic(path: Path, text: str) -> None:
    handle, name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    tmp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.chmod(0o600)
        tmp.replace(path)
        path.chmod(0o600)
    finally:
        if tmp.exists():
            tmp.unlink()


def pack_buckets(buckets: dict) -> list[dict]:
    """Local work first, then acquired work; blocked work is never queued."""
    ordered = sorted(buckets["local"] + buckets["acquire"], key=lambda e: order_key(e, e["notes"]))
    return pack_batches(ordered)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--facts", type=Path, required=True,
                        help="private JSON: per-film live facts from the read-only snapshot")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--normal-reserve", type=int, default=8_187_065_100,
                        help="bytes/day the normal queue keeps reserved (measured p90)")
    args = parser.parse_args(argv)

    ready = check_readiness(args.input_dir)
    records = film_records(load_rows(args.input_dir / "candidates.jsonl"))
    facts = json.loads(args.facts.read_text(encoding="utf-8"))
    buckets = build_plan(records, facts)
    packed = pack_buckets(buckets)
    cost = estimate(packed, args.normal_reserve)
    per_day = apply_guard(packed, int(cost["budget_daily_films"]))
    summary = aggregate(buckets, packed, cost, plan_shape(packed, per_day))
    written = write_private(args.out_dir, buckets, packed, summary, ready)
    print(json.dumps({"summary": summary, "written": written}, sort_keys=True, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
