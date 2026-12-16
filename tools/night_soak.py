"""A bounded soak test: does the automation stay honest when the library is busy?

The night's question for this tool is not "is it fast" but "does anything drift":
a queue that quietly stops moving, a table that grows faster than the claims that
caused it, a connection count that climbs, memory that only goes up, or a round
that gets slower the longer it runs.

It drives the real pass (``common.automation.run``) from one or two worker threads
for a fixed number of minutes, while a producer thread keeps filing claims, taking
the source away and giving it back, teaching the catalog new names, and switching a
rule off and on. A worker is also forced to die and come back, because a restarted
container is the failure that actually happens.

Everything is local: the database must be named ``ah_night_a...`` and nothing here
talks to a provider. It stops itself when the time budget runs out and prints one
line per round plus a summary, so nothing is left running.
"""

from __future__ import annotations

import argparse
import os
import random
import resource
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

SAFE_PREFIX = "ah_night_a"
DEFAULT_DB_URL = "postgresql://test:test@127.0.0.1:55441/ah_night_a_soak"

if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

from common import automation, db  # noqa: E402
from common.proposals import upsert_proposal  # noqa: E402

FILM_SQL = """
INSERT INTO videos (id, provider, title, duration, performers, channel_name, source_text,
                    source_filename, first_seen, playable)
SELECT 'soak:' || g, 'telegram', CASE WHEN g %% 100 < 42 THEN '' ELSE 'Film ' || g END,
       420 + (g %% 5) * 300,
       CASE WHEN g %% 100 < 51 THEN '[]'::jsonb
            ELSE jsonb_build_array('Performer ' || (g %% 900)) END,
       CASE WHEN g %% 100 < 47 THEN 'Big Channel' ELSE 'Channel ' || (g %% 30) END,
       'caption ' || g, 'clip_' || g || '.mp4', to_timestamp(%s) + (g %% 300) * INTERVAL '1 day', 1
FROM generate_series(%s::int, %s::int) AS g
"""


@dataclass
class Sample:
    """One reading of the running system."""

    at: float
    round_ms: float
    considered: int
    pending: int
    review_open: int
    decisions: int
    states: int
    videos: int
    connections: int
    rss_mb: float
    failure: str = ""


@dataclass
class Soak:
    """The load, the workers and the readings they produce."""

    db_url: str
    minutes: float = 45.0
    workers: int = 1
    round_limit: int = 200
    claims_per_round: int = 60
    producer_seconds: float = 10.0
    stop: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    samples: list[Sample] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    restart_worker: bool = False
    next_film: int = 1

    # -- writers ---------------------------------------------------------- #

    def grow_catalog(self, conn, films: int) -> None:
        first, last = self.next_film, self.next_film + films - 1
        conn.execute(FILM_SQL, (time.time() - 300 * 86400, first, last))
        self.next_film = last + 1

    def file_work(self, conn, rng: random.Random, claims: int) -> None:
        """File claims the way a source does, including the ones nobody can answer."""
        for index in range(claims):
            video = f"soak:{rng.randint(1, max(1, self.next_film - 1))}"
            roll = index % 10
            evidence: dict[str, Any] = {"provider": "phash"}
            if rng.random() < 0.1:
                evidence["provider_unavailable"] = True
            if roll < 4:
                upsert_proposal(conn, kind="cast", source="phash", video_id=video,
                                performer_id=f"perf:{rng.randint(1, 900)}",
                                payload={"performer_name": f"Performer {rng.randint(1, 900)}"},
                                evidence=evidence,
                                claim={"performer": f"Performer {rng.randint(1, 900)}"})
            elif roll < 6:
                upsert_proposal(conn, kind="cast", source="phash", video_id=video,
                                payload={"performer_name": f"Stranger {rng.randint(1, 9000)}"},
                                evidence=evidence, claim={"performer": "stranger"})
            elif roll < 8:
                upsert_proposal(conn, kind="metadata", source="stashdb", video_id=video,
                                payload={"changes": {"plot": f"Soak {index}."},
                                         "expected_revision": 0},
                                evidence={"provider": "stashdb", "relation": "identical"},
                                claim={"changes": {"plot": f"Soak {index}."}})
            else:
                upsert_proposal(conn, kind="metadata", source="stashdb", video_id=video,
                                payload={"changes": {"title": f"Untrusted {index}."},
                                         "expected_revision": 0},
                                evidence={"provider": "stashdb"},
                                claim={"changes": {"title": f"Untrusted {index}."}})

    # -- threads ---------------------------------------------------------- #

    def worker(self, name: str) -> None:
        """One pass after another, on its own connection, until the budget ends."""
        conn = db.connect(self.db_url)
        conn.autocommit = False
        rounds = 0
        try:
            while not self.stop.is_set():
                if name == "worker-1" and self.restart_worker:
                    # A container restart looks like this: the session disappears
                    # mid-life, and the loop has to pick up without losing a claim.
                    self.restart_worker = False
                    conn.close()
                    time.sleep(0.5)
                    conn = db.connect(self.db_url)
                    conn.autocommit = False
                started = time.monotonic()
                report: dict[str, Any] = {}
                failure = ""
                try:
                    with conn:
                        report = automation.run(conn, limit=self.round_limit)
                except Exception as exc:  # a worker must not take the test down
                    failure = f"{type(exc).__name__}: {exc}"[:200]
                    with self.lock:
                        self.errors.append(failure)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = db.connect(self.db_url)
                    conn.autocommit = False
                elapsed = (time.monotonic() - started) * 1000
                rounds += 1
                if report:
                    with self.lock:
                        self.record(conn, elapsed, report, failure)
                time.sleep(0.3)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def producer(self, rng: random.Random) -> None:
        """Keep the library busy: new films, claims, names, switches, outages."""
        conn = db.connect(self.db_url)
        conn.autocommit = False
        step = 0
        try:
            while not self.stop.is_set():
                self.stop.wait(self.producer_seconds)
                if self.stop.is_set():
                    break
                step += 1
                try:
                    with conn:
                        if self.next_film < 2000:
                            self.grow_catalog(conn, 40)
                        self.file_work(conn, rng, self.claims_per_round)
                        if step % 5 == 0:
                            conn.execute(
                                "INSERT INTO performer_catalog (id, source, source_id, name)"
                                " VALUES (%s, 'stashdb', %s, %s) ON CONFLICT DO NOTHING",
                                (f"perf:late-{step}", f"late-{step}", f"Latecomer {step}"))
                        if step % 7 == 0:
                            active = conn.execute(
                                "SELECT bool_and(enabled) FROM automation_rules"
                                " WHERE rule_id LIKE 'review.%'").fetchone()
                            target = not bool(active[0]) if active else True
                            automation.set_rule_enabled(
                                conn, "review.identity_assignment", target)
                        if step % 11 == 0:
                            # The source goes away and comes back.
                            conn.execute(
                                "UPDATE video_proposals SET evidence ="
                                " jsonb_set(evidence, '{provider_unavailable}', 'true')"
                                " WHERE proposal_id IN (SELECT proposal_id FROM video_proposals"
                                " WHERE status = 'pending' ORDER BY random() LIMIT 100)")
                        if step % 13 == 0:
                            conn.execute(
                                "UPDATE video_proposals SET evidence ="
                                " evidence - 'provider_unavailable'"
                                " WHERE evidence ? 'provider_unavailable'")
                        if step % 17 == 0:
                            self.restart_worker = True
                except Exception as exc:
                    with self.lock:
                        self.errors.append(f"producer: {type(exc).__name__}: {exc}"[:200])
        finally:
            conn.close()

    # -- readings --------------------------------------------------------- #

    def record(self, conn, round_ms: float, report: dict[str, Any], failure: str) -> None:
        def one(sql: str, params: tuple = ()) -> int:
            row = conn.execute(sql, params).fetchone()
            return int(row[0] or 0) if row else 0

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        sample = Sample(
            at=time.time(), round_ms=round_ms, considered=int(report.get("considered") or 0),
            pending=one("SELECT count(*) FROM video_proposals WHERE status = 'pending'"),
            review_open=one("SELECT count(*) FROM video_proposals p"
                            " JOIN automation_proposal_state s ON s.proposal_id = p.proposal_id"
                            " WHERE p.status = 'pending' AND s.decision = 'review'"),
            decisions=one("SELECT count(*) FROM automation_decisions"),
            states=one("SELECT count(*) FROM automation_proposal_state"),
            videos=one("SELECT count(*) FROM videos"),
            connections=one("SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database()"),
            rss_mb=round(rss, 1), failure=failure)
        self.samples.append(sample)

    def summary(self) -> dict[str, Any]:
        if not self.samples:
            return {"samples": 0, "errors": self.errors[:5]}
        rounds = [sample.round_ms for sample in self.samples]
        busy = [sample.round_ms for sample in self.samples if sample.considered]
        first, last = self.samples[0], self.samples[-1]
        return {
            "rounds": len(self.samples),
            "round_ms_median": round(sorted(rounds)[len(rounds) // 2], 1),
            "round_ms_p95": round(sorted(rounds)[int(0.95 * (len(rounds) - 1))], 1),
            "busy_round_ms_median": round(sorted(busy)[len(busy) // 2], 1) if busy else None,
            "round_ms_last_five_median": round(sorted(rounds[-5:])[len(rounds[-5:]) // 2], 1),
            "considered": sum(sample.considered for sample in self.samples),
            "pending_first": first.pending, "pending_last": last.pending,
            "review_open_first": first.review_open, "review_open_last": last.review_open,
            "decisions_first": first.decisions, "decisions_last": last.decisions,
            "states_first": first.states, "states_last": last.states,
            "videos_first": first.videos, "videos_last": last.videos,
            "connections_max": max(sample.connections for sample in self.samples),
            "connections_last": last.connections,
            "rss_mb_first": first.rss_mb, "rss_mb_last": last.rss_mb,
            "errors": self.errors[:10],
            "error_count": len(self.errors),
            "minutes": round((last.at - first.at) / 60.0, 1),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-url", default=DEFAULT_DB_URL)
    parser.add_argument("--minutes", type=float, default=45.0)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--claims-per-round", type=int, default=60)
    parser.add_argument("--producer-seconds", type=float, default=10.0)
    parser.add_argument("--report-every", type=float, default=30.0)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    name = args.db_url.rsplit("/", 1)[-1]
    if not name.startswith(SAFE_PREFIX):
        raise SystemExit(f"refusing to write to {name!r}: the name must start with {SAFE_PREFIX}")

    soak = Soak(db_url=args.db_url, minutes=args.minutes, workers=args.workers,
                claims_per_round=args.claims_per_round,
                producer_seconds=args.producer_seconds)
    setup = db.connect(args.db_url)
    setup.autocommit = True
    try:
        soak.grow_catalog(setup, 400)
        soak.file_work(setup, random.Random(args.seed), 400)
    finally:
        setup.close()
    print(f"soak: {args.workers} worker(s), {args.minutes:.0f} min, "
          f"{args.claims_per_round} claims per producer round", flush=True)

    threads = [threading.Thread(target=soak.worker, args=(f"worker-{index + 1}",),
                                name=f"worker-{index + 1}", daemon=True)
               for index in range(args.workers)]
    producer = threading.Thread(target=soak.producer, args=(random.Random(args.seed + 1),),
                                name="producer", daemon=True)
    for thread in threads:
        thread.start()
    producer.start()
    deadline = time.time() + args.minutes * 60
    last_report = 0.0
    try:
        while time.time() < deadline:
            time.sleep(5)
            if not soak.samples:
                continue
            if time.time() - last_report < args.report_every:
                continue
            last_report = time.time()
            sample = soak.samples[-1]
            print(f"  t+{(time.time() - (deadline - args.minutes * 60)) / 60:5.1f}m "
                  f"round {sample.round_ms:7.1f} ms  considered {sample.considered:4d}  "
                  f"pending {sample.pending:6d}  review {sample.review_open:6d}  "
                  f"decisions {sample.decisions:7d}  conns {sample.connections:3d}  "
                  f"rss {sample.rss_mb:6.1f} MB", flush=True)
    except KeyboardInterrupt:
        print("interrupted by the operator")
    finally:
        soak.stop.set()
        for thread in threads + [producer]:
            thread.join(30)
    summary = soak.summary()
    print("summary: " + " ".join(f"{key}={value}" for key, value in summary.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
