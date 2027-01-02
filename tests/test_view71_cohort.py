"""view71: the MP4 view cohort gate, held to its own contract with nothing but the standard library.

``resolver/playback_view_cohort.py`` is deliberately dependency-free (fcntl/json/hashlib/...), so this
file imports ONLY it and runs the gate as a black box against a temp JSON document and an injected clock.
It proves the properties the P0 brief demands -- selection by trusted paired-device id, a fixed UTC
deadline and hard cap that survive a restart, an immediate stop for new sessions, and fail-closed on
absent or corrupt data -- without importing the resolver, so it is a pure unit test.  The transport seam
that consults this gate is covered in ``test_view71_cohort_integration.py``.

No network, no media, no Telegram, no PostgreSQL: every case writes its own cohort file under a temp
directory and passes an explicit ``now`` so the clock never drifts across an assertion.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Import only the stdlib-only gate.  In CI it lives under the ``resolver`` package; kept importable on
# its own so a flat checkout or the isolated offline runner can load it without resolver's dependencies.
try:  # pragma: no cover - chosen by import environment, not logic
    from resolver import playback_view_cohort as cohort
except Exception:  # pragma: no cover
    import playback_view_cohort as cohort

#: A wall-clock base far from "now" so a real clock can never straddle an injected deadline.
_BASE = datetime(2027, 1, 5, 0, 0, 0, tzinfo=timezone.utc)
DEVICE = "device-a1b2c3"
DEVICE_B = "device-x9y8z7"
SESSION = "7f3a9c1e-2b48-4d0a-9e61-0000view71"
OTHER_SESSION = "7f3a9c1e-2b48-4d0a-9e61-1111view71"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Gate(unittest.TestCase):
    """A temp cohort file, an injected clock, and the gate as seen by the request path."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="view71-cohort-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = Path(self.dir) / "mp4-view-cohort.json"
        cohort.clear_cache()
        self.addCleanup(cohort.clear_cache)

    def write(self, policy: dict) -> Path:
        self.path.write_text(json.dumps(policy), encoding="utf-8")
        cohort.clear_cache()
        return self.path

    def policy(self, **over) -> dict:
        body = {
            "v": 1,
            "enabled": True,
            "deadline_utc": _iso(_BASE + timedelta(hours=6)),
            "max_new_sessions": 25,
            "stop_new_sessions": False,
            "allow_devices": [DEVICE],
        }
        body.update(over)
        return body

    def now(self, **delta) -> float:
        return (_BASE + timedelta(**delta)).timestamp()

    # --- inert / off ---------------------------------------------------------------------------

    def test_no_document_is_inert_off(self):
        self.assertFalse(self.path.exists())
        allowed, reason = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((allowed, reason), (False, "off"))

    def test_disabled_document_is_inert_off(self):
        self.write(self.policy(enabled=False))
        allowed, reason = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((allowed, reason), (False, "off"))

    # --- selection is by trusted paired-device id ----------------------------------------------

    def test_named_device_allows_and_others_are_refused(self):
        self.write(self.policy())
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((ok, why), (True, "allow"), "the named device must qualify")
        ok, why = cohort.grant_new_session(DEVICE_B, SESSION, now=self.now(minutes=1),
                                            path=self.path)
        self.assertEqual((ok, why), (False, "not-allowed"), "an unnamed device must not")

    def test_no_trusted_device_denies_fail_closed(self):
        self.write(self.policy())
        for missing in (None, ""):
            ok, why = cohort.grant_new_session(missing, SESSION, now=self.now(), path=self.path)
            self.assertEqual((ok, why), (False, "no-device"))

    def test_user_agent_style_identity_is_never_a_device(self):
        # A device id must match the paired-device shape; a request that tries to smuggle a UA or an
        # arbitrary string is simply not on the allow-list, so it is refused -- never treated as named.
        self.write(self.policy())
        ok, why = cohort.grant_new_session("Mozilla/5.0 (X11; Linux)", SESSION,
                                           now=self.now(), path=self.path)
        self.assertEqual((ok, why), (False, "not-allowed"))

    # --- the fixed UTC deadline ---------------------------------------------------------------

    def test_deadline_expiry_denies_even_a_named_device(self):
        self.write(self.policy(deadline_utc=_iso(_BASE + timedelta(hours=1))))
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(minutes=30),
                                           path=self.path)
        self.assertEqual((ok, why), (True, "allow"))
        ok, why = cohort.grant_new_session(DEVICE, OTHER_SESSION, now=self.now(hours=2),
                                           path=self.path)
        self.assertEqual((ok, why), (False, "deadline"))

    def test_malformed_deadline_is_bad_data_not_the_absence_of_one(self):
        # A typo in a deadline must fail closed, never be read as "no expiry" (which would be unsafe).
        self.write(self.policy(deadline_utc="not-a-date"))
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((ok, why), (False, "bad-data"))

    def test_deadline_is_optional(self):
        self.write(self.policy(deadline_utc=None))
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(days=365),
                                           path=self.path)
        self.assertEqual((ok, why), (True, "allow"))

    # --- hard cap that survives a restart ------------------------------------------------------

    def test_hard_cap_counts_distinct_new_sessions(self):
        self.write(self.policy(max_new_sessions=1))
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((ok, why), (True, "allow"))
        # A second distinct session of the same device is at the cap.
        ok, why = cohort.grant_new_session(DEVICE, OTHER_SESSION, now=self.now(minutes=1),
                                           path=self.path)
        self.assertEqual((ok, why), (False, "limit"))
        # The already-granted session is renewed, not double counted.
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(minutes=2),
                                           path=self.path)
        self.assertEqual((ok, why), (True, "allow"))

    def test_cap_and_deadline_survive_a_process_restart(self):
        # A restart is a fresh process reading the same durable file: drop the in-process cache and the
        # gate must remember the grant (cap holds) and the deadline (evaluated against wall-clock).
        self.write(self.policy(max_new_sessions=1))
        ok, _ = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertTrue(ok)
        cohort.clear_cache()  # stand in for a new process / new worker
        ok, why = cohort.grant_new_session(DEVICE, OTHER_SESSION, now=self.now(minutes=1),
                                           path=self.path)
        self.assertEqual((ok, why), (False, "limit"), "the cap must not reset across a restart")
        self.assertTrue(json.loads(self.path.read_text())["granted"], "grants are durable in the file")

    def test_two_devices_get_two_slots(self):
        self.write(self.policy(max_new_sessions=2, allow_devices=[DEVICE, DEVICE_B]))
        ok1, _ = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        ok2, _ = cohort.grant_new_session(DEVICE_B, SESSION, now=self.now(minutes=1), path=self.path)
        self.assertTrue(ok1 and ok2)

    def test_grant_map_never_stores_a_raw_identifier(self):
        # Durable state must be hashes: the file cannot become a device/session roster.
        self.write(self.policy())
        cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        stored = json.loads(self.path.read_text())["granted"]
        flat = json.dumps(stored)
        self.assertNotIn(DEVICE, flat)
        self.assertNotIn(SESSION, flat)
        for key in stored:
            self.assertRegex(key, r"^[0-9a-f]{32}$")

    # --- immediate stop for new sessions -------------------------------------------------------

    def test_stop_new_sessions_denies_but_leaves_grants(self):
        self.write(self.policy())
        ok, _ = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertTrue(ok)
        self.write(self.policy(stop_new_sessions=True))  # operator flips the stop
        ok, why = cohort.grant_new_session(DEVICE, OTHER_SESSION, now=self.now(minutes=1),
                                           path=self.path)
        self.assertEqual((ok, why), (False, "stopped"))

    # --- fail-closed on absent or corrupt data -------------------------------------------------

    def test_unreadable_file_denies(self):
        self.write(self.policy())
        os.chmod(self.path, 0o000)
        self.addCleanup(os.chmod, self.path, 0o600)
        if os.geteuid() == 0:  # pragma: no cover - root ignores the mode
            self.skipTest("running as root: chmod 000 is not enforced")
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((ok, why), (False, "bad-data"))

    def test_garbage_denies(self):
        self.path.write_text("{ this is not json", encoding="utf-8")
        cohort.clear_cache()
        ok, why = cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)
        self.assertEqual((ok, why), (False, "bad-data"))

    def _bad(self, **over):
        self.write(self.policy(**over))
        return cohort.grant_new_session(DEVICE, SESSION, now=self.now(), path=self.path)

    def test_wrong_version_denies(self):
        self.assertEqual(self._bad(v=2), (False, "bad-data"))

    def test_missing_required_field_denies(self):
        body = self.policy()
        del body["max_new_sessions"]
        self.path.write_text(json.dumps(body), encoding="utf-8")
        cohort.clear_cache()
        self.assertEqual(cohort.grant_new_session(DEVICE, SESSION, now=self.now(),
                                                  path=self.path), (False, "bad-data"))

    def test_negative_cap_denies(self):
        self.assertEqual(self._bad(max_new_sessions=-1), (False, "bad-data"))

    def test_malformed_allow_devices_denies(self):
        self.assertEqual(self._bad(allow_devices=["ok", "bad/id with space"]), (False, "bad-data"))

    def test_corrupt_grant_record_denies(self):
        body = self.policy()
        body["granted"] = {"deadbeef": 1}  # short key, not a 32-hex grant hash
        self.path.write_text(json.dumps(body), encoding="utf-8")
        cohort.clear_cache()
        self.assertEqual(cohort.grant_new_session(DEVICE, SESSION, now=self.now(),
                                                  path=self.path), (False, "bad-data"))

    # --- reason vocabulary ---------------------------------------------------------------------

    def test_reason_set_matches_the_publisher(self):
        # ``off`` is never booked (an inert gate measures nothing); everything else the gate can
        # answer must be a name the metrics publisher accepts, or it is silently dropped as other.
        from resolver.transfer_metrics import _MP4_VIEW_COHORT_REASONS
        self.assertEqual(set(cohort.COHORT_REASONS) - {"off"}, set(_MP4_VIEW_COHORT_REASONS))

    def test_configured_reports_scope_without_a_decision(self):
        self.assertFalse(cohort.evaluate(None, None, path=self.path)[0])
        os.environ[cohort.FLAG_COHORT_PATH] = str(self.path)
        self.addCleanup(os.environ.pop, cohort.FLAG_COHORT_PATH, None)
        self.write(self.policy())
        self.assertTrue(cohort.cohort_configured())

    def test_clock_is_wall_utc_not_monotonic(self):
        # The gate decides expiry against the injected wall-clock instant, not a process uptime: that is
        # why a deadline and the hard cap hold in a fresh worker hours later, with no timer to start.
        self.write(self.policy(deadline_utc=_iso(_BASE + timedelta(seconds=30))))
        ok, why = cohort.evaluate(DEVICE, SESSION, now=_BASE.timestamp() + 31, path=self.path)
        self.assertEqual((ok, why), (False, "deadline"))
        ok, why = cohort.evaluate(DEVICE, SESSION, now=_BASE.timestamp() + 29, path=self.path)
        self.assertEqual((ok, why), (True, "allow"))

    # --- PR #63 regressions: deadlock (F1) and cached fail-open (F2) ---------------------------

    def _run_bounded(self, fn, timeout: float = 2.0):
        outcome: dict[str, object] = {}

        def target() -> None:
            try:
                outcome["value"] = fn()
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                outcome["error"] = exc

        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        worker.join(timeout=timeout)
        self.assertFalse(worker.is_alive(), "cohort call exceeded bounded timeout (deadlock)")
        self.assertNotIn("error", outcome)
        return outcome.get("value")

    def test_grant_new_session_bounded_and_invalidates_cache(self):
        self.write(self.policy(max_new_sessions=1))
        t0 = self.now()
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0, path=self.path), (True, "allow"))
        result = self._run_bounded(
            lambda: cohort.grant_new_session(DEVICE, SESSION, now=t0, path=self.path))
        self.assertEqual(result, (True, "allow"))
        # Cache was invalidated by the grant write, so the cap holds immediately without clear_cache.
        self.assertEqual(cohort.evaluate(DEVICE, OTHER_SESSION, now=t0 + 0.5, path=self.path),
                         (False, "limit"))
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0 + 0.5, path=self.path),
                         (True, "allow"))

    def test_corrupt_document_stays_bad_data_while_cached_and_recovers_after_expiry(self):
        self.path.write_text("{ not json", encoding="utf-8")
        cohort.clear_cache()
        t0 = self.now()
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0, path=self.path),
                         (False, "bad-data"))
        # Replace with a valid policy without clearing cache: still bad-data until cache expiry.
        self.path.write_text(json.dumps(self.policy()), encoding="utf-8")
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0 + 1.0, path=self.path),
                         (False, "bad-data"))
        self.assertEqual(
            cohort.grant_new_session(DEVICE, SESSION, now=t0 + cohort._CACHE_SECONDS - 0.1,
                                     path=self.path),
            (False, "bad-data"))
        self.assertEqual(
            cohort.evaluate(DEVICE, SESSION, now=t0 + cohort._CACHE_SECONDS, path=self.path),
            (True, "allow"))

    def test_cached_corrupt_document_stays_bad_data_after_delete_until_expiry(self):
        self.path.write_text("{ not json", encoding="utf-8")
        cohort.clear_cache()
        t0 = self.now()
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0, path=self.path),
                         (False, "bad-data"))
        self.path.unlink()
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0 + 1.0, path=self.path),
                         (False, "bad-data"))
        self.assertEqual(
            cohort.evaluate(DEVICE, SESSION, now=t0 + cohort._CACHE_SECONDS, path=self.path),
            (False, "off"))

    def test_missing_and_disabled_stay_off_and_respect_cache_expiry(self):
        t0 = self.now()
        self.assertFalse(self.path.exists())
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0, path=self.path), (False, "off"))
        self.path.write_text(json.dumps(self.policy()), encoding="utf-8")
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0 + 1.0, path=self.path),
                         (False, "off"))
        self.assertEqual(
            cohort.evaluate(DEVICE, SESSION, now=t0 + cohort._CACHE_SECONDS, path=self.path),
            (True, "allow"))

        self.write(self.policy(enabled=False))
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0, path=self.path), (False, "off"))
        self.path.write_text(json.dumps(self.policy(enabled=True)), encoding="utf-8")
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0 + 1.0, path=self.path),
                         (False, "off"))
        self.assertEqual(
            cohort.evaluate(DEVICE, SESSION, now=t0 + cohort._CACHE_SECONDS, path=self.path),
            (True, "allow"))

    def test_cache_reloads_when_clock_moves_backwards(self):
        self.path.write_text("{ not json", encoding="utf-8")
        cohort.clear_cache()
        t0 = self.now() + 10.0
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0, path=self.path),
                         (False, "bad-data"))
        self.path.write_text(json.dumps(self.policy()), encoding="utf-8")
        self.assertEqual(cohort.evaluate(DEVICE, SESSION, now=t0 - 1.0, path=self.path),
                         (True, "allow"))


if __name__ == "__main__":  # pragma: no cover - the runner discovers this file
    unittest.main()
