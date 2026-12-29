"""TV telemetry events against the released resolver (night 29.12 contract check).

The Android TV client ships two wire shapes on one endpoint, and both are still
accepted by ``v0.8.33``:

* the *old* schema - the payload a TV build from ``v0.1.9x``/``v0.1.121-tv`` emits:
  ten keys, no ``metrics_version``, no Stage-4 diagnostics at all;
* the *new* schema - the same ten keys plus ``client_platform``/``video_id``/
  ``playback_duration_ms``/``error_category``/``buffer_profile``/``bitrate_bps``,
  optionally promoted to ``metrics_version: 2`` when the player measured enough to
  be honest about the rest.

Everything asserted here is about what the *server* does with those shapes under
the three conditions a living-room player actually produces: a report that is
delivered late (the set-top had no network when the film ended, or the box was
rebooted and the viewer resumed hours later), a report written twice for one
session (a restart replays the end-of-session path), and a report with the
optional fields simply missing.

The payload literals below are the byte-for-byte key sets the released Kotlin DTOs
produce (``PlaybackQualityReportDto`` / ``PlaybackQualityReportV2Dto`` compiled with
``encodeDefaults = true``, additive fields annotated ``@EncodeDefault(NEVER)``), and
``tv_report_for`` mirrors ``isPlaybackQualityV2Complete`` + both builders so the
matrix covers the states the client can really be in rather than invented ones.
Identifiers, IPs, user agents and numbers are FICTIONAL fixtures: they prove the
code path, not any viewer.
"""

from __future__ import annotations

import os
import unittest

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from common import db
from common.client_auth.service import BoundedValidationError
from resolver import playback_session_diagnostics as diag
from resolver import usage_stats
from resolver.desktop_api import (
    PLAYBACK_QUALITY_METRICS_VERSION,
    _PLAYBACK_QUALITY_METRIC_LIMITS,
    _PROGRESS_INT_LIMITS,
    _playback_quality_diagnostics,
    _reset_playback_progress_throttle,
    _validate_playback_progress_payload,
    _validate_playback_quality_payload,
)
from resolver.playback_session_diagnostics import infer_client_platform

#: The TV's real transport: Retrofit over OkHttp, no custom User-Agent on this route.
TV_USER_AGENT = "okhttp/4.12.0"
TV_DEVICE = "device-fake-tv-1"
#: 36-char lowercase UUID - exactly what `qualitySessionId = UUID.randomUUID()` mints.
SESSION_A = "0a0a0a0a-0a0a-4a0a-8a0a-0a0a0a0a0a0a"
SESSION_B = "1b1b1b1b-1b1b-4b1b-8b1b-1b1b1b1b1b1b"

# ---------------------------------------------------------------------------
# Synthetic wire shapes, as the released clients emit them
# ---------------------------------------------------------------------------

#: v0.1.121-tv: no @EncodeDefault(NEVER) anywhere, `encodeDefaults = true` -> every
#: key is on the wire, including the two latencies that were never measured.
OLD_TV_V1 = {
    "session_id": SESSION_A,
    "started": True,
    "first_frame_ms": None,
    "rebuffer_count": 0,
    "rebuffer_duration_ms": 0,
    "seek_resume_count": 0,
    "seek_resume_avg_ms": None,
    "seek_instant_count": 0,
    "dropped_frames": 0,
    "retry_count": 0,
}

#: v0.1.127-tv end-of-session report when the v2 gate is closed: same ten keys, plus
#: the additive diagnostics that are non-null on a real playback.
NEW_TV_V1 = {
    **OLD_TV_V1,
    "client_platform": "android_tv",
    "video_id": "vid-fake-42",
    "playback_duration_ms": 2_640_000,
    "error_category": "none",
    "buffer_profile": "tv-live",
    "bitrate_bps": 8_000_000,
}


def tv_report_for(
    *,
    first_frame_ms=None,
    has_rendered_first_frame=False,
    dropped_frames_measured=False,
    rebuffer_count=0,
    rebuffer_duration_ms=0,
    seek_resume_count=0,
    seek_resume_avg_ms=None,
    seek_instant_count=0,
    dropped_frames=0,
    retry_count=0,
    buffer_profile=None,
    bitrate_bps=None,
    session_id=SESSION_A,
):
    """Mirror ``buildPlaybackQualityV1``/``V2`` + ``isPlaybackQualityV2Complete``.

    Returns ``(version_sent, payload)`` where ``version_sent`` is 1 when the client
    keeps the historical payload.  ``@EncodeDefault(NEVER)`` means a null field is
    *absent* from the JSON rather than present as ``null``, so the mirrors omit.
    """
    started = first_frame_ms is not None or has_rendered_first_frame
    v1 = {
        "session_id": session_id,
        "started": started,
        "first_frame_ms": first_frame_ms,
        "rebuffer_count": max(0, rebuffer_count),
        "rebuffer_duration_ms": rebuffer_duration_ms,
        "seek_resume_count": max(0, seek_resume_count),
        "seek_resume_avg_ms": seek_resume_avg_ms,
        "seek_instant_count": max(0, seek_instant_count),
        "dropped_frames": max(0, dropped_frames),
        "retry_count": min(1_000, max(0, retry_count)),
    }
    additive = {
        "client_platform": "android_tv",
        "video_id": "vid-fake-42",
        "playback_duration_ms": 2_640_000,
        "error_category": None,
        "buffer_profile": buffer_profile,
        "bitrate_bps": bitrate_bps,
    }
    v1.update({k: v for k, v in additive.items() if v is not None})

    if not (started and dropped_frames_measured):
        return 1, v1

    v2 = {
        "session_id": session_id,
        "started": started,
        "metrics_version": 2,
        "first_frame_ms": first_frame_ms,
        "rebuffer_count": rebuffer_count if started else None,
        "rebuffer_duration_ms": rebuffer_duration_ms if started else None,
        "seek_resume_count": seek_resume_count if started else None,
        "seek_resume_avg_ms": seek_resume_avg_ms if (started and seek_resume_count > 0) else None,
        "seek_instant_count": seek_instant_count if started else None,
        "dropped_frames": dropped_frames if dropped_frames_measured else None,
        "retry_count": min(1_000, max(0, retry_count)),
    }
    v2 = {k: v for k, v in v2.items() if v is not None}
    v2.update({k: v for k, v in additive.items() if v is not None})
    return 2, v2


def write_quality_report(conn, payload, *, device=TV_DEVICE, session_id=None,
                         user_agent=TV_USER_AGENT, client_ip="203.0.113.77"):
    """Write the way the route does: validate the payload, then hand the dict over.

    Returns whether the stored row carries this report - a re-delivery that contradicts
    the session it collides with is refused, and the route still answers ``{"ok": true}``.
    """
    sid, metrics = _validate_playback_quality_payload(payload)
    stored = usage_stats.record_playback_quality_event(
        conn, session_id=session_id or sid, device_id=device,
        client_ip=client_ip, user_agent=user_agent, **metrics)
    conn.commit()
    return stored


# ---------------------------------------------------------------------------
# Shape layer: what the current resolver accepts, and what it refuses
# ---------------------------------------------------------------------------


class TvEventShapeTests(unittest.TestCase):
    """No database: the validators are where old-vs-new schema compatibility lives."""

    def metrics(self, payload):
        return _validate_playback_quality_payload(payload)[1]

    def test_old_tv_payload_without_any_optional_field_is_still_accepted(self):
        session_id, metrics = _validate_playback_quality_payload(OLD_TV_V1)
        self.assertEqual(session_id, SESSION_A)
        self.assertTrue(metrics["started"])
        # Absent counters fall back to the column default, which is the behaviour
        # releases before Stage 4 rely on.
        for name in _PLAYBACK_QUALITY_METRIC_LIMITS:
            if name in ("first_frame_ms", "seek_resume_avg_ms"):
                self.assertIsNone(metrics[name])
            else:
                self.assertEqual(metrics[name], 0, name)
        # Not one Stage-4 key is invented: the writer omits it and the column is NULL.
        for name in ("video_id", "client_platform", "playback_duration_ms",
                     "error_category", "buffer_profile", "bitrate_bps", "post_cancel_bytes"):
            self.assertNotIn(name, metrics, name)

    def test_new_tv_payload_keeps_the_measured_diagnostics(self):
        metrics = self.metrics(NEW_TV_V1)
        self.assertEqual(metrics["client_platform"], "android_tv")
        self.assertEqual(metrics["video_id"], "vid-fake-42")
        self.assertEqual(metrics["playback_duration_ms"], 2_640_000)
        self.assertEqual(metrics["buffer_profile"], "tv-live")
        self.assertEqual(metrics["bitrate_bps"], 8_000_000)
        self.assertEqual(metrics["error_category"], "none")
        # The latency that was never measured stays NULL instead of becoming a zero.
        self.assertIsNone(metrics["first_frame_ms"])

    def test_the_only_difference_between_releases_is_additive_keys(self):
        """An old report and a new one must not disagree on the shared ten keys."""
        old = self.metrics(OLD_TV_V1)
        new = self.metrics({**OLD_TV_V1, "client_platform": "android_tv"})
        for name in _PLAYBACK_QUALITY_METRIC_LIMITS:
            self.assertEqual(old[name], new[name], name)

    def test_every_client_state_that_picks_v2_is_accepted_by_the_server(self):
        """The v2 gate and the v2 validator have to agree, or reports are lost.

        The client sends ``metrics_version: 2`` only when playback started and the
        renderer delivered a dropped-frames sample; the server requires every
        counter to be present in a v2 report.  Each state below is one the released
        player can be in, and the verdict must never be a rejection.
        """
        states = [
            # A full session: every counter observed, live buffer profile reported.
            {"first_frame_ms": 1_400, "has_rendered_first_frame": True,
             "dropped_frames_measured": True, "rebuffer_count": 2,
             "rebuffer_duration_ms": 4_100, "seek_resume_count": 3,
             "seek_resume_avg_ms": 780, "seek_instant_count": 1, "dropped_frames": 17,
             "retry_count": 1, "buffer_profile": "tv-live", "bitrate_bps": 12_000_000},
            # A session that started before this build could observe the first frame.
            {"first_frame_ms": None, "has_rendered_first_frame": True,
             "dropped_frames_measured": True, "seek_resume_count": 0},
            # Seek never used -> the average is unmeasured and must stay absent.
            {"first_frame_ms": 900, "has_rendered_first_frame": False,
             "dropped_frames_measured": True, "seek_resume_count": 0,
             "seek_resume_avg_ms": None},
            # The never-started attempt: the gate is closed, so v1 carries it.
            {"first_frame_ms": None, "has_rendered_first_frame": False,
             "dropped_frames_measured": False, "retry_count": 3},
        ]
        for state in states:
            version, payload = tv_report_for(**state)
            with self.subTest(version=version, **{k: v for k, v in state.items()
                                                  if k in ("first_frame_ms", "dropped_frames_measured",
                                                           "seek_resume_count")}):
                metrics = self.metrics(payload)
                self.assertEqual(metrics["started"], bool(state.get("first_frame_ms") is not None
                                                          or state.get("has_rendered_first_frame")))
                self.assertEqual(metrics["retry_count"], min(1_000, state.get("retry_count", 0)))

    def test_a_v2_report_may_not_leave_out_a_counter(self):
        """The rule the client's gate exists to respect, stated from the server side."""
        _, complete = tv_report_for(first_frame_ms=1_000, has_rendered_first_frame=True,
                                    dropped_frames_measured=True, dropped_frames=5)
        self.metrics(complete)
        for name in _PLAYBACK_QUALITY_METRIC_LIMITS:
            if name in ("first_frame_ms", "seek_resume_avg_ms"):
                continue
            broken = {k: v for k, v in complete.items() if k != name}
            with self.subTest(missing=name):
                with self.assertRaises(BoundedValidationError) as ctx:
                    self.metrics(broken)
                self.assertIn(name, str(ctx.exception))
                self.assertIn("metrics_version 2", str(ctx.exception))
            nulled = dict(complete, **{name: None})
            with self.subTest(null=name):
                with self.assertRaises(BoundedValidationError):
                    self.metrics(nulled)

    def test_a_missing_latency_stays_missing_instead_of_becoming_zero(self):
        metrics = self.metrics(dict(NEW_TV_V1, first_frame_ms=None, seek_resume_avg_ms=None))
        self.assertIsNone(metrics["first_frame_ms"])
        self.assertIsNone(metrics["seek_resume_avg_ms"])
        # The same report with a measured latency keeps it, so NULL really means
        # "not observed" and not "observed as nothing".
        measured = self.metrics(dict(NEW_TV_V1, first_frame_ms=0))
        self.assertEqual(measured["first_frame_ms"], 0)

    def test_a_blank_optional_field_is_dropped_rather_than_stored_as_empty(self):
        out = _playback_quality_diagnostics({
            "video_id": "   ",
            "buffer_profile": "tv-live",
            "client_platform": "  ANDROID_TV ",
            "error_category": "NETWORK",
        })
        self.assertNotIn("video_id", out)
        self.assertEqual(out["client_platform"], "android_tv")
        self.assertEqual(out["error_category"], "network")
        self.assertEqual(out["buffer_profile"], "tv-live")

    def test_an_optional_field_that_is_too_long_is_truncated_not_rejected(self):
        out = _playback_quality_diagnostics({
            "video_id": "v" * 400,
            "buffer_profile": "b" * 90,
        })
        self.assertEqual(len(out["video_id"]), 160)
        self.assertEqual(len(out["buffer_profile"]), 32)

    def test_an_unknown_platform_or_error_category_is_refused_not_stored_as_free_text(self):
        for payload in ({"client_platform": "samsung-tv"}, {"error_category": "bufferb"},
                        {"client_platform": 7}, {"bitrate_bps": "8000000"},
                        {"playback_duration_ms": -1}):
            with self.subTest(**payload):
                with self.assertRaises(BoundedValidationError):
                    _playback_quality_diagnostics(payload)

    def test_a_counter_over_the_contract_ceiling_is_refused_before_insert(self):
        """A lying value must not reach a column that would raise inside the route."""
        for name, maximum in _PLAYBACK_QUALITY_METRIC_LIMITS.items():
            over = max(1, maximum) + 1
            with self.subTest(metric=name):
                with self.assertRaises(BoundedValidationError):
                    self.metrics(dict(OLD_TV_V1, **{name: over}))
        for name, maximum in _PROGRESS_INT_LIMITS.items():
            with self.subTest(sample=name):
                with self.assertRaises(BoundedValidationError):
                    _validate_playback_progress_payload({
                        "metrics_version": 2, "session_id": SESSION_A, "report_seq": 1,
                        "started": True, name: max(1, maximum) + 1,
                    })

    def test_the_advertised_metrics_version_is_the_one_the_validator_implements(self):
        """The TV promotes to v2 only after reading this key from /api/v1/version."""
        self.assertEqual(PLAYBACK_QUALITY_METRICS_VERSION, 2)
        _, payload = tv_report_for(first_frame_ms=1_000, has_rendered_first_frame=True,
                                   dropped_frames_measured=True)
        self.assertEqual(payload["metrics_version"], PLAYBACK_QUALITY_METRICS_VERSION)
        self.metrics(payload)
        with self.assertRaises(BoundedValidationError):
            self.metrics(dict(payload, metrics_version=PLAYBACK_QUALITY_METRICS_VERSION + 1))

    def test_a_version_the_resolver_does_not_know_is_refused_rather_than_guessed(self):
        for version in (0, 1.0, "2", 3, 2 ** 40):
            with self.subTest(metrics_version=version):
                with self.assertRaises(BoundedValidationError):
                    self.metrics(dict(NEW_TV_V1, metrics_version=version))

    def test_a_session_id_the_tv_cannot_produce_is_rejected(self):
        """`UUID.randomUUID()` is 36 lowercase hex chars; anything else is a bug."""
        self.metrics(NEW_TV_V1)
        for session_id in ("", SESSION_A[:15], "tv-session-1", "x" * 65, SESSION_A.upper() + "Z"):
            with self.subTest(session_id=session_id):
                with self.assertRaises(BoundedValidationError):
                    self.metrics(dict(NEW_TV_V1, session_id=session_id))

    def test_an_old_report_and_a_new_one_infer_the_same_platform(self):
        """The optional field is missing on old rows, so UA inference is the fallback."""
        self.assertEqual(infer_client_platform(None, TV_USER_AGENT), "android_tv")
        self.assertEqual(infer_client_platform(None, "ExoPlayer2/1.41"), "android_tv")
        # An explicit tag wins, so the additive field cannot disagree with history.
        self.assertEqual(infer_client_platform("android_tv", "Mozilla/5.0"), "android_tv")
        self.assertEqual(infer_client_platform("ANDROID_TV ", "Mozilla/5.0"), "android_tv")
        # A box that sent nothing identifiable stays honestly unknown.
        self.assertEqual(infer_client_platform(None, None), "unknown")

    def test_a_progress_sample_cannot_be_mistaken_for_an_end_of_session_report(self):
        """The routing guard is the only thing keeping a mid-session sample out of
        the one-row-per-session table, so a misrouted sample must be refused."""
        sample = {
            "report_kind": "progress", "metrics_version": 2, "session_id": SESSION_B,
            "report_seq": 7, "started": True, "client_platform": "android_tv",
            "playback_duration_ms": 600_000, "watched_duration_ms": 590_000,
            "rebuffer_count": 1, "rebuffer_duration_ms": 900, "dropped_frames": 4,
        }
        session_id, seq, values = _validate_playback_progress_payload(sample)
        self.assertEqual((session_id, seq), (SESSION_B, 7))
        # No retry_count / no video_id on a sample: routed to the final-report
        # validator it is refused instead of silently taking the session's only slot.
        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload(dict(sample, report_seq=7))
        self.assertNotIn("video_id", values)
        self.assertNotIn("retry_count", values)

    def test_a_progress_sample_without_a_sequence_number_or_with_a_stalled_pair_is_refused(self):
        base = {"metrics_version": 2, "session_id": SESSION_B, "report_seq": 1, "started": True}
        with self.assertRaises(BoundedValidationError):
            _validate_playback_progress_payload(dict(base, stall_open_ms=1_200))
        with self.assertRaises(BoundedValidationError):
            _validate_playback_progress_payload(dict(base, stall_cause="delivery"))
        with self.assertRaises(BoundedValidationError):
            _validate_playback_progress_payload(dict(base, report_seq=0))
        with self.assertRaises(BoundedValidationError):
            _validate_playback_progress_payload(dict(base, metrics_version=1))
        _validate_playback_progress_payload(dict(base, stall_open_ms=1_200, stall_cause="delivery"))


# ---------------------------------------------------------------------------
# Storage layer: the claims about restart, late delivery and absent fields
# ---------------------------------------------------------------------------


@unittest.skipUnless(pg_helper.TEST_URL, "TEST_DATABASE_URL is not configured")
class TvEventStorageTests(pg_helper.PgTestCase):
    """Real PostgreSQL: dedup, NULL-vs-zero and the retention window are SQL facts."""

    def _write(self, payload, *, device=TV_DEVICE, session_id=None,
               user_agent=TV_USER_AGENT, client_ip="203.0.113.77"):
        return write_quality_report(
            self.conn, payload, device=device, session_id=session_id,
            user_agent=user_agent, client_ip=client_ip)

    _COLUMNS = (
        "started", "first_frame_ms", "rebuffer_count", "rebuffer_duration_ms",
        "seek_resume_count", "seek_resume_avg_ms", "seek_instant_count",
        "dropped_frames", "retry_count", "video_id", "client_platform",
        "playback_duration_ms", "post_cancel_bytes", "error_category",
        "buffer_profile", "bitrate_bps", "client_ip", "user_agent",
    )

    def _row(self, session_id, *, device=TV_DEVICE):
        row = self.conn.execute(
            "SELECT " + ", ".join(self._COLUMNS) + " FROM resolver_playback_quality_events "
            "WHERE device_id = %s AND session_id = %s", (device, session_id)).fetchone()
        return None if row is None else dict(zip(self._COLUMNS, row))

    def test_missing_optional_fields_are_null_never_zero(self):
        self._write(OLD_TV_V1)
        row = self._row(SESSION_A)
        for column in ("video_id", "client_platform", "playback_duration_ms",
                       "error_category", "buffer_profile", "bitrate_bps",
                       "post_cancel_bytes", "first_frame_ms", "seek_resume_avg_ms"):
            self.assertIsNone(row[column], column)
        # The counters really are zeros, which is why an old report cannot tell
        # "no rebuffer happened" from "nobody measured it".
        for column in ("rebuffer_count", "rebuffer_duration_ms", "seek_resume_count",
                       "seek_instant_count", "dropped_frames", "retry_count"):
            self.assertEqual(row[column], 0, column)
        summary, _devices = usage_stats._playback_quality(self.conn)
        self.assertEqual(summary["sessions"], 1)
        self.assertIsNone(summary["first_frame_p50_ms"])

    def test_the_released_table_has_no_axis_but_the_arrival_time(self):
        """Late delivery is invisible to the aggregate by construction.

        One timestamp exists, it defaults to the server clock, and there is no
        session-time column and no `playback_session_id` to re-attach the row to the
        stream requests it describes: a report that arrives a week late can only
        ever be counted in the week it arrived.
        """
        rows = self.conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = %s", ("resolver_playback_quality_events",)).fetchall()
        timed = sorted(r[0] for r in rows if "timestamp" in r[1])
        self.assertEqual(timed, ["ts"])
        self.assertNotIn("playback_session_id", db.table_columns(
            self.conn, "resolver_playback_quality_events"))
        default = self.conn.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'resolver_playback_quality_events' AND column_name = 'ts'"
        ).fetchone()[0]
        self.assertIn("now()", str(default).lower())

    def test_a_restarted_client_reporting_the_same_session_folds_in_the_fuller_numbers(self):
        """A restart replays the end-of-session path; the later report must reach the panel.

        The first report a restarting TV sends is the poor one - it states the session and
        the retries it already made, and nothing it had time to measure.  The released
        writer dropped every report after it, so the real numbers of the finished playback
        were lost while both requests answered ``{"ok": true}``.  The merge is monotone
        instead: a total takes the larger value and never the sum, a fact is filled in only
        where none was stated, and ``started`` is the union of what was observed.
        """
        self.assertTrue(self._write(dict(OLD_TV_V1, started=False, retry_count=2)))
        self.assertTrue(self._write(dict(NEW_TV_V1, rebuffer_count=5, rebuffer_duration_ms=9_000,
                                         dropped_frames=300, first_frame_ms=1_200)))
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM resolver_playback_quality_events "
            "WHERE device_id = %s AND session_id = %s", (TV_DEVICE, SESSION_A)).fetchone()[0]
        self.assertEqual(rows, 1, "one session must stay one row")
        merged = self._row(SESSION_A)
        self.assertTrue(merged["started"], "a session that played once played")
        self.assertEqual(merged["rebuffer_count"], 5)
        self.assertEqual(merged["rebuffer_duration_ms"], 9_000)
        self.assertEqual(merged["dropped_frames"], 300)
        self.assertEqual(merged["first_frame_ms"], 1_200,
                         "a latency nobody had measured is filled in, not skipped")
        self.assertEqual(merged["client_platform"], "android_tv")
        self.assertEqual(merged["playback_duration_ms"], 2_640_000)
        # The earlier report is not overwritten either: its two retries were the only ones
        # ever stated, and a later zero must not revert them.
        self.assertEqual(merged["retry_count"], 2)
        # A third delivery of the same session adds nothing up and reverts nothing.
        self.assertTrue(self._write(dict(NEW_TV_V1, rebuffer_count=1, dropped_frames=50,
                                         retry_count=0)))
        again = self._row(SESSION_A)
        self.assertEqual((again["rebuffer_count"], again["dropped_frames"]), (5, 300),
                         "repeated totals are the largest claim, never the sum")
        self.assertEqual(again["retry_count"], 2)
        summary, _devices = usage_stats._playback_quality(self.conn)
        self.assertEqual(summary["sessions"], 1, "the replay is still one viewing")
        self.assertEqual(summary["rebuffer_count"], 5, "the recovered numbers reach the panel")

    def test_a_new_session_after_a_restart_is_counted_as_its_own_attempt(self):
        self._write(OLD_TV_V1)
        self._write(dict(NEW_TV_V1, session_id=SESSION_B, first_frame_ms=1_100,
                         rebuffer_count=1, rebuffer_duration_ms=4_100))
        summary, _devices = usage_stats._playback_quality(self.conn)
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["started_sessions"], 2)
        # Two attempts of one viewing therefore add their stalls once each, which is
        # the intended per-attempt meaning of the table.
        self.assertEqual(summary["rebuffer_count"], 1)
        self.assertEqual(summary["rebuffer_duration_ms"], 4_100)

    def test_a_late_report_is_bucketed_by_arrival_and_drops_out_with_retention(self):
        self._write(dict(NEW_TV_V1, first_frame_ms=1_500, rebuffer_count=2,
                         rebuffer_duration_ms=4_100))
        fresh, _ = usage_stats._playback_quality(self.conn)
        self.assertEqual(fresh["sessions"], 1)
        # The film ended three days ago and the box only reached the network now:
        # `ts` says "now", so it counts in today's window.
        self.conn.execute("UPDATE resolver_playback_quality_events SET ts = ts - INTERVAL '3 days'")
        self.conn.commit()
        late, _ = usage_stats._playback_quality(self.conn)
        self.assertEqual(late["sessions"], 1)
        # Nine days after that the row is invisible to the panel even though the
        # viewing is only 12 days old - the window is measured from delivery.
        self.conn.execute(
            "UPDATE resolver_playback_quality_events SET ts = ts - INTERVAL '12 days'")
        self.conn.commit()
        pruned, _ = usage_stats._playback_quality(self.conn)
        self.assertEqual(pruned["sessions"], 0)
        self.assertEqual(usage_stats.PLAYBACK_QUALITY_RETENTION_DAYS, 14)

    def test_a_pruned_row_is_deleted_by_the_same_window_that_counts_it(self):
        self._write(dict(NEW_TV_V1, first_frame_ms=1_500))
        self.conn.execute(
            "UPDATE resolver_playback_quality_events "
            "SET ts = NOW() - ((%s || ' days')::interval + INTERVAL '1 hour')",
            (str(usage_stats.PLAYBACK_QUALITY_RETENTION_DAYS),))
        self.conn.commit()
        before = self.conn.execute(
            "SELECT COUNT(*) FROM resolver_playback_quality_events").fetchone()[0]
        self.assertEqual(before, 1)
        # The writer prunes every 512 events; trigger it the way traffic does.
        usage_stats._quality_events_since_prune = 512
        self._write(dict(NEW_TV_V1, session_id=SESSION_B, first_frame_ms=1_600))
        left = self.conn.execute(
            "SELECT session_id FROM resolver_playback_quality_events ORDER BY session_id"
        ).fetchall()
        self.assertEqual([r[0] for r in left], [SESSION_B])

    def test_progress_samples_and_the_final_report_describe_one_tv_session(self):
        """The only shape that survives a restart *and* a late delivery."""
        _reset_playback_progress_throttle()
        self.addCleanup(_reset_playback_progress_throttle)
        sample = {
            "report_kind": "progress", "metrics_version": 2, "session_id": SESSION_B,
            "report_seq": 1, "started": True, "client_platform": "android_tv",
            "playback_duration_ms": 600_000, "watched_duration_ms": 585_000,
            "rebuffer_count": 2, "rebuffer_duration_ms": 4_100, "dropped_frames": 9,
        }
        sid, seq, values = _validate_playback_progress_payload(sample)
        self.assertTrue(usage_stats.record_playback_progress_event(
            self.conn, session_id=sid, device_id=TV_DEVICE, report_seq=seq, **values))
        # A restart replays the same sequence number: nothing is written again.
        self.assertFalse(usage_stats.record_playback_progress_event(
            self.conn, session_id=sid, device_id=TV_DEVICE, report_seq=seq, **values))
        self.conn.commit()
        summary = usage_stats.read_playback_progress_summary(self.conn, minutes=60)
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["samples"], 1)
        self.assertEqual(summary["open_sessions"], 1)
        # The released table was never touched, so the session's single slot is
        # still free for the honest end-of-session report.
        self.assertEqual(usage_stats._playback_quality(self.conn)[0]["sessions"], 0)

        self._write(dict(NEW_TV_V1, session_id=SESSION_B, first_frame_ms=1_500,
                         rebuffer_count=2, rebuffer_duration_ms=4_100),
                    )
        merged = usage_stats.read_playback_progress_summary(self.conn, minutes=60)
        self.assertEqual(merged["sessions"], 1)
        self.assertEqual(merged["completed_sessions"], 1)
        self.assertEqual(merged["open_sessions"], 0)
        self.assertEqual(merged["rebuffer_count"], 2)
        self.assertEqual(merged["rebuffer_duration_ms"], 4_100)


@unittest.skipUnless(pg_helper.TEST_URL, "TEST_DATABASE_URL is not configured")
class TvEventCorrelationTests(pg_helper.PgTestCase):
    """The session panel against the same three conditions.

    ``read_playback_sessions`` is the only place where a TV report meets the server's
    own rows, and it falls back to a *time window around ``q.ts``* whenever no
    ``playback_session_id`` ties the two.  Since ``q.ts`` is the arrival instant, a
    report that is delivered late is anchored at the wrong end of that window - which
    only matters because the window also accepts rows that confirm nothing about the
    session they are being attached to.
    """

    FOREIGN_VIDEO = "telegram:-1001:99:z"

    def _write(self, payload, **over):
        return write_quality_report(self.conn, payload, **over)

    def _usage(self, *, status=206, device_id="", video_id=FOREIGN_VIDEO,
               playback_session_id=None, start_ms=800, ago_days=0):
        usage_stats.record_usage_event(
            "playback", video_id, status, client_ip="203.0.113.99",
            user_agent="Chrome/120", bytes_sent=524_288, detail=None,
            device_id=device_id, start_ms=start_ms,
            playback_session_id=playback_session_id)
        if ago_days:
            self.conn.execute(
                "UPDATE resolver_usage_events SET ts = ts - (%s || ' days')::interval",
                (str(ago_days),))
            self.conn.commit()
        written = self.conn.execute(
            "SELECT COUNT(*) FROM resolver_usage_events WHERE status = %s", (status,)).fetchone()[0]
        self.assertGreater(written, 0, "the production writer must have booked its row")

    def _panel(self):
        return diag.read_playback_sessions(self.conn, limit=10,
                                           server_snapshot={"level": 0})["sessions"]

    def test_a_bound_session_is_attributed_even_when_it_arrives_days_late(self):
        """The bind is what makes late delivery harmless: the id, not the clock."""
        self._write(dict(OLD_TV_V1, rebuffer_count=3, retry_count=1))
        self._usage(status=502, playback_session_id=SESSION_A, start_ms=9_000, ago_days=6)
        session = self._panel()[0]
        self.assertEqual(session["server_statuses"], [502])
        self.assertEqual(session["server_ttfb_max_ms"], 9_000)
        self.assertEqual(session["root_cause"], "source_delay")

    def test_a_late_unbound_report_must_not_inherit_the_arrival_moment(self):
        """Red on the release: another viewer's 503 became this TV's root cause."""
        self._write(dict(OLD_TV_V1, rebuffer_count=3, retry_count=1))
        # A 503 at the arrival instant, from a different viewer, whose device column
        # is empty and which carries no playback_session_id at all.
        self._usage(status=503, start_ms=9_000)
        session = self._panel()[0]
        self.assertIsNone(session["video_id"])
        self.assertNotEqual(session["root_cause"], "server_overload")
        self.assertEqual(session["server_statuses"], [])
        self.assertIsNone(session["server_ttfb_max_ms"])
        self.assertEqual(session["root_cause"], "unknown")

    def test_a_prompt_report_that_confirms_its_video_keeps_its_server_events(self):
        """The tightening must not blind the panel for reports that identify themselves."""
        self._write(dict(NEW_TV_V1, rebuffer_count=0, retry_count=0, first_frame_ms=1_200))
        self._usage(status=499, device_id=TV_DEVICE, video_id="vid-fake-42", start_ms=700)
        session = self._panel()[0]
        self.assertEqual(session["server_statuses"], [499])
        self.assertEqual(session["client_platform"], "android_tv")


if __name__ == "__main__":
    unittest.main()
