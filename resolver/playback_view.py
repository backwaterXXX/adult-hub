"""serve38: one MP4 byte-order view, bound to one playback session, on the real Range path.

Transport side of the layout contract (``resolver.mp4_layout.build_layout``).  A layout is a
*different representation of the same file*: identical length, identical packet bytes, a rewritten
chunk-offset table in the head and the mdat payload handed back in presentation order.  This module
decides **whether** a file is served that way, **which** sessions are bound to the choice, and **how**
a virtual byte range becomes a handful of provider reads.

Three invariants drive every branch:

* No response mixes representations. A session is bound before its first byte is produced, the head
  bytes come from the layout itself, and the block-cache namespaces of the two representations cannot
  collide because the virtual key carries the layout digest.
* Nothing is fetched that the viewer does not need. The head used for the decision is read through
  the ordinary block mechanism under the ordinary key, one block at a time, so an ordinary file keeps
  exactly those bytes in the source cache and pays no second read. A payload block reads each physical
  byte once, in maximal runs; gaps are never filled in.
* Only a viewer that names itself qualifies (ttl38). A playback read without a stable
  ``X-Playback-Session-Id`` is served the original file, permanently and with nothing remembered about
  it: the order cannot be re-derived for a reader the proxy cannot attribute, so promising one and
  losing it is exactly the restart splice the durable ledger exists to prevent.

Disabled by default: with ``MP4_VIEW_ENABLED`` unset, every entry point short-circuits and the Range
path is the one that shipped in 0.8.37.
"""
from __future__ import annotations

import asyncio
import bisect
import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from resolver import playback_binding_store as binding_store
from resolver import playback_view_cohort as cohort
from resolver import playback_view_tail as tail_view

_LOGGER = logging.getLogger(__name__)

#: The provider's own "probe, not window" threshold: a probe is answered immediately and never
#: triggers a layout decision.
SMALL_PROBE_BYTES = 131072
#: Contract ceiling for ``build_layout(prefix, ...)``.
CONTRACT_PREFIX_CEILING = 4 * 1024 * 1024
#: Top-level boxes walked while looking for moov+mdat. More than this is not a head we understand.
_TOP_BOX_LIMIT = 64
#: Physical runs accepted for one whole payload (index45-scale is ~1e5).
_MAX_TOTAL_SPANS = 300_000
#: Ceiling for one joined physical read: a planned read never grows past this even inside one block.
_MAX_RUN_BYTES = 8 * 1024 * 1024
#: Join two physical extents at most this far apart, so an interleaved block costs a handful of
#: reads without paying for a jump across the file.
_MERGE_GAP = 64 * 1024
#: RAM ceiling for retained heads+layouts across files (a view is never evicted while bound).
#: One entry costs its head plus the piece tables its layout tiles (``Layout.arrays_bytes``), and a
#: claim is charged its head budget before the first byte arrives, so the figure this ceiling guards
#: is the one the process holds.  ``MAX_BUILDS`` bounds what a decision costs before it is a view.
_MAX_RETAINED_BYTES = 96 * 1024 * 1024

FLAG_ENABLED = "MP4_VIEW_ENABLED"
FLAG_PREFIX_BUDGET = "MP4_VIEW_PREFIX_BUDGET"
FLAG_DECIDE_WAIT = "MP4_VIEW_DECIDE_WAIT"
FLAG_MAX_FILES = "MP4_VIEW_MAX_FILES"
FLAG_MAX_PINS = "MP4_VIEW_MAX_PINS"

_HEAD_SCAN_BOXES = (b"ftyp", b"free", b"skip", b"pnot")
#: Boxes whose presence means "we cannot reason about this head at all".
_HEAD_REJECT_BOXES = (b"moof", b"uuid", b"meta", b"styp", b"sidx")

_IDENTITY = "identity"
_builder_state: dict[str, Any] = {"tried": False, "builder": None}
#: Durable scope snapshots are cached briefly per process so a Range hot path stays I/O-free while
#: expiries and other processes' updates are still picked up.  The cache itself is bounded.
_DURABLE_CACHE_SECONDS = 5.0
_DURABLE_SCOPE_CACHE = 512
#: Floor between two renewal attempts for one scope, whatever its cached expiry says: the retry spacing
#: of a write that failed or raced, not a per-request ledger touch (ttl38).
_RENEW_RETRY_SECONDS = 300.0


def _truthy(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def _bounded_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int((os.getenv(name) or "").strip())
    except ValueError:
        return default
    return max(lo, min(hi, value))


def view_enabled() -> bool:
    return _truthy(os.getenv(FLAG_ENABLED))


def prefix_budget_bytes() -> int:
    """Head bytes the layout module may be handed, never past the contract ceiling."""
    return min(CONTRACT_PREFIX_CEILING,
               _bounded_int(FLAG_PREFIX_BUDGET, CONTRACT_PREFIX_CEILING, 8192,
                            CONTRACT_PREFIX_CEILING))


def view_head_bytes() -> int:
    """The head bytes one undecided claim holds out of ``_MAX_RETAINED_BYTES``."""
    return prefix_budget_bytes()


def decide_wait_seconds() -> float:
    return max(0.01, float(_bounded_int(FLAG_DECIDE_WAIT, 3, 0, 30)))


def _max_file_views() -> int:
    return _bounded_int(FLAG_MAX_FILES, 4, 1, 64)


def _max_pins() -> int:
    return _bounded_int(FLAG_MAX_PINS, 4096, 1, 1 << 16)


def _layout_builder() -> Optional[Callable[..., Any]]:
    """``resolver.mp4_layout.build_layout``, or None: no module means no file is ever transformed."""
    if not _builder_state["tried"]:
        _builder_state["tried"] = True
        try:
            from resolver.mp4_layout import build_layout
        except Exception:
            _LOGGER.info("mp4_layout unavailable; playback stays on the original representation")
        else:
            _builder_state["builder"] = build_layout if callable(build_layout) else None
    return _builder_state["builder"]


# --------------------------------------------------------------------------- head scan


def _head_box(buf: bytes, pos: int, budget: int) -> tuple[str, int, bytes, int]:
    """``(verdict, size, kind, header_len)`` for the top-level box starting at ``pos``.

    ``ok`` may be stepped over, ``more`` needs another block, ``reject`` ends the attempt and
    ``eof`` is a box that declares no length and therefore runs to the end of the file.
    """
    if pos >= len(buf):
        return ("reject", 0, b"", 0) if pos >= budget else ("more", 0, b"", 0)
    if pos >= budget:
        return ("reject", 0, b"", 0)
    if len(buf) - pos < 8:
        return ("reject", 0, b"", 0) if pos + 8 > budget else ("more", 0, b"", 0)
    size = int.from_bytes(buf[pos:pos + 4], "big")
    kind = buf[pos + 4:pos + 8]
    if kind in _HEAD_REJECT_BOXES:
        return ("reject", 0, kind, 0)
    if size == 0:
        return ("eof", 0, kind, 8)
    header_len = 8
    if size == 1:
        if len(buf) - pos < 16 or pos + 16 > budget:
            return ("reject", 0, kind, 0)
        size = int.from_bytes(buf[pos + 8:pos + 16], "big")
        header_len = 16
    if size < header_len:
        return ("reject", 0, kind, 0)
    return ("ok", size, kind, header_len)


def _head_verdict(verdict: str, pos: int, kind: bytes, header_len: int, moov_done: bool):
    """What a non-``ok`` box header means for the head scan."""
    if verdict in ("more", "reject"):
        return (verdict, 0)
    # An open-ended box is only usable as the mdat whose payload we are about to reorder.
    if verdict == "eof" and kind == b"mdat" and moov_done:
        return ("ready", pos + header_len)
    return ("reject", 0)


def head_plan(buf: bytes, budget: int) -> tuple[str, int]:
    """Where the mdat payload starts, judging only the head bytes read so far.

    ``("ready", payload_start)`` needs ``len(buf) >= payload_start``, ``("more", 0)`` means another
    block may settle it, ``("reject", 0)`` means this head will never qualify.  Only box headers are
    parsed: declared sizes are validated, nothing is allocated from them, and a file that puts moov
    after mdat (or is fragmented) is refused without reading further.
    """
    pos = 0
    moov_done = False
    for _ in range(_TOP_BOX_LIMIT):
        verdict, size, kind, header_len = _head_box(buf, pos, budget)
        if verdict != "ok":
            return _head_verdict(verdict, pos, kind, header_len, moov_done)
        if kind == b"moov":
            if pos + size > len(buf):
                return ("more", 0)
            moov_done = True
        elif kind == b"mdat":
            return _mdat_plan(pos, header_len, budget, moov_done)
        elif kind not in _HEAD_SCAN_BOXES:
            return ("reject", 0)
        pos += size
    return ("reject", 0)


def _mdat_plan(pos: int, header_len: int, budget: int, moov_done: bool) -> tuple[str, int]:
    """The payload start, once the mdat that follows moov has been found."""
    if not moov_done:
        return ("reject", 0)
    payload_start = pos + header_len
    return ("reject", 0) if payload_start > budget else ("ready", payload_start)


# --------------------------------------------------------------------------- layout proof


class LayoutRejected(Exception):
    """The layout module declined, or returned something that must not be served."""


def _span_item(item: Any, inside: int) -> tuple[int, int]:
    """One ``(physical_offset, count)`` span, proven to lie inside the first ``inside`` bytes.

    A span is a mapping, not a read: layout38 emits one run per contiguous stretch of a track, and at
    index45 scale the longest is over 100 MiB, so bounding spans by a read size rejects every real
    file.  Bytes given to ``fetch`` stay bounded by the block window in :func:`_spans`.
    """
    if not isinstance(item, (tuple, list)) or len(item) != 2:
        raise LayoutRejected("span shape")
    off, count = item
    if isinstance(off, bool) or isinstance(count, bool):
        raise LayoutRejected("span scalar")
    if not isinstance(off, int) or not isinstance(count, int):
        raise LayoutRejected("span type")
    if off < 0 or count <= 0 or off + count > inside:
        raise LayoutRejected("span bounds")
    return off, count


def validate_layout(layout: Any, file_size: int, budget: int,
                    source_start: Optional[int] = None) -> tuple[str, int]:
    """Prove the virtual file tiles the physical payload exactly; return ``(digest, run_count)``.

    Runs off the event loop, once per file.  A layout that leaves a gap, overlaps extents, reaches
    past the declared size or disagrees with the head length it was supposed to keep would hand the
    viewer a silently corrupt file, so any doubt here means the original representation.

    ``source_start`` is where the layout's source ranges begin.  It is the head length for a file whose
    index was already ahead of its payload, and the physical first media byte for one whose index was
    moved there (tjoin38), which shifts the whole source window down by the room the index needs.
    """
    head_len = _layout_head(layout, file_size, budget)
    runs = _payload_runs(layout, head_len, file_size, source_start)
    _assert_tiling(runs, head_len, file_size, source_start)
    return _view_digest(layout.header, file_size), len(runs)


def _layout_head(layout: Any, file_size: int, budget: int) -> int:
    """The head length the layout claims, proven to be a length we can serve bytes from."""
    header = getattr(layout, "header", None)
    if not isinstance(header, (bytes, memoryview)):
        raise LayoutRejected("header type")
    head_len = len(header)
    if head_len <= 0 or head_len > budget or head_len >= file_size:
        raise LayoutRejected("header length")
    if not callable(getattr(layout, "iter_spans", None)):
        raise LayoutRejected("iter_spans missing")
    return head_len


def _payload_runs(layout: Any, head_len: int, file_size: int,
                  source_start: Optional[int] = None) -> list[tuple[int, int]]:
    """Every payload span, checked to cover the virtual payload area exactly once."""
    runs: list[tuple[int, int]] = []
    cursor = head_len
    floor = head_len if source_start is None else int(source_start)
    for item in layout.iter_spans(head_len, file_size):
        off, count = _span_item(item, file_size)
        if off < floor:
            raise LayoutRejected("span past bounds")
        cursor += count
        runs.append((off, count))
        if len(runs) > _MAX_TOTAL_SPANS:
            raise LayoutRejected("span count")
    if not runs:
        raise LayoutRejected("empty payload")
    if cursor != file_size:
        raise LayoutRejected("payload not tiled")
    return runs


def _assert_tiling(runs: list[tuple[int, int]], head_len: int, file_size: int,
                   source_start: Optional[int] = None) -> None:
    """The physical side must cover ``file_size - head_len`` bytes with no gap and no overlap.

    Virtual order is presentation order, so contiguity is checked on sorted addresses: a layout that
    leaves a hole would make us invent bytes, and one that reads an extent twice would read it twice.
    The window is the same size as the virtual payload area wherever it begins, which is what lets a
    file with its index moved in front of the payload tile the source it really has.
    """
    anchor = head_len if source_start is None else int(source_start)
    width = file_size - head_len
    if anchor < 0 or anchor + width > file_size:
        raise LayoutRejected("source window")
    cursor = anchor
    for off, count in sorted(runs):
        if off < cursor:
            raise LayoutRejected("overlapping extents")
        if off > cursor:
            raise LayoutRejected("uncovered extents")
        cursor = off + count
    if cursor != anchor + width:
        raise LayoutRejected("payload tail")


def _view_digest(header: bytes, file_size: int) -> str:
    digest = hashlib.sha256()
    digest.update(header)
    digest.update(b"\x00")
    digest.update(str(file_size).encode("ascii"))
    return digest.hexdigest()[:16]


# --------------------------------------------------------------------------- registry


class FileView:
    """One file's decision, shared by every session that plays it in this process."""

    __slots__ = ("state", "claimant", "digest", "layout", "header", "reason", "decided_at",
                 "spans", "retries", "veto", "reserved")

    def __init__(self, claimant: str) -> None:
        self.state = "pending"
        self.claimant = claimant
        #: A same-session reader that refused to block on this decision.  The claimant must then serve
        #: that session the stored file too: it may not switch a viewer who is already streaming.
        self.veto = False
        self.digest: Optional[str] = None
        self.layout: Any = None
        self.header: Optional[bytes] = None
        self.reason = ""
        self.decided_at = 0.0
        self.spans = 0
        self.retries = 0
        #: Head bytes this undecided entry will need if it is read, held out of the ceiling the
        #: moment the claim is granted rather than after the bytes arrive.
        self.reserved = 0

    @property
    def head_len(self) -> int:
        return len(self.header) if self.header is not None else 0

    @property
    def retained_bytes(self) -> int:
        if self.state != "layout":
            return 0
        # ``publish`` stores the layout's own header object, so the head is counted once; the piece
        # tables are what a layout adds on top of it, up to more than the head itself.
        return self.head_len + layout_table_bytes(self.layout)

    def virtual_key(self, base_key: str) -> str:
        return f"{base_key}|v38:{self.digest}"


class BoundView:
    """A session's durable view digest, recovered after RAM loss before the layout is rebuilt."""

    __slots__ = ("digest",)

    def __init__(self, digest: str) -> None:
        self.digest = digest


#: Layout builds in flight per process.  One build holds a worker thread, the head it was handed and
#: the tables it is tiling, none of which are inside the retained ceiling until the layout is
#: published; the tail adapter bounds its own decisions the same way (``playback_view_tail``).
MAX_BUILDS = 2
_build_slots = threading.BoundedSemaphore(MAX_BUILDS)
#: Reason a build never started because the slots were full.  A fact about this instant, not about
#: the file, so the claim is handed back instead of recording a stored verdict for every later viewer.
BUILD_BUSY = "build-busy"


def layout_table_bytes(layout: Any) -> int:
    """Retained bytes a layout adds beyond its head, or 0 when there is nothing to measure."""
    tables = getattr(layout, "arrays_bytes", None)
    return int(tables) if isinstance(tables, int) and tables > 0 else 0


def _representation_of(value: Any) -> Optional[str]:
    if value == _IDENTITY:
        return _IDENTITY
    if isinstance(value, BoundView):
        return value.digest
    if isinstance(value, FileView) and value.state == "layout" and value.digest:
        return value.digest
    return None


def _view_digest_of(value: Any) -> Optional[str]:
    representation = _representation_of(value)
    return None if representation in (None, _IDENTITY) else representation


def _agreeing_digest(representations: Any) -> Optional[str]:
    """The single view digest these representations share, or None when they do not agree.

    ``identity`` anywhere in the set means one viewer of this session was served the stored file, so no
    validator may name a view, and two different digests mean variant documents disagree.  Read together
    with the merged durable/live bindings in :meth:`_Registry.session_digest`, which keeps its own
    reconciliation inside the complexity budget this check was taken out of.
    """
    digest: Optional[str] = None
    for representation in representations:
        if representation == _IDENTITY:
            return None
        if digest is not None and digest != representation:
            return None
        digest = representation
    return digest


class _Binding:
    """One viewer's representation of one file, and nothing else.

    The bound value and the validator that value was advertised under are a single record on purpose.  Held
    apart (the shape ``gate38r`` rejected) an LRU could drop the binding and keep its digest, and a matching
    ``If-Range`` would then authorise a 206 of bytes that are no longer the order the token names.  Read
    together, the digest exists exactly as long as the binding does, and a binding outlives nothing it
    cannot still serve: a ``FileView`` reached through this record owns its header and spans, so the bytes
    it promised are still the bytes on hand.
    """

    __slots__ = ("value", "representation")

    def __init__(self, value: Any) -> None:
        self.value: Any = value
        # The representation this record was written under, which is not always the one its value carries
        # now: a pending claim is installed with no representation and the same object is later published
        # as a layout.  The ledger write of that digest is keyed on this field, not on the value, so a
        # decision that only became a fact after the claim cannot be mistaken for one already recorded.
        self.representation: Optional[str] = _representation_of(value)


class _Registry:
    """Bounded memory of decisions and session bindings, safe to touch from any loop or thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._views: OrderedDict[tuple, FileView] = OrderedDict()
        self._bindings: OrderedDict[tuple, _Binding] = OrderedDict()
        # (session, ref, total) -> the bucket keys under it, so variant documents sharing a ref can still
        # be recognised as a disagreement.  Derived bookkeeping: an entry exists only while its bindings do.
        self._variants: dict[tuple, list] = {}
        self._retained = 0
        self._durable_scopes: OrderedDict[str, dict[str, tuple[str, float]]] = OrderedDict()
        self._durable_loaded: dict[str, float] = {}
        self._renewals: OrderedDict[str, float] = OrderedDict()

    def claim(self, file_id: tuple, session_id: str) -> tuple[Optional[FileView], bool]:
        """``(view, we_claim_it)``: only one caller ever gets ``True`` for an undecided file.

        ``(None, False)`` means this file cannot be decided inside the ceiling: nothing is remembered
        and the caller stays on the original representation without waiting.  A new entry is charged
        its whole head budget here, before a byte is read, and is admitted only while the file-view
        cap leaves room, so neither figure is one the registry discovers after the fact.
        """
        with self._lock:
            view = self._views.get(file_id)
            if view is None:
                budget = view_head_bytes()
                if self._retained + budget > _MAX_RETAINED_BYTES \
                        or len(self._views) >= _max_file_views():
                    if not self._retire_one_locked():
                        return None, False
                view = FileView(session_id)
                view.reserved = budget
                self._retained += budget
                self._views[file_id] = view
                return view, True
            self._views.move_to_end(file_id)
            if view.state == "pending":
                if view.claimant == session_id or view.claimant is None:
                    view.claimant = session_id
                    return view, True
                return view, False
            # Already decided: nothing to claim, but a retired entry may be re-decided.
            return view, False

    def view(self, file_id: tuple) -> Optional[FileView]:
        with self._lock:
            return self._views.get(file_id)

    def _drop_view_locked(self, file_id: tuple) -> None:
        """Forget one entry and every byte charged to it, reservation included."""
        view = self._views.pop(file_id, None)
        if view is not None:
            self._retained -= view.retained_bytes + view.reserved
            view.header = None
            view.layout = None
            view.reserved = 0

    def _bound_views_locked(self) -> set:
        """The entries a viewer is being served under right now: never eviction candidates."""
        return {id(binding.value) for binding in self._bindings.values()
                if isinstance(binding.value, FileView)}

    def _retire_one_locked(self) -> bool:
        """Free the room of one entry nobody is bound to, oldest first.  False when all are bound.

        Dropping a bound view would take a representation away from a viewer mid-stream, which is the
        mixing fault every other rule in this module exists to prevent.
        """
        pinned = self._bound_views_locked()
        for file_id, view in list(self._views.items()):
            if id(view) not in pinned:
                self._drop_view_locked(file_id)
                return True
        return False

    def publish(self, file_id: tuple, view: FileView, *, state: str, digest: Optional[str] = None,
                layout: Any = None, header: Optional[bytes] = None, reason: str = "",
                spans: int = 0) -> None:
        with self._lock:
            was_retained = view.retained_bytes + view.reserved
            view.state = state
            view.digest = digest
            view.layout = layout
            view.header = bytes(header) if isinstance(header, (bytes, memoryview)) else None
            view.reason = reason
            view.spans = spans
            view.claimant = None
            view.decided_at = time.monotonic()
            # The reservation paid for a head that might still arrive. The decision says whether it
            # did, so the ceiling carries the head and tables that are really here, never both.
            view.reserved = 0
            self._retained += view.retained_bytes - was_retained
            self._views[file_id] = view
            self._views.move_to_end(file_id)
            self._trim_views({id(view)})

    def release(self, file_id: tuple, view: FileView) -> None:
        """Retire an undecided claim: a failed head read is not evidence about the file.

        The veto goes with the claim.  It was one connection giving up on this attempt, and the session
        it belonged to is already bound to the stored bytes it was served; leaving it set would make the
        next claimant decline a file nobody has judged.
        """
        with self._lock:
            view.state = "pending"
            view.claimant = None
            view.veto = False
            view.retries += 1
            if view.retries > 3:
                self._drop_view_locked(file_id)

    def _remember_scope_locked(self, scope: str, records: dict[str, tuple[str, float]],
                               loaded_at: float) -> None:
        self._durable_scopes[scope] = records
        self._durable_loaded[scope] = loaded_at
        self._durable_scopes.move_to_end(scope)
        while len(self._durable_scopes) > _DURABLE_SCOPE_CACHE:
            oldest, _ = self._durable_scopes.popitem(last=False)
            self._durable_loaded.pop(oldest, None)
            self._renewals.pop(oldest, None)

    def _scope_records(self, scope: str, *, refresh: bool = False) -> dict[str, tuple[str, float]]:
        now = time.time()
        with self._lock:
            cached = self._durable_scopes.get(scope)
            if not refresh and cached is not None:
                if now - self._durable_loaded.get(scope, 0.0) < _DURABLE_CACHE_SECONDS:
                    self._durable_scopes.move_to_end(scope)
                    return dict(cached)
        loaded = binding_store.load_scope_records(scope, include_lapsed=True)
        with self._lock:
            self._remember_scope_locked(scope, dict(loaded), time.time())
            return dict(loaded)

    def _scope_entries(self, scope: str) -> dict[str, str]:
        """Bindings this session may still be served from.

        The same horizon the bytes are chosen with: ``_ledger_record`` honours a record inside the lapse
        grace, so a validator must cover it too.  Dropping it here advertised no ``ETag`` for a session
        that was about to be served view bytes, and its next conditional range request fell back to a
        whole-file 200.
        """
        floor = time.time() - binding_store.LAPSE_GRACE_SECONDS
        return {file_hash: representation
                for file_hash, (representation, expires) in self._scope_records(scope).items()
                if expires > floor}

    def _persist(self, bucket_key: tuple, representation: str) -> bool:
        if not view_enabled():
            return True
        ref = bucket_key[1]
        scope, file_hash = _ledger_ids(bucket_key)
        now = time.time()
        with self._lock:
            cached = self._durable_scopes.get(scope)
            loaded_at = self._durable_loaded.get(scope, 0.0)
            fresh = cached is not None and now - loaded_at < _DURABLE_CACHE_SECONDS
            if fresh:
                record = cached.get(file_hash)
                if record is not None and record[0] == representation and record[1] > now:
                    self._durable_scopes.move_to_end(scope)
                    return True
        try:
            if not fresh:
                records = self._scope_records(scope, refresh=True)
                record = records.get(file_hash)
                if record is not None and record[0] == representation and record[1] > time.time():
                    return True
            expires = binding_store.bind(scope, file_hash, representation)
        except binding_store.BindingStoreError as exc:
            _LOGGER.warning("durable MP4 view binding unavailable for %s: %s", ref, exc)
            return False
        with self._lock:
            self._remember_record_locked(scope, file_hash, representation, expires)
        return True

    def _durable_same_locked(self, bucket_key: tuple, representation: str) -> bool:
        if not view_enabled():
            return True
        scope, file_hash = _ledger_ids(bucket_key)
        now = time.time()
        cached = self._durable_scopes.get(scope)
        if cached is None or now - self._durable_loaded.get(scope, 0.0) >= _DURABLE_CACHE_SECONDS:
            return False
        record = cached.get(file_hash)
        if record is None or record[0] != representation or record[1] <= now:
            return False
        self._durable_scopes.move_to_end(scope)
        return True

    def pin(self, bucket_key: tuple, value: Any) -> bool:
        """Remember the representation one viewer of one file is served from.

        The record is what a response validator is later read back from, so it is written the moment a
        representation becomes a fact for this viewer: before the first byte leaves, not after.  Named
        sessions also persist that fact for the lifetime of their playback session, atomically on the
        data volume; a failed write therefore refuses a new view binding (the caller serves stored bytes)
        rather than promising an order a restart could not reproduce, and the claim that refusal was
        written under is dropped with it, so nothing survives that the ledger cannot reproduce.  A stored binding is final for the
        viewer: once its bytes went out untransformed, a decision settling afterwards may publish a view
        for *other* viewers but never move this one.

        A stored binding is only final while the durable ledger can say so: an identity record that could
        not be persisted is refused with :class:`ViewBindingError` instead of being remembered in RAM,
        because the next request after a restart would then judge the file from scratch and hand this
        viewer the view under bytes it already received untransformed (ledger38 B).
        """
        representation = _representation_of(value)
        with self._lock:
            current = self._bindings.get(bucket_key)
            if current is not None:
                if current.value == _IDENTITY and value != _IDENTITY:
                    self._bindings.move_to_end(bucket_key)   # as fresh as the viewer reading it, unchanged
                    return False
                if current.representation == representation:
                    # Same fact already installed: no ledger I/O on the hot path of every Range request.
                    # A view already bound keeps serving the same bytes even if the ledger later turns
                    # unwritable; identity still checks/refreshes the durable record so a stored viewer
                    # is not left one restart away from being moved onto a view.  The comparison is with
                    # the representation this record was written under, not with the value's current one:
                    # a pending claim carries no fact yet, so the digest it settles on is written below.
                    if (representation is None or representation != _IDENTITY
                            or self._durable_same_locked(bucket_key, representation)):
                        current.value = value
                        self._bindings.move_to_end(bucket_key)
                        return True
        durable_ok = True
        if representation is not None:
            durable_ok = self._persist(bucket_key, representation)
            if not durable_ok:
                if representation != _IDENTITY:
                    self._refuse_unbacked(bucket_key)
                    return False
                raise ViewBindingError(
                    f"durable MP4 view identity unwritable for {bucket_key[1]}")
        with self._lock:
            current = self._bindings.get(bucket_key)
            if current is not None and current.value == _IDENTITY and value != _IDENTITY:
                self._bindings.move_to_end(bucket_key)
                return False
            if current is None:
                self._bindings[bucket_key] = _Binding(value)
                self._variants.setdefault(_variant_key(bucket_key), []).append(bucket_key)
            else:
                current.value = value
                current.representation = representation
            self._bindings.move_to_end(bucket_key)
            self._trim_bindings()
        return durable_ok

    def _refuse_unbacked(self, bucket_key: tuple) -> None:
        """Drop a record the ledger never held, so a refused pin leaves nothing behind.

        The claim installed before the decision was made is not a fact a restart could reproduce, and the
        request that just failed sent no bytes: keeping it would hand the next one a binding no ledger
        backs, which is the record :meth:`pin` exists to refuse (ledger38 B).
        """
        with self._lock:
            current = self._bindings.get(bucket_key)
            if current is not None and current.representation is None:
                self._forget(bucket_key)

    def session_digest(self, *, session_id: str, ref: str, total: int) -> Optional[str]:
        """The view digest every binding of this ``(session, ref, total)`` agrees on, else None.

        None means "advertise no validator", which is the safe answer when the viewer was served the
        stored file, variant documents sharing a ref disagree, or no binding is left.  Live RAM bindings
        and the durable session scope are read together so a restart cannot drop one variant's verdict.
        """
        total_int = int(total)
        durable: dict[str, str] = {}
        scope = binding_store.scope_key(session_id, ref, total_int)
        try:
            durable = dict(self._scope_entries(scope))
        except binding_store.BindingStoreError as exc:
            _LOGGER.warning("durable MP4 view binding unreadable for %s: %s", ref, exc)
            return None
        with self._lock:
            effective = dict(durable)
            members = self._variants.get((session_id, ref, total_int)) or []
            if not members and not effective:
                return None
            for bucket_key in members:
                binding = self._bindings.get(bucket_key)
                if binding is None:
                    return None
                representation = _representation_of(binding.value)
                if representation is None:
                    return None
                file_hash = binding_store.file_key_hash(
                    bucket_key[1], bucket_key[2], int(bucket_key[3]))
                previous = effective.get(file_hash)
                if previous is not None and previous != representation:
                    return None
                effective[file_hash] = representation
            return _agreeing_digest(effective.values())

    def unpin(self, bucket_key: tuple) -> None:
        with self._lock:
            self._forget(bucket_key)
        ref = bucket_key[1]
        scope, file_hash = _ledger_ids(bucket_key)
        try:
            binding_store.forget(scope, file_hash)
        except binding_store.BindingStoreError as exc:
            _LOGGER.warning("durable MP4 view binding forget failed for %s: %s", ref, exc)
        with self._lock:
            entries = self._durable_scopes.get(scope)
            if entries is not None:
                entries.pop(file_hash, None)

    def _forget(self, bucket_key: tuple) -> None:
        """Drop one binding together with the bookkeeping derived from it (lock held)."""
        if self._bindings.pop(bucket_key, None) is None:
            return
        variant = _variant_key(bucket_key)
        members = self._variants.get(variant)
        if members is not None and bucket_key in members:
            members.remove(bucket_key)
            if not members:
                self._variants.pop(variant, None)

    def pinned(self, bucket_key: tuple, *, fail_closed: bool = False) -> Any:
        """The record for one viewer, or None when nothing is known about it.

        ``fail_closed`` is for a caller that is about to choose bytes for a named session: an unreadable
        durable ledger is not evidence that this viewer never received view bytes, so it raises
        :class:`ViewBindingError` instead of answering None (ledger38 A).  A caller that only reads headers
        leaves it False: no validator is the safe answer there, and the policy turns a bare 206 into a
        whole-representation 200.

        Asking for the record of a session that is still requesting bytes is also what keeps that record
        alive: an extension due on the cached horizon is applied off the lock, so a stream longer than
        one TTL is not left one restart away from being re-decided (ttl38).
        """
        cached = self._touch(bucket_key)
        if cached is None:
            return self._ledger_record(bucket_key, fail_closed=fail_closed)
        value, due = cached
        if due:
            self.renew(bucket_key, value)
        return value

    def _touch(self, bucket_key: tuple) -> Optional[tuple[Any, bool]]:
        """The in-RAM record of one viewer and whether its horizon is due, or None if there is none.

        Short-lived by design: the ledger I/O that follows has to happen outside the registry lock, which
        every other serving path on this process also needs.
        """
        with self._lock:
            binding = self._bindings.get(bucket_key)
            if binding is None:
                return None
            self._bindings.move_to_end(bucket_key)
            return binding.value, self._renewal_due_locked(bucket_key)

    def _ledger_record(self, bucket_key: tuple, *, fail_closed: bool) -> Any:
        """What the ledger remembers of this viewer: its live record, or one that only lapsed (ttl38).

        A record inside the lapse grace is honoured rather than read as the absence of a binding: the
        order this session was served in does not change because a horizon passed, and a process
        restarted into the same pause gives the same answer.  The horizon is extended afterwards, so a
        lapse the viewer survived is not also the end of its binding.
        """
        if not view_enabled():
            return None
        scope, file_hash = _ledger_ids(bucket_key)
        try:
            record = self._scope_records(scope).get(file_hash)
        except binding_store.BindingStoreError as exc:
            if fail_closed:
                raise ViewBindingError(
                    f"durable MP4 view binding unreadable for {bucket_key[1]}") from exc
            _LOGGER.warning("durable MP4 view binding unreadable for %s: %s", bucket_key[1], exc)
            return None
        if record is None:
            return None
        value: Any = _IDENTITY if record[0] == _IDENTITY else BoundView(record[0])
        installed = self._install(bucket_key, value)
        if record[1] <= time.time():
            self.renew(bucket_key, installed)
        return installed

    def _install(self, bucket_key: tuple, value: Any) -> Any:
        """Remember what the ledger says about this viewer, unless a pin beat us to it (lock taken)."""
        with self._lock:
            current = self._bindings.get(bucket_key)
            if current is not None:
                self._bindings.move_to_end(bucket_key)
                return current.value
            self._bindings[bucket_key] = _Binding(value)
            self._variants.setdefault(_variant_key(bucket_key), []).append(bucket_key)
            self._bindings.move_to_end(bucket_key)
            self._trim_bindings()
            return value

    def _renewal_due_locked(self, bucket_key: tuple) -> bool:
        """Whether this binding's cached horizon says the ledger has to be touched (lock held).

        An undecided claim is not a fact yet, so it is never renewed.  A scope whose cached record was
        evicted asks once more than strictly needed: the ledger itself refuses the write for a record that
        is still comfortably live, and :meth:`renew` spaces even those attempts out.
        """
        if _representation_of(self._bindings[bucket_key].value) is None or not view_enabled():
            return False
        scope, file_hash = _ledger_ids(bucket_key)
        record = (self._durable_scopes.get(scope) or {}).get(file_hash)
        return record is None or binding_store.renewal_due(record[1], time.time())

    def renew(self, bucket_key: tuple, value: Any) -> None:
        """Slide the durable horizon of a record this process is still serving, and only rarely.

        A failed or raced write is not retried for ``_RENEW_RETRY_SECONDS``, so a ledger that refuses
        writes cannot turn every Range request of an active session into lock contention.  Nothing here
        chooses bytes: the stream keeps the representation its binding names, and a record that went
        missing is (re)installed from the fact this process already knows about this viewer.
        """
        representation = _representation_of(value)
        if representation is None or not view_enabled():
            return
        scope, file_hash = _ledger_ids(bucket_key)
        now = time.time()
        with self._lock:
            if now < self._renewals.get(scope, 0.0):
                return
            self._remember_renewal_locked(scope, now + _RENEW_RETRY_SECONDS)
        try:
            expires = binding_store.renew(scope, file_hash, representation)
        except binding_store.BindingStoreError as exc:
            _LOGGER.warning("durable MP4 view renewal failed for %s: %s", bucket_key[1], exc)
            return
        if expires is None:
            return
        with self._lock:
            self._remember_record_locked(scope, file_hash, representation, expires)

    def _remember_renewal_locked(self, scope: str, not_before: float) -> None:
        self._renewals[scope] = not_before
        while len(self._renewals) > _DURABLE_SCOPE_CACHE:
            self._renewals.popitem(last=False)

    def _remember_record_locked(self, scope: str, file_hash: str, representation: str,
                                expires: float) -> None:
        """Keep one refreshed record in the cached scope, restoring the entry if it was evicted."""
        records = self._durable_scopes.get(scope)
        if records is None:
            self._remember_scope_locked(scope, {}, time.time())
            records = self._durable_scopes[scope]
        records[file_hash] = (representation, expires)
        self._durable_scopes.move_to_end(scope)

    def bound_digest(self, file_id: tuple, bucket_key: tuple) -> Optional[str]:
        """Digest of the representation this viewer is bound to, or None for the original file.

        Read-only: the HTTP layer calls it while building response headers, so it must never wait on
        a pending decision or start one.
        """
        return _view_digest_of(self.pinned(bucket_key))

    def stats(self) -> dict:
        with self._lock:
            states: dict[str, int] = {}
            for view in self._views.values():
                states[view.state] = states.get(view.state, 0) + 1
            return {"file_views": len(self._views), "pins": len(self._bindings),
                    "retained_bytes": self._retained, "states": states}

    def clear(self) -> None:
        with self._lock:
            self._views.clear()
            self._bindings.clear()
            self._variants.clear()
            self._durable_scopes.clear()
            self._durable_loaded.clear()
            self._renewals.clear()
            self._retained = 0

    def _is_losable(self, bucket_key: tuple) -> bool:
        """Whether forgetting this record can change the bytes this viewer is served next.

        An undecided claim has promised nothing, and a stored binding whose file has no view to switch to
        re-derives to the same answer, so either can leave under pressure.  A settled view cannot: a
        viewer who dropped its record is exactly the case (``gate38r`` B2) where a later read of the same
        stream was handed stored bytes, because nothing remembered which order it had been watching.
        """
        value = self._bindings[bucket_key].value
        if isinstance(value, FileView):
            return value.state != "layout"
        return self._views.get(_file_identity_of(bucket_key)) is None

    def _trim_bindings(self) -> None:
        """Cap the records, oldest losable first, and never one that still names a live view.

        The overshoot ceiling keeps the exception finite: a process holding more than ``4 *
        MP4_VIEW_MAX_PINS`` records of settled views drops the oldest regardless, and the consequence for
        that viewer is a head re-read to re-derive its order rather than a silent switch.
        """
        limit = _max_pins()
        if len(self._bindings) <= limit:
            return
        for bucket_key in list(self._bindings):
            if len(self._bindings) <= limit:
                return
            if self._is_losable(bucket_key):
                self._forget(bucket_key)
        while len(self._bindings) > limit * 4:
            oldest = next(iter(self._bindings), None)
            if oldest is None:
                return
            self._forget(oldest)

    def _trim_views(self, keep: set) -> None:
        """Bring the entries back inside their count, their age and the retained ceiling.

        Oldest first, and never a view a session is bound to: an eviction that changed the bytes a
        running viewer is served is the fault this registry exists to prevent.  So a process whose
        views are all bound keeps what it holds and lets ``claim`` refuse the next decision instead.
        ``keep`` is the entry the caller just decided: making room by forgetting it would undo the
        verdict this publish exists to record.
        """
        limit = _max_file_views()
        ttl = 6 * 3600.0
        now = time.monotonic()
        pinned = self._bound_views_locked() | set(keep)
        while len(self._views) > limit or self._retained > _MAX_RETAINED_BYTES or any(
                v.state != "pending" and now - v.decided_at > ttl for v in self._views.values()):
            for file_id, view in list(self._views.items()):
                if id(view) in pinned:
                    continue
                expired = view.state != "pending" and now - view.decided_at > ttl
                if not (expired or len(self._views) > limit
                        or self._retained > _MAX_RETAINED_BYTES):
                    continue
                self._drop_view_locked(file_id)
                break
            else:
                break


_REGISTRY = _Registry()


def view_stats() -> dict:
    return _REGISTRY.stats()


def reset_state(*, durable: bool = False) -> None:
    """Test seam: forget every in-memory decision, binding and cached layout import.

    ``durable=True`` also clears the configured durable binding ledger; production never calls it, while
    a plain call simulates a process restart (RAM lost, persisted session bindings survive).
    """
    _REGISTRY.clear()
    _builder_state["tried"] = False
    _builder_state["builder"] = None
    if durable:
        try:
            binding_store.clear()
        except binding_store.BindingStoreError as exc:
            _LOGGER.warning("durable MP4 view binding clear failed: %s", exc)


def file_identity(*, ref: str, file_key: str, total: int) -> tuple:
    return (ref, file_key, int(total))


def bound_digest(*, ref: str, file_key: str, total: int,
                 session_id: Optional[str]) -> Optional[str]:
    """The view digest this session must be served under, for response headers. None = original."""
    if not session_id or not view_enabled() or not ref or not file_key or int(total) <= 0:
        return None
    return _REGISTRY.bound_digest(file_identity(ref=ref, file_key=file_key, total=int(total)),
                                 _pin_key(session_id, ref=ref, file_key=file_key, total=int(total)))


# Opening of every validator that names view bytes.  A client can only return what it was given, so
# this string is the sole public witness of which byte order a client is holding.
VIEW_ETAG_PREFIX = '"v38-'


def session_etag(*, ref: str, total: Any, session_id: Optional[str]) -> Optional[str]:
    """The ETag of the view this session is bound to, or None when none may be advertised.

    The HTTP layer asks while writing response headers, so this reads the registry only: it never
    starts or waits for a decision, and a file served as stored keeps the headers it always had.
    """
    if not session_id or not ref or not view_enabled():
        return None
    digest = _REGISTRY.session_digest(session_id=session_id, ref=ref,
                                      total=_positive_total(total))
    return f'{VIEW_ETAG_PREFIX}{digest}"' if digest else None


def names_view_validator(raw: Any) -> bool:
    """Whether a presented validator could name view bytes at all -- a prefix test, no ledger read."""
    text = str(raw or "").strip()
    return text.startswith(VIEW_ETAG_PREFIX) or text.startswith(VIEW_ETAG_PREFIX[1:])


def _validator_digest(raw: Any) -> Optional[str]:
    """The digest a view validator carries, or None when the token is not one.

    Both spellings are accepted: the quoted form this module writes, and the bare one an intermediary may
    have folded the quotes out of.  Dropping the witness there would be the whole point of the header.
    """
    text = str(raw or "").strip()
    for prefix in (VIEW_ETAG_PREFIX, VIEW_ETAG_PREFIX[1:]):
        if text.startswith(prefix):
            return text[len(prefix):].strip('"').strip() or None
    return None


def confirms_view_validator(*, ref: str, total: Any, session_id: Optional[str],
                            validator: Any) -> bool:
    """Whether this session was really served the view bytes ``validator`` names.

    The rollback question.  With the switch off this module binds no new view, but a player that got view
    bytes while it was on keeps returning their validator, and only the durable ledger still knows it
    issued them.  So this asks past the flag: the digest every binding of this ``(session, ref, total)``
    agrees on, the same one ``session_etag`` would have advertised, against the token presented.

    ``False`` answers for anything it cannot vouch for, an unreadable ledger included.  A token nobody can
    account for is not evidence that anyone holds view bytes, and treating it as such would tax an
    ordinary seek with a whole-file transfer -- the trade the representation review already refused (B1).
    """
    digest = _validator_digest(validator)
    if not digest or not session_id or not ref:
        return False
    return _REGISTRY.session_digest(session_id=session_id, ref=ref,
                                    total=_positive_total(total)) == digest


def _pin_key(session_id: str, *, ref: str, file_key: str, total: int) -> tuple:
    """One viewer's bucket for one file, named by the stable session that asked for it.

    There is no bucket for an anonymous viewer: a read that names no session is never bound, so it is
    never served a view (ttl38).
    """
    return (session_id, ref, file_key, int(total))


def _ledger_ids(bucket_key: tuple) -> tuple[str, str]:
    """The hashed (scope, file) pair a bucket key is remembered under in the durable ledger."""
    session_id, ref, file_key, total = bucket_key
    return (binding_store.scope_key(session_id, ref, int(total)),
            binding_store.file_key_hash(ref, file_key, int(total)))


def _variant_key(bucket_key: tuple) -> tuple:
    """What an HTTP handler can see about a bucket: who is watching, which ref, of what length."""
    return (bucket_key[0], bucket_key[1], bucket_key[3])


def _file_identity_of(bucket_key: tuple) -> tuple:
    return (bucket_key[1], bucket_key[2], bucket_key[3])


# --------------------------------------------------------------------------- provider seam


def _context() -> tuple[Optional[str], Optional[str], Optional[str]]:
    try:
        from common import transfer_priority
    except Exception:  # pragma: no cover - import surface is stable
        return None, None, None
    session = getattr(transfer_priority, "current_playback_session_id", lambda: None)()
    role = getattr(transfer_priority, "current_transfer_role", lambda: None)()
    device = getattr(transfer_priority, "current_playback_device_id", lambda: None)()
    return ((str(session) if session else None), (str(role) if role else None),
            (str(device) if device else None))


TRANSPORT_OFF = "off"
TRANSPORT_IDENTITY = "identity"
TRANSPORT_VIEW = "view"

#: The answers the qualification gate gives, in the order it gives them.  An aggregate tally, so an
#: operator can tell *why* a read was served the stored file without turning the switch on to guess.
VIEW_QUALIFY_OUTCOMES = ("role", "no-session", "no-total", "no-file-id", "probe", "qualifies")

#: Every reason this module can name for a qualified read: it stayed on stored bytes, or it left
#: the path with no bytes at all.  The tally books only these names: a head read that died with a
#: sentence of free text (``tail_view`` quotes a window length in its own abort messages) is booked
#: as ``other``, so no identifier or byte count can ride into a log line through a counter.
VIEW_RAW_REASONS = frozenset({
    # Chosen before the file was judged: this viewer is already bound, or has no way to read a head.
    "pinned-identity", "no-blocks", "probe", "registry-full", "pending-abandoned", "veto",
    "pending-other", "pin-refused", "select-exception",
    # The read qualified and left the path with no bytes of either kind: the fail-closed ledger could
    # not reproduce this viewer's binding, the reader went away while the decision was in flight, or the
    # decision itself faulted.  All three are booked by :func:`select_view` / :func:`transport_choice`,
    # and none of them is a stored answer.
    "binding-error", "cancelled", "window-exception", "decision-exception",
    # The decision itself.  ``declined`` stands in for a stored verdict whose reason was never set.
    "declined", "no-layout-module", "no-block-size", "build-busy",
    # What the head read learned, or failed to learn.
    "head-over-request", "head-unavailable", "head-beyond-eof", "head-over-budget", "head-shape",
    "layout-error", "layout-none", "head-length-drift", "layout-invalid",
    # The tail adapter's own refusals (``playback_view_tail``).
    "tail-busy", "tail-error", "tail-refused", "tail-read", "tail-budget", "tail-timeout",
    "tail-aborted", "tail-loop-closed", "tail-unverified", "tail-head-drift",
    "other",
})


def _positive_total(total: Any) -> int:
    try:
        value = int(total)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _book_qualify(outcome: str) -> None:
    """Tally one qualification class.  A broken tally costs a number, never a response."""
    try:
        from resolver.transfer_metrics import get_transfer_metrics

        get_transfer_metrics().note_mp4_view(outcome)
    except Exception:  # pragma: no cover - telemetry cannot fail a read
        _LOGGER.debug("mp4 view qualification tally unavailable", exc_info=True)


def _book_raw(reason: str, *, fail_closed: bool = False) -> None:
    """Tally why one read stayed on stored bytes.

    ``fail_closed`` reads raise instead of serving stored bytes, so they book nothing here: the read
    left the path with no bytes of either kind, which is ``binding-error`` for
    :func:`select_view` and :func:`transport_choice` to book, not a fallback to count.
    """
    if fail_closed or not reason:
        return
    try:
        from resolver.transfer_metrics import get_transfer_metrics

        get_transfer_metrics().note_mp4_view_raw(
            reason if reason in VIEW_RAW_REASONS else "other")
    except Exception:  # pragma: no cover - telemetry cannot fail a read
        _LOGGER.debug("mp4 view fallback tally unavailable", exc_info=True)


def _book_cohort(reason: str) -> None:
    """Tally one view71 cohort decision on its own metric, never the canary's.

    A broken tally costs a number, never a response; the reason is clamped to the gate's fixed
    vocabulary so a fault cannot widen a log line with free text.
    """
    if not reason:
        return
    try:
        from resolver.transfer_metrics import get_transfer_metrics

        get_transfer_metrics().note_mp4_view_cohort(
            reason if reason in cohort.COHORT_REASONS else "bad-data")
    except Exception:  # pragma: no cover - telemetry cannot fail a read
        _LOGGER.debug("mp4 view cohort tally unavailable", exc_info=True)


def _cohort_allows_new(session_id: Optional[str]) -> bool:
    """Whether the view71 cohort lets THIS session *begin* a view right now.

    The trusted paired-device id is read from the same request context the auth layer filled
    (:func:`_context`), never from a client header, so a viewer this module cannot attribute to a paired
    device is treated exactly like absent data and refused.

    Inert unless a cohort document is present: an unconfigured install (reason ``off``) answers True and
    books nothing, so the transport decision is exactly the one that shipped before this module and the
    master ``MP4_VIEW_ENABLED`` gate alone governs.  When a cohort is configured the gate is asked by the
    trusted paired-device id, a slot is durably granted on approval (so the fixed deadline and hard cap
    hold across a restart, independent of any worker), and every answer is booked to :func:`_book_cohort`.
    """
    _session, _role, device_id = _context()
    try:
        allowed, reason = cohort.grant_new_session(device_id, session_id)
    except Exception:  # pragma: no cover - the gate must fail closed, never raise into a read
        _LOGGER.debug("mp4 view cohort gate unavailable", exc_info=True)
        _book_cohort("bad-data")
        return False
    if reason == "off":
        return True
    _book_cohort(reason)
    return allowed


def _fresh_view_transport(session_id: str, pin_key: tuple) -> str:
    """Start a view for a session that has none yet, or pin it to the stored file if the cohort refuses.

    This is the *only* place the view71 cohort can turn a would-be view into stored bytes, and it is
    reached solely where a brand-new binding would begin -- never for a session already bound -- so a
    seance under way keeps the byte order it was served and representations are never mixed.  A refusal
    pins ``identity`` (a benign, already-canary-known stored outcome) and books it, so the canary tally
    stays coherent while the cohort's own reason rides the separate ``mp4_view.cohort`` metric.
    """
    if _cohort_allows_new(session_id):
        return TRANSPORT_VIEW
    _REGISTRY.pin(pin_key, _IDENTITY)
    _book_raw("pinned-identity")
    return TRANSPORT_IDENTITY


def _stored_reason(view: Optional[FileView], *, blocks: bool = True) -> str:
    """The tally name for a read served stored bytes while a record of this file is at hand.

    A ``none`` record carries its own verdict; a pending one is either this session's own vetoed or
    abandoned wait, or a decision another session owns; and a caller without block machinery cannot
    read a head at all, which is a fact about the caller rather than the file.
    """
    if view is None:
        return "pending-abandoned"
    if view.state == "none":
        return view.reason or "declined"
    if not blocks:
        return "no-blocks"
    return "veto" if view.veto else "pending-other"


def _binding_keys(*, ref: str, file_key: str, total: Any,
                  offset: int) -> Optional[tuple]:
    """``(session_id, file_id, pin_key, total)``, or None when a view can never serve this read.

    Only a playback read of an identified file with a known length is a candidate.  Everything else
    — a probe role, a background scan, a session the caller never named, a file whose size the
    document does not state — is answered ``None`` and nothing is remembered about it, so the
    transport those reads use is exactly the one that shipped in 0.8.37.

    The trusted paired-device identifier a view71 cohort scopes by is *not* part of this tuple: it is
    read straight from the request context (:func:`_cohort_allows_new`) at the one point that would
    start a new binding, so widening the binding keys a dozen tests unpack was never necessary.

    The switch is read first and nothing is booked when it is off: with the mechanism off this module
    learns nothing about a read either, so the tally reports an absent measurement rather than a zero
    (see ``TransferMetrics.mp4_view_record``).  With it on, the reason a read was refused is booked.
    """
    if not view_enabled():
        return None
    session_id, role, _device = _context()
    total_int = _positive_total(total)
    if role != "playback":
        _book_qualify("role")
        return None
    if not session_id:
        _book_qualify("no-session")
        return None
    if not total_int:
        _book_qualify("no-total")
        return None
    if not ref or not file_key or int(offset or 0) < 0:
        _book_qualify("no-file-id")
        return None
    return (session_id, file_identity(ref=ref, file_key=file_key, total=total_int),
            _pin_key(session_id, ref=ref, file_key=file_key, total=total_int), total_int)


def transport_choice(*, ref: str, file_key: str, total: Any, offset: int,
                     length: Optional[int], blocks: bool = True) -> str:
    """Which transport the provider should take for this read, binding the session when it must.

    ``off`` — this module stays out of the way entirely: no pin, no machinery, same bytes.
    ``identity`` — the session is about to be served the stored file and is pinned to it for as long
    as it lives, so a decision for the same file afterwards cannot swap its view mid-playback.
    ``view`` — build the block machinery and call :func:`select_view`, which returns either the
    reordered representation or, having pinned the session to ``identity``, the stored file.

    ``blocks`` says whether the caller has block machinery to read a head with (the provider's
    parallel streaming).  Without it no decision may *start*, but a session already inside a view
    continues there: abandoning it would splice two representations into one playback.

    Cheap and synchronous: an env lookup, a context read, registry lookups.  Never decides, never
    allocates.  It does read the durable binding ledger, which is disk I/O: a caller on an event loop
    runs it through :func:`asyncio.to_thread` (:mod:`resolver.providers.telegram`).
    """
    keys = _binding_keys(ref=ref, file_key=file_key, total=total, offset=offset)
    if keys is None:
        # Only a viewer that names itself qualifies for a view (ttl38).  A read without a stable session
        # id — an older web client, a seek whose header was dropped, any non-playback role, an
        # unidentified file — is the stored file, permanently, and nothing is remembered about it, so it
        # is exactly what 0.8.37 served.  An unbound reader can never be handed view bytes, so there is
        # no second representation to splice into its playback.
        return TRANSPORT_OFF
    session_id, file_id, pin_key, total_int = keys
    window = _window(offset, length, total_int)
    qualified = _booked_as_qualified(offset, length, total_int)
    _book_qualify("qualifies" if qualified else "probe")
    try:
        return _bound_transport(session_id, file_id, pin_key, window=window, blocks=blocks)
    except ViewBindingError:
        # The read qualified and the ledger refused to say what this session was bound to, so no bytes
        # of either kind go out.  Booking nothing would leave the qualify entry standing alone, which the
        # canary can only read as a served view.
        if qualified:
            _book_raw("binding-error")
        raise
    except Exception:
        # The same debt for a fault the fail-closed path does not name (see :func:`select_view`).
        if qualified:
            _book_raw("decision-exception")
        raise


def _bound_transport(session_id: str, file_id: tuple, pin_key: tuple, *, window: int,
                     blocks: bool) -> str:
    """The transport for a qualified read, reading and writing the binding ledger as it goes.

    The view71 cohort gate is consulted only where the read would *start* a new view, never for a
    session already bound (the two early returns above), so an ongoing seance is never moved between
    representations by a cohort edit; the trusted device it scopes by is read from the request context.
    """
    entry = _REGISTRY.pinned(pin_key, fail_closed=True)
    if entry == _IDENTITY:
        _book_raw("pinned-identity")
        return TRANSPORT_IDENTITY
    if isinstance(entry, BoundView) or (isinstance(entry, FileView) and entry.state == "layout"):
        return TRANSPORT_VIEW
    view = entry if isinstance(entry, FileView) else _REGISTRY.view(file_id)
    if view is not None:
        if _bound_view_is_viewable(view, session_id) and (blocks or view.state == "layout"):
            return _fresh_view_transport(session_id, pin_key)
        # Stored bytes are about to be delivered, so the session is bound here: a decision that
        # settles later must not change what this viewer is already watching.
        raw_reason = _stored_reason(view, blocks=blocks)
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw(raw_reason)
        return TRANSPORT_IDENTITY
    if not blocks:
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw("no-blocks")
        return TRANSPORT_IDENTITY
    if window > SMALL_PROBE_BYTES:
        # A seek into a file this process holds nothing about is not evidence that the viewer started in
        # the stored order: it may be the reconnection of a stream whose view was lost to a restart or an
        # eviction (gate38r B2).  Guessing stored there would splice two byte orders into one playback, so
        # the read judges the file the way an opening read does and both processes answer the same way for
        # the same bytes.  Bounded by the same head budget and paid once per file, off the payload entirely.
        return _fresh_view_transport(session_id, pin_key)
    # A probe is answered from the stored file without judging anything: bind the session now so no later
    # decision changes what it is watching.
    _REGISTRY.pin(pin_key, _IDENTITY)
    _book_raw("probe")
    return TRANSPORT_IDENTITY


def _bound_view_is_viewable(view: FileView, session_id: str) -> bool:
    """Whether a session with a known view of this file can still be served from it."""
    if view.state == "layout":
        return True
    # A pending decision may only be waited out by the session that owns it — anyone else is bound to
    # the stored file rather than delayed by a decision that is not theirs.  An abandoned claim (the
    # read failed, so nothing was learned about the file) has no owner and may be taken over.
    return view.state == "pending" and view.claimant in (None, session_id)


def _window(offset: int, length: Optional[int], total: int) -> int:
    end = total if length is None else min(total, int(offset) + int(length))
    return max(0, end - int(offset))


def _booked_as_qualified(offset: int, length: Optional[int], total: int) -> bool:
    """Whether ``transport_choice`` booked this read on the ``qualifies`` side of the tally.

    A small window is booked as ``probe`` and the canary sets probes aside on both sides of the tally, yet
    a probe still rides an existing binding into :func:`select_view` -- a session that was served view
    bytes keeps them for its next seek whatever its length.  Booking an unserved read for such a probe
    would bill it against a ``qualifies`` that never happened.
    """
    return _window(offset, length, int(total)) > SMALL_PROBE_BYTES


class ViewBindingError(RuntimeError):
    """A durable view binding could not be reproduced; serving stored bytes would splice orders."""


async def _stream_recovered_binding(entry: BoundView, *, session_id: str, file_id: tuple,
                                    pin_key: tuple, ref: str, file_key: str, offset: int,
                                    length: Optional[int], total: int,
                                    fetch: Callable[[int, int], Awaitable[bytes]], manager: Any,
                                    stream_kwargs: Optional[dict],
                                    booked: bool = False) -> AsyncIterator[bytes]:
    """Bytes for a session the ledger already bound to a view: rebuilt, re-bound, then streamed.

    Every failure here is a :class:`ViewBindingError` rather than a fall-through to stored bytes: this
    viewer was already answered with view bytes, so a stored answer would splice two orders into one
    playback, which is exactly what the durable binding exists to prevent.
    """
    try:
        served = await _recover_bound_view(
            entry.digest, session_id=session_id, file_id=file_id, pin_key=pin_key,
            ref=ref, file_key=file_key, offset=offset, length=length, total=total,
            fetch=fetch, manager=manager, stream_kwargs=stream_kwargs)
    except asyncio.CancelledError:
        raise
    except ViewBindingError:
        raise
    except Exception as exc:
        raise ViewBindingError(
            f"durable view recovery failed for {ref}: {type(exc).__name__}") from exc
    if served is None or served.state != "layout":
        raise ViewBindingError(f"durable view recovery produced no layout for {ref}")
    try:
        pinned = _REGISTRY.pin(pin_key, served)
    except Exception as exc:
        raise ViewBindingError(
            f"durable view binding could not be retained for {ref}: {type(exc).__name__}") from exc
    if not pinned:
        raise ViewBindingError(f"durable view binding could not be retained for {ref}")
    return _stream_view(served, offset=offset, length=length, total=total, fetch=fetch,
                        manager=manager, file_key=file_key, stream_kwargs=stream_kwargs,
                        booked=booked)


async def _stream_decided_binding(entry: Any, *, session_id: str, file_id: tuple, pin_key: tuple,
                                  ref: str, file_key: str, offset: int, length: Optional[int],
                                  total: int, fetch: Callable[[int, int], Awaitable[bytes]],
                                  manager: Any,
                                  stream_kwargs: Optional[dict],
                                  booked: bool = False) -> Optional[AsyncIterator[bytes]]:
    """Bytes for a session with no durable view record yet: decide, bind, then stream, or None.

    ``None`` is the answer whenever the file turns out not to be a view — the source or layout faulted,
    the layout was never proved, or another connection of this session was answered from the stored file
    first and those bytes are the representation this viewer has.
    """
    view = entry if isinstance(entry, FileView) else _REGISTRY.view(file_id)
    try:
        served = await _resolved_view(view, session_id=session_id, file_id=file_id,
                                      pin_key=pin_key, ref=ref, file_key=file_key, offset=offset,
                                      length=length, total=total, fetch=fetch,
                                      manager=manager, stream_kwargs=stream_kwargs)
    except asyncio.CancelledError:
        raise
    except ViewBindingError:
        # A ledger fault or a refused binding is a decision about this viewer's bytes, not a source
        # fault: falling through here would answer the request with stored bytes it may already have
        # received as view bytes (ledger38 A).
        raise
    except Exception as exc:  # a source or layout fault must cost bytes, never the response
        _LOGGER.warning("view selection fell back to stored bytes for %s: %s", ref,
                        type(exc).__name__)
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw("select-exception")
        return None
    if served is None or served.state != "layout":
        # Every answer that got here already booked its own reason on the way to the decision.
        return None
    if _REGISTRY.pinned(pin_key, fail_closed=True) == _IDENTITY:
        # A second connection of this session was answered from the stored file while this one was
        # waiting for the decision: those bytes went out first, so they are the representation.
        _book_raw("pinned-identity")
        return None
    if not _REGISTRY.pin(pin_key, served):
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw("pin-refused")
        return None
    return _stream_view(served, offset=offset, length=length, total=total, fetch=fetch,
                        manager=manager, file_key=file_key, stream_kwargs=stream_kwargs,
                        booked=booked)


async def select_view(*, ref: str, file_key: str, total: int, offset: int,
                      length: Optional[int], fetch: Callable[[int, int], Awaitable[bytes]],
                      manager: Any,
                      stream_kwargs: Optional[dict] = None) -> Optional[AsyncIterator[bytes]]:
    """Bind this request's session to one representation and return its stream, or None for stored.

    ``None`` means "serve the file exactly as 0.8.37 does".  Head blocks read while deciding are
    cached under the stored key, so falling through costs no second provider trip.

    A read that qualified (booked by ``transport_choice``) and then left this function without bytes of
    either kind still has to be accounted for, or the window counts it as a served view.  The ways that
    happens are the fail-closed ledger refusing to reproduce a binding, the reader going away
    mid-decision, and the decision faulting with something this file has no clause for; all three are
    booked here, at the one place that knows the read was qualified.  A probe-sized seek into an
    existing binding is not such a read, and books nothing.
    """
    keys = _binding_keys(ref=ref, file_key=file_key, total=total, offset=offset)
    if keys is None:
        # A read that names no session is served the stored file and leaves no record behind (ttl38): the
        # view representation exists only for a viewer this module can keep consistent across its own
        # requests, and an anonymous one cannot be identified again on the next seek.
        return None
    *_, total_int = keys
    booked = _booked_as_qualified(offset, length, total_int)
    try:
        return await _select_bound_view(keys, ref=ref, file_key=file_key, offset=offset,
                                        length=length, fetch=fetch, manager=manager,
                                        stream_kwargs=stream_kwargs, booked=booked)
    except asyncio.CancelledError:
        if booked:
            _book_raw("cancelled")
        raise
    except ViewBindingError:
        if booked:
            _book_raw("binding-error")
        raise
    except Exception:
        # A fault the fail-closed ledger does not name -- a registry write that died, an unpacking this
        # file has no clause for.  Not ``select-exception`` or ``layout-invalid``, both of which mean
        # "the mechanism faulted and the stored file answered": nothing answers here.  The provider
        # iterates what this returns and has no fallback of its own
        # (``resolver/providers/telegram.py``), so the request went out with no bytes of either
        # representation, and an unbooked qualification reads as a view the viewer watched.
        if booked:
            _book_raw("decision-exception")
        raise


async def _select_bound_view(keys: tuple, *, ref: str, file_key: str, offset: int,
                             length: Optional[int],
                             fetch: Callable[[int, int], Awaitable[bytes]], manager: Any,
                             stream_kwargs: Optional[dict],
                             booked: bool = False) -> Optional[AsyncIterator[bytes]]:
    """The bound half of :func:`select_view`, after the read has qualified.

    The view71 cohort gate already ran in :func:`transport_choice`, the seam the provider acts on, and a
    new view is only ever reached through it; re-checking here would double-book the cohort metric for a
    session the gate already granted.
    """
    session_id, file_id, pin_key, total_int = keys
    entry = _REGISTRY.pinned(pin_key, fail_closed=True)
    if entry == _IDENTITY:
        # Bound to the stored file after ``transport_choice`` said otherwise: another connection of
        # this session was answered from it in between, and those bytes are the representation.
        _book_raw("pinned-identity")
        return None
    offset = int(offset or 0)
    if isinstance(entry, BoundView):
        return await _stream_recovered_binding(
            entry, session_id=session_id, file_id=file_id, pin_key=pin_key, ref=ref,
            file_key=file_key, offset=offset, length=length, total=total_int, fetch=fetch,
            manager=manager, stream_kwargs=stream_kwargs, booked=booked)
    return await _stream_decided_binding(entry, session_id=session_id, file_id=file_id,
                                         pin_key=pin_key, ref=ref, file_key=file_key, offset=offset,
                                         length=length, total=total_int, fetch=fetch,
                                         manager=manager, stream_kwargs=stream_kwargs,
                                         booked=booked)


async def _pending_claim(file_id: tuple, session_id: str, ref: str,
                         view: Optional[FileView]) -> tuple[Optional[FileView], bool]:
    """The view this request has to work on, and whether taking the decision is its own job.

    A pending view whose claimant disappeared while this request waited is claimed again, exactly as the
    first caller did: the durable binding says a layout was proved once, so walking away from the claim
    would be a stall rather than an answer.
    """
    if view is not None and view.state == "pending":
        if view.claimant is None:
            return _REGISTRY.claim(file_id, session_id)
        view = await _await_decision(view)
        if view is None:
            return _REGISTRY.claim(file_id, session_id)
        if view.state != "pending":
            return view, False
        if view.claimant is not None:
            raise ViewBindingError(f"durable view decision is still in flight for {ref}")
        return _REGISTRY.claim(file_id, session_id)
    if view is None or view.state == "pending":
        return _REGISTRY.claim(file_id, session_id)
    return view, False


def _assert_reproduced_layout(view: FileView, expected: str, ref: str) -> None:
    """The layout on hand must be the one the ledger recorded, header and spans included."""
    if view.digest != expected or view.header is None or view.layout is None:
        raise ViewBindingError(f"durable layout digest mismatch for {ref}")


async def _recover_bound_view(expected: str, *, session_id: str, file_id: tuple, pin_key: tuple,
                              ref: str, file_key: str, offset: int, length: Optional[int],
                              total: int, fetch, manager,
                              stream_kwargs: Optional[dict]) -> Optional[FileView]:
    """Rebuild the layout for a durable session binding, bounded in the foreground, and verify it."""
    view, we_claim = await _pending_claim(file_id, session_id, ref, _REGISTRY.view(file_id))
    if view is None:
        return None
    if view.state == "layout":
        _assert_reproduced_layout(view, expected, ref)
        return view
    if view.state != "pending":
        raise ViewBindingError(f"durable view declined for {ref}: {view.reason}")
    if not we_claim:
        return None
    await _decide(view, file_id=file_id, pin_key=pin_key, ref=ref, file_key=file_key,
                  total=total, fetch=fetch, manager=manager,
                  window=_window(offset, length, total), stream_kwargs=stream_kwargs or {},
                  offset=offset, full_budget=True, fail_closed=True)
    if view.state != "layout":
        raise ViewBindingError(f"durable view unavailable for {ref}: {view.reason or view.state}")
    _assert_reproduced_layout(view, expected, ref)
    return view


async def _resolved_view(view: Optional[FileView], *, session_id: str, file_id: tuple,
                         pin_key: tuple, ref: str, file_key: str, offset: int,
                         length: Optional[int], total: int, fetch, manager,
                         stream_kwargs: Optional[dict]) -> Optional[FileView]:
    """The view this read must use, binding the session to the stored file when it cannot."""
    if view is None or (view.state == "pending" and view.claimant is None):
        # Nothing decided this file, and nobody is trying any more: a failed read must not leave a
        # file permanently undecided, so the next qualified read takes the claim over.
        return await _decide_head(session_id=session_id, file_id=file_id, pin_key=pin_key, ref=ref,
                                  file_key=file_key, offset=offset, length=length, total=total,
                                  fetch=fetch, manager=manager, stream_kwargs=stream_kwargs)
    if view.state == "pending" and view.claimant == session_id:
        view = await _wait_or_veto(view)
    if view is not None and view.state == "layout":
        return view
    # Nothing viewable for this read, so stored bytes go out: bind the session before the first byte,
    # whether the decision is somebody else's business or an unresolved wait of our own.
    raw_reason = _stored_reason(view)
    _REGISTRY.pin(pin_key, _IDENTITY)
    _book_raw(raw_reason)
    return None


async def _wait_or_veto(view: FileView) -> Optional[FileView]:
    """Wait this session's own budget for the decision its other connection started, else veto it.

    A reader must not block on a seek, so an unresolved wait stops the race instead: the claimant is
    told to serve the stored file and this reader joins it.  Either way both connections of the
    session end up inside one representation.
    """
    waited = await _await_decision(view)
    if waited is not None and waited.state == "pending":
        waited.veto = True
    return waited


async def _decide_head(*, session_id: str, file_id: tuple, pin_key: tuple, ref: str, file_key: str,
                       offset: int, length: Optional[int], total: int, fetch, manager,
                       stream_kwargs: Optional[dict]) -> Optional[FileView]:
    """The first qualified read of an undecided file: claim it, read its head, publish the result."""
    window = _window(offset, length, total)
    # Only a probe is answered without judging the file, and it is bound to the stored answer so that no
    # later decision moves it.  A seek judges too: the bytes a reconnecting viewer was served before this
    # process knew nothing about the file are unknowable, so the representation has to come from the file
    # itself, where a restart gives the same answer as the process it replaced (gate38r B2).  Only a read
    # that starts inside the head is clamped to its own window below: away from the head the requested
    # bytes can never contain the index, so clamping by them would judge nothing and simply re-open the
    # splice this is meant to close.
    if window <= SMALL_PROBE_BYTES:
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw("probe")
        return None
    view, we_claim = _REGISTRY.claim(file_id, session_id)
    if view is None:
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw("registry-full")
        return None
    # Bound before the first byte: another connection of this session now follows this decision
    # instead of racing it.
    _REGISTRY.pin(pin_key, view)
    if not we_claim:
        return await _resolved_view(view, session_id=session_id, file_id=file_id, pin_key=pin_key,
                                    ref=ref, file_key=file_key, offset=offset, length=length,
                                    total=total, fetch=fetch, manager=manager,
                                    stream_kwargs=stream_kwargs)
    return await _decide(view, file_id=file_id, pin_key=pin_key, ref=ref, file_key=file_key,
                         total=total, fetch=fetch, manager=manager, window=window,
                         stream_kwargs=stream_kwargs or {}, offset=offset)


async def _await_decision(view: FileView) -> Optional[FileView]:
    """Follow this session's own in-flight decision, bounded.  None means the claim was abandoned.

    Polled rather than awaited on an Event so it works under any loop, including the one a test
    happens to be running, and never needs a loop object captured at claim time.
    """
    deadline = time.monotonic() + decide_wait_seconds()
    while True:
        if view.state != "pending":
            return view
        if view.claimant is None:
            return None
        if time.monotonic() >= deadline:
            return view
        await asyncio.sleep(0.02)


async def _resolve_layout(*, builder, buf: bytearray, status: str, payload_start: int,
                          total: int, budget: int, ref: str, file_key: str, fetch, manager,
                          stream_kwargs: dict) -> tuple[str, Any, int, str]:
    """``(outcome, layout, source_start, reason)`` from one head scan.

    ``outcome`` is ``"layout"`` (a layout, or None with a decline reason), ``"inconclusive"`` (the head
    learned nothing about the format — release the claim, do not switch representation) or ``"decline"``
    (the head is definitively not a view — publish stored with the reason).  A ready head is judged by
    this module's builder; a rejected head is the case tjoin38 exists for — an index stored behind the
    payload — so the tail adapter reads it by the declared mdat size, and this module's own verdict is
    kept when the head turns out not to be a tail file after all.
    """
    if status == "ready":
        layout, reason = await _ask_builder(builder, bytes(buf[:payload_start]), total, ref)
        if layout is None and reason == BUILD_BUSY:
            # Nothing was learned about the file: its claim goes back, so a later read can decide it.
            return ("inconclusive", None, 0, "")
        return ("layout", layout, payload_start, reason)
    if status == "rejected":
        # A tail index is head evidence too, so it is read without the viewer's window address: with it,
        # this session's next request supersedes these fetches and the file stays undecided for everybody
        # else -- the same streamqa38 B6 fact ``_read_head_block`` already acts on.
        layout, source_start, reason = await tail_view.tail_layout(
            head=bytes(buf), total=total, budget=budget, fetch=fetch, manager=manager,
            file_key=file_key, stream_kwargs=_head_stream_kwargs(stream_kwargs), ref=ref)
        if layout is None and reason in _INCONCLUSIVE_TAIL:
            # The bridge could not finish reading, which is a fact about this moment and not about the
            # file: publishing ``none`` would keep a viewable film out of the view for the life of the
            # record, the same error ``BUILD_BUSY`` above is released for.
            return ("inconclusive", None, 0, reason)
        if layout is None and not reason:
            reason = "head-shape"
        return ("layout", layout, source_start, reason)
    if status in _INCONCLUSIVE_HEAD:
        return ("inconclusive", None, 0, status)
    return ("decline", None, 0, status)


async def _decide(view: FileView, *, file_id: tuple, pin_key: tuple, ref: str, file_key: str,
                  total: int, fetch: Callable[[int, int], Awaitable[bytes]], manager: Any,
                  window: int, stream_kwargs: dict, offset: int = 0,
                  full_budget: bool = False, fail_closed: bool = False) -> Optional[FileView]:
    """Read the head through the ordinary block mechanism and ask the layout module about it.

    Either the file is published as a view, or it is published as ``none`` with a reason so nobody
    parses the same head again, or nothing was learned and the claim is released for another read to
    take over.  The last case must still bind *this* session to the stored file: it is about to be
    served stored bytes, and a later decision for the same file may not switch it underneath.

    ``budget`` separates the ways a read can be too small for an index.  A read that starts inside the
    head is charged to its own window, because those bytes are being delivered anyway and a bounded
    start must leave the file decidable rather than prefetch what nobody asked for.  A read away from
    the head, and a foreground recovery of a durable binding, are charged to the operator's configured
    head budget: their window can never contain the index at any size, so clamping by it would judge
    nothing and answer a reconnecting viewer from stored bytes -- gate38r B2, the splice this record
    exists to prevent.  Either way one head is read per file per process, never more than the budget,
    and the blocks land in the ordinary cache.
    """
    builder = _layout_builder()
    block = int(getattr(manager, "block_size", 0) or 0)
    configured = prefix_budget_bytes()
    budget = configured if (full_budget or int(offset or 0) > 0) else min(configured, window)
    if builder is None or block <= 0:
        reason = "no-layout-module" if builder is None else "no-block-size"
        _decline(file_id, view, reason)
        _book_raw(reason, fail_closed=fail_closed)
        return None
    buf = bytearray()
    try:
        status, payload_start = await _head_prefix(
            buf, manager=manager, file_key=file_key, total=total, fetch=fetch,
            stream_kwargs=stream_kwargs, budget=budget, ceiling=configured)
        outcome, layout, source_start, reason = await _resolve_layout(
            builder=builder, buf=buf, status=status, payload_start=payload_start, total=total,
            budget=budget, ref=ref, file_key=file_key, fetch=fetch, manager=manager,
            stream_kwargs=stream_kwargs)
        if outcome == "inconclusive":
            if fail_closed:
                _REGISTRY.release(file_id, view)
                return None
            _inconclusive(file_id, view, pin_key)
            # An inconclusive read that named nothing was deferred by the build ceiling: the only
            # inconclusive answer with no name of its own, the head refusals all carry their status.
            _book_raw(reason or BUILD_BUSY)
            return None
        if outcome != "layout" or layout is None:
            _decline(file_id, view, reason)
            _book_raw(reason, fail_closed=fail_closed)
            return None
        proof, reason = await _proof(layout, total, budget, ref, source_start)
        if proof is None:
            _decline(file_id, view, reason)
            _book_raw(reason, fail_closed=fail_closed)
            return None
        digest, runs = proof
    except asyncio.CancelledError:
        _REGISTRY.release(file_id, view)
        raise
    except Exception as exc:
        _LOGGER.info("layout head read failed for %s: %s", ref, type(exc).__name__)
        _REGISTRY.release(file_id, view)
        raise
    # Either a connection of this very session gave up waiting, or an earlier read of it was already
    # answered from the stored file, so this claimant keeps its own session on the bytes it is already
    # delivering.  That is a fact about one viewer's stall, not about the file: declining here would
    # publish a file-wide "stored" verdict and deny the proved view to every other viewer until this
    # entry aged out.  The binding is written first so no further connection of that session can slip
    # into the view between the two statements.
    keep_stored = view.veto or _REGISTRY.pinned(pin_key, fail_closed=True) == _IDENTITY
    if keep_stored and fail_closed:
        _REGISTRY.publish(file_id, view, state="layout", digest=digest, layout=layout,
                          header=layout.header, spans=runs)
        raise ViewBindingError(f"durable view claim conflicted with stored bytes for {ref}")
    if keep_stored:
        _REGISTRY.pin(pin_key, _IDENTITY)
        _book_raw("veto" if view.veto else "pinned-identity")
    _REGISTRY.publish(file_id, view, state="layout", digest=digest, layout=layout,
                      header=layout.header, spans=runs)
    return None if keep_stored else view


def _decline(file_id: tuple, view: FileView, reason: str) -> None:
    """Record that this file is served as stored, with the reason a log can quote."""
    _REGISTRY.publish(file_id, view, state="none", reason=reason)
    return None


#: Head reads that say nothing about the file: the request or the source stopped us, not the format.
#: Tail refusals that say the read did not finish, not that the index is unusable: the decision pool was
#: saturated, the source went away or missed its deadline.  ``tail-refused``, ``tail-budget``,
#: ``tail-error``, ``tail-unverified`` and ``tail-head-drift`` are statements about the file and stay
#: decisive, because re-reading a file that has no usable tail index only spends the budget again.
_INCONCLUSIVE_TAIL = ("tail-busy", "tail-timeout", "tail-loop-closed", "tail-aborted", "tail-read")

_INCONCLUSIVE_HEAD = ("head-over-request", "head-unavailable")


def _inconclusive(file_id: tuple, view: FileView, pin_key: tuple) -> None:
    """Give the claim back, and bind this session to the bytes it is about to be served.

    A bounded first request reads less of the head than the prefix budget allows, so the file stays
    undecided for a later open-ended read; the session that asked must not be allowed to change
    representation underneath it, because stored bytes go out now.
    """
    _REGISTRY.release(file_id, view)
    _REGISTRY.pin(pin_key, _IDENTITY)
    return None


async def _head_prefix(buf: bytearray, *, manager, file_key: str, total: int, fetch,
                       stream_kwargs: dict, budget: int, ceiling: int) -> tuple[str, int]:
    """Pull head blocks until the scan can judge them: ``(status, payload_start)``.

    ``ready`` found the start of the mdat payload and ``rejected`` means no further byte can make this
    head qualify.  The three stop conditions are kept apart because only two of them are evidence
    about the file: ``head-over-budget`` and ``head-beyond-eof`` are, ``head-over-request`` (the
    caller asked for less than the budget) and ``head-unavailable`` (the source fell silent) are not.
    """
    while True:
        status, payload_start = head_plan(bytes(buf), budget)
        if status == "reject":
            return ("rejected", 0)
        if status == "ready":
            return ("ready", payload_start)
        if len(buf) >= min(budget, total):
            if total <= budget:
                return ("head-beyond-eof", 0)
            return ("head-over-request" if budget < ceiling else "head-over-budget", 0)
        if not await _read_head_block(buf, manager=manager, file_key=file_key, total=total,
                                      fetch=fetch, stream_kwargs=stream_kwargs, budget=budget):
            return ("head-unavailable", 0)


async def _build_slot(ref: str) -> bool:
    """Take a build slot, waiting at most ``decide_wait_seconds()`` for one.

    A queue is the cheaper answer by far: a build that waits a moment still decides the file, while a
    refusal sends this viewer to the stored bytes and leaves the file for somebody else to judge.
    Polled rather than awaited on an Event, for the same reason ``_await_decision`` is.
    """
    deadline = time.monotonic() + decide_wait_seconds()
    while True:
        if _build_slots.acquire(blocking=False):
            return True
        if time.monotonic() >= deadline:
            _LOGGER.info("mp4_layout slot wait exhausted for %s", ref)
            return False
        await asyncio.sleep(0.02)


async def _ask_builder(builder: Callable[..., Any], prefix: bytes, total: int,
                       ref: str) -> tuple[Any, str]:
    """``(layout, reason)`` — one of the two is set.  Off the event loop, over untrusted head bytes.

    At most ``MAX_BUILDS`` builds run at once, because a build holds a head and the tables it is
    tiling while neither is a decided view yet: unbudgeted parallel builds of untrusted MP4s would
    cost more than every layout the ceiling already carries.  A caller that finds the slots still
    full after the bounded wait is handed ``BUILD_BUSY``, which says nothing about the file.
    """
    if not await _build_slot(ref):
        _LOGGER.info("mp4_layout build deferred for %s: %d already in flight", ref, MAX_BUILDS)
        return None, BUILD_BUSY
    try:
        layout = await asyncio.to_thread(builder, prefix, total)
    except Exception as exc:
        _LOGGER.info("mp4_layout failed for %s: %s", ref, type(exc).__name__)
        return None, "layout-error"
    finally:
        _build_slots.release()
    if layout is None:
        return None, "layout-none"
    if len(getattr(layout, "header", b"") or b"") != len(prefix):
        # The contract promises a head of exactly the original length, holding the rewritten offset
        # table the player will read.  A layout that moved it would desynchronise every sample
        # offset and shift every payload byte the viewer has already been promised.
        _LOGGER.info("mp4_layout head length mismatch for %s", ref)
        return None, "head-length-drift"
    return layout, ""


async def _proof(layout: Any, total: int, budget: int, ref: str,
                 source_start: Optional[int] = None) -> tuple[Optional[tuple[str, int]], str]:
    """Whole-file span proof off the event loop: ``(digest, runs)`` or the reason it failed."""
    try:
        return await asyncio.to_thread(validate_layout, layout, total, budget,
                                       source_start), ""
    except LayoutRejected as exc:
        _LOGGER.info("mp4_layout rejected for %s: %s", ref, exc)
        return None, "layout-invalid"
    except Exception as exc:  # pragma: no cover - defensive against a foreign layout module
        _LOGGER.info("layout proof failed for %s: %s", ref, type(exc).__name__)
        return None, "layout-error"


def _head_stream_kwargs(stream_kwargs: dict) -> dict:
    """``stream_kwargs`` for a deciding read: the same blocks, without the session's address or claim.

    A head block is evidence about the file, not the window the viewer is watching.  Registered as that
    window, the session's own next request supersedes it: the manager cancels the in-flight fetch, the
    claimant is handed ``CancelledError`` instead of a verdict, and the file stays undecided for everybody
    else (streamqa38 B6 -- one viewer's giving up may not un-decide the file).

    It also may not be taken for the viewer moving.  Without ``track_position`` the deciding read lands
    at block 0 (or at the tail) of a key another reader is streaming from block 4000, and the manager
    re-anchors that key's sample series there: the viewer's proven position is gone, its next plan is
    the unproven one, and bytes measured at two ends of a file are one series (buf65 P2).
    """
    kwargs = {key: value for key, value in stream_kwargs.items() if key != "playback_session_id"}
    kwargs["track_position"] = False
    return kwargs


async def _read_head_block(buf: bytearray, *, manager, file_key: str, total: int,
                           fetch: Callable[[int, int], Awaitable[bytes]],
                           stream_kwargs: dict, budget: int) -> bool:
    """Append one head block, read under the stored key so the viewer's own next read hits cache.

    The block is clamped to the head budget, which is itself clamped to the caller's window: deciding
    never pulls bytes the request did not ask for.
    """
    start = len(buf)
    if start >= total or start >= budget:
        return False
    length = min(int(manager.block_size), total - start, budget - start)
    got = 0
    stream = manager.stream(file_key, start, length, total, fetch,
                            **_head_stream_kwargs(stream_kwargs))
    try:
        async for chunk in stream:
            buf.extend(chunk)
            got += len(chunk)
    finally:
        await _aclose(stream)
    return got > 0


async def _aclose(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except Exception:
            _LOGGER.debug("Ignored exception closing a head stream", exc_info=True)


# --------------------------------------------------------------------------- virtual window


def _stream_view(view: FileView, *, offset: int, length: Optional[int], total: int, fetch,
                 manager, file_key: str, stream_kwargs: Optional[dict],
                 booked: bool = False):
    return _virtual_window(view, offset=offset, length=length, total=total, fetch=fetch,
                           manager=manager, file_key=file_key,
                           stream_kwargs=dict(stream_kwargs or {}), booked=booked)


async def _virtual_window(view: FileView, *, offset: int, length: Optional[int], total: int,
                          fetch, manager, file_key: str, stream_kwargs: dict,
                          booked: bool = False):
    """Serve ``[offset, offset+length)`` of the transformed file, head first, then payload runs.

    ``booked`` says this read was tallied as qualified on the way in.  The answer is lazy, so the
    qualification and the bytes are decided milliseconds apart by a *reader*: a client that
    disconnects, a source that throws, or a span that comes back short all leave this generator
    before it emitted anything, and :func:`select_view` -- which returned successfully -- has no way
    to know.  The canary computes ``viewed = qualifies - stayed - unserved``, so a qualified read that
    served no byte of either representation was otherwise counted as a view delivered.  The first piece
    handed over clears the debt; anything that ends the window before that books it.

    Two exits, and only two.  A reader that goes away is a cancelled read -- closing the generator
    cannot happen while a pull is in flight (it raises ``RuntimeError`` before the body is reached), so
    the disconnect always arrives as :exc:`asyncio.CancelledError`, never as ``GeneratorExit``.  A
    window nobody ever pulled cannot be booked from here at all, because its body never ran; every
    caller in this tree hands the generator straight to an ``async for``.
    """
    pieces = _window_pieces(view, offset=offset, length=length, total=total, fetch=fetch,
                            manager=manager, file_key=file_key, stream_kwargs=stream_kwargs)
    try:
        async for piece in pieces:
            booked = False
            yield piece
    except asyncio.CancelledError:
        if booked:
            _book_raw("cancelled")
        raise
    except Exception:
        # A source or layout fault inside the window.  Not ``select-exception``, which names a fault
        # the selection *recovered* from by serving stored bytes: nothing here recovers, because the
        # caller hands this generator straight to the response (resolver/providers/telegram.py) and
        # an exception from it ends the request with no bytes of either kind.
        if booked:
            _book_raw("window-exception")
        raise
    finally:
        await _aclose(pieces)


async def _window_pieces(view: FileView, *, offset: int, length: Optional[int], total: int,
                         fetch, manager, file_key: str, stream_kwargs: dict):
    """The bytes of one window: the stored head it overlaps, then the assembled payload runs."""
    head_len = view.head_len
    end = total if length is None else min(total, offset + int(length))
    if offset >= end:
        return
    if offset < head_len:
        take = min(end, head_len)
        piece = view.header[offset:take]
        if piece:
            yield piece
        offset = take
    if offset >= end:
        return
    assemble = _assembler(header=view.header, head_len=head_len, total=total,
                          layout=view.layout, fetch=fetch)
    stream = manager.stream(view.virtual_key(file_key), offset, end - offset, total, assemble,
                            **stream_kwargs)
    try:
        async for chunk in stream:
            yield chunk
    finally:
        await _aclose(stream)


def _assembler(*, header: bytes, head_len: int, total: int, layout: Any,
               fetch: Callable[[int, int], Awaitable[bytes]]):
    """Turn one virtual block into a handful of provider reads: never one read per sample, gap-free.

    The spans of a block arrive in presentation order, so consecutive pieces come from far apart in
    the file.  They are therefore planned by *physical* address: overlapping or nearby extents are
    joined into one read and sliced back apart, which is what keeps a seek cheap.
    """

    async def _assemble(virtual_offset: int, virtual_length: int) -> bytes:
        begin = int(virtual_offset)
        finish = min(begin + int(virtual_length), total)
        out = bytearray()
        if begin < head_len:
            out.extend(header[begin:min(finish, head_len)])
            begin = head_len
        if finish <= begin:
            return bytes(out)
        spans = _spans(layout, begin, finish, total=total)
        out.extend(await _gather(spans, fetch=fetch, needed=finish - begin))
        return bytes(out)

    return _assemble


async def _gather(spans: list[tuple[int, int]], *,
                  fetch: Callable[[int, int], Awaitable[bytes]], needed: int) -> bytes:
    """Read the physical extents behind ``spans`` and return them in virtual order."""
    runs = _physical_runs(spans)
    buffers = []
    fetched = 0
    for off, count in runs:
        data = await fetch(off, count)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise LayoutRejected("span read type")
        if len(data) != count:
            raise LayoutRejected("span read length")
        fetched += count
        buffers.append((off, bytes(data)))
    out = bytearray()
    starts = [off for off, _ in runs]
    for off, count in spans:
        out.extend(_slice(buffers, starts, off, count))
    if len(out) != needed:
        raise LayoutRejected("span coverage")
    return bytes(out)


def _slice(buffers: list[tuple[int, bytes]], starts: list[int], off: int, count: int) -> bytes:
    """``count`` bytes at physical ``off``, taken out of whichever joined read covers it."""
    index = bisect.bisect_right(starts, off) - 1
    if index < 0:
        raise LayoutRejected("span outside read")
    base, data = buffers[index]
    begin = off - base
    if begin < 0 or begin + count > len(data):
        raise LayoutRejected("span outside read")
    return data[begin:begin + count]


def _physical_runs(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Physical reads that serve these spans: joined where they nearly touch and cheaply so.

    Two bounds, because a gap between sorted spans is by construction bytes nobody asked for.  Under
    ``_MERGE_GAP`` a hole is worth filling; past it the jump is real.  And a hole only gets filled
    while it stays inside the payload it unlocks, since the track this block serves can also be the
    scattered one — chunks a full ``_MERGE_GAP`` apart with a kilobyte of use between them, where
    joining every gap turns one block into thirty times its own bytes.
    """
    runs: list[list[int]] = []
    for off, count in sorted(spans):
        if runs:
            prev = runs[-1]
            gap = off - (prev[0] + prev[1])
            if gap <= min(_MERGE_GAP, prev[2]) and off + count <= prev[0] + _MAX_RUN_BYTES:
                prev[1] = max(prev[0] + prev[1], off + count) - prev[0]
                prev[2] += count
                continue
        runs.append([off, count, count])
    return [(off, length) for off, length, _useful in runs]


def _spans(layout: Any, start: int, end: int, *, total: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    virtual_cursor = start
    for item in layout.iter_spans(start, end):
        off, count = _span_item(item, total)
        if virtual_cursor + count > end:
            raise LayoutRejected("span overrun")
        virtual_cursor += count
        spans.append((off, count))
    if virtual_cursor != end:
        raise LayoutRejected("span gap")
    return spans
