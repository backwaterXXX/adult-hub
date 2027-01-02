"""cast70 - why a pass writes nothing, and the manual cast edit that must keep saying no.

Two runtimes, one file. Under GitHub CI the modules are imported from the package; under
the isolated testguard sandbox (no network, no database, no project imports) the same real
definitions are lifted out of the staged ``*.src`` fixtures with ``ast`` and executed here.
Either way every assertion runs production code against invented rows ("Alpha One", "Zoë Q",
ids ``v-1`` / ``p-1``): no real performer, film, identifier or secret reaches this file, and no
SQL engine is emulated beyond the statements the code under test actually issues.

What is under test, in the order the brief asked for it:

* ``_manual_removal`` - the rule-confirmed-credit protection for a hand-deleted cast name.
  The bug it now carries the fix for is provable from two sources: the audit writer journals
  only the fields that moved, so a later title or tag edit stores no ``performers`` entry, and
  a lookup that reads the newest row whatever it says lets that unrelated edit retire a
  person's decision. ``AuditDb`` emulates PostgreSQL's ``changes -> 'performers' IS NOT NULL``
  faithfully instead of refusing the query, so a regression answers wrongly rather than
  raising in a fake this suite would have to be blamed for;
* ``_already_recorded_auto_apply`` and ``refuse_before_gates`` - AUTO on a replayed job, and
  AUTO under a switched-off pipeline: the two places where the answer between qualification
  and write changes underneath the decision;
* ``_settled_conclusion`` - a claim that is not work again, which has to say *which*
  conclusion it is waiting on;
* ``_count_dry_run`` / ``_note_no_write`` / ``_pending_by_conclusion`` - the existing catalog
  dry-run's aggregates split by cause, counts only;
* ``no_write_causes`` in :mod:`common.face_cast_causes` - the same split for the face-cast
  dry-run, whose two existing buckets cannot see the switch, the replay guard or the cap;
* the emission guard: every code the new axis produces is a code, never a name.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
import types
import unittest
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(HERE)


def _text(name: str) -> str:
    with open(os.path.join(HERE, name), encoding="utf-8") as handle:
        return handle.read()


def harvest(name: str, wanted: set[str], ns: dict) -> dict:
    """Execute the real definitions from a staged file, strictly, into ``ns``.

    A name that is not found raises: a renamed or deleted gate function must fail this suite
    rather than silently test a stale copy.
    """
    source = _text(name)
    tree = ast.parse(source)
    got: set[str] = set()
    for node in tree.body:
        targets: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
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
    """The module-level names the harvested bodies use, and nothing else."""
    return {"re": re, "os": os, "json": json, "hashlib": hashlib,
            "unicodedata": unicodedata, "Any": object, "__name__": "cast70_harvest"}


def _source(pkg_path: str, fixture: str) -> str:
    """The same text either way: repo file in CI, staged fixture in the sandbox."""
    real = os.path.join(_REPO, pkg_path)
    return _text(fixture) if not os.path.isfile(real) else _text_from(real)


def _text_from(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _func_source(source: str, name: str) -> str:
    """One top-level function's own text, so a structural promise is read where it lives."""
    node = next((item for item in ast.parse(source).body
                 if isinstance(item, ast.FunctionDef) and item.name == name), None)
    if node is None:
        raise RuntimeError(f"{name}: function not found in source under test")
    return ast.get_source_segment(source, node) or ""


ARCHIVE_ASKS: list[tuple[str, str]] = []


def _asked_archive_policy(conn, record, evaluation) -> bool:
    """Stand-in for :func:`common.automation._should_archive_optional`.

    The archive policy table is another module's contract, tested by
    ``test_catalog_automation``; the classifier under test only asks it. This records the ask,
    which is how the branch tests below know it was asked at all. Installed by
    ``DryRunCauseTest`` in both runtimes and taken back down again.
    """
    ARCHIVE_ASKS.append((evaluation.rule_id, evaluation.decision))
    return bool((record.get("payload") or {}).get("optional"))


def _stage():
    """Production definitions: the package in CI, the staged fixtures in the sandbox."""
    try:
        from common import admin_audit_events, automation, face_cast_auto
        from common import face_cast_causes, performer_catalog
    except ImportError:
        # testguard: no project package on the path. The helpers under test import their
        # collaborators inside their own bodies, so ``common`` is made importable with the
        # real implementations harvested from the fixtures - the same folding runs either way.
        shim = types.ModuleType("common")
        sys.modules["common"] = shim

        def expose(module: str, **members):
            made = types.ModuleType(f"common.{module}")
            for key, value in members.items():
                setattr(made, key, value)
            sys.modules[f"common.{module}"] = made
            setattr(shim, module, made)
            return made

        catalog = harvest("performer_catalog.src", {"normalize_name"}, base_ns())
        expose("performer_catalog", normalize_name=catalog["normalize_name"])
        expose("video_cast_proposals",
               **harvest("video_cast_proposals.src", {"_cast_names"}, base_ns()))
        expose("phash_schedule_face", **harvest(
            "phash_settings.src", {"UNKNOWN_MODE"}, base_ns()))
        automation = harvest("automation.src", {
            "DECISION_AUTO_APPLY", "DECISION_DEFER", "DECISION_REVIEW", "DECISION_REJECT",
            "_json", "_payload_hash", "_cast_names", "_flatten", "_movie", "MOVIE_COLUMNS",
            "_manual_removal", "_settled_conclusion", "_seconds", "_pending_by_conclusion",
            "_PENDING_CONCLUSIONS_SQL", "_count_dry_run", "_tally_rule_decision",
            "_note_no_write", "_idle_report"}, base_ns())
        auto = harvest("face_cast_auto.src", {
            "TERMINAL_AUTO_OUTCOMES", "_json_val", "_already_recorded_auto_apply", "_noop",
            "_MODE_ORDER", "_settings_mode", "job_write_mode", "refuse_before_gates"},
            base_ns())
        causes = harvest("face_cast_causes.src", {
            "GATE_ORDER", "SWITCH_REFUSALS", "ALREADY_DECIDED_REFUSALS", "OPERATOR_CAP_REFUSALS",
            "WOULD_WRITE", "MAX_REPORT_DEPTH", "MAX_REPORT_VIOLATIONS", "CODE_PATTERN",
            "LEAK_PATTERNS", "_Tally", "_stopper_axis", "_stopper_code", "_stopper_tally",
            "_scan_node", "_scan_mapping",
            "_leaks", "_safe_path", "_string_violation", "report_violations"}, base_ns())
        audit = harvest("audit.src", {"VIDEO_FIELDS", "record_metadata_change"},
                        dict(base_ns(), Jsonb=lambda value: value))
        return audit, automation, auto, causes, catalog

    return (vars(admin_audit_events), vars(automation), vars(face_cast_auto),
            vars(face_cast_causes), vars(performer_catalog))


AUDIT, AUTOMATION, AUTO, CAUSES, CATALOG = _stage()

SRC_AUTOMATION = _source("common/automation.py", "automation.src")
SRC_AUTO = _source("common/face_cast_auto.py", "face_cast_auto.src")
SRC_CAUSES = _source("common/face_cast_causes.py", "face_cast_causes.src")


# --------------------------------------------------------------------------- #
# synthetic storage
# --------------------------------------------------------------------------- #


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class AuditDb:
    """``admin_audit_events`` for the one query the cast protection issues.

    The predicates are *applied*, not required: a statement that does not ask
    ``changes -> 'performers' IS NOT NULL`` gets every row, exactly as PostgreSQL would, so the
    regression this suite exists for produces a wrong answer instead of an exception.
    """

    def __init__(self, events=()):
        self.events = [dict(event) for event in events]
        self.statements: list[str] = []
        self.params: list = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        self.params.append(params)
        if not text.startswith("SELECT changes FROM admin_audit_events"):
            raise AssertionError(f"synthetic audit refuses unknown SQL: {text[:90]}")
        rows = [event for event in self.events
                if str(event["object_id"]) == str((params or (None,))[0])]
        if "object_type = 'video'" in text:
            rows = [row for row in rows if row["object_type"] == "video"]
        if "event_type = 'metadata_update'" in text:
            rows = [row for row in rows if row["event_type"] == "metadata_update"]
        if "changes -> 'performers' IS NOT NULL" in text:
            rows = [row for row in rows if "performers" in _as_dict(row["changes"])]
        rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
        limit = re.search(r"LIMIT (\d+)", text)
        if limit:
            rows = rows[:int(limit.group(1))]
        return _Cursor([(row["changes"],) for row in rows])


def _as_dict(changes):
    """The jsonb value as a mapping, whichever side of the driver it arrived on."""
    # psycopg 3.2.10 carries the value on ``.obj`` (resolver/sync requirements.lock, and what the
    # green test_metadata_enrichment reads); this suite's own wrapper carries it on ``.adapted``.
    # Both shapes are unwrapped, so the read is correct on the runner without loosening either one.
    unwrapped = getattr(changes, "obj", None)
    if unwrapped is None:
        unwrapped = getattr(changes, "adapted", changes)
    if isinstance(unwrapped, (str, bytes)):
        return json.loads(unwrapped)
    return dict(unwrapped or {})


def event(video_id="v-1", *, created_at=1, audit_id=1, changes=None,
           object_type="video", event_type="metadata_update"):
    """One journal row. ``changes=None`` is the cast removal this suite argues about."""
    body = {"performers": {"before": ["Alpha One"], "after": []}} if changes is None else changes
    return {"object_id": video_id, "object_type": object_type, "event_type": event_type,
            "created_at": created_at, "id": audit_id, "changes": body}


def cast_claim(name="Alpha One", *, video_id="v-1", performer_id="p-1", proposal_id="pr-1"):
    """A queued ``cast`` claim, in the shape the pass reads out of ``video_proposals``."""
    return {"proposal_id": proposal_id, "video_id": video_id, "performer_id": performer_id,
            "kind": "cast", "payload": {"performer_name": name}, "evidence": {},
            "confidence": 0.9, "source": "synthetic", "source_ref": "s-1"}


def moved(field, before, after):
    """What the audit writer stores for one field that changed."""
    return {field: {"before": before, "after": after, "before_overridden": False,
                    "after_overridden": False}}


def cast_edit(before, after, **kwargs):
    return event(changes=moved("performers", before, after), **kwargs)


class ProposalState:
    """The one ``automation_proposal_state`` row a claim can have."""

    def __init__(self, *, rule_id="auto_apply.confirmed_scene_credit", decision="review",
                 evaluated_hash="", next_attempt_at=None):
        self.row = (rule_id, decision, evaluated_hash, next_attempt_at)

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        if "FROM automation_proposal_state WHERE proposal_id = %s" not in text:
            raise AssertionError(f"synthetic state refuses unknown SQL: {text[:90]}")
        return _Cursor([self.row])


class NoState:
    def execute(self, sql, params=None):
        return _Cursor([])


class DecisionAudit:
    """``face_cast_decisions_audit`` for the replay guard's single read."""

    def __init__(self, rows=()):
        self.rows = [dict(row) for row in rows]
        self.statements: list[str] = []
        self.params: list = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        self.params.append(params)
        if "FROM face_cast_decisions_audit" not in text:
            raise AssertionError(f"synthetic audit refuses unknown SQL: {text[:90]}")
        job, performer = str(params[0]), str(params[1])
        rows = [row for row in self.rows
                if str(row["job_id"]) == job and str(row["performer_id"]) == performer]
        if "mode = 'auto'" in text:
            rows = [row for row in rows if row["mode"] == "auto"]
        return _Cursor([(row["decision_id"], row["outcome"], row.get("cast_before"),
                         row.get("cast_after"), row.get("added_names"), row.get("cast_action"),
                         row.get("reverted_at")) for row in rows])


def decision_row(outcome, *, job_id="j-1", performer_id="p-1", mode="auto", decision_id=7,
                 reverted_at=None, cast_before=("Alpha One",), cast_after=(),
                 added_names=(), cast_action=None):
    return {"job_id": job_id, "performer_id": performer_id, "mode": mode,
            "decision_id": decision_id, "outcome": outcome, "reverted_at": reverted_at,
            "cast_before": list(cast_before), "cast_after": list(cast_after),
            "added_names": list(added_names), "cast_action": cast_action}


class QueueDb:
    """Answers the pending-queue grouping and nothing else."""

    def __init__(self, groups):
        self.groups = dict(groups)
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        if text != " ".join(str(AUTOMATION["_PENDING_CONCLUSIONS_SQL"]).split()):
            raise AssertionError(f"synthetic queue refuses unknown SQL: {text[:90]}")
        return _Cursor(sorted(self.groups.items()))


class Verdict:
    """The three fields of ``Evaluation`` that the aggregators read."""

    def __init__(self, rule_id, decision, reason="synthetic", details=None):
        self.rule_id = rule_id
        self.decision = decision
        self.reason = reason
        self.details = dict(details or {})


def report_skeleton():
    """The counters a pass keeps, taken from the report the engine itself builds."""
    return {key: value for key, value in AUTOMATION["_idle_report"](dry_run=True).items()
            if key not in {"dry_run", "stopped", "stop_error", "busy", "samples"}}


# --------------------------------------------------------------------------- #
# the protection for a hand-deleted cast name
# --------------------------------------------------------------------------- #


class ManualRemovalTest(unittest.TestCase):
    def removal(self, store, record=None):
        return AUTOMATION["_manual_removal"](store, record or cast_claim(), {"id": "v-1"})

    def test_a_removed_name_protects_the_film(self):
        self.assertTrue(self.removal(AuditDb([cast_edit(["Alpha One"], ["Beta Two"])])))

    def test_an_unrelated_later_edit_does_not_retire_the_removal(self):
        """The bug the fix is for: a newer row about the title says nothing about the cast."""
        store = AuditDb([cast_edit(["Alpha One"], [], audit_id=1, created_at=10),
                         event(audit_id=2, created_at=20, changes=moved("title", "Old", "New"))])
        self.assertTrue(self.removal(store),
                        "a later title edit let the rule put a hand-deleted name back")

    def test_a_later_tags_or_studio_edit_says_nothing_about_the_cast_either(self):
        store = AuditDb([
            cast_edit(["Alpha One", "Zoë Q"], ["Zoë Q"], audit_id=1, created_at=10),
            event(audit_id=2, created_at=20, changes=moved("tags", ["a"], ["a", "b"])),
            event(audit_id=3, created_at=30, changes=moved("studio", "S1", "S2")),
        ])
        self.assertTrue(self.removal(store))

    def test_the_last_word_still_comes_from_the_cast(self):
        """Not an over-broad veto: a person who put the name back has released the claim."""
        store = AuditDb([cast_edit(["Alpha One"], [], audit_id=1, created_at=10),
                         cast_edit([], ["Alpha One"], audit_id=2, created_at=30)])
        self.assertFalse(self.removal(store))

    def test_a_later_cast_edit_that_keeps_the_name_releases_it(self):
        store = AuditDb([cast_edit(["Alpha One", "Beta Two"], ["Beta Two"],
                                   audit_id=1, created_at=10),
                         cast_edit(["Beta Two"], ["Beta Two", "Alpha One"],
                                   audit_id=2, created_at=20)])
        self.assertFalse(self.removal(store))

    def test_the_premise_holds_in_the_audit_writer_itself(self):
        """The writer really does omit a field that did not move - which is the whole defect."""
        inserts = []

        class Recording:
            def execute(self, sql, params=None):
                inserts.append(params)
                return types.SimpleNamespace(rowcount=1)

        before = {"performers": ["Alpha One", "Beta Two"], "tags": ["x"], "title": "T"}
        after = {"performers": ["Alpha One", "Beta Two"], "tags": ["x", "y"], "title": "T2"}
        self.assertTrue(AUDIT["record_metadata_change"](
            Recording(), job_id="j-1", video_id="v-1", before=before, after=after,
            before_overrides={}, after_overrides={}, fields=["performers", "tags", "title"]))
        stored = _as_dict(inserts[0][3])
        self.assertEqual(sorted(stored), ["tags", "title"])
        self.assertNotIn("performers", stored,
                         "the writer now journals an untouched cast, so the newest audit row is"
                         " no longer a statement about the cast")

    def test_a_wrapped_jsonb_value_reads_as_the_mapping_it_carries(self):
        """The driver hands the column back wrapped; the test's fake does not."""
        class Wrapped:
            adapted = {"performers": {"before": ["Alpha One"], "after": []}}

        self.assertEqual(sorted(_as_dict(Wrapped())), ["performers"])

    def test_a_history_that_never_mentioned_the_cast_is_not_a_removal(self):
        store = AuditDb([event(changes=moved("title", "Old", "New"))])
        self.assertFalse(self.removal(store))

    def test_an_empty_audit_history_is_not_a_removal(self):
        self.assertFalse(self.removal(AuditDb([])))

    def test_another_object_is_not_this_films_cast(self):
        store = AuditDb([
            cast_edit(["Alpha One"], [], video_id="v-2"),
            cast_edit(["Alpha One"], [], event_type="source_settings_update"),
            cast_edit(["Alpha One"], [], object_type="performer"),
        ])
        self.assertFalse(self.removal(store))

    def test_a_name_is_matched_the_way_the_catalogue_folds_it(self):
        """The claim names the person one way and the editor wrote the name another."""
        store = AuditDb([cast_edit(["Alpha One", "Zoë Q"], ["Alpha One"])])
        self.assertTrue(self.removal(store, cast_claim("ZOE Q")))
        self.assertFalse(self.removal(store, cast_claim("ALPHA ONE")))

    def test_a_name_that_stayed_on_the_film_is_not_a_removal(self):
        store = AuditDb([cast_edit(["Alpha One", "Beta Two"], ["Beta Two"])])
        self.assertFalse(self.removal(store, cast_claim("Beta Two")))

    def test_malformed_changes_answer_no_and_do_not_raise(self):
        for body in ({"performers": None}, {"performers": []}, {"performers": "Alpha One"},
                     {"performers": {"before": "Alpha One"}}, {}):
            with self.subTest(body=body):
                self.assertFalse(self.removal(AuditDb([event(changes=body)])))

    def test_the_json_column_may_arrive_as_text(self):
        store = AuditDb([event(changes=json.dumps(moved("performers", ["Alpha One"], [])))])
        self.assertTrue(self.removal(store))

    def test_the_claim_name_comes_from_the_supported_payload_keys(self):
        for key in ("performer_name", "candidate", "normalized"):
            with self.subTest(key=key):
                record = cast_claim()
                record["payload"] = {key: "Alpha One"}
                self.assertTrue(self.removal(AuditDb([cast_edit(["Alpha One"], [])]), record))

    def test_a_claim_without_a_name_asks_the_database_nothing(self):
        store = AuditDb([cast_edit(["Alpha One"], [])])
        self.assertFalse(self.removal(store, cast_claim(video_id="v-1") | {"payload": {}}))
        self.assertEqual(store.statements, [])

    def test_the_lookup_asks_only_for_the_last_speech_about_this_films_cast(self):
        store = AuditDb([cast_edit(["Alpha One"], [])])
        self.removal(store, cast_claim("Alpha One"))
        self.assertEqual(len(store.statements), 1)
        text = store.statements[0]
        for promise in ("object_type = 'video'", "event_type = 'metadata_update'",
                        "changes -> 'performers' IS NOT NULL",
                        "ORDER BY created_at DESC, id DESC LIMIT 1"):
            self.assertIn(promise, text)
        self.assertEqual(store.params, [("v-1",)])
        self.assertNotIn("Alpha One", text, "a person's name reached the statement")


# --------------------------------------------------------------------------- #
# AUTO: the same job decides about the same person once
# --------------------------------------------------------------------------- #


class ReplayGuardTest(unittest.TestCase):
    def replay(self, store, job_id="j-1", performer_id="p-1"):
        return AUTO["_already_recorded_auto_apply"](store, job_id, performer_id)

    def test_a_replayed_job_reports_the_write_instead_of_repeating_it(self):
        store = DecisionAudit([decision_row("applied", cast_after=["Alpha One"],
                                           added_names=["Alpha One"], cast_action="append")])
        result = self.replay(store)
        self.assertEqual(result["outcome"], "already_applied")
        self.assertEqual(result["action"], "noop")
        self.assertEqual(result["cast_after"], ["Alpha One"])
        self.assertEqual(result["decision_id"], 7)

    def test_a_cast_an_operator_reverted_is_not_reapplied(self):
        """The condition changed after the write: the name went back off the film by hand."""
        self.assertEqual(self.replay(DecisionAudit([decision_row("applied",
                                                                 reverted_at=99)]))["outcome"],
                         "already_reverted")

    def test_a_recorded_revert_outcome_stays_reverted(self):
        self.assertEqual(self.replay(DecisionAudit([decision_row("reverted")]))["outcome"],
                         "already_reverted")

    def test_a_recorded_conflict_is_never_overwritten(self):
        self.assertEqual(self.replay(DecisionAudit([decision_row("revert_conflict")]))["outcome"],
                         "revert_conflict")

    def test_a_row_that_recorded_no_outcome_is_not_a_decision(self):
        for outcome in ("blocked", "noop", "shadow", "review", ""):
            with self.subTest(outcome=outcome):
                self.assertIsNone(self.replay(DecisionAudit([decision_row(outcome)])))

    def test_a_job_that_never_decided_about_this_person_decides_now(self):
        self.assertIsNone(self.replay(DecisionAudit([decision_row("applied",
                                                                  performer_id="p-2")])))

    def test_a_shadow_row_does_not_stand_in_for_an_auto_decision(self):
        self.assertIsNone(self.replay(DecisionAudit([decision_row("applied", mode="shadow")])))

    def test_an_audit_history_with_no_rows_is_not_a_replay(self):
        self.assertIsNone(self.replay(DecisionAudit([])))

    def test_the_guard_is_keyed_on_the_job_the_performer_and_auto_mode(self):
        store = DecisionAudit([decision_row("applied")])
        self.replay(store)
        self.assertIn("WHERE job_id = %s AND performer_id = %s AND mode = 'auto'",
                      store.statements[0])
        self.assertEqual(store.params[0], ("j-1", "p-1"))

    def test_the_terminal_set_is_exactly_what_counts_as_decided(self):
        self.assertEqual(set(AUTO["TERMINAL_AUTO_OUTCOMES"]),
                         {"applied", "already_in_cast", "reverted", "revert_conflict"})
        self.assertNotIn("already_applied", set(AUTO["TERMINAL_AUTO_OUTCOMES"]),
                         "a replay answer became a stored outcome, so a replay could re-decide")


# --------------------------------------------------------------------------- #
# AUTO: the answers given around the chain
# --------------------------------------------------------------------------- #


def auto_settings(**overrides):
    settings = {"db_status": "ok", "auto_mode": "auto", "auto_mode_wanted": "auto",
                "auto_apply_enabled": True}
    settings.update(overrides)
    return settings


class RefuseBeforeGatesTest(unittest.TestCase):
    def refuse(self, settings, *, job_mode=None, level="auto", performer_id="p-1"):
        return AUTO["refuse_before_gates"](settings, job_mode, level=level,
                                           performer_id=performer_id)

    def test_an_unreadable_setting_refuses_rather_than_guessing(self):
        mode, refusal = self.refuse(auto_settings(db_status="unavailable"))
        self.assertEqual(refusal["reason"], "settings_unavailable")
        self.assertFalse(refusal["changed"])
        self.assertNotEqual(mode, "auto")

    def test_a_non_auto_decision_is_not_the_pipelines_business(self):
        for level in ("manual", "no_result", "shadow", ""):
            with self.subTest(level=level):
                self.assertEqual(self.refuse(auto_settings(), level=level)[1]["reason"],
                                 "decision_not_auto")

    def test_a_claim_about_nobody_is_not_a_cast(self):
        self.assertEqual(self.refuse(auto_settings(), performer_id="")[1]["reason"],
                         "decision_not_auto")
        self.assertIsNone(self.refuse(auto_settings(), performer_id="p-1")[1])

    def test_a_pipeline_the_operator_turned_off_stays_off(self):
        mode, refusal = self.refuse(auto_settings(auto_mode="off", auto_mode_wanted="off"))
        self.assertEqual((refusal["reason"], mode), ("mode_off", "off"))

    def test_a_mode_the_panel_moved_while_the_job_ran_narrows_the_job(self):
        """A job that began in SHADOW cannot be widened by a switch to AUTO."""
        self.assertEqual(AUTO["job_write_mode"]("auto", "shadow"), "shadow")
        self.assertEqual(AUTO["job_write_mode"]("off", "shadow"), "shadow")
        self.assertEqual(AUTO["job_write_mode"]("auto", "off"), "off")

    def test_a_wanted_mode_the_database_does_not_answer_for_still_reaches_the_chain(self):
        mode, refusal = self.refuse(auto_settings(auto_mode="off", auto_mode_wanted="auto"))
        self.assertEqual(mode, "off")
        self.assertIsNone(refusal)

    def test_an_open_switch_leaves_the_decision_to_the_chain(self):
        self.assertIsNone(self.refuse(auto_settings())[1])

    def test_the_switch_answers_are_not_gates_of_the_chain(self):
        """The chain's precedence table ranks gates; the mode switch stands outside it."""
        gate_order = set(CAUSES["GATE_ORDER"])
        self.assertTrue({"mode_off", "settings_unavailable", "kill_switch_off"}.isdisjoint(
            gate_order))
        self.assertEqual(CAUSES["_stopper_axis"]("decision_not_auto"), "switch",
                         "the switch was filed as a gate, which is the confusion being removed")


# --------------------------------------------------------------------------- #
# the stored conclusion of a claim that is not work again
# --------------------------------------------------------------------------- #


class SettledConclusionTest(unittest.TestCase):
    VERSION = 4

    def hash_of(self, record=None, version=None):
        return AUTOMATION["_payload_hash"](record or cast_claim(),
                                           self.VERSION if version is None else version)

    def settled(self, store, *, record=None, rule_id=None, now=1000.0, version=None):
        return AUTOMATION["_settled_conclusion"](
            store, record or cast_claim(), self.VERSION if version is None else version, now,
            rule_id=rule_id)

    def state(self, decision, *, rule_id="r-1", next_attempt_at=None, record=None, version=None):
        return ProposalState(rule_id=rule_id, decision=decision, next_attempt_at=next_attempt_at,
                             evaluated_hash=self.hash_of(record, version))

    def test_an_unchanged_claim_answers_with_the_conclusion_that_was_reached(self):
        for decision, due in (("review", None), ("defer", 5000.0), ("reject", None)):
            with self.subTest(decision=decision):
                store = self.state(decision, next_attempt_at=due)
                self.assertEqual(self.settled(store, rule_id="r-1"), decision)

    def test_a_waiting_claim_reports_the_wait_while_it_is_not_due(self):
        self.assertEqual(self.settled(self.state("defer", next_attempt_at=5000.0),
                                      rule_id="r-1"), "defer")

    def test_a_deferral_whose_retry_came_due_is_work_again(self):
        self.assertIsNone(self.settled(self.state("defer", next_attempt_at=500.0),
                                       rule_id="r-1", now=1000.0))

    def test_a_deferral_without_a_time_is_work_again(self):
        self.assertIsNone(self.settled(self.state("defer"), rule_id="r-1"))

    def test_a_retry_timestamp_may_arrive_as_a_datetime(self):
        class Moment:
            def timestamp(self):
                return 5000.0

        self.assertEqual(self.settled(self.state("defer", next_attempt_at=Moment()),
                                      rule_id="r-1"), "defer")

    def test_a_claim_whose_inputs_moved_is_evaluated_again(self):
        record = cast_claim("Alpha One")
        store = self.state("review", record=record)
        self.assertIsNone(self.settled(store, record=cast_claim("Beta Two"), rule_id="r-1"))

    def test_a_newer_rule_version_retires_the_earlier_conclusion(self):
        store = self.state("review", version=self.VERSION + 1)
        self.assertIsNone(self.settled(store, rule_id="r-1", version=self.VERSION))

    def test_a_different_rule_answering_now_is_not_the_stored_conclusion(self):
        store = self.state("review", rule_id="review.cast_conflict")
        self.assertIsNone(self.settled(store, rule_id="auto_apply.confirmed_scene_credit"))

    def test_an_unscoped_call_reads_whichever_rule_answered(self):
        self.assertEqual(self.settled(self.state("reject")), "reject")

    def test_a_claim_never_decided_is_not_settled(self):
        self.assertIsNone(self.settled(NoState(), rule_id="r-1"))

    def test_the_three_waiting_states_are_three_different_answers(self):
        """The reason the answer is a decision and not a flag: they need different fixes."""
        answers = {self.settled(self.state(decision, next_attempt_at=5000.0
                                           if decision == "defer" else None), rule_id="r-1")
                   for decision in ("review", "defer", "reject")}
        self.assertEqual(answers, {"review", "defer", "reject"})

    def test_the_hash_really_moves_with_the_inputs_it_claims_to(self):
        base = self.hash_of()
        for field, value in (("payload", {"performer_name": "Beta Two"}),
                             ("evidence", {"note": "second look"}),
                             ("confidence", 0.2), ("source", "other")):
            with self.subTest(field=field):
                record = cast_claim()
                record[field] = value
                self.assertNotEqual(self.hash_of(record), base)
        self.assertNotEqual(self.hash_of(version=self.VERSION + 1), base)


# --------------------------------------------------------------------------- #
# the catalog dry-run, split by cause
# --------------------------------------------------------------------------- #


class DryRunCauseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real_policy = AUTOMATION.get("_should_archive_optional")
        AUTOMATION["_should_archive_optional"] = _asked_archive_policy

    @classmethod
    def tearDownClass(cls):
        if cls.real_policy is None:
            AUTOMATION.pop("_should_archive_optional", None)
        else:
            AUTOMATION["_should_archive_optional"] = cls.real_policy

    def setUp(self):
        ARCHIVE_ASKS.clear()

    def preview(self, decision, *, rule_id="review.name_unresolved", optional=False):
        record = cast_claim()
        if optional:
            record["payload"]["optional"] = True
        report = report_skeleton()
        AUTOMATION["_count_dry_run"](report, NoState(), record, Verdict(rule_id, decision))
        return report

    def test_a_would_write_is_not_a_missing_write(self):
        report = self.preview("auto_apply")
        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(report["no_writes"], {})
        self.assertEqual(ARCHIVE_ASKS, [])

    def test_a_held_review_is_counted_as_a_review_and_explained(self):
        report = self.preview("review")
        self.assertEqual(report["review"], 1)
        self.assertEqual(report["no_writes"], {"not_a_write|review.name_unresolved|review": 1})

    def test_a_refused_claim_and_a_waiting_claim_are_different_answers(self):
        self.assertEqual(self.preview("reject")["no_writes"],
                         {"not_a_write|review.name_unresolved|reject": 1})
        self.assertEqual(self.preview("defer")["no_writes"],
                         {"not_a_write|review.name_unresolved|defer": 1})

    def test_an_optional_review_is_archived_history_not_manual_work(self):
        report = self.preview("review", rule_id="review.cast_conflict", optional=True)
        self.assertEqual((report["archived"], report["review"]), (1, 0))
        self.assertEqual(report["no_writes"], {"not_a_write|review.cast_conflict|archive": 1})

    def test_the_archive_policy_is_asked_only_about_a_decision_it_answers_for(self):
        for decision in ("auto_apply", "reject", "defer"):
            self.preview(decision)
        self.assertEqual(ARCHIVE_ASKS, [])
        self.preview("review")
        self.assertEqual(ARCHIVE_ASKS, [("review.name_unresolved", "review")])

    def test_two_rules_are_two_causes_not_one_number(self):
        report = report_skeleton()
        for rule_id in ("review.name_unresolved", "review.cast_conflict"):
            AUTOMATION["_count_dry_run"](report, NoState(), cast_claim(),
                                         Verdict(rule_id, "review"))
        self.assertEqual(report["review"], 2)
        self.assertEqual(sorted(report["no_writes"]),
                         ["not_a_write|review.cast_conflict|review",
                          "not_a_write|review.name_unresolved|review"])

    def test_a_settled_claim_is_named_by_its_stored_conclusion(self):
        report = report_skeleton()
        AUTOMATION["_note_no_write"](report, "settled", "review.cast_conflict", "defer")
        AUTOMATION["_note_no_write"](report, "out_of_scope", "review.cast_conflict")
        self.assertEqual(report["no_writes"], {"settled|review.cast_conflict|defer": 1,
                                              "out_of_scope|review.cast_conflict": 1})

    def test_a_cause_never_names_a_film_a_proposal_or_a_person(self):
        report = report_skeleton()
        for parts in (("not_a_write", "review.x", "review"), ("settled", "review.x", "reject"),
                      ("out_of_scope", "review.x", None)):
            AUTOMATION["_note_no_write"](report, *parts)
        self.assertEqual(len(report["no_writes"]), 3)
        for code in report["no_writes"]:
            self.assertRegex(code, CAUSES["CODE_PATTERN"])

    def test_a_report_built_without_the_bucket_still_records_causes(self):
        report = {"review": 0}
        AUTOMATION["_note_no_write"](report, "not_a_write", "r", "review")
        self.assertEqual(report["no_writes"], {"not_a_write|r|review": 1})

    def test_the_per_rule_tally_now_covers_a_dry_run_too(self):
        report = report_skeleton()
        for decision in ("review", "review", "defer"):
            AUTOMATION["_tally_rule_decision"](
                report, Verdict("review.cast_conflict" if decision == "review"
                                else "defer.no_data", decision))
        self.assertEqual(report["rules"], {"review.cast_conflict": {"review": 2},
                                           "defer.no_data": {"defer": 1}})

    def test_the_preview_groups_the_rows_it_never_looked_at(self):
        store = QueueDb({"review": 12, "defer": 3, "unsettled": 180})
        self.assertEqual(AUTOMATION["_pending_by_conclusion"](store),
                         {"review": 12, "defer": 3, "unsettled": 180})

    def test_the_grouping_reads_the_pending_queue_without_touching_a_person(self):
        store = QueueDb({})
        self.assertEqual(AUTOMATION["_pending_by_conclusion"](store), {})
        text = " ".join(store.statements[0].split())
        for promise in ("FROM video_proposals p", "LEFT JOIN automation_proposal_state s",
                        "coalesce(s.decision, 'unsettled')", "WHERE p.status = 'pending'",
                        "GROUP BY 1"):
            self.assertIn(promise, text)
        self.assertNotIn("performer_id", text)
        self.assertNotIn("payload", text)

    def test_an_idle_pass_reports_the_new_buckets_rather_than_omitting_them(self):
        idle = AUTOMATION["_idle_report"](dry_run=True)
        self.assertEqual(idle["no_writes"], {})
        self.assertIsNone(idle["pending_by_conclusion"],
                          "an unread grouping must not read as an empty one")
        self.assertEqual(AUTOMATION["_idle_report"](stopped=True)["no_writes"], {})

    def test_a_preview_answers_for_rows_it_did_not_read_and_a_write_pass_does_not(self):
        body = _func_source(SRC_AUTOMATION, "run")
        self.assertRegex(
            body, r'if dry_run:\n(?: *#.*\n)* *report\["pending_by_conclusion"\]'
                  r" = _pending_by_conclusion\(conn\)")
        self.assertIn('"no_writes": {}', body)
        self.assertIn('"pending_by_conclusion": None', body)

    def test_every_no_write_reason_the_engine_records_is_a_known_one(self):
        """A fourth stop means a new code here, so the buckets cannot drift apart silently."""
        body = _func_source(SRC_AUTOMATION, "_process_claim_record")
        self.assertEqual(set(re.findall(r'_note_no_write\(report, "([a-z_]+)"', body)),
                         {"out_of_scope", "settled"})
        self.assertEqual(re.findall(r'_note_no_write\(report, "([a-z_]+)"',
                                    _func_source(SRC_AUTOMATION, "_count_dry_run")),
                         ["not_a_write"])


# --------------------------------------------------------------------------- #
# the face-cast dry-run: what stopped the write
# --------------------------------------------------------------------------- #


def cause_item(reason=None, *, verdict="blocked", video_id="v-1", job_id="j-1"):
    """One row of the reused dry-run's ``items``, as the preview itself builds it."""
    return {"job_id": job_id, "video_id": video_id, "verdict": verdict, "reason": reason}


class NoWriteCausesTest(unittest.TestCase):
    def code(self, item):
        return CAUSES["_stopper_code"](item)

    def test_the_switch_is_not_a_gate(self):
        for reason in CAUSES["SWITCH_REFUSALS"]:
            with self.subTest(reason=reason):
                self.assertEqual(self.code(cause_item(reason)), f"switch|{reason}")

    def test_a_job_that_already_decided_is_its_own_answer(self):
        for reason in CAUSES["ALREADY_DECIDED_REFUSALS"]:
            with self.subTest(reason=reason):
                self.assertEqual(self.code(cause_item(reason)), f"already_decided|{reason}")

    def test_the_pilots_cap_is_the_operators_number_not_a_gate(self):
        self.assertEqual(self.code(cause_item("pilot_apply_cap_reached")),
                         "operator_cap|pilot_apply_cap_reached")

    def test_a_gate_of_the_chain_stays_a_gate(self):
        for reason in CAUSES["GATE_ORDER"]:
            if reason in CAUSES["SWITCH_REFUSALS"]:
                continue  # the switch answers first; see the test below
            with self.subTest(reason=reason):
                self.assertEqual(CAUSES["_stopper_axis"](reason), "gate")
                self.assertEqual(self.code(cause_item(reason)), f"gate|{reason}")

    def test_the_switch_outranks_the_gate_it_shadows(self):
        """``decision_not_auto`` is in the chain's table and is still the switch's answer."""
        self.assertIn("decision_not_auto", CAUSES["GATE_ORDER"])
        self.assertEqual(self.code(cause_item("decision_not_auto")), "switch|decision_not_auto")

    def test_an_answer_the_axis_never_heard_of_is_still_counted(self):
        for reason in ("unknown_video", "a_reason_nobody_has_written_yet"):
            with self.subTest(reason=reason):
                self.assertEqual(self.code(cause_item(reason)),
                                 f"outside_the_chain|{reason}")

    def test_a_verdict_without_a_reason_is_counted_by_the_verdict(self):
        self.assertEqual(self.code(cause_item(None, verdict="not_found")),
                         "outside_the_chain|not_found")

    def test_a_decision_with_nothing_to_say_is_not_silence(self):
        self.assertEqual(self.code({"job_id": "j-1", "video_id": "v-1"}), "answer_absent")

    def test_a_would_write_is_the_one_answer_that_is_not_a_stop(self):
        self.assertEqual(self.code({"verdict": "would_apply", "reason": None,
                                    "video_id": "v-1"}), CAUSES["WOULD_WRITE"])
        for family in (CAUSES["SWITCH_REFUSALS"], CAUSES["ALREADY_DECIDED_REFUSALS"],
                       CAUSES["OPERATOR_CAP_REFUSALS"]):
            self.assertNotIn(CAUSES["WOULD_WRITE"], family)

    def test_a_film_counted_twice_is_still_one_film(self):
        tally = CAUSES["_stopper_tally"]([
            cause_item("mode_off", video_id="v-1"),
            cause_item("mode_off", video_id="v-1", job_id="j-2"),
            cause_item("already_applied", video_id="v-2"),
        ])
        self.assertEqual(tally.as_dict(), {"switch|mode_off": {"decisions": 2, "films": 1},
                                           "already_decided|already_applied":
                                               {"decisions": 1, "films": 1}})
        self.assertEqual(tally.distinct_films(), 2)

    def test_a_row_without_a_film_is_not_a_film(self):
        self.assertEqual(CAUSES["_stopper_tally"]([
            cause_item("mode_off", video_id=""),
            {"job_id": "j-1", "video_id": None, "verdict": "blocked"}]).as_dict(), {})

    def test_a_switch_only_cohort_reads_differently_from_a_gate_only_one(self):
        """The finding the brief asked for: every gate open, the switch closed, nothing cast."""
        switched = CAUSES["_stopper_tally"]([cause_item("mode_off", video_id=f"v-{n}")
                                             for n in range(4)]).as_dict()
        gated = CAUSES["_stopper_tally"]([cause_item("manual_override_present",
                                                     video_id=f"v-{n}") for n in range(4)]).as_dict()
        self.assertEqual(list(switched), ["switch|mode_off"])
        self.assertEqual(list(gated), ["gate|manual_override_present"])
        self.assertEqual(switched["switch|mode_off"], {"decisions": 4, "films": 4})

    def test_a_cohort_that_would_write_says_so_instead_of_reporting_nothing(self):
        tally = CAUSES["_stopper_tally"]([
            cause_item(None, verdict="would_apply", video_id="v-1"),
            cause_item("mode_off", video_id="v-2")]).as_dict()
        self.assertEqual(tally, {CAUSES["WOULD_WRITE"]: {"decisions": 1, "films": 1},
                                 "switch|mode_off": {"decisions": 1, "films": 1}})

    def test_the_assembled_report_carries_the_new_bucket_next_to_the_old_two(self):
        body = _func_source(SRC_CAUSES, "_assemble")
        self.assertIn('"no_write_causes": _stopper_tally(items).as_dict()', body)
        self.assertIn('"chain_first_refusal": first.as_dict()', body)
        self.assertIn('"co_occurring_causes": causes.as_dict()', body)

    def test_the_new_bucket_is_tallied_from_the_reused_dry_run_alone(self):
        """No second gate implementation: the axis reads the preview's own verdicts."""
        self.assertNotIn("auto.", _func_source(SRC_CAUSES, "_stopper_tally")
                         + _func_source(SRC_CAUSES, "_stopper_code")
                         + _func_source(SRC_CAUSES, "_stopper_axis"))
        walk = SRC_CAUSES.split("def cohort_cause_diagnostics")[1]
        self.assertIn("actual, _ = _grouped(", walk)


# --------------------------------------------------------------------------- #
# the emission guard, for the codes the new axis invents
# --------------------------------------------------------------------------- #


class CauseEmissionGuardTest(unittest.TestCase):
    def axis_codes(self):
        reasons = list(CAUSES["SWITCH_REFUSALS"]) + list(CAUSES["ALREADY_DECIDED_REFUSALS"])
        reasons += list(CAUSES["OPERATOR_CAP_REFUSALS"]) + list(CAUSES["GATE_ORDER"])
        reasons += ["unknown_video", "not_found", "", "a_reason_nobody_has_written_yet"]
        return [CAUSES["_stopper_code"](cause_item(reason)) for reason in reasons]

    def test_every_code_the_axis_emits_is_a_code(self):
        for code in self.axis_codes() + [CAUSES["WOULD_WRITE"], "answer_absent"]:
            with self.subTest(code=code):
                self.assertRegex(code, CAUSES["CODE_PATTERN"])

    def test_the_axis_stays_inside_the_reports_own_depth(self):
        for code in self.axis_codes():
            with self.subTest(code=code):
                self.assertLessEqual(len(code.split("|")), 3)
                self.assertLessEqual(len(code), 64)
        self.assertGreaterEqual(CAUSES["MAX_REPORT_DEPTH"], 4)

    def test_a_bucket_of_codes_passes_the_shape_check(self):
        bucket = {code: {"decisions": 1, "films": 1} for code in self.axis_codes()}
        self.assertEqual(CAUSES["report_violations"]({"no_write_causes": bucket}), [])

    def test_a_code_carrying_a_name_is_refused(self):
        """The guard is why this bucket may ship in the release image at all."""
        self.assertTrue(CAUSES["report_violations"](
            {"no_write_causes": {"gate|Zoë Q": {"decisions": 1, "films": 1}}}))

    def test_a_code_carrying_a_url_or_an_identifier_is_refused(self):
        for value in ("gate|https://stashdb.test/x", "gate|Bearer-abcdefghij",
                      "gate|telegram:-1001234567890:55"):
            with self.subTest(value=value):
                self.assertTrue(CAUSES["report_violations"](
                    {"no_write_causes": {value: {"decisions": 1, "films": 1}}}))

    def test_the_bucket_ships_no_person_data_in_its_own_shape(self):
        tally = CAUSES["_stopper_tally"]([cause_item("mode_off", video_id="v-1", job_id="j-1"),
                                          cause_item("already_applied", video_id="v-1")])
        shaped = tally.as_dict()
        self.assertEqual(sorted(shaped), ["already_decided|already_applied", "switch|mode_off"])
        for counts in shaped.values():
            self.assertEqual(sorted(counts), ["decisions", "films"])
            self.assertNotIn("v-1", str(counts))
            self.assertNotIn("j-1", str(counts))

    def test_every_refusal_the_preview_can_return_has_a_home_in_the_axis(self):
        """A new refusal code must be classified, not quietly filed under unknown."""
        classified = (set(CAUSES["SWITCH_REFUSALS"]) | set(CAUSES["ALREADY_DECIDED_REFUSALS"])
                      | set(CAUSES["OPERATOR_CAP_REFUSALS"]) | set(CAUSES["GATE_ORDER"]))
        preview = _func_source(SRC_AUTO, "dry_run_cast_qualification")
        literals = set(re.findall(r'"reason": "([a-z_]+)"', preview))
        literals |= set(re.findall(r'\breason="([a-z_]+)"', preview))
        self.assertTrue(literals, "the preview no longer refuses by literal, so this tripped")
        self.assertEqual(literals - classified, {"unknown_video"},
                         "a literal refusal left the axis and nobody decided where it belongs")
        for literal in set(re.findall(r'_noop\(mode, "([a-z_]+)"\)', SRC_AUTO)):
            self.assertIn(literal, classified)


if __name__ == "__main__":
    unittest.main(verbosity=2)
