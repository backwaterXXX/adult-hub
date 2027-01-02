# `p0view71` — minimalny tryb MP4 View dla jednego sparowanego odtwarzacza (draft)

Ten dokument opisuje **warstwę zwężającą** (`cohort`) nad istniejącym przełącznikiem
`MP4_VIEW_ENABLED`. Sam w sobie niczego nie włącza: `MP4_VIEW_ENABLED` pozostaje bramą
główną, a `cohort` decyduje jedynie, które **sparowane urządzenia** mogą *rozpocząć* seans
MP4 View, gdy ta brama jest otwarta. Kod bramy: `resolver/playback_view_cohort.py`,
podpięty w `resolver/playback_view.py` (`_cohort_allows_new`) wyłącznie w miejscu decyzji o
**nowym** wiązaniu.

Zakres dokumentu: uruchomienie, instrukcja dostarczenia konfiguracji przez obsługiwany
compose, bezpieczny fallback. **Nie** jest to narzędzie raportujące `measure71` —
`tools/mp4_view_canary.py` ani narzędzia offline `measure71` **nie zostały zmienione**.

## Stan domyślny: OFF / inertny

Bez pliku koorty zachowanie jest dokładnie takie jak przed tą zmianą (steruje wyłącznie
`MP4_VIEW_ENABLED`, domyślnie `false`). Plik obecny, ale `"enabled": false` — też inertny.
Brak lub błąd danych (plik nieczytelny, uszkodzony, nieznana wersja, brak pola) = **brak
eksperymentu**: każdemu urządzeniu serwujemy plik magazynowy (fail-closed).

## Plik koorty

Domyślna ścieżka: `/data/cache/mp4-view-cohort.json` (nadpisywalna przez
`MP4_VIEW_COHORT_PATH`). Na trwałym wolumenie `/data` — tym samym, na którym leży
rejestr wiązań `MP4_VIEW_BINDING_PATH`.

```json
{"v":1,"enabled":true,"deadline_utc":"2027-01-08T00:00:00Z","max_new_sessions":25,
 "stop_new_sessions":false,"allow_devices":["<zaufany-identyfikator-sparowanego-urzadzenia>"]}
```

| pole | znaczenie |
|---|---|
| `v` | wersja dokumentu; cokolwiek innego niż `1` = dane błędne = odmowa |
| `enabled` | `false` = koorta inertna (rządzi tylko `MP4_VIEW_ENABLED`) |
| `allow_devices` | lista **zaufanych identyfikatorów sparowanych urządzeń**; tylko one mogą rozpocząć view |
| `deadline_utc` | stały termin UTC (ISO-8601, `Z`); pusty/`null` = bez terminu; zła data = dane błędne |
| `max_new_sessions` | twardy limit nowych sesji; przetrwa restart (granty zapisywane w pliku) |
| `stop_new_sessions` | `true` = natychmiastowe zatrzymanie przyjmowania **nowych** sesji |
| `granted` | mapa hashy przyznań; uzupełnia ją resolver, nigdy nie wpisuj ręcznie |

Selekcja idzie **wyłącznie** po identyfikatorze sparowanego urządzenia z uwierzytelnionej
sesji klienta (`request.state.usage_device_id`). **Nie** po UA, nie po `X-Playback-Session-Id`,
nie po IP.

## Uruchomienie (oba kroki potrzebne)

1. `MP4_VIEW_ENABLED=true` w `.env`deploymentu i `docker compose up -d --force-recreate resolver`
   (przełącznik główny czytany z otoczenia procesu — wymaga recreate).
2. Zapisz plik koorty na wolumenie `/data` pod `MP4_VIEW_COHORT_PATH`, z `enabled:true`,
   jednym nazwanym urządzeniem i `deadline_utc` w przyszłości.

Kroku 2 nie trzeba powtarzać recreate'em:resolver czyta plik na żądanie przez cache 5 s,
więc zmiana `allow_devices`/`deadline_utc`/`stop_new_sessions` jest widziana w ciągu ~5 s.

## Zatrzymanie / fallback

* **Natychmiast, nowe sesje:** ustaw `"stop_new_sessions": true` (lub przenieś
  `deadline_utc` w przeszłość). Trwające seanse zostają przy swojej reprezentacji —
  koorta odmawia tylko *rozpoczynania* nowych, więc nigdy nie miesza dwóch porządków
  bajtów w jednym seansie.
* **Całkowite, twarde:** `MP4_VIEW_ENABLED=false` + recreate resolvera (ten sam wyłącznik
  co zawsze).
* **Rollback eksperymentu:** `stop_new_sessions: true` albo `deadline_utc` w przeszłości → żadne nowe
  wiązanie nie startuje. **Nie** usuwanie pliku: przy otwartej bramie głównej usunięcie dokumentu (lub
  `"enabled": false`) czyni koortę *inertną*, a inertna koorta przy `MP4_VIEW_ENABLED=true` to znowu
  przełącznik globalny — view startuje dla każdej zgłoszonej sesji. Plik usuń dopiero po wyłączeniu
  bramy głównej.
* **Awaria danych:** uszkodzony plik sam w sobie zamyka eksperyment (fail-closed), bez
  interwencji.

## Znany brakujący warunek (do zaakceptowania przed aktywacją)

* **Ścieżka web (Range) nie ma sparowanego urządzenia** — nie niesie uwierzytelnionej sesji
  z `device_id`, więc nie da jej się bezpiecznie zidentyfikować. Przy skonfigurowanej koorcie
  taka żądania dostają plik magazynowy (`no-device`). Dopóki web nie zacznie podawać
  zaufanego identyfikatora sparowanego urządzenia, eksperyment obejmuje **tylko**
  uwierzytelnione ścieżki strumienia (`/api/v1/playback/stream/...`).
* Pomiary koorty idą **osobnym kanałem** `mp4_view.cohort` w wierszu `transfer_metrics`
  (`allow`,`no-device`,`not-allowed`,`deadline`,`stopped`,`limit`,`bad-data`) i pojawiają się
  tylko gdy koorta jest skonfigurowana. Odmowa koorty jest księgowana w `mp4_view.raw` jako
  łagodna, znana canary'emu przyczyna `pinned-identity`, więc istniejące okno canary
  pozostaje spójne.
