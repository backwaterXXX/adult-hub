"""Offline tests for the cover-priority executor: no database, no network.

Every production call is faked, so the tests pin the parts that must not drift:
the plan hashes, the live gate names, the batch arithmetic against the shared
transfer ledger, and the fact that the only writes are the ones the production
queue primitive makes by itself.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tools import cover_priority_exec as ex
from tools.cover_priority_plan import ref_for

SALT = "cover-priority-2512"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


class PlanDir(unittest.TestCase):
    """A tiny synthetic plan: two queued films, one blocked, one drifting cover."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.media = self.dir / "media"
        self.media.mkdir()
        _write(self.media / "cover-a.jpg", "jpeg-a")
        _write(self.media / "cover-b.jpg", "jpeg-b")
        _write(self.media / "cover-c.jpg", "jpeg-c")
        _write(self.media / "cover-d.jpg", "jpeg-d")
        self.facts = {
            "film-a": {"duration": 100, "artwork_sha256": _sha(b"jpeg-a"), "file_path": "cover-a.jpg"},
            "film-b": {"duration": 200, "artwork_sha256": _sha(b"jpeg-b"), "file_path": "cover-b.jpg"},
            "film-c": {"duration": 300, "artwork_sha256": _sha(b"jpeg-c"), "file_path": "cover-c.jpg"},
            "film-drift": {"duration": 400, "artwork_sha256": _sha(b"jpeg-before"),
                           "file_path": "cover-d.jpg"},
        }
        self.plan = [
            {"film_ref": ref_for("f", "film-a"), "rank": 1, "tier": "P1", "route": "acquire_frames",
             "evidence_owner": True, "guarded_day": 1, "guarded_batch": 1},
            {"film_ref": ref_for("f", "film-b"), "rank": 2, "tier": "P2", "route": "acquire_frames",
             "evidence_owner": False, "guarded_day": 1, "guarded_batch": 1},
            {"film_ref": ref_for("f", "film-drift"), "rank": 3, "tier": "P2", "route": "acquire_frames",
             "evidence_owner": True, "guarded_day": 1, "guarded_batch": 1},
        ]
        _write(self.dir / "plan.jsonl", "".join(json.dumps(row) + "\n" for row in self.plan))
        _write(self.dir / "blocked.jsonl",
               json.dumps({"film_ref": ref_for("f", "film-c"), "blocked_reason": "fingerprint_complete"}) + "\n")
        _write(self.dir / "facts.json", json.dumps(self.facts))
        _write(self.dir / "aggregate.json",
               json.dumps({"cost": {"budget_daily_films": 40},
                           "schedule": {"hard_daily_limit": 300}}))
        self.scan_ready = self.dir / "scan-READY"
        _write(self.scan_ready, json.dumps({"determinism_sha256": "srcsha"}))
        os.environ["COVER_PRIORITY_SCAN_READY"] = str(self.scan_ready)
        self._write_ready()

    def _write_ready(self, digest: str | None = None) -> None:
        digest = digest or hashlib.sha256((self.dir / "plan.jsonl").read_bytes()).hexdigest()
        _write(self.dir / "READY", json.dumps({
            "status": "verified", "dry_run": True, "production_writes": 0,
            "plan_sha256": digest, "source_determinism_sha256": "srcsha",
            "source_scan": "sface-covers-2512", "queued": len(self.plan), "blocked": 1,
        }))

    def tearDown(self) -> None:
        os.environ.pop("COVER_PRIORITY_SCAN_READY", None)
        self.tmp.cleanup()

    def test_orders_by_rank_and_maps_back_to_films(self) -> None:
        payload = ex.ordered_work(self.dir, self.media)
        self.assertEqual(payload["films"], 2)
        self.assertEqual([item["video_id"] for item in payload["work"]], ["film-a", "film-b"])
        self.assertEqual(payload["dropped"], {"artwork_sha_drift": 1})
        self.assertEqual(payload["daily_priority_cap"], 40)
        self.assertEqual(payload["hard_daily_limit"], 300)
        self.assertTrue(payload["work"][0]["owner"])
        self.assertFalse(payload["work"][1]["owner"])
        self.assertEqual(payload["work"][0]["duration_us"], 100_000_000)

    def test_blocked_list_is_never_emitted(self) -> None:
        payload = ex.ordered_work(self.dir, self.media)
        self.assertNotIn("film-c", {item["video_id"] for item in payload["work"]})

    def test_cover_that_changed_since_the_scan_is_dropped(self) -> None:
        _write(self.media / "cover-a.jpg", "re-encoded-a")
        payload = ex.ordered_work(self.dir, self.media)
        self.assertEqual([item["video_id"] for item in payload["work"]], ["film-b"])
        self.assertEqual(payload["dropped"], {"artwork_sha_drift": 2})

    def test_missing_cover_file_is_dropped_not_guessed(self) -> None:
        for name in ("cover-a.jpg", "cover-b.jpg", "cover-d.jpg"):
            (self.media / name).unlink()
        payload = ex.ordered_work(self.dir, self.media)
        self.assertEqual(payload["work"], [])
        self.assertEqual(payload["dropped"], {"artwork_file_missing": 3})

    def test_tampered_plan_is_refused(self) -> None:
        _write(self.dir / "plan.jsonl",
               (self.dir / "plan.jsonl").read_text() + json.dumps(
                   {"film_ref": ref_for("f", "film-c"), "rank": 4, "tier": "P1",
                    "route": "acquire_frames", "evidence_owner": True,
                    "guarded_day": 1, "guarded_batch": 1}) + "\n")
        with self.assertRaises(ValueError):
            ex.verify_plan(self.dir)

    def test_unverified_ready_is_refused(self) -> None:
        _write(self.dir / "READY", json.dumps({
            "status": "partial", "dry_run": True, "production_writes": 0,
            "plan_sha256": hashlib.sha256((self.dir / "plan.jsonl").read_bytes()).hexdigest(),
            "source_determinism_sha256": "srcsha"}))
        with self.assertRaises(ValueError):
            ex.verify_plan(self.dir)

    def test_unconfirmed_source_scan_is_refused(self) -> None:
        _write(self.scan_ready, json.dumps({"determinism_sha256": "something-else"}))
        with self.assertRaises(ValueError):
            ex.verify_plan(self.dir)

    def test_missing_scan_marker_is_refused(self) -> None:
        self.scan_ready.unlink()
        with self.assertRaises(ValueError):
            ex.verify_plan(self.dir)


class Wave(unittest.TestCase):
    def _payload(self, films: int, cap: int = 198, batch: int = 20) -> dict:
        return {"films": films, "daily_priority_cap": cap, "batch_limit": batch,
                "hard_daily_limit": 300}

    def test_full_batches_only_when_the_day_affords_several(self) -> None:
        usage = {"available": True, "bytes_reserved": 10_000_000_000, "remaining_bytes": 20_000_000_000,
                 "day": "d"}
        now, day_start = 100_000.0, 50_000.0
        sized = ex.plan_size(self._payload(253), usage, now=now, day_start=day_start,
                             already_queued=0, per_film_bytes=100_000_000)
        self.assertEqual(sized["films"] % 20, 0)
        self.assertLessEqual(sized["bytes_offered"] + sized["normal_reserve"], usage["remaining_bytes"])

    def test_normal_reserve_is_measured_from_the_days_own_rate(self) -> None:
        usage = {"available": True, "bytes_reserved": 9_000_000_000, "remaining_bytes": 21_000_000_000,
                 "day": "d"}
        sized = ex.plan_size(self._payload(253), usage, now=72_000.0, day_start=0.0,
                             already_queued=0, per_film_bytes=100_000_000)
        self.assertEqual(sized["normal_reserve"], 1_800_000_000)
        self.assertEqual(sized["films"], 180)

    def test_daily_priority_cap_wins_over_the_budget(self) -> None:
        usage = {"available": True, "bytes_reserved": 0, "remaining_bytes": 30_000_000_000, "day": "d"}
        sized = ex.plan_size(self._payload(253, cap=198), usage, now=3_600.0, day_start=0.0,
                             already_queued=160, per_film_bytes=1_000_000)
        self.assertEqual(sized["films"], 20)
        self.assertEqual(sized["cap_left"], 38)

    def test_never_more_than_the_whole_plan(self) -> None:
        usage = {"available": True, "bytes_reserved": 0, "remaining_bytes": 30_000_000_000, "day": "d"}
        sized = ex.plan_size(self._payload(13), usage, now=3_600.0, day_start=0.0,
                             already_queued=0, per_film_bytes=1_000_000)
        self.assertEqual(sized["films"], 13)

    def test_a_day_that_is_spent_starts_nothing(self) -> None:
        usage = {"available": True, "bytes_reserved": 29_000_000_000,
                 "remaining_bytes": 1_000_000_000, "day": "d"}
        sized = ex.plan_size(self._payload(253), usage, now=3_600.0, day_start=0.0,
                             already_queued=0, per_film_bytes=100_000_000)
        self.assertEqual(sized["films"], 0)

    def test_a_short_partial_batch_is_still_under_the_batch_limit(self) -> None:
        usage = {"available": True, "bytes_reserved": 20_000_000_000,
                 "remaining_bytes": 10_000_000_000, "day": "d"}
        sized = ex.plan_size(self._payload(253), usage, now=80_000.0, day_start=50_000.0,
                             already_queued=0, per_film_bytes=1_000_000_000)
        self.assertLessEqual(sized["films"], 20)

    def test_no_measured_history_means_no_wave(self) -> None:
        usage = {"available": True, "bytes_reserved": 0, "remaining_bytes": 30_000_000_000, "day": "d"}
        sized = ex.plan_size(self._payload(253), usage, now=3_600.0, day_start=0.0,
                             already_queued=0, per_film_bytes=0)
        self.assertEqual(sized["films"], 0)
        self.assertEqual(sized["reason"], "no_measured_job_cost")

    def test_the_combined_daily_backstop_is_respected(self) -> None:
        usage = {"available": True, "bytes_reserved": 0, "remaining_bytes": 30_000_000_000, "day": "d"}
        sized = ex.plan_size(self._payload(253), usage, now=3_600.0, day_start=0.0,
                             already_queued=0, per_film_bytes=1_000_000, started_all=290)
        self.assertEqual(sized["films"], 10)
        self.assertEqual(sized["hard_left"], 10)

    def test_a_fully_spent_day_is_reported_as_zero_films(self) -> None:
        usage = {"available": True, "bytes_reserved": 30_000_000_000, "remaining_bytes": 0, "day": "d"}
        sized = ex.plan_size(self._payload(253), usage, now=3_600.0, day_start=0.0,
                             already_queued=0, per_film_bytes=100_000_000)
        self.assertEqual(sized["films"], 0)


class FakeConn:
    def __init__(self, gate_rows=None, p90=100_000_000, already=0, started=0) -> None:
        self.gate_rows = gate_rows or []
        self.p90 = p90
        self.already = already
        self.started = started
        self.statement = ""
        self.read_only = "on"
        self.autocommit = False
        self.closed = False
        self.statements: list[str] = []

    def execute(self, sql, params=()):
        self.statement = sql
        self.statements.append(sql)
        head = sql.strip().lower()
        if head.startswith(("select", "show", "begin", "set", "rollback", "commit")):
            return self
        raise AssertionError(f"the executor must not send {sql[:24]!r}")

    def fetchone(self):
        low = self.statement.lower()
        if "transaction_read_only" in low:
            return (self.read_only,)
        if "percentile_cont" in low:
            return (self.p90,)
        if "count(*) from video_phash_jobs where submitted_by_user_id" in low:
            return (self.already,)
        if "from video_phash_jobs where job_kind" in low:
            return (self.started,)
        return (1,)

    def fetchall(self):
        if "from videos v" in self.statement.lower():
            return self.gate_rows
        return []

    def rollback(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def _gate_row(video_id: str, **over) -> tuple:
    row = [video_id, "telegram", 100, 1, False, False, False, False, False, False]
    order = {"provider": 1, "duration": 2, "playable": 3, "has_cast": 4, "has_decision": 5,
             "complete": 6, "active": 7, "combined": 8, "exhausted": 9}
    for key, value in over.items():
        row[order[key]] = value
    return tuple(row)


class Sessions(unittest.TestCase):
    def test_the_server_is_asked_to_confirm_read_only(self) -> None:
        conn = FakeConn(gate_rows=[])
        db_mod = types.SimpleNamespace(connect=lambda _url: conn)
        session = ex._read_only_session(db_mod, None, "gate")
        self.assertIs(session, conn)
        self.assertTrue(conn.autocommit, "BEGIN must precede the driver's own transaction")
        self.assertEqual([s.split()[0].upper() for s in conn.statements], ["BEGIN", "SHOW"])
        self.assertTrue(conn.statements[0].upper().startswith("BEGIN READ ONLY"))

    def test_a_session_that_is_not_read_only_is_closed(self) -> None:
        conn = FakeConn(gate_rows=[])
        conn.read_only = "off"
        with self.assertRaises(RuntimeError):
            ex._read_only_session(types.SimpleNamespace(connect=lambda _url: conn), None, "gate")


class Gates(unittest.TestCase):
    def test_names_the_real_gate_for_each_case(self) -> None:
        rows = [
            _gate_row("ok"),
            _gate_row("complete", complete=True),
            _gate_row("cast", has_cast=True),
            _gate_row("decided", has_decision=True),
            _gate_row("exhausted", exhausted=True),
            _gate_row("busy", active=True),
            _gate_row("combined", combined=True),
            _gate_row("unavailable", playable=0),
            _gate_row("other-provider", provider="local"),
            _gate_row("zero-length", duration=0),
        ]
        blocked = ex.live_gates(FakeConn(gate_rows=rows), [r[0] for r in rows] + ["gone"])
        self.assertEqual(blocked, {
            "complete": "fingerprint_complete", "cast": "cast_present",
            "decided": "decision_present", "exhausted": "attempts_exhausted",
            "busy": "job_active", "combined": "job_active",
            "unavailable": "marked_unavailable", "other-provider": "not_fetchable",
            "zero-length": "not_fetchable", "gone": "video_missing",
        })

    def test_never_checked_playable_is_not_treated_as_broken(self) -> None:
        rows = [_gate_row("unchecked", playable=None)]
        self.assertEqual(ex.live_gates(FakeConn(gate_rows=rows), ["unchecked"]), {})

    def test_reads_only(self) -> None:
        conn = FakeConn(gate_rows=[])
        ex.live_gates(conn, ["a"])
        self.assertTrue(all(s.strip().lower().startswith("select") for s in conn.statements))


class Execute(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.calls: list[dict] = []
        enqueued = []

        def fake_enqueue(db_url, **kwargs):
            self.calls.append(kwargs)
            enqueued.append(kwargs["video_id"])
            return {"outcome": "queued", "job": {"id": "p-" + kwargs["video_id"]}}

        def module(name: str, **attrs):
            stand_in = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(stand_in, key, value)
            return stand_in

        self.conn = FakeConn(gate_rows=[_gate_row("film-a"), _gate_row("film-b"),
                                       _gate_row("film-c")])
        self.usage = {"available": True, "bytes_reserved": 0, "remaining_bytes": 30_000_000_000,
                      "day": "d"}
        self.settings = {"auto_apply_enabled": False, "auto_mode": "off",
                         "biometric_enabled": True, "face_shadow_enabled": True}

        db_mod = module("common.db", connect=lambda _url: self.conn)
        jobs_mod = module("common.phash_jobs", enqueue=fake_enqueue)
        backfill_mod = module("common.phash_backfill", PHASH_ALGORITHM_VERSION="stash-phash-v2",
                              PHASH_DECODER_PROFILE="resolver-ffmpeg-stash-v2")
        budget_mod = module("common.telegram_transfer_budget",
                            budget_usage=lambda: self.usage,
                            current_local_day_start_timestamp=lambda now=None: time.time() - 43_200.0)
        settings_mod = module("common.phash_schedule_face",
                              load_face_cast_settings=lambda _conn: dict(self.settings))
        common_mod = module("common", db=db_mod, phash_jobs=jobs_mod, phash_backfill=backfill_mod,
                            telegram_transfer_budget=budget_mod, phash_schedule_face=settings_mod)
        self.fakes = {
            "common": common_mod,
            "common.db": db_mod,
            "common.phash_jobs": jobs_mod,
            "common.phash_backfill": backfill_mod,
            "common.telegram_transfer_budget": budget_mod,
            "common.phash_schedule_face": settings_mod,
        }
        self.payload = {"films": 3, "daily_priority_cap": 198, "batch_limit": 20,
                        "queue_user": "cover-priority-2512",
                        "work": [
                            {"video_id": "film-a", "duration_us": 1, "rank": 1, "owner": True},
                            {"video_id": "film-b", "duration_us": 2, "rank": 2, "owner": False},
                            {"video_id": "film-c", "duration_us": 3, "rank": 3, "owner": True},
                        ]}
        self.enqueued = enqueued

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, apply_flag: bool, **kwargs):
        import unittest.mock as mock
        with mock.patch.dict(sys.modules, self.fakes):
            return ex.execute(self.payload, apply=apply_flag, db_url="unused", **kwargs)

    def test_dry_run_writes_nothing(self) -> None:
        report = self._run(False)
        self.assertEqual(report["mode"], "dry-run")
        self.assertTrue(self.conn.autocommit, "the explicit BEGIN has to be the one that counts")
        self.assertTrue(self.conn.statements[0].upper().startswith("BEGIN READ ONLY"))
        self.assertTrue(all(s.strip().lower().startswith(("select", "show", "begin", "set"))
                            for s in self.conn.statements))
        self.assertTrue(self.conn.closed)
        self.assertEqual(self.calls, [])
        self.assertEqual(report["queued"], 0)
        self.assertEqual(report["wave_films"], 3)

    def test_the_operator_batch_cap_bounds_the_day(self) -> None:
        # The day affords 3 films here, so a two-batch ceiling must not invent more.
        report = self._run(True, max_batches=2)
        self.assertEqual(report["wave_films"], 3)
        self.assertEqual(report["wave"]["operator_batch_cap"], 2)
        self.assertEqual(len(self.calls), 3)

    def test_the_operator_batch_cap_cuts_a_wave_larger_than_itself(self) -> None:
        self.usage["remaining_bytes"] = 200_000_000_000
        self.payload["films"] = 253
        self.payload["work"] = self.payload["work"] + [
            {"video_id": f"extra-{n}", "duration_us": 10, "rank": 100 + n, "owner": True}
            for n in range(250)]
        self.conn.gate_rows = [_gate_row(item["video_id"]) for item in self.payload["work"]]
        self.conn.p90 = 1_000_000
        report = self._run(True, max_batches=2)
        self.assertEqual(report["wave_films"], 40)
        self.assertEqual(report["wave"]["bytes_offered"], 40_000_000)

    def test_apply_uses_the_production_primitive_in_rank_order(self) -> None:
        report = self._run(True)
        self.assertEqual([call["video_id"] for call in self.calls], ["film-a", "film-b", "film-c"])
        self.assertEqual([call["priority"] for call in self.calls],
                         [ex.PRIORITY_OWNER, ex.PRIORITY_FOLLOWER, ex.PRIORITY_OWNER])
        self.assertEqual(report["queued"], 3)
        self.assertEqual(report["outcomes"], {"queued": 3})
        self.assertTrue(all(call["algorithm_version"] == "stash-phash-v2" for call in self.calls))
        self.assertTrue(all(call["user_id"] == "cover-priority-2512" for call in self.calls))

    def test_priority_band_stays_behind_ordinary_work(self) -> None:
        self.assertGreater(ex.PRIORITY_FOLLOWER, 100)
        self.assertLess(ex.PRIORITY_OWNER, 200)
        self.assertLess(ex.PRIORITY_OWNER, ex.PRIORITY_FOLLOWER)

    def test_blocked_films_are_never_handed_to_the_queue(self) -> None:
        self.conn.gate_rows = [_gate_row("film-a"), _gate_row("film-b", complete=True),
                               _gate_row("film-c", has_decision=True)]
        report = self._run(True)
        self.assertEqual([call["video_id"] for call in self.calls], ["film-a"])
        self.assertEqual(report["gate_blocked"], 2)
        self.assertEqual(report["gate_reasons"], {"decision_present": 1, "fingerprint_complete": 1})

    def test_auto_apply_permission_aborts_the_run(self) -> None:
        self.settings = {"auto_apply_enabled": True, "auto_mode": "auto",
                        "biometric_enabled": True, "face_shadow_enabled": True}
        report = self._run(True)
        self.assertEqual(report["aborted"], "auto_apply_is_enabled")
        self.assertEqual(self.calls, [])
        self.assertEqual(report["queued"], 0)

    def test_unreadable_ledger_starts_nothing(self) -> None:
        self.usage = {"available": False, "reason": "ledger_unreadable"}
        report = self._run(True)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(report["wave"]["reason"], "ledger_unreadable")

    def test_complete_reports_are_counted_as_not_queued(self) -> None:
        self.fakes["common.phash_jobs"].enqueue = lambda db_url, **kw: {"outcome": "complete"}
        report = self._run(True)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(report["outcomes"], {"complete": 3})

    def test_a_single_failing_film_does_not_end_the_wave(self) -> None:
        calls = []

        def flaky(db_url, **kw):
            calls.append(kw["video_id"])
            if len(calls) == 2:
                raise RuntimeError("boom")
            return {"outcome": "queued"}

        self.fakes["common.phash_jobs"].enqueue = flaky
        report = self._run(True)
        self.assertEqual(len(calls), 3)
        self.assertEqual(report["outcomes"], {"error": 1, "queued": 2})

    def test_wave_is_resized_by_the_measured_day(self) -> None:
        # Half the day is gone and it spent 6 GB, so 6 GB more is reserved for the
        # schedulers; at a measured 12 GB a film only one film is left in it.
        self.conn.p90 = 12_000_000_000
        self.usage.update({"bytes_reserved": 6_000_000_000, "remaining_bytes": 24_000_000_000})
        report = self._run(True)
        self.assertEqual(report["wave"]["normal_reserve"], 6_000_000_000)
        self.assertEqual(report["wave_films"], 1)
        self.assertEqual([call["video_id"] for call in self.calls], ["film-a"])

    def test_no_private_identifiers_leak_into_the_report(self) -> None:
        report = self._run(True)
        text = json.dumps(report, sort_keys=True)
        for film in ("film-a", "film-b", "film-c"):
            self.assertNotIn(film, text)


class Shape(unittest.TestCase):
    def test_no_raw_writes_anywhere_in_the_executor(self) -> None:
        source = (REPO_ROOT / "tools" / "cover_priority_exec.py").read_text()
        for verb in ("INSERT ", "UPDATE ", "DELETE ", "ALTER ", "TRUNCATE "):
            self.assertNotIn(verb, source.upper())

    def test_stamps_are_not_left_running(self) -> None:
        self.assertLess(ex.MEASURE_WINDOW_DAYS, 3650)
        self.assertEqual(ex.QUEUE_USER, SALT)
        self.assertEqual(ex.BATCH_LIMIT, 20)
        self.assertIsInstance(time.time(), float)


if __name__ == "__main__":
    unittest.main()
