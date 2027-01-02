"""rcapi844 - integration regressions for the v0.8.44 cut (#60 photo-conflict + #61 cast).

Two runtimes, one file. Under GitHub CI the sources are read from the repository
tree; under the isolated ``testguard`` sandbox (no network, no database, no project
imports) the very same files are read from ``*.src`` fixtures staged alongside this
test. A check whose file is reachable in neither place is skipped, never passed on
absence - "no data is not a proof".

Nothing here touches production or a real catalog: it reads the shipped text of the
two integrated changes and pins the properties the release depends on, the ones no
single source PR could assert because each only sees its own half:

* the manual-cast edit protection (#61) and the shared-name artwork retraction (#60)
  are BOTH present after the merge - one re-integration cannot silently drop the other;
* the #60 list guard only ever retracts a photo flag, it never enables one, so a shared
  display name cannot get its artwork URL back through the list;
* the #61 ``_state_matches`` -> ``_settled_conclusion`` rename left no stale reference;
* the standard version bump agrees across the whole release train and no stale
  pre-release tag survived it.

Synthetic only: file text, invented names in comments. No performer, film, id or secret.
"""

from __future__ import annotations

import ast
import json
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(HERE)


def _read(repo_relpath: str) -> str | None:
    """Text of a tracked file: from the repo tree under CI, from a staged fixture in the sandbox.

    Returns ``None`` when neither is reachable (a sandbox run that was not handed the file),
    so callers skip rather than assert on a missing file.
    """
    real = os.path.join(_REPO, repo_relpath)
    if os.path.isfile(real):
        with open(real, encoding="utf-8") as handle:
            return handle.read()
    fixture = os.path.join(HERE, repo_relpath.replace("/", "_") + ".src")
    if os.path.isfile(fixture):
        with open(fixture, encoding="utf-8") as handle:
            return handle.read()
    return None


def _func_source(source: str, name: str) -> str:
    """The exact text of a top-level (or module-level) function, or "" when absent."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    return ""


class TestBothProtectionsSurviveTheMerge(unittest.TestCase):
    def test_the_manual_cast_edit_predicate_is_still_scoped_to_cast_edits(self):
        source = _read("common/automation.py")
        if source is None:
            self.skipTest("common/automation.py not reachable in this runtime")
        manual = _func_source(source, "_manual_removal")
        self.assertTrue(manual, "_manual_removal must exist to protect a hand-deleted cast")
        # The fix: only an edit that said anything about the cast can retire the decision.
        self.assertIn("changes -> 'performers' IS NOT NULL", manual)
        # Still reads the newest matching row - the predicate was added, the read was not rewritten.
        self.assertIn("ORDER BY created_at DESC, id DESC LIMIT 1", manual)
        # The name must have been present before and gone after, or it is not a removal.
        self.assertIn("name in before and name not in after", manual)

    def test_the_shared_name_retraction_is_still_present_in_the_list(self):
        source = _read("resolver/client_catalog.py")
        if source is None:
            self.skipTest("resolver/client_catalog.py not reachable in this runtime")
        listing = _func_source(source, "_query_performers_from_stats")
        self.assertTrue(listing, "_query_performers_from_stats must exist")
        self.assertIn("shared_canonical_conflicts(", listing)

    def test_the_two_halves_are_in_disjoint_files_so_the_merge_cannot_clobber_either(self):
        auto = _read("common/automation.py")
        catalog = _read("resolver/client_catalog.py")
        if auto is None or catalog is None:
            self.skipTest("both integration sources must be reachable")
        # The cast fix lives only in automation; the artwork guard only in client_catalog.
        # A single merge that dropped one side fails the two tests above, not just this split.
        self.assertNotIn("shared_canonical_conflicts(", auto)
        self.assertNotIn("changes -> 'performers' IS NOT NULL", catalog)


class TestThePhotoGuardOnlyRetracts(unittest.TestCase):
    def test_the_conflict_branch_never_enables_a_photo_flag(self):
        source = _read("resolver/client_catalog.py")
        if source is None:
            self.skipTest("resolver/client_catalog.py not reachable in this runtime")
        listing = _func_source(source, "_query_performers_from_stats")
        self.assertTrue(listing, "_query_performers_from_stats must exist")
        # Guard direction is one way: a conflicted name is demoted, never promoted.
        self.assertIn("has_photo = False", listing)
        self.assertNotIn("has_photo = True", listing)
        # Normalised comparison: casing cannot be used to slip past the guard.
        self.assertRegex(listing, r"performer_name\.strip\(\)\.lower\(\)\s+in\s+conflicts")


class TestTheRenameCompleted(unittest.TestCase):
    def test_no_stale_state_matches_reference_survives_the_settled_conclusion_rename(self):
        source = _read("common/automation.py")
        if source is None:
            self.skipTest("common/automation.py not reachable in this runtime")
        self.assertNotIn("_state_matches", source)
        # The replacement is defined and used (definition + at least one call site).
        self.assertGreaterEqual(source.count("_settled_conclusion"), 2)


class TestTheFixtureReadsReachCi(unittest.TestCase):
    """The class of bug that made the first .44 CI red: a sandbox-only read in a CI-run test.

    ``tests/test_cast67_alias_consent.py`` stages module text either from the repository
    (``_source``) or, in the testguard sandbox, from an untracked ``*.src`` fixture. Reading a
    fixture through the fixture-only ``_text`` helper outside the ``ImportError`` branch is a
    test that can only ever pass in the sandbox - it raises FileNotFoundError on the runner.
    """

    _SANDBOX_ONLY = ('_text("causes.src")', '_text("phash_settings.src")')

    def test_no_ci_run_test_reads_a_src_fixture_without_a_repo_fallback(self):
        source = _read("tests/test_cast67_alias_consent.py")
        if source is None:
            self.skipTest("tests/test_cast67_alias_consent.py not reachable in this runtime")
        for call in self._SANDBOX_ONLY:
            self.assertNotIn(call, source, f"{call} never resolves on the CI runner")
        # The repo-aware form is what replaced it - asserted positively so a deletion cannot pass.
        self.assertIn('_source("common/face_cast_causes.py", "causes.src")', source)
        self.assertIn('_source("common/phash_schedule_face.py", "phash_settings.src")', source)

    def test_the_audit_column_unwrap_reads_every_shape_the_column_arrives_in(self):
        """Executed, not grepped: the audit read must survive the driver's real wrapper.

        The first .44 run failed here because the helper unwrapped an attribute the pinned
        psycopg does not have. Reading only ``.obj`` then broke this suite's own wrapper test,
        so both carrier shapes - and the bare dict and jsonb text the fakes hand over - are
        checked against the shipped function itself.
        """
        source = _read("tests/test_cast70_no_write_causes.py")
        if source is None:
            self.skipTest("tests/test_cast70_no_write_causes.py not reachable in this runtime")
        body = _func_source(source, "_as_dict")
        self.assertTrue(body, "_as_dict must exist to read the audit column")
        namespace = {"json": json}
        exec(compile(body, "test_cast70_no_write_causes._as_dict", "exec"), namespace)
        as_dict = namespace["_as_dict"]
        payload = {"performers": {"before": ["Alpha One"], "after": []}}

        class Carrier:          # psycopg 3.2.10 Jsonb: the value sits on ``obj``
            obj = payload

        class Adapted:          # this suite's own wrapper: the value sits on ``adapted``
            adapted = payload

        self.assertEqual(as_dict(Carrier()), payload, "the pinned driver's wrapper must read")
        self.assertEqual(as_dict(Adapted()), payload, "the suite's own wrapper must still read")
        self.assertEqual(as_dict(dict(payload)), payload, "a plain mapping must read unchanged")
        self.assertEqual(as_dict(json.dumps(payload)), payload, "jsonb text must read too")


class TestTheVersionBumpAgrees(unittest.TestCase):
    # Mirrors the release-image contract, at integration granularity: the bump this branch
    # makes must leave the whole release train naming one version, with no stale pre-release
    # tag. Comment tokens ("ships off since 0.8.38") and container env defaults
    # ("${APP_VERSION:-dev}") are deliberately out of scope - only image pins count.
    _IMAGE_TAG = re.compile(r"adult-hub-(?:resolver|sync):(?:\$\{APP_VERSION:-)?(\d+\.\d+\.\d+)")

    def _assert_train(self, label, text, version):
        tags = self._IMAGE_TAG.findall(text)
        self.assertTrue(tags, f"{label}: no resolver/sync image pin found to check")
        for tag in tags:
            self.assertEqual(tag, version, f"{label} pulls adult-hub:*:{tag}, not {version}")
        self.assertNotIn("0.8.43", "".join(self._IMAGE_TAG.findall(text)),
                         f"{label}: a stale pre-release tag survived the bump")

    def test_release_image_pins_name_exactly_the_version_file(self):
        version = _read("VERSION")
        compose_root = _read("compose.standalone.yml")
        compose_bundle = _read("release/standalone/docker-compose.yml")
        if version is None or compose_root is None or compose_bundle is None:
            self.skipTest("VERSION and both compose files must be reachable")
        version = version.strip()
        self.assertRegex(version, r"^\d+\.\d+\.\d+$", "VERSION must be a bare semver")
        self._assert_train("compose.standalone.yml", compose_root, version)
        self._assert_train("release/standalone/docker-compose.yml", compose_bundle, version)

    def test_env_example_pins_match_the_version_file(self):
        version = _read("VERSION")
        env_example = _read("release/standalone/.env.example")
        if version is None or env_example is None:
            self.skipTest("VERSION and release/standalone/.env.example must be reachable")
        version = version.strip()
        self.assertIn(f"APP_VERSION={version}", env_example)
        self._assert_train("release/standalone/.env.example", env_example, version)
        # The bump is the only thing that may move here: the pre-release tag must be gone.
        self.assertNotIn("0.8.43", env_example, "a stale 0.8.43 survived the bump")


if __name__ == "__main__":
    unittest.main()
