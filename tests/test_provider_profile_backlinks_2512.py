"""Offline synthetic tests for public profile backlink acquisition.

No database, no network, no unit data: the provider clients are replaced by
recording stubs, catalogue rows are fabricated fixtures, and the CLI tests drive a
fake connection that only answers the statements the read-only loaders issue.
"""

import contextlib
import io
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path

from common.identity_link_loaders import evidence_from_bios
from common.identity_links import SUFFICIENT_KINDS
from common.performer_identity_links import (
    POLARITY_CONTRADICTS,
    POLARITY_SUPPORTS,
    record_assertions,
    validate_assertion,
)
from common.provider_profile_backlinks import (
    CLASS_CONFLICT,
    CLASS_INCOMPLETE,
    CLASS_MANY_TO_ONE,
    CLASS_MUTUAL,
    CLASS_NO_EVIDENCE,
    CLASS_ONE_SIDED,
    CLASS_UNREADABLE,
    DEFAULT_MAX_ATTEMPTS,
    ORIGIN_TABLE,
    PROFILE_HOST_PROVIDERS,
    TRUSTED_ENDPOINTS,
    ProviderClient,
    ProfileAcquirer,
    RequestBudget,
    collect_profile_evidence,
    cross_provider_candidate_pairs,
    default_clients,
    index_rows_by_native_id,
    parse_references,
)
from sync import fansdb, stashdb
from sync.provider_common import normalize_provider_uuid, profile_read_result

ID_A = "11111111-1111-1111-1111-111111111111"   # stashdb row
ID_B = "22222222-2222-2222-2222-222222222222"   # fansdb row
ID_C = "33333333-3333-3333-3333-333333333333"   # another stashdb row
ID_D = "44444444-4444-4444-4444-444444444444"   # a second fansdb row
ROW_A, ROW_B, ROW_C = f"stashdb:{ID_A}", f"fansdb:{ID_B}", f"stashdb:{ID_C}"
ROW_D = f"fansdb:{ID_D}"


def row(row_id, source_id, name="Ann Aa"):
    return {"id": row_id, "source": row_id.split(":", 1)[0], "source_id": source_id,
            "name": name, "active": True}


def rows_fixture():
    return [row(ROW_A, ID_A), row(ROW_B, ID_B), row(ROW_C, ID_C)]


def url(provider, source_id):
    host = f"{provider}.cc" if provider == "fansdb" else "stashdb.org"
    return f"https://{host}/performers/{source_id}"


def profile(source_id, urls=()):
    return {"found": True, "source_id": source_id,
            "urls": [{"url": item} for item in urls]}


def side(item, row_id):
    """The reading of one specific row in a pair, whichever slot it landed in."""
    return item.left if item.left.row_id == row_id else item.right


ABSENT = {"found": False, "source_id": "", "urls": [], "error": ""}


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept += seconds
        self.now += seconds


def acquirer_with(profiles, *, calls=None, max_attempts=20, endpoint_overrides=None,
                  fetch=None):
    """An acquirer whose "provider" is a dict, recording every outbound attempt."""
    log = calls if calls is not None else []
    clock = FakeClock()

    def fetcher(provider):
        def read(source_id):
            log.append((provider, source_id))
            if fetch is not None:
                return fetch(provider, source_id)
            return profiles.get((provider, source_id), ABSENT)
        return read

    def endpoint(provider):
        return (endpoint_overrides or {}).get(provider, TRUSTED_ENDPOINTS[provider])

    clients = {name: ProviderClient(name, (lambda p=name: endpoint(p)), fetcher(name))
               for name in TRUSTED_ENDPOINTS}
    budget = RequestBudget(max_attempts=max_attempts, min_interval_seconds=1.5,
                           clock=clock, sleeper=clock.sleep)
    return ProfileAcquirer(clients=clients, budget=budget), log, clock


def run_acquisition(profiles, pairs=None, rows=None, **kwargs):
    acq, calls, _clock = acquirer_with(profiles, **kwargs)
    selected = pairs if pairs is not None else [(ROW_B, ROW_A)]
    return collect_profile_evidence(rows if rows is not None else rows_fixture(),
                                    selected, acquirer=acq), calls


class ReferenceParsing(unittest.TestCase):
    def test_allowed_hosts_are_the_two_providers_only(self):
        self.assertEqual(set(PROFILE_HOST_PROVIDERS.values()), {"stashdb", "fansdb"})
        self.assertEqual(set(TRUSTED_ENDPOINTS), {"stashdb", "fansdb"})

    def test_canonical_uuid_shape_only(self):
        self.assertEqual(normalize_provider_uuid(ID_A.upper()), ID_A)
        for rejected in ("", "  ", ID_A.replace("-", ""), "{" + ID_A + "}",
                         "urn:uuid:" + ID_A, ID_A + "/../../etc", ID_A[:30]):
            self.assertEqual(normalize_provider_uuid(rejected), "", rejected)

    def test_accepts_exactly_the_profile_reference(self):
        refs, rejected = parse_references([
            {"url": url("fansdb", ID_B), "type": "other"},
            {"url": url("stashdb", ID_C), "type": "other"},
        ])
        self.assertEqual([(r.provider, r.source_id) for r in refs],
                         [("fansdb", ID_B), ("stashdb", ID_C)])
        self.assertEqual(rejected, 0)

    def test_rejects_every_url_that_is_not_an_exact_profile_path(self):
        cases = [
            f"http://stashdb.org/performers/{ID_A}",           # not https
            f"https://evil.example/performers/{ID_A}",          # untrusted host
            f"https://stashdb.org@evil.example/performers/{ID_A}",
            f"https://evil.example/?x=https://stashdb.org/performers/{ID_A}",
            f"https://stashdb.org:8443/performers/{ID_A}",      # port
            f"https://stashdb.org/performers/{ID_A}?v=1",       # query
            f"https://stashdb.org/performers/{ID_A}#frag",      # fragment
            f"https://stashdb.org/performer/{ID_A}",            # wrong path segment
            f"https://stashdb.org/performers/{ID_A}/",          # trailing segment
            "https://stashdb.org/performers/not-a-uuid",
            f"https://stashdb.org/performers/{ID_A.replace('-', '')}",
            f"https://theporndb.com/performers/{ID_A}",         # out of scope provider
            "https://stashdb.org/performers/" + ID_A + "x" * 4000,
            "", None, 12, {"url": None}, {"type": "other"},
        ]
        refs, rejected = parse_references(cases)
        self.assertEqual(refs, [])
        self.assertEqual(rejected, len(cases))

    def test_duplicate_references_count_once(self):
        refs, _rejected = parse_references([{"url": url("fansdb", ID_B)},
                                            {"url": url("fansdb", ID_B)}])
        self.assertEqual(len(refs), 1)

    def test_a_rejected_url_is_counted_but_changes_nothing(self):
        result, calls = run_acquisition({
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B),
                                              f"https://evil.example/performers/{ID_D}",
                                              f"http://fansdb.cc/performers/{ID_D}"]),
            ("fansdb", ID_B): ABSENT,
        })
        self.assertEqual(result["classes"], {CLASS_ONE_SIDED: 1})
        self.assertEqual(side(result["items"][0], ROW_A).asserted_known, (ROW_B,))
        self.assertEqual(result["stats"]["acquisition"]["requests"]["rejected_urls"], 2)
        self.assertEqual(calls, [("fansdb", ID_B), ("stashdb", ID_A)],
                         "an untrusted url in a payload must never be fetched")


class BudgetCacheAndTrust(unittest.TestCase):
    def test_attempt_budget_is_spent_before_the_request(self):
        clock = FakeClock()
        plain = RequestBudget(max_attempts=2, min_interval_seconds=0,
                              clock=clock, sleeper=clock.sleep)
        self.assertEqual(plain.authorize(), "")
        self.assertEqual(plain.authorize(), "")
        self.assertEqual(plain.authorize(), "attempt_budget_exhausted")
        self.assertEqual(plain.refused, 1)

        calls = []
        acquirer = ProfileAcquirer(clients={name: ProviderClient(
            name, (lambda p=name: TRUSTED_ENDPOINTS[p]),
            (lambda source_id, _p=name: calls.append((_p, source_id)) or ABSENT))
            for name in TRUSTED_ENDPOINTS},
            budget=RequestBudget(max_attempts=2, min_interval_seconds=0,
                                 clock=clock, sleeper=clock.sleep))
        self.assertEqual(acquirer.snapshot("stashdb", ID_A).error, "")
        self.assertEqual(acquirer.snapshot("stashdb", ID_C).error, "")
        stop = acquirer.snapshot("stashdb", ID_D)
        self.assertTrue(stop.error.startswith("budget:attempt_budget_exhausted"))
        self.assertFalse(stop.requested, "an exhausted budget must not send anything")
        self.assertEqual(len(calls), 2)

    def test_an_exhausted_budget_leaves_pairs_unjudged_not_empty(self):
        result, calls = run_acquisition({}, max_attempts=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["classes"], {CLASS_INCOMPLETE: 1})
        self.assertEqual(result["assertions"], [])
        self.assertEqual(result["stats"]["acquisition"]["requests"]["budget_exhausted"], 1)

    def test_the_default_budget_is_bounded_and_shared(self):
        self.assertLessEqual(DEFAULT_MAX_ATTEMPTS, 40)
        self.assertEqual(RequestBudget().max_attempts, DEFAULT_MAX_ATTEMPTS)
        self.assertEqual(RequestBudget(max_attempts=-5).max_attempts, 0)

    def test_spacing_is_enforced_between_attempts(self):
        clock = FakeClock()
        budget = RequestBudget(max_attempts=3, min_interval_seconds=1.5,
                               clock=clock, sleeper=clock.sleep)
        for _ in range(3):
            self.assertEqual(budget.authorize(), "")
        self.assertAlmostEqual(clock.slept, 3.0)
        self.assertEqual(budget.summary()["waited_seconds"], 3.0)

    def test_each_profile_is_read_once_per_run(self):
        acq, calls, _clock = acquirer_with({("stashdb", ID_A): profile(ID_A)})
        first = acq.snapshot("stashdb", ID_A)
        second = acq.snapshot("stashdb", ID_A.upper())
        self.assertEqual(first, second)
        self.assertEqual(calls, [("stashdb", ID_A)])
        self.assertEqual(acq.summary()["requests"]["cache_hits"], 1)

    def test_a_profile_shared_by_two_pairs_is_still_read_once(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("stashdb", ID_C): profile(ID_C, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        }
        _result, calls = run_acquisition(profiles, pairs=[(ROW_A, ROW_B), (ROW_C, ROW_B)])
        self.assertEqual(len(calls), 3, calls)

    def test_untrusted_endpoint_sends_nothing(self):
        acq, calls, _clock = acquirer_with({}, endpoint_overrides={"stashdb": "https://evil"})
        snapshot = acq.snapshot("stashdb", ID_A)
        self.assertEqual(snapshot.error, "untrusted_endpoint")
        self.assertFalse(snapshot.requested)
        self.assertEqual(calls, [])

    def test_a_near_miss_on_the_provider_host_is_not_trusted_either(self):
        for provider, endpoint in (("fansdb", "https://fansdb.cc"),
                                   ("fansdb", "https://fansdb.cc/GraphQL"),
                                   ("stashdb", "https://stashdb.org.evil/graphql")):
            acq, calls, _clock = acquirer_with({}, endpoint_overrides={provider: endpoint})
            self.assertEqual(acq.snapshot(provider, ID_A).error, "untrusted_endpoint", endpoint)
            self.assertEqual(calls, [], endpoint)

    def test_default_clients_point_at_the_fixed_endpoints(self):
        clients = default_clients()
        self.assertEqual(set(clients), set(TRUSTED_ENDPOINTS))
        for provider, client in clients.items():
            self.assertEqual(client.endpoint(), TRUSTED_ENDPOINTS[provider])

    def test_unknown_provider_and_bad_id_never_request(self):
        acq, calls, _clock = acquirer_with({})
        self.assertEqual(acq.snapshot("theporndb", ID_A).error, "unknown_provider")
        self.assertEqual(acq.snapshot("stashdb", "nope").error, "invalid_source_id")
        self.assertEqual(acq.snapshot("stashdb", "").error, "invalid_source_id")
        self.assertEqual(calls, [])

    def test_no_client_for_a_provider_fails_closed(self):
        acquirer = ProfileAcquirer(clients={}, budget=RequestBudget(max_attempts=5))
        self.assertEqual(acquirer.snapshot("stashdb", ID_A).error, "no_client")

    def test_raising_client_fails_closed_without_aborting_the_run(self):
        def boom(provider, source_id):
            raise RuntimeError("socket closed")
        acq, _calls, _clock = acquirer_with({}, fetch=boom)
        snapshot = acq.snapshot("stashdb", ID_A)
        self.assertEqual(snapshot.error, "request_failed:RuntimeError")
        self.assertTrue(snapshot.requested)

    def test_mismatched_or_unshapen_payload_is_an_error_not_an_absent_profile(self):
        cases = [
            ({("stashdb", ID_A): profile(ID_C)}, "identity_mismatch"),
            ({("stashdb", ID_A): {"found": True, "source_id": ID_A, "urls": "https://x"}},
             "unusable_urls"),
            ({("stashdb", ID_A): "junk"}, "unusable_payload"),
            ({("stashdb", ID_A): {"found": False, "source_id": "", "urls": [],
                                  "error": "graphql_errors"}}, "graphql_errors"),
            ({("stashdb", ID_A): {"found": False, "source_id": "", "urls": [],
                                  "error": "no_api_token"}}, "no_api_token"),
        ]
        for profiles, expected in cases:
            acq, _calls, _clock = acquirer_with(profiles)
            snapshot = acq.snapshot("stashdb", ID_A)
            self.assertEqual(snapshot.error, expected, profiles)
            self.assertFalse(snapshot.found)
            self.assertEqual(snapshot.references, ())

    def test_absent_profile_is_readable_evidence_of_nothing(self):
        acq, _calls, _clock = acquirer_with({})
        snapshot = acq.snapshot("stashdb", ID_A)
        self.assertEqual(snapshot.error, "")
        self.assertFalse(snapshot.found)
        self.assertTrue(snapshot.requested)


class Classification(unittest.TestCase):
    def test_mutual_confirmation_needs_both_sides(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): profile(ID_B, [url("stashdb", ID_A)]),
        }
        result, calls = run_acquisition(profiles)
        self.assertEqual(result["classes"], {CLASS_MUTUAL: 1})
        self.assertEqual(result["items"][0].classification["confirming_sides"], 2)
        self.assertEqual(result["stats"]["mutual_pairs"], 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual([a["polarity"] for a in result["assertions"]],
                         [POLARITY_SUPPORTS])

    def test_one_sided_assertion_is_labelled_as_such(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        }
        result, _calls = run_acquisition(profiles)
        self.assertEqual(result["classes"], {CLASS_ONE_SIDED: 1})
        self.assertEqual(result["items"][0].classification["confirming_sides"], 1)
        self.assertEqual(result["items"][0].classification["flags"],
                         ["peer_profile_absent"])
        self.assertIn("proposed - not a confirmed record", result["assertions"][0]["note"])

    def test_one_sided_with_an_unreadable_peer_is_flagged_unreadable(self):
        profiles = {("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)])}
        result, _calls = run_acquisition(
            profiles, fetch=lambda p, s: profiles.get((p, s),
                                                     {"found": False, "source_id": "",
                                                      "urls": [], "error": "request_failed"}))
        self.assertEqual(result["classes"], {CLASS_ONE_SIDED: 1})
        self.assertEqual(result["items"][0].classification["flags"],
                         ["peer_profile_unreadable"])

    def test_a_same_provider_reference_says_nothing_about_the_pair(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("stashdb", ID_C)]),
            ("fansdb", ID_B): ABSENT,
        }
        result, _calls = run_acquisition(profiles)
        self.assertEqual(result["classes"], {CLASS_NO_EVIDENCE: 1})
        self.assertEqual(side(result["items"][0], ROW_A).same_provider_refs, 1)
        self.assertEqual(result["assertions"], [])

    def test_an_unbound_peer_id_contradicts_the_pair_and_stays_flagged(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_D)]),
            ("fansdb", ID_B): ABSENT,
        }
        result, _calls = run_acquisition(profiles)
        item = result["items"][0]
        asserting = side(item, ROW_A)
        self.assertEqual(asserting.asserted_known, ())
        self.assertEqual(asserting.unbound_refs, 1)
        self.assertEqual(result["classes"], {CLASS_CONFLICT: 1})
        self.assertFalse(item.classification["supports"])
        self.assertTrue(item.classification["contradicts"])
        self.assertIn("unbound_assertion", item.classification["flags"])
        self.assertEqual([a["polarity"] for a in result["assertions"]],
                         [POLARITY_CONTRADICTS])

    def test_a_side_naming_another_known_row_contradicts_the_pair(self):
        rows = rows_fixture() + [row(ROW_D, ID_D, "Bea Bb")]
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_D)]),
            ("fansdb", ID_B): ABSENT,
        }
        result, _calls = run_acquisition(profiles, rows=rows)
        self.assertEqual(result["classes"], {CLASS_CONFLICT: 1})
        self.assertFalse(result["items"][0].classification["supports"])
        self.assertEqual([a["polarity"] for a in result["assertions"]],
                         [POLARITY_CONTRADICTS])
        self.assertEqual(result["assertions"][0]["origin_table"], ORIGIN_TABLE)

    def test_a_side_naming_two_known_rows_loses_the_positive_claim(self):
        rows = rows_fixture() + [row(ROW_D, ID_D)]
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B), url("fansdb", ID_D)]),
            ("fansdb", ID_B): ABSENT,
        }
        result, _calls = run_acquisition(profiles, rows=rows)
        item = result["items"][0]
        self.assertEqual(result["classes"], {CLASS_MANY_TO_ONE: 1})
        self.assertIn("assertion_wider_than_one_pair", item.classification["flags"])
        self.assertFalse(item.classification["supports"])
        self.assertTrue(item.classification["contradicts"], "the stray id still disputes")
        self.assertEqual([a["polarity"] for a in result["assertions"]],
                         [POLARITY_CONTRADICTS])

    def test_supporting_and_contradicting_sides_are_both_recorded(self):
        rows = rows_fixture() + [row(ROW_D, ID_D)]
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_D)]),
            ("fansdb", ID_B): profile(ID_B, [url("stashdb", ID_A)]),
        }
        result, _calls = run_acquisition(profiles, rows=rows)
        item = result["items"][0]
        self.assertEqual(item.classification["class"], CLASS_CONFLICT)
        self.assertTrue(item.classification["supports"])
        self.assertIn("mixed_supporting_and_contradicting", item.classification["flags"])
        self.assertEqual(sorted(a["polarity"] for a in result["assertions"]),
                         [POLARITY_CONTRADICTS, POLARITY_SUPPORTS])

    def test_many_to_one_shape_is_demoted_instead_of_linked(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("stashdb", ID_C): profile(ID_C, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        }
        result, _calls = run_acquisition(profiles, pairs=[(ROW_B, ROW_A), (ROW_B, ROW_C)])
        self.assertEqual(result["classes"], {CLASS_MANY_TO_ONE: 2})
        self.assertEqual(result["stats"]["many_to_one_pairs"], 2)
        self.assertEqual(result["stats"]["positive_pairs"], 0)
        self.assertEqual(result["assertions"], [])
        self.assertIn("wide_positive_shape", result["items"][0].classification["flags"])

    def test_mutual_pairs_on_both_sides_stay_positive(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("stashdb", ID_C): profile(ID_C, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): profile(ID_B, [url("stashdb", ID_A), url("stashdb", ID_C)]),
        }
        result, _calls = run_acquisition(profiles, pairs=[(ROW_B, ROW_A), (ROW_B, ROW_C)])
        self.assertEqual(result["classes"], {CLASS_MANY_TO_ONE: 2})

    def test_unreadable_both_sides_is_not_no_evidence(self):
        broken = {"found": False, "source_id": "", "urls": [], "error": "graphql_errors"}
        result, calls = run_acquisition({}, fetch=lambda p, s: broken)
        self.assertEqual(result["classes"], {CLASS_UNREADABLE: 1})
        self.assertEqual(result["items"][0].classification["flags"], ["both_sides_unreadable"])
        self.assertEqual(result["assertions"], [])
        self.assertEqual(len(calls), 2)

    def test_incomplete_when_only_one_side_could_be_read(self):
        result, _calls = run_acquisition(
            {}, fetch=lambda p, s: (profile(s) if p == "stashdb" else
                                    {"found": False, "source_id": "", "urls": [],
                                     "error": "no_api_token"}))
        self.assertEqual(result["classes"], {CLASS_INCOMPLETE: 1})
        self.assertEqual(result["stats"]["incomplete_pairs"], 1)
        self.assertEqual(result["assertions"], [])

    def test_row_without_native_id_is_never_queried(self):
        rows = [{"id": "stashdb:x", "source": "stashdb", "source_id": "", "name": "Ann",
                 "active": True}, row(ROW_B, ID_B)]
        result, calls = run_acquisition({}, rows=rows, pairs=[("stashdb:x", ROW_B)])
        self.assertEqual(result["classes"], {CLASS_INCOMPLETE: 1})
        self.assertEqual(len(calls), 1, "only the row with an id may be read")
        self.assertEqual(calls, [("fansdb", ID_B)])

    def test_candidate_pairs_are_cross_provider_only_and_deduplicated(self):
        pairs = cross_provider_candidate_pairs(rows_fixture(), [
            {"left": ROW_A, "right": ROW_B},
            {"left": ROW_B, "right": ROW_A},
            {"left": ROW_A, "right": ROW_C},          # same provider
            {"left": ROW_A, "right": "theporndb:x"},  # out of scope row
            {"left": ROW_A, "right": ROW_A},          # self pair
            {"left": "", "right": ROW_B},
        ])
        self.assertEqual(pairs, [(ROW_B, ROW_A)])

    def test_native_id_index_skips_rows_it_cannot_key(self):
        known, stats = index_rows_by_native_id([
            row(ROW_A, ID_A), row(ROW_B, ID_B),
            {"id": "stashdb:sideways", "source": "stashdb", "source_id": ""},
            {"id": "theporndb:9", "source": "theporndb", "source_id": ID_C},
            row("stashdb:dupe", ID_A),
        ])
        self.assertEqual(known, {(("stashdb", ID_A)): ROW_A, ("fansdb", ID_B): ROW_B})
        self.assertEqual(stats["missing_native_id"], 1)
        self.assertEqual(stats["other_provider"], 1)
        self.assertEqual(stats["duplicate_native_id"], 1)

    def test_unknown_and_same_provider_pairs_are_skipped_before_any_read(self):
        calls = []
        acq, _log, _clock = acquirer_with({}, calls=calls)
        result = collect_profile_evidence(rows_fixture(), [
            (ROW_A, ROW_C), (ROW_A, "theporndb:9"), (ROW_A, ROW_A), (ROW_A, ROW_B)],
            acquirer=acq)
        self.assertEqual(result["stats"]["skipped"]["same_provider"], 1)
        self.assertEqual(result["stats"]["skipped"]["unknown_row"], 2)
        self.assertEqual(result["stats"]["candidate_pairs"], 1)
        self.assertEqual(len(calls), 2)


class AssertionContract(unittest.TestCase):
    def test_assertions_enter_the_existing_path_as_proposed(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): profile(ID_B, [url("stashdb", ID_A)]),
        }
        result, _calls = run_acquisition(profiles)
        assertions = result["assertions"]
        self.assertEqual(len(assertions), 1)
        for assertion in assertions:
            self.assertEqual(assertion["status"], "proposed")
            self.assertEqual(assertion["evidence_kind"], "profile_backlink_id")
            self.assertEqual(validate_assertion(assertion), (ROW_B, ROW_A))
            self.assertEqual(len(assertion["assertion_sha256"]), 64)
            self.assertTrue(assertion["origin_key"].startswith("profile:"))
            self.assertNotIn("http", json.dumps(assertion))

    def test_one_sided_and_mutual_assertions_are_distinguishable_by_note(self):
        one_sided, _ = run_acquisition({("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
                                        ("fansdb", ID_B): ABSENT})
        mutual, _ = run_acquisition({
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): profile(ID_B, [url("stashdb", ID_A)])})
        self.assertIn("one_sided (1/2 confirming sides", one_sided["assertions"][0]["note"])
        self.assertIn("mutual (2/2 confirming sides", mutual["assertions"][0]["note"])
        self.assertNotEqual(one_sided["assertions"][0]["assertion_sha256"],
                            mutual["assertions"][0]["assertion_sha256"])

    def test_record_assertions_proposes_and_writes_nothing_in_dry_run(self):
        result, _calls = run_acquisition({
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        })

        class DryConn:
            def execute(self, sql, params=()):
                return type("R", (), {"fetchone": lambda self: None,
                                      "fetchall": lambda self: []})()

        stats = record_assertions(DryConn(), result["assertions"], actor="operator",
                                  dry_run=True)
        self.assertEqual(stats["seen"], 1)
        self.assertEqual(stats["proposed"], 1)
        self.assertEqual(stats["invalid"], 0)
        self.assertEqual(stats["written"], 0)
        self.assertEqual(stats["confirmed"], 0)

    def test_recording_never_confirms_a_one_sided_claim(self):
        result, _calls = run_acquisition({
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)])})
        with self.assertRaises(ValueError):
            record_assertions(object(), result["assertions"], actor="operator",
                              dry_run=True, confirm=True)

    def test_run_is_reproducible(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        }
        first, _calls = run_acquisition(profiles)
        second, _calls = run_acquisition(profiles)
        self.assertEqual([json.dumps(a, sort_keys=True) for a in first["assertions"]],
                         [json.dumps(a, sort_keys=True) for a in second["assertions"]])
        self.assertEqual(first["classes"], second["classes"])


class ProviderClientReads(unittest.TestCase):
    """The official clients must select id+urls, from the fixed endpoint, no redirects."""

    def setUp(self):
        for client in (stashdb, fansdb):
            self.patch(client, "wait_for_host_slot", lambda *a, **k: 0.0)

    def patch(self, client, name, value):
        original = getattr(client, name)
        self.addCleanup(setattr, client, name, original)
        setattr(client, name, value)

    def read_via_stub(self, client, requested, answer):
        captured = {}

        def post(endpoint, **kwargs):
            captured["endpoint"] = endpoint
            captured.update(kwargs)
            return answer

        return client.fetch_performer_profile(requested, token="t", http_post=post), captured

    def test_read_selects_only_id_and_urls_from_the_trusted_endpoint(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            provider = client.__name__.rsplit(".", 1)[-1]
            answer = {"data": {"findPerformer": {"id": asked, "urls": [
                {"url": url("fansdb", ID_B), "type": "other"}]}}}
            result, captured = self.read_via_stub(client, asked, answer)
            query = captured["json"]["query"]
            self.assertIn("findPerformer(id: $id)", query)
            self.assertEqual(captured["json"]["variables"], {"id": asked})
            for forbidden in ("name", "images", "disambiguation", "aliases", "birth"):
                self.assertNotIn(forbidden, query, provider)
            self.assertIn("urls", query)
            self.assertEqual(captured["endpoint"], TRUSTED_ENDPOINTS[provider])
            self.assertEqual(result["endpoint"], TRUSTED_ENDPOINTS[provider])
            self.assertTrue(result["found"], result)
            self.assertEqual(result["source_id"], asked)
            self.assertEqual(captured["headers"]["User-Agent"], client.USER_AGENT)

    def test_the_http_layer_is_told_not_to_follow_redirects(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            self.assert_no_redirect(client, asked)

    def assert_no_redirect(self, client, asked):
        sent = {}

        def limiter(module, method, url, **kwargs):
            sent.update(kwargs, module=module, method=method, url=url)
            return type("Resp", (), {"status_code": 200,
                                     "json": lambda self: {"data": {"findPerformer": {
                                         "id": asked, "urls": []}}}})()

        self.patch(client, "request_with_host_limit", limiter)
        result = client.fetch_performer_profile(asked, token="t")
        provider = client.__name__.rsplit(".", 1)[-1]
        self.assertIs(sent["method"], "post")
        self.assertEqual(sent["url"], TRUSTED_ENDPOINTS[provider])
        self.assertIs(sent["follow_redirects"], False,
                      "a redirect would let the provider choose the host")
        self.assertTrue(result["found"], result)

    def test_profile_endpoint_matches_the_trusted_constant(self):
        self.assertEqual(stashdb.profile_endpoint(), TRUSTED_ENDPOINTS["stashdb"])
        self.assertEqual(fansdb.profile_endpoint(), TRUSTED_ENDPOINTS["fansdb"])

    def test_invalid_id_never_reaches_a_client_call(self):
        def explode(*args, **kwargs):
            raise AssertionError("a malformed id must not be sent")
        for client in (stashdb, fansdb):
            self.assertEqual(client.fetch_performer_profile("not-an-id", token="t",
                                                            http_post=explode)["error"],
                             "invalid_source_id")
            self.assertEqual(client.fetch_performer_profile("https://stashdb.org/graphql",
                                                            token="t",
                                                            http_post=explode)["error"],
                             "invalid_source_id")

    def test_a_missing_token_is_reported_rather_than_sent_anonymously(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            self.patch(client, "_api_token", lambda _token: "")
            result = client.fetch_performer_profile(asked)
            self.assertEqual(result["error"], "no_api_token")
            self.assertEqual(result["endpoint"],
                             TRUSTED_ENDPOINTS[client.__name__.rsplit(".", 1)[-1]])

    def test_id_mismatch_from_the_provider_is_an_error(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            answer = {"data": {"findPerformer": {"id": ID_C, "urls": []}}}
            result, _captured = self.read_via_stub(client, asked, answer)
            self.assertEqual(result["error"], "identity_mismatch")
            self.assertFalse(result["found"])

    def test_graphql_errors_are_not_reported_as_an_absent_profile(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            result, _captured = self.read_via_stub(
                client, asked, {"errors": [{"message": "boom"}]})
            self.assertEqual(result["error"], "graphql_errors")

    def test_empty_or_unshapen_response_is_never_read_as_an_absent_profile(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            for answer in ({"data": {}}, {}, b"not json", "plain text"):
                result, _captured = self.read_via_stub(client, asked, answer)
                self.assertTrue(result["error"], (client.__name__, answer))
                self.assertFalse(result["found"])
            # a real "no such performer" answer is absent, which is evidence of nothing
            result, _captured = self.read_via_stub(
                client, asked, {"data": {"findPerformer": None}})
            self.assertEqual(result["error"], "")
            self.assertFalse(result["found"])

    def test_a_reply_that_never_arrived_is_an_error(self):
        answer = profile_read_result(ID_A, TRUSTED_ENDPOINTS["stashdb"], None,
                                     logging.getLogger("test"))
        self.assertEqual(answer["error"], "rejected_or_empty_response")
        self.assertFalse(answer["found"])

    def test_a_non_200_status_never_reads_as_an_empty_profile(self):
        for client, asked in ((stashdb, ID_A), (fansdb, ID_B)):
            result, _captured = self.read_via_stub(
                client, asked, {"status_code": 429, "data": {}})
            self.assertTrue(result["error"], "a refused read must be named, not empty")
            self.assertFalse(result["found"])


class BioDomainFix(unittest.TestCase):
    def bios(self, link):
        return [{"name": "Ann Aa", "pbc_url": "", "stashdb_url": link}]

    def rows(self):
        return [row(ROW_A, ID_A), row(ROW_B, ID_B)]

    def stashdb_pair(self):
        return tuple(sorted((ROW_A, ROW_B)))

    def test_stashdb_org_urls_are_read_at_last(self):
        evidence = evidence_from_bios(self.bios(url("stashdb", ID_A)), self.rows())
        self.assertEqual([(e.kind, e.pair_key()) for e in evidence],
                         [("profile_backlink_name_joined", self.stashdb_pair())])

    def test_stashdb_com_urls_still_parse(self):
        link = f"https://stashdb.com/performers/{ID_A}"
        self.assertEqual(len(evidence_from_bios(self.bios(link), self.rows())), 1)

    def test_fix_does_not_raise_the_weight_of_bio_text(self):
        self.assertNotIn("profile_backlink_name_joined", SUFFICIENT_KINDS)
        kinds = {e.kind for e in evidence_from_bios(self.bios(url("stashdb", ID_A)),
                                                   self.rows())}
        self.assertEqual(kinds, {"profile_backlink_name_joined"})

    def test_unrelated_hosts_contribute_nothing(self):
        for link in (f"https://stashdb.org.evil/performers/{ID_A}",
                     f"https://example.com/performers/{ID_A}",
                     f"https://fansdb.cc/performers/{ID_A}", ""):
            self.assertEqual(evidence_from_bios(self.bios(link), self.rows()), [], link)

    def test_the_legacy_bio_channel_stays_looser_than_the_api_read(self):
        # A bio link is a substring match and only ever name-joined evidence, so an
        # embedded stashdb path still yields a *supporting* record. The profile read
        # this branch adds parses an exact host and path, and rejects the same text.
        link = f"https://evil.example/redirect?to=stashdb.org/performers/{ID_A}"
        kinds = {e.kind for e in evidence_from_bios(self.bios(link), self.rows())}
        self.assertEqual(kinds, {"profile_backlink_name_joined"})
        self.assertEqual(parse_references([{"url": link}]), ([], 1))

    def test_a_bio_link_stays_supporting_while_the_api_read_is_sufficient(self):
        self.assertIn("profile_backlink_id", SUFFICIENT_KINDS)


class CliSurface(unittest.TestCase):
    """The CLI is driven on a fake connection: no DB, no network, no unit output."""

    def use_cli(self, conn):
        import scripts.performer_profile_backlinks as cli
        originals = {"connect": cli.db.connect, "acquirer": cli.ProfileAcquirer}
        self.addCleanup(lambda: setattr(cli.db, "connect", originals["connect"]))
        self.addCleanup(lambda: setattr(cli, "ProfileAcquirer", originals["acquirer"]))
        cli.db.connect = lambda url: conn
        return cli

    def stub_acquirer(self, cli, acquirer):
        cli.ProfileAcquirer = lambda **kwargs: acquirer

    def refuse_acquirer(self, cli):
        def explode(**kwargs):
            raise AssertionError("an acquirer must not exist without --allow-network")
        cli.ProfileAcquirer = explode

    def run_main(self, cli, argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(argv)
        return code, buffer.getvalue()

    def read_out(self, tmp, name):
        path = Path(tmp) / name
        return path.read_text(), json.loads(path.read_text()), path

    def test_plan_is_readable_without_any_outbound_request(self):
        cli = self.use_cli(FakeCliConn())
        self.refuse_acquirer(cli)
        with tempfile.TemporaryDirectory() as tmp:
            code, text = self.run_main(cli, ["--db-url", "postgresql://x", "plan",
                                             "--json-out", str(Path(tmp) / "plan.json")])
            file_text, payload, path = self.read_out(tmp, "plan.json")
            mode = os.stat(path).st_mode & 0o777
        self.assertEqual(code, 0)
        self.assertEqual(payload["command"], "plan")
        self.assertFalse(payload["network"])
        self.assertEqual(payload["assertions"], 0)
        self.assertEqual(payload["classes"], {})
        self.assertIn("plan only", payload["note"])
        self.assertNotIn("gate", payload, "a plan reports no gate change")
        self.assertGreaterEqual(payload["candidate_pairs_total"], 1)
        self.assertLessEqual(mode, 0o600)
        for secret in ("Ann", "stashdb.org", "fansdb.cc", ID_A, ID_B, "http"):
            self.assertNotIn(secret, text + file_text, secret)

    def test_plan_never_opens_a_writable_transaction(self):
        conn = FakeCliConn()
        self.run_main(self.use_cli(conn), ["--db-url", "postgresql://x", "plan"])
        self.assertIn("BEGIN TRANSACTION READ ONLY", conn.statements)
        self.assertEqual(conn.write_statements, [])
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)

    def test_acquire_refuses_to_read_until_the_network_flag_is_given(self):
        cli = self.use_cli(FakeCliConn())
        for command in ("acquire", "record"):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["--db-url", "postgresql://x", command])
            self.assertIn("--allow-network", str(caught.exception))

    def test_record_requires_an_actor_before_it_writes(self):
        cli = self.use_cli(FakeCliConn())
        with self.assertRaises(SystemExit) as caught:
            cli.main(["--db-url", "postgresql://x", "record", "--allow-network", "--apply"])
        self.assertIn("--actor", str(caught.exception))

    def test_acquire_output_carries_no_unit_data(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        }
        acq, calls, _clock = acquirer_with(profiles)
        conn = FakeCliConn()
        cli = self.use_cli(conn)
        self.stub_acquirer(cli, acq)
        with tempfile.TemporaryDirectory() as tmp:
            code, text = self.run_main(cli, ["--db-url", "postgresql://x", "acquire",
                                             "--allow-network", "--max-attempts", "4",
                                             "--min-interval", "0",
                                             "--json-out", str(Path(tmp) / "acquire.json")])
            file_text, payload, _path = self.read_out(tmp, "acquire.json")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("fansdb", ID_B), ("stashdb", ID_A)])
        self.assertEqual(payload["classes"], {CLASS_ONE_SIDED: 1})
        self.assertEqual(payload["proposed_kinds"], {"supports": 1, "contradicts": 0})
        self.assertEqual(payload["assertions"], 1)
        self.assertNotIn("record", payload, "acquire proposes nothing by itself")
        self.assertEqual(payload["stats"]["acquisition"]["requests"]["requests"], 2)
        self.assertEqual(payload["stats"]["one_sided_pairs"], 1)
        self.assertEqual(payload["stats"]["acquisition"]["distinct_profiles"], 2)
        self.assertEqual(conn.write_statements, [])
        for secret in ("Ann", "stashdb.org", "fansdb.cc", ID_A, ID_B, "http", ROW_A, ROW_B):
            self.assertNotIn(secret, text + file_text, secret)
        self.assertEqual(set(payload["gate"]), {"as_recorded", "if_confirmed_hypothetical"})

    def test_record_dry_run_proposes_and_releases_nothing(self):
        profiles = {
            ("stashdb", ID_A): profile(ID_A, [url("fansdb", ID_B)]),
            ("fansdb", ID_B): ABSENT,
        }
        acq, _calls, _clock = acquirer_with(profiles)
        conn = FakeCliConn()
        cli = self.use_cli(conn)
        self.stub_acquirer(cli, acq)
        with tempfile.TemporaryDirectory() as tmp:
            code, _text = self.run_main(cli, ["--db-url", "postgresql://x", "record",
                                              "--allow-network", "--actor", "operator",
                                              "--json-out", str(Path(tmp) / "record.json")])
            _file_text, payload, _path = self.read_out(tmp, "record.json")
        self.assertEqual(code, 0)
        self.assertEqual(payload["mode"], "dry_run")
        self.assertFalse(conn.committed, "a dry run must not commit")
        self.assertEqual(payload["record"]["mode"], "dry_run")
        self.assertEqual(payload["record"]["written"], 0)
        self.assertEqual(payload["record"]["confirmed"], 0)
        self.assertEqual(payload["record"]["proposed"], payload["assertions"])
        honest = payload["gate"]["as_recorded"]
        self.assertEqual(honest["blocked_before"], honest["blocked_after"],
                         "proposed rows release no gate; the report must say so")
        self.assertEqual(payload["gate"]["as_recorded"]["links"], 0)
        self.assertEqual(payload["gate"]["if_confirmed_hypothetical"]["links"],
                         payload["assertions"])


class FakeCliConn:
    """Answers only the SELECTs the read-only loaders issue, from synthetic rows."""

    def __init__(self):
        self.statements = []
        self.committed = False
        self.rolled_back = False

    @property
    def write_statements(self):
        return [item for item in self.statements
                if item.split(" ", 1)[0].lower() in
                ("insert", "update", "delete", "lock", "alter", "create", "drop", "truncate")]

    def execute(self, sql, params=()):
        self.statements.append(" ".join(str(sql).split()))
        return FakeCliResult(sql, params)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


class FakeCliResult:
    """Answers only the SELECTs the read-only loaders issue, from synthetic rows."""

    def __init__(self, sql, params):
        flat = " ".join(str(sql).split())
        self._one = None
        self._all = []
        if flat.startswith("SHOW transaction_read_only"):
            self._one = ("on",)
        elif "to_regclass('public.performer_aliases')" in flat:
            self._one = None                       # legacy alias table absent
        elif flat.startswith("SELECT to_regclass"):
            table = str((params or ("",))[0] or "")
            self._one = ("public.performer_bios",) if table.endswith("performer_bios") else None
        elif "FROM performer_catalog_aliases" in flat:
            self._all = []
        elif "FROM performer_catalog" in flat:
            self._all = [(r["id"], r["source"], r["source_id"], r["name"], True)
                         for r in (row(ROW_A, ID_A), row(ROW_B, ID_B))]
        elif "FROM performer_bios" in flat:
            self._all = [("Ann Aa", url("stashdb", ID_A), "")]
        elif "FROM video_face_decisions" in flat:
            self._all = [(ROW_A,), (ROW_B,)]
        elif flat.startswith(("BEGIN", "SET")):
            pass
        else:                                       # anything else reads as empty
            self._all = []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._all)


if __name__ == "__main__":
    unittest.main()
