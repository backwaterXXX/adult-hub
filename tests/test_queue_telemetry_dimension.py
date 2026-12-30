"""The queue dimension of session telemetry (roadpick38 item 1, P0 diagnostics).

Three claims are held here, in the order the evidence has to be believed:

* the record - a governor snapshot that *names* the groups it is holding back becomes a compact
  ``q1:`` token on the same successful event that already carries ``srv1:``, inside the same
  240-character column, without moving or re-shaping the load token;
* the verdict - a strained session is attributed to ``queue_backpressure`` only when its own
  window names a deferred group, and never when the machine was saturated or the viewer's stream
  was refused, because a yield and a saturated box are two different failures;
* the denominators - the baseline report states the viewer's delivery and prewarm traffic apart,
  so a blended linkage percentage can no longer be quoted as the criterion.

Every fixture is synthetic (RFC 5737 addresses, fictional ids).  The classes marked offline run
under ``testguard`` with only ``playback_session_diagnostics`` staged beside them; the classes that
need ``resolver.usage_stats``, the CLI report, FastAPI or PostgreSQL skip themselves there and run
in GitHub CI.
"""

from __future__ import annotations

import os
import re
import unittest
from unittest.mock import patch

try:  # GitHub CI imports the package; testguard stages the module flat.
    from resolver import playback_session_diagnostics as diag
except ImportError:  # pragma: no cover - depends on how the file is staged
    import playback_session_diagnostics as diag

try:
    from resolver import usage_stats
    from tools import report_playback_measurement as report_tool
except ImportError:  # pragma: no cover - the stdlib-only sandbox
    usage_stats = None
    report_tool = None

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - flat staging has no tests package
    try:
        import pg_helper
    except ImportError:
        pg_helper = None

if pg_helper is not None and pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

needs_project = unittest.skipUnless(
    usage_stats is not None and report_tool is not None,
    "needs the full checkout (GitHub CI)")

#: The vocabulary as released before this dimension existed, pinned so a new cause can only ever
#: be added, never silently rename or drop one the panel and the docs already quote.
LEGACY_ROOT_CAUSES = frozenset({
    "healthy", "source_delay", "server_overload", "network_issue", "decoding_issue", "unknown",
})

#: The published ``srv1:`` shape, copied from the released round-trip contract.
LOAD_TOKEN_RE = re.compile(r" srv1:lvl=[-0-9null.]+,cpu=[-0-9null.]+,mem=[-0-9null.]+,"
                           r"t=[0-9T:.Z+-]+$")

# --- offline fakes ------------------------------------------------------------


def _quality_row(*, session_id="sess-q38", device_id="dev-q38",
                 user_agent="AdultHub-Desktop/0.2", video_id="telegram:-1001:9:d",
                 started=True, first_frame_ms=420, rebuffer_count=2, rebuffer_duration_ms=2_200,
                 retry_count=0, dropped_frames=0, error_category="none",
                 duration_ms=600_000, epoch=1_700_000_000.0):
    # 22 columns matching the SELECT in read_playback_sessions (indices 0..21).
    return [
        "2024-11-14T22:13:20Z", epoch, session_id, device_id, user_agent,
        started, first_frame_ms, rebuffer_count, rebuffer_duration_ms,
        0, None, 0, dropped_frames, retry_count,
        video_id, "desktop", duration_ms, 0, error_category, "standard", 4_000_000, "Sample",
    ]


def _usage_row(*, kind="playback", status=206, start_ms=180, session_id="sess-q38",
               device_id="dev-q38", video_id="telegram:-1001:9:d", detail=None,
               epoch=1_700_000_000.0):
    # 9 columns matching the usage SELECT (indices 0..8).
    return [epoch, kind, video_id, status, 524_288, start_ms, device_id, session_id, detail]


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Answers the two queries read_playback_sessions issues, by table name."""

    def __init__(self, quality_rows, usage_rows):
        self._quality = quality_rows
        self._usage = usage_rows

    def execute(self, sql, *args, **kwargs):
        if "resolver_playback_quality_events" in sql:
            return _FakeResult(self._quality)
        if "resolver_usage_events" in sql:
            return _FakeResult(self._usage)
        raise AssertionError("unexpected query")


def _deferred_playback_event(**over):
    """One viewer row whose event-time snapshot named the groups the governor was holding back."""
    row = {
        "status": 206, "start_ms": 2_100, "bytes_sent": 900_000, "kind": "playback",
        "detail": "hd" + diag.build_event_queue_token(
            {"level": 3, "deferred_groups": ["phash", "face"]})
        + diag.build_event_load_token({"level": 3, "cpu_utilization": 0.42,
                                       "memory_utilization": 0.55}),
    }
    row.update(over)
    return row


def _client_session(**over):
    session = {"started": True, "first_frame_ms": 420, "rebuffer_count": 2, "retry_count": 0,
               "dropped_frames": 0, "error_category": "none"}
    session.update(over)
    return session


# --- the record ---------------------------------------------------------------


class QueueTokenTests(unittest.TestCase):
    def test_named_groups_are_recorded_with_the_level(self):
        token = diag.build_event_queue_token({
            "level": 3, "deferred_groups": ["phash", "face"], "cpu_utilization": 0.4,
            "client_ip": "203.0.113.9", "user_agent": "fictional-secret-ua"})
        parsed = diag.parse_event_queue("hd" + token)
        self.assertEqual(parsed["level"], 3)
        self.assertEqual(parsed["deferred_groups"], ["phash", "face"])
        self.assertLessEqual(len(token), diag._QUEUE_TOKEN_LIMIT)
        # Nothing personal rides along on a persisted event.
        self.assertNotIn("203.0.113.9", token)
        self.assertNotIn("secret", token)

    def test_a_level_without_a_group_is_not_a_queue(self):
        # The level alone says nothing about whose work was held back, so it is not recorded and
        # can never be read back as a queue claim later.
        self.assertEqual(diag.build_event_queue_token({"level": 3, "deferred_groups": []}), "")
        self.assertEqual(diag.build_event_queue_token({"level": 3}), "")
        self.assertEqual(diag.build_event_queue_token(None), "")
        self.assertIsNone(diag.parse_event_queue("deferred_playback_active"))
        self.assertIsNone(diag.parse_event_queue(None))
        legacy = diag.build_event_load_token({"level": 3, "cpu_utilization": 0.9,
                                              "memory_utilization": 0.9})
        self.assertIsNone(diag.parse_event_queue("hd" + legacy))

    def test_group_names_are_bounded_to_a_safe_vocabulary(self):
        token = diag.build_event_queue_token({"level": 2, "deferred_groups": [
            "face", "face", "../../etc/passwd", "X" * 40, "sync", "scan", "prewarm", "probe"]})
        self.assertLessEqual(len(token), diag._QUEUE_TOKEN_LIMIT)
        groups = diag.parse_event_queue(token)["deferred_groups"]
        self.assertLessEqual(len(groups), diag._QUEUE_GROUP_LIMIT)
        for name in groups:
            self.assertTrue(diag._QUEUE_GROUP_RE.match(name), name)
        self.assertNotIn("/", token)

    def test_a_group_list_arriving_as_text_is_understood(self):
        # ``deferred_groups`` is a sorted list on the snapshot; a caller holding a joined string
        # of the same names must record the same token.
        self.assertEqual(diag.build_event_queue_token({"level": 1, "deferred_groups": "phash,face"}),
                         diag.build_event_queue_token({"level": 1,
                                                       "deferred_groups": ["phash", "face"]}))

    def test_the_load_token_still_ends_the_row(self):
        # The released readers pin ``srv1:`` to the end of the detail and to that exact shape;
        # the queue token is written ahead of it and never inside it.
        load = diag.build_event_load_token({"level": 1, "cpu_utilization": 0.4,
                                            "memory_utilization": 0.5},
                                           when="2026-12-30T10:00:00Z")
        detail = "hd" + diag.build_event_queue_token(
            {"level": 1, "deferred_groups": ["phash"]}) + load
        self.assertTrue(LOAD_TOKEN_RE.search(detail), detail)
        self.assertEqual(diag.parse_event_load(detail)["recorded_at"], "2026-12-30T10:00:00Z")
        self.assertEqual(diag.parse_event_queue(detail)["deferred_groups"], ["phash"])


class QueueEvidenceAggregationTests(unittest.TestCase):
    @staticmethod
    def _row(level, groups):
        return {"detail": "x" + diag.build_event_queue_token(
            {"level": level, "deferred_groups": groups})}

    def test_the_worst_level_and_the_union_of_groups_over_the_window(self):
        queue = diag.event_time_server_queue(
            [self._row(1, ["face"]), self._row(3, ["phash"]), self._row(2, ["face"])])
        self.assertEqual(queue["level"], 3)
        self.assertEqual(queue["deferred_groups"], ["face", "phash"])
        # Maxima gathered from different instants own no instant.
        self.assertNotIn("recorded_at", queue)

    def test_an_event_scoped_snapshot_answers_when_nothing_was_persisted(self):
        queue = diag.event_time_server_queue([], {"level": 2, "deferred_groups": ["sync"]})
        self.assertEqual(queue, {"level": 2, "deferred_groups": ["sync"]})

    def test_a_window_that_named_no_group_is_no_queue_evidence(self):
        self.assertIsNone(diag.event_time_server_queue([{"detail": "hd"}, {}], None))
        self.assertIsNone(diag.event_time_server_queue(
            [{"detail": "hd" + diag.build_event_load_token({"level": 3, "cpu_utilization": 0.9,
                                                            "memory_utilization": 0.9})}], None))


# --- the verdict --------------------------------------------------------------


class QueueClassificationTests(unittest.TestCase):
    def test_only_the_queue_cause_was_added_to_the_vocabulary(self):
        self.assertIn("queue_backpressure", diag.VALID_ROOT_CAUSES)
        self.assertEqual(diag.VALID_ROOT_CAUSES - {"queue_backpressure"}, LEGACY_ROOT_CAUSES)

    def test_a_deferred_window_reports_the_level_and_the_group(self):
        events = [_deferred_playback_event(),
                  {"status": 425, "start_ms": 0, "bytes_sent": 0, "kind": "prewarm",
                   "detail": "source_unavailable"}]
        cause, reason = diag.classify_session_root_cause(_client_session(), events)
        self.assertEqual(cause, "queue_backpressure")
        self.assertIn("level 3", reason)
        self.assertIn("phash", reason)
        self.assertIn("face", reason)

    def test_a_level_without_a_group_stays_server_overload(self):
        # Released behaviour: a load token alone is an overload verdict, never a queue story.
        load = diag.build_event_load_token({"level": 3, "cpu_utilization": 0.4,
                                            "memory_utilization": 0.4})
        cause, reason = diag.classify_session_root_cause(
            _client_session(), [{"status": 206, "start_ms": 1_800, "kind": "playback",
                                 "detail": "hd" + load}])
        self.assertEqual(cause, "server_overload")
        self.assertNotIn("deferred", reason)

    def test_saturation_outranks_a_named_yield(self):
        saturated = diag.build_event_load_token({"level": 3, "cpu_utilization": 0.95,
                                                 "memory_utilization": 0.91})
        events = [_deferred_playback_event(),
                  {"status": 206, "start_ms": 400, "kind": "playback", "detail": "hd" + saturated}]
        cause, _ = diag.classify_session_root_cause(_client_session(), events)
        self.assertEqual(cause, "server_overload")

    def test_the_viewers_own_refusal_outranks_a_named_yield(self):
        events = [_deferred_playback_event(),
                  {"status": 425, "start_ms": 0, "kind": "playback",
                   "detail": "deferred_playback_active"}]
        cause, _ = diag.classify_session_root_cause(_client_session(), events)
        self.assertEqual(cause, "server_overload")

    def test_a_prewarm_refusal_is_not_this_viewers_overload(self):
        # The blended reading of both kinds is what made background yielding look like a failed
        # session; without event-time governor state for this stream the window stays unexplained.
        events = [{"status": 425, "start_ms": 0, "kind": "prewarm",
                   "detail": "deferred_playback_active"},
                  {"status": 206, "start_ms": 300, "kind": "playback", "detail": None}]
        cause, reason = diag.classify_session_root_cause(_client_session(), events)
        self.assertEqual(cause, "unknown")
        self.assertNotEqual(cause, "server_overload")
        self.assertIn("Background", reason)

    def test_an_unlabelled_row_still_counts_as_the_viewers_own(self):
        # Legacy usage rows state no kind; they must not lose the attribution they already had.
        self.assertTrue(diag.event_is_viewer_delivery({"status": 425, "detail": None}))
        self.assertFalse(diag.event_is_viewer_delivery({"kind": "prewarm", "status": 425}))
        cause, _ = diag.classify_session_root_cause(
            _client_session(), [{"status": 425, "start_ms": 0, "detail": None}])
        self.assertEqual(cause, "server_overload")

    def test_a_yield_alone_never_blames_a_clean_session(self):
        # No rebuffer, no retry, a fast server and a named group held back: the viewer was fine.
        events = [_deferred_playback_event(start_ms=200),
                  {"status": 425, "start_ms": 0, "kind": "prewarm",
                   "detail": "source_unavailable"}]
        session = _client_session(rebuffer_count=0, rebuffer_duration_ms=0, first_frame_ms=300)
        cause, _ = diag.classify_session_root_cause(session, events)
        self.assertEqual(cause, "healthy")

    def test_a_decoder_fault_outranks_the_queue(self):
        cause, _ = diag.classify_session_root_cause(
            _client_session(error_category="decoder"), [_deferred_playback_event()])
        self.assertEqual(cause, "decoding_issue")

    def test_no_evidence_at_all_still_says_unknown(self):
        cause, _ = diag.classify_session_root_cause(_client_session(started=False), [])
        self.assertEqual(cause, "unknown")

    def test_no_cause_outside_the_vocabulary_is_ever_returned(self):
        windows = (
            [_deferred_playback_event()],
            [{"status": 502, "start_ms": 3_000, "kind": "playback", "detail": None}],
            [{"status": 499, "start_ms": 200, "kind": "playback", "detail": None}],
            [],
        )
        sessions = (_client_session(), _client_session(started=False),
                    _client_session(rebuffer_count=0, retry_count=2, first_frame_ms=None))
        for events in windows:
            for session in sessions:
                cause, reason = diag.classify_session_root_cause(session, events)
                self.assertIn(cause, diag.VALID_ROOT_CAUSES, f"{cause} for {events}")
                self.assertTrue(reason)


# --- the session read ---------------------------------------------------------


class SessionQueueReadTests(unittest.TestCase):
    def _read(self, usage_rows, live=None, **kwargs):
        snapshot = live if live is not None else {"level": 0, "cpu_utilization": 0.1}
        with patch.object(diag, "_current_server_snapshot", return_value=snapshot):
            payload = diag.read_playback_sessions(
                _FakeConn([_quality_row()], usage_rows), limit=25, offset=0, **kwargs)
        return payload

    def test_the_queue_and_the_two_counts_are_published_per_session(self):
        rows = [_usage_row(detail=_deferred_playback_event()["detail"]),
                _usage_row(kind="prewarm", status=425, start_ms=0,
                           detail="deferred_playback_active"),
                _usage_row(start_ms=260)]
        session = self._read(rows)["sessions"][0]
        self.assertEqual(session["root_cause"], "queue_backpressure")
        self.assertEqual(session["server_queue_at_event"]["level"], 3)
        self.assertEqual(session["server_queue_at_event"]["deferred_groups"], ["face", "phash"])
        self.assertEqual(session["server_events_count"], 3)
        self.assertEqual(session["server_events_viewer"], 2)
        self.assertEqual(session["server_events_prewarm"], 1)
        # The load record keeps its own published shape beside the new one.
        self.assertEqual(session["server_load_at_event"]["level"], 3)
        self.assertIsNotNone(session["server_load_at_event"]["recorded_at"])

    def test_the_queue_verdict_ignores_whatever_the_governor_says_at_read_time(self):
        rows = [_usage_row(detail=_deferred_playback_event()["detail"])]
        lives = ({"level": 0, "cpu_utilization": 0.05, "memory_utilization": 0.05,
                  "deferred_groups": []},
                 {"level": 3, "cpu_utilization": 0.99, "memory_utilization": 0.99,
                  "deferred_groups": ["face", "phash", "sync", "scan"]})
        verdicts = {(
            payload["sessions"][0]["root_cause"],
            payload["sessions"][0]["server_queue_at_event"]["level"],
            tuple(payload["sessions"][0]["server_queue_at_event"]["deferred_groups"]))
            for payload in (self._read(rows, live=live) for live in lives)}
        self.assertEqual(verdicts, {("queue_backpressure", 3, ("face", "phash"))},
                         f"read-time state leaked in: {verdicts}")

    def test_the_new_cause_is_filterable_and_counted(self):
        rows = [_usage_row(detail=_deferred_playback_event()["detail"])]
        payload = self._read(rows)
        self.assertEqual(payload["summary"]["cause_counts"]["queue_backpressure"], 1)
        self.assertEqual(payload["sessions"][0]["root_cause"], "queue_backpressure")
        self.assertEqual(self._read(rows, root_cause="queue_backpressure")["total"], 1)
        self.assertEqual(self._read(rows, root_cause="server_overload")["total"], 0)
        # An unknown filter still answers, as it did before: the panel keeps its contract.
        self.assertEqual(self._read(rows, root_cause="not_a_cause")["total"], 1)

    def test_a_legacy_row_publishes_no_queue_and_invents_no_cause(self):
        session = self._read([_usage_row(detail="range_repeat:2")])["sessions"][0]
        self.assertIsNone(session["server_queue_at_event"])
        self.assertNotEqual(session["root_cause"], "queue_backpressure")
        self.assertEqual(session["server_events_viewer"], 1)
        self.assertEqual(session["server_events_prewarm"], 0)

    def test_the_prewarm_only_window_is_not_reported_as_an_overload(self):
        session = self._read([
            _usage_row(kind="prewarm", status=425, start_ms=0,
                       detail="deferred_playback_active"),
            _usage_row(status=206, start_ms=300)])["sessions"][0]
        self.assertEqual(session["server_events_prewarm"], 1)
        self.assertEqual(session["server_events_viewer"], 1)
        self.assertNotEqual(session["root_cause"], "server_overload")
        self.assertIsNone(session["server_queue_at_event"])


# --- the write path -----------------------------------------------------------


class _StubGovernor:
    def __init__(self, snapshot, error=None):
        self._snapshot = dict(snapshot)
        self.error = error
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return dict(self._snapshot)


@needs_project
class EventQueueWritePathTests(unittest.TestCase):
    YIELDING = {"level": 3, "cpu_utilization": 0.42, "memory_utilization": 0.55,
                "deferred_groups": ["phash", "face"]}
    SILENT = {"level": 2, "cpu_utilization": 0.9, "memory_utilization": 0.8,
              "deferred_groups": []}

    def _annotate(self, snapshot, *, detail="hd", status=206, kind=None):
        from common import adaptive_throttle

        governor = _StubGovernor(snapshot)
        with patch.object(adaptive_throttle, "get_default_governor", lambda: governor):
            out = usage_stats._event_load_detail(
                kind or usage_stats.KIND_PLAYBACK, status, detail)
        return out, governor

    def test_the_queue_token_lands_before_the_load_token_inside_the_column(self):
        out, governor = self._annotate(self.YIELDING)
        self.assertEqual(governor.calls, 1)  # still one snapshot per event
        self.assertIn(diag._EVENT_QUEUE_MARKER, out)
        self.assertLess(out.index(diag._EVENT_QUEUE_MARKER), out.index(diag._EVENT_LOAD_MARKER))
        self.assertLessEqual(len(out), usage_stats._DETAIL_COLUMN_LIMIT)
        self.assertEqual(diag.parse_event_queue(out)["deferred_groups"], ["phash", "face"])
        self.assertTrue(LOAD_TOKEN_RE.search(out), out)

    def test_a_governor_without_groups_writes_exactly_what_it_wrote_before(self):
        # Byte-identical to the released row: the load token is the whole record, appended to an
        # untouched base.  The stamp is pinned because the real builder reads the clock.
        fixed = " srv1:lvl=2,cpu=0.9,mem=0.8,t=2026-12-30T00:00:00Z"
        with patch.object(diag, "build_event_load_token", lambda _snapshot: fixed):
            out, _ = self._annotate(self.SILENT, detail="alt_1")
        self.assertEqual(out, "alt_1" + fixed)
        self.assertNotIn(diag._EVENT_QUEUE_MARKER, out)

    def test_a_long_detail_keeps_the_load_timestamp(self):
        out, _ = self._annotate(self.YIELDING, detail="x" * 230)
        self.assertLessEqual(len(out), usage_stats._DETAIL_COLUMN_LIMIT)
        self.assertTrue(LOAD_TOKEN_RE.search(out), out[-80:])
        self.assertIsNotNone(diag.parse_event_load(out)["recorded_at"])
        self.assertEqual(diag.parse_event_queue(out)["deferred_groups"], ["phash", "face"])

    def test_the_two_tokens_together_still_leave_room_in_the_column(self):
        # The widest legal pair of tokens, so a long free-text reason is trimmed instead of the
        # record being truncated away.
        load = diag.build_event_load_token(
            {"level": 3, "cpu_utilization": 0.999, "memory_utilization": 0.999},
            when="2026-12-30T10:00:00.123456+00:00")
        queue = diag.build_event_queue_token(
            {"level": 3, "deferred_groups": ["abcdefghij123456", "klmnopqrst123456",
                                             "face", "phash"]})
        self.assertLessEqual(len(queue), diag._QUEUE_TOKEN_LIMIT)
        self.assertLessEqual(len(load) + len(queue), usage_stats._DETAIL_COLUMN_LIMIT)

    def test_an_already_annotated_row_is_not_sampled_again(self):
        first, _ = self._annotate(self.YIELDING)
        again, governor = self._annotate(self.SILENT, detail=first)
        self.assertEqual(again, first)
        self.assertEqual(governor.calls, 0)

    def test_error_rows_and_other_kinds_are_left_verbatim(self):
        for status in (400, 425, 499, 502, 503):
            out, governor = self._annotate(self.YIELDING, status=status,
                                           detail="deferred_playback_active")
            self.assertEqual(out, "deferred_playback_active")
            self.assertEqual(governor.calls, 0)
        out, governor = self._annotate(self.YIELDING, kind=usage_stats.KIND_SCAN,
                                       detail="scan pass")
        self.assertEqual(out, "scan pass")
        self.assertEqual(governor.calls, 0)

    def test_a_broken_governor_never_breaks_the_event(self):
        from common import adaptive_throttle

        governor = _StubGovernor(self.YIELDING, error=RuntimeError("boom"))
        with patch.object(adaptive_throttle, "get_default_governor", lambda: governor):
            self.assertEqual(usage_stats._event_load_detail(
                usage_stats.KIND_PLAYBACK, 206, "hd"), "hd")


# --- the baseline report ------------------------------------------------------


class _CountingConn:
    def __init__(self):
        self.sql = []
        self.rolled_back = 0
        self.closed = 0

    def execute(self, sql, params=None):
        self.sql.append(" ".join(str(sql).split()))
        return self

    def fetchone(self):
        return ("on",)

    def fetchall(self):
        return []

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed += 1


class _StubDb:
    """Stands in for ``common.db`` so no socket is ever opened by the report tests."""

    def __init__(self, conn):
        self.conn = conn

    def connect(self, url=None, **_kwargs):
        return self.conn

#: The manual baseline cut, as ``cancel-result.md`` §5 recorded it: 159 of 178 rows stated a
#: session id, and those 178 rows were really 161 playback + 17 prewarm.
BASELINE_KINDS = {
    "playback": {"events": 161, "bytes": 1_073_741_824, "session_id_stated": 159,
                 "session_id_coverage": 0.9876, "overload_requests": 0, "cancelled_requests": 0},
    "prewarm": {"events": 17, "bytes": 73_400_320, "session_id_stated": 0,
                "session_id_coverage": 0.0, "overload_requests": 17, "cancelled_requests": 0},
}


@needs_project
class PlaybackVersusPrewarmTests(unittest.TestCase):
    def _view(self, kinds):
        return report_tool.playback_prewarm_view({"background": {"kinds": kinds}})

    def test_the_blended_figure_stops_being_the_criterion(self):
        # The spurious interval 88.2-98.8 % becomes two exact numbers plus a labelled artefact.
        view = self._view(BASELINE_KINDS)
        self.assertEqual(view["kinds"]["playback"]["session_id_coverage"], 0.9876)
        self.assertEqual(view["kinds"]["playback"]["events"], 161)
        self.assertEqual(view["kinds"]["prewarm"]["events"], 17)
        self.assertEqual(view["kinds"]["prewarm"]["session_id_coverage"], 0.0)
        self.assertEqual(view["blended"]["events"], 178)
        self.assertEqual(view["blended"]["session_id_coverage"], 0.8933)
        self.assertFalse(view["blended"]["usable_as_criterion"])
        self.assertTrue(view["blended"]["why"])
        self.assertNotEqual(view["kinds"]["playback"]["session_id_coverage"],
                           view["blended"]["session_id_coverage"])
        self.assertGreaterEqual(view["kinds"]["playback"]["session_id_coverage"], 0.90)

    def test_the_kinds_that_matter_are_named_by_the_tool_not_invented(self):
        self.assertEqual(report_tool._LINKAGE_KINDS, ("playback", "prewarm"))
        self.assertEqual(
            set(self._view({"scan": {"events": 12, "bytes": 4_000_000}})["kinds"]),
            set(report_tool._LINKAGE_KINDS))

    def test_a_kind_the_window_did_not_serve_states_no_number(self):
        view = self._view({"playback": dict(BASELINE_KINDS["playback"])})
        self.assertEqual(view["kinds"]["prewarm"]["events"], 0)
        self.assertIsNone(view["kinds"]["prewarm"]["session_id_coverage"])
        self.assertEqual(view["blended"]["events"], 161)

    def test_the_queue_dimension_is_not_claimed_from_this_report(self):
        # The report reads no detail column, so it must say so instead of implying a queue story.
        from resolver import playback_measurement as measure

        self.assertNotIn("detail", measure.USAGE_COLUMNS)
        view = self._view(BASELINE_KINDS)
        self.assertFalse(view["queue_dimension"]["measured_here"])
        self.assertIn("server_queue_at_event", view["queue_dimension"]["where"])

    def test_the_view_is_folded_from_the_read_itself_not_from_a_second_statement(self):
        from resolver import playback_measurement as measure

        conn = _CountingConn()
        canned = {"ok": True, "background": {"kinds": BASELINE_KINDS}}
        with patch.object(report_tool, "db", _StubDb(conn)), \
                patch.object(measure, "read_measurement_report", lambda *_a, **_k: canned):
            report = report_tool.build("postgresql://fictional@127.0.0.1:1/fictional",
                                       window_start=None, window_end=None, cutover=None,
                                       hours=24, limit=measure.FETCH_LIMIT,
                                       statement_timeout_ms=5000)
        # begin + two SET + one SHOW: the split added no read of any table.
        self.assertEqual(len(conn.sql), 4)
        self.assertEqual(report["read_only"]["statements"], 4)
        self.assertEqual(conn.rolled_back, 1)
        self.assertEqual(conn.closed, 1)
        self.assertEqual(report["playback_vs_prewarm"]["kinds"]["prewarm"]["events"], 17)

    def test_the_new_block_stays_outside_the_hashed_body(self):
        # ``--expect-sha`` compares a frozen window across re-reads and the hash is taken inside
        # the reader, so a block appended after it must not move it.
        from resolver import playback_measurement as measure

        body = {"ok": True, "background": {"kinds": BASELINE_KINDS}}
        digest = measure.content_sha256(body)
        conn = _CountingConn()
        with patch.object(report_tool, "db", _StubDb(conn)), \
                patch.object(measure, "read_measurement_report",
                             lambda *_a, **_k: dict(body, content_sha256=digest)):
            report = report_tool.build("postgresql://fictional@127.0.0.1:1/fictional",
                                       window_start=None, window_end=None, cutover=None,
                                       hours=24, limit=measure.FETCH_LIMIT,
                                       statement_timeout_ms=5000)
        self.assertEqual(report["content_sha256"], digest)
        hashed = {key: value for key, value in report.items()
                  if key not in ("content_sha256", "read_only", "playback_vs_prewarm")}
        self.assertEqual(measure.content_sha256(hashed), digest)

    def test_the_report_still_carries_no_raw_identifier(self):
        report = {"playback_vs_prewarm": self._view(BASELINE_KINDS),
                  "background": {"kinds": BASELINE_KINDS}}
        report_tool.assert_no_identifiers(report)


# --- the released contracts, unchanged ---------------------------------------


@needs_project
class ReleasedContractsUntouchedTests(unittest.TestCase):
    def test_the_sessions_route_is_still_the_only_one_and_its_path_is_stable(self):
        from resolver import admin_v2_playback_sessions as module

        class _Admin:
            HUB_DB_URL = "postgresql://test@invalid/unused"

            def _admin_blocked(self, _request):
                return False

            @staticmethod
            def JSONResponse(content, status_code=200):
                from fastapi.responses import JSONResponse
                return JSONResponse(content=content, status_code=status_code)

        router = module.build_router(_Admin())
        self.assertEqual([route.path for route in router.routes], ["/api/v2/playback/sessions"])

    def test_the_load_marker_and_its_budget_are_unchanged(self):
        self.assertEqual(diag._EVENT_LOAD_MARKER, " srv1:")
        self.assertEqual(usage_stats._DETAIL_COLUMN_LIMIT, 240)
        self.assertEqual(diag.build_event_load_token(
            {"level": 2, "cpu_utilization": 0.91, "memory_utilization": 0.66},
            when="2026-12-27T08:00:00Z"),
            " srv1:lvl=2,cpu=0.91,mem=0.66,t=2026-12-27T08:00:00Z")

    def test_the_session_read_still_selects_only_the_viewers_kinds(self):
        # ``read_playback_sessions`` keeps its single bounded usage read over both kinds, which is
        # what lets the viewer/prewarm split be counted rather than assumed.
        conn = _FakeConn([], [])
        seen = []
        original = conn.execute

        def _spy(sql, *args, **kwargs):
            seen.append(sql)
            return original(sql, *args, **kwargs)

        conn.execute = _spy
        with patch.object(diag, "_current_server_snapshot", return_value={"level": 0}):
            diag.read_playback_sessions(conn, limit=25, offset=0)
        usage_sql = [sql for sql in seen if "resolver_usage_events" in sql]
        self.assertEqual(len(usage_sql), 1)
        self.assertIn("kind IN ('playback', 'prewarm')", usage_sql[0])
        self.assertIn("detail", usage_sql[0])


# --- PostgreSQL: the token survives the real column ---------------------------

_PG_BASE = pg_helper.PgTestCase if pg_helper is not None else unittest.TestCase


@unittest.skipUnless(pg_helper is not None and pg_helper.TEST_URL,
                     "needs the isolated PostgreSQL (GitHub CI)")
class QueueRecordPgTests(_PG_BASE):
    """Production write path -> production read path, on one fictional session."""

    VIDEO = "telegram:-1002003004005:7777:queue38-fictional"
    SESSION = "sess-queue38-a"
    DEVICE = "device-queue38-fake"
    IP = "203.0.113.88"  # RFC 5737 documentation range
    UA = "AdultHubFakeClient/9.9.9 fictional-203.0.113.88"
    YIELDING = {"level": 3, "cpu_utilization": 0.44, "memory_utilization": 0.51,
                "deferred_groups": ["phash", "face"]}
    IDLE = {"level": 0, "cpu_utilization": 0.05, "memory_utilization": 0.06,
            "deferred_groups": []}

    def _write(self, snapshot, *, kind=None, status=206, detail="hd", session=SESSION,
               start_ms=180):
        from common import adaptive_throttle

        governor = _StubGovernor(snapshot)
        with patch.object(adaptive_throttle, "get_default_governor", lambda: governor):
            usage_stats.record_usage_event(
                kind or usage_stats.KIND_PLAYBACK, self.VIDEO, status, client_ip=self.IP,
                user_agent=self.UA, bytes_sent=1_048_576, detail=detail, device_id=self.DEVICE,
                start_ms=start_ms, playback_session_id=session)
        return governor

    def _report_quality(self, **over):
        usage_stats.record_playback_quality_event(
            self.conn, session_id=self.SESSION, device_id=self.DEVICE, client_ip=self.IP,
            user_agent=self.UA, started=True, first_frame_ms=420, rebuffer_count=3,
            rebuffer_duration_ms=9_000, seek_resume_count=1, seek_resume_avg_ms=900,
            seek_instant_count=0, dropped_frames=0, retry_count=0, video_id=self.VIDEO,
            client_platform="desktop", playback_duration_ms=600_000, post_cancel_bytes=None,
            error_category=None, buffer_profile="standard", bitrate_bps=4_000_000, **over)
        self.conn.commit()

    def _read(self, live):
        with patch.object(diag, "_current_server_snapshot", return_value=live):
            return diag.read_playback_sessions(self.conn, limit=25, offset=0)

    def _sessions(self):
        rows = self.conn.execute(
            "SELECT detail, length(coalesce(detail, '')) FROM resolver_usage_events "
            "WHERE playback_session_id = %s ORDER BY id", (self.SESSION,)).fetchall()
        return rows

    def test_a_named_defer_lands_in_the_column_and_reads_back_as_queue_backpressure(self):
        self._write(self.YIELDING, start_ms=2_100)
        stored = self._sessions()
        self.assertEqual(len(stored), 1)
        detail, length = stored[0][0], stored[0][1]
        self.assertIn(diag._EVENT_QUEUE_MARKER, detail)
        self.assertLessEqual(length, 240)
        self.assertTrue(LOAD_TOKEN_RE.search(detail), detail)
        self.assertEqual(diag.parse_event_queue(detail)["deferred_groups"], ["phash", "face"])
        self._report_quality()
        session = self._read(self.IDLE)["sessions"][0]
        self.assertEqual(session["root_cause"], "queue_backpressure")
        self.assertIn("level 3", session["root_cause_reason"])
        self.assertEqual(session["server_queue_at_event"]["deferred_groups"], ["face", "phash"])

    def test_an_idle_governor_records_no_queue_and_blames_no_one(self):
        self._write(self.IDLE, start_ms=2_100)
        self.assertNotIn(diag._EVENT_QUEUE_MARKER, self._sessions()[0][0])
        self._report_quality()
        busy = self._read({"level": 3, "cpu_utilization": 0.99, "memory_utilization": 0.98,
                           "deferred_groups": ["phash", "face"]})["sessions"][0]
        self.assertIsNone(busy["server_queue_at_event"])
        self.assertNotEqual(busy["root_cause"], "queue_backpressure")
        self.assertNotEqual(busy["root_cause"], "server_overload")

    def test_a_prewarm_refusal_alone_is_not_attributed_to_the_viewer(self):
        self._write(self.IDLE)
        self._write(self.IDLE, kind=usage_stats.KIND_PREWARM, status=425, start_ms=0,
                    detail="deferred_playback_active")
        self._report_quality()
        session = self._read(self.IDLE)["sessions"][0]
        self.assertEqual(session["server_events_prewarm"], 1)
        self.assertEqual(session["server_events_viewer"], 1)
        self.assertNotEqual(session["root_cause"], "server_overload")
        self.assertIsNone(session["server_queue_at_event"])

    def test_the_cause_is_filterable_through_the_real_query(self):
        self._write(self.YIELDING, start_ms=2_100)
        self._report_quality()
        self.assertEqual(
            self._read(self.IDLE)["summary"]["cause_counts"]["queue_backpressure"], 1)
        with patch.object(diag, "_current_server_snapshot", return_value=self.IDLE):
            payload = diag.read_playback_sessions(self.conn, limit=25, offset=0,
                                                 root_cause="queue_backpressure")
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["sessions"][0]["session_id"], self.SESSION)


if __name__ == "__main__":
    unittest.main()
