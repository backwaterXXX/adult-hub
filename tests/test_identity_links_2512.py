"""Offline synthetic tests for dry-run StashDB/FansDB identity duplicate detection.

No database, no network, no unit data: catalog rows and evidence records are
fabricated fixtures; the loader tests use a recording fake connection.
"""

import json
import unittest

from common.identity_link_loaders import (
    evidence_from_bios,
    evidence_from_journal,
    fetch_all,
    load_identity_snapshot,
)
from common.identity_links import (
    EvidenceRecord,
    analyze_identities,
    conflict_gate_impact,
    linked_pairs,
)
from common.performer_catalog import normalize_name
from common.performer_identity_links import journal_id_claims


def row(row_id, source, name, source_id="", active=True):
    return {"id": row_id, "source": source, "name": name, "source_id": source_id,
            "active": active}


def alias(performer_id, text, approved=True):
    return {"performer_id": performer_id, "alias": text,
            "normalized": normalize_name(text), "approved": approved}


def verdicts(analysis):
    return {(item["left"], item["right"]): (item["verdict"], item["reason"])
            for item in analysis["pairs"]}


def self_named(rows, alias_rows, name):
    for item in rows:
        if item["name"] == name:
            alias_rows.append(alias(item["id"], name))


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    """Minimal duck-typed connection recording every statement it receives."""

    def __init__(self, tables=None, results=None):
        self.tables = set(tables or ())
        self.results = dict(results or {})
        self.queries = []

    def execute(self, sql, params=()):
        self.queries.append(sql)
        if "to_regclass" in sql:
            if params:
                name = str(params[0]).split(".")[-1]
            else:
                import re
                name = re.search(r"to_regclass\('public\.(\w+)'\)", sql).group(1)
            return FakeCursor([(name,)] if name in self.tables else [(None,)])
        for marker, rows in self.results.items():
            if marker in sql:
                return FakeCursor(rows)
        return FakeCursor([])


class IdentityLinkPolicyTests(unittest.TestCase):
    def test_name_twin_alone_abstains(self):
        rows = [row("s1", "stashdb", "Jane Doe"), row("f1", "fansdb", "Jane Doe")]
        analysis = analyze_identities(rows, [])
        self.assertEqual(verdicts(analysis), {("f1", "s1"): ("abstain", "no_independent_evidence")})

    def test_alias_overlap_alone_abstains(self):
        rows = [row("s1", "stashdb", "Alpha One"), row("f1", "fansdb", "Beta Two")]
        aliases = [alias("s1", "Stage Name"), alias("f1", "Stage Name")]
        analysis = analyze_identities(rows, [], aliases)
        self.assertEqual(verdicts(analysis)[("f1", "s1")], ("abstain", "no_independent_evidence"))
        self.assertIn("alias_overlap", analysis["pairs"][0]["classes"])

    def test_operator_decision_links_twin(self):
        rows = [row("s1", "stashdb", "Jane Doe"), row("f1", "fansdb", "Jane Doe")]
        evidence = [EvidenceRecord("operator_decision", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(verdicts(analysis)[("f1", "s1")][0], "link")
        self.assertEqual(analysis["summary"]["verdicts"]["link"], 1)

    def test_face_group_alone_is_support_only(self):
        rows = [row("s1", "stashdb", "Alpha One"), row("f1", "fansdb", "Beta Two")]
        evidence = [EvidenceRecord("face_lookalike_group", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(verdicts(analysis)[("f1", "s1")], ("abstain", "support_only"))

    def test_scene_co_credit_links_rows_with_different_names(self):
        rows = [row("s1", "stashdb", "Alpha One"), row("f1", "fansdb", "Beta Two")]
        evidence = [EvidenceRecord("scene_co_credit", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(verdicts(analysis)[("f1", "s1")], ("link", "linked_by_evidence_only"))

    def test_co_star_conflict_beats_sufficient_evidence(self):
        rows = [row("s1", "stashdb", "Jane Doe"), row("f1", "fansdb", "Jane Doe")]
        evidence = [EvidenceRecord("operator_decision", "s1", "f1"),
                    EvidenceRecord("co_star_credit", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(verdicts(analysis)[("f1", "s1")], ("conflict", "co_star_credit"))

    def test_operator_reversal_conflicts(self):
        rows = [row("s1", "stashdb", "Jane Doe"), row("f1", "fansdb", "Jane Doe")]
        evidence = [EvidenceRecord("operator_reversal", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(verdicts(analysis)[("f1", "s1")], ("conflict", "operator_reversal"))

    def test_ambiguous_binding_vetoes_even_sufficient_evidence(self):
        rows = [row("s1", "stashdb", "Lee Ray"), row("f1", "fansdb", "Lee Ray")]
        evidence = [EvidenceRecord("ambiguous_binding", "s1", "f1"),
                    EvidenceRecord("scene_co_credit", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(verdicts(analysis)[("f1", "s1")], ("abstain", "homonym_ambiguous_binding"))

    def test_many_to_one_abstains_both_pairs(self):
        rows = [row("s1", "stashdb", "Solo One"), row("f1", "fansdb", "Alpha One"),
                row("f2", "fansdb", "Beta Two")]
        evidence = [EvidenceRecord("scene_co_credit", "s1", "f1"),
                    EvidenceRecord("profile_backlink_id", "s1", "f2")]
        analysis = analyze_identities(rows, evidence)
        scored = verdicts(analysis)
        self.assertEqual(scored[("f1", "s1")], ("abstain", "many_to_one"))
        self.assertEqual(scored[("f2", "s1")], ("abstain", "many_to_one"))

    def test_same_provider_evidence_dropped(self):
        rows = [row("s1", "stashdb", "Alpha One"), row("s2", "stashdb", "Beta Two")]
        evidence = [EvidenceRecord("scene_co_credit", "s1", "s2")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(analysis["pairs"], [])
        self.assertEqual(analysis["dropped_evidence"]["same_provider"], 1)

    def test_evidence_for_inactive_row_dropped(self):
        rows = [row("s1", "stashdb", "Alpha One"),
                row("f1", "fansdb", "Beta Two", active=False)]
        evidence = [EvidenceRecord("scene_co_credit", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(analysis["dropped_evidence"]["missing_or_inactive_row"], 1)
        self.assertEqual(analysis["pairs"], [])

    def test_unknown_evidence_kind_dropped(self):
        rows = [row("s1", "stashdb", "Alpha One"), row("f1", "fansdb", "Beta Two")]
        evidence = [EvidenceRecord("horoscope_match", "s1", "f1")]
        analysis = analyze_identities(rows, evidence)
        self.assertEqual(analysis["dropped_evidence"]["unknown_kind"], 1)

    def test_summary_carries_no_unit_identifiers(self):
        rows = [row("s1", "stashdb", "Jane Doe"), row("f1", "fansdb", "Jane Doe")]
        evidence = [EvidenceRecord("operator_decision", "s1", "f1")]
        summary = analyze_identities(rows, evidence)["summary"]
        text = repr(summary)
        self.assertNotIn("Jane", text)
        self.assertNotIn("s1", text)


class GateImpactTests(unittest.TestCase):
    def twin_fixture(self):
        rows = [row("s1", "stashdb", "Jane Doe", "uuid-1"),
                row("f1", "fansdb", "Jane Doe", "9001")]
        aliases = [alias("s1", "Jane Doe"), alias("f1", "Jane Doe")]
        return rows, aliases

    def test_linked_twin_explains_conflicts_and_flips_pass(self):
        rows, aliases = self.twin_fixture()
        analysis = analyze_identities(rows, [EvidenceRecord("operator_decision", "s1", "f1")],
                                      aliases)
        impact = conflict_gate_impact(["f1"], rows, aliases, {},
                                      linked_pairs(analysis["pairs"]), analysis["pairs"])
        self.assertEqual(impact["blocked_before"], 1)
        self.assertEqual(impact["blocked_after"], 0)
        self.assertEqual(impact["explained_conflict_targets"], 1)
        self.assertEqual(impact["would_pass_after"], 1)
        self.assertEqual(impact["name_conflicts_explained"], 1)
        self.assertEqual(impact["alias_conflicts_explained"], 1)

    def test_unverified_twin_still_blocks(self):
        rows, aliases = self.twin_fixture()
        analysis = analyze_identities(rows, [], aliases)
        impact = conflict_gate_impact(["f1"], rows, aliases, {},
                                      linked_pairs(analysis["pairs"]), analysis["pairs"])
        self.assertEqual(impact["blocked_before"], 1)
        self.assertEqual(impact["blocked_after"], 1)
        self.assertEqual(impact["explained_conflict_targets"], 0)
        self.assertEqual(impact["still_blocked_by_unverified_name_duplicate"], 1)

    def test_linked_twin_plus_unlinked_alias_keeps_blocking(self):
        rows, aliases = self.twin_fixture()
        rows.append(row("s2", "stashdb", "Different Person"))
        aliases.extend([alias("f1", "Club Act"), alias("s2", "Club Act")])
        analysis = analyze_identities(rows, [EvidenceRecord("operator_decision", "s1", "f1")],
                                      aliases)
        impact = conflict_gate_impact(["f1"], rows, aliases, {},
                                      linked_pairs(analysis["pairs"]), analysis["pairs"])
        self.assertEqual(impact["blocked_before"], 1)
        self.assertEqual(impact["blocked_after"], 1)
        self.assertEqual(impact["name_conflicts_explained"], 1)
        self.assertEqual(impact["alias_conflicts_explained"], 1)
        self.assertEqual(impact["still_blocked_by_unverified_alias_overlap"], 1)

    def test_out_of_scope_conflict_counts_as_true_ambiguity(self):
        rows, aliases = self.twin_fixture()
        rows.append(row("p1", "pbc", "Totally Other"))
        aliases.extend([alias("f1", "Club Act"), alias("p1", "Club Act")])
        analysis = analyze_identities(rows, [], aliases)
        impact = conflict_gate_impact(["f1"], rows, aliases, {},
                                      linked_pairs(analysis["pairs"]), analysis["pairs"])
        self.assertEqual(impact["blocked_after"], 1)
        self.assertEqual(impact["still_blocked_by_unverified_name_duplicate"], 1)
        self.assertEqual(impact["still_blocked_by_true_ambiguity"], 1)

    def test_inactive_target_is_unavailable(self):
        rows, aliases = self.twin_fixture()
        impact = conflict_gate_impact(["ghost"], rows, aliases, {}, frozenset())
        self.assertEqual(impact["targets_unavailable"], 1)
        self.assertEqual(impact["blocked_before"], 0)

    def test_clean_target_counts_as_passing(self):
        rows = [row("s1", "stashdb", "Alpha One"), row("f1", "fansdb", "Beta Two")]
        impact = conflict_gate_impact(["f1"], rows, [], {}, frozenset())
        self.assertEqual(impact["would_pass_before"], 1)
        self.assertEqual(impact["blocked_before"], 0)


class LoaderTests(unittest.TestCase):
    def test_fetch_all_rejects_non_select(self):
        conn = FakeConn(results={"UPDATE": []})
        with self.assertRaises(ValueError):
            fetch_all(conn, "UPDATE performer_catalog SET name = 'x'")

    def test_fetch_all_accepts_select_and_with(self):
        conn = FakeConn(results={"FROM performer_catalog": []})
        self.assertEqual(fetch_all(conn, "SELECT id FROM performer_catalog"), [])
        self.assertEqual(fetch_all(conn, "WITH x AS (SELECT 1) SELECT * FROM x"), [])

    def test_journal_unique_pair_becomes_operator_decision(self):
        rows = [row("s1", "stashdb", "Mary Jane"), row("f1", "fansdb", "Mary-Jane")]
        evidence, stats = evidence_from_journal(
            [{"alias": "Mary-Jane", "canonical": "Mary Jane", "undone": False}], rows)
        self.assertEqual([(e.kind, e.pair_key()) for e in evidence],
                         [("operator_decision", ("f1", "s1"))])
        self.assertEqual(stats["confirmed"], 1)

    def test_journal_multi_side_becomes_ambiguous_binding(self):
        """Attribution is per pair, so both homonym pairs are vetoed - not counted once."""
        rows = [row("s1", "stashdb", "Lee Ray"), row("s2", "stashdb", "Lee Ray"),
                row("f1", "fansdb", "Ray Lee")]
        evidence, stats = evidence_from_journal(
            [{"alias": "Ray Lee", "canonical": "Lee Ray", "undone": False}], rows)
        self.assertEqual({e.kind for e in evidence}, {"ambiguous_binding"})
        self.assertEqual(sorted(e.pair_key() for e in evidence),
                         [("f1", "s1"), ("f1", "s2")])
        self.assertEqual(stats["ambiguous_bindings"], 2)
        self.assertEqual(stats["confirmed"], 0)

    def test_journal_unique_direction_survives_the_other_direction(self):
        """The pair a unique reading produced is not demoted by an ambiguous one.

        The reverse of the bug this replaced: one flag for the whole entry let the
        unambiguous reading confirm the pairs the other reading produced as homonyms.
        Each pair now carries its own verdict.
        """
        rows = [row("s1", "stashdb", "Alpha One"), row("f1", "fansdb", "Beta Two"),
                row("f2", "fansdb", "Alpha One"), row("f3", "fansdb", "Alpha One"),
                row("s2", "stashdb", "Beta Two")]
        evidence, stats = evidence_from_journal(
            [{"alias": "Alpha One", "canonical": "Beta Two", "undone": False}], rows)
        self.assertEqual([(e.kind, e.pair_key()) for e in evidence],
                         [("operator_decision", ("f1", "s1")),
                          ("ambiguous_binding", ("f2", "s2")),
                          ("ambiguous_binding", ("f3", "s2"))])
        self.assertEqual((stats["confirmed"], stats["ambiguous_bindings"]), (1, 2))

    def test_journal_payload_ids_bind_without_consulting_names(self):
        """A merge recorded with its two catalogue rows is bound by those rows.

        The spellings here are homonyms on both sides, so a name-bound reading could
        not confirm anything - and it must not veto the pair the operator actually
        merged, nor invent the pair the spellings happen to suggest.
        """
        rows = [row("stashdb:s1", "stashdb", "Lee Ray", "s1"),
                row("stashdb:s2", "stashdb", "Lee Ray", "s2"),
                row("fansdb:f1", "fansdb", "Ray Lee", "f1"),
                row("fansdb:f2", "fansdb", "Ray Lee", "f2")]
        payload = {"pairs": [{"alias": "Ray Lee", "canonical": "Lee Ray",
                              "alias_id": "fansdb:f2", "canonical_id": "stashdb:s1"}]}
        evidence, stats = evidence_from_journal(
            [{"alias": "Ray Lee", "canonical": "Lee Ray", "undone": False,
              "payload": payload}], rows)
        self.assertEqual([(e.kind, e.pair_key()) for e in evidence],
                         [("operator_decision", ("fansdb:f2", "stashdb:s1"))])
        self.assertEqual((stats["confirmed"], stats["ambiguous_bindings"],
                          stats["id_bound"]), (1, 0, 1))
        collected, collected_stats = journal_id_claims(
            FakeConn(tables={"performer_merge_journal"},
                     results={"FROM performer_merge_journal":
                              [("m-1", json.dumps(payload), None)]}),
            {r["id"]: r for r in rows})
        self.assertEqual([(c["left_id"], c["right_id"], c["evidence_kind"])
                          for c in collected],
                         [("fansdb:f2", "stashdb:s1", "operator_decision")])
        self.assertEqual(collected_stats["id_bound"], 1)

    def test_journal_payload_is_not_an_id_claim_without_ids(self):
        """A name-only payload stays name-bound: no ids, no id-level link."""
        rows = [row("stashdb:s1", "stashdb", "Lee Ray", "s1"),
                row("fansdb:f1", "fansdb", "Ray Lee", "f1")]
        collected, stats = journal_id_claims(
            FakeConn(tables={"performer_merge_journal"},
                     results={"FROM performer_merge_journal":
                              [("m-1", {"pairs": [{"alias": "Ray Lee",
                                                   "canonical": "Lee Ray"}]}, None)]}),
            {r["id"]: r for r in rows})
        self.assertEqual(collected, [])
        self.assertEqual(stats["name_only"], 1)

    def test_journal_undone_unique_pair_becomes_reversal(self):
        rows = [row("s1", "stashdb", "Mary Jane"), row("f1", "fansdb", "Mary-Jane")]
        evidence, stats = evidence_from_journal(
            [{"alias": "Mary-Jane", "canonical": "Mary Jane", "undone": True}], rows)
        self.assertEqual({e.kind for e in evidence}, {"operator_reversal"})
        self.assertEqual(stats["reversed"], 1)

    def test_bio_url_binding_is_name_joined_support(self):
        rows = [row("s1", "stashdb", "Mary Jane", "aaaa1111-2222-3333-4444-555566667777"),
                row("f1", "fansdb", "Mary Jane")]
        bios = [{"name": "Mary Jane",
                 "stashdb_url": "https://stashdb.com/performers/aaaa1111-2222-3333-4444-555566667777",
                 "pbc_url": ""}]
        evidence = evidence_from_bios(bios, rows)
        self.assertEqual([(e.kind, e.pair_key()) for e in evidence],
                         [("profile_backlink_name_joined", ("f1", "s1"))])

    def test_snapshot_end_to_end_reads_only_selects(self):
        rows = [
            ("s1", "stashdb", "u-1", "Mary Jane", True),
            ("f1", "fansdb", "9", "Mary-Jane", True),
        ]
        conn = FakeConn(
            tables={"performer_merge_journal", "performer_aliases", "performer_bios",
                    "performer_lookalike_exclusions"},
            results={
                "FROM performer_catalog_aliases": [("s1", "Mary Jane", "maryjane"),
                                                   ("f1", "Mary-Jane", "maryjane")],
                "FROM performer_catalog": rows,
                "FROM performer_merge_journal": [("Mary-Jane", "Mary Jane", None, None)],
                "FROM performer_bios": [],
                "FROM performer_lookalike_exclusions": [],
                "FROM performer_aliases": [],
                "video_face_decisions": [],
            },
        )
        snapshot = load_identity_snapshot(conn)
        analysis = analyze_identities(snapshot["rows"], snapshot["evidence"],
                                      snapshot["alias_rows"])
        self.assertEqual(verdicts(analysis)[("f1", "s1")][0], "link")
        impact = conflict_gate_impact(["f1"], snapshot["rows"], snapshot["alias_rows"],
                                      snapshot["alias_map"], linked_pairs(analysis["pairs"]),
                                      analysis["pairs"])
        self.assertEqual(impact["explained_conflict_targets"], 1)
        for sql in conn.queries:
            stripped = sql.strip().lower()
            self.assertTrue(stripped.startswith("select"), sql)


if __name__ == "__main__":
    unittest.main()
