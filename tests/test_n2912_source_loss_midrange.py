"""Source loss in the middle of a requested range (MTProto-free fakes).

A Telegram download iterator can stop on its own — plain end of iteration, no
error — while the file metadata for the same document still claims more bytes
exist. Before the fix the stream simply ended: the caller saw a complete,
successful, short answer, so nothing was retried and nothing was logged.

The fault lives in the metered sequential wrapper, which is the layer that both
knows the declared size and sees the bytes that actually reached the client.
These tests pin both sides of the contract:
  * a stop *inside* the declared size is a fault and must raise,
  * a stop at the declared end (tail window, length=None) stays a clean answer,
and they bound the retry policy the new fault feeds into.
"""

import asyncio
import os
import unittest
from pathlib import Path

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)

from resolver.providers.telegram import _stream_sequential_metered
from resolver.providers.telegram_download import _truncation_fault
from resolver.providers.telegram_errors import TelegramSourceTruncated
from resolver.providers.telegram_retry import MAX_ATTEMPTS, retry_stream

CHUNK = 524288


def pattern_byte(offset: int) -> int:
    return ((offset * 37) + (offset >> 8) + 11) & 0xFF


def pattern_bytes(offset: int, length: int) -> bytes:
    return bytes(pattern_byte(offset + i) for i in range(length))


class StoppingIterator:
    """Yields whole request_size chunks, then ends the iteration silently."""

    def __init__(self, offset, request_size, stop_after):
        self.offset = offset
        self.request_size = request_size
        self.stop_after = stop_after
        self.i = 0
        self.closed = False
        self.yielded = bytearray()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed or self.i >= self.stop_after:
            raise StopAsyncIteration
        cur = self.offset + self.i * self.request_size
        self.i += 1
        data = pattern_bytes(cur, self.request_size)
        self.yielded.extend(data)
        return data

    async def close(self):
        self.closed = True

    async def aclose(self):
        self.closed = True


class StoppingClient:
    """Records every upstream call so retry counts are measurable."""

    def __init__(self, stop_after_chunks: int):
        self.stop_after_chunks = stop_after_chunks
        self.calls = []
        self.iterators = []

    def iter_download(self, media, offset=0, limit=None, request_size=524288):
        self.calls.append({"offset": offset, "limit": limit, "request_size": request_size})
        iterator = StoppingIterator(offset, request_size, self.stop_after_chunks)
        self.iterators.append(iterator)
        return iterator


async def collect(agen):
    out = bytearray()
    async for chunk in agen:
        out.extend(chunk)
    return bytes(out)


def stream(client, *, offset, length, declared_size):
    return _stream_sequential_metered(
        client, None, offset=offset, length=length, declared_size=declared_size
    )


class TestSourceLossMidRange(unittest.TestCase):

    def test_silent_stop_inside_declared_size_raises(self):
        """Two chunks arrive, the source vanishes, the metadata says 2 MiB: fault."""
        async def run():
            client = StoppingClient(stop_after_chunks=2)
            with self.assertRaises(TelegramSourceTruncated) as ctx:
                await collect(stream(client, offset=0, length=4 * CHUNK, declared_size=4 * CHUNK))
            self.assertIn("missing inside a declared size", str(ctx.exception))
            self.assertEqual(bytes(client.iterators[0].yielded), pattern_bytes(0, 2 * CHUNK))
            self.assertTrue(client.iterators[0].closed)

        asyncio.run(run())

    def test_stop_after_seek_inside_declared_size_raises(self):
        """Same fault after a seek, with the delivered prefix still the right bytes."""
        async def run():
            client = StoppingClient(stop_after_chunks=1)
            with self.assertRaises(TelegramSourceTruncated):
                await collect(stream(client, offset=CHUNK, length=2 * CHUNK, declared_size=4 * CHUNK))
            self.assertEqual(bytes(client.iterators[0].yielded), pattern_bytes(CHUNK, CHUNK))

        asyncio.run(run())

    def test_window_past_declared_end_stays_clean(self):
        """A window that reaches past the declared end is a legitimate short answer."""
        async def run():
            client = StoppingClient(stop_after_chunks=1)
            data = await collect(stream(client, offset=40000, length=20000, declared_size=50000))
            self.assertEqual(data, pattern_bytes(40000, 20000))

        asyncio.run(run())

    def test_window_beyond_declared_size_delivers_nothing(self):
        """Requesting where the file says nothing exists is an empty, clean answer."""
        async def run():
            client = StoppingClient(stop_after_chunks=0)
            data = await collect(stream(client, offset=60000, length=20000, declared_size=50000))
            self.assertEqual(data, b"")

        asyncio.run(run())

    def test_length_none_streams_to_eof_without_fault(self):
        async def run():
            client = StoppingClient(stop_after_chunks=3)
            data = await collect(stream(client, offset=0, length=None, declared_size=10 * CHUNK))
            self.assertEqual(data, pattern_bytes(0, 3 * CHUNK))

        asyncio.run(run())

    def test_unknown_declared_size_keeps_previous_behaviour(self):
        """Without a size the claim cannot be checked, so no fault is invented."""
        async def run():
            client = StoppingClient(stop_after_chunks=1)
            data = await collect(stream(client, offset=0, length=4 * CHUNK, declared_size=None))
            self.assertEqual(data, pattern_bytes(0, CHUNK))

        asyncio.run(run())

    def test_complete_window_never_faults(self):
        async def run():
            client = StoppingClient(stop_after_chunks=4)
            data = await collect(stream(client, offset=0, length=4 * CHUNK, declared_size=4 * CHUNK))
            self.assertEqual(data, pattern_bytes(0, 4 * CHUNK))

        asyncio.run(run())

    def test_truncation_fault_helper(self):
        self.assertIsNone(_truncation_fault(0, 100, 50, None))       # no declared size
        self.assertIsNone(_truncation_fault(0, None, 50, 1000))      # streaming to EOF
        self.assertIsNone(_truncation_fault(0, 100, 100, 1000))      # window complete
        self.assertIsNone(_truncation_fault(950, 100, 50, 1000))     # window past the end
        self.assertIsNotNone(_truncation_fault(900, 100, 50, 1000))
        self.assertIsNotNone(_truncation_fault(0, 100, 50, 1000))

    def test_fault_before_first_byte_is_retried_bounded(self):
        """Nothing delivered yet: the bounded retry loop gets MAX_ATTEMPTS, no more."""
        async def run():
            client = StoppingClient(stop_after_chunks=0)

            def factory():
                return stream(client, offset=0, length=2 * CHUNK, declared_size=4 * CHUNK)

            with self.assertRaises(TelegramSourceTruncated):
                await collect(retry_stream(factory, random_fn=lambda lo, hi: 0.0))
            self.assertEqual(len(client.calls), MAX_ATTEMPTS)

        asyncio.run(run())

    def test_fault_after_first_byte_is_not_restarted(self):
        """Bytes already handed to the client: no silent re-download from offset 0."""
        async def run():
            client = StoppingClient(stop_after_chunks=1)
            seen = bytearray()

            def factory():
                return stream(client, offset=0, length=4 * CHUNK, declared_size=8 * CHUNK)

            with self.assertRaises(TelegramSourceTruncated):
                async for chunk in retry_stream(factory, random_fn=lambda lo, hi: 0.0):
                    seen.extend(chunk)
            self.assertEqual(bytes(seen), pattern_bytes(0, CHUNK))
            self.assertEqual(len(client.calls), 1)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
