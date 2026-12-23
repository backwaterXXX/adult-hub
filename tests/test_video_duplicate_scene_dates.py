"""Stage 9E: the scene match moves as one group through merge and undo.

Regression coverage for the Group B defect (merged keepers carrying a scene
match without its date) and for the undo protection rules: the whole
``scene_match_*`` group, including ``scene_matched_at``, must stay consistent
with the record it was taken from or restored to.
"""

import copy
import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime, timezone
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import psycopg
from pg_helper import PgTestCase
from test_support import load_sync_module
from tools.preview_scene_date_candidates import MATCH_GROUP_FIELDS
from tools.preview_scene_date_candidates import _fingerprint, classify_candidate
from tools.preview_scene_date_candidates import main as preview_main
from tools.preview_scene_date_candidates import run as run_preview

sync = load_sync_module()
from resolver.video_duplicates import enqueue_job

DONOR_DATE = 1730000000
KEEPER_OLD_DATE = 1600000000
LATER_DATE = 1740000000


class SceneDateTestCase(PgTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir_patch = patch.object(sync, "DATA_DIR", self.root)
        self.data_dir_patch.start()
        self.addCleanup(self.data_dir_patch.stop)
        self.db_path = self.db_url
        self.media = self.root / "library"
        self.media.mkdir()
        self.keeper = "telegram:-1001:2:scene-keeper"
        self.loser = "telegram:-1001:1:scene-loser"
        self._add_video(self.keeper)
        self._add_video(self.loser)

    def _add_video(self, video_id):
        sync.sync_unique_video({
            "id": video_id, "provider": "telegram",
            "provider_video_id": video_id[len("telegram:"):],
            "title": video_id, "duration": 600, "performers": [],
        }, set(), set(), self.media, self.conn)
        (self.media / (sync.stable_media_basename(video_id) + ".jpg")).write_bytes(b"thumb")

    def _confirm_duplicate(self, *ids):
        with self.conn:
            self.conn.executemany(
                "INSERT INTO video_fingerprints (video_id,algorithm,fingerprint) "
                "VALUES (%s,'OSHASH','0123456789abcdef') "
                "ON CONFLICT (video_id,algorithm) DO UPDATE SET fingerprint=EXCLUDED.fingerprint",
                [(value,) for value in ids],
            )

    def _set_scene(self, video_id, *, source=None, ext_id=None, url=None, conf=None, matched_at=None):
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET scene_match_source=%s, scene_match_external_id=%s, "
                "scene_match_url=%s, scene_match_confidence=%s, scene_matched_at=%s "
                "WHERE id=%s",
                (source, ext_id, url, conf, matched_at, video_id),
            )

    def _scene(self, video_id):
        row = self.conn.execute(
            "SELECT scene_match_source, scene_match_external_id, scene_match_url, "
            "scene_match_confidence, scene_matched_at FROM videos WHERE id=%s",
            (video_id,),
        ).fetchone()
        return {"source": row[0], "ext_id": row[1], "url": row[2], "conf": row[3], "matched_at": row[4]}

    def _decision_snapshot(self, loser_id):
        raw = self.conn.execute(
            "SELECT snapshot FROM video_duplicate_decisions WHERE loser_id=%s", (loser_id,)
        ).fetchone()[0]
        return json.loads(raw)

    def _run_hide(self, loser_ids):
        self._confirm_duplicate(self.keeper, *loser_ids)
        job_id = enqueue_job(self.db_path, "hide", {
            "keeper_id": self.keeper, "loser_ids": list(loser_ids),
        })
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id=%s", (job_id,),
        ).fetchone()[0], "done")
        return job_id

    def _run_undo(self, operation_id):
        job_id = enqueue_job(self.db_path, "undo", {"operation_id": operation_id})
        self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        return job_id


class TestMergeCarriesSceneDate(SceneDateTestCase):
    def test_merge_copies_scene_matched_at_with_the_donor_match(self):
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        self._run_hide([self.loser])

        self.assertEqual(self._scene(self.keeper), {
            "source": "stashdb:phash", "ext_id": "42",
            "url": "https://stash.example/42", "conf": 0.9, "matched_at": DONOR_DATE,
        })
        snap = self._decision_snapshot(self.loser)
        # Snapshots must tell the same story as the videos row: the donor kept its
        # date in its own record, the keeper before had none, after it has the donor's.
        self.assertEqual(snap["video"]["scene_matched_at"], DONOR_DATE)
        self.assertIsNone(snap["keeper_before"]["video"]["scene_matched_at"])
        self.assertEqual(snap["keeper_after"]["video"]["scene_matched_at"], DONOR_DATE)

    def test_merge_keeps_donor_null_instead_of_keeper_no_match_date_or_now(self):
        # Keeper carries a historical no_match stamp without a match; the donor is
        # matched but never recorded a date. The date belongs to the match, so the
        # donor's NULL moves over - not the stale stamp, not the current time.
        self._set_scene(self.keeper, matched_at=KEEPER_OLD_DATE)
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42")
        self._run_hide([self.loser])

        scene = self._scene(self.keeper)
        self.assertEqual(scene["ext_id"], "42")
        self.assertIsNone(scene["matched_at"])

    def test_merge_without_takeover_leaves_keeper_date_untouched(self):
        # A donor whose match is only a no_match stamp must not move any date, and
        # a keeper that already owns a scene match keeps its own record.
        self._set_scene(self.keeper, source="stashdb:oshash", ext_id="11",
                        url="https://stash.example/11", conf=0.8, matched_at=DONOR_DATE)
        second = "telegram:-1001:3:scene-other-loser"
        self._add_video(second)
        self._set_scene(self.loser, matched_at=KEEPER_OLD_DATE)  # no_match shape
        self._set_scene(second, source="theporndb:phash", ext_id="22",
                        url="https://porndb.example/22", conf=0.7, matched_at=KEEPER_OLD_DATE)
        self._run_hide([self.loser, second])

        self.assertEqual(self._scene(self.keeper), {
            "source": "stashdb:oshash", "ext_id": "11",
            "url": "https://stash.example/11", "conf": 0.8, "matched_at": DONOR_DATE,
        })

    def test_first_donor_wins_the_whole_match_group(self):
        first_matched = "telegram:-1001:3:scene-first-donor"
        self._add_video(first_matched)
        self._set_scene(first_matched, source="stashdb:title_exact", ext_id="11",
                        url="https://stash.example/11", conf=0.6, matched_at=KEEPER_OLD_DATE)
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        # The payload order decides which donor is merged first; the first donor
        # with a scene match wins and its date has to come from the same record.
        self._run_hide([first_matched, self.loser])

        self.assertEqual(self._scene(self.keeper), {
            "source": "stashdb:title_exact", "ext_id": "11",
            "url": "https://stash.example/11", "conf": 0.6, "matched_at": KEEPER_OLD_DATE,
        })
        snap = self._decision_snapshot(self.loser)
        self.assertEqual(snap["keeper_after"]["video"]["scene_matched_at"], KEEPER_OLD_DATE)


class TestUndoRestoresSceneDate(SceneDateTestCase):
    def test_undo_restores_the_whole_group_with_the_old_date(self):
        self._set_scene(self.keeper, matched_at=KEEPER_OLD_DATE)  # stale no_match stamp
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        hide_id = self._run_hide([self.loser])
        self.assertEqual(self._scene(self.keeper)["matched_at"], DONOR_DATE)

        self._run_undo(hide_id)
        self.assertEqual(self._scene(self.keeper), {
            "source": None, "ext_id": None, "url": None, "conf": None,
            "matched_at": KEEPER_OLD_DATE,
        })
        # The retired donor comes back with its own date untouched.
        self.assertEqual(self._scene(self.loser)["matched_at"], DONOR_DATE)

    def test_undo_restores_explicit_null_keeper_date(self):
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        hide_id = self._run_hide([self.loser])
        self.assertEqual(self._scene(self.keeper)["matched_at"], DONOR_DATE)

        self._run_undo(hide_id)
        self.assertIsNone(self._scene(self.keeper)["matched_at"])
        self.assertIsNone(self._scene(self.keeper)["ext_id"])

    def test_undo_keeps_scene_group_when_the_id_changed_after_merge(self):
        self._set_scene(self.keeper, matched_at=KEEPER_OLD_DATE)
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        hide_id = self._run_hide([self.loser])

        # A later scraper re-match rewrote the whole group; undo must not weld the
        # pre-merge date onto the newer scene id (nor the other way round).
        self._set_scene(self.keeper, source="theporndb:phash", ext_id="99",
                        url="https://porndb.example/99", conf=0.5, matched_at=LATER_DATE)
        self._run_undo(hide_id)

        self.assertEqual(self._scene(self.keeper), {
            "source": "theporndb:phash", "ext_id": "99",
            "url": "https://porndb.example/99", "conf": 0.5, "matched_at": LATER_DATE,
        })
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM videos WHERE id=%s", (self.loser,)).fetchone())

    def test_undo_keeps_scene_group_when_only_the_date_changed_after_merge(self):
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        hide_id = self._run_hide([self.loser])

        # A person corrected only the stamp. Restoring the other fields alone would
        # pair the pre-merge (empty) match with this newer date, so the group stays.
        self._set_scene(self.keeper, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=LATER_DATE)
        self._run_undo(hide_id)

        self.assertEqual(self._scene(self.keeper), {
            "source": "stashdb:phash", "ext_id": "42",
            "url": "https://stash.example/42", "conf": 0.9, "matched_at": LATER_DATE,
        })

    def test_undo_of_legacy_snapshot_without_date_key_leaves_date_untouched(self):
        self._set_scene(self.keeper, matched_at=KEEPER_OLD_DATE)
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        hide_id = self._run_hide([self.loser])

        # Emulate a snapshot written before the field was tracked: the key is gone
        # from both keeper states, so undo has no evidence for a date and must not
        # invent one (a missing key is not an explicit NULL).
        snap = self._decision_snapshot(self.loser)
        snap["keeper_before"]["video"].pop("scene_matched_at")
        snap["keeper_after"]["video"].pop("scene_matched_at")
        with self.conn:
            self.conn.execute(
                "UPDATE video_duplicate_decisions SET snapshot=%s WHERE loser_id=%s",
                (json.dumps(snap), self.loser),
            )
        self._run_undo(hide_id)

        keeper = self._scene(self.keeper)
        self.assertIsNone(keeper["ext_id"])       # group fields with evidence restore
        self.assertIsNone(keeper["source"])
        self.assertEqual(keeper["matched_at"], DONOR_DATE)  # unknown before -> untouched

    def test_undo_rollback_leaves_keeper_and_loser_rows_untouched(self):
        self._set_scene(self.loser, source="stashdb:phash", ext_id="42",
                        url="https://stash.example/42", conf=0.9, matched_at=DONOR_DATE)
        hide_id = self._run_hide([self.loser])

        undo_id = enqueue_job(self.db_path, "undo", {"operation_id": hide_id})
        with patch("sync.duplicate_job_undo._restore_keeper_video_fields",
                   side_effect=RuntimeError("boom")):
            sync.process_video_duplicate_jobs(self.conn, self.media)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id=%s", (undo_id,),
        ).fetchone()[0], "failed")
        # The catalog transaction rolled back: the merge is still intact, the
        # donor row was not re-inserted next to a half-restored keeper.
        self.assertEqual(self._scene(self.keeper)["matched_at"], DONOR_DATE)
        self.assertEqual(self._scene(self.keeper)["ext_id"], "42")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM videos WHERE id=%s", (self.loser,)).fetchone())


class TestSceneDatePreviewTool(SceneDateTestCase):
    """The dry-run preview: buckets on synthetic data, verified read-only, no writes."""

    def _decision(self, keeper_id, loser_id, video, keeper_after=None, state="active",
                  created_at=1700000000):
        snapshot = {"video": video}
        if keeper_after is not None:
            snapshot["keeper_after"] = keeper_after
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions "
                "(loser_id,keeper_id,operation_id,state,created_at,snapshot) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (loser_id, keeper_id, f"synthetic-{loser_id}", state, created_at,
                 json.dumps(snapshot)),
            )

    def _group(self, source, ext_id, url=None, conf=None, matched_at=None):
        return {
            "scene_match_source": source, "scene_match_external_id": ext_id,
            "scene_match_url": url, "scene_match_confidence": conf,
            "scene_matched_at": matched_at,
        }

    def _donor_video(self, donor_id, source, ext_id, **kw):
        video = self._group(source, ext_id, **kw)
        video["id"] = donor_id
        return video

    def _fixture_keepers(self):
        created = []
        pairs = {
            "preview-resolvable": ("stashdb:phash", "42", "https://stash.example/42", 0.9),
            "preview-conflict": ("stashdb:phash", "43", None, None),
            "preview-ambiguous": ("stashdb:phash", "44", None, None),
            "preview-null-date": ("stashdb:phash", "45", None, None),
            "preview-no-key": ("stashdb:phash", "46", None, None),
            "preview-partial": ("stashdb:phash", "47", None, None),
            "preview-undone": ("stashdb:phash", "48", None, None),
            "preview-no-claim": ("stashdb:phash", "49", None, None),
            "preview-protected": ("stashdb:phash", "50", "https://stash.example/50", 0.8),
            "preview-no-after": ("stashdb:phash", "51", None, None),
        }
        for suffix, (source, ext_id, url, conf) in pairs.items():
            video_id = f"telegram:-1001:7:{suffix}"
            self._add_video(video_id)
            self._set_scene(video_id, source=source, ext_id=ext_id, url=url, conf=conf)
            created.append(video_id)

        resolvable_after = self._group("stashdb:phash", "42",
                                       "https://stash.example/42", 0.9, None)
        self._decision("telegram:-1001:7:preview-resolvable", "telegram:-1009:1:d-a",
                       self._donor_video("telegram:-1009:1:d-a", "stashdb:phash", "42",
                                         url="https://stash.example/42", conf=0.9,
                                         matched_at=DONOR_DATE),
                       keeper_after={"video": resolvable_after})
        # A second, consistent donor at the same newest stamp must not create
        # ambiguity nor an order-dependent verdict: its keeper_after proves the
        # same complete group.
        self._decision("telegram:-1001:7:preview-resolvable", "telegram:-1009:1:d-b",
                       self._donor_video("telegram:-1009:1:d-b", "stashdb:phash", "42",
                                         url="https://stash.example/42", conf=0.9,
                                         matched_at=DONOR_DATE),
                       keeper_after={"video": resolvable_after})

        conflict_id = "telegram:-1001:7:preview-conflict"
        self._decision(conflict_id, "telegram:-1009:2:d-c1",
                       self._donor_video("telegram:-1009:2:d-c1", "stashdb:phash", "43"))
        self._decision(conflict_id, "telegram:-1009:2:d-c2",
                       self._donor_video("telegram:-1009:2:d-c2", "theporndb:phash", "99"))

        ambiguous_id = "telegram:-1001:7:preview-ambiguous"
        self._decision(ambiguous_id, "telegram:-1009:3:d-m1",
                       self._donor_video("telegram:-1009:3:d-m1", "stashdb:phash", "44",
                                         matched_at=1600000000))
        # The newest matching donor carries the complete keeper_after proof; the
        # distinct donor dates still block any recovery.
        self._decision(ambiguous_id, "telegram:-1009:3:d-m2",
                       self._donor_video("telegram:-1009:3:d-m2", "stashdb:phash", "44",
                                         matched_at=1700000000),
                       keeper_after={"video": self._group("stashdb:phash", "44")},
                       created_at=1700000001)

        null_date_id = "telegram:-1001:7:preview-null-date"
        self._decision(null_date_id, "telegram:-1009:4:d-n",
                       self._donor_video("telegram:-1009:4:d-n", "stashdb:phash", "45",
                                         matched_at=None),
                       keeper_after={"video": self._group("stashdb:phash", "45")})

        no_key_id = "telegram:-1001:7:preview-no-key"
        no_key_video = self._donor_video("telegram:-1009:5:d-k", "stashdb:phash", "46")
        del no_key_video["scene_matched_at"]  # old snapshot predates the tracked stamp
        self._decision(no_key_id, "telegram:-1009:5:d-k", no_key_video)

        partial_id = "telegram:-1001:7:preview-partial"
        partial_video = {"id": "telegram:-1009:6:d-p", "scene_match_source": "stashdb:phash"}
        self._decision(partial_id, "telegram:-1009:6:d-p", partial_video)

        undone_id = "telegram:-1001:7:preview-undone"
        self._decision(undone_id, "telegram:-1009:7:d-u",
                       self._donor_video("telegram:-1009:7:d-u", "stashdb:phash", "48",
                                         matched_at=DONOR_DATE),
                       state="undone")

        no_claim_id = "telegram:-1001:7:preview-no-claim"
        self._decision(no_claim_id, "telegram:-1009:8:d-x",
                       {"id": "telegram:-1009:8:d-x", "scene_matched_at": DONOR_DATE})

        protected_id = "telegram:-1001:7:preview-protected"
        self._decision(protected_id, "telegram:-1009:9:d-e",
                       self._donor_video("telegram:-1009:9:d-e", "stashdb:phash", "50",
                                         url="https://stash.example/50", conf=0.8,
                                         matched_at=DONOR_DATE),
                       keeper_after={"video": self._group("stashdb:phash", "50",
                                                          "https://edited.example/50", 0.8, None)})

        # A matching donor with a date but no keeper_after proves nothing about
        # later edits; it must not resolve (review Step 5, finding 5).
        no_after_id = "telegram:-1001:7:preview-no-after"
        self._decision(no_after_id, "telegram:-1009:10:d-f",
                       self._donor_video("telegram:-1009:10:d-f", "stashdb:phash", "51",
                                         matched_at=DONOR_DATE))

        # Non-candidates must not enter the report at all.
        for suffix, kw in {
            "preview-dated": {"source": "stashdb:phash", "ext_id": "60", "matched_at": DONOR_DATE},
            "preview-src-only": {"source": "stashdb:phash"},
            "preview-ext-only": {"ext_id": "61"},
        }.items():
            video_id = f"telegram:-1001:8:{suffix}"
            self._add_video(video_id)
            self._set_scene(video_id, **kw)
            created.append(video_id)
        return created

    def test_report_buckets_candidates_by_disjoint_evidence(self):
        self._fixture_keepers()
        expected = {
            "telegram:-1001:7:preview-resolvable": "resolvable",
            "telegram:-1001:7:preview-conflict": "conflicting_donor",
            "telegram:-1001:7:preview-ambiguous": "ambiguous_dates",
            "telegram:-1001:7:preview-null-date": "donor_without_date",
            "telegram:-1001:7:preview-no-key": "incomplete_evidence",
            "telegram:-1001:7:preview-partial": "incomplete_evidence",
            "telegram:-1001:7:preview-undone": "no_active_donor",
            "telegram:-1001:7:preview-no-claim": "no_matching_donor",
            "telegram:-1001:7:preview-protected": "protected_later_edit",
            "telegram:-1001:7:preview-no-after": "incomplete_evidence",
        }
        report = run_preview(self.db_url, limit=50, statement_timeout=30)
        self.assertEqual(report["candidates"], len(expected))
        self.assertTrue(report["buckets_disjoint"])
        self.assertEqual(report["matrix"]["date=0/source=1/external=1"], len(expected))
        self.assertEqual(report["buckets"], {
            "resolvable": 1, "conflicting_donor": 1, "ambiguous_dates": 1,
            "donor_without_date": 1, "incomplete_evidence": 3, "no_active_donor": 1,
            "no_matching_donor": 1, "protected_later_edit": 1,
        })
        for video_id, bucket in expected.items():
            self.assertIn(_fingerprint(video_id), report["bucket_id_fingerprints"][bucket],
                          f"{bucket} must list the fingerprinted keeper")

    def test_preview_repeats_and_writes_nothing(self):
        self._fixture_keepers()
        guard = self.conn.execute(
            "SELECT count(*), md5(coalesce(string_agg(snapshot, '' ORDER BY loser_id), '')) "
            "FROM video_duplicate_decisions").fetchone()
        videos_guard = self.conn.execute(
            "SELECT count(*), md5(coalesce(string_agg(scene_match_external_id, '' "
            "ORDER BY id), '')) FROM videos").fetchone()
        first = run_preview(self.db_url, limit=10, statement_timeout=30)
        second = run_preview(self.db_url, limit=10, statement_timeout=30)
        self.assertEqual(first, second)
        self.assertEqual(guard, self.conn.execute(
            "SELECT count(*), md5(coalesce(string_agg(snapshot, '' ORDER BY loser_id), '')) "
            "FROM video_duplicate_decisions").fetchone())
        self.assertEqual(videos_guard, self.conn.execute(
            "SELECT count(*), md5(coalesce(string_agg(scene_match_external_id, '' "
            "ORDER BY id), '')) FROM videos").fetchone())

    def test_read_only_transaction_rejects_any_write_attempt(self):
        self._fixture_keepers()

        def attempt_write(conn, *, limit):
            conn.execute("UPDATE videos SET title=%s WHERE id=%s",
                         ("rewritten", "telegram:-1001:7:preview-resolvable"))
            return {}

        with patch("tools.preview_scene_date_candidates.collect", side_effect=attempt_write):
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                run_preview(self.db_url, limit=1, statement_timeout=30)
        self.assertEqual(self.conn.execute(
            "SELECT title FROM videos WHERE id=%s",
            ("telegram:-1001:7:preview-resolvable",)).fetchone()[0],
            "telegram:-1001:7:preview-resolvable")

    def test_main_output_hides_raw_identifiers(self):
        created = self._fixture_keepers()
        stdout = io.StringIO()
        with patch.dict(os.environ, {"DATABASE_URL": self.db_url}):
            with redirect_stdout(stdout):
                self.assertEqual(preview_main(["--limit", "50"]), 0)
        printed = stdout.getvalue()
        report = json.loads(printed)
        self.assertTrue(report["ok"])
        self.assertTrue(report["read_only_verified"])
        for video_id in created:
            self.assertNotIn(video_id.split(":")[-1], printed)
        self.assertIn(_fingerprint("telegram:-1001:7:preview-resolvable"), printed)


class TestNewestKeeperAfterProof(unittest.TestCase):
    """Step 5 fix: a missing or partial keeper_after is never proof of "no later edit".

    Only the newest matching donor(s) record the keeper state after the merge.
    Their keeper_after.video must carry all five group keys with sane types; an
    absent, broken or partial proof lands in incomplete_evidence and must not
    fall back to an older snapshot. Ties must agree regardless of row order.
    """

    STAMP_1 = datetime(2023, 1, 1, tzinfo=timezone.utc)
    STAMP_2 = datetime(2023, 2, 1, tzinfo=timezone.utc)
    FULL_AFTER = {"video": {
        "scene_match_source": "stashdb:phash", "scene_match_external_id": "42",
        "scene_match_url": "https://stash.example/42", "scene_match_confidence": 0.9,
        "scene_matched_at": None,
    }}

    def _candidate(self):
        return {"id": "keeper-1", "source": "stashdb:phash", "ext_id": "42",
                "url": "https://stash.example/42", "conf": 0.9}

    def _donor(self, loser="d1", *, date=DONOR_DATE, keeper_after=None, created_at=None):
        video = {"scene_match_source": "stashdb:phash", "scene_match_external_id": "42",
                 "scene_match_url": "https://stash.example/42",
                 "scene_match_confidence": 0.9, "scene_matched_at": date}
        snapshot = {"video": video}
        if keeper_after is not None:
            snapshot["keeper_after"] = copy.deepcopy(keeper_after)
        return (loser, json.dumps(snapshot), created_at or self.STAMP_1)

    def _classify(self, *donors):
        return classify_candidate(self._candidate(), list(donors))

    def test_matching_donor_without_keeper_after_is_incomplete_not_resolvable(self):
        self.assertEqual(self._classify(self._donor()), "incomplete_evidence")

    def test_keeper_after_without_usable_video_is_incomplete(self):
        for after in ({}, {"video": None}, {"video": "broken"}, {"video": []}):
            with self.subTest(after=after):
                self.assertEqual(
                    self._classify(self._donor(keeper_after=after)), "incomplete_evidence")

    def test_empty_keeper_after_video_map_is_incomplete(self):
        self.assertEqual(
            self._classify(self._donor(keeper_after={"video": {}})), "incomplete_evidence")

    def test_missing_each_group_key_is_incomplete(self):
        for field in MATCH_GROUP_FIELDS:
            after = copy.deepcopy(self.FULL_AFTER)
            del after["video"][field]
            with self.subTest(field=field):
                self.assertEqual(self._classify(self._donor(keeper_after=after)),
                                 "incomplete_evidence")

    def test_invalid_keeper_after_value_types_are_incomplete(self):
        for field, bad in (("scene_matched_at", "yesterday"), ("scene_matched_at", True),
                           ("scene_match_confidence", "0.9"), ("scene_match_confidence", True),
                           ("scene_match_source", 7), ("scene_match_url", {"u": 1})):
            after = copy.deepcopy(self.FULL_AFTER)
            after["video"][field] = bad
            with self.subTest(field=field, bad=bad):
                self.assertEqual(self._classify(self._donor(keeper_after=after)),
                                 "incomplete_evidence")

    def test_complete_consistent_group_with_null_date_resolves(self):
        self.assertEqual(
            self._classify(self._donor(keeper_after=self.FULL_AFTER)), "resolvable")

    def test_newest_incomplete_does_not_fall_back_to_older_complete_proof(self):
        older = self._donor("d-old", keeper_after=self.FULL_AFTER, created_at=self.STAMP_1)
        newest = self._donor("d-new", created_at=self.STAMP_2)
        self.assertEqual(self._classify(older, newest), "incomplete_evidence")
        self.assertEqual(self._classify(newest, older), "incomplete_evidence")

    def test_newest_complete_ignores_older_missing_proof(self):
        older = self._donor("d-old", created_at=self.STAMP_1)
        newest = self._donor("d-new", keeper_after=self.FULL_AFTER, created_at=self.STAMP_2)
        self.assertEqual(self._classify(older, newest), "resolvable")
        self.assertEqual(self._classify(newest, older), "resolvable")

    def test_tied_complete_proofs_resolve_in_any_row_order(self):
        first = self._donor("d-a", keeper_after=self.FULL_AFTER)
        second = self._donor("d-b", keeper_after=self.FULL_AFTER)
        self.assertEqual(self._classify(first, second), "resolvable")
        self.assertEqual(self._classify(second, first), "resolvable")

    def test_tied_partial_proof_is_incomplete_in_any_row_order(self):
        good = self._donor("d-a", keeper_after=self.FULL_AFTER)
        partial = copy.deepcopy(self.FULL_AFTER)
        del partial["video"]["scene_match_confidence"]
        bad = self._donor("d-b", keeper_after=partial)
        self.assertEqual(self._classify(good, bad), "incomplete_evidence")
        self.assertEqual(self._classify(bad, good), "incomplete_evidence")

    def test_tied_mismatch_protects_in_any_row_order(self):
        good = self._donor("d-a", keeper_after=self.FULL_AFTER)
        edited = copy.deepcopy(self.FULL_AFTER)
        edited["video"]["scene_match_url"] = "https://edited.example/42"
        bad = self._donor("d-b", keeper_after=edited)
        self.assertEqual(self._classify(good, bad), "protected_later_edit")
        self.assertEqual(self._classify(bad, good), "protected_later_edit")

    def test_single_field_later_change_protects_whole_group(self):
        for field, value in (("scene_match_url", "https://edited.example/42"),
                             ("scene_match_confidence", 0.5),
                             ("scene_matched_at", LATER_DATE)):
            after = copy.deepcopy(self.FULL_AFTER)
            after["video"][field] = value
            with self.subTest(field=field):
                self.assertEqual(self._classify(self._donor(keeper_after=after)),
                                 "protected_later_edit")

    def test_non_datetime_stamp_is_incomplete(self):
        self.assertEqual(
            self._classify(self._donor(keeper_after=self.FULL_AFTER, created_at="1700000000")),
            "incomplete_evidence")

    def test_conflicts_and_ambiguity_keep_rejecting(self):
        # A donor with a different pair still conflicts even when keeper_after is fine.
        conflicting = copy.deepcopy(self.FULL_AFTER)
        donor_conflict = self._donor("d-c", keeper_after=conflicting)
        other = ("d-x", json.dumps({"video": {"scene_match_source": "theporndb:phash",
                                              "scene_match_external_id": "99"}}), self.STAMP_1)
        self.assertEqual(self._classify(donor_conflict, other), "conflicting_donor")
        # Two distinct donor dates remain ambiguous when the newest proof is complete.
        late = self._donor("d-l", date=LATER_DATE, keeper_after=self.FULL_AFTER,
                           created_at=self.STAMP_2)
        self.assertEqual(self._classify(donor_conflict, late), "ambiguous_dates")


if __name__ == "__main__":
    unittest.main()
