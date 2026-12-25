"""Tests for the cover snapshot reader that feeds the Admin v2 panel.

The reader is the last gate before a browser, so these tests check the gate and
not the scenery: only allowlisted fields pass, a snapshot that is missing,
corrupt, unknown-shaped or too old is reported as that state instead of a table
of zeroes, the private path never appears in a response, and the live catalog
block keeps its own failures separate from the snapshot's.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from common import cover_ml_snapshot as reader
from common import db

NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


def snapshot_payload(**overrides):
    """A complete, allowlisted snapshot: the minimum a fresh read must carry."""
    payload = {
        "schema": reader.SNAPSHOT_SCHEMA,
        "scan": reader.SNAPSHOT_SCAN,
        "built_at": "2026-12-25T11:00:00+00:00",
        "rows_digest_prefix": "0123456789abcdef",
        "measurement": {"measured_at": "2026-12-24T09:30:00+00:00",
                        "timestamp_source": "file_mtime",
                        "detector_measured_at": None,
                        "detector_timestamp_source": "unknown"},
        "model": {"detector_pin": "ebafce4e3c11", "recognizer_pin": "0ba9fbfa01b5",
                  "opencv": "5.1.0", "pipeline": "v1"},
        "thresholds": {"similarity": 0.65, "margin": 0.05, "minimum_support_frames": 2,
                       "minimum_frame_gap_seconds": 30.0, "minimum_face_side_px": 40,
                       "ambiguity_ratio": 0.92, "resolution_floor_px": 480,
                       "high_resolution_px": 960},
        "coverage": {"films_scanned": 1200, "cohort_films": 4, "cohort_unique_images": 3,
                     "images_analysed": 3, "cohort_share_of_scanned": 0.0033,
                     "duplicate_cover_films": 1, "max_films_sharing_one_cover": 2},
        "detections": {"images_analysed": 3, "films_with_usable_face": 3,
                       "images_with_usable_face": 2, "faces_usable_max": 1,
                       "detector_score_min": 0.81, "detector_score_median": 0.9,
              "candidate_detector_score_min": 0.93,
              "candidate_detector_score_median": 0.93,
                       "model_calls": 3, "bytes_read": 1234567, "wall_seconds": 42.5,
                       "cpu_seconds": 40.1, "bands": {"480_959": 3, "ge_960": 1},
                       "sources": {"unknown": 2, "scene_poster": 1}},
        "outcomes": {"levels": {"auto": 0, "candidate": 2, "no_result": 2},
                     "reasons": {"candidate/single_moment_support": 1,
                                 "no_result/below_threshold": 1},
                     "candidate_films": 2, "candidate_unique_images": 1, "candidate_rate": 0.5,
                     "rejected_below_threshold": 1, "rejected_lookalike_group": 0,
                     "dropped_rows": 0, "self_match_rejections": None,
                     "integrity_gates": {"file_missing": 0},
                     "unique_images": {"total": 3, "candidate": 1, "no_result": 2,
                                       "of_which_abstained": 0},
                     "score_bands": {"070_075": 1},
                     "candidate_images_by_band": {"480_959": 1},
                     "candidate_images_by_source": {"unknown": 1},
                     "candidate_images_single_moment": 1,
                     "candidate_images_ge_960_single_moment": 0,
                     "candidate_images_ge_075": 1, "candidate_score_median": 0.7,
                     "candidate_score_max": 0.7, "below_threshold_score_max": 0.55,
                     "below_threshold_near_floor": 1, "near_floor_margin": 0.05,
                     "abstained_score_max": None},
        "confirmations": {"images_with_support_at_least_two": 0, "auto_level_rows": 0},
        "gallery": {"ready_centroids": 120, "reference_shas_known": 400,
                    "lookalike_exclusions": 36, "embedding_dimensions": 128},
        "consistency": {"one_row_per_film": True, "unique_images_pass_once": True},
        "declares": {"individual_data_included": False, "snapshot_is_publicable": False,
                     "writes_performed_by_the_scan": 0},
    }
    payload.update(overrides)
    return payload


class SnapshotFileCase(unittest.TestCase):
    """Writes a snapshot into a temp file and points the reader at it."""

    def write(self, text: str) -> Path:
        tmp = tempfile.TemporaryDirectory(prefix="adulthub-cover-read-")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "snapshot.json"
        path.write_text(text, encoding="utf-8")
        return path

    def read(self, text=None, *, payload=None, now=NOW, **env):
        path = self.write(text if text is not None else json.dumps(payload))
        environ = {reader.PATH_ENV: str(path), **env}
        with patch.dict(os.environ, environ, clear=False):
            return reader.read_snapshot(now=now)

    def figures(self, result):
        return result["snapshot"] or {}


class StateTest(SnapshotFileCase):
    def test_a_missing_snapshot_is_named_as_missing_and_carries_no_figures(self):
        with patch.dict(os.environ, {reader.PATH_ENV: "/nonexistent/panel/snapshot.json"}):
            result = reader.read_snapshot(now=NOW)
        self.assertEqual(result["state"], "missing")
        self.assertIsNone(result["snapshot"])
        self.assertIsNone(result["measured_at"])
        self.assertEqual(result["max_age_days"], reader.DEFAULT_MAX_AGE_DAYS)

    def test_a_directory_is_not_a_snapshot(self):
        with patch.dict(os.environ, {reader.PATH_ENV: tempfile.gettempdir()}):
            self.assertEqual(reader.read_snapshot(now=NOW)["state"], "missing")

    def test_a_corrupt_file_is_reported_instead_of_shown_as_zeroes(self):
        result = self.read("{ this is not json")
        self.assertEqual(result["state"], "unreadable")
        self.assertIsNone(result["snapshot"])

    def test_a_file_that_is_not_an_object_is_incompatible(self):
        self.assertEqual(self.read("[1, 2, 3]")["state"], "incompatible")
        self.assertEqual(self.read('"just a string"')["state"], "incompatible")

    def test_a_snapshot_without_the_fields_the_panel_needs_is_incompatible(self):
        payload = snapshot_payload()
        del payload["outcomes"]["candidate_unique_images"]
        del payload["coverage"]
        result = self.read(payload=payload)
        self.assertEqual(result["state"], "incompatible")
        self.assertIsNone(result["snapshot"], "a partial snapshot must not be half-shown")

    def test_an_old_snapshot_is_stale_and_keeps_its_own_date_visible(self):
        stale_at = (NOW - timedelta(days=40)).isoformat(timespec="seconds")
        payload = snapshot_payload(built_at=stale_at)
        result = self.read(payload=payload)
        self.assertEqual(result["state"], "stale")
        self.assertGreater(result["age_days"], 39)
        self.assertEqual(self.figures(result)["outcomes"]["candidate_films"], 2)

    def test_the_accepted_age_is_configurable(self):
        payload = snapshot_payload(built_at=(NOW - timedelta(days=3)).isoformat(timespec="seconds"))
        self.assertEqual(self.read(payload=payload)["state"], "fresh")
        strict = self.read(payload=payload, **{reader.MAX_AGE_ENV: "1"})
        self.assertEqual(strict["state"], "stale")
        self.assertEqual(strict["max_age_days"], 1)

    def test_an_unusable_age_setting_falls_back_instead_of_disabling_the_check(self):
        for value in ("", "0", "-5", "soon"):
            with self.subTest(value=value):
                with patch.dict(os.environ, {reader.MAX_AGE_ENV: value}):
                    self.assertEqual(reader.max_age_days(), reader.DEFAULT_MAX_AGE_DAYS)
        with patch.dict(os.environ, {reader.MAX_AGE_ENV: "30"}):
            self.assertEqual(reader.max_age_days(), 30)

    def test_a_snapshot_without_a_build_date_cannot_claim_to_be_fresh(self):
        payload = snapshot_payload()
        del payload["built_at"]
        self.assertEqual(self.read(payload=payload)["state"], "incompatible")

    def test_an_unparsable_build_date_is_not_treated_as_recent(self):
        self.assertEqual(self.read(payload=snapshot_payload(
            built_at="2026-12-25 11:00"))["state"], "incompatible")


class AllowlistTest(SnapshotFileCase):
    def test_a_valid_snapshot_loses_no_measured_figure(self):
        payload = snapshot_payload()
        result = self.read(payload=payload)
        self.assertEqual(result["state"], "fresh")
        self.assertEqual(result["dropped_fields"], 0)
        figures = result["snapshot"]

        def flatten(node, prefix=()):
            if isinstance(node, dict):
                out = {}
                for key, value in node.items():
                    out.update(flatten(value, prefix + (key,)))
                return out
            return {prefix: node}

        kept = {key: value for key, value in flatten(figures).items() if value is not None}
        sent = {key: value for key, value in flatten(payload).items() if value is not None}
        self.assertEqual(kept, sent,
                         "the allowlist may add unknown labels, never drop a number")

    def test_reading_a_published_snapshot_twice_changes_nothing(self):
        figures = self.read(payload=snapshot_payload())["snapshot"]
        again = self.read(payload=figures)
        self.assertEqual(again["snapshot"], figures)
        self.assertEqual(again["dropped_fields"], 0)
        self.assertEqual(again["state"], "fresh")

    def test_unknown_field_names_are_refused_and_counted(self):
        payload = snapshot_payload(performer_name="Nobody", note="free text")
        payload["coverage"]["cover_url"] = "https://example/x.jpg"
        payload["declares"]["meaning_writes"] = "prose the panel must not echo"
        result = self.read(payload=payload)
        self.assertEqual(result["state"], "fresh")
        self.assertEqual(result["dropped_fields"], 4)
        blob = json.dumps(result["snapshot"])
        for token in ("performer_name", "Nobody", "free text", "cover_url", "meaning_writes"):
            self.assertNotIn(token, blob)

    def test_a_fixed_label_block_keeps_only_the_labels_it_knows(self):
        payload = snapshot_payload()
        payload["detections"]["sources"]["scene_poster"] = 5
        payload["detections"]["sources"]["stashdb"] = 99
        payload["outcomes"]["levels"]["confirmed_identity"] = 7
        result = self.read(payload=payload)
        self.assertEqual(result["snapshot"]["detections"]["sources"],
                         {"unknown": 2, "scene_poster": 5, "generated_frame": None,
                          "telegram_preview": None})
        self.assertEqual(result["snapshot"]["outcomes"]["levels"],
                         {"auto": 0, "candidate": 2, "no_result": 2})
        self.assertEqual(result["dropped_fields"], 2)

    def test_a_count_must_be_a_whole_non_negative_number(self):
        for value in (-1, -0.5, 1.5, "12", True, None, [1], {}, float("nan")):
            with self.subTest(value=value):
                payload = snapshot_payload()
                payload["coverage"]["cohort_films"] = value
                self.assertEqual(self.read(payload=payload)["state"], "incompatible",
                                 f"{value!r} is not a count the panel may print")

    def test_a_zero_count_survives_and_is_not_dropped(self):
        payload = snapshot_payload()
        payload["outcomes"]["rejected_lookalike_group"] = 0
        result = self.read(payload=payload)
        self.assertEqual(result["snapshot"]["outcomes"]["rejected_lookalike_group"], 0)

    def test_an_unmeasured_field_stays_null_while_a_required_count_must_be_real(self):
        result = self.read(payload=snapshot_payload())
        outcomes = result["snapshot"]["outcomes"]
        self.assertIsNone(outcomes["self_match_rejections"],
                          "not recorded must stay distinguishable from zero")
        self.assertIsNone(outcomes["abstained_score_max"])
        self.assertIsNone(result["snapshot"]["detections"]["sources"]["telegram_preview"],
                          "a label the file never listed is unknown, not zero")
        for path in reader.REQUIRED_COUNTS:
            with self.subTest(path=path):
                payload = snapshot_payload()
                node = payload
                keys = path.split(".")
                for key in keys[:-1]:
                    node = node[key]
                node[keys[-1]] = None
                self.assertEqual(self.read(payload=payload)["state"], "incompatible",
                                 f"{path} is the headline of the panel, not a detail")

    def test_a_band_the_scan_never_measured_stays_null_instead_of_becoming_zero(self):
        # The generator emits both as null when summary.json declares no similarity
        # threshold, and the panel must be able to tell that from "nothing was near it".
        payload = snapshot_payload()
        payload["outcomes"]["below_threshold_near_floor"] = None
        payload["outcomes"]["near_floor_margin"] = None
        result = self.read(payload=payload)
        self.assertEqual(result["state"], "fresh")
        self.assertEqual(result["dropped_fields"], 0)
        self.assertIsNone(result["snapshot"]["outcomes"]["below_threshold_near_floor"])
        self.assertIsNone(result["snapshot"]["outcomes"]["near_floor_margin"])

    def test_a_share_must_stay_inside_zero_and_one(self):
        for value in (1.4, -0.1, "high", True):
            with self.subTest(value=value):
                payload = snapshot_payload()
                payload["outcomes"]["candidate_rate"] = value
                result = self.read(payload=payload)
                self.assertEqual(result["state"], "fresh", "the file itself is still valid")
                self.assertNotIn("candidate_rate", result["snapshot"]["outcomes"],
                                 f"{value!r} is not a share the panel may print")
                self.assertEqual(result["dropped_fields"], 1)

    def test_a_date_must_be_a_valid_timestamp(self):
        payload = snapshot_payload()
        payload["measurement"]["measured_at"] = "yesterday"
        result = self.read(payload=payload)
        self.assertEqual(result["state"], "fresh")
        self.assertNotIn("measured_at", result["snapshot"]["measurement"])
        self.assertIsNone(result["measured_at"])

    def test_a_timestamp_source_must_be_one_of_the_known_provenances(self):
        payload = snapshot_payload()
        payload["measurement"]["timestamp_source"] = "operator_said_so"
        result = self.read(payload=payload)
        self.assertNotIn("timestamp_source", result["snapshot"]["measurement"])

    def test_a_model_pin_must_be_a_short_hex_digest(self):
        payload = snapshot_payload()
        payload["model"]["detector_pin"] = "ebafce4e3c118d6554634be5c27ab333b4c047a9"
        payload["model"]["opencv"] = "5.1.0-internal-build"
        payload["rows_digest_prefix"] = "z" * 16
        result = self.read(payload=payload)
        self.assertEqual(result["dropped_fields"], 3)
        self.assertNotIn("detector_pin", result["snapshot"]["model"])
        self.assertNotIn("opencv", result["snapshot"]["model"])
        self.assertNotIn("rows_digest_prefix", result["snapshot"])

    def test_a_consistency_block_cannot_invent_an_assertion(self):
        payload = snapshot_payload()
        payload["consistency"]["nothing_was_written"] = "yes"
        result = self.read(payload=payload)
        self.assertEqual(result["snapshot"]["consistency"],
                         {"one_row_per_film": True, "unique_images_pass_once": True})

    def test_a_non_boolean_flag_is_refused_rather_than_read_as_true(self):
        payload = snapshot_payload()
        payload["declares"]["individual_data_included"] = "false"
        result = self.read(payload=payload)
        self.assertEqual(result["dropped_fields"], 1)
        self.assertNotIn("individual_data_included", result["snapshot"]["declares"])

    def test_the_reader_never_exposes_where_the_snapshot_lives(self):
        hidden = "private-cover-location"
        directory = Path(tempfile.mkdtemp(prefix=f"adulthub-{hidden}-"))
        self.addCleanup(lambda: shutil.rmtree(directory, ignore_errors=True))
        path = directory / "snapshot.json"
        path.write_text(json.dumps(snapshot_payload()), encoding="utf-8")
        with patch.dict(os.environ, {reader.PATH_ENV: str(path)}):
            result = reader.read_snapshot(now=NOW)
        self.assertEqual(result["state"], "fresh", "the fixture must actually have been read")
        self.assertNotIn(hidden, json.dumps(result))
        self.assertNotIn(str(path), json.dumps(result))

    def test_a_failure_to_read_never_quotes_the_file(self):
        directory = Path(tempfile.mkdtemp(prefix="adulthub-cover-secret-dir-"))
        path = directory / "snapshot.json"
        self.addCleanup(lambda: shutil.rmtree(directory, ignore_errors=True))
        path.write_text("{ truncated", encoding="utf-8")
        with patch.dict(os.environ, {reader.PATH_ENV: str(path)}):
            result = reader.read_snapshot(now=NOW)
        self.assertEqual(result["state"], "unreadable")
        self.assertNotIn("adulthub-cover-secret-dir", json.dumps(result))


class Row(list):
    """Mimics db.Record: the reader may ask for a column by name or by position."""

    def __init__(self, names, values):
        super().__init__(values)
        self._names = names

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self._names.index(key)
        return list.__getitem__(self, key)


class FakeConnection:
    """Stands in for psycopg: records SQL, answers the read-only probe, fails sections."""

    COLUMNS = {
        "FROM synced_files": ["rows_all", "films_all", "rows_480", "films_480", "films_960"],
        "FROM video_face_decisions": ["total", "after_measurement", "newest",
                                      "auto_level", "multi_moment"],
        "FROM video_proposals": ["total", "after_measurement"],
        "FROM video_performers": ["count"],
    }

    def __init__(self, answers, *, read_only="on", fails=()):
        self.answers = answers
        self.read_only = read_only
        self.fails = set(fails)
        self.statements: list[str] = []
        self.params: list = []
        self.rolled_back = False
        self.closed = False
        self.row_factory = None

    def execute(self, sql, params=None):
        self.statements.append(sql)
        self.params.append(params)
        for marker in self.fails:
            if marker in sql:
                raise db.Error("section failed")
        if sql.startswith("SHOW"):
            return _Cursor(Row(["transaction_read_only"], [self.read_only]))
        for marker, values in self.answers.items():
            if marker in sql:
                return _Cursor(Row(self.COLUMNS[marker], values))
        return _Cursor(Row(["none"], [None]))

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


def catalog_answers(**overrides):
    answers = {
        "FROM synced_files": [30, 25, 12, 11, 4],
        "FROM video_face_decisions": [7, 2, datetime(2026, 12, 25, 10, tzinfo=timezone.utc), 0, 0],
        "FROM video_proposals": [5, 1],
        "FROM video_performers": [9],
    }
    answers.update(overrides)
    return answers


class CatalogTest(unittest.TestCase):
    def read(self, conn, *, measured_at="2026-12-24T09:30:00+00:00", timeout=5):
        with patch.object(reader.db, "connect", lambda *_a, **_k: conn):
            return reader._catalog_read("postgresql://test/db", measured_at, timeout)

    def test_no_database_configured_says_so_instead_of_printing_zeroes(self):
        result = reader._catalog_read(None, None, 5)
        self.assertEqual(result, {"available": False, "reason": "database_unconfigured"})

    def test_an_unreachable_database_is_named_as_unreachable(self):
        def refuse(*_a, **_k):
            raise db.OperationalError("could not connect")
        with patch.object(reader.db, "connect", refuse):
            result = reader._catalog_read("postgresql://test/db", None, 5)
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "database_unreachable")

    def test_aggregates_come_back_with_their_read_only_proof(self):
        conn = FakeConnection(catalog_answers())
        result = self.read(conn)
        self.assertTrue(result["available"])
        self.assertTrue(result["read_only"])
        self.assertEqual(result["statement_timeout_seconds"], 5)
        self.assertEqual(result["films_with_artwork"], 25)
        self.assertEqual(result["films_cover_ge_480px"], 11)
        self.assertEqual(result["films_cover_ge_960px"], 4)
        self.assertEqual(result["face_decision_rows"], 7)
        self.assertEqual(result["face_decisions_at_auto_level"], 0)
        self.assertEqual(result["review_proposal_rows"], 5)
        self.assertEqual(result["cast_rows"], 9)
        self.assertEqual(result["face_decision_newest_at"], "2026-12-25T10:00:00+00:00")
        self.assertIn("SET TRANSACTION READ ONLY", conn.statements)
        self.assertTrue(conn.rolled_back and conn.closed, "the read must not hold a transaction")

    def test_the_cutoff_travels_as_a_parameter_never_as_text(self):
        conn = FakeConnection(catalog_answers())
        self.read(conn)
        joined = " ".join(conn.statements)
        self.assertNotIn("2026-12-24", joined)
        self.assertIn("%s", joined)
        expected = int(datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc).timestamp())
        self.assertIn((expected,), tuple(conn.params))

    def test_a_database_that_did_not_confirm_read_only_is_refused_before_any_count(self):
        conn = FakeConnection(catalog_answers(), read_only="off")
        with self.assertLogs("common.cover_ml_snapshot", level="WARNING"):
            result = self.read(conn)
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "catalog_unreadable")
        self.assertEqual([sql for sql in conn.statements if "FROM synced_files" in sql], [],
                         "no aggregate runs until the transaction is proven read-only")
        self.assertTrue(conn.rolled_back and conn.closed)

    def test_one_unreadable_section_costs_one_section(self):
        conn = FakeConnection(catalog_answers(), fails={"FROM video_face_decisions"})
        result = self.read(conn)
        self.assertTrue(result["available"])
        self.assertEqual(result["unavailable_sections"], ["decisions:database_error"])
        self.assertNotIn("face_decision_rows", result)
        self.assertEqual(result["cast_rows"], 9, "the sections after it still read")
        self.assertIn("SAVEPOINT cover_section", conn.statements)
        self.assertIn("ROLLBACK TO SAVEPOINT cover_section", conn.statements)
        self.assertIn("RELEASE SAVEPOINT cover_section", conn.statements)

    def test_a_since_measurement_count_only_exists_when_a_measurement_is_dated(self):
        dated = self.read(FakeConnection(catalog_answers()))
        self.assertEqual(dated["face_decisions_since_measurement"], 2)
        self.assertEqual(dated["review_proposals_since_measurement"], 1)
        undated = self.read(FakeConnection(catalog_answers()), measured_at=None)
        self.assertEqual(undated["face_decision_rows"], 7)
        self.assertNotIn("face_decisions_since_measurement", undated)
        self.assertNotIn("review_proposals_since_measurement", undated)

    def test_the_cast_table_has_no_write_timestamp_so_no_number_is_invented(self):
        result = self.read(FakeConnection(catalog_answers()))
        self.assertIs(result["cast_write_timestamps"], False)
        self.assertNotIn("cast_writes_since_measurement", result)

    def test_the_statement_timeout_is_clamped_to_a_safe_band(self):
        with patch.object(reader.db, "connect",
                          lambda *_a, **_k: FakeConnection(catalog_answers())):
            self.assertEqual(reader._catalog_read("u", None, 9999)["statement_timeout_seconds"], 30)
            self.assertEqual(reader._catalog_read("u", None, 0)["statement_timeout_seconds"], 1)

    def test_a_newest_record_that_is_not_a_timestamp_is_dropped(self):
        conn = FakeConnection(catalog_answers(**{
            "FROM video_face_decisions": [7, 2, "1766660000", 0, 0]}))
        self.assertIsNone(self.read(conn)["face_decision_newest_at"])


class PayloadTest(SnapshotFileCase):
    def payload(self, *, snapshot=None, catalog=None, now=NOW):
        if snapshot is None:
            path = Path(tempfile.mkdtemp(prefix="adulthub-cover-absent-")) / "snapshot.json"
        else:
            path = self.write(json.dumps(snapshot))
        fake = catalog if catalog is not None else {"available": False,
                                                    "reason": "database_unconfigured"}
        with patch.dict(os.environ, {reader.PATH_ENV: str(path)}), \
                patch.object(reader, "_catalog_read", lambda *_a, **_k: dict(fake)):
            return reader.cover_statistics("postgresql://test/db", now=now)

    def test_the_response_is_an_aggregate_with_a_provenance_of_its_own(self):
        body = self.payload(snapshot=snapshot_payload())
        self.assertTrue(body["ok"])
        self.assertEqual(sorted(body), ["catalog", "completeness", "ok", "read_at", "snapshot"])
        self.assertEqual(body["read_at"], "2026-12-25T12:00:00+00:00")
        self.assertTrue(body["completeness"]["read_only"])
        self.assertTrue(body["completeness"]["snapshot_allowlisted"])
        self.assertEqual(body["completeness"]["individual_fields_published"], 0)

    def test_a_corrupt_snapshot_still_reports_the_catalog_without_inventing_figures(self):
        path = self.write("{ broken")
        with patch.dict(os.environ, {reader.PATH_ENV: str(path)}), \
                patch.object(reader, "_catalog_read",
                             lambda *_a, **_k: {"available": False,
                                                "reason": "database_unconfigured"}):
            body = reader.cover_statistics("postgresql://test/db", now=NOW)
        self.assertEqual(body["snapshot"]["state"], "unreadable")
        self.assertIsNone(body["snapshot"]["snapshot"])
        self.assertFalse(body["catalog"]["available"])
        self.assertEqual(body["catalog"]["since"], "an unknown moment")

    def test_a_missing_snapshot_leaves_the_catalog_block_on_its_own(self):
        body = self.payload(catalog={"available": True, "cast_rows": 9,
                                     "cast_write_timestamps": False, "unavailable_sections": []})
        self.assertEqual(body["snapshot"]["state"], "missing")
        self.assertTrue(body["catalog"]["available"])
        self.assertEqual(body["catalog"]["since"], "an unknown moment")
        self.assertNotIn("face_decisions_since_measurement", body["catalog"])

    def test_unreadable_sections_are_named_without_sql_state_codes(self):
        body = self.payload(
            snapshot=snapshot_payload(),
            catalog={"available": True, "unavailable_sections": ["decisions:42P01", "covers:08006"],
                     "cast_write_timestamps": False})
        self.assertEqual(body["completeness"]["catalog_unavailable"], ["decisions", "covers"])
        self.assertNotIn("42P01", json.dumps(body))

    def test_the_catalog_can_be_left_out_of_a_read(self):
        path = self.write(json.dumps(snapshot_payload()))
        with patch.dict(os.environ, {reader.PATH_ENV: str(path)}):
            body = reader.cover_statistics(None, now=NOW, include_catalog=False)
        self.assertEqual(body["catalog"]["reason"], "not_requested")
        self.assertEqual(body["snapshot"]["state"], "fresh")

    def test_the_whole_payload_survives_json_serialisation(self):
        body = self.payload(snapshot=snapshot_payload())
        round_tripped = json.loads(json.dumps(body))
        self.assertEqual(round_tripped, body)
        self.assertEqual(round_tripped["snapshot"]["state"], "fresh")
        self.assertEqual(round_tripped["snapshot"]["snapshot"]["outcomes"]["candidate_films"], 2)


if __name__ == "__main__":
    unittest.main()
