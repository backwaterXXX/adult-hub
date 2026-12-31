"""Hermetic contract test for resolver/range_policy.py (stdlib only, runs under testguard).

Staged with range_policy.py into a single read-only /src.  Asserts the transport-layer decisions that
fix streamqa38 B3/B4/B5: a contradictory 206 must never be emitted when an If-Range validator cannot be
confirmed, a mismatch is answered by a whole-representation 200 (never a 4xx, never a spliced 206), and
every playback response advertises private/no-store + Vary while non-playback roles stay untouched.
"""
from __future__ import annotations

import unittest

try:  # in the repository the module lives inside the resolver package
    from resolver import range_policy as rp
except ImportError:  # under testguard only these two files are staged, flat, with no package
    import range_policy as rp


class TestIfRangeUnsatisfied(unittest.TestCase):
    # B3: an unknown/lost binding must never yield a bare 206.
    def test_validator_without_a_comparable_binding_is_unsatisfied(self):
        self.assertTrue(rp.if_range_unsatisfied('"v38-abcd1234"', None))
        self.assertTrue(rp.if_range_unsatisfied('W/"weak"', None))
        self.assertTrue(rp.if_range_unsatisfied('Mon, 01 Jan 2024 00:00:00 GMT', None))

    def test_absent_validator_is_not_a_mismatch(self):
        # A cold read or the very first probe asserts nothing; the range stands.
        self.assertFalse(rp.if_range_unsatisfied(None, '"v38-abcd1234"'))
        self.assertFalse(rp.if_range_unsatisfied(None, None))
        self.assertFalse(rp.if_range_unsatisfied("", '"v38-abcd1234"'))
        self.assertFalse(rp.if_range_unsatisfied("   ", '"v38-abcd1234"'))

    def test_wildcard_if_range_keeps_the_range(self):
        self.assertFalse(rp.if_range_unsatisfied("*", '"v38-abcd1234"'))
        self.assertFalse(rp.if_range_unsatisfied("*", None))

    def test_matching_validator_keeps_the_partial(self):
        self.assertFalse(rp.if_range_unsatisfied('"v38-abcd1234"', '"v38-abcd1234"'))

    def test_differing_validator_falls_back_to_whole(self):
        self.assertTrue(rp.if_range_unsatisfied('"stale"', '"v38-abcd1234"'))
        self.assertTrue(rp.if_range_unsatisfied('"v38-1111"', '"v38-2222"'))

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertFalse(rp.if_range_unsatisfied('  "v38-abcd1234"  ', '"v38-abcd1234"'))

    def test_no_status_or_error_is_decided_here(self):
        # This helper is a boolean; the handler turns True into a 200, never a 4xx or a 206.
        self.assertIn(rp.if_range_unsatisfied('"x"', '"y"'), (True, False))


class TestPlaybackResponseHeaders(unittest.TestCase):
    def test_inactive_paths_are_untouched(self):
        # B5 scope guard: not-cache-invisible (background scan, pHash, probe, or flag off) keeps the
        # exact 0.8.37 headers -- the helper adds nothing.
        self.assertEqual(rp.playback_response_headers(cache_invisible=False, etag='"v38-x"'), {})
        self.assertEqual(rp.playback_response_headers(cache_invisible=False, etag=None), {})

    def test_playback_advertises_no_store_and_vary(self):
        h = rp.playback_response_headers(cache_invisible=True, etag='"v38-abcd1234"')
        self.assertEqual(h["Cache-Control"], "private, no-store")
        self.assertEqual(rp.PLAYBACK_CACHE_CONTROL, "private, no-store")
        self.assertIn("X-Playback-Session-Id", h["Vary"])
        self.assertEqual(h["ETag"], '"v38-abcd1234"')

    def test_playback_identity_response_has_no_etag_but_is_still_no_store(self):
        h = rp.playback_response_headers(cache_invisible=True, etag=None)
        self.assertEqual(h["Cache-Control"], "private, no-store")
        self.assertIn("Accept-Encoding", h["Vary"])
        self.assertNotIn("ETag", h)

    def test_vary_documents_the_representation_selector(self):
        # The URL is shared; only the session/encoding select the byte order, so Vary must name them.
        h = rp.playback_response_headers(cache_invisible=True, etag='"v38-1"')
        self.assertEqual(h["Vary"], rp.PLAYBACK_VARY)


if __name__ == "__main__":
    unittest.main()
