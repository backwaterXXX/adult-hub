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
    def test_expiry_is_session_lived_and_a_repeat_of_a_live_value_costs_no_write(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "identity", now=1000)
        self.assertEqual(store.load_scope(scope, now=1099), {file_hash: "identity"})
        self.assertEqual(store.load_scope(scope, now=1100), {})
        # A repeat write of a live binding keeps its original expiry: the ledger is not rewritten by every
        # request of one stream.  Refreshing a record that is still reading is `renew`'s job, and it asks
        # only in the last half of the lifetime (ttl38) -- so this bind() at 1080 must not slide anything.
        self.assertEqual(store.bind(scope, file_hash, "identity", now=1080), 1100.0)
        self.assertEqual(store.load_scope(scope, now=1100), {},
                         "repeating a live binding refreshed the session TTL")
        # A binding whose horizon had passed is a stale claim: the caller states the fact again now, so it
        # gets a fresh lifetime rather than the read-as-nothing that used to strand an active session.
        self.assertEqual(store.bind(scope, file_hash, "identity", now=1101), 1201.0)
        self.assertEqual(store.load_scope(scope, now=1200), {file_hash: "identity"})

    def test_a_lapsed_record_is_reported_as_lapsed_rather_than_as_absent(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "0123456789abcdef", now=1000)
        # Live view of the ledger: nothing.  What the serving path may still conclude: it handed view bytes.
        self.assertEqual(store.load_scope(scope, now=1100), {})
        self.assertEqual(store.load_scope_records(scope, now=1100), {})
        self.assertEqual(store.load_scope_records(scope, now=1100, include_lapsed=True),
                         {file_hash: ("0123456789abcdef", 1100.0)})
        # Past the grace period the record is gone, not merely lapsed: it is no longer evidence of
        # anything, and a process that starts afresh is allowed to judge the file from scratch.
        lapsed = store.load_scope_records(scope, now=1100 + store.LAPSE_GRACE_SECONDS,
                                         include_lapsed=True)
        self.assertEqual(lapsed, {})

    def test_a_lapsed_record_is_dropped_from_the_ledger_only_after_its_grace(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "identity", now=1000)
        inside = 1100 + store.LAPSE_GRACE_SECONDS / 2
        store.bind(store.scope_key("other", "other", 1), store.file_key_hash("other", "other", 1),
                   "identity", now=inside)
        raw = json.loads(Path(self.path).read_text())
        self.assertIn(file_hash, raw["scopes"][scope],
                      "an active session's only trace of its order was pruned inside the grace period")
        store.bind(store.scope_key("third", "third", 1), store.file_key_hash("third", "third", 1),
                   "identity", now=1100 + store.LAPSE_GRACE_SECONDS + 1)
        raw = json.loads(Path(self.path).read_text())
        self.assertNotIn(scope, raw["scopes"],
                         "a record outlived its grace period, so the ledger never shrinks")


class TestRenewal(_Ledger):
    """ttl38 blocker 2: a session that keeps reading must be able to outlive one binding lifetime."""

    def test_renewal_is_due_only_in_the_last_half_of_a_lifetime(self):
        with patch.dict(os.environ, {store.FLAG_BINDING_TTL: "100"}):
            self.assertFalse(store.renewal_due(1100, 1000))
            self.assertFalse(store.renewal_due(1100, 1050))
            self.assertTrue(store.renewal_due(1100, 1051))
            self.assertTrue(store.renewal_due(1100, 1100))
        # The ratio is of the configured lifetime, so a short TTL renews proportionally as often and a
        # long one stays rare: the ceiling on writes is (1 - ratio) * TTL of continued playback.
        with patch.dict(os.environ, {store.FLAG_BINDING_TTL: "1000"}):
            self.assertFalse(store.renewal_due(2000, 1500))
            self.assertTrue(store.renewal_due(2000, 1501))

    def test_a_comfortably_live_record_is_left_alone_and_a_due_one_is_extended(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "0123456789abcdef", now=1000)
        self.assertIsNone(store.renew(scope, file_hash, "0123456789abcdef", now=1040),
                          "a renewal was paid for on every request instead of once per half-lifetime")
        self.assertEqual(store.load_scope_records(scope, now=1050),
                         {file_hash: ("0123456789abcdef", 1100.0)})
        self.assertEqual(store.renew(scope, file_hash, "0123456789abcdef", now=1060), 1160.0)
        self.assertEqual(store.load_scope_records(scope, now=1150),
                         {file_hash: ("0123456789abcdef", 1160.0)})

    def test_an_active_session_survives_the_horizon_it_was_bound_to(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "0123456789abcdef", now=1000)
        for moment in (1060, 1120, 1180):
            store.renew(scope, file_hash, "0123456789abcdef", now=moment)
        self.assertEqual(store.load_scope(scope, now=1230), {file_hash: "0123456789abcdef"},
                         "a continuously reading session fell out of its own binding")

    def test_a_missing_record_is_installed_but_a_contradicting_one_is_not_touched(self):
        scope, file_hash = self._ids()
        self.assertEqual(store.renew(scope, file_hash, "0123456789abcdef", now=1000), 1100.0)
        # The ledger says identity, a renewal asks for a view: arbitrating that is the caller's binding
        # rule, never a side effect of a refresh, or a refresh could move a viewer onto other bytes.
        self.assertIsNone(store.renew(scope, file_hash, "identity", now=1060))
        self.assertEqual(store.load_scope_records(scope, now=1099),
                         {file_hash: ("0123456789abcdef", 1100.0)})

    def test_a_lapsed_record_of_the_same_representation_is_installed_afresh(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "identity", now=1000)
        self.assertEqual(store.renew(scope, file_hash, "identity", now=1150), 1250.0)
        self.assertEqual(store.load_scope(scope, now=1240), {file_hash: "identity"})

    def test_an_invalid_renewal_representation_is_refused(self):
        scope, file_hash = self._ids()
        with self.assertRaises(store.BindingStoreError):
            store.renew(scope, file_hash, "not-a-digest", now=1000)
        self.assertFalse(os.path.exists(self.path))

    def test_an_unwritable_location_fails_closed_on_renewal(self):
        scope, file_hash = self._ids()
        blocker = os.path.join(self.tmp, "not-a-directory")
        Path(blocker).write_text("x")
        with patch.dict(os.environ, {store.FLAG_BINDING_PATH: os.path.join(blocker, "b.json")}):
            with self.assertRaises(store.BindingStoreError):
                store.renew(scope, file_hash, "identity", now=1000)

    def test_a_renewal_leaves_no_temporary_file_behind(self):
        scope, file_hash = self._ids()
        store.bind(scope, file_hash, "identity", now=1000)
        store.renew(scope, file_hash, "identity", now=1060)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["bindings.json", "bindings.json.lock"])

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
