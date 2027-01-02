"""view71: the cohort gate as the resolver's transport seam actually uses it.

``test_view71_cohort.py`` proves the gate in isolation; this proves the WIRING -- that
``resolver.playback_view.transport_choice`` consults the gate only where it would *start* a new view, on
the trusted paired-device id read from the request context, and that the outcome lands on the separate
``mp4_view.cohort`` tally.  It uses the same layout double and stream manager as the serve38 binding
tests: no Telegram, no network, no media, no PostgreSQL.

The invariants under test, straight from the P0 brief: default OFF / inert when no cohort is configured
(zero behaviour change), selection by paired-device id alone, an immediate stop that only affects NEW
sessions, a bound session that is never moved between byte orders (no mixing), fail-closed on absent or
broken data, and a metric separate from the untouched ``measure71`` canary.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

import serve38_layout_double as layout_double
from common import transfer_priority
from resolver import playback_view
from resolver import playback_view_cohort as cohort
from resolver.transfer_metrics import get_transfer_metrics
from resolver.telegram_stream import ParallelTelegramStreamManager

CHUNK = layout_double.CHUNK
BLOCK = 4 * CHUNK
SESSION = "7f3a9c1e-2b48-4d0a-9e61-0000view71"
OTHER = "7f3a9c1e-2b48-4d0a-9e61-1111view71"
REF = "telegram:-1002003004005:7777:fictional-only"
FILE_KEY = "tg:chan:1:doc:57524"
ALLOWED = "device-allow-1"
STRANGER = "device-stranger-2"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_ts(ts: float) -> str:
    return _iso(datetime.fromtimestamp(ts, timezone.utc))


class _Fetch:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.requests: list[tuple[int, int]] = []

    async def __call__(self, offset: int, length: int) -> bytes:
        self.requests.append((int(offset), int(length)))
        return self.data[offset:offset + length]


class CohortTransport(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.binding_dir = tempfile.mkdtemp(prefix="view71-it-bind-")
        self.cohort_dir = tempfile.mkdtemp(prefix="view71-it-cohort-")
        self.cohort_file = Path(self.cohort_dir) / "mp4-view-cohort.json"
        metrics = get_transfer_metrics()
        metrics.reset()
        self.addCleanup(metrics.reset)
        self.env = patch.dict(os.environ, {
            playback_view.FLAG_ENABLED: "true",
            playback_view.FLAG_DECIDE_WAIT: "5",
            playback_view.binding_store.FLAG_BINDING_PATH:
                os.path.join(self.binding_dir, "bindings.json"),
            cohort.FLAG_COHORT_PATH: str(self.cohort_file),
        })
        self.env.start()
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.addCleanup(self.env.stop)
        self.addCleanup(cohort.clear_cache)
        self.addCleanup(shutil.rmtree, self.binding_dir, True)
        self.addCleanup(shutil.rmtree, self.cohort_dir, True)

    def publish_double(self) -> None:
        """Stand in for layout38 at the import path production uses, and build a file to judge."""
        fake = types.ModuleType("resolver.mp4_layout")
        fake.build_layout = layout_double.build_layout
        self.enterContext(patch.dict(sys.modules, {"resolver.mp4_layout": fake}))
        self.module = layout_double
        self.file = layout_double.build_file(video=8, middle=40, audio=8, pad=BLOCK)
        self.total = len(self.file["bytes"])

    def cohort_on(self, **over) -> None:
        body = {
            "v": 1,
            "enabled": True,
            "deadline_utc": _iso_ts(time.time() + 10 * 86400),  # real-now + 10 days: never expired
            "max_new_sessions": 25,
            "stop_new_sessions": False,
            "allow_devices": [ALLOWED],
        }
        body.update(over)
        self.cohort_file.write_text(json.dumps(body), encoding="utf-8")
        cohort.clear_cache()

    def transport(self, device, session, *, offset=0, length=None) -> str:
        length = self.total if length is None else length
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(session), \
                transfer_priority.playback_device_id_context(device):
            return playback_view.transport_choice(
                ref=REF, file_key=FILE_KEY, total=self.total, offset=offset, length=length)

    def cohort_metric(self) -> dict:
        return (get_transfer_metrics().mp4_view_record() or {}).get("cohort", {})

    # --- default OFF / inert --------------------------------------------------------------------

    def test_unconfigured_cohort_changes_nothing(self):
        self.publish_double()  # no cohort file at all
        self.assertFalse(self.cohort_file.exists())
        self.assertEqual(self.transport(STRANGER, SESSION), playback_view.TRANSPORT_VIEW,
                         "an unconfigured gate must not narrow the switch")
        self.assertEqual(self.cohort_metric(), {}, "an inert gate must book no cohort metric")

    def test_disabled_cohort_is_inert(self):
        self.publish_double()
        self.cohort_on(enabled=False)
        self.assertEqual(self.transport(STRANGER, SESSION), playback_view.TRANSPORT_VIEW)
        self.assertEqual(self.cohort_metric(), {})

    # --- selection is by trusted paired-device id -----------------------------------------------

    def test_named_device_qualifies_other_devices_do_not(self):
        self.publish_double()
        self.cohort_on()
        self.assertEqual(self.transport(ALLOWED, SESSION), playback_view.TRANSPORT_VIEW)
        self.assertEqual(self.transport(STRANGER, OTHER), playback_view.TRANSPORT_IDENTITY)
        metric = self.cohort_metric()
        self.assertEqual(metric.get("allow"), 1)
        self.assertEqual(metric.get("not-allowed"), 1)

    def test_a_valid_session_without_a_paired_device_is_refused(self):
        # The web Range path: a self-named viewer (a real SID) that carries no authenticated device.
        # Selection is by device id, so a good SID alone does NOT qualify -- no UA/SID/IP trust.
        self.publish_double()
        self.cohort_on()
        self.assertEqual(self.transport(None, SESSION), playback_view.TRANSPORT_IDENTITY)
        self.assertEqual(self.cohort_metric().get("no-device"), 1)

    # --- fail-closed on broken data -------------------------------------------------------------

    def test_corrupt_cohort_refuses_everything(self):
        self.publish_double()
        self.cohort_file.write_text("{ not json", encoding="utf-8")
        cohort.clear_cache()
        self.assertEqual(self.transport(ALLOWED, SESSION), playback_view.TRANSPORT_IDENTITY)
        self.assertEqual(self.cohort_metric().get("bad-data"), 1)

    # --- fixed deadline and hard cap -------------------------------------------------------------

    def test_deadline_past_serves_stored(self):
        self.publish_double()
        self.cohort_on(deadline_utc=_iso_ts(time.time() - 3600))  # one hour ago
        self.assertEqual(self.transport(ALLOWED, SESSION), playback_view.TRANSPORT_IDENTITY)
        self.assertEqual(self.cohort_metric().get("deadline"), 1)

    def test_hard_cap_bounds_distinct_new_sessions(self):
        self.publish_double()
        self.cohort_on(max_new_sessions=1)
        self.assertEqual(self.transport(ALLOWED, SESSION), playback_view.TRANSPORT_VIEW)
        self.assertEqual(self.transport(ALLOWED, OTHER), playback_view.TRANSPORT_IDENTITY,
                         "a second distinct session over the cap must not start a view")
        self.assertEqual(self.cohort_metric().get("limit"), 1)

    # --- immediate stop for NEW sessions, but never a mixed representation ---------------------

    async def test_stop_new_sessions_leaves_an_existing_seance_intact(self):
        self.publish_double()
        self.cohort_on()
        fetch = _Fetch(self.file["bytes"])
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=4, block_size=BLOCK, read_ahead_bytes=3 * BLOCK,
            max_cache_bytes=8 * 1024 * 1024, cache_ttl_seconds=120.0,
            download_timeout_seconds=30.0, timeout_retries=0, error_retries=0)
        self.addCleanup(mgr.close)

        async def bound_read(session, offset, length):
            with transfer_priority.transfer_role("playback"), \
                    transfer_priority.playback_session_id_context(session), \
                    transfer_priority.playback_device_id_context(ALLOWED):
                choice = playback_view.transport_choice(
                    ref=REF, file_key=FILE_KEY, total=self.total, offset=offset, length=length)
                if choice != playback_view.TRANSPORT_VIEW:
                    return choice
                stream = await playback_view.select_view(
                    ref=REF, file_key=FILE_KEY, total=self.total, offset=offset, length=length,
                    fetch=fetch, manager=mgr,
                    stream_kwargs={"job_key": "a", "account_id": "a",
                                   "playback_session_id": session, "background": False})
                if stream is None:
                    return choice
                try:
                    async for _ in stream:
                        pass
                finally:
                    await stream.aclose()
                return choice

        first = await bound_read(SESSION, 0, self.total)
        self.assertEqual(first, playback_view.TRANSPORT_VIEW, "the allowed device never got its view")

        # Operator flips the stop.  A continuation of the bound session (a seek) is honoured, not
        # re-judged, so the byte order is never spliced; a brand-new session is refused.
        self.cohort_on(stop_new_sessions=True)
        get_transfer_metrics().reset()
        seek = await bound_read(SESSION, CHUNK, self.total - CHUNK)
        self.assertEqual(seek, playback_view.TRANSPORT_VIEW,
                         "a stop moved an already-bound seance to the stored order")
        self.assertEqual(self.transport(ALLOWED, OTHER), playback_view.TRANSPORT_IDENTITY,
                         "stop_new_sessions did not refuse a new session")
        self.assertGreaterEqual(self.cohort_metric().get("stopped", 0), 1)
        self.assertIsNone(self.cohort_metric().get("allow"), "the bound seek must not re-book allow")

    def test_rollback_renders_the_gate_inert(self):
        self.publish_double()
        self.cohort_on()
        self.assertEqual(self.transport(STRANGER, SESSION), playback_view.TRANSPORT_IDENTITY)
        self.cohort_file.unlink()  # rollback: remove the cohort document
        cohort.clear_cache()
        get_transfer_metrics().reset()
        self.assertEqual(self.transport(STRANGER, SESSION), playback_view.TRANSPORT_IDENTITY,
                         "deleting the cohort must not move an already-bound identity session")
        self.assertEqual(self.transport(STRANGER, OTHER), playback_view.TRANSPORT_VIEW,
                         "deleting the cohort must restore the switch-only behaviour")
        self.assertEqual(self.cohort_metric(), {})

    # --- PR #63 regressions: deadlock (F1) and cached fail-open (F2) ---------------------------

    def _transport_bounded(self, device, session, *, timeout: float = 2.0) -> str:
        outcome: dict[str, object] = {}

        def target() -> None:
            try:
                outcome["value"] = self.transport(device, session)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                outcome["error"] = exc

        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        worker.join(timeout=timeout)
        self.assertFalse(worker.is_alive(), "transport_choice exceeded bounded timeout (deadlock)")
        self.assertNotIn("error", outcome)
        return outcome["value"]  # type: ignore[return-value]

    def test_first_allowed_transport_choice_does_not_deadlock(self):
        self.publish_double()
        self.cohort_on()
        self.assertEqual(self._transport_bounded(ALLOWED, SESSION), playback_view.TRANSPORT_VIEW)
        self.assertEqual(self.cohort_metric().get("allow"), 1)
        self.assertIsNone(self.cohort_metric().get("bad-data"))

    def test_corrupt_cohort_fails_closed_across_cache_window_and_recovers(self):
        self.publish_double()
        self.cohort_file.write_text("{ not json", encoding="utf-8")
        cohort.clear_cache()
        t0 = time.time()
        clock = [t0]
        s3 = "7f3a9c1e-2b48-4d0a-9e61-2222view71"
        s4 = "7f3a9c1e-2b48-4d0a-9e61-3333view71"
        s5 = "7f3a9c1e-2b48-4d0a-9e61-4444view71"
        with patch.object(cohort, "_now", side_effect=lambda: clock[0]):
            self.assertEqual(self.transport(ALLOWED, SESSION), playback_view.TRANSPORT_IDENTITY)
            clock[0] = t0 + 1.0
            self.assertEqual(self.transport(STRANGER, OTHER), playback_view.TRANSPORT_IDENTITY)
            # Replace with a valid policy without clearing cache: still fails closed inside window.
            self.cohort_file.write_text(json.dumps({
                "v": 1,
                "enabled": True,
                "deadline_utc": _iso_ts(t0 + 10 * 86400),
                "max_new_sessions": 25,
                "stop_new_sessions": False,
                "allow_devices": [ALLOWED],
            }), encoding="utf-8")
            clock[0] = t0 + 2.0
            self.assertEqual(self.transport(ALLOWED, s3), playback_view.TRANSPORT_IDENTITY)
            self.assertEqual(self.cohort_metric().get("bad-data"), 3)
            self.assertIsNone(self.cohort_metric().get("allow"))
            # Once the cache window expires, the repaired document governs normally.
            clock[0] = t0 + cohort._CACHE_SECONDS
            self.assertEqual(self.transport(STRANGER, s4), playback_view.TRANSPORT_IDENTITY)
            self.assertEqual(self._transport_bounded(ALLOWED, s5), playback_view.TRANSPORT_VIEW)
            self.assertEqual(self.cohort_metric().get("not-allowed"), 1)
            self.assertEqual(self.cohort_metric().get("allow"), 1)

    def test_unconfigured_and_disabled_stay_inert_across_cache_window(self):
        self.publish_double()
        t0 = time.time()
        clock = [t0]
        with patch.object(cohort, "_now", side_effect=lambda: clock[0]):
            self.assertEqual(self.transport(STRANGER, SESSION), playback_view.TRANSPORT_VIEW)
            clock[0] = t0 + 1.0
            self.assertEqual(self.transport(STRANGER, OTHER), playback_view.TRANSPORT_VIEW)
            self.assertEqual(self.cohort_metric(), {})

            self.cohort_on(enabled=False)
            clock[0] = t0 + 2.0
            self.assertEqual(self.transport(STRANGER, "7f3a9c1e-2b48-4d0a-9e61-5555view71"),
                             playback_view.TRANSPORT_VIEW)
            clock[0] = t0 + 3.0
            self.assertEqual(self.transport(STRANGER, "7f3a9c1e-2b48-4d0a-9e61-6666view71"),
                             playback_view.TRANSPORT_VIEW)
            self.assertEqual(self.cohort_metric(), {})
