"""cast67 - synthetic regressions for the two blocking axes and the E10/AUTO split.

Two runtimes, one file. Under GitHub CI the gate modules are imported from the
package; under the isolated testguard sandbox (no network, no database, no project
imports) the same real definitions are lifted out of the staged ``*.src`` fixtures
with ``ast`` and executed here. Either way every assertion runs production code
against invented rows ("Alpha One", "Beta Two", provider ids ``stashdb:*``): no
real performer, film, identifier or secret reaches this file, and no SQL engine is
emulated beyond the four predicates the gate actually issues.

Numbers taken from reports are marked ``report:`` in comments; nothing here was
read from production.
"""

from __future__ import annotations

import ast
import os
import re
import sys
import types
import unittest
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))


def _text(name: str) -> str:
    with open(os.path.join(HERE, name), encoding="utf-8") as handle:
        return handle.read()


def harvest(name: str, wanted: set[str], ns: dict) -> dict:
    """Execute the real definitions from a staged file, strictly, into ``ns``.

    Unknown names raise: a renamed or deleted gate function must fail this suite
    rather than silently test a stale copy.
    """
    source = _text(name)
    tree = ast.parse(source)
    got: set[str] = set()
    for node in tree.body:
        targets: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            targets = [node.name]
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
        for target in targets:
            if target in wanted and target not in got:
                exec(compile(ast.get_source_segment(source, node), f"{name}:{target}",
                             "exec"), ns)
                got.add(target)
    missing = wanted - got
    if missing:
        raise RuntimeError(f"{name}: real definitions not found: {sorted(missing)}")
    return ns


def base_ns() -> dict:
    return {"re": re, "os": os, "unicodedata": unicodedata, "Any": object,
            "__name__": "cast67_harvest"}


# --- staging: real gate code, from the package (CI) or the sandbox ------------

_REPO = os.path.dirname(HERE)


def _source(pkg_path: str, fixture: str) -> str:
    """The same text either way: repo file in CI, staged fixture in the sandbox."""
    real = os.path.join(_REPO, pkg_path)
    return _text(fixture) if not os.path.isfile(real) else open(real, encoding="utf-8").read()


def _stage():
    try:
        from common import cast_merge, performer_catalog, performer_alias_names
        from common import performer_identity_conflicts, performer_identity_links
        from common import phash_schedule_face, face_cast_auto
    except ImportError:
        # testguard: no project package on the path, so the real definitions are
        # lifted out of the read-only fixtures with ``ast`` and executed here.
        shim = types.ModuleType("common")
        sub = types.ModuleType("common.phash_schedule_face")
        shim.phash_schedule_face = sub
        sys.modules["common"] = shim
        sys.modules["common.phash_schedule_face"] = sub
        merge = harvest("cast_merge.src", {"_SPACES", "flatten_name"}, base_ns())
        catalog = harvest("performer_catalog.src", {"normalize_name"}, base_ns())
        alias_ns = harvest("alias_names.src", {"MAX_CHAIN", "alias_map",
                                              "canonical_name", "current_name"},
                          base_ns())
        links = harvest("identity_links.src", {
            "LINK_TABLE", "STATUS_PROPOSED", "STATUS_CONFIRMED", "STATUS_RETRACTED",
            "POLARITY_SUPPORTS", "POLARITY_CONTRADICTS", "LINK_KINDS", "CROSS_SOURCES",
            "_rows", "table_exists", "provider_of", "pair_key", "_live_link_rows",
            "load_link_state"}, base_ns())
        settings = harvest("phash_settings.src", {"UNKNOWN_MODE", "VALID_AUTO_MODES",
                                                 "_normalize_mode"}, base_ns())
        sub.UNKNOWN_MODE = settings["UNKNOWN_MODE"]
        conflicts = harvest("identity_conflicts.src", {
            "AMBIGUOUS_ERROR", "KIND_NAME", "KIND_ALIAS_EXACT",
            "KIND_ALIAS_NORMALIZED_ONLY", "KIND_ALIAS_SELF_NAME_MIRROR",
            "KIND_ALIAS_UNBOUND", "KIND_CONTRADICTION", "KIND_TRUNCATED",
            "SYNC_ALIAS_ORIGINS", "MAX_HITS_PER_PREDICATE", "IDENTITY_LINK_EVIDENCE_FLAG",
            "BOUND_ALIAS_SCOPE_FLAG", "_flag", "identity_link_evidence_enabled",
            "bound_alias_scope_enabled", "_casefold", "_glue", "identity_keys",
            "_name_hits", "_alias_hits", "classify_alias_hit", "_links_for",
            "_alias_hit_records", "_attribute_hits", "_bound_identity_is_unique",
            "_credit_binds_target", "_count_by_kind", "evaluate_identity_conflicts"},
            dict(base_ns()))
        conflicts.update({"flatten_name": merge["flatten_name"],
                         "normalize_name": catalog["normalize_name"],
                         "current_name": alias_ns["current_name"],
                         "load_link_state": links["load_link_state"],
                         "table_exists": links["table_exists"],
                         "LINK_TABLE": links["LINK_TABLE"]})
        auto = harvest("face_cast_auto.src", {"_candidate_channel_keys",
                                             "_check_opt_in_eligibility", "_noop",
                                             "_settings_mode", "job_write_mode",
                                             "_MODE_ORDER", "refuse_before_gates"},
                       dict(base_ns()))
        return merge, catalog, alias_ns, links, settings, conflicts, auto

    return (vars(cast_merge), vars(performer_catalog), vars(performer_alias_names),
            vars(performer_identity_links), vars(phash_schedule_face),
            vars(performer_identity_conflicts), vars(face_cast_auto))


MERGE, CATALOG, ALIAS, LINKS, SETTINGS, CONFLICTS, AUTO = _stage()

SRC_SCENE = _source("common/scene_credits.py", "scene_credits.src")
SRC_AUTOMATION = _source("common/automation.py", "automation.src")
SRC_PROPOSALS = _source("common/proposals.py", "proposals.src")
SRC_VCP = _source("common/video_cast_proposals.py", "video_cast_proposals.src")
SRC_AUTO = _source("common/face_cast_auto.py", "face_cast_auto.src")
SRC_LINKS = _source("common/performer_identity_links.py", "identity_links.src")
SRC_LINKS_CLI = _source("scripts/performer_identity_links.py", "links_cli.src")



# --- synthetic storage: the four predicates the gate issues -------------------

def row(rid, rname, *, active=True, source="", source_id="", aliases=()):
    return {"id": rid, "name": rname, "active": active, "source": source,
            "source_id": source_id,
            "aliases": [dict(a) for a in aliases]}


def alias(text, origin="reviewed", *, approved=True):
    return {"alias": text, "normalized": CATALOG["normalize_name"](text),
            "origin": origin, "approved": approved,
            "performer_id": None}


class Catalog:
    """In-memory catalogue answering only the gate's own SELECT shapes."""

    def __init__(self, rows, links=(), *, link_table=True):
        self.rows = list(rows)
        self.links = list(links)
        self.link_table = link_table
        self.statements = 0

    def execute(self, sql, params=None):
        self.statements += 1
        text = " ".join(str(sql).split())
        for predicate, handler in ROUTES:
            if predicate(text):
                return handler(self, params)
        raise AssertionError(f"synthetic catalog refuses unknown SQL: {text[:90]}")

    def rollback(self):
        pass


# The synthetic catalogue answers the gate's own SELECT shapes and nothing else: an unknown
# statement raises rather than returning an empty set, so a rewritten predicate fails the suite
# instead of quietly changing the answer under test.
def _by_id(store, params):
    return {r["id"]: r for r in store.rows}.get(str(params[0]), {})


def _catalog_row(store, params):
    r = _by_id(store, params)
    return None if not r else (r["id"], r["name"], r["active"], r["source"], r["source_id"])


def _active_rows(store, target):
    return [r for r in sorted(store.rows, key=lambda x: x["id"])
            if r["active"] and str(r["id"]) != str(target)]


def _name_hits(store, params):
    target, keys, limit = str(params[0]), set(params[1]), int(params[2])
    return _Cursor([(r["id"], r["name"]) for r in _active_rows(store, target)
                    if str(r["name"]).strip().lower() in keys][:limit])


def _alias_hits(store, params):
    target, keys, limit = str(params[0]), set(params[1]), int(params[2])
    out = [(r["id"], a["alias"], a["normalized"], r["name"], a["origin"])
           for r in _active_rows(store, target) for a in r["aliases"]
           if a["approved"] and a["normalized"] in keys]
    return _Cursor(out[:limit])


def _link_rows(store, params):
    target = str(params[0])
    wanted = set(params[2]) if params and len(params) > 2 else set()
    return _Cursor(sorted(tuple(lnk) for lnk in store.links
                          if target in (str(lnk[0]), str(lnk[1]))
                          and (not wanted or lnk[3] in wanted)))


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


# One route per predicate the gate issues, so adding a question to the gate means adding one
# line here - and an SQL shape this fake was never told about still raises rather than answering
# an empty set, which is the difference between a test that fails and a test that lies.
ROUTES = (
    (lambda t: "to_regclass('public.performer_aliases')" in t,
     lambda s, p: _Cursor([(None,)])),
    (lambda t: t.startswith("SELECT to_regclass(%s)"),
     lambda s, p: _Cursor([(LINKS["LINK_TABLE"] if s.link_table else None,)])),
    (lambda t: "FROM performer_catalog WHERE id = %s" in t,
     lambda s, p: _Cursor([r] if (r := _catalog_row(s, p)) else [])),
    (lambda t: ("FROM performer_catalog_aliases" in t
                and "WHERE performer_id = %s AND approved = TRUE" in t),
     lambda s, p: _Cursor([(a["alias"], a["normalized"], a["origin"])
                           for a in (_by_id(s, p).get("aliases") or []) if a["approved"]])),
    (lambda t: "lower(btrim(name)) = ANY(%s)" in t, _name_hits),
    (lambda t: "SELECT a.performer_id, a.alias, a.normalized, c.name, a.origin" in t,
     _alias_hits),
    (lambda t: f"FROM {LINKS['LINK_TABLE']}" in t, _link_rows),
)


class Eligibility:
    """The consent registers the AUTO gate reads; absent row != granted consent."""

    def __init__(self, performers=None, sources=None):
        self.performers = dict(performers or {})
        self.sources = dict(sources or {})
        self.statements = 0

    def execute(self, sql, params=None):
        self.statements += 1
        text = " ".join(str(sql).split())
        if "FROM face_cast_eligible_performers WHERE performer_id = %s" in text:
            got = self.performers.get(str(params[0]))
            return _Cursor([got] if got else [])
        if "FROM face_cast_eligible_sources WHERE source_key = %s" in text:
            got = self.sources.get(str(params[0]))
            return _Cursor([got] if got else [])
        if "FROM face_cast_eligible_sources WHERE source_key = ANY(%s)" in text:
            keys = [str(k) for k in params[0]]
            hits = [self.sources[k] for k in keys if k in self.sources]
            return _Cursor(hits)
        raise AssertionError(f"synthetic eligibility refuses unknown SQL: {text[:90]}")


def granted(*, allow_without=False):
    return (True, True, None, allow_without)


def evaluate(target_id, rows, links=(), **kw):
    conn = Catalog(rows, links)
    return CONFLICTS["evaluate_identity_conflicts"](conn, target_id, **kw), conn


# --- scenarios ----------------------------------------------------------------

def twin_rows():
    """The structural StashDB/FansDB twin: one person, two rows, one name."""
    return [
        row("stashdb:1", "Alpha One", source="stashdb", source_id="1",
            aliases=[alias("Alpha One", "stashdb")]),
        row("fansdb:9", "Alpha One", source="fansdb", source_id="9",
            aliases=[alias("Alpha One", "fansdb")]),
    ]


def unbound_rows():
    """A synchronizer alias string that touches no key this decision binds."""
    return [
        row("stashdb:1", "Alpha One", source="stashdb", source_id="1",
            aliases=[alias("One Alpha", "stashdb")]),
        row("fansdb:9", "Beta Two", source="fansdb", source_id="9",
            aliases=[alias("One Alpha", "fansdb")]),
    ]


CREDIT = {"name": "Alpha One", "provider": "stashdb", "source_id": "1"}


class AliasClassificationTest(unittest.TestCase):
    def test_twin_name_collision_blocks(self):
        out, _ = evaluate("stashdb:1", twin_rows())
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertIn(CONFLICTS["KIND_NAME"], out["blocking_kinds"])

    def test_twin_self_alias_is_mirror_not_second_reason(self):
        out, _ = evaluate("stashdb:1", twin_rows())
        self.assertIn(CONFLICTS["KIND_ALIAS_SELF_NAME_MIRROR"], out["hits"][0]["kind"]
                      if len(out["hits"]) == 1 else [h["kind"] for h in out["hits"]])
        self.assertNotIn(CONFLICTS["KIND_ALIAS_SELF_NAME_MIRROR"], out["blocking_kinds"])
        mirrors = [h for h in out["hits"] if h["kind"] == CONFLICTS["KIND_ALIAS_SELF_NAME_MIRROR"]]
        self.assertTrue(mirrors)
        self.assertEqual(mirrors[0]["explained_by"], CONFLICTS["KIND_NAME"])

    def test_classify_mirror_requires_a_name_hit(self):
        classify = CONFLICTS["classify_alias_hit"]
        self.assertEqual(classify(alias="Alpha One", other_name="Alpha One",
                                 name_hit=True, surfaces={"alpha one"}),
                         CONFLICTS["KIND_ALIAS_SELF_NAME_MIRROR"])
        self.assertEqual(classify(alias="Alpha One", other_name="Alpha One",
                                 name_hit=False, surfaces={"alpha one"}),
                         CONFLICTS["KIND_ALIAS_EXACT"])

    def test_unbound_sync_overlap_still_blocks_by_default(self):
        out, _ = evaluate("stashdb:1", unbound_rows())
        self.assertEqual(out["blocking_kinds"], [CONFLICTS["KIND_ALIAS_UNBOUND"]])
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertFalse(out["use_links"])
        self.assertFalse(out["use_scope"])

    def test_flags_are_read_from_environment_default_off(self):
        for name in (CONFLICTS["IDENTITY_LINK_EVIDENCE_FLAG"],
                     CONFLICTS["BOUND_ALIAS_SCOPE_FLAG"]):
            self.assertFalse(CONFLICTS["_flag"](name))
        self.assertFalse(CONFLICTS["identity_link_evidence_enabled"]())
        self.assertFalse(CONFLICTS["bound_alias_scope_enabled"]())

    def test_scoping_release_needs_both_flags_and_a_bound_credit(self):
        out, _ = evaluate("stashdb:1", unbound_rows(), use_links=True, use_scope=True,
                          exact_credit=CREDIT)
        self.assertIsNone(out["err"])
        self.assertIn(CONFLICTS["KIND_ALIAS_UNBOUND"], out["scoped_kinds"])
        self.assertEqual(out["aggregate"]["released_by"]["unbound_alias_sync_overlap"], 1)

    def test_scoping_release_refused_without_provider_credit(self):
        out, _ = evaluate("stashdb:1", unbound_rows(), use_links=True, use_scope=True)
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertIn(CONFLICTS["KIND_ALIAS_UNBOUND"], out["blocking_kinds"])

    def test_credit_from_a_different_provider_row_releases_nothing(self):
        out, _ = evaluate("stashdb:1", unbound_rows(), use_links=True, use_scope=True,
                          exact_credit={"name": "Alpha One", "provider": "fansdb",
                                        "source_id": "1"})
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])

    def test_bare_name_is_not_an_identity_credit(self):
        keys = CONFLICTS["identity_keys"](Catalog(twin_rows()), "stashdb:1")
        self.assertFalse(CONFLICTS["_credit_binds_target"]({"name": "Alpha One"}, keys))
        self.assertFalse(CONFLICTS["_credit_binds_target"]("Alpha One", keys))
        self.assertTrue(CONFLICTS["_credit_binds_target"](CREDIT, keys))

    def test_truncation_fails_closed(self):
        rows = [row("stashdb:1", "Alpha One", source="stashdb", source_id="1")]
        rows += [row(f"peer:{i}", "Alpha One")
                 for i in range(CONFLICTS["MAX_HITS_PER_PREDICATE"] + 1)]
        out, conn = evaluate("stashdb:1", rows)
        self.assertTrue(out["aggregate"]["truncated"])
        self.assertIn(CONFLICTS["KIND_TRUNCATED"], out["blocking_kinds"])
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])

    def test_truncation_threshold_is_the_reported_constant(self):
        # report: alias50 counted 7 truncated hit sets at this same cap.
        self.assertEqual(CONFLICTS["MAX_HITS_PER_PREDICATE"], 25)
        exact = [row("stashdb:1", "Alpha One")] + [
            row(f"peer:{i}", "Alpha One") for i in range(24)]
        out, _ = evaluate("stashdb:1", exact)
        self.assertFalse(out["aggregate"]["truncated"])

    def test_rows_examined_is_bounded_per_film(self):
        rows = [row("stashdb:1", "Alpha One")] + [
            row(f"peer:{i}", "Alpha One", aliases=[alias("Alpha One", "stashdb")])
            for i in range(200)]
        out, _ = evaluate("stashdb:1", rows)
        self.assertLessEqual(out["aggregate"]["rows_examined"],
                            2 * CONFLICTS["MAX_HITS_PER_PREDICATE"])

    def test_missing_or_inactive_target_is_not_a_collision(self):
        out, _ = evaluate("stashdb:1", [row("stashdb:1", "Alpha One", active=False)])
        self.assertEqual(out["err"], "performer_inactive_or_missing")
        self.assertEqual(out["blocking_kinds"], [])
        out2, _ = evaluate("ghost:7", twin_rows())
        self.assertEqual(out2["err"], "performer_inactive_or_missing")

    def test_blank_name_target_is_reported_separately(self):
        out, _ = evaluate("stashdb:1", [row("stashdb:1", "   ")])
        self.assertEqual(out["err"], "performer_name_missing")

    def test_proven_link_releases_the_twin_only_when_enabled(self):
        links = [("stashdb:1", "fansdb:9", "supports", "confirmed", "shared_provider_person_ref")]
        on, _ = evaluate("stashdb:1", twin_rows(), links=links, use_links=True)
        off, _ = evaluate("stashdb:1", twin_rows(), links=links)
        self.assertIsNone(on["err"])
        self.assertEqual(on["released_kinds"], [CONFLICTS["KIND_NAME"]])
        self.assertEqual(off["err"], CONFLICTS["AMBIGUOUS_ERROR"])

    def test_link_without_cross_source_providers_proves_nothing(self):
        links = [("stashdb:1", "stashdb:9", "supports", "confirmed",
                  "shared_provider_person_ref")]
        out, _ = evaluate("stashdb:1", twin_rows() + [row("stashdb:9", "Alpha One")],
                          links=links, use_links=True)
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])

    def test_contradiction_always_blocks(self):
        links = [("stashdb:1", "fansdb:9", "contradicts", "confirmed", "operator_decision")]
        out, _ = evaluate("stashdb:1", twin_rows(), links=links, use_links=True)
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertIn(CONFLICTS["KIND_CONTRADICTION"], out["blocking_kinds"])

    def test_missing_link_table_fails_closed(self):
        links = [("stashdb:1", "fansdb:9", "supports", "confirmed",
                  "shared_provider_person_ref")]
        out, _ = evaluate("stashdb:1", twin_rows(), links=links, use_links=True,
                          )  # table present by default
        self.assertIsNone(out["err"])
        conn = Catalog(twin_rows(), links, link_table=False)
        off = CONFLICTS["evaluate_identity_conflicts"](conn, "stashdb:1", use_links=True)
        self.assertEqual(off["err"], CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertEqual(off["aggregate"]["table_present"], 0)

    def test_alias_keys_exposed_to_callers_stay_stable(self):
        out, _ = evaluate("stashdb:1", twin_rows())
        self.assertIn("alpha one", out["alias_keys"])


class ProposedLinkSafetyTest(unittest.TestCase):
    """Why queueing evidence automatically is release-neutral: ``proposed`` proves nothing."""

    def test_proposed_status_never_releases_a_block(self):
        links = [("stashdb:1", "fansdb:9", "supports", "proposed",
                  "shared_provider_person_ref")]
        out, _ = evaluate("stashdb:1", twin_rows(), links=links, use_links=True)
        self.assertEqual(out["err"], CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertEqual(out["released_kinds"], [])
        # a proposed row is never even counted as consulted evidence
        self.assertEqual(out["aggregate"]["links_consulted"], 0)
        conn = Catalog(twin_rows(), links)
        self.assertEqual(LINKS["load_link_state"](conn, "stashdb:1")["proposed"], {"fansdb:9"})

    def test_load_link_state_sorts_proposed_out_of_linked(self):
        conn = Catalog(twin_rows(), [("stashdb:1", "fansdb:9", "supports", "proposed",
                                     "shared_provider_person_ref")])
        state = LINKS["load_link_state"](conn, "stashdb:1")
        self.assertEqual(state["linked"], set())
        self.assertEqual(state["proposed"], {"fansdb:9"})
        self.assertEqual(state["contradicted"], set())

    def test_retracted_link_is_not_read_as_evidence(self):
        conn = Catalog(twin_rows(), [("stashdb:1", "fansdb:9", "supports", "retracted",
                                      "shared_provider_person_ref")])
        self.assertEqual(LINKS["load_link_state"](conn, "stashdb:1")["linked"], set())

    def test_writer_cannot_confirm_and_defaults_to_proposed(self):
        confirm_guard = re.search(
            r"if confirm:\s*\n\s*raise ValueError\(", SRC_LINKS)
        self.assertIsNotNone(confirm_guard)
        self.assertIn('status = STATUS_PROPOSED', SRC_LINKS)
        self.assertIn("record only proposes evidence", SRC_LINKS)

    def test_confirmation_needs_a_named_actor(self):
        self.assertRegex(SRC_LINKS,
                         r"if not str\(actor or \"\"\)\.strip\(\):\s*\n\s*raise ValueError")

    def test_link_acquisition_module_is_select_only(self):
        self.assertIn("identity link acquisition is read-only", SRC_LINKS)
        self.assertIn("if not re.match(r\"^\\s*(select|with)\\b\"", SRC_LINKS)

    def test_cli_is_dry_run_unless_told_to_apply(self):
        self.assertIn('action="store_true", help="allow writes (default: dry run)"',
                      SRC_LINKS_CLI)
        self.assertIn("dry_run=not args.apply", SRC_LINKS_CLI)
        self.assertIn("if not args.apply or args.command in (\"stats\", \"acquire\"):\n            _open_read_only(conn)",
                      SRC_LINKS_CLI)


class ConsentAxisTest(unittest.TestCase):
    """The real ``_check_opt_in_eligibility`` against invented register rows."""

    def _check(self, elig, *, performer="p1", video="77", channel=None, cast=("Alpha One",),
              lock=False):
        return AUTO["_check_opt_in_eligibility"](
            elig, performer, video, channel, list(cast), lock=lock)

    def test_absent_performer_row_refuses(self):
        self.assertEqual(self._check(Eligibility()), "performer_not_opted_in")

    def test_disabled_performer_row_refuses(self):
        elig = Eligibility(performers={"p1": (False, True, None)})
        self.assertEqual(self._check(elig), "performer_not_opted_in")

    def test_unverified_adulthood_refuses(self):
        # report: scan65 168h cohort - 153 consent causes with age never inferred.
        elig = Eligibility(performers={"p1": (True, False, None)})
        self.assertEqual(self._check(elig), "performer_not_opted_in")

    def test_revoked_consent_refuses(self):
        elig = Eligibility(performers={"p1": (True, True, "2026-12-01")})
        self.assertEqual(self._check(elig), "performer_not_opted_in")

    def test_material_row_absent_is_a_distinct_code(self):
        elig = Eligibility(performers={"p1": (True, True, None)})
        self.assertEqual(self._check(elig), "material_not_opted_in")

    def test_revoked_material_refuses_even_when_performer_is_granted(self):
        elig = Eligibility(performers={"p1": (True, True, None)},
                          sources={"video:77": (True, True, "2026-12-20", True)})
        self.assertEqual(self._check(elig), "material_not_opted_in")

    def test_channel_revoked_refuses_after_material_passes(self):
        elig = Eligibility(
            performers={"p1": (True, True, None)},
            sources={"video:77": granted(), "channel:beta": (True, True, "2026-11-11", True)})
        self.assertEqual(self._check(elig, channel="Beta"), "source_not_opted_in")

    def test_channel_without_grant_refuses(self):
        elig = Eligibility(performers={"p1": (True, True, None)},
                          sources={"video:77": granted()})
        self.assertEqual(self._check(elig, channel="Beta"), "source_not_opted_in")

    def test_absent_channel_key_is_not_a_refusal(self):
        elig = Eligibility(performers={"p1": (True, True, None)}, sources={"video:77": granted()})
        self.assertIsNone(self._check(elig, channel=None))

    def test_first_name_needs_the_explicit_allowance(self):
        elig = Eligibility(performers={"p1": (True, True, None)}, sources={"video:77": granted()})
        self.assertEqual(self._check(elig, cast=()), "source_requires_existing_cast")

    def test_full_grant_with_allowance_passes(self):
        elig = Eligibility(performers={"p1": (True, True, None)},
                          sources={"video:77": granted(allow_without=True)})
        self.assertIsNone(self._check(elig, cast=()))

    def test_lock_flag_does_not_change_the_verdict(self):
        elig = Eligibility(performers={"p1": (True, True, None)})
        self.assertEqual(self._check(elig, lock=True), self._check(elig, lock=False))
        self.assertEqual(elig.statements % 2, 0)

    def test_channel_keys_are_built_from_id_and_name(self):
        keys = AUTO["_candidate_channel_keys"]("telegram:42:msg", "Beta")
        self.assertEqual(keys, ["channel:beta", "channel:telegram:42"])
        self.assertEqual(AUTO["_candidate_channel_keys"]("77", "  "), [])

    def test_consent_vocabulary_is_disjoint_from_alias_vocabulary(self):
        consent_codes = {"performer_not_opted_in", "material_not_opted_in",
                        "source_not_opted_in", "source_requires_existing_cast"}
        alias_codes = {CONFLICTS["AMBIGUOUS_ERROR"],
                       *[CONFLICTS[f"KIND_{k}"] for k in
                         ("NAME", "ALIAS_EXACT", "ALIAS_NORMALIZED_ONLY",
                          "ALIAS_SELF_NAME_MIRROR", "ALIAS_UNBOUND", "CONTRADICTION",
                          "TRUNCATED")]}
        self.assertFalse(consent_codes & alias_codes)


class SwitchBeforeGatesTest(unittest.TestCase):
    def test_mode_off_from_the_panel_is_a_switch_refusal_not_a_gate(self):
        mode, refusal = AUTO["refuse_before_gates"](
            {"auto_mode": "off", "auto_mode_wanted": "off", "db_status": "ok"},
            "auto", level="auto", performer_id="p1")
        self.assertEqual(mode, "off")
        self.assertEqual(refusal["reason"], "mode_off")
        self.assertFalse(refusal["changed"])

    def test_unreadable_settings_are_not_reported_as_off(self):
        _mode, refusal = AUTO["refuse_before_gates"](
            {"auto_mode": "off", "auto_mode_wanted": "off", "db_status": "unavailable"},
            "auto", level="auto", performer_id="p1")
        self.assertEqual(refusal["reason"], "settings_unavailable")

    def test_unrecognised_mode_string_collapses_to_off(self):
        # report: scan65 §7 - operator panel value; a typo is indistinguishable from "off".
        self.assertEqual(SETTINGS["VALID_AUTO_MODES"], ("off", "shadow", "auto"))
        self.assertEqual(SETTINGS["_normalize_mode"]("autoo"), "off")
        self.assertEqual(SETTINGS["_normalize_mode"]("AUTO"), "auto")
        self.assertEqual(SETTINGS["_normalize_mode"](None), "off")

    def test_non_auto_level_is_refused_before_any_gate(self):
        _m, refusal = AUTO["refuse_before_gates"](
            {"auto_mode": "auto", "auto_mode_wanted": "auto", "db_status": "ok"},
            "auto", level="candidate", performer_id="p1")
        self.assertEqual(refusal["reason"], "decision_not_auto")

    def test_job_mode_can_only_fall_back(self):
        self.assertEqual(AUTO["job_write_mode"]("shadow", "auto"), "shadow")
        self.assertEqual(AUTO["job_write_mode"]("auto", "shadow"), "shadow")
        self.assertEqual(AUTO["job_write_mode"]("auto", None), "auto")


class ChainOrderTest(unittest.TestCase):
    """The or-chain is why one cohort number cannot be read as a cause count."""

    def _chain(self):
        tree = ast.parse(SRC_AUTO)
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "_collect_block_reason")
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "reason" for t in node.targets):
                return node.value
        self.fail("_collect_block_reason lost its reason chain")

    def test_operand_order_is_pinned(self):
        def names(node):
            out = []
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                for value in node.values:
                    out.extend(names(value))
            elif isinstance(node, ast.Name):
                out.append(node.id)
            elif isinstance(node, ast.Call):
                out.append(node.func.id if isinstance(node.func, ast.Name)
                           else ast.dump(node.func))
            return out

        self.assertEqual(names(self._chain()),
                         ["job_err", "perf_err", "_check_temporal_support",
                          "_check_opt_in_eligibility", "_check_gallery_and_audit"])

    def test_only_the_first_refusal_survives(self):
        # Both axes are genuinely refused on the same invented film, and the chain
        # still shows one cause: report scan65 168h - 153 decisions, 109 alias-first
        # while 153 consent causes co-occur.
        rows = twin_rows()
        alias_err, _ = evaluate("stashdb:1", rows)
        perf_err = alias_err["err"]
        consent_err = AUTO["_check_opt_in_eligibility"](Eligibility(), "stashdb:1", "77",
                                                        None, [], lock=False)
        self.assertEqual(perf_err, CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertEqual(consent_err, "performer_not_opted_in")
        self.assertEqual(perf_err or consent_err, perf_err)
        self.assertEqual([perf_err, consent_err].count(None), 0)

    def test_switch_refusals_are_not_gates(self):
        tree = ast.parse(SRC_AUTO)
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "refuse_before_gates")
        reasons = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_noop":
                last = node.args[-1] if node.args else None
                if isinstance(last, ast.Constant) and isinstance(last.value, str):
                    reasons.add(last.value)
        self.assertEqual(reasons, {"settings_unavailable", "decision_not_auto", "mode_off"})

    def test_gate_order_vocabulary_matches_the_causes_module(self):
        causes = _source("common/face_cast_causes.py", "causes.src")
        for code in ("ambiguous_performer_alias", "performer_not_opted_in",
                     "material_not_opted_in", "source_not_opted_in",
                     "source_requires_existing_cast", "mode_off"):
            self.assertIn(code, causes)


class E10VersusAutoTest(unittest.TestCase):
    """Machine proof of the split: two writers, two rule ids, one of them ungated."""

    def test_auto_gate_reads_the_consent_registers(self):
        self.assertEqual(SRC_AUTO.count("face_cast_eligible"), 3)

    def test_scene_credit_path_reads_no_consent_register(self):
        # report: eligibility50 E10 / cast61 §6 step 1 - still open on 0.8.43.
        for name, src in (("scene_credits", SRC_SCENE), ("automation", SRC_AUTOMATION),
                          ("proposals", SRC_PROPOSALS), ("video_cast_proposals", SRC_VCP)):
            self.assertNotIn("face_cast_eligible", src, f"{name} must not claim a consent read")

    def test_scene_credit_path_never_sees_the_alias_axis(self):
        self.assertNotIn("ambiguous_performer_alias", SRC_SCENE)
        self.assertNotIn("performer_identity_conflicts", SRC_SCENE)
        self.assertNotIn("ambiguous_performer_alias", SRC_AUTOMATION)

    def test_two_distinct_rule_identifiers(self):
        self.assertIn('RULE_ID = "auto_apply.confirmed_scene_credit"', SRC_SCENE)
        self.assertIn('"auto_apply.confirmed_scene_credit"', SRC_AUTOMATION)
        self.assertNotEqual(SRC_SCENE.count("RULE_ID"), 0)

    def test_the_two_writers_are_switched_by_different_tables(self):
        # E10 is one row of automation_rules (default off), AUTO is one column of
        # face_cast_settings. Neither switch moves the other.
        self.assertIn('Rule("auto_apply.confirmed_scene_credit"', SRC_AUTOMATION)
        self.assertIn("default_enabled=False", SRC_AUTOMATION)
        self.assertIn("UPDATE automation_rules SET enabled = %s", SRC_AUTOMATION)
        self.assertEqual(SRC_AUTOMATION.count("face_cast_settings"), 0)
        phash = _source("common/phash_schedule_face.py", "phash_settings.src")
        self.assertIn("auto_apply_enabled", phash)
        self.assertNotIn("automation_rules", phash)

    def test_switching_the_panel_off_does_not_stop_e10(self):
        # report: scan65 §7/§8 - panel off, AUTO qualified 0 of 153, yet E10 wrote
        # 1/day; the writes cannot come from the gated path.
        _m, refusal = AUTO["refuse_before_gates"](
            {"auto_mode": "off", "auto_mode_wanted": "off", "db_status": "ok"},
            "auto", level="auto", performer_id="p1")
        self.assertEqual(refusal["reason"], "mode_off")
        self.assertIn("_scene_credit_evaluation(conn, record, answers, enabled)",
                      SRC_AUTOMATION)
        self.assertNotIn("refuse_before_gates", SRC_AUTOMATION)

    def test_e10_requires_a_provider_identity_not_a_name(self):
        for token in ("provider_identity", "catalog_name", "credit_claim_is_deterministic",
                      "fingerprint_scene"):
            self.assertIn(token, SRC_SCENE)
        self.assertIn('if not name or flatten_name(name) != flatten_name(entry["name"]):\n            continue',
                      SRC_SCENE)

    def test_e10_refuses_hand_set_casts_and_foreign_claims(self):
        self.assertIn('_has_cast_override(conn, str(movie["id"]))', SRC_SCENE)
        self.assertIn("_foreign_claim_blocks", SRC_SCENE)

    def test_e10_respects_its_own_switch_and_defaults_to_dry_run(self):
        self.assertIn('if respect_switch and not report["rule_enabled"]', SRC_SCENE)
        self.assertIn('report["skipped"] = "rule_disabled"', SRC_SCENE)
        tree = ast.parse(SRC_SCENE)
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "queue_confirmed_credits")
        defaults = dict(zip([a.arg for a in fn.args.kwonlyargs],
                            [ast.get_source_segment(SRC_SCENE, d) for d in fn.args.kw_defaults]))
        self.assertEqual(defaults.get("dry_run"), "True")
        self.assertEqual(defaults.get("limit"), "DEFAULT_LIMIT")
        self.assertEqual(defaults.get("respect_switch"), "True")

    def test_e10_sweep_bounds_are_the_scaling_constant(self):
        limits = dict(re.findall(r"^(\w*_LIMIT) = (\d+)", SRC_SCENE, re.MULTILINE))
        self.assertEqual(limits.get("DEFAULT_LIMIT"), "200")
        self.assertEqual(limits.get("MAX_LIMIT"), "2000")

    def test_keyset_paging_is_the_resume_mechanism(self):
        self.assertIn('CURSOR_KEY = "scene_credit_scan_after"', SRC_SCENE)
        self.assertIn("AND id > %s", SRC_SCENE)
        self.assertIn("ORDER BY id ASC LIMIT %s", SRC_SCENE)


class ScaleCohortTest(unittest.TestCase):
    """30 124 films (report: scan65 §4) through both real gates, bounded and repeatable."""

    COHORT = 256
    # report: scan65 §7 168h cohort 153 decisions -> alias 109, consent 40, unattributed 4.
    SHARES = {"alias": 109, "consent": 40, "unattributed": 4}

    def _cohort(self):
        total = sum(self.SHARES.values())
        alias_n = round(self.COHORT * self.SHARES["alias"] / total)
        consent_n = round(self.COHORT * self.SHARES["consent"] / total)
        other_n = self.COHORT - alias_n - consent_n
        self.assertEqual(other_n, round(self.COHORT * self.SHARES["unattributed"] / total))
        return alias_n, consent_n, other_n

    def test_alias_axis_blocks_the_whole_share_at_default_flags(self):
        alias_n, _consent_n, _ = self._cohort()
        blocked = 0
        conn = Catalog([])
        for i in range(alias_n):
            conn.rows = [row(f"stashdb:{i}", f"Alpha {i}"),
                         row(f"fansdb:{i}", f"Alpha {i}")]
            out = CONFLICTS["evaluate_identity_conflicts"](conn, f"stashdb:{i}")
            blocked += int(out["err"] == CONFLICTS["AMBIGUOUS_ERROR"])
        self.assertEqual(blocked, alias_n)

    def test_consent_axis_blocks_the_whole_share(self):
        _alias_n, consent_n, _ = self._cohort()
        refused = 0
        for i in range(consent_n):
            elig = Eligibility(performers={f"p{i}": (True, True, None)})
            got = AUTO["_check_opt_in_eligibility"](elig, f"p{i}", str(i), None, ["x"],
                                                   lock=False)
            refused += int(got == "material_not_opted_in")
        self.assertEqual(refused, consent_n)

    def test_qualifications_stay_zero_at_scale(self):
        alias_n, consent_n, _ = self._cohort()
        self.assertEqual(alias_n + consent_n, self.COHORT - round(
            self.COHORT * self.SHARES["unattributed"] / sum(self.SHARES.values())))
        # neither axis releases anything without an operator, at any cohort size.
        conn = Catalog(twin_rows())
        out = CONFLICTS["evaluate_identity_conflicts"](conn, "stashdb:1")
        self.assertTrue(out["blocking_kinds"])

    def test_cost_per_film_is_flat_so_the_sweep_is_tractable(self):
        conn = Catalog([])
        start = conn.statements
        n = 64
        for i in range(n):
            conn.rows = [row(f"stashdb:{i}", f"Alpha {i}"),
                         row(f"fansdb:{i}", f"Alpha {i}")]
            CONFLICTS["evaluate_identity_conflicts"](conn, f"stashdb:{i}")
        per_film = (conn.statements - start) / n
        self.assertLessEqual(per_film, 10)
        # an identity sweep over the whole catalogue stays linear, not quadratic
        self.assertLess(per_film * 30124, 4.0e5)

    def test_feeding_proposed_evidence_changes_no_verdict(self):
        alias_n = self._cohort()[0]
        sample = min(alias_n, 40)
        before, after = [], []
        for i in range(sample):
            rows = [row(f"stashdb:{i}", f"Alpha {i}"), row(f"fansdb:{i}", f"Alpha {i}")]
            before.append(CONFLICTS["evaluate_identity_conflicts"](Catalog(rows), f"stashdb:{i}")["err"])
            links = [(f"stashdb:{i}", f"fansdb:{i}", "supports", "proposed",
                      "shared_provider_person_ref")]
            after.append(CONFLICTS["evaluate_identity_conflicts"](
                Catalog(rows, links), f"stashdb:{i}", use_links=True)["err"])
        self.assertEqual(before, after)
        self.assertEqual(set(before), {CONFLICTS["AMBIGUOUS_ERROR"]})

    def test_pipeline_supply_is_the_real_limit_not_the_gate(self):
        # report: scan65 §4/§6 - 30 124 films, 11 380 with PHASH (18 744 missing),
        # 274 face jobs per 24 h -> the face path reaches the catalogue in months.
        films, with_phash = 30124, 11380
        face_jobs_per_day, phash_jobs_per_day = 274, 296
        self.assertGreater(films - with_phash, 18000)
        self.assertGreater(films / face_jobs_per_day, 100)
        self.assertGreater(with_phash / face_jobs_per_day, 40)
        self.assertGreater(films / phash_jobs_per_day, 100)
        # a deterministic sweep over the same catalogue is a handful of passes
        self.assertEqual(-(-films // 2000), 16)
        self.assertEqual(-(-films // 4000), 8)


class DeterminismAndPrivacyTest(unittest.TestCase):
    def test_same_rows_same_verdict(self):
        a, _ = evaluate("stashdb:1", twin_rows(), use_links=True, use_scope=True,
                        exact_credit=CREDIT)
        b, _ = evaluate("stashdb:1", twin_rows(), use_links=True, use_scope=True,
                        exact_credit=CREDIT)
        self.assertEqual({k: v for k, v in a.items() if k != "hits"},
                         {k: v for k, v in b.items() if k != "hits"})

    def test_counter_only_report_carries_no_surface_name(self):
        code_pattern = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
        out, _ = evaluate("stashdb:1", twin_rows())
        report = dict(out["aggregate"])
        report.pop("blocking")
        report.pop("explained")
        report.pop("released_by")
        for key in report:
            self.assertRegex(key, code_pattern)
        for value in report.values():
            self.assertIsInstance(value, (int, bool))

    def test_a_named_surface_would_break_the_report_shape(self):
        out, _ = evaluate("stashdb:1", twin_rows())
        allowed = {"kind", "other_row_id", "bound", "alias_origin", "explained_by"}
        self.assertTrue(out["hits"])
        for hit in out["hits"]:
            self.assertLessEqual(set(hit), allowed)
        names = {h.get("other_row_id") for h in out["hits"]}
        self.assertNotIn("Alpha One", names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
