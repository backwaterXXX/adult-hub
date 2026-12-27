"""Cast-supplement approval and rollback (cast-safe-2512): the empty-cast case.

Scope is the approval/undo layer only - the gate chain itself is already covered by
``test_face_cast_auto``, ``test_face_cast_pilot`` and the alias suites. What was
missing here, and what this module pins down, is the four things an operator needs
to approve a *supplement of an empty cast* and take it back:

1. the empty-cast consent gate had no assertion at all: writing into a film with no
   cast is a separate permission (``allow_without_existing_cast``), and both the
   preview and the writer have to refuse without it;
2. the preview answered ``would_add: true`` without saying *what* it would add or
   whether the film was empty, so the supplement being approved was invisible;
3. the persisted provenance record (which name came from which confirmation, against
   which fingerprint, model and revision) was never read back, and had to survive an
   undo so the trail outlives the change;
4. the writer re-reads the film and the consent inside its own transaction, so an
   answer an operator saw seconds earlier can never be carried into the write.

Synthetic rows in the disposable test database, no names of real people, no
production data, and no threshold, alias confirmation, scheduler or flag default is
touched: the flags here are the ones the live path already reads.
"""

from __future__ import annotations

import json
import os
import threading
from unittest.mock import patch

from common import db
from common.cast_merge import cast_names
from common.face_cast_auto import (
    AUTO_CAST_ACTOR,
    dry_run_cast_qualification,
    dry_run_recent_qualifications,
    evaluate_and_apply_face_cast,
    normalize_source_key,
    revert_face_cast_decision,
)
from common.face_run_attribution import new_run_token
from common.video_face_evidence import store_moments
from pg_helper import PgTestCase
from test_face_cast_auto import _process_env

MODEL = "buffalo_l"
FP = "0123456789abcdef"
CHANNEL = "channel-alpha"
ALICE = "stashdb:alice"
ALICE_NAME = "Alice Able"
CAROL = "stashdb:carol"
CAROL_NAME = "Carol Cross"


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class CastSafeSupplement2512Test(PgTestCase):
    def setUp(self):
        super().setUp()
        self.env = _process_env({
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto",
            "FACE_CAST_AUTO_APPLY_ENABLED": "true",
        })

    # ------------------------------------------------------------------ seed
    def _catalogue(self, performer_id: str, name: str) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES (%s, %s, %s, %s, true) ON CONFLICT (id) DO NOTHING",
            (performer_id, performer_id.split(":")[0], performer_id.split(":")[-1], name),
        )
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, "
            "reference_set_updated_at, built_at) "
            "VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
            "now() - interval '2 hours', now() - interval '2 hours') "
            "ON CONFLICT (performer_id) DO NOTHING",
            (performer_id, MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers "
            "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, true, true, 'admin', CURRENT_TIMESTAMP) "
            "ON CONFLICT (performer_id) DO NOTHING", (performer_id,),
        )

    def _stamp_audit(self) -> None:
        """The lookalike audit has to describe the galleries that now exist."""
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now(), (SELECT count(*) FROM performer_reference_galleries "
            "                          WHERE status <> 'no_vector'), 0, 0, 0.6, 0.45) "
            "ON CONFLICT (audit_key) DO UPDATE SET computed_at = now(), "
            "gallery_count = EXCLUDED.gallery_count",
        )

    def _film(self, video_id: str, job_id: str, *, decoder: str = "ffmpeg-v2",
              credited: list[str] | None = None, existing_cast: list[str] | None = None,
              run_id: str = "run-1") -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
            "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
            "VALUES (%s, 'telegram', 'Clean Studio Scene', %s, 900, %s::jsonb, '[]'::jsonb, "
            "'[]'::jsonb, 'stashdb', 'sc-1', %s::jsonb) ON CONFLICT (id) DO NOTHING",
            (video_id, CHANNEL, json.dumps(list(existing_cast or [])),
             json.dumps({"performers": list(credited or [ALICE_NAME])})),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
            "VALUES (%s, 'PHASH', %s) "
            "ON CONFLICT (video_id, algorithm) DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
            (video_id, FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES (%s, %s, 'stash-v2', %s, 900000000, 'phash-generation', 'done', %s, "
            "'phash', 'phash-generation', %s) ON CONFLICT (id) DO NOTHING",
            (job_id, video_id, decoder, FP, run_id),
        )
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, threshold, "
            "required_margin, level, reason, performer_id, score, support, frames_in, "
            "frames_without_face, frames_multiple_faces, frames_small_face, frames_invalid, "
            "faces_usable, run_token) VALUES (%s, %s, %s, %s, 0.6, 0.2, 'auto', 'unambiguous', %s, 0.91, 2, "
            "30, 2, 1, 0, 0, 27, %s) ON CONFLICT (job_id) DO NOTHING",
            (job_id, job_id, video_id, MODEL, ALICE, _run_token_for(job_id)),
        )

    def _opt_in(self, video_id: str, *, allow_empty: bool = True) -> None:
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, "
            "verified_by, verified_at, allow_without_existing_cast) "
            "VALUES (%s, 'channel', %s, true, true, 'admin', CURRENT_TIMESTAMP, %s), "
            "       (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP, %s) "
            "ON CONFLICT (source_key) DO NOTHING",
            (normalize_source_key("channel", CHANNEL), CHANNEL, allow_empty,
             normalize_source_key("video", video_id), video_id, allow_empty),
        )

    def _moments(self, job_id: str, video_id: str, stamps: list[float]) -> None:
        """Two separated instants, the way the durable ledger records them."""
        with self.conn:
            store_moments(
                self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id,
                moments=[{"timestamp_seconds": stamp, "box_min_side": 96,
                          "detector_score": 0.8,
                          "image_bytes": ("crop-%s" % stamp).encode()}
                         for stamp in stamps],
                model_version=MODEL, recorded_zero=False,
            )

    def _ready(self, video_id: str, job_id: str, *, allow_empty: bool = True,
               existing_cast: list[str] | None = None, credited: list[str] | None = None,
               performer: str = ALICE, decoder: str = "ffmpeg-v2") -> None:
        self._catalogue(performer, ALICE_NAME if performer == ALICE else CAROL_NAME)
        self._film(video_id, job_id, existing_cast=existing_cast, credited=credited,
                   decoder=decoder)
        self._opt_in(video_id, allow_empty=allow_empty)
        self._moments(job_id, video_id, [5.0, 20.0])
        self._stamp_audit()
        self.conn.commit()

    def _cast(self, video_id: str) -> list[str]:
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (video_id,)).fetchone()
        return cast_names(row[0])

    def _audit(self, decision_id: int) -> dict:
        row = self.conn.execute(
            "SELECT batch_id, source_kind, mode, outcome, reason, cast_before, cast_after, "
            "added_names, cast_action, confirming_source, source_revision, phash_fingerprint, "
            "model_version, decided_by, reverted_at, reverted_by, revert_note "
            "FROM face_cast_decisions_audit WHERE decision_id = %s",
            (int(decision_id),),
        ).fetchone()
        keys = ("batch_id", "source_kind", "mode", "outcome", "reason", "cast_before",
                "cast_after", "added_names", "cast_action", "confirming_source",
                "source_revision", "phash_fingerprint", "model_version", "decided_by",
                "reverted_at", "reverted_by", "revert_note")
        return dict(zip(keys, row))

    def _load(self, audit: dict) -> dict:
        for key in ("cast_before", "cast_after", "added_names"):
            audit[key] = json.loads(audit[key]) if isinstance(audit[key], str) else list(audit[key] or [])
        return audit

    def _preview(self, video_id: str, job_id: str) -> dict:
        with patch.dict(os.environ, self.env, clear=True):
            return dry_run_cast_qualification(self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id)

    def _apply(self, video_id: str, job_id: str, *, performer: str = ALICE) -> dict:
        with patch.dict(os.environ, self.env, clear=True):
            out = evaluate_and_apply_face_cast(
                self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id,
                summary={"level": "auto", "performer_id": performer, "score": 0.91,
                         "margin": 0.25, "support": 2},
                shadow_payload={"model_version": MODEL,
                                "observations": [{"timestamp_s": 5.0},
                                                 {"timestamp_s": 20.0}]})
            self.conn.commit()
            return out

    # ----------------------------------------------------------------- tests
    def test_writing_into_an_empty_cast_needs_its_own_consent(self):
        """No empty-cast consent -> neither the preview nor the writer may add anyone."""
        granted, withheld = "telegram:-100:20:301", "telegram:-100:20:302"
        self._ready(granted, "job-301")
        self._ready(withheld, "job-302", allow_empty=False)

        ok = self._preview(granted, "job-301")
        self.assertEqual((ok["verdict"], ok["would_add"], ok["cast_action"]),
                         ("would_apply", True, "cast_first"))
        applied = self._apply(granted, "job-301")
        self.assertEqual((applied["outcome"], applied["cast_action"], self._cast(granted)),
                         ("applied", "cast_first", [ALICE_NAME]))

        preview = self._preview(withheld, "job-302")
        refused = self._apply(withheld, "job-302")
        self.assertEqual((preview["verdict"], preview["reason"]),
                         ("blocked", "source_requires_existing_cast"))
        # The refusal is the same answer on both surfaces, and it stays a refusal.
        self.assertEqual((refused["outcome"], refused["reason"]),
                         ("blocked", "source_requires_existing_cast"))
        self.assertEqual(self._cast(withheld), [], "a refused supplement writes no name")
        self.assertFalse(preview["would_add"])
        self.assertIsNone(preview["cast_action"])
        self.assertEqual(preview["would_add_names"], [])

    def test_preview_shows_the_supplement_the_writer_will_record(self):
        """A preview has to name the change, not only announce that one would happen."""
        empty, widened = "telegram:-100:20:311", "telegram:-100:20:312"
        self._ready(empty, "job-311")
        self._ready(widened, "job-312", existing_cast=["Existing CoStar"])

        first = self._preview(empty, "job-311")
        self.assertEqual((first["cast_action"], first["cast_before"], first["would_add_names"]),
                         ("cast_first", [], [ALICE_NAME]))
        second = self._preview(widened, "job-312")
        self.assertEqual((second["cast_action"], second["cast_before"], second["would_add_names"]),
                         ("cast_widened", ["Existing CoStar"], [ALICE_NAME]))

        # The label the operator saw is the label the audit carries afterwards.
        for video_id, job_id, shown in ((empty, "job-311", first), (widened, "job-312", second)):
            outcome = self._apply(video_id, job_id)
            self.assertTrue(outcome["changed"])
            stored = self._load(self._audit(outcome["decision_id"]))
            self.assertEqual(stored["cast_action"], shown["cast_action"])
            self.assertEqual(stored["cast_before"], shown["cast_before"])
            self.assertEqual(stored["added_names"], shown["would_add_names"])

    def test_the_origin_of_a_supplement_outlives_the_undo(self):
        """Provenance: which confirmation, revision, fingerprint, model and actor."""
        video_id = "telegram:-100:20:321"
        self._ready(video_id, "job-321")
        applied = self._apply(video_id, "job-321")
        audit = self._load(self._audit(applied["decision_id"]))

        self.assertEqual(audit["mode"], "auto")
        self.assertEqual(audit["outcome"], "applied")
        self.assertEqual(audit["reason"], "auto_applied")
        self.assertEqual(audit["source_kind"], "phash-generation")
        self.assertTrue(audit["batch_id"], "the run that made this decision is recorded")
        self.assertEqual(audit["cast_before"], [])
        self.assertEqual(audit["cast_after"], [ALICE_NAME])
        self.assertEqual(audit["added_names"], [ALICE_NAME])
        self.assertEqual(audit["cast_action"], "cast_first")
        # The confirmation that carried the decision, and the material it was judged on.
        self.assertEqual(audit["confirming_source"], "scene_match:stashdb:sc-1")
        self.assertEqual(audit["phash_fingerprint"], FP)
        self.assertEqual(audit["model_version"], MODEL)
        self.assertTrue(str(audit["source_revision"]))
        self.assertEqual(audit["decided_by"], AUTO_CAST_ACTOR,
                         "an automation decision is never recorded as a human one")

        reverted = revert_face_cast_decision(self.conn, applied["decision_id"],
                                             actor="ops@local", reason="operator undo")
        self.conn.commit()
        self.assertEqual(reverted["status"], "reverted")
        self.assertEqual(self._cast(video_id), [], "the film returns to no cast")

        after = self._load(self._audit(applied["decision_id"]))
        self.assertEqual((after["outcome"], after["reverted_by"]), ("reverted", "ops@local"))
        self.assertIsNotNone(after["reverted_at"])
        self.assertTrue(str(after["revert_note"]))
        # Undoing the change must not erase where the name came from.
        for key in ("batch_id", "source_kind", "cast_before", "cast_after", "added_names",
                    "cast_action", "confirming_source", "phash_fingerprint",
                    "model_version", "source_revision", "decided_by"):
            self.assertEqual(after[key], audit[key], f"{key} must outlive the revert")

    def test_a_preview_is_never_carried_into_the_write(self):
        """The consent that was open when the preview ran can close before the write."""
        video_id = "telegram:-100:20:331"
        self._ready(video_id, "job-331")
        self.assertEqual(self._preview(video_id, "job-331")["verdict"], "would_apply")

        other = db.connect(self.db_url)
        try:
            with other:
                other.execute(
                    "UPDATE face_cast_eligible_sources SET allow_without_existing_cast = false "
                    "WHERE source_key = %s", (normalize_source_key("video", video_id),))
        finally:
            other.close()

        refused = self._apply(video_id, "job-331")
        self.assertEqual((refused["outcome"], refused["reason"]),
                         ("blocked", "source_requires_existing_cast"))
        self.assertEqual(self._cast(video_id), [])
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM face_cast_decisions_audit "
                              "WHERE outcome = 'applied'").fetchone()[0], 0)

    def test_a_name_typed_in_after_the_preview_survives_the_write(self):
        """Current state wins: the supplement joins the cast, it does not replace it."""
        video_id = "telegram:-100:20:341"
        self._ready(video_id, "job-341")
        self.assertEqual(self._preview(video_id, "job-341")["cast_action"], "cast_first")

        other = db.connect(self.db_url)
        try:
            with other:
                other.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                              (json.dumps(["Hand Written"]), video_id))
        finally:
            other.close()

        applied = self._apply(video_id, "job-341")
        self.assertEqual(applied["cast_action"], "cast_widened")
        self.assertEqual(self._cast(video_id), ["Hand Written", ALICE_NAME])
        stored = self._load(self._audit(applied["decision_id"]))
        self.assertEqual(stored["cast_before"], ["Hand Written"],
                         "the audit states what the film held before the automation spoke")
        self.assertEqual(stored["added_names"], [ALICE_NAME])

    def test_two_writers_of_one_film_agree_on_one_name(self):
        """Concurrent jobs: one write lands, the other sees it, no doubled name."""
        video_id = "telegram:-100:20:351"
        self._ready(video_id, "job-351")
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES ('job-351b', %s, 'stash-v2', 'ffmpeg-v9', 900000000, 'phash-generation', "
            "'done', %s, 'phash', 'phash-generation', 'run-1')", (video_id, FP),
        )
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, threshold, "
            "required_margin, level, reason, performer_id, score, support, frames_in, "
            "frames_without_face, frames_multiple_faces, frames_small_face, frames_invalid, "
            "faces_usable, run_token) VALUES ('job-351b', 'job-351b', %s, %s, 0.6, 0.2, 'auto', "
            "'unambiguous', %s, "
            "0.91, 2, 30, 2, 1, 0, 0, 27, %s)", (video_id, MODEL, ALICE, _run_token_for("job-351b")),
        )
        self.conn.commit()
        self._moments("job-351b", video_id, [7.0, 22.0])

        outcomes: list[dict] = []
        errors: list[BaseException] = []

        def race(job_id: str) -> None:
            try:
                conn = db.connect(self.db_url)
                try:
                    with patch.dict(os.environ, self.env, clear=True):
                        with conn:
                            outcomes.append(evaluate_and_apply_face_cast(
                                conn,
                                job_id=job_id,
                                run_token=_run_token_for(job_id),
                                video_id=video_id,
                                summary={"level": "auto", "performer_id": ALICE,
                                         "score": 0.91, "margin": 0.25, "support": 2},
                                shadow_payload={"model_version": MODEL,
                                                "observations": [{"timestamp_s": 5.0},
                                                                 {"timestamp_s": 20.0}]}))
                finally:
                    conn.close()
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=race, args=(job,))
                   for job in ("job-351", "job-351b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(out["outcome"] for out in outcomes),
                         ["already_in_cast", "applied"])
        self.assertEqual(self._cast(video_id), [ALICE_NAME])

    def test_the_cohort_preview_distinguishes_the_empty_cast_case(self):
        """The report operators actually read must say which supplement each row is."""
        empty, widened, refused = ("telegram:-100:20:371", "telegram:-100:20:372",
                                   "telegram:-100:20:373")
        self._ready(empty, "job-371")
        self._ready(widened, "job-372", existing_cast=["Existing CoStar"])
        # Consent for an empty cast withheld: a refusal must not describe a write.
        self._ready(refused, "job-373", allow_empty=False)

        with patch.dict(os.environ, self.env, clear=True):
            report = dry_run_recent_qualifications(self.conn, limit=10)
        self.assertEqual(report["evaluated"], 3)
        shown = {item["video_id"]: item for item in report["items"]}
        self.assertEqual(shown[empty]["verdict"], "would_apply")
        self.assertEqual(shown[empty]["cast_action"], "cast_first")
        self.assertEqual(shown[widened]["cast_action"], "cast_widened")
        for item in shown.values():
            if item["verdict"] != "would_apply":
                self.assertIsNone(item["cast_action"],
                                  "a refused row describes no write")

        # Identity-free projection: the cohort payload carries ids and codes only.
        body = json.dumps(report, sort_keys=True)
        for name in (ALICE_NAME, CAROL_NAME, "Existing CoStar"):
            self.assertNotIn(name, body)

    def test_a_rolled_back_supplement_leaves_no_cast_and_no_record(self):
        """Either the whole thing happened, or there is nothing to audit."""
        video_id = "telegram:-100:20:361"
        self._ready(video_id, "job-361")
        with patch.dict(os.environ, self.env, clear=True):
            out = evaluate_and_apply_face_cast(
                self.conn,
                job_id="job-361",
                run_token=_run_token_for("job-361"),
                video_id=video_id,
                summary={"level": "auto", "performer_id": ALICE, "score": 0.91,
                         "margin": 0.25, "support": 2},
                shadow_payload={"model_version": MODEL,
                                "observations": [{"timestamp_s": 5.0},
                                                 {"timestamp_s": 20.0}]})
            self.conn.rollback()
        self.assertTrue(out["changed"], "the call reported success before the rollback")
        self.assertEqual(self._cast(video_id), [])
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM face_cast_decisions_audit").fetchone()[0],
            0, "a write that never committed must not leave a provenance record")
