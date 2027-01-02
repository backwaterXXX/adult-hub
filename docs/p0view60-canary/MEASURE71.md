# `measure71` — protokół pomiaru P0: zamrożona godzina, okno ≥ 6 h, seek vs rebuffer

Narzędzie: `tools/mp4_view_measure_protocol.py` (stdlib, **tylko odczyt**; jedyny zapis to plik
wskazany przez `--json`). Buduje werdykt na wierzchu kanara — `tools/mp4_view_canary.py` nie został
zmieniony ani o linję, a jego `tally`, `fold_runs`, `build_verdict` i progi są użyte dokładnie te same.
Testy: `tests/test_measure71_protocol.py` — **55** przypadków, **53** uruchomione w izolowanym
`testguard` (`Ran 55 tests … OK (skipped=2)`, `testguard: exit=0`), a dwa lustrzane (nazwy pól
`source.playback` i progi producenta) żyją wyłącznie w GitHub CI, bo `testguard` nie montuje
repozytorium.

Nic z tego dokumentu nie zostało wykonane na tej maszynie: flagi, `.env`, `docker-compose.yml`,
usług, bazy, harmonogramu i `docs/ROADMAP.md` nie ruszono. Nazwa switcha, eksperymenty i prewarm
innych filmów — nietknięte. To jest **przygotowanie** pomiaru, nie pomiar.

## Co dochodzi wobec kanara

`mp4_view_canary.py` odpowiada na pytanie „co kanar widział w tym oknie". `measure71` odpowiada na
pytanie, które zadaje ROADMAP, zanim ktokolwiek nazwie wynik promocją: **czy to okno wolno tak
nazwać**. Stąd cztery rzeczy, których kanar nie sprawdza, a ten protokół sprawdza:

| brak kanara | co robi protokół |
|---|---|
| nie ma baseline'u | zamrożona godzina ≥ 3600 s, każdy tick `mp4_view: null`, własny werdykt kanara na niej musi być **NO-GO** |
| nie liczy przerw | pokrycie liczone z **ticków**, nie z pierwszego i ostatniego wpisu; luka w serii i luka czasowa to dwa różne FAIL-e |
| nie pyta o restart | `run_id`-y policzone, a trwałość wiązania po restarcie dowodzona **dwoma snapshotami ledgera**, nie logiem |
| nie różnicuje seeka od rebufferu | osie `stalls.seek_ms / delivery_ms / hidden_ms` (he-seek66 §1: ich nie wolno sumować) kontra zaksięgowane awarie źródła; strefa niejednoznaczna = **INCONCLUSIVE** |

Do tego **czwarty stan wyjścia**: `4 = nierozstrzygnięte`. Brak ruchu, brak raportu, brak attestu i
nieznana nazwa przyczyny nie są wynikiem ujemnym ani dodatnim — są brakiem dowodu.

## Cztery stany

| `exit` | werdykt | znaczenie |
|---|---|---|
| 0 | `GO` | każda klauzula `ok: true`, żadna grupa nie zgłosiła stanu |
| 2 | `NO-GO` | co najmniej jedna klauzula `false` — mechanizm albo okno zawiodło; ścieżka rollbacku idzie do przodu |
| 3 | `UNUSABLE` | źle podane wejście (brak `--trial-log`, zły znacznik czasu, `--since` po `--until`, zmiana kryterium) |
| 4 | `INCONCLUSIVE` | okno nie odpowiedziało: brak pomiaru, brak raportu, luka, strefa niejednoznaczna |

`NO-GO` bije `INCONCLUSIVE`, a `INCONCLUSIVE` bije `GO`. Okno, które jednocześnie nie spełniło progu i
nie ma części dowodu, jest porażką, a nie „wróć później" — inaczej lista klauzul `n/a` zamiatałaby
wynik pod dywan. `null` w klauzuli nie rozstrzyga nic samo z siebie (tak jak w kanarze); rozstrzyga
jedynie przez stan grupy, która ją wypisała.

## Wejścia

| flaga | co to jest | skąd się to bierze |
|---|---|---|
| `--trial-log FILE` (powtarzalne) | wiersze `transfer_metrics` z okna próby | ten sam plik, który czyta kanar (`resolver.log`) |
| `--trial-since` / `--trial-until` | początek i koniec okna (epoch s albo ISO 8601 UTC) | zegar operatora; oba brane z jednego źródła czasu |
| `--baseline-log` / `--baseline-since` / `--baseline-until` | ≥ 1 h ticków **sprzed** próby | archiwum logu, nie bieżący plik |
| `--trial-report` / `--baseline-report` | JSON `report_playback_measurement.py` (`playback-measurement/3`) z każdego okna | raport tylko-odczytowy (`SELECT`, `BEGIN READ ONLY`) |
| `--declaration FILE` | atest operatora, 9 pól poniżej | wypełniany **przed** oknem, nie po werdykcie |
| `--binding-ledger-before` / `--binding-ledger-after` | kopie `MP4_VIEW_BINDING_PATH` przed zaobserwowanym restartem i po nim | kopia pliku z wolumenu; **ledgera się nie usuwa i nie nadpisuje** |
| `--max-file-views` / `--max-pins` / `--max-retained-bytes` | realne budżety wdrożenia | bez nich klauzule sufitów pytają słabiej (maksima rejestru, nie budżet) — narzędzie wypisuje o tym notatkę |
| `--max-restarts` (domyślnie 1) | ile procesów znosi okno | każdy restart dzieli okno na osobne eksperymenty |

Atest (`--declaration`) — pola, których protokół wymaga, i kształt pliku:

```json
{"release": "0.8.43", "changed_factor": "mp4_view_enabled", "deadline_utc": "1767078900",
 "abort_owner": "operator nocny", "flag_route": "compose", "binding_path_durable": true,
 "rollback_practiced": true, "seek_performed": true, "single_film": true}
```

`flag_route` przyjmuje `compose` albo `env-file` — `view70 §4` pokazał, że ręczna edycja produkcyjnego
`docker-compose.yml` zrywa kotwicę rollbacku własnego wdrożenia, więc jeśli flagi nie da się wnieść
jedną z tych dwóch dróg, okno nie powinno się zacząć.

## Polecenia

Samokontrola narzędzia bez produkcji (syntetyczne pliki w katalogu tymczasowym, kasowane przed
wypisaniem werdyktu; `--json` podaj tylko, jeśli chcesz zachować wynik):

```sh
python3 tools/mp4_view_measure_protocol.py --demo
echo $?   # 0, a w wypisie "verdict: GO" i wszystkie klauzule oznaczone [ok]
```

Prawdziwe okno:

```sh
python3 tools/mp4_view_measure_protocol.py \
  --trial-log /reports/resolver-trial.log \
  --trial-since <start> --trial-until <koniec> \
  --baseline-log /reports/resolver-baseline.log \
  --baseline-since <start bazy> --baseline-until <koniec bazy> \
  --trial-report /reports/playback-trial.json \
  --baseline-report /reports/playback-baseline.json \
  --declaration /reports/measure71-declaration.json \
  --binding-ledger-before /reports/bindings-before.json \
  --binding-ledger-after /reports/bindings-after.json \
  --max-file-views "${MP4_VIEW_MAX_FILES:-4}" --max-pins "${MP4_VIEW_MAX_PINS:-4096}" \
  --json /reports/mp4-view-measure.json
echo $?   # 0 GO · 2 NO-GO · 3 wejście nie do użycia · 4 nierozstrzygnięte
```

Progi nie są do przegłosowania z linii poleceń: `--min-window-seconds` poniżej 21600 dostaje
`UNUSABLE` z uzasadnieniem „change of criterion, not a detail". 30 sesji w mianowniku, 0.90 pokrycia
`session_id` i 0.50 udziału jednego urządzenia są **w lustrzanym teście** wzięte wprost z
`resolver/playback_measurement.py`; jeśli producent zmieni liczbę, test mówiący „this protocol would
grade against a rule nobody released" czerwienieje w CI.

## Klauzule (kolejność = kolejność czytania werdyktu)

**Zamrożona baza** — `baseline-present`, `baseline-span` (≥ 3600 s pokrycia z ticków), `baseline-off`
(każdy tick `null`; brak pola ≠ zero), `baseline-refused` (kanar na tej godzinie musi dać NO-GO z
`measured=False` — GO znaczy, że przełącznik już dotarł do kontenera), `baseline-reported`,
`baseline-before-trial`, `baseline-coverage` (największa luka ≤ 1800 s), `baseline-safety`.

**Kształt okna próby** — `traffic` (zero ticków = **INCONCLUSIVE**, nie wynik), `measured`, `series`
(dziura w `seq` albo spadek licznika w obrębie jednego `run_id` odrzuca całe okno), `instrument-known`,
`window` (≥ 21600 s), `coverage` (≥ 95% przedziału, żadnej luki > 1800 s — okno złożone z dwóch
dwudziestominutowych odcinków wokół pięciogodzinnej awarii logowania **nie jest** sześciogodzinnym
 pomiarem), `restarts` (≤ 1), `restart-cause` (restart ma przyjść jako nowy `run_id`, nie jako dziura),
`canary-go` (kanar musi być w całości `ok`; klauzula nieoceniona przez kanara to `INCONCLUSIVE`),
`qualified`, `served`.

**Strona sesji (z raportu)** — `report-present`, `sid-coverage` (≥ 0.90), `report-traffic`
(`events > 0`), `report-complete` (`row_counts.truncated is false`), `cohort-denominators`
(`at_least_min` na każdą platformę z `totals.platform_gate`), `single-device`
(największy `largest_device_share` ≤ 0.50), `report-window-named`.

**Seek vs rebuffer** — `source-instrumented` (każdy tick ma `source.playback`; brak obiektu ≠ zero),
`source-baseline` (odczyty i awarie z tej samej sumy w zamrożonej godzinie), `cause-attribution`
(osie kontra zaksięgowane `silence_episodes / silence_aborted / retries / retry_exhausted /
disconnects / floodwait_s`), `rebuffer-vs-baseline` (`rebuffer.stalls_per_hour` **najgorszej** kohorty,
nigdy suma kohort).

**Bezpieczeństwo i decyzja** — `safety` (zero nazw z `SAFETY_REASONS`), `unjudged` (zero przyczyn z
`UNJUDGED_REASONS`), `declared`, `declared-fields`, `one-factor` (wyłącznie `mp4_view_enabled`),
`reversibility` (trwały ledger **i** przećwiczony powrót), `time-bounded` (deadline w UTC nie wcześniej
niż koniec okna), `flag-route`, `trial-shaped` (`seek_performed` i `single_film`),
`binding-across-restart` (przy jednym procesie w oknie: `n/a`, bo nie ma czego dowodzić; przy dwóch:
to jest klauzula nośna całego protokołu).

## Kryteria przerwania

**Natychmiast w trakcie okna, nie po nim** (te same co he-seek66 §5, plus dwie, które protokół i tak
odrzuci później):

1. jakikolwiek wzrost `mp4_view.raw` o nazwie z `safety` — `select-exception`, `pin-refused`,
   `layout-error`, `layout-invalid`, `head-length-drift`, `tail-unverified`, `tail-head-drift`,
   `tail-error`, `tail-read`, `binding-error`, `window-exception`, `decision-exception`, `other`;
2. `no-layout-module` albo `no-block-size` (wdrożenie odmówiło oceny plików);
3. zmiana lub zniknięcie `ETag: "v38-…"` / podejrzenie dwóch reprezentacji w jednym odtwarzaniu;
4. spadek licznika „od startu" w obrębie tego samego `run_id`, albo dwa `run_id`-y piszące naprzemiennie
   ten sam log (wtedy `binding-across-restart` nie ma instantu, do czego się odnieść);
5. przekroczenie budżetu (`file_views`, `pins`, `retained_bytes`) albo udział `pressure` > 25%;
6. druga równoległa sesja odtwarzania w oknie — `source.playback.*` jest globalne per proces i okno
   przestaje być jednoczynnikowe;
7. awaria źródła zamiast mechanizmu: `retry_exhausted > 0`, powtarzające się `silence_aborted`,
   rosnący `floodwait_s`, kaskada `425`/`502`/`503`/`429` na żądaniach widza.

Przerwanie oznacza **kolejność rollbacku z README §Rollback** (najpierw `MP4_VIEW_ENABLED=false` +
recreate jednego serwisu, ledgera **nie** usuwać — jest świadkiem dla `If-Range`), zapis, która
klauzula to wywołała, w `ALARM.md` w katalogu zadania, i brak ponownego włączenia bez testu
odtwarzającego ten kształt. Jeśli awarię widać w trakcie pracy tego narzędzia (nieczytelny plik,
uszkodzony raport), wynik też trafia do `ALARM.md` i praca staje — nie donosi się jej do końca
długiego zadania.

**Po oknie:** `NO-GO` to wynik (mechanizm zadziałał źle albo okno było za krótkie/za rzadkie),
`INCONCLUSIVE` to brak wyniku (nie było czego mierzyć albo kształt jest nieczytelny). Tylko `GO`
uprawnia do zgłoszenia wypuszczenia flagi jako nowej domyślnej wartości; `GO` z tej narzędzi **nie
zastępuje** zgody przeglądowej ani nazwanego warunku z ROADMAP — on jest jeden i dalej nienazwany
żadnym plikiem, którego tu nie ma.

## Procedura użytkownika (jedna, krótka)

Dokładnie **jeden** film, **jeden** celowy skok do `45:00`, wcześniej ≥ 3 min ciągłego odtwarzania,
bez drugiego odtwarzacza w oknie. Zanotować: chwilę UTC skoku, wznawianie po stronie klienta,
oraz `ETag`, `Content-Range`, `If-Range`, `X-Playback-Session-Id` nowych żądań `Range`. Bez tego
kształtu he-seek66 §1 nie rozdzielają kosztu seeka od wolnego źródła, a `trial-shaped` i tak nie
przepuści werdyktu.

## Pola potrzebne dla view71

Tego brakuje w dzisiejszej telemetrii (he-seek66 §3), żeby klauzule przestały być zbiorcze:

| # | pole | gdzie | co odblokuje |
|---|---|---|---|
| 1 | `offset` / zgłoszony `Range` / pozycja w czasie wideo per żądanie | `transfer_metrics`, `resolver_usage_events` | `cause-attribution` na poziomie jednego seeka zamiast delty kohorty |
| 2 | próbka `source.*` per żądanie/per sesja (`per_session_transfer` dziś `not_collected`) | `resolver/source_quality.py` | odróżnienie „źródło było wolne" od „widok kosztuje bajty" bez czekania na lukę czasową |
| 3 | rozbicie `post_cancel_bytes` na `seek` vs `teardown`/`preempt` i persystencja ponad LRU-256 w RAM | `resolver/transfer_metrics.py` | `rebuffer-vs-baseline` bez zgadywania, która anulowana porcja bajtów była seekiem |
| 4 | zapis `representation` (`view`/`identity`), `ETag`, `qualify_outcome`, `raw_reason` w wierszach żądań | `resolver_usage_events`, `resolver_playback_quality_events`, `resolver_playback_progress_events` | `binding-across-restart` bez dwóch snapshotów ledgera oraz spójna strona `sid-*` |
| 5 | jawny znacznik „przełącznik włączony" inny niż niepusty `mp4_view` | `transfer_metrics` | `baseline-off` i `measured` przestaną mylić „flaga OFF" z „brak zaklasyfikowanego odczytu od startu" |
| 6 | jedna definicja `session_id` (dziś `playback_advice_scope.py:21` vs `desktop_api.py:1907,1988`) | obie ścieżki | mianowniki `sid-coverage` i `cohort-denominators` policzone na tym samym identyfikatorze |
| 7 | liczenie żądań zamiast prób przed pierwszym bajtem (`retry_stream` liczy ponownie `_download_range_once`) | `resolver/playback_view*.py` | `qualified` przestanie zawyżać liczbę faktycznych seeków |
| 8 | wygaszacz przełącznika niezależny od procesu operatora | konfiguracja wdrożenia | `time-bounded` i `reversibility` przestaną opierać się na deklaracji i zegarku (kryterium 2 z `view70/HOLD`) |
| 9 | kohorta zamiast przełącznika globalnego (procesowo-globalny `MP4_VIEW_ENABLED`) | `playback_view.py` | w ogóle możliwa próba z ograniczonym zakresem (kryterium 1 z `view70/HOLD`) |

Pozycje 8 i 9 są poza zakresem `measure71` (to zmiana runtime'u i decyzja, nie narzędzie offline);
są wymienione, bo bez nich protokół może co najwyżej powiedzieć „nierozstrzygnięte", a nigdy „GO na
ograniczonym zakresie".

## Mapa na `view70/HOLD`

| kryterium HOLD | klauzula protokołu | stan dziś |
|---|---|---|
| 1 brak izolacji kohorty | (brak — poza toolingiem) | okno próby może być tylko globalne |
| 2 brak automatycznego rollbacku | `time-bounded`, `reversibility` | dowodzone attestem operatora, nie kodem |
| 3 próba niemierzalna (zero organicznego ruchu) | `traffic`, `measured`, `qualified`, `served`, `sid-*`, `baseline-*` | `INCONCLUSIVE` — i to jest poprawna odpowiedź, nie porażka mechanizmu |
| 4 brak wspieranego wpisu flagi w compose | `flag-route`, `one-factor` | `NO-GO`/`INCONCLUSIVE`, dopóki compose produkcji nie ma nazwy `MP4_VIEW*` |
| 5 zgoda przeglądowa | nie dotyczy narzędzia | poza werdyktem |

## Czego ten protokół nadal nie dowodzi

Wypisywane przy każdym werdykcie, żeby nieczytana klauzula nie została zaliczona:

- że jedna odpowiedź została w jednej reprezentacji (dowodzą tego `test_p0view60_acceptance.py` i
  `ETag`, nie wiersz logu);
- kosztu pojedynczego seeka (brak pól 1–3 z tabeli view71) — atribucja jest na poziomie kohorty;
- że przełącznik sam by się wyłączył (wydany resolver nie ma wygaszacza flagi);
- że widz zachował widok po restarcie, jeśli dwa snapshoty ledgera nie wskazują tego samego wiązania
  po obu stronach instantu restartu — logu to nie pokażą.

## Czego ta procedura nie robi

Nie zmienia UI ani `docs/ROADMAP.md`, nie włącza flagi ani eksperymentów, nie zamawia okna w
harmonogramie, nie wysyła ruchu, nie wydaje poleceń Caddy ani żadnej usłudze hosta, nie zagląda na
port administracyjny, nie dotyka baz poza odczytem raportu przez istniejący skrypt raportujący, nie
usuwa ani nie nadpisuje ledgera wiązań i nie zapisuje niczego poza plikiem werdyktu wskazanym przez
`--json`. Testy syntetyczne idą wyłącznie przez `testguard` (albo CI), nigdy bezpośrednio na hoście.
