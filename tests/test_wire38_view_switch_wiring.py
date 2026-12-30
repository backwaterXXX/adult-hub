"""The safe MP4 view must be reachable from the deployment configuration.

Every stack here lists its ``environment:`` by hand and none of them reads an ``env_file``, so a
variable nobody lists can never arrive in the container: the view would be switched off for good and
turning it on would mean editing a live container. These tests pin the propagation, the shipped
default, what the operator is told, and the image path the switch depends on.

Nothing here needs the transport side to check the wiring. The two cases that compare the name with
what the resolver actually reads are skipped - never softened - while ``resolver/playback_view.py``
is absent from the tree.
"""

from __future__ import annotations

import fnmatch
import importlib
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.compose_loader import load_compose

ROOT = Path(__file__).resolve().parents[1]

#: The master switch of the presentation-order MP4 view - the only name the mechanism needs to work.
VIEW_FLAG = "MP4_VIEW_ENABLED"
#: What a stack hands the container while the operator has set nothing: off, as code reads it.
INJECTED_OFF = "${MP4_VIEW_ENABLED:-false}"

#: The three stacks an operator deploys, plus the development stack, which carries the same playback
#: switch as the deployable ones so an activation can be rehearsed before it ships anywhere.
STACKS = (
    "docker-compose.yml",
    "compose.standalone.yml",
    "release/standalone/docker-compose.yml",
    "docker-compose.dev.yml",
)
#: Files a fresh install copies its ``.env`` from.
ENV_EXAMPLES = (".env.example", "release/standalone/.env.example")
#: Services that must not be handed a playback-only switch.
OTHER_SERVICES = ("sync", "database", "migration", "telegram-auth")

INTERPOLATION = re.compile(r"^\$\{([A-Z0-9_]+):-?(.*)\}$")


def _services(stack: str) -> dict:
    return load_compose(ROOT / stack)["services"]


def _service_env(stack: str, service: str) -> dict[str, str]:
    """The ``NAME: raw value`` pairs one stack hands one service, list or mapping style."""
    services = _services(stack)
    if service not in services:
        return {}
    environment = services[service].get("environment") or {}
    if isinstance(environment, dict):
        return {str(name): "" if value is None else str(value)
                for name, value in environment.items()}
    mapping: dict[str, str] = {}
    for item in environment:
        name, _, value = str(item).partition("=")
        mapping[name] = value
    return mapping


def _assigned_lines(text: str) -> list[str]:
    """Lines that set the switch for real - prose and comments about it do not count."""
    return [line for line in text.splitlines()
            if VIEW_FLAG in line and not line.strip().startswith("#")]


def _compose_assigned_lines(stack: str) -> list[str]:
    return [line for line in (ROOT / stack).read_text(encoding="utf-8").splitlines()
            if re.match(rf"^\s*-?\s*{VIEW_FLAG}\s*[=:]", line)]


def _ignored_patterns() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("!")]


def _dropped_by_build_context(relative: str) -> list[str]:
    """Which ``.dockerignore`` patterns would drop a path from the build context."""
    name = Path(relative).name
    hits = []
    for pattern in _ignored_patterns():
        bare = pattern.rstrip("/")
        if pattern.endswith("/") and relative.startswith(bare + "/"):
            hits.append(pattern)
        elif fnmatch.fnmatch(relative, bare) or fnmatch.fnmatch(name, bare):
            hits.append(pattern)
    return hits


class SwitchReachesTheContainer(unittest.TestCase):
    def test_every_stack_passes_the_switch_to_the_resolver(self) -> None:
        for stack in STACKS:
            with self.subTest(stack=stack):
                self.assertIn(VIEW_FLAG, _service_env(stack, "resolver"),
                              f"{stack} leaves the resolver with nothing to set")

    def test_the_carried_value_is_the_operators_name_defaulting_off(self) -> None:
        for stack in STACKS:
            with self.subTest(stack=stack):
                raw = _service_env(stack, "resolver")[VIEW_FLAG].strip().strip('"')
                self.assertEqual(INJECTED_OFF, raw, f"{stack} bakes a value instead of passing one")
                match = INTERPOLATION.match(raw)
                self.assertIsNotNone(match, f"{stack} hands the container a literal")
                self.assertEqual(VIEW_FLAG, match.group(1))
                self.assertEqual("false", match.group(2))

    def test_exactly_one_line_per_stack_carries_the_switch(self) -> None:
        # A second live entry could only mean two answers to one question.
        for stack in STACKS:
            with self.subTest(stack=stack):
                lines = _compose_assigned_lines(stack)
                self.assertEqual(1, len(lines), f"{stack} carries {len(lines)} lines: {lines}")
                self.assertRegex(lines[0], r":-?\s*false\}", f"{stack} does not ship the view off")

    def test_only_the_resolver_receives_the_playback_only_switch(self) -> None:
        # A background read never qualifies for a view, so no other service may look as if it could
        # serve one; the standby resolver inherits through ``extends`` and is not listed twice.
        for stack in STACKS:
            for service in OTHER_SERVICES:
                with self.subTest(stack=stack, service=service):
                    self.assertNotIn(VIEW_FLAG, _service_env(stack, service))


class OperatorSeesTheSwitch(unittest.TestCase):
    def test_no_example_environment_turns_the_view_on(self) -> None:
        for name in ENV_EXAMPLES:
            with self.subTest(env_example=name):
                live = _assigned_lines((ROOT / name).read_text(encoding="utf-8"))
                self.assertEqual(1, len(live), f"{name} must state the switch exactly once: {live}")
                self.assertEqual(f"{VIEW_FLAG}=false", live[0].strip())

    def test_the_reference_documents_the_name_and_its_default(self) -> None:
        text = (ROOT / "CONFIGURATION.md").read_text(encoding="utf-8")
        rows = [line for line in text.splitlines() if line.strip().startswith(f"| `{VIEW_FLAG}`")]
        self.assertEqual(1, len(rows), f"CONFIGURATION.md rows for {VIEW_FLAG}: {rows}")
        self.assertRegex(rows[0], r"\|\s*`false`\s*\|", "the row advertises the wrong default")
        self.assertRegex(text, r"(?m)^#### Safe MP4 view \(0\.8\.\d+\+, off by default\)",
                         "the switch needs a subsection, not only a table row")

    def test_the_documented_route_is_the_environment_plus_a_recreate(self) -> None:
        """The switch is read per request, so the release path has to be ``.env`` and a recreate."""
        for name in ("CONFIGURATION.md",) + ENV_EXAMPLES:
            with self.subTest(file=name):
                self.assertIn("force-recreate resolver", (ROOT / name).read_text(encoding="utf-8"),
                              f"{name} does not tell the operator how the value takes effect")


class ImageCarriesTheSwitchPath(unittest.TestCase):
    def test_the_resolver_image_ships_the_package_the_switch_lives_in(self) -> None:
        # The transport side adds resolver/playback_view.py and resolver/mp4_layout.py, and a
        # whole-package COPY is what makes a new module reach an image without a Dockerfile edit.
        dockerfile = (ROOT / "resolver" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY resolver/ ./resolver/", dockerfile)
        self.assertRegex(dockerfile, r'(?m)^CMD \["python3", "-m", "resolver\.supervisor"\]$',
                         "the image no longer starts the package the switch is read in")

    def test_the_build_context_does_not_drop_the_package(self) -> None:
        for relative in ("resolver/playback_view.py", "resolver/mp4_layout.py"):
            with self.subTest(path=relative):
                self.assertEqual([], _dropped_by_build_context(relative),
                                 f".dockerignore would keep {relative} out of the image")


class ResolverReadsThePinnedName(unittest.TestCase):
    def setUp(self) -> None:
        if not (ROOT / "resolver" / "playback_view.py").exists():
            self.skipTest(f"resolver/playback_view.py is absent, so {VIEW_FLAG} has no reader yet")

    def test_the_compose_name_is_the_name_the_resolver_reads(self) -> None:
        source = (ROOT / "resolver" / "playback_view.py").read_text(encoding="utf-8")
        self.assertRegex(source, rf'(?m)^FLAG_ENABLED = "{VIEW_FLAG}"$',
                         "the resolver reads another name than the stacks pass")

    def test_the_injected_default_is_off_and_an_explicit_true_is_on(self) -> None:
        playback_view = importlib.import_module("resolver.playback_view")
        for stack in STACKS:
            raw = _service_env(stack, "resolver")[VIEW_FLAG].strip().strip('"')
            injected = INTERPOLATION.match(raw).group(2)
            with self.subTest(stack=stack):
                with patch.dict(os.environ, {VIEW_FLAG: injected}, clear=True):
                    self.assertFalse(playback_view.view_enabled(),
                                     f"{stack} ships a default the resolver reads as on")
                with patch.dict(os.environ, {VIEW_FLAG: "true"}, clear=True):
                    self.assertTrue(playback_view.view_enabled(),
                                    f"{stack} cannot switch the view on with the documented value")


if __name__ == "__main__":
    unittest.main()
