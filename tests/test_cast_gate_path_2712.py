"""Synthetic walk of the auto-cast save path, and the wave gate that certifies it.

EVERY ROW IN THIS FILE IS INVENTED: the film ids, the performer, the moments and the
settings history are fixtures under the ``cg2712`` prefix, so no catalog film, no media and
no production row is read, named or implied. Nothing here reaches a real deployment.

The two halves are the two questions the night report keeps confusing:

* does the writer still refuse what it must refuse, from the evidence through the save, the
  retry and the revert (:class:`CastGateLifecycleTests`, on the real schema 60);
* does the wave gate read that same window honestly - the before-capture it was handed, the
  settings audit of the window, the cast rows its own accounting explains
  (:class:`CastGateLifecycleTests.test_the_window_reads_of_the_wave_gate` for the SQL against
  real tables, :class:`WaveGateShapeTests` for the verdicts, without a database).

No threshold is lowered to make a case pass: the refusals are asserted against the module's
own constants (``MIN_SUPPORT_FRAMES``, ``MIN_TEMPORAL_GAP_SECONDS``).
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.face_cast_auto import (
    AUTO_CAST_ACTOR,
    MIN_SUPPORT_FRAMES,
    MIN_TEMPORAL_GAP_SECONDS,
    _gated_shadow_payload,
    dry_run_recent_qualifications,
    evaluate_and_apply_face_cast,
    evidence_replay,
    normalize_source_key,
    revert_face_cast_batch,
    revert_face_cast_decision,
)
from common import face_cast_control
from common.face_run_attribution import new_run_token
from common.video_face_evidence import load_moment_ledger, store_moments
from pg_helper import PgTestCase
from tools import verify_shadow_trial as trial

_KEPT_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "PYTHONPATH",
    "ADULT_HUB_TEST_PROFILE", "ADULT_HUB_REQUIRE_TEST_DATABASE", "CONFIG_PATH",
    "DATABASE_URL", "TEST_DATABASE_URL", "STANDALONE_DATABASE_URL",
    "TELEGRAM_FINGERPRINT_USAGE_PATH",
)

FILM = "telegram:-1002003004005:7001:1"
PERFORMER = "stashdb:synthetic-one"
NAME = "Synthetic One"
MODEL = "synthetic_model_v1"
FINGERPRINT = "0123456789abcdef"
SINCE = datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)


def _process_env(values: dict[str, str]) -> dict[str, str]:
    """Flags for one call, keeping the interpreter its own database and shell."""
    return {**{name: os.environ[name] for name in _KEPT_ENV if name in os.environ}, **values}


def _auto(*, mode: str = "auto", apply_enabled: str = "true") -> dict[str, str]:
    return _process_env({
        "ADULT_HUB_BIOMETRIC_ENABLED": "true",
        "PHASH_FACE_SHADOW_ENABLED": "true",
        "FACE_CAST_AUTO_MODE": mode,
        "FACE_CAST_AUTO_APPLY_ENABLED": apply_enabled,
    })


class CastGateLifecycleTests(PgTestCase):
    """One invented film, the real gate chain, the real tables behind it."""

    def seed(self, *, film: str = FILM, job: str = "cg2712-job-1", run: str = "cg2712r1",
             moments: str = "two", opt_in_performer: bool = True,
             gallery_ready: bool = True, override: bool = False,
             token: str | None = None) -> None:
        stamps = {"two": (5.0, 5.0 + MIN_TEMPORAL_GAP_SECONDS * 4),
                  "near": (5.0, 5.0 + MIN_TEMPORAL_GAP_SECONDS / 4),
                  "none": ()}[moments]
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers,"
            " categories, tags, scene_match_source, scene_match_external_id,"
            " performer_resolution) VALUES (%s,'telegram','Synthetic Studio Scene',"
            " 'channel-synthetic',900,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb,'stashdb','sc-cg2712',"
            " %s::jsonb)", (film, json.dumps({"performers": [NAME]})))
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
            " VALUES (%s,'PHASH',%s)", (film, FINGERPRINT))
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind,"
            " run_id) VALUES (%s,%s,'synthetic-v1','ffmpeg-v2',900000000,'phash-generation',"
            "'done',%s,'phash','phash-generation',%s)", (job, film, FINGERPRINT, run))
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s,'stashdb','synthetic-one',%s,true) ON CONFLICT (id) DO NOTHING",
            (PERFORMER, NAME))
        # The schema ties the vector to the status: only a ready gallery may carry one.
        gallery_status = "ready" if gallery_ready else "incomplete"
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status,"
            " centroid, embedding_dimensions, reference_image_count, unique_image_count,"
            " single_face_count, accepted_reference_count, excluded_reference_count,"
            " consensus_threshold, minimum_support, minimum_coverage,"
            " reference_set_updated_at, built_at) VALUES (%s,%s,%s,%s,4,5,5,5,%s,1,0.6,2,0.8,"
            " now() - interval '2 hours', now() - interval '2 hours')"
            " ON CONFLICT (performer_id) DO UPDATE SET status = EXCLUDED.status,"
            " model_version = EXCLUDED.model_version, centroid = EXCLUDED.centroid,"
            " accepted_reference_count = EXCLUDED.accepted_reference_count",
            (PERFORMER, MODEL, gallery_status,
             b"\x00" * 16 if gallery_ready else None,
             4 if gallery_ready else 1))
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count,"
            " group_count, member_count, centroid_threshold, individual_threshold)"
            " VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
                " ON CONFLICT (audit_key) DO NOTHING")
        if opt_in_performer:
            self.conn.execute(
                "INSERT INTO face_cast_eligible_performers (performer_id, opt_in_enabled,"
                " adult_verified, verified_by, verified_at) VALUES (%s,true,true,'admin',"
                " CURRENT_TIMESTAMP) ON CONFLICT (performer_id) DO NOTHING", (PERFORMER,))
        else:
            # One test seeds several films: the row an earlier film left behind would
            # otherwise carry its consent into a fixture that asks for none.
            self.conn.execute(
                "DELETE FROM face_cast_eligible_performers WHERE performer_id = %s",
                (PERFORMER,))
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources (source_key, source_kind, source_value,"
            " opt_in_enabled, adult_verified, verified_by, verified_at)"
            " VALUES (%s,'channel','channel-synthetic',true,true,'admin',CURRENT_TIMESTAMP),"
            "        (%s,'video',%s,true,true,'admin',CURRENT_TIMESTAMP)"
            " ON CONFLICT (source_key) DO NOTHING",
            (normalize_source_key("channel", "channel-synthetic"),
             normalize_source_key("video", film), film))
        if override:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields) VALUES (%s,"
                " %s::jsonb)", (film, json.dumps({"performers": ["Someone Else"]})))
        if stamps:
            store_moments(self.conn, job_id=job, video_id=film, model_version=MODEL,
                          run_token=token,
                          moments=[{"moment_ordinal": index + 1, "timestamp_seconds": stamp,
                                     "box_min_side": 96, "image_bytes": b"crop"}
                                    for index, stamp in enumerate(stamps)])
        self.conn.commit()

    def seed_decision(self, *, job: str, film: str, run: str, token: str,
                      performer: str | None = None) -> None:
        """The decision a wave leaves behind, named by its own run token."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, state, attempts,"
                " trigger_mode, source_kind, run_id, frames_dir)"
                " VALUES (%s,%s,'done',0,'schedule','telegram',%s,'/frames/cg2712')",
                (job, film, run))
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, video_id, analysis_job_id,"
                " model_version, threshold, required_margin, level, performer_id, reason,"
                " support, frames_in, frames_without_face, frames_multiple_faces,"
                " frames_small_face, frames_invalid, faces_usable, run_token, created_at)"
                " VALUES (%s,%s,%s,%s,0.55,0.12,'auto',%s,'unambiguous',3,25,20,0,2,0,3,%s,"
                " CURRENT_TIMESTAMP)",
                (job, film, job, MODEL, performer, token))

    def apply(self, *, film: str = FILM, job: str = "cg2712-job-1", support: int = 3,
              mode: str = "auto", apply_enabled: str = "true",
              run: str = "cg2712r1", run_token: str | None = None) -> dict:
        with patch.dict(os.environ, _auto(mode=mode, apply_enabled=apply_enabled), clear=True):
            result = evaluate_and_apply_face_cast(
                self.conn, job_id=job, video_id=film,
                summary={"level": "auto", "performer_id": PERFORMER, "score": 0.91,
                         "margin": 0.25, "support": support},
                shadow_payload={"model_version": MODEL,
                                "observations": [{"timestamp_s": 5.0}]},
                run_token=run_token)
            self.conn.commit()
        return {**result, "run": run}

    def cast_rows(self, film: str = FILM) -> list[str]:
        return [row[0] for row in self.conn.execute(
            "SELECT performer_name FROM video_performers WHERE video_id = %s"
            " ORDER BY position", (film,)).fetchall()]

    def outcome(self, decision_id: int) -> tuple[str, str | None]:
        row = self.conn.execute(
            "SELECT outcome, revert_note FROM face_cast_decisions_audit WHERE decision_id = %s",
            (int(decision_id),)).fetchone()
        return (str(row[0]), row[1])

    def attribution(self, decision_id: int) -> tuple[str, str, str | None]:
        row = self.conn.execute(
            "SELECT decided_by, mode, reverted_by FROM face_cast_decisions_audit"
            " WHERE decision_id = %s", (int(decision_id),)).fetchone()
        return (str(row[0]), str(row[1]), row[2])

    def test_evidence_saves_then_retry_revert_and_replay_hold_the_line(self):
        # The wave names its run, the way ``resolver.face_shadow`` does, because an
        # un-named attempt is refused before any gate is graded (B1).
        attempt = new_run_token()
        self.seed(token=attempt)
        applied = self.apply(run_token=attempt)
        self.assertEqual((applied["outcome"], applied["reason"]), ("applied", "auto_applied"))
        self.assertTrue(applied["changed"])
        self.assertEqual(self.cast_rows(), [NAME])
        self.assertEqual(self.outcome(applied["decision_id"])[0], "applied")
        # The row says the machine wrote it, under the mode that was in force.
        self.assertEqual(self.attribution(applied["decision_id"]), (AUTO_CAST_ACTOR, "auto", None))

        # A retry of the same job never writes a second time, whatever the cameras say.
        retried = self.apply(run_token=attempt)
        self.assertEqual((retried["outcome"], retried["changed"]), ("already_applied", False))
        self.assertEqual(self.cast_rows(), [NAME])

        reverted = revert_face_cast_decision(self.conn, applied["decision_id"], actor="admin")
        self.conn.commit()
        self.assertEqual(reverted["status"], "reverted")
        self.assertEqual(self.cast_rows(), [])
        self.assertEqual(self.outcome(applied["decision_id"])[0], "reverted")

        # Replaying a reverted job must not resurrect the write, and must not rewrite history.
        replayed = self.apply(run_token=attempt)
        self.assertEqual((replayed["outcome"], replayed["changed"]), ("already_reverted", False))
        self.assertEqual(self.cast_rows(), [])
        self.assertEqual(self.outcome(applied["decision_id"])[0], "reverted")
        self.assertEqual(self.attribution(applied["decision_id"]),
                         (AUTO_CAST_ACTOR, "auto", "admin"))

    def test_shadow_refuses_every_save(self):
        self.seed()
        result = self.apply(mode="shadow", apply_enabled="true")
        self.assertEqual(result["outcome"], "shadow_would_apply")
        self.assertFalse(result["changed"])
        self.assertEqual(self.cast_rows(), [])
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM face_cast_decisions_audit WHERE outcome = 'applied'"
        ).fetchone()[0]), 0)
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM face_cast_setting_events").fetchone()[0]), 0)

    def reattempt(self, *, job: str, film: str, token: str, count: int = 3) -> None:
        """A later attempt of the same task, leaving moments under a token of its own."""
        store_moments(self.conn, job_id=job, video_id=film, model_version=MODEL, run_token=token,
                      moments=[{"moment_ordinal": index + 1,
                                "timestamp_seconds": 5.0 + index * MIN_TEMPORAL_GAP_SECONDS * 3,
                                "box_min_side": 96, "image_bytes": b"crop"}
                               for index in range(count)])
        self.conn.commit()

    def test_a_replay_is_judged_on_the_ledger_of_its_own_attempt(self):
        """raport-step5-rc823-2712 P2-1: an older decision may not be certified by newer frames.

        ``load_moment_ledger`` documented "no token, no ledger" and then took the newest
        ``run_number`` anyway, so a preview of a superseded attempt judged it on frames it never
        wrote. The strict read is available per caller: the replay names the decision's own run,
        and the plain "what is stored for this job" view stays available for the callers that
        genuinely mean it.
        """
        job, film, run = "cg2712-att-1", "telegram:-1002003004005:7001:14", "cg2712r14"
        first, second = new_run_token(), new_run_token()
        self.seed(job=job, film=film, run=run, token=first)
        self.reattempt(job=job, film=film, token=second)

        plain = load_moment_ledger(self.conn, job)
        self.assertEqual((plain["attribution"], plain["independent_moment_count"]),
                         ("unattributed-latest", 3))
        self.assertEqual(str(plain["run_token"]), second)
        with self.assertRaises(ValueError):
            load_moment_ledger(self.conn, job, run_token_policy="whoever")

        unnamed = evidence_replay(self.conn, job, MODEL)
        self.assertEqual(unnamed["observations"], [])
        # A replay that cannot say which attempt it is judging is answered with that gap,
        # not with the newest ledger on the job (raport-revrc2-r4-2712 B1).
        self.assertEqual(unnamed["evidence_ledger"]["refusal"], "run_token_required")

        # Rows that name no run are the pre-0060 ledger. A reviewer still sees them - the
        # display read is untouched, and erasing that history would only hide the film -
        # but they certify nothing to a decision that names no run either.
        unowned, unowned_film = "cg2712-att-3", "telegram:-1002003004005:7001:16"
        self.seed(job=unowned, film=unowned_film, run="cg2712r16")
        history = load_moment_ledger(self.conn, unowned)
        self.assertEqual((history["attribution"], history["independent_moment_count"]),
                         ("unattributed-latest", 2))
        legacy = evidence_replay(self.conn, unowned, MODEL)
        self.assertEqual(legacy["observations"], [])
        self.assertEqual((legacy["evidence_ledger"]["refusal"],
                          legacy["evidence_ledger"]["attribution"]),
                         ("run_token_required", "none"))
        superseded = evidence_replay(self.conn, job, MODEL, run_token=first)
        self.assertEqual(superseded["observations"], [])
        # The job does hold moments - the newer attempt's - so the honest answer is not a
        # bare "nothing here" but the reason this run may not count what is here.
        self.assertEqual((superseded["evidence_ledger"]["status"],
                          superseded["evidence_ledger"]["refusal"]),
                         ("absent", "ledger_of_another_run"))
        own = evidence_replay(self.conn, job, MODEL, run_token=second)
        self.assertEqual(own["evidence_ledger"]["attribution"], "run-token")
        self.assertEqual([item["timestamp_seconds"] for item in own["observations"]],
                         [5.0 + index * MIN_TEMPORAL_GAP_SECONDS * 3 for index in range(3)])

        # The cohort preview replays each stored decision on that decision's own token, so a
        # wave that reads as qualified against the newest rows is refused against its own.
        self.seed_decision(job=job, film=film, run=run, token=first, performer=PERFORMER)
        with patch.dict(os.environ, _auto(), clear=True):
            preview = dry_run_recent_qualifications(self.conn, limit=10)
        named = [item for item in preview["items"] if item["job_id"] == job]
        self.assertEqual(len(named), 1, preview)
        self.assertNotEqual(named[0]["verdict"], "would_apply", named[0])
        self.assertEqual(preview["by_reason"].get("evidence_moments_absent"), 1, preview)

    def test_the_writer_may_not_count_moments_another_attempt_owns(self):
        """The write side of P2-1: a tokenless AUTO wave reads a ledger it cannot name."""
        job, film, run = "cg2712-att-2", "telegram:-1002003004005:7001:15", "cg2712r15"
        first, second = new_run_token(), new_run_token()
        self.seed(job=job, film=film, run=run, token=first)
        self.reattempt(job=job, film=film, token=second)

        # Every way of not naming a run is refused, and refused for that reason: the write
        # never falls through to "whatever the job holds now" (raport-revrc2-r4-2712 B1).
        for unnameable in (None, "", "   ", "not-a-token", "Z" * 16):
            anonymous = self.apply(film=film, job=job, run=run, run_token=unnameable)
            self.assertEqual((anonymous["outcome"], anonymous["reason"]),
                             ("blocked", "evidence_run_unattributed"), repr(unnameable))
        stale = self.apply(film=film, job=job, run=run, run_token=first)
        self.assertEqual((stale["outcome"], stale["reason"]),
                         ("blocked", "evidence_moments_absent"))
        self.assertEqual(self.cast_rows(film), [])
        # The attempt that wrote the moments is the one they may certify.
        named = self.apply(film=film, job=job, run=run, run_token=second)
        self.assertEqual((named["outcome"], named["changed"]), ("applied", True))
        self.assertEqual(self.cast_rows(film), [NAME])

        # SHADOW keeps its usefulness: it writes no crops, so demanding a durable ledger from
        # it would turn every pilot verdict into a refusal and measure nothing.
        payload = {"model_version": MODEL, "observations": [{"timestamp_seconds": 5.0}]}
        self.assertIs(_gated_shadow_payload(self.conn, job_id=job, mode="shadow",
                                           shadow_payload=payload), payload)
        self.assertIsNot(_gated_shadow_payload(self.conn, job_id=job, mode="auto",
                                               shadow_payload=payload), payload)
        # The write-mode widening carries the refusal rather than a borrowed ledger.
        self.assertEqual(_gated_shadow_payload(self.conn, job_id=job, mode="auto",
                                              shadow_payload=payload,
                                              video_id=film)["evidence_ledger"]["refusal"],
                         "run_token_required")
        self.assertEqual(_gated_shadow_payload(self.conn, job_id=job, mode="auto",
                                              shadow_payload=payload, run_token=second,
                                              video_id=film)["evidence_ledger"]["status"],
                         "recorded")

    def test_weak_evidence_is_refused(self):
        # Each wave names its own attempt, so the reason below is the weak evidence and not
        # the missing token: a named run is what these refusals are about.
        thin_run = new_run_token()
        self.seed(job="cg2712-thin", film="telegram:-1002003004005:7001:2", run="cg2712r2",
                  token=thin_run)
        thin = self.apply(film="telegram:-1002003004005:7001:2", job="cg2712-thin",
                          support=MIN_SUPPORT_FRAMES - 1, run="cg2712r2", run_token=thin_run)
        self.assertEqual((thin["outcome"], thin["reason"]), ("blocked", "insufficient_support"))
        self.assertEqual(self.cast_rows("telegram:-1002003004005:7001:2"), [])

        near_run = new_run_token()
        self.seed(job="cg2712-near", film="telegram:-1002003004005:7001:3", moments="near",
                  run="cg2712r3", token=near_run)
        near = self.apply(film="telegram:-1002003004005:7001:3", job="cg2712-near",
                          run="cg2712r3", run_token=near_run)
        self.assertEqual((near["outcome"], near["reason"]),
                         ("blocked", "insufficient_temporal_gap"))

        barren_run = new_run_token()
        self.seed(job="cg2712-none", film="telegram:-1002003004005:7001:4", moments="none",
                  run="cg2712r4", token=barren_run)
        barren = self.apply(film="telegram:-1002003004005:7001:4", job="cg2712-none",
                            run="cg2712r4", run_token=barren_run)
        self.assertEqual((barren["outcome"], barren["reason"]),
                         ("blocked", "evidence_moments_absent"))

    def test_override_and_unmet_preconditions_are_refused(self):
        owned_run = new_run_token()
        self.seed(job="cg2712-own", film="telegram:-1002003004005:7001:5", override=True,
                  run="cg2712r5", token=owned_run)
        owned = self.apply(film="telegram:-1002003004005:7001:5", job="cg2712-own",
                           run="cg2712r5", run_token=owned_run)
        self.assertEqual((owned["outcome"], owned["reason"]),
                         ("blocked", "manual_override_present"))

        noopt_run = new_run_token()
        self.seed(job="cg2712-noopt", film="telegram:-1002003004005:7001:6",
                  opt_in_performer=False, run="cg2712r6", token=noopt_run)
        unopted = self.apply(film="telegram:-1002003004005:7001:6", job="cg2712-noopt",
                             run="cg2712r6", run_token=noopt_run)
        self.assertEqual((unopted["outcome"], unopted["reason"]),
                         ("blocked", "performer_not_opted_in"))

        nogal_run = new_run_token()
        self.seed(job="cg2712-nogal", film="telegram:-1002003004005:7001:7",
                  gallery_ready=False, run="cg2712r7", token=nogal_run)
        ungalled = self.apply(film="telegram:-1002003004005:7001:7", job="cg2712-nogal",
                              run="cg2712r7", run_token=nogal_run)
        self.assertEqual(ungalled["outcome"], "blocked")
        self.assertIn(ungalled["reason"], ("gallery_not_ready", "stale_lookalike_audit"))

        ks_run = new_run_token()
        self.seed(job="cg2712-ks", film="telegram:-1002003004005:7001:8", run="cg2712r8",
                  token=ks_run)
        killed = self.apply(film="telegram:-1002003004005:7001:8", job="cg2712-ks",
                            apply_enabled="false", run="cg2712r8", run_token=ks_run)
        self.assertEqual((killed["outcome"], killed["reason"]), ("blocked", "kill_switch_off"))

    def test_revert_refuses_to_overwrite_someone_elses_work(self):
        wave_a = new_run_token()
        self.seed(job="cg2712-a", film="telegram:-1002003004005:7001:9", run="cg2712r9",
                  token=wave_a)
        applied = self.apply(film="telegram:-1002003004005:7001:9", job="cg2712-a",
                             run="cg2712r9", run_token=wave_a)
        self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                          (json.dumps(["Synthetic One", "Editor Added"]),
                           "telegram:-1002003004005:7001:9"))
        self.conn.commit()
        conflict = revert_face_cast_decision(self.conn, applied["decision_id"], actor="admin")
        self.conn.commit()
        self.assertEqual((conflict["status"], conflict["reason"]),
                         ("conflict", "cast_modified_since_apply"))
        self.assertEqual(self.outcome(applied["decision_id"]),
                         ("applied", "revert_conflict:cast_modified_since_apply"))

        wave_b = new_run_token()
        self.seed(job="cg2712-b", film="telegram:-1002003004005:7001:10", run="cg2712r10",
                  token=wave_b)
        second = self.apply(film="telegram:-1002003004005:7001:10", job="cg2712-b",
                            run="cg2712r10", run_token=wave_b)
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id,"
            " performer_name, source, status, created_at, decided_at) VALUES"
            " ('cg2712-prop', %s, %s, %s, 'manual', 'approved', now(), now())",
            ("telegram:-1002003004005:7001:10", PERFORMER, NAME))
        self.conn.commit()
        vetoed = revert_face_cast_decision(self.conn, second["decision_id"], actor="admin")
        self.conn.commit()
        self.assertEqual((vetoed["status"], vetoed["reason"]),
                         ("conflict", "human_confirmed_after_apply"))
        # A batch revert reports the same refusal instead of forcing the row back.
        batch = revert_face_cast_batch(self.conn, "cg2712r10", actor="admin")
        self.assertEqual((batch["reverted"], batch["conflicts"]), (0, 1))

    def test_the_window_reads_of_the_wave_gate(self):
        """The report's own SQL against schema 60: epochs, settings payloads, applied audit."""
        wave = new_run_token()
        self.seed(token=wave)
        before = trial.read_counters(self.conn)
        applied = self.apply(run_token=wave)
        window = SINCE - timedelta(hours=1)

        audit = trial.read_cast_audit(self.conn, window, ["cg2712r1"])
        self.assertEqual((audit["readable"], audit["applied"], audit["foreign_applied"],
                          audit["runs_named"]), (True, 1, 0, 1))
        # A read that names no run attributes nothing to anybody: the same row is foreign
        # there, which is the honest shape rather than an explanation the wave did not earn.
        self.assertEqual((trial.read_cast_audit(self.conn, window)["applied"],
                          trial.read_cast_audit(self.conn, window)["foreign_applied"]), (0, 1))
        self.assertEqual(trial.read_settings_events(self.conn, window)["in_window"], 0)


        wanted = face_cast_control.load_face_cast_settings(self.conn)
        other = "shadow" if wanted["auto_mode_wanted"] != "shadow" else "off"
        # A switch that moves auto_mode alone, replaying the other wanted values unchanged.
        with self.conn:
            face_cast_control.apply_settings(
                self.conn,
                schedule_analysis_enabled=wanted["schedule_analysis_wanted"],
                auto_apply_enabled=wanted["auto_apply_wanted"],
                auto_mode=other, actor="cg2712", reason="mode switch only")
        mode_only = trial.read_settings_events(self.conn, window)
        self.assertEqual((mode_only["mode_only"], mode_only["widened"]), (1, 0))

        with self.conn:
            face_cast_control.apply_settings(
                self.conn,
                schedule_analysis_enabled=not wanted["schedule_analysis_wanted"],
                auto_apply_enabled=wanted["auto_apply_wanted"],
                auto_mode=other, actor="cg2712", reason="schedule moved too")
        widened = trial.read_settings_events(self.conn, window)
        self.assertEqual((widened["mode_only"], widened["widened"]), (1, 1))

        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_name, source,"
            " status, decision_job_id, created_at) VALUES ('cg2712-p1',%s,%s,'phash','pending',"
            " %s, CURRENT_TIMESTAMP)", (FILM, NAME, "cg2712-job-1"))
        self.conn.commit()
        writes = trial.read_writes(self.conn, ["cg2712-job-1"], window)
        self.assertEqual((writes["proposals_total"], writes["proposals_from_trial"]), (1, 1))
        self.assertEqual(writes["proposal_events"].get("created->pending"), None)
        self.assertEqual(writes["automation_changed"], 0)

        after = trial.read_counters(self.conn)
        self.assertEqual(after["cast_rows"] - before["cast_rows"], 1)
        self.assertEqual(after["optin_performers"], before["optin_performers"])

        reverted = revert_face_cast_decision(self.conn, applied["decision_id"], actor="cg2712")
        self.conn.commit()
        self.assertEqual(reverted["status"], "reverted")
        self.assertEqual(trial.read_cast_audit(self.conn, window, ["cg2712r1"])["applied"], 0)
        self.assertEqual(trial.read_counters(self.conn)["cast_rows"], before["cast_rows"])

    def _gate(self, argv: list[str]) -> tuple[int, dict]:
        """The gate's own entry point, with the JSON it prints back to the operator."""
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = trial.main(argv)
        return code, json.loads(buffer.getvalue())

    def test_the_wave_gate_certifies_this_wave_without_a_manual_flag(self):
        """pre, a wave the real writer cast, post - and the post needs no hand-held answer."""
        token, run = new_run_token(), "cg2712r11"
        job, film = "cg2712-e2e", "telegram:-1002003004005:7001:11"
        self.seed(job=job, film=film, run=run, token=token)
        self.seed_decision(job=job, film=film, run=run, token=token)

        with tempfile.TemporaryDirectory() as tmp:
            capture, log = Path(tmp) / "pre.json", Path(tmp) / "worker.log"
            log.write_text("synthetic capture: no failure markers, invented rows\n")
            window = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
            argv = ["--since", window.isoformat(), "--db-url", self.db_url,
                    "--logs", str(log), "--run-id", run, "--expect-mode", "auto"]
            # The wave happens in the environment that enables automation, and the operator
            # opens it by switching the mode and the writer - nothing else may move.
            with patch.dict(os.environ, _auto(), clear=True):
                # An operator row first: without one the wanted values come from the
                # deployment environment, and a switch there records nothing new.
                with self.conn:
                    face_cast_control.apply_settings(
                        self.conn, schedule_analysis_enabled=False, auto_apply_enabled=False,
                        auto_mode="shadow", actor="cg2712", reason="reviewed cohort only")
                current = face_cast_control.load_face_cast_settings(self.conn)
                with self.conn:
                    face_cast_control.apply_settings(
                        self.conn,
                        schedule_analysis_enabled=current["schedule_analysis_wanted"],
                        auto_apply_enabled=True, auto_mode="auto",
                        actor="cg2712", reason="wave opened")

                pre_code, pre = self._gate(argv + ["--phase", "pre", "--out", str(capture)])
                self.assertEqual(pre["privacy_guard"], "clean")
                # The only thing this host cannot prove is the playback lease: the version no
                # longer has to be answered by hand, because the checkout carries the marker
                # the wave is scoped to (raport-step5-rc823-2712 P1-4).
                self.assertEqual(sorted(pre["stops"]), ["viewer_unproven"])
                self.assertEqual(pre["gates"]["expect_version_source"], "checkout-file")
                self.assertEqual(pre_code, 1)
                self.assertEqual(pre["settings_events"]["widened"], 0)

                applied = self.apply(film=film, job=job, run=run, run_token=token)
                self.assertEqual((applied["outcome"], applied["changed"]), ("applied", True))

                post_code, post = self._gate(argv + ["--phase", "post",
                                                     "--counters-before", str(capture)])
            self.assertEqual(post["gates"]["expect_version"], pre["gates"]["app_version"])
            self.assertEqual(post["gates"]["expect_version_source"], "pre-capture")
            self.assertEqual(post["cast_audit"],
                             {"readable": True, "applied": 1, "reverted": 0,
                              "foreign_applied": 0, "runs_named": 1})
            self.assertEqual(post["settings_events"],
                             {"readable": True, "in_window": 2, "mode_only": 2, "noop": 0,
                              "widened": 0, "unproven": 0, "truncated": False,
                              "limit": trial.SETTINGS_EVENTS_READ_LIMIT})
            self.assertEqual((post["stops"], post["verdict"], post_code), ([], "clean", 0))

    def test_the_gate_refuses_an_expect_version_that_is_not_a_marker(self):
        """A typo in the flag is a bad argument, not a wave running the wrong release."""
        window = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        for value in ("v0.8.23", "0.8.23 production", "latest"):
            code, payload = self._gate(["--phase", "pre", "--since", window,
                                        "--db-url", self.db_url, "--expect-version", value])
            self.assertEqual((code, payload.get("mode"), payload.get("reason")),
                             (2, "refused", "expect_version_invalid"), value)
            self.assertNotIn("stops", payload, value)
        # A well-formed marker for another release is judged on its merits, not refused.
        code, payload = self._gate(["--phase", "pre", "--since", window, "--db-url", self.db_url,
                                    "--expect-version", "0.8.21"])
        self.assertEqual(payload["gates"]["expect_version_source"], "flag")
        self.assertIn("version_mismatch", payload["stops"])
        self.assertEqual(code, 1)

    def test_a_foreign_concurrent_cast_is_not_this_waves_accounting(self):
        """raport-step5-rc823-2712 P1-1, on the real schema: another writer inside the window.

        This wave applies one name under its own run; a second, un-named wave applies another
        while it runs. Aggregating the whole window used to let that foreign application stand
        as this wave's accounting, so the post read clean over a delta it did not own. The audit
        is grouped by attribution instead: the wave's own rows explain its own writes, and a
        hand it cannot name stops the wave.
        """
        own_run, foreign_run = "cg2712r12", "cg2712r13"
        own_token, foreign_token = new_run_token(), new_run_token()
        own_job, own_film = "cg2712-e2e-own", "telegram:-1002003004005:7001:12"
        foreign_job, foreign_film = "cg2712-e2e-foreign", "telegram:-1002003004005:7001:13"
        self.seed(job=own_job, film=own_film, run=own_run, token=own_token)
        self.seed(job=foreign_job, film=foreign_film, run=foreign_run, token=foreign_token)
        window = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
        argv = ["--since", window.isoformat(), "--db-url", self.db_url, "--run-id", own_run,
                "--expect-mode", "auto"]

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _auto(), clear=True):
            capture = Path(tmp) / "pre.json"
            pre_code, pre = self._gate(argv + ["--phase", "pre", "--out", str(capture)])
            self.assertEqual(pre["cast_audit"],
                             {"readable": True, "applied": 0, "reverted": 0,
                              "foreign_applied": 0, "runs_named": 1})
            own = self.apply(film=own_film, job=own_job, run=own_run, run_token=own_token)
            self.assertEqual((own["outcome"], own["changed"]), ("applied", True))
            # The concurrent wave: the real writer, under a run this report does not name.
            other = self.apply(film=foreign_film, job=foreign_job, run=foreign_run,
                               run_token=foreign_token)
            self.assertEqual((other["outcome"], other["changed"]), ("applied", True))
            code, post = self._gate(argv + ["--phase", "post",
                                            "--counters-before", str(capture)])

        self.assertEqual(pre_code, 1)  # the playback lease, as always on this host
        self.assertEqual(post["cast_audit"]["applied"], 1)
        self.assertEqual(post["cast_audit"]["foreign_applied"], 1)
        self.assertEqual(post["cast_audit"]["runs_named"], 1)
        # One application is explained, two rows moved: the extra hand is visible, not forgivable.
        self.assertIn("cast_audit_unattributed", post["stops"])
        self.assertIn("cast_rows_changed", post["stops"])
        self.assertEqual(post["verdict"], "stop")
        self.assertEqual(code, 1)
        # Naming both runs is the honest answer, and it moves the numbers, not the rule.
        self.assertEqual((trial.read_cast_audit(self.conn, window, [own_run])["applied"],
                          trial.read_cast_audit(self.conn, window, [own_run])["foreign_applied"]),
                         (1, 1))
        both = trial.read_cast_audit(self.conn, window, [own_run, foreign_run])
        self.assertEqual((both["applied"], both["foreign_applied"]), (2, 0))

    def test_a_settings_history_longer_than_the_read_says_so(self):
        """raport-step5-rc823-2712 P1-2: the newest rows are not the whole window.

        The read is ``ORDER BY event_id DESC LIMIT n``, so a widening can sit inside the trial
        and outside the slice - the bound walks insertion order, not time. Here a widening is
        the first row inserted and 512 sanctioned mode switches follow it, so the bounded read
        reports a clean, mode-only history that is not the history of the window.
        """
        window = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
        with self.conn:
            self.conn.execute(
                "INSERT INTO face_cast_setting_events (actor, before_settings, after_settings,"
                " reason, created_at) VALUES ('cg2712',"
                " '{\"auto_mode\":\"shadow\",\"schedule_analysis_enabled\":false}'::jsonb,"
                " '{\"auto_mode\":\"shadow\",\"schedule_analysis_enabled\":true}'::jsonb,"
                " 'a widening the slice will miss', to_timestamp(%s) + interval '600 seconds')",
                (window.timestamp(),))
            self.conn.execute(
                "INSERT INTO face_cast_setting_events (actor, before_settings, after_settings,"
                " reason, created_at)"
                " SELECT 'cg2712', '{\"auto_mode\":\"shadow\"}'::jsonb,"
                " '{\"auto_mode\":\"auto\"}'::jsonb, 'mode switch', to_timestamp(%s)"
                " + gs * interval '1 second' FROM generate_series(1, %s) AS gs",
                (window.timestamp(), trial.SETTINGS_EVENTS_READ_LIMIT))
        # The row moves a key the SHADOW promise does not own, so the payload check on a
        # history this size calls it a widening; the point here is the slice, not the verdict.
        events = trial.read_settings_events(self.conn, window)
        self.assertTrue(events["readable"])
        self.assertTrue(events["truncated"])
        self.assertEqual((events["in_window"], events["mode_only"]),
                         (trial.SETTINGS_EVENTS_READ_LIMIT, trial.SETTINGS_EVENTS_READ_LIMIT))
        self.assertEqual(events["widened"], 0)  # the widening is in the window, not in the read
        self.assertIn("settings_events_truncated",
                      _stops(_report(settings_events=events), baseline=_report()["counters"]))
        # Past the flood the same row is readable, and the payload check names it as a widening.
        short = trial.read_settings_events(self.conn, window + timedelta(seconds=600))
        self.assertFalse(short["truncated"])
        self.assertEqual((short["in_window"], short["widened"]), (1, 1))


def _report(**overrides) -> dict:
    """A post report whose blocks say "the wave wrote nothing", unless told otherwise."""
    report = {
        "phase": "post",
        "gates": {"app_version": "0.8.22", "expect_version": "0.8.22",
                  "expect_version_source": "flag", "expect_schema": 60, "viewer": False,
                  "viewer_proven": True, "budget_available": True,
                  "budget_remaining_gib": 250.0, "budget_day": "2026-12-27", "log_captures": 1},
        "schema": {"head": 60, "rows": [59, 60],
                   "columns": ["analysis_job_id", "phash_job_id", "run_token"]},
        "settings": {"readable": True, "auto_mode": "shadow", "auto_apply_enabled": False,
                     "db_status": "ok", "face_shadow_enabled": True, "biometric_enabled": True},
        "logs": {"readable": 1, "unreadable": 0, "log_fk_violations": 0,
                 "log_unstored_writes": 0, "log_extraction_failures": 0},
        "counters": {"cast_rows": 100, "optin_performers": 3, "optin_events": 9},
        "writes": {"proposals_total": 0, "proposals_from_trial": 0, "proposal_statuses": {},
                   "proposal_events": {}, "automation_rows": 0, "automation_changed": 0,
                   "automation_cast": 0},
        "settings_events": {"readable": True, "in_window": 0, "mode_only": 0, "noop": 0,
                            "widened": 0, "unproven": 0, "truncated": False,
                            "limit": trial.SETTINGS_EVENTS_READ_LIMIT},
        "cast_audit": {"readable": True, "applied": 0, "reverted": 0, "foreign_applied": 0,
                       "runs_named": 1},
        "ledger_ownership": {"jobs_with_rows": 0, "rows": 0, "rows_of_this_run": 0},
        "scope": {"runs_named": 1, "runs_seen": 1, "rows_closed": 1},
        "cohort": {"requested": 0, "with_trial_row": 0, "with_decision": 0, "uncovered": 0,
                   "unknown_ids": 0},
        "categories": {"queued": 0, "processing": 0, "completed": 1, "no_hits": 0,
                       "retried": 0, "errors": 0, "skipped": 0, "open": 0, "failed": 0,
                       "attempts_exhausted": 0, "closed_without_decision": 0,
                       "ledger_unwritten": 0},
        "films": {"with_trial_row": 1, "completed": 1, "certified_one": 0,
                  "certified_two_or_more": 1, "measured_zero": 0, "ledger_absent": 0},
        "by_reason": {},
        "attribution": {"decisions": 1, "tokens_missing": 0, "tokens_malformed": 0,
                        "decisions_before_window": 0, "named_decisions": 0,
                        "ledgers_unreadable": 0, "auto_gates": {}},
        "moments": {"certified_rows": 0, "crops_retained": 0, "claimed_rows": 1},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(report.get(key), dict):
            report[key] = {**report[key], **value}
        else:
            report[key] = value
    return report


def _stops(report: dict, *, baseline: dict | None = None, expect_mode: str = "shadow") -> list[str]:
    stops, _findings = trial.stops_for(phase=report["phase"], report=report, baseline=baseline,
                                       expect_mode=expect_mode, min_remaining_gib=25.0)
    return stops


class WaveGateShapeTests(unittest.TestCase):
    """Verdicts the gate has to reach from a payload alone - no database, no writes."""

    def test_a_full_pre_report_is_a_usable_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "pre.json"
            capture.write_text(json.dumps({
                "ok": True, "mode": "shadow-trial",
                "gates": {"app_version": "0.8.22", "expect_version": "0.8.21"},
                "counters": {"cast_rows": 100, "optin_performers": 3, "optin_events": 9}}))
            baseline, reason = trial.load_baseline(capture)
            self.assertEqual(reason, "")
            self.assertEqual(baseline["counters"]["cast_rows"], 100)
            self.assertEqual(baseline["gates"]["app_version"], "0.8.22")
            # The whole report was handed over as the before-capture - the way the pilot
            # harness did it - and the drift check must not invent a change out of that.
            self.assertEqual(_stops(_report(), baseline=baseline["counters"]), [])

    def test_a_flat_counters_block_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "flat.json"
            capture.write_text(json.dumps({"cast_rows": 100, "optin_performers": 3,
                                           "optin_events": 9}))
            baseline, reason = trial.load_baseline(capture)
            self.assertEqual((reason, baseline["counters"]["cast_rows"]), ("", 100))

    def test_a_capture_without_counters_is_refused_not_guessed(self):
        for payload, reason in ((json.dumps({"cast_rows": 100}), ""),
                                (json.dumps({"gates": {}}), "counters_before_unusable"),
                                (json.dumps([1, 2]), "counters_before_unreadable"),
                                ("not json", "counters_before_unreadable")):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "case.json"
                path.write_text(payload)
                baseline, got = trial.load_baseline(path)
                if reason:
                    self.assertEqual((baseline, got), (None, reason), payload)

    def test_the_settings_audit_of_the_window_is_judged_by_payload(self):
        for events, expected in (
                ({"readable": True, "in_window": 2, "mode_only": 2, "noop": 0, "widened": 0,
                  "unproven": 0}, []),
                ({"readable": True, "in_window": 1, "mode_only": 0, "noop": 0, "widened": 1,
                  "unproven": 0}, ["settings_widened_in_window"]),
                ({"readable": True, "in_window": 1, "mode_only": 0, "noop": 0, "widened": 0,
                  "unproven": 1}, ["settings_widened_in_window"]),
                ({"readable": False, "in_window": 0, "mode_only": 0, "noop": 0, "widened": 0,
                  "unproven": 0}, ["settings_events_unreadable"])):
            self.assertEqual(_stops(_report(settings_events=events),
                                    baseline=_report()["counters"]), expected, events)

    def test_growth_of_the_settings_audit_alone_is_not_cast_drift(self):
        # The pilot always appends its own off->shadow->off rows: a count diff there used to
        # stop every wave, including one that wrote nothing.
        baseline = {"cast_rows": 100, "optin_performers": 3, "optin_events": 5}
        report = _report(counters={"cast_rows": 100, "optin_performers": 3, "optin_events": 9})
        self.assertEqual(_stops(report, baseline=baseline), [])

    def test_cast_rows_must_be_explained_by_the_waves_own_audit(self):
        baseline = {"cast_rows": 100, "optin_performers": 3, "optin_events": 5}
        # SHADOW: it applied nothing, so any movement is somebody else's.
        self.assertEqual(_stops(_report(counters={"cast_rows": 101, "optin_performers": 3,
                                                  "optin_events": 6}), baseline=baseline),
                         ["cast_rows_changed"])
        # AUTO: the wave may cast exactly as far as its audit says it did.
        auto = {"settings": {"auto_mode": "auto", "auto_apply_enabled": True}}
        moved = _report(counters={"cast_rows": 102, "optin_performers": 3, "optin_events": 6},
                        cast_audit={"applied": 2}, **auto)
        self.assertEqual(_stops(moved, baseline=baseline, expect_mode="auto"), [])
        over = _report(counters={"cast_rows": 103, "optin_performers": 3, "optin_events": 6},
                       cast_audit={"applied": 2}, **auto)
        self.assertEqual(_stops(over, baseline=baseline, expect_mode="auto"),
                         ["cast_rows_changed"])
        blind = _report(counters={"cast_rows": 102, "optin_performers": 3, "optin_events": 6},
                        cast_audit={"readable": False, "applied": 0}, **auto)
        self.assertEqual(_stops(blind, baseline=baseline, expect_mode="auto"),
                         ["cast_rows_changed"])
        opted_out = _report(counters={"cast_rows": 100, "optin_performers": 4,
                                      "optin_events": 6})
        self.assertEqual(_stops(opted_out, baseline=baseline), ["optin_rows_changed"])

    def test_a_foreign_application_cannot_certify_this_wave(self):
        """raport-step5-rc823-2712 P1-1: the window's audit is not one number.

        The reported hole was arithmetic that lined up by luck: a foreign wave applies a
        name and this wave's unexplained +1 matches its count, so the old global ``applied``
        covered a write this wave never made. Scoped to the named runs, that row is foreign
        and the delta has no explanation; even a window with no movement at all is stopped,
        because a concurrent writer inside the trial makes the accounting unprovable.
        """
        baseline = {"cast_rows": 100, "optin_performers": 3, "optin_events": 5}
        auto = {"settings": {"auto_mode": "auto", "auto_apply_enabled": True}}
        # This wave applied nothing; a foreign wave applied exactly the observed +1.
        borrowed = _report(counters={"cast_rows": 101, "optin_performers": 3, "optin_events": 6},
                           cast_audit={"applied": 0, "reverted": 0, "foreign_applied": 1},
                           **auto)
        self.assertEqual(_stops(borrowed, baseline=baseline, expect_mode="auto"),
                         ["auto_wave_applied_nothing", "cast_audit_unattributed",
                          "cast_rows_changed"])
        # Same foreign row, no drift this wave can show: still not certifiable.
        beside = _report(counters={"cast_rows": 100, "optin_performers": 3, "optin_events": 6},
                         cast_audit={"applied": 0, "reverted": 0, "foreign_applied": 1})
        self.assertEqual(_stops(beside, baseline=baseline), ["cast_audit_unattributed"])
        # A SHADOW window is never allowed a foreign application, applied rows or not.
        shadow_moved = _report(counters={"cast_rows": 101, "optin_performers": 3,
                                         "optin_events": 6},
                               cast_audit={"applied": 1, "foreign_applied": 0})
        self.assertEqual(_stops(shadow_moved, baseline=baseline), ["cast_rows_changed"])

    def test_an_empty_auto_wave_is_not_a_graduation_signal(self):
        """raport-autoplan-2712 A7: zero opt-ins used to read as a clean procedure."""
        baseline = {"cast_rows": 100, "optin_performers": 0, "optin_events": 5}
        auto = {"settings": {"auto_mode": "auto", "auto_apply_enabled": True}}
        empty = _report(counters={"cast_rows": 100, "optin_performers": 0, "optin_events": 6},
                        cast_audit={"applied": 0, "reverted": 0, "foreign_applied": 0}, **auto)
        self.assertEqual(_stops(empty, baseline=baseline, expect_mode="auto"),
                         ["auto_wave_applied_nothing"])
        # The same wave that wrote one row is certifiable: the stop is about emptiness.
        wrote = _report(counters={"cast_rows": 101, "optin_performers": 0, "optin_events": 6},
                        cast_audit={"applied": 1}, **auto)
        self.assertEqual(_stops(wrote, baseline=baseline, expect_mode="auto"), [])
        # A SHADOW trial writes nothing by promise, so it is never stopped for it.
        self.assertEqual(_stops(_report(counters={"cast_rows": 100, "optin_performers": 0,
                                                  "optin_events": 6}), baseline=baseline), [])

    def test_a_truncated_settings_history_is_not_a_clean_window(self):
        """raport-step5-rc823-2712 P1-2: reading the newest 64 rows said "readable: true"."""
        baseline = _report()["counters"]
        for events, expected in (
                # The whole window fitted, and it held only mode switches.
                ({"readable": True, "in_window": 2, "mode_only": 2, "noop": 0, "widened": 0,
                  "unproven": 0, "truncated": False}, []),
                # The read hit its bound: an older widening is hidden, so the window is
                # unproven whether or not the slice it saw looks clean.
                ({"readable": True, "in_window": 512, "mode_only": 512, "noop": 0,
                  "widened": 0, "unproven": 0, "truncated": True},
                 ["settings_events_truncated"]),
                # A truncation that also saw a widening reports the widening too.
                ({"readable": True, "in_window": 512, "mode_only": 511, "noop": 0,
                  "widened": 1, "unproven": 0, "truncated": True},
                 ["settings_events_truncated", "settings_widened_in_window"])):
            self.assertEqual(_stops(_report(settings_events=events), baseline=baseline),
                             expected, events)

    def test_the_writer_switch_is_judged_against_the_promised_mode(self):
        # A SHADOW trial beside an enabled writer is still refused, and an off promise is
        # still refused while the switch is on.
        self.assertEqual(_stops(_report(settings={"auto_apply_enabled": True})),
                         ["auto_apply_enabled"])
        self.assertEqual(_stops(_report(settings={"auto_mode": "auto",
                                                  "auto_apply_enabled": True}),
                                baseline=_report()["counters"]),
                         ["auto_apply_enabled", "auto_mode_mismatch"])
        # A wave that promised to cast is only certifiable while the writer is on, and while
        # it has something to show for it; otherwise "no rows moved" would be read as a pass
        # instead of as a switch nobody enabled or an empty wave.
        self.assertEqual(_stops(_report(settings={"auto_mode": "auto"}),
                                baseline=_report()["counters"], expect_mode="auto"),
                         ["auto_apply_disabled"])
        self.assertEqual(_stops(_report(
            counters={"cast_rows": 101, "optin_events": 9},
            settings={"auto_mode": "auto", "auto_apply_enabled": True},
            cast_audit={"applied": 1}), baseline=_report()["counters"], expect_mode="auto"), [])

    def test_the_version_a_post_is_judged_on_comes_from_the_pre_capture(self):
        # A literal here was stale on the first release after it was written, so the default
        # now comes from the checkout's own VERSION file (P1-4).
        self.assertEqual(trial.resolve_expect_version(None, {}),
                         (trial.checkout_version(), "checkout-file"))
        self.assertEqual(trial.EXPECTED_VERSION,
                         (trial.REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip())
        self.assertEqual(trial.resolve_expect_version(None, {"app_version": "0.8.22"}),
                         ("0.8.22", "pre-capture"))
        self.assertEqual(trial.resolve_expect_version("0.8.23", {"app_version": "0.8.22"}),
                         ("0.8.23", "flag"))
        baseline = _report()["counters"]
        # Redeployed between the two phases: the wave is no longer the one that was captured.
        self.assertEqual(_stops(_report(gates={"app_version": "0.8.23"}), baseline=baseline),
                         ["version_mismatch"])
        self.assertEqual(_stops(_report(gates={"app_version": "0.8.22"}), baseline=baseline), [])
        # A version nobody proved is a stop of its own, not a mismatch against an empty string.
        self.assertEqual(_stops(_report(gates={"app_version": "", "expect_version": ""}),
                                baseline=baseline), ["version_unproven"])

    def test_a_malformed_expect_version_is_not_a_release_marker(self):
        """raport-step5-rc823-2712 P1-4: the flag is a release marker, not free text."""
        for value in ("v0.8.23", "latest", "0.8.23 production", "0.8.23; drop table",
                      "0.8.23" + "x" * 64, "8.23.", "..8.23", ""):
            self.assertFalse(trial.is_expect_version(value), value)
        for value in ("0.8.23", "1", "0.8.23-rc1", "0.9+build2", " 0.8.23 "):
            self.assertTrue(trial.is_expect_version(value), value)



if __name__ == "__main__":
    unittest.main()
