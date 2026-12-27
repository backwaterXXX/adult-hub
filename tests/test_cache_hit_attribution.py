"""What ``cache_hit_bytes`` is allowed to claim.

The 27.12 incident report read a 0.8% ``cache_hit_bytes / client_bytes`` ratio as
"practically cold cache" and recommended warming the cache on deploy. That field
could not support the conclusion: ``_attach_cached_locked`` marks a serve as a hit
whenever the block happens to be resident when the reader arrives, **including the
blocks this same stream's own read-ahead just fetched**. A cold, single-pass,
forward-only playback therefore reports hits while the provider delivered every
byte, and a low ratio says nothing about warmth. The existing suite worked around
the ambiguity instead of measuring it (``test_transfer_metrics`` disables prefetch
with ``read_ahead_bytes=0`` "to make the first pass deterministically all fresh
fetches").

Fake async fetch only — no Telegram, no network, no database.

Contract under test:
    cache_hit_bytes            delivered from bytes already resident when this
                               stream opened (a repeat read; cost no provider trip)
    read_ahead_served_bytes    delivered from bytes this stream's own read-ahead
                               fetched (hides latency, saves no provider bytes)
    cache_hit + read_ahead_served <= client_bytes, and both stay out of
    provider_payload accounting changes.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics

BLOCK = 512 * 1024          # production TELEGRAM_DOWNLOAD_BLOCK_BYTES
MiB = 1024 * 1024
FILE = 16 * BLOCK           # 8 MiB stand-in for the 1.5 GiB incident file


def _mgr(**kw) -> ParallelTelegramStreamManager:
    defaults = {
        "workers": 4,
        "global_workers": 12,
        "block_size": BLOCK,
        "read_ahead_bytes": 8 * BLOCK,   # prefetch ON, as in production
        "max_cache_bytes": 64 * MiB,     # production TELEGRAM_STREAM_CACHE_BYTES shape
        "cache_ttl_seconds": 300.0,      # production TELEGRAM_STREAM_CACHE_TTL_SECONDS
        "download_timeout_seconds": 30.0,
        "timeout_retries": 0,
    }
    defaults.update(kw)
    return ParallelTelegramStreamManager(**defaults)


class CacheHitAttributionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self.fetch_calls = []

    async def asyncTearDown(self) -> None:
        self.metrics.reset()

    def _totals(self) -> dict:
        return self.metrics.snapshot()["totals"]

    def _metered_fetch(self, *, first_block_delay: float = 0.0):
        async def fetch(offset: int, length: int) -> bytes:
            self.fetch_calls.append(offset)
            self.metrics.add_provider_payload(length, "playback")
            if offset == 0 and first_block_delay:
                await asyncio.sleep(first_block_delay)
            else:
                await asyncio.sleep(0)
            return bytes(str((offset // BLOCK) % 10), "ascii") * length
        return fetch

    async def _read(self, mgr, key: str, offset: int, length: int) -> int:
        got = 0
        agen = mgr.stream(key, offset, length, FILE, self._metered_fetch(),
                          job_key="acc", account_id="acc")
        try:
            async for chunk in agen:
                got += len(chunk)
        finally:
            await agen.aclose()
        return got

    async def test_new_field_is_exposed(self) -> None:
        totals = self._totals()
        self.assertIn("read_ahead_served_bytes", totals)
        self.assertIn("cache_hit_bytes", totals)

    async def test_cold_forward_only_pass_reports_no_reuse(self) -> None:
        """The regression: one sequential pass over a cold cache saves nothing.

        Every delivered byte is fetched from the provider, so no byte may be
        credited as reuse. Blocks the reader reached after its own prefetch had
        completed are latency-hiding, not cache hits.
        """
        mgr = _mgr()
        try:
            delivered = await self._read(mgr, "tg:ch:1:doc:1", 0, FILE)
        finally:
            await mgr.close()
        t = self._totals()
        self.assertEqual(delivered, FILE)
        self.assertEqual(t["provider_payload_bytes"], FILE)
        self.assertEqual(t["client_bytes"], FILE)
        self.assertEqual(
            t["cache_hit_bytes"], 0,
            f"a cold single-pass read credited {t['cache_hit_bytes']} bytes as cache "
            f"reuse although the provider delivered all {FILE} bytes",
        )
        self.assertLessEqual(t["cache_hit_bytes"] + t["read_ahead_served_bytes"],
                             t["client_bytes"])

    async def test_own_prefetch_arrivals_land_in_read_ahead_bucket(self) -> None:
        """Read-ahead that beats the reader is counted, but not as reuse."""
        # Block 0 is slow, so the workers finish blocks 1..N while the reader waits.
        async def slow_first(offset: int, length: int) -> bytes:
            self.metrics.add_provider_payload(length, "playback")
            if offset == 0:
                await asyncio.sleep(0.05)
            else:
                await asyncio.sleep(0)
            return b"p" * length

        mgr = _mgr()
        try:
            agen = mgr.stream("tg:ch:1:doc:2", 0, 4 * BLOCK, FILE, slow_first,
                              job_key="acc", account_id="acc")
            got = 0
            try:
                async for chunk in agen:
                    got += len(chunk)
            finally:
                await agen.aclose()
        finally:
            await mgr.close()
        t = self._totals()
        self.assertEqual(got, 4 * BLOCK)
        self.assertEqual(t["cache_hit_bytes"], 0)
        self.assertGreaterEqual(
            t["read_ahead_served_bytes"], BLOCK,
            "blocks fetched by this stream's own read-ahead and then served must be "
            "visible in read_ahead_served_bytes",
        )

    async def test_repeat_read_of_same_ranges_is_reuse(self) -> None:
        """The quantity the incident needed: a second read costs no provider bytes."""
        mgr = _mgr()
        key = "tg:ch:1:doc:3"
        try:
            first = await self._read(mgr, key, 0, 4 * BLOCK)
            after_first = self._totals()
            second = await self._read(mgr, key, 0, 4 * BLOCK)
        finally:
            await mgr.close()
        t = self._totals()
        self.assertEqual((first, second), (4 * BLOCK, 4 * BLOCK))
        self.assertEqual(after_first["cache_hit_bytes"], 0)
        self.assertEqual(
            t["cache_hit_bytes"], 4 * BLOCK,
            f"the repeated range should credit {4 * BLOCK} reuse bytes, got "
            f"{t['cache_hit_bytes']}",
        )
        # The provider was asked once for these ranges.
        self.assertEqual(t["provider_payload_bytes"], 4 * BLOCK)
        self.assertEqual(t["client_bytes"], 8 * BLOCK)

    async def test_partial_overlap_counts_only_the_overlap(self) -> None:
        """Resume at an already delivered position: reuse == overlap, not the pass."""
        mgr = _mgr()
        key = "tg:ch:1:doc:4"
        try:
            await self._read(mgr, key, 0, 8 * BLOCK)
            before = self._totals()["cache_hit_bytes"]
            rewound = 3 * BLOCK
            got = await self._read(mgr, key, rewound, 4 * BLOCK)
        finally:
            await mgr.close()
        t = self._totals()
        self.assertEqual(got, 4 * BLOCK)
        self.assertEqual(t["cache_hit_bytes"] - before, 4 * BLOCK)
        self.assertEqual(t["provider_payload_bytes"], 8 * BLOCK)

    async def test_expired_residency_is_not_reuse(self) -> None:
        """After the TTL a repeat read pays the provider again — no hit may be claimed."""
        mgr = _mgr(cache_ttl_seconds=0.2)
        key = "tg:ch:1:doc:5"
        try:
            await self._read(mgr, key, 0, 2 * BLOCK)
            first = self._totals()
            await asyncio.sleep(0.4)
            await self._read(mgr, key, 0, 2 * BLOCK)
        finally:
            await mgr.close()
        t = self._totals()
        self.assertEqual(t["cache_hit_bytes"], first["cache_hit_bytes"])
        self.assertEqual(t["provider_payload_bytes"], 4 * BLOCK)


if __name__ == "__main__":
    unittest.main()
