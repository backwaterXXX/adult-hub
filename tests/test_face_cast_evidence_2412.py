"""Independent-metadata evidence v2 (ml-evidence-2412): confirmation gate and impact.

Covers the two gaps proven in raport-face-auto-gate-2412 §8.3 - the resolution
keys no writer produced and the literal ``scene_match_source`` comparison - plus
the extension's own rules: trusted provider, tie to the given scene, canonical
ids, independence from ML/gallery/proposal derivatives, abstention on missing
provenance or contradiction, and the default-off switch with dry-run/auto parity.
Everything runs offline on synthetic rows in the disposable test database.
"""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

from common.cast_merge import SCENE_CAST_EVIDENCE_KEY
from common.face_run_attribution import new_run_token
from common.video_face_evidence import store_moments
from common.face_cast_auto import (
    INDEPENDENT_METADATA_EVIDENCE_FLAG,
    dry_run_cast_qualification,
    evaluate_and_apply_face_cast,
    independent_evidence_impact,
    independent_metadata_evidence_enabled,
    normalize_source_key,
)
from pg_helper import PgTestCase
from test_face_cast_auto import _process_env

_MODEL = "buffalo_l"
_FP = "0123456789abcdef"
_ALICE = "stashdb:alice"
_VIDEO = "telegram:-100:20:1"


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class FaceCastEvidence2412Test(PgTestCase):
    def setUp(self):
        super().setUp()
        env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto",
            "FACE_CAST_AUTO_APPLY_ENABLED": "true",
            INDEPENDENT_METADATA_EVIDENCE_FLAG: "true",
        }
        self._env_on = dict(env)
        self._env_off = {**env, INDEPENDENT_METADATA_EVIDENCE_FLAG: "false"}

    def _seed(self, *, scene_src: str | None = "stashdb:oshash",
              scene_ext: str | None = "sc-1", resolution: dict | None = None,
              video_id: str = _VIDEO, job_id: str = "job-1",
              performer_id: str = _ALICE, performer_name: str = "Alice Able",
              existing_cast: list[str] | None = None,
              channel_name: str = "channel-alpha",
              evidence: list[float] | None = [5.0, 20.0]) -> None:
        resolution = {} if resolution is None else resolution
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
            "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
            "VALUES (%s, 'telegram', 'Clean Studio Scene', %s, 900, %s::jsonb, '[]'::jsonb, "
            "'[]'::jsonb, %s, %s, %s::jsonb) ON CONFLICT (id) DO NOTHING",
            (video_id, channel_name, json.dumps(list(existing_cast or [])),
             scene_src, scene_ext, json.dumps(resolution)),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
            "VALUES (%s, 'PHASH', %s) ON CONFLICT (video_id, algorithm) "
            "DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
            (video_id, _FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'phash-generation', 'done', %s, "
            "'phash', 'phash-generation', 'run-1') ON CONFLICT (id) DO NOTHING",
            (job_id, video_id, _FP),
        )
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES (%s, 'stashdb', %s, %s, true) ON CONFLICT (id) DO NOTHING",
            (performer_id, performer_id.split(":")[-1], performer_name),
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
            (performer_id, _MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45) "
            "ON CONFLICT (audit_key) DO NOTHING",
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_performers "
            "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
            "VALUES (%s, true, true, 'admin', CURRENT_TIMESTAMP) "
            "ON CONFLICT (performer_id) DO NOTHING",
            (performer_id,),
        )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, verified_by, "
            "verified_at, allow_without_existing_cast) "
            "VALUES (%s, 'channel', %s, true, true, 'admin', CURRENT_TIMESTAMP, true), "
            "       (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP, true) "
            "ON CONFLICT (source_key) DO NOTHING",
            (normalize_source_key("channel", channel_name), channel_name,
             normalize_source_key("video", video_id), video_id),
        )
        if evidence:
            # rapport-review59-2612 B3: an auto write is graded on the moments the run
            # left in the database, so a gate test that is not about that rule has to
            # leave a readable ledger behind - the way a real run does.
            with self.conn:
                store_moments(self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id,
                              moments=[{"timestamp_seconds": stamp, "box_min_side": 96,
                                        "detector_score": 0.8,
                                        "image_bytes": ("crop-%s" % stamp).encode()
                                        if index == len(evidence) else None}
                                       for index, stamp in enumerate(evidence, start=1)],
                              model_version=_MODEL)
        self.conn.commit()

    def _scene_resolution(self, names: list[str], scene_id: str = "sc-1",
                          method: str = "stashdb:oshash") -> dict:
        return {
            "status": "resolved", "method": method, "source": "fingerprint_scene",
            "external_id": scene_id, SCENE_CAST_EVIDENCE_KEY: names,
            "priority": 100, "version": 1,
        }

    def _summary(self, performer_id: str = _ALICE) -> dict:
        return {"level": "auto", "performer_id": performer_id, "score": 0.91,
                "margin": 0.25, "support": 3}

    def _payload(self) -> dict:
        return {"model_version": _MODEL,
                "observations": [{"timestamp_s": 5.0}, {"timestamp_s": 20.0}]}

    def _apply(self, env: dict, *, job_id: str = "job-1", video_id: str = _VIDEO) -> dict:
        with patch.dict(os.environ, _process_env(env), clear=True):
            return evaluate_and_apply_face_cast(
                self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id,
                summary=self._summary(), shadow_payload=self._payload())

    def _preview(self, env: dict, *, job_id: str = "job-1", video_id: str = _VIDEO) -> dict:
        with patch.dict(os.environ, _process_env(env), clear=True):
            return dry_run_cast_qualification(
                self.conn, job_id=job_id, run_token=_run_token_for(job_id), video_id=video_id,
                summary=self._summary(), shadow_payload=self._payload())

    # ---------------------------------------------------------------- positive

    def test_v2_confirms_provider_prefixed_scene_match_tied_to_the_same_scene(self):
        """The proven gap: real labels (stashdb:oshash) + real keys confirm at last."""
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        preview = self._preview(self._env_on)
        self.assertEqual(preview["verdict"], "would_apply")
        self.assertEqual(preview["confirming_source"], "scene_match:stashdb:sc-1")

        result = self._apply(self._env_on)
        self.assertEqual(result["outcome"], "applied")
        self.assertEqual(result.get("confirming_source"), "scene_match:stashdb:sc-1")
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (_VIDEO,)).fetchone()
        cast = json.loads(row[0]) if isinstance(row[0], str) else list(row[0] or [])
        self.assertEqual(cast, ["Alice Able"])

    def test_v2_accepts_canonical_id_variants_and_text_provider_methods(self):
        """Provider-prefixed scene ids are the same scene; text links are independent."""
        self._seed(scene_src="theporndb", scene_ext="theporndb:42-9",
                   resolution={"status": "resolved", "method": "theporndb:title_exact",
                               "source": "catalog_scene", "external_id": "42-9",
                               SCENE_CAST_EVIDENCE_KEY: ["Alice Able"], "priority": 70})
        result = self._apply(self._env_on)
        self.assertEqual(result["outcome"], "applied")
        self.assertEqual(result.get("confirming_source"), "scene_match:theporndb:42-9")

    def test_v2_accepts_same_provider_prefixed_scene_id(self):
        self._seed(scene_src="stashdb:oshash", scene_ext="stashdb:sc-1",
                   resolution=self._scene_resolution(["Alice Able"], scene_id="sc-1"))
        preview = self._preview(self._env_on)
        self.assertEqual(preview["verdict"], "would_apply")
        self.assertEqual(preview["confirming_source"], "scene_match:stashdb:sc-1")

    def test_v2_reads_caption_alias_schema_names(self):
        """performer_names (the caption-alias writer) are read as a cast claim."""
        self._seed(resolution={"status": "resolved", "method": "stashdb_caption_alias_v1",
                               "source": "stashdb_official_alias", "priority": 60,
                               "performer_names": ["Alice Able"], "performer_ids": ["aa"]})
        # Names are here, but they are NOT tied to the current scene link: the
        # scene route must abstain instead of crediting an untethered claim.
        blocked = self._preview(self._env_on)
        self.assertEqual(blocked["verdict"], "blocked")
        self.assertEqual(blocked["reason"], "no_independent_confirmation")
        self._seed(video_id="telegram:-100:20:2", job_id="job-2",
                   resolution={"status": "resolved", "method": "stashdb_caption_alias_v1",
                               "source": "stashdb_official_alias", "priority": 60,
                               "performer_names": ["Alice Able"], "external_id": "sc-1"})
        tied = self._preview(self._env_on, video_id="telegram:-100:20:2", job_id="job-2")
        self.assertEqual(tied["verdict"], "would_apply")

    def test_flag_off_keeps_the_legacy_gate_byte_for_byte(self):
        """Default off: the identical row that v2 confirms, legacy still abstains."""
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        off = self._apply(self._env_off)
        self.assertEqual(off["outcome"], "blocked")
        self.assertEqual(off.get("reason"), "no_independent_confirmation")
        self.assertEqual(self._cast_after(), [])
        # The historical exact-match route ("stashdb" bare + "performers" key)
        # keeps working with the flag off, untouched by the extension.
        self._seed(video_id="telegram:-100:20:3", job_id="job-3", scene_src="stashdb",
                   scene_ext="sc-1", resolution={"performers": ["Alice Able"]})
        legacy = self._apply(self._env_off, video_id="telegram:-100:20:3", job_id="job-3")
        self.assertEqual(legacy["outcome"], "applied")
        self.assertEqual(legacy.get("confirming_source"), "scene_match:stashdb:sc-1")

    def test_dry_run_and_auto_agree_under_the_flag(self):
        """Dry-run/auto parity: the preview and the writer run the same gate."""
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        preview = self._preview(self._env_on)
        self.assertEqual(preview["verdict"], "would_apply")
        self.assertEqual(preview["confirming_source"], "scene_match:stashdb:sc-1")
        applied = self._apply(self._env_on)
        self.assertEqual(applied["outcome"], "applied")
        self.assertEqual(applied.get("confirming_source"), "scene_match:stashdb:sc-1")

        self._seed(video_id="telegram:-100:20:4", job_id="job-4",
                   resolution=self._scene_resolution(["Nobody Else"]))
        preview = self._preview(self._env_on, video_id="telegram:-100:20:4",
                                job_id="job-4")
        self.assertEqual(preview["verdict"], "blocked")
        self.assertEqual(preview["reason"], "conflicting_metadata_sources")
        applied = self._apply(self._env_on, video_id="telegram:-100:20:4",
                              job_id="job-4")
        self.assertEqual(applied["outcome"], "blocked")
        self.assertEqual(applied["reason"], "conflicting_metadata_sources")
        self.assertEqual(self._cast_after("telegram:-100:20:4"), [])

    # ---------------------------------------------------------------- negative

    def test_missing_provenance_or_provider_always_abstains(self):
        cases = [(None, "sc-1"), ("stashdb:oshash", None), ("", ""),
                 ("telegram:manual", "sc-1"), ("phash-shadow", "sc-1")]
        for index, (scene_src, scene_ext) in enumerate(cases, start=1):
            vid = f"telegram:-100:20:{index + 10}"
            self._seed(video_id=vid, job_id=f"job-{index}", scene_src=scene_src,
                       scene_ext=scene_ext,
                       resolution=self._scene_resolution(
                           ["Alice Able"], scene_id=scene_ext or ""))
            preview = self._preview(self._env_on, video_id=vid, job_id=f"job-{index}")
            self.assertEqual(preview["verdict"], "blocked", (scene_src, scene_ext))
            self.assertEqual(preview["reason"], "no_independent_confirmation",
                             (scene_src, scene_ext))
        self.assertEqual(self._cast_after(), [])

    def test_stale_scene_link_is_a_contradiction_not_a_confirmation(self):
        """Resolution references another scene than the video's current match: abstain."""
        self._seed(resolution=self._scene_resolution(["Alice Able"], scene_id="sc-OLD"))
        preview = self._preview(self._env_on)
        self.assertEqual(preview["reason"], "conflicting_metadata_sources")
        # A human-approved cast proposal cannot overrule the contradiction.
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id, "
            "performer_name, source, status, decided_by, decided_at) "
            "VALUES (%s, %s, %s, 'Alice Able', 'stashdb', 'approved', 'ops@local', "
            "CURRENT_TIMESTAMP)",
            (str(uuid.uuid4()), _VIDEO, _ALICE))
        self.conn.commit()
        self.assertEqual(self._apply(self._env_on)["reason"],
                         "conflicting_metadata_sources")
        self.assertEqual(self._cast_after(), [])

    def test_ml_derived_links_never_confirm_even_with_names_and_scene_tie(self):
        """Independence: fingerprint/ML-family provenance is excluded, not conflicted."""
        self._seed(scene_src="stashdb:phash",
                   resolution=self._scene_resolution(
                       ["Alice Able"], method="stashdb:phash"))
        preview = self._preview(self._env_on)
        self.assertEqual(preview["reason"], "no_independent_confirmation")
        self._seed(video_id="telegram:-100:20:2", job_id="job-2", scene_src="stashdb:oshash",
                   resolution={"status": "resolved", "method": "automation:face_cast_v1",
                               "source": "fingerprint_scene", "external_id": "sc-1",
                               SCENE_CAST_EVIDENCE_KEY: ["Alice Able"], "priority": 100})
        self.assertEqual(
            self._preview(self._env_on, video_id="telegram:-100:20:2",
                          job_id="job-2")["reason"], "no_independent_confirmation")

    def test_ambiguity_between_recorded_cast_lists_abstains(self):
        """Two recorded sets disagreeing with each other is never treated as a vote."""
        self._seed(resolution={
            "status": "resolved", "method": "stashdb:oshash", "external_id": "sc-1",
            "source": "fingerprint_scene", SCENE_CAST_EVIDENCE_KEY: ["Alice Able"],
            "raw_names": ["Other Person"], "priority": 100})
        preview = self._preview(self._env_on)
        self.assertEqual(preview["reason"], "conflicting_metadata_sources")
        self._seed(video_id="telegram:-100:20:7", job_id="job-7", resolution={
            "status": "conflict", "external_id": "sc-1",
            SCENE_CAST_EVIDENCE_KEY: ["Alice Able"], "priority": 100})
        self.assertEqual(self._preview(self._env_on, video_id="telegram:-100:20:7",
                                       job_id="job-7")["reason"],
                         "conflicting_metadata_sources")

    def test_resolution_status_conflict_still_vetoes_proposals_under_v2(self):
        self._seed(scene_src=None, scene_ext=None,
                   resolution={"status": "conflict", SCENE_CAST_EVIDENCE_KEY: ["Alice Able"]})
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id, "
            "performer_name, source, status, decided_by, decided_at) "
            "VALUES (%s, %s, %s, 'Alice Able', 'stashdb', 'approved', 'ops@local', "
            "CURRENT_TIMESTAMP)",
            (str(uuid.uuid4()), _VIDEO, _ALICE))
        self.conn.commit()
        self.assertEqual(self._apply(self._env_on)["reason"],
                         "conflicting_metadata_sources")

    def test_pending_or_self_derived_proposals_still_do_not_confirm(self):
        """The existing confirmation discipline holds with the extension on."""
        self._seed(scene_src=None, scene_ext=None, resolution={})
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id, "
            "performer_name, source, status, decided_by, decided_at, decision_job_id) "
            "VALUES (%s, %s, %s, 'Alice Able', 'stashdb', 'approved', 'ops@local', "
            "CURRENT_TIMESTAMP, 'dj-9')",
            (str(uuid.uuid4()), _VIDEO, _ALICE))
        self.conn.commit()
        self.assertEqual(self._apply(self._env_on)["reason"], "no_independent_confirmation")
        self.assertEqual(self._cast_after(), [])

    def test_other_gates_are_untouched_by_the_confirmation_fix(self):
        """Confirmation must not smuggle a write past opt-in, gallery or promo gates."""
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        self.conn.execute("DELETE FROM face_cast_eligible_performers WHERE performer_id = %s",
                          (_ALICE,))
        self.conn.commit()
        self.assertEqual(self._apply(self._env_on)["reason"], "performer_not_opted_in")
        self._seed(video_id="telegram:-100:20:5", job_id="job-5")
        self.conn.execute(
            "UPDATE videos SET title = 'Best Of Vol. 2' WHERE id = %s",
            ("telegram:-100:20:5",))
        self.conn.commit()
        self.assertEqual(self._apply(self._env_on, video_id="telegram:-100:20:5",
                                     job_id="job-5")["reason"],
                         "promo_or_compilation_excluded")

    def test_manual_override_protection_wins_over_v2_confirmation(self):
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        self.conn.execute(
            "INSERT INTO video_metadata_overrides (video_id, fields, revision) "
            "VALUES (%s, '{\"performers\": [\"Hand Picked\"]}'::jsonb, 1)",
            (_VIDEO,))
        self.conn.commit()
        self.assertEqual(self._apply(self._env_on)["reason"], "manual_override_present")
        # The write never happened: the stored cast keeps the manual decision.
        self.assertEqual(self._cast_after(), [])

    # ------------------------------------------------------------------ writer

    def test_scene_apply_records_cast_with_the_scene_link(self):
        """The writer half of the schema fix: names tied to the scene id."""
        from sync.scene_scraper_apply import _scene_update_assignments
        assignments, params = _scene_update_assignments(
            {"performers": ["Alice Able", "Bruna B"]}, 1700000000,
            ("stashdb:oshash", "sc-9", "https://stashdb.org", 1.0),
            "stashdb:oshash", 100)
        self.assertIn("performer_resolution=%s::jsonb", assignments)
        resolution = json.loads(params[-1])
        self.assertEqual(resolution[SCENE_CAST_EVIDENCE_KEY], ["Alice Able", "Bruna B"])
        self.assertEqual(resolution["external_id"], "sc-9")
        self.assertEqual(resolution["method"], "stashdb:oshash")
        self.assertNotIn("performers", resolution)  # legacy reads stay untouched

    # ----------------------------------------------------------------- impact

    def test_impact_assessment_is_aggregated_and_writes_nothing(self):
        self._seed(resolution=self._scene_resolution(["Alice Able"]))  # v2-only confirm
        self._seed(video_id="telegram:-100:20:2", job_id="job-2", scene_src=None,
                   scene_ext=None, resolution={})  # abstain on both gates
        for vid, job in ((_VIDEO, "job-1"), ("telegram:-100:20:2", "job-2")):
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, "
                "model_version, "
                "threshold, required_margin, level, reason, performer_id, score, "
                "score_margin, support, frames_in, frames_without_face, "
                "frames_multiple_faces, frames_small_face, frames_invalid, faces_usable) "
                "VALUES (%s, %s, %s, %s, 0.6, 0.2, 'auto', 'ok', %s, 0.7, 0.3, 3, 10, 2, 1, 1, 0, 8)",
                (job, job, vid, _MODEL, _ALICE))
        self.conn.commit()

        before = self._table_counts()
        with patch.dict(os.environ, _process_env({**self._env_off,
                                                  INDEPENDENT_METADATA_EVIDENCE_FLAG: "false"}),
                        clear=True):
            report = independent_evidence_impact(self.conn)
        self.conn.commit()

        self.assertEqual(report["evaluated"], 2)
        self.assertEqual(report["legacy"].get("confirmed", 0), 0)
        self.assertEqual(report["legacy"].get("no_independent_confirmation"), 2)
        self.assertEqual(report["v2"].get("confirmed"), 1)
        self.assertEqual(report["v2"].get("no_independent_confirmation"), 1)
        self.assertEqual(report["delta"]["newly_confirmed"], 1)
        self.assertEqual(report["delta"]["confirmed_both"], 0)
        self.assertEqual(report["delta"]["tightened_to_abstain"], 0)
        self.assertEqual(report["v2_confirmation_routes"], {"scene_match:stashdb": 1})
        self.assertFalse(report["writes"])
        # Aggregate only: no film ids or names may appear in the report.
        blob = json.dumps(report)
        self.assertNotIn(_VIDEO, blob)
        self.assertNotIn("Alice", blob)
        self.assertEqual(self._table_counts(), before)

        # The flag never steers the impact probe: it compares both gates inline,
        # and it must also run inside a read-only transaction.
        self.conn.execute("SET default_transaction_read_only = on")
        try:
            report_on = independent_evidence_impact(self.conn, hours=48, limit=10)
        finally:
            self.conn.execute("SET default_transaction_read_only = off")
        self.assertEqual(report_on["v2"].get("confirmed"), 1)
        with self.assertRaises(ValueError):
            independent_evidence_impact(self.conn, hours=0)
        with self.assertRaises(ValueError):
            independent_evidence_impact(self.conn, limit="abc")

    def test_impact_reports_tightening_buckets_without_writes(self):
        """A row legacy confirms but v2 refuses (stale link) is surfaced, not hidden."""
        self._seed(scene_src="stashdb", scene_ext="sc-1",
                   resolution={"performers": ["Alice Able"], "external_id": "sc-OLD",
                               "method": "stashdb:catalog", "source": "catalog_scene"})
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, threshold, "
            "required_margin, level, reason, performer_id, score, score_margin, support, "
            "frames_in, frames_without_face, frames_multiple_faces, frames_small_face, "
            "frames_invalid, faces_usable) "
            "VALUES ('job-1', 'job-1', %s, %s, 0.6, 0.2, 'auto', 'ok', %s, 0.7, 0.3, 3, 10, 2, 1, 1, 0, 8)",
            (_VIDEO, _MODEL, _ALICE))
        self.conn.commit()
        report = independent_evidence_impact(self.conn)
        self.assertEqual(report["legacy"].get("confirmed"), 1)
        self.assertEqual(report["v2"].get("conflicting_metadata_sources"), 1)
        self.assertEqual(report["delta"]["tightened_to_abstain"], 1)

    def test_v2_rejects_cross_provider_canonical_scene_id_matches(self):
        """Provider-local ids collide once prefixes are stripped: that is a conflict."""
        cases = [
            ("stashdb:oshash", "42", "theporndb:linked_id", "theporndb:42"),
            ("stashdb:oshash", "42", "theporndb:linked_id", "42"),
            ("stashdb:oshash", "theporndb:42", "stashdb:oshash", "theporndb:42"),
            ("stashdb:oshash", "42", "theporndb:linked_id", "stashdb:42"),
        ]
        for index, (src, ext, method, res_ext) in enumerate(cases, start=1):
            vid = f"telegram:-100:20:{40 + index}"
            job = f"job-provider-{index}"
            self._seed(
                video_id=vid, job_id=job, scene_src=src, scene_ext=ext,
                resolution={
                    "status": "resolved", "method": method, "source": "catalog_scene",
                    "external_id": res_ext, SCENE_CAST_EVIDENCE_KEY: ["Alice Able"],
                    "priority": 100,
                },
            )
            preview = self._preview(self._env_on, video_id=vid, job_id=job)
            self.assertEqual(preview["verdict"], "blocked", (src, ext, method, res_ext))
            self.assertEqual(preview["reason"], "conflicting_metadata_sources",
                             (src, ext, method, res_ext))
        self.assertEqual(self._cast_after("telegram:-100:20:41"), [])

    def test_v2_rejects_performer_duration_derived_scene_match(self):
        """The performer-duration scene lookup used the candidate's own resolution."""
        self._seed(
            scene_src="stashdb:performer_duration_v1", scene_ext="sc-1",
            resolution={
                "status": "resolved", "method": "stashdb:performer_duration_v1",
                "source": "catalog_scene", "external_id": "sc-1",
                SCENE_CAST_EVIDENCE_KEY: ["Alice Able"], "priority": 70,
            },
        )
        preview = self._preview(self._env_on)
        self.assertEqual(preview["verdict"], "blocked")
        self.assertEqual(preview["reason"], "no_independent_confirmation")
        self._seed(
            video_id="telegram:-100:20:2", job_id="job-2", scene_src="stashdb:oshash",
            resolution={
                "status": "resolved", "method": "stashdb:performer_duration_v1",
                "source": "catalog_scene", "external_id": "sc-1",
                SCENE_CAST_EVIDENCE_KEY: ["Alice Able"], "priority": 100,
            },
        )
        second = self._preview(self._env_on, video_id="telegram:-100:20:2", job_id="job-2")
        self.assertEqual(second["reason"], "no_independent_confirmation")
        self.assertEqual(self._cast_after(), [])

    def test_v2_tightens_untethered_legacy_confirmation(self):
        """A legacy scene match without a recorded scene link no longer confirms."""
        self._seed(
            scene_src="stashdb", scene_ext="sc-1",
            resolution={"status": "resolved", "method": "stashdb:linked_id",
                        "source": "catalog_scene", "performers": ["Alice Able"]},
        )
        legacy = self._preview(self._env_off)
        self.assertEqual(legacy["verdict"], "would_apply")
        v2 = self._preview(self._env_on)
        self.assertEqual(v2["verdict"], "blocked")
        self.assertEqual(v2["reason"], "no_independent_confirmation")

    def test_flag_unset_defaults_off_and_keeps_the_legacy_gate(self):
        env_default = {key: value for key, value in self._env_on.items()
                       if key != INDEPENDENT_METADATA_EVIDENCE_FLAG}
        with patch.dict(os.environ, _process_env(env_default), clear=True):
            self.assertFalse(independent_metadata_evidence_enabled())
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        result = self._apply(env_default)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result.get("reason"), "no_independent_confirmation")
        self.assertEqual(self._cast_after(), [])

    def test_impact_excludes_ambiguous_alias_rows_from_confirmation_delta(self):
        """The live gate stops at ambiguous_alias; impact must not call it confirmable."""
        self._seed(resolution=self._scene_resolution(["Alice Able"]))
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES ('stashdb:alice-twin', 'stashdb', 'alice-twin', 'Alice Able', true)")
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, threshold, "
            "required_margin, level, reason, performer_id, score, score_margin, support, "
            "frames_in, frames_without_face, frames_multiple_faces, frames_small_face, "
            "frames_invalid, faces_usable) "
            "VALUES ('job-1', 'job-1', %s, %s, 0.6, 0.2, 'auto', 'ok', %s, 0.7, 0.3, 3, 10, 2, 1, 1, 0, 8)",
            (_VIDEO, _MODEL, _ALICE))
        self.conn.commit()
        preview = self._preview(self._env_on)
        self.assertEqual(preview["verdict"], "blocked")
        self.assertEqual(preview["reason"], "ambiguous_performer_alias")
        report = independent_evidence_impact(self.conn)
        self.assertEqual(report["evaluated"], 1)
        self.assertEqual(report["ambiguous_performer_alias"], 1)
        self.assertEqual(report["legacy"].get("confirmed", 0), 0)
        self.assertEqual(report["v2"].get("confirmed", 0), 0)
        self.assertEqual(report["delta"]["newly_confirmed"], 0)
        self.assertEqual(report["v2_confirmation_routes"], {})

    def _cast_after(self, video_id: str = _VIDEO) -> list[str]:
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (video_id,)).fetchone()
        value = row[0] if row else []
        return json.loads(value) if isinstance(value, str) else list(value or [])

    def _table_counts(self) -> dict[str, int]:
        counts = {}
        for table in ("videos", "video_face_decisions", "face_cast_decisions_audit",
                      "face_cast_rejection_counters", "video_cast_proposals",
                      "video_metadata_overrides", "performer_catalog"):
            counts[table] = int(self.conn.execute(
                f"SELECT count(*) FROM {table}").fetchone()[0])
        return counts
