"""Catalog audit detectors: the damage each check is meant to catch."""

import io
from contextlib import redirect_stdout
import os
from pathlib import Path
import psycopg
import tempfile
from unittest import mock

from pg_helper import PgTestCase

from common.cast_corrections import load_confirmed_aliases
from common.catalog_audit import (BASIS_CHECKED_ALIAS, BASIS_CONFIRMED_DISTINCT,
                                  BASIS_CONFIRMED_DUPLICATE, BASIS_CONTRADICTION_HOLD,
                                  BASIS_MIXED, BASIS_MERGE_HOLD, BASIS_NOT_EVALUATED,
                                  BASIS_NO_EVIDENCE, BASIS_PATH, build_report, summary_line)
from common.performer_catalog import normalize_name
from common.performer_identity_links import load_link_state, provider_of, provider_pair
from scripts.catalog_audit import print_report


def _checks(report):
    return {one["key"]: one for one in report["checks"]}


class CatalogAuditCase(PgTestCase):
    def _performer(self, canonical_id, name, videos=1, *, photo=False, search=()):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats (canonical_id, canonical_name, search_names,"
                " video_count, has_photo) VALUES (%s,%s,%s,%s,%s)",
                (canonical_id, name, list(search), videos, photo))

    def _credit(self, video_id, name, position=0):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id) VALUES (%s) ON CONFLICT DO NOTHING", (video_id,))
            self.conn.execute(
                "INSERT INTO video_performers (video_id, performer_name, position)"
                " VALUES (%s,%s,%s)", (video_id, name, position))

    def _meta(self, *, hours_old=0, row_count=0):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats_meta (id, config_fingerprint, refreshed_at, row_count)"
                " VALUES (TRUE,'test', now() - make_interval(hours => %s), %s)",
                (hours_old, row_count))


class TestDuplicateIdentities(CatalogAuditCase):
    def test_split_multi_word_name_is_reported(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", 15)
        self._performer("stashdb:bbb", "Rhyheim Shabazz", 137)
        check = _checks(build_report(self.conn))["duplicate_identities"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "Rhyheim Shabazz")
        self.assertEqual(len(check["details"][0]["identities"]), 2)

    def test_mononyms_are_not_treated_as_one_person(self):
        self._performer("fansdb:aaa", "Angel", 1)
        self._performer("stashdb:bbb", "Angel", 8)
        check = _checks(build_report(self.conn))["duplicate_identities"]
        self.assertEqual(check["count"], 0)

    def test_single_identity_is_clean(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", 15)
        check = _checks(build_report(self.conn))["duplicate_identities"]
        self.assertEqual(check["count"], 0)


class IdentityEvidenceCase(CatalogAuditCase):
    """The durable rows a name split can be judged from: claims, catalog, aliases."""

    def _claim(self, left, right, *, polarity="supports", kind="operator_decision",
               status="confirmed"):
        """One durable identity claim: the only id-level evidence the audit reads."""
        first, second = sorted((left, right))
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_identity_links (left_performer_id,"
                " right_performer_id, provider_pair, evidence_kind, polarity, status,"
                " origin_table, origin_key, assertion_sha256, actor, confirmed_at,"
                " retracted_at) VALUES (%s,%s,%s,%s,%s,%s,'test','pair',%s,"
                " CASE WHEN %s = 'confirmed' THEN 'tester' ELSE NULL END,"
                " CASE WHEN %s = 'confirmed' THEN CURRENT_TIMESTAMP ELSE NULL END,"
                " CASE WHEN %s = 'retracted' THEN CURRENT_TIMESTAMP ELSE NULL END)",
                (first, second, provider_pair(first, second), kind, polarity, status,
                 "0" * 64, status, status, status))

    def _alias(self, performer_id, alias, origin):
        """A catalogue row plus the alias a person claimed under it."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (performer_id, provider_of(performer_id), performer_id.split(":", 1)[1],
                 alias))
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized,"
                " origin, approved) VALUES (%s,%s,%s,%s,TRUE)",
                (performer_id, alias, normalize_name(alias), origin))

    def _catalog_row(self, performer_id, name):
        """One active catalogue row, without any alias claimed under it."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (performer_id, provider_of(performer_id), performer_id.split(":", 1)[1], name))

    def _split(self):
        self._performer("fansdb:aaa", "Ghost Performer", 15)
        self._performer("stashdb:bbb", "Ghost Performer", 137)

    def _check(self, **kwargs):
        return _checks(build_report(self.conn, **kwargs))["duplicate_identities"]

    def _wipe(self):
        """Clear one scenario's fixtures, keeping the schema setUp built for the test."""
        with self.conn:
            self.conn.execute("TRUNCATE performer_stats, performer_catalog,"
                              " performer_catalog_aliases, performer_identity_links"
                              " RESTART IDENTITY CASCADE")


class TestDuplicateIdentityBasis(IdentityEvidenceCase):
    """What a reported name split is known from, and what the report must not do about it."""

    def test_a_repeated_name_alone_is_no_evidence(self):
        self._split()
        check = self._check()
        self.assertEqual(check["details"][0]["basis"], BASIS_NO_EVIDENCE)
        self.assertIn("no_evidence=1", check["note"])

    def test_confirmed_claim_of_one_person_is_a_proven_duplicate(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_CONFIRMED_DUPLICATE)

    def test_confirmed_contradiction_is_a_name_collision_and_still_counts(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit")
        check = self._check()
        self.assertEqual(check["details"][0]["basis"], BASIS_CONFIRMED_DISTINCT)
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["severity"], "error")

    def test_contradiction_outranks_a_supporting_claim(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb")
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_CONFIRMED_DISTINCT)

    def test_a_claim_nobody_confirmed_proves_nothing(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb", status="proposed")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_NO_EVIDENCE)

    def test_a_retracted_claim_stops_proving(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb", status="retracted")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_NO_EVIDENCE)

    def test_two_rows_of_one_provider_are_not_one_person(self):
        # The claims table itself refuses a same-provider pair, and a claim that
        # does not join the two catalogue sources stays unproven here too.
        self._performer("fansdb:aaa", "Ghost Performer", 15)
        self._performer("fansdb:bbb", "Ghost Performer", 137)
        with self.assertRaises(psycopg.errors.CheckViolation):
            self._claim("fansdb:aaa", "fansdb:bbb")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_NO_EVIDENCE)

    def test_a_claim_about_a_stub_id_is_not_source_proof(self):
        self._performer("fansdb:aaa", "Ghost Performer", 15)
        self._performer("name:Ghost Performer", "Ghost Performer", 4)
        self._claim("fansdb:aaa", "name:Ghost Performer")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_NO_EVIDENCE)

    def test_a_person_approved_alias_on_one_side_is_checked(self):
        self._split()
        self._alias("fansdb:aaa", "Ghost Performer", "reviewed")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_CHECKED_ALIAS)

    def test_an_alias_both_sides_claim_stays_unproven(self):
        self._split()
        self._alias("fansdb:aaa", "Ghost Performer", "reviewed")
        self._alias("stashdb:bbb", "Ghost Performer", "manual")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_NO_EVIDENCE)

    def test_a_synchronizer_alias_is_not_a_checked_alias(self):
        # The shape production reports today: each twin carries its own name as an
        # approved alias written by the provider synchronizer.
        self._split()
        self._alias("fansdb:aaa", "Ghost Performer", "fansdb")
        self._alias("stashdb:bbb", "Ghost Performer", "stashdb")
        self.assertEqual(self._check()["details"][0]["basis"], BASIS_NO_EVIDENCE)

    def test_a_missing_claims_table_says_it_could_not_check(self):
        self._split()
        with mock.patch("common.catalog_audit.table_exists", return_value=False):
            check = self._check()
        self.assertEqual(check["details"][0]["basis"], BASIS_NOT_EVALUATED)
        self.assertEqual(check["count"], 1)

    def test_the_note_counts_every_group_and_not_only_the_sample(self):
        for index in range(11):
            name = f"Ghost Performer {index}"
            self._performer(f"fansdb:a{index:02d}", name, index + 1)
            self._performer(f"stashdb:b{index:02d}", name, index + 2)
        self._claim("fansdb:a10", "stashdb:b10")
        check = self._check(limit=3)
        self.assertEqual(check["count"], 11)
        self.assertEqual(len(check["details"]), 3)
        self.assertIn("confirmed_duplicate=1", check["note"])
        self.assertIn("no_evidence=10", check["note"])

    def test_labels_never_move_the_gate(self):
        self._split()
        before = build_report(self.conn)
        self._claim("fansdb:aaa", "stashdb:bbb")
        after = build_report(self.conn)
        was, now = _checks(before)["duplicate_identities"], _checks(after)["duplicate_identities"]
        self.assertEqual(before["failing"], after["failing"])
        self.assertEqual(summary_line(after), summary_line(before))
        self.assertEqual(now["count"], was["count"])
        self.assertEqual(now["severity"], was["severity"])
        self.assertEqual(now["title"], was["title"])
        self.assertNotEqual(now["details"], was["details"])

    def test_a_second_run_says_the_same(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb")
        self.assertEqual(self._check()["details"], self._check()["details"])
        self.assertEqual(self._check()["note"], self._check()["note"])

    def test_reading_the_evidence_costs_the_same_whatever_the_group_count(self):
        """No per-group lookup: the labels must not scale the audit's read cost."""
        def reads_for(groups):
            self._wipe()
            for index in range(groups):
                name = f"Ghost Performer {index}"
                self._performer(f"fansdb:a{index:02d}", name, index + 1)
                self._performer(f"stashdb:b{index:02d}", name, index + 2)
            seen = []

            class Counting:
                def __init__(self, conn):
                    self.conn = conn

                def execute(self, sql, *params):
                    seen.append(sql)
                    return self.conn.execute(sql, *params)

            check = _checks(build_report(Counting(self.conn)))["duplicate_identities"]
            self.assertEqual(groups, check["count"])
            return len(seen)

        one, nine = reads_for(1), reads_for(9)
        self.assertGreater(one, 0)
        self.assertEqual(one, nine)

    def test_the_plain_report_prints_the_basis(self):
        self._split()
        out = io.StringIO()
        with redirect_stdout(out):
            print_report(build_report(self.conn))
        self.assertIn("[no_evidence]", out.getvalue())


class TestDuplicateIdentityPairs(IdentityEvidenceCase):
    """A name group is not one verdict: every pair keeps its own, and the gate decides it.

    The three findings ``rev837-result`` raised against the first basis delta, each with
    the review's own counterexample: a group label taken with ``any()`` over the pairs
    lost a confirmed duplicate (P1-1), a ``proposed`` contradiction that the live gate
    still blocks was read past (P1-2), and ``checked_alias`` named the spelling
    correction for an alias ``load_confirmed_aliases`` drops (P1-3).
    """

    def _pairs(self, group):
        return {(row["ids"][0], row["ids"][1]): row["basis"] for row in group["pairs"]}

    def _group(self):
        group = self._check()["details"][0]
        return group, self._pairs(group)

    def _three_way(self):
        """One name held by two fansdb rows and one stashdb row."""
        self._performer("fansdb:aaa", "Ghost Performer", 15)
        self._performer("stashdb:bbb", "Ghost Performer", 137)
        self._performer("fansdb:ccc", "Ghost Performer", 4)

    def test_the_report_publishes_a_label_for_every_pair_of_the_group(self):
        self._three_way()
        group, pairs = self._group()
        self.assertEqual(
            {("fansdb:aaa", "fansdb:ccc"), ("fansdb:aaa", "stashdb:bbb"),
             ("fansdb:ccc", "stashdb:bbb")}, set(pairs))
        self.assertEqual({"fansdb:aaa", "fansdb:ccc", "stashdb:bbb"},
                         {one["id"] for one in group["identities"]})

    def test_a_contradiction_on_one_pair_does_not_silence_a_duplicate_on_another(self):
        # Review counterexample A: contradicts(A,B) plus supports(B,C).  Reading the
        # group as one verdict answered "two people share a spelling" and dropped the
        # confirmed duplicate that is the actual work left.
        self._three_way()
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit")
        self._claim("fansdb:ccc", "stashdb:bbb")
        check = self._check()
        group, pairs = check["details"][0], self._pairs(check["details"][0])
        self.assertEqual(BASIS_CONFIRMED_DISTINCT, pairs[("fansdb:aaa", "stashdb:bbb")])
        self.assertEqual(BASIS_CONFIRMED_DUPLICATE, pairs[("fansdb:ccc", "stashdb:bbb")])
        self.assertEqual(BASIS_MIXED, group["basis"])
        self.assertIn("pairs: confirmed_duplicate=1", check["note"])
        self.assertEqual(1, check["count"])
        self.assertEqual("error", check["severity"])

    def test_a_confirmed_pair_does_not_label_an_unrelated_member(self):
        # Review counterexample B: supports(A,B) says nothing about "ccc", and a name is
        # not evidence on its own, so the group cannot be called one confirmed split.
        self._three_way()
        self._claim("fansdb:aaa", "stashdb:bbb")
        group, pairs = self._group()
        self.assertEqual(BASIS_CONFIRMED_DUPLICATE, pairs[("fansdb:aaa", "stashdb:bbb")])
        self.assertEqual(BASIS_NO_EVIDENCE, pairs[("fansdb:aaa", "fansdb:ccc")])
        self.assertEqual(BASIS_NO_EVIDENCE, pairs[("fansdb:ccc", "stashdb:bbb")])
        self.assertNotEqual(BASIS_CONFIRMED_DUPLICATE, group["basis"])
        self.assertEqual(BASIS_MIXED, group["basis"])

    def test_only_a_group_whose_claimable_pairs_are_all_proven_is_one_duplicate(self):
        self._three_way()
        self._claim("fansdb:aaa", "stashdb:bbb")
        self._claim("fansdb:ccc", "stashdb:bbb")
        group, pairs = self._group()
        self.assertEqual(BASIS_CONFIRMED_DUPLICATE, group["basis"])
        self.assertEqual(BASIS_NO_EVIDENCE, pairs[("fansdb:aaa", "fansdb:ccc")])

    def test_a_pair_the_claims_table_cannot_hold_stays_unproven(self):
        # Two rows of one provider are not a claimable pair anywhere else in the system
        # either, so the report must not invent a verdict for them.
        self._performer("fansdb:aaa", "Ghost Performer", 15)
        self._performer("fansdb:bbb", "Ghost Performer", 137)
        group, pairs = self._group()
        self.assertEqual(BASIS_NO_EVIDENCE, group["basis"])
        self.assertEqual(BASIS_NO_EVIDENCE, pairs[("fansdb:aaa", "fansdb:bbb")])

    def test_a_proposed_contradiction_holds_a_confirmed_duplicate(self):
        # Review P1-2: ``load_link_state`` counts every contradicts row, proposed
        # included, and the attribution gate will not release a link to a peer it
        # holds as contradicted.  Telling the operator to merge here recommends the
        # opposite of what the live gate does.
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb")
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit", status="proposed")
        group, pairs = self._group()
        self.assertEqual(BASIS_MERGE_HOLD, group["basis"])
        self.assertEqual(BASIS_MERGE_HOLD, pairs[("fansdb:aaa", "stashdb:bbb")])
        self.assertNotIn("operator merge", BASIS_PATH[group["basis"]])

    def test_a_proposed_contradiction_alone_holds_instead_of_proving(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit", status="proposed")
        group, pairs = self._group()
        self.assertEqual(BASIS_CONTRADICTION_HOLD, group["basis"])
        self.assertEqual(BASIS_CONTRADICTION_HOLD, pairs[("fansdb:aaa", "stashdb:bbb")])

    def test_a_retracted_contradiction_stops_blocking(self):
        self._split()
        self._claim("fansdb:aaa", "stashdb:bbb")
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit", status="retracted")
        group = self._check()["details"][0]
        self.assertEqual(BASIS_CONFIRMED_DUPLICATE, group["basis"])

    def test_a_hold_still_counts_and_still_fails_the_gate(self):
        self._split()
        before = build_report(self.conn)
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit", status="proposed")
        after = build_report(self.conn)
        was, now = _checks(before)["duplicate_identities"], _checks(after)["duplicate_identities"]
        self.assertEqual(before["failing"], after["failing"])
        self.assertEqual(summary_line(after), summary_line(before))
        self.assertEqual(now["count"], was["count"])
        self.assertEqual(now["severity"], was["severity"])
        self.assertEqual(now["title"], was["title"])
        self.assertNotEqual(now["details"], was["details"])

    def test_every_pair_label_agrees_with_the_live_gate(self):
        """No label may claim what :func:`load_link_state` does not hold."""
        scenarios = {
            "nothing persisted": (),
            "confirmed proof": (("supports", "operator_decision", "confirmed"),),
            "confirmed counter-evidence": (("contradicts", "scene_co_credit", "confirmed"),),
            "proposed counter-evidence": (("contradicts", "scene_co_credit", "proposed"),),
            "proof against a proposed counter-claim": (
                ("supports", "operator_decision", "confirmed"),
                ("contradicts", "scene_co_credit", "proposed")),
        }
        for case, claims in scenarios.items():
            with self.subTest(case=case):
                self._wipe()
                self._split()
                for polarity, kind, status in claims:
                    self._claim("fansdb:aaa", "stashdb:bbb", polarity=polarity, kind=kind,
                                status=status)
                basis = self._pairs(self._check()["details"][0])[("fansdb:aaa", "stashdb:bbb")]
                gate = load_link_state(self.conn, "fansdb:aaa")
                if basis == BASIS_CONFIRMED_DUPLICATE:
                    self.assertIn("stashdb:bbb", gate["linked"])
                    self.assertNotIn("stashdb:bbb", gate["contradicted"])
                if basis in (BASIS_CONFIRMED_DISTINCT, BASIS_MERGE_HOLD,
                             BASIS_CONTRADICTION_HOLD):
                    self.assertIn("stashdb:bbb", gate["contradicted"])
                if basis == BASIS_NO_EVIDENCE:
                    self.assertNotIn("stashdb:bbb", gate["linked"])
                    self.assertNotIn("stashdb:bbb", gate["contradicted"])
                if "stashdb:bbb" in gate["linked"] and "stashdb:bbb" not in gate["contradicted"]:
                    self.assertEqual(BASIS_CONFIRMED_DUPLICATE, basis)

    def test_an_alias_the_spelling_path_drops_is_not_reported_as_checked(self):
        # Review P1-3: with an active catalogue row on both sides of the collision,
        # ``load_confirmed_aliases`` refuses the alias, so the path the label pointed at
        # does not exist for this name.
        self._split()
        self._catalog_row("stashdb:bbb", "Ghost Performer")
        self._alias("fansdb:aaa", "Ghost Performer", "reviewed")
        group = self._check()["details"][0]
        self.assertEqual(BASIS_NO_EVIDENCE, group["basis"])
        self.assertNotIn(normalize_name("Ghost Performer"), load_confirmed_aliases(self.conn))

    def test_the_alias_label_is_the_spelling_rules_own_answer(self):
        self._split()
        self._alias("fansdb:aaa", "Ghost Performer", "reviewed")
        group = self._check()["details"][0]
        self.assertEqual(BASIS_CHECKED_ALIAS, group["basis"])
        key = normalize_name("Ghost Performer")
        self.assertEqual("fansdb:aaa", load_confirmed_aliases(self.conn)[key]["performer_id"])

    def test_three_way_labels_never_move_the_gate(self):
        self._three_way()
        before = build_report(self.conn)
        self._claim("fansdb:aaa", "stashdb:bbb", polarity="contradicts",
                    kind="scene_co_credit")
        self._claim("fansdb:ccc", "stashdb:bbb")
        after = build_report(self.conn)
        self.assertEqual(before["failing"], after["failing"])
        self.assertEqual(summary_line(after), summary_line(before))
        was = _checks(before)["duplicate_identities"]
        now = _checks(after)["duplicate_identities"]
        self.assertEqual(was["count"], now["count"])
        self.assertEqual(was["severity"], now["severity"])
        self.assertEqual(BASIS_MIXED, now["details"][0]["basis"])


class TestStudioPrefixedNames(CatalogAuditCase):
    def test_glued_studio_label_is_reported_with_the_clean_name(self):
        self._performer("fansdb:aaa", "ChaosMen Argos")
        check = _checks(build_report(self.conn))["studio_prefixed_names"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["suggested"], "Argos")

    def test_real_name_whose_first_word_is_a_studio_shorthand_is_kept(self):
        self._performer("fansdb:aaa", "Lucas Dias")
        check = _checks(build_report(self.conn))["studio_prefixed_names"]
        self.assertEqual(check["count"], 0)


class TestUnresolvedCredits(CatalogAuditCase):
    def test_credit_without_a_profile_is_reported(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Known Guy")
        self._credit("v2", "Ghost Performer")
        check = _checks(build_report(self.conn))["unresolved_credits"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "Ghost Performer")
        self.assertEqual(check["details"][0]["videos"], 1)

    def test_search_names_and_catalog_aliases_resolve_credits(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", search=["Rhyheim"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('fansdb:aaa','fansdb','aaa','Rhyheim Shabazz')")
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin)"
                " VALUES ('fansdb:aaa','Rhy','rhy','fansdb')")
        self._credit("v1", "Rhyheim")
        self._credit("v2", "Rhy")
        check = _checks(build_report(self.conn))["unresolved_credits"]
        self.assertEqual(check["count"], 0)

    def test_site_label_is_not_reported_as_a_lost_credit(self):
        self._credit("v1", "KeptSecret")
        check = _checks(build_report(self.conn))["unresolved_credits"]
        self.assertEqual(check["count"], 0)


class TestUnresolvedCreditsPublishing(CatalogAuditCase):
    """A credit is only lost when the film it belongs to could show it."""

    INACTIVE = "unresolved_credits_inactive"

    def _report(self):
        checks = _checks(build_report(self.conn))
        return checks["unresolved_credits"], checks[self.INACTIVE]

    def test_unplayable_film_hides_no_credit(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Ghost Performer")
        with self.conn:
            self.conn.execute("UPDATE videos SET playable = 0 WHERE id = 'v1'")
        check, inactive = self._report()
        self.assertEqual(check["count"], 0)
        self.assertEqual(check["details"], [])
        self.assertEqual(inactive["count"], 1)
        self.assertEqual(inactive["details"], [{"name": "Ghost Performer", "videos": 1}])
        self.assertIn(self.INACTIVE, check["note"])

    def test_retired_duplicate_hides_no_credit(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Ghost Performer")
        with self.conn:
            self.conn.execute("INSERT INTO videos (id) VALUES ('v2') ON CONFLICT DO NOTHING")
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id,"
                " state, created_at) VALUES ('v1','v2','op-1','active', now())")
        self.assertEqual(self._report()[0]["count"], 0)
        self.assertEqual(self._report()[1]["count"], 1)

    def test_dead_stream_hides_no_credit(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Ghost Performer")
        with self.conn:
            self.conn.execute("INSERT INTO dead_streams (video_id, reason) VALUES ('v1','gone')")
        self.assertEqual(self._report()[0]["count"], 0)
        self.assertEqual(self._report()[1]["count"], 1)

    def test_empty_duration_hides_no_credit(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Ghost Performer")
        with self.conn:
            # The guard trigger refuses to write such a row, so the fixture bypasses
            # it: a recorded duration of zero is exactly what the clause exists for.
            self.conn.execute("ALTER TABLE videos DISABLE TRIGGER videos_minimum_duration_update")
            self.conn.execute("UPDATE videos SET duration = 0 WHERE id = 'v1'")
            self.conn.execute("ALTER TABLE videos ENABLE TRIGGER videos_minimum_duration_update")
        self.assertEqual(self._report()[0]["count"], 0)
        self.assertEqual(self._report()[1]["count"], 1)

    def test_published_credit_is_still_counted_beside_the_excluded_one(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Ghost Performer")
        self._credit("v2", "Ghost Performer")
        with self.conn:
            self.conn.execute("INSERT INTO dead_streams (video_id, reason) VALUES ('v2','gone')")
        check, inactive = self._report()
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"], [{"name": "Ghost Performer", "videos": 1}])
        self.assertEqual(inactive["count"], 1)
        self.assertEqual(inactive["details"], [{"name": "Ghost Performer", "videos": 1}])
        self.assertIn("1 credit(s) on 1 name(s)", check["note"])
        self.assertIn("0 name(s) have no published film at all", inactive["note"])

    def test_fully_hidden_name_is_counted_by_its_own_counter(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Ghost Performer")
        with self.conn:
            self.conn.execute("UPDATE videos SET playable = 0 WHERE id = 'v1'")
        inactive = self._report()[1]
        self.assertIn("1 name(s) have no published film at all", inactive["note"])

    def test_note_agrees_with_the_inactive_counter(self):
        self._performer("fansdb:aaa", "Known Guy")
        for video_id in ("v1", "v2"):
            self._credit(video_id, "Ghost Performer")
        self._credit("v3", "Other Ghost")
        with self.conn:
            self.conn.execute("UPDATE videos SET playable = 0")
        check, inactive = self._report()
        credits = sum(one["videos"] for one in inactive["details"])
        self.assertEqual(credits, 3)
        self.assertEqual(inactive["count"], 2)
        self.assertEqual(check["count"], 0)
        self.assertIn(f"{credits} credit(s) on {inactive['count']} name(s)", check["note"])

    def test_inactive_credits_survive_a_clean_gate(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._meta(hours_old=0, row_count=1)
        self._credit("v1", "Ghost Performer")
        with self.conn:
            self.conn.execute("INSERT INTO dead_streams (video_id, reason) VALUES ('v1','gone')")
        report = build_report(self.conn)
        check = _checks(report)[self.INACTIVE]
        self.assertEqual(check["severity"], "info")
        self.assertEqual(report["failing"], 0)
        self.assertIn(f"{self.INACTIVE}=1", summary_line(report))


class TestUnresolvedCreditsClaimSpace(CatalogAuditCase):
    """Who claims a credit, asked of the path that resolves it.

    ``resolver.client_catalog._performers_lateral_sql`` binds a credit to a profile
    with ``lower(pc.name) = lower(raw_name)`` on an ``active`` catalogue row, or
    ``lower(a.alias) = lower(raw_name)`` on an ``approved`` alias of an ``active``
    owner. ``performer_stats`` is instead a snapshot of published films, rewritten by
    the sync, so a credit written after it - or a profile holding no published film of
    its own - is absent there while every reader resolves it to a real page. Counting
    that as lost damage reports a gap no operator can close by adding a profile.
    """

    INACTIVE = "unresolved_credits_inactive"

    def _catalog(self, performer_id, name, *, active=True):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                " VALUES (%s,%s,%s,%s,%s)",
                (performer_id, provider_of(performer_id),
                 performer_id.split(":", 1)[1], name, active))

    def _alias(self, performer_id, alias, *, approved=True, origin="stashdb"):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized,"
                " origin, approved) VALUES (%s,%s,%s,%s,%s)",
                (performer_id, alias, normalize_name(alias), origin, approved))

    def _credits(self):
        checks = _checks(build_report(self.conn))
        return checks["unresolved_credits"], checks[self.INACTIVE]

    def test_active_profile_absent_from_the_snapshot_is_not_a_lost_credit(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz")
        self._credit("v1", "Rhyheim Shabazz")
        warning, inactive = self._credits()
        self.assertEqual(warning["count"], 0)
        self.assertEqual(warning["details"], [])
        self.assertEqual(inactive["count"], 0)

    def test_a_credit_spelling_the_reader_folds_is_not_a_lost_credit(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz")
        self._credit("v1", "rhyheim shabazz")
        self.assertEqual(self._credits()[0]["count"], 0)

    def test_approved_multi_word_alias_resolves_the_credit(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz")
        self._alias("stashdb:aaa", "Rhyheim Shabaz")
        self._credit("v1", "Rhyheim Shabaz")
        self.assertEqual(self._credits()[0]["count"], 0)

    def test_the_binding_cares_about_approval_not_about_the_alias_origin(self):
        """The lateral join filters ``approved`` and the owner's ``active``, nothing else.

        ``load_confirmed_aliases`` additionally demands a ``reviewed``/``manual``
        origin; that is the *correction* path, which may not narrow what a page
        already resolves today.
        """
        self._catalog("stashdb:aaa", "Rhyheim Shabazz")
        self._alias("stashdb:aaa", "Rhyheim Shabaz", origin="manual")
        self._credit("v1", "Rhyheim Shabaz")
        self.assertEqual(self._credits()[0]["count"], 0)

    def test_a_claimed_name_on_an_unpublished_film_leaves_both_counters_empty(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz")
        self._credit("v1", "Rhyheim Shabazz")
        with self.conn:
            self.conn.execute("UPDATE videos SET playable = 0 WHERE id = 'v1'")
        warning, inactive = self._credits()
        self.assertEqual((warning["count"], inactive["count"]), (0, 0))

    def test_unapproved_alias_still_reports_the_credit(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz")
        self._alias("stashdb:aaa", "Rhyheim Shabaz", approved=False)
        self._credit("v1", "Rhyheim Shabaz")
        warning, inactive = self._credits()
        self.assertEqual(warning["count"], 1)
        self.assertEqual(warning["details"], [{"name": "Rhyheim Shabaz", "videos": 1}])
        self.assertEqual(inactive["count"], 0)

    def test_alias_of_a_deactivated_profile_still_reports_the_credit(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz", active=False)
        self._alias("stashdb:aaa", "Rhyheim Shabaz")
        self._credit("v1", "Rhyheim Shabaz")
        self.assertEqual(self._credits()[0]["count"], 1)

    def test_deactivated_profile_name_still_reports_the_credit(self):
        self._catalog("stashdb:aaa", "Rhyheim Shabazz", active=False)
        self._credit("v1", "Rhyheim Shabazz")
        self.assertEqual(self._credits()[0]["count"], 1)

    def test_an_alias_row_cannot_outlive_the_profile_that_approved_it(self):
        """The join's bound comes from the schema, so a removed profile claims nothing."""
        self._catalog("stashdb:gone", "Rhyheim Shabazz")
        self._alias("stashdb:gone", "Rhyheim Shabaz")
        with self.conn:
            self.conn.execute("DELETE FROM performer_catalog WHERE id = 'stashdb:gone'")
            self.assertEqual(
                int(self.conn.execute("SELECT count(*) FROM performer_catalog_aliases")
                    .fetchone()[0]), 0)
        self._credit("v1", "Rhyheim Shabaz")
        self.assertEqual(self._credits()[0]["count"], 1)

    def test_a_catalogue_name_the_reader_cannot_match_still_reports_the_credit(self):
        """The counter may not be more permissive than the join it mirrors.

        ``performer_catalog_sync`` stores stripped names, so this is the one spelling
        the audit must not repair by trimming on its own side: a profile the resolver
        cannot reach is a credit that really is on no page.
        """
        self._catalog("stashdb:aaa", "Twin Actor ")
        self._credit("v1", "Twin Actor")
        self.assertEqual(self._credits()[0]["count"], 1)

    def test_a_snapshot_only_name_is_still_claimed(self):
        self._performer("fansdb:aaa", "Synthetic Guy", search=["Synthetic"])
        self._credit("v1", "Synthetic Guy")
        self._credit("v2", "Synthetic")
        warning, inactive = self._credits()
        self.assertEqual((warning["count"], inactive["count"]), (0, 0))

    def test_an_alias_two_active_profiles_claim_is_claimed_without_naming_its_owner(
            self):
        """The reader binds one page, so the credit is not lost - and nothing decides here.

        The surviving signal for that alias is ``missing_photos``'s
        ``identity_conflict`` (see
        ``TestMissingPhotos.test_name_id_with_ambiguous_approved_alias_is_a_conflict``)
        and the correction path, which still refuses to pick a winner.
        """
        self._catalog("stashdb:one", "Alias One")
        self._catalog("stashdb:two", "Alias Two")
        self._alias("stashdb:one", "Alias Actor")
        self._alias("stashdb:two", "Alias Actor")
        self._credit("v1", "Alias Actor")
        warning, inactive = self._credits()
        self.assertEqual((warning["count"], inactive["count"]), (0, 0))
        self.assertNotIn(normalize_name("Alias Actor"), load_confirmed_aliases(self.conn))
        self.assertEqual(_checks(build_report(self.conn))["duplicate_identities"]["count"], 0)

    def test_a_split_keeps_failing_the_gate_when_its_credits_are_claimed(self):
        """Closing a credit counter must never quiet an identity error beside it."""
        self._performer("fansdb:aaa", "Twin Actor")
        self._performer("stashdb:bbb", "Twin Actor")
        self._meta(hours_old=0, row_count=2)
        self._catalog("fansdb:aaa", "Twin Actor")
        self._catalog("stashdb:bbb", "Twin Actor")
        self._credit("v1", "Twin Actor")
        self._credit("v2", "Unclaimed Nobody")
        report = build_report(self.conn)
        checks = _checks(report)
        self.assertEqual(checks["duplicate_identities"]["count"], 1)
        self.assertEqual(checks["duplicate_identities"]["severity"], "error")
        self.assertEqual(checks["unresolved_credits"]["count"], 1)
        self.assertEqual(checks["unresolved_credits"]["details"],
                         [{"name": "Unclaimed Nobody", "videos": 1}])
        self.assertEqual(report["failing"], 2)
        self.assertIn("duplicate_identities=1", summary_line(report))
        self.assertIn("unresolved_credits=1", summary_line(report))

    def test_a_film_hidden_by_operator_configuration_is_still_counted_as_damage(self):
        """Groups 5-7 stay out of ``_published_films``: a hidden film hides no claim.

        An unclaimed credit on a withdrawn channel is still a WARNING, so no operator
        setting can drop a real gap out of the gate.
        """
        with self.conn:
            self.conn.execute("INSERT INTO telegram_channel_access (channel_id, status)"
                              " VALUES ('1001','hidden')")
        self._credit("telegram:1001:55", "Ghost Performer")
        warning, inactive = self._credits()
        self.assertEqual(warning["count"], 1)
        self.assertEqual(inactive["count"], 0)

    def test_the_claim_space_costs_the_same_whatever_the_credit_volume(self):
        """Two catalogue reads per report: no per-film and no per-name lookup."""
        def reads_for(credits):
            with self.conn:
                self.conn.execute("TRUNCATE videos, video_performers, performer_catalog,"
                                  " performer_catalog_aliases RESTART IDENTITY CASCADE")
                for index in range(credits):
                    self.conn.execute("INSERT INTO videos (id) VALUES (%s)",
                                      (f"film-{index}",))
                    self.conn.execute(
                        "INSERT INTO video_performers (video_id, performer_name, position)"
                        " VALUES (%s,%s,0)", (f"film-{index}", f"Ghost Performer {index}"))
                    self.conn.execute(
                        "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                        " VALUES (%s,'stashdb',%s,%s,TRUE)",
                        (f"stashdb:p{index}", f"p{index}", f"Claimed Person {index}"))
                    self.conn.execute(
                        "INSERT INTO performer_catalog_aliases (performer_id, alias,"
                        " normalized, origin, approved) VALUES (%s,%s,%s,'stashdb',TRUE)",
                        (f"stashdb:p{index}", f"Ghost Performer {index}",
                         normalize_name(f"Ghost Performer {index}")))
            seen = []

            class Counting:
                def __init__(self, conn):
                    self.conn = conn

                def execute(self, sql, *params):
                    seen.append(sql)
                    return self.conn.execute(sql, *params)

            build_report(Counting(self.conn))
            return len(seen)

        three, thirty = reads_for(3), reads_for(30)
        self.assertGreater(three, 0)
        self.assertEqual(three, thirty)


class TestMissingPhotos(CatalogAuditCase):
    def setUp(self):
        super().setUp()
        self._media_tmp = tempfile.TemporaryDirectory(prefix="ah_audit_media_")
        self.addCleanup(self._media_tmp.cleanup)
        self.media = Path(self._media_tmp.name)
        (self.media / "performers").mkdir()
        (self.media / "photos").mkdir()
        self._env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _image(self, relative, content=b"neutral synthetic"):
        path = self.media / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _photo(self, name, thumb):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES (%s, %s)",
                (name, thumb),
            )

    def test_performers_without_artwork_are_counted(self):
        self._image("performers/has-photo.png")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES (%s, %s)",
                ("Has Photo", "performers/has-photo.png"),
            )
        self._performer("fansdb:aaa", "Has Photo", 5, photo=True)
        self._performer("fansdb:bbb", "No Photo", 3)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["key"], "missing_photos")
        self.assertEqual(check["severity"], "info")
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "No Photo")
        self.assertEqual(check["details"][0]["videos"], 3)
        self.assertEqual(check["details"][0]["reason"], "no_artwork")
        self.assertIn("no_artwork=1", check["note"])

    def test_categories_count_artwork_unavailable_despite_flag_and_entries(self):
        self._image("performers/valid.png")
        local = self._image("performers/zero.png", b"")
        symlink = self.media / "performers" / "link.png"
        symlink.symlink_to(self.media / "performers" / "valid.png")
        self._photo("Valid Flag", "performers/valid.png")
        self._photo("Url Flag", "https://cdn.invalid/only-url.png")
        self._photo("Missing Flag", "performers/missing.png")
        self._photo("Zero Flag", "performers/zero.png")
        self._photo("Empty Flag", "")
        self._photo("Unsafe Flag", "../outside.png")
        self._photo("Symlink Flag", "performers/link.png")
        self._photo("Flipped Bad", "https://cdn.invalid/bad.png")
        self._photo("fallback actor", "performers/absent.png")
        self._image("photos/Fallback Actor.png")
        self._performer("fansdb:valid", "Valid Flag", 9, photo=True)
        self._performer("fansdb:url", "Url Flag", 8, photo=True)
        self._performer("fansdb:missing", "Missing Flag", 7, photo=True)
        self._performer("fansdb:zero", "Zero Flag", 6, photo=True)
        self._performer("fansdb:empty", "Empty Flag", 5, photo=True)
        self._performer("fansdb:unsafe", "Unsafe Flag", 4, photo=True)
        self._performer("fansdb:symlink", "Symlink Flag", 3, photo=True)
        self._performer("fansdb:flipped", "Flipped Bad", 2, photo=False)
        self._performer("fansdb:fallback", "Fallback Actor", 1, photo=False)
        self._performer("fansdb:none", "No Rows", 0, photo=False)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["severity"], "info")
        # Missing: 6 flagged rows with unusable entries + flipped false flag with
        # a bad entry + profile without rows.  Valid and fallback entries stay out.
        self.assertEqual(check["count"], 8)
        self.assertIn("unavailable_despite_flag=6", check["note"])
        self.assertIn("non_displayable_entries=1", check["note"])
        self.assertIn("no_artwork=1", check["note"])
        self.assertIn("media_root=ready", check["note"])
        by_name = {item["name"]: item for item in check["details"]}
        self.assertEqual(by_name["Url Flag"]["reason"], "unavailable_despite_flag")
        self.assertEqual(by_name["Flipped Bad"]["reason"], "non_displayable_entries")
        self.assertEqual(by_name["No Rows"]["reason"], "no_artwork")
        self.assertNotIn("Valid Flag", by_name)
        self.assertNotIn("Fallback Actor", by_name)
        self.assertNotIn("performers/", str(check))
        self.assertNotIn(str(self.media), str(check))
        self.assertEqual(local.read_bytes(), b"")

    def test_identity_conflict_is_separate_and_not_truncated_from_count(self):
        self._image("performers/twin.png")
        self._photo("Twin Actor", "performers/twin.png")
        self._performer("stashdb:twin-a", "Twin Actor", 4, photo=True)
        self._performer("stashdb:twin-b", "Twin Actor", 1, photo=False)
        check = _checks(build_report(self.conn, media_root=self.media, limit=1))["missing_photos"]
        self.assertEqual(check["count"], 2)
        self.assertIn("identity_conflict=2", check["note"])
        self.assertEqual(len(check["details"]), 1)
        self.assertEqual(check["details"][0]["reason"], "identity_conflict")

    def test_name_id_with_ambiguous_approved_alias_is_a_conflict(self):
        self._image("performers/alias.png")
        self._photo("Alias Actor", "performers/alias.png")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('synthetic-alias-a','synthetic','a','Alias One',true),"
                "('synthetic-alias-b','synthetic','b','Alias Two',true)"
            )
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
                "VALUES ('synthetic-alias-a','Alias Actor',lower('Alias Actor'),'synthetic',true),"
                "('synthetic-alias-b','Alias Actor',lower('Alias Actor'),'synthetic',true)"
            )
        self._performer("name:Alias Actor", "Alias Actor", 2, photo=True)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["count"], 1)
        self.assertIn("identity_conflict=1", check["note"])

    def test_unmounted_or_empty_media_root_is_reported_as_unverifiable(self):
        self._performer("fansdb:flagged", "Previously Valid", 2, photo=True)
        self._performer("fansdb:unflagged", "Known Missing", 1, photo=False)
        absent = self.media / "not-mounted"
        check = _checks(build_report(self.conn, media_root=absent))["missing_photos"]
        self.assertEqual(check["severity"], "info")
        self.assertIn("media_root=unverified", check["note"])
        self.assertIn("unverifiable=1", check["note"])
        self.assertIn("no_artwork=1", check["note"])
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "Known Missing")

    def test_fallback_file_existence_excludes_profile_from_missing(self):
        self._image("photos/Fallback Only.jpg")
        self._performer("fansdb:fallback", "Fallback Only", 3, photo=False)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["count"], 0)
        self.assertIn("no_artwork=0", check["note"])


class TestStatsFreshness(CatalogAuditCase):
    def test_fresh_snapshot_with_matching_row_count_is_clean(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._meta(hours_old=1, row_count=1)
        check = _checks(build_report(self.conn))["stats_freshness"]
        self.assertEqual(check["count"], 0)

    def test_stale_snapshot_and_row_count_drift_are_reported(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._meta(hours_old=72, row_count=42)
        problems = _checks(build_report(self.conn))["stats_freshness"]["details"]
        reasons = {one["problem"] for one in problems}
        self.assertEqual(reasons, {"snapshot is stale",
                                   "row_count disagrees with the table"})
