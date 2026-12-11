"""Signature and access policy for externally reachable playback and client APIs."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from resolver import client_api_access, play_signing

NOW = 1_800_000_000.0
SECRET = "test-secret-value"


class PlaySigningTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("PLAY_SIGNING_SECRET", None)
        os.environ.pop("PLAY_SIGNING_SECRET_PREVIOUS", None)
        os.environ.pop("PLAY_REQUIRE_SIGNATURE", None)

    def test_signature_round_trips_with_options(self):
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": SECRET}, clear=False):
            params = play_signing.sign("telegram:1:2:3", ttl_seconds=600, mode="proxy",
                                       variant="1080p", now=NOW)
            self.assertEqual(params["exp"], str(int(NOW) + 600))
            self.assertTrue(play_signing.verify("telegram:1:2:3", exp=params["exp"], sig=params["sig"],
                                                mode="proxy", variant="1080p", now=NOW + 599))
            self.assertIsNone(play_signing.rejection_reason("telegram:1:2:3", exp=params["exp"],
                                                            sig=params["sig"], mode="proxy",
                                                            variant="1080p", now=NOW))

    def test_expired_link_is_rejected_with_a_readable_reason(self):
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": SECRET}, clear=False):
            params = play_signing.sign("telegram:1:2:3", ttl_seconds=60, now=NOW)
            self.assertFalse(play_signing.verify("telegram:1:2:3", exp=params["exp"], sig=params["sig"],
                                                 now=NOW + 600))
            reason = play_signing.rejection_reason("telegram:1:2:3", exp=params["exp"], sig=params["sig"],
                                                   now=NOW + 600)
            self.assertIn("expired", reason)

    def test_tampered_reference_or_options_fail(self):
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": SECRET}, clear=False):
            params = play_signing.sign("telegram:1:2:3", mode="proxy", now=NOW)
            self.assertFalse(play_signing.verify("telegram:9:9:9", exp=params["exp"], sig=params["sig"],
                                                 mode="proxy", now=NOW))
            self.assertFalse(play_signing.verify("telegram:1:2:3", exp=params["exp"], sig=params["sig"],
                                                 mode="redirect", now=NOW))

    def test_previous_secret_keeps_links_alive_during_rotation(self):
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": SECRET}, clear=False):
            params = play_signing.sign("telegram:1:2:3", now=NOW)
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": "rotated", "PLAY_SIGNING_SECRET_PREVIOUS": SECRET},
                        clear=False):
            self.assertTrue(play_signing.verify("telegram:1:2:3", exp=params["exp"], sig=params["sig"], now=NOW))

    def test_absurdly_distant_expiry_is_rejected(self):
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": SECRET}, clear=False):
            params = play_signing.sign("telegram:1:2:3", ttl_seconds=10 ** 6, now=NOW)
            self.assertFalse(play_signing.verify("telegram:1:2:3", exp=params["exp"], sig=params["sig"], now=NOW))

    def test_missing_secret_or_signature_never_authorizes(self):
        self.assertFalse(play_signing.verify("telegram:1:2:3", exp=NOW + 60, sig="x", now=NOW))
        with self.assertRaises(RuntimeError):
            play_signing.sign("telegram:1:2:3", now=NOW)
        with patch.dict(os.environ, {"PLAY_SIGNING_SECRET": SECRET}, clear=False):
            self.assertFalse(play_signing.verify("telegram:1:2:3", exp=NOW + 60, sig="", now=NOW))
            self.assertFalse(play_signing.verify("telegram:1:2:3", exp="not-a-number", sig="x", now=NOW))

    def test_enforcement_flag_defaults_to_off(self):
        self.assertFalse(play_signing.signature_required())
        with patch.dict(os.environ, {"PLAY_REQUIRE_SIGNATURE": "1"}, clear=False):
            self.assertTrue(play_signing.signature_required())


class ClientApiAccessTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("CLIENT_API_ACCESS", None)

    def test_default_policy_keeps_private_peers_and_challenges_public_ones(self):
        self.assertEqual(client_api_access.mode(), "lan")
        self.assertFalse(client_api_access.requires_session("/admin/api/browse", "192.168.1.20"))
        self.assertFalse(client_api_access.requires_session("/admin/api/browse", "100.101.102.103"))
        self.assertFalse(client_api_access.requires_session("/admin/api/browse", "127.0.0.1"))
        self.assertTrue(client_api_access.requires_session("/admin/api/browse", "203.0.113.9"))

    def test_open_policy_authorizes_everyone(self):
        with patch.dict(os.environ, {"CLIENT_API_ACCESS": "open"}, clear=False):
            self.assertFalse(client_api_access.requires_session("/admin/play/x/stream", "203.0.113.9"))

    def test_token_policy_requires_a_session_even_on_the_lan(self):
        with patch.dict(os.environ, {"CLIENT_API_ACCESS": "token"}, clear=False):
            self.assertTrue(client_api_access.requires_session("/admin/api/browse", "192.168.1.20"))

    def test_admin_v2_and_public_paths_are_out_of_scope(self):
        self.assertFalse(client_api_access.is_protected_path("/admin/api/v2/status"))
        self.assertFalse(client_api_access.is_protected_path("/"))
        self.assertTrue(client_api_access.is_protected_path("/admin/play/telegram:1:2:3/stream"))
        self.assertTrue(client_api_access.is_protected_path("/admin/api/browse"))
        self.assertFalse(client_api_access.is_protected_path("/api/browse"),
                         "legacy prefixes only redirect, so they stay unprotected")

    def test_unknown_mode_falls_back_to_the_private_default(self):
        with patch.dict(os.environ, {"CLIENT_API_ACCESS": "banana"}, clear=False):
            self.assertEqual(client_api_access.mode(), "lan")

    def test_unparseable_or_mapped_addresses(self):
        self.assertFalse(client_api_access.is_private_client(""))
        self.assertFalse(client_api_access.is_private_client("not-an-ip"))
        self.assertTrue(client_api_access.is_private_client("::ffff:10.1.2.3"))
        self.assertFalse(client_api_access.is_private_client("::ffff:198.51.100.7"))


if __name__ == "__main__":
    unittest.main()
