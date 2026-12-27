"""D61/D62: a settings read that fails must not become permission to write.

The mode decides whether a run may keep a person. When the settings row could not
be read, the code called that mode ``off`` - but ``off`` is not ``unknown``: off is
the 0.8.0 manual review that legitimately keeps the decision's candidate id, the
face crop and a review proposal. A transient failure during a SHADOW pilot
therefore wrote exactly what the pilot promised not to write, on the one code path
that was supposed to fail closed.

The rule this module holds:

* with no trustworthy settings the run stops before it writes anything about the
  candidate and reports a technical status instead of a decision;
* a job that started in SHADOW keeps the SHADOW limits until it ends, whatever the
  panel says while it runs;
* an explicitly chosen OFF or AUTO keeps the manual review and the AUTO audit it
  has always had - failing closed must not quietly disable them.

Everything is synthetic: fixed ids (``stashdb:alice``), a constant embedding and a
one-pixel JPEG stand in for a real person and a real frame.
"""

from __future__ import annotations

import base64
import json
import os
import unittest
from unittest.mock import patch

from common.face_cast_auto import evaluate_and_apply_face_cast, normalize_source_key
from common.phash_schedule_face import load_face_cast_settings
from pg_helper import PgTestCase
from resolver import face_shadow
from common.face_run_attribution import new_run_token

VIDEO = "telegram:-100:31:1"
MODEL = "buffalo_l"
FP = "fedcba9876543210"
VECTOR = (1.0, 0.0, 0.0, 0.0)
RIVAL = (0.0, 1.0, 0.0, 0.0)

# A real, decodable one-pixel JPEG: enough for the evidence path to store bytes.
CROP = base64.b64encode(bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300030202030202030303030403030405"
    "0805040404050a070706080c0a0c0c0b0a0b0b0d0e12100d0e110e0b0b1016101113141515150c0f"
    "171817141814151512ffc4001400010000000000000000000000000000000009ffc4001410010000"
    "00000000000000000000000000000000ffda0008010100003f00d2cf20ffd9"
)).decode("ascii")


# A second, different picture: two observations that carry the *same* crop are the
# same frame seen twice, and the ledger certifies one moment from them.
CROP_ALT = base64.b64encode(base64.b64decode(CROP) + b"\x01").decode("ascii")


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class ShadowModeReadFailureTest(PgTestCase):
    """What a run may write when the mode is unknown, and who limits it."""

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

    def _seed_ready_environment(self) -> None:
        """A film, a finished pHash job and one opted-in performer with a gallery."""
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers,"
            " categories, tags, scene_match_source, scene_match_external_id,"
            " performer_resolution)"
            " VALUES (%s, 'telegram', 'Measured Scene', 'channel-beta', 900, '[]'::jsonb,"
            " '[]'::jsonb, '[]'::jsonb, 'stashdb', 'sc-31', %s::jsonb)",
            (VIDEO, json.dumps({"performers": ["Alice Able"]})),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
            " VALUES (%s, 'PHASH', %s)",
            (VIDEO, FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind,"
            " run_id) VALUES ('j31', %s, 'stash-v2', 'ffmpeg-v2', 900000000,"
            " 'phash-generation', 'done', %s, 'phash', 'phash-generation', 'run-d61')",
            (VIDEO, FP),
        )
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES ('stashdb:alice', 'stashdb', 'alice', 'Alice Able', true)"
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status,"
            " centroid, embedding_dimensions, reference_image_count, unique_image_count,"
            " single_face_count, accepted_reference_count, excluded_reference_count,"
            " consensus_threshold, minimum_support, minimum_coverage,"
            " reference_set_updated_at, built_at)"
            " VALUES ('stashdb:alice', %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8,"
            " now() - interval '2 hours', now() - interval '2 hours')",
            (MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count,"
            " group_count, member_count, centroid_threshold, individual_threshold)"
            " VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers (performer_id, opt_in_enabled,"
            " adult_verified, verified_by, verified_at)"
            " VALUES ('stashdb:alice', true, true, 'admin', CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources (source_key, source_kind, source_value,"
            " opt_in_enabled, adult_verified, verified_by, verified_at)"
            " VALUES (%s, 'channel', 'channel-beta', true, true, 'admin', CURRENT_TIMESTAMP),"
            "        (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP)",
            (normalize_source_key("channel", "channel-beta"),
             normalize_source_key("video", VIDEO), VIDEO),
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

    @staticmethod
    def _env(*, apply_enabled: str = "false") -> dict[str, str]:
        return {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "off",
            "FACE_CAST_AUTO_APPLY_ENABLED": apply_enabled,
        }

    @staticmethod
    def _payload() -> dict:
        """A qualifying match: the candidate wins with a real margin."""
        return {
            "status": "ok",
            "video_id": VIDEO,
            "model_version": MODEL,
            "frames": {"frames_in": 25},
            "observations": [
                {"embedding": list(VECTOR), "box_min_side": 120, "timestamp": 5.0,
                 "crop_base64": CROP},
                {"embedding": list(VECTOR), "box_min_side": 120, "timestamp": 25.0,
                 "crop_base64": CROP},
            ],
        }

    @staticmethod
    def _galleries(_conn) -> tuple[dict[str, tuple[float, ...]], set[str]]:
        # A rival gallery is what makes the margin real.
        return {"stashdb:alice": VECTOR, "stashdb:bob": RIVAL}, set()

    def _run(self, job_id: str = "j31", payload: dict | None = None) -> dict:
        return face_shadow.evaluate_face_shadow(
            self.db_url, job_id, self._payload() if payload is None else payload,
            gallery_loader=self._galleries,
        )

    @classmethod
    def _two_moment_payload(cls) -> dict:
        """The qualifying match, with one distinct picture per certified moment."""
        payload = cls._payload()
        payload["observations"][1]["crop_base64"] = CROP_ALT
        return payload

    # -- fault injection --------------------------------------------------

    def _settings_read_fails_once(self):
        """The next settings read raises; every later read is the real one.

        This is the failure the review describes: one transient error while the
        mode is read, with the database healthy again immediately afterwards. The
        functions that persist a decision are never replaced.
        """
        state = {"reads": 0}

        def reader(*args, **kwargs):
            state["reads"] += 1
            if state["reads"] == 1:
                raise RuntimeError("settings read timed out")
            return load_face_cast_settings(*args, **kwargs)

        return patch("common.phash_schedule_face.load_face_cast_settings",
                     side_effect=reader), state

    @staticmethod
    def _gate_reads(new_mode: str):
        """The panel switches mode before the auto-cast gate reads the settings."""
        def reader(conn=None, *args, **kwargs):
            settings = dict(load_face_cast_settings(conn, *args, **kwargs))
            settings["auto_mode"] = new_mode
            settings["auto_mode_wanted"] = new_mode
            settings["auto_apply_enabled"] = new_mode == "auto"
            return settings

        return patch("common.face_cast_auto.load_face_cast_settings", side_effect=reader)

    # -- observations -----------------------------------------------------

    def _audit_rows(self) -> list[tuple]:
        return self.conn.execute(
            "SELECT mode, outcome, performer_id, performer_name, added_names"
            " FROM face_cast_decisions_audit ORDER BY decision_id"
        ).fetchall()

    def _decision(self, job_id: str = "j31") -> tuple | None:
        return self.conn.execute(
            "SELECT level, reason, performer_id, auto_gate, auto_gate_reason"
            " FROM video_face_decisions WHERE job_id = %s", (job_id,),
        ).fetchone()

    def _decision_count(self) -> int:
        return self.conn.execute("SELECT count(*) FROM video_face_decisions").fetchone()[0]

    def _evidence_rows(self) -> list[tuple]:
        return self.conn.execute(
            "SELECT video_id, job_id FROM video_face_evidence").fetchall()

    def _proposal_rows(self) -> list[tuple]:
        return self.conn.execute(
            "SELECT video_id, performer_name, performer_id, source FROM video_cast_proposals"
        ).fetchall()

    def _shared_queue_rows(self) -> list[tuple]:
        return self.conn.execute("SELECT 1 FROM video_proposals").fetchall()

    def _cast(self) -> list[str]:
        row = self.conn.execute(
            "SELECT performers FROM videos WHERE id = %s", (VIDEO,)).fetchone()
        value = row[0] if row else []
        return json.loads(value) if isinstance(value, str) else list(value or [])

    def _job_state(self) -> str:
        return self.conn.execute(
            "SELECT state FROM video_phash_jobs WHERE id = 'j31'").fetchone()[0]

    # -- D61: the reported risk, reproduced ------------------------------

    def test_a_one_off_settings_read_failure_writes_nothing_about_the_candidate(self):
        """A transient read error must not turn SHADOW into the manual review."""
        self._seed_ready_environment()
        self._settings("shadow")
        patcher, state = self._settings_read_fails_once()
        with patch.dict(os.environ, self._env(), clear=True), patcher:
            summary = self._run()
        self.conn.rollback()

        self.assertEqual(state["reads"] >= 1, True, "the injected failure never ran")
        self.assertEqual(
            self._evidence_rows(), [],
            "a failed settings read stored the face crop the pilot promised not to keep",
        )
        self.assertEqual(
            self._proposal_rows(), [],
            "a failed settings read queued a review proposal naming the candidate",
        )
        self.assertEqual(self._shared_queue_rows(), [])
        self.assertEqual(
            self._audit_rows(), [],
            "a failed settings read wrote the audit row with the candidate and the cast",
        )
        self.assertEqual(self._cast(), [], "no run may write the cast")
        decision = self._decision()
        if decision is not None:
            self.assertIsNone(
                decision[2],
                "the decision row kept the candidate id although the mode was unknown",
            )
        self.assertIsNone(summary.get("performer_id"),
                          "the returned summary names the candidate")
        self.assertEqual(self._job_state(), "done", "the pHash job itself still finishes")

    def test_the_run_reports_a_technical_status_when_the_mode_is_unknown(self):
        self._seed_ready_environment()
        self._settings("shadow")
        patcher, _state = self._settings_read_fails_once()
        with patch.dict(os.environ, self._env(), clear=True), patcher:
            summary = self._run()
        self.conn.rollback()

        self.assertEqual(summary["level"], "skipped",
                         "an unknown mode must not be reported as a decision")
        self.assertEqual(summary["reason"], "settings_unavailable")
        self.assertEqual(self._decision_count(), 0,
                         "an unknown mode kept a decision row for this film")

    def test_an_unreadable_settings_database_stops_the_auto_cast_policy(self):
        """`load_face_cast_settings` reports an unreadable database as unavailable.

        The row cannot be trusted, so the policy must not record a verdict about a
        person - it used to write the audit row with the candidate here.
        """
        self._seed_ready_environment()
        self._settings("auto")
        summary = {"level": "auto", "performer_id": "stashdb:alice",
                   "score": 0.91, "margin": 0.25, "support": 3}
        with patch.dict(os.environ, self._env(apply_enabled="true"), clear=True), \
             patch("common.phash_schedule_face._read_db_settings",
                   return_value=(None, "unavailable")):
            outcome = evaluate_and_apply_face_cast(
                self.conn, job_id="j31", run_token=_run_token_for("j31"), video_id=VIDEO,
                summary=summary, shadow_payload=self._payload(),
            )
        self.conn.commit()

        self.assertEqual(outcome["outcome"], "noop")
        self.assertEqual(outcome["reason"], "settings_unavailable")
        self.assertEqual(self._audit_rows(), [],
                         "an unreadable settings database wrote a candidate into the audit")
        self.assertEqual(self._cast(), [])

    # -- D62: a SHADOW job keeps its limits for its whole life -------------

    def test_a_shadow_job_cannot_gain_write_rights_when_the_panel_switches_to_auto(self):
        self._seed_ready_environment()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(apply_enabled="true"), clear=True), \
             self._gate_reads("auto"):
            summary = self._run()
        self.conn.commit()

        self.assertEqual(self._cast(), [],
                         "a job started in SHADOW wrote the cast after the panel moved to AUTO")
        self.assertEqual(self._audit_rows(), [])
        self.assertEqual(self._evidence_rows(), [])
        self.assertEqual(self._proposal_rows(), [])
        decision = self._decision()
        self.assertIsNone(decision[2])
        self.assertEqual(summary["auto_cast"]["outcome"], "shadow_would_apply")

    def test_a_shadow_job_keeps_its_limits_when_the_pilot_is_stopped_mid_run(self):
        self._seed_ready_environment()
        self._settings("shadow")
        with patch.dict(os.environ, self._env(), clear=True), self._gate_reads("off"):
            summary = self._run()
        self.conn.commit()

        self.assertEqual(self._evidence_rows(), [],
                         "stopping the pilot mid-run turned the job into a storing run")
        self.assertEqual(self._proposal_rows(), [])
        self.assertEqual(self._audit_rows(), [],
                         "an audit row naming the candidate appeared after the stop")
        # The verdict answers what the matcher decided while SHADOW was running; it
        # is a code, it names nobody, and it keeps the pilot's denominator honest. A
        # stop never turns into a write and never into a persona record.
        self.assertEqual(summary["auto_cast"]["outcome"], "shadow_would_apply")
        self.assertEqual(self._cast(), [])

    # -- retry after the failure recovers ---------------------------------

    def test_a_retry_after_a_settings_failure_stores_the_normal_shadow_verdict(self):
        self._seed_ready_environment()
        self._settings("shadow")
        patcher, _state = self._settings_read_fails_once()
        with patch.dict(os.environ, self._env(), clear=True), patcher:
            self._run()
        self.conn.rollback()
        self.assertEqual(self._decision_count(), 0)

        with patch.dict(os.environ, self._env(), clear=True):
            summary = self._run()
        self.conn.rollback()

        self.assertEqual(summary["level"], "auto")
        decision = self._decision()
        self.assertEqual(decision[0], "auto")
        self.assertIsNone(decision[2], "the retry kept the candidate id")
        self.assertEqual((decision[3], decision[4]), ("would_apply", "shadow_simulated"))
        self.assertEqual(self._decision_count(), 1, "the retry produced a second row")
        self.assertEqual(self._evidence_rows(), [])
        self.assertEqual(self._proposal_rows(), [])

    # -- controls: OFF and AUTO keep what they always had -----------------

    def test_off_still_stores_its_manual_review_when_the_settings_are_readable(self):
        self._seed_ready_environment()
        self._settings("off")
        with patch.dict(os.environ, self._env(), clear=True):
            summary = self._run()
        self.conn.rollback()

        self.assertEqual(summary["level"], "auto")
        self.assertEqual(len(self._evidence_rows()), 1,
                         "OFF lost the crop its manual review needs")
        self.assertEqual(len(self._proposal_rows()), 1,
                         "OFF lost the review proposal")
        decision = self._decision()
        self.assertEqual(decision[2], "stashdb:alice",
                         "OFF must keep the candidate the reviewer is shown")

    def test_auto_still_applies_the_cast_when_the_settings_are_readable(self):
        self._seed_ready_environment()
        self._settings("auto")
        with patch.dict(os.environ, self._env(apply_enabled="true"), clear=True):
            # rapport-review59-2612 B3: the write is graded on the durable ledger, so
            # this run has to leave the two moments it claims - one picture each.
            summary = self._run(payload=self._two_moment_payload())
        self.conn.rollback()

        self.assertEqual(self._cast(), ["Alice Able"], "AUTO lost its cast write")
        self.assertEqual([row[1] for row in self._audit_rows()], ["applied"])
        self.assertEqual(summary["auto_cast"]["outcome"], "applied")


if __name__ == "__main__":
    unittest.main()
