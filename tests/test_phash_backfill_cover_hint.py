"""Regressions for the optional cover-usefulness hint in the ML queue plan.

Every film here is synthetic: ids like ``telegram:9:-100:n``, covers whose digest the
test itself declares, and a ranking file written into a private temporary directory.
Nothing reads the production scan artifacts, and nothing writes cast or a cover.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from common.phash_backfill import (
    BACKFILL_PRIORITY,
    PHASH_ALGORITHM_VERSION,
    PHASH_DECODER_PROFILE,
    USEFUL_COVER_PRIORITY,
    apply_cover_hint,
    candidates,
    cover_confirmations,
    enqueue,
    plan,
)
from pg_helper import PgTestCase
from tools import cover_useful_hint

CRITERIA = {"minimum_face_side_px": 64, "ambiguity_ratio": 0.9,
            "resolution_floor_px": 480, "high_resolution_px": 960}
REF_A = "a" * 12
REF_B = "b" * 12


def scan_row(video_id, *, band="ge_960", verdict="useful", side=180, ambiguity=0.2,
             score=0.9, ref=REF_A, has_cast=False, decided=False, shared=1):
    return {"rank": 1, "video_id": video_id, "image_ref": ref, "source": "unknown",
            "verification": "declared", "width": 1920, "height": 1080, "long_side": 1920,
            "band": band, "verdict": verdict, "faces": 1, "largest_face_side_px": side,
            "second_face_side_px": int(side * ambiguity), "ambiguity_ratio": ambiguity,
            "detector_score": score, "passes_min_side": side >= 64,
            "passes_ambiguity": ambiguity < 0.9, "shared_films": shared,
            "has_cast": has_cast, "has_video_face_decision": decided,
            "no_prior_decision": not decided}


def hint(video_id, *, band="ge_960", side=180, ref=REF_A):
    return {"video_id": video_id, "image_ref": ref, "band": band,
            "largest_face_side_px": side, "detector_score": 0.9, "shared_films": 1}


class PrivatePath(unittest.TestCase):
    """A ranking fixture that lives in a private directory, never in the checkout."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cover-hint-"))
        self.dir.chmod(0o700)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, rows, *, criteria=CRITERIA, note=None):
        ranking = self.dir / "ranking.jsonl"
        ranking.write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")
        ranking.chmod(0o600)
        meta = self.dir / "ranking.meta.json"
        meta.write_text(json.dumps({
            "criteria": criteria, "rows_written": len(rows),
            "note": note or ("Detection-quality ranking only. It is not evidence of who "
                             "that face is, of where the cover came from, or of any cast "
                             "decision.")}), encoding="utf-8")
        return ranking, meta

    def read(self, rows, **kwargs):
        ranking, meta = self.write(rows)
        return cover_useful_hint.load_ranking(
            ranking, criteria=cover_useful_hint.load_criteria(meta, expected=CRITERIA), **kwargs)


class ReaderTest(PrivatePath):
    def test_a_useful_cover_on_a_film_without_cast_becomes_a_hint(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1")])
        self.assertEqual(hints, {"telegram:9:-100:1": hint("telegram:9:-100:1")})
        self.assertEqual(stats["accepted"], 1)

    def test_a_label_that_disagrees_with_its_own_numbers_is_dropped(self):
        # Called useful, yet the measured face is below the 64 px gate.
        hints, stats = self.read([scan_row("telegram:9:-100:1", side=40)])
        self.assertEqual(hints, {})
        self.assertEqual(stats["label_disagrees"], 1)

    def test_a_second_face_of_similar_size_is_not_a_useful_cover(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", ambiguity=0.95,
                                           verdict="ambiguous")])
        self.assertEqual(hints, {})
        self.assertEqual(stats["not_useful"], 1)

    def test_a_cover_below_the_resolution_floor_is_never_a_hint_whatever_it_claims(self):
        # The real scan only writes rows for the 480_959 and ge_960 bands, so an
        # out-of-band row can only come from a stale or edited file.
        honest, stats = self.read([scan_row("telegram:9:-100:1", band="lt_480",
                                           verdict="zero_faces", side=0, ambiguity=1.0)])
        claimed, wrong = self.read([scan_row("telegram:9:-100:1", band="lt_480")])

        self.assertEqual((honest, claimed), ({}, {}))
        self.assertEqual((stats["not_useful"], wrong["label_disagrees"]), (1, 1))

    def test_a_row_whose_own_numbers_say_no_face_is_dropped(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", verdict="zero_faces",
                                          side=0, ambiguity=1.0)])
        self.assertEqual(hints, {})
        self.assertEqual(stats["not_useful"], 1)

    def test_a_film_the_scan_saw_a_cast_on_is_never_hinted(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", has_cast=True)])
        self.assertEqual(hints, {})
        self.assertEqual(stats["cast_present"], 1)

    def test_a_film_that_was_already_decided_is_never_hinted(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", decided=True)])
        self.assertEqual(hints, {})
        self.assertEqual(stats["decision_present"], 1)

    def test_a_digest_the_planner_cannot_match_is_not_a_hint(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", ref="zz")])
        self.assertEqual(hints, {})
        self.assertEqual(stats["bad_ref"], 1)

    def test_two_rows_naming_different_covers_for_one_film_cancel_each_other(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", ref=REF_A),
                                  scan_row("telegram:9:-100:1", ref=REF_B)])
        self.assertEqual(hints, {})
        self.assertEqual((stats["conflicting_rows"], stats["accepted"]), (1, 0))

    def test_a_repeated_row_keeps_the_better_measurement(self):
        hints, stats = self.read([scan_row("telegram:9:-100:1", side=70),
                                  scan_row("telegram:9:-100:1", side=220)])
        self.assertEqual(hints["telegram:9:-100:1"]["largest_face_side_px"], 220)
        self.assertEqual((stats["duplicate_rows"], stats["accepted"]), (1, 1))

    def test_reading_is_the_same_whatever_order_the_rows_come_in(self):
        rows = [scan_row("telegram:9:-100:1", side=70), scan_row("telegram:9:-100:2", side=300),
                scan_row("telegram:9:-100:1", side=70)]
        ranking, meta = self.write(rows)
        criteria = cover_useful_hint.load_criteria(meta, expected=CRITERIA)
        forward, _ = cover_useful_hint.load_ranking(ranking, criteria=criteria)
        ranking.write_text("".join(json.dumps(item) + "\n" for item in reversed(rows)),
                           encoding="utf-8")
        backward, _ = cover_useful_hint.load_ranking(ranking, criteria=criteria)
        self.assertEqual(forward, backward)

    def test_a_file_measured_under_other_thresholds_is_refused_not_read(self):
        ranking, meta = self.write([scan_row("telegram:9:-100:1")])
        with self.assertRaises(cover_useful_hint.RankingError):
            cover_useful_hint.load_criteria(meta, expected=CRITERIA | {"minimum_face_side_px": 48})

    def test_metadata_that_offers_the_ranking_as_identity_is_refused(self):
        _ranking, meta = self.write([scan_row("telegram:9:-100:1")],
                                    note="Rows double as identity confirmations.")
        with self.assertRaises(cover_useful_hint.RankingError):
            cover_useful_hint.load_criteria(meta, expected=CRITERIA)

    def test_a_missing_file_is_an_error_and_not_an_empty_hint(self):
        with self.assertRaises(cover_useful_hint.RankingError):
            cover_useful_hint.load_ranking(self.dir / "absent.jsonl", criteria=CRITERIA)

    def test_the_reader_never_writes_anything_back(self):
        ranking, meta = self.write([scan_row("telegram:9:-100:1")])
        before = (ranking.read_bytes(), meta.read_bytes())
        cover_useful_hint.load_ranking(ranking, criteria=CRITERIA)
        self.assertEqual(before, (ranking.read_bytes(), meta.read_bytes()))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         ["ranking.jsonl", "ranking.meta.json"])

    def test_the_slice_filter_leaves_the_counts_about_that_slice(self):
        _hints, stats = self.read([scan_row("telegram:9:-100:1"), scan_row("telegram:9:-100:2")],
                                 only={"telegram:9:-100:1"})
        self.assertEqual((stats["accepted"], stats["out_of_slice"]), (1, 1))


class ReorderTest(unittest.TestCase):
    def films(self, *ids):
        return [{"video_id": video_id, "duration": 600} for video_id in ids]

    def confirmed(self, *ids, ref=REF_A):
        return {video_id: {"has_cast": False, "digests": (ref,)} for video_id in ids}

    def test_only_the_hinted_slice_moves_and_the_rest_keeps_its_place(self):
        ordered, stats = apply_cover_hint(
            self.films("1", "2", "3", "4"), {"2": hint("2", band="480_959"), "4": hint("4")},
            confirmed=self.confirmed("2", "4"))
        self.assertEqual([film["video_id"] for film in ordered], ["4", "2", "1", "3"])
        self.assertEqual([film.get("priority") for film in ordered],
                         [USEFUL_COVER_PRIORITY, USEFUL_COVER_PRIORITY, None, None])
        self.assertEqual((stats["hinted"], stats["unhinted"]), (2, 2))

    def test_the_high_band_and_a_bigger_face_decide_between_hinted_films(self):
        ordered, _ = apply_cover_hint(
            self.films("small-high", "big-low", "big-high"),
            {"small-high": hint("small-high", band="ge_960", side=70),
             "big-low": hint("big-low", band="480_959", side=400),
             "big-high": hint("big-high", band="ge_960", side=400)},
            confirmed=self.confirmed("small-high", "big-low", "big-high"))
        self.assertEqual([film["video_id"] for film in ordered],
                         ["big-high", "small-high", "big-low"])

    def test_two_hints_that_measure_the_same_are_split_by_id_not_by_luck(self):
        hints = {"a": hint("a"), "b": hint("b", side=180)}
        first, _ = apply_cover_hint(self.films("b", "a"), hints, confirmed=self.confirmed("a", "b"))
        second, _ = apply_cover_hint(self.films("b", "a"), dict(reversed(list(hints.items()))),
                                     confirmed=self.confirmed("b", "a"))

        self.assertEqual(first, second)
        self.assertEqual([film["video_id"] for film in first], ["a", "b"])

    def test_the_id_tie_break_never_overrides_a_better_measured_cover(self):
        ordered, _ = apply_cover_hint(
            self.films("a", "z"), {"a": hint("a", band="480_959", side=80),
                                   "z": hint("z", band="ge_960", side=80)},
            confirmed=self.confirmed("a", "z"))
        self.assertEqual([film["video_id"] for film in ordered], ["z", "a"])

    def test_the_input_plan_is_left_alone(self):
        chosen = self.films("1", "2")
        apply_cover_hint(chosen, {"1": hint("1")}, confirmed=self.confirmed("1", "2"))
        self.assertEqual(chosen, [{"video_id": "1", "duration": 600},
                                  {"video_id": "2", "duration": 600}])

    def test_a_cover_that_changed_since_the_scan_is_reported_as_drift(self):
        ordered, stats = apply_cover_hint(self.films("1"), {"1": hint("1")},
                                          confirmed=self.confirmed("1", ref=REF_B))
        self.assertFalse(ordered[0]["cover_useful"])
        self.assertEqual(stats["cover_drift"], 1)

    def test_a_film_that_gained_a_cast_since_the_scan_is_not_promoted(self):
        _ordered, stats = apply_cover_hint(
            self.films("1"), {"1": hint("1")},
            confirmed={"1": {"has_cast": True, "digests": (REF_A,)}})
        self.assertEqual(stats["cast_present"], 1)

    def test_a_film_with_several_declared_covers_is_not_hinted(self):
        _ordered, stats = apply_cover_hint(
            self.films("1"), {"1": hint("1")},
            confirmed={"1": {"has_cast": False, "digests": (REF_A, REF_B)}})
        self.assertEqual(stats["cover_ambiguous"], 1)

    def test_a_film_that_lost_its_cover_row_is_not_hinted(self):
        _ordered, stats = apply_cover_hint(
            self.films("1"), {"1": hint("1")},
            confirmed={"1": {"has_cast": False, "digests": ()}})
        self.assertEqual(stats["cover_missing"], 1)

    def test_a_film_the_catalog_no_longer_has_is_not_hinted(self):
        _ordered, stats = apply_cover_hint(self.films("1"), {"1": hint("1")}, confirmed={})
        self.assertEqual(stats["film_missing"], 1)

    def test_the_band_sits_behind_people_and_ahead_of_the_plain_backlog(self):
        self.assertLess(100, USEFUL_COVER_PRIORITY)
        self.assertLess(USEFUL_COVER_PRIORITY, BACKFILL_PRIORITY)
        ordered, _ = apply_cover_hint(self.films("1"), {"1": hint("1")},
                                      confirmed=self.confirmed("1"))
        self.assertEqual(ordered[0]["priority"], USEFUL_COVER_PRIORITY)


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "no test database")
class LivePlanTest(PgTestCase):
    def _video(self, video_id, *, duration=600, cast=()):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, performers, categories, tags,"
            " duration, file_size_bytes) VALUES (%s, 'telegram', %s, %s::jsonb,"
            " '[]'::jsonb, '[]'::jsonb, %s, 90000000)",
            (video_id, "film " + video_id, json.dumps(list(cast)), duration))

    def _cover(self, video_id, *, digests=(REF_A,)):
        for index, digest in enumerate(digests):
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, artwork_source,"
                " artwork_sha256, artwork_width, artwork_height)"
                " VALUES (%s, %s, 'unknown', %s, 1920, 1080)",
                (f"film-{video_id}-{index}.mp4", video_id, digest + "0" * 52))

    def _fingerprinted(self, video_id):
        self.conn.execute(
            "INSERT INTO video_phash_provenance (video_id, fingerprint, generator_version,"
            " decoder_profile, submitted_by_user_id) VALUES (%s, '0123456789abcdef', %s, %s,"
            " 'test')",
            (video_id, PHASH_ALGORITHM_VERSION + ":" + PHASH_DECODER_PROFILE,
             PHASH_DECODER_PROFILE))
        self.conn.execute(
            "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
            " VALUES (%s, 'PHASH', '0123456789abcdef')", (video_id,))

    def setUp(self):
        super().setUp()
        self.hints = {"telegram:9:-100:1": hint("telegram:9:-100:1", side=200),
                      "telegram:9:-100:2": hint("telegram:9:-100:2", band="480_959", side=300)}

    def ids(self, films):
        return [film["video_id"] for film in films]

    def test_without_the_option_the_plan_is_the_plan_it_was_before(self):
        for index in (1, 2, 3):
            self._video(f"telegram:9:-100:{index}")
            self._cover(f"telegram:9:-100:{index}")
        self.conn.commit()

        report = plan(self.conn, limit=10, order="id")

        self.assertEqual(self.ids(report["candidates"]),
                         self.ids(candidates(self.conn, limit=10, order="id")))
        self.assertFalse(report["hint"]["requested"])
        self.assertFalse(report["hint"]["applied"])
        self.assertNotIn("priority", report["candidates"][0])
        self.assertNotIn("cover_useful", report["candidates"][0])

    def test_the_option_moves_only_confirmed_films_and_keeps_the_batch_size(self):
        for index in (1, 2, 3):
            self._video(f"telegram:9:-100:{index}")
            self._cover(f"telegram:9:-100:{index}")
        self.conn.commit()

        plain = plan(self.conn, limit=10, order="id")
        hinted = plan(self.conn, limit=10, order="id", prefer_useful_cover=True,
                      cover_hints=self.hints)

        # The hint decides a sequence, not a membership or a cost.
        self.assertEqual(plain["films"], hinted["films"])
        self.assertEqual(sorted(self.ids(plain["candidates"])),
                         sorted(self.ids(hinted["candidates"])))
        self.assertEqual(plain["estimate"], hinted["estimate"])
        self.assertEqual([(film["video_id"], film["cover_useful"])
                          for film in hinted["candidates"]],
                         [("telegram:9:-100:1", True), ("telegram:9:-100:2", True),
                          ("telegram:9:-100:3", False)])
        # The 960 band outranks the 480 band, and the one film with no hint at all
        # is still where the plain order left it.
        self.assertEqual(self.ids(hinted["candidates"])[2:], ["telegram:9:-100:3"])
        self.assertEqual((hinted["hint"]["hinted"], hinted["hint"]["unhinted"]), (2, 1))

    def test_a_film_that_was_last_in_the_base_order_ends_up_first(self):
        for index in (1, 2, 3):
            self._video(f"telegram:9:-100:{index}", duration=600 + index)
            self._cover(f"telegram:9:-100:{index}")
        self.conn.commit()

        # ``duration`` puts the 601 s film at the end of every batch; the hint on that
        # one film has to be visible at the head, or the option does nothing at all.
        plain = plan(self.conn, limit=10, order="duration")
        hinted = plan(self.conn, limit=10, order="duration", prefer_useful_cover=True,
                      cover_hints={"telegram:9:-100:1": hint("telegram:9:-100:1")})

        self.assertEqual(self.ids(plain["candidates"]), ["telegram:9:-100:3",
                                                        "telegram:9:-100:2",
                                                        "telegram:9:-100:1"])
        self.assertEqual(self.ids(hinted["candidates"]), ["telegram:9:-100:1",
                                                         "telegram:9:-100:3",
                                                         "telegram:9:-100:2"])
        self.assertEqual(hinted["candidates"][0]["priority"], USEFUL_COVER_PRIORITY)
        # A film the hint passed over keeps no priority of its own, so it is queued
        # under the plain background band rather than pushed anywhere.
        self.assertEqual([(film["video_id"], film.get("priority"), film["cover_useful"])
                          for film in hinted["candidates"][1:]],
                         [("telegram:9:-100:3", None, False),
                          ("telegram:9:-100:2", None, False)])

    def test_a_film_that_gained_its_cast_after_the_scan_is_not_promoted(self):
        self._video("telegram:9:-100:1", cast=["Someone"])
        self._cover("telegram:9:-100:1")
        self._video("telegram:9:-100:3")
        self._cover("telegram:9:-100:3")
        self.conn.commit()

        report = plan(self.conn, limit=10, order="id", prefer_useful_cover=True,
                      cover_hints=self.hints, include_with_cast=True)

        self.assertEqual(report["hint"]["cast_present"], 1)
        self.assertEqual(report["hint"]["hinted"], 0)
        self.assertFalse(report["candidates"][0]["cover_useful"])

    def test_a_replaced_cover_does_not_buy_a_place_in_the_queue(self):
        self._video("telegram:9:-100:1")
        self._cover("telegram:9:-100:1", digests=(REF_B,))
        self.conn.commit()

        report = plan(self.conn, limit=10, order="id", prefer_useful_cover=True,
                      cover_hints=self.hints)

        self.assertEqual(report["hint"]["cover_drift"], 1)
        self.assertFalse(report["candidates"][0]["cover_useful"])

    def test_the_confirmation_read_uses_the_cover_and_cast_the_catalog_holds(self):
        self._video("telegram:9:-100:1")
        self._cover("telegram:9:-100:1")
        self._video("telegram:9:-100:2")
        self._video("telegram:9:-100:3")
        self._cover("telegram:9:-100:3", digests=(REF_A, REF_B))
        self.conn.commit()

        confirmed = cover_confirmations(self.conn, ["telegram:9:-100:1", "telegram:9:-100:2",
                                                    "telegram:9:-100:3", "telegram:9:-100:404"])

        self.assertEqual(confirmed["telegram:9:-100:1"], {"has_cast": False, "digests": (REF_A,)})
        self.assertEqual(confirmed["telegram:9:-100:2"]["digests"], ())
        self.assertEqual(len(confirmed["telegram:9:-100:3"]["digests"]), 2)
        self.assertNotIn("telegram:9:-100:404", confirmed)

    def test_queueing_ranks_the_hinted_film_ahead_of_the_backlog_but_behind_a_person(self):
        for index in (1, 3, 5):
            self._video(f"telegram:9:-100:{index}")
            self._cover(f"telegram:9:-100:{index}")
        self.conn.commit()
        url = os.environ["TEST_DATABASE_URL"]
        chosen = plan(self.conn, limit=2, order="id", prefer_useful_cover=True,
                      cover_hints=self.hints)["candidates"]

        report = enqueue(url, chosen)
        self.conn.commit()

        self.assertEqual(report["queued"], 2)
        self.assertEqual([(item["video_id"], item["priority"]) for item in report["queued_films"]],
                         [("telegram:9:-100:1", USEFUL_COVER_PRIORITY),
                          ("telegram:9:-100:3", BACKFILL_PRIORITY)])
        self.assertEqual(dict(self.conn.execute(
            "SELECT video_id, priority FROM video_phash_jobs WHERE job_kind='phash'").fetchall()),
            {"telegram:9:-100:1": USEFUL_COVER_PRIORITY, "telegram:9:-100:3": BACKFILL_PRIORITY})

        from common import phash_jobs

        phash_jobs.enqueue(url, video_id="telegram:9:-100:5", duration_us=600_000_000,
                           algorithm_version=PHASH_ALGORITHM_VERSION,
                           decoder_profile=PHASH_DECODER_PROFILE, user_id="a-person")
        self.conn.commit()
        claimed = phash_jobs.claim_next(url)
        self.assertEqual(claimed["video_id"], "telegram:9:-100:5")
        self.assertLess(int(claimed["priority"]), USEFUL_COVER_PRIORITY)

    def test_a_hint_cannot_take_over_a_job_somebody_else_is_running(self):
        self._video("telegram:9:-100:1")
        self._cover("telegram:9:-100:1")
        self.conn.commit()
        url = os.environ["TEST_DATABASE_URL"]

        first = enqueue(url, [{"video_id": "telegram:9:-100:1", "duration": 600}],
                        priority=BACKFILL_PRIORITY)
        self.conn.commit()
        self.assertEqual(first["queued"], 1)

        again = enqueue(url, [{"video_id": "telegram:9:-100:1", "duration": 600,
                               "priority": USEFUL_COVER_PRIORITY}])
        self.conn.commit()

        self.assertEqual(again["queued"], 0)
        self.assertEqual([item["outcome"] for item in again["existing"]], ["existing"])
        self.assertEqual(int(self.conn.execute(
            "SELECT priority FROM video_phash_jobs WHERE job_kind='phash'").fetchone()[0]),
            BACKFILL_PRIORITY)

    def test_a_hint_never_looses_sight_of_the_daily_transfer_limit(self):
        from unittest.mock import patch

        from common import phash_backfill

        for index in (1, 2, 3):
            self._video(f"telegram:9:-100:{index}")
            self._cover(f"telegram:9:-100:{index}")
        self.conn.commit()

        self.assertEqual(
            plan(self.conn, limit=10, order="id", prefer_useful_cover=True,
                 cover_hints=self.hints)["estimate"]["daily_budget_bytes"],
            phash_backfill.daily_budget())
        with patch.dict(os.environ, {"TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET": "1234567890"}):
            self.assertEqual(
                plan(self.conn, limit=10, order="id",
                     prefer_useful_cover=True, cover_hints=self.hints)["estimate"]
                ["daily_budget_bytes"], 1_234_567_890)

    def test_a_viewers_playback_still_defers_this_exact_queue(self):
        from unittest.mock import patch

        from common import telegram_playback_activity, transfer_priority

        # A retired lease is normally held for a few seconds of seek grace; the test
        # asks only about the lease itself, so that window is closed here.
        with patch.dict(os.environ, {"TELEGRAM_PLAYBACK_GRACE_SECONDS": "0"}):
            self.assertFalse(transfer_priority.action_deferred("phash_generation"))
            handle = telegram_playback_activity.begin_playback()
            try:
                self.assertTrue(telegram_playback_activity.has_active_playback())
                self.assertTrue(transfer_priority.action_deferred("phash_generation"))
            finally:
                telegram_playback_activity.end_playback(handle)
            self.assertFalse(telegram_playback_activity.has_active_playback())
            self.assertFalse(transfer_priority.action_deferred("phash_generation"))

    def test_a_film_with_a_fingerprint_is_face_only_work_and_stays_out_of_the_plan(self):
        from common.face_only_analysis import FACE_ONLY_SOURCE, qualify

        self._video("telegram:9:-100:1")
        self._cover("telegram:9:-100:1")
        self._fingerprinted("telegram:9:-100:1")
        self.conn.commit()

        report = plan(self.conn, limit=10, order="id", prefer_useful_cover=True,
                      cover_hints=self.hints)

        self.assertEqual(report["films"], 0)
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM video_phash_jobs").fetchone()[0]), 0)
        self.assertEqual(int(self.conn.execute(
            "SELECT count(*) FROM video_face_analysis_jobs").fetchone()[0]), 0)
        # The fingerprinted film is still exactly what the separate route is for.
        ok, reason = qualify({"provider": "telegram", "duration": 600, "playable_state": "yes",
                              "availability": "available", "fingerprint_complete": True,
                              "phash_job_active": False, "has_cast": False})
        self.assertTrue(ok, reason)
        self.assertEqual(FACE_ONLY_SOURCE, "face-only")


class DryRunTest(PrivatePath):
    def test_the_dry_run_digest_describes_the_order(self):
        from tools import plan_phash_backfill as tool

        films = [{"video_id": "1", "duration": 60, "cover_useful": True, "priority": 180},
                 {"video_id": "2", "duration": 60, "cover_useful": False, "priority": 200}]

        self.assertEqual(tool.plan_digest(films), tool.plan_digest(list(films)))
        self.assertNotEqual(tool.plan_digest(films), tool.plan_digest(list(reversed(films))))

    def test_a_dry_run_plan_is_written_private_and_refuses_the_repository(self):
        from tools import plan_phash_backfill as tool

        report = {"order": "id", "hint": {"applied": True}, "estimate": {"bytes": None},
                  "candidates": [{"video_id": "telegram:9:-100:1", "duration": 60,
                                  "cover_useful": True, "priority": 180, "title": "x"}]}
        with self.assertRaises(SystemExit):
            tool.write_plan(Path(__file__).resolve().parents[1] / "leaked.json", report)

        written = Path(tool.write_plan(self.dir / "plan" / "plan.json", report))
        payload = json.loads(written.read_text(encoding="utf-8"))

        self.assertEqual(written.stat().st_mode & 0o777, 0o600)
        self.assertEqual(written.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(payload["mode"], "dry-run")
        self.assertEqual(payload["candidates"], [{"video_id": "telegram:9:-100:1",
                                                 "duration": 60, "cover_useful": True,
                                                 "priority": 180}])
        self.assertNotIn("title", json.dumps(payload))

    def test_the_option_defaults_to_off_and_names_no_production_write(self):
        from tools import plan_phash_backfill as tool

        args = tool.build_parser().parse_args([])
        self.assertFalse(args.prefer_useful_cover)
        self.assertFalse(args.apply)
        self.assertIsNone(args.plan_out)
        self.assertEqual(args.order, "popularity")
        self.assertEqual(args.limit, 50)

    def test_the_hint_document_says_what_it_is_not(self):
        self.assertIn("ordering hint", cover_useful_hint.__doc__.lower())
        self.assertIn("never", cover_useful_hint.__doc__.lower())


if __name__ == "__main__":
    unittest.main()
