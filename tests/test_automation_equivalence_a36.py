"""A36 equivalence proof: batched automation.run() vs per-item _name_answers()."""

import json
import time
from unittest import mock

from pg_helper import PgTestCase, reset_db

from common import automation, db


def _seed_equivalence_fixture(conn) -> None:
    with conn:
        conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name) VALUES "
            "('c1', 'synth', 's1', 'Chloe O''Connor'),"
            "('c2', 'synth', 's2', 'Canonical Star'),"
            "('c3', 'synth', 's3', 'Ambig One'),"
            "('c4', 'synth', 's4', 'Ambig-One'),"
            "('c5', 'synth', 's5', 'Direct Id Star'),"
            "('c6', 'synth', 's6', 'Already Cast')"
        )
        conn.execute(
            "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) VALUES "
            "('c2', 'Approved Alias', 'approvedalias', 'manual', TRUE),"
            "('c2', 'Unapproved Alias', 'unapprovedalias', 'manual', FALSE)"
        )
        conn.execute(
            "INSERT INTO videos (id, title, duration, performers) VALUES "
            "('v1', 'Film 1', 600, '[]'::jsonb),"
            "('v2', 'Film 2', 600, '[\"Already Cast\"]'::jsonb),"
            "('v3', 'Film 3', 600, '[]'::jsonb)"
        )
        conn.execute(
            "INSERT INTO video_metadata_overrides (video_id, fields) VALUES "
            "('v3', '{\"performers\": [\"Chloe O''Connor\"]}'::jsonb)"
        )
        proposals = [
            # Direct hit with diacritics/punctuation difference
            ("p_diacritic", "v1", "performer_name", None, {"candidate": "Chloë OConnor"}, {}),
            # Approved alias
            ("p_alias_ok", "v1", "performer_name", None, {"candidate": "Approved Alias"}, {"resolved_by_alias": True}),
            # Unapproved alias -> must defer
            ("p_alias_no", "v1", "performer_name", None, {"candidate": "Unapproved Alias"}, {}),
            # Ambiguous -> review.name_ambiguous
            ("p_ambig", "v1", "performer_name", None, {"candidate": "Ambig One"}, {}),
            # Direct performer_id
            ("p_direct_id", "v1", "cast", "c5", {"performer_id": "c5", "performer_name": "Direct Id Star"}, {}),
            # Missing unknown -> defer
            ("p_unknown", "v1", "performer_name", None, {"candidate": "Future Wakeup"}, {}),
            # Invalid empty claim -> reject.invalid_claim
            ("p_invalid", "v1", "performer_name", None, {"name": "Wrong Key"}, {}),
            # Already satisfied -> auto_apply.already_satisfied
            ("p_satisfied", "v2", "performer_name", None, {"candidate": "Already Cast"}, {}),
        ]
        for pid, vid, kind, perf_id, payload, evidence in proposals:
            conn.execute(
                "INSERT INTO video_proposals "
                "(proposal_id, video_id, kind, performer_id, source, status, payload, evidence, dedupe_key) "
                "VALUES (%s, %s, %s, %s, 'caption', 'pending', %s::jsonb, %s::jsonb, %s)",
                (pid, vid, kind, perf_id, json.dumps(payload), json.dumps(evidence), f"dk-{pid}"),
            )


def _snapshot_decisions(conn) -> dict[str, tuple]:
    rows = conn.execute(
        "SELECT proposal_id, rule_id, decision, outcome, changed, details "
        "FROM automation_decisions ORDER BY decision_id"
    ).fetchall()
    out: dict[str, tuple] = {}
    for pid, rule_id, decision, outcome, changed, details in rows:
        raw_det = json.loads(details) if isinstance(details, str) else (details or {})
        det = dict(raw_det)
        det.pop("names_version", None)
        det.pop("retry_in_seconds", None)
        out[str(pid)] = (str(rule_id), str(decision), str(outcome), bool(changed), det)
    return out


class AutomationEquivalenceA36Test(PgTestCase):
    def test_batched_run_matches_per_item_reference_per_proposal_id(self) -> None:
        now_t = time.time()

        # Run 1: Optimized batched path
        _seed_equivalence_fixture(self.conn)
        with self.conn:
            rep_opt = automation.run(self.conn, limit=50, now=now_t)
        dec_opt = _snapshot_decisions(self.conn)

        # Add alias + wake up deferred item + empty pass
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
                "VALUES ('c1', 'Future Wakeup', 'futurewakeup', 'manual', TRUE)"
            )
            rep_wake_opt = automation.run(self.conn, limit=50, now=now_t + 200_000.0)
            rep_empty_opt = automation.run(self.conn, limit=50, now=now_t + 200_100.0)
        dec_wake_opt = _snapshot_decisions(self.conn)

        # Run 2: Reset DB cleanly and force per-item _name_answers reference lookup
        self.conn.commit()
        reset_db(self.db_url)
        with self.conn:
            self.conn.execute("ALTER TABLE videos ALTER COLUMN duration SET DEFAULT 600")
        _seed_equivalence_fixture(self.conn)
        with mock.patch.object(automation, "_batch_name_answers", return_value={}):
            with self.conn:
                rep_ref = automation.run(self.conn, limit=50, now=now_t)
            dec_ref = _snapshot_decisions(self.conn)

            with self.conn:
                self.conn.execute(
                    "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved) "
                    "VALUES ('c1', 'Future Wakeup', 'futurewakeup', 'manual', TRUE)"
                )
                rep_wake_ref = automation.run(self.conn, limit=50, now=now_t + 200_000.0)
                rep_empty_ref = automation.run(self.conn, limit=50, now=now_t + 200_100.0)
            dec_wake_ref = _snapshot_decisions(self.conn)

        self.assertEqual(rep_opt["rules"], rep_ref["rules"])
        self.assertEqual(dec_opt, dec_ref)
        self.assertEqual(rep_wake_opt["rules"], rep_wake_ref["rules"])
        self.assertEqual(dec_wake_opt, dec_wake_ref)
        self.assertEqual(rep_empty_opt["considered"], rep_empty_ref["considered"])
        self.assertEqual(rep_empty_opt["rules"], rep_empty_ref["rules"])
        self.assertEqual(dec_wake_opt["p_unknown"][0], "review.identity_assignment")

    def test_parallel_skip_locked_splits_queue_without_overlap(self) -> None:
        import threading

        _seed_equivalence_fixture(self.conn)
        self.conn.commit()
        c_init = db.connect(self.db_url)
        try:
            with c_init:
                automation.ensure_rules(c_init)
            c_init.commit()
        finally:
            c_init.close()

        reports = []
        errors = []

        def _worker():
            conn = db.connect(self.db_url)
            try:
                with conn:
                    reports.append(automation.run(conn, limit=4, now=time.time()))
                conn.commit()
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        ids1 = {s["proposal_id"] for s in reports[0]["samples"]}
        ids2 = {s["proposal_id"] for s in reports[1]["samples"]}
        self.assertEqual(len(ids1), 4)
        self.assertEqual(len(ids2), 4)
        self.assertEqual(ids1 & ids2, set())
