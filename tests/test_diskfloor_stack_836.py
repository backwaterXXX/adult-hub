"""The disk floor must reach the process, not just the repository.

A key that only exists in ``.env.example`` is inert: every deployable compose here
carries an explicit ``environment:`` list with no ``env_file``, so a variable nobody
lists never arrives in the container. These tests pin the propagation itself, the
shape of the defaults, and that the production configuration keeps both the floor
and the pace profile switched off.
"""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent

# The stacks an operator deploys. docker-compose.dev.yml is left out on purpose: it
# carries no operator knobs at all (no RANGE_PROBE_*, no BACKGROUND_RESOURCE_*), so
# adding a floor there would advertise a gate nobody can configure that way.
DEPLOYABLE = (
    "docker-compose.yml",
    "compose.standalone.yml",
    "release/standalone/docker-compose.yml",
)

FLOOR_KEYS = (
    "BACKGROUND_DISK_MIN_FREE_BYTES",
    "BACKGROUND_DISK_MIN_FREE_INODES",
    "BACKGROUND_DISK_RESUME_MARGIN_BYTES",
    "BACKGROUND_DISK_PATHS",
    "BACKGROUND_DISK_SAMPLE_SECONDS",
)

# Both services, because the background work runs in sync and the floor also has to
# hold the resolver's own workers; ``resolver-standby`` inherits through ``extends``.
FLOOR_SERVICES = ("resolver", "sync")


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that tolerates the compose markers (``!override``, ``!reset``).

    The tag handler below only builds plain maps, lists and scalars, so no object
    from the document can be instantiated - it is the same restriction SafeLoader
    already applies to untagged nodes.
    """


def _passthrough(loader, suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _passthrough)


def service_environment(name: str, service: str) -> dict[str, str]:
    """The ``KEY: raw value`` pairs a compose file hands one service."""
    document = yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=_ComposeLoader)
    environment = document["services"][service].get("environment") or {}
    if isinstance(environment, list):
        return dict(item.split("=", 1) for item in environment)
    return {key: str(value) for key, value in environment.items()}


class FloorPropagation(unittest.TestCase):
    def test_both_services_of_every_deployable_stack_receive_the_floor(self) -> None:
        for name in DEPLOYABLE:
            for service in FLOOR_SERVICES:
                with self.subTest(file=name, service=service):
                    given = service_environment(name, service)
                    missing = [key for key in FLOOR_KEYS if key not in given]
                    self.assertEqual([], missing,
                                     f"{name}:{service} never passes {missing} to the container")

    def test_an_unset_host_value_stays_an_empty_string_not_a_number(self) -> None:
        # ``${KEY:-}`` resolves to empty, and ``_positive_int_env`` treats empty as
        # "no floor". A baked default would switch the gate on for every install.
        for name in DEPLOYABLE:
            for service in FLOOR_SERVICES:
                with self.subTest(file=name, service=service):
                    given = service_environment(name, service)
                    self.assertEqual("${BACKGROUND_DISK_MIN_FREE_BYTES:-}",
                                     given["BACKGROUND_DISK_MIN_FREE_BYTES"])
                    self.assertEqual("${BACKGROUND_DISK_MIN_FREE_INODES:-}",
                                     given["BACKGROUND_DISK_MIN_FREE_INODES"])
                    self.assertEqual("${BACKGROUND_DISK_PATHS:-}",
                                     given["BACKGROUND_DISK_PATHS"])

    def test_baked_compose_defaults_equal_the_code_defaults(self) -> None:
        # Two of the five names are given a literal fallback in compose so the knob is
        # visible. If they drift from the module, an operator reading one file gets an
        # answer the process does not apply.
        from common.adaptive_throttle import (
            DEFAULT_DISK_RESUME_MARGIN_BYTES,
            DEFAULT_DISK_SAMPLE_SECONDS,
        )

        expected = {
            "BACKGROUND_DISK_RESUME_MARGIN_BYTES": str(DEFAULT_DISK_RESUME_MARGIN_BYTES),
            "BACKGROUND_DISK_SAMPLE_SECONDS": str(int(DEFAULT_DISK_SAMPLE_SECONDS)),
        }
        for name in DEPLOYABLE:
            for service in FLOOR_SERVICES:
                with self.subTest(file=name, service=service):
                    given = service_environment(name, service)
                    for key, value in expected.items():
                        self.assertEqual(f"${{{key}:-{value}}}", given[key],
                                         f"{name}:{service} bakes a stale {key}")

    def test_no_file_in_the_release_pins_a_floor_of_its_own(self) -> None:
        # A value in a shipped .env would start the gate without an operator deciding.
        for name in DEPLOYABLE + (".env.example", "release/standalone/.env.example"):
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                live = [line for line in text.splitlines()
                        if re.match(r"^\s*-?\s*BACKGROUND_DISK_MIN_FREE_BYTES\s*=\s*\S", line)
                        and not line.lstrip().startswith("#")]
                self.assertTrue(all("${" in line for line in live),
                                f"{name} pins a real floor: {live}")


class ProductionConfigurationStaysOff(unittest.TestCase):
    def test_the_floor_is_no_floor_until_the_operator_sets_it(self) -> None:
        from common.adaptive_throttle import configured_disk_floor_bytes

        for raw in (None, "", "   "):
            with self.subTest(value=raw), mock.patch.dict(os.environ, {}, clear=False):
                if raw is None:
                    os.environ.pop("BACKGROUND_DISK_MIN_FREE_BYTES", None)
                else:
                    os.environ["BACKGROUND_DISK_MIN_FREE_BYTES"] = raw
                self.assertEqual(0, configured_disk_floor_bytes())

    def test_the_pace_profile_reads_off_in_the_deployed_shape(self) -> None:
        # Nothing in the deployable stacks sets FACE_PACE_ENABLED to a real value, and
        # the profile is off by default in code, so an untouched install never widens a
        # batch. The floor must therefore work with the profile off - see the
        # ProfileOffRespectsFloor tests in test_face_pace_2612.
        for name in DEPLOYABLE:
            with self.subTest(file=name):
                given = service_environment(name, "sync")
                if "FACE_PACE_ENABLED" in given:
                    self.assertEqual("${FACE_PACE_ENABLED:-}", given["FACE_PACE_ENABLED"],
                                     f"{name} must not hard-set the pace profile")

        from common.face_pace import load_settings

        for raw in (None, "", "false", "0", "off", "not-a-bool"):
            with self.subTest(value=raw), mock.patch.dict(os.environ, {}, clear=False):
                if raw is None:
                    os.environ.pop("FACE_PACE_ENABLED", None)
                else:
                    os.environ["FACE_PACE_ENABLED"] = raw
                self.assertFalse(load_settings().enabled)


if __name__ == "__main__":
    unittest.main()
