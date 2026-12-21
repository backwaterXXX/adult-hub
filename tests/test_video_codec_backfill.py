import json
import os
import tempfile
import unittest
from unittest import mock

from sync import video_codec_backfill as backfill


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    """Records every statement and answers the candidate query from a list."""

    def __init__(self, candidate_ids=(), tables=("videos", "dead_streams", "external_metadata_attempts")):
        self.candidate_ids = list(candidate_ids)
        self.tables = tables
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "pg_catalog.pg_tables" in sql:
            return _Cursor([(name,) for name in self.tables])
        if sql.lstrip().startswith("SELECT v.id"):
            return _Cursor([(video_id,) for video_id in self.candidate_ids])
        if "SELECT attempt_count" in sql:
            return _Cursor([])
        return _Cursor([])


class ProbeParsingTests(unittest.TestCase):
    def setUp(self):
        playback_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(playback_tmp.cleanup)
        playback_patch = mock.patch.dict(
            os.environ,
            {"TELEGRAM_PLAYBACK_ACTIVITY_PATH": os.path.join(playback_tmp.name, "playback.json")},
        )
        playback_patch.start()
        self.addCleanup(playback_patch.stop)
    def test_the_video_stream_codec_is_returned(self):
        payload = {"streams": [
            {"codec_type": "audio", "codec_name": "aac"},
            {"codec_type": "video", "codec_name": "MPEG4", "profile": "Simple Profile"},
        ]}
        with mock.patch.object(backfill.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=json.dumps(payload))):
            self.assertEqual(backfill.probe_video_codec("telegram:ch:1:2", ffprobe="/usr/bin/ffprobe"),
                             "mpeg4")

    def test_a_probe_without_a_video_stream_returns_none(self):
        payload = {"streams": [{"codec_type": "audio", "codec_name": "aac"}]}
        with mock.patch.object(backfill.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=json.dumps(payload))):
            self.assertIsNone(backfill.probe_video_codec("telegram:ch:1:2", ffprobe="/usr/bin/ffprobe"))

    def test_a_failed_probe_returns_none_instead_of_guessing(self):
        with mock.patch.object(backfill.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="")):
            self.assertIsNone(backfill.probe_video_codec("telegram:ch:1:2", ffprobe="/usr/bin/ffprobe"))

    def test_only_telegram_identifiers_are_probed(self):
        with self.assertRaises(ValueError):
            backfill.probe_video_codec("https://example.test/film.mp4")


class BackfillTests(unittest.TestCase):
    def setUp(self):
        playback_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(playback_tmp.cleanup)
        playback_patch = mock.patch.dict(
            os.environ,
            {"TELEGRAM_PLAYBACK_ACTIVITY_PATH": os.path.join(playback_tmp.name, "playback.json")},
        )
        playback_patch.start()
        self.addCleanup(playback_patch.stop)
    def test_a_probed_codec_is_stored_once(self):
        conn = _Connection(["telegram:ch:1:2", "telegram:ch:3:4"])
        with mock.patch.object(backfill, "probe_video_codec", side_effect=["mpeg4", "h264"]), \
             mock.patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=2, sleep_sec=0)

        self.assertEqual((checked, updated), (2, 2))
        stored = [(params[0], params[1]) for sql, params in conn.statements
                  if sql.startswith("UPDATE videos SET video_codec")]
        self.assertEqual(stored, [("mpeg4", "telegram:ch:1:2"), ("h264", "telegram:ch:3:4")])
        self.assertEqual([call.args[4] for call in attempts.call_args_list], ["found", "found"])

    def test_a_failed_probe_keeps_the_row_retryable(self):
        conn = _Connection(["telegram:ch:1:2"])
        with mock.patch.object(backfill, "probe_video_codec", return_value=None), \
             mock.patch.object(backfill, "record_attempt") as attempts:
            checked, updated = backfill.backfill_missing_video_codecs(conn, limit=1, sleep_sec=0)

        self.assertEqual((checked, updated), (1, 0))
        self.assertFalse([sql for sql, _params in conn.statements if sql.startswith("UPDATE videos")])
        self.assertEqual(attempts.call_args.args[4], "error")

    def test_a_pending_shutdown_stops_before_the_next_probe(self):
        conn = _Connection(["telegram:ch:1:2", "telegram:ch:3:4"])
        with mock.patch.object(backfill, "probe_video_codec", return_value="h264") as probe:
            checked, updated = backfill.backfill_missing_video_codecs(
                conn, limit=2, sleep_sec=0, stop_requested=lambda: True,
            )

        self.assertEqual((checked, updated), (0, 0))
        probe.assert_not_called()

    def test_a_broken_candidate_query_only_costs_this_stage(self):
        conn = mock.Mock()
        conn.execute.side_effect = RuntimeError("no such column")
        self.assertEqual(backfill._candidate_ids(conn, 5), [])

    def test_the_batch_size_is_bounded(self):
        with mock.patch.dict("os.environ", {"TELEGRAM_CODEC_BACKFILL_PER_RUN": "5000"}):
            self.assertEqual(backfill.codec_backfill_limit(), 1000)
        with mock.patch.dict("os.environ", {"TELEGRAM_CODEC_BACKFILL_PER_RUN": "0"}):
            self.assertEqual(backfill.codec_backfill_limit(), 1)
        with mock.patch.dict("os.environ", {"TELEGRAM_CODEC_BACKFILL_PER_RUN": "nonsense"}):
            self.assertEqual(backfill.codec_backfill_limit(), backfill.DEFAULT_CODEC_BACKFILL_PER_RUN)


if __name__ == "__main__":
    unittest.main()
