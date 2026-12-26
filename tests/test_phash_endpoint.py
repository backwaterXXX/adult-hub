"""The address an extraction process reaches the resolver through, per container.

The v0.8.20 night batch failed every film on the sync side because the extraction
child asked loopback, which only the resolver container serves
(``docs/local/raport-night-release-0820.md`` section 4.9). These tests pin the two
deployed contexts, the precedence an operator can override, and the rule that a bad
address is refused by a token instead of echoing its own value into a report.

One local stub server answers the health probe; nothing else opens a socket.
"""

from __future__ import annotations

import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from common import phash_endpoint

# What each shipped container actually runs with (docker-compose.yml, sync service).
SYNC_ENV = {"RESOLVER_API_URL": "http://resolver:8090"}
RESOLVER_ENV: dict[str, str] = {}


class _StubHandler(BaseHTTPRequestHandler):
    status = 200
    path_seen: list[str] = []

    def do_GET(self):
        type(self).path_seen.append(self.path)
        self.send_response(type(self).status)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_args):  # keep the test output clean
        return


class AdminBaseTest(unittest.TestCase):
    def test_the_resolver_container_keeps_the_loopback_address(self):
        with patch.dict(os.environ, RESOLVER_ENV, clear=True):
            self.assertEqual(phash_endpoint.admin_base(), "http://127.0.0.1:8090/admin")

    def test_the_sync_container_extracts_through_the_stack_address(self):
        with patch.dict(os.environ, SYNC_ENV, clear=True):
            self.assertEqual(phash_endpoint.admin_base(), "http://resolver:8090/admin")

    def test_the_extraction_variable_wins_over_the_stack_one(self):
        env = {**SYNC_ENV, phash_endpoint.ENDPOINT_ENV: "http://resolver-standby:8090"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(phash_endpoint.admin_base(), "http://resolver-standby:8090/admin")

    def test_the_caller_wins_over_every_variable(self):
        env = {**SYNC_ENV, phash_endpoint.ENDPOINT_ENV: "http://other:8090"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(phash_endpoint.admin_base("http://named:8092"),
                             "http://named:8092/admin")

    def test_an_admin_path_is_not_appended_twice(self):
        for value in ("http://resolver:8090", "http://resolver:8090/",
                      "http://resolver:8090/admin", "http://resolver:8090/admin/"):
            with self.subTest(value=value):
                self.assertEqual(phash_endpoint.admin_base(value), "http://resolver:8090/admin")

    def test_an_empty_variable_falls_through_to_the_next_source(self):
        env = {phash_endpoint.ENDPOINT_ENV: "   ", "RESOLVER_API_URL": ""}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(phash_endpoint.admin_base(), "http://127.0.0.1:8090/admin")

    def test_an_ipv6_literal_keeps_its_brackets(self):
        with patch.dict(os.environ, {phash_endpoint.ENDPOINT_ENV: "http://[::1]:8090"},
                        clear=True):
            self.assertEqual(phash_endpoint.admin_base(), "http://[::1]:8090/admin")

    def test_an_ipv6_literal_is_normalized_and_a_plain_host_is_lowercased(self):
        self.assertEqual(phash_endpoint.admin_base("http://[0:0:0:0:0:0:0:1]:8090"),
                         "http://[::1]:8090/admin")
        self.assertEqual(phash_endpoint.admin_base("HTTP://Resolver:8090"),
                         "http://resolver:8090/admin")


class InvalidAddressTest(unittest.TestCase):
    VALUES = (
        "resolver:8090",                      # no scheme
        "ftp://resolver:8090",                # not http(s)
        "http://",                            # no host
        "http://user:secret@resolver:8090",   # credentials never travel into a report
        "http://resolver:8090?token=abc",     # a query cannot belong to a base
        "http://resolver:8090/admin/v2",      # another surface, not the admin base
        "http://resolver:notaport",           # a port that is not a port
        "http://[::1/admin",                  # a bracket that never closes
        "http://[::1]x/admin",                # junk after the closing bracket
        "http://[not-hex]/admin",             # brackets around something that is no address
        "http://[fe80::1%eth0]:8090",         # a zone id cannot be dialled from another container
        "http://host:0/admin",                # port 0 is not a port, it is no port
        "http://host:99999/admin",            # outside the range a socket can bind
        "http://exa mple/admin",              # a space cannot belong to a host
    )

    def test_each_is_refused_by_a_reason_that_is_not_the_value(self):
        for value in self.VALUES:
            with self.subTest(value=value):
                with self.assertRaises(phash_endpoint.EndpointError) as caught:
                    phash_endpoint.admin_base(value)
                self.assertIn(caught.exception.reason,
                              {"resolver_url_invalid", "resolver_url_unsupported"})
                # The message is the token and nothing else: no host, port, path or
                # credential from the configured value can reach a report through it.
                self.assertEqual(str(caught.exception), caught.exception.reason)
                for part in ("secret", ":8090", ":8092", "/admin/v2", "?token", "eth0"):
                    self.assertNotIn(part, str(caught.exception))

    def test_a_malformed_address_is_an_endpoint_error_not_a_raw_value_error(self):
        # ``urlsplit`` raises a plain ValueError for "http://[::1/admin". Escaping this
        # module, that traceback ends the CLI (raport-extract-task-2612 B1) and the child
        # files the film as ``invalid_video``, blaming a film for a typed mistake.
        for value in self.VALUES:
            with self.subTest(value=value):
                try:
                    phash_endpoint.admin_base(value)
                except phash_endpoint.EndpointError:
                    continue
                except ValueError as exc:  # pragma: no cover - the failure being pinned
                    self.fail(f"{value!r} raised a raw {type(exc).__name__}, not EndpointError")
                self.fail(f"{value!r} was accepted")

    def test_a_misconfiguration_is_a_value_error_a_caller_can_catch(self):
        self.assertTrue(issubclass(phash_endpoint.EndpointError, ValueError))


class ShapeTest(unittest.TestCase):
    def test_only_how_the_address_is_reached_is_reportable(self):
        cases = {
            "http://127.0.0.1:8090/admin": phash_endpoint.LOOPBACK,
            "http://localhost:8090/admin": phash_endpoint.LOOPBACK,
            "http://127.42.0.1:8090/admin": phash_endpoint.LOOPBACK,
            "http://[::1]:8090/admin": phash_endpoint.LOOPBACK,
            "http://resolver:8090/admin": phash_endpoint.NETWORK,
            "http://[::2]:8090/admin": phash_endpoint.NETWORK,
            "http://10.0.0.1:8090/admin": phash_endpoint.NETWORK,
            # A host that only begins with the digits of a loopback address is reached
            # over the network; reading it as loopback hid which container was wrong.
            "http://127.0.0.1.evil/admin": phash_endpoint.NETWORK,
            "http://127.0.0.1.evil:8090/admin/admin": phash_endpoint.NETWORK,
            "": phash_endpoint.NETWORK,
        }
        for base, expected in cases.items():
            with self.subTest(base=base):
                self.assertEqual(phash_endpoint.shape(base), expected)


class ProbeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _StubHandler.status = 200
        _StubHandler.path_seen = []

    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}/admin"

    def test_a_ready_resolver_is_reported_as_reachable(self):
        self.assertEqual(phash_endpoint.probe(self.base()), phash_endpoint.REACHABLE)
        self.assertEqual(_StubHandler.path_seen, ["/admin/health/ready"])

    def test_a_redirect_is_not_an_answer_this_route_can_use(self):
        # Extraction asks for 206 and never follows a redirect
        # (sync/video_fingerprints.py), so an endpoint that only points elsewhere is not
        # reachable (raport-extract-task-2612 B2): the guard would let a whole batch
        # through to fail film by film instead of refusing before the first byte.
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                _StubHandler.status = status
                answer = phash_endpoint.probe(self.base())
                self.assertEqual(answer, "resolver_route_missing")
                self.assertNotEqual(answer, phash_endpoint.REACHABLE)
                self.assertNotIn(str(self.port), answer)

    def test_an_access_policy_answer_becomes_a_cause(self):
        _StubHandler.status = 403
        self.assertEqual(phash_endpoint.probe(self.base()), "resolver_denied")

    def test_a_missing_admin_surface_becomes_a_cause(self):
        _StubHandler.status = 404
        self.assertEqual(phash_endpoint.probe(self.base()), "resolver_route_missing")

    def test_a_refused_connection_becomes_a_cause(self):
        self.assertEqual(phash_endpoint.probe("http://127.0.0.1:1/admin"),
                         "resolver_unreachable")

    def test_a_server_side_answer_becomes_a_cause_without_naming_the_address(self):
        _StubHandler.status = 503
        answer = phash_endpoint.probe(self.base())
        self.assertEqual(answer, "resolver_error")
        self.assertNotIn(str(self.port), answer)
        self.assertNotIn("127.0.0.1", answer)


if __name__ == "__main__":
    unittest.main()
