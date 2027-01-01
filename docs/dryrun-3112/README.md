# `dryrun-3112` — odczyt przyczyn odmów auto-castu z obrazu produkcyjnego

Moduł: `common/face_cast_causes.py`, odczyt: `tools/face_cast_dry_run.py` (tylko `SELECT`,
jedna transakcja `READ ONLY` zakończona `ROLLBACK`), testy: `tests/test_face_cast_causes.py`
(38 przypadków, w tym dwadzieścia cztery na prawdziwej bazie), dostępność w obrazie:
`tests/test_release_images_085.py` (`OPERATOR_TOOLS`) i krok „The dry-run diagnostic answers
from the image, in a read-only session” w `.github/workflows/tests.yml`.

## Dlaczego to istnieje

Brama auto-castu odpowiada na jedno pytanie — *czy ten film wolno zapisać* — i robi to przez
skrót (`face_cast_auto._collect_block_reason` to łańcuch `or`). Przy `FACE_CAST_AUTO_MODE=off`
odpowiedź brzmi `mode_off` dla każdej decyzji i ani słowa więcej: dla zapisującego dokładnie
słusznie, dla operatora bezużytecznie. Przed tą wersją w obrazie nie było żadnego punktu
wejścia, który pytał dalej — jedyne inne źródło suchego odczytu to endpoint
`GET /api/v2/phash-cast/dry-run`, a panel admina bywa właśnie tą rzeczą, która nie działa, gdy
pytanie pada.

Narzędzie dokłada więc **drugie, agregatowe odczytanie tej samej próby**, nie ruszając
pierwszego: `auto_mode=off` nadal oddaje `mode_off` dla każdej decyzji, bo to jest prawdziwy
wynik, a obok niego pojawia się liczba przyczyn, które za `mode_off` stoją.

## Uruchomienie

```sh
# resolver ma DATABASE_URL i kod narzędzia w obrazie - nic nie trzeba montować
docker compose exec resolver python3 tools/face_cast_dry_run.py --limit 50 --hours 168
docker compose exec sync python3 tools/face_cast_dry_run.py --source queue --actual-only

# zejście awaryjne: ten sam kontener, gdy panel admina nie odpowiada
docker compose exec -T resolver python3 tools/face_cast_dry_run.py --budget 1200 > /tmp/causes.json
```

| Flaga | Domyślnie | Zakres | Znaczenie |
| :--- | :--- | :--- | :--- |
| `--limit` | `100` | 1–200 | Decyzje w próbie; to samo ograniczenie, które stosuje wspierany dry-run (`max(1, min(200, limit))`). |
| `--hours` | `72` | 1–8760 | Okno wstecz; waliduje je sam wspierany dry-run, więc błędna wartość jest odrzucona tak samo jak w `tools/face_cast_pilot.py`. |
| `--source` | `all` | `all`, `phash-generation`, `queue` | Zawęża próbę do jednego pochodzenia decyzji. Nieznana wartość nie dochodzi do bazy. |
| `--budget` | `4000` | 1–8000 | Ile poleceń SQL wolno wysłać **całemu przebiegowi**: ledger liczy też powtórzone czytanie dry-runu i census okna, a nie tylko przechadzkę. Liczy statementsy, które naprawdę idą do bazy, każdy zaciągnięty **przed** wysłaniem, a sufit mierzy samo połączenie, przez które czytają wszystkie helpery — więc zagnieżdżony odczyt nie wyśle polecenia, którego budżet zabronił. `limits.queries_used` nigdy nie przekracza `--budget`; po jego wyczerpaniu przechadzka staje i mówi o tym w `truncated`. Sekcja, na którą sufitu nie stać, jest oznaczona jako nieprzeczytana (`data_availability.real_verdicts_read`, `window_census_read`) zamiast zera, a `execution.statements_total` pokazuje całą sesję (prolog, odczyty i `SHOW`/`ROLLBACK`). |
| `--actual-only` | off | — | Pomija przechadzkę po przyczynach: tylko prawdziwy wynik (tanie, np. w każdym biegu nadzoru). |
| `--db-url` | `DATABASE_URL` | — | Nadpisuje adres bazy (przydatne do izolowanej migawki). |

Kod wyjścia: `0` gdy raport jest pełny, `1` gdy przebieg odmówił (`"mode": "error"` albo
`"mode": "refused"`). Błąd nie jest śladem stosu: raport podaje `error` (klasa wyjątku w alfabecie
kodów, np. `value_error`), `error_origin` (nazwa funkcji, w której runięło) i `reads_completed`
(ile odczytów zdążyło przejść — zero znaczy „nie doszło do bazy”), a odmowa kształtu dokłada
`violation_paths`, czyli gdzie w raporcie pojawił się zakazany wpis.

## Trzy odczyty tej samej próby — nie wolno ich mieszać

| Klucz | Co mówi | Czego nie wolno z niego czytać |
| :--- | :--- | :--- |
| `actual` | Wynik wspieranego dry-runu 1:1: `evaluated`, `by_verdict`, `by_reason`, `skipped_no_identity_rows`. | Że to jedyna prawda o przyczynach — przy `off` mówi tylko `mode_off`. |
| `chain_first_refusal` | **Pierwsza odmowa** bramy, gdy przełączenie trybu jest pominięte, policzona na predykatach `.40`. | Że to pełna lista problemów — brama skraca, więc wszystko po pierwszym `return` znika. |
| `co_occurring_causes` | **Wszystkie** stwierdzone przyczyny, biegnące niezależnie od skrótu (tożsamość, czas, galeria, zgody, treść, wola człowieka). | Że każda z nich z osobna blokowałaby zapis — to współistnienie, nie kolejność. |

Licznik w `chain_first_refusal` trzyma się kolejności zapisującego: `phash_job_not_done` i
`phash_revision_mismatch` → odmowy tożsamości (`ambiguous_performer_alias`,
`performer_inactive_or_missing`, `performer_name_missing`) → `insufficient_support`,
`insufficient_temporal_gap`, `evidence_*` → kody zgód (`performer_not_opted_in`,
`material_not_opted_in`, `source_not_opted_in`, `source_requires_existing_cast`) →
`gallery_not_ready`, `gallery_model_mismatch`, `stale_lookalike_audit`, `lookalike_excluded` →
`promo_or_compilation_excluded` → `manual_override_present` → `rejected_or_skipped_claim` →
`already_in_cast` → `no_independent_confirmation` / `conflicting_metadata_sources`.
`would_apply` znaczy, że łańcuch doszedł do końca. Tę samą tabelę (`GATE_ORDER`) czyta
`consistency`: bramy decydujące o przyjęciu filmu też mają swój stage, więc przechadzka, która
zgubiła którąś z późnych bram, nie może sprawozdać próby jako zgodnej.

## Słownik kodów przyczyn

Raport nie skraca kodów: rodzina jest w nim zapisana w całości, więc szuka się np.
`consent_performer_revoked`, nie `revoked`.

**Tożsamość** (`identity_*`) — rozdziela kolizję, nakładkę i brak potwierdzenia:

* `identity_blocking`, `identity_explained_only`, `identity_clear`, `identity_unexamined`,
  `identity_hit_set_truncated` — czy w ogóle jest blok, czy tylko wyjaśniona nakładka, czy
  przebadana czystość (pusty koszyk to nie to samo co brak badania). `identity_unexamined` to
  przypadek, w którym predykat tożsamości **odpuścił przed szukaniem** (`performer_inactive_or_missing`,
  `performer_name_missing`): jego pusty zbiór trafień nie jest pomiarem, więc nie może udawać
  `identity_clear`;
* `identity_collision_name_duplicate`, `identity_collision_alias_exact`,
  `identity_collision_identity_contradiction`, `identity_collision_conflict_set_truncated` —
  **realna kolizja**: imię albo alias, które ktoś rzeczywiście przypisał;
* `identity_overlap_alias_normalized_only`, `identity_overlap_alias_unbound_overlap` — nakładka po
  normalizacji lub skopiowana przez synchronizację, a więc **nie** roszczenie człowieka;
* `identity_explained_<kind>` (np. `identity_explained_alias_self_name_mirror`) — ten rodzaj
  trafienia został **wyjaśniony**, a wyjaśnienie może pochodzić z jednej z trzech reguł predykatu:
  lustrzanego odbicia własnej nazwy (liczonego jako duplikat nazwy), trwałego dowiązania z
  `performer_identity_links` albo rozłącznej nakładki po synchronizacji. Kod mówi *który rodzaj*
  puszczono, nie *która reguła* go puściła — regułę widać po rodzinie (`identity_explained_only`)
  i po rejestrze dowodów;
* `identity_confirmation_absent` — coś wymagało wyjaśnienia, a żadne potwierdzenie tożsamości nie
  było dostępne (flagi ulgi domyślnie wyłączone albo tabela pusta).

**Czas i dowody** (`temporal_*`): `temporal_supported`, `temporal_insufficient_support`,
`temporal_insufficient_temporal_gap`, `temporal_evidence_moments_absent`,
`temporal_evidence_run_unattributed`, `temporal_evidence_film_mismatch` — brak wsparcia w czasie to
co innego niż brak danych o przebiegu.

**Zgody** (`consent_*`) — podmiot (`consent_performer_`, `consent_material_`, `consent_channel_`)
plus sufiks; dla pierwszych dwóch podmiotów sufiksy są te same:

* `row_present` / `row_absent` — czy wiersz zgody istnieje w ogóle;
* `absent`, `disabled`, `revoked`, `age_unconfirmed`, `proof_metadata_absent` — odmowa zgody ≠
  wiersza, którego nigdy nie zapisano ≠ wiersza wycofanego ≠ wieku niepotwierdzonego;
* `invariant_age_unconfirmed`, `invariant_revoked` — wiersz wewnętrznie sprzeczny (zgoda bez wieku
  albo po jej cofnięciu);
* `consent_channel_keys_unavailable` — **dane niedostępne**, nie odmowa źródła, a
  `consent_channel_unproven` — wiersz jest, ale nie daje aktywnego dopuszczenia;
* `consent_first_cast_gate_applies`, `consent_first_cast_not_allowed_material`,
  `consent_first_cast_not_allowed_channel` — pierwsze imię w filmie potrzebuje własnego
  dopuszczenia źródła, a kod mówi, który podmiot go nie dał;
* `consent_granted` — brama zgód ten film puściła.

Odmowa jednego podmiotu nie znosi pozostałych odczytów: zapisująca brama zwraca pierwszą
odmianę i staje, a przechadzka stanowiąca `co_occurring_causes` ocenia wszystkie trzy podmioty
(oraz bramę pierwszego imienia, o ile wiersz materiału w ogóle istnieje). Dlatego
`chain_first_refusal` odpowiada „co zatrzymało ten zapis”, a `co_occurring_causes` — „co jeszcze
w tym filmie wymaga naprawy”.

**Galeria** (`gallery_*`): `gallery_ready`, `gallery_not_ready`, `gallery_model_mismatch`,
`gallery_stale_lookalike_audit`, `gallery_lookalike_excluded`, `gallery_unread` (ostatni to
wyczerpany budżet odczytów, nie ocena galerii). Jedno czytanie na parę (wykonawca, model) w
migawce, bo świeżość audytu jest liczbą globalną.

**Bramy, które przeżywają przełączenie trybu**: `job_ok`, `job_phash_job_not_done`,
`job_phash_revision_mismatch`, `job_fingerprint_absent`, `content_plain`,
`content_promo_or_compilation`, `decision_not_auto`, `manual_override_present`,
`rejected_or_skipped_claim`, `already_in_cast`, `cast_empty`, `cast_nonempty_candidate_absent`,
`late_gates_unread` (budżet skończył się przed tymi reads, więc ich stan jest nieznany).

**Potwierdzenie niezależne** (`confirmation_*`) — brama, która decyduje o przyjęciu, a więc i ta,
którą najłatwiej pomylić: „brak dowodów” to co innego niż „dowody sobie przeczą”.

* `confirmation_scene_match`, `confirmation_metadata_review`, `confirmation_cast_proposal`,
  `confirmation_proposal` — którym ze źródeł brama się potwierdziła. Łańcuch zwraca tu napis
  `scene_match:<dostawca>:<id sceny>`, więc raport zatrzymuje samą rodzinę: dostawca i numer
  rekordu są dane o filmie, nie liczbą;
* `confirmation_missing` — nic niezależnego tego nie potwierdziło (`no_independent_confirmation`);
  odpowiada na to dopisanie dowodu: review materiału, propozycja albo scena z zaufanego dostawcy;
* `confirmation_contradicted` — `conflicting_metadata_sources`: metadata przeczy kandydatowi, bo
  `videos.performer_resolution` wskazuje kogoś innego albo ma `status: conflict`. To nie jest
  „brak dowodu” i nie naprawia się go dowodem — trzeba wyjaśnić sprzeczność;
* `confirmation_unread` — budżet odczytów skończył się przed bramą; stan nieznany, nie odmowa;
* `confirmation_unclassified` — brama podała trasę, której ta rodzina nie zna (nowe źródło w
  łańcuchu): raport mówi „potwierdzono, ale nie wiem czym” zamiast zgadywać rodzinę.

Przechadzka ocenia **ten sam wiersz filmu co brama** (te same kolumny `videos`, z
`performer_resolution` włącznie) i ten sam `evaluate_cast_qualification(..., lock=False)`; wiersz
węższy niż ten zapisującego kazałby nazywać potwierdzony film niepotwierdzonym i nadal meldował
„spójnie”.

## Decyzje a filmy, dane a ich brak

`films` rozdziela liczby, które produkt zwykle zlewa: `decisions` (wiersze decyzji w próbie),
`distinct_in_cohort` (unikalne filmy **w próbie**, policzone z wierszy wspieranego dry-runu, więc
nie zmienia się ani od `--actual-only`, ani od tego, gdzie skończył się budżet),
`walked` / `distinct_walked` (ile faktycznie przechadzono), `decisions_in_window` /
`films_in_window` (ile jest w oknie, zanim zadziałał `--limit`). Każdy kod w `chain_first_refusal`
i `co_occurring_causes` niesie własną parę `{decisions, films}` — siedem decyzji o jednym filmie
to siedem decyzji i jeden film.

`data_availability` mówi, czego odczyt **nie mógł** wiedzieć: `identity_relief_flags`
(`default_off` / `some_enabled`), `identity_reads_memoized_by_performer` (cache jest dokładny
tylko przy domyślnych flagach), `consent_locks_held` (zawsze `false` — to odczyt bez `FOR SHARE`)
oraz `proof_registry`: ile dowodów istnieje gdziekolwiek, nie tylko w tej próbie
(`identity_links_*`, `performer_*`, `source_*`, `source_oldest_proof` / `source_newest_proof` w
przedziałach `under_30d` … `over_365d`, `decisions_audit_rows`, `rejection_counter_rows`).
`absent` w rejestrze to brak potwierdzenia, nie odmowa. Pusty `proof_registry` znaczy
**nieprzeczytany** (`--actual-only` albo wyczerpany budżet), a nie „żaden dowód nie istnieje” —
mówi o tym wprost `proof_registry_read`: `false` przy pustym koszyku, `true` przy wypełnionym.
Tę samą parę mają dwa czytania, na których stoi reszta raportu: `real_verdicts_read` (powtórzone
czytanie dry-runu) i `window_census_read` (census okna). `false` znaczy, że sufit nie obejmował
tych poleceń i sekcja została **odmówiona przed pierwszym SELECT**, a nie że próba jest pusta.

## Limity, obcięcie, spójność

`limits` (`max_decisions`, `max_hours`, `max_queries`, `queries_used`, `hours`, `source`) i
`truncated` (`cohort_clamped`, `decisions_not_walked`, `budget_exhausted`,
`rows_abandoned_mid_walk`, `cohort_unread`, `walk_skipped`, `limit`) czyta się razem z liczbami:
próba po obcięciu nie jest populacją. `queries_used` to **liczba poleceń SQL, które naprawdę
poszły do bazy** z terenu diagnozy: każde jest zaciągane przed wysłaniem, więc sufit trzyma się
od pierwszego SELECT, a helper zagnieżdżony w powtórzonym dry-runie nic go nie omija.
`statements_guarded` różni się od niej o dwa polecenia, których ledger nie zaciąga: `SHOW`
pytający serwera o wyrok i `ROLLBACK` kończący sesję, a `statements_total` o cztery polecenia
prologu sesji.
`budget_exhausted` znaczy, że **co najmniej jeden odczyt został odmówiony** — zdarza się to i
wtedy, gdy przechadzka przeszła całą próbę, a zabrakło budżetu na rejestr dowodów
(`decisions_not_walked` wtedy `0`, a `proof_registry_read` `false`).
`rows_abandoned_mid_walk` to wiersze, w których przechadzka zaczęła, ale nie doszła do ostatniej
bramy; `cohort_unread` — że nie doczytała nawet listy decyzji. Listy run nie kupuje, skoro nie ma
za co jej czytać: sufit, który odmówił już wcześniejszego kroku, odmawia i tego, więc `--budget 1`
kosztuje zero poleceń SQL, a nie jedno bez celu. Liczby, których run nie zmierzył,
są `null`, nie zerem: `films.decisions`, `distinct_in_cohort`, `decisions_in_window`,
`films_in_window`, `truncated.cohort_clamped` i `decisions_not_walked` znikają razem z sekcją,
której nie stać było na odczyt.

`consistency` to cena, którą raport płaci za własne twierdzenia: `checked` / `agreed` /
`diverged` / `missed_by_walk` (najwcześniejsza przyczyna przechadzki musi być tym samym stage'em,
na którym stanęła brama — stage'em z całej tabeli bram, od `decision_not_auto` po
`conflicting_metadata_sources`), `not_compared` (wiersze porzucone w połowie, patrz
`truncated.rows_abandoned_mid_walk`: częściowej listy przyczyn nie wolno zestawiać z łańcuchem,
bo rzekoma niezgodność byłaby winą budżetu), `chain_stage_unmapped` (odmowa zapisującego, której
ta tabela nie zna — raportowana zamiast policzona jako zgoda) oraz `walked_rows` / `real_rows` /
`walked_only` / `real_only` (przechadzka i wspierany dry-run muszą opisywać te same wiersze).
`diverged > 0` nie znaczy „auto-cast się psuje” — znaczy „diagnoza rozeszła się z bramą i nie
wolno ufać jej liczbom”. `chain_stage_unmapped > 0` znaczy, że brama dostała nowy powód, którego
ta diagnoza jeszcze nie klasyfikuje: zakładaj nieznane, nie zgodne, i zgłoś.
Narzędzie niczego wtedy nie naprawia po cichu: to sygnał do zgłoszenia.

## Gwarancje, których pilnuje kod

* jedna sesja `BEGIN READ ONLY /* face-cast-dry-run */`, potwierdzona `SHOW transaction_read_only`,
  każde polecenie przechodzi przez strażnika heads (`ReadOnlyConn`), kończy się `ROLLBACK`;
  `execution` liczy **całą** sesję: `statements_total` (prologue plus odczyty przez strażnika),
  `statements_guarded` i `statement_heads`, np. `{"begin": 1, "select": N, "show": 2, "with": N,
  "rollback": 1}`. Head `with` to czytanie CTE, którego używa sama brama przy świeżości audytu;
  `show` jest dwa razy, bo sesja jest o `transaction_read_only` pytana przy otwarciu i raz jeszcze
  na końcu — a pole `read_only` w raporcie jest odpowiedzią serwera, nie deklaracją narzędzia.
  Błędny adres albo baza, która nie odpowiada, też kończy się raportem JSON (bez śladu stosu):
  `read_only` ma wtedy `false`, bo żadna transakcja nie została otwarta, a `ok` jest prawdziwe
  dopiero wtedy, gdy serwer powiedział „on”;
  połączenie, które padło po otwarciu sesji, nie zamienia runu w traceback: `ROLLBACK` z
  domknięcia jest obsłużony, a raport melduje `execution.rollback` (`confirmed` / `failed`) i
  `rollback_error` (kod wyjątku), przechodząc na `ok: false`, `mode: error`. Nie da się
  potwierdzić końca transakcji, której serwer mógł nie zobaczyć, więc run nie nazywa się
  sukcesem — zamknięcie połączenia następuje w każdym z tych przypadków;
* **zero** danych osobowych w wyjściu: tylko kody zgodne z `^[a-z][a-z0-9._|/-]{0,63}$` i liczby.
  `report_violations` / `guard_report` odmawiają wydrukowania ładunku, w którym pojawił się
  identyfikator, tekst swobodny, sekwencja albo zagnieżdżenie ponad 4 poziomy — raport się wtedy
  nie drukuje zamiast ciec; `violation_paths` wskazuje miejsce (same ścieżki, również czyszczone),
  więc odmowa nadaje się do naprawienia, a nie tylko do zacytowania;
* brak mediów, klatek, pobrań, kolejek, plików i endpointów: wynik idzie na `stdout`, więc
  zatrzymanie kopii to przekierowanie;
* żadna flaga, tryb, zgoda, tożsamość ani `videos.performers` nie są dotykane — narzędzie nie ma
  ścieżki zapisu (testy liczą wiersze przed i po).

## Czego to nie jest

Nie jest przełącznikiem trybu (`shadow` / `auto` włącza `tools/face_cast_control.py`), nie jest
tworzeniem zgód ani dowiązań tożsamości, nie jest raportem per film (celowo: nie da się z niego
wskazać osoby) i nie zastępuje wspieranego dry-runu — buduje na jego wyniku. Liczby z tego odczytu
są warte tyle, ile jego `consistency`: najpierw `diverged` i `budget_exhausted`, potem przyczyny.
