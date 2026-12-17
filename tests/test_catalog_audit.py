"""Catalog audit detectors: the damage each check is meant to catch."""

import os
from pathlib import Path
import tempfile
from unittest import mock

from pg_helper import PgTestCase

from common.catalog_audit import build_report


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
    def setUp(self):
        super().setUp()
        self._media_tmp = tempfile.TemporaryDirectory(prefix="ah_audit_media_")
        self.addCleanup(self._media_tmp.cleanup)
        self.media = Path(self._media_tmp.name)
        (self.media / "performers").mkdir()
        (self.media / "photos").mkdir()
        self._env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _image(self, relative, content=b"neutral synthetic"):
        path = self.media / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _photo(self, name, thumb):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES (%s, %s)",
                (name, thumb),
            )

    def test_performers_without_artwork_are_counted(self):
        self._image("performers/has-photo.png")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_photos (name, thumb) VALUES (%s, %s)",
                ("Has Photo", "performers/has-photo.png"),
            )
        self._performer("fansdb:aaa", "Has Photo", 5, photo=True)
        self._performer("fansdb:bbb", "No Photo", 3)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["key"], "missing_photos")
        self.assertEqual(check["severity"], "info")
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "No Photo")
        self.assertEqual(check["details"][0]["videos"], 3)
        self.assertEqual(check["details"][0]["reason"], "no_artwork")
        self.assertIn("no_artwork=1", check["note"])

    def test_categories_count_artwork_unavailable_despite_flag_and_entries(self):
        self._image("performers/valid.png")
        local = self._image("performers/zero.png", b"")
        symlink = self.media / "performers" / "link.png"
        symlink.symlink_to(self.media / "performers" / "valid.png")
        self._photo("Valid Flag", "performers/valid.png")
        self._photo("Url Flag", "https://cdn.invalid/only-url.png")
        self._photo("Missing Flag", "performers/missing.png")
        self._photo("Zero Flag", "performers/zero.png")
        self._photo("Empty Flag", "")
        self._photo("Unsafe Flag", "../outside.png")
        self._photo("Symlink Flag", "performers/link.png")
        self._photo("Flipped Bad", "https://cdn.invalid/bad.png")
        self._photo("fallback actor", "performers/absent.png")
        self._image("photos/Fallback Actor.png")
        self._performer("fansdb:valid", "Valid Flag", 9, photo=True)
        self._performer("fansdb:url", "Url Flag", 8, photo=True)
        self._performer("fansdb:missing", "Missing Flag", 7, photo=True)
        self._performer("fansdb:zero", "Zero Flag", 6, photo=True)
        self._performer("fansdb:empty", "Empty Flag", 5, photo=True)
        self._performer("fansdb:unsafe", "Unsafe Flag", 4, photo=True)
        self._performer("fansdb:symlink", "Symlink Flag", 3, photo=True)
        self._performer("fansdb:flipped", "Flipped Bad", 2, photo=False)
        self._performer("fansdb:fallback", "Fallback Actor", 1, photo=False)
        self._performer("fansdb:none", "No Rows", 0, photo=False)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["severity"], "info")
        # Missing: 6 flagged rows with unusable entries + flipped false flag with
        # a bad entry + profile without rows.  Valid and fallback entries stay out.
        self.assertEqual(check["count"], 8)
        self.assertIn("unavailable_despite_flag=6", check["note"])
        self.assertIn("non_displayable_entries=1", check["note"])
        self.assertIn("no_artwork=1", check["note"])
        self.assertIn("media_root=ready", check["note"])
        by_name = {item["name"]: item for item in check["details"]}
        self.assertEqual(by_name["Url Flag"]["reason"], "unavailable_despite_flag")
        self.assertEqual(by_name["Flipped Bad"]["reason"], "non_displayable_entries")
        self.assertEqual(by_name["No Rows"]["reason"], "no_artwork")
        self.assertNotIn("Valid Flag", by_name)
        self.assertNotIn("Fallback Actor", by_name)
        self.assertNotIn("performers/", str(check))
        self.assertNotIn(str(self.media), str(check))
        self.assertEqual(local.read_bytes(), b"")

    def test_identity_conflict_is_separate_and_not_truncated_from_count(self):
        self._image("performers/twin.png")
        self._photo("Twin Actor", "performers/twin.png")
        self._performer("stashdb:twin-a", "Twin Actor", 4, photo=True)
        self._performer("stashdb:twin-b", "Twin Actor", 1, photo=False)
        check = _checks(build_report(self.conn, media_root=self.media, limit=1))["missing_photos"]
        self.assertEqual(check["count"], 2)
        self.assertIn("identity_conflict=2", check["note"])
        self.assertEqual(len(check["details"]), 1)
        self.assertEqual(check["details"][0]["reason"], "identity_conflict")

    def test_name_id_with_ambiguous_approved_alias_is_a_conflict(self):
        self._image("performers/alias.png")
        self._photo("Alias Actor", "performers/alias.png")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) VALUES "
                "('synthetic-alias-a','synthetic','a','Alias One',true),"
                "('synthetic-alias-b','synthetic','b','Alias Two',true)"
            )
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
                "VALUES ('synthetic-alias-a','Alias Actor',lower('Alias Actor'),'synthetic',true),"
                "('synthetic-alias-b','Alias Actor',lower('Alias Actor'),'synthetic',true)"
            )
        self._performer("name:Alias Actor", "Alias Actor", 2, photo=True)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["count"], 1)
        self.assertIn("identity_conflict=1", check["note"])

    def test_unmounted_or_empty_media_root_is_reported_as_unverifiable(self):
        self._performer("fansdb:flagged", "Previously Valid", 2, photo=True)
        self._performer("fansdb:unflagged", "Known Missing", 1, photo=False)
        absent = self.media / "not-mounted"
        check = _checks(build_report(self.conn, media_root=absent))["missing_photos"]
        self.assertEqual(check["severity"], "info")
        self.assertIn("media_root=unverified", check["note"])
        self.assertIn("unverifiable=1", check["note"])
        self.assertIn("no_artwork=1", check["note"])
        self.assertEqual(check["count"], 1)
        self.assertEqual(check["details"][0]["name"], "Known Missing")

    def test_fallback_file_existence_excludes_profile_from_missing(self):
        self._image("photos/Fallback Only.jpg")
        self._performer("fansdb:fallback", "Fallback Only", 3, photo=False)
        check = _checks(build_report(self.conn, media_root=self.media))["missing_photos"]
        self.assertEqual(check["count"], 0)
        self.assertIn("no_artwork=0", check["note"])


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
