"""Release-image contracts: explicit tags, and the tools the docs promise.

These are cheap static checks so a stale default tag or a missing `COPY` line
fails in the normal suite; the CI job `operator-tools-in-images` additionally
builds both images and runs the tools inside them with no source bind mount.
"""

from __future__ import annotations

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
    # Night batch and its measurement: a tool that is only in a checkout is not
    # available from the image, and the batch has to spend the container's own
    # transfer register - so the packaging gap must fail here, not at 01:00.
    "tools/face_only_analysis.py",
    "tools/plan_phash_backfill.py",
    "tools/cover_priority_exec.py",
    "tools/cover_useful_hint.py",
    "tools/report_face_moment_gain.py",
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


if __name__ == "__main__":
    unittest.main()
