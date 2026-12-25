"""Judge whether an earlier video result independently confirms a cover-image match.

The cover scan (``sface-covers-2512``) says only: "the face in this one cover frame is
close to this performer's gallery". This layer answers the next question: does an
*already measured* video result say the same thing, from moments that are genuinely
separate from that cover?

Nothing here touches the database, the filesystem or a model: the caller passes in what
it read, and every rule below is a rule about evidence, not about I/O. The module never
invents a number - a metric that was not measured stays ``None`` and moves the film into
a "cannot compare" bucket instead of a verdict.

Independence is refused, on purpose, for:

* covers whose origin is undocumented (``unknown``) or known to be frame-derived
  (``generated_frame``, ``scene_poster``): a video frame cannot be proven to be a
  different sample from such a cover;
* frames that repeat one another, or a single moment in total - ``auto`` needs
  ``minimum_support_frames`` moments at least ``minimum_frame_gap_seconds`` apart, and
  relaxing that here would fabricate support;
* frame bytes that are the cover, or that already live in the reference gallery;
* anything whose canonical performer identity is missing, inactive, ambiguous, or
  confusable through a recorded lookalike group.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

# --- verdict categories -----------------------------------------------------------
# Two families, kept apart so a reviewer never reads "we could not look" as "the
# measurements disagree".
VERDICT_COMPARE = "compared"
VERDICT_NO_BASE = "no_video_result"
VERDICT_NO_TIMING = "no_timing_data"
VERDICT_NO_MATERIAL = "video_material_absent"
VERDICT_NOT_INDEPENDENT = "not_independent"
VERDICT_NOT_COMPARABLE = "non_comparable"
VERDICT_WITHDRAWN = "out_of_scope_cast"

# --- sub-verdicts inside VERDICT_COMPARE -----------------------------------------
OUTCOME_AGREEMENT = "independent_agreement"
OUTCOME_CONTRADICTION = "independent_contradiction"
OUTCOME_NEGATIVE = "independent_negative_divergence"

# --- reasons ---------------------------------------------------------------------
REASON_NO_ANALYSIS = "no_analysis_recorded"
REASON_ANALYSIS_INCOMPLETE = "analysis_incomplete"
REASON_NO_TIMESTAMP = "no_frame_timestamp_recorded"
REASON_PROVENANCE_UNKNOWN = "cover_origin_undocumented"
REASON_COVER_DERIVED_FROM_FRAME = "cover_is_a_film_frame"
REASON_FRAME_IS_COVER = "frame_bytes_are_the_cover"
REASON_FRAME_IN_GALLERY = "frame_bytes_are_a_gallery_reference"
REASON_SINGLE_MOMENT = "fewer_than_two_separated_moments"
REASON_SUPPORT_UNBACKED = "recorded_support_not_backed_by_frame_counters"
REASON_FRAMES_NOT_RETAINED = "no_frame_crop_survived"
REASON_CROP_NOT_STORED = "no_crop_recorded_for_the_decision"
REASON_FRAME_AT_ZERO = "frame_timestamp_is_the_cover_sentinel"
CAVEAT_SAMPLE_THINNER = "retained_crops_show_fewer_moments_than_recorded"
CAVEAT_REPEATED_BYTES = "retained_crops_repeat_the_same_frame_bytes"
REASON_MODEL_MISMATCH = "model_version_differs"
REASON_MODEL_UNKNOWN = "model_version_undeclared"
REASON_THRESHOLDS_MISSING = "decision_thresholds_not_recorded"
REASON_THRESHOLDS_MOVED = "decision_thresholds_differ_from_current"
REASON_IDENTITY_MISSING = "video_result_names_nobody"
REASON_IDENTITY_UNRESOLVED = "performer_id_not_in_catalog"
REASON_IDENTITY_INACTIVE = "performer_id_deactivated"
REASON_IDENTITY_AMBIGUOUS = "performer_id_maps_to_several_canonical_rows"
REASON_IDENTITY_LINKED = "performer_ids_linked_by_a_recorded_name_alias"
REASON_LOOKALIKE_PAIR = "candidate_and_video_id_are_a_known_lookalike_pair"
REASON_INTEGRITY_CONFLICT = "recorded_support_below_measured_moments"
REASON_CAST = "film_already_has_cast"

POSITIVE_LEVELS = ("candidate", "auto")
FRAME_DERIVED_SOURCES = ("generated_frame", "scene_poster")
UNDINGABLE_SOURCES = ("unknown", "")
COVER_TIMESTAMP_SENTINEL = 0.0
FLOAT_EPSILON = 1e-6


@dataclass(frozen=True)
class Thresholds:
    """The operating point, taken from an existing source and never defaulted here.

    ``declared`` is False when neither the live production module nor the scan artifact
    supplied the numbers; then no film can be judged comparable.
    """

    threshold: float | None = None
    margin: float | None = None
    minimum_support_frames: int | None = None
    minimum_frame_gap_seconds: float | None = None
    declared: bool = False
    source: str = "none"

    @property
    def usable(self) -> bool:
        return bool(self.declared) and all(
            value is not None
            for value in (self.threshold, self.margin, self.minimum_support_frames,
                          self.minimum_frame_gap_seconds)
        )


@dataclass(frozen=True)
class Canonical:
    """Outcome of resolving one technical performer id against the catalog."""

    state: str  # resolved | inactive | ambiguous | unqualified | missing
    canonical_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.state == "resolved" and self.canonical_id is not None


@dataclass(frozen=True)
class CoverSide:
    """One row of the cover scan, plus what the catalog says about its candidate."""

    video_id: str
    image_ref: str
    artwork_source: str
    model_version: str
    level: str
    reason: str
    performer_id: str | None
    score: float | None
    margin: float | None
    support: int
    films_sharing_image: int
    independent_evidence: int
    is_evidence_owner: bool
    in_lookalike_group: bool
    canonical: Canonical | None = None


@dataclass(frozen=True)
class FrameRecord:
    """One stored video frame (crop) that a video result was based on."""

    timestamp_seconds: float | None = None
    image_sha256: str | None = None
    gallery_reference: bool = False


@dataclass(frozen=True)
class VideoSide:
    """Everything already measured about this film on the video side."""

    registered: bool = False
    local_file: bool = False
    frames_retained: bool = False
    job_states: tuple[str, ...] = ()
    analyzed: bool = False
    level: str | None = None
    reason: str | None = None
    model_version: str | None = None
    threshold: float | None = None
    required_margin: float | None = None
    performer_id: str | None = None
    score: float | None = None
    score_margin: float | None = None
    support: int | None = None
    frames_in: int | None = None
    faces_usable: int | None = None
    frames: tuple[FrameRecord, ...] = ()
    canonical: Canonical | None = None
    alias_linked_to_cover: bool = False
    lookalike_with_cover: bool = False
    cast_present: bool = False


@dataclass(frozen=True)
class Verdict:
    category: str
    outcome: str | None
    reasons: tuple[str, ...]
    moments: int | None
    separated_moments: int | None
    support_recorded: int | None
    independent: bool
    comparable: bool


def resolve_canonical(performer_id: str | None, catalog_active: Sequence[str],
                      catalog_all: Sequence[str],
                      alias_targets: Mapping[str, Sequence[str]] | None = None) -> Canonical:
    """Map a technical performer id onto exactly one active catalog row.

    ``alias_targets`` holds, per id, the canonical ids a recorded merge or alias points
    it at: anything other than the id itself means the identity is not unambiguous, and
    nothing here guesses which row was meant.
    """
    if not performer_id:
        return Canonical("missing")
    if performer_id in set(catalog_active):
        targets = set((alias_targets or {}).get(performer_id, ()))
        if targets and targets != {performer_id}:
            return Canonical("ambiguous", performer_id)
        return Canonical("resolved", performer_id)
    if performer_id in set(catalog_all):
        return Canonical("inactive")
    return Canonical("unqualified")


def distinct_moments(timestamps: Sequence[float], gap: float) -> int:
    """Count stamps at least ``gap`` seconds apart - the production support rule.

    Same walk as ``common.performer_gallery_matching._distinct_moments``: sort, then
    only count a stamp that is ``gap`` away from the last counted one, so frames taken
    back to back are one moment rather than several.
    """
    if gap <= 0:
        return len(timestamps)
    moments = 0
    last: float | None = None
    for timestamp in sorted(timestamps):
        if last is None or timestamp - last >= gap:
            moments += 1
            last = timestamp
    return moments


def frame_moments(frames: Sequence[FrameRecord], gap: float) -> tuple[int, int, bool]:
    """(distinct frame bytes, separated moments, duplicate bytes seen)."""
    stamps: list[float] = []
    digests: set[str] = set()
    repeated = False
    for frame in frames:
        if frame.image_sha256:
            if frame.image_sha256 in digests:
                repeated = True
                continue
            digests.add(frame.image_sha256)
        if frame.timestamp_seconds is not None:
            stamps.append(float(frame.timestamp_seconds))
    return len(digests), distinct_moments(stamps, gap), repeated


def _source_reason(cover: CoverSide) -> str | None:
    source = (cover.artwork_source or "").strip().lower()
    if source in UNDINGABLE_SOURCES:
        return REASON_PROVENANCE_UNKNOWN
    if source in FRAME_DERIVED_SOURCES:
        return REASON_COVER_DERIVED_FROM_FRAME
    return None


def _moment_reasons(video: VideoSide, thresholds: Thresholds, recorded: int, distinct: int,
                    separated: int) -> tuple[list[str], list[str]]:
    """(denials, caveats) about whether the film really shows several moments.

    ``support`` from the production decision is the existing metric and gates the
    count; the retained crops can confirm it, and the frame counters have to back it
    up. Repeated bytes are the trap this refuses: the same image seeked twice is one
    moment, and a crop that cannot be told apart from the cover is no crop at all.
    """
    denials: list[str] = []
    caveats: list[str] = []
    required = int(thresholds.minimum_support_frames) if thresholds.usable else 1
    if not video.frames:
        denials.append(REASON_FRAMES_NOT_RETAINED if not video.frames_retained
                       else REASON_CROP_NOT_STORED)
        caveats.append(REASON_NO_TIMESTAMP)
    if recorded < required:
        denials.append(REASON_SINGLE_MOMENT)
    elif len(video.frames) > 1 and distinct < required and separated < required:
        # Several crops that cannot be told apart is one moment; a lone exemplar crop is
        # only a thinner sample than the recorded support, because that is all production
        # stores per job.
        denials.append(REASON_SINGLE_MOMENT)
    if video.frames and (video.frames_in is None or video.faces_usable is None
                         or video.frames_in < recorded or video.faces_usable < recorded):
        denials.append(REASON_SUPPORT_UNBACKED)
    if separated < recorded:
        caveats.append(CAVEAT_SAMPLE_THINNER)
    if distinct < len(video.frames):
        caveats.append(CAVEAT_REPEATED_BYTES)
    return denials, caveats


def _independence_reasons(cover: CoverSide, video: VideoSide) -> list[str]:
    denials: list[str] = []
    source_reason = _source_reason(cover)
    if source_reason:
        denials.append(source_reason)
    if any(frame.gallery_reference for frame in video.frames):
        denials.append(REASON_FRAME_IN_GALLERY)
    if any(frame.image_sha256 and cover.image_ref and frame.image_sha256.startswith(cover.image_ref)
           for frame in video.frames):
        denials.append(REASON_FRAME_IS_COVER)
    if any(frame.timestamp_seconds == COVER_TIMESTAMP_SENTINEL for frame in video.frames):
        denials.append(REASON_FRAME_AT_ZERO)
    return denials


def _identity_reasons(cover: CoverSide, video: VideoSide) -> list[str]:
    if video.level not in POSITIVE_LEVELS:
        return []  # a non-match names nobody on purpose; there is no identity to resolve
    if video.canonical is None or not video.canonical.ok:
        state = getattr(video.canonical, "state", "missing")
        return [{
            "missing": REASON_IDENTITY_MISSING,
            "unqualified": REASON_IDENTITY_UNRESOLVED,
            "inactive": REASON_IDENTITY_INACTIVE,
            "ambiguous": REASON_IDENTITY_AMBIGUOUS,
        }.get(state, REASON_IDENTITY_UNRESOLVED)]
    if cover.canonical is None or not cover.canonical.ok:
        # The cover is the thing under test; without its canonical id there is nothing
        # to compare against. A cover-side defect, but it still blocks the comparison.
        return [REASON_IDENTITY_UNRESOLVED]
    if video.lookalike_with_cover:
        return [REASON_LOOKALIKE_PAIR]
    if (video.alias_linked_to_cover
            and video.canonical.canonical_id != cover.canonical.canonical_id):
        return [REASON_IDENTITY_LINKED]
    return []


def _threshold_reasons(cover: CoverSide, video: VideoSide, thresholds: Thresholds) -> list[str]:
    reasons: list[str] = []
    if not thresholds.usable:
        reasons.append(REASON_THRESHOLDS_MISSING)
    if not video.model_version or video.model_version == "unknown":
        reasons.append(REASON_MODEL_UNKNOWN)
    elif video.model_version != cover.model_version:
        reasons.append(REASON_MODEL_MISMATCH)
    if video.threshold is None or video.required_margin is None:
        reasons.append(REASON_THRESHOLDS_MISSING)
    elif thresholds.usable and (
            abs(float(video.threshold) - float(thresholds.threshold)) > FLOAT_EPSILON
            or abs(float(video.required_margin) - float(thresholds.margin)) > FLOAT_EPSILON):
        reasons.append(REASON_THRESHOLDS_MOVED)
    return sorted(set(reasons))


def _blocked(category: str, reasons: Sequence[str], moments: int | None,
             separated: int | None, support: int | None, *, independent: bool = False,
             comparable: bool = False, outcome: str | None = None) -> Verdict:
    return Verdict(category, outcome, tuple(sorted(set(reasons))), moments, separated, support,
                   independent, comparable)


def compare_film(cover: CoverSide, video: VideoSide,
                 thresholds: Thresholds | None = None) -> Verdict:
    """Classify one film: compared with an outcome, or exactly why not.

    The cascade deliberately separates "there was nothing to compare" (missing video,
    no analysis, no moment data) from "there was something but it is not independent"
    and from "independent yet not comparable", so a contradiction count can never be
    inflated by data gaps.
    """
    thresholds = thresholds or Thresholds()
    if video.cast_present:
        return _blocked(VERDICT_WITHDRAWN, [REASON_CAST], None, None, None)
    if not video.registered:
        return _blocked(VERDICT_NO_MATERIAL, [REASON_NO_ANALYSIS], None, None, None)
    if not video.analyzed:
        if not video.local_file and not video.frames_retained:
            return _blocked(VERDICT_NO_MATERIAL, [REASON_NO_ANALYSIS], None, None, None)
        reason = REASON_ANALYSIS_INCOMPLETE if video.job_states else REASON_NO_ANALYSIS
        return _blocked(VERDICT_NO_BASE, [reason], None, None, None)
    if video.support is None:
        return _blocked(VERDICT_NO_TIMING, [REASON_NO_TIMESTAMP], None, None, None)

    gap = float(thresholds.minimum_frame_gap_seconds or 0.0)
    distinct, separated, _repeated = frame_moments(video.frames, gap)
    recorded = int(video.support)
    moments = max(recorded, separated)
    notes: list[str] = []
    if separated > recorded:
        notes.append(REASON_INTEGRITY_CONFLICT)

    moment_denials, moment_caveats = _moment_reasons(video, thresholds, recorded, distinct,
                                                    separated)
    denials = _independence_reasons(cover, video) + moment_denials
    if denials:
        return _blocked(VERDICT_NOT_INDEPENDENT, notes + denials + moment_caveats, moments,
                        separated, recorded)
    blocking = _identity_reasons(cover, video) + _threshold_reasons(cover, video, thresholds)
    if blocking:
        return _blocked(VERDICT_NOT_COMPARABLE, blocking + notes + moment_caveats, moments,
                        separated, recorded, independent=True)
    return _blocked(VERDICT_COMPARE, notes + moment_caveats, moments, separated, recorded,
                    independent=True, comparable=True, outcome=_outcome(cover, video))


def _outcome(cover: CoverSide, video: VideoSide) -> str:
    """The same canonical person, a different one, or a measured non-match."""
    if video.level not in POSITIVE_LEVELS:
        return OUTCOME_NEGATIVE
    cover_id = cover.canonical.canonical_id if cover.canonical else None
    video_id = video.canonical.canonical_id if video.canonical else None
    if cover_id is not None and cover_id == video_id:
        return OUTCOME_AGREEMENT
    return OUTCOME_CONTRADICTION
