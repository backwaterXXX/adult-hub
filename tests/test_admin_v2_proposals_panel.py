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
        self.assertIn("'/admin/api/v2/proposals'", self.panel)
        self.assertIn("'/admin/api/v2/proposals/overview'", self.panel)
        self.assertIn("/decision", self.panel)
        self.assertIn("Object.assign(window.AdminV2, { loadProposals });", self.panel)

    def test_panel_separates_the_decision_from_the_cast_write(self):
        self.assertIn("records the decision", self.panel)
        self.assertIn("Apply to cast", self.panel)
        self.assertIn("`${endpoint}/apply`", self.panel)
        self.assertIn("postJson(`${endpoint}/apply`", self.panel)

    def test_the_row_shows_the_reference_photo_and_the_compared_face(self):
        self.assertIn("face-pair", self.panel)
        self.assertIn("/evidence`", self.panel)
        self.assertIn("reference", self.panel)
        self.assertIn("matched at ", self.panel)
        self.assertIn("is-large", self.panel)
        self.assertIn(".face-pair", (REPO_ROOT / "resolver" / "static" / "admin-v2"
                                     / "admin-v2.css").read_text(encoding="utf-8"))

    def test_an_applied_claim_is_shown_as_stored_in_the_cast(self):
        self.assertIn("proposal.applied", self.panel)
        self.assertIn("in cast", self.panel)


if __name__ == "__main__":
    unittest.main()
