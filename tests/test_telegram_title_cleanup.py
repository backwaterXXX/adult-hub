"""Resumable Telegram title cleanup and sidecar repair contracts."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


from unittest.mock import MagicMock, patch

from sync.telegram_title_cleanup import TASK_VERSION, cleanup_telegram_titles

AD_CAPTION = "SEJA ASSINANTE PREMIUM"
AD_CHANNEL = "Gymrat KINK: Locker room & Body Worship"
SEEN = datetime(2026, 12, 1, tzinfo=timezone.utc)
# The production db wrapper returns epoch-seconds ints for timestamp columns,
# so the fake rows must mirror that shape instead of datetime objects.
SEEN_EPOCH = int(SEEN.timestamp())


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows, repeated=(), fresh=False, generic=()):
        self.rows = list(rows)
        self.repeated = list(repeated)
        self.fresh = fresh
        self.generic = list(generic)
        self.calls = []

    def execute(self, query, params=None):
        sql = " ".join(query.split())
        self.calls.append((sql, params))
        if "HAVING COUNT(*) >= %s" in sql and "GROUP BY title" in sql:
            return Cursor(self.generic)
        if "HAVING COUNT(*) >= %s" in sql:
            return Cursor(self.repeated)
        if "SELECT 1 FROM videos" in sql:
            return Cursor([1] if self.fresh else [])
        if "SELECT count(*) FROM videos" in sql:
            return Cursor([(len(self.rows),)])
        if "SELECT v.id, v.title" in sql:
            return Cursor(self.rows)
        return Cursor([])

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TestTelegramTitleCleanup(unittest.TestCase):
    def _row(self, video_id, title, caption, *, filename="", overrides=None,
             scene_source=None, channel=AD_CHANNEL, source_text=None,
             performers=None, title_guarded=False):
        return (
            video_id, title, "slug", caption if source_text is None else source_text,
            filename, list(performers or []), [], [], scene_source, overrides or {}, channel, SEEN_EPOCH,
            title_guarded,
        )

    def test_repairs_titles_tags_and_genres_while_protecting_overrides(self):
        dirty = (
            "💪⛓️    ❗️❗️Gymrat KINK 🍆 💪⛓️    ❗️❗️Gymrat KINK 🍆 "
            "#ANAL #ASIA #OF #203"
        )
        rows = [
            self._row("telegram:one", dirty, dirty),
            self._row("telegram:manual", dirty, "#OF caption",
                      overrides={"title": "Chosen by operator"}),
            self._row("telegram:catalog", dirty, "#ASIA caption",
                      scene_source="stashdb"),
        ]
        conn = FakeConnection(rows)
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            state_path = Path(temp_dir) / "status.json"
            result = cleanup_telegram_titles(
                conn, media_dir, status_path=state_path,
            )

            update_calls = [call for call in conn.calls if call[0].startswith("UPDATE videos")]
            by_id = {params[3]: params for _sql, params in update_calls}
            self.assertEqual(by_id["telegram:one"][0], "#203")
            self.assertEqual(by_id["telegram:manual"][0], dirty)
            self.assertEqual(by_id["telegram:catalog"][0], dirty)
            self.assertEqual(json.loads(by_id["telegram:one"][1]), [
                "Amateur & OnlyFans", "Anal", "Asian & International",
            ])
            self.assertEqual(json.loads(by_id["telegram:one"][2]), [
                "#ANAL", "#ASIA", "#OF",
            ])

            self.assertEqual(by_id["telegram:manual"][0], dirty)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["processed"], 3)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["status"], "complete")

    def test_removes_channel_branding_from_stored_title(self):
        row = self._row(
            "telegram:channel-branding", "💪 GYMRAT Kink - Bareback with Alex", "",
        )
        conn = FakeConnection([row])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            result = cleanup_telegram_titles(
                conn, media_dir, status_path=media_dir / "status.json",
            )
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Bareback with Alex")
            self.assertEqual(result["status"], "complete")

    def test_repeated_ad_caption_title_falls_back_to_the_filename(self):
        rows = [self._row("telegram:ad", AD_CAPTION, AD_CAPTION,
                          filename="Ginger Prince & Michael Lucas.mp4")]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Ginger Prince & Michael Lucas")

    def test_machine_filename_falls_back_to_channel_and_number(self):
        rows = [self._row("telegram:gymrat:9544:5348160759505366308", AD_CAPTION, AD_CAPTION,
                          filename="78541975691486843833654668858523566925.m4v")]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            # The machine filename never becomes the title, but the channel
            # name plus media index outranks the repeated ad caption.
            self.assertEqual(update[1][0], "Gymrat KINK: Locker room & Body Worship 9544")

    def test_machine_filename_falls_back_to_performers(self):
        rows = [self._row("telegram:ad", AD_CAPTION, AD_CAPTION,
                          filename="78541975691486843833654668858523566925.m4v",
                          performers=["Dom King", "Alfonso Osnaya"])]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Dom King & Alfonso Osnaya")

    def test_performer_fallback_joins_three_names_with_oxford_style(self):
        rows = [self._row("telegram:ad", AD_CAPTION, AD_CAPTION,
                          filename="13.mp4",
                          performers=["Dom King", "Alfonso Osnaya", "Igor Lucas"])]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Dom King, Alfonso Osnaya & Igor Lucas")

    def test_meaningful_filename_wins_over_performers(self):
        rows = [self._row("telegram:ad", AD_CAPTION, AD_CAPTION,
                          filename="Ginger Prince & Michael Lucas.mp4",
                          performers=["Dom King", "Alfonso Osnaya"])]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Ginger Prince & Michael Lucas")

    def test_generic_title_on_unique_caption_falls_back_to_performers(self):
        # The promo is stored as the title even though the post's own caption
        # is unique (so the per-channel ad heuristic never fires); a title
        # repeated across unrelated videos marks it as generic.
        rows = [self._row("telegram:ad", AD_CAPTION, "Rafael Alencar Bareback Premiere S2",
                          filename="13.mp4",
                          performers=["Rafael Alencar", "Dato Foland"])]
        conn = FakeConnection(rows, generic=[(AD_CAPTION,)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Rafael Alencar & Dato Foland")

    def test_generic_title_without_a_replacement_takes_channel_and_number(self):
        rows = [self._row("telegram:gymrat:9544:5348160759505366308", AD_CAPTION,
                          "A unique caption", filename="13.mp4")]
        conn = FakeConnection(rows, generic=[(AD_CAPTION,)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Gymrat KINK: Locker room & Body Worship 9544")

    def test_channel_fallback_without_a_channel_name_uses_the_message_id(self):
        rows = [self._row("telegram:gymrat:9544:5348160759505366308", AD_CAPTION,
                          AD_CAPTION, filename="13.mp4", channel="")]
        conn = FakeConnection(rows, repeated=[("", AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Telegram 5348160759505366308")

    def test_empty_title_falls_back_to_channel_and_number(self):
        rows = [self._row("telegram:gymrat:9544:5348160759505366308", "",
                          "A unique caption")]
        conn = FakeConnection(rows)
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Gymrat KINK: Locker room & Body Worship 9544")

    def test_scene_title_marked_generic_takes_channel_and_number(self):
        # A title that repeats across unrelated videos is a promo or a
        # placeholder even when it reads like a real scene name; with no
        # filename words and no performers to offer, the channel name plus
        # media index replaces it.
        rows = [self._row("telegram:gymrat:9544:5348160759505366308",
                          "Meeting Greyson", AD_CAPTION)]
        conn = FakeConnection(rows, generic=[("Meeting Greyson",)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            update = next(call for call in conn.calls if call[0].startswith("UPDATE videos"))
            self.assertEqual(update[1][0], "Gymrat KINK: Locker room & Body Worship 9544")

    def test_ad_caption_with_a_distinct_title_is_untouched(self):
        rows = [self._row("telegram:good", "Meeting Greyson", AD_CAPTION,
                          filename="meeting-greyson.mp4")]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            updates = [call for call in conn.calls if call[0].startswith("UPDATE videos")]
            self.assertEqual(updates, [])

    def test_ad_caption_keeps_override_and_catalog_titles(self):
        rows = [
            self._row("telegram:manual", AD_CAPTION, AD_CAPTION,
                      filename="Ginger Prince & Michael Lucas.mp4",
                      overrides={"title": "Chosen by operator"}),
            self._row("telegram:catalog", AD_CAPTION, AD_CAPTION,
                      filename="Ginger Prince & Michael Lucas.mp4",
                      scene_source="stashdb"),
        ]
        conn = FakeConnection(rows, repeated=[(AD_CHANNEL, AD_CAPTION)])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            updates = [call for call in conn.calls if call[0].startswith("UPDATE videos")]
            self.assertEqual(updates, [])

    def test_unrepeated_caption_titles_are_untouched(self):
        rows = [self._row("telegram:once", AD_CAPTION, AD_CAPTION,
                          filename="Ginger Prince & Michael Lucas.mp4")]
        conn = FakeConnection(rows)  # nothing repeated
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            cleanup_telegram_titles(conn, media_dir, status_path=media_dir / "status.json")
            updates = [call for call in conn.calls if call[0].startswith("UPDATE videos")]
            self.assertEqual(updates, [])

    def test_stop_leaves_cursor_ready_for_the_next_sync(self):
        row = self._row("telegram:one", "💪 Dirty #ANAL", "#ANAL caption")
        conn = FakeConnection([row])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            state_path = Path(temp_dir) / "status.json"
            paused = cleanup_telegram_titles(
                conn, media_dir, status_path=state_path, stop_requested=lambda: True,
            )
            self.assertEqual(paused["status"], "pending")
            self.assertEqual(paused["processed"], 0)
            self.assertEqual(paused["cursor_id"], "")

            resumed = cleanup_telegram_titles(conn, media_dir, status_path=state_path)
            self.assertEqual(resumed["status"], "complete")
            self.assertEqual(resumed["processed"], 1)

    def test_completed_task_resumes_for_rows_seen_after_the_cursor(self):
        row = self._row("telegram:one", "Clean title", "caption")
        conn = FakeConnection([row])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            state_path = Path(temp_dir) / "status.json"
            first = cleanup_telegram_titles(conn, media_dir, status_path=state_path)
            self.assertEqual(first["status"], "complete")

            # No new rows: the completed state is returned untouched.
            conn.fresh = False
            again = cleanup_telegram_titles(conn, media_dir, status_path=state_path)
            self.assertEqual(again["status"], "complete")
            self.assertEqual(again["processed"], first["processed"])

            # A row first seen after the cursor restarts the walk.
            conn.fresh = True
            conn.rows = [self._row("telegram:new", "💪 Dirty #ANAL", "#ANAL caption")]
            resumed = cleanup_telegram_titles(conn, media_dir, status_path=state_path)
            self.assertEqual(resumed["status"], "complete")
            self.assertEqual(resumed["processed"], 1)

    def test_epoch_cursor_shapes_normalize_to_iso(self):
        # The first production pass stored an epoch-seconds cursor; the next
        # keyset cast (%s::timestamptz) must never see a digits-only value.
        # (A state from an older TASK_VERSION resets the walk instead of
        # resuming, so this uses the current version.)
        row = self._row("telegram:one", "Clean title", "caption")
        conn = FakeConnection([row])
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            state_path = media_dir / "status.json"
            state_path.write_text(json.dumps({
                "task_id": "telegram-title-cleanup", "version": TASK_VERSION,
                "cursor_seen": "1790508981", "cursor_id": "telegram:old",
                "status": "running", "processed": 500, "total": 28593,
                "titles_changed": 0, "tags_added": 0, "categories_added": 0,
            }), encoding="utf-8")
            result = cleanup_telegram_titles(conn, media_dir, status_path=state_path)
            self.assertEqual(result["status"], "complete")
            batch = next(call for call in conn.calls if "SELECT v.id, v.title" in call[0])
            resumed_cursor = str(batch[1][0])
            self.assertTrue(resumed_cursor.startswith("20") and "T" in resumed_cursor,
                            resumed_cursor)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["cursor_seen"].startswith("2026-12-01"),
                            saved["cursor_seen"])

    @patch("sync.telegram_title_cleanup.cleanup_telegram_titles", return_value={"status": "complete"})
    def test_action_records_the_cleanup_stage(self, mock_cleanup):
        from common.job_stages import WORKING_STAGES
        from sync.duplicate_job_external_handlers import _action_telegram_title_cleanup
        self.assertIn("cleaning_telegram_titles", WORKING_STAGES)
        conn = FakeConnection([])
        services = MagicMock()
        services.logger = MagicMock()
        with tempfile.TemporaryDirectory() as temp_dir:
            result, committed = _action_telegram_title_cleanup(
                conn, "job-1", {}, Path(temp_dir), services,
            )
            self.assertEqual(result["local_state"], "telegram_title_cleanup_completed")
            self.assertFalse(committed)


if __name__ == "__main__":
    unittest.main()
