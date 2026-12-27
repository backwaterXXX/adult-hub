"""The faces a match compared, kept so a reviewer can see what the machine saw.

A decision that names a performer is a claim about faces that existed for a few
seconds inside a temporary directory. Without those faces the reviewer has only a
cosine and a name, and approving it means approving a number. This module keeps the
moments the decision was counted from: bounded enough that a runaway worker cannot
fill the disk, and deletable on its own schedule because it is biometric data about
a film, not catalog metadata.

The table used to be keyed on the job, so one row meant one crop and a decision
that counted twenty moments left exactly one row behind. That made the support
number unverifiable once the frame directory was gone, and it let a stored-only
replay of the auto-cast gate check its temporal rule against an empty list - a
check that passes by having nothing to fail on. One row now means one moment of
one run, and a run that found no independent moment says so instead of being
indistinguishable from a run that never recorded anything.

Data minimisation is the reason the ledger is mostly *not* pictures. A run keeps
the single crop it kept before - the frame the score came from - and records the
other moments as a timestamp plus the digest of bytes that were already in hand
during detection. No second face image and no embedding is written here.

Nothing in this module decides anything: it stores what the detector saw and reads
it back for the review screen and for validation.
"""

from __future__ import annotations

import hashlib
from typing import Any, Iterable, Sequence

from common import face_job_identity
from common.face_run_attribution import normalize_run_token
from common.performer_gallery_matching import select_moment_timestamps
from common.queue_primitives import advisory_xact_lock

# A cropped face at 200 px is tens of kilobytes; anything near this limit is not
# a crop and is refused rather than stored.
MAX_EVIDENCE_BYTES = 200_000
# A job analyses at most ``DEFAULT_ML_MAX_FRAMES`` frames, so a certified moment
# list this long means the writer is broken rather than the video being busy.
MAX_MOMENTS_PER_RUN = 32
# Frame extraction stamps the cover as moment 0.0 when the "frame" is the picture
# the film's poster already is; counting it would rate the cover as proof of the
# film containing that face.
COVER_SENTINEL_SECONDS = 0.0

# Three answers, and the middle one is not the first. ``absent`` means no ledger
# was ever recorded, so the number of independent moments is unknown and must stay
# ``None``; ``zero`` means a run measured the frames and certified nothing.
LEDGER_ABSENT = "absent"
LEDGER_ZERO = "zero"
LEDGER_RECORDED = "recorded"

_TIMESTAMP_KEYS = ("timestamp", "timestamp_seconds", "timestamp_s", "time_s", "ts")
_SHA_KEYS = ("image_sha256", "crop_sha256", "sha256")

# Order of the ledger read, kept next to the code that unpacks it so a new column
# cannot silently shift every index below it.
_LEDGER_FIELDS = ("run_number", "moment_ordinal", "video_id", "timestamp_seconds",
                  "box_min_side", "detector_score", "image_bytes", "image_sha256",
                  "model_version", "created_at", "run_token")
_LEDGER_SELECT = "SELECT " + ", ".join(_LEDGER_FIELDS) + \
    " FROM video_face_evidence WHERE job_id = %s AND run_number = %s ORDER BY moment_ordinal"
# The same rows, asked for by the run that wrote them. The newest run and this run are
# only the same thing when nothing has re-run the job in between, and after a re-run they
# are not: the caller holding a token wants its own attempt, not whatever is on top.
_LEDGER_RUN_SELECT = ("SELECT " + ", ".join(_LEDGER_FIELDS) +
                      " FROM video_face_evidence WHERE job_id = %s AND run_token = %s"
                      " AND run_number = (SELECT max(run_number) FROM video_face_evidence"
                      " WHERE job_id = %s AND run_token = %s) ORDER BY moment_ordinal")


class EvidenceError(ValueError):
    """The crop cannot be stored as it is."""


def _first(mapping: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if mapping.get(key) is not None:
            return mapping[key]
    return None


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_value(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if len(text) == 64 and all(c in "0123456789abcdef" for c in text) else None


def _note(dropped: dict[str, int], reason: str) -> None:
    dropped[reason] = dropped.get(reason, 0) + 1


def _stamp_of(raw: dict[str, Any]) -> tuple[str, float]:
    """The frame's position in the film, or the reason the row does not have one."""
    stamp = _first(raw, _TIMESTAMP_KEYS)
    if stamp is None:
        return "without_timestamp", 0.0
    try:
        moment = float(stamp)
    except (TypeError, ValueError):
        return "without_timestamp", 0.0
    if not moment == moment:  # NaN is not a position in the film
        return "timestamp_not_a_number", 0.0
    return "", moment


def _excluded_bytes(sha: str, cover: str | None, known_gallery: set[str],
                    seen_sha: set[str]) -> str:
    """Why these bytes are not a new statement about the film, or ``""``."""
    if cover and sha.startswith(cover[:12]):
        return "cover_bytes"
    if sha in known_gallery:
        return "gallery_reference"
    if sha in seen_sha:
        return "repeated_frame_bytes"
    return ""


def _screen_frames(items: Iterable[dict[str, Any]], *, cover: str | None,
                   known_gallery: set[str], dropped: dict[str, int]) -> list[dict[str, Any]]:
    """The rows that are frames of this film at all, in the order they arrived.

    The cover (a sentinel stamp, or bytes that begin with the cover's digest) and a
    gallery reference that leaked into the film are not evidence about the film, and
    bytes already counted are not a second statement. Dropping the repeats before the
    time walk is what stops a duplicate from consuming a moment.
    """
    seen_sha: set[str] = set()
    usable: list[dict[str, Any]] = []
    for raw in items or ():
        if not isinstance(raw, dict):
            _note(dropped, "not_an_observation")
            continue
        reason, moment = _stamp_of(raw)
        if reason:
            _note(dropped, reason)
            continue
        if moment <= COVER_SENTINEL_SECONDS:
            _note(dropped, "cover_sentinel")
            continue
        sha = _sha_value(_first(raw, _SHA_KEYS))
        if sha is not None:
            reason = _excluded_bytes(sha, cover, known_gallery, seen_sha)
            if reason:
                _note(dropped, reason)
                continue
            seen_sha.add(sha)
        usable.append({"timestamp_seconds": round(moment, 3), "image_sha256": sha, "raw": raw})
    return usable


def _distinct_instants(usable: list[dict[str, Any]],
                       dropped: dict[str, int]) -> list[dict[str, Any]]:
    """One row per instant: the same moment twice is one moment, whatever the bytes."""
    seen_stamp: set[float] = set()
    unique: list[dict[str, Any]] = []
    for item in usable:
        if item["timestamp_seconds"] in seen_stamp:
            _note(dropped, "same_instant")
            continue
        seen_stamp.add(item["timestamp_seconds"])
        unique.append(item)
    return unique


def _spaced_apart(unique: list[dict[str, Any]], gap: float,
                  dropped: dict[str, int]) -> list[dict[str, Any]]:
    """The stamps the production support rule counts, oldest first.

    With distinct stamps the selection is a membership test, so the ledger cannot
    certify a moment the matcher would not have counted.
    """
    keep = set(select_moment_timestamps([item["timestamp_seconds"] for item in unique], gap))
    accepted: list[dict[str, Any]] = []
    for item in sorted(unique, key=lambda entry: entry["timestamp_seconds"]):
        if item["timestamp_seconds"] in keep:
            accepted.append(item)
        else:
            _note(dropped, "too_close_to_previous")
    return accepted


def _crop_of(raw: dict[str, Any]) -> bytes | None:
    image = raw.get("image_bytes")
    if not isinstance(image, (bytes, bytearray)) or not image:
        return None
    return None if len(image) > MAX_EVIDENCE_BYTES else bytes(image)


def _moment_rows(accepted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    moments: list[dict[str, Any]] = []
    for index, item in enumerate(accepted, start=1):
        raw = item["raw"]
        crop = _crop_of(raw)
        box = raw.get("box_min_side")
        score = raw.get("detector_score")
        moments.append({
            "moment_ordinal": index,
            "timestamp_seconds": item["timestamp_seconds"],
            "image_sha256": item["image_sha256"] or (_digest(crop) if crop else None),
            "crop_available": crop is not None,
            "box_min_side": None if box is None else max(0, int(box)),
            "detector_score": None if score is None else float(score),
            "image_bytes": crop,
        })
    return moments


def certify_moments(items: Iterable[dict[str, Any]], *, gap: float,
                    cover_sha256: str | None = None,
                    gallery_sha256s: Iterable[str] | None = None) -> dict[str, Any]:
    """Reduce raw observations to moments that each prove something on their own.

    Four things are not independent evidence, however many rows the detector
    produced: the cover (sentinel stamp, or bytes that begin with the cover's
    digest), a gallery reference that leaked into the film, the same frame seen
    twice, and a frame too close in time to the one before it. Duplicates are
    dropped before the time walk so they cannot consume a moment, and the walk is
    the production one from ``performer_gallery_matching`` - the ledger and the
    support counter therefore cannot disagree about what a moment is.

    Returns ``moments`` (at most ``MAX_MOMENTS_PER_RUN``, ordered by timestamp, each
    numbered from 1), ``dropped`` (why everything else is not a moment) and
    ``truncated``.
    """
    known_gallery = {_sha_value(item) for item in (gallery_sha256s or ())}
    dropped: dict[str, int] = {}
    usable = _screen_frames(items, cover=_sha_value(cover_sha256),
                            known_gallery=known_gallery, dropped=dropped)
    accepted = _spaced_apart(_distinct_instants(usable, dropped), gap, dropped)
    truncated = len(accepted) > MAX_MOMENTS_PER_RUN
    if truncated:
        _note(dropped, "beyond_storage_bound")
    return {"moments": _moment_rows(accepted[:MAX_MOMENTS_PER_RUN]),
            "dropped": dropped, "truncated": truncated}


def _resolve_run_number(conn, job: str, run_number: int | None) -> int:
    if run_number is not None:
        value = int(run_number)
        if value < 1:
            raise EvidenceError("run_number must be at least 1")
        return value
    row = conn.execute(
        "SELECT coalesce(max(run_number), 0) FROM video_face_evidence WHERE job_id = %s",
        (job,),
    ).fetchone()
    return int((row[0] if row else 0) or 0) + 1


def ledger_lock_key(job_id: str) -> str:
    """The advisory lock one job's ledger writes must serialise on."""
    return f"face-evidence-ledger:{str(job_id).strip()}"


def _moment_values(moment: dict[str, Any], index: int) -> tuple[Any, ...]:
    """One moment's storage values, refused here if they cannot be a row."""
    stamp = moment.get("timestamp_seconds")
    try:
        stamp_value = max(0.0, float(stamp))
    except (TypeError, ValueError):
        raise EvidenceError("A moment needs a film timestamp") from None
    image = moment.get("image_bytes")
    data = None if image is None else bytes(image)
    if data is not None and not data:
        data = None
    if data is not None and len(data) > MAX_EVIDENCE_BYTES:
        raise EvidenceError("Evidence image is too large")
    digest = _sha_value(moment.get("image_sha256")) or (_digest(data) if data else None)
    if data is None and digest is None and moment.get("crop_available"):
        raise EvidenceError("A moment marked available has no bytes to show")
    box = moment.get("box_min_side")
    score = moment.get("detector_score")
    return (int(moment.get("moment_ordinal") or index), stamp_value,
            0 if box is None else max(0, int(box)),
            None if score is None else float(score), data, digest)


def store_moments(conn, *, job_id: str, video_id: str, moments: Sequence[dict[str, Any]],
                  run_number: int | None = None, model_version: str | None = None,
                  recorded_zero: bool = True,
                  run_token: str | None = None) -> dict[str, Any]:
    """Replace one job's evidence ledger with the moments of this run, atomically.

    The caller owns the transaction: the old rows and the new ones swap inside a
    single statement batch, so a failure leaves the previous run's ledger exactly
    as it was instead of a film with its crop deleted and no replacement. The task
    that owns the ledger is resolved first (``common.face_job_identity``), so a run
    whose job id no registry holds writes nothing at all. A run that certified
    nothing writes one ``moment_ordinal = 0`` row when ``recorded_zero`` is set,
    which is what makes a measured zero readable later.

    Two things keep a re-run of the same task from being mistaken for the run that
    is happening now. The rows carry ``run_token``, so ``load_moment_ledger`` can be
    asked for *this* attempt's moments rather than "whatever the newest rows are"; and
    the whole write serialises on one advisory lock per job, because ``max(run_number)
    + 1`` is a read - two workers that both read it before either committed picked the
    same number, and each other's rows landed in the same run. The lock is transaction
    scoped and the transaction is short: it is held for the swap, never across a retry
    sleep or a detector run.
    """
    job = str(job_id or "").strip()
    video = str(video_id or "").strip()
    if not job or not video:
        raise EvidenceError("Evidence needs the job and the film it came from")
    token = normalize_run_token(run_token)
    advisory_xact_lock(conn, ledger_lock_key(job))
    # Asked before anything is deleted: a ledger that cannot name its task leaves the
    # previous run's rows intact instead of trading them for nothing.
    parents = face_job_identity.resolve(conn, job)
    if parents["video_id"] and parents["video_id"] != video:
        raise EvidenceError(
            f"Evidence {job} names film {video} but its task belongs to {parents['video_id']}")
    rows = list(moments or ())
    if len(rows) > MAX_MOMENTS_PER_RUN:
        raise EvidenceError(f"A run cannot record more than {MAX_MOMENTS_PER_RUN} moments")
    run = _resolve_run_number(conn, job, run_number)
    model = None if model_version is None else str(model_version)[:200]

    # Only the newest run is kept, so the row count per film stays bounded the way
    # it was before; ``run_number`` says which attempt these bytes came from.
    conn.execute("DELETE FROM video_face_evidence WHERE job_id = %s", (job,))
    if not rows:
        if recorded_zero:
            # The zero is a measurement, so it is written with the same statement
            # shape as a moment: a reader cannot mistake an unbound parameter for an
            # absent value.
            conn.execute(
                "INSERT INTO video_face_evidence (job_id, phash_job_id, analysis_job_id,"
                " run_number, moment_ordinal, video_id, timestamp_seconds, box_min_side,"
                " detector_score, image_bytes, image_sha256, model_version, run_token)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (job, parents["phash_job_id"], parents["analysis_job_id"],
                 run, 0, video, None, 0, None, None, None, model, token),
            )
        return {"job_id": job, "video_id": video, "run_number": run,
                "run_token": token,
                "registry": parents["registry"],
                "status": LEDGER_ZERO if recorded_zero else LEDGER_ABSENT,
                "independent_moment_count": 0 if recorded_zero else None,
                "crops_retained": 0}

    for index, moment in enumerate(rows, start=1):
        ordinal, stamp_value, box_side, score_value, data, digest = _moment_values(moment, index)
        conn.execute(
            "INSERT INTO video_face_evidence (job_id, phash_job_id, analysis_job_id,"
            " run_number, moment_ordinal, video_id, timestamp_seconds, box_min_side,"
            " detector_score, image_bytes, image_sha256, model_version, run_token)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (job_id, run_number, moment_ordinal) DO UPDATE SET"
            " timestamp_seconds = EXCLUDED.timestamp_seconds,"
            " box_min_side = EXCLUDED.box_min_side,"
            " detector_score = EXCLUDED.detector_score,"
            " image_bytes = EXCLUDED.image_bytes,"
            " image_sha256 = EXCLUDED.image_sha256,"
            " model_version = EXCLUDED.model_version,"
            " run_token = EXCLUDED.run_token",
            (job, parents["phash_job_id"], parents["analysis_job_id"],
             run, ordinal, video, stamp_value, box_side, score_value, data, digest, model,
             token),
        )
    crops = sum(1 for moment in rows if moment.get("image_bytes"))
    return {"job_id": job, "video_id": video, "run_number": run, "run_token": token,
            "registry": parents["registry"], "status": LEDGER_RECORDED,
            "independent_moment_count": len(rows), "crops_retained": crops}


def store_evidence(conn, *, job_id: str, video_id: str, timestamp_seconds: float,
                   box_min_side: int, image_bytes: bytes, detector_score: float | None = None,
                   model_version: str | None = None, run_number: int | None = None,
                   record_ledger: bool = True) -> bool:
    """Keep the one crop of one decision, as the review screen has always asked.

    Kept as the single-picture entry point: it writes the same ledger the batch
    writer does, with exactly one certified moment, so a caller that only has the
    frame behind the score still lands on the new key instead of a table that
    cannot hold a second row. ``record_ledger=False`` skips the write when the
    moment would be the cover sentinel, which is not proof of anything.
    """
    try:
        stamp = float(timestamp_seconds)
    except (TypeError, ValueError) as exc:
        raise EvidenceError("Evidence needs a film timestamp") from exc
    if not record_ledger or stamp <= COVER_SENTINEL_SECONDS:
        return False
    data = image_bytes
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise EvidenceError("Evidence image is empty")
    if len(data) > MAX_EVIDENCE_BYTES:
        raise EvidenceError("Evidence image is too large")
    result = store_moments(
        conn, job_id=job_id, video_id=video_id, run_number=run_number,
        model_version=model_version,
        moments=[{"moment_ordinal": 1, "timestamp_seconds": stamp,
                  "box_min_side": max(0, int(box_min_side)),
                  "detector_score": detector_score, "image_bytes": bytes(data),
                  "crop_available": True}],
    )
    return bool(result["independent_moment_count"])


def load_evidence(conn, job_id: str, *, run_number: int | None = None
                  ) -> dict[str, Any] | None:
    """The crop stored for one decision, or None when it was never kept.

    A job now holds one row per moment, so the picture the reviewer is shown is the
    row that has bytes, preferring the earliest certified moment when several do.
    The returned mapping gains ``run_number`` and ``moment_ordinal`` and keeps every
    key it had before, so an existing caller reads the same shape it always did.
    """
    if not str(job_id or "").strip():
        return None
    ledger = load_moment_ledger(conn, job_id, run_number=run_number)
    for moment in ledger["moments"]:
        if moment["crop_available"]:
            return {"job_id": str(job_id), "video_id": ledger["video_id"],
                    "timestamp_seconds": moment["timestamp_seconds"],
                    "box_min_side": moment["box_min_side"],
                    "detector_score": moment["detector_score"],
                    "image_bytes": moment["image_bytes"],
                    "image_sha256": moment["image_sha256"],
                    "model_version": ledger["model_version"],
                    "created_at": ledger["created_at"],
                    "run_number": ledger["run_number"],
                    "moment_ordinal": moment["moment_ordinal"]}
    return None


#: How a read without a ``run_token`` may attribute the rows it finds.
#:
#: ``legacy``  - take the newest attempt and say so (``attribution``
#:               ``"unattributed-latest"``); the pre-0060 display read, where a
#:               caller showing "the ledger of this job" is asking a different
#:               question than a run asking whether *it* left evidence.
#: ``owned``   - the newest attempt is accepted only while its rows name no run
#:               at all; rows that already belong to a named run are refused as
#:               that run's evidence, which is the borrowed proof a replay must
#:               never accept.
#: ``required`` - the caller is a decision path: an AUTO write or a replay of a stored
#:               decision. It has to name the run it is judging, and a read that names
#:               no run answers nothing at all - not the newest attempt, and not the
#:               pre-0060 rows that name no run either, because a count taken from
#:               either is a ledger this caller cannot show it wrote.
TOKEN_POLICY_LEGACY = "legacy"
TOKEN_POLICY_OWNED = "owned"
TOKEN_POLICY_REQUIRED = "required"
TOKEN_POLICIES = (TOKEN_POLICY_LEGACY, TOKEN_POLICY_OWNED, TOKEN_POLICY_REQUIRED)

#: Why a ledger read came back with nothing in it. ``absent`` alone cannot tell a job
#: that was never measured from a read the caller was not entitled to make, and the
#: night report of 26.12 confused exactly those two.
LEDGER_REFUSAL_TOKEN_REQUIRED = "run_token_required"
LEDGER_REFUSAL_OTHER_RUN = "ledger_of_another_run"
LEDGER_REFUSAL_FILM_MISMATCH = "ledger_film_mismatch"


def _empty_ledger(job: str) -> dict[str, Any]:
    """The answer of a read that found no moments to count."""
    return {"job_id": job, "video_id": None, "run_number": None, "status": LEDGER_ABSENT,
            "independent_moment_count": None, "crops_retained": 0, "crops_missing": 0,
            "moments": [], "model_version": None, "created_at": None, "run_token": None,
            "attribution": "none", "refusal": None}


def _run_number_rows(conn, job: str, token: str, *, policy: str) -> tuple[list[Any], str | None]:
    """The rows one run wrote on one job, and the reason there are none.

    ``absent`` on its own reads as "this film was never measured", which is how a ledger
    belonging to another attempt got mistaken for this one's; a read that asked for a run
    and found the job holding someone else's moments says so instead. The display read
    (``legacy``) is left the plain answer, because the question it asks has no run in it.
    """
    rows = conn.execute(_LEDGER_RUN_SELECT, (job, token, job, token)).fetchall()
    if rows or policy == TOKEN_POLICY_LEGACY:
        return rows, None
    held = conn.execute("SELECT 1 FROM video_face_evidence WHERE job_id = %s LIMIT 1",
                        (job,)).fetchone()
    return rows, (LEDGER_REFUSAL_OTHER_RUN if held is not None else None)


def _latest_run_number(conn, job: str, run_number: int | None) -> int | None:
    """Which attempt a read without a token is looking at: the one asked for, or the newest."""
    if run_number is not None:
        return int(run_number)
    row = conn.execute("SELECT max(run_number) FROM video_face_evidence WHERE job_id = %s",
                       (job,)).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def load_moment_ledger(conn, job_id: str, *, run_number: int | None = None,
                       run_token: str | None = None,
                       run_token_policy: str = TOKEN_POLICY_LEGACY) -> dict[str, Any]:
    """Every moment one job recorded, with the unknown/zero split preserved.

    ``status`` is ``absent`` when nothing was ever written - then
    ``independent_moment_count`` is ``None``, because a missing row is not a
    measurement of zero - and ``zero`` when a run wrote its ledger and certified
    nothing. ``crops_missing`` counts certified moments whose bytes were deliberately
    not kept - one picture per run is the rule - so a reviewer can tell a thin sample
    from a moment that was never measured.

    ``run_token`` restricts the read to the rows that run wrote, and
    ``run_token_policy`` decides what a read *without* one is worth: a run asking
    about itself gets ``absent`` rather than a borrowed ledger, while the plain
    "what is stored for this job" view stays available. The answer always carries
    ``attribution``, so no caller has to guess whether the moments it is counting
    were written by the run it is judging.

    A refusal is the whole answer under ``required``: no rows are read, so the
    ``absent``/``zero`` split of the history a job really left behind stays untouched for
    the display reads that ask for it.
    """
    job = str(job_id or "").strip()
    token = normalize_run_token(run_token)
    policy = str(run_token_policy or TOKEN_POLICY_LEGACY)
    if policy not in TOKEN_POLICIES:
        raise ValueError(f"Unknown run token policy: {policy}")
    empty = _empty_ledger(job)
    if not job:
        return empty
    if token is None and policy == TOKEN_POLICY_REQUIRED:
        # Nothing is read, so nothing is borrowed: neither the newest attempt nor the
        # pre-0060 rows that name no run can certify a caller that cannot say which run
        # it is judging. The refusal is the answer, not a step towards a fallback.
        return {**empty, "refusal": LEDGER_REFUSAL_TOKEN_REQUIRED}
    attribution = "run-token" if token is not None else (
        "run-number" if run_number is not None else "unattributed-latest")
    if token is not None:
        rows, refusal = _run_number_rows(conn, job, token, policy=policy)
        if refusal:
            return {**empty, "refusal": refusal}
        if not rows:
            return empty
        wanted = int(rows[0][0])
    else:
        wanted = _latest_run_number(conn, job, run_number)
        if wanted is None:
            return empty
        rows = conn.execute(_LEDGER_SELECT, (job, wanted)).fetchall()
        if not rows:
            return empty
    owner = None if rows[0][10] is None else str(rows[0][10])
    if token is None and policy == TOKEN_POLICY_OWNED and owner is not None:
        # The rows name a run this caller cannot account for, so they are that
        # run's evidence and not an answer about the caller's attempt.
        return {**empty, "refusal": LEDGER_REFUSAL_OTHER_RUN}
    moments = [{"moment_ordinal": int(row[1]),
                "timestamp_seconds": None if row[3] is None else float(row[3]),
                "box_min_side": None if row[4] is None else int(row[4]),
                "detector_score": None if row[5] is None else float(row[5]),
                "crop_available": row[6] is not None,
                "image_bytes": None if row[6] is None else bytes(row[6]),
                "image_sha256": None if row[7] is None else str(row[7])}
               for row in rows if int(row[1]) >= 1]
    ledger_only = all(int(row[1]) == 0 for row in rows)
    return {
        "job_id": job,
        "video_id": str(rows[0][2]),
        "run_number": wanted,
        "status": LEDGER_ZERO if ledger_only else LEDGER_RECORDED,
        "independent_moment_count": len(moments),
        "crops_retained": sum(1 for item in moments if item["crop_available"]),
        "crops_missing": sum(1 for item in moments if not item["crop_available"]),
        "moments": moments,
        "model_version": rows[0][8],
        "created_at": rows[0][9],
        "run_token": owner,
        "attribution": attribution,
        "refusal": None,
    }


def recorded_moment_timestamps(conn, job_id: str, *, run_number: int | None = None,
                               run_token: str | None = None,
                               run_token_policy: str = TOKEN_POLICY_LEGACY) -> list[float]:
    """The stamps of the certified moments, empty when nothing was recorded.

    Shaped like the ``observations`` list the auto-cast gate already walks, so a
    stored-only replay can apply the production temporal rule to real stamps
    instead of to nothing. Callers that must tell "no ledger" from "zero moments"
    read ``load_moment_ledger``; this helper is for the gate, which only needs the
    stamps and asks the ledger for the status. Pass ``run_token`` to bound the answer
    to one attempt - a gate that counted another run's frames is not a gate.
    """
    return [float(item["timestamp_seconds"])
            for item in load_moment_ledger(conn, job_id, run_number=run_number,
                                           run_token=run_token,
                                           run_token_policy=run_token_policy)["moments"]
            if item["timestamp_seconds"] is not None]


def ledger_summary(conn, *, run_number: int | None = None) -> dict[str, Any]:
    """Aggregate the ledger: how many films really hold several moments.

    Read-only and deliberately coarse - counts and one digest-length figure, never
    a film id, a person or a path.
    """
    where = "" if run_number is None else "WHERE run_number = %s"
    args: tuple[Any, ...] = () if run_number is None else (int(run_number),)
    row = conn.execute(
        f"SELECT count(DISTINCT job_id), count(*) FILTER (WHERE moment_ordinal = 0),"
        f"       count(*) FILTER (WHERE moment_ordinal >= 1),"
        f"       count(DISTINCT job_id) FILTER (WHERE moment_ordinal >= 2),"
        f"       coalesce(sum(octet_length(image_bytes)), 0)"
        f" FROM video_face_evidence {where}",
        args,
    ).fetchone()
    per_film = conn.execute(
        f"SELECT max(moments) FROM (SELECT count(*) FILTER (WHERE moment_ordinal >= 1) AS moments"
        f" FROM video_face_evidence {where} GROUP BY job_id, run_number) AS per_job",
        args,
    ).fetchone()
    return {"jobs": int(row[0] or 0), "ledger_rows": int(row[1] or 0),
            "moment_rows": int(row[2] or 0), "jobs_with_two_or_more_moments": int(row[3] or 0),
            "max_moments_for_one_job": int(per_film[0] or 0), "crop_bytes": int(row[4] or 0)}


# One read for a whole set of films: the run each job would answer with today, plus
# when it was written. ``store_moments`` clears a job's rows before writing, so a job
# holds one run; grouping on the newest run keeps that an observation rather than an
# assumption, and the age of the row is what separates an old single-crop record from
# a measurement the new shape made.
_FILM_LEDGER_SQL = """
    WITH newest AS (
        SELECT video_id, job_id, max(run_number) AS run_number
        FROM video_face_evidence
        WHERE video_id = ANY(%s)
        GROUP BY video_id, job_id
    )
    SELECT e.video_id, e.job_id, e.run_number,
           count(*) FILTER (WHERE e.moment_ordinal >= 1) AS moments,
           count(*) FILTER (WHERE e.moment_ordinal = 0) AS ledger_rows,
           min(e.created_at) AS oldest_at,
           max(e.created_at) AS newest_at,
           coalesce(sum(octet_length(e.image_bytes)), 0) AS crop_bytes
    FROM video_face_evidence e
    JOIN newest n ON n.video_id = e.video_id AND n.job_id = e.job_id
                 AND n.run_number = e.run_number
    GROUP BY e.video_id, e.job_id, e.run_number
    ORDER BY e.video_id, newest_at DESC, e.run_number DESC, e.job_id
    LIMIT %s
"""


def film_ledgers(conn, *, video_ids: Sequence[str],
                 limit: int = 5000) -> list[dict[str, Any]]:
    """The durable ledger of each asked-for film, one entry per job that wrote one.

    Read-only, and deliberately narrower than ``ledger_summary``: that answers "how
    big is the table", this answers "what does *this* film have". A film with no rows
    is simply missing from the result - no row is the honest signal for "unknown", and
    inventing one here would turn a blind spot into a measured zero.

    The entries are unit records (film, job, run, moment count, age, crop bytes) and
    stay inside the caller's process; a report aggregates them before printing.
    """
    chosen = [str(value) for value in video_ids if str(value or "").strip()]
    if not chosen:
        return []
    cursor = conn.execute(_FILM_LEDGER_SQL, (chosen, max(1, min(int(limit), 50_000))))
    columns = list(cursor.columns)
    rows = []
    for record in cursor.fetchall():
        row = dict(zip(columns, record))
        row["moments"] = int(row.get("moments") or 0)
        row["ledger_rows"] = int(row.get("ledger_rows") or 0)
        row["run_number"] = int(row.get("run_number") or 0)
        row["crop_bytes"] = int(row.get("crop_bytes") or 0)
        row["video_id"] = str(row.get("video_id") or "")
        row["job_id"] = str(row.get("job_id") or "")
        rows.append(row)
    return rows


def purge_evidence(conn, *, older_than_days: int = 90) -> int:
    """Drop evidence older than the retention window; the decisions stay.

    Age is the run's own ``created_at``. Because a rerun now writes a new run
    instead of updating the old row in place, a film that keeps being re-analysed
    no longer resets its clock forever.
    """
    days = max(1, min(int(older_than_days), 3650))
    cursor = conn.execute(
        "DELETE FROM video_face_evidence"
        " WHERE created_at < CURRENT_TIMESTAMP - make_interval(days => %s)"
        " RETURNING job_id",
        (days,),
    )
    return len(cursor.fetchall())
