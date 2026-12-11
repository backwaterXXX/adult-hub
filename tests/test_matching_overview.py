"""Funnel projection behind the Admin v2 catalog matching panel."""

from __future__ import annotations

from common.matching_overview import matching_overview
from tests.pg_helper import PgTestCase


def _video(conn, video_id, *, channel="studio-one", source_text="", match=None, match_source=None, provider="telegram"):
    conn.execute(
        """INSERT INTO videos (id, provider, title, channel_name, source_text,
                               scene_match_external_id, scene_match_source, first_seen)
           VALUES (%s, %s, 'Title', %s, %s, %s, %s, CURRENT_TIMESTAMP)""",
        (video_id, provider, channel, source_text, match, match_source),
    )


def _fingerprint(conn, video_id, algorithm="PHASH"):
    conn.execute(
        "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint) VALUES (%s, %s, '0123456789abcdef')",
        (video_id, algorithm),
    )


def _attempt(conn, video_id, source, outcome, *, next_attempt_offset="0 days"):
    conn.execute(
        """INSERT INTO external_metadata_attempts
               (entity_type, entity_key, source, outcome, last_attempt_at, next_attempt_at)
           VALUES ('video', %s, %s, %s, CURRENT_TIMESTAMP,
                   CURRENT_TIMESTAMP + %s::interval)""",
        (video_id, source, outcome, next_attempt_offset),
    )


def _quarantine(conn, video_id, channel="-1001234567890"):
    conn.execute(
        """INSERT INTO telegram_unavailable_quarantine
               (video_id, channel_id, message_id, file_unique_id, status)
           VALUES (%s, %s, 1, 'unique', 'quarantined')""",
        (video_id, channel),
    )


class TestMatchingOverview(PgTestCase):
    def _seed(self):
        with self.conn:
            _video(self.conn, "tg-1", match="scene-1", match_source="stashdb:oshash")
            _video(self.conn, "tg-2", channel="studio-two", source_text="Studio — Scene")
            _video(self.conn, "tg-3", channel="studio-two")
            _video(self.conn, "tg-4", channel="-100999")
            _video(self.conn, "other-1", provider="theporndb")
            _fingerprint(self.conn, "tg-2", "PHASH")
            _fingerprint(self.conn, "tg-2", "OSHASH")
            _fingerprint(self.conn, "tg-3", "OSHASH")
            _quarantine(self.conn, "tg-4")
            _attempt(self.conn, "tg-2", "telegram_fingerprint", "found")
            _attempt(self.conn, "tg-3", "telegram_fingerprint", "no_match", next_attempt_offset="30 days")
            _attempt(self.conn, "tg-4", "telegram_caption_title_exact_v1", "error")
            _attempt(self.conn, "tg-2", "telegram_codec", "found")
            _attempt(self.conn, "tg-3", "telegram_phash_gen", "found")
            _attempt(self.conn, "other-1", "telegram_fingerprint", "found")

    def test_totals_ignore_other_providers_and_count_the_funnel(self):
        self._seed()
        overview = matching_overview(self.db_url)
        self.assertTrue(overview["available"])
        self.assertEqual(overview["videos"], {"total": 4, "matched": 1, "unmatched": 3})
        self.assertEqual(overview["unmatched"], {"with_phash": 1, "with_oshash": 2, "quarantined": 1})

    def test_attempts_report_hit_rate_and_retry_backoff(self):
        self._seed()
        strategies = {row["source"]: row for row in matching_overview(self.db_url)["attempts"]}
        fingerprint = strategies["telegram_fingerprint"]
        self.assertEqual(fingerprint["attempts"], 2)
        self.assertEqual(fingerprint["found"], 1)
        self.assertEqual(fingerprint["no_match"], 1)
        self.assertEqual(fingerprint["hit_rate"], 0.5)
        self.assertEqual(fingerprint["in_backoff"], 1)
        self.assertEqual(strategies["telegram_caption_title_exact_v1"]["hit_rate"], None)
        self.assertEqual(strategies["telegram_caption_title_exact_v1"]["errors"], 1)

    def test_throughput_reports_what_the_funnel_did_lately(self):
        self._seed()
        throughput = matching_overview(self.db_url)["throughput"]
        self.assertEqual(set(throughput),
                         {"phash_last_hour", "phash_last_day", "matches_last_hour",
                          "matches_last_day", "lookups_last_hour"})
        self.assertGreaterEqual(throughput["phash_last_day"], throughput["phash_last_hour"])
        self.assertGreaterEqual(throughput["matches_last_day"], throughput["matches_last_hour"])

    def test_media_inspection_is_not_reported_as_a_matching_strategy(self):
        self._seed()
        sources = {row["source"] for row in matching_overview(self.db_url)["attempts"]}
        self.assertNotIn("telegram_codec", sources)
        self.assertNotIn("telegram_phash_gen", sources)

    def test_matched_films_are_grouped_by_recorded_source(self):
        self._seed()
        self.assertEqual(
            matching_overview(self.db_url)["matches"],
            [{"source": "stashdb:oshash", "matched": 1}],
        )

    def test_channels_are_ordered_by_backlog_and_bounded(self):
        self._seed()
        channels = matching_overview(self.db_url, channels=1)["channels"]
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0], {"channel": "studio-two", "unmatched": 2, "with_phash": 1,
                                       "with_caption": 1, "quarantined": 0})

    def test_quarantined_channel_is_reported_separately(self):
        self._seed()
        channels = {row["channel"]: row for row in matching_overview(self.db_url)["channels"]}
        self.assertEqual(channels["-100999"]["quarantined"], 1)
        self.assertEqual(channels["-100999"]["with_phash"], 0)

    def test_empty_catalog_still_returns_a_usable_payload(self):
        overview = matching_overview(self.db_url)
        self.assertEqual(overview["videos"], {"total": 0, "matched": 0, "unmatched": 0})
        self.assertEqual(overview["attempts"], [])
        self.assertEqual(overview["channels"], [])
