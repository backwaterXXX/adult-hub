"""Shadow biometric decision support for the pHash worker.

Detection runs inside the isolated ``phash_subprocess_entry`` child process
right after Stage 5 extracts ML frames, and only compact observations cross the
process boundary via JSON.  The parent ``phash_worker`` loads reference
galleries read-only, runs ``common.performer_gallery_matching.decide()``, and
logs the sanitized decision.

The phase is called "shadow" because it changes nothing about a film: no cast
entry is created, edited or removed.  It does write one row per attempt to
``video_face_decisions`` (migration 0036) - level, reason, the performer id the
decision was about, score, margin, support, frame counters and the thresholds
used, plus a ``skipped:<reason>`` row when the analysis never ran, so the table
carries its own denominator.  Face embeddings, images and URLs are never
stored; observations live only in the child process and in the JSON that
crosses the boundary for the duration of one job.  Rows are kept until an
operator deletes them and cascade away with the task that measured the film - a
pHash job or a face-only analysis row - and they never fail the job that produced
them. Which task a job id belongs to is asked of ``common.face_job_identity``, so a
ledger row can only ever hang off a job this database holds.

The same claim is mirrored into the shared proposal queue (``video_proposals``,
migration 0042) so Stage 6 can read one queue instead of four; the panel keeps
reading ``video_cast_proposals`` until then, and a failed mirror never costs the
decision it copied.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import time
from typing import Any, Callable

from common import db
from common import transfer_priority
from common.face_run_attribution import new_run_token, normalize_run_token
from common.image_utils import face_crop_jpeg
from common.performer_gallery_matching import (
    NO_RESULT,
    FrameObservation,
    MatchSettings,
    decide,
    score_frames,
)
from common.performer_gallery_index import decision_inputs
from common.phash_schedule_face import UNKNOWN_MODE, VALID_AUTO_MODES
from common.video_cast_proposals import upsert_proposal
from common.video_face_decisions import FaceDecisionRecord, record_decision
from common.video_face_evidence import (
    LEDGER_ABSENT,
    certify_moments,
    load_moment_ledger,
    store_moments,
)
from common.video_face_observations import (
    FrameInput,
    observe_frames,
    observe_frames_multiface,
    read_frame,
)

LOGGER = logging.getLogger("resolver.face_shadow")

# Gallery inputs are read once per window: the lookalike exclusions come from the
# stored catalog audit (migration 0037), so a reload is a couple of queries rather
# than a quadratic comparison between every pair of galleries.
GALLERY_CACHE_SECONDS = 600.0
_GALLERY_CACHE: dict[str, Any] = {"inputs": None, "loaded_at": 0.0, "model_version": ""}

# Detection shares its process with the pHash run, so it gets a wall-clock budget:
# when the models are slow or wedged, the remaining frames are dropped and the
# pHash still returns. 0 disables the budget.
DEFAULT_DETECTION_BUDGET_SECONDS = 60.0


def face_shadow_enabled() -> bool:
    """Return True only when ``PHASH_FACE_SHADOW_ENABLED`` is explicitly true."""
    return os.getenv("PHASH_FACE_SHADOW_ENABLED", "false").strip().lower() == "true"


def detection_budget_seconds() -> float:
    """How long detection may run inside one pHash job (0 means no limit)."""
    raw = os.getenv("PHASH_FACE_SHADOW_TIMEOUT_SECONDS")
    if raw is None:
        return DEFAULT_DETECTION_BUDGET_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DETECTION_BUDGET_SECONDS
    if value <= 0:
        return 0.0
    return min(value, 600.0)


# A crop travels to the parent process once per decision; anything larger than
# this is not a face crop and is dropped instead of shipped.
MAX_EVIDENCE_CROP_BYTES = 64 * 1024

# A viewer that appears mid-film stops the frame pass; the attempt reports this
# reason instead of a decision built on the frames it managed to see.
PLAYBACK_DEFERRED_REASON = "playback_deferred"


def playback_cut_short(payload: dict[str, Any] | None) -> bool:
    """True when an active viewer ended the frame pass before its last frame."""
    frames = (payload or {}).get("frames") or {}
    try:
        return int(frames.get("frames_skipped_cancelled") or 0) > 0
    except (TypeError, ValueError):
        return False


def collect_shadow_observations(
    frames: list[dict[str, Any]],
    detector: Any,
    *,
    settings: MatchSettings | None = None,
    deadline: float | None = None,
    cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run face detection on Stage 5 frames and return JSON-safe observations.

    Each observation also carries the cropped face the detector compared, so the
    person reviewing the decision can see it. The frames themselves are deleted
    with the job directory, so this is the only moment the picture exists.

    When the multiface SHADOW flag is on, the *same* detection pass additionally
    yields every usable face per frame under ``payload["multiface"]`` - counters
    and embeddings only, never a crop - so the all-faces view costs no second
    download, decode or detection run. With the flag off this function returns
    exactly what it always did.

    ``cancel`` (when given) is asked before every frame and stops the pass when it
    answers True; the frames it dropped are counted, so the caller can tell a film
    it never looked at from a film with no faces in it.
    """
    from common.face_multiface_shadow import multiface_limits, multiface_shadow_enabled

    inputs: list[FrameInput] = []
    for frame in frames:
        data = read_frame(str(frame.get("path", "")))
        if data is None:
            continue
        inputs.append(FrameInput(timestamp=float(frame.get("timestamp", 0.0)), image_bytes=data))

    multiface_enabled = multiface_shadow_enabled()
    if multiface_enabled:
        per_frame, per_video = multiface_limits()
        scan = observe_frames_multiface(
            inputs, detector, settings=settings, deadline=deadline, cancel=cancel,
            max_faces_per_frame=per_frame, max_faces_total=per_video)
        observations = scan.legacy
    else:
        scan = None
        observations = observe_frames(
            inputs, detector, settings=settings, deadline=deadline, cancel=cancel)

    by_stamp = {round(float(item.timestamp), 3): item.image_bytes for item in inputs}
    payloads = []
    for item in observations.observations:
        payload = {
            "timestamp": item.timestamp,
            "embedding": list(item.embedding),
            "detector_score": item.detector_score,
            "box_min_side": item.box_min_side,
        }
        source = by_stamp.get(round(float(item.timestamp), 3))
        crop = face_crop_jpeg(source, item.box_xywh) if source and item.box_xywh else None
        if crop and len(crop) <= MAX_EVIDENCE_CROP_BYTES:
            payload["crop_base64"] = base64.b64encode(crop).decode("ascii")
        payloads.append(payload)
    result: dict[str, Any] = {
        "status": "ok",
        "frames": observations.summary(),
        "observations": payloads,
    }
    if scan is not None:
        # The all-faces pass counts the frames a viewer cut short on its own side;
        # the shared view has to carry the number or the deferral would be invisible.
        result["frames"]["frames_skipped_cancelled"] = scan.frames_skipped_cancelled
        counters = scan.frame_counters()
        # The legacy ambiguous-frame counter, folded in so the multiface ledger
        # can contrast "frames skipped as ambiguous" with true multi-face frames.
        counters["legacy_frames_multiple_faces"] = scan.legacy.frames_multiple_faces
        result["multiface"] = {
            "counters": counters,
            "faces": [
                {"timestamp": item.timestamp, "frame_index": item.frame_index,
                 "face_index": item.face_index, "embedding": list(item.embedding),
                 "detector_score": item.detector_score, "box_min_side": item.box_min_side}
                for item in scan.faces
            ],
        }
    return result


def make_shadow_callback(
    *,
    detector_factory: Callable[[], Any] | None = None,
    settings: MatchSettings | None = None,
    video_id: str = "",
    budget_seconds: float | None = None,
    cancel: Callable[[], bool] | None = None,
) -> tuple[Callable[[list[dict[str, Any]]], None] | None, dict[str, Any]]:
    """Build a Stage 5 callback for child-side face detection, or skip safely.

    ``cancel`` defaults to the shared playback ledger: detection is background work
    and a viewer owns the machine, so the pass stops at the next frame instead of
    finishing the film on the CPU the player is streaming to.
    """
    gate = transfer_priority.playback_active if cancel is None else cancel
    try:
        if detector_factory is None:
            from resolver.biometric_faces import FaceExtractor

            detector = FaceExtractor()
        else:
            detector = detector_factory()
    except Exception as exc:
        return None, {"status": "skipped", "reason": type(exc).__name__}

    state: dict[str, Any] = {
        "status": "skipped",
        "reason": "no_frames_extracted",
        "video_id": str(video_id),
        "model_version": str(getattr(detector, "model_version", "unknown")),
    }

    def _callback(frames: list[dict[str, Any]]) -> None:
        identity = {"video_id": state["video_id"], "model_version": state["model_version"]}
        try:
            # The budget belongs to the detection step, not to the download in
            # front of it: a callback built before a two-minute fetch must still
            # have its whole budget when the frames finally arrive, or a slow
            # video would silently analyse nothing.
            budget = detection_budget_seconds() if budget_seconds is None else float(budget_seconds)
            deadline = time.monotonic() + budget if budget > 0 else None
            state.clear()
            state.update(collect_shadow_observations(
                frames, detector, settings=settings, deadline=deadline, cancel=gate))
            if playback_cut_short(state):
                # Half a film is not an answer about the film: the attempt says what
                # stopped it, so a viewer never shows up as a video without faces.
                state["status"] = "skipped"
                state["reason"] = PLAYBACK_DEFERRED_REASON
        except Exception as exc:
            state.clear()
            state.update({"status": "skipped", "reason": type(exc).__name__})
        state.update(identity)

    return _callback, state


def _supporting_observation(shadow_payload: dict[str, Any],
                            summary: dict[str, Any],
                            galleries: dict[str, tuple[float, ...]] | None = None
                            ) -> dict[str, Any] | None:
    """The observation behind the score, or None.

    The decision already chose the moment it was made on, so that timestamp picks
    the picture. A video usually holds several people and the largest face in a
    frame is often not the performer being claimed: showing it produced evidence
    portraits that had nothing to do with the match. When the timestamp is absent,
    the observation that scores highest against the claimed performer is used, and
    only then the largest face.
    """
    candidates = [item for item in shadow_payload.get("observations") or []
                  if isinstance(item, dict) and item.get("crop_base64")]
    if not candidates:
        return None
    moment = summary.get("timestamp")
    if moment is not None:
        nearest = min(candidates,
                      key=lambda item: abs(float(item.get("timestamp") or 0.0) - float(moment)))
        if abs(float(nearest.get("timestamp") or 0.0) - float(moment)) <= 0.5:
            return nearest
    performer_id = summary.get("performer_id")
    gallery = None if galleries is None or not performer_id else galleries.get(str(performer_id))
    if gallery:
        def closeness(item: dict[str, Any]) -> float:
            embedding = item.get("embedding") or []
            return sum(float(a) * float(b) for a, b in zip(embedding, gallery))
        return max(candidates, key=closeness)
    return max(candidates, key=lambda item: int(item.get("box_min_side") or 0))


def _decoded_crop(source: dict[str, Any]) -> bytes | None:
    payload = source.get("crop_base64")
    if not payload:
        return None
    try:
        return base64.b64decode(str(payload), validate=True)
    except (TypeError, ValueError):
        return None


def _supporting_moments(shadow_payload: dict[str, Any], summary: dict[str, Any],
                        galleries: dict[str, tuple[float, ...]] | None,
                        settings: MatchSettings | None = None
                        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The moments the decision counted, with the one crop it already kept.

    ``decide`` counted support from the frames whose best gallery hit was the
    claimed performer and whose score reached the threshold, so the ledger is
    rebuilt from exactly that set: a different person in the same film is not a
    second moment for this claim, and no timestamp is recorded that the support
    counter would not have counted.

    Data minimisation is the point of the split. Exactly one moment keeps its
    picture - the frame the score came from, which is what the reviewer is shown -
    and every other moment is recorded as its timestamp plus the digest of the crop
    bytes that were already in hand during detection. A second moment therefore
    costs bookkeeping, not a second stored face and not an embedding.
    """
    active = settings or MatchSettings()
    performer_id = str(summary.get("performer_id") or "")
    raw = [item for item in shadow_payload.get("observations") or [] if isinstance(item, dict)]
    by_stamp: dict[float, dict[str, Any]] = {}
    for item in raw:
        try:
            by_stamp.setdefault(round(float(item.get("timestamp")), 3), item)
        except (TypeError, ValueError):
            continue

    supporting = [entry for entry in (score_frames(_reconstruct_observations(raw), galleries, active)
                                      if galleries else [])
                  if str(entry.get("performer_id") or "") == performer_id
                  and float(entry.get("score") or 0.0) >= active.threshold]
    unverified = not supporting
    if unverified:
        # No galleries to check person consistency against - the gallery load can
        # legitimately be empty for a film - so every face the payload kept is
        # offered, and the ledger says the consistency is unverified rather than
        # quietly counting a stranger's frame as a second moment. The size floor is
        # applied here because ``score_frames`` is the code that normally does it.
        supporting = [{"timestamp": stamp, "detector_score": item.get("detector_score")}
                      for stamp, item in by_stamp.items()
                      if int(item.get("box_min_side") or 0) >= active.minimum_face_side]

    items = []
    for entry in supporting:
        stamp = round(float(entry["timestamp"]), 3)
        source = by_stamp.get(stamp) or {}
        crop = _decoded_crop(source)
        items.append({
            "timestamp": stamp,
            "box_min_side": source.get("box_min_side", entry.get("box_min_side")),
            "detector_score": source.get("detector_score", entry.get("detector_score")),
            "image_bytes": crop,
            "image_sha256": None if crop is None else hashlib.sha256(crop).hexdigest(),
        })
    moments = certify_moments(items, gap=active.minimum_frame_gap_seconds)

    # One picture per run: the frame the score came from, chosen by the same rule
    # the review screen has always used.
    chosen = _supporting_observation(shadow_payload, summary, galleries)
    retained = None
    if chosen is not None:
        try:
            retained = round(float(chosen.get("timestamp")), 3)
        except (TypeError, ValueError):
            retained = None
    for entry in moments["moments"]:
        if entry["timestamp_seconds"] != retained:
            entry["image_bytes"] = None
            entry["crop_available"] = False
    return moments["moments"], {
        "certified": len(moments["moments"]),
        "dropped": moments["dropped"],
        "truncated": moments["truncated"],
        "claimed_support": int(summary.get("support") or 0),
        "person_consistency": "verified" if not unverified else "unverified",
        "retained_moment": retained,
    }


def store_evidence(db_url: str | None, job_id: str, shadow_payload: dict[str, Any],
                   summary: dict[str, Any], *, galleries: dict[str, tuple[float, ...]] | None = None,
                   logger: logging.Logger | None = None,
                   settings: MatchSettings | None = None,
                   run_token: str | None = None) -> bool:
    """Keep the moments behind a named decision; a failure never fails the pHash job.

    A run that certified no independent moment still writes its ledger, so "this
    film was measured and holds one moment" stays readable apart from "nothing was
    ever recorded". The whole ledger lands in one transaction: a job that dies
    halfway leaves the previous run's evidence intact rather than a film whose crop
    was deleted with nothing written in its place.
    """
    log = logger or LOGGER
    performer_id = summary.get("performer_id")
    if summary.get("level") not in PROPOSAL_LEVELS or not performer_id:
        return False
    video = str(shadow_payload.get("video_id") or "").strip()
    if not str(job_id or "").strip() or not video:
        return False
    try:
        moments, ledger = _supporting_moments(shadow_payload, summary, galleries, settings)
    except Exception as exc:
        # Building the ledger reads the payload the detector produced; a malformed
        # observation must cost the evidence, never the job that is already decided.
        log.warning("Face shadow job %s evidence not stored (%s)", job_id, type(exc).__name__)
        return False
    try:
        conn = db.connect(db_url)
    except Exception as exc:
        log.warning("Face shadow job %s evidence not stored (%s)", job_id, type(exc).__name__)
        return False
    try:
        with conn:
            result = store_moments(
                conn, job_id=str(job_id), video_id=video, moments=moments,
                model_version=str(shadow_payload.get("model_version") or "unknown"),
                run_token=run_token,
            )
    except Exception as exc:
        conn.rollback()
        log.warning("Face shadow job %s evidence not stored (%s)", job_id, type(exc).__name__)
        return False
    finally:
        conn.close()
    if ledger["certified"] and ledger["certified"] < ledger["claimed_support"]:
        # The decision counted more moments than the ledger can show. That is an
        # integrity finding about this measurement, and it is reported, not hidden.
        log.warning("Face shadow job %s evidence ledger thin: certified=%d claimed_support=%d"
                    " person_consistency=%s dropped=%s",
                    job_id, ledger["certified"], ledger["claimed_support"],
                    ledger["person_consistency"], ledger["dropped"])
    log.info("Face shadow job %s evidence run=%d moments=%d crops=%d",
             job_id, result["run_number"], result["independent_moment_count"],
             result["crops_retained"])
    return True


def _known_model_version(model_version: Any) -> str | None:
    """The model string when it identifies weights, otherwise no filter."""
    value = str(model_version or "").strip()
    return None if value in {"", "unknown"} else value


def _load_gallery_inputs(conn: Any, model_version: str | None = None
                         ) -> tuple[dict[str, tuple[float, ...]], set[str]]:
    # The model version travels with the observations, so the galleries scored
    # here belong to the same weights; a stale gallery must not be compared with
    # a new embedding even when the vector length matches.
    names, galleries, excluded = decision_inputs(
        conn, model_version=_known_model_version(model_version))
    del names
    return galleries, excluded


def gallery_inputs_cached(
    db_url: str | None,
    *,
    gallery_loader: Callable[[Any], tuple[dict[str, tuple[float, ...]], set[str]]] | None = None,
    model_version: str | None = None,
    now: float | None = None,
) -> tuple[dict[str, tuple[float, ...]], set[str]]:
    """Gallery inputs, reloaded at most once per ``GALLERY_CACHE_SECONDS``."""
    stamp = time.monotonic() if now is None else now
    cached = _GALLERY_CACHE["inputs"]
    if (cached is not None and stamp - float(_GALLERY_CACHE["loaded_at"]) < GALLERY_CACHE_SECONDS
            and _GALLERY_CACHE.get("model_version") == (model_version or "")):
        return cached
    conn = db.connect(db_url)
    try:
        if gallery_loader is None:
            inputs = _load_gallery_inputs(conn, model_version)
        else:
            inputs = gallery_loader(conn)
        conn.rollback()
    finally:
        conn.close()
    _GALLERY_CACHE["inputs"] = inputs
    _GALLERY_CACHE["loaded_at"] = stamp
    _GALLERY_CACHE["model_version"] = model_version or ""
    return inputs


def _reconstruct_observations(raw_observations: list[dict[str, Any]]) -> list[FrameObservation]:
    observations: list[FrameObservation] = []
    for item in raw_observations:
        observations.append(FrameObservation(
            timestamp=float(item["timestamp"]),
            embedding=tuple(float(value) for value in item["embedding"]),
            detector_score=float(item.get("detector_score", 0.0)),
            box_min_side=int(item.get("box_min_side", 0)),
        ))
    return observations


def _format_frames_summary(frames: dict[str, Any]) -> str:
    return (
        f"in={int(frames.get('frames_in', 0))},"
        f"usable={int(frames.get('faces_usable', 0))},"
        f"no_face={int(frames.get('frames_without_face', 0))},"
        f"multi={int(frames.get('frames_multiple_faces', 0))},"
        f"small={int(frames.get('frames_small_face', 0))},"
        f"invalid={int(frames.get('frames_invalid', 0))},"
        f"deadline={int(frames.get('frames_skipped_deadline', 0))}"
    )


def store_decision(db_url: str | None, job_id: str, shadow_payload: dict[str, Any],
                   summary: dict[str, Any], *, settings: MatchSettings | None = None,
                   logger: logging.Logger | None = None,
                   mode: str | None = None,
                   run_token: str | None = None) -> bool:
    """Persist the decision, never failing the pHash job when storage hiccups.

    In SHADOW the row keeps the result - level, reason, score, frame counters - and
    drops the candidate id: a film and a person next to each other in a table is
    the cast record this mode promised not to create.

    ``run_token`` marks the row as this run's. The return value says whether the mark
    went down, and the caller does not have to trust it: ``ledger_state`` asks the
    database the same question afterwards.
    """
    log = logger or LOGGER
    active = settings or MatchSettings()
    video_id = str(shadow_payload.get("video_id") or "").strip()
    if not video_id:
        return False
    resolved = mode if mode is not None else resolve_auto_mode(db_url, log)
    if resolved not in VALID_AUTO_MODES:
        # Not "off": off keeps the candidate on purpose. Without a trustworthy mode
        # this run may not leave anything about the film behind.
        log.warning("Face shadow job %s decision not stored; the mode is %s", job_id, resolved)
        return False
    try:
        record = FaceDecisionRecord.from_decision(
            job_id=job_id,
            video_id=video_id,
            model_version=str(shadow_payload.get("model_version") or "unknown"),
            threshold=active.threshold,
            required_margin=active.margin,
            decision=summary,
            frames=dict(summary.get("frames") or {}),
            include_performer_id=resolved != SHADOW_MODE,
            run_token=run_token,
        )
        conn = db.connect(db_url)
        try:
            stored = record_decision(conn, record)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Face shadow job %s decision not stored (%s)", job_id, type(exc).__name__)
        return False
    return stored


def _mirror_to_shared_queue(conn, log, *, video_id: str, job_id: str, performer_id: str,
                            name: str, summary: dict[str, Any]) -> None:
    """File the same claim in the shared queue, without depending on it.

    The panel still reads ``video_cast_proposals``; this writes the row the shared
    model would serve after Stage 6.2, so the migration can be verified on live
    traffic instead of a replay. A failure here must never cost the decision.
    """
    try:
        from common.proposals import upsert_proposal

        upsert_proposal(
            conn, kind="cast", source="phash", video_id=video_id,
            performer_id=performer_id, source_ref=job_id,
            payload={"performer_name": name, "decision_job_id": job_id},
            evidence={"level": summary.get("level"), "reason": summary.get("reason"),
                      "score": summary.get("score"), "margin": summary.get("margin"),
                      "support": summary.get("support"),
                      "frames": summary.get("frames") or {}},
            confidence=None if summary.get("score") is None else float(summary["score"]),
            claim={"performer_id": performer_id}, actor="phash-shadow",
            exclusive=True,
        )
    except Exception as exc:
        log.debug("Shared queue mirror skipped (%s)", type(exc).__name__)


# A decision that names somebody becomes a row in the shared proposal queue, where
# a reviewer approves or rejects it. Nothing here writes cast: the proposal is a
# claim, and approving it is a separate, human step.
PROPOSAL_LEVELS = ("auto", "candidate")
# A reviewer is asked to confirm a claim, so a claim made from one frame - a face
# seen once, at a filterable score - is not worth their time: every proposal that
# looked wrong on the pilot batch came from a single moment. Two distinct moments,
# the same floor the matcher uses for an automatic assignment.
MINIMUM_PROPOSAL_SUPPORT = 2


def _performer_name(conn: Any, performer_id: str) -> str | None:
    """The catalogue name, in the spelling the merges settled on."""
    from common.performer_alias_names import current_name

    row = conn.execute("SELECT name FROM performer_catalog WHERE id = %s",
                       (performer_id,)).fetchone()
    if row is None:
        return None
    name = str(row[0])
    return current_name(conn, name) if name else name


def _proposal_basis(
    conn, job_id: str, payload_video_id: str, summary: dict[str, Any], *,
    wanted: str | None, log: logging.Logger,
) -> tuple[str, int] | None:
    """The film and the stored moments a claim may rest on, or ``None`` with a log line.

    Every refusal is written down because the reviewer never sees the ones that were
    refused: the night scan filed a proposal with no evidence row behind it precisely
    because nothing between the write and the queue ever asked the question.
    """
    decided = conn.execute(
        "SELECT level, video_id, run_token FROM video_face_decisions WHERE job_id = %s",
        (str(job_id),)).fetchone()
    if decided is None:
        # The claim has no recorded measurement behind it: whatever the log
        # said, nothing in the database says this film was decided on.
        log.warning("Face shadow job %s proposal refused (no stored decision)", job_id)
        return None
    film = str(decided[1])
    row_token = None if decided[2] is None else str(decided[2])
    if wanted is not None and row_token != wanted:
        log.warning("Face shadow job %s proposal refused (decision is run %s,"
                    " not this run)", job_id, row_token or "unattributed")
        return None
    if film != payload_video_id:
        # The payload names a film the recorded decision does not. Whichever of
        # the two is wrong, the reviewer must not be offered a person for a film
        # the measurement was never about.
        log.warning("Face shadow job %s proposal refused (payload film %s is not the"
                    " decided film %s)", job_id, payload_video_id, film)
        return None
    ledger = load_moment_ledger(conn, str(job_id), run_token=wanted)
    stored = int(ledger["independent_moment_count"] or 0)
    if ledger["status"] == LEDGER_ABSENT or stored < 1:
        # Nothing durable to look at: the moments were measured and lost, or the
        # run certified no crop at all. A ledger that says ``zero`` is a measured
        # nothing, and there is no image to put in front of a reviewer.
        log.warning("Face shadow job %s proposal refused (stored moments=%d"
                    " ledger=%s, claimed support=%d)", job_id, stored,
                    ledger["status"], int(summary.get("support") or 0))
        return None
    if ledger["video_id"] and str(ledger["video_id"]) != film:
        log.warning("Face shadow job %s proposal refused (evidence film %s is not the"
                    " decided film %s)", job_id, ledger["video_id"], film)
        return None
    if stored < int(summary.get("support") or 0):
        # The reviewer is told before they open it that the ledger is thinner
        # than the claim: the same frames seen twice certify one moment.
        log.info("Face shadow job %s proposal on a thin ledger (stored=%d"
                 " claimed=%d)", job_id, stored, int(summary.get("support") or 0))
    return film, stored


def record_decision_proposal(db_url: str | None, job_id: str, shadow_payload: dict[str, Any],
                             summary: dict[str, Any], *,
                             run_token: str | None = None,
                             logger: logging.Logger | None = None) -> bool:
    """Offer the named performer to the review queue, never failing the pHash job.

    A reviewer is shown the moments, so a claim only goes on the queue once the ledger
    holds at least one of them and the decision that named the person is a row too; what
    the ledger actually holds travels with the proposal as ``stored_moments``, so a thin
    ledger is visible to the reviewer instead of being quietly dropped. The night scan of
    25.12 filed a proposal with no evidence row behind it because the write that would
    have produced them was refused by a foreign key and nobody looked.

    ``run_token`` says which run's records those have to be. A proposal is a claim about
    the film the *decision* names, so the film is taken from that row rather than from the
    payload the detector handed over: with a token, a decision of another run, a ledger of
    another run, or a payload naming another film each refuse the proposal on its own.
    """
    log = logger or LOGGER
    performer_id = summary.get("performer_id")
    if summary.get("level") not in PROPOSAL_LEVELS or not performer_id:
        return False
    if int(summary.get("support") or 0) < MINIMUM_PROPOSAL_SUPPORT:
        log.info("Face shadow job %s proposal skipped (single moment of support)", job_id)
        return False
    video_id = str(shadow_payload.get("video_id") or "").strip()
    if not video_id:
        return False
    wanted = normalize_run_token(run_token)
    try:
        conn = db.connect(db_url)
        try:
            basis = _proposal_basis(conn, job_id, video_id, summary, wanted=wanted, log=log)
            if basis is None:
                return False
            film, stored = basis
            name = _performer_name(conn, str(performer_id))
            if name is None:
                log.warning("Face shadow job %s proposal skipped (unknown performer)", job_id)
                return False
            upsert_proposal(
                conn,
                video_id=film,
                performer_name=name,
                source="phash",
                performer_id=str(performer_id),
                confidence=None if summary.get("score") is None else float(summary["score"]),
                evidence={
                    "level": summary.get("level"),
                    "reason": summary.get("reason"),
                    "score": summary.get("score"),
                    "margin": summary.get("margin"),
                    "support": summary.get("support"),
                    # What the ledger holds, next to what the matcher claimed.
                    "stored_moments": stored,
                    "run_token": wanted,
                    "frames": summary.get("frames") or {},
                },
                note=f"pHash shadow job {job_id}",
                actor="phash-shadow",
                decision_job_id=job_id,
            )
            _mirror_to_shared_queue(conn, log, video_id=film, job_id=job_id,
                                    performer_id=str(performer_id), name=name,
                                    summary=summary)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Face shadow job %s proposal not stored (%s)", job_id, type(exc).__name__)
        return False
    return True


SHADOW_MODE = "shadow"
SETTINGS_UNAVAILABLE = "settings_unavailable"

# A write that came back False is not always a failure: ``record_decision`` keeps a
# real decision it was asked to replace, and ``store_evidence`` declines a run that
# named nobody. So the job does not ask what the writers returned - it reads its own
# records back. Only a record this mode was obliged to leave, and that is missing,
# counts, and a database that cannot be read counts too: an unreadable ledger cannot
# promise the reviewer anything.
REQUIRED_RECORDS = ("decision", "evidence")


def required_records(*, mode: str, summary: dict[str, Any]) -> list[str]:
    """Which durable records a run of this mode and this decision has to leave behind."""
    required = ["decision"]
    if (shadow_artifacts_allowed("evidence", mode=mode)
            and summary.get("level") in PROPOSAL_LEVELS and summary.get("performer_id")):
        required.append("evidence")
    return required


def ledger_state(db_url: str | None, job_id: str, *,
                 run_token: str | None = None,
                 logger: logging.Logger | None = None) -> dict[str, Any]:
    """What this job's records actually say, read back after the writes were attempted.

    With a ``run_token`` the answer is about *this* run: a decision row some earlier
    attempt left behind, however complete it looks, is not evidence that this one wrote
    anything. Without a token the read is the older "what does the job hold" question,
    which is the right question for a reviewer opening the film and the wrong one for a
    run judging itself - the night scan's false ``done`` was exactly a run answering the
    reviewer's question about itself.
    """
    log = logger or LOGGER
    state: dict[str, Any] = {"decision": False, "decision_level": None,
                            "decision_video_id": None, "decision_run_token": None,
                            "evidence": LEDGER_ABSENT, "stored_moments": None,
                            "evidence_video_id": None, "evidence_run_token": None,
                            "run_token": normalize_run_token(run_token),
                            "unreadable": False}
    job = str(job_id or "").strip()
    state["job_id"] = job
    if not db_url or not job:
        state["unreadable"] = True
        return state
    try:
        conn = db.connect(db_url)
    except Exception as exc:
        log.warning("Face shadow job %s ledger not read back (%s)", job, type(exc).__name__)
        state["unreadable"] = True
        return state
    wanted = state["run_token"]
    try:
        row = conn.execute(
            "SELECT level, video_id, run_token FROM video_face_decisions WHERE job_id = %s",
            (job,)).fetchone()
        state["decision_video_id"] = None if row is None else str(row[1])
        state["decision_run_token"] = None if row is None or row[2] is None else str(row[2])
        state["decision_level"] = None if row is None else str(row[0])
        # A row written before run attribution existed carries no token. It belongs to no
        # run, so it cannot be this one's - but a caller that asked no run still reads it.
        state["decision"] = row is not None and (
            wanted is None or state["decision_run_token"] == wanted)
        ledger = load_moment_ledger(conn, job, run_token=wanted)
        state["evidence"] = ledger["status"]
        state["stored_moments"] = ledger["independent_moment_count"]
        state["evidence_video_id"] = ledger["video_id"]
        state["evidence_run_token"] = ledger["run_token"]
        conn.rollback()
    except Exception as exc:
        log.warning("Face shadow job %s ledger not read back (%s)", job, type(exc).__name__)
        state["unreadable"] = True
    finally:
        conn.close()
    return state


def _record_missing(state: dict[str, Any], name: str) -> bool:
    """Whether one required record is absent from what the job left behind.

    A ledger that says ``zero`` *was* written - the run measured the frames and
    certified no independent moment - so it is not an unwritten record. A claim that
    thin is refused by the proposal gate instead.
    """
    if name == "decision":
        return not state.get("decision")
    if name == "evidence":
        return state.get("evidence") in (None, "", LEDGER_ABSENT)
    return not state.get(name)


def unwritten_records(state: dict[str, Any], *, mode: str,
                     summary: dict[str, Any]) -> list[str]:
    """Required records this job did not leave, in the order a report wants them.

    An unreadable ledger names every record this mode owed - the run cannot promise what
    it cannot read - and names none that the mode never writes. Listing ``evidence`` as
    unwritten in SHADOW would send the worker retrying for a crop the mode forbids, and
    the report would say something about the run that was not true of it.
    """
    owed = required_records(mode=mode, summary=summary)
    if state.get("unreadable"):
        return list(owed)
    return [name for name in owed if _record_missing(state, name)]


def resolve_auto_mode(db_url: str | None, logger: logging.Logger | None = None) -> str:
    """The mode a run may use, or ``unknown`` when the settings are not trustworthy.

    Reading only ``FACE_CAST_AUTO_MODE`` would miss the database switch the panel
    writes, and a pilot started from the panel would keep writing what SHADOW must
    not write.

    A failed read is *not* ``off``: off is the 0.8.0 manual review, which keeps the
    candidate id, the face crop and a review proposal on purpose. Calling an
    unreadable row "off" therefore granted a SHADOW run the writes it promised not
    to make, so the unreadable case gets its own answer and the caller stops.
    """
    log = logger or LOGGER
    try:
        from common.phash_schedule_face import load_face_cast_settings

        conn = db.connect(db_url)
        try:
            settings = load_face_cast_settings(conn)
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Face shadow could not read the auto-cast mode (%s); this run writes nothing",
                    type(exc).__name__)
        return UNKNOWN_MODE
    mode = str(settings.get("auto_mode") or "").strip().lower()
    if str(settings.get("db_status") or "") == "unavailable" or mode not in VALID_AUTO_MODES:
        log.warning("Face shadow has no trustworthy auto-cast settings; this run writes nothing")
        return UNKNOWN_MODE
    return mode


def shadow_artifacts_allowed(kind: str, *, mode: str) -> bool:
    """Whether this run may keep a crop or queue a proposal.

    SHADOW is a measurement: it keeps the decision and the verdict, never a face
    crop, an evidence row or a proposal another process would act on. There is no
    switch that lifts this - a pilot that needs crops is a different mode, and the
    quality of the matcher is measured outside the catalogue. An unknown mode keeps
    even less, so it is denied here rather than being read as the manual review.
    """
    del kind
    return mode in ("off", "auto")


def _record_shadow_failure(db_url: str | None, job_id: str, code: str,
                           logger: logging.Logger, *,
                           run_token: str | None = None) -> None:
    """Count a failed gate in SHADOW without keeping anything about a person.

    A pilot needs "how many runs errored" as much as "how many films would have
    been cast", but the failure is a code on the anonymous decision row - never a
    traceback, a path or a candidate. With a run token the code can only land on the
    row this run wrote: an error of this attempt filed under an earlier run's verdict
    would make that verdict say something it never measured.
    """
    if resolve_auto_mode(db_url, logger) != SHADOW_MODE:
        return
    try:
        from common.video_face_decisions import record_auto_gate

        conn = db.connect(db_url)
        try:
            with conn:
                record_auto_gate(conn, job_id, "failed", code, run_token=run_token)
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Face shadow could not record the failed verdict for job %s (%s)",
                       job_id, type(exc).__name__)


def _attach_multiface_metrics(summary: dict[str, Any], db_url: str | None, job_id: str,
                              shadow_payload: dict[str, Any], *,
                              settings: MatchSettings | None,
                              cancel: "Callable[[], bool] | None",
                              gallery_loader: Callable[[Any], tuple[dict[str, tuple[float, ...]],
                                                                  set[str]]] | None,
                              log: logging.Logger) -> None:
    """Run the multiface SHADOW step without ever failing the job."""
    if not shadow_payload.get("multiface"):
        return
    try:
        metrics = _multiface_shadow_step(db_url, job_id, shadow_payload,
                                         settings=settings, cancel=cancel, log=log,
                                         gallery_loader=gallery_loader)
        if metrics is not None:
            summary["multiface"] = metrics
    except Exception as exc:
        log.warning("Face shadow job %s multiface step skipped (%s)",
                    job_id, type(exc).__name__)


def _multiface_shadow_step(db_url: str | None, job_id: str, shadow_payload: dict[str, Any],
                           *, settings: MatchSettings | None,
                           cancel: "Callable[[], bool] | None",
                           log: logging.Logger,
                           gallery_loader: Callable[[Any], tuple[dict[str, tuple[float, ...]],
                                                               set[str]]] | None = None,
                           ) -> dict[str, Any] | None:
    """Score the payload's every-face view and publish its aggregate counters.

    Nothing here touches the decision row, the evidence, the proposals or the
    auto gates: the result is counters only, held in the returned summary and
    accumulated in the multiface ledger file. The gallery inputs come from the
    same cached, read-only load the legacy decision used.
    """
    from common.face_multiface_shadow import (
        evaluate_multiface_faces,
        format_multiface_summary,
        record_multiface_ledger,
    )

    block = shadow_payload.get("multiface") or {}
    faces = block.get("faces") or []
    counters = block.get("counters") or {}
    if not faces and not counters:
        return None
    galleries, excluded = gallery_inputs_cached(
        db_url, gallery_loader=gallery_loader,
        model_version=_known_model_version(shadow_payload.get("model_version")))
    budget = detection_budget_seconds()
    deadline = time.monotonic() + budget if budget > 0 else None
    outcome = evaluate_multiface_faces(
        faces, galleries,
        settings=settings or MatchSettings(),
        excluded_performers=excluded,
        counters=counters,
        deadline=deadline,
        cancel=cancel,
    )
    metrics = outcome["metrics"]
    log.info("Face shadow job %s multiface %s", job_id, format_multiface_summary(metrics))
    record_multiface_ledger(metrics, logger=log)
    return metrics


def _offer_review_proposal(
    db_url: str | None,
    job_id: str,
    shadow_payload: dict[str, Any],
    summary: dict[str, Any],
    *,
    auto_cast: dict[str, Any] | None,
    mode: str,
    log: logging.Logger,
    run_token: str | None = None,
) -> None:
    """Queue the reviewer's proposal, unless the auto gate acted or the mode forbids it."""
    if auto_cast and auto_cast.get("outcome") == "applied":
        return
    if not shadow_artifacts_allowed("proposals", mode=mode):
        log.info("Face shadow job %s keeps the decision only; no proposal is queued in SHADOW",
                 job_id)
        return
    record_decision_proposal(db_url, job_id, shadow_payload, summary,
                            run_token=run_token, logger=log)


def _read_back_ledger(
    db_url: str | None,
    job_id: str,
    mode: str,
    summary: dict[str, Any],
    *,
    log: logging.Logger,
    run_token: str | None = None,
) -> dict[str, Any]:
    """What the ledgers actually hold for *this run*, as the run reports it.

    Read back rather than trusted from the writers' return values: a job that was
    allowed to keep its decision and its moments and left neither is not a run that
    succeeded, whatever the log said along the way. The read is asked with the run's own
    token, so history cannot answer it - the run that wrote nothing but found a full
    ledger was the night scan's ``done``.
    """
    state = ledger_state(db_url, job_id, run_token=run_token, logger=log)
    unwritten = unwritten_records(state, mode=mode, summary=summary)
    if unwritten:
        log.warning("Face shadow job %s left no %s (run %s); the run cannot report success",
                    job_id, " and ".join(unwritten), state.get("run_token") or "-")
    return {
        "decision": bool(state["decision"]),
        "decision_level": state["decision_level"],
        "evidence": state["evidence"],
        "stored_moments": state["stored_moments"],
        "unreadable": bool(state["unreadable"]),
        "unwritten": unwritten,
        # The attribution the answers were given for, so a report can say which run it
        # is talking about and a reader can tell it from the row's own stamp.
        "run_token": state["run_token"],
        "decision_run_token": state["decision_run_token"],
        "evidence_run_token": state["evidence_run_token"],
        "decision_video_id": state["decision_video_id"],
        "evidence_video_id": state["evidence_video_id"],
    }


def evaluate_face_shadow(
    db_url: str | None,
    job_id: str,
    shadow_payload: dict[str, Any],
    *,
    gallery_loader: Callable[[Any], tuple[dict[str, tuple[float, ...]], set[str]]] | None = None,
    settings: MatchSettings | None = None,
    logger: logging.Logger | None = None,
    cancel: Callable[[], bool] | None = None,
    defer_consequences: bool = False,
) -> dict[str, Any]:
    """Score child face observations against galleries read-only and log the decision.

    The mode is resolved exactly once, before anything is stored, and the whole run
    - decision, crops, proposals, the auto-cast gates - uses that one answer. A job
    that started in SHADOW therefore cannot be widened to a storing mode while it
    runs, and a request that cannot read the mode writes nothing at all.

    The run also mints one ``run_token`` and stamps it on everything it writes, so the
    ledger it reads back afterwards can only be answered by its own rows. That answer
    gates the rest: an attributed-and-complete ledger is what lets this run offer a
    proposal or move a cast, and nothing an earlier attempt left behind can stand in for
    it.

    ``defer_consequences`` stops after that read-back and leaves the proposal and the
    auto-cast to ``apply_face_shadow_consequences``, for a caller that has one more thing
    to do first: the inline pHash run keeps its frames only until the fingerprint is filed,
    and a job that never filed it has no business asking a reviewer.
    """
    log = logger or LOGGER
    frames_summary = dict(shadow_payload.get("frames") or {})
    mode = resolve_auto_mode(db_url, log)
    if mode not in VALID_AUTO_MODES:
        # Fail closed: no decision row (it would carry the candidate id), no crop,
        # no proposal. The job reports a technical status instead of a decision.
        log.warning("Face shadow job %s stopped; the auto-cast mode is %s",
                    job_id, mode)
        return {"level": "skipped", "reason": SETTINGS_UNAVAILABLE, "mode": mode,
                "frames": frames_summary}
    run_token = new_run_token()
    if shadow_payload.get("status") != "ok":
        reason = str(shadow_payload.get("reason") or "unavailable")
        log.info("Face shadow job %s skipped (%s)", job_id, reason)
        # Record the attempt as well: without it the stored table only holds the
        # films that reached a decision, and no denominator exists for how many
        # were attempted, skipped or failed on the way.
        store_decision(db_url, job_id, shadow_payload, {
            "level": NO_RESULT,
            "reason": f"skipped:{reason}",
            "performer_id": None,
            "score": None,
            "margin": None,
            "support": 0,
            "frames": frames_summary,
        }, settings=settings, logger=log, mode=mode, run_token=run_token)
        # Even a skipped attempt owes a row: a run that could not record *why* it skipped
        # lost the attempt as well as the answer, and the queue has to be told that.
        ledger = _read_back_ledger(db_url, job_id, mode,
                                   {"level": NO_RESULT, "performer_id": None, "support": 0},
                                   log=log, run_token=run_token)
        return {"level": "skipped", "reason": reason, "frames": frames_summary,
                "ledger": ledger, "run_token": run_token, "mode": mode,
                # A run that stopped before deciding has no consequence to defer: nothing
                # was scored, so there is no candidate to propose and no cast to move.
                "consequences_applied": True}

    observations = _reconstruct_observations(shadow_payload.get("observations") or [])
    galleries: dict[str, tuple[float, ...]] = {}
    if not observations:
        decision = {"level": NO_RESULT, "reason": "no_usable_face", "score": None, "margin": None, "support": 0}
    else:
        galleries, excluded = gallery_inputs_cached(
            db_url,
            gallery_loader=gallery_loader,
            model_version=_known_model_version(shadow_payload.get("model_version")),
        )
        if not galleries:
            decision = {"level": NO_RESULT, "reason": "no_galleries", "score": None, "margin": None, "support": 0}
        else:
            decision = decide(
                observations,
                galleries,
                settings=settings or MatchSettings(),
                excluded_performers=excluded,
            )

    summary = {
        "level": decision.get("level", NO_RESULT),
        "reason": decision.get("reason", ""),
        # The gates need the candidate to decide anything, and OFF/AUTO store it so a
        # reviewer can act on the row. SHADOW drops it again before this summary
        # leaves the function: the table must not become a candidate-film link.
        "performer_id": decision.get("performer_id"),
        "score": decision.get("score"),
        "margin": decision.get("margin"),
        "support": int(decision.get("support", 0) or 0),
        # The moment the score came from, so the reviewer is shown that frame.
        "timestamp": decision.get("timestamp"),
        "frames": frames_summary,
    }
    log.info(
        "Face shadow job %s decision=%s reason=%s score=%s margin=%s support=%d frames=[%s]",
        job_id,
        summary["level"],
        summary["reason"],
        summary["score"],
        summary["margin"],
        summary["support"],
        _format_frames_summary(frames_summary),
    )
    store_decision(db_url, job_id, shadow_payload, summary, settings=settings, logger=log,
                   mode=mode, run_token=run_token)
    if shadow_artifacts_allowed("evidence", mode=mode):
        store_evidence(db_url, job_id, shadow_payload, summary, galleries=galleries, logger=log,
                       settings=settings, run_token=run_token)
    else:
        log.info("Face shadow job %s keeps the decision only; no crop is stored in SHADOW", job_id)
    summary["ledger"] = _read_back_ledger(db_url, job_id, mode, summary, log=log,
                                          run_token=run_token)
    summary["run_token"] = run_token
    summary["mode"] = mode
    # Opt-in SHADOW view of every usable face. Counters only: it runs after
    # every legacy write, is wrapped so it cannot fail the job, and feeds
    # neither evidence, nor proposals, nor the auto gates. No-op when the
    # multiface flag kept the payload free of that block.
    _attach_multiface_metrics(summary, db_url, job_id, shadow_payload,
                              settings=settings, cancel=cancel,
                              gallery_loader=gallery_loader, log=log)
    if defer_consequences:
        # The inline pHash path scores its frames while they are still on disk and files
        # the fingerprint afterwards. Asking a reviewer or moving a cast waits for that, so
        # a job whose fingerprint was never stored leaves nothing behind; the ledger answer
        # and the token stay in the summary until the consequences are applied.
        return summary
    _finish_face_shadow(db_url, job_id, shadow_payload, summary, mode=mode,
                        run_token=run_token, log=log)
    return summary


def _finish_face_shadow(
    db_url: str | None,
    job_id: str,
    shadow_payload: dict[str, Any],
    summary: dict[str, Any],
    *,
    mode: str,
    run_token: str | None,
    log: logging.Logger,
) -> dict[str, Any]:
    """Ask for a reviewer and move a cast - but only for a run that proved its ledger.

    Unwritten records stop the run short here. The SHADOW candidate scrub happens on the
    way out, after the gates had the candidate they need.
    """
    if summary.get("consequences_applied"):
        # ``evaluate_face_shadow`` already did this; a caller that replays the summary
        # (the legacy in-process path hands it to ``_log_face_shadow`` too) must not
        # propose twice.
        return summary
    summary["consequences_applied"] = True
    unwritten = [str(name) for name in (summary.get("ledger") or {}).get("unwritten") or []]
    if unwritten:
        log.warning("Face shadow job %s stops short of the proposal and the auto-cast"
                    " (unwritten: %s)", job_id, "+".join(unwritten))
    else:
        auto_cast = apply_auto_cast_if_enabled(db_url, job_id, shadow_payload, summary,
                                               logger=log, mode=mode, run_token=run_token)
        if auto_cast is not None:
            summary["auto_cast"] = auto_cast
        _offer_review_proposal(db_url, job_id, shadow_payload, summary,
                               auto_cast=auto_cast, mode=mode, log=log, run_token=run_token)
    if mode == SHADOW_MODE:
        # Everything that needed the candidate has run; callers only ever get the
        # result and the verdict.
        summary["performer_id"] = None
    return summary


def apply_face_shadow_consequences(
    db_url: str | None,
    job_id: str,
    shadow_payload: dict[str, Any],
    summary: dict[str, Any],
    *,
    mode: str | None = None,
    run_token: str | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Pay the consequences of a run deferred by ``evaluate_face_shadow``.

    Takes the mode and the token from the summary the run left behind rather than reading
    the mode again: a run that started in SHADOW cannot widen into a storing mode while it
    waits for the fingerprint.
    """
    log = logger or LOGGER
    ledger = summary.get("ledger") or {}
    return _finish_face_shadow(
        db_url, job_id, shadow_payload or {}, summary,
        mode=str(mode or summary.get("mode") or ""),
        run_token=run_token or (str(ledger.get("run_token")) if ledger.get("run_token") else None),
        log=log,
    )


def apply_auto_cast_if_enabled(
    db_url: str | None,
    job_id: str,
    shadow_payload: dict[str, Any],
    summary: dict[str, Any],
    *,
    logger: logging.Logger | None = None,
    mode: str | None = None,
    run_token: str | None = None,
) -> dict[str, Any] | None:
    """Evaluate A50-A51 auto-cast policy in its own transaction when DB is available.

    ``run_token`` rides along so the temporal gate is answered from the moments this run
    stored, and a failure is filed against this run's decision row - not the one an
    earlier attempt left on the job.
    """
    log = logger or LOGGER
    video_id = str(shadow_payload.get("video_id") or "").strip()
    if not db_url or not video_id:
        return None
    try:
        from common.face_cast_auto import evaluate_and_apply_face_cast

        conn = db.connect(db_url)
        try:
            with conn:
                return evaluate_and_apply_face_cast(
                    conn,
                    job_id=job_id,
                    video_id=video_id,
                    summary=summary,
                    shadow_payload=shadow_payload,
                    job_mode=mode,
                    run_token=run_token,
                )
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Auto-cast policy skipped for job %s (%s)", job_id, type(exc).__name__)
        _record_shadow_failure(db_url, job_id, type(exc).__name__, log, run_token=run_token)
        return {"action": "failed", "outcome": "failed", "reason": type(exc).__name__, "changed": False}
