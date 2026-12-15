"""Wiring of the cast proposal panel: tab, pane, script and lazy loader."""

from __future__ import annotations

from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "resolver" / "templates" / "admin_v2.html"
CORE = REPO_ROOT / "resolver" / "static" / "admin-v2" / "admin-v2-core.js"
PANEL = REPO_ROOT / "resolver" / "static" / "admin-v2" / "proposals.js"


class ProposalPanelWiringTest(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text(encoding="utf-8")
        self.core = CORE.read_text(encoding="utf-8")
        self.panel = PANEL.read_text(encoding="utf-8")

    def test_template_has_the_tab_the_pane_and_the_script(self):
        self.assertIn('id="libraryProposalsTab"', self.template)
        self.assertIn('aria-controls="libraryProposalsPane"', self.template)
        self.assertIn('id="libraryProposalsPane"', self.template)
        self.assertIn('aria-labelledby="libraryProposalsTab"', self.template)
        self.assertIn('/admin/assets-v2/proposals.js', self.template)

    def test_pane_exposes_the_parts_the_panel_fills(self):
        for anchor in ("proposalFeedback", "proposalSummary", "proposalRows",
                       "proposalSourceRows", "proposalHistoryRows", "proposalRefresh"):
            self.assertIn(f'id="{anchor}"', self.template, anchor)

    def test_core_unhides_the_pane_when_the_tab_is_active(self):
        # A pane missing from this map stays hidden for ever: the tab looks
        # dead even though its loader ran.
        self.assertIn("proposals: '#libraryProposalsPane'", self.core)

    def test_core_routes_the_tab_and_loads_it(self):
        self.assertIn("'proposals'", self.core)
        self.assertIn("if (tab === 'proposals') loadProposals();", self.core)
        self.assertIn("const loadProposals = (...args) => AV.loadProposals(...args);", self.core)

    def test_the_panel_speaks_to_the_proposal_api_only(self):
        # Every kind is read and decided on the one shared queue (Stage 6.4), so
        # the older per-kind proposals route must not be called any more.
        self.assertIn("'/admin/api/v2/proposal-queue'", self.panel)
        self.assertIn("'/admin/api/v2/proposal-queue/overview'", self.panel)
        self.assertIn("/decision", self.panel)
        self.assertIn("Object.assign(window.AdminV2, { loadProposals, loadSharedQueue });",
                      self.panel)
        self.assertNotIn("postJson('/admin/api/v2/proposals", self.panel)

    def test_panel_separates_the_decision_from_the_cast_write(self):
        self.assertIn("records the decision", self.panel)
        self.assertIn("Apply to cast", self.panel)
        self.assertIn("`${endpoint}/${encodeURIComponent(proposal.proposal_id)}/decision`",
                      self.panel)
        self.assertIn("`${queueEndpoint}/${encodeURIComponent(proposal.proposal_id)}/apply`",
                      self.panel)

    def test_the_row_shows_the_compared_face_and_a_set_of_references(self):
        self.assertIn("/evidence`", self.panel)
        self.assertIn("reference_urls", self.panel)
        self.assertIn("face-strip", self.panel)
        self.assertIn("matched at ", self.panel)
        css = (REPO_ROOT / "resolver" / "static" / "admin-v2" / "admin-v2.css").read_text(
            encoding="utf-8")
        self.assertIn(".face-strip", css)
        self.assertIn("overflow-x: auto", css)

    def test_the_enlarged_photo_is_an_overlay_outside_the_table(self):
        # Zooming in place pushed the neighbouring rows apart.
        self.assertIn("face-preview", self.panel)
        self.assertIn("document.body.append(overlay)", self.panel)
        self.assertNotIn("is-large", self.panel)
        css = (REPO_ROOT / "resolver" / "static" / "admin-v2" / "admin-v2.css").read_text(
            encoding="utf-8")
        self.assertIn(".face-preview", css)
        self.assertIn("position: fixed", css)

    def test_the_queue_names_the_film_and_never_its_provider_id(self):
        self.assertIn("proposal.video_title", self.panel)
        self.assertIn("'untitled film'", self.panel)
        self.assertNotIn("cell(proposal.video_id", self.panel)

    def test_tiles_are_square_and_the_window_holds_the_frame_and_the_references(self):
        css = (REPO_ROOT / "resolver" / "static" / "admin-v2" / "admin-v2.css").read_text(
            encoding="utf-8")
        self.assertIn("height: 88px", css)
        self.assertIn(".face-preview-panel", css)
        self.assertIn(".face-preview-frame img", css)
        self.assertIn(".face-preview-reference img", css)
        self.assertIn("face-preview-nav", self.panel)
        self.assertIn("stepPreview", self.panel)
        self.assertIn("ArrowRight", self.panel)

    def test_a_proposal_can_be_skipped_and_the_queue_filters_on_it(self):
        self.assertIn("'skipped'", self.panel)
        self.assertIn("Not sure", self.panel)
        self.assertIn('data-proposal-filter="skipped"', self.template)
        self.assertIn("status === 'rejected' || status === 'skipped'", self.panel)

    def test_an_applied_claim_is_shown_as_stored_in_the_cast(self):
        self.assertIn("proposal.applied", self.panel)
        self.assertIn("in cast", self.panel)


if __name__ == "__main__":
    unittest.main()
