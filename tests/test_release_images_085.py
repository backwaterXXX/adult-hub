"""Release-image contracts: explicit tags, and the tools the docs promise.

These are cheap static checks so a stale default tag or a missing `COPY` line
fails in the normal suite; the CI job `operator-tools-in-images` additionally
builds both images and runs the tools inside them with no source bind mount.
"""

from __future__ import annotations

import fnmatch
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

OPERATOR_TOOLS = (
    "tools/catalog_automation.py",
    "tools/face_cast_control.py",
    "tools/apply_approved_cast.py",
    "tools/undo_performer_merge.py",
    # The confirmed-scene claim queue is the operator's only way to see the backlog
    # before switching the rule on, so it has to be in the image the docs point at.
    "tools/scene_credit_claims.py",
    # Night batch and its measurement: a tool that is only in a checkout is not
    # available from the image, and the batch has to spend the container's own
    # transfer register - so the packaging gap must fail here, not at 01:00.
    "tools/face_only_analysis.py",
    "tools/plan_phash_backfill.py",
    "tools/cover_priority_exec.py",
    "tools/cover_useful_hint.py",
    "tools/report_face_moment_gain.py",
    # The trial reconciler has to answer the same question the batch spent its
    # budget on, from the container that owns the transfer register.
    "tools/verify_shadow_trial.py",
    # The measurement baseline is the ROADMAP "Teraz 1" read, and a cut is frozen by its
    # own instant, so the operator has to be able to re-read it from the resolver host.
    "tools/report_playback_measurement.py",
    # "Why is AUTO casting nothing" has to be answerable from the image: a dry-run that
    # only exists in a checkout, or only behind the admin endpoint, is not a diagnostic.
    "tools/face_cast_dry_run.py",
    # The MP4 View canary verdict has to be readable from the container the operator is watching
    # the flag from: a GO that only exists in a checkout cannot gate a rollout.
    "tools/mp4_view_canary.py",
)


class ReleaseImageTags(unittest.TestCase):
    def test_production_compose_never_falls_back_to_a_dev_tag(self):
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("${APP_VERSION:-dev}", text)
        self.assertNotIn(":-dev}", text)
        self.assertIn("${APP_VERSION:?", text,
                      "production images must refuse to resolve without APP_VERSION")

    def test_standalone_compose_defaults_name_the_release(self):
        for name in ("compose.standalone.yml", "release/standalone/docker-compose.yml"):
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertNotIn("0.6.12", text, "an old default tag must not survive a release")
                for image in ("adult-hub-resolver", "adult-hub-sync"):
                    # both shapes are allowed: a literal tag, or a nested
                    # ${APP_VERSION:-x.y.z} whose fallback names the release
                    defaults = re.findall(
                        rf"{image}:(?:\$\{{APP_VERSION:-)?(\d+\.\d+\.\d+)", text)
                    self.assertTrue(defaults, f"{image} must have an explicit default tag")
                    for value in defaults:
                        self.assertEqual(value, VERSION,
                                         f"{name} would run {image}:{value}, not {VERSION}")

    def test_shipped_env_example_matches_the_release(self):
        text = (ROOT / "release/standalone/.env.example").read_text(encoding="utf-8")
        self.assertIn(f"APP_VERSION={VERSION}", text)
        for image in ("RESOLVER_IMAGE", "SYNC_IMAGE"):
            match = re.search(rf"^{image}=(\S+)$", text, re.MULTILINE)
            self.assertIsNotNone(match, f"{image} must be set in .env.example")
            self.assertTrue(match.group(1).endswith(f":{VERSION}"),
                            f"{image} points at {match.group(1)}, not {VERSION}")


class OperatorToolsInImages(unittest.TestCase):
    def test_both_images_copy_every_documented_operator_tool(self):
        for dockerfile in ("resolver/Dockerfile", "sync/Dockerfile"):
            text = (ROOT / dockerfile).read_text(encoding="utf-8")
            for tool in OPERATOR_TOOLS:
                with self.subTest(dockerfile=dockerfile, tool=tool):
                    self.assertIn(f"COPY {tool} ./{tool}", text,
                                  f"{dockerfile} must ship {tool}: the docs promise it exists")

    def test_images_do_not_copy_the_whole_tools_directory(self):
        for dockerfile in ("resolver/Dockerfile", "sync/Dockerfile"):
            text = (ROOT / dockerfile).read_text(encoding="utf-8")
            with self.subTest(dockerfile=dockerfile):
                self.assertNotIn("COPY tools/ ./tools/", text,
                                 "images stay minimal: list the tools, do not copy the tree")


def _copied_tools(dockerfile: Path) -> set[str]:
    return set(re.findall(r"^COPY (tools/\S+) \./\1$",
                          dockerfile.read_text(encoding="utf-8"), re.MULTILINE))


def _imported_tool_modules(tool: Path) -> set[str]:
    source = tool.read_text(encoding="utf-8")
    names = set(re.findall(r"^(?:from|import) tools\.([A-Za-z_0-9]+)\b", source, re.MULTILINE))
    return {f"tools/{name}.py" for name in names}


class OperatorToolContext(unittest.TestCase):
    """A COPY line only ships what the build context still carries."""

    def test_copied_tools_exist_and_survive_dockerignore(self):
        ignored = [line.strip() for line in
                   (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
                   if line.strip() and not line.strip().startswith("#")
                   and not line.strip().endswith("/")]
        for dockerfile in ("resolver/Dockerfile", "sync/Dockerfile"):
            for src in sorted(_copied_tools(ROOT / dockerfile)):
                with self.subTest(dockerfile=dockerfile, tool=src):
                    self.assertTrue((ROOT / src).is_file(), f"{src} is COPYd but not in the tree")
                    self.assertFalse(
                        [pat for pat in ignored
                         if fnmatch.fnmatch(Path(src).name, pat)
                         or fnmatch.fnmatch(src, pat)],
                        f".dockerignore would drop {src} from the build context")


class OperatorToolImports(unittest.TestCase):
    def test_a_tool_dependency_is_not_left_out_of_the_image(self):
        for dockerfile in ("resolver/Dockerfile", "sync/Dockerfile"):
            copied = _copied_tools(ROOT / dockerfile)
            for tool in OPERATOR_TOOLS:
                for dep in sorted(_imported_tool_modules(ROOT / tool)):
                    with self.subTest(dockerfile=dockerfile, tool=tool, dep=dep):
                        self.assertIn(dep, copied, f"{tool} imports {dep}, {dockerfile} omits it")


class OperatorToolCiCoverage(unittest.TestCase):
    def test_ci_answers_help_for_every_operator_tool_in_both_images(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        loops = re.findall(r"^\s*for tool in (.*?)\s*do\b", workflow, re.MULTILINE | re.DOTALL)
        self.assertTrue(loops, "the CI job must still exercise the operator tools")
        named = {stem for block in loops
                 for stem in block.replace("\\", " ").replace(";", " ").split()}
        self.assertEqual(sorted({Path(tool).stem for tool in OPERATOR_TOOLS} - named), [],
                         "a tool nobody runs with --help inside an image is unproven")


if __name__ == "__main__":
    unittest.main()
