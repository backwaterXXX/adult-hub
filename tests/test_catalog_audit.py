"""Catalog audit detectors: the damage each check is meant to catch."""

from pg_helper import PgTestCase

from scripts.catalog_audit import build_report


def _checks(report):
    return {one["key"]: one for one in report["checks"]}


class CatalogAuditCase(PgTestCase):
    def _performer(self, canonical_id, name, videos=1, *, photo=False, search=()):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats (canonical_id, canonical_name, search_names,"
                " video_count, has_photo) VALUES (%s,%s,%s,%s,%s)",
                (canonical_id, name, list(search), videos, photo))

    def _credit(self, video_id, name, position=0):
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id) VALUES (%s) ON CONFLICT DO NOTHING", (video_id,))
            self.conn.execute(
                "INSERT INTO video_performers (video_id, performer_name, position)"
                " VALUES (%s,%s,%s)", (video_id, name, position))

    def _meta(self, *, hours_old=0, row_count=0):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats_meta (id, config_fingerprint, refreshed_at, row_count)"
                " VALUES (TRUE,'test', now() - make_interval(hours => %s), %s)",
                (hours_old, row_count))


class TestDuplicateIdentities(CatalogAuditCase):
    def test_split_multi_word_name_is_reported(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", 15)
        self._performer("stashdb:bbb", "Rhyheim Shabazz", 137)
        check = _checks(build_report(self.conn))["duplicate_identities"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "Rhyheim Shabazz")
        self.assertEqual(len(check["details"][0]["identities"]), 2)

    def test_mononyms_are_not_treated_as_one_person(self):
        self._performer("fansdb:aaa", "Angel", 1)
        self._performer("stashdb:bbb", "Angel", 8)
        check = _checks(build_report(self.conn))["duplicate_identities"]
        self.assertEqual(check["count"], 0)

    def test_single_identity_is_clean(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", 15)
        check = _checks(build_report(self.conn))["duplicate_identities"]
        self.assertEqual(check["count"], 0)


class TestStudioPrefixedNames(CatalogAuditCase):
    def test_glued_studio_label_is_reported_with_the_clean_name(self):
        self._performer("fansdb:aaa", "ChaosMen Argos")
        check = _checks(build_report(self.conn))["studio_prefixed_names"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["suggested"], "Argos")

    def test_real_name_whose_first_word_is_a_studio_shorthand_is_kept(self):
        self._performer("fansdb:aaa", "Lucas Dias")
        check = _checks(build_report(self.conn))["studio_prefixed_names"]
        self.assertEqual(check["count"], 0)


class TestUnresolvedCredits(CatalogAuditCase):
    def test_credit_without_a_profile_is_reported(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._credit("v1", "Known Guy")
        self._credit("v2", "Ghost Performer")
        check = _checks(build_report(self.conn))["unresolved_credits"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "Ghost Performer")
        self.assertEqual(check["details"][0]["videos"], 1)

    def test_search_names_and_catalog_aliases_resolve_credits(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", search=["Rhyheim"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('fansdb:aaa','fansdb','aaa','Rhyheim Shabazz')")
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin)"
                " VALUES ('fansdb:aaa','Rhy','rhy','fansdb')")
        self._credit("v1", "Rhyheim")
        self._credit("v2", "Rhy")
        check = _checks(build_report(self.conn))["unresolved_credits"]
        self.assertEqual(check["count"], 0)

    def test_site_label_is_not_reported_as_a_lost_credit(self):
        self._credit("v1", "KeptSecret")
        check = _checks(build_report(self.conn))["unresolved_credits"]
        self.assertEqual(check["count"], 0)


class TestMissingPhotos(CatalogAuditCase):
    def test_performers_without_artwork_are_counted(self):
        self._performer("fansdb:aaa", "Has Photo", 5, photo=True)
        self._performer("fansdb:bbb", "No Photo", 3)
        check = _checks(build_report(self.conn))["missing_photos"]
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "No Photo")


class TestStatsFreshness(CatalogAuditCase):
    def test_fresh_snapshot_with_matching_row_count_is_clean(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._meta(hours_old=1, row_count=1)
        check = _checks(build_report(self.conn))["stats_freshness"]
        self.assertEqual(check["count"], 0)

    def test_stale_snapshot_and_row_count_drift_are_reported(self):
        self._performer("fansdb:aaa", "Known Guy")
        self._meta(hours_old=72, row_count=42)
        problems = _checks(build_report(self.conn))["stats_freshness"]["details"]
        reasons = {one["problem"] for one in problems}
        self.assertEqual(reasons, {"snapshot is stale",
                                   "row_count disagrees with the table"})
