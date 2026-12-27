"""False alias blocks in the face-cast gate (alias-fix-2512): reproduction suite.

Four root causes make the alias gate block identities that are not ambiguous:

1. a conflict hit is never attributed to a linkage, so the structural
   StashDB/FansDB twin of the *same* person blocks the row that already has
   id-level proof of being the same identity;
2. the twin's self-name alias is counted as a second, independent alias reason;
3. the alias space mixes token-preserving and glued keys, so a collision on
   glued text alone (``Carla Cruz`` vs ``CarlaCruz``) reads as a shared alias;
4. an alias hit that has nothing to do with the identification still blocks the
   whole decision, even when the canonical row and its exact keys are unique.

Everything here runs on synthetic rows in the disposable test database. The
guard cases (true homonyms, unproven twins, contradictions, missing opt-in,
manual overrides, the two default-off flags) must keep blocking, before and after.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

from common.cast_merge import flatten_name
from common.face_cast_auto import (
    dry_run_cast_qualification,
    evaluate_and_apply_face_cast,
    independent_evidence_impact,
    normalize_source_key,
)
from common.performer_identity_conflicts import (
    BOUND_ALIAS_SCOPE_FLAG,
    IDENTITY_LINK_EVIDENCE_FLAG,
    bound_alias_scope_enabled,
    evaluate_identity_conflicts,
    identity_link_evidence_enabled,
)
from common.performer_identity_links import collect_link_assertions, record_assertions
from pg_helper import PgTestCase
from test_face_cast_auto import _process_env
from common.face_run_attribution import new_run_token

_MODEL = "buffalo_l"
_FP = "0123456789abcdef"
_VIDEO = "telegram:-100:20:1"

ALICE = "stashdb:alice"
ALICE_TWIN = "fansdb:900"
CARLA = "stashdb:carla"
CARLA_GLUED = "fansdb:700"
LOULOU = "fansdb:777"


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class AliasConflict2512Test(PgTestCase):
    """The gate chain, the impact probe and the dry-run port on one fixture."""

    def setUp(self):
        super().setUp()
        self.env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto",
            "FACE_CAST_AUTO_APPLY_ENABLED": "true",
            "FACE_CAST_INDEPENDENT_METADATA_EVIDENCE": "true",
            IDENTITY_LINK_EVIDENCE_FLAG: "false",
            BOUND_ALIAS_SCOPE_FLAG: "false",
        }

    # ---------------------------------------------------------------- seed
    def _row(self, row_id: str, source: str, name: str, *aliases: str,
             asserted: bool = False) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active) "
            "VALUES (%s, %s, %s, %s, true) ON CONFLICT (id) DO NOTHING",
            (row_id, source, row_id.split(":")[-1], name),
        )
        from common.performer_catalog import normalize_name

        # ``asserted`` marks an alias a human approved (reviewed) rather than one a
        # synchronizer copied from the provider, which is the whole distinction the
        # scoping release rests on.
        origin = "reviewed" if asserted else source
        for alias in dict.fromkeys([name, *aliases]):
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, "
                "origin, approved) VALUES (%s, %s, %s, %s, true) "
                "ON CONFLICT (performer_id, normalized, origin) DO NOTHING",
                (row_id, alias, normalize_name(alias), origin),
            )

    def _eligible(self, row_id: str, *, opt_in: bool = True,
                  video_id: str = _VIDEO, channel: str = "channel-alpha") -> None:
        if opt_in:
            self.conn.execute(
                "INSERT INTO face_cast_eligible_performers "
                "(performer_id, opt_in_enabled, adult_verified, verified_by, verified_at) "
                "VALUES (%s, true, true, 'admin', CURRENT_TIMESTAMP) "
                "ON CONFLICT (performer_id) DO NOTHING",
                (row_id,),
            )
        self.conn.execute(
            "INSERT INTO face_cast_eligible_sources "
            "(source_key, source_kind, source_value, opt_in_enabled, adult_verified, "
            "verified_by, verified_at, allow_without_existing_cast) "
            "VALUES (%s, 'channel', %s, true, true, 'admin', CURRENT_TIMESTAMP, true), "
            "       (%s, 'video', %s, true, true, 'admin', CURRENT_TIMESTAMP, true) "
            "ON CONFLICT (source_key) DO NOTHING",
            (normalize_source_key("channel", channel), channel,
             normalize_source_key("video", video_id), video_id),
        )

    def _gallery(self, row_id: str) -> None:
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status, "
            "centroid, embedding_dimensions, reference_image_count, unique_image_count, "
            "single_face_count, accepted_reference_count, excluded_reference_count, "
            "consensus_threshold, minimum_support, minimum_coverage, "
            "reference_set_updated_at, built_at) "
            "VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, "
            "now() - interval '2 hours', now() - interval '2 hours') "
            "ON CONFLICT (performer_id) DO NOTHING",
            (row_id, _MODEL, b"\x00" * 16),
        )
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count, "
            "group_count, member_count, centroid_threshold, individual_threshold) "
            "VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45) "
            "ON CONFLICT (audit_key) DO NOTHING",
        )

    def _video(self, *, performer_id: str = ALICE,
               external_ids: list | None = None) -> None:
        # ``performer_ids`` is this hub's internal binding, ``external_ids`` is the
        # provider's own id for the credited person. The fixture writes both in the
        # shape the writers produce; only the provider id can carry identity proof.
        resolution = {"status": "resolved", "method": "stashdb:oshash",
                      "source": "fingerprint_scene", "external_id": "sc-1",
                      "scene_performers": ["Alice Able"], "performer_ids": [performer_id],
                      "external_ids": ([performer_id] if external_ids is None
                                       else list(external_ids))}
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, channel_name, duration, performers, "
            "categories, tags, scene_match_source, scene_match_external_id, performer_resolution) "
            "VALUES (%s, 'telegram', 'Clean Studio Scene', 'channel-alpha', 900, '[]'::jsonb, "
            "'[]'::jsonb, '[]'::jsonb, 'stashdb', 'sc-1', %s::jsonb) "
            "ON CONFLICT (id) DO NOTHING",
            (_VIDEO, json.dumps(resolution)),
        )
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) "
            "VALUES (%s, 'PHASH', %s) ON CONFLICT (video_id, algorithm) DO NOTHING",
            (_VIDEO, _FP),
        )
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile, "
            "duration_us, submitted_by_user_id, state, fingerprint, job_kind, source_kind, run_id) "
            "VALUES ('job-1', %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'phash-generation', 'done', "
            "%s, 'phash', 'phash-generation', 'run-1') ON CONFLICT (id) DO NOTHING",
            (_VIDEO, _FP),
        )
        self.conn.execute(
            "INSERT INTO video_face_decisions (job_id, phash_job_id, video_id, model_version, threshold, "
            "required_margin, level, reason, performer_id, score, score_margin, support, "
            "frames_in, frames_without_face, frames_multiple_faces, frames_small_face, "
            "frames_invalid, faces_usable) "
            "VALUES ('job-1', 'job-1', %s, %s, 0.4, 0.1, 'auto', 'matched', %s, 0.91, 0.25, 3, "
            "30, 0, 0, 0, 0, 30) ON CONFLICT DO NOTHING",
            (_VIDEO, _MODEL, performer_id),
        )
        # Since 0058 the preview replays the gate input from the durable moment
        # ledger, and an absent ledger reads as "does not know", not as a pass.
        # The two separated stamps mirror the shadow payload the writer tests use.
        from common.video_face_evidence import store_moments
        with self.conn:
            store_moments(
                self.conn, job_id="job-1", run_token=_run_token_for("job-1"), video_id=_VIDEO,
                moments=[{"timestamp_seconds": 5.0, "box_min_side": 96,
                          "detector_score": 0.8},
                         {"timestamp_seconds": 20.0, "box_min_side": 96,
                          "detector_score": 0.8, "image_bytes": b"crop-20"}],
                model_version=_MODEL)

    def _fixture(self, *, twin: bool = True, glued: bool = True, loulou: bool = False,
                 opt_in: bool = True, asserted: bool = False) -> None:
        self._row(ALICE, "stashdb", "Alice Able", "Able A")
        self._video(performer_id=ALICE)
        self._gallery(ALICE)
        self._eligible(ALICE, opt_in=opt_in)
        if twin:
            self._row(ALICE_TWIN, "fansdb", "Alice Able")
        if glued:
            self._row(CARLA, "stashdb", "Carla Cruz")
            self._row(CARLA_GLUED, "fansdb", "CarlaCruz")
        if loulou:
            self._row(LOULOU, "fansdb", "Lou Lou", "Lulu", asserted=asserted)
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, "
                "origin, approved) VALUES (%s, 'Lulu', 'lulu', %s, true) "
                "ON CONFLICT (performer_id, normalized, origin) DO NOTHING",
                (ALICE, "reviewed" if asserted else "stashdb"),
            )

    def _bound_alias_of(self, row_id: str, source: str, name: str) -> None:
        """Another row that carries this target's *name* as an alias.

        The colliding key is the identifier the decision writes, so scoping must
        never let it through.
        """
        from common.performer_catalog import normalize_name

        self._row(row_id, source, f"Nobody {row_id.split(':')[-1]}")
        self.conn.execute(
            "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, "
            "origin, approved) VALUES (%s, %s, %s, %s, true) "
            "ON CONFLICT (performer_id, normalized, origin) DO NOTHING",
            (row_id, name, normalize_name(name), source),
        )

    def _confirm_link(self, left: str, right: str, *, status: str = "confirmed",
                      kind: str = "operator_decision",
                      polarity: str = "supports") -> None:
        # The table stores a pair ordered by id (left < right), like pair_key().
        first, second = sorted((left, right))
        self.conn.execute(
            "INSERT INTO performer_identity_links (left_performer_id, right_performer_id, "
            "provider_pair, evidence_kind, polarity, status, origin_table, origin_key, "
            "assertion_sha256, actor, confirmed_at, retracted_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'test', %s, %s, %s, "
            "CASE WHEN %s = 'confirmed' THEN CURRENT_TIMESTAMP ELSE NULL END, "
            "CASE WHEN %s = 'retracted' THEN CURRENT_TIMESTAMP ELSE NULL END)",
            (first, second, "|".join(sorted((first.split(":")[0], second.split(":")[0]))),
             kind, polarity, status, f"{first}|{second}", "0" * 64,
             "admin" if status == "confirmed" else None, status, status),
        )
        self.conn.commit()

    def _gate_env(self, *, flag: bool = False, scope: bool = False) -> dict:
        return {**self.env, IDENTITY_LINK_EVIDENCE_FLAG: "true" if flag else "false",
                BOUND_ALIAS_SCOPE_FLAG: "true" if scope else "false"}

    def _preview(self, *, flag: bool = False, scope: bool = False,
                 performer_id: str = ALICE) -> dict:
        with patch.dict(os.environ,
                        _process_env(self._gate_env(flag=flag, scope=scope)), clear=True):
            return dry_run_cast_qualification(self.conn, job_id="job-1", run_token=_run_token_for("job-1"), video_id=_VIDEO)

    def _apply(self, *, flag: bool = False, scope: bool = False,
               performer_id: str = ALICE) -> dict:
        with patch.dict(os.environ,
                        _process_env(self._gate_env(flag=flag, scope=scope)), clear=True):
            return evaluate_and_apply_face_cast(
                self.conn, job_id="job-1", run_token=_run_token_for("job-1"), video_id=_VIDEO,
                summary={"level": "auto", "performer_id": performer_id, "score": 0.91,
                         "margin": 0.25, "support": 3},
                shadow_payload={"model_version": _MODEL,
                                "observations": [{"timestamp_s": 5.0},
                                                 {"timestamp_s": 20.0}]})

    # ------------------------------------------------------------- the flags
    def test_flag_defaults_to_off(self):
        with patch.dict(os.environ, _process_env(self.env), clear=True):
            self.assertFalse(identity_link_evidence_enabled())
            self.assertFalse(bound_alias_scope_enabled())

    def test_scope_flag_moves_the_writer_and_the_preview_together(self):
        """The gate chain is shared, so the rc4 release applies to both callers."""
        self._fixture(twin=False, glued=False, loulou=True)
        for scope in (False, True):
            with self.subTest(scope=scope):
                preview = self._preview(flag=True, scope=scope)
                applied = self._apply(flag=True, scope=scope)
                self.assertEqual(preview["verdict"] == "blocked",
                                 applied.get("outcome") == "blocked")
                if scope:
                    self.assertNotIn("ambiguous_performer_alias",
                                     (preview["reason"], applied.get("reason")))
                else:
                    self.assertEqual(preview["reason"], "ambiguous_performer_alias")
                    self.assertEqual(applied["reason"], "ambiguous_performer_alias")

    # ------------------------------------------- RC1: unattributed twin hit
    def test_unproven_name_twin_still_blocks(self):
        """A twin with no id-level proof stays blocked: no unconditional easing."""
        self._fixture()
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=False)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertEqual(report["blocking_kinds"], ["name_duplicate"])
        preview = self._preview(flag=True)
        self.assertEqual(preview["reason"], "ambiguous_performer_alias")

    def test_unproven_name_twin_blocks_whole_gate_chain(self):
        self._fixture()
        with patch.dict(os.environ, _process_env(self.env), clear=True):
            self.conn.execute("UPDATE videos SET performers = '[]'::jsonb WHERE id = %s",
                              (_VIDEO,))
            self.conn.commit()
        result = self._apply(flag=True)
        self.assertEqual(result["reason"], "ambiguous_performer_alias")
        self.assertEqual(result["outcome"], "blocked")

    def test_confirmed_link_releases_the_twin_block(self):
        """RC1: the conflict is judged against the linkage, not against any row."""
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertIsNone(report["err"])
        self.assertEqual(report["blocking_kinds"], [])
        self.assertIn("name_duplicate", report["explained_kinds"])
        preview = self._preview(flag=True)
        self.assertNotEqual(preview["reason"], "ambiguous_performer_alias")

    def test_proposed_link_does_not_release_anything(self):
        """Acquisition without an operator confirmation proves nothing."""
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN, status="proposed")
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertIn("name_duplicate", report["blocking_kinds"])

    def test_retracted_link_returns_to_blocking_without_inventing_a_contradiction(self):
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN, status="retracted")
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertEqual(report["blocking_kinds"], ["name_duplicate"])

    def test_confirmed_contradiction_blocks_even_alongside_a_supporting_link(self):
        """Counter-evidence outranks proof: a real homonym pair stays blocked."""
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        self._confirm_link(ALICE, ALICE_TWIN, kind="scene_co_credit",
                           polarity="contradicts")
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertIn("identity_contradiction", report["blocking_kinds"])
        self.assertEqual(report["released_kinds"], [])

    def test_flag_off_keeps_today_behaviour_for_a_confirmed_link(self):
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=False)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        preview = self._preview(flag=False)
        self.assertEqual(preview["reason"], "ambiguous_performer_alias")

    # --------------------------------------- RC2: self-name alias as a second reason
    def test_twin_self_name_alias_is_not_an_independent_alias_reason(self):
        """RC2: the synchronizers add the canonical name as an approved alias, so
        the twin collides on the alias table for the *same* fact as the name."""
        self._fixture()
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=False)
        self.assertEqual(report["blocking_kinds"], ["name_duplicate"])
        self.assertNotIn("alias_exact", report["blocking_kinds"])
        self.assertIn("alias_self_name_mirror", report["explained_kinds"])

    def test_confirmed_link_explains_both_the_name_and_the_alias_mirror(self):
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertIsNone(report["err"])
        self.assertEqual(sorted(report["explained_kinds"]),
                         ["alias_self_name_mirror", "name_duplicate"])
        self.assertEqual(report["blocking_kinds"], [])

    # --------------------------------- RC3: glued-only collisions are not aliases
    def test_glued_only_collision_needs_proof_before_it_can_release(self):
        """RC3: ``Carla Cruz`` and ``CarlaCruz`` share no written alias.

        The collision is still a collision until somebody proves the rows are
        one identity, so the flag alone must not release it - only a confirmed
        link may, and it is reported as a release rather than as an absence.
        """
        self._fixture(twin=False, glued=True)
        report = evaluate_identity_conflicts(self.conn, CARLA, use_links=False)
        self.assertEqual(report["blocking_kinds"], ["alias_normalized_only"])
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        unproven = evaluate_identity_conflicts(self.conn, CARLA, use_links=True)
        self.assertEqual(unproven["err"], "ambiguous_performer_alias")
        self.assertEqual(unproven["released_kinds"], [])
        self._confirm_link(CARLA, CARLA_GLUED)
        report = evaluate_identity_conflicts(self.conn, CARLA, use_links=True)
        self.assertIsNone(report["err"])
        self.assertEqual(report["blocking_kinds"], [])
        self.assertEqual(report["released_kinds"], ["alias_normalized_only"])

    def test_release_requires_every_conflict_to_be_explained(self):
        """The release is conditional: any other unexplained hit keeps the block."""
        self._fixture(twin=True, glued=True, loulou=True, asserted=True)
        self._confirm_link(ALICE, ALICE_TWIN)
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertIn("name_duplicate", report["explained_kinds"])
        self.assertEqual(report["blocking_kinds"], ["alias_exact"])

    def test_exact_shared_alias_still_blocks(self):
        """An alias a human approved on both rows is a genuine identity overlap."""
        self._fixture(twin=False, glued=False, loulou=True, asserted=True)
        report = evaluate_identity_conflicts(
            self.conn, ALICE, use_links=True, use_scope=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertIn("alias_exact", report["blocking_kinds"])

    def test_unrelated_alias_overlap_blocks_even_with_a_link_elsewhere(self):
        """RC4: a link to one row never excuses an overlap with another row."""
        self._fixture(twin=True, glued=False, loulou=True)
        self._confirm_link(ALICE, ALICE_TWIN)
        report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertEqual(report["blocking_kinds"], ["alias_unbound_overlap"])
        self.assertIn("name_duplicate", report["released_kinds"])

    # --------------------------------------- RC4: scoping the alias test
    def test_unbound_sync_overlap_requires_exact_video_evidence(self):
        """A catalogue-only preview cannot prove which identity a scene credits."""
        self._fixture(twin=False, glued=False, loulou=True)
        report = evaluate_identity_conflicts(self.conn, ALICE, use_scope=False)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertEqual(report["blocking_kinds"], ["alias_unbound_overlap"])
        scoped = evaluate_identity_conflicts(self.conn, ALICE, use_scope=True)
        self.assertEqual(scoped["err"], "ambiguous_performer_alias")
        self.assertEqual(scoped["scoped_kinds"], [])
        self.assertEqual(self._preview(scope=True)["reason"], "ambiguous_performer_alias")
        self.assertEqual(self._preview(scope=True, flag=True)["verdict"], "would_apply")

    def test_scoping_never_releases_while_the_bound_name_is_ambiguous(self):
        """An unproven twin is the case the release must not touch.

        The bound name has two rows, so the identification is not unambiguous and
        the unrelated alias string keeps blocking - with both flags on.
        """
        self._fixture(twin=True, glued=False, loulou=True)
        report = evaluate_identity_conflicts(
            self.conn, ALICE, use_links=True, use_scope=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertEqual(report["blocking_kinds"], ["alias_unbound_overlap",
                                                    "name_duplicate"])

    def test_bound_key_overlap_never_releases_on_scope_alone(self):
        """A row carrying the target's own name as an alias is the bound identifier."""
        self._fixture(twin=False, glued=False)
        self._bound_alias_of(LOULOU, "fansdb", "Alice Able")
        report = evaluate_identity_conflicts(
            self.conn, ALICE, use_links=False, use_scope=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertIn(report["blocking_kinds"], (["alias_exact"], ["alias_normalized_only"]))
        self._confirm_link(ALICE, LOULOU)
        proven = evaluate_identity_conflicts(
            self.conn, ALICE, use_links=True, use_scope=True)
        self.assertIsNone(proven["err"])
        self.assertEqual(proven["released_kinds"], ["alias_exact"])
        self.assertEqual(proven["scoped_kinds"], [],
                         "the link explained it, not the scoping")

    # --------------------------------------------- equivalence and fail-closed
    def test_flag_off_reproduces_the_pre_fix_predicates_row_by_row(self):
        """Before/after proof: with the flag off nothing about the verdict moved.

        The comparison is against the two SQL predicates as the base commit ran
        them, so a conflict that blocked then cannot pass now.
        """
        self._fixture(twin=True, glued=True, loulou=True)
        for row_id in (ALICE, ALICE_TWIN, CARLA, CARLA_GLUED, LOULOU):
            with self.subTest(row=row_id):
                report = evaluate_identity_conflicts(self.conn, row_id, use_links=False)
                self.assertEqual(report["err"], self._legacy_error(row_id, report["alias_keys"]))

    def _legacy_error(self, row_id: str, alias_keys: set[str]) -> str | None:
        row = self.conn.execute(
            "SELECT name, active FROM performer_catalog WHERE id = %s", (row_id,)).fetchone()
        if row is None or not bool(row[1]):
            return "performer_inactive_or_missing"
        from common.performer_alias_names import current_name

        canonical = current_name(self.conn, str(row[0] or "").strip()) or str(row[0] or "").strip()
        if not canonical:
            return "performer_name_missing"
        name_hit = self.conn.execute(
            "SELECT id FROM performer_catalog "
            "WHERE active = TRUE AND id <> %s AND lower(btrim(name)) = ANY(%s) LIMIT 1",
            (row_id, [flatten_name(canonical), flatten_name(str(row[0] or "").strip())]),
        ).fetchone()
        alias_hit = self.conn.execute(
            "SELECT a.performer_id FROM performer_catalog_aliases a "
            "JOIN performer_catalog c ON c.id = a.performer_id "
            "WHERE c.active = TRUE AND a.approved = TRUE AND a.performer_id <> %s "
            "AND a.normalized = ANY(%s) LIMIT 1",
            (row_id, sorted(alias_keys)),
        ).fetchone()
        return "ambiguous_performer_alias" if (name_hit or alias_hit) else None

    def test_an_unreadable_hit_set_blocks_rather_than_passes(self):
        """Truncation fails closed: unseen conflicts cannot become a release."""
        self._fixture()
        for index in range(4):
            self._row(f"fansdb:twin{index}", "fansdb", "Alice Able")
            self._confirm_link(ALICE, f"fansdb:twin{index}")
        with patch("common.performer_identity_conflicts.MAX_HITS_PER_PREDICATE", 2):
            report = evaluate_identity_conflicts(self.conn, ALICE, use_links=True)
        self.assertEqual(report["err"], "ambiguous_performer_alias")
        self.assertIn("conflict_set_truncated", report["blocking_kinds"])
        self.assertTrue(report["aggregate"]["truncated"])

    # ------------------------------------------------------- dry-run / auto parity
    def test_dry_run_and_auto_agree_on_the_link_verdict(self):
        """One gate chain, so a preview cannot drift from what the writer does.

        Flag off first (nothing is written, both refuse the alias), then on: the
        same confirmed link must release the preview *and* let the writer apply.
        """
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        for flag in (False, True):
            with self.subTest(links=flag):
                with patch.dict(os.environ,
                                _process_env(self._gate_env(flag=flag)), clear=True):
                    preview = dry_run_cast_qualification(
                        self.conn,
                        job_id="job-1",
                        run_token=_run_token_for("job-1"),
                        video_id=_VIDEO
                    )
                    applied = evaluate_and_apply_face_cast(
                        self.conn,
                        job_id="job-1",
                        run_token=_run_token_for("job-1"),
                        video_id=_VIDEO,
                        summary={"level": "auto", "performer_id": ALICE, "score": 0.91,
                                 "margin": 0.25, "support": 3},
                        shadow_payload={"model_version": _MODEL,
                                        "observations": [{"timestamp_s": 5.0},
                                                         {"timestamp_s": 20.0}]})
                self.assertEqual(preview["verdict"] == "blocked",
                                 applied.get("outcome") == "blocked")
                if flag:
                    self.assertNotIn("ambiguous_performer_alias",
                                     (preview["reason"], applied.get("reason")))
                else:
                    self.assertEqual(preview["reason"], "ambiguous_performer_alias")
                    self.assertEqual(applied["reason"], "ambiguous_performer_alias")

    def test_impact_probe_counts_a_confirmed_identity_as_resolved(self):
        """The shared logic must move the row out of the ambiguous bucket."""
        self._fixture()
        self.conn.commit()
        with patch.dict(os.environ, _process_env(self.env), clear=True):
            before = independent_evidence_impact(self.conn)
        self.assertEqual(before["ambiguous_performer_alias"], 1)
        self.assertEqual(before["identity_conflicts"]["name_duplicate"], 1)
        self._confirm_link(ALICE, ALICE_TWIN)
        self.conn.commit()
        with patch.dict(os.environ,
                        _process_env({**self.env, IDENTITY_LINK_EVIDENCE_FLAG: "true"}),
                        clear=True):
            after = independent_evidence_impact(self.conn)
        self.assertEqual(after["ambiguous_performer_alias"], 0)
        self.assertEqual(after["identity_conflicts"]["name_duplicate"], 0)
        self.assertGreaterEqual(after["evaluated"], 1)

    def test_dry_run_port_matches_the_live_gate(self):
        """identity_links must classify with the same code the gate runs."""
        from common.identity_links import conflict_hits_for_connection

        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        for flag in (False, True):
            with self.subTest(links=flag):
                live = evaluate_identity_conflicts(self.conn, ALICE, use_links=flag)
                port = conflict_hits_for_connection(self.conn, ALICE, use_links=flag)
                self.assertEqual(port["blocking_kinds"], live["blocking_kinds"])
                self.assertEqual(port["explained_kinds"], live["explained_kinds"])
                self.assertEqual(port["err"], live["err"])

    # ------------------------------------------------------- other gates untouched
    def test_opt_in_gate_survives_a_confirmed_link(self):
        self._fixture(opt_in=False)
        self._confirm_link(ALICE, ALICE_TWIN)
        result = self._apply(flag=True)
        self.assertEqual(result["reason"], "performer_not_opted_in")

    def test_manual_override_still_wins_over_a_confirmed_link(self):
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        self.conn.execute(
            "INSERT INTO video_metadata_overrides (video_id, fields) VALUES (%s, %s::jsonb)",
            (_VIDEO, json.dumps({"performers": ["Someone Else"]})),
        )
        self.conn.commit()
        result = self._apply(flag=True)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["reason"], "manual_override_present")

    def test_human_rejection_still_wins_over_a_confirmed_link(self):
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        self.conn.execute(
            "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id, "
            "performer_name, source, status, decided_at, decided_by) "
            "VALUES ('p-1', %s, %s, 'Alice Able', 'phash', 'rejected', "
            "CURRENT_TIMESTAMP, 'admin')",
            (_VIDEO, ALICE),
        )
        self.conn.commit()
        result = self._apply(flag=True)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["reason"], "rejected_or_skipped_claim")

    # --------------------------------------------- verifiable acquisition of proof
    def test_no_cross_link_assertion_is_derived_from_a_name(self):
        """Acquisition must never propose a link because two rows share a name."""
        self._fixture(twin=True, glued=False)
        assertions = collect_link_assertions(self.conn)
        pairs = {(a["left_id"], a["right_id"]) for a in assertions}
        self.assertNotIn((ALICE, ALICE_TWIN), pairs)
        self.assertNotIn((ALICE_TWIN, ALICE), pairs)

    def test_two_sided_provider_payload_ref_is_acquired_with_provenance(self):
        """An external provider credits the same person id on both rows: id-level."""
        self._row(ALICE, "stashdb", "Alice Able")
        self._row(ALICE_TWIN, "fansdb", "Alice Able")
        for row in (ALICE, ALICE_TWIN):
            self.conn.execute(
                "INSERT INTO performer_reference_images (performer_id, source, "
                "source_person_id, source_image_key, source_url) "
                "VALUES (%s, 'theporndb', 'tp-55', %s, 'https://example.invalid/a.jpg')",
                (row, f"{'a' * 64}" if row == ALICE else f"{'b' * 64}"),
            )
        self.conn.commit()
        assertions = collect_link_assertions(self.conn)
        pairs = {(a["left_id"], a["right_id"]): a for a in assertions}
        record = pairs.get((ALICE, ALICE_TWIN)) or pairs.get((ALICE_TWIN, ALICE))
        self.assertIsNotNone(record)
        self.assertEqual(record["evidence_kind"], "shared_provider_person_ref")
        self.assertEqual(record["origin_table"], "performer_reference_images")
        self.assertEqual(len(record["assertion_sha256"]), 64)
        # A payload-derived candidate is a proposal, never a confirmed link.
        self.assertEqual(record["status"], "proposed")

    def test_single_sided_payload_ref_is_not_a_candidate(self):
        self._row(ALICE, "stashdb", "Alice Able")
        self._row(ALICE_TWIN, "fansdb", "Alice Able")
        self.conn.execute(
            "INSERT INTO performer_reference_images (performer_id, source, source_person_id, "
            "source_image_key, source_url) VALUES (%s, 'theporndb', 'tp-55', %s, "
            "'https://example.invalid/a.jpg')",
            (ALICE, "a" * 64),
        )
        self.conn.commit()
        pairs = {(a["left_id"], a["right_id"]) for a in collect_link_assertions(self.conn)}
        self.assertNotIn((ALICE, ALICE_TWIN), pairs)

    def test_recording_stays_dry_run_unless_asked_and_never_confirms_alone(self):
        self._row(ALICE, "stashdb", "Alice Able")
        self._row(ALICE_TWIN, "fansdb", "Alice Able")
        for row in (ALICE, ALICE_TWIN):
            self.conn.execute(
                "INSERT INTO performer_reference_images (performer_id, source, "
                "source_person_id, source_image_key, source_url) "
                "VALUES (%s, 'theporndb', 'tp-55', %s, 'https://example.invalid/a.jpg')",
                (row, f"{'a' * 64}" if row == ALICE else f"{'b' * 64}"),
            )
        self.conn.commit()
        assertions = collect_link_assertions(self.conn)
        with self.assertRaises(ValueError):
            record_assertions(self.conn, assertions, actor="admin", confirm=True,
                              dry_run=True)
        stats = record_assertions(self.conn, assertions, actor="admin", dry_run=True)
        self.assertEqual(stats["written"], 0)
        self.conn.rollback()
        rows = self.conn.execute("SELECT count(*) FROM performer_identity_links").fetchone()[0]
        self.assertEqual(int(rows), 0)

    # ------------------------------------------------------------- aggregate hygiene
    def test_reports_never_carry_person_names(self):
        self._fixture()
        self._confirm_link(ALICE, ALICE_TWIN)
        blob = json.dumps(evaluate_identity_conflicts(
            self.conn, ALICE, use_links=True).get("aggregate", {}))
        blob += json.dumps([{"left": a["left_id"], "right": a["right_id"]}
                            for a in collect_link_assertions(self.conn)])
        for forbidden in ("Alice", "Carla", "Able"):
            self.assertNotIn(forbidden, blob)
