"""Udział ponowień w partii katalogu na OBÓCH ścieżkach: z dedupem i bez.

`sync/scene_scraper_fingerprint_backfill.py` dobiera filmy do wyliczenia pHash na dwa
sposoby - zależnie od `PHASH_DEDUP_ENABLED`.  Port udziału ponowień trafił pierwotnie
tylko do gałęzi bez dedup, więc przy włączonym flagowym wyłączaniu duplikatów kolejka
`ORDER BY a.last_attempt_at ASC NULLS FIRST ... LIMIT n` nadal była zgłodniała: pula
filmów nigdy nie próbowanych jest przechodzona od najnowszych, więc ponownka po
trzydziestodniowym backoffzie nigdy nie stawała się pierwsza i nie dostawała żadnego
slotu.  To jest dokładnie ta sama gwóźdź, którą udział miał zamknąć.

Testy przypinają trzy rzeczy:

* **udział istnieje na obu ścieżkach** i jest identyczny liczbowo (`RETRY_SLOT_SHARE`),
  bo dotyczy kolejki, a nie wariantu, który tylko dorzuca strażnika obcych zadań;
* **strażnik dedup nie przestawia ponowień**: `NOT EXISTS` po aktywnych zadaniach
  resolvera zawęża zbiór kandydatów, nie priorytet - film z obcym zadaniem znika,
  a jego miejsce zajmuje następne ponowienie, nie ginie;
* **pula bez zaległości jest obojętna**: gdy nic nie dojrzało, ścieżka z udziałem
  zwraca wiersz w wiersz to samo co zapytanie wydane, więc poprawka niczego nie
  wprowadza w kod produkcyjnym przy flagach wyłączonych.

Wszystkie dane są FIKCYJnymi fixture'ami na izolowanej bazie: dowodzą drogi kodu,
nie katalogu żadnej instalacji.
"""

from __future__ import annotations

import os
import unittest

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from common.external_metadata import RETRY_SLOT_SHARE
from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
from common.phash_schedule_face import ACTIVE_PHASH_STATES, SCHEDULED_PHASH_OWNER
from pg_helper import PgTestCase

SOURCE = "telegram_phash_gen"
FOREIGN_OWNER = "admin-manual-requeue"
FINGERPRINT = "0123456789abcdef"

FRESH = 40
MATURED = 25
IMMATURE = 15
ALREADY_DONE = 10
LIMIT = 20


class _Guarded:
    """Which dedup flag the queue is currently reading."""

    def __init__(self, flag: bool):
        self.flag = flag

    def __enter__(self):
        from unittest.mock import patch
        self._patch = patch.dict(os.environ, {"PHASH_DEDUP_ENABLED": "true" if self.flag else "false"})
        self._patch.start()
        return self

    def __exit__(self, *_exc):
        self._patch.stop()
        return False


def slots(limit: int) -> int:
    return max(1, limit // RETRY_SLOT_SHARE)


class RetrySlotsOnBothPathsTests(PgTestCase):
    def setUp(self):
        super().setUp()
        self.fresh = self._seed("fresh", FRESH)
        self.matured = self._seed("matured", MATURED)
        self.immature = self._seed("immature", IMMATURE)
        self.done = self._seed("done", ALREADY_DONE)
        for vid in self.matured:
            self._attempt(vid, "error", next_days=-4, last_days=31)
        for vid in self.immature:
            self._attempt(vid, "error", next_days=29, last_days=2)
        for vid in self.done:
            self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                              " VALUES (%s,'PHASH',%s)", (vid, FINGERPRINT))
            self._attempt(vid, "error", next_days=-9, last_days=20)
        self.conn.commit()
        # Films a live resolver job already owns: the dedup guard must drop these and only
        # these, while the plain path (flag off) keeps serving them as before.
        self.foreign_queued = self.fresh[0]
        self.foreign_processing = self.fresh[1]
        self.foreign_own = self.fresh[2]        # scheduled owner -> not foreign
        self.foreign_finished = self.fresh[3]   # not an active state
        self.foreign_version = self.fresh[4]    # other algorithm_version -> stale, not blocking
        self._job(self.foreign_queued, "queued", SCHEDULED_PHASH_OWNER + "-other",
                  PHASH_ALGORITHM_VERSION)
        self._job(self.foreign_processing, "processing", FOREIGN_OWNER, PHASH_ALGORITHM_VERSION)
        self._job(self.foreign_own, "queued", SCHEDULED_PHASH_OWNER, PHASH_ALGORITHM_VERSION)
        self._job(self.foreign_finished, "done", FOREIGN_OWNER, PHASH_ALGORITHM_VERSION)
        self._job(self.foreign_version, "queued", FOREIGN_OWNER, "other-stash-version")
        self.conn.commit()

    # -- fixture helpers ---------------------------------------------------------------

    def _seed(self, kind: str, count: int) -> list[str]:
        ids = [f"telegram:-100:835:{kind}-{i}" for i in range(count)]
        for vid in ids:
            self.conn.execute(
                "INSERT INTO videos (id, provider, duration, first_seen)"
                " VALUES (%s,'telegram',1800, CURRENT_TIMESTAMP)", (vid,))
        return ids

    def _attempt(self, vid: str, outcome: str, next_days: int, last_days: int) -> None:
        self.conn.execute(
            "INSERT INTO external_metadata_attempts (entity_type, entity_key, source, outcome,"
            " attempt_count, error_streak, last_attempt_at, next_attempt_at)"
            " VALUES ('video',%s,%s,%s,7,7,"
            " CURRENT_TIMESTAMP - (%s || ' days')::interval,"
            " CURRENT_TIMESTAMP + (%s || ' days')::interval)",
            (vid, SOURCE, outcome, str(last_days), str(next_days)))

    def _job(self, vid: str, state: str, owner: str, version: str) -> None:
        # `video_phash_jobs_check` pins state='processing' to a live lease in the same row,
        # so the lease cannot be added by a follow-up update.
        leased = state == "processing"
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind, source_kind, lease_token,"
            " lease_until) VALUES (%s,%s,%s,%s,900000000,%s,%s,'phash','queue',%s,"
            " CASE WHEN %s::boolean THEN CURRENT_TIMESTAMP + interval '1 hour' END)",
            (f"job-{vid}", vid, version, PHASH_DECODER_PROFILE, owner, state,
             "l" if leased else None, str(leased)))

    def head(self, limit: int, *, dedup: bool) -> list[str]:
        from sync.scene_scraper_fingerprint_backfill import _fetch_phash_candidate_rows
        with _Guarded(dedup):
            rows = _fetch_phash_candidate_rows(self.conn, None, limit)
        self.conn.rollback()
        return [row[0] for row in rows]

    def eligible(self, *, dedup: bool) -> set[str]:
        """The admitted universe, computed straight from SQL with the same guard."""
        guard = ""
        params: list = [SOURCE]
        if dedup:
            guard = (" AND NOT EXISTS (SELECT 1 FROM video_phash_jobs j"
                     " WHERE j.video_id = v.id AND j.algorithm_version = %s"
                     "   AND j.decoder_profile = %s AND j.job_kind = 'phash'"
                     "   AND j.state = ANY(%s) AND j.submitted_by_user_id IS DISTINCT FROM %s)")
            params += [PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE,
                       list(ACTIVE_PHASH_STATES), SCHEDULED_PHASH_OWNER]
        rows = self.conn.execute(
            "SELECT v.id FROM videos v"
            " LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='PHASH'"
            " LEFT JOIN external_metadata_attempts a"
            "   ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s"
            " WHERE v.provider='telegram' AND v.duration > 0 AND f.video_id IS NULL"
            f"{guard}"
            " AND (a.entity_key IS NULL OR a.outcome <> 'error'"
            "      OR a.next_attempt_at <= CURRENT_TIMESTAMP)", tuple(params)).fetchall()
        self.conn.rollback()
        return {row[0] for row in rows}

    def matured_in(self, head: list[str]) -> list[str]:
        return [vid for vid in head if vid in set(self.matured)]

    # -- the invariants ----------------------------------------------------------------

    def test_retry_share_is_present_with_dedup_disabled(self):
        head = self.head(LIMIT, dedup=False)
        want = slots(LIMIT)
        got = len(self.matured_in(head))
        self.assertEqual(len(head), LIMIT)
        self.assertEqual(got, want, f"plain path must reserve {want} of {LIMIT}")
        self.assertEqual(len(head) - got, LIMIT - want)

    def test_retry_share_is_present_with_dedup_enabled(self):
        head = self.head(LIMIT, dedup=True)
        want = slots(LIMIT)
        got = len(self.matured_in(head))
        self.assertEqual(len(head), LIMIT)
        self.assertEqual(got, want, "the guarded path starved matured retries")

    def test_both_paths_reserve_the_identical_share(self):
        plain = self.head(LIMIT, dedup=False)
        guarded = self.head(LIMIT, dedup=True)
        self.assertEqual(len(self.matured_in(plain)), len(self.matured_in(guarded)))
        self.assertEqual(len(plain), len(guarded))

    def test_guard_drops_foreign_active_jobs_and_nothing_else(self):
        # The whole admitted universe, not a 20-row head: fresh films rank by id descending, so a
        # low fixture id would simply never reach the head and prove nothing about the guard.
        plain = set(self.head(LIMIT * 4, dedup=False))
        guarded = set(self.head(LIMIT * 4, dedup=True))
        self.assertIn(self.foreign_queued, plain)
        self.assertIn(self.foreign_processing, plain)
        self.assertNotIn(self.foreign_processing, guarded)
        self.assertNotIn(self.foreign_queued, guarded)
        # The scheduled owner's own job and a finished or version-mismatched job stay eligible.
        self.assertIn(self.foreign_own, guarded)
        self.assertIn(self.foreign_finished, guarded)
        self.assertIn(self.foreign_version, guarded)
        self.assertEqual(plain - guarded, {self.foreign_queued, self.foreign_processing})
        self.assertFalse(guarded - plain, "the guard must only remove rows")

    def test_guard_displacement_does_not_cost_a_retry(self):
        # Three of the fresh films are hidden by the guard, so the guarded head has a shorter
        # fresh run; the reserved retry block must stay whole either way.
        guarded = self.head(LIMIT, dedup=True)
        want = slots(LIMIT)
        self.assertEqual(len(self.matured_in(guarded)), want)
        self.assertEqual(guarded[:want], self.matured_in(guarded),
                         "matured retries are ranked first, so they occupy the reserved head")

    def test_starved_fresh_pool_spends_the_rest_of_the_batch_on_retries(self):
        # Leave barely any unattempted film: the share clause `GREATEST(share, limit - unattempted)`
        # must hand the freed budget to the backlog instead of returning a short batch.
        self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                          " SELECT id,'PHASH',%s FROM videos WHERE id LIKE '%%:fresh-%%'",
                          (FINGERPRINT,))
        self.conn.commit()
        scarce = slots(LIMIT) + 2
        for flag in (False, True):
            head = self.head(scarce, dedup=flag)
            self.assertEqual(len(head), scarce, f"batch short with dedup={flag}")
            self.assertEqual(len(self.matured_in(head)), scarce,
                             f"unspent budget must reach the backlog with dedup={flag}")

    def test_no_backlog_leaves_the_queue_row_for_row_as_shipped(self):
        self.conn.execute("UPDATE external_metadata_attempts SET next_attempt_at ="
                          " CURRENT_TIMESTAMP + interval '30 days' WHERE source=%s", (SOURCE,))
        self.conn.commit()
        shipped = [row[0] for row in self.conn.execute(
            "SELECT v.id FROM videos v"
            " LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='PHASH'"
            " LEFT JOIN external_metadata_attempts a"
            "   ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s"
            " WHERE v.provider='telegram' AND v.duration > 0 AND f.video_id IS NULL"
            "   AND (a.entity_key IS NULL OR a.outcome <> 'error'"
            "        OR a.next_attempt_at <= CURRENT_TIMESTAMP)"
            " ORDER BY a.last_attempt_at ASC NULLS FIRST, v.first_seen DESC NULLS LAST,"
            "          v.id DESC LIMIT %s", (SOURCE, LIMIT)).fetchall()]
        self.conn.rollback()
        self.assertEqual(self.head(LIMIT, dedup=False), shipped)
        guarded = self.head(LIMIT, dedup=True)
        self.assertEqual([v for v in shipped
                          if v not in (self.foreign_queued, self.foreign_processing)], guarded,
                         "with nothing matured the guarded path is the shipped order minus jobs")

    def test_immature_and_fingerprinted_films_never_take_a_slot(self):
        for flag in (False, True):
            universe = self.head(LIMIT * 4, dedup=flag)
            self.assertFalse(set(universe) & set(self.immature), f"immature served with dedup={flag}")
            self.assertFalse(set(universe) & set(self.done), f"fingerpinted served with dedup={flag}")
            self.assertEqual(len(universe), FRESH + MATURED - (2 if flag else 0))

    def test_head_never_leaves_the_admitted_universe_and_never_repeats_a_film(self):
        for flag in (False, True):
            head = self.head(LIMIT, dedup=flag)
            self.assertEqual(len(set(head)), len(head), "one film cannot hold two slots")
            self.assertTrue(set(head) <= self.eligible(dedup=flag))

    def test_the_select_writes_nothing_back(self):
        before = self.conn.execute(
            "SELECT md5(string_agg(entity_key || outcome || attempt_count || error_streak"
            " || next_attempt_at, '#' ORDER BY entity_key))"
            " FROM external_metadata_attempts").fetchone()[0]
        for flag in (False, True):
            for limit in (LIMIT, LIMIT * 4):
                self.head(limit, dedup=flag)
        after = self.conn.execute(
            "SELECT md5(string_agg(entity_key || outcome || attempt_count || error_streak"
            " || next_attempt_at, '#' ORDER BY entity_key))"
            " FROM external_metadata_attempts").fetchone()[0]
        self.assertEqual(before, after, "selecting a batch must not consume an attempt")

    def test_small_limits_keep_both_classes_reachable(self):
        for limit in (1, 2, 4, 8):
            for flag in (False, True):
                head = self.head(limit, dedup=flag)
                self.assertEqual(len(head), limit, f"limit={limit} dedup={flag}")
                retries = len(self.matured_in(head))
                self.assertEqual(retries, min(slots(limit), limit), f"limit={limit} dedup={flag}")
                self.assertTrue(retries > 0, f"limit={limit} dedup={flag} lost the retry class")

    def test_unserved_backlog_stays_due_for_the_next_pass(self):
        served = set(self.head(slots(LIMIT), dedup=True))
        remaining = set(self.matured) - served
        self.assertTrue(remaining, "fixture must leave retries behind")
        still = {row[0] for row in self.conn.execute(
            "SELECT a.entity_key FROM external_metadata_attempts a"
            " JOIN videos v ON v.id=a.entity_key"
            " LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='PHASH'"
            " WHERE a.source=%s AND a.outcome='error'"
            "   AND a.next_attempt_at <= CURRENT_TIMESTAMP AND f.video_id IS NULL", (SOURCE,))}
        self.conn.rollback()
        self.assertTrue(remaining <= still, "an unserved retry must not be marked as handled")
        # A wider batch reaches exactly the films the reserved share left behind, so the backlog is
        # deferred rather than forgotten - the failure mode the shipped ordering hid at 30k films.
        later = set(self.head(FRESH + MATURED, dedup=True))
        self.assertTrue(remaining <= later, "the next pass must reach the same backlog")
        self.assertEqual(served & remaining, set())


if __name__ == "__main__":
    unittest.main()
