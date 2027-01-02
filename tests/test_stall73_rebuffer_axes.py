"""Regression: what one web session's nine rebuffers are allowed to mean.

Shape is the anonymized production session diagnosed in ``stall72-result.md``: three
in-playback samples of one ``platform=web`` session, no sealed final report, 42 825 ms of
buffering, of which 24 741 ms happened with the tab hidden, plus one seek that resumed in
14 010 ms, against 12 437 979 136 bytes served to a film whose bitrate was never stated.

The numbers below are the session's own claims, so every assertion is a claim about the
reader, not about a player: the reader is what turns a cumulative series into the figure an
operator quotes. Two properties matter and neither is a style preference.

* ``rebuffer_duration_ms``, ``stall_seek_ms`` and ``stall_hidden_ms`` are totals since the
  session started. The released ingest dedups on ``(device_id, session_id, report_seq)``
  (``resolver/usage_stats.py:176``) and every released reader takes the newest sample that
  stated a column (``read_playback_progress_summary``, ``collapse_progress_samples``), so a
  retransmit, a reorder or a repeated final report can add neither minutes nor sessions. The
  one column where a naive sum would not be caught by luck is the seek axis, which the
  client repeats unchanged in two consecutive samples: summing reads 28 020 where the client
  measured 14 010.
* the three stall axes are disjoint by client construction, not by convention. In the
  released web player ``openStallWindow`` returns ``cause='seek'`` before it looks at the
  rebuffer window (``static/player.js:1082`` at ``ec56d3f0``, the same ordering at
  ``:1045`` in the deployed ``v0.2.18``) and the ``waiting`` handler returns while a seek is
  pending, before ``rebufferCount`` increments (``:1890-1907``, deployed ``:1814-1831``).
  So ``stall_hidden_ms`` is a subset of ``rebuffer_duration_ms`` - which is what makes the
  reader's ``rebuffer - hidden`` non-negative by construction - while ``stall_seek_ms``
  lives outside it and must never be subtracted from it.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest


def _measurement_module():
    """The released module, or the staged read-only copies when running in a sandbox.

    ``testguard`` mounts flat files in ``/src`` with no package layout, so the fallback
    rebuilds ``resolver`` on the sandbox tmpfs from the copies of exactly those two
    stdlib-only modules. Nothing else is imported, and no database, port or service is.
    """
    try:
        from resolver import playback_measurement as module
        return module
    except ImportError:
        pass
    root = tempfile.mkdtemp(prefix="stall73-measurement-")
    package = os.path.join(root, "resolver")
    os.mkdir(package)
    with open(os.path.join(package, "__init__.py"), "w"):
        pass
    for name in ("playback_measurement", "playback_session_diagnostics"):
        for candidate in (os.path.join("/src", "zz_%s.py" % name),
                          os.path.join("/src", "%s.py" % name)):
            if os.path.exists(candidate):
                shutil.copyfile(candidate, os.path.join(package, "%s.py" % name))
                break
        else:
            raise unittest.SkipTest("resolver.%s is not staged" % name)
    sys.path.insert(0, root)
    from resolver import playback_measurement as module
    return module


measure = _measurement_module()

BASE = 1_767_000_000.0  # fixed window start, so no assertion is time-dependent
DEVICE = "d73"
SESSION = "s73"

#: The session's own user agent: a 10-character label naming neither a browser nor a
#: version, which is why the report has to say ``origin: unknown`` for it.
WEB_UA = "web-player"

#: 12 437 979 136 B over 850 range requests of one film, all served ``206``.
SERVED_BYTES = 12_437_979_136

#: What the client had counted when each sample left the tab.
SERIES_FIELDS = (
    # (seq, playback_ms, watched_ms, hidden_ms, rebuffer_count, rebuffer_ms,
    #  seek_resume_count, dropped, stall_seek_ms, stall_hidden_ms)
    (1, 60_010, 59_909, 0, 0, 0, 0, 0, 0, 0),
    (2, 120_897, 106_712, 0, 0, 0, 1, 8, 14_010, 0),
    (3, 251_750, 136_880, 70_809, 9, 42_825, 1, 363, 14_010, 24_741),
)


def sample(seq, *, session_id=SESSION, device_id=DEVICE, first_frame_ms=None, **over):
    row = dict.fromkeys(measure.PROGRESS_COLUMNS)
    row.update({"ts": BASE + 60 * seq, "session_id": session_id, "device_id": device_id,
                "report_seq": seq, "client_platform": "web", "started": True})
    if first_frame_ms is not None:
        row["first_frame_ms"] = first_frame_ms
    row.update(over)
    return row


def observed_series(**over):
    rows = [
        sample(seq, first_frame_ms=3662 if seq == 1 else None, playback_duration_ms=wall,
               watched_duration_ms=watched, hidden_duration_ms=hidden,
               rebuffer_count=rebuffer_count, rebuffer_duration_ms=rebuffer_ms,
               seek_resume_count=seek_resume, dropped_frames=dropped,
               stall_seek_ms=seek_ms, stall_hidden_ms=hidden_ms)
        for (seq, wall, watched, hidden, rebuffer_count, rebuffer_ms, seek_resume,
             dropped, seek_ms, hidden_ms) in SERIES_FIELDS
    ]
    for row in rows:
        row.update(over)
    return rows


def usage(*, session_id=SESSION, device_id=DEVICE, sent=SERVED_BYTES, ts=BASE + 150):
    return {"ts": ts, "kind": "playback", "video_id": "telegram:-100:x", "status": 206,
            "bytes_sent": sent, "start_ms": 11, "device_id": device_id,
            "playback_session_id": session_id, "user_agent": WEB_UA}


def report(sample_rows, usage_rows=()):
    return measure.build_report([], list(sample_rows), list(usage_rows),
                                window_start=BASE, window_end=BASE + 7200)


def web_cohort(payload):
    matches = [row for row in payload["cohorts"] if row["client_platform"] == "web"]
    assert len(matches) == 1, f"web cohorts: {len(matches)}"
    return matches[0]


def axes(cohort):
    """The numbers a reader would quote, without the row counts that legitimately move."""
    return {
        "rebuffer": cohort["rebuffer"],
        "stalls": cohort["stalls"],
        "media": cohort["media"],
        "coverage": cohort["coverage"],
        "denominator_basis": cohort["denominator_basis"],
        "denominator_hours": cohort["denominator_hours"],
    }


class RebufferCounterDuplicationTests(unittest.TestCase):
    def test_the_observed_series_folds_to_the_clients_own_totals(self):
        entry = measure.collapse_progress_samples(observed_series())[(DEVICE, SESSION)]
        self.assertEqual(entry["samples"], 3)
        self.assertEqual(entry["report_seq"], 3)
        self.assertEqual(entry["rebuffer_count"], 9)
        self.assertEqual(entry["rebuffer_duration_ms"], 42_825)
        self.assertEqual(entry["hidden_duration_ms"], 70_809)
        self.assertEqual(entry["watched_duration_ms"], 136_880)
        self.assertEqual(entry["stall_hidden_ms"], 24_741)
        # The client repeated this total unchanged in samples 2 and 3. Adding the series is
        # the duplication a cumulative column invites, and it is the one that no zero makes
        # visible in the other columns.
        self.assertEqual(entry["stall_seek_ms"], 14_010)
        self.assertNotEqual(entry["stall_seek_ms"], 28_020)

    def test_repeating_the_series_changes_no_quoted_number(self):
        once = web_cohort(report(observed_series(), [usage()]))
        twice = web_cohort(report(observed_series() + observed_series(), [usage()]))
        self.assertEqual(axes(twice), axes(once))
        self.assertEqual(twice["sessions"], 1)
        self.assertEqual(twice["rebuffer"]["count"], 9)
        self.assertEqual(twice["rebuffer"]["duration_ms"], 42_825)
        self.assertEqual(twice["stalls"]["seek_ms"], 14_010)
        # The series length is published, so a reader can see the fold happened rather than
        # guess it: six rows, one session, one set of numbers.
        self.assertEqual(once["progress_samples"], 3)
        self.assertEqual(twice["progress_samples"], 6)

    def test_a_replayed_final_report_does_not_double_the_rebuffer_axis(self):
        sealed = dict.fromkeys(measure.QUALITY_COLUMNS)
        sealed.update({"ts": BASE + 400, "session_id": SESSION, "device_id": DEVICE,
                       "user_agent": WEB_UA, "started": True, "client_platform": "web",
                       "video_id": "telegram:-100:x", "playback_duration_ms": 251_750,
                       "rebuffer_count": 9, "rebuffer_duration_ms": 42_825,
                       "seek_resume_count": 1, "dropped_frames": 363, "retry_count": 0})
        first = web_cohort(measure.build_report([dict(sealed)], [], [], window_start=BASE,
                                                window_end=BASE + 7200))
        again = web_cohort(measure.build_report([dict(sealed), dict(sealed)], [], [],
                                                window_start=BASE, window_end=BASE + 7200))
        self.assertEqual(axes(again), axes(first))
        self.assertEqual(first["sessions"], 1)
        self.assertEqual(again["sessions"], 1)
        self.assertEqual(again["rebuffer"]["duration_ms"], 42_825)
        self.assertNotEqual(again["rebuffer"]["duration_ms"], 85_650)


class StallAxisAttributionTests(unittest.TestCase):
    def test_the_delivery_axis_is_the_rebuffer_minus_its_hidden_part(self):
        cohort = web_cohort(report(observed_series(), [usage()]))
        stalls = cohort["stalls"]
        self.assertEqual(stalls["hidden_ms"], 24_741)
        self.assertEqual(stalls["delivery_ms"], 18_084)
        self.assertEqual(stalls["seek_ms"], 14_010)
        # The client's own identity: the buffering it reported is the hidden part plus the
        # part a viewer could see. Anything else means a client stopped guaranteeing the
        # subset the reader's subtraction depends on.
        self.assertEqual(stalls["hidden_ms"] + stalls["delivery_ms"],
                         cohort["rebuffer"]["duration_ms"])
        # Subtracting the seek axis from the delivery axis would report 4 074 ms of visible
        # waiting for a session whose player counted seek waiting outside rebuffering.
        self.assertNotEqual(stalls["delivery_ms"], 4_074)
        self.assertEqual(cohort["rebuffer"]["count"], 9)

    def test_a_session_that_buffered_only_while_hidden_burdens_no_delivery(self):
        hidden_only = sample(1, watched_duration_ms=200_000, rebuffer_count=4,
                             rebuffer_duration_ms=12_000, stall_hidden_ms=12_000,
                             session_id="s74", device_id="d74")
        cohort = web_cohort(report(observed_series() + [hidden_only], [usage()]))
        self.assertEqual(cohort["sessions"], 2)
        self.assertEqual(cohort["stalls"]["hidden_ms"], 36_741)
        self.assertEqual(cohort["stalls"]["delivery_ms"], 18_084)
        self.assertEqual(cohort["rebuffer"]["count"], 13)

    def test_hidden_waiting_a_client_over_reports_clamps_to_zero(self):
        # A client that claimed more hidden waiting than buffering would otherwise buy a
        # negative delivery axis, and a negative wait subtracts from every other session.
        broken = sample(1, watched_duration_ms=180_000, rebuffer_count=2,
                        rebuffer_duration_ms=5_000, stall_hidden_ms=9_000,
                        session_id="s75", device_id="d75")
        cohort = web_cohort(report([broken]))
        self.assertEqual(cohort["stalls"]["delivery_ms"], 0)
        self.assertEqual(cohort["stalls"]["hidden_ms"], 9_000)


class MeasurementGapTests(unittest.TestCase):
    def test_the_report_names_no_byte_level_cause_for_the_nine_stalls(self):
        cohort = web_cohort(report(observed_series(), [usage()]))
        stalls = cohort["stalls"]
        # No sample caught a stall open, so nothing in this session says which of the nine
        # waits the viewer saw, let alone which bytes were missing while they waited.
        self.assertEqual(stalls["open_sessions"], 0)
        self.assertEqual(stalls["open_causes"], {})
        self.assertEqual(stalls["error_categories"], {})
        self.assertEqual(cohort["coverage"]["buffer_profile"], 0.0)
        self.assertEqual(cohort["coverage"]["video_id"], 0.0)

    def test_twelve_gigabytes_without_a_stated_bitrate_is_not_an_excess_measurement(self):
        media = web_cohort(report(observed_series(), [usage()]))["media"]
        self.assertEqual(media["bytes"], SERVED_BYTES)
        self.assertEqual(media["sessions_with_bitrate"], 0)
        # Absence, not zero: with no bitrate and no provider-side range counter there is no
        # expected figure to compare the transfer against, so the byte storm this session
        # caused stays unattributed rather than being reported as a measured excess.
        self.assertIsNone(media["expected_bytes_proxima"])
        self.assertIsNone(media["excess_bytes"])
        self.assertIsNone(media["excess_ratio"])
        self.assertEqual(media["basis"], "bitrate_x_denominator_proxima")

    def test_an_unsealed_session_has_no_cancellation_evidence(self):
        cancellation = web_cohort(report(observed_series()))["cancellation"]
        self.assertIsNone(cancellation["post_cancel_bytes"])
        self.assertEqual(cancellation["sessions_reporting_post_cancel"], 0)


if __name__ == "__main__":
    unittest.main()
