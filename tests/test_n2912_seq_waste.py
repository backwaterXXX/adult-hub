"""N2912 W1: sequential metering must book alignment-skip and tail-trim bytes.

The web player seeks with arbitrary byte offsets, so a <=128 KiB range goes
through ``_stream_sequential_metered``. ``_download_sequential`` aligns the
offset down and trims the tail: the skipped/trimmed bytes are counted as
provider payload but reach no reader. Before the fix the successful step
discarded the whole attempt as "payload not dropped", so the ledger could not
close: measured on an isolated backend against a byte-exact atrapa, an
unaligned 65536 B seek pulled 131072 B and reported provider_dropped=0.

Invariant restored: provider_payload == client_bytes + provider_dropped on
the sequential path (no cache, no blocks), for success and early close.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.transfer_metrics import get_transfer_metrics
from tests.test_transfer_metrics import _import_sequential_metered


class SeqWasteAccountingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self._stream = _import_sequential_metered()

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    def _totals(self) -> dict:
        return self.metrics.snapshot()["totals"]

    async def _drain(self, fake_download, length: int) -> int:
        with patch("resolver.providers.telegram._download_sequential", fake_download):
            gen = self._stream(MagicMock(), MagicMock(), offset=0, length=length)
            received = 0
            async for chunk in gen:
                received += len(chunk)
            return received

    async def test_tail_trim_is_booked_as_dropped(self) -> None:
        """8192 B pulled for a 5000 B range: the 3192 B trim is dropped."""

        async def fake(client, target, *, offset, length):
            self.metrics.add_provider_payload(8192, "playback")
            yield b"x" * 5000

        received = await self._drain(fake, 5000)
        snap = self._totals()
        self.assertEqual(received, 5000)
        self.assertEqual(snap["provider_payload_bytes"], 8192)
        self.assertEqual(snap["client_bytes"], 5000)
        self.assertEqual(snap["provider_dropped_bytes"], 3192)

    async def test_alignment_skip_is_booked_as_dropped(self) -> None:
        """Unaligned seek: whole leading slice + tail trim close the ledger."""

        async def fake(client, target, *, offset, length):
            self.metrics.add_provider_payload(65536, "playback")
            yield b"x" * 64536  # offset 1000: first 1000 B skipped
            self.metrics.add_provider_payload(65536, "playback")
            yield b"y" * 1000   # tail trim: 64536 B never delivered

        received = await self._drain(fake, 65536)
        snap = self._totals()
        self.assertEqual(received, 65536)
        self.assertEqual(snap["provider_payload_bytes"], 131072)
        self.assertEqual(snap["client_bytes"], 65536)
        self.assertEqual(snap["provider_dropped_bytes"], 65536)
        self.assertEqual(snap["provider_payload_bytes"],
                         snap["client_bytes"] + snap["provider_dropped_bytes"])

    async def test_fully_skipped_step_before_eof_is_booked(self) -> None:
        """A step that only consumes skip and then hits EOF loses no bytes."""

        async def fake(client, target, *, offset, length):
            self.metrics.add_provider_payload(100, "playback")
            # skip swallowed the whole chunk; the iterator then runs dry
            return
            yield b""  # pragma: no cover - makes this an async generator

        received = await self._drain(fake, 50)
        snap = self._totals()
        self.assertEqual(received, 0)
        self.assertEqual(snap["provider_dropped_bytes"], 100)

    async def test_exact_steps_stay_undropped(self) -> None:
        """Control: aligned exact delivery books nothing as dropped."""

        async def fake(client, target, *, offset, length):
            self.metrics.add_provider_payload(4096, "playback")
            yield b"a" * 4096
            self.metrics.add_provider_payload(4096, "playback")
            yield b"b" * 4096

        received = await self._drain(fake, 8192)
        snap = self._totals()
        self.assertEqual(received, 8192)
        self.assertEqual(snap["provider_payload_bytes"], 8192)
        self.assertEqual(snap["provider_dropped_bytes"], 0)

    async def test_close_after_first_byte_keeps_r1_and_closes_ledger(self) -> None:
        """Early aclose: delivered stays client, trim+undelivered stays dropped."""

        async def fake(client, target, *, offset, length):
            self.metrics.add_provider_payload(4096, "playback")
            yield b"a" * 3096  # 1000 B alignment skip in a delivered step
            self.metrics.add_provider_payload(4096, "playback")
            yield b"b" * 4096

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._stream(MagicMock(), MagicMock(), offset=0, length=7192)
            received = 0
            async for chunk in gen:
                received += len(chunk)
                break  # the viewer stops after the first byte
            await gen.aclose()
        snap = self._totals()
        self.assertEqual(received, 3096)
        self.assertEqual(snap["client_bytes"], 3096)
        self.assertEqual(snap["provider_dropped_bytes"], 1000)
        self.assertLessEqual(snap["provider_dropped_bytes"],
                             snap["provider_payload_bytes"])


if __name__ == "__main__":
    unittest.main()
