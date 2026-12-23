"""Pure no-DB unit and regression tests for Stage 6A/6B/6C metadata enrichment rules."""

from __future__ import annotations

import unittest

from common.material_relation import FRAGMENT, IDENTICAL, SIMILAR, UNRELATED
from common.metadata_enrichment import (
    AUTO_ENRICHABLE_FIELDS,
    FIELD_POLICY_MAP,
    _validate_plan_items,
    simulate_before_after_synthetic,
    validate_batch_id,
)
from common.metadata_enrichment_quality import (
    assess_thumbnail,
    canonical_plan_hash,
    classify_duplicate_relation,
    compare_set_field,
    is_junk_value,
    normalize_studio,
    pick_best_thumbnail,
    plan_cast_review_suggestions,
    plan_field_decision,
    plan_thumbnail_suggestion,
)


def _identical_dup(loser_id: str, video_patch: dict, overrides: dict | None = None) -> dict:
    base = {
        "id": loser_id,
        "duration": 1800,
        "title": "Scene Alpha",
        "scene_match_source": "stashdb",
        "scene_match_external_id": "scene-1",
    }
    base.update(video_patch)
    return {"loser_id": loser_id, "video": base, "overrides": overrides or {}}


def _keeper(patch: dict | None = None) -> dict:
    base = {
        "id": "k1",
        "duration": 1800,
        "title": "Scene Alpha",
        "plot": "",
        "studio": "",
        "categories": [],
        "tags": [],
        "date_released": "",
        "performers": [],
        "thumbnail": "",
        "scene_match_source": "stashdb",
        "scene_match_external_id": "scene-1",
        "channel_name": "AAEN Naughty and Horny",
        "overrides": {},
    }
    if patch:
        base.update(patch)
    return base


class Stage6ASafetyTests(unittest.TestCase):
    def test_performers_excluded_from_auto_enrich_and_crafted_plan_rejected(self) -> None:
        self.assertNotIn("performers", AUTO_ENRICHABLE_FIELDS)
        self.assertNotIn("thumbnail", AUTO_ENRICHABLE_FIELDS)
        self.assertEqual(FIELD_POLICY_MAP["plot"], "description")
        self.assertEqual(FIELD_POLICY_MAP["date_released"], "release_date")

        decision = plan_field_decision(_keeper(), [_identical_dup("l1", {"performers": ["Alice"]})], "performers")
        self.assertEqual(decision["action"], "review_only")
        self.assertEqual(decision["reason"], "human_only_cast_field")

        suggestions = plan_cast_review_suggestions(_keeper(), [_identical_dup("l1", {"performers": ["Alice"]})])
        self.assertEqual(len(suggestions), 1)
        self.assertTrue(suggestions[0]["human_only"])

        with self.assertRaises(ValueError):
            _validate_plan_items([{"video_id": "k1", "fills": [{"field": "performers", "after": ["Alice"]}]}])
        with self.assertRaises(ValueError):
            _validate_plan_items([{"video_id": "k1", "fills": [{"field": "thumbnail", "after": "https://x/a.jpg"}]}])
        with self.assertRaises(ValueError):
            _validate_plan_items([{"video_id": "k1", "fills": [{"field": "id; DROP TABLE videos", "after": "x"}]}])

    def test_non_identical_relations_cannot_inherit_metadata(self) -> None:
        keeper = _keeper()
        fragment_dup = {
            "loser_id": "l_frag",
            "video": {"id": "l_frag", "duration": 300, "plot": "Clip plot", "scene_match_source": "stashdb", "scene_match_external_id": "scene-1"},
        }
        similar_dup = {
            "loser_id": "l_sim",
            "video": {"id": "l_sim", "duration": 1800, "plot": "Other plot", "scene_match_source": "stashdb", "scene_match_external_id": "scene-999"},
        }
        unrelated_dup = {
            "loser_id": "l_unrel",
            "video": {"id": "l_unrel", "duration": 1800, "plot": "Unrelated plot"},
        }
        self.assertEqual(classify_duplicate_relation(keeper, fragment_dup)["relation"], FRAGMENT)
        self.assertEqual(classify_duplicate_relation(keeper, similar_dup)["relation"], SIMILAR)
        self.assertEqual(classify_duplicate_relation(keeper, unrelated_dup)["relation"], UNRELATED)
        self.assertEqual(classify_duplicate_relation(keeper, _identical_dup("l1", {}))["relation"], IDENTICAL)

        res_frag = plan_field_decision(keeper, [fragment_dup], "plot")
        self.assertEqual(res_frag["action"], "noop")
        self.assertEqual(res_frag["reason"], "deferred_no_identical_proof")

        res_sim = plan_field_decision(keeper, [similar_dup], "plot")
        self.assertEqual(res_sim["action"], "noop")
        self.assertEqual(res_sim["reason"], "deferred_no_identical_proof")

        res_unrel = plan_field_decision(keeper, [unrelated_dup], "plot")
        self.assertEqual(res_unrel["action"], "noop")
        self.assertEqual(res_unrel["reason"], "deferred_no_identical_proof")

    def test_disabled_policy_blocks_all_automatic_fills(self) -> None:
        res = plan_field_decision(
            _keeper(),
            [_identical_dup("l1", {"plot": "Valid plot"})],
            "plot",
            policy_enabled=False,
        )
        self.assertEqual(res["action"], "noop")
        self.assertEqual(res["deferred_no_proof"], 1)

    def test_deliberate_empty_manual_override_is_protected(self) -> None:
        keeper = _keeper({"plot": "", "overrides": {"plot": ""}})
        res = plan_field_decision(keeper, [_identical_dup("l1", {"plot": "Dup plot"})], "plot")
        self.assertEqual(res["action"], "protected")
        self.assertEqual(res["reason"], "manual_override_present")

    def test_batch_id_rejects_colons_whitespace_and_truncation_collisions(self) -> None:
        self.assertEqual(validate_batch_id("pilot-01.v2_a"), "pilot-01.v2_a")
        for bad in ("", "   ", "A:B", "batch/1", "a" * 81, "-leading"):
            with self.assertRaises(ValueError):
                validate_batch_id(bad)

    def test_plan_hash_changes_on_tampering(self) -> None:
        body = {"batch_id": "p1", "candidates": [{"video_id": "k1", "fills": [{"field": "plot", "after": "A"}]}]}
        tampered = {"batch_id": "p1", "candidates": [{"video_id": "k1", "fills": [{"field": "plot", "after": "B"}]}]}
        self.assertNotEqual(canonical_plan_hash(body), canonical_plan_hash(tampered))


class Stage6BQualityTests(unittest.TestCase):
    def test_filters_channel_names_ads_urls_placeholders_but_keeps_similar_valid_studio(self) -> None:
        channels = {"AAEN Naughty and Horny", "MenAtPlay Full Videos HD"}
        self.assertTrue(is_junk_value("studio", "AAEN Naughty and Horny", channel_names=channels)[0])
        self.assertTrue(is_junk_value("studio", "https://t.me/somechannel", channel_names=channels)[0])
        self.assertTrue(is_junk_value("studio", "Only Guys: The best Gay Bareback Porn", channel_names=channels)[0])
        self.assertTrue(is_junk_value("studio", "unknown", channel_names=channels)[0])
        # Legitimate studio merely similar to channel name MUST pass
        self.assertFalse(is_junk_value("studio", "MenAtPlay", channel_names=channels)[0])
        # Approved alias normalizes cleanly
        self.assertEqual(normalize_studio("men at play", {"men at play": "MenAtPlay"}), "MenAtPlay")

    def test_channel_name_junk_filter_is_independent_of_duplicate_order(self) -> None:
        keeper = _keeper({"studio": "", "channel_name": "KeeperChannel"})
        dup_a = _identical_dup("la", {"studio": "OtherChannel", "channel_name": "AlphaChannel"})
        dup_b = _identical_dup("lb", {"studio": "", "channel_name": "OtherChannel"})
        for order in ([dup_a, dup_b], [dup_b, dup_a]):
            res = plan_field_decision(keeper, order, "studio")
            self.assertEqual(res["action"], "noop")
            self.assertEqual(res["rejected_junk"], 1)

    def test_donor_override_preferred_over_raw_donor_column(self) -> None:
        dup = _identical_dup("l1", {"plot": "Raw plot"}, overrides={"plot": "Verified donor plot"})
        res = plan_field_decision(_keeper(), [dup], "plot")
        self.assertEqual(res["action"], "fill")
        self.assertEqual(res["fill"]["after"], "Verified donor plot")
        self.assertEqual(res["fill"]["provenance"], "manual_override")

    def test_categories_and_tags_ignore_order_dups_and_subsets(self) -> None:
        self.assertEqual(compare_set_field(["Action", "Drama"], ["drama", "Action", "Action"]), "equal")
        self.assertEqual(compare_set_field(["Action", "Drama"], ["Action"]), "subset")
        self.assertEqual(compare_set_field(["Action"], ["Action", "Comedy"]), "superset")
        self.assertEqual(compare_set_field(["Action"], ["Horror"]), "disjoint_conflict")

        res = plan_field_decision(
            _keeper({"categories": ["Action", "Drama"]}),
            [_identical_dup("l1", {"categories": ["action"]})],
            "categories",
        )
        self.assertEqual(res["action"], "noop")
        self.assertEqual(res["ignored_subset"], 1)

    def test_4k_film_with_worse_thumbnail_loses_to_1080p_good_thumbnail_and_is_review_only(self) -> None:
        thumb_4k_bad = {
            "url": "https://cdn.example/4k_bad.jpg",
            "source_video_id": "v4k",
            "video_width": 3840,
            "video_height": 2160,
            "image_width": 320,
            "image_height": 180,
            "sharpness": 12.0,
            "contrast": 8.0,
            "mean_luminance": 10.0,
            "is_black": True,
        }
        thumb_1080_good = {
            "url": "https://cdn.example/1080_good.jpg",
            "source_video_id": "v1080",
            "video_width": 1920,
            "video_height": 1080,
            "image_width": 1280,
            "image_height": 720,
            "sharpness": 180.0,
            "contrast": 65.0,
            "mean_luminance": 115.0,
            "is_black": False,
        }
        self.assertFalse(assess_thumbnail(thumb_4k_bad)["usable"])
        best = pick_best_thumbnail([thumb_4k_bad, thumb_1080_good])
        self.assertEqual(best["source_video_id"], "v1080")

        # Missing image metrics -> do not suggest replacing current thumbnail
        unmeasured = pick_best_thumbnail([
            {"url": "https://cdn.example/a.jpg", "source_video_id": "v1", "video_width": 3840, "video_height": 2160},
        ])
        self.assertIsNone(unmeasured)

        # Suggestion is strictly human_only
        keeper = _keeper({"thumbnail": thumb_4k_bad["url"], "thumbnail_metrics": thumb_4k_bad})
        dup = {**_identical_dup("v1080", {"thumbnail": thumb_1080_good["url"]}), "thumbnail_metrics": thumb_1080_good}
        suggestion = plan_thumbnail_suggestion(keeper, [dup])
        self.assertIsNotNone(suggestion)
        self.assertTrue(suggestion["human_only"])
        self.assertEqual(suggestion["suggested"], thumb_1080_good["url"])


class Stage6CSyntheticComparisonTests(unittest.TestCase):
    def test_synthetic_before_after_is_marked_synthetic_and_blocks_cast(self) -> None:
        result = simulate_before_after_synthetic([
            {
                "keeper": _keeper(),
                "duplicates": [_identical_dup("l1", {"plot": "Clean plot", "studio": "AAEN Naughty and Horny", "performers": ["Alice"]})],
            }
        ])
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["before_missing"]["plot"], 1)
        self.assertEqual(result["after_missing"]["plot"], 0)
        self.assertEqual(result["after_missing"]["performers"], 1)
        self.assertEqual(result["junk_rejected"], 1)
        self.assertEqual(result["cast_routed_to_review_only"], 1)


class _FakeCursor:
    def __init__(self, rows: list[tuple], *, rowcount: int | None = None) -> None:
        self._rows = rows
        self.rowcount = len(rows) if rowcount is None else rowcount

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakePlanConn:
    """In-memory fake DB supporting keyset pagination, window caps, expiry, and scale tests."""

    def __init__(self, keepers: dict[str, dict], dups: dict[str, list[dict]], *,
                 plan_row=None, is_expired: bool = False, policy_enabled: bool = True) -> None:
        self.keepers = keepers
        self.dups = dups
        self.plan_row = plan_row
        self.is_expired = is_expired
        self.policy_enabled = policy_enabled
        self.rows_returned = 0
        self.queries = 0
        self.sql_log: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def _query_keeper_ids(self, sql: str, params: tuple) -> _FakeCursor:
        ids = sorted(self.dups.keys())
        limit = int(params[-1])
        if "d.keeper_id > %s" in sql:
            cursor = str(params[0])
            ids = [vid for vid in ids if vid > cursor]
        elif "d.keeper_id = ANY(%s)" in sql:
            wanted = set(params[0])
            ids = [vid for vid in ids if vid in wanted]
        out = [(vid,) for vid in ids[:limit]]
        self.rows_returned += len(out)
        return _FakeCursor(out)

    def _query_ranked_dups(self, params: tuple) -> _FakeCursor:
        wanted, cap = list(params[0]), int(params[1])
        out = []
        for kid in sorted(wanted):
            for d in sorted(self.dups.get(kid, []), key=lambda x: x["loser_id"])[:cap]:
                snap = json_dumps({"video": d["video"], "visual_confirmed": d.get("visual_confirmed", False)})
                out.append((
                    kid, d["loser_id"], "same_scene", snap,
                    False, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, 0, None,
                ))
        self.rows_returned += len(out)
        return _FakeCursor(out)

    def _query_videos(self, params: tuple) -> _FakeCursor:
        out = []
        for vid in sorted(params[0]):
            k = self.keepers.get(vid)
            if k:
                out.append((
                    k["id"], k.get("title"), k.get("plot"), k.get("categories"),
                    k.get("performers"), k.get("thumbnail"), k.get("studio"),
                    k.get("tags"), k.get("date_released"), k.get("duration", 1800),
                    k.get("source_text", ""), k.get("source_filename", ""),
                    k.get("scene_match_source"), k.get("scene_match_external_id"),
                    k.get("channel_name", ""), k.get("phash", ""),
                ))
        self.rows_returned += len(out)
        return _FakeCursor(out)

    def execute(self, sql: str, params=None) -> _FakeCursor:
        self.queries += 1
        self.sql_log.append(sql)
        params = tuple(params or ())
        if "clock_timestamp()" in sql:
            return _FakeCursor([(self.is_expired,)])
        if "FROM automation_rules" in sql:
            return _FakeCursor([(self.policy_enabled,)])
        if "SELECT DISTINCT d.keeper_id" in sql:
            return self._query_keeper_ids(sql, params)
        if "WITH ranked AS" in sql:
            return self._query_ranked_dups(params)
        if "FROM videos WHERE id = ANY(%s)" in sql:
            return self._query_videos(params)
        if "FROM admin_operation_plans WHERE plan_id = %s" in sql:
            return _FakeCursor([self.plan_row] if self.plan_row is not None else [])
        return _FakeCursor([])


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj)


class _RollbackFakeConn:
    def __init__(self, *, overrides: dict | None = None, plan_result: dict | None = None) -> None:
        self.markers: dict[str, dict] = {}
        self.plan_result: dict = dict(plan_result if plan_result is not None else {"status": "applied"})
        self.plan_updates = 0
        self.audit_inserts = 0
        self.video_updates = 0
        self.overrides = dict(overrides if overrides is not None else {"plot": "Manual"})

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, sql: str, params=None) -> _FakeCursor:
        import json
        params = tuple(params or ())
        if "FROM admin_operation_plans" in sql and "SELECT" in sql:
            return _FakeCursor([("metadata_enrichment_batch", self.plan_result)])
        if "UPDATE admin_operation_plans" in sql:
            self.plan_updates += 1
            raw = params[0].obj if hasattr(params[0], "obj") else params[0]
            self.plan_result = {**self.plan_result, **raw}
            return _FakeCursor([])
        if "split_part(event_key, ':', 1) = 'metadata_enrichment_rollback'" in sql:
            return _FakeCursor([(json_dumps(v),) for v in self.markers.values()])
        if "split_part(event_key, ':', 1) = 'metadata_enrichment'" in sql:
            return _FakeCursor([(10, "k1", json_dumps({"plot": {"before": "", "after": "Batch plot"}}))])
        if "WHERE event_key = %s" in sql:
            return _FakeCursor([(1,)] if str(params[0]) in self.markers else [])
        if "FROM videos WHERE id = ANY(%s)" in sql:
            return _FakeCursor([("k1", "T", "Batch plot", "[]", "[]", "", "", "[]", "", 1800, "", "", "stashdb", "s1", "", "")])
        if "FROM video_metadata_overrides" in sql:
            return _FakeCursor([("k1", json_dumps(self.overrides), 1)] if self.overrides else [])
        if "UPDATE videos SET" in sql:
            self.video_updates += 1
            return _FakeCursor([])
        if "INSERT INTO admin_audit_events" in sql:
            self.audit_inserts += 1
            raw_changes = params[2].obj if hasattr(params[2], "obj") else json.loads(params[2])
            self.markers[str(params[0])] = raw_changes
            return _FakeCursor([], rowcount=1)
        return _FakeCursor([])


class Stage6DVerificationTests(unittest.TestCase):
    def test_donor_freshness_detects_value_change_origin_override_and_missing(self) -> None:
        from common.metadata_enrichment import _verify_live_fill

        keeper = _keeper()
        dup_live = {**_identical_dup("l1", {"plot": "Value A"}), "donor_origin": "live_video", "donor_override_revision": 0}
        plan_fill = plan_field_decision(keeper, [{**dup_live, "relation": classify_duplicate_relation(keeper, dup_live)}], "plot")["fill"]

        # Unchanged control passes and returns verified value
        self.assertEqual(_verify_live_fill(keeper, [dup_live], plan_fill, policy_enabled=True), (True, "ok", "Value A"))

        # Value changed A -> B with same relation -> skipped
        dup_b = {**dup_live, "video": {**dup_live["video"], "plot": "Value B"}}
        self.assertEqual(_verify_live_fill(keeper, [dup_b], plan_fill, policy_enabled=True)[:2], (False, "donor_value_changed"))

        # Donor removed -> skipped
        self.assertEqual(_verify_live_fill(keeper, [], plan_fill, policy_enabled=True)[:2], (False, "no_candidate"))

        # Donor origin changed (live -> snapshot) -> skipped
        dup_snap = {**dup_live, "donor_origin": "historical_snapshot"}
        self.assertEqual(_verify_live_fill(keeper, [dup_snap], plan_fill, policy_enabled=True)[:2], (False, "donor_origin_changed"))

        # Deliberate empty donor override -> skipped
        dup_empty_ov = {**dup_live, "overrides": {"plot": ""}, "donor_override_revision": 1}
        res_ov = _verify_live_fill(keeper, [dup_empty_ov], plan_fill, policy_enabled=True)
        self.assertFalse(res_ov[0])

    def test_tampered_after_value_and_relation_evidence_and_studio_alias(self) -> None:
        from common.metadata_enrichment import _verify_live_fill, plan_enrichment_batch

        keeper = _keeper()
        dup_live = {**_identical_dup("l1", {"plot": "Real Plot"}), "donor_origin": "live_video", "donor_override_revision": 0}
        plan_fill = plan_field_decision(keeper, [{**dup_live, "relation": classify_duplicate_relation(keeper, dup_live)}], "plot")["fill"]

        # Bug 3: crafted fill with valid evidence hash but tampered 'after' MUST be rejected
        tampered_fill = {**plan_fill, "after": "TAMPERED"}
        self.assertEqual(_verify_live_fill(keeper, [dup_live], tampered_fill, policy_enabled=True)[:2], (False, "plan_after_value_mismatch"))

        # Bug 5: changed scene / relation_reason while still IDENTICAL MUST be rejected
        changed_scene_fill = {**plan_fill, "evidence": {**plan_fill["evidence"], "scene": "stashdb:other-scene"}}
        self.assertEqual(_verify_live_fill(keeper, [dup_live], changed_scene_fill, policy_enabled=True)[:2], (False, "scene_changed"))
        changed_reason_fill = {**plan_fill, "evidence": {**plan_fill["evidence"], "relation_reason": "different_reason"}}
        self.assertEqual(_verify_live_fill(keeper, [dup_live], changed_reason_fill, policy_enabled=True)[:2], (False, "relation_reason_changed"))

        # Bug 4: studio alias persisted in preview & accepted in _verify_live_fill
        aliases = {"men at play": "MenAtPlay"}
        dup_alias = {**_identical_dup("l1", {"studio": "men at play"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}
        preview = plan_enrichment_batch(_FakePlanConn({"k1": keeper}, {"k1": [dup_alias]}), batch_id="alias-1", approved_aliases=aliases)
        self.assertEqual(preview["approved_aliases"], aliases)
        alias_fill = preview["candidates"][0]["fills"][0]
        self.assertEqual(alias_fill["after"], "MenAtPlay")
        self.assertEqual(_verify_live_fill(keeper, [dup_alias], alias_fill, policy_enabled=True, approved_aliases=aliases), (True, "ok", "MenAtPlay"))

    def test_video_ids_exceeding_video_limit_or_scan_limit_rejected_and_empty_noop(self) -> None:
        from common.metadata_enrichment import plan_enrichment_batch

        too_many = [f"k{i:03d}" for i in range(30)]
        with self.assertRaises(ValueError):
            plan_enrichment_batch(_FakePlanConn({}, {}), video_ids=too_many, video_limit=25)

        # 6D.3 #4: 10 unique IDs with video_limit=10 and scan_limit=3 MUST raise BEFORE DB query
        spy_conn = _FakePlanConn({}, {})
        ten_ids = [f"k{i:02d}" for i in range(10)]
        with self.assertRaises(ValueError) as ctx:
            plan_enrichment_batch(spy_conn, video_ids=ten_ids, video_limit=10, scan_limit=3)
        self.assertIn("scan_limit", str(ctx.exception))
        self.assertEqual(spy_conn.queries, 0)

        # Exact boundary with duplicate IDs (3 unique <= 3) succeeds
        dup_ids = ["k00", "k01", "k02", "k00", "k01"]
        keepers = {vid: _keeper({"id": vid, "scene_match_external_id": f"s-{vid}"}) for vid in ("k00", "k01", "k02")}
        dups = {vid: [_identical_dup(f"l-{vid}", {"plot": f"P-{vid}", "scene_match_external_id": f"s-{vid}"})] for vid in keepers}
        res_ok = plan_enrichment_batch(_FakePlanConn(keepers, dups), video_ids=dup_ids, video_limit=3, scan_limit=3)
        self.assertEqual(len(res_ok["candidates"]), 3)

        # Explicit empty list does NOT scan whole catalog
        empty_spy = _FakePlanConn(keepers, dups)
        res_empty = plan_enrichment_batch(empty_spy, video_ids=[], video_limit=10, scan_limit=10)
        self.assertEqual(res_empty["candidates"], [])
        self.assertEqual(empty_spy.queries, 0)

    def test_rollback_idempotent_preserves_partial_and_full_results_without_rewriting_plan(self) -> None:
        from common.metadata_enrichment import rollback_enrichment_batch

        # Case A: partially/fully preserved film -> 1st, 2nd, 3rd rollback keep rolled_back_partial / partial=True
        c = _RollbackFakeConn(overrides={"plot": "Manual"})
        r1 = rollback_enrichment_batch(c, batch_id="rb-noop")
        self.assertEqual(r1["status"], "rolled_back_partial")
        self.assertTrue(r1["partial"])
        self.assertEqual(r1["preserved_manual_edits"], 1)
        self.assertEqual(r1["already_rolled_back"], 0)
        self.assertEqual(c.plan_updates, 1)
        self.assertIn("metadata_enrichment_rollback:rb-noop:k1", c.markers)

        r2 = rollback_enrichment_batch(c, batch_id="rb-noop")
        self.assertEqual(r2["status"], "rolled_back_partial")
        self.assertTrue(r2["partial"])
        self.assertEqual(r2["current_call"]["preserved_manual_edits"], 0)
        self.assertEqual(r2["current_call"]["already_rolled_back"], 1)
        self.assertEqual(r2["historical_result"]["preserved_manual_edits"], 1)
        self.assertEqual(c.plan_updates, 1)  # no redundant plan write!
        self.assertEqual(c.audit_inserts, 1)  # no duplicate audit row!

        r3 = rollback_enrichment_batch(c, batch_id="rb-noop")
        self.assertEqual(r3["status"], "rolled_back_partial")
        self.assertTrue(r3["partial"])
        self.assertEqual(c.plan_updates, 1)

        # Case B: legacy markers present, plan result lacks 'partial' -> reconstructed from audit markers
        c_legacy = _RollbackFakeConn(overrides={"plot": "Manual"}, plan_result={"status": "applied"})
        c_legacy.markers["metadata_enrichment_rollback:rb-leg:k1"] = {
            "plot": {"before": "Batch plot", "after": "Batch plot", "reason": "preserved_manual_override"}
        }
        r_leg = rollback_enrichment_batch(c_legacy, batch_id="rb-leg")
        self.assertEqual(r_leg["status"], "rolled_back_partial")
        self.assertTrue(r_leg["partial"])
        self.assertEqual(r_leg["historical_result"]["preserved_manual_edits"], 1)

        # Case C: full rollback -> 2nd call keeps rolled_back / partial=False
        c_full = _RollbackFakeConn(overrides={})
        rf1 = rollback_enrichment_batch(c_full, batch_id="rb-full")
        self.assertEqual(rf1["status"], "rolled_back")
        self.assertFalse(rf1["partial"])
        self.assertEqual(rf1["reverted_fields"], 1)
        rf2 = rollback_enrichment_batch(c_full, batch_id="rb-full")
        self.assertEqual(rf2["status"], "rolled_back")
        self.assertFalse(rf2["partial"])
        self.assertEqual(rf2["historical_result"]["reverted_fields"], 1)
        self.assertEqual(rf2["current_call"]["reverted_fields"], 0)
        self.assertEqual(c_full.video_updates, 1)
        self.assertEqual(c_full.plan_updates, 1)

    def test_lock_batch_resources_locks_keeper_and_smaller_donor_and_caps_overflow(self) -> None:
        from common.metadata_enrichment import _lock_batch_resources

        captured: list[tuple[str, tuple]] = []

        class _LockSpyConn:
            def execute(self, sql: str, params=None) -> _FakeCursor:
                captured.append((sql, tuple(params or ())))
                if "SELECT keeper_id, loser_id FROM ranked" in sql:
                    return _FakeCursor([("z_keeper", "a_donor")])
                return _FakeCursor([])

        _k, _d, prelocked, incomplete = _lock_batch_resources(_LockSpyConn(), ["z_keeper"], max_dups_per_keeper=50)
        self.assertEqual(prelocked, {"a_donor"})
        self.assertEqual(incomplete, set())
        video_lock_call = next(p for s, p in captured if "FROM videos WHERE id = ANY(%s)" in s)
        self.assertEqual(video_lock_call[0], ["a_donor", "z_keeper"])
        dup_lock_idx = next(i for i, (s, _) in enumerate(captured) if "video_duplicate_decisions" in s and "FOR UPDATE" in s)
        vid_lock_idx = next(i for i, (s, _) in enumerate(captured) if "FROM videos WHERE id = ANY(%s)" in s and "FOR UPDATE" in s)
        self.assertLess(vid_lock_idx, dup_lock_idx)

        # Overflow (limit + 1 rows returned for k_over) marks k_over incomplete without fetching snapshots for k_over
        snapshot_params: list[tuple] = []

        class _OverflowConn:
            def execute(self, sql: str, params=None) -> _FakeCursor:
                params = tuple(params or ())
                if "SELECT keeper_id, loser_id FROM ranked" in sql:
                    return _FakeCursor([
                        ("k_ok", "l_ok_1"),
                        ("k_over", "lo1"), ("k_over", "lo2"), ("k_over", "lo3"),
                    ])
                if "FROM ranked r" in sql and "LEFT JOIN videos lv" in sql:
                    snapshot_params.append(params)
                    return _FakeCursor([])
                return _FakeCursor([])

        _k2, _d2, _pl2, inc2 = _lock_batch_resources(_OverflowConn(), ["k_ok", "k_over"], max_dups_per_keeper=2)
        self.assertEqual(inc2, {"k_over"})
        self.assertEqual(snapshot_params[0][0], ["k_ok"])  # k_over excluded from snapshot fetch!

    def test_cli_approved_aliases_preview_approve_and_validation(self) -> None:
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest.mock import patch
        import tools.metadata_enrichment as cli
        from common.metadata_enrichment_quality import canonicalize_approved_aliases

        # Validation rejects non-dict, empty, non-string, and normalized conflicts
        for bad in ([], {"": "X"}, {"A": ""}, {"A": 123}, {"Men At Play": "MenAtPlay", "men-at-play": "Other"}):
            with self.assertRaises(ValueError):
                canonicalize_approved_aliases(bad)

        keeper = _keeper({"id": "k1", "scene_match_external_id": "s1"})
        dup = _identical_dup("l1", {"studio": "men at play", "scene_match_external_id": "s1"})

        class _CliFakeConn(_FakePlanConn):
            def __init__(self):
                super().__init__({"k1": keeper}, {"k1": [dup]})
                self.saved_plan = None

            def close(self):
                return None

            def execute(self, sql, params=None):
                if "INSERT INTO admin_operation_plans" in sql:
                    self.saved_plan = params
                    return _FakeCursor([], rowcount=1)
                return super().execute(sql, params)

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "aliases_a.json"
            p2 = Path(tmp) / "aliases_b.json"
            p_changed = Path(tmp) / "aliases_changed.json"
            p_bad = Path(tmp) / "aliases_bad.json"
            p1.write_text('{"b alias": "StudioB", "Men At Play": "MenAtPlay"}', encoding="utf-8")
            p2.write_text('{"men-at-play": "MenAtPlay", "B   Alias": "StudioB"}', encoding="utf-8")
            p_changed.write_text('{"men-at-play": "DifferentStudio"}', encoding="utf-8")
            p_bad.write_text("{not valid json", encoding="utf-8")

            fake_conn = _CliFakeConn()
            with patch.object(cli.db, "connect", return_value=fake_conn):
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    self.assertEqual(cli.main(["preview", "--batch-id", "b-alias", "--approved-aliases", str(p1)]), 0)
                prev1 = __import__("json").loads(buf1.getvalue())

                # Different path + reordered/differently-formatted keys -> SAME plan_hash!
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    self.assertEqual(cli.main(["preview", "--batch-id", "b-alias", "--approved-aliases", str(p2)]), 0)
                prev2 = __import__("json").loads(buf2.getvalue())
                self.assertEqual(prev1["plan_hash"], prev2["plan_hash"])

                # Approve with matching alias file succeeds
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    self.assertEqual(cli.main([
                        "approve", "--batch-id", "b-alias",
                        "--expected-hash", prev1["plan_hash"],
                        "--approved-aliases", str(p2),
                    ]), 0)
                self.assertTrue(__import__("json").loads(buf3.getvalue())["ok"])

                # Changed alias file between preview and approve MUST fail
                with self.assertRaises(ValueError):
                    cli.main([
                        "approve", "--batch-id", "b-alias",
                        "--expected-hash", prev1["plan_hash"],
                        "--approved-aliases", str(p_changed),
                    ])

                # Invalid JSON rejected cleanly
                with self.assertRaises(ValueError):
                    cli.main(["preview", "--batch-id", "b-alias", "--approved-aliases", str(p_bad)])

    def test_conflict_only_film_locked_capped_and_reverified_and_all_deferred_retryable(self) -> None:
        from unittest.mock import patch
        from common import metadata_enrichment as me
        from common.metadata_enrichment import apply_enrichment_batch

        conflict_body = {
            "schema_version": me.PLAN_SCHEMA_VERSION,
            "policy_version": me.POLICY_VERSION,
            "batch_id": "conf-only",
            "max_dups_per_keeper": 50,
            "candidates": [],
            "conflicts": [{
                "video_id": "k_conf",
                "field": "studio",
                "current": "Studio A",
                "candidates": [{
                    "value": "Studio B",
                    "source": "identical_duplicate:l_conf",
                    "provenance": "identical_material_documented",
                    "evidence": {
                        "loser_id": "l_conf",
                        "donor_origin": "historical_snapshot",
                        "donor_provenance": "identical_material_documented",
                        "donor_override_revision": 0,
                        "donor_value_hash": canonical_plan_hash({"field": "studio", "value": "Studio B"}),
                        "relation": IDENTICAL,
                        "relation_reason": "same_scene_same_runtime",
                        "scene": "stashdb:s1",
                        "policy_field": "studio",
                    },
                }],
                "requires_human_choice": True,
                "reason": "duplicate_disagrees_with_existing",
            }],
            "review_suggestions": [],
            "source_fingerprints": {},
        }
        ph = canonical_plan_hash(conflict_body)
        lock_calls: list[list[str]] = []
        plan_updates: list[dict] = []

        class _ApplyFakeConn(_FakePlanConn):
            def execute(self, sql, params=None):
                if "UPDATE admin_operation_plans" in sql:
                    raw = params[1].obj if hasattr(params[1], "obj") else params[1]
                    plan_updates.append(raw)
                    return _FakeCursor([], rowcount=1)
                return super().execute(sql, params)

        def fake_lock_overflow(_conn, ids, *, max_dups_per_keeper=50):
            lock_calls.append(list(ids))
            return {}, {}, set(), {"k_conf"}

        conn = _ApplyFakeConn(
            {}, {},
            plan_row=("metadata_enrichment_batch", "previewed", {"plan_hash": ph}, conflict_body, {"status": "approved"}),
        )
        with patch.object(me, "_lock_batch_resources", side_effect=fake_lock_overflow), \
             patch.object(me, "_queue_approved_conflicts", return_value=0) as q_mock:
            res = apply_enrichment_batch(conn, batch_id="conf-only", plan_hash=ph, queue_conflicts=True, proposal_limit=5)
        self.assertEqual(lock_calls, [["k_conf"]])  # conflict-only film WAS locked & probed!
        self.assertEqual(res["conflicts_queued"], 0)
        self.assertEqual(res["status"], "deferred")  # NOT falsely marked applied!
        self.assertEqual(plan_updates[-1]["status"], "deferred")
        q_mock.assert_called_once()
        self.assertEqual(q_mock.call_args[0][1], [])  # empty eligible conflicts

        # Also test candidate-only plan where ALL candidates are deferred -> stays 'deferred', retryable!
        cand_body = {
            "schema_version": me.PLAN_SCHEMA_VERSION,
            "policy_version": me.POLICY_VERSION,
            "batch_id": "all-def",
            "max_dups_per_keeper": 50,
            "candidates": [{
                "video_id": "k_def",
                "source_fingerprint": "fp",
                "override_revision": 0,
                "fills": [{
                    "field": "plot",
                    "policy_field": "description",
                    "before": "",
                    "after": "P",
                    "source": "identical_duplicate:l_def",
                    "evidence": {"loser_id": "l_def", "donor_value_hash": "h"},
                }],
            }],
            "conflicts": [],
            "review_suggestions": [],
            "source_fingerprints": {"k_def": "fp"},
        }
        ph_def = canonical_plan_hash(cand_body)
        plan_updates.clear()
        conn_def = _ApplyFakeConn(
            {}, {},
            plan_row=("metadata_enrichment_batch", "previewed", {"plan_hash": ph_def}, cand_body, {"status": "approved"}),
        )
        with patch.object(me, "_lock_batch_resources", return_value=({}, {}, set(), {"k_def"})):
            res_def = apply_enrichment_batch(conn_def, batch_id="all-def", plan_hash=ph_def)
        self.assertEqual(res_def["status"], "deferred")
        self.assertFalse(res_def["already_completed"])
        self.assertEqual(plan_updates[-1]["status"], "deferred")

        # Conflict-only film whose donor changed -> NOT queued!
        keeper = _keeper({"id": "k_conf", "studio": "Studio A", "scene_match_external_id": "s1"})
        changed_dup = {**_identical_dup("l_conf", {"studio": "Studio C", "scene_match_external_id": "s1"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}
        with patch.object(me, "_lock_batch_resources", return_value=({"k_conf": keeper}, {"k_conf": [changed_dup]}, {"l_conf"}, set())), \
             patch.object(me, "_queue_approved_conflicts", return_value=0) as q_mock2:
            res_chg = apply_enrichment_batch(conn, batch_id="conf-only", plan_hash=ph, queue_conflicts=True, proposal_limit=5)
        self.assertEqual(res_chg["conflicts_queued"], 0)
        self.assertEqual(q_mock2.call_args[0][1], [])
        self.assertTrue(any(s["reason"] == "donor_value_changed" for s in res_chg["skipped"]))

    def test_6d3c_verify_live_conflict_extra_donor_changed_current_reorder_and_mixed_batch(self) -> None:
        from unittest.mock import patch
        from common import metadata_enrichment as me
        from common.metadata_enrichment import _verify_live_conflict, apply_enrichment_batch

        k_a = _keeper({"id": "k1", "studio": "Studio A", "scene_match_external_id": "s1"})
        k_ok = _keeper({"id": "k2", "studio": "Studio A", "scene_match_external_id": "s2"})
        dup_b = {**_identical_dup("l_b", {"studio": "Studio B", "scene_match_external_id": "s1"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}
        dup_c = {**_identical_dup("l_c", {"studio": "Studio C", "scene_match_external_id": "s1"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}
        dup_ok = {**_identical_dup("l_ok", {"studio": "Studio D", "scene_match_external_id": "s2"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}

        conflict_b = plan_field_decision(k_a, [{**dup_b, "relation": classify_duplicate_relation(k_a, dup_b)}], "studio")["conflict"]
        conflict_bc = plan_field_decision(
            k_a,
            [{**dup_b, "relation": classify_duplicate_relation(k_a, dup_b)}, {**dup_c, "relation": classify_duplicate_relation(k_a, dup_c)}],
            "studio",
        )["conflict"]
        conflict_ok = plan_field_decision(k_ok, [{**dup_ok, "relation": classify_duplicate_relation(k_ok, dup_ok)}], "studio")["conflict"]

        # Reproduction 1a: extra donor C already in prelocked_losers -> rejected!
        self.assertEqual(
            _verify_live_conflict(k_a, [dup_b, dup_c], {"l_b", "l_c"}, conflict_b, policy_enabled=True),
            (False, "conflict_new_candidate_added"),
        )
        # Reproduction 1b: keeper current changed Studio A -> Studio X -> rejected!
        k_x = {**k_a, "studio": "Studio X"}
        self.assertEqual(
            _verify_live_conflict(k_x, [dup_b], {"l_b"}, conflict_b, policy_enabled=True),
            (False, "conflict_current_changed"),
        )
        # Removal of planned donor C -> rejected!
        self.assertEqual(
            _verify_live_conflict(k_a, [dup_b], {"l_b"}, conflict_bc, policy_enabled=True),
            (False, "conflict_donor_missing_or_changed"),
        )
        # Duplicate loser_id in planned candidates -> rejected (never silently overwritten)!
        dup_id_conflict = {**conflict_b, "candidates": [conflict_b["candidates"][0], conflict_b["candidates"][0]]}
        self.assertEqual(
            _verify_live_conflict(k_a, [dup_b], {"l_b"}, dup_id_conflict, policy_enabled=True),
            (False, "conflict_duplicate_planned_donor_id"),
        )
        # Positive control: reordered candidates [C, B] vs live [B, C] -> OK!
        reordered = {**conflict_bc, "candidates": list(reversed(conflict_bc["candidates"]))}
        self.assertEqual(
            _verify_live_conflict(k_a, [dup_b, dup_c], {"l_b", "l_c"}, reordered, policy_enabled=True),
            (True, "ok"),
        )
        # List field order independence: categories ["Beta", "Alpha"] vs ["alpha", "beta"]
        k_list = _keeper({"id": "kl", "categories": ["Beta", "Alpha"], "scene_match_external_id": "sl"})
        dup_list = {**_identical_dup("l_list", {"categories": ["Gamma"], "scene_match_external_id": "sl"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}
        conf_list = plan_field_decision(k_list, [{**dup_list, "relation": classify_duplicate_relation(k_list, dup_list)}], "categories")["conflict"]
        self.assertEqual(
            _verify_live_conflict(k_list, [dup_list], {"l_list"}, {**conf_list, "current": ["alpha", "beta"]}, policy_enabled=True),
            (True, "ok"),
        )

        # Full apply path checks for both reproductions (conflicts_queued=0, no queue write)
        def _run_apply(body_conflicts, locked_map, dups_map, prelocked):
            body = {
                "schema_version": me.PLAN_SCHEMA_VERSION,
                "policy_version": me.POLICY_VERSION,
                "batch_id": "b-6d3c",
                "max_dups_per_keeper": 50,
                "candidates": [],
                "conflicts": body_conflicts,
                "review_suggestions": [],
                "source_fingerprints": {},
            }
            ph = canonical_plan_hash(body)

            class _Conn(_FakePlanConn):
                def execute(self, sql, params=None):
                    if "UPDATE admin_operation_plans" in sql:
                        return _FakeCursor([], rowcount=1)
                    return super().execute(sql, params)

            c = _Conn({}, {}, plan_row=("metadata_enrichment_batch", "previewed", {"plan_hash": ph}, body, {"status": "approved"}))
            with patch.object(me, "_lock_batch_resources", return_value=(locked_map, dups_map, prelocked, set())), \
                 patch.object(me, "_queue_approved_conflicts", return_value=0) as qm:
                out = apply_enrichment_batch(c, batch_id="b-6d3c", plan_hash=ph, queue_conflicts=True, proposal_limit=5)
                return out, qm.call_args[0][1]

        out_extra, queued_extra = _run_apply([conflict_b], {"k1": k_a}, {"k1": [dup_b, dup_c]}, {"l_b", "l_c"})
        self.assertEqual(out_extra["conflicts_queued"], 0)
        self.assertEqual(queued_extra, [])
        self.assertTrue(any(s["reason"] == "conflict_new_candidate_added" for s in out_extra["skipped"]))

        out_cur, queued_cur = _run_apply([conflict_b], {"k1": k_x}, {"k1": [dup_b]}, {"l_b"})
        self.assertEqual(out_cur["conflicts_queued"], 0)
        self.assertEqual(queued_cur, [])
        self.assertTrue(any(s["reason"] == "conflict_current_changed" for s in out_cur["skipped"]))

        # Mixed batch: stale k1 skipped, valid k2 forwarded to queue
        out_mix, queued_mix = _run_apply(
            [conflict_b, conflict_ok],
            {"k1": k_x, "k2": k_ok},
            {"k1": [dup_b], "k2": [dup_ok]},
            {"l_b", "l_ok"},
        )
        self.assertEqual([c["video_id"] for c in queued_mix], ["k2"])
        self.assertTrue(any(s["video_id"] == "k1" and s["reason"] == "conflict_current_changed" for s in out_mix["skipped"]))

    def test_6d3c_full_paginated_10000_unique_conflicts_via_real_preview_rules(self) -> None:
        from common.metadata_enrichment import plan_enrichment_batch

        # 5,000 keepers with ALL fields non-empty so ONLY 'title' and 'studio' conflict => exactly 10,000 unique (video_id, field) conflicts
        keepers: dict[str, dict] = {}
        dups: dict[str, list[dict]] = {}
        for i in range(5000):
            kid = f"sc{i:04d}"
            keepers[kid] = _keeper({
                "id": kid,
                "title": f"Title A {i}",
                "plot": f"Plot {i}",
                "studio": f"StudioA{i}",
                "date_released": "2022-01-01",
                "categories": ["Cat"],
                "tags": ["Tag"],
                "scene_match_external_id": f"s-{i}",
            })
            dups[kid] = [_identical_dup(f"sl{i:04d}", {
                "title": f"Title B {i}",
                "plot": f"Plot {i}",
                "studio": f"StudioB{i}",
                "date_released": "2022-01-01",
                "categories": ["Cat"],
                "tags": ["Tag"],
                "scene_match_external_id": f"s-{i}",
            })]

        conn = _FakePlanConn(keepers, dups)
        observed: set[tuple[str, str]] = set()
        cursor = None
        seen_cursors: set[str] = set()
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 100)
            res = plan_enrichment_batch(
                conn, batch_id=f"p10k-{pages}",
                video_limit=100, scan_limit=100, conflict_limit=250,
                suggestion_limit=0, after_video_id=cursor,
            )
            self.assertEqual(res["summary"]["conflicts_truncated"], 0)
            for conf in res["conflicts"]:
                pair = (str(conf["video_id"]), str(conf["field"]))
                self.assertNotIn(pair, observed)
                observed.add(pair)
            cursor = res["next_cursor"]
            if cursor is None:
                break
            self.assertNotIn(cursor, seen_cursors)
            seen_cursors.add(cursor)

        expected = {(f"sc{i:04d}", field) for i in range(5000) for field in ("title", "studio")}
        self.assertEqual(len(observed), 10_000)
        self.assertEqual(observed, expected)
        self.assertEqual(pages, 50)

    def test_mixed_batch_with_deferred_stays_partial_and_retries_only_deferred(self) -> None:
        from unittest.mock import patch
        from common import metadata_enrichment as me
        from common.metadata_enrichment import apply_enrichment_batch

        k_ok = _keeper({"id": "k_ok", "plot": "", "scene_match_external_id": "s1"})
        k_bad = _keeper({"id": "k_bad", "plot": "", "scene_match_external_id": "s2"})
        dup_ok = {**_identical_dup("l_ok", {"plot": "Plot OK", "scene_match_external_id": "s1"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}
        dup_bad = {**_identical_dup("l_bad", {"plot": "Plot Bad", "scene_match_external_id": "s2"}), "donor_origin": "historical_snapshot", "donor_override_revision": 0}

        fill_ok = plan_field_decision(k_ok, [{**dup_ok, "relation": classify_duplicate_relation(k_ok, dup_ok)}], "plot")["fill"]
        fill_bad = plan_field_decision(k_bad, [{**dup_bad, "relation": classify_duplicate_relation(k_bad, dup_bad)}], "plot")["fill"]
        body = {
            "schema_version": me.PLAN_SCHEMA_VERSION,
            "policy_version": me.POLICY_VERSION,
            "batch_id": "mix-partial",
            "max_dups_per_keeper": 50,
            "candidates": [
                {"video_id": "k_ok", "source_fingerprint": me._keeper_fingerprint(k_ok), "override_revision": 0, "fills": [fill_ok]},
                {"video_id": "k_bad", "source_fingerprint": me._keeper_fingerprint(k_bad), "override_revision": 0, "fills": [fill_bad]},
            ],
            "conflicts": [],
            "review_suggestions": [],
            "source_fingerprints": {"k_ok": me._keeper_fingerprint(k_ok), "k_bad": me._keeper_fingerprint(k_bad)},
        }
        ph = canonical_plan_hash(body)
        plan_state = {"state": "previewed", "result": {"status": "approved", "applied_videos": [], "skipped": []}}
        updated_videos: list[str] = []

        class _MixConn(_FakePlanConn):
            def execute(self, sql, params=None):
                if "FROM admin_operation_plans WHERE plan_id = %s FOR UPDATE" in sql:
                    return _FakeCursor([("metadata_enrichment_batch", plan_state["state"], {"plan_hash": ph}, body, plan_state["result"])])
                if "UPDATE admin_operation_plans" in sql:
                    plan_state["state"] = str(params[0])
                    plan_state["result"] = params[1].obj if hasattr(params[1], "obj") else params[1]
                    return _FakeCursor([], rowcount=1)
                if "UPDATE videos SET" in sql:
                    updated_videos.append(str(params[-1]))
                    return _FakeCursor([], rowcount=1)
                if "INSERT INTO admin_audit_events" in sql:
                    return _FakeCursor([], rowcount=1)
                return super().execute(sql, params)

        c = _MixConn({}, {})
        # Pass 1: k_ok applied, k_bad deferred -> status='partial', state='previewed' (retryable!)
        with patch.object(me, "_lock_batch_resources", return_value=({"k_ok": k_ok, "k_bad": k_bad}, {"k_ok": [dup_ok], "k_bad": [dup_bad]}, {"l_ok", "l_bad"}, {"k_bad"})):
            r1 = apply_enrichment_batch(c, batch_id="mix-partial", plan_hash=ph)
        self.assertEqual(r1["status"], "partial")
        self.assertFalse(r1["already_completed"])
        self.assertEqual(r1["applied_videos"], 1)
        self.assertEqual(plan_state["state"], "previewed")
        self.assertEqual(plan_state["result"]["status"], "partial")
        self.assertEqual(plan_state["result"]["applied_videos"], ["k_ok"])

        # Pass 2: k_bad now eligible -> resumes ONLY k_bad, finishes with status='applied', state='queued'
        with patch.object(me, "_lock_batch_resources", return_value=({"k_bad": k_bad}, {"k_bad": [dup_bad]}, {"l_bad"}, set())):
            r2 = apply_enrichment_batch(c, batch_id="mix-partial", plan_hash=ph)
        self.assertEqual(r2["status"], "applied")
        self.assertEqual(r2["applied_videos"], 1)
        self.assertEqual(r2["total_applied_videos"], 2)
        self.assertEqual(updated_videos, ["k_ok", "k_bad"])
        self.assertEqual(plan_state["state"], "queued")

        # Pass 3: already completed -> no-op
        r3 = apply_enrichment_batch(c, batch_id="mix-partial", plan_hash=ph)
        self.assertTrue(r3["already_completed"])
        self.assertEqual(r3["applied_videos"], 0)

    def test_old_plan_without_donor_evidence_and_expired_plans_rejected(self) -> None:
        from common.metadata_enrichment import (
            PLAN_SCHEMA_VERSION,
            POLICY_VERSION,
            _load_approved_plan_for_apply,
            approve_enrichment_plan,
        )

        # Missing donor_value_hash -> rejected
        with self.assertRaises(ValueError):
            _validate_plan_items([{"video_id": "k1", "fills": [{"field": "plot", "after": "X", "evidence": {"loser_id": "l1"}}]}])

        # Obsolete schema/policy version -> rejected on approve
        with self.assertRaises(ValueError):
            approve_enrichment_plan(_FakePlanConn({}, {}), {"batch_id": "b1", "schema_version": 2, "policy_version": "stage6-v2", "candidates": []}, expected_hash="0" * 64)

        # Expired / boundary plan -> rejected on apply (is_expired=True represents expires_at <= clock_timestamp())
        body = {"schema_version": PLAN_SCHEMA_VERSION, "policy_version": POLICY_VERSION, "batch_id": "exp1", "candidates": [], "conflicts": [], "review_suggestions": [], "source_fingerprints": {}}
        ph = canonical_plan_hash(body)
        conn_exp = _FakePlanConn({}, {}, plan_row=("metadata_enrichment_batch", "previewed", {"plan_hash": ph}, body, {"status": "approved"}), is_expired=True)
        with self.assertRaises(ValueError):
            _load_approved_plan_for_apply(conn_exp, "exp1", ph)
        # Verify clock_timestamp() runs as a SEPARATE query strictly after FOR UPDATE lock acquisition.
        lock_idx = next(i for i, s in enumerate(conn_exp.sql_log) if "FOR UPDATE" in s)
        clock_idx = next(i for i, s in enumerate(conn_exp.sql_log) if "clock_timestamp()" in s)
        self.assertGreater(clock_idx, lock_idx)

        conn_state_exp = _FakePlanConn({}, {}, plan_row=("metadata_enrichment_batch", "expired", {"plan_hash": ph}, body, {"status": "approved"}), is_expired=False)
        with self.assertRaises(ValueError):
            _load_approved_plan_for_apply(conn_state_exp, "exp1", ph)

        # Before expiry (is_expired=False, state='previewed') -> accepted
        conn_ok = _FakePlanConn({}, {}, plan_row=("metadata_enrichment_batch", "previewed", {"plan_hash": ph}, body, {"status": "approved"}), is_expired=False)
        loaded_body, _res, state = _load_approved_plan_for_apply(conn_ok, "exp1", ph)
        self.assertEqual(state, "previewed")
        self.assertEqual(loaded_body["batch_id"], "exp1")

    def test_pagination_500_videos_200_uneven_candidates_no_loss_no_dups(self) -> None:
        from common.metadata_enrichment import plan_enrichment_batch

        # 500 keepers, exactly 200 unevenly distributed fillable candidates
        fillable_indices = set(range(0, 80)) | set(range(150, 210)) | set(range(350, 410))
        self.assertEqual(len(fillable_indices), 200)
        keepers = {}
        dups = {}
        for i in range(500):
            kid = f"k{i:04d}"
            is_fill = i in fillable_indices
            keepers[kid] = _keeper({"id": kid, "plot": "" if is_fill else "Already filled", "scene_match_external_id": f"s-{i}"})
            dups[kid] = [_identical_dup(f"l{i:04d}", {"plot": f"Plot {i}", "scene_match_external_id": f"s-{i}"})]

        conn = _FakePlanConn(keepers, dups)
        collected: list[str] = []
        cursor = None
        seen_cursors: set[str] = set()
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 100)
            res = plan_enrichment_batch(conn, batch_id=f"pg-{pages}", video_limit=25, scan_limit=40, conflict_limit=0, after_video_id=cursor)
            for c in res["candidates"]:
                collected.append(c["video_id"])
            cursor = res["next_cursor"]
            if cursor is None:
                break
            self.assertNotIn(cursor, seen_cursors)
            seen_cursors.add(cursor)

        expected = sorted(f"k{i:04d}" for i in fillable_indices)
        self.assertEqual(sorted(collected), expected)
        self.assertEqual(len(collected), len(set(collected)))

        # Reject combined video_ids + after_video_id
        with self.assertRaises(ValueError):
            plan_enrichment_batch(conn, video_ids=["k0001"], after_video_id="k0000")

        # Empty range returns next_cursor=None
        empty_res = plan_enrichment_batch(_FakePlanConn({}, {}), batch_id="empty", video_limit=25)
        self.assertEqual(empty_res["candidates"], [])
        self.assertIsNone(empty_res["next_cursor"])

    def test_real_10000_conflict_scale_and_incomplete_duplicate_evidence(self) -> None:
        import json
        import tracemalloc
        from common.metadata_enrichment import plan_enrichment_batch

        # Generator A: 2,000 keepers x 5 conflicting fields = 10,000 real synthetic conflicts
        keepers: dict[str, dict] = {}
        dups: dict[str, list[dict]] = {}
        for i in range(2000):
            kid = f"kc{i:04d}"
            keepers[kid] = _keeper({
                "id": kid,
                "title": f"Title A {i}",
                "plot": "" if i < 5 else f"Plot A {i}",
                "studio": f"StudioA{i}",
                "date_released": "2020-01-01",
                "categories": ["CatA"],
                "tags": ["TagA"],
                "scene_match_external_id": f"sc-{i}",
            })
            dups[kid] = [_identical_dup(f"lc{i:04d}", {
                "title": f"Title B {i}",
                "plot": f"Plot B {i}",
                "studio": f"StudioB{i}",
                "date_released": "2021-02-02",
                "categories": ["CatB"],
                "tags": ["TagB"],
                "scene_match_external_id": f"sc-{i}",
            })]

        # Verify generator truly produces >= 10,000 conflicts across the full dataset
        total_gen_conflicts = 0
        for kid, k in keepers.items():
            for fld in AUTO_ENRICHABLE_FIELDS:
                if plan_field_decision(k, dups[kid], fld)["action"] == "conflict":
                    total_gen_conflicts += 1
        self.assertGreaterEqual(total_gen_conflicts, 10_000)

        conn = _FakePlanConn(keepers, dups)
        tracemalloc.start()
        res = plan_enrichment_batch(conn, batch_id="scale-10k", video_limit=5, scan_limit=20, conflict_limit=20, suggestion_limit=10)
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        payload_bytes = len(json.dumps(res).encode("utf-8"))
        self.assertEqual(res["summary"]["videos_to_update"], 5)
        self.assertLessEqual(res["summary"]["conflicts_returned"], 20)
        self.assertLessEqual(res["summary"]["review_suggestions_returned"], 10)
        self.assertLess(payload_bytes, 64 * 1024)
        self.assertLess(peak, 32 * 1024 * 1024)
        self.assertLessEqual(conn.rows_returned, 100)  # scan_limit bounded DB reads!

        # Generator B: single film with 120 duplicate sources > max_dups_per_keeper=50 -> deferred
        k_big = {"k_big": _keeper({"id": "k_big", "scene_match_external_id": "big-1"})}
        d_big = {"k_big": [_identical_dup(f"lb{j:04d}", {"plot": "Same plot", "scene_match_external_id": "big-1"}) for j in range(120)]}
        conn_big = _FakePlanConn(k_big, d_big)
        res_big = plan_enrichment_batch(conn_big, batch_id="big-dup", max_dups_per_keeper=50)
        self.assertEqual(res_big["candidates"], [])
        self.assertEqual(res_big["summary"]["deferred_incomplete_evidence"], 1)

    def test_categories_visible_in_audit_events_and_snapshot_channel_fallback(self) -> None:
        from unittest.mock import patch
        from common.admin_audit_events import VIDEO_FIELDS, _filter_changes
        from common import metadata_enrichment as me

        # 1. categories must be allowlisted for read-side audit projection
        self.assertIn("categories", VIDEO_FIELDS)
        filtered = _filter_changes(
            "metadata_update",
            {
                "categories": {
                    "before": [],
                    "after": ["Action"],
                    "before_overridden": False,
                    "after_overridden": False,
                    "source": "enrichment",
                    "reason": "identical_fill",
                    "batch_id": "b1",
                }
            },
        )
        self.assertIn("categories", filtered)
        self.assertEqual(filtered["categories"]["after"], ["Action"])
        self.assertEqual(filtered["categories"]["batch_id"], "b1")

        # 2. Historical snapshot missing channel_name resolves via video_sources/videos
        self.assertEqual(me._extract_telegram_channel_id("telegram:-100123456:77:doc9"), "123456")
        self.assertIsNone(me._extract_telegram_channel_id("stashdb:scene-1"))

        snap_row = (
            "k1",
            "telegram:-100123456:77:doc9",
            "phash",
            {
                "video": {
                    "id": "telegram:-100123456:77:doc9",
                    "studio": "Naughty Channel",
                    "duration": 1800,
                    "scene_match_source": "stashdb",
                    "scene_match_external_id": "scene-1",
                }
            },
            False,  # live_exists
            None, None, None, None, None, None, None, None, None,
            None, None, None, None, None, None, 0, None,
        )
        entry_by_source = me._build_dup_entry(snap_row)
        entry_by_channel = me._build_dup_entry(snap_row)
        entry_by_channel["loser_id"] = "telegram:-100999888:12:doc2"

        class _ChannelLookupConn:
            def __init__(self) -> None:
                self.queries: list[str] = []

            def execute(self, sql, params=None):
                self.queries.append(sql)
                if "vs.source_id = ANY" in sql:
                    return _FakeCursor([("telegram:-100123456:77:doc9", "Naughty Channel")])
                if "stable_cid" in sql:
                    return _FakeCursor([("999888", "Naughty Channel")])
                return _FakeCursor([])

        lookup_conn = _ChannelLookupConn()
        me._populate_missing_snapshot_channel_names(lookup_conn, {"k1": [entry_by_source, entry_by_channel]})
        self.assertEqual(entry_by_source["video"]["channel_name"], "Naughty Channel")
        self.assertEqual(entry_by_channel["video"]["channel_name"], "Naughty Channel")
        # Both should now be rejected as junk studio matching resolved channel_name
        keeper = _keeper({"studio": "", "channel_name": "OtherKeeper"})
        for entry in (entry_by_source, entry_by_channel):
            res = plan_field_decision(keeper, [{**entry, "relation": classify_duplicate_relation(keeper, entry)}], "studio")
            self.assertEqual(res["action"], "noop")
            self.assertEqual(res["rejected_junk"], 1)

        # Top-level snapshot.channel_name fallback skips DB lookup
        snap_top = list(snap_row)
        snap_top[3] = {**snap_row[3], "channel_name": "TopLevelChannel"}
        top_entry = me._build_dup_entry(tuple(snap_top))
        self.assertEqual(top_entry["video"]["channel_name"], "TopLevelChannel")
        noop_conn = _ChannelLookupConn()
        me._populate_missing_snapshot_channel_names(noop_conn, {"k1": [top_entry]})
        self.assertEqual(noop_conn.queries, [])

        # 3. compute_gap_report uses normalized junk_studio_matches_channel SQL (P1.3)
        captured_sql: list[str] = []

        class _GapConn:
            def execute(self, sql, params=None):
                captured_sql.append(sql)
                if "AS junk_studio_matches_channel" in sql:
                    return _FakeCursor([(10, 5, 1, 0, 2, 1, 2, 3, 4, 5, 1, 2, 1, 0, 1, 1, 3)])
                if "FROM video_proposals" in sql:
                    return _FakeCursor([(0,)])
                return _FakeCursor([])

        with patch.object(me, "plan_enrichment_batch", return_value={"candidates": [], "conflicts": [], "review_suggestions": [], "summary": {}}), \
             patch.object(me, "_classify_matched_gap_reasons", return_value={}):
            report = me.compute_gap_report(_GapConn(), scan_limit=10)
        self.assertEqual(report["global_counts"]["junk_studio_matches_channel"], 3)
        gap_sql = next(s for s in captured_sql if "AS junk_studio_matches_channel" in s)
        self.assertIn("^aaen[[:space:]]+", gap_sql)
        self.assertIn("[^[:alnum:]_]+", gap_sql)
        self.assertNotIn("btrim(lower(v.studio)) = btrim(lower(coalesce(v.channel_name, '')))", gap_sql)

    def test_list_field_tags_and_categories_strip_ad_markers_and_channel_names(self) -> None:
        from common.metadata_enrichment_quality import filter_junk_list_items

        raw = ["Only Guys: The best Gay Bareback Porn ☣️💦", "https://t.me/spam", "@promo_ch", "AAEN Channel", "KeeperChan", "Creampie"]
        kept, removed = filter_junk_list_items("tags", raw, channel_names={"KeeperChan"})
        self.assertEqual(kept, ["Creampie"])
        self.assertEqual(removed, 5)
        self.assertTrue(is_junk_value("tags", ["Only Guys: The best Gay Bareback Porn", "https://t.me/spam"])[0])
        self.assertFalse(is_junk_value("tags", ["Creampie", "https://t.me/spam"])[0])

        # Donor with mixed junk + valid tag fills only the clean tag and counts removed junk
        keeper = _keeper({"tags": [], "channel_name": "KeeperChan"})
        dup = _identical_dup("lt1", {"tags": ["Only Guys: The best Gay Bareback Porn ☣️💦", "Creampie"]})
        res = plan_field_decision(keeper, [dup], "tags")
        self.assertEqual(res["action"], "fill")
        self.assertEqual(res["fill"]["after"], ["Creampie"])
        self.assertEqual(res["rejected_junk"], 1)

        # Donor with ONLY junk tags is completely skipped
        dup_all_junk = _identical_dup("lt2", {"tags": ["Only Guys: The best Gay Bareback Porn ☣️💦", "KeeperChan"]})
        res_junk = plan_field_decision(keeper, [dup_all_junk], "tags")
        self.assertEqual(res_junk["action"], "noop")
        self.assertEqual(res_junk["rejected_junk"], 2)


if __name__ == "__main__":
    unittest.main()
