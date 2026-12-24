"""Etap 6 (§10.2): enrichment values must survive a later synchronisation.

Reproduces the loss reported in ``docs/local/raport-efficient-etap6-preview.md``
section 10.2 and ``docs/ROADMAP.md:110``: ``metadata_enrichment apply`` writes
``videos`` but registers nothing, so the next trusted scene sync (and the
library flush for categories/tags) overwrites the filled value again.

Run against a disposable PostgreSQL database only:
    PYTHONPATH=".:tests" ADULT_HUB_REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=... \
        python -m unittest -v tests.test_metadata_enrichment_sync_guard
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from common.metadata_enrichment import (
    apply_enrichment_batch,
    approve_enrichment_plan,
    plan_enrichment_batch,
    rollback_enrichment_batch,
)
from tests.pg_helper import PgTestCase


def _audit_changes(conn, event_key: str) -> dict:
    """Decoded ``admin_audit_events.changes`` for one batch marker."""
    raw = conn.execute(
        "SELECT changes FROM admin_audit_events WHERE event_key = %s", (event_key,)
    ).fetchone()[0]
    return raw if isinstance(raw, dict) else json.loads(raw)


class EnrichmentSyncGuardTest(PgTestCase):
    """The full cycle: apply -> trusted sync -> manual edit -> rollback."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.media_dir = Path(tmp.name) / "media"
        self.media_dir.mkdir()

    # ---------------------------------------------------------------- fixtures

    def _seed_keeper(self, video_id: str, *, scene_ext: str, title: str = "Kept title",
                     plot: str = "", studio: str = "", categories=None, tags=None,
                     scene_source: str = "stashdb") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, plot, studio, categories, tags, "
                "performers, thumbnail, duration, scene_match_source, scene_match_external_id, "
                "first_seen) "
                "VALUES (%s, 'telegram', %s, %s, %s, %s, %s, %s, "
                "'https://cdn.example/t.jpg', 1800, %s, %s, '2026-01-01 12:00:00+00')",
                (video_id, title, plot, studio,
                 Jsonb(list(categories or [])), Jsonb(list(tags or [])),
                 Jsonb([]), scene_source, scene_ext),
            )
            # A trusted sync also refreshes artwork, so the library file must exist.
            (self.media_dir / f"{video_id}.jpg").write_bytes(b"poster")
            self.conn.execute(
                "INSERT INTO synced_files (file_path, video_id, category) VALUES (%s, %s, 'video')",
                (f"{video_id}.jpg", video_id),
            )

    def _seed_identical_donor(self, keeper_id: str, donor_id: str, scene_ext: str,
                              **values: Any) -> None:
        video = {"id": donor_id, "duration": 1800, "scene_match_source": "stashdb",
                 "scene_match_external_id": scene_ext}
        video.update(values)
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions "
                "(loser_id, keeper_id, operation_id, state, created_at, snapshot, evidence) "
                "VALUES (%s, %s, 'op-guard', 'active', CURRENT_TIMESTAMP, %s, 'same_scene')",
                (donor_id, keeper_id, json.dumps({"video": video})),
            )

    def _apply(self, batch_id: str, video_id: str) -> dict[str, Any]:
        preview = plan_enrichment_batch(
            self.conn, batch_id=batch_id, video_limit=5, scan_limit=50,
            conflict_limit=20, video_ids=[video_id],
        )
        approve_enrichment_plan(self.conn, preview, expected_hash=preview["plan_hash"])
        result = apply_enrichment_batch(self.conn, batch_id=batch_id, plan_hash=preview["plan_hash"])
        self.conn.commit()
        return result

    def _row(self, video_id: str, *columns: str):
        row = self.conn.execute(
            f"SELECT {', '.join(columns)} FROM videos WHERE id = %s", (video_id,)
        ).fetchone()
        return row[0] if len(columns) == 1 else row

    def _lists(self, video_id: str, *columns: str):
        row = self.conn.execute(
            f"SELECT {', '.join(columns)}::text FROM videos WHERE id = %s", (video_id,)
        ).fetchone()
        values = [json.loads(v) if v is not None else None for v in (row if len(columns) > 1 else (row[0],))]
        return tuple(values) if len(columns) > 1 else values[0]

    def _trusted_scene_sync(self, video_id: str, **scene) -> None:
        """One trusted fingerprint scene match, exactly as the nightly sync applies it."""
        from sync.scene_scraper_models import ScrapedScene
        from sync.scene_scraper_apply import _apply_matched_scene

        matched = ScrapedScene(
            title=scene.get("title", ""), plot=scene.get("plot", ""),
            studio=scene.get("studio", ""), date=scene.get("date_released", ""),
            performers=scene.get("performers", []), tags=scene.get("tags", []),
            external_id="scene-9", url="https://stashdb.example/scene-9",
            confidence=0.99, source="stashdb:phash",
        )
        with self.conn:
            _apply_matched_scene(self.conn, self.media_dir, video_id, matched, strict_media=False)

    def _library_flush(self, video_id: str, *, title: str, genres, tags) -> None:
        """One catalog flush row, exactly as ``flush_collected`` persists it."""
        from sync.video_persistence import persist_prepared_video

        prepared = {
            "comp_id": video_id, "provider": "telegram", "title": title,
            "video": {"duration": 1800, "performers": [], "thumbnail": "", "studio": "",
                      "source_text": "", "source_filename": "", "performer_resolution": None},
            "genres": list(genres), "tags": list(tags), "studio": "",
            "jpg_file": self.media_dir / "flush.jpg", "thumb_url": "",
        }
        with self.conn:
            persist_prepared_video(self.conn, prepared, time_fn=lambda: 1700000000.0)

    def _manual_edit(self, video_id: str, fields: dict) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision, updated_at) "
                "VALUES (%s, %s, 1, CURRENT_TIMESTAMP) "
                "ON CONFLICT (video_id) DO UPDATE SET fields = %s, revision = video_metadata_overrides.revision + 1",
                (video_id, Jsonb(fields), Jsonb(fields)),
            )
            self.conn.execute(
                "UPDATE videos SET studio = %s WHERE id = %s",
                (fields.get("studio", self._row(video_id, "studio")), video_id),
            )

    def _junction(self, video_id: str) -> list[str]:
        return sorted(row[0] for row in self.conn.execute(
            "SELECT category FROM video_categories WHERE video_id = %s", (video_id,)
        ).fetchall())

    def _seed_guard(self, video_id: str, field: str, batch_id: str, value) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_enrichment_guards"
                " (video_id, field, batch_id, applied_value) VALUES (%s, %s, %s, %s)",
                (video_id, field, batch_id, Jsonb(value)),
            )

    def _guards(self, video_id: str) -> dict[str, str]:
        return {str(row[0]): str(row[1]) for row in self.conn.execute(
            "SELECT field, batch_id FROM video_metadata_enrichment_guards"
            " WHERE video_id = %s", (video_id,)).fetchall()}

    def _title_cleanup(self, video_id: str) -> None:
        """One pass of the scheduled library-sync title stage over one video."""
        from sync.telegram_title_cleanup import _clean_title_row, _fetch_title_batch

        rows, _more = _fetch_title_batch(self.conn, "1970-01-01T00:00:00+00:00", "", 50)
        row = next(r for r in rows if str(r[0]) == video_id)
        _clean_title_row(self.conn, row, lambda value: value.strip("#").lower(), set(), set())

    # ------------------------------------------------------------------- tests

    def test_apply_fills_the_empty_fields(self) -> None:
        self._seed_keeper("gk-fill", scene_ext="s-fill")
        self._seed_identical_donor("gk-fill", "gd-fill", "s-fill", plot="Donor plot",
                                   studio="Donor Studio")
        result = self._apply("guard-fill", "gk-fill")
        self.assertEqual(result["applied_videos"], 1)
        self.assertEqual(result["applied_fields"], 2)
        self.assertEqual(self._row("gk-fill", "plot", "studio"), ("Donor plot", "Donor Studio"))

    def test_trusted_sync_must_not_overwrite_enriched_fields(self) -> None:
        """§10.2: a later trusted scene match must leave the filled fields alone."""
        self._seed_keeper("gk-sync", scene_ext="s-sync")
        self._seed_identical_donor("gk-sync", "gd-sync", "s-sync", plot="Donor plot",
                                   studio="Donor Studio")
        self._apply("guard-sync", "gk-sync")
        self._trusted_scene_sync("gk-sync", plot="Scraped plot", studio="Scraped Studio",
                                 title="Scraped title")
        self.assertEqual(
            self._row("gk-sync", "plot", "studio"), ("Donor plot", "Donor Studio"),
            "enrichment-filled plot/studio were overwritten by the next trusted sync",
        )

    def test_flush_must_not_overwrite_enriched_categories_and_tags(self) -> None:
        """ROADMAP:110: the library flush overwrites categories/tags unconditionally."""
        self._seed_keeper("gk-cat", scene_ext="s-cat")
        self._seed_identical_donor("gk-cat", "gd-cat", "s-cat",
                                   categories=["Drama", "Solo"], tags=["tag-donor"])
        result = self._apply("guard-cat", "gk-cat")
        self.assertEqual(result["applied_fields"], 2)
        self.assertEqual(self._lists("gk-cat", "categories"), ["Drama", "Solo"])
        self.assertEqual(self._junction("gk-cat"), ["Drama", "Solo"])

        self._library_flush("gk-cat", title="Kept title", genres=["Amateur"], tags=["tag-flush"])

        self.assertEqual(
            self._lists("gk-cat", "categories"), ["Drama", "Solo"],
            "enrichment-filled categories were replaced by the next library flush",
        )
        self.assertEqual(
            self._lists("gk-cat", "tags"), ["tag-donor"],
            "enrichment-filled tags were replaced by the next library flush",
        )
        self.assertEqual(self._junction("gk-cat"), ["Drama", "Solo"])

    def test_later_manual_edit_still_wins_over_sync(self) -> None:
        """A human edit is protected exactly as an enrichment value is - and stays."""
        self._seed_keeper("gk-man", scene_ext="s-man")
        self._seed_identical_donor("gk-man", "gd-man", "s-man", plot="Donor plot",
                                   studio="Donor Studio")
        self._apply("guard-man", "gk-man")
        self._manual_edit("gk-man", {"studio": "Human Studio"})
        self._trusted_scene_sync("gk-man", studio="Scraped Studio")
        self.assertEqual(self._row("gk-man", "studio"), "Human Studio")

    def test_rollback_reverts_owned_fields_and_keeps_the_manual_edit(self) -> None:
        self._seed_keeper("gk-rb", scene_ext="s-rb")
        self._seed_identical_donor("gk-rb", "gd-rb", "s-rb", plot="Donor plot",
                                   studio="Donor Studio")
        self._apply("guard-rb", "gk-rb")
        self._manual_edit("gk-rb", {"studio": "Human Studio"})

        result = rollback_enrichment_batch(self.conn, batch_id="guard-rb")
        self.conn.commit()
        self.assertEqual(result["reverted_fields"], 1)
        self.assertEqual(result["preserved_manual_edits"], 1)
        self.assertEqual(self._row("gk-rb", "plot", "studio"), ("", "Human Studio"))

        # The reverted field is unprotected again, so the next sync may fill it.
        self._trusted_scene_sync("gk-rb", plot="Scraped plot")
        self.assertEqual(self._row("gk-rb", "plot"), "Scraped plot")

        again = rollback_enrichment_batch(self.conn, batch_id="guard-rb")
        self.conn.commit()
        self.assertEqual(again["current_call"]["already_rolled_back"], 1)
        self.assertEqual(self._row("gk-rb", "plot"), "Scraped plot")

    def test_apply_records_the_protection_it_installed(self) -> None:
        self._seed_keeper("gk-audit", scene_ext="s-audit")
        self._seed_identical_donor("gk-audit", "gd-audit", "s-audit", plot="Donor plot",
                                   studio="Donor Studio")
        result = self._apply("guard-audit", "gk-audit")
        self.assertEqual(result["guards_installed"], 2)
        self.assertEqual(result["guard_conflicts"], 0)
        self.assertEqual(self._guards("gk-audit"), {"plot": "guard-audit", "studio": "guard-audit"})
        changes = _audit_changes(self.conn, "metadata_enrichment:guard-audit:gk-audit")
        self.assertEqual({changes[f]["protection"] for f in ("plot", "studio")}, {"installed"})

    def test_preview_and_approve_stay_read_only(self) -> None:
        """Dry-run must not protect anything: only a written value earns a guard."""
        self._seed_keeper("gk-dry", scene_ext="s-dry")
        self._seed_identical_donor("gk-dry", "gd-dry", "s-dry", plot="Donor plot")
        preview = plan_enrichment_batch(self.conn, batch_id="guard-dry", video_limit=5,
                                        scan_limit=50, conflict_limit=20, video_ids=["gk-dry"])
        self.assertEqual(preview["summary"]["videos_to_update"], 1)
        approve_enrichment_plan(self.conn, preview, expected_hash=preview["plan_hash"])
        self.conn.commit()
        self.assertEqual(self._row("gk-dry", "plot"), "")
        self.assertEqual(self._guards("gk-dry"), {})

    def test_unguarded_fields_keep_today_sync_semantics(self) -> None:
        """A title enrichment never wrote is still the sync's to rewrite."""
        self._seed_keeper("gk-free", scene_ext="s-free")
        self._seed_identical_donor("gk-free", "gd-free", "s-free", plot="Donor plot")
        self._apply("guard-free", "gk-free")
        self._trusted_scene_sync("gk-free", plot="Scraped plot", title="Scraped title")
        self.assertEqual(self._row("gk-free", "plot"), "Donor plot")
        self.assertEqual(self._row("gk-free", "title"), "Scraped title")

    def test_title_cleanup_stage_respects_a_guarded_title(self) -> None:
        # A non-catalog scene source is exactly the case this stage rewrites titles for.
        self._seed_keeper("gk-clean", scene_ext="s-clean", title="Big Scene #4k #hd",
                          scene_source="telegram")
        self._seed_guard("gk-clean", "title", "guard-clean", "Big Scene #4k #hd")
        self._title_cleanup("gk-clean")
        self.assertEqual(self._row("gk-clean", "title"), "Big Scene #4k #hd")

        # Without the guard the same row is cleaned, so the skip is the guard's doing.
        with self.conn:
            self.conn.execute("DELETE FROM video_metadata_enrichment_guards WHERE video_id = 'gk-clean'")
        self._title_cleanup("gk-clean")
        self.assertEqual(self._row("gk-clean", "title"), "Big Scene")

    def test_additive_category_edit_stays_protected_but_a_replacement_is_not(self) -> None:
        self._seed_keeper("gk-add", scene_ext="s-add")
        self._seed_identical_donor("gk-add", "gd-add", "s-add",
                                   categories=["Drama", "Solo"], tags=["tag-donor"])
        self._apply("guard-add", "gk-add")
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET categories = %s WHERE id = 'gk-add'",
                (Jsonb(["Drama", "Solo", "Bonus"]),))
            self.conn.execute(
                "INSERT INTO video_categories (video_id, category) VALUES ('gk-add', 'Bonus')"
                " ON CONFLICT DO NOTHING")
        self._library_flush("gk-add", title="Kept title", genres=["Amateur"], tags=["tag-flush"])
        self.assertEqual(self._lists("gk-add", "categories"), ["Drama", "Solo", "Bonus"])
        self.assertEqual(self._junction("gk-add"), ["Bonus", "Drama", "Solo"])
        self.assertEqual(self._lists("gk-add", "tags"), ["tag-donor"])

        # A replacement drops the written value, so the guard goes inert.
        with self.conn:
            self.conn.execute("UPDATE videos SET categories = %s WHERE id = 'gk-add'",
                              (Jsonb(["Comedy"]),))
            self.conn.execute("DELETE FROM video_categories WHERE video_id = 'gk-add'")
            self.conn.execute(
                "INSERT INTO video_categories (video_id, category) VALUES ('gk-add', 'Comedy')")
        self._library_flush("gk-add", title="Kept title", genres=["Amateur"], tags=["tag-flush"])
        self.assertEqual(self._lists("gk-add", "categories"), ["Amateur"])

    def test_second_batch_conflicts_are_reported_not_overwritten(self) -> None:
        """A field another batch already protects keeps that batch's row; nothing is stolen."""
        self._seed_keeper("gk-two", scene_ext="s-two")
        self._seed_identical_donor("gk-two", "gd-two", "s-two", plot="Donor plot",
                                   studio="Donor Studio")
        self._apply("guard-two-a", "gk-two")
        # A third party blanks the plot; a second approved batch refills the same value.
        with self.conn:
            self.conn.execute("UPDATE videos SET plot = '' WHERE id = 'gk-two'")
        self._apply("guard-two-b", "gk-two")
        self.assertEqual(self._guards("gk-two"),
                         {"plot": "guard-two-a", "studio": "guard-two-a"},
                         "batch B must not take over a guard it did not install")

        # Batch A rolls back: the plot has a newer enrichment event, so it is preserved
        # along with its guard row; only studio (still A's own) is handed back.
        result = rollback_enrichment_batch(self.conn, batch_id="guard-two-a")
        self.conn.commit()
        self.assertEqual(result["reverted_fields"], 1)
        self.assertEqual(result["preserved_changed_fields"], 1)
        self.assertEqual(result["guards_released"], 1)
        self.assertEqual(self._row("gk-two", "plot", "studio"), ("Donor plot", ""))
        self.assertEqual(self._guards("gk-two"), {"plot": "guard-two-a"})

        # The preserved plot stays protected; the released studio is the sync's again.
        self._trusted_scene_sync("gk-two", plot="Scraped plot", studio="Scraped Studio")
        self.assertEqual(self._row("gk-two", "plot", "studio"), ("Donor plot", "Scraped Studio"))

    def test_guard_release_skips_rows_another_batch_owns(self) -> None:
        from common.metadata_enrichment_guard import install_guards, release_guards

        self._seed_keeper("gk-api", scene_ext="s-api")
        first = install_guards(self.conn, batch_id="batch-a", video_id="gk-api",
                               values={"plot": "A plot", "title": "A title"})
        self.assertEqual(first, {"plot": "installed", "title": "installed"})
        second = install_guards(self.conn, batch_id="batch-b", video_id="gk-api",
                                values={"plot": "B plot", "studio": "B studio"})
        self.assertEqual(second["studio"], "installed")
        self.assertEqual(second["plot"], "guarded_by_batch:batch-a")
        self.assertEqual(self._guards("gk-api"),
                         {"plot": "batch-a", "studio": "batch-b", "title": "batch-a"})

        released, held = release_guards(self.conn, batch_id="batch-b", video_id="gk-api",
                                        fields=["plot", "studio"])
        self.assertEqual((released, held), (["studio"], ["plot"]))
        self.assertEqual(self._guards("gk-api"), {"plot": "batch-a", "title": "batch-a"})
        self.assertEqual(install_guards(self.conn, batch_id="batch-c", video_id="gk-api",
                                        values={}), {})

    def test_guards_follow_video_deletion_and_never_block_a_new_fill(self) -> None:
        self._seed_keeper("gk-del", scene_ext="s-del")
        self._seed_identical_donor("gk-del", "gd-del", "s-del", plot="Donor plot")
        self._apply("guard-del", "gk-del")
        with self.conn:
            self.conn.execute("DELETE FROM videos WHERE id = 'gk-del'")
        self.assertEqual(self._guards("gk-del"), {})

    def test_repeat_apply_and_preview_stay_idempotent(self) -> None:
        self._seed_keeper("gk-idem", scene_ext="s-idem")
        self._seed_identical_donor("gk-idem", "gd-idem", "s-idem", plot="Donor plot")
        first = self._apply("guard-idem", "gk-idem")
        again = apply_enrichment_batch(self.conn, batch_id="guard-idem", plan_hash=first["plan_hash"]
                                       if "plan_hash" in first else self._plan_hash("guard-idem"))
        self.conn.commit()
        self.assertTrue(again["already_completed"])
        self.assertEqual(again["applied_videos"], 0)

        preview = plan_enrichment_batch(self.conn, batch_id="guard-idem-2", video_limit=5,
                                        scan_limit=50, conflict_limit=20, video_ids=["gk-idem"])
        self.assertEqual(preview["summary"]["videos_to_update"], 0)

    def _plan_hash(self, batch_id: str) -> str:
        scope = self.conn.execute(
            "SELECT scope FROM admin_operation_plans WHERE plan_id = %s", (batch_id,)
        ).fetchone()[0]
        return (scope if isinstance(scope, dict) else json.loads(scope))["plan_hash"]

    def test_stale_plan_is_still_refused_after_guards_exist(self) -> None:
        self._seed_keeper("gk-stale", scene_ext="s-stale")
        self._seed_identical_donor("gk-stale", "gd-stale", "s-stale", plot="Donor plot")
        preview = plan_enrichment_batch(self.conn, batch_id="guard-stale", video_limit=5,
                                        scan_limit=50, conflict_limit=20, video_ids=["gk-stale"])
        approve_enrichment_plan(self.conn, preview, expected_hash=preview["plan_hash"])
        self.conn.commit()
        with self.assertRaises(ValueError):
            apply_enrichment_batch(self.conn, batch_id="guard-stale", plan_hash="0" * 64)
        self.conn.rollback()
        self.assertEqual(self._row("gk-stale", "plot"), "")
