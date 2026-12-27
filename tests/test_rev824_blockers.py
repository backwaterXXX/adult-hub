"""REV824 blockers: one regression test per review finding, landing with its fix.

The independent review of the 0.8.24 candidate reproduced five defects.  The classes for
B1-B3 (window supersession and pin ownership) and B4-B5 (event-time load records) arrive
with their fixes; this first piece pins the ROADMAP Teraz 3 / Nastepnie 1 stop condition,
that the committed reserve ships switched off.
"""

from __future__ import annotations

import unittest
from unittest import mock


def _hysteresis_enabled():
    from resolver.buffer_hysteresis import hysteresis_enabled

    return hysteresis_enabled()


class HysteresisShipsDisabledTests(unittest.TestCase):
    """ROADMAP Teraz 3 / Nastepnie 1: the reserve hysteresis is opt-in for operators."""

    def test_unset_environment_leaves_the_hysteresis_off(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertFalse(_hysteresis_enabled())

    def test_operator_can_still_turn_it_on(self):
        with mock.patch.dict("os.environ", {"PLAYBACK_BUFFER_HYSTERESIS_ENABLED": "1"}):
            self.assertTrue(_hysteresis_enabled())


if __name__ == "__main__":
    unittest.main()
