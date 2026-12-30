"""Pure-stdlib tests for the durable MP4 view binding ledger.

The ledger is the durable half of B2: an opaque hashed record of which representation a session was
served, written atomically under a lock on the data volume.  These tests run without the resolver
runtime (no telethon, psycopg or fastapi): only the store module and a temporary directory.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from resolver import playback_binding_store as store
except ImportError:  # flat staging in the hermetic testguard
    import playback_binding_store as store


class _Ledger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="binding-store-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "bindings.json")
        self.env = patch.dict(os.environ, {
            store.FLAG_BINDING_PATH: self.path,
            store.FLAG_BINDING_TTL: "100",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _ids(self, session="session-raw-1", ref="ref-raw-1", file_key="file-raw-1", total=1024):
        return (store.scope_key(session, ref, total),
                store.file_key_hash(ref, file_key, total))


class TestLedgerRoundTrip(_Ledger):
    def test_bindings_round_trip_and_scopes_are_isolated(self):
        scope_a, file_a = self._ids()
        scope_b, file_b = self._ids(session="session-raw-2")
        store.bind(scope_a, file_a, "identity", now=1000)
        store.bind(scope_b, file_b, "0123456789abcdef", now=1000)
        self.assertEqual(store.load_scope(scope_a, now=1050), {file_a: "identity"})
        self.assertEqual(store.load_scope(scope_b, now=1050), {file_b: "0123456789abcdef"})
        self.assertEqual(store.load_scope("missing-scope", now=1050), {})

    def test_forget_removes_only_one_binding_and_clear_empties_the_ledger(self):
        scope_a, file_a = self._ids()
        scope_b, file_b = self._ids(session="session-raw-2")
        store.bind(scope_a, file_a, "identity", now=1000)
        store.bind(scope_b, file_b, "identity", now=1000)
        store.forget(scope_a, file_a, now=1010)
        self.assertEqual(store.load_scope(scope_a, now=1020), {})
        self.assertEqual(store.load_scope(scope_b, now=1020), {file_b: "identity"})
        store.forget(scope_a, file_a, now=1030)
        store.clear()
        self.assertEqual(store.load_scope(scope_a, now=1040), {})
        self.assertEqual(store.load_scope(scope_b, now=1040), {})
        self.assertEqual(json.loads(Path(self.path).read_text()), {"v": 1, "scopes": {}})

    def test_invalid_representations_are_refused(self):
        scope, file_hash = self._ids()
        for bad in ("not-a-digest", "ABCDEF0123456789", "0123456789abcde", "0123456789abcdef0",
                    "0123456789abcdef\n", ""):
            with self.assertRaises(store.BindingStoreError):
                store.bind(scope, file_hash, bad, now=1000)
        self.assertFalse(os.path.exists(self.path))
        store.bind(scope, file_hash, "identity", now=1000)
        self.assertEqual(store.load_scope(scope, now=1001), {file_hash: "identity"})


class TestLifetimeAndBounds(_Ledger):
    def test_expiry_is_session_lived_and_same_value_does_not_refresh_it(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "identity", now=1000)
        self.assertEqual(store.load_scope(scope, now=1099), {file_hash: "identity"})
        self.assertEqual(store.load_scope(scope, now=1100), {})
        # A repeat write of the same value is a no-op: a long playback session does not slide its TTL.
        store.bind(scope, file_hash, "identity", now=1080)
        self.assertEqual(store.load_scope(scope, now=1100), {},
                         "repeating the same binding refreshed the fixed session TTL")
        # After expiry a fresh decision can bind a new representation for a new lifetime.
        store.bind(scope, file_hash, "0123456789abcdef", now=1101)
        self.assertEqual(store.load_scope(scope, now=1150), {file_hash: "0123456789abcdef"})
        self.assertEqual(store.load_scope(scope, now=1201), {})

    def test_entries_are_capped_and_oldest_expiry_is_evicted(self):
        scope, _ = self._ids()
        with patch.object(store, "MAX_ENTRIES", 2):
            rows = [(f"{n:032x}", f"000000000000000{n}") for n in range(1, 4)]
            for index, (file_hash, representation) in enumerate(rows):
                store.bind(scope, file_hash, representation, now=1000 + index)
            live = store.load_scope(scope, now=1050)
        self.assertEqual(len(live), 2)
        self.assertNotIn(rows[0][0], live, "the earliest-expiring binding was not the one evicted")
        self.assertEqual(live[rows[1][0]], rows[1][1])
        self.assertEqual(live[rows[2][0]], rows[2][1])

    def test_ttl_configuration_is_bounded(self):
        with patch.dict(os.environ, {store.FLAG_BINDING_TTL: "0"}):
            self.assertEqual(store.binding_ttl_seconds(), store.DEFAULT_BINDING_TTL_SECONDS)
        with patch.dict(os.environ, {store.FLAG_BINDING_TTL: "abc"}):
            self.assertEqual(store.binding_ttl_seconds(), store.DEFAULT_BINDING_TTL_SECONDS)
        with patch.dict(os.environ, {store.FLAG_BINDING_TTL: "0.001"}):
            self.assertEqual(store.binding_ttl_seconds(), store.DEFAULT_BINDING_TTL_SECONDS)
        with patch.dict(os.environ, {store.FLAG_BINDING_TTL: "120"}):
            self.assertEqual(store.binding_ttl_seconds(), 120.0)


class TestPrivacy(_Ledger):
    def test_the_ledger_holds_no_raw_session_ref_or_file_key(self):
        values = ("session-SECRET-123", "ref-SECRET-456", "file-key-SECRET-789")
        scope = store.scope_key(values[0], values[1], 2048)
        file_hash = store.file_key_hash(values[1], values[2], 2048)
        store.bind(scope, file_hash, "fedcba9876543210", now=1000)
        raw = Path(self.path).read_text()
        for secret in values:
            self.assertNotIn(secret, raw, f"raw identifier leaked into the durable ledger: {secret}")
        self.assertIn(scope, raw)
        self.assertIn(file_hash, raw)
        self.assertIn("fedcba9876543210", raw)
        self.assertEqual(len(scope), 32)
        self.assertEqual(len(file_hash), 32)
        self.assertEqual(store.scope_key(values[0], values[1], 2048), scope)
        self.assertNotEqual(store.scope_key(values[0], values[1], 2049), scope)
        self.assertNotEqual(store.file_key_hash(values[1], values[2], 2048),
                            store.file_key_hash(values[1], values[2] + "x", 2048))


class TestFailClosed(_Ledger):
    def test_a_corrupt_ledger_is_an_error_not_an_empty_scope(self):
        scope, file_hash = self._ids()
        Path(self.path).write_text("{broken")
        with self.assertRaises(store.BindingStoreError):
            store.load_scope(scope, now=1000)
        with self.assertRaises(store.BindingStoreError):
            store.bind(scope, file_hash, "identity", now=1000)
        with self.assertRaises(store.BindingStoreError):
            store.forget(scope, file_hash, now=1000)

    def test_a_structurally_invalid_ledger_is_an_error(self):
        scope, _ = self._ids()
        for payload in (
            {"v": 2, "scopes": {}},
            {"v": 1},
            {"v": 1, "scopes": {"s": {"f": ["identity"]}}},
            {"v": 1, "scopes": {"s": {"f": ["bad", 10.0]}}},
            {"v": 1, "scopes": {"s": {"f": ["identity", True]}}},
            {"v": 1, "scopes": {scope: {"f": ["identity", 10.0]}}},
            {"v": 1, "scopes": {scope + "\n": {"\x00" * 32: ["identity", 10.0]}}},
            {"v": 1, "scopes": {scope: {"\x00" * 32: ["identity", float("nan")]}}},
            {"v": 1, "scopes": {}, "extra": 1},
        ):
            Path(self.path).write_text(json.dumps(payload))
            with self.assertRaises(store.BindingStoreError):
                store.load_scope(scope, now=1000)

    def test_an_unwritable_location_fails_closed(self):
        scope, file_hash = self._ids()
        blocker = os.path.join(self.tmp, "not-a-directory")
        Path(blocker).write_text("x")
        blocked_path = os.path.join(blocker, "bindings.json")
        with patch.dict(os.environ, {store.FLAG_BINDING_PATH: blocked_path}):
            with self.assertRaises(store.BindingStoreError):
                store.bind(scope, file_hash, "identity", now=1000)
            with self.assertRaises(store.BindingStoreError):
                store.load_scope(scope, now=1000)

    def test_a_directory_in_place_of_the_ledger_fails_closed(self):
        scope, _ = self._ids()
        directory = os.path.join(self.tmp, "as-directory")
        os.makedirs(directory)
        with patch.dict(os.environ, {store.FLAG_BINDING_PATH: directory}):
            with self.assertRaises(store.BindingStoreError):
                store.load_scope(scope, now=1000)
            with self.assertRaises(store.BindingStoreError):
                store.clear()

    def test_a_write_leaves_no_temporary_file_behind(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "identity", now=1000)
        names = sorted(os.listdir(self.tmp))
        self.assertEqual(names, ["bindings.json", "bindings.json.lock"])


if __name__ == "__main__":
    unittest.main()
