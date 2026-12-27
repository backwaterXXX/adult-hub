#!/usr/bin/env python3
"""Contract and PostgreSQL tests for the missing-evidence exporter.

EVERY ROW HERE IS INVENTED: the films, jobs, performers, digests and review claims are
fixtures under the ``er2712`` prefix, written into a disposable database. Nothing reads a
catalog film, a media file or a production deployment, and no real export is produced.

Two halves:

* :class:`ExportShapeTests` and :class:`ReadOnlySessionTests` hold the exporter to its own
  promises with a stand-in session - read-only statements, no media columns, the file
  layout ``raport-filmref-2712.md`` §5 documents, and the missing-linkage report;
* :class:`DatabaseExportTests` runs the same code against schema 60 through the production
  ledger writer, so the column names are the ones the migration really created.

Run: ``PYTHONPATH=. python3 -B -m unittest tests.test_evidence_export_2712``
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import evidence_export_2712 as ex
from tests import pg_helper

FILM = "telegram:-1007008009001:8101:1"
FILM_WITHOUT_LEDGER = "telegram:-1007008009001:8102:1"
JOB = "job-er2712-1"
RUN = "run-er2712-1"
PERSON = "stashdb:synthetic-er2712-one"
PERSON_TWO = "stashdb:synthetic-er2712-two"
NAME = "Synthetic Name Er2712"
SHA_ONE = "11" * 32
SHA_TWO = "22" * 32
SHA_GALLERY = "33" * 32
SHA_COVER = "44" * 32
SHA_KEY = "55" * 32   # source_image_key is a 64-hex column, like every digest here
MODEL = "synthetic_model_v1"

# The ids the exporter's own fixture tables carry, so a stand-in run needs no database.
FAKE_FILM = "vid-1"
FAKE_JOB = "job-1"
FAKE_PERSON = "stashdb:deadbeefcafe"

# raport-filmref-2712.md §5 and the loaders in tools/film_obs_qualification_2712.py: the
# keys the qualification tool reads, so an export it cannot parse is not an export.
CONTRACT = {
    "observations.jsonl": {"unit_ref", "job_ref", "run_number", "moment_ordinal",
                           "timestamp_seconds", "crop_ref", "face_count", "material_ref",
                           "written_at", "ledger_source"},
    "claims.jsonl": {"unit_ref", "job_ref", "run_number", "moment_ordinal",
                     "person_ref", "provenance", "source", "verified", "blind",
                     "annotators", "actor"},
    "gallery.jsonl": {"person_ref", "photo_ref", "material_ref"},
    "covers.jsonl": {"material_ref", "digest", "unit_ref"},
    "manifest.jsonl": {"unit_ref"},
}

# Raw values the fixtures stand in for. None may reach a written byte: they are names,
# provider keys, ids and full digests. ``MODEL`` is absent on purpose - the detector that
# wrote a row is provenance the report asks for, not an identity.
RAW_FIXTURES = (NAME, PERSON, PERSON_TWO, FILM, FILM_WITHOUT_LEDGER, JOB,
                "operator.one@example.invalid", "vid-1", "job-1", "job-9",
                SHA_ONE, SHA_TWO, SHA_GALLERY, SHA_COVER, "e" * 64, "a" * 64)


def rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def synthetic_claim(film=None, job=None, person=None, **over) -> dict:
    """A reviewer statement about one stored moment, with a name for each id namespace."""
    base = {"video_id": film or FAKE_FILM, "job_id": job or FAKE_JOB, "run_number": 1,
            "moment_ordinal": 1, "performer_id": person or FAKE_PERSON,
            "provenance": "human_review", "source": "review_screen", "verified": True,
            "blind": True, "annotators": ["ann-er-a", "ann-er-b"], "actor": "ann-er-a"}
    base.update(over)
    return base


def db_claim(**over) -> dict:
    return synthetic_claim(film=FILM, job=JOB, person=PERSON, **over)


class ExportShapeTests(unittest.TestCase):
    """The written files, against the format the qualification tool reads."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="evx-shape-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.salt = self.tmp / "salt.bin"
        self.salt.write_bytes(b"er2712-salt-0123456789abcdef" * 2)
        self.out = self.tmp / "out"

    def build(self, supplement=None, **tables) -> dict:
        db = ex.FakeDB(ex.fake_tables(**tables))
        vault = ex.Vault(self.salt.read_bytes())
        opts = ex.Opts(salt=str(self.salt), supplement=supplement, run_id="shape",
                       out=str(self.out), synthetic=True)
        result = ex.run_export(db, opts, vault)
        result["vault"] = vault
        written = ex.write_export(self.out, result, opts)
        self.assertTrue(written["written"], written)
        result["dir"] = self.out / "shape"
        return result

    def test_every_non_empty_stream_carries_the_documented_keys(self):
        result = self.build(supplement=ex.write_supplement(
            self.tmp / "sup-keys", claims=[synthetic_claim()],
            facts=[{"job_id": FAKE_JOB, "run_number": 1, "moment_ordinal": 1,
                    "face_count": 1}]))
        for name, keys in CONTRACT.items():
            body = rows(result["dir"] / name)
            self.assertTrue(body, name)
            for row in body:
                self.assertTrue(keys <= set(row), "%s: %s" % (name, sorted(keys - set(row))))

    def test_links_json_is_an_object_holding_the_link_records(self):
        payload = json.loads((self.build()["dir"] / "links.json").read_text())
        self.assertEqual(sorted(payload), ["links", "run_id"])
        self.assertTrue(payload["links"])
        for link in payload["links"]:
            self.assertTrue({"person_ref", "origin", "verified", "annotators", "status"}
                            <= set(link), sorted(link))

    def test_references_are_short_and_never_a_full_digest(self):
        result = self.build()
        obs = rows(result["dir"] / "observations.jsonl")
        self.assertEqual({len(row["crop_ref"]) for row in obs if row["crop_ref"]}, {12})
        self.assertEqual({len(row["material_ref"]) for row in obs if row["material_ref"]}, {12})
        self.assertEqual(len(rows(result["dir"] / "gallery.jsonl")[0]["photo_ref"]), 12)

    def test_no_name_provider_key_or_full_digest_survives_into_the_export(self):
        result = self.build()
        text = "".join(path.read_text() for path in sorted(result["dir"].iterdir()))
        for forbidden in RAW_FIXTURES:
            self.assertNotIn(forbidden, text)
        self.assertEqual(result["vault"].leaks(text), [])
        self.assertEqual(ex.privacy_scan(text), [])

    def test_pseudonyms_are_consistent_across_streams(self):
        sup = ex.write_supplement(
            self.tmp / "sup",
            claims=[synthetic_claim()],
            facts=[{"job_id": FAKE_JOB, "run_number": 1, "moment_ordinal": 1, "face_count": 1}])
        result = self.build(supplement=sup)
        claim = rows(result["dir"] / "claims.jsonl")[0]
        obs = {row["moment_ordinal"]: row
               for row in rows(result["dir"] / "observations.jsonl")}
        self.assertEqual(claim["job_ref"], obs[1]["job_ref"])
        self.assertEqual(claim["unit_ref"], obs[1]["unit_ref"])
        self.assertEqual(claim["person_ref"], rows(result["dir"] / "gallery.jsonl")[0]["person_ref"])
        self.assertEqual(obs[1]["face_count"], 1)
        self.assertEqual(obs[1]["face_count_source"], "supplement")

    def test_missing_linkage_is_reported_instead_of_invented(self):
        result = self.build()
        gaps = json.loads((result["dir"] / "gaps.json").read_text())
        self.assertEqual(gaps["claims"]["status"], "missing_source")
        self.assertEqual(gaps["claims"]["blocker"], "identity_not_bound_to_a_face_and_time")
        self.assertEqual(gaps["face_count"]["status"], "not_recorded_in_schema")
        self.assertEqual(rows(result["dir"] / "claims.jsonl"), [])
        # The cast, model and gallery records that exist are counted, never copied as labels.
        counts = gaps["claims"]["schema_candidates"]
        self.assertGreaterEqual(counts["from_scene_cast"], 1)
        self.assertGreaterEqual(counts["from_model_output"], 1)

    def test_one_reviewer_per_stored_link_is_a_reported_gap(self):
        # The link table has a single actor column, so the export says so instead of
        # letting a later gate pass on a provenance the schema cannot hold.
        result = self.build()
        gaps = json.loads((result["dir"] / "gaps.json").read_text())
        self.assertEqual(gaps["links"]["records_with_two_reviewers"], 0)
        self.assertEqual(gaps["links"]["blocker"], "identity_link_second_reviewer_absent")

    def test_a_reviewer_file_widens_the_record_and_stays_a_reference(self):
        sup = ex.write_supplement(
            self.tmp / "sup-rev",
            claims=[synthetic_claim()],
            facts=[{"job_id": FAKE_JOB, "run_number": 1, "moment_ordinal": 1, "face_count": 1}],
            reviewers=[{"left_performer_id": FAKE_PERSON, "right_performer_id": "p2",
                        "reviewers": ["rev-two", "rev-three"], "provenance": "human_review"}])
        result = self.build(supplement=sup)
        payload = json.loads((result["dir"] / "export-manifest.json").read_text())
        self.assertEqual(payload["link_reviewers"]["pairs"], 1)
        gaps = json.loads((result["dir"] / "gaps.json").read_text())
        self.assertNotIn("blocker", gaps["links"])
        links = json.loads((result["dir"] / "links.json").read_text())["links"]
        self.assertEqual(links[0]["annotators"], links[1]["annotators"])
        self.assertGreaterEqual(len(links[0]["annotators"]), 3)
        text = "".join(path.read_text() for path in sorted(result["dir"].iterdir()))
        for name in ("rev-two", "rev-three", "operator.one@example.invalid"):
            self.assertNotIn(name, text)

    def test_export_manifest_declares_the_run_as_synthetic_and_read_only(self):
        payload = json.loads((self.build()["dir"] / "export-manifest.json").read_text())
        self.assertEqual(payload["data_class"], "synthetic")
        self.assertTrue(payload["read_only"]["verified"])
        self.assertFalse(payload["read_only"]["commit"])
        self.assertEqual(payload["tool"], "evidence_export_2712")

    def test_a_unit_without_a_ledger_row_is_marked_as_such(self):
        result = self.build(units=[{"video_id": FILM}, {"video_id": FILM_WITHOUT_LEDGER}],
                           moment_rows=[
                               {"job_id": JOB, "video_id": FILM, "run_number": 1,
                                "moment_ordinal": 1, "timestamp_seconds": 31.0,
                                "image_sha256": SHA_ONE, "model_version": MODEL,
                                "created_at": datetime(2026, 12, 27, tzinfo=timezone.utc)}])
        ledger_ref = next(row["unit_ref"] for row
                          in rows(result["dir"] / "observations.jsonl"))
        manifest = rows(result["dir"] / "manifest.jsonl")
        self.assertEqual(len(manifest), 2)
        self.assertEqual([row["has_ledger"] for row in manifest if row["unit_ref"] == ledger_ref],
                         [True])
        self.assertEqual(sum(1 for row in manifest if not row["has_ledger"]), 1)

    def test_written_files_are_private_and_the_export_refuses_a_leak(self):
        result = self.build()
        for path in sorted(result["dir"].iterdir()):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)
        poisoned = dict(result["payload"], planted=FAKE_PERSON)
        leaked = ex.write_export(self.out / "poison",
                                 dict(result, payload=poisoned),
                                 ex.Opts(salt=str(self.salt), run_id="poison", synthetic=True))
        self.assertFalse(leaked["written"])
        self.assertTrue(leaked["raw_leaks"])


class ReadOnlySessionTests(unittest.TestCase):
    """The session wrapper may only ever ask for rows."""

    class Recorder:
        def __init__(self, flag="on"):
            self.statements = []
            self.flag = flag

        def execute(self, sql, params=None):
            self.statements.append(sql)
            return self

        def fetchone(self):
            return (self.flag,)

        def fetchall(self):
            return []

        @property
        def description(self):
            return ()

        def close(self):
            self.statements.append("CLOSED")

    def test_begin_is_read_only_and_is_verified(self):
        rec = self.Recorder()
        ex.ReadOnlyDB(rec).begin()
        self.assertEqual(rec.statements[0], "BEGIN READ ONLY")
        self.assertIn("SHOW transaction_read_only", rec.statements)

    def test_a_session_that_claims_to_be_writable_is_refused(self):
        with self.assertRaises(ex.ExportError):
            ex.ReadOnlyDB(self.Recorder(flag="off")).begin()

    def test_writes_are_refused_before_they_reach_the_driver(self):
        session = ex.ReadOnlyDB(self.Recorder())
        for sql in ("UPDATE videos SET title = %s", "DELETE FROM video_face_evidence",
                    "SELECT 1; DROP TABLE videos", "INSERT INTO meta VALUES (1)"):
            with self.assertRaises(ex.ExportError):
                session.query(sql)

    def test_close_always_rolls_the_transaction_back(self):
        rec = self.Recorder()
        session = ex.ReadOnlyDB(rec)
        session.begin()
        session.query("SELECT job_id FROM video_face_evidence", ())
        session.close()
        self.assertEqual(rec.statements[-2], "ROLLBACK")
        self.assertNotIn("COMMIT", rec.statements)

    def test_a_missing_dsn_is_refused_without_touching_a_driver(self):
        with self.assertRaises(ex.ExportError):
            ex.ReadOnlyDB.open("")


class DatabaseExportTests(pg_helper.PgTestCase):
    """Schema 60 under a private, disposable database: real columns, invented rows only.

    The repo helper does the gating (``TEST_DATABASE_URL``, one process per database,
    migrations, truncation between tests), so this class adds nothing but fixtures.
    """

    def setUp(self):
        super().setUp()
        self.dsn = self.db_url
        self.tmp = Path(tempfile.mkdtemp(prefix="evx-pg-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.salt = self.tmp / "salt.bin"
        ex.write_private(self.salt, "er2712-pg-salt-0123456789abcdef" * 2)
        self.out = self.tmp / "out"
        self.root = self.out / "pg"
        self.seed()

    def seed(self) -> None:
        from common.video_face_evidence import store_moments
        with self.conn:
            for film in (FILM, FILM_WITHOUT_LEDGER):
                self.conn.execute(
                    "INSERT INTO videos (id, provider, title, duration, performers, categories,"
                    " tags) VALUES (%s,'telegram',%s,900,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)",
                    (film, NAME))
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, state, job_kind,"
                " source_kind, run_id) VALUES (%s,%s,'synthetic-v1','ffmpeg-v2',900000000,"
                "'phash-generation','done','phash','phash-generation',%s)", (JOB, FILM, RUN))
            for person, name in ((PERSON, NAME), (PERSON_TWO, "Synthetic Two Er2712")):
                self.conn.execute(
                    "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                    " VALUES (%s,'stashdb',%s,%s,true)",
                    (person, person.rsplit("-", 1)[-1], name))
            self.conn.execute(
                "INSERT INTO performer_reference_images (performer_id, source,"
                " source_person_id, source_image_key, source_url, content_sha256, face_count,"
                " active) VALUES (%s,'stashdb','sp-1',%s,'https://syn.invalid/1',%s,1,true)",
                (PERSON, SHA_KEY, SHA_GALLERY))
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category, artwork_source,"
                " artwork_sha256) VALUES ('synthetic/cover.jpg',%s,'artwork','studio',%s)",
                (FILM, SHA_COVER))
            self.conn.execute(
                "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id,"
                " performer_name, source, status, decided_at, decided_by, decision_job_id)"
                " VALUES ('prop-er2712',%s,%s,%s,'phash','approved',%s,'shared',%s)",
                (FILM, PERSON, NAME, datetime(2026, 12, 27, tzinfo=timezone.utc), JOB))
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id,"
                " model_version, threshold, required_margin, level, reason, performer_id,"
                " support, frames_in, frames_without_face, frames_multiple_faces,"
                " frames_small_face, frames_invalid, faces_usable)"
                " VALUES (%s,%s,%s,%s,0.5,0.1,'auto','support',%s,2,4,1,1,0,0,2)",
                (JOB, JOB, FILM, MODEL, PERSON))
            self.conn.execute(
                "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id,"
                " performer_id, performer_name, mode, outcome, reason, decided_by)"
                " VALUES ('batch-er2712',%s,%s,%s,%s,'shadow','shadow_would_apply','support',"
                "'pipeline')", (JOB, FILM, PERSON, NAME))
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id, right_performer_id,"
                " provider_pair, evidence_kind, polarity, status, origin_table, origin_key,"
                " assertion_sha256, actor, confirmed_at)"
                " VALUES (%s,%s,'stashdb|theporndb','profile_backlink_id','supports',"
                "'confirmed','performer_reference_images','er2712-origin',%s,'operator.er',"
                "now())", (PERSON, PERSON_TWO, SHA_COVER))
        with self.conn:
            store_moments(self.conn, job_id=JOB, video_id=FILM, model_version=MODEL,
                          run_token="0123456789abcdef0123",
                          moments=[{"moment_ordinal": 1, "timestamp_seconds": 31.0,
                                    "box_min_side": 96, "image_bytes": b"crop",
                                    "image_sha256": SHA_ONE},
                                   {"moment_ordinal": 2, "timestamp_seconds": 77.0,
                                    "box_min_side": 96, "image_bytes": b"crop2",
                                    "image_sha256": SHA_TWO}])
        self.conn.commit()

    def export(self, *extra, supplement=None) -> tuple:
        argv = ["--database-url", self.dsn, "--salt", str(self.salt), "--out", str(self.out),
                "--run-id", "pg", "--synthetic"] + list(extra)
        if supplement:
            argv += ["--supplement", supplement]
        with redirect_stdout(io.StringIO()) as cap:
            code = ex.main(argv)
        return code, json.loads(cap.getvalue())

    def test_real_schema_streams_export_without_media_or_names(self):
        code, summary = self.export()
        self.assertEqual(code, ex.EXIT_OK, summary)
        obs = rows(self.root / "observations.jsonl")
        self.assertEqual([row["moment_ordinal"] for row in obs], [1, 2])
        self.assertEqual([row["timestamp_seconds"] for row in obs], [31.0, 77.0])
        for row in obs:
            self.assertEqual(len(row["crop_ref"]), 12)
            self.assertIsNone(row["face_count"])
        text = "".join(path.read_text() for path in sorted(self.root.iterdir()))
        for forbidden in RAW_FIXTURES + (SHA_KEY, "operator.er", "https://syn.invalid/1",
                                        "synthetic/cover.jpg", "sp-1"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(summary["privacy_findings"], [])
        self.assertEqual(summary["raw_identifier_hits"], [])
        self.assertTrue(summary["links"] >= 2, summary)

    def test_the_live_schema_proves_no_moment_bound_identity_claim_exists(self):
        code, summary = self.export()
        gaps = json.loads((self.root / "gaps.json").read_text())
        self.assertEqual(gaps["claims"]["status"], "missing_source")
        self.assertEqual(gaps["claims"]["blocker"], "identity_not_bound_to_a_face_and_time")
        self.assertEqual(gaps["face_count"]["status"], "not_recorded_in_schema")
        self.assertFalse(gaps["face_count"]["ledger_stores_face_count"])
        scan = json.loads((self.root / "export-manifest.json").read_text())["candidate_scan"]
        self.assertEqual(scan["moment_bound"], 0)
        self.assertEqual(scan["counts"]["tables_binding_identity_to_a_moment"], 0)
        self.assertEqual(scan["ledger_face_columns"], 0)
        self.assertIn("identity_not_bound_to_a_face_and_time", summary["gap_codes"])
        for gap in gaps.values():
            if "blocker" in gap:
                self.assertRegex(gap["blocker"], r"^[a-z0-9_]+$")

    def test_a_positive_supplement_produces_a_moment_bound_claim(self):
        sup = ex.write_supplement(
            self.tmp / "sup",
            claims=[db_claim()],
            facts=[{"job_id": JOB, "run_number": 1, "moment_ordinal": 1, "face_count": 1}])
        code, summary = self.export(supplement=sup)
        self.assertEqual(code, ex.EXIT_OK, summary)
        claims = rows(self.root / "claims.jsonl")
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]["moment_ordinal"], 1)
        self.assertEqual(claims[0]["timestamp_seconds"], 31.0)
        obs = rows(self.root / "observations.jsonl")
        self.assertEqual([row["face_count"] for row in obs], [1, None])
        self.assertEqual(summary["claims"], 1)

    def test_a_claim_that_names_no_stored_moment_is_refused(self):
        sup = ex.write_supplement(self.tmp / "sup-bad", claims=[
            db_claim(moment_ordinal=9, performer_id=PERSON_TWO)])
        code, summary = self.export(supplement=sup)
        self.assertEqual(summary["claims"], 0)
        self.assertEqual(summary["claims_rejected"]["claim_bound_to_other_moment"], 1)
        self.assertEqual(rows(self.root / "claims.jsonl"), [])
        self.assertEqual(code, ex.EXIT_OK)

    def test_the_exporter_never_writes_to_the_database(self):
        before = [self.conn.execute("SELECT count(*) FROM %s" % t).fetchone()[0]
                  for t in ("videos", "video_face_evidence", "performer_identity_links")]
        self.export()
        session = ex.ReadOnlyDB.open(self.dsn)
        try:
            for sql in ("UPDATE videos SET duration = 1",
                        "DELETE FROM video_face_evidence",
                        "INSERT INTO meta (k, v) VALUES ('er2712','1')"):
                with self.assertRaises(ex.ExportError):
                    session.query(sql)
        finally:
            session.close()
        after = [self.conn.execute("SELECT count(*) FROM %s" % t).fetchone()[0]
                 for t in ("videos", "video_face_evidence", "performer_identity_links")]
        self.assertEqual(before, after)
        self.conn.rollback()

    def test_a_limited_run_says_it_was_truncated(self):
        self.export("--limit", "1")
        payload = json.loads((self.root / "export-manifest.json").read_text())
        self.assertTrue(payload["streams"]["observations"]["truncated"])
        self.assertEqual(len(rows(self.root / "observations.jsonl")), 1)
        gaps = json.loads((self.root / "gaps.json").read_text())
        self.assertEqual(gaps["truncation"]["blocker"], "stream_truncated")
        self.assertTrue(gaps["truncation"]["detail"])

    def test_fail_closed_exits_on_the_missing_claims_without_inventing_any(self):
        code, summary = self.export("--fail-closed")
        self.assertEqual(code, ex.EXIT_GAPS)
        self.assertEqual(summary["claims"], 0)
        self.assertEqual(rows(self.root / "claims.jsonl"), [])

    def test_the_database_can_name_only_one_link_reviewer(self):
        self.export()
        gaps = json.loads((self.root / "gaps.json").read_text())
        self.assertEqual(gaps["links"]["status"], "available")
        self.assertEqual(gaps["links"]["blocker"], "identity_link_second_reviewer_absent")
        self.assertEqual(gaps["links"]["records_with_two_reviewers"], 0)

    def test_a_reviewer_attestation_fuses_the_link_without_a_second_database_write(self):
        sup = ex.write_supplement(
            self.tmp / "sup-rev",
            claims=[db_claim()],
            facts=[{"job_id": JOB, "run_number": 1, "moment_ordinal": 1, "face_count": 1}],
            reviewers=[{"left_performer_id": PERSON, "right_performer_id": PERSON_TWO,
                        "reviewers": ["er2712:rev-two", "er2712:rev-three"],
                        "provenance": "human_review"}])
        self.export(supplement=sup)
        links = json.loads((self.root / "links.json").read_text())["links"]
        self.assertEqual(len(links), 2)
        self.assertEqual(len(links[0]["annotators"]), 3)
        self.assertTrue(all(link["annotators_source"] == "supplement" for link in links))
        gaps = json.loads((self.root / "gaps.json").read_text())
        self.assertNotIn("blocker", gaps["links"])
        text = "".join(path.read_text() for path in sorted(self.root.iterdir()))
        self.assertNotIn("er2712:rev-two", text)

    def test_the_detector_name_stays_provenance_and_never_becomes_a_label(self):
        self.export()
        obs = rows(self.root / "observations.jsonl")
        self.assertEqual({row["model_version"] for row in obs}, {MODEL})
        self.assertEqual(rows(self.root / "claims.jsonl"), [])
        scan = json.loads((self.root / "export-manifest.json").read_text())["candidate_scan"]
        self.assertGreaterEqual(scan["counts"]["from_model_output"], 1)


if __name__ == "__main__":
    unittest.main()
