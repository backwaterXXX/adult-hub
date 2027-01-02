"""What the adaptive playback reserve is allowed to believe about bitrate and link.

``ParallelTelegramStreamManager`` sizes the read-ahead window of the film being watched from two
numbers: the bitrate the item declares and the delivery rate the transfer path measured.  The
ladder used to consume both unconditionally, and each of them can lie:

* a declared bitrate outside the range any video in this catalogue occupies -- a ``duration`` read
  as milliseconds, a kilobit count carried in a bits-sized field -- makes the headroom ratio
  arithmetic on noise.  Too small and the window is starved down to a single block; too large and
  it is pinned to the ceiling with every worker busy on a file that never needed them;
* the measured rate is one exponential average with no age attached, so a reading taken from a
  session that ended hours ago still sizes the next one, and a process left idle keeps quoting the
  link it saw before it went quiet;
* the average carries no spread either, so a last sample that is several times the running mean --
  a swinging link, a burst, a retry -- is quoted as "fast and stable";
* and the average is anchored at the bytes that were actually delivered, which were delivered at
  the position the viewer was watching *before* the last seek.  A far seek lands on a region nobody
  has fetched from, and the window there is sized from the history of somewhere else: the shallowest
  setting, on the fewest connections, at the one moment the cushion is empty.

Two of those errors cost bytes, one costs the viewer a stall, and the last costs them the first
frame, so this module takes the middle line: an input it cannot believe is answered with the
setting the resolver already ships when nothing was measured at all (``balanced`` for a missing or
swinging rate, the unknown-item plan for an unbeliefable bitrate).  It never invents a fourth
window depth and it never touches a ceiling.

A seek is the one case where the reading is not a lie and is still the wrong number, so the record
carries a position generation alongside the link history: the readings survive the seek as the
estimate of the link, and a fresh series starts at the new place, which is what the window is
allowed to be shrunk or deepened from next time it is refreshed.  The generation is bounded by the
cushion its reader was handed, because a delivery is only evidence for the position it was fetched
at -- blocks still arriving from the place the viewer left, from an idle prewarm of another region
or from the ranges a decided view reads to lay a file out are not measurements of here.  The
entitlement is asked of the reader a plan is being cut for, because one film with two readers has
two positions and one record.

Nothing here reserves, fetches or expires anything: the caller keeps the RAM ceiling, the
reservation budget, the block lifetime and the hysteresis commit, and applies them after the
decision.  Stdlib only, so the policy can be exercised offline without a provider, a database or
a port.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Tuple

#: Bounds the bitrate of a playable item in this catalogue can occupy.  The measured population is
#: p50 2.42 Mbps with a 5.45 Mbps 1080p pair (probe72, ``otherplay`` C/F), and the largest document
#: Telegram will serve (2 GiB) needs 56 Mbps even at a five-minute duration; the ingest telemetry
#: bound is 500 Mbps, so a value above this ceiling describes a unit fault -- a duration read as
#: milliseconds, a kilobit count in a bits-sized field -- rather than a remux.
MIN_PLAUSIBLE_BITRATE_BPS = 200_000
MAX_PLAUSIBLE_BITRATE_BPS = 100_000_000
#: The shipped prior for an item whose bitrate never arrived, kept as the only sizing fallback.
UNKNOWN_BITRATE_BPS = 4_000_000
#: Below this, bytes-per-second stop being a property of the film and become a property of the
#: fault.  Carried over from the released plan, which floors every declared bitrate here before
#: deriving a window, so believing a small bitrate does not silently deepen the arithmetic.
BITRATE_SIZING_FLOOR = 500_000
#: Declared bitrate and sustained delivery may disagree by this much before one of them is noise.
CONTRADICTION_RATIO = 100.0
#: A delivery reading older than this describes a link nobody has fetched on since.  The plan
#: refreshes every fourth block (about 7 s of media at the measured median bitrate), so a window
#: that is actually being filled renews this several times over.
MAX_RATE_AGE_SECONDS = 120.0
#: Last sample against the running mean: further apart than this is a swinging link, not a fast one.
MAX_RATE_SPREAD_RATIO = 3.0
#: Post-seek deliveries needed before the position reading may deepen the window.  The same
#: corroboration :attr:`SampleRecord.corroborated` asks for before a spread is judged: the first
#: block at a new position pays for the connection and the cold region around it, and one such
#: block must not spend the deepest window on every frame-accurate step-back the player takes.
MIN_POSITION_SAMPLES_TO_SIZE = 2
#: Weight of the newest delivery in a re-anchored position series.  Not a new policy number: it is
#: the weight ``ParallelTelegramStreamManager._record_block_rate_locked`` already uses on the
#: per-file average, so the position reading converges no slower than the one it corrects.
POSITION_SAMPLE_WEIGHT = 0.4

# Ladder, unchanged: these are the depths ``compute_stream_buffer_plan`` already advertises.
MIDDLE_SECONDS = 20.0
STABLE_SECONDS = 16.0
FAST_SECONDS = 12.0
LOW_HEADROOM_SECONDS = 36.0
UNSTABLE_SECONDS = 40.0
UNSTABLE_LINK_SIGNAL = 0.8
LOW_HEADROOM_RATIO = 1.6
STABLE_HEADROOM_RATIO = 2.5
FAST_HEADROOM_RATIO = 4.0

#: Reason tags for inputs this module refuses to size from.  ``default`` stays the answer for a
#: bitrate that was simply never declared, so the shipped unknown-item contract is untouched.
BITRATE_DECLARED = "declared"
BITRATE_MISSING = "missing"
BITRATE_IMPLAUSIBLE = "bitrate_implausible"
BITRATE_CONTRADICTED = "bitrate_contradicted"
#: The one answer a link that has not been proven *here* gets, whether it is unproven because its
#: last block disagrees with its mean or because nothing landed since the position moved.
#: Deliberately not a new word: the released reason already means "not entitled to a shallower
#: window", and the advice surface and the pilot tooling name reasons, not causes.
RATE_UNPROVEN = "link_unproven"

RATE_OWN = "own"
RATE_UNINSTRUMENTED = "uninstrumented"
RATE_INHERITED = "inherited"
RATE_NONE = "none"


def _positive_finite(value: object) -> Optional[float]:
    """``float(value)`` when it is a rate a ratio can be taken of, else ``None``.

    Numeric strings are not coerced: a bitrate that arrived as text is a unit fault of its own, and
    silently reading it as a number would put it back into the arithmetic.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        # An int beyond float range cannot describe a bitrate or a link; name it
        # unbelieved instead of raising out of the planner the released plan never left.
        return None
    if not math.isfinite(number) or number <= 0.0:
        return None
    return number


def _spread_ratio(first: Optional[float], second: Optional[float]) -> float:
    """How far apart two readings of the same link are, in whichever direction."""
    a, b = _positive_finite(first), _positive_finite(second)
    if a is None or b is None:
        return 1.0
    return max(a / b, b / a)


@dataclass
class SampleRecord:
    """How much delivery was actually observed, so an average is not mistaken for evidence.

    Written by the transfer path, read by the policy.  ``samples`` is a count of delivered blocks,
    ``last_seen`` and ``last_rate`` are on the caller's monotonic clock.  ``epoch`` counts the
    playback positions those deliveries were spread over: while it is zero the history is one
    position and the ``position_*`` fields stay empty, and after :meth:`reanchor` they describe
    only the blocks delivered since the position moved.

    ``block_index`` is where that generation sits in the file and ``window_blocks`` how far from it
    a delivery may be and still belong to it -- the cushion the reader of this position was handed.
    A block from outside it is a real reading of the link and a false reading of the position, so it
    raises ``samples`` and leaves the position series alone.  That is what keeps a fetch that was
    still running when the viewer sought, an idle prewarm of another region, a second viewer of the
    same film and the byte ranges the MP4 view reads to decide a file from silently re-entitling the
    window the viewer left behind.  ``window_blocks`` of zero means nobody has named a cushion yet:
    every delivery belongs, which is how the record behaved before any position was tracked.

    The series also knows the span it was measured across (``position_block_start`` to
    ``position_block_last``), because entitlement is asked of it by a *reader*, and two readers of one
    film are not one position: :meth:`reaches` is what a plan cut for a block has to satisfy, not
    merely "some blocks landed somewhere since the last seek".
    """

    samples: int = 0
    last_seen: Optional[float] = None
    last_rate_bps: Optional[float] = None
    epoch: int = 0
    position_samples: int = 0
    position_rate_bps: Optional[float] = None
    position_block_start: Optional[int] = None
    position_block_last: Optional[int] = None
    block_index: Optional[int] = None
    window_blocks: int = 0

    def at_position(self, block_index: int) -> bool:
        """Whether bytes delivered at ``block_index`` are bytes for the position being measured."""
        if self.block_index is None or self.window_blocks <= 0:
            return True
        return abs(int(block_index) - self.block_index) <= self.window_blocks

    def reaches(self, block_index: int) -> bool:
        """Whether ``block_index`` is a position this series was measured for.

        The span is the series with the cushion added at each end: a reader marching through the
        region it proved stays entitled, one asking from a thousand blocks away does not, and a
        generation that was never re-anchored has no span to fail.
        """
        if self.epoch == 0 or self.position_block_start is None:
            return True
        reach = max(1, int(self.window_blocks))
        return (self.position_block_start - reach <= int(block_index)
                <= self.position_block_last + reach)

    def note(self, rate_bps: object, now: float, block_index: Optional[int] = None) -> None:
        """Book one delivered block.  A rate that is not a rate is not a sample."""
        rate = _positive_finite(rate_bps)
        if rate is None:
            return
        self.samples += 1
        self.last_rate_bps = rate
        self.last_seen = float(now)
        if block_index is not None and self.at_position(int(block_index)):
            block = int(block_index)
            self.block_index = block
            if self.epoch:
                previous = self.position_rate_bps
                self.position_samples += 1
                self.position_rate_bps = (
                    rate if previous is None
                    else POSITION_SAMPLE_WEIGHT * rate + (1.0 - POSITION_SAMPLE_WEIGHT) * previous
                )
                if self.position_block_start is None:
                    self.position_block_start = self.position_block_last = block
                else:
                    self.position_block_start = min(self.position_block_start, block)
                    self.position_block_last = max(self.position_block_last, block)

    def note_window(self, block_index: int, blocks: int) -> None:
        """Say where the reader of this position now sits, and how far its cushion reaches.

        Booked from the demand side (a reader opening, a plan refresh) rather than from deliveries:
        the position the viewer is watching is what the next seek has to leave, and a shrinking
        window must not strand the blocks its own reader already has in flight.
        """
        if blocks <= 0:
            return
        self.block_index = int(block_index)
        self.window_blocks = int(blocks)

    def reanchor(self, block_index: Optional[int] = None, window_blocks: int = 0) -> int:
        """The watched position moved off the prefetched window: start measuring it again.

        Nothing is forgotten.  The readings above stay what they always were -- an estimate of the
        link -- and stop being permission to *shrink* the window, because the next block has to be
        delivered before anyone knows what this region of the file costs.

        A caller that names the block the reader landed on anchors the new generation there, so the
        deliveries that were already on their way from the place being left stay link readings only.
        Without a named block the anchor is left to the first delivery, and the cushion is unknown
        until the next plan is recorded, which is how a position series is begun.
        """
        self.epoch += 1
        self.position_samples = 0
        self.position_rate_bps = None
        self.position_block_start = None
        self.position_block_last = None
        if block_index is None:
            self.window_blocks = 0
            return self.epoch
        self.note_window(block_index, max(1, int(window_blocks)))
        return self.epoch

    def age_seconds(self, now: float) -> Optional[float]:
        if self.last_seen is None:
            return None
        return max(0.0, float(now) - self.last_seen)

    def is_fresh(self, now: float) -> bool:
        age = self.age_seconds(now)
        return age is not None and age <= MAX_RATE_AGE_SECONDS

    @property
    def corroborated(self) -> bool:
        """Two readings or more, so a spread can be computed at all."""
        return self.samples >= 2

    @property
    def proven_at_position(self) -> bool:
        """Whether enough blocks have landed here for this position to have its own reading.

        One threshold for both uses: the block that must not buy a shallower window on its own
        (:func:`assess_source_evidence`) is not the block that may deepen one either.
        """
        return self.epoch == 0 or self.position_samples >= MIN_POSITION_SAMPLES_TO_SIZE

    def sizing_position_rate_bps(self) -> Optional[float]:
        """The position reading, once enough blocks at this position have delivered it."""
        return _positive_finite(self.position_rate_bps) if self.proven_at_position else None


@dataclass(frozen=True)
class SourceEvidence:
    """The bitrate and the delivery rate the window may be sized from, with their provenance."""

    bitrate_bps: Optional[int]
    bitrate_state: str
    rate_bps: Optional[float]
    rate_state: str
    samples: int
    rate_age_seconds: Optional[float]
    can_relax: bool
    #: Delivery measured at the position being watched, once enough blocks landed there to be a
    #: reading.  Kept apart from ``rate_bps`` because the two answer different questions: what the
    #: link has been doing, and what it is doing here.
    position_rate_bps: Optional[float] = None

    def sizing_bitrate_bps(self) -> int:
        """Bitrate to derive bytes from: the shipped floor over the believed declaration."""
        if self.bitrate_bps is None:
            return UNKNOWN_BITRATE_BPS
        return max(BITRATE_SIZING_FLOOR, int(self.bitrate_bps))

    def untrusted_bitrate_reason(self) -> str:
        """Reason a caller gets when the declaration is not something to size from.

        ``default`` is kept for a bitrate that was simply never declared, so the shipped
        unknown-item answer stays a single word; a rejected one names why.
        """
        return "default" if self.bitrate_state == BITRATE_MISSING else self.bitrate_state

    def headroom(self) -> Optional[float]:
        """Delivery divided by demand, or ``None`` when either side is not believed.

        The pessimistic side of the two readings: bytes delivered before a seek say what the link
        can do, bytes delivered after it say what the viewer is about to be fed, and a window sized
        from the faster of the two is the window that starves.
        """
        rate = _positive_finite(self.rate_bps)
        if rate is None or self.bitrate_bps is None:
            return None
        position = _positive_finite(self.position_rate_bps)
        if position is not None:
            rate = min(rate, position)
        return rate / float(self.sizing_bitrate_bps())


def plausible_bitrate(declared: object) -> Optional[int]:
    """The declared bitrate as an integer, or ``None`` when it cannot describe this catalogue."""
    value = _positive_finite(declared)
    if value is None or not MIN_PLAUSIBLE_BITRATE_BPS <= value <= MAX_PLAUSIBLE_BITRATE_BPS:
        return None
    return int(value)


def _bitrate_state(declared: object, bitrate: Optional[int]) -> str:
    """Which kind of non-declaration this is, so the plan can say why.

    Falsy and non-numeric are the shipped "no bitrate" case -- the released plan sized those from
    the prior through ``bitrate_bps or 4_000_000`` -- while a positive number outside the catalogue
    is a declaration worth naming, because it is the one that starves or pins the window.
    """
    if bitrate is not None:
        return BITRATE_DECLARED
    return BITRATE_IMPLAUSIBLE if _positive_finite(declared) else BITRATE_MISSING


def _qualifying(record: Optional[SampleRecord]) -> Optional[SampleRecord]:
    """The record when it actually booked something, else ``None``.

    A record the transfer path never wrote says nothing about age or spread, and the number next to
    it is the uninstrumented case: believed at face value, exactly as if there were no record.
    """
    return record if (record is not None and record.samples) else None


def _believed_rate(
    own: Optional[float],
    own_record: Optional[SampleRecord],
    process: Optional[float],
    process_record: Optional[SampleRecord],
    now: float,
) -> Tuple[Optional[float], str]:
    """Which reading sizes the window, and whose it is.

    Only a fresh reading of delivered bytes measures the link in use; a stale one falls back to the
    process prior -- the prior is what the cold start of a busy process already uses -- and a prior
    from before the backend went idle leaves nothing, which is the shipped no-signal answer.
    """
    own_record = _qualifying(own_record)
    process_record = _qualifying(process_record)
    if own is not None and (own_record is None or own_record.is_fresh(now)):
        return own, RATE_UNINSTRUMENTED if own_record is None else RATE_OWN
    if process is not None and (process_record is None or process_record.is_fresh(now)):
        return process, RATE_INHERITED
    return None, RATE_NONE


def _contradicts(bitrate: Optional[int], rate: Optional[float], state: str,
                 record: Optional[SampleRecord]) -> bool:
    """Whether delivered bytes and declared demand cannot both describe the same film."""
    return (
        bitrate is not None
        and rate is not None
        and state == RATE_OWN
        and record is not None
        and record.corroborated
        and _spread_ratio(max(BITRATE_SIZING_FLOOR, bitrate), rate) > CONTRADICTION_RATIO
    )


def _swinging(rate: Optional[float], state: str, record: Optional[SampleRecord]) -> bool:
    """Whether the last block is too far from its own mean to call the link settled."""
    return (
        state == RATE_OWN
        and record is not None
        and _spread_ratio(record.last_rate_bps, rate) > MAX_RATE_SPREAD_RATIO
    )


def _proven_at_position(record: Optional[SampleRecord], asking_block: Optional[int] = None) -> bool:
    """Whether the film has a reading taken where the viewer now is.

    Asked of the item's own record whatever reading ended up sizing the window, because the two
    questions are independent: ``which number do I trust for the link`` belongs to
    :func:`_believed_rate`, ``was that number measured here`` belongs to the record.  A record that
    booked nothing says nothing, exactly as in ``_qualifying``, and a caller outside the transfer
    path (no record at all) is judged as it was before.

    ``asking_block`` is the position the plan being cut serves.  Without it the answer is the one
    buf61 shipped -- some blocks landed since the last seek; with it a reader that is not standing
    where those blocks landed is refused too, which is the difference between a position correction
    and a token one on a file two readers are pulling at once.
    """
    if record is None:
        return True
    return record.proven_at_position and (
        asking_block is None or record.reaches(int(asking_block)))


def assess_source_evidence(
    *,
    declared_bitrate_bps: object,
    own_rate_bps: object,
    own_record: Optional[SampleRecord],
    process_rate_bps: object,
    now: float,
    process_record: Optional[SampleRecord] = None,
    asking_block: Optional[int] = None,
) -> SourceEvidence:
    """Decide what the two inputs are worth, before any window is derived from them.

    A rate with no booked sample behind it -- no :class:`SampleRecord`, or one the transfer path
    never wrote -- has no age and no spread to judge.  That is how a caller outside the transfer
    path (a diagnostic, a test double) hands the planner a number it is asking to be believed, and
    it is taken at face value exactly as the released ladder took it.

    A record the transfer path re-anchored at a new position is believed for the link and refused as
    permission to shrink: the shallowest setting is the one the reader that just landed on a cold
    region of the file cannot afford, and it comes back once two blocks have landed there -- the
    same corroboration the reading deepens from, so a single cold block neither buys nor spends.
    The refusal survives the fallback to a process prior, because a pause longer than the reading's
    age does not un-seek the viewer: the region is as unmeasured as it was the moment they sought.
    ``asking_block`` names the reader the answer is being cut for, so a series proven by the bytes
    another reader is drinking does not entitle this one either.
    """
    bitrate = plausible_bitrate(declared_bitrate_bps)
    state = _bitrate_state(declared_bitrate_bps, bitrate)
    rate, rate_state = _believed_rate(
        _positive_finite(own_rate_bps), own_record,
        _positive_finite(process_rate_bps), process_record, now,
    )
    if _contradicts(bitrate, rate, rate_state, own_record):
        # Two orders of magnitude apart over several blocks: one of the two is a unit fault.  The
        # declared bitrate is the cheaper thing to doubt, so the item is answered as one whose
        # bitrate never arrived rather than sized -- in either direction -- from the ratio.
        bitrate, state = None, BITRATE_CONTRADICTED

    booked = own_record if rate_state == RATE_OWN else None
    # Shrinking the window is the only claim that needs more than a plausible bitrate: another
    # film's download, a stale reading or a swinging one may all keep the depth, none may buy it.
    # A reading taken before the last seek is the same kind of claim as those three -- it may keep
    # the depth the position it measured earned, it may not buy a shallower one here.
    return SourceEvidence(
        bitrate_bps=bitrate,
        bitrate_state=state,
        rate_bps=rate,
        rate_state=rate_state,
        samples=booked.samples if booked else 0,
        rate_age_seconds=booked.age_seconds(now) if booked else None,
        position_rate_bps=booked.sizing_position_rate_bps() if booked is not None else None,
        can_relax=(
            rate is not None and bitrate is not None
            and not _swinging(rate, rate_state, own_record)
            and _proven_at_position(_qualifying(own_record), asking_block)
        ),
    )


@dataclass(frozen=True)
class WindowTarget:
    """Seconds and workers the evidence supports; the caller still clamps them to its ceiling."""

    buffer_seconds: float
    stream_workers: int
    reason: str


def reserve_window(
    evidence: SourceEvidence,
    *,
    instability: float,
    workers: int,
) -> WindowTarget:
    """The shipped ladder, with the depth gates on unbelieved inputs.

    Kept as a free function of :class:`SourceEvidence` so the whole policy is testable without a
    manager, a provider or a clock it does not own.
    """
    if instability >= UNSTABLE_LINK_SIGNAL:
        # Provider failures are their own evidence and the most expensive kind: deepest window.
        return WindowTarget(UNSTABLE_SECONDS, workers, "unstable_link")
    headroom = evidence.headroom()
    if headroom is None:
        # Nothing believable to take a ratio of: the middle setting the resolver already ships.
        return WindowTarget(MIDDLE_SECONDS, workers, "balanced")
    if headroom < LOW_HEADROOM_RATIO:
        return WindowTarget(LOW_HEADROOM_SECONDS, workers, "low_headroom")
    return _relaxed_window(evidence, headroom=headroom, instability=instability, workers=workers)


def _relaxed_window(
    evidence: SourceEvidence,
    *,
    headroom: float,
    instability: float,
    workers: int,
) -> WindowTarget:
    """Shallower than the middle setting, which only a believed reading may ask for."""
    if instability >= 0.4 or headroom < STABLE_HEADROOM_RATIO:
        return WindowTarget(MIDDLE_SECONDS, workers, "balanced")
    if not evidence.can_relax:
        return WindowTarget(MIDDLE_SECONDS, workers, RATE_UNPROVEN)
    if headroom >= FAST_HEADROOM_RATIO and instability < 0.2:
        return WindowTarget(FAST_SECONDS, min(workers, 1), "fast_stable_link")
    return WindowTarget(STABLE_SECONDS, min(workers, 2), "stable_link")
