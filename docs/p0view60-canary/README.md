# `p0view60` — kontrolowane uruchomienie `MP4_VIEW_ENABLED` z rollbackiem

Moduł: `resolver/playback_view.py` (+ `resolver/mp4_layout.py`, `resolver/playback_view_tail.py`),
narzędzie werdyktu: `tools/mp4_view_canary.py` (offline, tylko odczyt pliku logów),
testy: `tests/test_p0view60_canary.py` (64 przypadki, bez kodu resolvera),
`tests/test_p0view60_acceptance.py` (19 przypadków na skali index45, w tym integracja
producent→konsument danych), `tests/test_fix38r_representation.py` (6 przypadków walidatora
`If-Range` po rollbacku), `tests/test_repair31_view_budget.py` (para przypadków „niedokończony
odczyt ogona nie jest wyrokiem”).

Dokument opisuje *procedurę dla operatora*. Nic w niej nie zostało wykonane na tej maszynie:
flaga w produkcji dalej jest `unset`, mechanizm jest nieaktywny, a `mp4_view` w logach to `null`.

## Co już jest, a co było brak

| warstwa | stan |
|---|---|
| decyzja i bramy (`layout38`, `tjoin38`, budżety, `MAX_BUILDS`) | w kodzie od 0.8.38, testy serve38/join38 |
| trwałe wiązanie sesji z reprezentacją (`playback_binding_store`, fail-closed) | w kodzie, testy view-binding |
| brak mieszania reprezentacji, walidator `ETag`/`If-Range`, fallback przed wysłaniem bajtów | w kodzie, testy serve38/wire38 |
| pomiar (`mp4_view` w wierszu `transfer_metrics`, `null` gdy wyłączony) | w kodzie od 0.8.42 |
| **werdykt GO/NO-GO z tego pomiaru** | **dodane tutaj** (`tools/mp4_view_canary.py`) |
| **test, że tool i produkcyjna ścieżka podają te same liczby** | **dodane tutaj** (`test_p0view60_acceptance.py`) |
| **restart procesu na skali 3.6 GiB z tym samym widokiem i tym samym walidatorem** | **dodane tutaj** |
| **procedura uruchomienia z rollbackiem** | **dodane tutaj (ten dokument)** |

## Warunek GO dla P0 (nazwany, jeden)

Kanalizacja jest gotowa do przejścia z `OFF` na `OFF→ON (canary)`, gdy istnieje **jedno okno
canary** (≥ 6 h, w godzinach ruchu), dla którego:

```sh
LOG=/var/log/adult-hub/resolver.log
REPORT=/reports/playback-$(date -u +%Y%m%d).json
python3 tools/mp4_view_canary.py \
  --metrics-log "$LOG" --report "$REPORT" \
  --since <start okna> --until <koniec okna> \
  --max-file-views "${MP4_VIEW_MAX_FILES:-4}" --max-pins "${MP4_VIEW_MAX_PINS:-4096}" \
  --json /reports/mp4-view-canary.json
echo $?   # 0 = GO, 2 = NO-GO, 3 = okna nie dało się odczytać
```

zwraca kod `0`, a w JSON-ie `verdict: "GO"` przy **wszystkich** poniższych klauzulach:

| klauzula | próg | co znaczy FAIL |
|---|---|---|
| `complete-read` | zero wierszy nieczytelnych | log był urwany / obcięty — dowód niekompletny, nie czysty |
| `measured` | ≥ 1 `run_id` z niepustym blokiem | okno było wyłączone — brak pomiaru, nie zero |
| `traffic` (`window`) | odczytane `logged_at` rozciągnięte o ≥ `--min-window-seconds` | okno za krótkie, by awansować: licznik „od startu” czytany przez minuty nie mówi nic o godzinach operatora |
| `qualified` | ≥ 1 odczyt zakwalifikowany | brama nie przepuściła żadnego odczytu (sesje bez `x-playback-session-id`) |
| `tally-coherent` | `stored + unserved ≤ qualifies` | dwie połowy bloku opisują różne okna |
| `served` | `qualifies − stored − unserved > 0` | widok był decydowany, ale nie obsługiwał żadnego odczytu (do `unserved` należą `binding-error`, `cancelled`, `window-exception` i `decision-exception` — odczyt, który wyszedł bez bajtów żadnej z reprezentacji) |
| `safety` | zero: `select-exception`, `pin-refused`, `layout-error`, `layout-invalid`, `head-length-drift`, `tail-unverified`, `tail-head-drift`, `tail-error`, `tail-read`, `binding-error`, `window-exception`, `decision-exception`, `other` | trafiono na plik albo na ledger, których model nie obejmuje — natychmiastowy rollback |
| `judged` | zero: `no-layout-module`, `no-block-size` | wdrożenie odmówiło oceny plików; okno nic nie dowodzi |
| `pressure` | ≤ 25% kwalifikacji: `build-busy`, `registry-full`, `pending-other`, `pending-abandoned`, `veto`, `tail-busy`, `tail-budget`, `tail-timeout`, `tail-aborted`, `tail-loop-closed`, `cancelled` | budżety są za ciasne dla tego ruchu |
| `per-run` | każdy `run_id` z pomiarem spełnia progi sam | suma dwóch procesów przykrywa ten, który w tym oknie wyłącznie odmawiał |
| `ceiling:*` | `retained_bytes`, `file_views`, `pins` ≤ sufitów z podań | rejestr wyszedł poza przyznany budżet |
| `playback-window` | raport obejmuje `--since/--until` (±60 s) i `row_counts.truncated` jest `false` | liczy z obciętego odczytu — to podłoga, nie sufit |
| `playback-linkage`, `playback-delivered`, `playback-clean`, `session-coverage` | sekcja `playback_vs_prewarm.kinds.playback`: `events > 0`, `overload_requests = 0`, `cancelled_requests = 0`, `session_id_coverage ≥ 0.9` | raport nie pochodzi od producenta, który księguje dostarczone bajty |

Rozdział raportu jest czytany pod kluczem, który naprawdę zapisuje
`tools/report_playback_measurement.py` (`playback_vs_prewarm.kinds.playback`, przedziały w
`window.start` / `window.end`); dawniej tool patrzył w klucz, którego nikt nie pisze, więc klauzule
przekrojowe nigdy nie działały.

`probe` jest odłożone po obu stronach zestawienia: małe okno jest księżone po stronie kwalifikacji
jako `probe`, a nie `qualifies`, więc i jego ewentualna porażka nie wolno obciążać `unserved` —
inaczej okno pełne małych żądań dałoby fałszywe NO-GO. Księgowanie „bez bajtów” (`binding-error`,
`cancelled`, `window-exception`, `decision-exception`) robi więc tylko odczyt zakwalifikowany; pilnuje go
`_booked_as_qualified` w `resolver/playback_view.py`, a test
`test_the_unserved_booking_follows_the_qualify_side_not_the_failure` w
`tests/test_p0view60_acceptance.py` mierzy obie połowy tej reguły na prawdziwym ledgerze.
Reguła sięga też dalej niż sama decyzja: `select_view` zwraca generator, a bajty powstają dopiero w
`_virtual_window`, więc pierwszy przekazany kawałek spłaca dług kwalifikacji, a wszystko, co kończy
okno przed nim, jest księżone — `cancelled` dla czytelnika, który zniknął (jedyna droga, bo zamknięcie
generatora w trakcie czytania rzuca `RuntimeError`, zanim ciało w ogóle zobaczy `GeneratorExit`) i
`window-exception` dla usterki źródła w oknie. Ta druga nazwa celowo nie jest `select-exception` ani
`layout-invalid`: te znaczą „mechanizm się pomylił, odpowiedział plik przechowywany”, a tu nic nie
odpowiedziało — `resolver/providers/telegram.py` podaje ten generator wprost odpowiedzi i nie ma
ścieżki awaryjnej. `tests/test_rcapi843_window_booking.py` liczy obie księgi na prawdziwym
`period_log_record` i na klauzuli `safety` werdyktu.
Reguła sięga też wstecz, na samo decydowanie: `transport_choice` księguje kwalifikację, a `select_view`
prowadzi maszynę decyzji (odczyt nagłówka, tail, proof układu) i oba miejsca łapał dotąd tylko
`ViewBindingError` oraz `CancelledError`. Wyjątek, którego ten plik nie nazwie — odmontowany ledger pod
czasem `fsync`, obcy moduł układu, zapis rejestru, którego kod nie umie przeczytać — wychodził stamtąd z
długiem niezapłaconym, czyli dla loga wyglądał jak obejrzany widok. Księguje się więc jako
`decision-exception`: to samo „żadna reprezentacja nie odpowiedziała”, jedna klauzula przed oknem.

Liczniki są za-podejścia, nie za-żądania (he-mp65 P2). `retry_stream` powtarza całe
`_download_range_once`, a właśnie tam provider woła `transport_choice`, więc żądanie, które poległo przed
pierwszym bajtem i zostało ponowione, kwalifikuje się dwa razy. `viewed` tego nie zmienia, bo każde
podejście księguje też własny wynik (`pinned-identity`, `binding-error`, `window-exception`, a teraz
`decision-exception`) — przesuwa się suma bezwzględna, więc próg postawiony na `--min-qualified` trzeba
czytać jako liczbę transferów, nie widzów. Bez dedupu może zostać właśnie dlatego: pominięcie
powtórki po stronie kwalifikacji zostawiłoby drugi wynik bez pary i dałoby `stored > qualifies`, czyli
fałszywe NO-GO na linku, który po prostu powtórzył.


Ściany podań trzeba przepisać z wdrożenia, a nie zostawiać domyślne: tool porównuje `ceiling:*`
z tym, co operator przekazał, więc jego własne sufity (`64` plików, `65536` powiązań) udowadniają
tylko, że rejestr zmieścił się w maksimum kodu, a nie w budżecie wdrożenia. `--max-file-views` i
`--max-pins` mają w resolverze domyślne `4` i `4096` (`_max_file_views` / `_max_pins` w
`resolver/playback_view.py`), więc komenda powyżej bierze je z tych samych zmiennych środowiska co
proces. `--max-retained-bytes` nie ma przełącznika wdrożenia: `_MAX_RETAINED_BYTES` jest stałą kodu
(96 MiB) i domyślna wartość toola jest właśnie nią — podniesienie jej ponad to jest pytaniem, którego
kod nie odpowiada. `--min-window-seconds` ma domyślnie 21600 (tyle co `LAPSE_GRACE_SECONDS` w
`playback_binding_store.py`); obniżenie go poniżej 6 h jest świadomą zmianą kryterium, nie detalem.

`tail-busy`, `tail-timeout`, `tail-aborted`, `tail-loop-closed` i `tail-read` nie zamykają już pliku:
odczyt, który się nie skończył, oddaje claim do ponowienia (`_INCONCLUSIVE_TAIL`), więc w oknie mogą
wystąpić kilka razy dla tego samego filmu. Cztery pierwsze są sygnałem budżetu (`pressure`);
`tail-read` zostaje w `safety`, bo podniesiony wyjątek źródła na ścieżce widoku operator dalej czyta
jak zdarzenie do wyłączenia — zmienia się tylko to, że nie jest już wyrokiem o pliku.
`tail-refused`, `tail-budget`, `tail-error`, `tail-unverified` i `tail-head-drift` dalej są wyrokiem o
pliku i po jednym razie.

`exit 3` nie jest werdyktem: oznacza, że okna nie dało się odczytać (brak wierszy, uszkodzony
plik, zły próg). Raportowanie „zero widoków” na podstawie `exit 3` jest błędem pomiaru.

Czego okno logów **nie** dowodzi (tool wypisuje to przy każdym werdykcie, żeby brak klauzuli nie
został przeczytany jako zdana): nie mieszanie reprezentacji w jednej odpowiedzi, przeżycie sesji
przez restart, poprawna interleacja po przepisaniu `stco/co64`, koszt seeka przed/po. To są
właściwości kodu — dowodzą ich `tests/test_p0view60_acceptance.py` i `tests/test_join38_e2e_scale.py`.

## Przed włączeniem (offline, bez dotykania serwisu)

1. Zamrozić baseline: niech `resolver.log` z ≥ 1 h sprzed okna wejdzie do raportu
   `report_playback_measurement.py` (tylko `SELECT`, `BEGIN READ ONLY`), a `mp4_view_canary.py` na
   tym samym oknie musi zwrócić **NO-GO z `measured=False`** — to potwierdza, że przed uruchomieniem
   nic nie jest mierzone.
2. Zapisać konfigurację, którą będzie się cofać: kopię `.env` i `docker compose config` dla
   serwisu `resolver` (nazwa pliku z datą, poza repozytorium).
3. Sprawdzić, że `MP4_VIEW_BINDING_PATH` wskazuje na wolumen trwały (`/data/cache/...`), bo
   wiązania po restarcie są z tego pliku, a nie z RAM.
4. Wybrać okno bez innych zmian wdrożeniowych (bez jednoczesnego `PLAYBACK_BUFFER_HYSTERESIS_ENABLED`
   czy eksperymentów) — jeden zmieniony czynnik na raz.
5. Zanotować, że kanary **nie wymaga** niczego poza istniejącymi wierszami `transfer_metrics`:
   nic nie jest logowane dodatkowo, nic nie jest zapisywane w bazie.

## Uruchomienie kontrolowane

1. `.env`: `MP4_VIEW_ENABLED=true` (jedyną zmianą; resolver czyta tę nazwę per żądanie, więc
   kierunek przełącza się dopiero przez recreate — patrz `CONFIGURATION.md`).
2. Recreate jednego serwisa: `docker compose up -d --force-recreate resolver`.
   Bez restartu Caddy, bez restartu `sync`, bez zmian w bazie i bez migracji.
3. Pierwsze 15 minut przy terminalu: `docker compose logs --since 15m resolver | grep transfer_metrics`
   i jeden szybki werdykt na bieżącym oknie. W tym oknie szukać zwłaszcza klauzuli `safety`.
4. Okno obserwacji: ≥ 6 h ruchu. Restart w środk jest dopuszczalny i policzony: serie składają się
   osobno po `run_id`, a klauzula `per-run` wymaga, żeby każdy z nich sam zakwalifikował odczyty i sam
   utrzymał swój udział pressure. Spadek licznika „od startu” w obrębie jednego `run_id` (reset bez
   zmiany `run_id`) odrzuca całe okno — to utrata dowodu, nie nowy proces.
5. Werdykt z sekcji powyżej. **GO = można zgłosić wypuszczenie flagi `ON` jako nowej domyślnej
   wartości w kolejnym wydaniu**, decyzja pozostaje poza tym dokumentem.

## Rollback (tej samej nocy, bez zależności od nowego obrazu)

1. `.env`: `MP4_VIEW_ENABLED=false`, `docker compose up -d --force-recreate resolver`.
   To wyłącznik opisany w `CONFIGURATION.md`: przy `false` moduł nie pinuje, nie decyduje i nie
   przepisuje żadnych bajtów — ścieżka jest dokładnie tą z 0.8.37.
2. Nic nie migruje się wstecz: ledger trwałych wiązań (`MP4_VIEW_BINDING_PATH`) zostaw — jest jedyną
   odpowiedzią na pytanie, czy czyjś `If-Range` to wciąż bajty widoku (pkt 3 poniżej).
   **Usunięcie albo uszkodzenie tego pliku NIE jest bezpieczne dla spójności bajtów: to jest właśnie
   utrata świadka.** `confirms_view_validator` odpowiada `False` na każdy walidator, którego ledger nie
   rozpoznaje, a `False` znaczy „ten klient nie trzyma bajtów widoku” — więc klient z prawdziwym
   `If-Range: "v38-…"` dostaje **206 z pliku przechowywanego**, czyli drugą reprezentację w odtwarzaniu,
   które już zaczęło się od bajtów widoku: dwa różne porządki fragmentów sklecone w jeden plik. Tak dzieje
   się dla każdego takiego klienta w oknie `LAPSE_GRACE_SECONDS` (i dłużej, jeśli trzyma sesję), a
   jedyną ceną pozostawienia pliku jest to, że wyłączenie flagi nie kasuje wiązań — czego rollback i tak
   nie obiecuje. Dlatego pliku przy rollbacku się nie kasuje, nie nadpisuje i nie restore'uje ze
   starszego volume'u.
   Uwaga dla testów i dla szybkiej oceny po `docker compose up`: odpowiedź o ledgerze jest trzymana
   5 s w cache'u procesu (`_DURABLE_CACHE_SECONDS`), więc proces, który już czytał to wiązanie, może
   odpowiedzieć z pamięci i nie dotknąć uszkodzonego pliku. Dowód, że odczyt trafił na dysk, wymaga
   procesu po `reset_state()` (albo po recreate) — nie wystarczy „sprawdzić od razu po zepsuciu pliku”.
3. Sesje, które widziały bajty widoku przed wyłączeniem, a trzymają ich walidator `If-Range`,
   nie dostają już 206 z pliku przechowywanego: `playback_view.confirms_view_validator` czyta trwałe
   wiązanie pomimo wyłączonej flagi, a zgodny walidator `"v38-…"` zdejmuje `Range` → cały plik jako
   200. Walidator, którego ledger nie rozpoznaje (obcy digest, przedawniony klient, skan bez sesji),
   nadal dostaje 206 z 0.8.37 — tak samo jak HEAD i role nieobjęte widokiem (B1).
   Pozostaje udokumentowana residua: odczyt, który w oknie `flag=on` zgubi nagłówek
   `X-Playback-Session-Id`, a zatrzyma `If-Range: "v38-…"`, nie jest rozpoznawalny (brak `SID` = brak
   zakresu do sprawdzenia) i dostaje plik przechowywany; dlatego flagę przełącza się razem z recreate,
   a nie w trakcie sesji, a okno canary nie kończy się wcześniej niż `LAPSE_GRACE_SECONDS`.
4. Po wyłączeniu ponownie puścić `mp4_view_canary.py` na oknie „po” w celu udokumentowania, że
   `mp4_view` znowu jest `null` (klauzula `measured` albo `qualified` musi wypaść jako FAIL — to
   oczekiwany obraz poprawnego wyłączenia; `null` to brak pomiaru, nie zero).
5. Jeśli rollback wynikał z klauzuli `safety`: opisać plik, który ją wywołał, w
   `<nazwa>-ALARM.md` w katalogu zadania i **nie włączać ponownie** bez testu odtwarzającego ten
   kształt (`tests/fixtures/join38_scale_synth.py` pozwala opisać nowy kształt bez prawdziwych mediów).

## Gotowość do scalenia ≠ zgoda na włączenie

To są dwie różne decyzje, na dwóch różnych dowodach, i nie wolno ich czytać zamiennie.

**Scalenie (merge).** Dowód: CI na finalnym SHA gałęzi — `make lint`, pełny zestaw testów, obrazy
kontenerów i `test_p0view60_acceptance.py`, który na syntetycznej skali index45 przechodzi realną
ścieżką producent→konsument (ten sam `TransferMetrics`, ten sam plik logów, ten sam `main()` canary).
Mechanizm po scaleniu nadal jest wyłączony: `MP4_VIEW_ENABLED` pozostaje `unset`, w logach
`mp4_view: null`, w UI i w bazie nic się nie zmienia. Merge nie wymaga okna canary i niczego nie włącza.

**Włączenie (enablement).** Dowód: jeden plik `--json` z werdyktem `GO` za okno ≥ 6 h ruchu, z
przepisanymi sufitami wdrożenia i z raportem `report_playback_measurement.py` z tego samego okna,
plus przećwiczony rollback z pkt 3 powyżej. Tego dowodu **na dziś nie ma** — okno canary nie zostało
uruchomione, bo wymaga pracy na produkcji. Żadna zielona seria testów jednostkowych go nie zastępuje:
testy dowodzą własności kodu, kanary dowodzi zachowania ruchu.

Pomiędzy nimi jest jeszcze jedno, świadome ograniczenie: `not_proven_by_log` przy każdym werdykcie
wymienia właściwości, których okno logów nie sprawdzi (brak mieszania reprezentacji w jednej
odpowiedzi, przeżycie restartu, interleacja po przepisaniu `stco/co64`, koszt seeka przed/po).
Są dowodzone testami, nie telemetrią — i odwrotnie: telemetria dowodzi budżetów, których testy nie
próbowają na prawdziwym ruchu.

## Czego ta procedura nie robi

Nie zmienia UI, nie dotyka panelu Agent Deck, nie włącza żadnych eksperymentów ani prewarmu innych
filmów, nie wydaje poleć Caddy ani żadnemu obcemu serwisowi, nie zmienia ochrony `main`, nie
uruchamia niczego na porcie administracyjnym i nie zapisuje niczego poza plikiem werdyktu (`--json`).
