"""Public profile backlinks read as id-level cross-provider claims.

The live audit (``docs/local/raport-alias-resolve-live-2512.md``) established that
both providers do serve the read this evidence needs - ``findPerformer(id:)`` with a
``urls`` selection - and that on 11 of the 28 cross-provider candidate pairs one
profile names the peer row's *own* provider id. Nothing in the application could
record that: ``profile_backlink_id`` exists as a status in the schema and as a kind
in the policy vocabulary, but no acquirer ever emitted it, so the strongest proof
available stayed inside a report.

This module is that acquirer. It reads; it decides nothing:

* requests go to one fixed, trusted endpoint per provider. The profile URLs found
  inside a payload are parsed, never fetched, so a profile cannot steer the hub
  towards a host no operator configured;
* a reference counts only when its host belongs to the peer provider and its path is
  exactly ``/performers/<canonical uuid>``. Everything else is rejected and counted;
* one bounded attempt budget per run, consumed *before* a request leaves, plus a
  per-run cache, so a run cannot fan out and never asks a provider for the same
  profile twice;
* every failure - exhausted budget, transport error, untrusted endpoint, a payload
  about a different id than was asked for - leaves the pair unjudged. "Could not
  look" is never reported as "no backlink";
* the output is ``proposed`` assertions handed to
  :mod:`common.performer_identity_links`, which is the only path that stores them.
  One-sided assertions stay one-sided; nothing here confirms a link, merges a row,
  flags a performer or relaxes a gate.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from common.performer_identity_links import (
    POLARITY_CONTRADICTS,
    POLARITY_SUPPORTS,
    STATUS_PROPOSED,
    assertion_sha256,
    pair_key,
)
from sync.provider_common import normalize_provider_uuid

#: The only endpoints an outbound profile read may target, per provider.
TRUSTED_ENDPOINTS: Mapping[str, str] = {
    "stashdb": "https://stashdb.org/graphql",
    "fansdb": "https://fansdb.cc/graphql",
}
#: Hosts whose ``/performers/<uuid>`` path is an assertion by that provider.
PROFILE_HOST_PROVIDERS: Mapping[str, str] = {
    "stashdb.org": "stashdb",
    "www.stashdb.org": "stashdb",
    "fansdb.cc": "fansdb",
    "www.fansdb.cc": "fansdb",
}
PROFILE_PATH_PREFIX = "/performers/"
ORIGIN_TABLE = "provider_profile_api"

DEFAULT_MAX_ATTEMPTS = 40
DEFAULT_MIN_INTERVAL_SECONDS = 1.5
MAX_URL_CHARS = 2048

CLASS_MUTUAL = "mutual"
CLASS_ONE_SIDED = "one_sided"
CLASS_CONFLICT = "conflict"
CLASS_MANY_TO_ONE = "many_to_one"
CLASS_INCOMPLETE = "incomplete"
CLASS_NO_EVIDENCE = "no_evidence"
CLASS_UNREADABLE = "unreadable"
#: Classes that carry a positive claim; both stay ``proposed`` until a human acts.
POSITIVE_CLASSES = frozenset({CLASS_MUTUAL, CLASS_ONE_SIDED})

FLAG_PEER_UNREADABLE = "peer_profile_unreadable"
FLAG_PEER_HAS_NO_PROFILE = "peer_profile_absent"
FLAG_MIXED_READINGS = "mixed_supporting_and_contradicting"
FLAG_UNBOUND_ASSERTION = "unbound_assertion"


@dataclass(frozen=True)
class ProfileReference:
    """One accepted ``/performers/<uuid>`` reference found in a profile."""

    provider: str
    source_id: str


@dataclass(frozen=True)
class ProfileSnapshot:
    """What one profile read yielded - including that it yielded nothing."""

    provider: str
    source_id: str
    requested: bool = False
    found: bool = False
    references: tuple[ProfileReference, ...] = ()
    rejected_urls: int = 0
    error: str = ""
    payload_sha256: str = ""


@dataclass(frozen=True)
class ProviderClient:
    """How to reach one provider: its official client and its effective endpoint."""

    provider: str
    endpoint: Callable[[], str]
    fetch: Callable[..., Mapping[str, Any]]


def default_clients() -> dict[str, ProviderClient]:
    """The repository's own StashDB/FansDB clients, imported on demand."""
    from sync import fansdb, stashdb

    return {
        "stashdb": ProviderClient("stashdb", stashdb.profile_endpoint,
                                  stashdb.fetch_performer_profile),
        "fansdb": ProviderClient("fansdb", fansdb.profile_endpoint,
                                 fansdb.fetch_performer_profile),
    }


class RequestBudget:
    """Hard cap on outbound attempts for a run, checked before each request."""

    def __init__(self, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
                 clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], None] = time.sleep) -> None:
        self.max_attempts = max(0, int(max_attempts))
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self.attempts = 0
        self.refused = 0
        self.waited_seconds = 0.0
        self._clock = clock
        self._sleeper = sleeper
        self._next_at = 0.0

    def authorize(self) -> str:
        """Consume one attempt slot; ``""`` means the request may go out."""
        if self.attempts >= self.max_attempts:
            self.refused += 1
            return "attempt_budget_exhausted"
        now = self._clock()
        if self._next_at and now < self._next_at:
            delay = self._next_at - now
            self._sleeper(delay)
            self.waited_seconds += delay
            now = self._clock()
        self._next_at = now + self.min_interval_seconds
        self.attempts += 1
        return ""

    def summary(self) -> dict:
        return {"max_attempts": self.max_attempts, "attempts": self.attempts,
                "refused": self.refused, "min_interval_seconds": self.min_interval_seconds,
                "waited_seconds": round(self.waited_seconds, 3)}


def _reference_from_url(raw: Any) -> ProfileReference | None:
    """The provider+id an allowed profile URL asserts, or ``None`` to reject it."""
    text = str(raw or "").strip()
    if not text or len(text) > MAX_URL_CHARS:
        return None
    parts = urlsplit(text)
    provider = PROFILE_HOST_PROVIDERS.get((parts.hostname or "").lower())
    if provider is None or parts.scheme != "https":
        return None
    if parts.port or parts.username or parts.password or parts.query or parts.fragment:
        return None
    path = parts.path or ""
    if not path.startswith(PROFILE_PATH_PREFIX):
        return None
    source_id = normalize_provider_uuid(path[len(PROFILE_PATH_PREFIX):])
    return ProfileReference(provider, source_id) if source_id else None


def parse_references(urls: Iterable[Any]) -> tuple[list[ProfileReference], int]:
    """Allowed references in ``urls``, plus how many entries were rejected."""
    accepted: list[ProfileReference] = []
    seen: set[tuple[str, str]] = set()
    rejected = 0
    for entry in urls or ():
        raw = entry.get("url") if isinstance(entry, Mapping) else entry
        reference = _reference_from_url(raw)
        if reference is None:
            rejected += 1
            continue
        key = (reference.provider, reference.source_id)
        if key in seen:
            continue
        seen.add(key)
        accepted.append(reference)
    return accepted, rejected


def _snapshot(provider: str, source_id: str, *, error: str = "",
              requested: bool = False, **kwargs: Any) -> ProfileSnapshot:
    return ProfileSnapshot(provider=provider, source_id=source_id, requested=requested,
                           error=error, **kwargs)


class ProfileAcquirer:
    """Cached, budgeted profile reads over the official provider clients."""

    def __init__(self, *, clients: Mapping[str, ProviderClient] | None = None,
                 budget: RequestBudget | None = None,
                 cache: dict[tuple[str, str], ProfileSnapshot] | None = None) -> None:
        self._clients = dict(clients) if clients is not None else default_clients()
        self.budget = budget or RequestBudget()
        self._cache: dict[tuple[str, str], ProfileSnapshot] = dict(cache or {})
        self.stats: Counter[str] = Counter()

    def snapshot(self, provider: str, source_id: str) -> ProfileSnapshot:
        """Read one profile once per run; repeats return the cached answer."""
        provider = str(provider or "").strip().lower()
        native_id = normalize_provider_uuid(source_id)
        if provider not in TRUSTED_ENDPOINTS:
            self.stats["rejected_provider"] += 1
            return _snapshot(provider, "", error="unknown_provider")
        if not native_id:
            self.stats["rejected_source_id"] += 1
            return _snapshot(provider, "", error="invalid_source_id")
        cached = self._cache.get((provider, native_id))
        if cached is not None:
            self.stats["cache_hits"] += 1
            return cached
        snapshot = self._read(provider, native_id)
        self._cache[(provider, native_id)] = snapshot
        return snapshot

    def _read(self, provider: str, native_id: str) -> ProfileSnapshot:
        client = self._clients.get(provider)
        if client is None:
            self.stats["no_client"] += 1
            return _snapshot(provider, native_id, error="no_client")
        endpoint = str(client.endpoint() or "").strip()
        if endpoint != TRUSTED_ENDPOINTS[provider]:
            # Never send anything, not even an id, to an endpoint we did not fix.
            self.stats["untrusted_endpoint"] += 1
            return _snapshot(provider, native_id, error="untrusted_endpoint")
        reason = self.budget.authorize()
        if reason:
            self.stats["budget_exhausted"] += 1
            return _snapshot(provider, native_id, error=f"budget:{reason}")
        self.stats["requests"] += 1
        try:
            payload = client.fetch(native_id)
        except Exception as exc:  # a failing read is a result, not the end of the run
            self.stats["request_errors"] += 1
            return _snapshot(provider, native_id, error=f"request_failed:{type(exc).__name__}",
                             requested=True)
        return self._interpret(provider, native_id, payload)

    def _interpret(self, provider: str, native_id: str,
                   payload: Any) -> ProfileSnapshot:
        if not isinstance(payload, Mapping):
            self.stats["unusable_payload"] += 1
            return _snapshot(provider, native_id, error="unusable_payload", requested=True)
        error = str(payload.get("error") or "")
        if error:
            self.stats[f"client_error:{error}"] += 1
            return _snapshot(provider, native_id, error=error, requested=True)
        if not bool(payload.get("found")):
            self.stats["profiles_absent"] += 1
            return _snapshot(provider, native_id, error="", requested=True)
        if str(payload.get("source_id") or "") != native_id:
            self.stats["identity_mismatch"] += 1
            return _snapshot(provider, native_id, error="identity_mismatch", requested=True)
        raw_urls = payload.get("urls")
        if not isinstance(raw_urls, Sequence) or isinstance(raw_urls, (str, bytes)):
            self.stats["unusable_urls"] += 1
            return _snapshot(provider, native_id, error="unusable_urls", requested=True)
        references, rejected = parse_references(raw_urls)
        self.stats["profiles_found"] += 1
        if rejected:
            self.stats["rejected_urls"] += rejected
        return _snapshot(provider, native_id, requested=True, found=True,
                         references=tuple(references), rejected_urls=rejected,
                         payload_sha256=assertion_sha256(
                             {"provider": provider, "id": native_id,
                              "refs": sorted([ref.provider, ref.source_id]
                                             for ref in references)}))

    def summary(self) -> dict:
        return {"requests": self.stats, "budget": self.budget.summary(),
                "distinct_profiles": len(self._cache)}


def index_rows_by_native_id(rows: Iterable[Mapping[str, Any]], ) -> tuple[dict[tuple[str, str], str], dict]:
    """``(provider, native id) -> catalogue row id`` for active rows of both providers."""
    known: dict[tuple[str, str], str] = {}
    stats = {"rows": 0, "usable": 0, "missing_native_id": 0, "duplicate_native_id": 0,
             "other_provider": 0}
    for row in rows:
        stats["rows"] += 1
        row_id = str(row.get("id") or "")
        provider = str(row.get("source") or "")
        native_id = normalize_provider_uuid(row.get("source_id"))
        if provider not in TRUSTED_ENDPOINTS:
            stats["other_provider"] += 1
            continue
        if not row_id or not native_id:
            stats["missing_native_id"] += 1
            continue
        key = (provider, native_id)
        if key in known:
            stats["duplicate_native_id"] += 1
            continue
        known[key] = row_id
        stats["usable"] += 1
    return known, stats


@dataclass
class SideReading:
    """What one side of a candidate pair asserted about the other provider."""

    row_id: str
    provider: str
    readable: bool = False
    found: bool = False
    asserted_known: tuple[str, ...] = ()
    unbound_refs: int = 0
    same_provider_refs: int = 0
    error: str = ""


def read_side(snapshot: ProfileSnapshot, row_id: str, peer_provider: str,
              known: Mapping[tuple[str, str], str]) -> SideReading:
    """Map a profile's accepted references onto catalogue rows of the peer provider."""
    side = SideReading(row_id=row_id, provider=snapshot.provider,
                       readable=not snapshot.error, found=snapshot.found,
                       error=snapshot.error)
    if not side.readable:
        return side
    targets: list[str] = []
    for reference in snapshot.references:
        if reference.provider == snapshot.provider:
            side.same_provider_refs += 1
            continue
        if reference.provider != peer_provider:
            side.unbound_refs += 1
            continue
        target = known.get((reference.provider, reference.source_id))
        if target is None:
            side.unbound_refs += 1
            continue
        if target != row_id:
            targets.append(target)
    side.asserted_known = tuple(sorted(set(targets)))
    return side


def _pair_flags(*, supporting: bool, conflicting: bool, unbound: bool) -> list[str]:
    """What a pair's readings say that a reviewer must not have to infer."""
    flags: list[str] = []
    if conflicting and supporting:
        flags.append(FLAG_MIXED_READINGS)
    if unbound:
        flags.append(FLAG_UNBOUND_ASSERTION)
    return flags


def classify_pair(left: SideReading, right: SideReading) -> dict:
    """Judge one candidate pair from the two sides' own assertions.

    Precedence is deliberate: a contradiction outranks a positive reading (a
    profile that names a *different* row of the peer provider disputes the pair),
    and only then does mutuality matter. Nothing is promoted to a conclusion here -
    the classes label evidence, not verdicts.
    """
    if not left.readable and not right.readable:
        return {"class": CLASS_UNREADABLE, "flags": ["both_sides_unreadable"],
                "supports": False, "contradicts": False, "confirming_sides": 0}
    peer_from_left = right.row_id in left.asserted_known
    peer_from_right = left.row_id in right.asserted_known
    others = (set(left.asserted_known) - {right.row_id}) | (set(right.asserted_known)
                                                            - {left.row_id})
    # A reference that names the peer provider but binds to no catalogue row is not
    # silence: the profile points at somebody else, and "somebody we do not hold" is
    # no reason to release the pair. It contradicts, and stays flagged as unbound.
    unbound = left.unbound_refs + right.unbound_refs
    supporting = peer_from_left or peer_from_right
    conflicting = bool(others) or unbound > 0
    wide = len(left.asserted_known) > 1 or len(right.asserted_known) > 1
    confirming = int(peer_from_left) + int(peer_from_right)
    flags = _pair_flags(supporting=supporting, conflicting=conflicting,
                        unbound=bool(left.unbound_refs or right.unbound_refs))
    if wide and supporting:
        # A profile that names several rows of the peer provider does not say which
        # one this row is, so no positive claim survives; a contradiction still does.
        return {"class": CLASS_MANY_TO_ONE, "flags": flags + ["assertion_wider_than_one_pair"],
                "supports": False, "contradicts": conflicting, "confirming_sides": 0}
    if conflicting:
        return {"class": CLASS_CONFLICT, "flags": flags, "supports": supporting,
                "contradicts": True, "confirming_sides": confirming}
    if supporting:
        if confirming == 2:
            return {"class": CLASS_MUTUAL, "flags": flags, "supports": True,
                    "contradicts": False, "confirming_sides": 2}
        silent = right if peer_from_left else left
        if not silent.readable:
            flags.append(FLAG_PEER_UNREADABLE)
        elif not silent.found:
            flags.append(FLAG_PEER_HAS_NO_PROFILE)
        return {"class": CLASS_ONE_SIDED, "flags": flags, "supports": True,
                "contradicts": False, "confirming_sides": 1}
    if not left.readable or not right.readable:
        return {"class": CLASS_INCOMPLETE, "flags": flags, "supports": False,
                "contradicts": False, "confirming_sides": 0}
    return {"class": CLASS_NO_EVIDENCE, "flags": flags, "supports": False,
            "contradicts": False, "confirming_sides": 0}


@dataclass
class PairEvidence:
    """One candidate pair, its two readings and the classification they support."""

    left_id: str
    right_id: str
    left: SideReading
    right: SideReading
    classification: dict = field(default_factory=dict)


def build_pair_evidence(rows: Sequence[Mapping[str, Any]], pairs: Iterable[Iterable[str]],
                        acquirer: ProfileAcquirer, known: Mapping[tuple[str, str], str],
                        ) -> tuple[list[PairEvidence], dict]:
    """Read every side of every candidate pair once, then classify the pairs."""
    rows_by_id = {str(row.get("id") or ""): row for row in rows}
    wanted: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    stats = {"candidate_pairs": 0, "skipped_same_provider": 0, "skipped_unknown_row": 0}
    for pair in pairs:
        left, right = _ordered_pair(pair, rows_by_id)
        if left is None or right is None:
            stats["skipped_unknown_row"] += 1
            continue
        if str(rows_by_id[left].get("source")) == str(rows_by_id[right].get("source")):
            stats["skipped_same_provider"] += 1
            continue
        key = pair_key(left, right)
        if key in seen:
            continue
        seen.add(key)
        stats["candidate_pairs"] += 1
        wanted.append(key)
    evidence: list[PairEvidence] = []
    for left, right in wanted:
        sides = {}
        for row_id in (left, right):
            row = rows_by_id[row_id]
            provider = str(row.get("source") or "")
            native_id = normalize_provider_uuid(row.get("source_id"))
            if not native_id:
                snapshot = _snapshot(provider, "", error="missing_native_id")
            else:
                snapshot = acquirer.snapshot(provider, native_id)
            peer_provider = str(rows_by_id[right if row_id == left else left].get("source") or "")
            sides[row_id] = read_side(snapshot, row_id, peer_provider, known)
        evidence.append(PairEvidence(left_id=left, right_id=right, left=sides[left],
                                     right=sides[right],
                                     classification=classify_pair(sides[left], sides[right])))
    return evidence, stats


def _ordered_pair(pair: Iterable[str], rows_by_id: Mapping[str, Mapping[str, Any]], ) -> tuple[str | None, str | None]:
    items = [str(item) for item in pair]
    if len(items) != 2 or items[0] == items[1]:
        return None, None
    left, right = pair_key(*items)
    if left not in rows_by_id or right not in rows_by_id:
        return None, None
    return left, right


def demote_many_to_one(evidence: Iterable[PairEvidence]) -> dict:
    """Refuse positive claims that widen past one row per side; label them instead.

    A profile may legitimately name several people. Only a one-to-one shape is even
    a candidate for a link, so every pair whose asserting or asserted row carries
    more than one positive partner is demoted to :data:`CLASS_MANY_TO_ONE`.
    """
    items = list(evidence)

    def positive(item: PairEvidence) -> bool:
        return bool(item.classification.get("supports")) \
            and item.classification.get("class") != CLASS_CONFLICT

    degree: dict[str, set[str]] = defaultdict(set)
    for item in items:
        if not positive(item):
            continue
        degree[item.left_id].add(item.right_id)
        degree[item.right_id].add(item.left_id)
    demoted = 0
    for item in items:
        if not positive(item):
            continue
        if len(degree[item.left_id]) > 1 or len(degree[item.right_id]) > 1:
            item.classification = {**item.classification, "class": CLASS_MANY_TO_ONE,
                                   "supports": False, "confirming_sides": 0,
                                   "flags": sorted(set(item.classification.get("flags", ()))
                                                   | {"wide_positive_shape"})}
            demoted += 1
    return {"many_to_one_pairs": demoted}


def _assertion_origin(item: PairEvidence, polarity: str) -> tuple[str, str]:
    """Deterministic ``origin_key`` naming the profile payload(s) a claim came from."""
    parts: list[str] = []
    for side, peer_row_id in ((item.left, item.right_id), (item.right, item.left_id)):
        named = set(side.asserted_known)
        if polarity == POLARITY_SUPPORTS:
            if peer_row_id in named:
                parts.append(f"{side.provider}:{side.row_id}")
        elif named - {peer_row_id}:
            parts.append(f"{side.provider}:{side.row_id}")
    if not parts:
        parts = [f"{item.left.provider}:{item.left_id}", f"{item.right.provider}:{item.right_id}"]
    return ORIGIN_TABLE, ("profile:" + "|".join(sorted(parts)))[:240]


def assertions_from_evidence(items: Iterable[PairEvidence]) -> list[dict]:
    """Assertions for :func:`common.performer_identity_links.record_assertions`.

    Everything comes back ``proposed``: ``confirming_sides`` and the class ride along
    in ``note`` so a reviewer sees a one-sided claim *as* one-sided, and
    ``assertion_sha256`` digests the two native ids the profiles named.
    """
    assertions: list[dict] = []
    for item in sorted(items, key=lambda entry: pair_key(entry.left_id, entry.right_id)):
        left, right = pair_key(item.left_id, item.right_id)
        classes = item.classification
        for polarity in (POLARITY_SUPPORTS, POLARITY_CONTRADICTS):
            if polarity == POLARITY_SUPPORTS and not classes.get("supports"):
                continue
            if polarity == POLARITY_CONTRADICTS and not classes.get("contradicts"):
                continue
            origin_table, origin_key = _assertion_origin(item, polarity)
            assertions.append({
                "left_id": left, "right_id": right,
                "evidence_kind": "profile_backlink_id", "polarity": polarity,
                "status": STATUS_PROPOSED, "origin_table": origin_table,
                "origin_key": origin_key,
                "assertion_sha256": assertion_sha256({
                    "kind": "profile_backlink_id", "polarity": polarity,
                    "class": classes["class"],
                    "sides": sorted([f"{item.left.provider}:{item.left.asserted_known}",
                                     f"{item.right.provider}:{item.right.asserted_known}"])}),
                "note": (f"profile backlink: {classes['class']} "
                         f"({classes.get('confirming_sides', 0)}/2 confirming sides, "
                         f"proposed - not a confirmed record)"),
            })
    return assertions


def collect_profile_evidence(rows: Sequence[Mapping[str, Any]],
                             pairs: Iterable[Iterable[str]], *,
                             acquirer: ProfileAcquirer | None = None,
                             ) -> dict:
    """One bounded acquisition run: profiles read, pairs classified, claims proposed."""
    acquirer = acquirer or ProfileAcquirer()
    known, index_stats = index_rows_by_native_id(rows)
    items, pair_stats = build_pair_evidence(rows, pairs, acquirer, known)
    wide = demote_many_to_one(items)
    class_counts = Counter(item.classification["class"] for item in items)
    assertions = assertions_from_evidence(items)
    return {
        "items": items,
        "assertions": assertions,
        "classes": dict(sorted(class_counts.items())),
        "stats": {
            "candidate_pairs": pair_stats["candidate_pairs"],
            "skipped": {"same_provider": pair_stats["skipped_same_provider"],
                        "unknown_row": pair_stats["skipped_unknown_row"]},
            "positive_pairs": sum(class_counts[kind] for kind in POSITIVE_CLASSES),
            "conflict_pairs": class_counts[CLASS_CONFLICT],
            "incomplete_pairs": class_counts[CLASS_INCOMPLETE],
            "unreadable_pairs": class_counts[CLASS_UNREADABLE],
            "one_sided_pairs": class_counts[CLASS_ONE_SIDED],
            "mutual_pairs": class_counts[CLASS_MUTUAL],
            **wide,
            "rows_index": index_stats,
            "acquisition": acquirer.summary(),
        },
    }


def cross_provider_candidate_pairs(rows: Sequence[Mapping[str, Any]],
                                   pairs: Iterable[Mapping[str, Any]], ) -> list[tuple[str, str]]:
    """Candidate pairs of the two audited providers, from an analysis pass.

    ``pairs`` is the output of :func:`common.identity_links.analyze_identities`; only
    its *candidate* rows are used, never its verdicts: a name or alias twin is a
    reason to look at two profiles, nothing more.
    """
    sources = {str(row.get("id") or ""): str(row.get("source") or "") for row in rows}
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in pairs:
        raw_left = str(item.get("left") or "")
        raw_right = str(item.get("right") or "")
        if not raw_left or not raw_right or raw_left == raw_right:
            continue
        left, right = pair_key(raw_left, raw_right)
        providers = (sources.get(left), sources.get(right))
        if any(provider is None or provider not in TRUSTED_ENDPOINTS
               for provider in providers) or providers[0] == providers[1]:
            continue
        if (left, right) not in seen:
            seen.add((left, right))
            out.append((left, right))
    return out
