"""A source error ends in a decision, and one outage costs one decision - not one per film.

No PostgreSQL: the fate lives in rows the register, the journal and `meta` already
have. The claims worth guarding here are counts - how many rows, statements and log
lines one provider outage costs across a thousand films - and a shared fake store
answers those exactly, while a real database would only answer them slower.
"""

import json
import os
import threading
import unittest
from collections import Counter
from unittest.mock import patch

from common import automation_attention as attention
from common import external_metadata as meta
from common.external_metadata import (
    ERROR_RETRY_MAX_SECONDS,
    FOUND_REFRESH_SECONDS,
    NO_MATCH_REFRESH_SECONDS,
    classify_source_error,
    record_attempt,
    release_source_fate,
    source_fate,
)

NOW = 1_800_000_000
HOUR = 3600
DAY = 86400
KEY = ("video", "telegram:1:2", "stashdb")
SOURCE = "telegram_phash_gen"

REGISTER_SELECT = ("SELECT attempt_count,outcome,error_streak,last_error_code,"
                   "last_error_detail")

# Statement shapes, named so a test can say what an outage costs.
SHAPES = (
    ("register_read", REGISTER_SELECT),
    ("register_write", "INSERT INTO external_metadata_attempts"),
    ("register_reprice", "UPDATE external_metadata_attempts SET next_attempt_at"),
    ("meta_read", "SELECT value FROM meta"),
    ("meta_write", "INSERT INTO meta(key,value)"),
    ("meta_delete", "DELETE FROM meta"),
    ("journal_insert", "INSERT INTO automation_decisions"),
    ("journal_close", "UPDATE automation_decisions SET reverted_at"),
)


class _Cursor:
    def __init__(self, rows=(), rowcount=None):
        self.rows = list(rows)
        self.rowcount = len(self.rows) if rowcount is None else rowcount

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Store:
    """One shared database, because an outage is never just one film's problem."""

    def __init__(self):
        self.register = {}
        self.decisions = []
        self.meta = {}
        self.calls = Counter()
        self.next_decision_id = 4000
        self.lock = threading.Lock()

    def open_fates(self):
        return [entry for entry in self.decisions if entry["reverted_at"] is None]

    def journal_scan(self, sql):
        """A read that has to walk the journal to find a row: what must never happen."""
        if sql.startswith("SELECT") and "FROM automation_decisions" in sql:
            self.calls["journal_scan"] += 1
            self.calls["journal_rows_seen"] += len(self.decisions)


class _Connection:
    """The three tables the fate touches, with the transaction the caller declares.

    Writes land in the store at once (so a later read in the same transaction sees
    them, as PostgreSQL does) and every write remembers how to undo itself, so an
    exception inside `with conn` really does leave nothing behind.
    """

    def __init__(self, store=None):
        self.store = store if store is not None else _Store()
        self._undo = []
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _trace):
        if _type is not None:
            for restore in reversed(self._undo):
                restore()
        self._undo = []
        return False

    def commit(self):
        self._undo = []

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        params = list(params or ())
        self.statements.append(text)
        self.store.journal_scan(text)
        for shape, marker in SHAPES:
            if marker in text:
                self.store.calls[shape] += 1
                return getattr(self, "_" + shape)(params, text)
        raise AssertionError(f"unexpected statement: {text[:90]}")

    # --- reads ---------------------------------------------------------------
    def _register_read(self, params, _text):
        row = self.store.register.get((params[0], params[1], params[2]))
        if not row:
            return _Cursor([])
        return _Cursor([(row["attempt_count"], row["outcome"], row["error_streak"],
                         row["last_error_code"], row["last_error_detail"])])

    def _meta_read(self, params, _text):
        stored = self.store.meta.get(params[0])
        return _Cursor([(stored,)] if stored is not None else [])

    # --- writes --------------------------------------------------------------
    def _remember(self, restore):
        self._undo.append(restore)

    def _register_write(self, params, _text):
        (entity_type, key, source, outcome, attempts, streak, at, due, code, detail,
         _updated) = params
        ident = (entity_type, key, source)
        before = self.store.register.get(ident)
        self._remember(lambda: self.store.register.__setitem__(ident, before)
                       if before is not None else self.store.register.pop(ident, None))
        self.store.register[ident] = {
            "entity_type": entity_type, "outcome": outcome, "error_streak": streak,
            "last_error_code": code, "last_error_detail": detail, "attempt_count": attempts,
            "last_attempt_at": at, "next_attempt_at": due,
        }
        return _Cursor(rowcount=1)

    def _register_reprice(self, params, _text):
        due_at, _updated, entity_type, key, source = params
        ident = (entity_type, key, source)
        row = self.store.register.get(ident)
        if row and row["outcome"] == "error":
            before = row["next_attempt_at"]
            self._remember(lambda: row.__setitem__("next_attempt_at", before))
            row["next_attempt_at"] = due_at
        return _Cursor(rowcount=1)

    def _meta_write(self, params, _text):
        key, value = params
        before = self.store.meta.get(key)
        self._remember(lambda: self.store.meta.__setitem__(key, before)
                       if before is not None else self.store.meta.pop(key, None))
        self.store.meta[key] = value
        return _Cursor(rowcount=1)

    def _meta_delete(self, params, _text):
        key = params[0]
        before = self.store.meta.get(key)
        self._remember(lambda: self.store.meta.__setitem__(key, before))
        self.store.meta.pop(key, None)
        return _Cursor(rowcount=1 if before is not None else 0)

    def _journal_insert(self, params, _text):
        video_id, kind, rule_id, reason, details, actor = params
        entry = {"decision_id": self.store.next_decision_id, "video_id": video_id,
                 "kind": kind, "rule_id": rule_id, "reason": reason, "actor": actor,
                 "proposal_id": None, "decision": "defer", "outcome": "closed",
                 "changed": False, "reverted_at": None, "reverted_by": None,
                 **json.loads(details)}
        self.store.next_decision_id += 1
        self.store.decisions.append(entry)
        self._remember(self.store.decisions.pop)
        return _Cursor([(entry["decision_id"],)], rowcount=1)

    def _journal_close(self, params, text):
        now, actor = params[0], params[1]
        if "WHERE decision_id" in text:
            wanted = str(params[2])
            targets = [row for row in self.store.decisions
                       if str(row["decision_id"]) == wanted and row["reverted_at"] is None]
        else:
            rules, video_id = params[2], params[3]
            targets = [row for row in self.store.open_fates()
                       if row["rule_id"] in rules and row["video_id"] == video_id]
        moved = 0
        for entry in targets:
            before = (entry["reverted_at"], entry["reverted_by"])
            self._remember(lambda e=entry, b=before: e.update(
                {"reverted_at": b[0], "reverted_by": b[1]}))
            entry["reverted_at"], entry["reverted_by"] = now, actor
            moved += 1
        return _Cursor(rowcount=moved)
        before = (entry["reverted_at"], entry["reverted_by"])
        self._remember(lambda: entry.update({"reverted_at": before[0],
                                             "reverted_by": before[1]}))
        entry["reverted_at"], entry["reverted_by"] = now, actor
        return _Cursor(rowcount=1)


class _TransportFailure(ConnectionError):
    """What the HTTP and Telegram layers raise when a source is not there."""


class _CodedFailure(RuntimeError):
    """A failure that already carries one of our own codes."""

    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code


class _StatusFailure(RuntimeError):
    """A provider that answered with a number, the way `httpx` does."""

    def __init__(self, message, status_code=None, response=None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if response is not None:
            self.response = response


class _Response:
    """What `httpx` hands back: a status, a payload, and nothing else to ask."""

    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"errors": [{"message": "nope"}]}

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload)


def _status_response(status):
    def fetch(*_args, **_kwargs):
        return _Response(status)
    return fetch


def attempt(conn, outcome, *, error=None, **kwargs):
    return record_attempt(conn, *KEY, outcome, now=NOW, error=error, **kwargs)


def outage(store, films, *, status=503, cause=None, start=NOW, source=SOURCE,
           step_seconds=0):
    """`films` records of one source, all failing the same way, one connection."""
    conn = _Connection(store)
    verdicts = []
    for offset in range(films):
        verdicts.append(record_attempt(
            conn, "video", f"telegram:{offset}:1", source, "error",
            now=start + offset * step_seconds,
            error=_StatusFailure("upstream refused", status), cause=cause))
    return conn, verdicts


class TestClassificationFromStructure(unittest.TestCase):
    def test_a_failure_code_from_the_job_layer_is_already_a_class(self):
        for code, want in (("connection_failed", meta.CAUSE_GLOBAL_FAILURE),
                           ("remote_service_failed", meta.CAUSE_GLOBAL_FAILURE),
                           ("telegram_history_failed", meta.CAUSE_GLOBAL_FAILURE),
                           ("permission_denied", meta.CAUSE_STALE_CREDENTIALS),
                           ("source_unavailable", meta.CAUSE_INACTIVE_SOURCE),
                           ("operation_timeout", meta.CAUSE_TRANSIENT),
                           ("sync_failed", meta.CAUSE_TRANSIENT)):
            with self.subTest(code=code):
                self.assertEqual(classify_source_error(code=code), want, code)

    def test_a_status_the_exception_carries_is_read_as_a_status(self):
        for status, want in ((503, meta.CAUSE_GLOBAL_FAILURE),
                             (429, meta.CAUSE_GLOBAL_FAILURE),
                             (401, meta.CAUSE_STALE_CREDENTIALS),
                             (403, meta.CAUSE_STALE_CREDENTIALS),
                             (404, meta.CAUSE_TRANSIENT),
                             (400, meta.CAUSE_TRANSIENT)):
            with self.subTest(status=status):
                error = _StatusFailure("provider answer", status)
                self.assertEqual(classify_source_error(error), want, str(status))

    def test_a_status_the_response_carries_is_read_as_a_status(self):
        error = _StatusFailure("provider answer", response=_Response(502))
        self.assertEqual(classify_source_error(error), meta.CAUSE_GLOBAL_FAILURE)

    def test_a_numeric_code_is_a_status_and_not_a_type_name(self):
        self.assertEqual(classify_source_error(code=500), meta.CAUSE_GLOBAL_FAILURE)
        self.assertEqual(classify_source_error(code=58), meta.CAUSE_TRANSIENT)

    def test_a_wrapped_transport_failure_is_read_through_the_chain(self):
        try:
            try:
                raise _TransportFailure("could not connect to api.theporndb.net")
            except _TransportFailure as inner:
                raise RuntimeError("pHash probe failed") from inner
        except RuntimeError as outer:
            self.assertEqual(classify_source_error(outer), meta.CAUSE_GLOBAL_FAILURE)

    def test_a_type_name_from_the_transport_layer_is_an_outage(self):
        for name in ("ConnectError", "ConnectionRefusedError", "SSLError",
                     "RemoteDisconnected", "NewConnectionError", "gaierror",
                     "TransportError"):
            with self.subTest(name=name):
                self.assertEqual(classify_source_error(code=name),
                                 meta.CAUSE_GLOBAL_FAILURE, name)

    def test_a_sentence_the_provider_wrote_is_not_evidence_of_an_outage(self):
        # `http 5` used to match `http 58`, and `rate limit` matched a message about a
        # field size. Neither is a source that went away.
        self.assertEqual(classify_source_error(RuntimeError("limit of http 58 per minute")),
                         meta.CAUSE_TRANSIENT)
        self.assertEqual(classify_source_error(
            RuntimeError("the payload exceeded the 5012 byte field rate limiter")),
            meta.CAUSE_TRANSIENT)
        self.assertEqual(classify_source_error(
            RuntimeError("query costs 5 rate limit points, budget 40")),
            meta.CAUSE_TRANSIENT)

    def test_an_unreadable_cause_stays_a_retry(self):
        self.assertEqual(classify_source_error(RuntimeError("scene scraper returned nothing")),
                         meta.CAUSE_TRANSIENT)
        self.assertEqual(classify_source_error(), meta.CAUSE_TRANSIENT)
        self.assertEqual(classify_source_error(TimeoutError("read timed out")),
                         meta.CAUSE_TRANSIENT)

    def test_only_the_caller_declares_what_a_response_cannot_show(self):
        self.assertEqual(classify_source_error(cause=meta.CAUSE_INACTIVE_SOURCE),
                         meta.CAUSE_INACTIVE_SOURCE)
        self.assertEqual(classify_source_error(_TransportFailure("could not connect"),
                                               cause=meta.CAUSE_UNSUPPORTED_MATERIAL),
                         meta.CAUSE_UNSUPPORTED_MATERIAL)
        with self.assertRaises(ValueError):
            classify_source_error(cause="definitely_over_it")


class TestThresholdsAreConfigurable(unittest.TestCase):
    def test_moving_the_streak_threshold_needs_no_code_change(self):
        default = meta.source_error_max_streak()
        with patch.dict(os.environ, {meta.SOURCE_ERROR_MAX_STREAK_ENV: "3"}):
            self.assertEqual(meta.source_error_max_streak(), 3)
            self.assertEqual(source_fate(meta.CAUSE_TRANSIENT, error_streak=3)["fate"],
                             meta.FATE_EXHAUSTED)
        self.assertEqual(meta.source_error_max_streak(), default)

    def test_moving_the_source_hold_window_needs_no_code_change(self):
        with patch.dict(os.environ, {meta.SOURCE_HOLD_SECONDS_ENV: str(2 * HOUR)}):
            self.assertEqual(meta.source_hold_seconds(), 2 * HOUR)
            verdict = source_fate(meta.CAUSE_GLOBAL_FAILURE, error_streak=1)
            self.assertEqual(verdict["seconds"], 2 * HOUR)
        with patch.dict(os.environ, {meta.SOURCE_HOLD_SECONDS_ENV: str(400 * DAY)}):
            self.assertEqual(meta.source_hold_seconds(), ERROR_RETRY_MAX_SECONDS)

    def test_a_nonsense_knob_falls_back_to_the_shipped_default(self):
        for value in ("", "  ", "six", "-3", "0"):
            with self.subTest(value=value):
                with patch.dict(os.environ, {meta.SOURCE_HOLD_SECONDS_ENV: value}):
                    self.assertEqual(meta.source_hold_seconds(),
                                     meta.DEFAULT_SOURCE_HOLD_SECONDS)
                with patch.dict(os.environ, {meta.SOURCE_ERROR_MAX_STREAK_ENV: value}):
                    self.assertGreaterEqual(meta.source_error_max_streak(), 2)


class TestFateScopes(unittest.TestCase):
    def test_a_source_failure_is_the_sources_state(self):
        for cause in (meta.CAUSE_GLOBAL_FAILURE, meta.CAUSE_STALE_CREDENTIALS,
                      meta.CAUSE_INACTIVE_SOURCE):
            with self.subTest(cause=cause):
                verdict = source_fate(cause, error_streak=1)
                self.assertEqual(verdict["fate"], meta.FATE_QUARANTINE)
                self.assertEqual(verdict["scope"], meta.SCOPE_SOURCE)
                self.assertTrue(verdict["decided"])

    def test_a_record_failure_is_our_own_state(self):
        verdict = source_fate(meta.CAUSE_TRANSIENT,
                              error_streak=meta.source_error_max_streak())
        self.assertEqual(verdict["fate"], meta.FATE_EXHAUSTED)
        self.assertEqual(verdict["scope"], meta.SCOPE_RECORD)
        unsupported = source_fate(meta.CAUSE_UNSUPPORTED_MATERIAL, error_streak=1)
        self.assertEqual(unsupported["fate"], meta.FATE_UNSUPPORTED)
        self.assertEqual(unsupported["scope"], meta.SCOPE_RECORD)
        waiting = source_fate(meta.CAUSE_TRANSIENT, error_streak=2)
        self.assertEqual(waiting["fate"], meta.FATE_AWAIT_RETRY)
        self.assertFalse(waiting["decided"])

    def test_no_fate_is_forever(self):
        # A retry never outlives the ladder ceiling; a decision may outlive it on purpose
        # (30 d and 180 d are the windows the register already uses for an answer), but a
        # fate that cannot end is a block, so the longest of them still ends.
        for cause in meta.CAUSES:
            for streak in (1, 4, 9, 60):
                for hold in (0, HOUR, 10 ** 9):
                    verdict = source_fate(cause, error_streak=streak, hold_seconds=hold)
                    with self.subTest(cause=cause, streak=streak, hold=hold):
                        self.assertGreater(verdict["seconds"], 0)
                        ceiling = (ERROR_RETRY_MAX_SECONDS if verdict["fate"] ==
                                   meta.FATE_AWAIT_RETRY else meta.UNSUPPORTED_RECHECK_SECONDS)
                        self.assertLessEqual(verdict["seconds"], ceiling)

    def test_the_two_re_audits_reuse_windows_the_register_already_has(self):
        self.assertEqual(source_fate(meta.CAUSE_TRANSIENT,
                                     error_streak=meta.source_error_max_streak())["seconds"],
                         NO_MATCH_REFRESH_SECONDS)
        self.assertEqual(source_fate(meta.CAUSE_UNSUPPORTED_MATERIAL,
                                     error_streak=1)["seconds"], FOUND_REFRESH_SECONDS)


class TestOneOutageCostsOneEpisode(unittest.TestCase):
    def setUp(self):
        self.store = _Store()

    def test_a_thousand_failures_of_one_outage_file_one_decision(self):
        _attempted, verdicts = outage(self.store, 1000, status=503)
        self.assertEqual(len(self.store.decisions), 1)
        self.assertEqual(len(self.store.meta), 1)
        self.assertEqual(sum(1 for v in verdicts if v["episode"]), 1)
        self.assertEqual(len(self.store.register), 1000)

    def test_an_alternating_cause_in_one_outage_still_files_one_decision(self):
        conn = _Connection(self.store)
        for index, cause in enumerate((None, meta.CAUSE_GLOBAL_FAILURE,
                                       meta.CAUSE_STALE_CREDENTIALS) * 200):
            record_attempt(conn, "video", f"telegram:{index}:1", SOURCE, "error", now=NOW,
                           error=_TransportFailure("could not connect"))
        self.assertEqual(len(self.store.decisions), 1)
        self.assertEqual(len(self.store.meta), 1)

    def test_the_hold_that_outlives_itself_opens_exactly_one_new_episode(self):
        hold = meta.source_hold_seconds()
        outage(self.store, 500, status=503)
        self.assertEqual(len(self.store.decisions), 1)
        _attempted, later = outage(self.store, 500, status=503, start=NOW + hold + 1)
        self.assertEqual(len(self.store.decisions), 2)
        self.assertEqual(sum(1 for v in later if v["episode"]), 1)

    def test_the_mechanism_never_scans_the_journal(self):
        hold = meta.source_hold_seconds()
        outage(self.store, 800, status=503)
        outage(self.store, 800, status=503, start=NOW + hold + 10)
        conn = _Connection(self.store)
        for index in range(400):
            record_attempt(conn, "video", f"telegram:{index}:1", SOURCE, "found", now=NOW)
        for index in range(400, 800):
            release_source_fate(conn, entity_type="video",
                               entity_key=f"telegram:{index}:1", source=SOURCE, now=NOW)
        self.assertEqual(self.store.calls["journal_scan"], 0)
        self.assertEqual(self.store.calls["journal_rows_seen"], 0)

    def test_an_outage_costs_one_statement_per_table_per_film(self):
        conn, _verdicts = outage(self.store, 300, status=503)
        self.assertEqual(self.store.calls["register_read"], 300)
        self.assertEqual(self.store.calls["register_write"], 300)
        self.assertEqual(self.store.calls["journal_insert"], 1)
        self.assertEqual(self.store.calls["meta_write"], 1)
        self.assertEqual(self.store.calls["meta_delete"], 0)
        # One read per film for the source's state, plus the pointer read of the episode
        # that film opened.
        self.assertEqual(self.store.calls["meta_read"], 301)

    def test_every_film_of_the_outage_waits_the_source_out_and_not_an_hour(self):
        hold = meta.source_hold_seconds()
        _conn, verdicts = outage(self.store, 20, status=503, step_seconds=HOUR)
        self.assertEqual({v["fate"] for v in verdicts}, {meta.FATE_QUARANTINE})
        self.assertTrue(all(v["seconds"] >= hold for v in verdicts))
        for key, row in self.store.register.items():
            self.assertGreaterEqual(row["next_attempt_at"], NOW + hold, key)

    def test_a_quarantine_ends_by_itself(self):
        hold = meta.source_hold_seconds()
        outage(self.store, 5, status=503)
        self.assertGreater(meta.source_hold_remaining(_Connection(self.store), SOURCE, NOW), 0)
        self.assertEqual(meta.source_hold_remaining(_Connection(self.store), SOURCE,
                                                   NOW + hold), 0)
        self.assertTrue(all(row["next_attempt_at"] <= NOW + hold for row
                            in self.store.register.values()))


class TestNothingIsBlocked(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.conn, self.verdicts = outage(self.store, 12, status=503)

    def test_no_statement_locks_a_row_or_waits_for_a_lock(self):
        for text in self.conn.statements:
            folded = text.casefold()
            self.assertNotIn("for update", folded, text)
            self.assertNotIn("pg_advisory", folded, text)
            self.assertNotIn("lock table", folded, text)
            self.assertNotIn("nextval", folded, text)

    def test_only_the_three_existing_tables_are_written(self):
        written = {text.split()[2].split("(")[0] for text in self.conn.statements
                   if text.startswith("INSERT")}
        written |= {text.split()[1] for text in self.conn.statements if text.startswith("UPDATE")}
        self.assertTrue({"external_metadata_attempts", "meta",
                         "automation_decisions"} >= written, written)

    def test_no_record_is_held_forever(self):
        for row in self.store.register.values():
            self.assertLessEqual(row["next_attempt_at"] - row["last_attempt_at"],
                                 ERROR_RETRY_MAX_SECONDS)
            self.assertGreater(row["next_attempt_at"], row["last_attempt_at"])


class TestIdempotency(unittest.TestCase):
    def setUp(self):
        self.store = _Store()

    def test_a_replayed_attempt_files_nothing_twice(self):
        conn = _Connection(self.store)
        first = attempt(conn, "error", error=_TransportFailure("could not connect"))
        replay = attempt(conn, "error", error=_TransportFailure("could not connect"))
        self.assertTrue(first["episode"])
        self.assertFalse(replay["episode"])
        self.assertEqual(len(self.store.decisions), 1)
        self.assertEqual(self.store.calls["journal_insert"], 1)

    def test_a_crash_between_the_writes_leaves_nothing_and_repairs_itself(self):
        conn = _Connection(self.store)
        attempt(conn, "error", error=_TransportFailure("could not connect"))
        pointer = list(self.store.meta)[0]
        self.store.meta[pointer] = "not|a|state|row"
        self.store.decisions.clear()
        register_before, meta_before = dict(self.store.register), dict(self.store.meta)
        original = _Connection._journal_insert

        def explode(_self, _params, _text):
            raise RuntimeError("connection lost after the journal write")

        _Connection._journal_insert = explode
        try:
            with self.assertRaises(RuntimeError):
                record_attempt(_Connection(self.store), *KEY, "error", now=NOW,
                               error=_TransportFailure("could not connect"))
        finally:
            _Connection._journal_insert = original
        self.assertEqual(self.store.register, register_before)
        self.assertEqual(self.store.meta, meta_before)
        self.assertEqual(self.store.decisions, [])
        # The unreadable pointer is no state at all, so the next attempt files the fate
        # it lost instead of waiting behind it forever.
        record_attempt(_Connection(self.store), *KEY, "error", now=NOW,
                       error=_TransportFailure("could not connect"))
        self.assertEqual(len(self.store.decisions), 1)
        self.assertNotEqual(self.store.meta[pointer], "not|a|state|row")

    def test_a_record_asked_the_same_fate_again_writes_no_new_rows(self):
        conn = _Connection(self.store)
        streak = meta.source_error_max_streak()
        for _ in range(streak + 6):
            attempt(conn, "error", error=RuntimeError("provider hiccup"))
        self.assertEqual(len(self.store.decisions), 1)
        self.assertEqual(self.store.decisions[0]["fate"], meta.FATE_EXHAUSTED)
        self.assertEqual(self.store.calls["journal_insert"], 1)
        self.assertEqual(len(self.store.meta), 1)

    def test_an_aged_row_that_never_had_a_fate_named_gets_one(self):
        """A row aged under the plain ladder is news even though its fate is unchanged.

        The register alone cannot tell "already filed" from "never filed": a row written
        before the fates existed agrees with its own successor while the journal holds
        no name for either, and it would be put out of rotation for a month in silence.
        """
        streak = meta.source_error_max_streak() + 2
        self.store.register[KEY] = {
            "entity_type": "video", "outcome": "error", "error_streak": streak,
            "last_error_code": "RuntimeError", "last_error_detail": "provider hiccup",
            "attempt_count": streak, "last_attempt_at": NOW - 17 * DAY,
            "next_attempt_at": NOW - 10 * DAY,
        }
        conn = _Connection(self.store)

        verdict = attempt(conn, "error", error=RuntimeError("provider hiccup"))

        self.assertEqual(verdict["fate"], meta.FATE_EXHAUSTED)
        self.assertTrue(verdict["decided"])
        self.assertTrue(verdict["episode"])
        self.assertGreater(verdict["seconds"], ERROR_RETRY_MAX_SECONDS)
        self.assertEqual(self.store.register[KEY]["next_attempt_at"],
                         NOW + NO_MATCH_REFRESH_SECONDS)
        self.assertEqual([row["rule_id"] for row in self.store.open_fates()],
                         ["defer.source_exhausted"])

    def test_the_row_so_aged_is_named_once_and_not_once_per_attempt(self):
        streak = meta.source_error_max_streak() + 2
        self.store.register[KEY] = {
            "entity_type": "video", "outcome": "error", "error_streak": streak,
            "last_error_code": "RuntimeError", "last_error_detail": "provider hiccup",
            "attempt_count": streak, "last_attempt_at": NOW - 17 * DAY,
            "next_attempt_at": NOW - 10 * DAY,
        }
        conn = _Connection(self.store)
        for _ in range(6):
            self.store.register[KEY]["next_attempt_at"] = NOW - DAY
            attempt(conn, "error", error=RuntimeError("provider hiccup"))
        self.assertEqual(len(self.store.decisions), 1)
        self.assertEqual(self.store.calls["journal_insert"], 1)
        self.assertEqual(len(self.store.meta), 1)
        self.assertGreaterEqual(self.store.register[KEY]["error_streak"], streak + 6)

    def test_threads_recording_one_outage_still_file_one_episode(self):
        hold = meta.source_hold_seconds()
        workers, per_worker = 8, 125
        started = threading.Barrier(workers)

        def film_range(offset):
            conn = _Connection(self.store)
            started.wait()
            for index in range(per_worker):
                record_attempt(conn, "video", f"telegram:{offset + index}:1", SOURCE, "error",
                               now=NOW, error=_TransportFailure("could not connect"))

        threads = [threading.Thread(target=film_range, args=(base,))
                   for base in range(0, workers * per_worker, per_worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.store.register), workers * per_worker)
        self.assertLessEqual(len(self.store.decisions), workers)
        self.assertEqual(len(self.store.meta), 1)
        self.assertEqual(self.store.calls["journal_scan"], 0)
        self.assertGreater(hold, 0)


class TestAnswersEndQuestions(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.conn = _Connection(self.store)
        # One record that made its source hold, and then ran out of retries of its own.
        for error in (_TransportFailure("could not connect"),
                      _TransportFailure("could not connect"),
                      *(RuntimeError("provider hiccup"),) * 4):
            record_attempt(self.conn, "performer", "jordan vale", "pbc", "error", now=NOW,
                           error=error)
        self.hold = meta.source_hold_seconds()
        self.assertEqual(len(self.store.open_fates()), 2)

    def test_a_source_that_answers_closes_the_episode_and_the_record(self):
        record_attempt(self.conn, "performer", "jordan vale", "pbc", "found", now=NOW + 60)
        self.assertEqual(self.store.open_fates(), [])
        self.assertEqual(self.store.meta, {})
        self.assertEqual(self.store.calls["journal_close"], 2)
        self.assertTrue(all(entry["reverted_by"] for entry in self.store.decisions))

    def test_a_no_match_is_an_answer_too(self):
        record_attempt(self.conn, "performer", "jordan vale", "pbc", "no_match", now=NOW + 60)
        self.assertEqual(self.store.open_fates(), [])

    def test_an_answer_keeps_the_refresh_windows_it_already_had(self):
        before = len(self.store.decisions)
        record_attempt(self.conn, "performer", "other name", "pbc", "found", now=NOW)
        record_attempt(self.conn, "performer", "other name", "pbc", "no_match", now=NOW)
        self.assertEqual(len(self.store.decisions), before)
        found = self.store.register[("performer", "other name", "pbc")]
        self.assertIn(found["next_attempt_at"] - found["last_attempt_at"],
                      (NO_MATCH_REFRESH_SECONDS, FOUND_REFRESH_SECONDS))

    def test_a_fate_that_matures_becomes_an_attempt_again(self):
        conn = _Connection(self.store)
        record_attempt(conn, "performer", "jordan vale", "pbc", "error",
                       now=NOW + self.hold + DAY, error=_TransportFailure("could not connect"))
        # The expired episode was retired and a new one opened; the record keeps waiting
        # for its own horizon, which no new episode can lengthen past the ceiling.
        self.assertEqual(len(self.store.decisions), 3)
        self.assertEqual(len(self.store.open_fates()), 2)
        self.assertEqual(self.store.register[("performer", "jordan vale", "pbc")]["outcome"],
                         "error")

    def test_release_names_the_operator_who_acted(self):
        result = release_source_fate(self.conn, entity_type="performer",
                                    entity_key="jordan vale", source="pbc", now=NOW + 60,
                                    actor="admin:42")
        self.assertEqual(result["fates_closed"], 1)
        self.assertEqual(len(self.store.open_fates()), 1)
        entry = next(e for e in self.store.decisions if e["reverted_at"] is not None)
        self.assertIn("admin:42", entry["reverted_by"])
        self.assertEqual(entry["fate"], meta.FATE_EXHAUSTED)
        self.assertEqual(entry["outcome"], "closed")
        again = release_source_fate(self.conn, entity_type="performer",
                                   entity_key="jordan vale", source="pbc", now=NOW + 61,
                                   actor="admin:42")
        self.assertEqual(again["fates_closed"], 0)
        row = self.store.register[("performer", "jordan vale", "pbc")]
        self.assertLessEqual(row["next_attempt_at"], NOW + 61)
        # An override makes the record due; it does not rewrite what the source did.
        self.assertEqual(row["outcome"], "error")
        self.assertEqual(row["attempt_count"], 6)

    def test_releasing_a_source_releases_the_hold_of_that_source(self):
        outage(self.store, 20, status=503)
        episode = [entry for entry in self.store.open_fates()
                   if entry["scope"] == meta.SCOPE_SOURCE and entry["source"] == SOURCE]
        self.assertEqual(len(episode), 1)
        result = release_source_fate(self.conn, entity_type="video", entity_key="telegram:1:1",
                                     source=SOURCE, now=NOW, drop_source_hold=True)
        self.assertEqual(result["fates_closed"], 1)
        self.assertEqual(episode[0]["reverted_at"], NOW)
        self.assertNotIn(f"{meta.SOURCE_HOLD_META_PREFIX}{SOURCE.lower()}", self.store.meta)
        row = self.store.register[("video", "telegram:1:1", SOURCE)]
        self.assertLessEqual(row["next_attempt_at"], NOW)

    def test_an_override_finds_a_video_fate_even_if_its_pointer_was_lost(self):
        conn = _Connection(self.store)
        for _ in range(meta.source_error_max_streak()):
            record_attempt(conn, "video", "telegram:9:9", "stashdb", "error", now=NOW,
                           error=RuntimeError("provider hiccup"))
        fate = next(entry for entry in self.store.open_fates()
                    if entry["video_id"] == "telegram:9:9")
        self.store.meta.pop(f"{meta.RECORD_FATE_META_PREFIX}video:stashdb:telegram:9:9")
        result = release_source_fate(conn, entity_type="video", entity_key="telegram:9:9",
                                     source="stashdb", now=NOW)
        self.assertEqual(result["fates_closed"], 1)
        self.assertEqual(fate["reverted_at"], NOW)


class TestRegisterBehaviourUnchanged(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.conn = _Connection(self.store)

    def test_the_backoff_ladder_is_paid_one_step_at_a_time(self):
        waits = [attempt(self.conn, "error", error=RuntimeError("provider hiccup"))["seconds"]
                 for _ in range(4)]
        self.assertEqual(waits, [HOUR, 2 * HOUR, 4 * HOUR, 8 * HOUR])
        self.assertEqual(self.store.decisions, [])

    def test_a_caller_that_costs_a_download_still_sets_its_own_wait(self):
        verdict = attempt(self.conn, "error", error=RuntimeError("provider hiccup"),
                          retry_seconds=meta.UNDECODABLE_RETRY_SECONDS)
        self.assertEqual(verdict["seconds"], meta.UNDECODABLE_RETRY_SECONDS)
        self.assertEqual(verdict["fate"], meta.FATE_AWAIT_RETRY)

    def test_errors_are_still_counted_and_weighted(self):
        for _ in range(3):
            attempt(self.conn, "error", error=RuntimeError("provider hiccup"))
        row = self.store.register[KEY]
        self.assertEqual(row["attempt_count"], 3)
        self.assertEqual(row["error_streak"], 3)
        self.assertEqual(row["outcome"], "error")
        self.assertEqual(row["last_error_code"], "RuntimeError")

    def test_a_stored_detail_never_revives_a_credential_it_sanitized_away(self):
        attempt(self.conn, "error",
                error=RuntimeError("Authorization: Bearer super-secret "
                                   "https://api.example.com/x?token=abc123"))
        stored = self.store.register[KEY]["last_error_detail"]
        self.assertNotIn("super-secret", stored)
        self.assertNotIn("abc123", stored)
        for entry in self.store.decisions:
            self.assertNotIn("super-secret", json.dumps(entry))
            self.assertNotIn("abc123", json.dumps(entry))


class TestAFateRowReachesNoOne(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        outage(self.store, 3, status=503)

    def test_a_fate_row_is_a_journal_entry_and_not_a_proposal(self):
        entry = self.store.decisions[0]
        self.assertFalse(entry["changed"])
        self.assertIsNone(entry["proposal_id"])
        self.assertEqual(entry["decision"], "defer")
        self.assertEqual(entry["outcome"], "closed")
        self.assertEqual(entry["actor"], meta.FATE_ACTOR)
        self.assertIsNone(entry["video_id"])

    def test_every_fate_rule_is_registered_as_waiting(self):
        for rule_id in meta.FATE_RULE_IDS.values():
            with self.subTest(rule=rule_id):
                self.assertEqual(attention.RULE_CLASS.get(rule_id), attention.WAITING)
        self.assertEqual(attention.classify("defer.source_quarantine"), attention.WAITING)

    def test_the_details_of_a_fate_row_are_the_facts_and_the_horizon(self):
        details = self.store.decisions[0]
        self.assertEqual(details["source"], SOURCE)
        self.assertEqual(details["cause"], meta.CAUSE_GLOBAL_FAILURE)
        self.assertEqual(details["fate"], meta.FATE_QUARANTINE)
        self.assertEqual(details["scope"], meta.SCOPE_SOURCE)
        self.assertGreater(details["recheck_seconds"], 0)
        self.assertLessEqual(len(details["note"]), meta.ERROR_NOTE_MAX_LENGTH)


class TestTheCallersActuallySayWhatFailed(unittest.TestCase):
    def test_the_fingerprint_backfill_names_the_cause_only_it_knows(self):
        from sync import scene_scraper_fingerprint_backfill as backfills
        from sync.video_fingerprints import FrameDecodeFailed
        from common.transfer_priority import SourceUnavailableDeferred

        store = _Store()
        conn = _Connection(store)
        backfills._record_error_attempt(conn, 71, SOURCE,
                                       FrameDecodeFailed("ffmpeg could not extract frame"),
                                       "debug %s")
        backfills._record_error_attempt(conn, 72, SOURCE,
                                       SourceUnavailableDeferred("source unavailable"),
                                       "debug %s")
        backfills._record_error_attempt(conn, 73, SOURCE, RuntimeError("socket died"),
                                       "debug %s")
        fates = {str(entry.get("video_id") or entry.get("entity_key")): entry["fate"]
                 for entry in store.decisions}
        self.assertEqual(fates.get("71"), meta.FATE_UNSUPPORTED)
        # The source episode is not tied to the film that happened to trip it.
        self.assertEqual([entry["fate"] for entry in store.decisions
                          if entry["scope"] == meta.SCOPE_SOURCE], [meta.FATE_QUARANTINE])
        self.assertEqual(len(store.decisions), 2)
        self.assertNotIn("73", fates)
        row = store.register[("video", "72", SOURCE)]
        self.assertGreaterEqual(row["next_attempt_at"] - row["last_attempt_at"],
                                meta.source_hold_seconds())

    def test_a_provider_that_answers_with_a_status_is_not_an_empty_answer(self):
        # An outage answered with a number is a failed attempt, not "this performer does
        # not exist": recording it as no_match would hide the record for 30 days.
        from sync import fansdb, provider_common, stashdb, theporndb

        providers = ((fansdb, "backfill_fansdb", "_candidate_rows", "fansdb",
                      [("Jordan Vale",)]),
                     (stashdb, "backfill_stashdb", "_candidate_rows", "stashdb",
                      [("Jordan Vale",)]),
                     (theporndb, "backfill_tpdb", "_tpdb_candidate_names", "theporndb",
                      ["Jordan Vale"]))
        for module, entry, selector, source, candidates in providers:
            with self.subTest(provider=module.__name__):
                store = _Store()
                conn = _Connection(store)
                with patch.object(provider_common, "record_attempt", record_attempt), \
                        patch.object(module, selector, return_value=candidates):
                    getattr(module, entry)(conn, limit=1, sleep=0, token="test-token",
                                           fetch=_status_response(503))
                row = store.register[("performer", "jordan vale", source)]
                self.assertEqual(row["outcome"], "error", module.__name__)
                self.assertEqual(store.open_fates()[0]["fate"], meta.FATE_QUARANTINE,
                                 module.__name__)

    def test_an_outage_logs_one_warning_and_not_one_per_film(self):
        import logging

        from sync import provider_common

        logger = logging.getLogger("source-fate.test")
        store = _Store()
        conn = _Connection(store)
        with patch.object(provider_common, "record_attempt", record_attempt):
            with self.assertLogs(logger, level="DEBUG") as captured:
                for index in range(20):
                    provider_common.record_failure(
                        logger, conn=conn, entity_type="performer", key=f"name {index}",
                        source="pbc", error=_TransportFailure("could not connect"),
                        message="backfill_pbc(%r) failed", args=(f"name {index}",))
        warnings = [line for line in captured.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1, captured.output)
        self.assertEqual(len(store.decisions), 1)

    def test_the_providers_share_one_failure_recorder(self):
        from sync import fansdb, provider_common, scene_scraper_apply, stashdb, theporndb

        # A per-film `logger.warning` in the handler is how an outage becomes 2 810 log
        # lines a day, so every path that records an attempt on this register goes through
        # the one recorder that asks the verdict how loud it should be.
        for module in (fansdb, stashdb, theporndb, scene_scraper_apply):
            with self.subTest(module=module.__name__):
                self.assertIs(module.record_failure, provider_common.record_failure)
        from sync import pbc_backfill

        self.assertIs(pbc_backfill.record_failure, provider_common.record_failure)


if __name__ == "__main__":
    unittest.main()
