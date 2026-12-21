"""Cooperative shutdown state for the sync child process.

A deploy stops the container, and Docker answers SIGTERM with SIGKILL ten
seconds later. The sync child had no handler, so it died in the middle of a
channel: the durable job stayed in `processing`, the pass wrote no history, and
the catalog kept whatever the last committed batch left behind.

The handler here only records the request. Orchestration checks it between
channels and stages. HTTP retry waits are stop-aware and end at a fetch/batch
boundary: confirmed batches stay durable, an unconfirmed batch keeps its cursor
for the next pass, and the pass writes a history entry that says it was
interrupted. No new resolver probe is started after the stop request.
"""
from __future__ import annotations

import signal
import threading

_STOP_REQUESTED = threading.Event()


def stop_event() -> threading.Event:
    return _STOP_REQUESTED


def stop_requested() -> bool:
    return _STOP_REQUESTED.is_set()


def install_signal_handlers(signum: int = signal.SIGTERM) -> None:
    """Turn a termination signal into a request the next checkpoint honours."""
    signal.signal(signum, lambda *_args: _STOP_REQUESTED.set())
