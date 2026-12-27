# `sface-night-2612` — offline ocena SFace z bramą niezależnych etykiet

Narzędzie: `tools/sface_offline_eval_2612.py` (tylko biblioteka standardowa, brak
instalacji), testy: `tests/test_sface_offline_eval_2612.py`, piny wag:
`tools/sface-night-2612-models.json`, artefakty: `var/sface-night-2612/<run-id>/` (0700/0600).

Harness **nie liczy embeddingów**. Detekcja i embeddingi muszą pochodzić z przypiętego
runtime'u (`backend/resolver/biometric_faces.py`); tutaj liczona jest wyłącznie trafność
oraz — osobno — to, czy dane w ogóle wolno użyć jako etykiety.

## Uruchomienie

```sh
cd backend-sface-night-2612

# 1. samokontroli reguł (dane syntetyczne, niczego nie czyta poza --out)
python3 -B tools/sface_offline_eval_2612.py --self-test

# 2. testy
PYTHONPATH=. python3 -B -m unittest discover -s tests -p "test_sface_offline_eval_2612.py"

# 3. census lokalnej migawki (próba + ledger etykiet + ślepe karty)
python3 -B tools/sface_offline_eval_2612.py audit --run-id night-2612 \
  --out var/sface-night-2612 --models tools/sface-night-2612-models.json \
  --ledger ../docs/local/labels-2612/labels-2612/claim-ledger.jsonl \
  --unit-states ../docs/local/labels-2612/labels-2612/unit-states.jsonl \
  --blind-dir ../docs/local/labels-2612/labels-2612/blind \
  --inputs-dir ../docs/local/sample-task-2612/private/inputs \
  --observations var/sface-night-2612/inputs/empty.jsonl

# 4. karty ślepe + wypełnione przeglądy -> wiersze etykiet poziom-twarz
python3 -B tools/sface_offline_eval_2612.py prepare --run-id night-2612-prepare \
  --out var/sface-night-2612 --cards <blind-cards.jsonl> --keying <keying.jsonl> \
  --reviews <reviews.jsonl>

# 5. metryki 1:1 i 1:N z embeddingów próbki i galerii
python3 -B tools/sface_offline_eval_2612.py score --run-id night-2612-score \
  --out var/sface-night-2612 --observations <observations.jsonl> \
  --gallery <gallery.jsonl> --labels <labels.jsonl> \
  --unit-states <unit-states.jsonl> --models tools/sface-night-2612-models.json \
  --fpr-budget 0.001 --margin 0.05

# 6. czy SFace w ogóle mógłby tu ruszyć (odczyt odcisku wagi, bez ładowania modelu)
python3 -B tools/sface_offline_eval_2612.py capability \
  --models tools/sface-night-2612-models.json --run-id night-2612 --out var/sface-night-2612
```

Kody wyjścia: `0` raport zapisany i żadna teza nie została wygórowana (decyzja autoryzowana
albo uczciwe `no_data`), `1` samokontrola nie passed, `2` nieczytelne wejście lub brudny skan
prywatności, `3` brama protokołu naruszona → decyzja `blocked` (dla `capability`: runtime nie
może tu ruszyć), `4` ścieżka poza więzieniem `--run-id`.

## Wejścia

| Plik | Wymagane pola | Uwagi |
|---|---|---|
| `--observations` | `unit`, `face_ref`, `embedding`, `role`; opcjonalnie `bytes_ref`, `material_ref`, `model_version` | `embedding` to lista liczb lub base64 float32; jeden wiersz = jedna twarz |
| `--gallery` | `person_ref`, `ref_id` lub `bytes_ref`, `embedding` | wiersz bez `person_ref` albo bez wektora wypada jako `missing_person_or_embedding` |
| `--labels` | `unit`, `face_ref`/`bytes_ref`, `person_ref`, `label`, `annotators`, `reviewed_blind`, `provenance`, `derived_from`, `level` | przechodzi tylko `provenance=human_review`, `level=face`, `derived_from=[]`, ≥2 przypisywalnych osób, `reviewed_blind=true` |
| `--unit-states` | `unit`, `role`, `state` | roli nie da się nadpisać z pliku etykiet |
| `--proposals` | `unit`, `person_ref` | do odrzucania etykiet, które powtarzają predykcję (`from_model_output`) |
| `--shared-accounts` | `actor` | konta zbiorcze nie są etykietującym |
| `--models` | patrz `tools/sface-night-2612-models.json` | `path_env`/`digest_env` pozwalają wskazać wagę zmienną środowiskową bez edycji pliku |

## Bramy

1. **Niezależność etykiety** — 11 kodów dyskwalifikacji (m.in. `from_scene_cast`,
   `from_model_output`, `from_evaluation_gallery`, `self_declared_photos`,
   `not_face_level`, `no_face_binding`, `not_blind_to_prediction`, `single_annotator`,
   `identity_key_unverified`). Reguły i ich znaczenie przepisane 1:1 z
   `backend-labels-2612/tools/label_provenance_validator_2612.py`, więc wiersz przyjęty
   tutaj nie zostanie odrzucony tam.
2. **Twarz ≠ obsada** — deklaracja obsady filmu nigdy nie jest dowodem o konkretnej twarzy;
   raport podaje, w ilu jednostkach obsada jest jedynym wsparciem.
3. **Przeciek galeria↔próba** — wspólne `bytes_ref`/`material_ref` między galerią a próbką
   są usuwane przed liczeniem metryk; liczba usuniętych wierszy trafia do raportu.
4. **Duplikaty** — powtórne `(unit, face_ref)`, powtórne bajty, wektory-blizniaki
   (cosinus ≥ `NEAR_DUPLICATE_COSINE`) oraz jeden bajt przypisany do dwóch osób wypadają.
5. **Podział ról** — ta sama jednostka/rola nie może być kalibracją i testem; próg i margines
   dobiera się wyłącznie na kalibracji, test jest odczytywany raz. Rola musi być
   **poświadczona** w `--unit-states` (plik z listą ról też jest honorowany); rola, którą
   deklaruje tylko plik obserwacji, nie jest poświadczona, a jednostka w dwóch rolach to konflikt.
6. **Punkt pracy z budżetu FAR** — próg wybiera `--fpr-budget` na kalibracji. Jeśli żaden
   punkt siatki nie mieści się w budżecie, raport jest `unverified` **bez progu**: zamiennik
   z najlepszego rozdzielenia (Youden) jest zabroniony, bo po cichu podmienia deklarowany
   budżet fałszywych akceptacji na inną liczbę.
7. **Cała galeria** — `--max-gallery-per-query` ucina skan; ucięte zapytanie jest dolnym
   ograniczeniem, więc traci decyzję i roszczenie do rangi (`gallery_truncated`), a cały run
   jest `blocked`. Galeria z jednym człowiekiem (`MIN_GALLERY_PEOPLE = 2`) nie rozróżnia osób:
   `gallery_incomparable`. Zapytanie, którego własna twarz wyciekła do galerii, traci decyzję
   jako `gallery_probe_leakage`.
8. **Jedna wersja modelu i przypięty runtime** — różne `model_version` w próbkach albo jego
   brak blokują decyzję, tak samo jak runtime, który nie ma `cv2`/`numpy` albo nie zgadza
   przypiętej wagi (`capability`).
9. **Blokada, nie zero** — `decision_gate` zwraca `authorised`, `state`, `blockers` i
   `goal_met`. Run z blokerem zachowuje surowe liczniki, ale żadna metryka nie jest
   `measured`, a `goal_met` nigdy nie jest `true`. Granica „≥1 błędny film na 1000” wymaga
   decyzji na **wszystkich** jednostkach: 3000 jednostek bez ani jednej decyzji to
   `incomparable`, nie sukces.

Kody blokerów w `report.json`/`gates.json`: `no_independent_face_labels`, `no_probe_embeddings`,
`empty_gallery_after_dedup` (klasa `no_data`) oraz `gallery_probe_leakage:<n>b+<n>m+<n>v`,
`cross_person_bytes:<n>`, `unit_role_violation:<kody>`, `multiple_model_versions:<wersje>`,
`model_version_unrecorded`, `sface_runtime_not_runnable:<braki>`, `fpr_budget_unreachable`,
`no_calibration_pairs`, `gallery_truncated:<n>`, `gallery_incomparable:<osoby>`,
`gallery_leakage_query:<n>`, `no_decisions` (klasa `blocked`).

## Co oznaczają stany

Każda metryka niesie `state` ∈ `measured` / `no_data` / `unverified` / `incomparable` /
`blocked`.
Brak etykiety, brak wektora i brak wagi nigdy nie są zastępowane zerem ani predykcją modelu.
`no_data` = nie ma czego liczyć, `unverified` = dane są, ale brak punktu pracy, `incomparable`
= porównanie jest, ale żadna jednostka nie została rozstrzygnięta, `blocked` = brama unieważniła
decyzję. Jako wynik wolno czytać wyłącznie `measured`.
Niepewność: jednostronna granica Clopper–Pearson (dokładna, przez bisekcję na CDF-ie w log-przestrzeni)
dla „≥1 błędne przypisanie na film”, Wilson dla reszty; przy zerze błędów zgadza się z
regułą trzech. `clean_units_needed_for_1_per_1000` = 2995 czystych jednostek, żeby twierdzić
<1/1000 z 95% pewnością.

## Prywatność

Artefakty przechodzą skan (ścieżki absolutne, pełne odciski 40+ heksów, adresy e-mail,
identyfikatory dostawców, wzorce sekretów); raport używa skrótów 12-heksowych i agregatów.
Nie są czytane bajty multimediów, nie ma sieci, bazy ani wywołań produkcyjnych.
