"""D58/D59: SHADOW measures; it must not keep who the matcher thought it saw.

The audit table was written in SHADOW exactly as in AUTO, so a measurement run
left a permanent record of the candidate, the person's name and the whole cast
list per film - without a proposal and without any cast change. This module holds
the requirement: in SHADOW the database keeps aggregate results and reasons only.

Everything here is synthetic: fixed ids such as ``stashdb:alice`` and the string
``Alice Able`` stand in for a person, and the faces come from a fake gallery.
"""

from __future__ import annotations

import json
import logging
import os
import unittest
from unittest.mock import patch

from common.face_cast_auto import evaluate_and_apply_face_cast, normalize_source_key
from common.face_run_attribution import new_run_token
from common.video_face_evidence import store_moments
from pg_helper import PgTestCase
from resolver import face_shadow

VIDEO = "telegram:-100:30:1"
MODEL = "buffalo_l"
FP = "0123456789abcdef"


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class ShadowIsolationTest(PgTestCase):
    """SHADOW keeps results, not people."""

    def setUp(self) -> None:
        super().setUp()
        face_shadow._GALLERY_CACHE["inputs"] = None
        face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
        face_shadow._GALLERY_CACHE["model_version"] = ""
        self.addCleanup(self._reset_gallery_cache)

    @staticmethod
    def _reset_gallery_cache() -> None:
        face_shadow._GALLERY_CACHE["inputs"] = None
        face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
        face_shadow._GALLERY_CACHE["model_version"] = ""

    # -- fixtures ---------------------------------------------------------

    def _seed_ready_environment(
        self,
        *,
        video_id: str = VIDEO,
        job_id: str = "j30",
        run_id: str = "run-d58",
        performer_id: str = "stashdb:alice",
        performer_name: str = "Alice Able",
        channel_name: str = "channel-alpha",
        existing_cast: list[str] | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers,"
            " categories, tags, scene_match_source, scene_match_external_id,"
            " performer_resolution)"
            " VALUES (%s, 'telegram', 'Clean Studio Scene', %s, 900, %s::jsonb,"
            " '[]'::jsonb, '[]'::jsonb, 'stashdb', 'sc-1', %s::jsonb)"
            " ON CONFLICT (id) DO NOTHING",
            (
                video_id,
                channel_name,
                json.dumps(list(existing_cast or [])),
                json.dumps({"performers": [performer_name]}),
            ),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
            " VALUES (%s, 'PHASH', %s) ON CONFLICT (video_id, algorithm)"
            " DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
            (video_id, FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind,"
            " run_id) VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000,"
            " 'phash-generation', 'done', %s, 'phash', 'phash-generation', %s)"
            " ON CONFLICT (id) DO NOTHING",
            (job_id, video_id, FP, run_id),
        )
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s, 'stashdb', 'alice', %s, true) ON CONFLICT (id) DO NOTHING",
            (performer_id, performer_name),
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status,"
            " centroid, embedding_dimensions, reference_image_count, unique_image_count,"
            " single_face_count, accepted_reference_count, excluded_reference_count,"
            " consensus_threshold, minimum_support, minimum_coverage,"
            " reference_set_updated_at, built_at)"
            " VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8,"
            " now() - interval '2 hours', now() - interval '2 hours')"
            " ON CONFLICT (performer_id) DO NOTHING",
            (performer_id, MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count,"
            " group_count, member_count, centroid_threshold, individual_threshold)"
            " VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
            " ON CONFLICT (audit_key) DO NOTHING"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers (performer_id, opt_in_enabled,"
            " adult_verified, verified_by, verified_at)"
            " VALUES (%s, true, true, 'admin', CURRENT_TIMESTAMP)"
            " ON CONFLICT (performer_id) DO NOTHING",
            (performer_id,),
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources (source_key, source_kind, source_value,"
            " opt_in_enabled, adult_verified, verified_by, verified_at)"
            " VALUES (%s, 'channel', %s, true, true, 'admin', CURRENT_TIMESTAMP),"
            "        (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP)"
            " ON CONFLICT (source_key) DO NOTHING",
            (
                normalize_source_key("channel", channel_name), channel_name,
                normalize_source_key("video", video_id), video_id,
            ),
        )
        self.conn.commit()

    def _settings(self, mode: str) -> None:
        """What the panel writes when a person chooses a mode."""
        self.conn.execute(
            "INSERT INTO face_cast_settings (id, schedule_analysis_enabled,"
            " auto_apply_enabled, auto_mode, updated_by)"
            " VALUES (1, true, %s, %s, 'operator')"
            " ON CONFLICT (id) DO UPDATE SET auto_mode = EXCLUDED.auto_mode,"
            " auto_apply_enabled = EXCLUDED.auto_apply_enabled, updated_by = 'operator'",
            (mode == "auto", mode),
        )
        self.conn.commit()

    def _env(self, *, apply_enabled: str = "false") -> dict[str, str]:
        return {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "off",
            "FACE_CAST_AUTO_APPLY_ENABLED": apply_enabled,
        }

    def _summary(self, *, performer_id: str = "stashdb:alice", level: str = "auto") -> dict:
        return {"level": level, "performer_id": performer_id, "score": 0.91,
                "margin": 0.25, "support": 3}

    def _payload(self, *, video_id: str = VIDEO) -> dict:
        return {"model_version": MODEL, "video_id": video_id,
                "observations": [{"timestamp_s": 5.0}, {"timestamp_s": 25.0}]}

    def _store_decision(self, job_id: str = "j30") -> None:
        face_shadow.store_decision(
            self.db_url, job_id, self._payload(), self._summary(),
        )

    def _record_moments(self, job_id: str = "j30",
                        stamps: list[float] | None = None) -> None:
        """The durable ledger an auto write is graded on (raport-review59-2612 B3)."""
        stamps = [5.0, 25.0] if stamps is None else stamps
        with self.conn:
            store_moments(self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=VIDEO,
                          moments=[{"timestamp_seconds": stamp, "box_min_side": 96,
                                    "detector_score": 0.8,
                                    "image_bytes": ("crop-%s" % stamp).encode()
                                    if index == len(stamps) else None}
                                   for index, stamp in enumerate(stamps, start=1)],
                          model_version=MODEL)

    def _audit_rows(self) -> list[tuple]:
        return self.conn.execute(
            "SELECT mode, outcome, performer_id, performer_name, cast_before, cast_after,"
            " added_names FROM face_cast_decisions_audit ORDER BY decision_id"
        ).fetchall()

    def _decision(self, job_id: str = "j30") -> tuple | None:
        return self.conn.execute(
            "SELECT level, reason, performer_id FROM video_face_decisions WHERE job_id = %s",
            (job_id,),
        ).fetchone()

    def _verdict(self, job_id: str = "j30") -> tuple | None:
        return self.conn.execute(
            "SELECT auto_gate, auto_gate_reason FROM video_face_decisions"
            " WHERE job_id = %s", (job_id,)).fetchone()

    # -- D58: the leak ----------------------------------------------------

    def test_a_shadow_would_apply_run_keeps_no_person_and_no_cast(self):
        """A SHADOW run that would have applied must leave no personal record."""
        self._seed_ready_environment()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True):
            # The pipeline stores the decision under the same environment the gates
            # read: the mode is resolved once, from the panel row and the kill switches.
            self._store_decision()
            outcome = evaluate_and_apply_face_cast(
                self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.conn.commit()

        self.assertEqual(outcome["outcome"], "shadow_would_apply")
        self.assertEqual(self._audit_rows(), [],
                         "SHADOW wrote the candidate, the name or the cast list into the audit")
        decision = self._decision()
        self.assertEqual(decision[0], "auto", "the result itself is kept")
        self.assertIsNone(decision[2],
                          "the candidate id next to a film is a permanent candidate-film link")
        self.assertEqual(self._cast(), [], "SHADOW never changes the cast")

    def test_a_shadow_blocked_run_keeps_the_reason_but_not_the_person(self):
        self._seed_ready_environment()
        self.conn.execute(
            "DELETE FROM face_cast_eligible_performers WHERE performer_id = 'stashdb:alice'")
        self.conn.commit()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True):
            # The pipeline stores the decision under the same environment the gates
            # read: the mode is resolved once, from the panel row and the kill switches.
            self._store_decision()
            outcome = evaluate_and_apply_face_cast(
                self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.conn.commit()

        self.assertEqual(outcome["outcome"], "blocked")
        self.assertEqual(self._audit_rows(), [], "a blocked SHADOW run names nobody")
        gate = self._gate()
        self.assertEqual(gate[0], "blocked")
        self.assertEqual(gate[1], "performer_not_opted_in")

    def test_a_shadow_already_in_cast_run_keeps_the_verdict_only(self):
        self._seed_ready_environment(existing_cast=["Alice Able"])
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True):
            # The pipeline stores the decision under the same environment the gates
            # read: the mode is resolved once, from the panel row and the kill switches.
            self._store_decision()
            outcome = evaluate_and_apply_face_cast(
                self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.conn.commit()

        self.assertEqual(outcome["outcome"], "already_in_cast")
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._gate(), ("already_in_cast", "already_in_cast"))

    def test_a_full_shadow_run_through_the_resolver_stores_no_artefact(self):
        """The scheduled path: decision, verdict, nothing else."""
        self._seed_ready_environment()
        self._settings("shadow")
        vector = (1.0, 0.0, 0.0, 0.0)
        payload = {
            "status": "ok",
            "video_id": VIDEO,
            "model_version": MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 5.0},
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 25.0},
            ],
        }
        with patch.dict(os.environ, self._env(), clear=True):
            summary = face_shadow.evaluate_face_shadow(
                self.db_url, "j30", payload,
                # A rival gallery is what makes the margin real; without it every
                # single candidate is 'margin_too_small'.
                gallery_loader=lambda _c: (
                    {"stashdb:alice": vector, "stashdb:bob": (0.0, 1.0, 0.0, 0.0)},
                    set(),
                ),
            )
        self.conn.commit()

        self.assertEqual(summary["level"], "auto")
        self.assertEqual(summary["auto_cast"]["outcome"], "shadow_would_apply")
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._evidence_rows(), [], "no crop is kept in SHADOW")
        self.assertEqual(self._proposal_rows(), [], "no proposal is queued in SHADOW")
        decision = self._decision()
        self.assertEqual(decision[0], "auto")
        self.assertIsNone(decision[2], "no candidate id is kept in SHADOW")
        self.assertEqual(self._gate(), ("would_apply", "shadow_simulated"))
        self.assertEqual(self._cast(), [])

    # -- D59: retries, and no reuse of an old result -----------------------

    def test_a_repeated_shadow_attempt_counts_once(self):
        self._seed_ready_environment()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True):
            for _ in range(3):
                face_shadow.store_decision(
                    self.db_url, "j30", self._payload(), self._summary(),
                )
                evaluate_and_apply_face_cast(
                    self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                    summary=self._summary(), shadow_payload=self._payload(),
                )
                # Each attempt commits like a finished job, so the next one is a
                # retry of the same film rather than an open transaction.
                self.conn.commit()
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM video_face_decisions WHERE video_id = %s", (VIDEO,)
            ).fetchone()[0],
            1,
            "a retried job replaces its own row instead of inventing a new film",
        )
        self.assertEqual(self._gate(), ("would_apply", "shadow_simulated"))

    def test_switching_to_auto_does_not_read_the_shadow_result_as_evidence(self):
        self._seed_ready_environment()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True):
            shadow = evaluate_and_apply_face_cast(
                self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.assertEqual(shadow["outcome"], "shadow_would_apply")

        self._settings("auto")
        self._record_moments()
        with patch.dict(os.environ, self._env(apply_enabled="true"), clear=True):
            auto = evaluate_and_apply_face_cast(
                self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.conn.commit()

        self.assertEqual(auto["outcome"], "applied",
                         "the shadow verdict is not an already-applied decision")
        self.assertEqual(self._cast(), ["Alice Able"])

    def test_a_legacy_shadow_audit_row_is_not_an_applied_decision(self):
        """A database written by the previous build must not block a real apply."""
        self._seed_ready_environment()
        self._settings("auto")
        with self.conn:
            self.conn.execute(
                "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id,"
                " performer_id, performer_name, source_kind, run_id, mode, outcome, reason,"
                " cast_before, cast_after, added_names, cast_action, decided_by)"
                " VALUES ('run-d58', 'j30', %s, 'stashdb:alice', 'Alice Able',"
                " 'phash-generation', 'run-d58', 'shadow', 'shadow_would_apply',"
                " 'shadow_simulated', '[]'::jsonb, '[\"Alice Able\"]'::jsonb,"
                " '[\"Alice Able\"]'::jsonb, 'cast_first', 'auto-cast')",
                (VIDEO,),
            )
        self._record_moments()
        with patch.dict(os.environ, self._env(apply_enabled="true"), clear=True):
            auto = evaluate_and_apply_face_cast(
                self.conn, job_id="j30", run_token=_run_token_for("j30"), video_id=VIDEO,
                summary=self._summary(), shadow_payload=self._payload(),
            )
        self.conn.commit()
        self.assertEqual(auto["outcome"], "applied")
        self.assertEqual(self._cast(), ["Alice Able"])

    # -- D60: the switches, the failures and the next stage ----------------

    def test_no_combination_of_settings_changes_what_shadow_stores(self):
        """D59: the extra switches cannot widen SHADOW, so all four agree."""
        states = []
        for evidence in ("false", "true"):
            for proposals in ("false", "true"):
                for recovery in ("1", "24"):
                    with self.subTest(evidence=evidence, proposals=proposals,
                                      recovery=recovery):
                        self._seed_ready_environment()
                        self._settings("shadow")
                        vector = (1.0, 0.0, 0.0, 0.0)
                        payload = {
                            "status": "ok",
                            "video_id": VIDEO,
                            "model_version": MODEL,
                            "frames": {"frames_in": 25},
                            "observations": [
                                {"embedding": list(vector), "box_min_side": 120,
                                 "timestamp": 5.0},
                                {"embedding": list(vector), "box_min_side": 120,
                                 "timestamp": 25.0},
                            ],
                        }
                        env = {
                            **self._env(),
                            # The 0.8.2-removed switches, set here to prove they
                            # cannot widen what SHADOW keeps.
                            "FACE_CAST_SHADOW_EVIDENCE_ENABLED": evidence,
                            "FACE_CAST_SHADOW_PROPOSALS_ENABLED": proposals,
                            "FACE_ANALYSIS_RECOVERY_HOURS": recovery,
                        }
                        gallery = {"stashdb:alice": vector,
                                   "stashdb:bob": (0.0, 1.0, 0.0, 0.0)}
                        with patch.dict(os.environ, env, clear=True):
                            face_shadow.evaluate_face_shadow(
                                self.db_url, "j30", payload,
                                gallery_loader=lambda _c, g=gallery: (g, set()),
                            )
                        self.conn.commit()
                        state = (
                            self._audit_rows(),
                            self._evidence_rows(),
                            self._proposal_rows(),
                            self._decision(),
                            self._gate(),
                            self._cast(),
                        )
                        states.append(state)
        first = states[0]
        self.assertEqual(first[0], [])
        self.assertEqual(first[1], [])
        self.assertEqual(first[2], [])
        self.assertIsNone(first[3][2], "no candidate id, whatever the switches say")
        self.assertEqual(first[4], ("would_apply", "shadow_simulated"))
        self.assertEqual(first[5], [])
        self.assertEqual(self._verdict(), ("would_apply", "shadow_simulated"),
                         "the verdict is a code pair, not a name")
        for state in states[1:]:
            self.assertEqual(state, first,
                             "a switch changed what a SHADOW run stores")

    def test_a_failing_gate_leaves_no_person_behind(self):
        """An exception inside the gates must not fall back to writing an audit row."""
        self._seed_ready_environment()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True):
            self._store_decision()
            with patch("common.face_cast_auto._find_independent_confirmation",
                       side_effect=RuntimeError("gallery read failed")):
                with self.assertRaises(RuntimeError):
                    evaluate_and_apply_face_cast(
                        self.conn,
                        job_id="j30",
                        run_token=_run_token_for("j30"),
                        video_id=VIDEO,
                        summary=self._summary(), shadow_payload=self._payload(),
                    )
            self.conn.commit()
        self.assertEqual(self._audit_rows(), [])
        self.assertIsNone(self._decision()[2])
        self.assertEqual(self._cast(), [])

    def test_a_failed_resolver_run_reports_failed_and_stores_nothing_new(self):
        """``apply_auto_cast_if_enabled`` swallows the error; the run stays anonymous."""
        self._seed_ready_environment()
        self._settings("shadow")
        vector = (1.0, 0.0, 0.0, 0.0)
        payload = {
            "status": "ok", "video_id": VIDEO, "model_version": MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 5.0},
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 25.0},
            ],
        }
        with patch.dict(os.environ, self._env(), clear=True), \
             patch("common.face_cast_auto._check_job_and_phash",
                   side_effect=RuntimeError("job row unreadable")):
            summary = face_shadow.evaluate_face_shadow(
                self.db_url, "j30", payload,
                # Two galleries, so the matcher reaches 'auto' and the gates run.
                gallery_loader=lambda _c: (
                    {"stashdb:alice": vector, "stashdb:bob": (0.0, 1.0, 0.0, 0.0)},
                    set(),
                ),
            )
        self.conn.commit()
        self.assertEqual(summary["auto_cast"]["outcome"], "failed")
        self.assertEqual(self._audit_rows(), [])
        self.assertIsNone(self._decision()[2])
        self.assertEqual(self._cast(), [])
        self.assertEqual(self._verdict(), ("failed", "runtimeerror"),
                         "a failed run is counted, and the count is a code")

    def test_stopping_the_run_mid_flight_cannot_widen_what_shadow_stores(self):
        """The panel can stop the pilot, but not turn the run into a storing mode."""
        self._seed_ready_environment()
        self._settings("shadow")
        vector = (1.0, 0.0, 0.0, 0.0)
        payload = {
            "status": "ok", "video_id": VIDEO, "model_version": MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 5.0},
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 25.0},
            ],
        }
        original = face_shadow.store_evidence

        def stop_during_the_run(*args, **kwargs):
            # An operator hits the emergency stop while this film is being scored.
            self._settings("off")
            return original(*args, **kwargs)

        with patch.dict(os.environ, self._env(), clear=True), \
             patch.object(face_shadow, "apply_auto_cast_if_enabled",
                          side_effect=lambda *a, **k: None), \
             patch.object(face_shadow, "store_evidence",
                          side_effect=stop_during_the_run):
            face_shadow.evaluate_face_shadow(
                self.db_url, "j30", payload,
                gallery_loader=lambda _c: ({"stashdb:alice": vector}, set()),
            )
        self.conn.commit()
        self.assertEqual(self._evidence_rows(), [],
                         "the run was started in SHADOW and keeps nothing, stopped or not")
        self.assertEqual(self._proposal_rows(), [])
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._cast(), [])

    def test_a_later_catalog_automation_pass_finds_nothing_to_cast(self):
        """The next stage reviews the queue; SHADOW never filled it."""
        from sync.sync import run_catalog_automation

        self._seed_ready_environment()
        self._settings("shadow")
        vector = (1.0, 0.0, 0.0, 0.0)
        payload = {
            "status": "ok", "video_id": VIDEO, "model_version": MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 5.0},
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 25.0},
            ],
        }
        with patch.dict(os.environ, self._env(), clear=True):
            face_shadow.evaluate_face_shadow(
                self.db_url, "j30", payload,
                gallery_loader=lambda _c: (
                    {"stashdb:alice": vector, "stashdb:bob": (0.0, 1.0, 0.0, 0.0)},
                    set(),
                ),
            )
        self.conn.commit()
        before = self.conn.execute("SELECT count(*) FROM video_proposals").fetchone()[0]

        with patch.dict(os.environ, {"CATALOG_AUTOMATION_MODE": "auto"}, clear=False):
            outcome = run_catalog_automation(self.conn, limit=50)
        self.conn.commit()

        self.assertIsInstance(outcome, dict)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_proposals").fetchone()[0], before,
            "catalog automation had no SHADOW proposal to review",
        )
        self.assertEqual(self._cast(), [],
                         "nothing was cast, in SHADOW or by the stage that follows it")

    def test_the_log_says_what_was_decided_and_never_who(self):
        """Operators read the log; it must not name the candidate either."""
        self._seed_ready_environment()
        self._settings("shadow")
        vector = (1.0, 0.0, 0.0, 0.0)
        payload = {
            "status": "ok", "video_id": VIDEO, "model_version": MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 5.0},
                {"embedding": list(vector), "box_min_side": 120, "timestamp": 25.0},
            ],
        }
        logger = logging.getLogger("shadow-isolation-test")
        records: list[str] = []

        class _Collect(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = _Collect()
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, handler)
        with patch.dict(os.environ, self._env(), clear=True):
            face_shadow.evaluate_face_shadow(
                self.db_url, "j30", payload, logger=logger,
                gallery_loader=lambda _c: ({"stashdb:alice": vector}, set()),
            )
        text = "\n".join(records)
        self.assertIn("decision=", text)
        self.assertNotIn("Alice Able", text)
        self.assertNotIn("stashdb:alice", text)

    # -- helpers ----------------------------------------------------------

    def _cast(self) -> list[str]:
        row = self.conn.execute(
            "SELECT performers FROM videos WHERE id = %s", (VIDEO,)).fetchone()
        value = row[0] if row else []
        return json.loads(value) if isinstance(value, str) else list(value or [])

    def _gate(self) -> tuple | None:
        return self.conn.execute(
            "SELECT auto_gate, auto_gate_reason FROM video_face_decisions WHERE job_id = 'j30'"
        ).fetchone()

    def _evidence_rows(self) -> list[tuple]:
        return self.conn.execute("SELECT 1 FROM video_face_evidence").fetchall()

    def _proposal_rows(self) -> list[tuple]:
        return self.conn.execute("SELECT 1 FROM video_cast_proposals").fetchall()


if __name__ == "__main__":
    unittest.main()
