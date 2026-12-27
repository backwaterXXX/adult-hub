#!/usr/bin/env python3
"""Export the missing face-evidence records into the filmref-2712 anonymized format.

The qualification tools read files, so ``raport-filmref-2712.md`` §5 listed the exports
that do not exist yet: ``observations.jsonl``, ``claims.jsonl``, ``links.json`` plus the
byte sets that keep the leakage gate exercised. This tool builds exactly those files out
of the schema as it really is, so a later run of ``tools/film_obs_qualification_2712.py``
counts what the database can prove instead of guessing.

Contract, in the order it is enforced:

* **read-only**: one ``BEGIN READ ONLY`` transaction, verified with
  ``SHOW transaction_read_only``, every statement a ``SELECT``/``WITH``, always
  ``ROLLBACK``, never ``COMMIT``;
* **minimal scope**: explicit column lists, a row cap per stream, and an honest
  ``truncated`` flag instead of a silent cut;
* **no sensitive payload**: media columns (``image_bytes``, ``centroid``, ``local_path``,
  ``source_url``), titles, names and provider keys are never selected. A content digest
  becomes a 12-hex reference, every subject id becomes a salted HMAC reference that is
  stable across streams, and the raw values are kept in a vault whose contents must not
  appear in any written byte;
* **no invention**: the ledger has no per-moment face count and no moment-bound human
  identity claim - both are read back from the live catalog rather than asserted, and
  reported in ``gaps.json``. Rows that a reviewer recorded elsewhere can only enter
  through ``--supplement``, where each row is re-checked against the stored ledger and
  the provenance rules before it is written;
* **cast, gallery and model output are never a label**: the candidate scan counts them as
  rejections, because a cast decision answers "who plays the film", not "who is in this
  frame at this second".
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import json
import io
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

TOOL = "evidence_export_2712"
APP_NAME = "evidence-export-2712"
BASE = "qoder/rc823-2712/e235512d"

EXIT_OK, EXIT_GAPS, EXIT_USAGE, EXIT_REFUSED = 0, 2, 3, 4

# The driver is imported lazily so the module itself stays importable without it and the
# static test can prove that only the DB path reaches for a socket.
ALLOWED_TOP_LEVEL = frozenset({
    "__future__", "argparse", "collections", "contextlib", "hashlib", "hmac", "io", "json",
    "os", "re", "sys", "tempfile", "unittest", "datetime", "pathlib",
})
FORBIDDEN_COLUMNS = frozenset({
    "image_bytes", "centroid", "embedding", "local_path", "source_url", "title",
    "performer_name", "lease_token", "assertion_sha256", "origin_key", "source_person_id",
})

REF_DIGITS = 10
DIGEST_HEX = 12
DEFAULT_LIMIT = 500
MIN_ANNOTATORS = 2

# Same vocabularies the qualification tools use, so an export cannot smuggle an anchor in.
CAST_SOURCES = frozenset({"declared_cast", "scene_credit", "studio_credit", "cast", "manual",
                          "stashdb", "theporndb", "title", "ocr", "duplicate"})
MODEL_SOURCES = frozenset({"model_face_decision", "auto_gate", "phash", "phash_match", "pipeline",
                           "face_model", "proposal", "auto_score", "sface", "model_referenced"})
GALLERY_SOURCES = frozenset({"gallery_match", "gallery_membership", "reference_match"})
SOLE_CANDIDATE_SOURCES = frozenset({"sole_candidate", "no_other_candidate", "only_candidate"})
ALLOWED_PROVENANCE = frozenset({"human_review"})
FORBIDDEN_DERIVATION = frozenset({
    "score", "margin", "similarity", "verdict", "prediction", "model", "embedding",
    "centroid", "phash", "rank", "threshold", "proposal", "cast", "auto",
})
UNATTRIBUTABLE_ACTORS = frozenset({"", "shared", "system", "admin", "bot", "unknown"})
TRUSTED_LINK_ORIGINS = frozenset({
    "manual", "alias_table", "name_merge", "studio_api", "external_site_page", "import",
    "scene_co_credit", "profile_backlink_id", "operator_decision", "shared_provider_person_ref",
})
MODEL_LINK_ORIGINS = frozenset({
    "face_model", "embedding", "centroid", "phash", "auto_score", "model", "pipeline", "similarity",
})

COVER_SENTINEL_SECONDS = 0.0
MAX_MOMENTS_PER_RUN = 32

# One row per exclusion, in the order the qualification tools apply them.
CLAIM_REJECTIONS = (
    ("from_scene_cast", lambda c: c["source"] in CAST_SOURCES),
    ("from_model_output", lambda c: c["source"] in MODEL_SOURCES),
    ("from_gallery_membership", lambda c: c["source"] in GALLERY_SOURCES),
    ("from_sole_candidate", lambda c: c["source"] in SOLE_CANDIDATE_SOURCES),
    ("provenance_missing", lambda c: not c["provenance"]),
    ("forbidden_derivation", lambda c: any(
        bad in c["provenance"] for bad in FORBIDDEN_DERIVATION)),
    ("provenance_not_human", lambda c: c["provenance"] not in ALLOWED_PROVENANCE),
    ("not_blind", lambda c: c["blind"] is not True),
    ("claim_unverified", lambda c: c["verified"] is not True),
    ("single_annotator", lambda c: len(c["annotators"]) < MIN_ANNOTATORS),
    ("actor_unattributable", lambda c: c["actor"] in UNATTRIBUTABLE_ACTORS),
)

# The gaps the schema itself reports; each one is a sentence a reviewer can act on.
GAP_CODES = {
    "moment_ledger_not_exported": "no video_face_evidence rows reached the export",
    "moment_identity_claims_not_exported": "no identity claim bound to a moment was available",
    "identity_not_bound_to_a_face_and_time": "no claim names a performer for one stored moment, "
                                             "so no identity ever reaches a face and a time",
    "identity_link_provenance_not_exported": "performer_identity_links contributed no row",
    "identity_link_second_reviewer_absent": "every exported identity link names one reviewer, "
                                            "while the harness requires two attributable people",
    "ledger_face_count_not_recorded": "the ledger stores no per-moment face count",
    "reference_bytes_not_exported": "gallery digests are missing, so leakage stays unexercised",
    "cover_bytes_not_exported": "cover digests are missing, so cover leakage stays unexercised",
    "stream_truncated": "a stream hit its row cap, so the export is a sample and not a census",
}

# --------------------------------------------------------------------------- sql
# Every statement is a plain read. The guard in ReadOnlyDB.query rejects anything else,
# and the test suite checks these constants so a new column cannot add a write path.
Q_UNITS = (
    "SELECT v.id AS video_id FROM videos v"
    " WHERE EXISTS (SELECT 1 FROM video_face_evidence e WHERE e.video_id = v.id)"
    " ORDER BY v.id LIMIT %s"
)
Q_OBSERVATIONS = (
    "SELECT job_id, video_id, run_number, moment_ordinal, timestamp_seconds, image_sha256,"
    " model_version, created_at FROM video_face_evidence"
    " ORDER BY job_id, run_number, moment_ordinal LIMIT %s"
)
Q_GALLERY = (
    "SELECT performer_id, content_sha256, source_image_key, face_count, active"
    " FROM performer_reference_images WHERE content_sha256 IS NOT NULL"
    " ORDER BY performer_id, source_image_key LIMIT %s"
)
Q_COVERS = (
    "SELECT video_id, artwork_sha256 FROM synced_files"
    " WHERE artwork_sha256 IS NOT NULL AND video_id IS NOT NULL"
    " ORDER BY video_id, artwork_sha256 LIMIT %s"
)
Q_LINKS = (
    "SELECT left_performer_id, right_performer_id, evidence_kind, polarity, status,"
    " origin_table, actor, confirmed_at FROM performer_identity_links"
    " ORDER BY link_id LIMIT %s"
)
# Candidate identity records: counted and classified, never copied out.
Q_CANDIDATE_PROPOSALS = (
    "SELECT source, status, decided_by, decision_job_id FROM video_cast_proposals"
    " WHERE performer_id IS NOT NULL ORDER BY proposal_id LIMIT %s"
)
Q_CANDIDATE_DECISIONS = (
    "SELECT level, reason, auto_gate FROM video_face_decisions"
    " WHERE performer_id IS NOT NULL ORDER BY job_id LIMIT %s"
)
Q_CANDIDATE_AUDIT = (
    "SELECT mode, outcome, decided_by FROM face_cast_decisions_audit"
    " ORDER BY decision_id LIMIT %s"
)
# Can any stored row bind an identity to one instant of one film? The answer comes from the
# live catalog, not from a comment: a table would need both a person column and a moment
# column. Schema 60 has no such table, which is what the count below proves or refutes.
Q_MOMENT_BOUND_CLAIMS = (
    "SELECT count(DISTINCT table_name) AS n FROM information_schema.columns"
    " WHERE table_schema = current_schema()"
    " AND table_name IN (SELECT table_name FROM information_schema.columns"
    " WHERE table_schema = current_schema() AND column_name IN ('performer_id','person_id'))"
    " AND column_name IN ('moment_ordinal','timestamp_seconds')"
)
# Same question for the face count: does the ledger row itself have a column for it?
Q_LEDGER_FACE_COLUMNS = (
    "SELECT count(*) AS n FROM information_schema.columns"
    " WHERE table_schema = current_schema() AND table_name = 'video_face_evidence'"
    " AND column_name IN ('face_count','faces','detector_faces','faces_usable')"
)

STATEMENTS = {
    "units": Q_UNITS, "observations": Q_OBSERVATIONS, "gallery": Q_GALLERY,
    "covers": Q_COVERS, "links": Q_LINKS, "candidate_proposals": Q_CANDIDATE_PROPOSALS,
    "candidate_decisions": Q_CANDIDATE_DECISIONS, "candidate_audit": Q_CANDIDATE_AUDIT,
    "moment_bound_claims": Q_MOMENT_BOUND_CLAIMS, "ledger_face_columns": Q_LEDGER_FACE_COLUMNS,
}


# --------------------------------------------------------------------------- keys
class Vault:
    """Salted references for raw ids, plus the promise that the raw ids stay out."""

    def __init__(self, salt: bytes) -> None:
        self.salt = salt
        self.raw: set = set()
        self.seen: dict = {}

    def ref(self, kind: str, value, digits: int = REF_DIGITS) -> str:
        text = "" if value is None else str(value)
        if not text:
            return ""
        self.raw.add(text)
        name = "%s-%s" % (kind, hmac.new(self.salt, text.encode("utf-8"),
                                         hashlib.sha256).hexdigest()[:digits])
        self.seen.setdefault((kind, text), name)
        return name

    def digest(self, sha) -> str:
        """A short content reference: the digest is public metadata, the bytes are not."""
        text = str(sha or "").strip().lower()
        if len(text) == 64:
            self.raw.add(text)
            return text[:DIGEST_HEX]
        return self.ref("d", text) if text else ""

    def leaks(self, text: str) -> list:
        hits = sorted(value for value in self.raw if len(value) >= 6 and value in text)
        return hits[:10]


FINDINGS = (
    (re.compile(r"\b[0-9a-f]{40,}\b", re.I), "full_digest"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "email"),
    (re.compile(r"(?i)(api[_-]?key|secret|password|passwd|token)\s*[:=]\s*\S"), "secret_like"),
    (re.compile(r"(?:postgres|postgresql|mysql)://\S+"), "dsn"),
    (re.compile(r"[\s\"'=(]/(?:home|var|etc|srv|opt|mnt|media)/[\w./-]+"), "absolute_path"),
    (re.compile(r"\b(?:telegram|stashdb|theporndb|fansdb)[-:][0-9A-Za-z_-]{4,}\b", re.I),
     "source_identifier"),
)


def privacy_scan(text: str) -> list:
    hits = []
    for pattern, name in FINDINGS:
        for match in pattern.finditer(text):
            hits.append({"rule": name, "line": text[: match.start()].count("\n") + 1})
    return hits[:20]


def fingerprint(value) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


def epoch(value) -> float | None:
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return round(stamp.timestamp(), 3)
    return None


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def jsonl(rows) -> str:
    return "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)


# --------------------------------------------------------------------------- db
class ExportError(RuntimeError):
    """The export cannot be produced under its own rules."""


SELECT_ONLY = re.compile(r"^\s*(select|with)\b", re.I)


class ReadOnlyDB:
    """One verified READ ONLY transaction; the session can only ever read."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self.reads = 0
        self.statements = []

    @classmethod
    def open(cls, dsn: str, timeout_ms: int = 5000) -> "ReadOnlyDB":
        if not dsn:
            raise ExportError("no database url given")
        import psycopg  # only the live path needs a driver

        options = (" -c default_transaction_read_only=on"
                   " -c statement_timeout=%d -c lock_timeout=1000"
                   " -c idle_in_transaction_session_timeout=%d" % (timeout_ms, timeout_ms * 2))
        try:
            conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5,
                                   application_name=APP_NAME, options=options.strip())
        except Exception as exc:  # a refused connection is an answer, not a stack trace
            raise ExportError("cannot connect: %s" % type(exc).__name__) from exc
        session = cls(conn)
        try:
            session.begin()
        except Exception:
            conn.close()
            raise
        return session

    def begin(self) -> None:
        self.conn.execute("BEGIN READ ONLY")
        row = self.conn.execute("SHOW transaction_read_only").fetchone()
        flag = str(row[0]).lower() if row else ""
        if flag not in ("on", "true", "1", "yes"):
            raise ExportError("session is not read only (%s)" % flag or "unknown")
        self.statements.append("BEGIN READ ONLY")

    def query(self, sql: str, params=None) -> list:
        if not SELECT_ONLY.match(sql) or ";" in sql:
            raise ExportError("refusing a non-read statement")
        self.statements.append(sql)
        cur = self.conn.execute(sql, tuple(params or ()))
        cols = [d.name for d in cur.description or ()]
        self.reads += 1
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def close(self) -> None:
        try:
            self.conn.execute("ROLLBACK")
        finally:
            self.conn.close()


def fetch_capped(db, key: str, limit: int) -> tuple:
    """Ask for one row more than we keep, so a cut is a reported fact."""
    rows = db.query(STATEMENTS[key], (limit + 1,))
    truncated = len(rows) > limit
    return rows[:limit], truncated


# --------------------------------------------------------------------------- rows
def observation_rows(db, vault, facts, limit) -> dict:
    rows, truncated = fetch_capped(db, "observations", limit)
    out, skipped = [], collections.Counter()
    for row in rows:
        ordinal = int(row.get("moment_ordinal") or 0)
        if not 0 <= ordinal <= MAX_MOMENTS_PER_RUN:
            skipped["malformed_ordinal"] += 1
            continue
        stamp = row.get("timestamp_seconds")
        if ordinal >= 1 and stamp is None:
            skipped["no_timestamp"] += 1
            continue
        crop = vault.digest(row.get("image_sha256"))
        job_ref, unit_ref = vault.ref("j", row.get("job_id")), vault.ref("u", row.get("video_id"))
        run = int(row.get("run_number") or 1)
        fact = facts.get((job_ref, run, ordinal))
        out.append({
            "unit_ref": unit_ref, "job_ref": job_ref, "run_number": run,
            "moment_ordinal": ordinal,
            "timestamp_seconds": None if stamp is None else round(float(stamp), 3),
            "crop_ref": crop or None,
            "face_count": None if fact is None else int(fact),
            "face_count_source": None if fact is None else "supplement",
            "material_ref": vault.ref("m", row.get("image_sha256")) or None,
            "written_at": epoch(row.get("created_at")),
            "ledger_source": "video_face_evidence",
            "model_version": str(row.get("model_version") or "") or None,
        })
    return {"rows": out, "truncated": truncated, "skipped": dict(skipped)}


def gallery_rows(db, vault, limit) -> dict:
    rows, truncated = fetch_capped(db, "gallery", limit)
    out, skipped = [], collections.Counter()
    for row in rows:
        if not row.get("active", True):
            skipped["inactive_binding"] += 1
            continue
        photo = vault.digest(row.get("content_sha256"))
        if not photo:
            skipped["missing_digest"] += 1
            continue
        out.append({"person_ref": vault.ref("p", row.get("performer_id")),
                    "photo_ref": photo,
                    "material_ref": vault.ref("m", row.get("content_sha256")),
                    "face_count": row.get("face_count"),
                    "image_ref": vault.ref("i", row.get("source_image_key"))})
    return {"rows": out, "truncated": truncated, "skipped": dict(skipped)}


def cover_rows(db, vault, limit) -> dict:
    rows, truncated = fetch_capped(db, "covers", limit)
    out, skipped = [], collections.Counter()
    for row in rows:
        digest = vault.digest(row.get("artwork_sha256"))
        if not digest:
            skipped["missing_digest"] += 1
            continue
        out.append({"digest": digest, "material_ref": vault.ref("m", row.get("artwork_sha256")),
                    "unit_ref": vault.ref("u", row.get("video_id"))})
    return {"rows": out, "truncated": truncated, "skipped": dict(skipped)}


def link_rows(db, vault, limit, reviewers=None) -> dict:
    rows, truncated = fetch_capped(db, "links", limit)
    reviewers = reviewers or {}
    out, skipped = [], collections.Counter()
    for row in rows:
        polarity = str(row.get("polarity") or "").lower()
        origin = str(row.get("evidence_kind") or "").lower()
        if polarity != "supports":
            skipped["contradicts_not_exported"] += 1
            continue
        status = str(row.get("status") or "").lower()
        if status == "retracted":
            skipped["retracted_kept_as_retracted"] += 1
        actor = str(row.get("actor") or "").strip().lower()
        stored = [] if actor in UNATTRIBUTABLE_ACTORS else [vault.ref("a", actor)]
        record = {
            "origin": origin,
            # `verified` and `status` stay exactly as the row says: a reviewer file can add
            # names to an assertion, it can never confirm one the database left proposed.
            "verified": bool(status == "confirmed" and row.get("confirmed_at") is not None),
            "status": status or "proposed",
            "link_ref": None,
            "trusted": origin in TRUSTED_LINK_ORIGINS and origin not in MODEL_LINK_ORIGINS,
        }
        sides = [vault.ref("p", row.get(side))
                 for side in ("left_performer_id", "right_performer_id")]
        extra = reviewers.get(pair_key(*sides))
        joined = sorted(set(stored) | set(extra or ()))
        for person in sides:
            if not person:
                continue
            out.append(dict(record, person_ref=person, annotators=joined,
                            **({"annotators_source": "supplement"} if extra else {})))
        if not origin:
            skipped["origin_missing"] += 1
    return {"rows": out, "truncated": truncated, "skipped": dict(skipped)}


def candidate_scan(db, limit) -> dict:
    """Identity records the schema really has: how many, and why none may be a label."""
    counts = collections.Counter()
    truncated = {}
    for key, reason in (("candidate_proposals", "from_scene_cast"),
                        ("candidate_decisions", "from_model_output"),
                        ("candidate_audit", "cast_action_not_bound_to_moment")):
        rows, cut = fetch_capped(db, key, limit)
        truncated[key] = bool(cut)
        counts[reason] += len(rows)
        for row in rows:
            source = str((row or {}).get("source") or (row or {}).get("outcome") or "").lower()
            if source in MODEL_SOURCES or "model" in source:
                counts["%s_model_flavoured" % reason] += 1
    bound = db.query(STATEMENTS["moment_bound_claims"])
    moment_bound = int((bound[0].get("n") if bound else 0) or 0)
    face = db.query(STATEMENTS["ledger_face_columns"])
    ledger_face_columns = int((face[0].get("n") if face else 0) or 0)
    counts["tables_binding_identity_to_a_moment"] = moment_bound
    counts["ledger_face_count_columns"] = ledger_face_columns
    return {"counts": dict(counts), "truncated": truncated, "moment_bound": moment_bound,
            "ledger_face_columns": ledger_face_columns}


# --------------------------------------------------------------------------- supplement
def pair_key(left, right) -> tuple:
    """One link, whichever side a reviewer file happened to name first."""
    return tuple(sorted((left or "", right or "")))


def read_jsonl_rows(path: Path) -> list:
    if not path.is_file():
        return []
    out = []
    for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            out.append({"_malformed_line": number})
            continue
        out.append(row if isinstance(row, dict) else {"_malformed_line": number})
    return out


def moment_facts(path: Path, vault: Vault) -> dict:
    """Per-moment face counts a reviewer measured; the ledger does not store them."""
    facts, rejected = {}, collections.Counter()
    for row in read_jsonl_rows(path):
        if "_malformed_line" in row:
            rejected["malformed_row"] += 1
            continue
        job, ordinal, count = row.get("job_id"), row.get("moment_ordinal"), row.get("face_count")
        if not job or ordinal is None or count is None:
            rejected["row_missing_keys"] += 1
            continue
        if not 1 <= int(ordinal) <= MAX_MOMENTS_PER_RUN or int(count) < 0:
            rejected["outside_storage_domain"] += 1
            continue
        facts[(vault.ref("j", job), int(row.get("run_number") or 1), int(ordinal))] = int(count)
    return {"facts": facts, "rejected": dict(rejected)}


def link_reviewers(path: Path, vault: Vault) -> dict:
    """Extra reviewers for a stored identity link.

    ``performer_identity_links`` has one ``actor`` column, so the database can only ever
    name one human per assertion while the harness asks for two attributable people. A
    reviewer recorded elsewhere enters through this file, is refused unless attributable and
    human-sourced, and is dropped when no exported link carries that pair: a link the
    database does not hold is never created here.
    """
    grouped, rejected = collections.defaultdict(set), collections.Counter()
    for row in read_jsonl_rows(path):
        if "_malformed_line" in row:
            rejected["malformed_row"] += 1
            continue
        left, right = row.get("left_performer_id"), row.get("right_performer_id")
        if not left or not right:
            rejected["row_missing_keys"] += 1
            continue
        named = sorted({str(a).strip().lower() for a in (row.get("reviewers") or ())
                        if str(a).strip()})
        if len(named) < MIN_ANNOTATORS or any(a in UNATTRIBUTABLE_ACTORS for a in named):
            rejected["reviewer_unattributable"] += 1
            continue
        provenance = str(row.get("provenance") or "").strip().lower()
        if provenance not in ALLOWED_PROVENANCE or any(
                bad in provenance for bad in FORBIDDEN_DERIVATION):
            rejected["reviewer_provenance_rejected"] += 1
            continue
        grouped[pair_key(vault.ref("p", left), vault.ref("p", right))].update(
            vault.ref("a", a) for a in named)
    return {"pairs": {key: sorted(value) for key, value in grouped.items()},
            "rejected": dict(rejected)}


def _claim_view(row: dict) -> dict:
    """The claim as the rules see it: lower-cased vocabularies, deduplicated annotators."""
    return {"provenance": str(row.get("provenance") or "").strip().lower(),
            "source": str(row.get("source") or "").strip().lower(),
            "actor": str(row.get("actor") or "").strip().lower(),
            "annotators": sorted({str(a).strip() for a in (row.get("annotators") or ())
                                  if str(a).strip()}),
            "blind": row.get("blind"), "verified": row.get("verified")}


def _claim_rejection(view: dict) -> str:
    for code, test in CLAIM_REJECTIONS:
        if test(view):
            return code
    return ""


def supplement_claims(path: Path, vault: Vault, observations) -> dict:
    """Moment-bound human claims, validated before a single one is written out."""
    index = collections.defaultdict(list)
    for row in observations:
        index[(row["job_ref"], row["run_number"])].append(row)
    out, rejected = [], collections.Counter()
    for row in read_jsonl_rows(path):
        if "_malformed_line" in row:
            rejected["malformed_row"] += 1
            continue
        view = _claim_view(row)
        code = _claim_rejection(view)
        if code:
            rejected[code] += 1
            continue
        job_ref = vault.ref("j", row.get("job_id"))
        run = int(row.get("run_number") or 0)
        moment = _bind_moment(index.get((job_ref, run)) or [],
                              row.get("moment_ordinal"), row.get("timestamp_seconds"))
        if moment is None:
            unbound = row.get("moment_ordinal") is None and row.get("timestamp_seconds") is None
            rejected["claim_not_bound_to_moment" if unbound
                     else "claim_bound_to_other_moment"] += 1
            continue
        out.append({
            "unit_ref": vault.ref("u", row.get("video_id")) or moment["unit_ref"],
            "job_ref": job_ref, "run_number": run,
            "moment_ordinal": moment["moment_ordinal"],
            "timestamp_seconds": moment["timestamp_seconds"],
            "person_ref": vault.ref("p", row.get("performer_id")),
            "provenance": view["provenance"], "source": view["source"],
            "verified": True, "blind": True,
            "annotators": [vault.ref("a", a) for a in view["annotators"]],
            "actor": vault.ref("a", view["actor"]),
            "claim_origin": "supplement",
        })
    return {"rows": out, "rejected": dict(rejected)}


def _bind_moment(rows, ordinal, stamp):
    """The claim must point at a stored moment, by ordinal or by the same instant."""
    if not rows:
        return None
    if ordinal is not None:
        for row in rows:
            if row["moment_ordinal"] == int(ordinal) and row["moment_ordinal"] >= 1:
                return row
        return None
    if stamp is None:
        return None
    wanted = round(float(stamp), 3)
    for row in rows:
        if row["timestamp_seconds"] is not None and round(float(row["timestamp_seconds"]), 3) \
                == wanted:
            return row
    return None


# --------------------------------------------------------------------------- gaps
def build_gaps(streams, claims, links, candidate, gaps_requested) -> dict:
    """What the export could not provide, as a code a reviewer can grep plus one sentence."""
    gaps = {}
    gaps["observations"] = {"rows": len(streams["observations"]["rows"]),
                           "status": "available" if streams["observations"]["rows"] else "empty"}
    if not streams["observations"]["rows"]:
        _block(gaps["observations"], "moment_ledger_not_exported")
    gaps["claims"] = {
        "rows": len(claims["rows"]),
        "rejected": claims["rejected"],
        "schema_candidates": candidate["counts"],
        "status": ("available" if claims["rows"] else
                   ("empty" if candidate["moment_bound"] else "missing_source")),
    }
    if not claims["rows"]:
        _block(gaps["claims"], "identity_not_bound_to_a_face_and_time")
        gaps["claims"]["related_blockers"] = ["moment_identity_claims_not_exported"]
    two_reviewers = sum(1 for row in links["rows"]
                        if len(row.get("annotators") or ()) >= MIN_ANNOTATORS)
    gaps["links"] = {"rows": len(links["rows"]), "skipped": links["skipped"],
                     "records_with_two_reviewers": two_reviewers,
                     "status": "available" if links["rows"] else "empty"}
    if not links["rows"]:
        _block(gaps["links"], "identity_link_provenance_not_exported")
    elif not two_reviewers:
        _block(gaps["links"], "identity_link_second_reviewer_absent")
    face_counts = sum(1 for row in streams["observations"]["rows"]
                      if row.get("face_count") is not None)
    ledger_face = bool(candidate.get("ledger_face_columns"))
    gaps["face_count"] = {
        "ledger_stores_face_count": ledger_face, "rows_with_count": face_counts,
        "status": ("available" if face_counts else
                   ("empty" if ledger_face else "not_recorded_in_schema")),
    }
    if not face_counts:
        _block(gaps["face_count"], "ledger_face_count_not_recorded")
    for name, code in (("gallery", "reference_bytes_not_exported"),
                       ("covers", "cover_bytes_not_exported")):
        rows = streams[name]["rows"]
        gaps[name] = {"rows": len(rows), "skipped": streams[name]["skipped"],
                      "status": "available" if rows else "empty"}
        if not rows:
            _block(gaps[name], code)
    cut = [name for name, stream in streams.items() if stream.get("truncated")]
    if cut:
        gaps["truncation"] = {"streams": sorted(cut)}
        _block(gaps["truncation"], "stream_truncated")
    for code in gaps_requested:
        gaps.setdefault(code, _block({"status": "requested"}, code))
    return gaps


def _block(gap: dict, code: str) -> dict:
    gap["blocker"] = code
    gap["detail"] = GAP_CODES.get(code, code)
    return gap


# --------------------------------------------------------------------------- export
def run_export(db, opts, vault) -> dict:
    units, units_cut = fetch_capped(db, "units", opts.limit)
    facts = {"facts": {}, "rejected": {}}
    reviewers = {"pairs": {}, "rejected": {}}
    if opts.supplement:
        facts = moment_facts(Path(opts.supplement) / "moment_facts.jsonl", vault)
        reviewers = link_reviewers(Path(opts.supplement) / "link_reviewers.jsonl", vault)
    observations = observation_rows(db, vault, facts["facts"], opts.limit)
    streams = {
        "observations": observations,
        "gallery": gallery_rows(db, vault, opts.limit),
        "covers": cover_rows(db, vault, opts.limit),
        "links": link_rows(db, vault, opts.limit, reviewers["pairs"]),
    }
    candidate = candidate_scan(db, opts.limit)
    claims = {"rows": [], "rejected": {}}
    if opts.supplement:
        claims = supplement_claims(Path(opts.supplement) / "moment_claims.jsonl", vault,
                                   observations["rows"])
    manifest = [{"unit_ref": vault.ref("u", row.get("video_id")),
                 "role": "in_scope", "has_ledger": any(
                     r["unit_ref"] == vault.ref("u", row.get("video_id"))
                     for r in observations["rows"])}
                for row in units]
    gaps = build_gaps(streams, claims, streams["links"], candidate, [])
    payload = {
        "run_id": opts.run_id, "tool": TOOL, "base": opts.base,
        "data_class": "synthetic" if opts.synthetic else "unknown",
        "unit_count": len(manifest), "units_truncated": bool(units_cut),
        "streams": {name: {"rows": len(streams[name]["rows"]),
                           "truncated": bool(streams[name].get("truncated")),
                           "skipped": streams[name]["skipped"],
                           "source": "db:" + {"observations": "video_face_evidence",
                                              "gallery": "performer_reference_images",
                                              "covers": "synced_files",
                                              "links": "performer_identity_links"}[name]}
                    for name in streams},
        "claims": {"rows": len(claims["rows"]), "rejected": claims["rejected"],
                   "source": "supplement" if opts.supplement else "none"},
        "moment_facts": {"rows": len(facts["facts"]), "rejected": facts["rejected"],
                         "source": "supplement" if opts.supplement else "none"},
        "link_reviewers": {"pairs": len(reviewers["pairs"]), "rejected": reviewers["rejected"],
                           "source": "supplement" if opts.supplement else "none"},
        "candidate_scan": candidate,
        "gaps": gaps,
        "read_only": {"transaction": "BEGIN READ ONLY", "verified": True,
                      "queries": db.reads, "commit": False,
                      "rollback": "ROLLBACK"},
        "provenance": {
            "salt_fingerprint": fingerprint(vault.salt.decode("utf-8", "replace")),
            "dsn_fingerprint": fingerprint(opts.database_url) if opts.database_url else None,
            "limit_per_stream": opts.limit,
            "supplement": bool(opts.supplement),
        },
    }
    return {"payload": payload, "manifest": manifest, "claims": claims,
            "streams": streams, "gaps": gaps, "candidate_scan": candidate}


def write_export(out_dir: Path, result, opts) -> dict:
    run_root = out_dir / opts.run_id
    files = {
        "manifest.jsonl": jsonl(result["manifest"]),
        "observations.jsonl": jsonl(result["streams"]["observations"]["rows"]),
        "claims.jsonl": jsonl(result["claims"]["rows"]),
        "links.json": json.dumps({"links": result["streams"]["links"]["rows"],
                                  "run_id": opts.run_id}, sort_keys=True, indent=1) + "\n",
        "gallery.jsonl": jsonl(result["streams"]["gallery"]["rows"]),
        "covers.jsonl": jsonl(result["streams"]["covers"]["rows"]),
        "gaps.json": json.dumps(result["gaps"], sort_keys=True, indent=1) + "\n",
        "export-manifest.json": json.dumps(result["payload"], sort_keys=True, indent=1) + "\n",
    }
    text = "".join(files.values())
    findings = privacy_scan(text)
    leaked = result["vault"].leaks(text)
    if findings or leaked:
        return {"written": False, "findings": findings, "raw_leaks": leaked}
    for name, body in files.items():
        write_private(run_root / name, body)
    write_private(run_root / "privacy-scan.json", json.dumps(
        {"scanned": sorted(files), "findings": findings, "raw_identifier_hits": leaked,
         "fail_closed": True}, sort_keys=True) + "\n")
    return {"written": True, "findings": [], "raw_leaks": [], "out": str(run_root.relative_to(out_dir)),
            "files": sorted(files)}


def cmd_export(args) -> int:
    if not args.salt:
        print(json.dumps({"error": "salt_required", "hint": "--salt FILE with an HMAC key"}))
        return EXIT_USAGE
    salt_path = Path(args.salt)
    if not salt_path.is_file():
        print(json.dumps({"error": "salt_missing", "hint": str(salt_path.name)}))
        return EXIT_USAGE
    out_dir = Path(args.out).resolve()
    run_root = out_dir / args.run_id
    try:
        run_root.relative_to(out_dir)
    except ValueError:
        print(json.dumps({"error": "run_id_escapes_output_directory"}))
        return EXIT_USAGE
    if args.dry_run:
        print(json.dumps({"dry_run": True, "run_id": args.run_id,
                          "statements": [STATEMENTS[key] for key in sorted(STATEMENTS)],
                          "streams": sorted(STATEMENTS), "database_touched": False,
                          "files_written": False}, indent=1, sort_keys=True))
        return EXIT_OK
    vault = Vault(salt_path.read_bytes())
    if not vault.salt:
        print(json.dumps({"error": "salt_empty"}))
        return EXIT_USAGE
    injected = getattr(args, "db", None)
    db = ReadOnlyDB.open(args.database_url, args.timeout_ms) if injected is None else injected
    owns_db = injected is None
    try:
        result = run_export(db, args, vault)
    finally:
        if owns_db:
            db.close()
    result["vault"] = vault
    written = write_export(out_dir, result, args)
    summary = {
        "run_id": args.run_id, "written": written["written"], "out": written.get("out"),
        "data_class": result["payload"]["data_class"],
        "units": result["payload"]["unit_count"],
        "observations": result["streams"]["observations"]["rows"].__len__(),
        "claims": len(result["claims"]["rows"]), "claims_rejected": result["claims"]["rejected"],
        "links": len(result["streams"]["links"]["rows"]),
        "gallery": len(result["streams"]["gallery"]["rows"]),
        "covers": len(result["streams"]["covers"]["rows"]),
        "gap_codes": sorted({gaps["blocker"] for gaps in result["gaps"].values()
                             if isinstance(gaps, dict) and gaps.get("blocker")}),
        "privacy_findings": written["findings"], "raw_identifier_hits": written["raw_leaks"],
        "read_only_queries": db.reads, "commit": False,
    }
    print(json.dumps(summary, indent=1, sort_keys=True))
    blocked = bool(written.get("raw_leaks")) or not written["written"]
    if blocked:
        return EXIT_REFUSED
    if args.fail_closed and any("blocker" in result["gaps"].get(name, {})
                                for name in ("observations", "claims", "links")):
        return EXIT_GAPS
    return EXIT_OK


# --------------------------------------------------------------------------- self-test
class FakeDB:
    """Duck-typed stand-in for ReadOnlyDB: canned rows, no socket, no driver."""

    def __init__(self, tables=None) -> None:
        self.tables = tables or {}
        self.statements = []
        self.reads = 0

    def query(self, sql, params=None) -> list:
        if not SELECT_ONLY.match(sql) or ";" in sql:
            raise ExportError("refusing a non-read statement")
        self.statements.append(sql)
        self.reads += 1
        for key, statement in STATEMENTS.items():
            if statement == sql:
                rows = list(self.tables.get(key, ()))
                cap = (params or (len(rows),))[0]
                return rows[:cap]
        raise ExportError("unexpected statement")

    def close(self) -> None:
        self.reads += 0


class Opts:
    def __init__(self, **over):
        self.__dict__.setdefault("run_id", "selftest")
        self.__dict__.setdefault("base", BASE)
        self.__dict__.setdefault("out", "var/evidence-r2-2712")
        self.__dict__.setdefault("limit", DEFAULT_LIMIT)
        self.__dict__.setdefault("supplement", None)
        self.__dict__.setdefault("synthetic", True)
        self.__dict__.setdefault("fail_closed", False)
        self.__dict__.setdefault("dry_run", False)
        self.__dict__.setdefault("database_url", "")
        self.__dict__.setdefault("timeout_ms", 5000)
        self.__dict__.setdefault("salt", "")
        self.__dict__.setdefault("db", None)
        self.__dict__.update(over)


def fake_tables(moment_rows=None, links=None, gallery=None, covers=None, units=None,
                proposals=None, decisions=None, audit=None, bound=0, ledger_face=0):
    return {
        "units": units if units is not None else [{"video_id": "vid-1"}],
        "observations": moment_rows if moment_rows is not None else [
            {"job_id": "job-1", "video_id": "vid-1", "run_number": 1, "moment_ordinal": 0,
             "timestamp_seconds": None, "image_sha256": None, "model_version": None,
             "created_at": datetime(2026, 12, 27, tzinfo=timezone.utc)},
            {"job_id": "job-1", "video_id": "vid-1", "run_number": 1, "moment_ordinal": 1,
             "timestamp_seconds": 31.0, "image_sha256": "c" * 64, "model_version": "mv",
             "created_at": datetime(2026, 12, 27, tzinfo=timezone.utc)},
            {"job_id": "job-1", "video_id": "vid-1", "run_number": 1, "moment_ordinal": 2,
             "timestamp_seconds": 77.0, "image_sha256": "d" * 64, "model_version": "mv",
             "created_at": datetime(2026, 12, 27, tzinfo=timezone.utc)},
        ],
        "gallery": gallery if gallery is not None else [
            {"performer_id": "stashdb:deadbeefcafe", "content_sha256": "e" * 64,
             "source_image_key": "f" * 64, "face_count": 1, "active": True}],
        "covers": covers if covers is not None else [
            {"video_id": "vid-1", "artwork_sha256": "a" * 64}],
        "links": links if links is not None else [
            {"left_performer_id": "stashdb:deadbeefcafe", "right_performer_id": "p2",
             "evidence_kind": "profile_backlink_id", "polarity": "supports",
             "status": "confirmed", "origin_table": "performer_photos",
             "actor": "operator.one@example.invalid", "confirmed_at": 1},
        ],
        "candidate_proposals": proposals or [{"source": "phash", "status": "approved",
                                              "decided_by": "shared",
                                              "decision_job_id": "job-1"}],
        "candidate_decisions": decisions or [{"level": "auto", "reason": "support",
                                              "auto_gate": "would_apply"}],
        "candidate_audit": audit or [{"mode": "auto", "outcome": "applied",
                                      "decided_by": "pipeline"}],
        "moment_bound_claims": [{"n": bound}],
        "ledger_face_columns": [{"n": ledger_face}],
    }


def write_supplement(dirn: Path, claims=(), facts=(), reviewers=()) -> str:
    dirn.mkdir(parents=True, exist_ok=True)
    write_private(dirn / "moment_claims.jsonl", jsonl(list(claims)))
    write_private(dirn / "moment_facts.jsonl", jsonl(list(facts)))
    write_private(dirn / "link_reviewers.jsonl", jsonl(list(reviewers)))
    return str(dirn)


class Contract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="evx-2712-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.salt = self.tmp / "salt.bin"
        write_private(self.salt, "s" * 32)
        self.salt.chmod(0o600)

    def tables(self, **over):
        return FakeDB(fake_tables(**over))

    def export(self, db=None, supplement=None, **over):
        opts = Opts(salt=str(self.salt), supplement=supplement, **over)
        vault = Vault(self.salt.read_bytes())
        result = run_export(db or self.tables(), opts, vault)
        result["vault"] = vault
        return result

    # -- read-only guarantee
    def test_every_statement_is_a_plain_read(self):
        for key, sql in STATEMENTS.items():
            self.assertTrue(SELECT_ONLY.match(sql), key)
            self.assertNotIn(";", sql, key)
            self.assertFalse(re.search(r"\b(insert|update|delete|truncate|alter|copy)\b",
                                       sql, re.I), key)

    def test_media_and_identity_columns_are_never_selected(self):
        joined = "\n".join(STATEMENTS.values())
        for column in FORBIDDEN_COLUMNS:
            self.assertNotIn(column, joined, column)

    def test_export_only_asks_the_database_to_read(self):
        db = self.tables()
        self.export(db=db)
        self.assertTrue(db.statements)
        self.assertTrue(all(SELECT_ONLY.match(sql) for sql in db.statements))

    # -- references
    def test_refs_are_stable_and_separated_by_kind(self):
        vault = Vault(b"0123456789abcdef" * 2)
        self.assertEqual(vault.ref("u", "vid-1"), vault.ref("u", "vid-1"))
        self.assertNotEqual(vault.ref("u", "vid-1"), vault.ref("j", "vid-1"))

    def test_raw_identifiers_never_reach_the_written_text(self):
        result = self.export()
        text = (json.dumps(result["payload"], sort_keys=True) + jsonl(result["manifest"])
                + jsonl(result["streams"]["observations"]["rows"])
                + jsonl(result["streams"]["gallery"]["rows"])
                + jsonl(result["streams"]["links"]["rows"]))
        self.assertEqual(result["vault"].leaks(text), [])
        self.assertEqual(privacy_scan(text), [])

    def test_the_vault_notices_a_planted_raw_identifier(self):
        result = self.export()
        probe = json.dumps(dict(result["payload"], planted="stashdb:deadbeefcafe"),
                           sort_keys=True)
        self.assertEqual(result["vault"].leaks(probe), ["stashdb:deadbeefcafe"])

    # -- claims and gaps
    def test_cast_and_model_records_are_never_exported_as_claims(self):
        result = self.export()
        self.assertEqual(result["claims"]["rows"], [])
        self.assertEqual(result["gaps"]["claims"]["status"], "missing_source")
        self.assertEqual(result["gaps"]["claims"]["blocker"],
                         "identity_not_bound_to_a_face_and_time")
        self.assertGreaterEqual(result["candidate_scan"]["counts"]["from_scene_cast"], 1)
        self.assertGreaterEqual(result["candidate_scan"]["counts"]["from_model_output"], 1)

    def test_face_count_is_reported_as_absent_from_the_schema(self):
        result = self.export()
        self.assertEqual(result["gaps"]["face_count"]["status"], "not_recorded_in_schema")
        self.assertFalse(result["candidate_scan"]["ledger_face_columns"])
        self.assertTrue(all(row["face_count"] is None
                            for row in result["streams"]["observations"]["rows"]))

    def test_the_absence_of_both_facts_is_read_from_the_catalog(self):
        # A schema that could hold the facts changes the wording; the tool does not repeat
        # one snapshot's shape as a permanent rule.
        result = self.export(db=self.tables(bound=1, ledger_face=1))
        self.assertTrue(result["candidate_scan"]["ledger_face_columns"])
        self.assertEqual(result["gaps"]["face_count"]["status"], "empty")
        self.assertEqual(result["gaps"]["claims"]["status"], "empty")
        self.assertNotEqual(result["gaps"]["claims"]["status"], "missing_source")

    def test_supplied_moment_claim_is_exported_with_refs(self):
        sup = write_supplement(self.tmp / "sup", claims=[{
            "video_id": "vid-1", "job_id": "job-1", "run_number": 1, "moment_ordinal": 1,
            "performer_id": "stashdb:deadbeefcafe", "provenance": "human_review",
            "source": "review_screen", "verified": True, "blind": True,
            "annotators": ["ann-1", "ann-2"], "actor": "ann-1"}])
        result = self.export(supplement=sup)
        self.assertEqual(len(result["claims"]["rows"]), 1)
        claim = result["claims"]["rows"][0]
        self.assertTrue(claim["person_ref"].startswith("p-"))
        self.assertEqual(claim["moment_ordinal"], 1)
        self.assertEqual(result["gaps"]["claims"]["status"], "available")

    def test_supplied_claim_pointing_at_another_moment_is_rejected(self):
        sup = write_supplement(self.tmp / "sup2", claims=[{
            "video_id": "vid-1", "job_id": "job-1", "run_number": 1, "moment_ordinal": 9,
            "performer_id": "p1", "provenance": "human_review", "source": "review_screen",
            "verified": True, "blind": True, "annotators": ["a1", "a2"], "actor": "a1"}])
        result = self.export(supplement=sup)
        self.assertEqual(result["claims"]["rows"], [])
        self.assertEqual(result["claims"]["rejected"]["claim_bound_to_other_moment"], 1)

    def test_anchored_supplement_sources_are_rejected_by_code(self):
        base = {"video_id": "vid-1", "job_id": "job-1", "run_number": 1, "moment_ordinal": 1,
                "performer_id": "p1", "provenance": "human_review", "verified": True,
                "blind": True, "annotators": ["a1", "a2"], "actor": "a1"}
        for source, code in (("declared_cast", "from_scene_cast"),
                             ("sface", "from_model_output"),
                             ("gallery_membership", "from_gallery_membership"),
                             ("sole_candidate", "from_sole_candidate")):
            sup = write_supplement(self.tmp / ("sup-" + code),
                                   claims=[dict(base, source=source)])
            result = self.export(supplement=sup)
            self.assertEqual(result["claims"]["rows"], [], source)
            self.assertEqual(result["claims"]["rejected"][code], 1, source)

    def test_unattributable_annotators_are_rejected(self):
        for over, code in (({"annotators": ["a1"]}, "single_annotator"),
                           ({"actor": "shared"}, "actor_unattributable"),
                           ({"blind": False}, "not_blind"),
                           ({"provenance": "model_review"}, "forbidden_derivation"),
                           ({"provenance": "operator_note"}, "provenance_not_human"),
                           ({"verified": False}, "claim_unverified"),
                           ({"provenance": ""}, "provenance_missing")):
            row = {"video_id": "vid-1", "job_id": "job-1", "run_number": 1, "moment_ordinal": 1,
                   "performer_id": "p1", "provenance": "human_review", "source": "review_screen",
                   "verified": True, "blind": True, "annotators": ["a1", "a2"], "actor": "a1"}
            sup = write_supplement(self.tmp / ("sup-x-" + code), claims=[dict(row, **over)])
            result = self.export(supplement=sup)
            self.assertEqual(result["claims"]["rows"], [], code)
            self.assertEqual(result["claims"]["rejected"][code], 1, code)

    def test_moment_facts_fill_the_face_count_and_say_where_from(self):
        sup = write_supplement(self.tmp / "sup-facts", facts=[
            {"job_id": "job-1", "run_number": 1, "moment_ordinal": 1, "face_count": 1},
            {"job_id": "job-9", "run_number": 1, "moment_ordinal": 1, "face_count": 1}])
        result = self.export(supplement=sup)
        rows = {row["moment_ordinal"]: row for row in result["streams"]["observations"]["rows"]}
        self.assertEqual(rows[1]["face_count"], 1)
        self.assertEqual(rows[1]["face_count_source"], "supplement")
        self.assertIsNone(rows[2]["face_count"])
        self.assertEqual(result["gaps"]["face_count"]["status"], "available")

    # -- streams
    def test_one_reviewer_per_link_is_reported_as_a_gap(self):
        # `performer_identity_links` has a single actor column, so this is the schema's own
        # limit stated as a code the harness agrees with - not a silent thinning.
        result = self.export()
        self.assertEqual(result["gaps"]["links"]["records_with_two_reviewers"], 0)
        self.assertEqual(result["gaps"]["links"]["blocker"],
                         "identity_link_second_reviewer_absent")
        self.assertEqual(result["gaps"]["links"]["status"], "available")

    def test_a_reviewer_file_adds_names_but_never_invents_a_link(self):
        sup = write_supplement(self.tmp / "sup-rev", reviewers=[
            {"left_performer_id": "stashdb:deadbeefcafe", "right_performer_id": "p2",
             "reviewers": ["rev-two", "rev-three"], "provenance": "human_review"},
            {"left_performer_id": "ghost-a", "right_performer_id": "ghost-b",
             "reviewers": ["rev-x", "rev-y"], "provenance": "human_review"}])
        result = self.export(supplement=sup)
        rows = result["streams"]["links"]["rows"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["annotators_source"] == "supplement" for row in rows))
        self.assertEqual(rows[0]["annotators"], rows[1]["annotators"])
        self.assertGreaterEqual(len(rows[0]["annotators"]), 3)  # stored actor + the two names
        self.assertTrue(all(ref.startswith("a-") for ref in rows[0]["annotators"]))
        self.assertEqual(result["payload"]["link_reviewers"]["pairs"], 2)
        self.assertEqual(result["gaps"]["links"].get("blocker"), None)
        # A reviewer file naming a pair the database does not hold cannot create it.
        self.assertEqual({row["origin"] for row in rows}, {"profile_backlink_id"})

    def test_model_flavoured_or_unnamed_reviewers_are_refused(self):
        base = {"left_performer_id": "stashdb:deadbeefcafe", "right_performer_id": "p2"}
        for over, code in (({"reviewers": ["shared", "rev-two"]}, "reviewer_unattributable"),
                           ({"reviewers": ["rev-one"]}, "reviewer_unattributable"),
                           ({"reviewers": ["rev-one", "rev-two"],
                             "provenance": "model_review"}, "reviewer_provenance_rejected"),
                           ({"reviewers": ["rev-one", "rev-two"],
                             "provenance": ""}, "reviewer_provenance_rejected")):
            sup = write_supplement(self.tmp / ("sup-rev-" + code + str(len(over))),
                                   reviewers=[dict(base, **over)])
            result = self.export(supplement=sup)
            self.assertEqual(result["payload"]["link_reviewers"]["rejected"].get(code), 1, over)
            self.assertEqual(result["gaps"]["links"]["blocker"],
                             "identity_link_second_reviewer_absent", over)

    def test_model_derived_link_is_exported_and_tagged_not_admitted(self):
        links = [{"left_performer_id": "p1", "right_performer_id": "p2",
                  "evidence_kind": "face_model", "polarity": "supports", "status": "confirmed",
                  "origin_table": "x", "actor": "a1", "confirmed_at": 1}]
        result = self.export(db=self.tables(links=links))
        rows = [row for row in result["streams"]["links"]["rows"] if row["person_ref"]]
        self.assertTrue(rows)
        self.assertFalse(rows[0]["trusted"])
        self.assertFalse(rows[0]["origin"] in TRUSTED_LINK_ORIGINS)

    def test_retracted_link_keeps_its_status(self):
        links = [{"left_performer_id": "p1", "right_performer_id": "p2",
                  "evidence_kind": "operator_decision", "polarity": "supports",
                  "status": "retracted", "origin_table": "x", "actor": "a1",
                  "confirmed_at": None}]
        result = self.export(db=self.tables(links=links))
        row = result["streams"]["links"]["rows"][0]
        self.assertEqual(row["status"], "retracted")
        self.assertFalse(row["verified"])

    def test_contradicts_links_are_left_out_and_counted(self):
        links = [{"left_performer_id": "p1", "right_performer_id": "p2",
                  "evidence_kind": "scene_co_credit", "polarity": "contradicts",
                  "status": "confirmed", "origin_table": "x", "actor": "a1", "confirmed_at": 1}]
        result = self.export(db=self.tables(links=links))
        self.assertEqual(result["streams"]["links"]["rows"], [])
        self.assertEqual(result["streams"]["links"]["skipped"]["contradicts_not_exported"], 1)

    def test_every_blocker_is_a_code_and_not_a_sentence(self):
        # The qualification tools list blockers as codes; a prose blocker cannot be grepped.
        result = self.export(db=self.tables(moment_rows=[], links=[], gallery=[], covers=[]))
        codes = [gap["blocker"] for gap in result["gaps"].values() if "blocker" in gap]
        self.assertTrue(codes)
        for code in codes:
            self.assertRegex(code, r"^[a-z0-9_]+$")
            self.assertIn(code, GAP_CODES)

    def test_truncation_is_reported_and_not_silent(self):
        rows = [{"job_id": "job-%d" % i, "video_id": "vid-1", "run_number": 1,
                 "moment_ordinal": 1, "timestamp_seconds": float(i + 1),
                 "image_sha256": "%064x" % i, "model_version": None,
                 "created_at": datetime(2026, 12, 27, tzinfo=timezone.utc)}
                for i in range(7)]
        result = self.export(db=self.tables(moment_rows=rows), limit=3)
        self.assertEqual(len(result["streams"]["observations"]["rows"]), 3)
        self.assertTrue(result["streams"]["observations"]["truncated"])
        self.assertIn("observations", result["gaps"]["truncation"]["streams"])

    def test_ledger_row_and_moment_row_both_survive_as_themselves(self):
        result = self.export()
        ordinals = [row["moment_ordinal"] for row in result["streams"]["observations"]["rows"]]
        self.assertEqual(ordinals, [0, 1, 2])

    def test_cover_and_gallery_digests_share_the_material_namespace(self):
        gallery = [{"performer_id": "p1", "content_sha256": "a" * 64,
                    "source_image_key": "f" * 64, "face_count": 1, "active": True}]
        covers = [{"video_id": "vid-1", "artwork_sha256": "a" * 64}]
        result = self.export(db=self.tables(gallery=gallery, covers=covers))
        self.assertEqual(result["streams"]["gallery"]["rows"][0]["material_ref"],
                         result["streams"]["covers"]["rows"][0]["material_ref"])
        self.assertEqual(result["streams"]["gallery"]["rows"][0]["photo_ref"],
                         result["streams"]["covers"]["rows"][0]["digest"])

    # -- files
    def test_written_files_are_privacy_clean_and_private(self):
        result = self.export()
        result["vault"] = Vault(self.salt.read_bytes())
        out = self.tmp / "out"
        written = write_export(out, dict(result, vault=result["vault"]),
                              Opts(run_id="run-1", salt=str(self.salt)))
        self.assertTrue(written["written"], written)
        for name in ("observations.jsonl", "claims.jsonl", "links.json", "gallery.jsonl",
                     "covers.jsonl", "manifest.jsonl", "gaps.json", "export-manifest.json"):
            path = out / "run-1" / name
            self.assertTrue(path.is_file(), name)
            self.assertEqual(oct(path.stat().st_mode)[-3:], "600", name)
            self.assertEqual(privacy_scan(path.read_text()), [], name)

    def test_write_refuses_a_planted_raw_identifier(self):
        result = self.export()
        out = self.tmp / "out2"
        result["payload"]["planted"] = "supersecretidentifier"
        result["vault"].raw.add("supersecretidentifier")
        written = write_export(out, result, Opts(run_id="refuse", salt=str(self.salt)))
        self.assertFalse(written["written"])
        self.assertEqual(written["raw_leaks"], ["supersecretidentifier"])
        self.assertFalse((out / "refuse" / "observations.jsonl").exists())

    def test_cli_dry_run_never_opens_a_connection(self):
        with redirect_stdout(io.StringIO()) as cap:
            code = cmd_export(Opts(dry_run=True, salt=str(self.salt), database_url=""))
        printed = json.loads(cap.getvalue())
        self.assertEqual(code, EXIT_OK)
        self.assertFalse(printed["database_touched"])
        self.assertFalse(printed["files_written"])

    def test_cli_refuses_without_a_salt(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_export(Opts(dry_run=True, salt="")), EXIT_USAGE)

    def test_cli_fail_closed_reports_missing_claims(self):
        opts = Opts(salt=str(self.salt), db=self.tables(), run_id="cli-1",
                    out=str(self.tmp / "cli"), fail_closed=True)
        with redirect_stdout(io.StringIO()) as cap:
            code = cmd_export(opts)
        self.assertEqual(code, EXIT_GAPS)
        self.assertIn("identity_not_bound_to_a_face_and_time",
                      json.loads(cap.getvalue())["gap_codes"])

    def test_cli_positive_path_writes_an_importable_export(self):
        sup = write_supplement(self.tmp / "sup-cli", claims=[{
            "video_id": "vid-1", "job_id": "job-1", "run_number": 1, "moment_ordinal": 2,
            "performer_id": "p1", "provenance": "human_review", "source": "review_screen",
            "verified": True, "blind": True, "annotators": ["a1", "a2"], "actor": "a1"}],
            facts=[{"job_id": "job-1", "run_number": 1, "moment_ordinal": 2, "face_count": 1}])
        opts = Opts(salt=str(self.salt), db=self.tables(bound=1), run_id="cli-2",
                    supplement=sup, out=str(self.tmp / "cli2"))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_export(opts), EXIT_OK)
        rows = read_jsonl_rows(self.tmp / "cli2" / "cli-2" / "claims.jsonl")
        self.assertEqual(len(rows), 1)

    def test_source_has_no_write_or_network_capability(self):
        src = Path(__file__).read_text()
        head = src.split("# --------------------------------------------------------------------------- db")[0]
        for module in ("import psycopg", "import socket", "import urllib", "import subprocess",
                       "import requests"):
            self.assertNotIn(module, head)
        imports = {m.group(1) for m in re.finditer(r"^import (\w+)", head, re.M)}
        self.assertTrue(imports <= ALLOWED_TOP_LEVEL, sorted(imports - ALLOWED_TOP_LEVEL))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=TOOL, description=__doc__.splitlines()[0])
    ap.add_argument("--database-url", default=os.getenv("EVIDENCE_EXPORT_DSN", ""),
                    help="DSN for a private, disposable database")
    ap.add_argument("--out", default="var/evidence-r2-2712")
    ap.add_argument("--run-id", default="evidence-r2-2712")
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--salt", help="HMAC key file for the pseudonyms (required)")
    ap.add_argument("--supplement", help="dir with moment_claims.jsonl / moment_facts.jsonl")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="row cap per stream")
    ap.add_argument("--timeout-ms", type=int, default=5000,
                    help="statement and idle timeout inside the read-only transaction")
    ap.add_argument("--synthetic", action="store_true", help="mark the run as fixtures")
    ap.add_argument("--fail-closed", action="store_true", help="exit 2 while gaps block")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, touch nothing")
    ap.add_argument("--self-test", action="store_true")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Contract)
        return 0 if unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful() else 1
    if not args.database_url and not args.dry_run:
        print(json.dumps({"error": "dsn_required", "hint": "--database-url or EVIDENCE_EXPORT_DSN",
                          "dry_run": "use --dry-run to see the plan without a database"}))
        return EXIT_USAGE
    return cmd_export(args)


if __name__ == "__main__":
    sys.exit(main())
