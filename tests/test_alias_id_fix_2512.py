"""Step5 of the alias decision review: per-pair journal attribution, and the
provider's own performer ids travelling from the scene payload to the gate.

Two blockers were reported against the alias-fix work:

1. the merge journal attributed its ambiguity to *every* pair an entry produced, so
   one unambiguous reading confirmed pairs the opposite reading had just exposed as
   homonyms (fixed in :mod:`common.identity_link_loaders`);
2. the verified ``(provider, source_id)`` pair a scene payload reported for its own
   cast never reached storage, so the exact-credit evidence the alias gate waits on
   could not exist for any real row (fixed across the scraper, the writer,
   :func:`face_cast_auto._exact_scene_credit` and the conflict gate).

Everything here runs on synthetic names and ids in the disposable test database.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import test_alias_conflicts_2512 as seed
from common.cast_merge import SCENE_CAST_EVIDENCE_KEY
from common.face_cast_auto import (
    _exact_scene_credit,
    dry_run_cast_qualification,
    evaluate_and_apply_face_cast,
)
from common.performer_identity_conflicts import (
    BOUND_ALIAS_SCOPE_FLAG,
    IDENTITY_LINK_EVIDENCE_FLAG,
    evaluate_identity_conflicts,
)
from common.performer_identity_links import record_assertions
from pg_helper import PgTestCase
from test_face_cast_auto import _process_env
from common.face_run_attribution import new_run_token

COLLIDING = "fansdb:alice"  # same provider-local id, different provider


def _resolution(**overrides) -> dict:
    base = {
        "status": "resolved", "method": "stashdb:oshash", "source": "fingerprint_scene",
        "external_id": "sc-1", SCENE_CAST_EVIDENCE_KEY: ["Alice Able"],
        "performer_ids": [seed.ALICE], "external_ids": ["stashdb:alice"], "priority": 100,
    }
    dropped = overrides.pop("drop", ())
    base.update(overrides)
    for key in dropped:
        base.pop(key, None)
    return base


#: The run one fixture filed a job's moments and decision row under.
#:
#: The gate reads a ledger only under the token it is handed, so a fixture that wants a
#: qualifying wave has to leave an attributed run behind the way a real run does - the
#: pre-0060 rows a reviewer's history view still reads certify nothing to the gate. One
#: token per job, so the write and the read name the same attempt.
_LEDGER_TOKENS: dict[str, str] = {}


def _run_token_for(job_id: object) -> str:
    return _LEDGER_TOKENS.setdefault(str(job_id), new_run_token())


class SceneCreditWriterTests(unittest.TestCase):
    """The provider payload's ids survive into the stored resolution, unchanged shape."""

    def _written(self, auto_values, matched_source, performer_ids):
        from sync.scene_scraper_apply import _scene_update_assignments

        _assignments, params = _scene_update_assignments(
            auto_values, 1700000000, ("stashdb:oshash", "sc-9", "https://stashdb.org", 1.0),
            matched_source, 100, performer_ids)
        return json.loads(params[-1])

    def test_payload_ids_are_kept_beside_the_names_they_came_with(self):
        from sync.scene_scraper_fingerprint_sources import _scraped_scene_from_stashbox

        item = {"id": "sc-9", "title": "Scene Nine", "duration": 600,
                "performers": [{"performer": {"id": "aaa-111", "name": "Ann One"}},
                               {"performer": {"name": "Bea Two"}},
                               {"performer": {"id": "ccc-333", "name": "Cy Three"}}]}
        scene = _scraped_scene_from_stashbox(item, "OSHASH", 0, source_prefix="stashdb")
        self.assertEqual(scene.performers, ["Ann One", "Bea Two", "Cy Three"])
        self.assertEqual(scene.performer_ids, ["stashdb:aaa-111", "", "stashdb:ccc-333"])
        self.assertEqual(len(scene.performer_ids), len(scene.performers))

        resolution = self._written(
            {"performers": scene.performers}, "stashdb:oshash", scene.performer_ids)
        self.assertEqual(resolution[SCENE_CAST_EVIDENCE_KEY], scene.performers)
        self.assertEqual(resolution["external_ids"], scene.performer_ids)

    def test_ids_of_the_reporting_provider_only(self):
        """A fansdb id on a stashdb match is not that provider's assertion."""
        resolution = self._written({"performers": ["Ann One", "Bea Two"]}, "stashdb:oshash",
                                   ["stashdb:a", "fansdb:b"])
        self.assertEqual(resolution["external_ids"], ["stashdb:a", ""])

    def test_unaligned_ids_are_dropped_rather_than_guessed(self):
        names = {"performers": ["Ann One", "Bea Two"]}
        self.assertNotIn("external_ids", self._written(names, "stashdb:oshash", ["stashdb:a"]))
        self.assertNotIn("external_ids", self._written(names, "stashdb:oshash", []))
        self.assertNotIn("external_ids", self._written(names, "stashdb:oshash",
                                                       ["telegram:a", "telegram:b"]))

    def test_legacy_shape_of_external_ids_is_preserved(self):
        """Still the array of strings the telegram parser writes, positionally kept."""
        from resolver.providers.telegram_item_mapping import _performer_resolution

        resolution = self._written({"performers": ["Ann One"]}, "fansdb:oshash", ["fansdb:a-1"])
        self.assertIsInstance(resolution["external_ids"], list)
        self.assertTrue(all(isinstance(ref, str) for ref in resolution["external_ids"]))
        extracted = {"title": "", "title_source": ""}
        legacy = _performer_resolution(
            [], "caption_credit_list", [{"name": "Ann One", "id": "stashdb:a-1"}], {},
            extracted)[1]
        self.assertEqual(type(legacy["external_ids"]), type(resolution["external_ids"]))
        self.assertEqual(legacy["external_ids"], ["stashdb:a-1"])

    def test_scene_fields_other_than_the_cast_are_untouched(self):
        resolution = self._written({"performers": ["Ann One"]}, "stashdb:oshash", ["stashdb:a"])
        self.assertEqual(sorted(resolution), ["external_id", "external_ids", "method",
                                              "priority", "scene_performers", "source",
                                              "status", "version"])


class CreditReaderTests(PgTestCase):
    """The gate reads the provider's identity, not a spelling or a local row id."""

    def setUp(self):
        super().setUp()
        self.fixture = seed.AliasConflict2512Test()
        self.fixture.conn = self.conn
        self.fixture.env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true", "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto", "FACE_CAST_AUTO_APPLY_ENABLED": "true",
            "FACE_CAST_INDEPENDENT_METADATA_EVIDENCE": "true",
            IDENTITY_LINK_EVIDENCE_FLAG: "true", BOUND_ALIAS_SCOPE_FLAG: "true",
        }

    def _stored(self) -> dict:
        row = self.conn.execute(
            "SELECT id, scene_match_source, scene_match_external_id, performer_resolution "
            "FROM videos WHERE id = %s", (seed._VIDEO,)).fetchone()
        return {"id": str(row[0]), "scene_match_source": row[1],
                "scene_match_external_id": row[2], "performer_resolution": row[3]}

    def _set(self, resolution: dict) -> dict:
        self.conn.execute("UPDATE videos SET performer_resolution = %s::jsonb WHERE id = %s",
                          (json.dumps(resolution), seed._VIDEO))
        self.conn.commit()
        return self._stored()

    def test_credit_is_the_provider_identity_of_the_row(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.assertEqual(_exact_scene_credit(self.conn, self._stored(), seed.ALICE),
                         {"name": "Alice Able", "provider": "stashdb", "source_id": "alice"})

    def test_name_only_credit_abstains(self):
        """Blocker 2 as shipped: the writer emitted no ids, so no row could confirm."""
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        row = self._set(_resolution(drop=("external_ids",)))
        self.assertIsNone(_exact_scene_credit(self.conn, row, seed.ALICE))

    def test_local_ids_are_not_the_proof_and_a_contradiction_abstains(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        kept = self._set(_resolution(drop=("performer_ids",)))
        self.assertIsNotNone(_exact_scene_credit(self.conn, kept, seed.ALICE))
        opposed = self._set(_resolution(performer_ids=[seed.ALICE_TWIN]))
        self.assertIsNone(_exact_scene_credit(self.conn, opposed, seed.ALICE))

    def test_a_provider_id_shared_across_providers_names_one_row(self):
        """The same provider-local id under two providers is two identities.

        Both rows carry the same unrelated synced alias, so both would be released by
        an id-level credit - and only the row the provider actually named has one.
        """
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.fixture._bound_alias_of(COLLIDING, "fansdb", "Lulu")
        stored = self._stored()
        credits = {target: _exact_scene_credit(self.conn, stored, target)
                   for target in (seed.ALICE, COLLIDING)}
        self.assertEqual(credits[seed.ALICE],
                         {"name": "Alice Able", "provider": "stashdb", "source_id": "alice"})
        self.assertIsNone(credits[COLLIDING])
        for target, expected in ((seed.ALICE, None), (COLLIDING, "ambiguous_performer_alias")):
            with self.subTest(target=target):
                self.assertEqual(evaluate_identity_conflicts(
                    self.conn, target, use_links=True, use_scope=True,
                    exact_credit=credits[target])["err"], expected)

    def test_name_derived_enrichment_is_not_a_credit(self):
        """The caption-alias path resolves ids from a name; that is not provider proof."""
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        row = self._set(_resolution(method="stashdb_caption_alias_v1",
                                    source="stashdb_official_alias", priority=60))
        self.assertIsNone(_exact_scene_credit(self.conn, row, seed.ALICE))

    def test_cast_wider_than_one_person_is_not_an_exact_credit(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        row = self._set(_resolution(**{SCENE_CAST_EVIDENCE_KEY: ["Alice Able", "Bea Two"]},
                                    external_ids=["stashdb:alice", "stashdb:b"]))
        self.assertIsNone(_exact_scene_credit(self.conn, row, seed.ALICE))

    def test_id_credit_releases_the_unbound_alias_overlap(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["verdict"], "would_apply")
        self.assertEqual(self.fixture._apply(flag=True, scope=True)["outcome"], "applied")

    def test_abstention_returns_to_the_block(self):
        """Missing or conflicting evidence leaves the gate exactly where it was."""
        for label, resolution in (
                ("no provider id", _resolution(drop=("external_ids",))),
                ("foreign provider id", _resolution(external_ids=["fansdb:alice"])),
                ("opposing local binding", _resolution(performer_ids=[seed.ALICE_TWIN])),
        ):
            with self.subTest(label):
                self.fixture._fixture(twin=False, glued=False, loulou=True)
                self._set(resolution)
                preview = self.fixture._preview(flag=True, scope=True)
                applied = self.fixture._apply(flag=True, scope=True)
                self.assertEqual(preview["reason"], "ambiguous_performer_alias")
                self.assertEqual(applied["reason"], "ambiguous_performer_alias")

    def test_confirmed_contradiction_outranks_the_id_credit(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.fixture._confirm_link(seed.ALICE, seed.LOULOU, polarity="contradicts")
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"],
                         "ambiguous_performer_alias")

    def test_the_credit_still_needs_every_opt_in(self):
        for label, env in (("links off", {IDENTITY_LINK_EVIDENCE_FLAG: "false"}),
                           ("scope off", {BOUND_ALIAS_SCOPE_FLAG: "false"}),
                           ("links and scope off", {IDENTITY_LINK_EVIDENCE_FLAG: "false",
                                                    BOUND_ALIAS_SCOPE_FLAG: "false"})):
            with self.subTest(label):
                self.fixture._fixture(twin=False, glued=False, loulou=True)
                with patch.dict(os.environ, _process_env({**self.fixture.env, **env}),
                                clear=True):
                    preview = dry_run_cast_qualification(self.conn, job_id="job-1", run_token=_run_token_for("job-1"),
                                                         video_id=seed._VIDEO)
                    applied = evaluate_and_apply_face_cast(
                        self.conn,
                        job_id="job-1",
                        run_token=_run_token_for("job-1"),
                        video_id=seed._VIDEO,
                        summary={"level": "auto", "performer_id": seed.ALICE, "score": 0.91,
                                 "margin": 0.25, "support": 3},
                        shadow_payload={"model_version": seed._MODEL,
                                        "observations": [{"timestamp_s": 5.0},
                                                         {"timestamp_s": 20.0}]})
                self.assertEqual(preview["reason"], "ambiguous_performer_alias")
                self.assertEqual(applied["reason"], "ambiguous_performer_alias")

    def test_preview_and_writer_take_the_same_branch(self):
        """Dry-run/auto parity is held for the id-level credit, both ways round."""
        for label, resolution in (("credited", _resolution()),
                                  ("abstaining", _resolution(drop=("external_ids",)))):
            with self.subTest(label):
                self.fixture._fixture(twin=False, glued=False, loulou=True)
                self._set(resolution)
                preview = self.fixture._preview(flag=True, scope=True)
                applied = self.fixture._apply(flag=True, scope=True)
                self.assertEqual(preview["verdict"] == "blocked",
                                 applied["outcome"] == "blocked")
                if preview["verdict"] == "blocked":
                    self.assertEqual(applied["reason"], preview["reason"])
                else:
                    self.assertNotEqual(applied.get("reason"), "ambiguous_performer_alias")

    # ---------------------------------------- co-occurrence is never a link
    def test_scene_co_occurrence_cannot_be_recorded_as_a_link(self):
        self.fixture._fixture()
        claim = {"left_id": seed.ALICE, "right_id": seed.ALICE_TWIN,
                 "evidence_kind": "scene_co_credit", "origin_table": "test",
                 "origin_key": "sc-1", "assertion_sha256": "c" * 64}
        result = record_assertions(self.conn, [dict(claim)], dry_run=False)
        self.assertEqual((result["invalid"], result["written"]), (1, 0))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_identity_links").fetchone()[0], 0)

    def test_confirmed_co_credit_does_not_release_the_alias_gate(self):
        """Two names in one scene credit list is not an identity claim, however confirmed."""
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.conn.execute("UPDATE videos SET performer_resolution=performer_resolution "
                          "- 'external_ids'")
        self.fixture._confirm_link(seed.ALICE, seed.LOULOU, kind="scene_co_credit")
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"],
                         "ambiguous_performer_alias")
        self.assertEqual(self.fixture._apply(flag=True, scope=True)["reason"],
                         "ambiguous_performer_alias")


if __name__ == "__main__":
    unittest.main()
