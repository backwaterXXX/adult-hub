"""A month of library work, driven by a test clock.

The question this answers is the owner's own: how much work does the automation
leave for a person while the library grows, refuses to lose a hand-written value,
and never turns waiting into a queue? Waiting a real month is not an option, and
reading the code cannot answer "how many items a day", so this tool drives the
same code the schedule drives - ``common.automation.run`` - against a database of
synthetic films while a clock of our own moves forward.

Everything here is local and disposable:

* the target database must be named with the ``ah_night_a`` prefix; anything else
  is refused before a single statement runs;
* every timestamp the machinery writes with ``CURRENT_TIMESTAMP`` is moved into
  the simulated timeline right after the pass that wrote it, so a deferral's
  backoff really is measured against the simulated clock;
* nothing talks to Telegram, StashDB or any source: claims are filed through
  ``common.proposals.upsert_proposal``, exactly as a source would file them.

Run it against the release candidate and against a branch to compare the same
seed:

    cd /path/to/checkout && PYTHONPATH=. python /path/to/tools/night_simulation.py \
        --db-url postgresql://test:test@127.0.0.1:55441/ah_night_a_sim \
        --label rc --rows 30000 --days 30 --out /tmp/night-rc.json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

SAFE_PREFIX = "ah_night_a"
DEFAULT_DB_URL = "postgresql://test:test@127.0.0.1:55441/ah_night_a_sim"

if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

from common import automation, db  # noqa: E402
from common.migrations import apply_migrations, get_migration_status  # noqa: E402
from common.proposals import upsert_proposal  # noqa: E402

DAY = 86400.0
HOUR = 3600.0


# --------------------------------------------------------------------------- #
# Clock
# --------------------------------------------------------------------------- #


@dataclass
class Clock:
    """A simulated clock that also knows how far it is from the real one."""

    simulated: float
    real: float = field(default_factory=time.time)
    shifted_until: float = 0.0

    def __post_init__(self) -> None:
        if not self.shifted_until:
            self.shifted_until = self.real

    def advance(self, seconds: float) -> None:
        self.simulated += float(seconds)

    def offset(self) -> float:
        """Seconds to add to anything the database stamped with the real clock."""
        return self.simulated - time.time()

    def as_day(self) -> int:
        return int((self.simulated - self.real) // DAY)

    def iso(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(self.simulated))


SHIFT_STATEMENTS = (
    # A bare ``column >= %s`` would be rewritten by ``common.db`` into
    # ``to_timestamp(%s)``, because the catalog stores some times as epoch
    # seconds. The subselect keeps the comparison a real timestamptz one.
    "UPDATE automation_proposal_state SET evaluated_at = evaluated_at + %s::interval,"
    " next_attempt_at = next_attempt_at + %s::interval"
    " WHERE evaluated_at >= (SELECT %s::timestamptz)",
    "UPDATE automation_decisions SET reverted_at = reverted_at + %s::interval"
    " WHERE reverted_at >= (SELECT %s::timestamptz)",
    "UPDATE automation_decisions SET at = at + %s::interval"
    " WHERE at >= (SELECT %s::timestamptz)",
    "UPDATE video_proposals SET updated_at = updated_at + %s::interval"
    " WHERE updated_at >= (SELECT %s::timestamptz)",
    "UPDATE video_proposals SET created_at = created_at + %s::interval"
    " WHERE created_at >= (SELECT %s::timestamptz)",
    "UPDATE video_proposals SET decided_at = decided_at + %s::interval"
    " WHERE decided_at >= (SELECT %s::timestamptz)",
    "UPDATE video_proposal_events SET at = at + %s::interval"
    " WHERE at >= (SELECT %s::timestamptz)",
)


def move_writes_into_simulation(conn, clock: Clock) -> None:
    """Shift rows the pass just stamped with the real clock into the simulated one.

    ``CURRENT_TIMESTAMP`` is not fakeable per session, so the harness records when it
    last did this and moves everything written since then by the current offset. Each
    row is moved exactly once: shifting is not idempotent, and doing it twice turns a
    week-old proposal into one from next month. Relative distances - a deferral's
    backoff, the age of a proposal - stay exact.
    """
    import datetime as _dt

    offset = _dt.timedelta(seconds=clock.offset())
    # psycopg sends a datetime as timestamptz, so it is compared, not converted.
    since = _dt.datetime.fromtimestamp(clock.shifted_until, tz=_dt.timezone.utc)
    for statement in SHIFT_STATEMENTS:
        params = (offset, since)
        if statement.count("%s") == 3:  # two intervals and one timestamp
            params = (offset, offset, since)
        conn.execute(statement, params)
    # The admin trail is written by other parts of the app; it is shifted too so
    # a manual edit cannot look older than the claim that tried to overwrite it.
    conn.execute("UPDATE admin_audit_events SET created_at = created_at + %s::interval"
                 " WHERE created_at >= (SELECT %s::timestamptz)", (offset, since))
    clock.shifted_until = time.time()


# --------------------------------------------------------------------------- #
# Synthetic catalog
# --------------------------------------------------------------------------- #

FILM_SQL = """
INSERT INTO videos (id, provider, title, duration, performers, studio, channel_name,
                    source_text, source_filename, first_seen, playable, height,
                    scene_match_source, scene_match_external_id)
SELECT 'sim:' || g,
       'telegram',
       CASE WHEN g %% 100 < 42 THEN '' ELSE 'Film ' || g || ' Scene ' || (g %% 500) END,
       420 + (g %% 5) * 300,
       CASE WHEN g %% 100 < 51 THEN '[]'::jsonb
            ELSE jsonb_build_array('Performer ' || (g %% 1200)) END,
       CASE WHEN g %% 4 = 0 THEN 'Studio ' || (g %% 70) ELSE NULL END,
       CASE WHEN g %% 100 < 47 THEN 'Big Channel' ELSE 'Channel ' || (g %% 40) END,
       CASE WHEN g %% 10 < 7 THEN 'Beach Walk Clip ' || g || ' full scene caption' ELSE '' END,
       CASE WHEN g %% 100 < 88 THEN 'clip_' || g || '_1080p.mp4' ELSE '' END,
       to_timestamp(%s) + (g %% 730) * INTERVAL '1 day',
       1,
       CASE WHEN g %% 4 = 0 THEN 1080 ELSE 720 END,
       CASE WHEN g %% 20 = 0 THEN 'stashdb' ELSE NULL END,
       CASE WHEN g %% 20 = 0 THEN 'scene-' || (g %% 4000) ELSE NULL END
FROM generate_series(%s::int, %s::int) AS g
"""

PERFORMERS_SQL = """
INSERT INTO performer_catalog (id, source, source_id, name)
SELECT 'perf:' || g, 'stashdb', 'perf-' || g, 'Performer ' || g
FROM generate_series(1, 1200) AS g
ON CONFLICT (id) DO NOTHING
"""

ALIASES_SQL = """
INSERT INTO performer_aliases (alias, canonical)
SELECT 'Perf Alias ' || g, 'Performer ' || g
FROM generate_series(1, 400) AS g
ON CONFLICT DO NOTHING
"""


def seed_catalog(conn, rows: int, clock: Clock) -> None:
    """Create the films, the cast names and the manual edits the month starts with."""
    start = clock.simulated - 730 * DAY
    conn.execute(PERFORMERS_SQL)
    conn.execute(ALIASES_SQL)
    conn.execute(FILM_SQL, (start, 1, rows))
    # Two percent of the library carries a title a person wrote by hand. Claims
    # that would replace it must stop at review, never overwrite it.
    conn.execute(
        "INSERT INTO video_metadata_overrides (video_id, fields, revision, updated_at)"
        " SELECT 'sim:' || g, '{\"title\": \"Hand written title \"}'::jsonb, 1,"
        "        to_timestamp(%s)"
        " FROM generate_series(1, %s::int, 50) AS g",
        (start + 30 * DAY, rows))
    conn.execute("ANALYZE videos")


# --------------------------------------------------------------------------- #
# The work the month contains
# --------------------------------------------------------------------------- #


@dataclass
class Scenario:
    """Tunable pressure on the automation, so a heavy month can be described."""

    rows: int = 30_000
    days: int = 30
    new_films_per_day: int = 120
    claims_per_day: int = 260
    owner_capacity: int = 6
    outage_every_days: int = 7
    alias_every_days: int = 3
    manual_edit_every_days: int = 4
    seed_claims: int = 1461
    seed_exceptions: int = 240
    rejected_seed: int = 60


def file_cast_claim(conn, video_id: str, performer: int, *, name: str,
                    unknown: bool = False, evidence: dict | None = None,
                    claim_text: str | None = None,
                    reworded: bool = False) -> dict[str, Any]:
    """File one cast claim the way a source would."""
    performer_id = f"perf:{performer}"
    claim = {"performer": claim_text or f"Performer {performer}"}
    if reworded:
        # The same person, spelled differently by the next run of the same source.
        claim = {"performer": claim.get("performer", "").replace("Performer", "performer") + " "}
    return upsert_proposal(
        conn, kind="cast", source="phash",
        video_id=video_id,
        performer_id=None if unknown else performer_id,
        payload={"performer_name": name},
        evidence=dict(evidence or {}),
        claim=claim,
    )


def film_id(index: int, rows: int) -> str:
    """A film that exists, whatever the queue size relative to the catalog."""
    return f"sim:{(index % max(1, rows)) + 1}"


def seed_queue(conn, scenario: Scenario, rng: random.Random, clock: Clock) -> dict[str, int]:
    """Start the month with a queue that is already behind the owner's capacity.

    The order matters as much as the size: the durable exceptions come first, so
    the run has to get past them to reach the easy work behind them.
    """
    easy: list[str] = []
    rows = scenario.rows
    for offset in range(scenario.seed_exceptions):
        video = film_id(offset, rows)
        if offset % 4 == 0:
            file_cast_claim(conn, video, 0, name=f"Stranger {offset}", unknown=True)
        elif offset % 4 == 1:
            upsert_proposal(conn, kind="metadata", source="stashdb", video_id=video,
                            payload={"changes": {"plot": f"A scene {offset}."}},
                            evidence={"provider": "stashdb"},
                            claim={"changes": {"plot": f"A scene {offset}."}})
        elif offset % 4 == 2:
            upsert_proposal(
                conn, kind="duplicate_cast", source="duplicate-merge", video_id=video,
                payload={"reason": "cast_mismatch", "reasons": ["different_names"],
                         "withheld": ["Performer 5"], "candidate_cast": ["Performer 5"],
                         "keeper_cast": ["Performer 6"]},
                evidence={"losers": [film_id(offset + 7, rows)], "relations": ["identical"]},
                claim={"losers": [film_id(offset + 7, rows)]})
        else:
            file_cast_claim(conn, video, 1 + (offset % 400), name="Performer 1")
    remaining = max(0, scenario.seed_claims - scenario.seed_exceptions)
    for offset in range(remaining):
        video = film_id(scenario.seed_exceptions + offset, rows)
        if offset % 3 == 0:
            # A claim the film already satisfies: closing it writes nothing.
            performer = int(video.split(":")[1]) % 1200
            conn.execute("UPDATE videos SET performers = jsonb_build_array(%s::text)"
                         " WHERE id = %s", (f"Performer {performer}", video))
            file_cast_claim(conn, video, performer, name=f"Performer {performer}")
            easy.append(video)
        elif offset % 3 == 1:
            file_cast_claim(conn, video, 700 + (offset % 400), name=f"Performer {700 + (offset % 400)}")
        else:
            upsert_proposal(conn, kind="metadata", source="stashdb", video_id=video,
                            payload={"changes": {"plot": "Already stored."},
                                     "expected_revision": 0},
                            evidence={"provider": "stashdb"},
                            claim={"changes": {"plot": "Already stored."}})
    # A month of rejections to respect: each of these must not come back.
    rejected = 0
    for offset in range(scenario.rejected_seed):
        video = film_id(scenario.seed_exceptions + offset + 3, rows)
        result = upsert_proposal(
            conn, kind="cast", source="stashdb", video_id=video,
            performer_id=f"perf:{1 + (offset % 400)}",
            payload={"performer_name": f"Performer {1 + (offset % 400)}"},
            evidence={"provider": "stashdb"},
            claim={"performer": f"Performer {1 + (offset % 400)}"})
        conn.execute("UPDATE video_proposals SET status = 'rejected', decided_at ="
                     " CURRENT_TIMESTAMP, decided_by = 'owner', updated_at = CURRENT_TIMESTAMP"
                     " WHERE proposal_id = %s", (result["proposal_id"],))
        rejected += 1
    return {"easy": len(easy), "rejected": rejected}


def day_events(  # noqa: C901 - one day of a library is one story, not ten helpers
        conn, scenario: Scenario, rng: random.Random, clock: Clock,
        day: int, next_film: int) -> dict[str, int]:
    """One day of the library: new films, new claims, one person doing their bit."""
    counts = {"new_films": 0, "claims": 0, "owner_cleared": 0, "owner_rejected": 0,
              "aliases": 0, "manual_edits": 0, "outage": 0, "refiled": 0}
    first = next_film
    last = next_film + scenario.new_films_per_day - 1
    conn.execute(FILM_SQL, (clock.simulated - 30 * DAY, first, last))
    counts["new_films"] = last - first + 1

    outage = scenario.outage_every_days and day % scenario.outage_every_days == 0
    if outage:
        counts["outage"] = 1
    if scenario.alias_every_days and day % scenario.alias_every_days == 0:
        # The catalog learns a name today; claims that waited for it become decidable.
        conn.execute(
            "INSERT INTO performer_aliases (alias, canonical) VALUES (%s, %s)"
            " ON CONFLICT DO NOTHING",
            (f"Perf Alias {800 + day}", f"Performer {800 + day}"))
        counts["aliases"] = 1

    for index in range(scenario.claims_per_day):
        video = f"sim:{rng.randint(1, max(1, last))}"
        roll = index % 10
        evidence: dict[str, Any] = {"provider": "phash"}
        if outage and index % 3 == 0:
            evidence = {"provider": "phash", "provider_unavailable": True}
        if roll < 3:
            # A name the catalog knows, on a film that does not carry it: a person.
            performer = rng.randint(1, 1200)
            file_cast_claim(conn, video, performer, name=f"Performer {performer}",
                            evidence=evidence)
        elif roll < 4:
            # A name nobody knows yet: waiting, never a queue entry.
            stranger = rng.randint(1, 5000)
            file_cast_claim(conn, video, 0, name=f"Stranger {stranger}", unknown=True,
                            evidence=evidence)
        elif roll < 7:
            # The published metadata of a material the catalog already holds: the
            # only kind of change automation may write on its own.
            upsert_proposal(
                conn, kind="metadata", source="stashdb", video_id=video,
                payload={"changes": {"plot": f"Published description {index}/{day}."},
                         "expected_revision": 0},
                evidence={"provider": "stashdb", "relation": "identical",
                          "relation_reason": "same_scene_id"},
                claim={"changes": {"plot": f"Published description {index}/{day}."}})
        elif roll < 8:
            # A metadata claim against a field somebody edited by hand.
            upsert_proposal(
                conn, kind="metadata", source="stashdb", video_id=video,
                payload={"changes": {"title": f"Source title {index}/{day}."},
                         "expected_revision": 1},
                evidence={"provider": "stashdb", "relation": "identical"},
                claim={"changes": {"title": f"Source title {index}/{day}."}})
        elif roll < 9:
            # The same claim somebody rejected, filed again: verbatim and reworded.
            offset = (day * 7 + index) % max(1, scenario.rejected_seed)
            target = film_id(scenario.seed_exceptions + offset + 3, scenario.rows)
            performer = 1 + (offset % 400)
            file_cast_claim(conn, target, performer, name=f"Performer {performer}")
            file_cast_claim(conn, target, performer, name=f"Performer {performer}",
                            reworded=True)
            counts["refiled"] += 2
        else:
            # A claim the film already satisfies.
            file_cast_claim(conn, video, 5, name="Performer 5", evidence=evidence)
        counts["claims"] += 1

    if scenario.manual_edit_every_days and day % scenario.manual_edit_every_days == 0:
        for _ in range(3):
            video = f"sim:{rng.randint(1, max(1, last))}"
            conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision, updated_at)"
                " VALUES (%s, '{\"title\": \"Owner edit\"}'::jsonb, 1, CURRENT_TIMESTAMP)"
                " ON CONFLICT (video_id) DO UPDATE SET fields = EXCLUDED.fields,"
                " revision = video_metadata_overrides.revision + 1,"
                " updated_at = CURRENT_TIMESTAMP", (video,))
            counts["manual_edits"] += 1

    cleared, rejected = owner_clears_backlog(conn, scenario.owner_capacity, rng)
    counts["owner_cleared"] = cleared
    counts["owner_rejected"] = rejected
    return counts


def owner_clears_backlog(conn, capacity: int, rng: random.Random) -> tuple[int, int]:
    """A person works through the oldest waiting items, up to their capacity."""
    if capacity <= 0:
        return 0, 0
    rows = conn.execute(
        "SELECT p.proposal_id, p.kind, p.video_id, p.payload FROM video_proposals p"
        " JOIN automation_proposal_state s ON s.proposal_id = p.proposal_id"
        " WHERE p.status = 'pending' AND s.decision = 'review'"
        " ORDER BY p.created_at LIMIT %s", (capacity,)).fetchall()
    cleared = rejected = 0
    for proposal_id, kind, video_id, payload in rows:
        if rng.random() < 0.3:
            conn.execute(
                "UPDATE video_proposals SET status = 'rejected', decided_at = CURRENT_TIMESTAMP,"
                " decided_by = 'owner', updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
                (str(proposal_id),))
            rejected += 1
            continue
        conn.execute(
            "UPDATE video_proposals SET status = 'approved', decided_at = CURRENT_TIMESTAMP,"
            " decided_by = 'owner', updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
            (str(proposal_id),))
        if str(kind) == "cast" and video_id:
            body = payload if isinstance(payload, dict) else json.loads(payload or "{}")
            name = str(body.get("performer_name") or "").strip()
            if name:
                conn.execute(
                    "UPDATE videos SET performers = CASE WHEN performers IS NULL"
                    " OR performers = '[]'::jsonb THEN jsonb_build_array(%s::text)"
                    " ELSE performers || to_jsonb(%s::text) END"
                    " WHERE id = %s AND NOT performers @> to_jsonb(%s::text)",
                    (name, name, str(video_id), name))
        cleared += 1
    return cleared, rejected


# --------------------------------------------------------------------------- #
# The month
# --------------------------------------------------------------------------- #


def _epoch_seconds(value: Any) -> float | None:
    """Timestamps come back as datetimes or as epoch numbers, depending on the column."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value.timestamp())
    except AttributeError:
        return None


def _age_days(value: Any, now: float) -> float:
    moment = _epoch_seconds(value)
    return 0.0 if moment is None else max(0.0, (now - moment) / DAY)


def daily_snapshot(conn, clock: Clock) -> dict[str, Any]:
    row = conn.execute(
        "SELECT count(*) FROM video_proposals WHERE status = 'pending'").fetchone()
    review_rows = conn.execute(
        "SELECT count(*), min(p.created_at), count(DISTINCT s.rule_id)"
        " FROM video_proposals p JOIN automation_proposal_state s"
        " ON s.proposal_id = p.proposal_id"
        " WHERE p.status = 'pending' AND s.decision = 'review'").fetchone()
    age_days = _age_days(review_rows[1], clock.simulated)
    return {"pending": int(row[0]), "review_open": int(review_rows[0]),
            "review_groups": int(review_rows[2] or 0), "oldest_open_days": round(age_days, 2)}


DAY_METRICS_SQL = """
WITH bounds AS (SELECT to_timestamp(%s) - interval '5 seconds' AS from_ts,
                       to_timestamp(%s) AS to_ts)
SELECT
  count(*) FILTER (WHERE d.decision = 'review'
                     AND p.created_at >= (SELECT from_ts FROM bounds)) AS new_reviews,
  count(*) FILTER (WHERE d.decision = 'review'
                     AND p.created_at < (SELECT from_ts FROM bounds)) AS backlog_reviews,
  count(*) FILTER (WHERE d.outcome = 'queued_for_review') AS review_outcomes,
  count(*) FILTER (WHERE d.decision = 'review') AS review_decisions,
  count(DISTINCT d.rule_id) FILTER (WHERE d.decision = 'review') AS review_groups,
  count(*) FILTER (WHERE d.changed) AS changes,
  count(*) FILTER (WHERE d.outcome = 'closed') AS closed,
  count(*) FILTER (WHERE d.outcome = 'applied') AS applied,
  count(*) FILTER (WHERE d.outcome = 'deferred') AS deferred,
  count(*) FILTER (WHERE d.outcome = 'rejected') AS rejected,
  count(*) FILTER (WHERE d.outcome = 'failed') AS failed,
  count(*) FILTER (WHERE d.cast_first) AS cast_first,
  count(*) FILTER (WHERE d.cast_widened) AS cast_widened
FROM automation_decisions d
JOIN video_proposals p ON p.proposal_id = d.proposal_id
WHERE d.at >= (SELECT from_ts FROM bounds) AND d.at < (SELECT to_ts FROM bounds)
"""


def day_metrics(conn, window_from: float, window_to: float) -> dict[str, int]:
    """What one simulated day actually wrote, read back from the history."""
    row = conn.execute(DAY_METRICS_SQL, (window_from, window_to)).fetchone()
    names = ("new_reviews", "backlog_reviews", "review_outcomes", "review_decisions",
             "review_groups", "changes", "closed", "applied", "deferred", "rejected",
             "failed", "cast_first", "cast_widened")
    return {name: int(value or 0) for name, value in zip(names, row, strict=True)}


def run_month(conn, scenario: Scenario, clock: Clock, *, pass_minutes: int,
              rng: random.Random, pass_limit: int = 200) -> dict[str, Any]:
    """Advance the clock through the month, running the schedule and the owner."""
    seed_catalog(conn, scenario.rows, clock)
    seed_stats = seed_queue(conn, scenario, rng, clock)
    move_writes_into_simulation(conn, clock)
    conn.commit()

    per_day: list[dict[str, Any]] = []
    empty_times: list[float] = []
    totals = {"passes": 0, "empty_passes": 0, "considered": 0, "decisions": 0,
              "changes": 0, "cast_first": 0, "cast_widened": 0, "closed": 0,
              "applied": 0, "deferred": 0, "review": 0, "rejected": 0, "failed": 0,
              "retry_deferrals": 0, "claims": 0, "new_films": 0, "owner_cleared": 0,
              "owner_rejected": 0, "manual_edits": 0, "outage": 0, "refiled": 0}
    next_film = scenario.rows + 1
    for day in range(scenario.days):
        day_start = clock.simulated
        events = day_events(conn, scenario, rng, clock, day, next_film)
        next_film += events["new_films"]
        for key in ("claims", "new_films", "owner_cleared", "owner_rejected",
                    "manual_edits", "outage", "refiled"):
            totals[key] += events[key]
        move_writes_into_simulation(conn, clock)
        conn.commit()
        for _tick in range(int(DAY // (pass_minutes * 60))):
            clock.advance(pass_minutes * 60)
            real_started = time.time()
            with conn:
                report = automation.run(conn, now=clock.simulated, limit=pass_limit)
            move_writes_into_simulation(conn, clock)
            conn.commit()
            totals["passes"] += 1
            totals["considered"] += report["considered"]
            totals["failed"] += report["failed"]
            if report["considered"] == 0:
                totals["empty_passes"] += 1
                empty_times.append((time.time() - real_started) * 1000)
        measured = day_metrics(conn, day_start, clock.simulated)
        for key in ("changes", "closed", "applied", "deferred", "rejected",
                    "cast_first", "cast_widened"):
            totals[key] += measured[key]
        totals["review"] += measured["review_decisions"]
        snapshot = daily_snapshot(conn, clock)
        per_day.append({"day": day + 1, **measured, **snapshot,
                        **{key: events[key] for key in events}})
        print(f"  day {day + 1:2d}: new reviews {measured['new_reviews']:4d} "
              f"(backlog {measured['backlog_reviews']:4d}), changes {measured['changes']:4d}, "
              f"closed {measured['closed']:4d}, deferred {measured['deferred']:4d}, "
              f"open {snapshot['review_open']:5d}, oldest "
              f"{snapshot['oldest_open_days']:5.1f}d", flush=True)

    retried = conn.execute(
        "SELECT count(*) FROM automation_proposal_state"
        " WHERE decision = 'defer' AND defer_count > 0").fetchone()
    totals["retry_deferrals"] = int(retried[0] or 0)
    decisions = conn.execute(
        "SELECT decision, outcome, count(*), count(*) FILTER (WHERE changed),"
        " count(*) FILTER (WHERE cast_first), count(*) FILTER (WHERE cast_widened)"
        " FROM automation_decisions GROUP BY decision, outcome ORDER BY 1, 2").fetchall()
    return {
        "label": os.environ.get("NIGHT_LABEL", ""),
        "scenario": scenario.__dict__,
        "seed": seed_stats,
        "totals": totals,
        "empty_pass_ms_median": round(statistics.median(empty_times), 2) if empty_times else None,
        "empty_pass_ms_p95": round(sorted(empty_times)[int(0.95 * (len(empty_times) - 1))], 2)
        if empty_times else None,
        "by_rule": [{"rule_id": row[0], "decisions": int(row[1]),
                 "queued_for_review": int(row[2]), "changed": int(row[3])}
                for row in conn.execute(
                    "SELECT rule_id, count(*),"
                    " count(*) FILTER (WHERE outcome = 'queued_for_review'),"
                    " count(*) FILTER (WHERE changed)"
                    " FROM automation_decisions GROUP BY rule_id ORDER BY 2 DESC")],
    "decisions": [{"decision": row[0], "outcome": row[1], "count": int(row[2]),
                       "changed": int(row[3]), "cast_first": int(row[4]),
                       "cast_widened": int(row[5])} for row in decisions],
        "days": per_day,
    }


def gather(conn, clock: Clock) -> dict[str, Any]:
    """Facts a reader can check after the month, independent of the counters."""
    def one(sql: str, params: Iterable[Any] = ()):
        row = conn.execute(sql, tuple(params)).fetchone()
        return int(row[0] or 0) if row else 0

    return {
        "films": one("SELECT count(*) FROM videos"),
        "films_without_cast": one("SELECT count(*) FROM videos WHERE performers IS NULL"
                                  " OR performers = '[]'::jsonb"),
        "proposals": one("SELECT count(*) FROM video_proposals"),
        "pending": one("SELECT count(*) FROM video_proposals WHERE status = 'pending'"),
        "approved": one("SELECT count(*) FROM video_proposals WHERE status='approved'"),
        "rejected": one("SELECT count(*) FROM video_proposals WHERE status='rejected'"),
        "decisions": one("SELECT count(*) FROM automation_decisions"),
        "changes": one("SELECT count(*) FROM automation_decisions WHERE changed"),
        "deferrals_still_waiting": one(
            "SELECT count(*) FROM automation_proposal_state WHERE decision = 'defer'"),
        "proposals_without_state": one(
            "SELECT count(*) FROM video_proposals p LEFT JOIN automation_proposal_state s"
            " ON s.proposal_id = p.proposal_id WHERE p.status = 'pending'"
            " AND s.proposal_id IS NULL"),
        "duplicate_originals_kept": one(
            "SELECT count(*) FROM video_proposals WHERE status = 'rejected'"
            " AND decided_by = 'owner'"),
        "manual_overrides": one("SELECT count(*) FROM video_metadata_overrides"),
        "oldest_pending_days": round(
            _age_days((conn.execute("SELECT min(created_at) FROM video_proposals"
                                    " WHERE status = 'pending'").fetchone() or [None])[0],
                      clock.simulated), 2),
        "clock": clock.iso(),
    }


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-url", default=DEFAULT_DB_URL)
    parser.add_argument("--label", default="run")
    parser.add_argument("--rows", type=int, default=30_000)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--pass-minutes", type=int, default=15)
    parser.add_argument("--pass-limit", type=int, default=200)
    parser.add_argument("--claims-per-day", type=int, default=260)
    parser.add_argument("--new-films-per-day", type=int, default=120)
    parser.add_argument("--owner-capacity", type=int, default=6)
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--start-days-ago", type=float, default=30.0)
    parser.add_argument("--keep", action="store_true",
                        help="reuse the existing database instead of recreating it")
    parser.add_argument("--out", default="")
    return parser.parse_args(argv)


def prepare_database(url: str, *, reuse: bool) -> str:
    """Recreate an empty database with the ``ah_night_a`` prefix, then migrate it."""
    name = url.rsplit("/", 1)[-1]
    if not name.startswith(SAFE_PREFIX):
        raise SystemExit(f"refusing to write to {name!r}: the name must start with "
                         f"{SAFE_PREFIX}")
    base = url.rsplit("/", 1)[0] + "/postgres"
    admin = db.connect(base)
    admin.autocommit = True
    try:
        if not reuse:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        admin.close()
    applied = apply_migrations(url)
    status = get_migration_status(url)
    print(f"database {name}: {len(applied)} migrations applied, schema version "
          f"{status.current_version}, pending {len(status.pending)}", flush=True)
    return name


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    os.environ["NIGHT_LABEL"] = args.label
    prepare_database(args.db_url, reuse=args.keep)
    clock = Clock(simulated=time.time() - args.start_days_ago * DAY)
    rng = random.Random(args.seed)
    scenario = Scenario(rows=args.rows, days=args.days, claims_per_day=args.claims_per_day,
                        new_films_per_day=args.new_films_per_day,
                        owner_capacity=args.owner_capacity)
    conn = db.connect(args.db_url)
    try:
        print(f"seeding {args.rows:,} films and a queue of {scenario.seed_claims} claims "
              f"({scenario.seed_exceptions} of them durable exceptions)", flush=True)
        started = time.time()
        result = run_month(conn, scenario, clock, pass_minutes=args.pass_minutes, rng=rng,
                           pass_limit=args.pass_limit)
        result["facts"] = gather(conn, clock)
        result["elapsed_seconds"] = round(time.time() - started, 1)
        result["passes_per_day"] = int(DAY // (args.pass_minutes * 60))
    finally:
        conn.close()
    text = json.dumps(result, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
        print(f"written {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
