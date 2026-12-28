"""An MP4 structure read that came back short is a transfer event, not a verdict on the film.

Regression for the 27/28.12 night batch (raport-nocny-skan-2812 §6, §8): 8 pHash failures
on 4 films, 79 parser tracebacks in one window. Every input here is a handful of synthetic
bytes; nothing is downloaded.
"""

import unittest

from resolver.phash_subprocess_entry import _failure_answer
from sync.fingerprint_mp4 import (
    IncompleteMediaRead,
    MediaAllowanceExhausted,
    _FaststartMP4,
    _top_level_layout,
)


def atom(kind: bytes, payload: bytes = b"", *, size: int = None) -> bytes:
    """One MP4 atom; ``size`` overrides the header so a truncated or lying box can be built."""
    return ((8 + len(payload)) if size is None else size).to_bytes(4, "big") + kind + payload

FTYP = atom(b"ftyp", b"isom\x00\x00\x02\x00isom")
MDAT = atom(b"mdat", b"\xa5" * 64)
MOOV = atom(b"moov", atom(b"mvhd", b"\x00" * 8))


class Source:
    """The one part of ``FingerprintBudget`` the structure reader touches: bounded range reads."""

    def __init__(self, data: bytes, *, budget: int = 1 << 30, spent: int = 0, cut: int = None):
        self.data = data
        self.budget = budget
        self.bytes_read = spent
        self.total_size = len(data)
        self.cut = cut

    def fetch(self, start, end):
        data = self.data[start:end + 1]
        if self.cut is not None:
            data = data[:self.cut]
        self.bytes_read += len(data)
        return start + len(data) - 1, bytes(data)


class TestIncompleteStructureRead(unittest.TestCase):
    def test_a_short_first_probe_is_an_incomplete_read(self):
        source = Source(FTYP + MDAT + MOOV, cut=4)

        with self.assertRaises(IncompleteMediaRead):
            _FaststartMP4(source)

    def test_a_short_probe_is_never_reported_as_a_broken_film(self):
        # ``invalid_video`` is the child's answer to a ValueError, so the parser must not
        # reach for that base class when the bytes simply did not arrive.
        source = Source(FTYP + MDAT + MOOV, cut=4)

        with self.assertRaises(Exception) as caught:
            _FaststartMP4(source)

        self.assertNotIsInstance(caught.exception, ValueError)
        self.assertIn("Could not read the complete MP4", str(caught.exception))

    def test_a_short_probe_over_a_spent_allowance_names_the_allowance(self):
        source = Source(FTYP + MDAT + MOOV, budget=64, spent=64, cut=4)

        with self.assertRaises(MediaAllowanceExhausted):
            _top_level_layout(source.data[:len(FTYP) + 4], source)

    def test_a_film_that_truly_has_no_media_data_header_still_fails_as_invalid(self):
        image = FTYP + atom(b"free", b"\x00" * 16) + atom(b"free", b"\x00" * 16)
        source = Source(image)

        with self.assertRaisesRegex(ValueError, "Could not find MP4 media data header"):
            _FaststartMP4(source)

    def test_a_film_whose_atoms_run_past_its_declared_size_still_fails_as_invalid(self):
        image = FTYP + atom(b"free", b"\x00" * 8, size=9_000)
        source = Source(image)

        with self.assertRaisesRegex(ValueError, "Could not find MP4 media data header"):
            _top_level_layout(image, source)


class TestChildFailureAnswer(unittest.TestCase):
    """The queue's answer for the three nightly signatures, from synthetic bytes above."""

    def test_missing_bytes_are_retried_and_do_not_convict_the_film(self):
        error = IncompleteMediaRead("Could not read the complete MP4 file header (4 of 32 bytes)")

        self.assertEqual(_failure_answer(error),
                         {"ok": False, "error_code": "incomplete_media_read", "retryable": True})

    def test_a_spent_allowance_stops_instead_of_rereading_the_same_window(self):
        error = MediaAllowanceExhausted("Could not read the complete MP4 moov atom at the allowance")

        self.assertEqual(_failure_answer(error),
                         {"ok": False, "error_code": "byte_budget_exhausted", "retryable": False})

    def test_a_broken_structure_is_still_terminal(self):
        error = ValueError("Could not find MP4 media data header")

        self.assertEqual(_failure_answer(error),
                         {"ok": False, "error_code": "invalid_video", "retryable": False})


if __name__ == "__main__":
    unittest.main()
