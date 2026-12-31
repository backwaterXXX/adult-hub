"""Synthetic regressions for the fix841 face-cast cause diagnostics.

Two halves, on purpose. The vocabulary half needs no database and pins the promises the
report makes about its own shape; the walk half runs the real predicates on synthetic rows
and pins the promises about the *data*: the real verdict stays the real verdict, a collision
is not the same bucket as a missing proof, decisions are not films, a cohort that was cut
short says so, and nothing that names a person can leave the process.
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

from common import face_cast_auto as auto
from common import face_cast_causes as causes
from common import face_moment_gain as gain
from pg_helper import PgTestCase, TEST_URL
from tools import face_cast_dry_run as cli

_STAMP = datetime(2026, 12, 20, tzinfo=timezone.utc)
_CLEAN_ROW = (True, True, None, "admin", _STAMP)


class _CountingConn:
    """The real connection with a counter on it: what the server was actually asked.

    Deliberately independent of the diagnostics' own ledger - a test that reads the ledger back
    to itself proves nothing about the statements a nested helper sent.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.heads: list[str] = []

    def execute(self, sql: Any, params: Any = None):
        self.heads.append(" ".join(str(sql).split())[:60].lower())
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _bucket(report: dict, section: str, code: str) -> dict[str, int]:
    return report[section][code]


def _decisions(tally: dict[str, dict[str, int]]) -> int:
    return sum(value["decisions"] for value in tally.values())


class CauseVocabularyTest(unittest.TestCase):
    """The gate truth table, the bucket arithmetic, and the emission guard."""

    def test_consent_subject_truth_table(self):
        cases = [
            (None, True, ["consent_performer_absent"]),
            ((False, True, None, "admin", _STAMP), True, ["consent_performer_disabled"]),
            ((True, True, _STAMP, "admin", _STAMP), True,
             ["consent_performer_invariant_revoked", "consent_performer_revoked"]),
            ((True, False, None, "admin", _STAMP), True,
             ["consent_performer_invariant_age_unconfirmed", "consent_performer_age_unconfirmed"]),
            ((True, True, None, None, None), False, ["consent_performer_proof_metadata_absent"]),
            (_CLEAN_ROW, False, []),
        ]
        for row, blocks, codes in cases:
            with self.subTest(row=row):
                self.assertEqual(causes._subject_gaps("performer", row), (blocks, codes))

    def test_a_blocked_subject_is_a_refusal_however_it_got_there(self):
        """The gate's condition restated: a diagnostic that disagrees about consent is wrong."""
        for row in (None, (False, True, None, "a", _STAMP), (True, True, _STAMP, "a", _STAMP),
                    (True, False, None, "a", _STAMP), _CLEAN_ROW):
            gate = row is None or not bool(row[0]) or not bool(row[1]) or row[2] is not None
            with self.subTest(row=row):
                self.assertEqual(causes._subject_gaps("material", row)[0], gate)

    def test_channel_gap_separates_nothing_to_ask_from_a_refusal(self):
        keys = ["channel:alpha"]
        cases = [
            ([], [], (False, ["consent_channel_keys_unavailable"])),
            (keys, [], (True, ["consent_channel_absent"])),
            (keys, [(True, True, _STAMP, "admin", _STAMP, True)],
             (True, ["consent_channel_revoked", "consent_channel_unproven"])),
            (keys, [(True, True, None, "admin", _STAMP, True)], (False, [])),
        ]
        for got_keys, rows, expected in cases:
            with self.subTest(keys=got_keys, rows=rows):
                self.assertEqual(causes._channel_gaps(got_keys, rows), expected)
        # A subject nobody queried has no row that could be absent: ``keys_unavailable`` is
        # the whole finding, so an operator is not sent to look for a grant that was never the
        # question. With a key to ask about, the missing row is named.
        tally = causes._Tally()
        causes._tally_channels([], [], tally, 1)
        self.assertEqual(sorted(tally.as_dict()), ["consent_channel_keys_unavailable"])
        tally = causes._Tally()
        causes._tally_channels(keys, [], tally, 1)
        self.assertEqual(sorted(tally.as_dict()),
                         ["consent_channel_absent", "consent_channel_row_absent"])

    def test_counts_separate_decisions_from_films(self):
        tally = causes._Tally()
        for film in (1, 1, 2):
            tally.add("identity_blocking", film)
        tally.add("consent_granted", 1)
        self.assertEqual(tally.as_dict(), {
            "identity_blocking": {"decisions": 3, "films": 2},
            "consent_granted": {"decisions": 1, "films": 1},
        })
        self.assertEqual(tally.distinct_films(), 2)

    def test_an_empty_code_is_not_a_bucket(self):
        tally = causes._Tally()
        tally.add("", 1)
        tally.add(None, 1)
        self.assertEqual(tally.as_dict(), {})

    def test_chain_precedence_is_the_writer_precedence(self):
        self.assertLess(causes._gate_stage("ambiguous_performer_alias"),
                        causes._gate_stage("performer_not_opted_in"))
        # The gates that decide whether a film is admitted are in the table too, in the
        # writer's own order. Comparing only the early ones made a lost late gate invisible.
        for earlier, later in (
            ("performer_not_opted_in", "gallery_not_ready"),
            ("gallery_not_ready", "promo_or_compilation_excluded"),
            ("manual_override_present", "rejected_or_skipped_claim"),
            ("rejected_or_skipped_claim", "already_in_cast"),
            ("already_in_cast", "no_independent_confirmation"),
            ("no_independent_confirmation", "conflicting_metadata_sources"),
        ):
            with self.subTest(pair=(earlier, later)):
                self.assertLess(causes._gate_stage(earlier), causes._gate_stage(later))
        # A reason the chain can return that is not one of its gates has no stage, and is
        # reported as unmapped rather than folded into "the walk ran past every gate".
        for unmapped in ("mode_off", "would_apply", "kill_switch_off", "", None):
            with self.subTest(reason=unmapped):
                self.assertEqual(causes._gate_stage(unmapped), len(causes.GATE_ORDER))
        self.assertEqual(len(set(causes.GATE_ORDER)), len(causes.GATE_ORDER),
                         "a gate cannot hold two stages")
        self.assertEqual(causes._earliest(["performer_not_opted_in", "ambiguous_performer_alias"]),
                         causes._gate_stage("ambiguous_performer_alias"))
        self.assertIsNone(causes._earliest([None, None]))

    def test_a_confirming_source_is_named_by_its_family_only(self):
        """The gate's confirmation string carries a provider and a record id."""
        self.assertEqual(causes._confirmation_code("scene_match:stashdb:42"),
                         "confirmation_scene_match")
        self.assertEqual(causes._confirmation_code("proposal:catalog"), "confirmation_proposal")
        self.assertEqual(causes._confirmation_code("telegram:-100:20:1"),
                         "confirmation_unclassified")
        self.assertEqual(causes._confirmation_code(None), "confirmation_none")
        self.assertEqual(sorted(causes.CONFIRMATION_REFUSALS.values()),
                         ["confirmation_contradicted", "confirmation_missing"])
        self.assertEqual(sorted(causes.CONFIRMATION_REFUSALS),
                         ["conflicting_metadata_sources", "no_independent_confirmation"])

    def test_a_budget_never_reports_more_reads_than_it_allowed(self):
        """Two separate jobs: planning a step, and booking a statement that was really sent."""
        budget = causes._Budget(3)
        self.assertTrue(budget.room(2), "a step that fits the ceiling is planned")
        self.assertTrue(budget.room(2), "asking is not spending: the same plan passes twice")
        self.assertEqual(budget.denied, 0, "a plan that was granted never counts as a refusal")
        self.assertTrue(budget.charge(), "a statement going out is booked")
        self.assertEqual(budget.used, 1, "planning books nothing: a gate that never fired is free")
        self.assertTrue(budget.room(2), "two of three units still fit after one was spent")
        self.assertFalse(budget.room(3), "the last unit of the ceiling buys one statement")
        self.assertEqual(budget.denied, 1, "a planned step refused is a refusal the run must say")
        self.assertTrue(budget.exhausted, "a refused read is what stops a walk, not a full ledger")
        self.assertTrue(budget.charge())
        self.assertTrue(budget.charge())
        self.assertEqual(budget.used, 3)
        self.assertFalse(budget.charge(), "the ceiling holds even with nothing ever refused")
        self.assertEqual(budget.used, 3, "a booking refused at the meter sends nothing")
        self.assertFalse(causes._Budget(1).exhausted, "an untouched ledger was denied nothing")

    def test_the_meter_charges_before_the_statement_reaches_the_database(self):
        """The ceiling is a property of the connection, so no helper can hand-write past it."""
        sent: list[str] = []

        class Recorder:
            marker = "passthrough"

            def execute(self, sql, params=None):
                sent.append(str(sql))
                return "cursor"

        budget = causes._Budget(2)
        conn = causes._MeteredConn(Recorder(), budget)
        self.assertEqual(conn.execute("SELECT 1"), "cursor")
        self.assertEqual(conn.execute("WITH fresh AS (SELECT 1) SELECT 1"), "cursor")
        with self.assertRaises(causes._BudgetStopped):
            conn.execute("SELECT 3")
        self.assertEqual(sent, ["SELECT 1", "WITH fresh AS (SELECT 1) SELECT 1"],
                         "the refused statement never reached the server")
        self.assertEqual(budget.used, 2, "the ledger is the count of statements that went out")
        self.assertEqual(conn.statements, ["select 1", "with fresh as (select 1) select 1"])
        self.assertEqual(conn.marker, "passthrough", "the meter only intercepts execute")

    def test_a_walk_that_stops_earlier_than_the_chain_is_a_divergence(self):
        stats: dict[str, int] = {}
        # Agreement on an early gate, with the later ones the walk ran anyway.
        causes._tally_consistency("ambiguous_performer_alias",
                                  [None, None, "ambiguous_performer_alias",
                                   "performer_not_opted_in"], stats)
        self.assertEqual(stats["agreed"], 1)
        # The chain stopped at a gate the walk found open: a cause the walk missed.
        causes._tally_consistency("no_independent_confirmation", [None] * 11, stats)
        self.assertEqual(stats["missed_by_walk"], 1)
        self.assertEqual(stats.get("diverged", 0), 0, "a missed gate is not also a divergence")
        # A late gate the walk answered differently is a divergence, not "past the early
        # gates, therefore agreed": an override and a cast hit are different stages.
        causes._tally_consistency("already_in_cast",
                                  [None] * 10 + ["manual_override_present"], stats)
        self.assertEqual(stats["diverged"], 1)
        causes._tally_consistency("conflicting_metadata_sources",
                                  [None] * 10 + ["conflicting_metadata_sources"], stats)
        self.assertEqual(stats["agreed"], 2)
        # A writer reason this table does not name is reported, never guessed at.
        causes._tally_consistency("pilot_apply_cap_reached", [None] * 11, stats)
        self.assertEqual(stats["chain_stage_unmapped"], 1)
        self.assertEqual(stats["agreed"], 2, "an unmapped reason is not an agreement")
        self.assertEqual(stats["checked"], 5)

    def test_clamps_are_stated_not_silent(self):
        self.assertEqual(causes._clamp(9999, causes.MAX_CAUSE_DECISIONS, "limit"),
                         causes.MAX_CAUSE_DECISIONS)
        self.assertEqual(causes._clamp(0, causes.MAX_CAUSE_DECISIONS, "limit"), 1)
        with self.assertRaises(ValueError):
            causes._clamp("x", 10, "budget")

    def test_proof_age_buckets_and_absence(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        self.assertEqual(causes._proof_age_bucket(None, now), "absent")
        self.assertEqual(causes._proof_age_bucket(now - timedelta(days=3), now), "under_30d")
        self.assertEqual(causes._proof_age_bucket(now - timedelta(days=400), now), "over_365d")

    def test_guard_accepts_a_count_only_report(self):
        clean = {"schema": causes.REPORT_SCHEMA, "actual": {"by_reason": {"mode_off": 76}},
                 "films": {"decisions": 76, "distinct_in_cohort": 76},
                 "data_availability": {"proof_registry": {"identity_links_table": 1}},
                 "limits": {"source": "phash-generation"},
                 "writes": False, "read_only": True}
        self.assertEqual(causes.report_violations(clean), [])
        self.assertIs(causes.guard_report(clean), clean)

    def test_guard_refuses_every_way_a_report_could_name_a_person(self):
        cases = {
            "film id": {"video_id": "telegram:-100:20:1"},
            "identifier under a safe key": {"limits": {"source": "telegram:-100:20:1"}},
            "prose": {"limits": {"note": "performer was blocked after review"}},
            "fingerprint": {"limits": {"hash": "0123456789abcdef"}},
            "path": {"limits": {"where": "/data/media/x.jpg"}},
            "a list of things": {"items": ["stashdb:alice"]},
            "a name in a code slot": {"limits": {"source": "Alice Able"}},
            "nesting past the contract": {"a": {"b": {"c": {"d": {"e": 1}}}}},
        }
        for what, payload in cases.items():
            with self.subTest(case=what):
                self.assertTrue(causes.report_violations(payload))
                refused = causes.guard_report(payload)
                self.assertEqual(refused["mode"], "refused")
                self.assertEqual(refused["reason"], "report_shape_rejected")
                self.assertNotIn("Alice", json.dumps(refused))
                self.assertNotIn("/data", json.dumps(refused))
                self.assertEqual(causes.report_violations(refused), [])
                # A refusal that only counts its complaints cannot be acted on, and it still
                # has to be printable under the rules it just applied.
                self.assertTrue(refused["violation_paths"],
                                json.dumps(refused)[:200])
                self.assertEqual(sum(refused["violation_kinds"].values()), refused["violations"])


class _Fixture:
    """Rows a synchronizer could really have left behind, with no real person in them."""

    MODEL = "buffalo_l"
    FP = "0123456789abcdef"

    def __init__(self, conn) -> None:
        self.conn = conn

    def performer(self, performer_id: str, name: str, *, gallery: bool = True) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES (%s, 'stashdb', %s, %s, true) ON CONFLICT (id) DO NOTHING",
            (performer_id, performer_id.split(":")[-1], name),
        )
        if gallery:
            self.conn.execute(
                "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
                "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
                "single_face_count, accepted_reference_count, excluded_reference_count, "
                "consensus_threshold, minimum_support, minimum_coverage, "
                "reference_set_updated_at, built_at) "
                "VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
                "now() - interval '2 hours', now() - interval '2 hours') "
                "ON CONFLICT (performer_id) DO NOTHING",
                (performer_id, self.MODEL, b"\x00" * 16),
            )
        # The audit has to describe the catalogue it was computed on. A stored count that
        # misses a ready gallery is a stale audit by the gate's own rule, and the chain stops
        # there - so a fixture that seeded a second performer quietly stopped every test at the
        # gallery gate before it could say anything about the gates behind it.
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "SELECT 'latest', now() - interval '1 hour', "
            "count(*) FILTER (WHERE status = 'ready'), 0, 0, 0.6, 0.45 "
            "FROM performer_reference_galleries "
            "ON CONFLICT (audit_key) DO UPDATE SET gallery_count = EXCLUDED.gallery_count",
        )

    def film(self, video_id: str, *, job_id: str, channel: str = "channel-alpha",
             cast: list[str] | None = None, title: str = "Clean Studio Scene",
             scene_source: str | None = None, scene_external_id: str | None = None,
             resolution: dict | None = None) -> None:
        """A film row as a synchronizer leaves it, independent metadata included.

        ``scene_match_source``/``performer_resolution`` are the columns the confirmation gate
        weighs, so a fixture that never set them could not tell "no proof was written" from
        "a proof is sitting in the row the diagnostic refused to read".
        """
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
            "categories, tags, source_text, source_filename, scene_match_source, "
            "scene_match_external_id, performer_resolution) "
            "VALUES (%s, 'telegram', %s, %s, 900, %s::jsonb, '[]'::jsonb, '[]'::jsonb, %s, %s, "
            "%s, %s, %s::jsonb) ON CONFLICT (id) DO NOTHING",
            (video_id, title, channel, json.dumps(list(cast or [])), title, f"{job_id}.mp4",
             scene_source, scene_external_id,
             json.dumps(resolution) if resolution is not None else None),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
            "VALUES (%s, 'PHASH', %s) "
            "ON CONFLICT (video_id, algorithm) DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
            (video_id, self.FP),
        )
        self.phash_job(video_id, job_id)

    def scene_credit(self, video_id: str, *, names: list[str], provider: str = "stashdb",
                     scene_id: str = "sc-9", status: str | None = None) -> None:
        """The independent metadata a trusted provider leaves on a film row.

        This is what the confirmation gate reads when it decides a cast is not the model's
        guess alone, so it is also what a diagnostic must not be blind to.
        """
        resolution: dict[str, Any] = {"performers": names, "source": provider,
                                      "method": "scene_credit"}
        if status:
            resolution["status"] = status
        self.conn.execute(
            "UPDATE videos SET scene_match_source = %s, scene_match_external_id = %s, "
            "performer_resolution = %s::jsonb WHERE id = %s",
            (provider, scene_id, json.dumps(resolution), video_id),
        )

    def phash_job(self, video_id: str, job_id: str) -> None:
        """A fingerprint run on a film, one row per run.

        ``video_phash_jobs_identity_kind_idx`` is unique on ``(video_id,
        algorithm_version, decoder_profile, job_kind)``, so a film holds a second run only
        as a different algorithm revision - how a re-stash actually arrives.
        ``video_face_decisions_parent_job_ck`` forces ``job_id`` to equal the parent id, so
        further decisions on one film are further runs, not more links to the same run.
        """
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES (%s, %s, %s, 'ffmpeg-v2', 900000000, 'phash-generation', 'done', %s, "
            "'phash', 'phash-generation', 'run-1') ON CONFLICT (id) DO NOTHING",
            (job_id, video_id, f"stash-v2.{job_id}", self.FP),
        )

    def decision(self, video_id: str, job_id: str, performer_id: str,
                 *, level: str = "auto", support: int = 3) -> None:
        # ``video_face_decisions_run_token_ck`` only accepts 16-40 lowercase hex characters, so
        # a readable placeholder token would be refused by the schema itself.
        self.phash_job(video_id, job_id)  # video_face_decisions.phash_job_id is a real foreign key
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, "
            "threshold, required_margin, level, reason, performer_id, score, support, frames_in, "
            "frames_without_face, frames_multiple_faces, frames_small_face, frames_invalid, "
            "faces_usable, run_token) "
            "VALUES (%s, %s, %s, %s, 0.7, 0.1, %s, 'auto_match', %s, 0.91, %s, 30, 2, 1, 0, 0, "
            "27, 'a1b2c3d4e5f60708') ON CONFLICT (job_id) DO NOTHING",
            (job_id, job_id, video_id, self.MODEL, level, performer_id, support),
        )

    def source_consent(self, key: str, kind: str, value: str, *, enabled: bool = True,
                       adult: bool = True, revoked: bool = False, allow: bool = False) -> None:
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources (source_key, source_kind, source_value, "
            "opt_in_enabled, adult_verified, verified_by, verified_at, revoked_at, "
            "allow_without_existing_cast) "
            "VALUES (%s, %s, %s, %s, %s, 'admin', CURRENT_TIMESTAMP, %s, %s) "
            "ON CONFLICT (source_key) DO NOTHING",
            (key, kind, value, enabled, adult, _STAMP if revoked else None, allow),
        )

    def performer_consent(self, performer_id: str, *, enabled: bool = True, adult: bool = True,
                          revoked: bool = False) -> None:
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers (performer_id, opt_in_enabled, "
            "adult_verified, verified_by, verified_at, revoked_at) "
            "VALUES (%s, %s, %s, 'admin', CURRENT_TIMESTAMP, %s) "
            "ON CONFLICT (performer_id) DO NOTHING",
            (performer_id, enabled, adult, _STAMP if revoked else None),
        )


_TABLES = ("videos", "video_phash_jobs", "video_fingerprints", "video_face_decisions",
           "performer_catalog", "performer_reference_galleries",
           "performer_lookalike_audits", "face_cast_eligible_performers",
           "face_cast_eligible_sources", "face_cast_decisions_audit",
           "face_cast_rejection_counters", "video_face_evidence")


class CauseWalkTest(PgTestCase):
    """The predicates, on rows this database actually holds."""

    VIDEO_A = "telegram:-100:20:1"
    VIDEO_B = "telegram:-100:20:2"
    VIDEO_C = "telegram:-100:20:3"
    ALICE = "stashdb:alice"
    BOB = "stashdb:robert"

    def setUp(self) -> None:
        super().setUp()
        self.seed = _Fixture(self.conn)
        patcher = patch.dict("os.environ", {
            "FACE_CAST_AUTO_MODE": "off", "FACE_CAST_AUTO_APPLY_ENABLED": "false",
            "ADULT_HUB_BIOMETRIC_ENABLED": "true", "PHASH_FACE_SHADOW_ENABLED": "true",
            # The confirmation gate has two branches and the release ships the default one;
            # pinning it here means an environment that set the flag could not turn these
            # fixtures into a verdict about a branch nobody is running.
            "FACE_CAST_INDEPENDENT_METADATA_EVIDENCE": "false",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        # Every temporal gate in these fixtures is a refusal, so a test that wants the
        # chain to reach consent says so in one place instead of faking a crop ledger.
        self.no_temporal = patch.object(auto, "_check_temporal_support", lambda *_a, **_k: None)

    def _two_films(self) -> None:
        self.seed.performer(self.ALICE, "Alice Able")
        self.seed.film(self.VIDEO_A, job_id="job-a")
        self.seed.decision(self.VIDEO_A, "job-a", self.ALICE)
        self.seed.performer(self.BOB, "Bob Beta")
        self.seed.film(self.VIDEO_B, job_id="job-b")
        self.seed.decision(self.VIDEO_B, "job-b", self.BOB)
        self.conn.commit()

    def _granted(self, *, first_cast_allowed: bool = True) -> None:
        """Every consent the gate asks for, so the chain can reach its last gate.

        The confirmation gate is the chain's final one, so a test that wants to say anything
        about it has to walk past the three consent subjects first - and the first name in an
        empty cast needs its own grant.
        """
        for performer in (self.ALICE, self.BOB):
            self.seed.performer_consent(performer)
        for video in (self.VIDEO_A, self.VIDEO_B):
            self.seed.source_consent(f"video:{video}", "video", video,
                                     allow=first_cast_allowed)
        self.seed.source_consent("channel:channel-alpha", "channel", "channel-alpha",
                                 allow=first_cast_allowed)

    def _counts(self) -> dict[str, int]:
        return {table: int(self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                for table in _TABLES}

    def test_mode_off_keeps_the_real_answer_and_still_reports_causes(self):
        self._two_films()
        report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        self.assertEqual(report["actual"]["evaluated"], 2)
        self.assertEqual(report["actual"]["by_reason"], {"mode_off": 2})
        self.assertEqual(report["actual"]["by_verdict"], {"blocked": 2})
        self.assertNotIn("items", report["actual"])
        # The causes are the gate's own, and the mode switch is not one of them.
        self.assertNotIn("mode_off", report["chain_first_refusal"])
        self.assertEqual(_decisions(report["chain_first_refusal"]), 2)
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["consent_performer_absent"], {"decisions": 2, "films": 2})
        self.assertEqual(codes["identity_clear"], {"decisions": 2, "films": 2})
        self.assertEqual(codes["job_ok"], {"decisions": 2, "films": 2})
        self.assertEqual(codes["content_plain"], {"decisions": 2, "films": 2})
        temporal = {key: value for key, value in codes.items() if key.startswith("temporal_")}
        self.assertEqual(_decisions(temporal), 2)
        self.assertNotIn("temporal_supported", temporal)
        gallery = {key: value for key, value in codes.items() if key.startswith("gallery_")}
        self.assertEqual(_decisions(gallery), 2, "every walked film states its gallery gate")
        self.assertFalse([key for key in gallery if key.startswith("gallery_gallery")],
                         "a family prefix folded into a gate's own code must appear once")
        self.assertEqual(report["films"]["decisions"], 2)
        self.assertEqual(report["films"]["distinct_in_cohort"], 2)
        self.assertFalse(report["truncated"]["cohort_clamped"])
        self.assertFalse(report["truncated"]["budget_exhausted"])
        self.assertEqual(report["consistency"]["agreed"], 2)
        self.assertEqual(report["consistency"]["diverged"], 0)
        self.assertEqual(report["consistency"]["missed_by_walk"], 0)
        self.assertEqual(report["consistency"]["real_only"], 0)
        self.assertEqual(report["consistency"]["walked_only"], 0)
        self.assertEqual(report["data_availability"]["consent_locks_held"], False)
        self.assertEqual(report["writes"], False)

    def test_a_claimed_name_is_a_collision_and_an_absent_proof_is_not_one(self):
        self._two_films()
        self.seed.performer("stashdb:impostor", "Alice Able", gallery=False)
        self.conn.commit()
        report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        codes = report["co_occurring_causes"]
        self.assertEqual(_bucket(report, "co_occurring_causes",
                                 "identity_collision_name_duplicate"),
                         {"decisions": 1, "films": 1})
        self.assertEqual(codes["identity_blocking"], {"decisions": 1, "films": 1})
        # Nothing explains the hit, and that is a separate fact from the hit itself.
        self.assertEqual(codes["identity_confirmation_absent"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["identity_clear"], {"decisions": 1, "films": 1})
        self.assertNotIn("identity_overlap_name_duplicate", codes)
        self.assertNotIn("identity_explained_only", codes)
        self.assertEqual(report["chain_first_refusal"]["ambiguous_performer_alias"],
                         {"decisions": 1, "films": 1})
        registry = report["data_availability"]["proof_registry"]
        self.assertIn("identity_links_table", registry)
        self.assertIn("performer_rows", registry)

    def test_first_refusal_and_co_occurring_causes_are_not_the_same_count(self):
        self._two_films()
        self.seed.performer("stashdb:impostor", "Alice Able", gallery=False)
        self.seed.performer_consent(self.BOB)
        self.seed.source_consent(f"video:{self.VIDEO_B}", "video", self.VIDEO_B, allow=True)
        self.seed.source_consent("channel:channel-alpha", "channel", "channel-alpha", allow=True)
        self.conn.commit()
        report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        # Alice's film stops at the identity gate, so her missing consent never becomes a
        # first refusal - and it is still counted where an operator can see it.
        self.assertEqual(report["chain_first_refusal"]["ambiguous_performer_alias"],
                         {"decisions": 1, "films": 1})
        self.assertNotIn("performer_not_opted_in", report["chain_first_refusal"])
        self.assertEqual(report["co_occurring_causes"]["consent_performer_absent"],
                         {"decisions": 1, "films": 1})
        self.assertEqual(report["co_occurring_causes"]["consent_granted"],
                         {"decisions": 1, "films": 1})
        self.assertEqual(report["consistency"]["agreed"], 2)
        self.assertEqual(report["consistency"]["diverged"], 0)

    def test_a_scene_credit_confirms_and_the_walk_judges_the_row_the_gate_judges(self):
        """The film row may not be narrower than the one the writer judges.

        ``performer_resolution`` is what the confirmation gate weighs. Left out of the walk's
        read, this same cohort reported ``no_independent_confirmation`` where the chain says
        ``would_apply``, never named the confirming family, and still called itself agreed.
        """
        self._two_films()
        self._granted()
        self.seed.scene_credit(self.VIDEO_A, names=["Alice Able"])
        self.conn.commit()
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        self.assertEqual(report["chain_first_refusal"]["would_apply"],
                         {"decisions": 1, "films": 1})
        self.assertEqual(report["chain_first_refusal"]["no_independent_confirmation"],
                         {"decisions": 1, "films": 1}, "the film with no proof stays unproved")
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["confirmation_scene_match"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["confirmation_missing"], {"decisions": 1, "films": 1})
        self.assertNotIn("confirmation_contradicted", codes)
        self.assertEqual(report["consistency"]["agreed"], 2)
        self.assertEqual(report["consistency"]["diverged"], 0)
        self.assertEqual(report["consistency"]["missed_by_walk"], 0)
        # The confirming string carries a provider and a scene id, so it is a family here only.
        dumped = json.dumps(report, sort_keys=True, default=str).lower()
        for secret in ("sc-9", "alice", "stashdb", self.VIDEO_A.lower()):
            self.assertNotIn(secret, dumped)

    def test_a_resolution_that_names_somebody_else_is_a_conflict_not_an_absent_proof(self):
        """The two confirmation refusals are different answers to an operator's question."""
        self._two_films()
        self._granted()
        self.seed.scene_credit(self.VIDEO_A, names=["Someone Else"])
        self.conn.commit()
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        self.assertEqual(report["chain_first_refusal"]["conflicting_metadata_sources"],
                         {"decisions": 1, "films": 1})
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["confirmation_contradicted"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["confirmation_missing"], {"decisions": 1, "films": 1})
        self.assertNotIn("confirmation_scene_match", codes)
        self.assertEqual(report["consistency"]["agreed"], 2)
        self.assertEqual(report["consistency"]["missed_by_walk"], 0)

    def test_a_late_gate_the_walk_answers_differently_is_not_reported_as_agreement(self):
        """A cast that already holds the name is refused for that reason, not for none."""
        self._two_films()
        self._granted()
        # One film already carries the candidate, the other carries somebody else, so the
        # two non-empty cast states are told apart rather than both called "already cast".
        for video, cast in ((self.VIDEO_A, ["Alice Able"]), (self.VIDEO_B, ["Cara Gamma"])):
            self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                              (json.dumps(cast), video))
        self.conn.commit()
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        self.assertEqual(report["chain_first_refusal"]["already_in_cast"],
                         {"decisions": 1, "films": 1})
        self.assertEqual(report["chain_first_refusal"]["no_independent_confirmation"],
                         {"decisions": 1, "films": 1})
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["already_in_cast"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["cast_nonempty_candidate_absent"], {"decisions": 1, "films": 1})
        self.assertNotIn("cast_empty", codes)
        self.assertEqual(report["consistency"]["agreed"], 2)
        self.assertEqual(report["consistency"]["diverged"], 0)

    def test_a_decision_the_catalogue_cannot_answer_is_not_a_measured_clean_identity(self):
        """An abstaining predicate leaves an empty hit set; calling that "clear" is a lie."""
        self._two_films()
        self.seed.film(self.VIDEO_C, job_id="job-c")
        self.seed.decision(self.VIDEO_C, "job-c", "stashdb:nobody")
        self.conn.commit()
        report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["identity_unexamined"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["identity_clear"], {"decisions": 2, "films": 2})
        self.assertEqual(report["chain_first_refusal"]["performer_inactive_or_missing"],
                         {"decisions": 1, "films": 1})
        self.assertEqual(report["consistency"]["agreed"], 3,
                         "the abstention is a stage of its own, so it can be compared")

    def test_consent_refusal_is_the_gate_reason_once_the_chain_reaches_it(self):
        self._two_films()
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        self.assertEqual(report["chain_first_refusal"],
                         {"performer_not_opted_in": {"decisions": 2, "films": 2}})
        self.assertEqual(report["consistency"]["agreed"], 2)

    def test_revocation_a_disabled_row_and_no_row_at_all_are_told_apart(self):
        self._two_films()
        self.seed.performer_consent(self.ALICE, revoked=True)
        self.seed.performer_consent(self.BOB, enabled=False)
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["consent_performer_revoked"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["consent_performer_invariant_revoked"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["consent_performer_disabled"], {"decisions": 1, "films": 1})
        self.assertNotIn("consent_performer_absent", codes)
        self.assertEqual(_decisions(report["chain_first_refusal"]), 2)
        registry = report["data_availability"]["proof_registry"]
        self.assertEqual(registry["performer_revoked"], 1)
        self.assertEqual(registry["performer_opt_in_while_revoked"], 1)

    def test_a_source_that_never_granted_and_a_channel_that_revoked_are_apart(self):
        self._two_films()
        self.seed.performer_consent(self.ALICE)
        self.seed.performer_consent(self.BOB)
        self.seed.source_consent(f"video:{self.VIDEO_A}", "video", self.VIDEO_A)
        self.seed.source_consent("channel:channel-alpha", "channel", "channel-alpha",
                                 revoked=True)
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        codes = report["co_occurring_causes"]
        self.assertEqual(codes["consent_material_absent"], {"decisions": 1, "films": 1})
        self.assertEqual(codes["consent_channel_revoked"], {"decisions": 2, "films": 2})
        self.assertEqual(report["chain_first_refusal"]["material_not_opted_in"]["decisions"], 1)
        self.assertEqual(report["chain_first_refusal"]["source_not_opted_in"]["decisions"], 1)

    def test_two_decisions_on_one_film_are_still_one_film(self):
        self._two_films()
        self.seed.decision(self.VIDEO_A, "job-a2", self.ALICE)
        self.conn.commit()
        report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        self.assertEqual(report["films"]["decisions"], 3)
        self.assertEqual(report["films"]["distinct_in_cohort"], 2)
        self.assertEqual(report["films"]["walked"], 3)
        self.assertEqual(report["films"]["distinct_walked"], 2)
        self.assertEqual(_decisions(report["chain_first_refusal"]), 3)
        self.assertEqual(report["co_occurring_causes"]["consent_performer_absent"],
                         {"decisions": 3, "films": 2})

    def test_a_first_cast_needs_its_own_grant_and_says_which_subject_withheld_it(self):
        self._two_films()
        self.seed.performer_consent(self.ALICE)
        self.seed.performer_consent(self.BOB)
        for video in (self.VIDEO_A, self.VIDEO_B):
            self.seed.source_consent(f"video:{video}", "video", video)
        self.seed.source_consent("channel:channel-alpha", "channel", "channel-alpha")
        with self.no_temporal:
            report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        codes = report["co_occurring_causes"]
        # Both films have an empty cast and no grant allows the first name.
        self.assertEqual(codes["consent_first_cast_gate_applies"], {"decisions": 2, "films": 2})
        self.assertEqual(codes["consent_first_cast_not_allowed_material"],
                         {"decisions": 2, "films": 2})
        self.assertEqual(report["chain_first_refusal"]["source_requires_existing_cast"],
                         {"decisions": 2, "films": 2})
        self.assertEqual(codes["cast_empty"], {"decisions": 2, "films": 2})

    def _paid(self, **kw: Any) -> tuple[dict[str, Any], int]:
        """The report, and the number of statements the server really saw."""
        counter = _CountingConn(self.conn)
        report = causes.cohort_cause_diagnostics(counter, **kw)
        return report, len(counter.heads)

    def test_clamp_and_budget_are_reported_instead_of_hidden(self):
        self._two_films()
        tight = causes.cohort_cause_diagnostics(self.conn, limit=1)
        self.assertTrue(tight["truncated"]["cohort_clamped"])
        self.assertEqual(tight["films"]["decisions_in_window"], 2)
        self.assertEqual(tight["films"]["films_in_window"], 2)
        self.assertEqual(tight["films"]["decisions"], 1)
        self.assertEqual(tight["limits"]["max_decisions"], causes.MAX_CAUSE_DECISIONS)

        # A ceiling below the reused dry-run's own first two statements refuses the section
        # before it selects: the run costs nothing and says it read nothing.
        starved, sent = self._paid(limit=10, max_queries=1)
        self.assertEqual(sent, 0)
        self.assertEqual(starved["limits"]["queries_used"], 0)
        self.assertEqual(starved["actual"], {})
        self.assertTrue(starved["truncated"]["budget_exhausted"])
        self.assertTrue(starved["truncated"]["cohort_unread"])
        self.assertEqual(starved["films"]["walked"], 0)

        # The numbers a starved run never measured are absent, not zero: an operator reading
        # ``decisions: 0`` would conclude the cohort is empty, which this run does not know.
        for key in ("decisions", "distinct_in_cohort", "decisions_in_window", "films_in_window"):
            self.assertIsNone(starved["films"][key], key)
        for key in ("cohort_clamped", "decisions_not_walked"):
            self.assertIsNone(starved["truncated"][key], key)
        for key in ("real_verdicts_read", "window_census_read", "proof_registry_read"):
            self.assertIs(starved["data_availability"][key], False, key)
        self.assertEqual(starved["chain_first_refusal"], {})
        self.assertEqual(starved["co_occurring_causes"], {})
        self.assertEqual(causes.report_violations(starved), [],
                         "nulls and codes only: an unread section still passes the emission guard")

    def test_the_ledger_is_the_number_of_statements_the_database_really_saw(self):
        """budget53 F1: ``queries_used`` is the run's cost, measured at the server."""
        self._two_films()
        for ceiling in (1, 2, 3, 5, 9, 17, 33, 65, 200,
                        causes.DEFAULT_QUERY_BUDGET, causes.MAX_QUERY_BUDGET):
            with self.subTest(ceiling=ceiling):
                report, sent = self._paid(limit=10, max_queries=ceiling)
                self.assertEqual(report["limits"]["queries_used"], sent,
                                 "the ledger counts the statements that went out, no more, no less")
                self.assertLessEqual(sent, ceiling, "no ceiling may be overshot by one statement")
                self.assertLessEqual(report["films"]["walked"], 2)
                availability = report["data_availability"]
                if not availability["real_verdicts_read"]:
                    self.assertIsNone(report["films"]["decisions"])
                    self.assertIsNone(report["truncated"]["decisions_not_walked"])
                    self.assertEqual(report["actual"], {})
                if not availability["window_census_read"]:
                    self.assertIsNone(report["films"]["decisions_in_window"])
                    self.assertIsNone(report["truncated"]["cohort_clamped"])
                if not availability["proof_registry_read"]:
                    self.assertEqual(availability["proof_registry"], {})
                self.assertEqual(causes.report_violations(report), [])
                self.assertFalse(report["writes"])

        # The whole run at the largest allowed ceiling: it finishes, and its cost is a number of
        # real statements rather than the grouped estimate the ledger used to keep.
        full, total = self._paid(limit=10, max_queries=causes.MAX_QUERY_BUDGET)
        self.assertFalse(full["truncated"]["budget_exhausted"])
        self.assertEqual(full["films"]["walked"], 2)
        self.assertEqual(full["consistency"]["checked"], 2)
        self.assertLess(total, causes.MAX_QUERY_BUDGET)
        self.assertEqual(total, full["limits"]["queries_used"])

    def test_the_reused_dry_run_and_the_census_are_metered_from_their_first_select(self):
        """Neither section is billed after the fact, and neither can outgrow the ceiling."""
        self._two_films()
        # The cheap shape: the reused dry-run plus its window census, no walk. Its statement
        # count is the yardstick every following ceiling is derived from, because the number is
        # a property of this schema and this cohort, not of the plan the diagnostics guess at.
        plain, cheap = self._paid(limit=10, walk=False)
        self.assertEqual(plain["limits"]["queries_used"], cheap)
        self.assertFalse(plain["truncated"]["budget_exhausted"])
        self.assertEqual(plain["films"]["decisions"], 2)
        dry_run_cost = cheap - 1
        self.assertGreater(dry_run_cost, 2,
                           "the reused dry-run sends more than the two reads the old ledger billed")

        # One statement short of the reused dry-run: the meter stops it mid-flight, so the
        # section reads as unread even though the run did pay for statements.
        report, sent = self._paid(limit=10, max_queries=dry_run_cost - 1)
        self.assertEqual(sent, dry_run_cost - 1)
        self.assertEqual(report["limits"]["queries_used"], sent)
        self.assertFalse(report["data_availability"]["real_verdicts_read"])
        self.assertIsNone(report["films"]["decisions"])
        self.assertTrue(report["truncated"]["cohort_unread"])

        # Exactly the dry-run and its census: both sections read, the walk refused before its
        # first SELECT. The cohort list is the next statement, and this ceiling does not buy it.
        report, sent = self._paid(limit=10, max_queries=cheap)
        self.assertEqual(sent, cheap)
        self.assertTrue(report["data_availability"]["real_verdicts_read"])
        self.assertTrue(report["data_availability"]["window_census_read"])
        self.assertTrue(report["truncated"]["cohort_unread"])
        self.assertEqual(report["films"]["walked"], 0)
        self.assertEqual(report["films"]["decisions"], 2)
        self.assertEqual(report["truncated"]["decisions_not_walked"], 2)

        # One more buys the cohort list and nothing after it: the rows are known, unjudged.
        report, sent = self._paid(limit=10, max_queries=cheap + 1)
        self.assertEqual(sent, cheap + 1)
        self.assertEqual(report["films"]["walked"], 0)
        self.assertEqual(report["truncated"]["rows_abandoned_mid_walk"], 0)
        self.assertEqual(report["consistency"]["checked"], 0)

    def test_a_walked_row_sends_more_statements_than_the_plan_reserved_for_it(self):
        """The confirmed bypass: the chain a row replays reads nested helpers of its own."""
        self._two_films()
        _, cheap = self._paid(limit=1, walk=False)
        #: what the grouped ledger priced as one step: the film row plus "the chain".
        plan_for_a_row = 1 + 7
        finished = None
        for slack in range(1, 120):
            report, sent = self._paid(limit=1, max_queries=cheap + 1 + slack)
            self.assertEqual(sent, report["limits"]["queries_used"],
                             "every statement of the chain is on the ledger")
            self.assertLessEqual(sent, cheap + 1 + slack)
            if not report["truncated"]["budget_exhausted"]:
                finished = slack
                break
        self.assertIsNotNone(finished, "no ceiling under 120 statements finished the run")
        self.assertGreater(finished, plan_for_a_row,
                           "if a row fits the plan's reservation, the pinned bypass is gone")

        # Inside a row the ceiling still binds: the walk stops at a gate and books the row as
        # abandoned rather than comparing half a chain against the gate's answer. The plan gate
        # refuses the chain step *before* it sends, so those statements are never issued.
        report, sent = self._paid(limit=1, max_queries=cheap + 5)
        self.assertEqual(sent, cheap + 2, "the refused step sent nothing of itself")
        self.assertEqual(report["films"]["walked"], 1)
        self.assertEqual(report["truncated"]["rows_abandoned_mid_walk"], 1)
        self.assertEqual(report["consistency"]["not_compared"], 1)
        self.assertEqual(report["consistency"]["checked"], 0)
        self.assertEqual(report["consistency"]["diverged"], 0)
        self.assertEqual(report["chain_first_refusal"], {},
                         "a row the meter stopped is not a row whose chain answer was measured")
        self.assertEqual(report["films"]["decisions"], 1,
                         "the cohort facts the run did pay for survive a ceiling cut in the walk")

    def test_an_unrequested_walk_says_it_was_not_asked_for(self):
        self._two_films()
        actual_only = causes.cohort_cause_diagnostics(self.conn, limit=10, walk=False)
        self.assertTrue(actual_only["truncated"]["walk_skipped"])
        self.assertEqual(actual_only["chain_first_refusal"], {})
        self.assertEqual(actual_only["actual"]["by_reason"], {"mode_off": 2})
        self.assertEqual(actual_only["consistency"]["checked"], 0)
        self.assertEqual(actual_only["consistency"]["not_compared"], 0)
        self.assertNotIn("real_only", actual_only["consistency"])
        # The cohort's own facts come from the reused dry-run, so they do not depend on a walk
        # that was skipped: a number about the data must not move with the diagnostic's cost.
        self.assertEqual(actual_only["films"]["distinct_in_cohort"], 2)
        self.assertEqual(actual_only["films"]["decisions"], 2)
        self.assertEqual(actual_only["films"]["decisions_in_window"], 2)
        self.assertEqual(actual_only["data_availability"]["proof_registry"], {})
        self.assertIs(actual_only["data_availability"]["proof_registry_read"], False)

    def test_no_write_and_no_identifier_leaves_the_process(self):
        self._two_films()
        before = self._counts()
        report = causes.cohort_cause_diagnostics(self.conn, limit=10)
        dumped = json.dumps(report, sort_keys=True, default=str)
        self.assertEqual(before, self._counts())
        self.assertEqual(causes.report_violations(report), [], dumped[:400])
        for secret in (self.VIDEO_A, self.VIDEO_B, "alice", "Alice", "stashdb", "robert",
                       _Fixture.FP, "channel-alpha", "a1b2c3d4e5f60708", "impostor"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret.lower(), dumped.lower())

    def test_the_shipped_command_reports_from_the_image_entry_point(self):
        self._two_films()
        before = self._counts()
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = cli.main(["--limit", "10", "--db-url", TEST_URL])
        payload = json.loads(stream.getvalue())
        self.assertEqual(code, 0, stream.getvalue()[:400])
        self.assertIs(payload["ok"], True)
        self.assertIs(payload["read_only"], True)
        self.assertEqual(causes.report_violations(payload), [])
        execution = payload["execution"]
        heads = execution["statement_heads"]
        # The whole session is accounted, the helper's own prologue included: the transaction
        # is shown beginning, being asked, and being ended - not assumed to have been.
        self.assertEqual(heads.get("begin"), 1, heads)
        self.assertEqual(heads.get("show"), 2, "the prologue's check and the run's verdict")
        self.assertEqual(heads.get("rollback"), 1)
        self.assertEqual(execution["statements_total"],
                         execution["statements_guarded"] + 4, sorted(heads))
        READ_HEADS = ("select", "show", "begin", "rollback", "with")
        # ``with`` is not a slip: the lookalike freshness read the gate itself uses is a CTE,
        # and the statement guard's allowlist accepts it as the read it is.
        self.assertFalse([key for key in heads if key not in READ_HEADS],
                         f"only read heads may reach the database: {sorted(heads)}")
        self.assertEqual(payload["actual"]["by_reason"], {"mode_off": 2})
        self.assertEqual(before, self._counts())

    def test_the_command_reports_the_same_cost_the_server_saw(self):
        """The CLI end of the ceiling: ledger, guard and server agree on one number."""
        self._two_films()
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = cli.main(["--limit", "10", "--budget", "3", "--db-url", TEST_URL])
        payload = json.loads(stream.getvalue())
        self.assertEqual(code, 0, stream.getvalue()[:400])
        self.assertEqual(payload["limits"]["queries_used"], 3,
                         "three statements were bought, three went out, no fourth")
        self.assertEqual(payload["execution"]["statements_guarded"], 5,
                         "the guard passed the metered reads plus SHOW and ROLLBACK")
        self.assertIs(payload["data_availability"]["real_verdicts_read"], False)
        self.assertIsNone(payload["films"]["decisions"])
        self.assertTrue(payload["ok"], "a run that spent its ceiling is still a run that read")

    def test_a_session_that_cannot_end_is_a_report_and_not_a_traceback(self):
        """A ROLLBACK that raises may not turn the shipped command into a stack trace."""
        self._two_films()
        before = self._counts()
        real_close = gain.close_session

        def dying_close(conn: Any) -> None:
            # The session is released first: what this stands for is the server or the socket
            # going away on the way out, not a connection this test leaked.
            real_close(conn)
            raise RuntimeError("the session died while ending the transaction")

        stream = io.StringIO()
        with patch.object(gain, "close_session", dying_close), redirect_stdout(stream):
            code = cli.main(["--limit", "10", "--db-url", TEST_URL])
        printed = stream.getvalue()
        self.assertNotIn("Traceback", printed)
        payload = json.loads(printed)
        self.assertEqual(code, 1, printed[:400])
        self.assertEqual(payload["execution"]["rollback"], "failed")
        self.assertEqual(payload["execution"]["rollback_error"], "runtime_error")
        self.assertEqual(payload["error"], "rollback_runtime_error")
        self.assertEqual(payload["error_origin"], "close_session")
        self.assertIs(payload["ok"], False)
        self.assertEqual(payload["mode"], "error")
        self.assertIs(payload["read_only"], True,
                      "the reads that ran were inside a session the server declared read only")
        # The refused statement is on the guard's list and never reached the server, so the
        # ledger stays one SHOW and one ROLLBACK short of it either way.
        self.assertEqual(payload["execution"]["statement_heads"]["rollback"], 1)
        self.assertEqual(payload["execution"]["statements_guarded"],
                         payload["limits"]["queries_used"] + 2)
        self.assertEqual(causes.report_violations(payload), [])
        self.assertEqual(before, self._counts(), "a dying session still wrote nothing")

    def test_a_session_that_never_opened_does_not_claim_to_have_been_read_only(self):
        """A bad URL is a report, and an honest one: nothing was read, nothing was guarded."""
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = cli.main(["--limit", "2", "--db-url", "mysql://not-a-postgres-url"])
        printed = stream.getvalue()
        self.assertNotIn("Traceback", printed)
        payload = json.loads(printed)
        self.assertEqual(code, 1)
        self.assertEqual(payload["mode"], "error")
        self.assertEqual(payload["error"], "value_error")
        self.assertEqual(payload["error_origin"], "connect")
        self.assertIs(payload["ok"], False)
        # The old report said ``read_only: true`` about a run that never had a transaction.
        self.assertIs(payload["read_only"], False)
        self.assertEqual(payload["reads_completed"], 0)
        self.assertEqual(payload["execution"]["statements_total"], 0)
        self.assertEqual(payload["execution"]["statements_guarded"], 0)
        self.assertEqual(causes.report_violations(payload), [])
        self.assertEqual(len(printed.strip().splitlines()), 1, "one JSON line, no prose")

    def test_the_command_reports_a_refused_run_without_a_traceback(self):
        self._two_films()
        before = self._counts()
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = cli.main(["--hours", "0", "--db-url", TEST_URL])
        payload = json.loads(stream.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["mode"], "error")
        # Codes, not a class name or a traceback: the printed report obeys its own guard.
        self.assertEqual(payload["error"], "value_error")
        self.assertEqual(payload["error_origin"], "impact_window")
        self.assertEqual(payload["reads_completed"], 0, "a bad window must not reach the database")
        self.assertIs(payload["read_only"], True)
        self.assertEqual(causes.report_violations(payload), [])
        self.assertEqual(payload["execution"]["statement_heads"].get("rollback"), 1)
        # A session that opened and was refused before its first guarded read is visible as
        # exactly that: the four prologue statements, then only the rollback that ended it.
        self.assertEqual(payload["execution"]["statements_total"], 5)
        self.assertEqual(payload["execution"]["statements_guarded"], 1)
        self.assertEqual(before, self._counts())

    def test_an_unknown_source_never_reaches_the_database(self):
        self._two_films()
        with self.assertRaises(SystemExit):
            cli.main(["--source", "telegram", "--db-url", TEST_URL])


if __name__ == "__main__":
    unittest.main()
