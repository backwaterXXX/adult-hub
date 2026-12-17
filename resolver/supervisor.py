"""Restart Uvicorn when the resolver stops answering its health endpoint.

Docker restart policies react to process exits, but not to an unhealthy
container. This small PID 1 supervisor closes that gap without adding another
container or mounting the Docker socket.
"""

import json
import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from urllib.error import URLError
from urllib.request import urlopen
from common.config import (
    DEFAULT_RESOLVER_WATCHDOG_FAILURES,
    DEFAULT_RESOLVER_WATCHDOG_INTERVAL_SECONDS,
    DEFAULT_RESOLVER_WATCHDOG_STARTUP_GRACE_SECONDS,
    DEFAULT_RESOLVER_WATCHDOG_TIMEOUT_SECONDS,
    parse_float,
    parse_int,
)
from common.logging_setup import configure_logging


UVICORN_COMMAND = [
    "uvicorn", "resolver.app:app", "--host", "0.0.0.0", "--port", "8090",
    # Be explicit about the proxy contract instead of relying on a pinned
    # Uvicorn default: only peers listed in FORWARDED_ALLOW_IPS may set
    # X-Forwarded-For/Proto/Host. Rate limits use request.client, so an
    # untrusted peer must never be able to choose its own address.
    "--proxy-headers",
    "--forwarded-allow-ips", os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1,::1"),
    "--timeout-graceful-shutdown", "5",
]
PHASH_WORKER_COMMAND = ["python3", "-m", "resolver.phash_worker"]
FACE_ANALYSIS_WORKER_COMMAND = ["python3", "-m", "resolver.face_analysis_worker"]
VISUAL_WORKER_COMMAND = ["python3", "-m", "resolver.video_visual_worker"]
HEALTH_URL = "http://127.0.0.1:8090/admin/health/live"
CHECK_INTERVAL = max(2.0, parse_float(os.getenv("RESOLVER_WATCHDOG_INTERVAL_SECONDS"), DEFAULT_RESOLVER_WATCHDOG_INTERVAL_SECONDS, name="RESOLVER_WATCHDOG_INTERVAL_SECONDS"))
CHECK_TIMEOUT = max(1.0, parse_float(os.getenv("RESOLVER_WATCHDOG_TIMEOUT_SECONDS"), DEFAULT_RESOLVER_WATCHDOG_TIMEOUT_SECONDS, name="RESOLVER_WATCHDOG_TIMEOUT_SECONDS"))
FAILURES_TO_RESTART = max(1, parse_int(os.getenv("RESOLVER_WATCHDOG_FAILURES"), DEFAULT_RESOLVER_WATCHDOG_FAILURES, name="RESOLVER_WATCHDOG_FAILURES"))
STARTUP_GRACE = max(0.0, parse_float(os.getenv("RESOLVER_WATCHDOG_STARTUP_GRACE_SECONDS"), DEFAULT_RESOLVER_WATCHDOG_STARTUP_GRACE_SECONDS, name="RESOLVER_WATCHDOG_STARTUP_GRACE_SECONDS"))
STOP_TIMEOUT = 8.0
MAX_RESTART_DELAY = 60.0

LOGGER = configure_logging("resolver.supervisor")

_stop_requested = False


def _log(message: str, level: int = logging.INFO) -> None:
    LOGGER.log(level, message)


def _request_stop(signum, _frame) -> None:
    global _stop_requested
    _stop_requested = True
    _log(f"received signal {signum}; stopping")


def _healthy() -> bool:
    try:
        with urlopen(HEALTH_URL, timeout=CHECK_TIMEOUT) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read(4096))
        return payload.get("status") == "ok"
    except (OSError, ValueError, URLError, TimeoutError):
        return False


def _dump_child_stacks(child: subprocess.Popen) -> None:
    """Ask Uvicorn for a thread dump before deciding to restart it.

    SIGUSR1 is handled by ``faulthandler`` in the app, which prints every
    thread's stack into the container log. A restart that follows this dump can
    then be traced back to the frame that blocked the event loop.
    """
    if child.poll() is not None:
        return
    try:
        child.send_signal(signal.SIGUSR1)
    except (OSError, ValueError):
        _log("could not request a stack dump from Uvicorn", logging.WARNING)


def _stop_child(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        _log("Uvicorn did not stop gracefully; sending SIGKILL", logging.WARNING)
        child.kill()
        child.wait()


def _sleep(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not _stop_requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.5))


@dataclass
class _Worker:
    """A helper process restarted with exponential backoff whenever it exits."""
    label: str
    command: list[str]
    process: subprocess.Popen | None = None
    restart_at: float = 0.0
    restart_delay: float = 2.0

    def start_if_due(self, now: float) -> None:
        if self.process is None and now >= self.restart_at:
            try:
                self.process = subprocess.Popen(self.command, start_new_session=True)
                _log(f"started {self.label} pid={self.process.pid}")
            except OSError as exc:
                _log(f"failed to start {self.label}: {exc}; retrying in {self.restart_delay:g}s", logging.ERROR)
                self.process = None
                self.restart_at = now + self.restart_delay
                self.restart_delay = min(self.restart_delay * 2.0, MAX_RESTART_DELAY)

    def reap_if_exited(self) -> None:
        if self.process is not None and self.process.poll() is not None:
            code = self.process.returncode
            _log(f"{self.label} exited with code {code}; restarting in {self.restart_delay:g}s",
                 logging.WARNING)
            self.process = None
            self.restart_at = time.monotonic() + self.restart_delay
            self.restart_delay = min(self.restart_delay * 2.0, MAX_RESTART_DELAY)

    def reset_backoff_if_running(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.restart_delay = 2.0

    def stop(self) -> None:
        if self.process is not None:
            _stop_child(self.process)


def _face_analysis_worker_wanted() -> bool:
    """Start the analysis worker when either the environment or the panel asks.

    The panel writes a database row, so an environment-only decision would leave
    the queued work with no consumer.
    """
    if os.getenv("PHASH_FACE_ANALYSIS_QUEUE", "false").strip().lower() == "true":
        return True
    try:
        from common import db
        from common.phash_schedule_face import schedule_face_analysis_enabled

        conn = db.connect((os.getenv("DATABASE_URL") or "").strip() or None)
        try:
            return bool(schedule_face_analysis_enabled(conn))
        finally:
            conn.close()
    except Exception:
        _log("face analysis worker stays off: the database schedule is unreadable", logging.WARNING)
        return False


def main() -> int:
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    restart_delay = 2.0
    workers = [
        _Worker("pHash worker", PHASH_WORKER_COMMAND),
        _Worker("visual duplicate worker", VISUAL_WORKER_COMMAND),
    ]
    if _face_analysis_worker_wanted():
        # The analysis worker is opt-in: without the flag the pHash worker scores
        # the frames itself and a second idle process would only take memory.
        workers.append(_Worker("face analysis worker", FACE_ANALYSIS_WORKER_COMMAND))

    while not _stop_requested:
        now = time.monotonic()
        for worker in workers:
            worker.start_if_due(now)
        try:
            child = subprocess.Popen(UVICORN_COMMAND)
        except OSError as exc:
            _log(f"failed to start Uvicorn: {exc}; retrying in {restart_delay:g}s", logging.ERROR)
            _sleep(restart_delay)
            restart_delay = min(restart_delay * 2.0, MAX_RESTART_DELAY)
            continue
        started_at = time.monotonic()
        _log(f"started Uvicorn pid={child.pid}")

        reason, healthy_seen = _watch_child(child, workers, started_at)
        if healthy_seen:
            restart_delay = 2.0

        if _stop_requested:
            _stop_child(child)
            for worker in workers:
                worker.stop()
            return 0

        _log(f"restarting Uvicorn: {reason}; next attempt in {restart_delay:g}s", logging.WARNING)
        _sleep(restart_delay)
        restart_delay = min(restart_delay * 2.0, MAX_RESTART_DELAY)

    return 0


def _watch_child(child: subprocess.Popen, workers, started_at: float) -> tuple[str, bool]:
    """Watch Uvicorn and its helpers until Uvicorn must restart or a stop is requested.

    Returns (restart reason, whether any health check passed).
    """
    failures = 0
    healthy_seen = False
    while not _stop_requested:
        now = time.monotonic()
        for worker in workers:
            worker.reap_if_exited()
            worker.start_if_due(now)
        return_code = child.poll()
        if return_code is not None:
            return f"Uvicorn exited with code {return_code}", healthy_seen

        if time.monotonic() - started_at >= STARTUP_GRACE:
            if _healthy():
                failures = 0
                healthy_seen = True
                for worker in workers:
                    worker.reset_backoff_if_running()
            else:
                failures += 1
                _log(f"healthcheck failed ({failures}/{FAILURES_TO_RESTART})", logging.WARNING)
                if failures == 2:
                    # One failure can be a hiccup; two means the loop is stuck.
                    _dump_child_stacks(child)
                if failures >= FAILURES_TO_RESTART:
                    _stop_child(child)
                    return ("process is alive but health endpoint stayed unresponsive "
                            "(event loop may be busy)"), healthy_seen

        _sleep(CHECK_INTERVAL)
    return "process exited", healthy_seen


if __name__ == "__main__":
    raise SystemExit(main())
