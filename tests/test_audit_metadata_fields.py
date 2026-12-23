"""Metadata gaps are only reported when the source can actually fill them.

Etap 9C: enrichment eligibility is the full (scene_match_source,
scene_match_external_id) pair after trim — not ``scene_matched_at``, which the
October-2026 negative cache also set (raport 9D group A).
"""

from __future__ import annotations

import unittest

from sync.duplicate_job_library_audit import _missing_metadata_fields


def _source(**overrides):
    base = {"title": "Scene", "studio": "Studio", "thumbnail": "http://thumb/x.jpg",
            "scene_matched_at": None, "scene_match_source": None,
            "scene_match_external_id": None}
    base.update(overrides)
    return base


def _matched_source(**overrides):
    base = _source(scene_match_source="stashdb:oshash", scene_match_external_id="s-1",
                   scene_matched_at="2026-11-01 10:00:00+00")
    base.update(overrides)
    return base


def _effective(**overrides):
    base = {"title": "Scene", "studio": "Studio", "performers": [], "plot": ""}
    base.update(overrides)
    return base


class MissingMetadataFieldsTest(unittest.TestCase):
    def test_unmatched_item_does_not_report_plot_or_performers(self):
        fields = _missing_metadata_fields(_effective(), _source())

        self.assertEqual(fields, [])

    def test_unmatched_item_reports_title_and_thumbnail_but_not_studio(self):
        # The channel label lives in channel_name; a studio arrives only with a
        # scene match, so an unmatched item cannot be missing one.
        fields = _missing_metadata_fields(
            _effective(studio="", title=""), _source(studio="", thumbnail=""))

        self.assertEqual(fields, ["title", "thumbnail"])

    def test_matched_item_reports_a_missing_studio(self):
        fields = _missing_metadata_fields(
            _effective(studio="", plot="Plot", performers=["Jane Doe"]),
            _matched_source(studio=""))

        self.assertEqual(fields, ["studio"])

    def test_matched_item_reports_plot_and_performers(self):
        fields = _missing_metadata_fields(
            _effective(), _matched_source())

        self.assertEqual(fields, ["performers", "plot"])

    def test_matched_item_with_metadata_reports_nothing(self):
        fields = _missing_metadata_fields(
            _effective(plot="A plot", performers=["Jane Doe"]),
            _matched_source())

        self.assertEqual(fields, [])

    def test_blank_scene_match_is_not_enrichable(self):
        fields = _missing_metadata_fields(
            _effective(),
            _source(scene_match_source="   ", scene_match_external_id="   "))

        self.assertEqual(fields, [])

    def test_date_without_pair_is_not_enrichable(self):
        # Raport 9D group A: the 10/2026 negative cache set scene_matched_at
        # only; such films have nothing to enrich from.
        fields = _missing_metadata_fields(
            _effective(), _source(scene_matched_at="2026-10-09 12:00:00+00"))

        self.assertEqual(fields, [])

    def test_partial_identifier_is_not_enrichable(self):
        for overrides in (
            {"scene_match_source": "stashdb:oshash", "scene_match_external_id": None},
            {"scene_match_source": None, "scene_match_external_id": "s-1"},
        ):
            fields = _missing_metadata_fields(_effective(), _source(**overrides))
            self.assertEqual(fields, [], overrides)

    def test_pair_without_date_is_enrichable(self):
        # Raport 9D group B (merge bug): the identifiers exist, so the gap is
        # fillable even though scene_matched_at was lost.
        fields = _missing_metadata_fields(
            _effective(),
            _source(scene_match_source="stashdb:phash", scene_match_external_id="s-2"))

        self.assertEqual(fields, ["performers", "plot"])

    def test_overrides_fill_the_gap(self):
        fields = _missing_metadata_fields(
            _effective(plot="", performers=[]),
            _matched_source())

        self.assertEqual(fields, ["performers", "plot"])
        fields = _missing_metadata_fields(
            _effective(plot="Override plot", performers=["Jane Doe"]),
            _matched_source())
        self.assertEqual(fields, [])


if __name__ == "__main__":
    unittest.main()
