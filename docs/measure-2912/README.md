# `measure` — pomiar playbacku per klient (sprawozdanie `playback-measurement/1`)

Moduł: `resolver/playback_measurement.py`, odczyt: `tools/report_playback_measurement.py`
(offline, tylko `SELECT`), testy: `tests/test_playback_measurement.py` (61 przypadków, bez bazy danych).

## Dlaczego to istnieje

`docs/ROADMAP.md` („Teraz 1”, „Teraz 4”, „Następnie 2”) wymaga mianowników per klient i per
urządzenie z wersją aplikacji. Przed tym modułem żadne produkcyjne wejście nie łączyło trzech
zwolnionych tabel telemetrii:

| ścieżka | co odpowiada | czego nie odpowiada |
|---|---|---|
| `read_playback_sessions` | lista zamkniętych sesji | sesji otwartej (brak wiersza), mianownika, osi klienta |
| `read_playback_progress_summary` | okno zbiorcze próbek | osi klienta, wersji, mianownika; **nikt w produkcji jej nie woła** |
| `usage_summary` | boks serwera | powiązania z sesją, rozdzielenia mediów od skanów |

Dlatego baseline 27–29.12 liczono ręcznie z eksportu i skończył się blokerami zamiast
mianownikami (`base-result.md`). Ten moduł jest tym konsumentem próbek.

## Reguły pomiaru (każda ma test)

* **Próbki są składane, nie sumowane.** Każda próbka postępu to suma od startu sesji, więc
  dodanie serii dodaje te same minuty ponownie. Wartość liczbową bierze się z najwyższego
  `report_seq`, który ją podał; rzadka późniejsza próbka niczego nie nadpisuje zerem.
* **`stall_open_ms` / `stall_cause` z najnowszej próbki, NULL-em i wszystkiego** — otwarte
  okno dotyczy tej chwili; domknięte seekiem nie może być wskrzeszone przez starszy wiersz.
* **Jedna sesja = jeden wiersz raportu**, czy przyszła z raportu końcowego, z próbek, czy z
  obu. Łączenie raportu z próbką bierze większą wartość, nigdy sumę, więc raport końcowy nie
  dubluje się z próbkami.
* **Brak danych ≠ 0.** Kolumna bez wartości zostaje `None`; `0` pojawia się tylko tam, gdzie
  ktoś ją zmierzył. Warunek: wiersz `metrics_version` 2 (nie da się pominąć licznika) albo
  wartość z próbki. Wiersz v1 ma liczniki wyłączone i opisane w `excluded_counters`, bo jego
  zero to domyślna wartość kolumny, a nie pomiar.
* **Mianownik nazwany.** `watched_duration_ms` (min. 1 s) wygrywa ze ścianą zegara;
  `denominator_basis` mówi, którą linią mierzony jest `stalls_per_hour`. Kohorty o
  różnych mianownikach nie są porównywalne i raport to zapisuje (`comparability`).
* **Media, skany, prewarmy i anulowania liczone osobno.** Skany nigdy nie wchodzą w
  mianownik sesji; w tle są czytane jednym `GROUP BY`, więc ich wolumen nie jest ogonem z
  `LIMIT`. Bajty wysłane ze statusem błędu nie są bajtami medialnymi (`bytes_on_error_status`).
* **Wersje rozdzielone.** Wersja klienta z tokenu UA (`AdultHubTV/x.y.z`, nie z silnika
  transportu), `release_side` z parametru `cutover`, a `duration_definition` zna granicę
  0.1.126 (przed = zegar ścienny, po = czas oglądany) — mieszanie sekund na godzinę przez tę
  linię jest oznaczone jako bariera.
* **Ruch syntetyczny osobno.** `origin = synthetic|viewer|unknown`; sesje harnessu nie
  wchodzą do baseline’u widza, a kokohorta `unknown` nie jest udowadniana jako prawdziwa.
* **Prywatność.** W raporcie nie ma `client_ip`, `user_agent`, `device_id`, `session_id`,
  `video_id` ani tytułów — tylko liczby i słowa z list wymuszanych przez API.
* **Powtarzalność.** Kształt `playback-measurement/1` oraz `content_sha256` kanonicznego
  ciała raportu; ten sam eksport daje ten sam skrót niezależnie od kolejności wierszy.

## Progi kryteriów

`criteria` w raporcie to `min_denominated_sessions = 30`, `min_session_id_coverage = 0.90`,
`max_single_device_share = 0.50`. `shape.denominated_sessions_at_least_min` i
`shape.single_device_risk` przy każdej kohorcie; `totals.clients_at_min` wymienia klientów, dla których
wolno kalibrować bufor. Reguła STOP z ROADMAP: kohorta poniżej 30 sesji z
mianownikiem nie kalibruje bufora i nie jest porównywana z inną.

## Odczyt

```sh
python3 tools/report_playback_measurement.py \
  --window-start 2026-12-29T16:00:00Z --window-end 2026-12-29T20:47:00Z \
  --cutover 2026-12-29T18:00:00Z --out ./measure.json
```

`--window-start`/`--window-end` (ISO-8601) wyznaczają okno; bez nich raport bierze ostatnie
`--hours` (domyślnie 168) od najnowszego znanego zdarzenia. `--cutover` jest opcjonalny i tylko
dopisuje `release_side`. Okno cięcia release'u powinno być liczone **od** instancji startu
`VERSION`, bo sesja otwarta przed cięciem i zamknięta po nim pojawia się po stronie swojej
instancji.

Odczyt nie jest drukowany bez zabezpieczeń: każda transakcja zaczyna się od
`BEGIN READ ONLY`, a narzędzie odczytuje `transaction_read_only` od serwera i odmawia, jeśli nie
jest `on`; każde zdanie przechodzi przez strażnika odrzucającego cokolwiek innego niż odczyt.
Okno trafia do sterownika jako `timestamptz`, bo kolumna `ts` taka jest: liczba epoch w
`ts >= $1` nie ma operatora i cały odczyt pada na prawdziwej bazie, choć na atrapie połączenia
wychodzi zielono. Progi czasu (`statement_timeout`, `lock_timeout`) są w `SET` literałami, bo
`SET` nie przyjmuje parametru.

Jest jeden limit wierszy na tabelę (`--limit`, sufit `FETCH_LIMIT`), a odczyt docięty do limitu
jest publikowany jako `row_counts.truncated`, nigdy jako suma. Kod wyjścia: 0 raport, 2 odmowa
(źle nazwane okno, brak URL-a bazy, sesja nie jest tylko do odczytu), 3 bazy nie da się przeczytać.
Błąd to jedna linia na `stderr`, bez tracebacku, i nic tu nie dotyka ścieżki odtwarzania.

Raport per wersja jest powtarzalny: `--expect-sha` ze skrótem z poprzedniego odczytu porównuje
ponowny odczyt zamrożonego okna i wychodzi 2, jeśli okno się przesunęło, więc ten sam release
zawsze daje ten sam `content_sha256`.

```sh
sha=$(python3 tools/report_playback_measurement.py --window-start 2026-12-23T00:00:00Z \
        --window-end 2026-12-30T00:00:00Z | python3 -c 'import json,sys; print(json.load(sys.stdin)["content_sha256"])')
python3 tools/report_playback_measurement.py --window-start 2026-12-23T00:00:00Z \
  --window-end 2026-12-30T00:00:00Z --expect-sha "$sha"
```

## Dlaczego narzędzie, a nie endpoint

`docs/ROADMAP.md` („Teraz 1”) prosi o **odczyt i eksport agregatów**, nie o nowe HTTP. Żaden
punkt roadmapy nie wymaga endpointu, a każdy numer z raportu jest dostępny z powłoki na hoście
resolvera, więc delta nie powiększa publicznej powierzchni: nie ma nowego wywołującego, którego
trzeba uwierzytelniać, limitować i pilnować jego prywatności na zawsze. Publiczna droga HTTP
`/admin/api/v2/playback/*` zostaje dokładnie w kształcie zwolnionym w 0.8.35
(`tests/test_playback_measurement.py` pilnuje listy tras).
