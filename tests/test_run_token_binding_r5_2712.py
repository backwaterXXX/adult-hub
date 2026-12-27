"""A face-cast decision may only be judged by the run it can name.

raport-revrc2-r4-2712 B1: the contract "no run token, no ledger" was documented and then
not enforced. Every decision path - the AUTO write, the replay of a stored decision, the
cohort preview - fell through to whatever the job held newest when the token was missing,
empty, blank or malformed, and the pre-0060 rows that name no run were read as if they
certified the caller. Here they do not: an un-named attempt is refused, a ledger belonging
to another run or measured on another film is refused, and the refusal is reported as
itself (``evidence_run_unattributed``, ``ledger_of_another_run``,
``ledger_film_mismatch``) instead of masquerading as "this film held nothing".

The reads that exist to *show* history are asserted to still show it. A reviewer's view of
an unattributed ledger, an explicit ``run_number``, and the ``absent``/``zero`` split are
not touched by the contract, because a refusal that erases what a job left behind would
hide the very thing the report needed to see.

EVERY ROW IN THIS FILE IS INVENTED: the films, jobs, performer, moments and run ids carry
the ``rtb2712`` prefix, and nothing here reads a catalog film, media or production row. No
threshold is lowered to make a case pass - the refusals are asserted against the modules'
own constants and reason codes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.face_cast_auto import (
    MIN_TEMPORAL_GAP_SECONDS,
    REASON_EVIDENCE_FILM_MISMATCH,
    REASON_RUN_TOKEN_MISSING,
    dry_run_cast_qualification,
    dry_run_recent_qualifications,
    evaluate_and_apply_face_cast,
    evidence_replay,
    normalize_source_key,
)
from common.face_run_attribution import new_run_token
from common.video_face_evidence import (
    LEDGER_REFUSAL_FILM_MISMATCH,
    LEDGER_REFUSAL_OTHER_RUN,
    LEDGER_REFUSAL_TOKEN_REQUIRED,
    TOKEN_POLICY_REQUIRED,
    load_moment_ledger,
    store_moments,
)
from pg_helper import PgTestCase

_KEPT_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "PYTHONPATH",
    "ADULT_HUB_TEST_PROFILE", "ADULT_HUB_REQUIRE_TEST_DATABASE", "CONFIG_PATH",
    "DATABASE_URL", "TEST_DATABASE_URL", "STANDALONE_DATABASE_URL",
    "TELEGRAM_FINGERPRINT_USAGE_PATH",
)

PERFORMER = "stashdb:rtb-synthetic"
NAME = "Synthetic Binding"
MODEL = "synthetic_model_v1"
FINGERPRINT = "fedcba9876543210"
CHANNEL = "channel-rtb2712"


def _auto_env() -> dict[str, str]:
    """The writer switched on, for this process only, with the test's own database."""
    return {**{name: os.environ[name] for name in _KEPT_ENV if name in os.environ},
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto",
            "FACE_CAST_AUTO_APPLY_ENABLED": "true"}


class RunTokenContractTests(PgTestCase):
    """Schema 60, the real gate chain, and one invented film per case."""

    def setUp(self):
        super().setUp()
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s,'stashdb','rtb-synthetic',%s,true) ON CONFLICT (id) DO NOTHING",
            (PERFORMER, NAME))
        # The schema ties the vector to the status: only a ready gallery may carry one.
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status,"
            " centroid, embedding_dimensions, reference_image_count, unique_image_count,"
            " single_face_count, accepted_reference_count, excluded_reference_count,"
            " consensus_threshold, minimum_support, minimum_coverage,"
            " reference_set_updated_at, built_at) VALUES (%s,%s,'ready',%s,4,5,5,5,4,1,0.6,2,0.8,"
            " now() - interval '2 hours', now() - interval '2 hours')"
            " ON CONFLICT (performer_id) DO UPDATE SET status = EXCLUDED.status,"
            " model_version = EXCLUDED.model_version, centroid = EXCLUDED.centroid,"
            " accepted_reference_count = EXCLUDED.accepted_reference_count",
            (PERFORMER, MODEL, b"\x00" * 16))
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count,"
            " group_count, member_count, centroid_threshold, individual_threshold)"
            " VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
            " ON CONFLICT (audit_key) DO NOTHING")
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers (performer_id, opt_in_enabled,"
            " adult_verified, verified_by, verified_at) VALUES (%s,true,true,'admin',"
            " CURRENT_TIMESTAMP) ON CONFLICT (performer_id) DO NOTHING", (PERFORMER,))
        self.conn.commit()

    def _film(self, ordinal: int, *, run: str = "rtb2712r") -> tuple[str, str]:
        """A fresh invented film with its own finished fingerprint task."""
        job, film = "rtb2712-j%d" % ordinal, "telegram:-1002003004005:7009:%d" % ordinal
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers,"
            " categories, tags, scene_match_source, scene_match_external_id,"
            " performer_resolution) VALUES (%s,'telegram','Synthetic Binding Scene',"
            " %s,900,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb,'stashdb',%s,"
            " %s::jsonb)",
            (film, CHANNEL, "sc-rtb%d" % ordinal, json.dumps({"performers": [NAME]})))
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
            " VALUES (%s,'PHASH',%s)", (film, FINGERPRINT))
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind,"
            " run_id) VALUES (%s,%s,'synthetic-v1','ffmpeg-v2',900000000,'phash-generation',"
            "'done',%s,'phash','phash-generation',%s)", (job, film, FINGERPRINT, run))
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources (source_key, source_kind, source_value,"
            " opt_in_enabled, adult_verified, verified_by, verified_at)"
            " VALUES (%s,'channel',%s,true,true,'admin',CURRENT_TIMESTAMP),"
            "        (%s,'video',%s,true,true,'admin',CURRENT_TIMESTAMP)"
            " ON CONFLICT (source_key) DO NOTHING",
            (normalize_source_key("channel", CHANNEL), CHANNEL,
             normalize_source_key("video", film), film))
        self.conn.commit()
        return job, film

    def _ledger(self, job: str, film: str, token: str | None, *, count: int = 2,
                recorded_zero: bool = False) -> None:
        """The moments one attempt filed, under the run that filed them."""
        with self.conn:
            store_moments(self.conn, job_id=job, video_id=film, model_version=MODEL,
                          run_token=token, recorded_zero=recorded_zero,
                          moments=[{"moment_ordinal": index + 1,
                                    "timestamp_seconds": 5.0
                                    + index * MIN_TEMPORAL_GAP_SECONDS * 4,
                                    "box_min_side": 96, "image_bytes": b"crop"}
                                   for index in range(count)])

    def _write(self, job: str, film: str, run_token: str | None) -> dict:
        with patch.dict(os.environ, _auto_env(), clear=True):
            result = evaluate_and_apply_face_cast(
                self.conn, job_id=job, video_id=film,
                summary={"level": "auto", "performer_id": PERFORMER, "score": 0.91,
                         "margin": 0.25, "support": 2},
                shadow_payload={"model_version": MODEL,
                                "observations": [{"timestamp_s": 5.0}]},
                run_token=run_token)
            self.conn.commit()
        return result

    def _decision(self, job: str, film: str, token: str | None) -> None:
        """The stored decision a wave leaves behind, attributed to ``token`` or to nobody."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id,"
                " model_version, threshold, required_margin, level, reason, performer_id,"
                " score, support, frames_in, frames_without_face, frames_multiple_faces,"
                " frames_small_face, frames_invalid, faces_usable, run_token)"
                " VALUES (%s,%s,%s,%s,0.6,0.12,'auto','unambiguous',%s,0.91,2,25,20,0,2,0,3,%s)",
                (job, job, film, MODEL, PERFORMER, token))

    def _cast(self, film: str) -> list[str]:
        return [row[0] for row in self.conn.execute(
            "SELECT performer_name FROM video_performers WHERE video_id = %s"
            " ORDER BY position", (film,)).fetchall()]

    def _refusals(self, reason: str) -> int:
        return int(self.conn.execute(
            "SELECT count(*) FROM face_cast_decisions_audit WHERE outcome = 'blocked'"
            " AND reason = %s", (reason,)).fetchone()[0])

    # ---------------------------------------------------------------- the refusal itself

    def test_an_attempt_that_names_no_run_is_refused_and_says_so(self):
        """The negative half of B1: every way of not naming a run answers with the gap.

        A garbage label is included on purpose. ``normalize_run_token`` raises for it,
        which is right for a writer and would be wrong here: a read must report a refusal,
        not throw on the way to one, so an operator sees ``evidence_run_unattributed``
        rather than a traceback.
        """
        named = new_run_token()
        job, film = self._film(1)
        self._ledger(job, film, named)
        applied = self._write(job, film, named)
        self.assertEqual((applied["outcome"], applied["changed"]), ("applied", True))
        self.assertEqual(self._cast(film), [NAME])

        for index, unnameable in enumerate((None, "", "   ", "\t", "not-a-token",
                                            "Z" * 16, "0" * 7, 4211)):
            with self.subTest(run_token=repr(unnameable)):
                other_job, other_film = self._film(10 + index)
                # The rows exist; the caller simply cannot say it wrote them.
                self._ledger(other_job, other_film, new_run_token())
                refused = self._write(other_job, other_film, unnameable)
                self.assertEqual((refused["outcome"], refused["reason"]),
                                 ("blocked", REASON_RUN_TOKEN_MISSING))
                self.assertFalse(refused["changed"])
                self.assertEqual(self._cast(other_film), [])
        self.assertEqual(self._refusals(REASON_RUN_TOKEN_MISSING), 8)

    def test_a_replay_that_names_no_run_reads_no_rows_at_all(self):
        """The read side of the same rule: the refusal is the answer, not a step to a fallback."""
        job, film = self._film(2)
        token = new_run_token()
        self._ledger(job, film, token)

        refused = evidence_replay(self.conn, job, MODEL)
        self.assertEqual(refused["observations"], [])
        self.assertEqual((refused["evidence_ledger"]["refusal"],
                          refused["evidence_ledger"]["attribution"]),
                         (LEDGER_REFUSAL_TOKEN_REQUIRED, "none"))
        self.assertIsNone(refused["evidence_ledger"]["independent_moment_count"])
        # A caller may not even ask the strict read for "the newest" instead.
        strict = load_moment_ledger(self.conn, job, run_token_policy=TOKEN_POLICY_REQUIRED)
        self.assertEqual(strict["refusal"], LEDGER_REFUSAL_TOKEN_REQUIRED)
        self.assertEqual(strict["moments"], [])
        # The run that wrote them is answered in full.
        own = evidence_replay(self.conn, job, MODEL, run_token=token, video_id=film)
        self.assertEqual([item["timestamp_seconds"] for item in own["observations"]],
                         [5.0, 5.0 + MIN_TEMPORAL_GAP_SECONDS * 4])
        self.assertEqual(own["evidence_ledger"]["attribution"], "run-token")

    # ----------------------------------------------------------- another run, another film

    def test_a_ledger_another_run_wrote_certifies_nothing(self):
        """Foreign run: the rows on this job belong to somebody else's attempt."""
        job, film = self._film(3)
        owner, stranger = new_run_token(), new_run_token()
        self._ledger(job, film, owner)

        borrowed = evidence_replay(self.conn, job, MODEL, run_token=stranger, video_id=film)
        self.assertEqual(borrowed["observations"], [])
        # Not "this film held nothing" - the film holds a run this caller is not.
        self.assertEqual(borrowed["evidence_ledger"]["refusal"], LEDGER_REFUSAL_OTHER_RUN)
        self.assertEqual(borrowed["evidence_ledger"]["status"], "absent")

        refused = self._write(job, film, stranger)
        self.assertEqual((refused["outcome"], refused["reason"]),
                         ("blocked", "evidence_moments_absent"))
        self.assertEqual(self._cast(film), [])
        # The owning attempt is applied, which is what makes the refusal above a judgement
        # about attribution rather than a blanket inability to write.
        applied = self._write(job, film, owner)
        self.assertEqual((applied["outcome"], applied["changed"]), ("applied", True))

    def test_a_ledger_measured_on_another_film_certifies_nothing(self):
        """The token names a run, and a run belongs to one film: the binding is checked.

        ``store_moments`` refuses to file rows under a film its task does not belong to, so
        the drift this guard closes is the one that really happens: the ledger and the row
        being replayed come to name different films - an identity merge re-pointing a task,
        a face-only decision filed against another id. The rows are moved by hand here, the
        way an old migration would have left them, and the read is asked about the film the
        decision names.
        """
        job, film = self._film(4)
        drifted = "telegram:-1002003004005:7009:40"
        token = new_run_token()
        self._ledger(job, film, token)
        with self.conn:
            self.conn.execute("UPDATE video_face_evidence SET video_id = %s WHERE job_id = %s",
                              (drifted, job))

        mismatched = evidence_replay(self.conn, job, MODEL, run_token=token, video_id=film)
        self.assertEqual(mismatched["observations"], [])
        self.assertEqual(mismatched["evidence_ledger"]["refusal"], LEDGER_REFUSAL_FILM_MISMATCH)
        self.assertIsNone(mismatched["evidence_ledger"]["independent_moment_count"])

        refused = self._write(job, film, token)
        self.assertEqual((refused["outcome"], refused["reason"]),
                         ("blocked", REASON_EVIDENCE_FILM_MISMATCH))
        self.assertEqual(self._cast(film), [])
        # The same rows, named against the film they really describe, are a ledger: the
        # binding asks which film the moments are about, not whether a token exists.
        honest = evidence_replay(self.conn, job, MODEL, run_token=token, video_id=drifted)
        self.assertIsNone(honest["evidence_ledger"]["refusal"])
        self.assertEqual(len(honest["observations"]), 2)

    def test_one_token_on_two_tasks_reads_two_separate_ledgers(self):
        """Collision: a repeated token is not a passport between tasks.

        The read is keyed on the task *and* the token, so a run that reused one label
        across two jobs still cannot answer for the other job - and a job that holds
        nothing under that label is refused rather than shown its neighbour's moments.
        """
        shared = new_run_token()
        job_a, film_a = self._film(6)
        job_b, film_b = self._film(7)
        self._ledger(job_a, film_a, shared)

        on_a = evidence_replay(self.conn, job_a, MODEL, run_token=shared, video_id=film_a)
        self.assertEqual(len(on_a["observations"]), 2)
        empty_b = evidence_replay(self.conn, job_b, MODEL, run_token=shared, video_id=film_b)
        self.assertEqual(empty_b["observations"], [])
        self.assertIsNone(empty_b["evidence_ledger"]["refusal"],
                          "job b was never measured; that is absence, not a foreign run")
        self.assertEqual((empty_b["evidence_ledger"]["status"],
                          empty_b["evidence_ledger"]["attribution"]), ("absent", "none"))
        self.assertEqual(self._write(job_b, film_b, shared)["reason"],
                         "evidence_moments_absent")

        # Now job b holds its own rows under the same label: the two still do not merge.
        self._ledger(job_b, film_b, shared)
        self.assertEqual(len(evidence_replay(self.conn, job_b, MODEL, run_token=shared,
                                             video_id=film_b)["observations"]), 2)
        self.assertEqual(len(evidence_replay(self.conn, job_a, MODEL, run_token=shared,
                                             video_id=film_a)["observations"]), 2)
        self.assertEqual(self._write(job_b, film_b, shared)["outcome"], "applied")

    def test_a_retry_takes_the_ledger_with_it(self):
        """Old run: the attempt a re-run replaced may not read the frames that replaced it."""
        job, film = self._film(8)
        first, second = new_run_token(), new_run_token()
        self._ledger(job, film, first)
        self._decision(job, film, first)
        # ``store_moments`` swaps the whole ledger, so only the newest attempt's rows are
        # left behind - which is exactly what a replay of the first decision must not borrow.
        self._ledger(job, film, second)

        stale = evidence_replay(self.conn, job, MODEL, run_token=first, video_id=film)
        self.assertEqual(stale["observations"], [])
        self.assertEqual(stale["evidence_ledger"]["refusal"], LEDGER_REFUSAL_OTHER_RUN)
        with patch.dict(os.environ, _auto_env(), clear=True):
            preview = dry_run_cast_qualification(self.conn, job_id=job, video_id=film,
                                                 run_token=first)
        self.assertEqual(preview["verdict"], "blocked")
        self.assertEqual(self._cast(film), [])
        own = evidence_replay(self.conn, job, MODEL, run_token=second, video_id=film)
        self.assertEqual(len(own["observations"]), 2)

        # The cohort preview is the same decision path: a stored row naming the superseded
        # run is not certified by the rows that superseded it.
        with patch.dict(os.environ, _auto_env(), clear=True):
            report = dry_run_recent_qualifications(self.conn, limit=10)
        shown = [item for item in report["items"] if item["job_id"] == job]
        self.assertEqual(len(shown), 1, report)
        self.assertNotEqual(shown[0]["verdict"], "would_apply", shown[0])
        self.assertEqual(report["by_reason"].get("evidence_moments_absent"), 1, report)

    # --------------------------------------------------------------- stored decisions

    def test_a_stored_decision_naming_no_run_replays_as_refused(self):
        """A wave that stamped nothing can be displayed but not replayed into a cast."""
        anonymous_job, anonymous_film = self._film(9)
        named_job, named_film = self._film(10)
        named_token = new_run_token()
        self._ledger(anonymous_job, anonymous_film, None)      # the pre-0060 shape
        self._decision(anonymous_job, anonymous_film, None)
        self._ledger(named_job, named_film, named_token)
        self._decision(named_job, named_film, named_token)

        with patch.dict(os.environ, _auto_env(), clear=True):
            report = dry_run_recent_qualifications(self.conn, limit=10)
        shown = {item["job_id"]: item for item in report["items"]}
        self.assertEqual(shown[anonymous_job]["verdict"], "blocked")
        self.assertEqual(shown[anonymous_job]["reason"], REASON_RUN_TOKEN_MISSING)
        self.assertEqual(shown[named_job]["verdict"], "would_apply", shown[named_job])
        self.assertEqual(report["by_reason"].get(REASON_RUN_TOKEN_MISSING), 1, report)

        # Asked directly, with no run named, the preview refuses instead of replaying the
        # newest rows on the anonymous job.
        with patch.dict(os.environ, _auto_env(), clear=True):
            preview = dry_run_cast_qualification(self.conn, job_id=anonymous_job,
                                                 video_id=anonymous_film)
        self.assertEqual((preview["verdict"], preview["reason"]),
                         ("blocked", REASON_RUN_TOKEN_MISSING))
        self.assertEqual(self._cast(anonymous_film), [])
        self.assertEqual(self._cast(named_film), [])

    # ------------------------------------------------------------------- the history view

    def test_the_history_a_job_left_behind_stays_readable(self):
        """The display reads are untouched: a refusal must not delete what a film recorded.

        Nothing here widens or narrows what ``absent`` and ``zero`` mean, and an
        unattributed ledger keeps both its count and its name for the reads that ask the
        history question, so an operator auditing an old wave still sees the rows.
        """
        job, film = self._film(11)
        self._ledger(job, film, None)
        history = load_moment_ledger(self.conn, job)
        self.assertEqual((history["attribution"], history["status"],
                          history["independent_moment_count"], history["refusal"]),
                         ("unattributed-latest", "recorded", 2, None))
        by_number = load_moment_ledger(self.conn, job, run_number=1)
        self.assertEqual((by_number["attribution"], len(by_number["moments"])),
                         ("run-number", 2))

        # A measured zero keeps its own answer under every policy: "looked, found nothing"
        # is not the same statement as "never looked".
        zero_job, zero_film = self._film(12)
        zero_token = new_run_token()
        self._ledger(zero_job, zero_film, zero_token, count=0, recorded_zero=True)
        for ledger in (load_moment_ledger(self.conn, zero_job),
                       load_moment_ledger(self.conn, zero_job, run_token=zero_token,
                                          run_token_policy=TOKEN_POLICY_REQUIRED)):
            self.assertEqual(ledger["status"], "zero")
            self.assertEqual(ledger["independent_moment_count"], 0)
        self.assertEqual(self._write(zero_job, zero_film, zero_token)["reason"],
                         "insufficient_temporal_gap")

        # A job that was never measured is still absent, not refused, when a run is named.
        barren_job, barren_film = self._film(13)
        barren = load_moment_ledger(self.conn, barren_job, run_token=new_run_token(),
                                    run_token_policy=TOKEN_POLICY_REQUIRED)
        self.assertEqual((barren["status"], barren["refusal"]), ("absent", None))
        self.assertEqual(self._write(barren_job, barren_film, new_run_token())["reason"],
                         "evidence_moments_absent")

    # --------------------------------------- a handed-in ledger under a write mode

    def test_a_handed_in_ledger_never_certifies_an_auto_write(self):
        """The final review's B1: under ``auto`` the gate reads the table, not the caller.

        ``_gated_shadow_payload`` used to keep any ``evidence_ledger`` the payload already
        carried, so a caller of the public writer could hand in a complete-looking ledger -
        one with no run behind it, or with moments this run never stored - and bypass the
        strict read. The gate then judged the dict, which is a claim, not evidence. These
        cases hold in both directions: a fabricated ledger certifies nothing, and a ledger
        that contradicts the real rows cannot veto them either - the database decides.

        EVERY LEDGER HERE IS INVENTED: the payload dict is built by hand, and it is refused
        precisely because the ``video_face_evidence`` table says nothing backs it.
        """
        def permissive_ledger(job: str, film: str, token: str) -> dict:
            return {"job_id": job, "video_id": film, "run_token": token,
                    "attribution": "run-token", "status": "recorded", "refusal": None,
                    "independent_moment_count": 2, "crops_retained": 2,
                    "crops_missing": 0,
                    "moments": [{"moment_ordinal": 1, "timestamp_seconds": 5.0},
                                {"moment_ordinal": 2,
                                 "timestamp_seconds": 5.0 + MIN_TEMPORAL_GAP_SECONDS * 4}]}

        def write_with_ledger(job: str, film: str, run_token, ledger: dict) -> dict:
            with patch.dict(os.environ, _auto_env(), clear=True):
                result = evaluate_and_apply_face_cast(
                    self.conn, job_id=job, video_id=film,
                    summary={"level": "auto", "performer_id": PERFORMER, "score": 0.91,
                             "margin": 0.25, "support": 2},
                    shadow_payload={"model_version": MODEL,
                                    "observations": [{"timestamp_s": 5.0}],
                                    "evidence_ledger": ledger},
                    run_token=run_token)
                self.conn.commit()
            return result

        # A claim with no rows behind it: the strict DB read answers ``absent`` and the
        # write is refused, however complete the handed-in ledger looks.
        invented = new_run_token()
        barren_job, barren_film = self._film(20)
        refused = write_with_ledger(barren_job, barren_film, invented,
                                    permissive_ledger(barren_job, barren_film, invented))
        self.assertEqual((refused["outcome"], refused["reason"]),
                         ("blocked", "evidence_moments_absent"))
        self.assertFalse(refused["changed"])
        self.assertEqual(self._cast(barren_film), [])

        # The legacy shape with no run named: rows that predate attribution are a
        # reviewer's history, not a passport - the refusal is the token gap, reported as
        # such, not a silent adoption of the unattributed counts.
        for index, unnameable in enumerate((None, "", "   ", "not-a-token")):
            with self.subTest(run_token=repr(unnameable)):
                legacy_job, legacy_film = self._film(30 + index)
                self._ledger(legacy_job, legacy_film, None)
                denied = write_with_ledger(legacy_job, legacy_film, unnameable,
                                           permissive_ledger(legacy_job, legacy_film,
                                                             "no-run-behind-this"))
                self.assertEqual((denied["outcome"], denied["reason"]),
                                 ("blocked", REASON_RUN_TOKEN_MISSING))
                self.assertEqual(self._cast(legacy_film), [])

        # The other direction: real rows still apply when the caller hands in a ledger
        # that contradicts them - the fix is the table as the single authority, not a
        # blanket block on payloads that carry a ledger.
        honest_job, honest_film = self._film(40)
        honest = new_run_token()
        self._ledger(honest_job, honest_film, honest)
        contradicting = dict(permissive_ledger(honest_job, honest_film, honest),
                             status="absent", independent_moment_count=None, moments=[])
        applied = write_with_ledger(honest_job, honest_film, honest, contradicting)
        self.assertEqual((applied["outcome"], applied["changed"]), ("applied", True))
        self.assertEqual(self._cast(honest_film), [NAME])
