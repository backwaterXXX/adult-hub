"""Modules publish their own metric blocks on the shared scrape endpoint.

The resolver owns HTTP and playback histograms, but the watchdog counters live in
the module that knows what they mean, so the registry keeps both wired without the
metrics module importing its owners.
"""

from __future__ import annotations

import unittest

from resolver.metrics import ResolverMetrics


class CollectorRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.metrics = ResolverMetrics()

    def test_a_registered_block_is_appended_to_the_exposition(self):
        self.metrics.register_collector(
            "demo", lambda: ["# HELP demo_value A demo gauge.", "# TYPE demo_value gauge", "demo_value 7"]
        )

        rendered = self.metrics.render()

        self.assertIn("adult_hub_http_requests_total", rendered)
        self.assertIn("demo_value 7", rendered)

    def test_registering_the_same_name_replaces_the_block(self):
        self.metrics.register_collector("demo", lambda: ["demo_value 1"])
        self.metrics.register_collector("demo", lambda: ["demo_value 2"])

        rendered = self.metrics.render()

        self.assertIn("demo_value 2", rendered)
        self.assertNotIn("demo_value 1", rendered)

    def test_an_unregistered_block_disappears(self):
        self.metrics.register_collector("demo", lambda: ["demo_value 1"])

        self.metrics.unregister_collector("demo")

        self.assertNotIn("demo_value", self.metrics.render())

    def test_blocks_are_rendered_in_a_stable_order(self):
        self.metrics.register_collector("b", lambda: ["second 2"])
        self.metrics.register_collector("a", lambda: ["first 1"])

        rendered = self.metrics.render()

        self.assertLess(rendered.index("first 1"), rendered.index("second 2"))

    def test_a_broken_block_never_blanks_the_endpoint(self):
        def explode():
            raise RuntimeError("boom")

        self.metrics.register_collector("broken", explode)
        self.metrics.register_collector("demo", lambda: ["demo_value 3"])

        rendered = self.metrics.render()

        self.assertIn("adult_hub_stream_request_duration_seconds_count", rendered)
        self.assertIn("demo_value 3", rendered)


if __name__ == "__main__":
    unittest.main()
