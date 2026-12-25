"""Regression cases for identity attribution and operator controls."""
import io
import json
from contextlib import redirect_stdout

import test_alias_conflicts_2512 as seed
from common.performer_identity_conflicts import evaluate_identity_conflicts
from common.performer_identity_links import collect_link_assertions
from pg_helper import PgTestCase
from scripts.performer_identity_links import main


class ReviewTests(PgTestCase):
    def setUp(self):
        super().setUp()
        self.fixture = seed.AliasConflict2512Test()
        self.fixture.conn = self.conn
        self.fixture.env = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true", "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto", "FACE_CAST_AUTO_APPLY_ENABLED": "true",
            "FACE_CAST_INDEPENDENT_METADATA_EVIDENCE": "true",
        }

    def test_exact_scene_identity_only(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.assertEqual(self.fixture._preview(flag=False)["reason"], "ambiguous_performer_alias")
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["verdict"], "would_apply")
        self.assertEqual(self.fixture._apply(flag=True, scope=True)["outcome"], "applied")

    def test_no_id_keeps_veto(self):
        """A credit that names nobody's provider id cannot release the block."""
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.conn.execute("UPDATE videos SET performer_resolution=performer_resolution "
                          "- 'performer_ids' - 'external_ids'")
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"], "ambiguous_performer_alias")

    def test_homonyms_are_not_a_crosslink(self):
        self.fixture._fixture()
        self.conn.execute("UPDATE videos SET performer_resolution=jsonb_set(performer_resolution,"
                          "'{performer_ids}', %s::jsonb)", (json.dumps([seed.ALICE, seed.ALICE_TWIN]),))
        self.assertEqual(collect_link_assertions(self.conn), [])

    def test_pending_veto(self):
        self.fixture._fixture()
        self.fixture._confirm_link(seed.ALICE, seed.ALICE_TWIN)
        self.fixture._confirm_link(seed.ALICE, seed.ALICE_TWIN, status="proposed", polarity="contradicts")
        self.assertEqual(evaluate_identity_conflicts(self.conn, seed.ALICE, use_links=True)["err"],
                         "ambiguous_performer_alias")

    def test_operator_preview_and_apply(self):
        self.fixture._fixture()
        self.fixture._confirm_link(seed.ALICE, seed.ALICE_TWIN, status="proposed")
        for cmd, expected in (("confirm", "confirmed"), ("retract", "retracted")):
            args = [cmd, "--left", seed.ALICE, "--right", seed.ALICE_TWIN, "--actor", "review"]
            for apply in (False, True):
                with redirect_stdout(io.StringIO()) as buf:
                    self.assertEqual(main(args + (["--apply"] if apply else [])), 0)
                data = json.loads(buf.getvalue())
                self.assertEqual(data["matched"], 1)
                self.assertEqual(data["writes"], apply)
                state = self.conn.execute("SELECT status FROM performer_identity_links").fetchone()[0]
                self.assertEqual(state == expected, apply)

    def test_exact_credit_without_opt_in_still_refused(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True, opt_in=False)
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["verdict"], "blocked")
        self.assertEqual(self.fixture._apply(flag=True, scope=True)["outcome"], "blocked")

    def test_secondary_alias_cannot_confirm_itself(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.conn.execute("UPDATE videos SET performer_resolution=jsonb_set(performer_resolution,"
                          "'{scene_performers}', %s::jsonb)", (json.dumps(["Lulu"]),))
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"], "ambiguous_performer_alias")
        self.assertEqual(self.fixture._apply(flag=True, scope=True)["reason"], "ambiguous_performer_alias")

    def test_legacy_scene_support_cannot_release_homonym(self):
        self.fixture._fixture()
        self.fixture._confirm_link(seed.ALICE, seed.ALICE_TWIN, kind="scene_co_credit")
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"], "ambiguous_performer_alias")

    def test_late_counterclaim_seen_after_200_rows(self):
        self.fixture._fixture()
        self.fixture._confirm_link(seed.ALICE, seed.ALICE_TWIN)
        self.conn.execute("""
            INSERT INTO performer_identity_links
                (left_performer_id, right_performer_id, provider_pair, evidence_kind,
                 origin_table, origin_key, assertion_sha256)
            SELECT 'fansdb:dummy-'||i, %s, 'fansdb|stashdb', 'operator_decision',
                   'test', i::text, repeat('a',64) FROM generate_series(1,210) i
        """, (seed.ALICE,))
        self.fixture._confirm_link(seed.ALICE, seed.ALICE_TWIN, status="proposed", polarity="contradicts")
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"], "ambiguous_performer_alias")

    def test_record_replay_preview_does_not_inflate_proposals(self):
        from common.performer_identity_links import record_assertions

        self.fixture._fixture()
        candidate = {"left_id": seed.ALICE, "right_id": seed.ALICE_TWIN,
                         "evidence_kind": "operator_decision", "origin_table": "test",
                         "origin_key": "review", "assertion_sha256": "b" * 64}
        self.assertEqual(record_assertions(self.conn, [candidate], dry_run=False)["written"], 1)
        for dry_run in (True, False):
            result = record_assertions(self.conn, [candidate], dry_run=dry_run)
            self.assertEqual((result["already_present"], result["proposed"]), (1, 0))
        forged = dict(candidate, status="confirmed")
        self.assertEqual(record_assertions(self.conn, [forged], dry_run=False)["invalid"], 1)

    def test_manual_alias_on_target_blocks(self):
        self.fixture._fixture(twin=False, glued=False, loulou=True)
        self.conn.execute("UPDATE performer_catalog_aliases SET origin='reviewed' "
                          "WHERE performer_id=%s AND normalized='lulu'", (seed.ALICE,))
        self.assertEqual(self.fixture._preview(flag=True, scope=True)["reason"],
                         "ambiguous_performer_alias")
