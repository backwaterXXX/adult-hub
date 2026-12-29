"""Udział ponowień w puli kandydatów podpisów (caption) — naprawa zagłodzenia po 0.8.35.

Kontekst (zadanie `slots`, delta po #41): `autoqa-result.md` §5 pkt 1 zgłaszał udział ponowień
we **wszystkich** pulach kandydatów. Weryfikacja na bazie PR #41 (`b7982d4c`) zostawia jedną pulę,
w której zagłodzenie jest dowiezione na danych, a nie tylko wywnioskowane z sortowania:

* `telegram_caption_title_exact_v1` — 58 wierszy `error`, **wszystkie 58 po terminie**
  (`due_now = 58`, E9.3), pierwszy termin minął 2026-12-21 21:13 (E9.4), a mimo to
  `sum(attempt_count) = 58` dla 58 wierszy: **żaden błąd nie został ponowiony** przez ponad 7 dni,
  choć pula była stale opróżniana (4 981 wierszy w 7 d).
* To ten sam warunek, który `319aab7b` i `533883bd` zamknęły dla PHASH:
  `ORDER BY a.last_attempt_at ASC NULLS FIRST` stawia każdy nigdy niepróbowany film przed
  ponowieniem, którego backoff już wygasł.

Pozostałe pule z §5 pkt 1 dostały odpowiedź „nie dotyczy" z pomiaru, więc celowo nie są zmienione
(`slots-result.md` §2-§3).

Warstwy testów:

1. **bez bazy** — kontrakt kolejki: parametr udziału i LIMIT, niezmieniona selekcja wierszy,
   deterministyczna kolejność, pojedyncze zapytanie read-only, oba źródła (`exact`, `fuzzy`)
   czytające tę samą kolejkę, zachowana ścieżka awaryjna;
2. **na PostgreSQL** — zachowanie wierszowe: ponowienia wchodzą do pierwszej partii, świeże filmy
   dostają resztę partii, przy `limit=1` żadna klasa nie jest zagłodzona na stałe, zbiór
   dopuszczonych wierszy jest identyczny jak w zapytaniu wydanym, a backoff i rejestr prób
   zostają nietknięte.

Warstwa 2 wymaga `TEST_DATABASE_URL`; bez niego przeskakuje (tak jak
`tests/test_retry835_phash_slots.py`) i rozstrzyga ją CI. Wszystkie dane są fikcyjnymi
fixture'ami i nie opisują katalogu żadnej instalacji.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from common.external_metadata import RETRY_SLOT_SHARE

EXACT_SOURCE = "telegram_caption_title_exact_v1"
FUZZY_SOURCE = "telegram_caption_title_fuzzy_v1"

# The queue exactly as it shipped, kept as the regression pin: the patched queue must admit the
# same rows, keep each class in the same order, and take the same number of films per batch.
SHIPPED_QUERY = """SELECT v.id,v.source_text,v.duration
   FROM videos v LEFT JOIN external_metadata_attempts a
     ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s
   WHERE v.provider='telegram' AND v.source_text IS NOT NULL AND v.source_text<>''
     AND COALESCE((v.performer_resolution->>'priority')::integer,0)<70
     AND v.scene_match_external_id IS NULL
     AND NOT {marker}
     AND (a.entity_key IS NULL OR a.next_attempt_at<=CURRENT_TIMESTAMP)
   ORDER BY a.last_attempt_at ASC NULLS FIRST,v.first_seen ASC,v.id ASC LIMIT %s"""

# Predicates the shipped queue already had; the patch may reorder, never re-admit.
SHIPPED_FRAGMENTS = (
    "v.provider='telegram'",
    "v.source_text IS NOT NULL AND v.source_text<>''",
    "COALESCE((v.performer_resolution->>'priority')::integer,0)<70",
    "v.scene_match_external_id IS NULL",
    "(a.entity_key IS NULL OR a.next_attempt_at<=CURRENT_TIMESTAMP)",
    "a.entity_type='video' AND a.entity_key=v.id AND a.source=%s",
    "ORDER BY a.last_attempt_at ASC NULLS FIRST,v.first_seen ASC,v.id ASC",
)


def slots(limit: int) -> int:
    return max(1, int(limit) // RETRY_SLOT_SHARE)


def flat(text: str) -> str:
    return " ".join(str(text).split())


class _Recording:
    """Connection double: keeps statement and parameters, hands back a fixed head."""

    def __init__(self, rows=None, error: Exception | None = None):
        self.rows = list(rows or [])
        self.error = error
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, sql, params=None):
        self.calls.append((sql, tuple(params or ())))
        if self.error is not None:
            raise self.error
        return self

    def fetchall(self):
        return list(self.rows)

    @property
    def sql(self) -> str:
        return self.calls[-1][0]

    @property
    def params(self) -> tuple:
        return self.calls[-1][1]


class CaptionQueueContractTests(unittest.TestCase):
    """The queue's shape, pinned with no database involved."""

    def setUp(self):
        from sync import scene_scraper_caption_matches as module
        self.module = module

    def head(self, limit, source=EXACT_SOURCE, rows=None):
        conn = _Recording(rows=rows)
        rows_out = self.module._fetch_caption_title_rows(conn, source, limit)
        self.assertEqual(len(conn.calls), 1, "the queue must read with exactly one statement")
        return flat(conn.sql), conn.params, rows_out

    def test_retry_share_is_a_bounded_fraction_of_the_same_batch(self):
        for limit in (500, 100, 37, 4, 2, 1, 0, -9):
            with self.subTest(limit=limit):
                _sql, params, _rows = self.head(limit)
                batch = max(1, int(limit))
                self.assertEqual(params[0], EXACT_SOURCE)
                self.assertEqual(params[1], slots(batch), "retry share")
                self.assertEqual(params[2], batch, "whole batch when the fresh pool is dry")
                self.assertEqual(params[3], batch, "fresh films keep their own ceiling")
                self.assertEqual(params[4], batch, "LIMIT must stay on the shipped budget")
                self.assertLessEqual(params[1], batch)

    def test_share_never_buys_extra_slots_or_extra_transfer(self):
        _sql, params, _rows = self.head(500)
        self.assertEqual(params[4], 500)
        self.assertLess(params[1], params[4])

    def test_both_caption_sources_read_the_one_queue(self):
        exact_sql, exact_params, _ = self.head(120, EXACT_SOURCE)
        fuzzy_sql, fuzzy_params, _ = self.head(120, FUZZY_SOURCE)
        self.assertEqual(exact_sql, fuzzy_sql, "exact and fuzzy must not drift apart")
        self.assertEqual(exact_params[1:], fuzzy_params[1:])
        self.assertEqual(exact_params[0], EXACT_SOURCE)
        self.assertEqual(fuzzy_params[0], FUZZY_SOURCE)

    def test_stage_limits_still_reach_the_queue_unchanged(self):
        seen = {}

        def spy(conn, attempt_source, limit):
            seen[attempt_source] = limit
            return []

        with patch.object(self.module, "_fetch_caption_title_rows", spy):
            self.module._backfill_caption_title_matches(
                _Recording(), None, limit=100, sleep_sec=0, http_client=None)
            with patch.dict(os.environ, {"TELEGRAM_FUZZY_TITLE_MATCH": "true"}):
                self.module._backfill_fuzzy_title_matches(
                    _Recording(), None, limit=100, sleep_sec=0, http_client=None)
        self.assertEqual(seen, {EXACT_SOURCE: 100, FUZZY_SOURCE: 100})

    def test_shipped_eligibility_survives_word_for_word(self):
        from sync.scene_scraper_models import PART_MARKER_SQL
        sql, _params, _ = self.head(100)
        for fragment in SHIPPED_FRAGMENTS + (f"NOT {flat(PART_MARKER_SQL)}",):
            with self.subTest(fragment=fragment):
                self.assertIn(flat(fragment), sql)

    def test_matured_class_is_the_only_new_predicate_and_it_is_error_scoped(self):
        sql, _params, _ = self.head(100)
        self.assertEqual(sql.count("a.outcome = 'error'"), 2, "class and its partition key")
        self.assertIn("COALESCE(a.outcome = 'error' AND a.next_attempt_at<=CURRENT_TIMESTAMP,"
                      " false) AS matured", sql)
        self.assertNotIn("outcome <> 'error' OR a.next_attempt_at", sql.split("WHERE")[-1])

    def test_queue_ranks_matured_first_and_the_rank_is_total(self):
        sql, _params, _ = self.head(100)
        self.assertIn("c.slot <= GREATEST(%s, %s - p.unattempted)", sql)
        self.assertIn("NOT c.matured AND c.slot <= %s", sql)
        self.assertIn("ORDER BY c.matured DESC, c.slot, c.id ASC", sql)

    def test_statement_is_a_single_read(self):
        sql, _params, _ = self.head(100)
        lowered = sql.lower()
        self.assertFalse(lowered.rstrip().endswith(";"))
        self.assertNotIn(";", lowered)
        for verb in ("insert", "update ", "delete", "drop", "alter", "truncate", "for update"):
            with self.subTest(verb=verb):
                self.assertNotIn(verb, lowered)

    def test_unavailable_query_still_reports_none(self):
        conn = _Recording(error=RuntimeError("boom"))
        self.assertIsNone(self.module._fetch_caption_title_rows(conn, EXACT_SOURCE, 100))


class CaptionRetrySlotsOnRealRowsTests(pg_helper.PgTestCase):
    """Row-level fairness; needs PostgreSQL, skips when TEST_DATABASE_URL is absent."""

    LIMIT = 20
    FRESH = 60
    MATURED = 10
    IMMATURE = 7
    REFRESH = 5

    def setUp(self):
        super().setUp()
        self.fresh = self._videos("fresh", self.FRESH)
        self.matured = self._videos("matured", self.MATURED)
        self.immature = self._videos("immature", self.IMMATURE)
        self.refresh = self._videos("refresh", self.REFRESH)
        for vid in self.matured:
            self._attempt(vid, "error", next_days=-3, last_days=4, streak=4)
        for vid in self.immature:
            self._attempt(vid, "error", next_days=6, last_days=1, streak=2)
        for vid in self.refresh:
            self._attempt(vid, "no_match", next_days=-1, last_days=31, streak=0)
        self.conn.commit()
        self.matured_set = set(self.matured)

    def _videos(self, kind: str, count: int) -> list[str]:
        ids = [f"telegram:-100:836:{kind}-{i:03d}" for i in range(count)]
        for offset, vid in enumerate(ids):
            self.conn.execute(
                "INSERT INTO videos (id, provider, duration, source_text, first_seen)"
                " VALUES (%s,'telegram',1200,%s,"
                " CURRENT_TIMESTAMP + (%s || ' seconds')::interval)",
                (vid, f"caption {kind} {offset}", str(offset)))
        return ids

    def _attempt(self, vid, outcome, *, next_days, last_days, streak) -> None:
        self.conn.execute(
            "INSERT INTO external_metadata_attempts (entity_type, entity_key, source, outcome,"
            " attempt_count, error_streak, last_attempt_at, next_attempt_at)"
            " VALUES ('video',%s,%s,%s,%s,%s,"
            " CURRENT_TIMESTAMP - (%s || ' days')::interval,"
            " CURRENT_TIMESTAMP + (%s || ' days')::interval)",
            (vid, EXACT_SOURCE, outcome, max(1, streak + 1), streak,
             str(last_days), str(next_days)))

    def _fetch(self, sql, params):
        rows = self.conn.execute(sql, params).fetchall()
        self.conn.rollback()
        return [row[0] for row in rows]

    def head(self, limit, source=EXACT_SOURCE) -> list[str]:
        from sync import scene_scraper_caption_matches
        return [row[0] for row in
                scene_scraper_caption_matches._fetch_caption_title_rows(self.conn, source, limit)]

    def shipped_head(self, limit, source=EXACT_SOURCE) -> list[str]:
        from sync.scene_scraper_models import PART_MARKER_SQL
        return self._fetch(SHIPPED_QUERY.replace("{marker}", PART_MARKER_SQL), (source, limit))

    def test_matured_retries_reach_the_first_pass(self):
        self.assertEqual(
            [vid for vid in self.shipped_head(self.LIMIT) if vid in self.matured_set], [],
            "the shipped queue never reaches the due retries")
        head = self.head(self.LIMIT)
        self.assertEqual(len(head), self.LIMIT)
        self.assertEqual(len([vid for vid in head if vid in self.matured_set]), slots(self.LIMIT))
        self.assertIn(head[0], self.matured_set)

    def test_fresh_films_keep_the_rest_of_the_batch(self):
        head = self.head(self.LIMIT)
        served_fresh = [vid for vid in head if vid not in self.matured_set]
        self.assertEqual(len(served_fresh), self.LIMIT - slots(self.LIMIT))
        self.assertEqual(served_fresh, self.shipped_head(self.LIMIT)[:len(served_fresh)],
                         "the non-retry class must keep the order it shipped with")

    def test_dry_fresh_pool_spends_the_remainder_on_retries(self):
        for vid in self.fresh:
            self.conn.execute("UPDATE videos SET source_text='' WHERE id=%s", (vid,))
        self.conn.commit()
        head = self.head(self.MATURED + self.REFRESH)
        self.assertEqual(head[:self.MATURED], sorted(self.matured), "no due retry is left behind")
        self.assertEqual(set(head), set(self.matured) | set(self.refresh))

    def test_limit_one_starves_neither_class_forever(self):
        first = self.head(1)
        self.assertIn(first[0], self.matured_set, "the retry that waited longest leads the batch")
        # Once every due retry has been served its horizon moves out, and the single slot must go
        # back to a never-attempted film: the share is a turn, not a takeover.
        self.conn.execute(
            "UPDATE external_metadata_attempts SET next_attempt_at"
            " = CURRENT_TIMESTAMP + interval '1 hour' WHERE source = %s", (EXACT_SOURCE,))
        self.conn.commit()
        second = self.head(1)
        self.assertEqual(second, self.shipped_head(1))
        self.assertNotIn(second[0], self.matured_set)

    def test_admitted_universe_is_the_shipped_one(self):
        big = self.FRESH + self.MATURED + self.IMMATURE + self.REFRESH + 50
        self.assertEqual(set(self.head(big)), set(self.shipped_head(big)))

    def test_unexpired_backoff_stays_out_of_both_queues(self):
        big = self.FRESH + self.MATURED + self.IMMATURE + self.REFRESH + 50
        for vid in self.immature:
            self.assertNotIn(vid, self.head(big))
            self.assertNotIn(vid, self.shipped_head(big))

    def test_other_caption_source_is_untouched_by_the_exact_source_backlog(self):
        head = self.head(self.LIMIT, FUZZY_SOURCE)
        self.assertEqual(head, self.shipped_head(self.LIMIT, FUZZY_SOURCE),
                         "no attempt rows for fuzzy means no retry share either")

    def test_queue_consumes_no_attempt_row(self):
        before = self.conn.execute(
            "SELECT count(*), COALESCE(sum(attempt_count),0), COALESCE(max(updated_at),"
            " 'epoch'::timestamptz) FROM external_metadata_attempts").fetchone()
        self.head(self.LIMIT)
        self.head(1)
        after = self.conn.execute(
            "SELECT count(*), COALESCE(sum(attempt_count),0), COALESCE(max(updated_at),"
            " 'epoch'::timestamptz) FROM external_metadata_attempts").fetchone()
        self.conn.rollback()
        self.assertEqual(before, after)

    def test_batch_size_is_the_same_work_as_before(self):
        self.assertEqual(len(self.head(self.LIMIT)), len(self.shipped_head(self.LIMIT)))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
