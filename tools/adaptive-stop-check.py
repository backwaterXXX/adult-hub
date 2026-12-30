#!/usr/bin/env python3
"""adaptive-stop-check — kryteria stop pilotażu adaptacyjnego bufora (baza v0.8.24 + buffer.patch + adaptive.patch).

Narzędzie wyłącznie lokalne i tylko-odczytowe: ocenia zebrane przez operatora migawki
`GET /api/v1/playback/capabilities` (plik JSONL) oraz zamrożoną baselinę (JSON). Nie łączy się
z siecią, nie czyta sekretów, nie dotyka produkcji ani danych widza.

Wejścia:
  events JSONL   jedna linia = {"t": "<iso>", "adaptive_buffering": {...}} albo sam obiekt rady
  baseline JSON  {"TV": {"sessions": 3, "stall_s_per_h": 52.68, "first_frame_p95_ms": 4620}, ...}
  observed JSON  {"TV": {"stall_s_per_h": 40.1, "first_frame_p95_ms": 4700}, ...}

Wyjście: jedna linia na kontrolę; kod zakończenia:
  0 = GO           brak przyczyny do wycofania
  1 = INSUFFICIENT mianownik poniżej progu ROADMAP albo migawki z przed patcha — żadnych wniosków
  2 = STOP         natychmiastowe wycofanie flagi (adaptive-pilot.md §Stop)

`--selftest` przepuszcza okna syntetyczne (stare dane, duplikaty próbek, niespójne diagnostyki,
brak efektu po wyłączeniu) i sprawdza, że narzędzie nadal zwraca oczekiwany kod.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timedelta

CHURN_MAX_PER_HOUR = 4.0    # ROADMAP Następnie 1: "churn rady <= 4 zmiany/h na sesję"
MIN_SESSIONS = 30           # ROADMAP Teraz 1: poniżej tej liczby nie kalibrujemy bufora
MIN_WINDOW_HOURS = 1.0      # krótsze okno nie mówi nic o churnie
RATIO_STOP = 1.2            # tolerancja 20 % na zacięcia i start
RATCHET_RATIO = 0.6         # rada poniżej 60 % trzymanego zapasu = zapas, o który nikt nie prosi
RATCHET_HOURS = 2.0
RATCHET_SHARE = 0.9         # prawie każda próbka: o ten zapas nikt już nie prosi
MEMORY_PRESSURE = 0.85      # próg "high_mem" w compute_stream_buffer_plan
RAM_MAX_SHARE = 0.5         # rezerwa nie może trzymać połowy ring bufferu
DUPLICATE_SHARE = 0.2       # powyżej: zbierający podwaja próbki (defekt 240 zmian/h)
PROFILES = {"low_memory", "large", "standard", "fast_start"}
SCOPES = {"idle", "item", "global", "session"}
ASK_SCOPES = {"session", "global"}          # advice_scope: o jakim filmie mówi rada (od 0.8.25)
LIVE_SCOPES = {"idle", "item", "global"}    # reserve_scope: ile filmów trzyma rezerwa
CLIENTS = ("TV", "WEB", "DESKTOP")
ZERO = datetime(2026, 1, 1, tzinfo=None)


def num(value):
    """Liczba skończona albo None — NaN/inf z uszkodzonej migawki nie mogą przejść dalej."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def emit(self, level: str, check: str, detail: str) -> None:
        self.rows.append((level, check, detail))

    def verdict(self) -> int:
        if any(level == "STOP" for level, _, _ in self.rows):
            return 2
        if any(level == "INSUFFICIENT" for level, _, _ in self.rows):
            return 1
        return 0

    def ordered(self) -> list[tuple[str, str, str]]:
        order = {"STOP": 0, "INSUFFICIENT": 1, "OBSERVE": 2, "GO": 3}
        return sorted(self.rows, key=lambda row: order.get(row[0], 9))


def parse_events(path: str) -> list[dict]:
    events = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            advice = dict(row.get("adaptive_buffering", row))
            stamp = row.get("t") or advice.get("t")
            if stamp:
                advice["t"] = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            events.append(advice)
    return events


def liveness_scope(advice: dict):
    """Słownik `idle|item|global`: po scaleniu mieszka w `reserve_scope`, wcześniej w `advice_scope`.

    Migawki z pilota obejmują oba kształty, a `advice_scope` oddaje dziś pytanie „czyj film", więc
    kryterium „samo patrzenie tworzy zapas" musiało przenieść się na nowe słowo, nie zamilknąć.
    """
    for field in ("reserve_scope", "advice_scope"):
        value = advice.get(field)
        if value in LIVE_SCOPES:
            return value
    return None


def budget_of(advice: dict) -> dict:
    """Nowy blok `reserve_budget`; pod nim stare klucze płaskie, żeby migawki z przed patcha nie wywalały narzędzia."""
    block = advice.get("reserve_budget")
    if isinstance(block, dict):
        return block
    return {"transitions": advice.get("reserve_transitions")}


def span_hours(first: dict, last: dict) -> float:
    return (last["t"] - first["t"]).total_seconds() / 3600.0


def advice_shape_ok(advice: dict) -> str:
    """Zasady, które odrzuca wydany klient (android PlaybackBufferAdviceReader)."""
    if advice.get("recommended_profile") not in PROFILES:
        return f"profil {advice.get('recommended_profile')!r} spoza kontraktu 0.8.24"
    target = num(advice.get("target_buffer_seconds"))
    if target is None or not 0 < target <= 60.0:
        return f"target_buffer_seconds={advice.get('target_buffer_seconds')!r}"
    lo, hi, rebuf = (num(advice.get("min_buffer_ms")), num(advice.get("max_buffer_ms")),
                     num(advice.get("rebuffer_ms")))
    if lo is None or hi is None or not 0 < lo <= hi:
        return f"min/max_buffer_ms={advice.get('min_buffer_ms')!r}/{advice.get('max_buffer_ms')!r}"
    if rebuf is None or not 0 < rebuf <= hi:
        return f"rebuffer_ms={advice.get('rebuffer_ms')!r}"
    parallel = num(advice.get("parallel_downloads"))
    if parallel is None or not 1 <= parallel <= 4:
        return f"parallel_downloads={advice.get('parallel_downloads')!r}"
    block = advice.get("reserve_budget")
    if isinstance(block, dict):
        for key in ("committed_blocks", "tracked_keys", "block_bytes", "cache_budget_bytes",
                    "per_file_ceiling_blocks", "deepest_file_blocks"):
            if num(block.get(key)) is None:
                return f"reserve_budget.{key}={block.get(key)!r}"
    return ""


def prepare(events: list[dict]) -> tuple[list[dict], int]:
    """Sortuje po czasie i zrzuca powtórzone linie (ten sam znacznik i ta sama rada)."""
    seen: set[tuple] = set()
    kept: list[dict] = []
    dropped = 0
    for advice in events:
        stamp = advice.get("t")
        body = json.dumps({k: v for k, v in advice.items() if k != "t"}, sort_keys=True, default=str)
        key = (stamp.isoformat() if isinstance(stamp, datetime) else None, body)
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        kept.append(advice)
    timed = sorted((a for a in kept if isinstance(a.get("t"), datetime)), key=lambda a: a["t"])
    return timed + [a for a in kept if not isinstance(a.get("t"), datetime)], dropped


def check_shape(rep: Report, events: list[dict], dropped: int) -> None:
    bad = sorted({why for a in events if (why := advice_shape_ok(a))})
    if bad:
        rep.emit("STOP", "shape", f"rada odrzucana przez wydanych klientów: {bad[:3]}")
    else:
        rep.emit("GO", "shape", f"{len(events)} migawek w kontrakcie 0.8.24 (tylko klucze przyrostowe)")
    total = len(events) + dropped
    if dropped and dropped / max(1, total) > DUPLICATE_SHARE:
        rep.emit("OBSERVE", "duplicates",
                 f"{dropped}/{total} próbek zduplikowanych: kolektor czyta dwa razy w tym samym "
                 "momencie — churn wychodzi zawyżony")


def churn_reading(advice: dict):
    """Churn na sesję (ROADMAP Następnie 1) = licznik filmu; agregat procesu tylko jako tył.

    Jedna migawka `capabilities` dotyczy jednego filmu, więc to `reserve_item_diagnostics`
    odpowiada na "zmiany/h na sesję".  `reserve_budget.transitions` sumuje wszystkie filmy
    i nadaje się, gdy rada jest globalna albo gdy migawka nie ma stanu filmskiego.
    """
    item = advice.get("reserve_item_diagnostics")
    if isinstance(item, dict) and num(item.get("transitions")) is not None:
        return num(item["transitions"]), "film"
    block = budget_of(advice)
    if num(block.get("transitions")) is not None:
        return num(block["transitions"]), "proces"
    return num(advice.get("reserve_transitions")), "klucz płaski"


def churn_source(advice: dict) -> tuple:
    """Co musi zostać bez zmian między dwiema migawkami, by ich licznik opisywał tę samą sesję.

    ``transitions`` jest licznikiem w pamięci procesu (per film dla stanu filmskiego): restart
    procesu, zwolniony klucz rezerwy albo odpytanie innego filmu czynią go nieporównywalnym
    z poprzednim odczytem.  Etykieta źródła plus identyfikator filmu (gdy źródłem jest film)
    pozwalają odrzucić takie okno zamiast podawać różnicę na nich jak za churn.
    """
    _, source = churn_reading(advice)
    item = advice.get("advice_item_id") if source == "film" else None
    return source, item


def process_churn_reading(advice: dict):
    """Agregat procesu: suma zmian rady po wszystkich filmach, nigdy licznik jednej sesji."""
    value = num(budget_of(advice).get("transitions"))
    return value if value is not None else num(advice.get("reserve_transitions"))


def aggregate_rate(events: list[dict]):
    """Zmiana/h agregatu procesu w oknie, albo ``None`` gdy okno nie da się na jego wskazać."""
    values = [process_churn_reading(a) for a in events]
    if any(value is None for value in values) or values[-1] < values[0]:
        return None
    return (values[-1] - values[0]) / span_hours(events[0], events[-1])


def hysteresis_off(events: list[dict]) -> bool:
    """Każda migawka stwierdza wprost, że histerezy nie ma: zmiana rady nie mogła zajść.

    To nie jest brak danych — klienci z wycofaną flagą dostają plan chwilowy, więc zero zmian
    jest odpowiedzią na kryterium.  Stan kłamliwy (wyłączony przełącznik, a pod nim trzymane
    bloki albo rosnący licznik) wyłapuje ``check_switch``, osobno i mocniej niż to okno.
    """
    return bool(events) and all(budget_of(a).get("enabled") is False for a in events)


def churn_fragment_rates(events: list[dict]):
    """Zmiana/h po każdym niespadekowanym odcinku okna dość długim, by być pomiarem (>= 1 h)."""
    start = 0
    for index in range(1, len(events) + 1):
        if index == len(events) or churn_reading(events[index])[0] < churn_reading(events[index - 1])[0]:
            piece = events[start:index]
            if len(piece) > 1 and (piece_span := span_hours(piece[0], piece[-1])) >= MIN_WINDOW_HOURS:
                yield (churn_reading(piece[-1])[0] - churn_reading(piece[0])[0]) / piece_span
            start = index


def _churn_identity_gap(rep: Report, sources: set) -> bool:
    """Czy liczniku nie da się przypisać do pytającej sesji; True znaczy, że odpowiedź wydana."""
    if len(sources) > 1:
        # Klucz strumienia (kanał/wiadomość/dokument) zostaje w pliku migawek: operator musi
        # widzieć, ile podmiotów okno miesza, a nie czyje to identyfikatory.
        shown = f"{len(sources)} tożsamości pośród źródeł {sorted({src for src, _ in sources})}"
        rep.emit("INSUFFICIENT", "churn",
                 f"okno mieszy źródła rady ({shown}): churn ma być na sesję/film, nie agregat "
                 "procesu ani obcy film")
        return True
    if any(source == "film" and item is None for source, item in sources):
        rep.emit("INSUFFICIENT", "churn",
                 "migawka z licznikiem filmskim bez advice_item_id (rada nie związana z sesją): "
                 "licznik może opisywać inny film niż pytający — churn nie do przypisania na sesję")
        return True
    return False


def _churn_without_a_session_counter(rep: Report, timed: list[dict], source: str,
                                     rate: float) -> None:
    """Okno, w którym mierzony jest cały proces, a nie pytany widz.

    Kryterium ROADMAP pyta o jedną sesję, a ``reserve_budget.transitions`` i stary klucz płaski
    sumują wszystkie filmy procesu: mała liczba stamtąd nie dowodzi <= 4/h dla żadnego widza, więc
    nie może dać GO.  Przekroczenie zostaje STOP-em (był nim i wcześniej), a sama liczba —
    informacją opisową.
    """
    if rate > CHURN_MAX_PER_HOUR:
        rep.emit("STOP", "churn",
                 f"{rate:.2f} zmiany/h ({source}) > {CHURN_MAX_PER_HOUR} (ROADMAP Następnie 1)")
    elif hysteresis_off(timed):
        rep.emit("GO", "churn",
                 f"{rate:.2f} zmiany/h: histereza wyłączona we wszystkich {len(timed)} migawkach, "
                 f"rada jest planem chwilowym — zero zmian to pomiar, nie brak danych")
    else:
        rep.emit("INSUFFICIENT", "churn",
                 f"{rate:.2f} zmiany/h ({source}) to suma po wszystkich filmach procesu, nie "
                 f"licznik jednej sesji: <= {CHURN_MAX_PER_HOUR}/h na sesję dowodzą tylko "
                 "migawki z radą związaną z sesją (advice_bound + advice_item_id + "
                 "reserve_item_diagnostics)")


def check_churn(rep: Report, events: list[dict]) -> None:
    timed = [a for a in events if "t" in a and churn_reading(a)[0] is not None]
    if len(timed) < 2:
        rep.emit("INSUFFICIENT", "churn", "potrzeba >= 2 migawek ze znacznikiem czasu i licznikiem zmian")
        return
    span = span_hours(timed[0], timed[-1])
    if span <= 0:
        rep.emit("INSUFFICIENT", "churn", "znaczniki czasu nie rosną")
        return
    if _churn_identity_gap(rep, {churn_source(a) for a in timed}):
        return
    values = [churn_reading(a)[0] for a in timed]
    if any(below < above for above, below in zip(values, values[1:])):
        # Reset odbiera prawu liczyć różnicę przez całe okno, ale nie kasuje dowodu: jeżeli już
        # widoczny odcinek przekracza próg, STOP pozostaje STOP-em.
        burst = max(churn_fragment_rates(timed), default=0.0)
        if burst > CHURN_MAX_PER_HOUR:
            rep.emit("STOP", "churn",
                     f"licznik spadł w oknie (restart), ale jego odcinek już daje {burst:.2f} zmiany/h "
                     f"> {CHURN_MAX_PER_HOUR} (ROADMAP Następnie 1)")
            return
        rep.emit("INSUFFICIENT", "churn",
                 "licznik zmian spadł w oknie (restart procesu lub zwolniony klucz rezerwy): "
                 "to nie zero i nie jedna sesja — pomiar churn nieautorytatywny, zbierz okno bez resecie")
        return
    source = churn_reading(timed[0])[1]
    rate = (values[-1] - values[0]) / span
    if span < MIN_WINDOW_HOURS:
        rep.emit("INSUFFICIENT", "churn",
                 f"okno {span:.2f} h < {MIN_WINDOW_HOURS} h: {rate:.2f} zmiany/h to jeszcze pomiar")
        return
    if source != "film":
        _churn_without_a_session_counter(rep, timed, source, rate)
        return
    if rate > CHURN_MAX_PER_HOUR:
        rep.emit("STOP", "churn",
                 f"{rate:.2f} zmiany/h ({source}) > {CHURN_MAX_PER_HOUR} (ROADMAP Następnie 1)")
    else:
        rep.emit("GO", "churn",
                 f"{rate:.2f} zmiany/h ({source}) <= {CHURN_MAX_PER_HOUR} w oknie {span:.1f} h")
        noise = aggregate_rate(timed)
        if noise is not None and noise > CHURN_MAX_PER_HOUR:
            rep.emit("OBSERVE", "churn",
                     f"agregat procesu w tym oknie: {noise:.2f} zmiany/h — opis szumu innych filmów, "
                     "nie dowód ani zaprzeczenie warunku dla tej sesji")


def committed_mib(block: dict) -> float | None:
    mib = num(block.get("committed_mib"))
    if mib is not None:
        return mib
    blocks, block_bytes = num(block.get("committed_blocks")), num(block.get("block_bytes"))
    return blocks * block_bytes / 1048576.0 if blocks is not None and block_bytes else None


def check_ram(rep: Report, events: list[dict]) -> None:
    rows = []
    for advice in events:
        block = budget_of(advice)
        mib, ring = committed_mib(block), num(block.get("cache_budget_bytes"))
        if mib is None or ring is None or ring <= 0:
            continue
        rows.append((advice, mib, ring, num(block.get("deepest_file_mib")),
                     num(block.get("per_file_ceiling_mib"))))
    if not rows:
        rep.emit("INSUFFICIENT", "ram",
                 "migawki bez reserve_budget: zbierz je po adaptive.patch albo odrzuć kryterium RAM")
        return
    _, mib, ring, deepest, ceiling = max(rows, key=lambda row: row[1])
    over_film = [row for row in rows if row[3] is not None and row[4] is not None
                 and row[3] > row[4] + 1e-9]
    if over_film:
        rep.emit("STOP", "ram",
                 f"film trzyma {over_film[0][3]:.1f} MiB > sufitu {over_film[0][4]:.1f} MiB "
                 f"w {len(over_film)} migawkach: limit przestał obowiązywać")
    elif mib > RAM_MAX_SHARE * ring / 1048576.0:
        rep.emit("STOP", "ram",
                 f"rezerwa trzyma {mib:.1f} MiB z {ring / 1048576.0:.0f} MiB ringa "
                 f"(> {RAM_MAX_SHARE:.0%})")
    else:
        grows = all(rows[i][1] <= rows[i + 1][1] + 1e-9 for i in range(len(rows) - 1))
        span = span_hours(rows[0][0], rows[-1][0]) if len(rows) > 1 else 0.0
        if grows and rows[-1][1] > rows[0][1] and span >= RATCHET_HOURS:
            rep.emit("OBSERVE", "ram",
                     f"zapas rośnie bez powrotu: {rows[0][1]:.1f} -> {rows[-1][1]:.1f} MiB "
                     f"przez {span:.1f} h")
        else:
            rep.emit("GO", "ram",
                     f"max {mib:.1f} MiB z {ring / 1048576.0:.0f} MiB ringa, sufit filmu "
                     f"{ceiling if ceiling is not None else '?'} MiB")


def check_observation(rep: Report, events: list[dict]) -> None:
    """Rezerwa nie może rosnąć, kiedy nikt nie ogląda — to koszt samego patrzenia."""
    rows = [(num(budget_of(a).get("tracked_keys")), liveness_scope(a), budget_of(a).get("enabled"))
            for a in events
            if liveness_scope(a) is not None and num(budget_of(a).get("tracked_keys")) is not None]
    if not rows:
        rep.emit("INSUFFICIENT", "observation",
                 "brak par (reserve_)advice_scope + reserve_budget.tracked_keys: migawki z przed patcha")
        return
    holding = [row for row in rows if row[0] and row[0] > 0]
    idle_holding = [row for row in holding if row[1] == "idle"]
    if len(idle_holding) == len(rows) and all(row[2] is not False for row in rows):
        rep.emit("STOP", "observation",
                 f"{len(idle_holding)} migawek bez widza, a rezerwa trzyma stany: samo odpytywanie "
                 "tworzy zapas (kradnie sloty rejestru i bajty ringa)")
    elif idle_holding:
        rep.emit("OBSERVE", "observation",
                 f"{len(idle_holding)}/{len(rows)} migawek `idle` z trzymanymi stanami ({holding[0][0]:.0f} "
                 "kluczy) — po wyjściu widza rejestru nie wyczyszczono do końca")
    else:
        rep.emit("GO", "observation", "zero stanów rezerwy bez widza; samo czytanie rady jest darmowe")


def check_switch(rep: Report, events: list[dict]) -> None:
    """Diagnostyka kłamie, jeśli wyłączona histereza cokolwiek trzyma."""
    rows = [(budget_of(a).get("enabled"), num(budget_of(a).get("committed_blocks")),
             num(budget_of(a).get("transitions")), num(budget_of(a).get("holds")))
            for a in events if budget_of(a).get("enabled") is not None]
    if not rows:
        rep.emit("INSUFFICIENT", "switch",
                 "migawki nie mają reserve_budget.enabled: nie da się potwierdzić, że flaga doszła")
        return
    lying = [row for row in rows if row[0] is False and any(v for v in row[1:])]
    if lying:
        rep.emit("STOP", "switch",
                 f"{len(lying)} migawek przy wyłączonym przełączniku raportuje trzymane bloki/zmiany "
                 f"(np. blocks={lying[0][1]}, transitions={lying[0][2]}, holds={lying[0][3]})")
        return
    on = sum(1 for row in rows if row[0])
    rep.emit("GO", "switch", f"switch czytelny i spójny: {on}/{len(rows)} migawek z histerezą włączoną")


def check_ratchet(rep: Report, events: list[dict]) -> None:
    timed = [a for a in events if "t" in a and num(a.get("target_buffer_seconds"))
             and num(a.get("desired_buffer_seconds"))]
    if len(timed) < 2:
        rep.emit("INSUFFICIENT", "ratchet", "za mało migawek z parami target/desired_buffer_seconds")
        return
    held = [a for a in timed
            if num(a["desired_buffer_seconds"]) < RATCHET_RATIO * num(a["target_buffer_seconds"])]
    share = len(held) / len(timed)
    held_span = span_hours(held[0], held[-1]) if len(held) >= 2 else 0.0
    if share >= RATCHET_SHARE and held_span >= RATCHET_HOURS:
        rep.emit("STOP", "ratchet",
                 f"{share:.0%} próbek przez {held_span:.1f} h prosi o < {RATCHET_RATIO:.0%} "
                 "trzymanego zapasu: rezerwa trzyma się sama")
    else:
        rep.emit("GO", "ratchet",
                 f"próbki bez potrzeby zapasu: {share:.0%} przez {held_span:.1f} h "
                 f"(progi {RATCHET_SHARE:.0%} i {RATCHET_HOURS} h)")


def check_memory(rep: Report, events: list[dict]) -> None:
    """`memory_pressure` z rady, a przy starszych migawkach — z rezerwacji w ringu."""
    values = []
    for advice in events:
        block = budget_of(advice)
        pressure = num(advice.get("memory_pressure"))
        if pressure is None:
            reserved, ring = num(block.get("reserved_inflight_bytes")), num(block.get("cache_budget_bytes"))
            pressure = reserved / ring if reserved is not None and ring else None
        values.append(pressure)
    seen = [value for value in values if value is not None]
    if not seen:
        rep.emit("INSUFFICIENT", "memory", "migawki nie mają pola memory_pressure ani rezerwacji w ringu")
        return
    streak = longest = 0
    for value in values:
        streak = streak + 1 if value is not None and value >= MEMORY_PRESSURE else 0
        longest = max(longest, streak)
    if longest >= 2:
        rep.emit("STOP", "memory",
                 f"memory_pressure >= {MEMORY_PRESSURE} w {longest} kolejnych próbkach: bufor trwa tylko "
                 "bo jest przymusowo wycofywany")
    else:
        rep.emit("GO", "memory", f"średnio {sum(seen) / len(seen):.2f}, max {max(seen):.2f}")


def check_scope(rep: Report, events: list[dict], client_actuator: bool) -> None:
    asks = [a["advice_scope"] for a in events if a.get("advice_scope") in SCOPES]
    unknown = [v for a in events for v in (a.get("advice_scope"), a.get("reserve_scope"))
               if v and v not in SCOPES]
    # Migawka po scaleniu musi nazywać oba pytania osobnym słowem: `advice_scope` z wartością
    # bufora (albo odwrotnie) to dokładnie ten nieuzgodniony merge, przed którym ta kontrola stoi.
    unknown += [a["advice_scope"] for a in events
                if a.get("reserve_scope") and a.get("advice_scope") not in ASK_SCOPES]
    if unknown:
        rep.emit("STOP", "scope", f"nieznane słownictwo {sorted(set(unknown))[:3]}: ktoś scalił radę "
                                  "TV z radą bufora bez uzgodnienia (advice_scope: session|global, "
                                  "reserve_scope: idle|item|global)")
    if not asks:
        rep.emit("INSUFFICIENT", "scope",
                 "brak pola advice_scope (albo spoza słownika): rada nie mówi, czego dotyczy")
        return
    share = asks.count("global") / len(asks)
    if client_actuator and share > 0.5:
        rep.emit("STOP", "scope",
                 f"{asks.count('global')}/{len(asks)} migawek to rada globalna, a klient steruje "
                 "buforem — sterowałby nie tym filmem")
    elif share > 0.5:
        rep.emit("OBSERVE", "scope",
                 f"rada globalna w {asks.count('global')}/{len(asks)} migawkach; pobrania i tak są "
                 "per film (plan serwerowy), więc to sygnał do czytania, nie do sterowania")
    else:
        live = [liveness_scope(a) for a in events if liveness_scope(a)]
        film = asks.count("session") + asks.count("item")
        rep.emit("GO", "scope", f"rad filmskich {film}/{len(asks)}, globalnych "
                               f"{asks.count('global')}; rezerwa: jeden film {live.count('item')}, "
                               f"wiele {live.count('global')}, bez widza {live.count('idle')}")


def check_refusals(rep: Report, count: int) -> None:
    if count > 0:
        rep.emit("STOP", "refusals", f"{count} odrzuceń widza (425/503 kind=playback); baseline 72 h = 0")
    else:
        rep.emit("GO", "refusals", "zero odrzuceń widza w oknie")


def check_outcome(rep: Report, baseline: dict, observed: dict, key: str) -> None:
    seen = False
    for label in CLIENTS:
        row = baseline.get(label) or {}
        if not row:
            continue
        seen = True
        n = int(row.get("sessions", 0) or 0)
        if n < MIN_SESSIONS:
            rep.emit("INSUFFICIENT", key,
                     f"{label}: {n} sesji < {MIN_SESSIONS} (ROADMAP Teraz 1) — żadnych wniosków, "
                     "zero strojenia histerezy")
            continue
        base, got = num(row.get(key)), num((observed.get(label) or {}).get(key))
        if base is None or got is None:
            rep.emit("INSUFFICIENT", key, f"{label}: brak pary przed/po dla {key}")
            continue
        if got > base * RATIO_STOP:
            rep.emit("STOP", key, f"{label}: {key} {got} vs baseline {base} — regresja > {RATIO_STOP}× (n={n})")
        else:
            rep.emit("GO", key, f"{label}: {key} {got} vs baseline {base} (próg {RATIO_STOP}×, n={n})")
    if not seen:
        rep.emit("INSUFFICIENT", key, "baseline nie zawiera żadnego klienta")


def check_withdrawal(rep: Report, events: list[dict], rolled_back: bool) -> None:
    if not rolled_back:
        rep.emit("OBSERVE", "withdrawal", "po wycofaniu uruchom ponownie z --rolled-back")
        return
    last = events[-1]
    block = budget_of(last)
    residue = [f"enabled={block.get('enabled')}"] + [
        f"{name}={block.get(name)}" for name in ("tracked_keys", "committed_blocks", "transitions", "holds")
        if num(block.get(name))
    ]
    if block.get("enabled") or len(residue) > 1 or last.get("reserve_held"):
        rep.emit("STOP", "withdrawal",
                 f"po wycofaniu rezerwa nadal zgłasza stan ({', '.join(residue)}): proces nie został "
                 "zrestartowany albo wycofanie nie doszło do środowiska")
    else:
        rep.emit("GO", "withdrawal", "po resecie: switch off, zero stanów, zero trzymanych bloków")


def evaluate(events: list[dict], *, baseline: dict | None = None, observed: dict | None = None,
             refusals: int = 0, client_actuator: bool = False, rolled_back: bool = False) -> Report:
    rep = Report()
    events, dropped = prepare(events)
    check_shape(rep, events, dropped)
    check_churn(rep, events)
    check_ram(rep, events)
    check_observation(rep, events)
    check_switch(rep, events)
    check_ratchet(rep, events)
    check_memory(rep, events)
    check_scope(rep, events, client_actuator)
    check_refusals(rep, refusals)
    if baseline:
        check_outcome(rep, baseline, observed or {}, "stall_s_per_h")
        check_outcome(rep, baseline, observed or {}, "first_frame_p95_ms")
    check_withdrawal(rep, events, rolled_back)
    return rep


def _load(path: str | None) -> dict | None:
    return json.load(open(path, encoding="utf-8")) if path else None


def selftest(_argv: list[str]) -> int:
    """Każde okno musi dać zapadnięty kod; bez sieci, bez produkcji, tylko biblioteka standardowa."""
    def snapshot(minutes: int, advice: dict | None = None, block: dict | None = None,
                 item: dict | None = None) -> dict:
        row = {
            "recommended_profile": "standard", "target_buffer_seconds": 20.0, "min_buffer_ms": 6000,
            "max_buffer_ms": 40000, "rebuffer_ms": 2000, "parallel_downloads": 3,
            "advice_scope": "item", "reserve_held": False, "memory_pressure": 0.3,
            "desired_buffer_seconds": 20.0, "reserve_transitions": 1,
            "t": ZERO + timedelta(minutes=minutes),
        }
        row["reserve_budget"] = {
            "enabled": True, "retire_dwell_seconds": 15.0, "dead_band_seconds": 2.0, "max_keys": 128,
            "tracked_keys": 1, "committed_blocks": 40, "committed_mib": 20.0, "deepest_file_blocks": 40,
            "deepest_file_mib": 20.0, "per_file_ceiling_blocks": 128, "per_file_ceiling_mib": 64.0,
            "block_bytes": 524288, "cache_budget_bytes": 268435456,
            "reserved_inflight_bytes": 8 << 20, "holds": 4, "transitions": 1,
        }
        row.update(advice or {})
        row["reserve_budget"].update(block or {})
        if item is not None:
            row["reserve_item_diagnostics"] = {
                "enabled": True, "committed_seconds": 20.0, "committed_blocks": 40,
                "pending_blocks": 0, "pending_age_seconds": None, "holds": 4,
                "seconds_since_change": 1.0, "retire_dwell_seconds": 15.0, "transitions": 1,
            }
            row["reserve_item_diagnostics"].update(item)
            row.setdefault("advice_bound", True)
            row.setdefault("advice_item_id", "film-A")
        return row

    def window(count: int, advice: dict | None = None, block: dict | None = None,
               item: dict | None = None) -> list[dict]:
        rows = []
        for index in range(count):
            per_block = {k: (v(index) if callable(v) else v) for k, v in (block or {}).items()}
            per_advice = {k: (v(index) if callable(v) else v) for k, v in (advice or {}).items()}
            per_item = {k: (v(index) if callable(v) else v) for k, v in (item or {}).items()}
            rows.append(snapshot(index * 10, per_advice, per_block, per_item or None))
        return rows

    zeroed = {"committed_blocks": 0, "committed_mib": 0.0, "deepest_file_blocks": 0,
              "deepest_file_mib": 0.0, "tracked_keys": 0, "transitions": 0, "holds": 0}
    stale = [{"recommended_profile": "standard", "target_buffer_seconds": 20.0, "min_buffer_ms": 6000,
              "max_buffer_ms": 40000, "rebuffer_ms": 2000, "parallel_downloads": 3,
              "reserve_transitions": 1, "t": "2026-01-01T00:00:00"}]
    baseline = {"TV": {"sessions": 40, "stall_s_per_h": 50.0, "first_frame_p95_ms": 4000}}
    cases = [
        ("okno bez zarzutu", window(8, item={"transitions": 1}), {}, 0),
        ("churn 30 zmian/h", window(8, block={"transitions": lambda i: 1 + i * 5}), {}, 2),
        # ROADMAP Następnie 1: licznik zmian jest w pamięci procesu (per film dla stanu filmskiego),
        # więc spadek między próbkami to restart/zwolniony klucz, nie zero i nie czysta sesja.
        ("churn przez restart (proces)", window(8, block={"transitions": lambda i: [1, 4, 8, 12, 16, 3, 5, 7][i]}), {}, 1),
        ("churn przez restart (film)", window(8, item={"transitions": lambda i: [1, 5, 9, 2, 4, 6, 8, 10][i]}), {}, 1),
        ("churn miesza film i proces", [snapshot(0, item={"transitions": 1}), snapshot(120)], {}, 1),
        ("churn na filmie >4/h", window(18, item={"transitions": lambda i: 1 + i * 2}), {}, 2),
        ("churn na filmie <=4/h", window(18, item={"transitions": lambda i: 1 + (i // 6)}), {}, 0),
        # qachurn: migawka bez id filmu nie jest jedną sesją, mix bound/unbound nie wolno wywalać
        # narzędzia, a restart nie może ukryć odcinka, który już przekracza próg.
        ("churn miesza bound z unbound",
         [snapshot(0, item={"transitions": 1}),
          snapshot(60, {"advice_bound": False, "advice_item_id": None}, None, {"transitions": 5}),
          snapshot(120, {"advice_bound": False, "advice_item_id": None}, None, {"transitions": 9})],
         {}, 1),
        ("churn sam unbound (film bez id)",
         window(8, advice={"advice_bound": False, "advice_item_id": None},
                item={"transitions": lambda i: 1 + i}), {}, 1),
        ("churn restart, odcinek >4/h",
         window(8, item={"transitions": lambda i: [1, 5, 10, 15, 20, 25, 30, 1][i]}), {}, 2),
        # guards837 (1): suma po wszystkich filmach procesu opisuje radio, nie widza.  Dobra
        # liczba stamtąd nie może dowieść <= 4/h na sesję, ale przekroczenie nadal zatrzymuje.
        ("churn agregat procesu w normie to nie dowód", window(8), {}, 1),
        ("churn agregat procesu >4/h nadal STOP",
         window(18, block={"transitions": lambda i: 1 + i}), {}, 2),
        # Wycofanie flagi: rada równa planowi chwilowemu, więc zero zmian jest odpowiedzią.
        ("churn przy wyłączonej histerezie", window(8, block=dict(zeroed, enabled=False)), {}, 0),
        # Licznik filmu dowodzi sesji; agregat innych filmów zostaje przy GO jako opis.
        ("churn film w normie, agregat szumi",
         window(18, block={"transitions": lambda i: 1 + i * 5},
                item={"transitions": lambda i: 1 + (i // 6)}), {}, 0),
        ("rezerwa połowy ringa", window(8, block={"committed_mib": 150.0}), {}, 2),
        ("film ponad własnym sufitem", window(6, block={"deepest_file_mib": 70.0}), {}, 2),
        ("migawki z przed patcha", stale, {}, 1),
        ("wyłączona histereza trzyma bloki",
         window(6, block={"enabled": False, "committed_blocks": 40}), {}, 2),
        ("włączona, ale bez liczb", window(6, block={"committed_blocks": None, "transitions": None,
                                                     "holds": None}), {}, 2),
        ("rezerwa rośnie bez widza",
         window(6, advice={"advice_scope": "idle"},
                block={"tracked_keys": lambda i: i + 1, "committed_blocks": lambda i: 10 + i,
                       "committed_mib": lambda i: 5.0 + i, "deepest_file_blocks": 10,
                       "deepest_file_mib": 5.0}), {}, 2),
        ("po wycofaniu czysto",
         window(8, block=dict(zeroed, enabled=False), advice={"reserve_held": False}),
         {"rolled_back": True}, 0),
        ("po wycofaniu stan został",
         window(3, block=dict(zeroed, committed_blocks=40, tracked_keys=1, enabled=False)),
         {"rolled_back": True}, 2),
        ("mały mianownik (14 sesji)", window(8),
         {"baseline": {"TV": {"sessions": 14, "stall_s_per_h": 50.0}}, "observed": {}}, 1),
        ("wynik lepszy, start w normie", window(8, item={"transitions": 1}),
         {"baseline": baseline, "observed": {"TV": {"stall_s_per_h": 44.0,
                                                    "first_frame_p95_ms": 4100}}}, 0),
        ("start spowolniony o 25 %", window(8),
         {"baseline": baseline, "observed": {"TV": {"stall_s_per_h": 44.0,
                                                    "first_frame_p95_ms": 5000}}}, 2),
        ("duplikaty i brak spanu", [snapshot(0), snapshot(0)], {}, 1),
        ("odruch po błędzie klienta", window(8), {"refusals": 3}, 2),
        ("słownictwo rady TV bez uzgodnienia",
         window(8, advice={"advice_scope": "bound"}), {}, 2),
        # Kształt po scaleniu (merge.patch, 0708205c+): advice_scope mówi „czyj film",
        # reserve_scope „ile filmów żyje". Kryteria muszą czytać oba, nie milczeć.
        ("scalona: rezerwa trzyma stany bez widza",
         window(6, advice={"advice_scope": "global", "reserve_scope": "idle"},
                block={"tracked_keys": lambda i: i + 1, "committed_blocks": lambda i: 10 + i,
                       "committed_mib": lambda i: 5.0 + i, "deepest_file_blocks": 10,
                       "deepest_file_mib": 5.0}), {}, 2),
        ("scalona: pytanie z seansem wiąże film",
         window(8, advice={"advice_scope": "session", "reserve_scope": "item"},
                item={"transitions": 1}), {}, 0),
        ("scalona: słowo bufora w advice_scope",
         window(8, advice={"advice_scope": "item", "reserve_scope": "item"}), {}, 2),
        ("zapas ratchet 3 h", window(24, advice={"desired_buffer_seconds": 8.0}), {}, 2),
        ("presja pamięci w dwóch próbkach",
         window(8, advice={"memory_pressure": lambda i: 0.9 if i > 2 else 0.3}), {}, 2),
    ]
    failures = 0
    for name, events, kwargs, expected in cases:
        rep = evaluate(events, **kwargs)
        got = rep.verdict()
        first = rep.ordered()[0]
        flag = "OK  " if got == expected else "FAIL"
        failures += got != expected
        print(f"{flag} {name:34s} kod {got} (oczekiwany {expected}) -> {first[0]}/{first[1]}: {first[2][:60]}")
    print(f"selftest: {len(cases) - failures}/{len(cases)} przypadków zgodnych")
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Kryteria stop pilotażu bufora (baza 0.8.24 + buffer.patch + adaptive.patch).")
    ap.add_argument("--events", help="JSONL migawki capabilities z okna pilotażu")
    ap.add_argument("--baseline", help="JSON z zamrożonej baseliny (agregaty, nie wiersze)")
    ap.add_argument("--observed", help="JSON z tego samego okna po aktywacji")
    ap.add_argument("--playback-refusals", type=int, default=0,
                    help="liczba 425/503 na kind=playback w oknie (tylko odczyt logów)")
    ap.add_argument("--client-actuator", action="store_true",
                    help="klient w tym oknie realnie steruje buforem (TV z aktuatorem)")
    ap.add_argument("--rolled-back", action="store_true",
                    help="ostatnia migawka zebrana po wycofaniu flagi i restarcie")
    ap.add_argument("--selftest", action="store_true",
                    help="sprawdź narzędzie na oknach syntetycznych (bez sieci i produkcji)")
    args = ap.parse_args(argv[1:])
    if args.selftest:
        return selftest(argv)
    if not args.events:
        ap.error("--events albo --selftest")
    events = parse_events(args.events)
    if not events:
        print("STOP           empty        brak zdarzeń w pliku", file=sys.stderr)
        return 2
    rep = evaluate(events, baseline=_load(args.baseline), observed=_load(args.observed),
                   refusals=args.playback_refusals, client_actuator=args.client_actuator,
                   rolled_back=args.rolled_back)
    for level, check, detail in rep.ordered():
        print(f"{level:12s} {check:12s} {detail}", file=sys.stderr if level == "STOP" else sys.stdout)
    return rep.verdict()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
