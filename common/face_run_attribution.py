"""A label that ties the rows one analysis attempt wrote to that attempt.

``video_face_decisions`` and ``video_face_evidence`` are keyed on the *task*, so a
task that is analysed twice leaves one row and one ledger behind however many runs
produced them. That is what the review of the night scan could not live with: after a
first run had filed its decision and its moments, a second run whose every write raised
still read its own ledger back as filled in, reported ``done``, deleted the frames and
put a proposal on the queue with the first run's images under the second run's claim.
Existence is not attribution.

So each run mints one token before it writes anything and stamps it on every row it
writes, and the read-back asks for that token rather than for the job. A row from an
older run is then readable as what it is - history - instead of as proof that this run
measured the film. ``resolver.face_shadow`` holds the token for the whole run, so the
proposal and the auto-cast gate are judged against the same attribution the worker is.

The token is a random label, not a secret and not a claim: it names nobody, holds no
biometric bytes, and means nothing on its own outside the job it was minted for.
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

#: Long enough to survive a ``varchar`` round trip, short enough to sit in a log line.
RUN_TOKEN_MAX_LENGTH = 64
#: Lowercase hex of a second's timestamp plus 64 random bits, nothing else. The schema
#: CHECK of migration 0060 keeps this same shape, so a row cannot claim an attribution
#: the writers could never have produced.
RUN_TOKEN_PATTERN = r"^[0-9a-f]{8}[0-9a-f]{8,32}$"
_TOKEN = re.compile(RUN_TOKEN_PATTERN)


def new_run_token(*, when: float | None = None) -> str:
    """Mint the attribution label for one run of one job."""
    stamp = int(time.time() if when is None else when)
    if stamp < 0:
        stamp = 0
    return f"{stamp:08x}{secrets.token_hex(8)}"


def normalize_run_token(value: Any) -> str | None:
    """The token as the ledger stores it, or ``None`` when it is not one.

    ``None`` means "no attribution given", which the readers treat as "say nothing
    about which run wrote this" - the pre-0060 behaviour, kept for history.
    """
    if value is None:
        return None
    token = str(value).strip()
    if not token:
        return None
    if len(token) > RUN_TOKEN_MAX_LENGTH or not _TOKEN.match(token):
        raise ValueError(f"Not a face run token: {token[:RUN_TOKEN_MAX_LENGTH + 8]!r}")
    return token
