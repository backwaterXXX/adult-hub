"""Durable retry, refresh and post-error decision state for external metadata lookups."""

from __future__ import annotations

import json
import re
import os
import time


FOUND_REFRESH_SECONDS = 180 * 86400
NO_MATCH_REFRESH_SECONDS = 30 * 86400
ERROR_RETRY_BASE_SECONDS = 3600
ERROR_RETRY_MAX_SECONDS = 7 * 86400
UNDECODABLE_RETRY_SECONDS = 7 * 86400
ERROR_DETAIL_MAX_LENGTH = 800

# Share of one pass' candidate limit that is reserved for films whose error backoff has already
# expired. Candidate pools are ordered `a.last_attempt_at ASC NULLS FIRST`, so every film that
# was never attempted sorts ahead of a matured retry: with a large unattempted pool a retry whose
# wait is over still spends weeks behind fresh films, and a fix applied upstream is not noticed
# until they drain. A bounded share keeps both classes moving; it adds no upstream calls and
# forgets no record, because an unserved row keeps its expired horizon and stays a candidate.
RETRY_SLOT_SHARE = 4

# --- what a source error becomes, instead of a wait that never ends -----------------
#
# The register can hold a class (`outcome`, `last_error_code`) and a wait
# (`next_attempt_at`), and that is the whole vocabulary the schema allows: `outcome`
# is closed by a CHECK to found/no_match/error and `next_attempt_at` is NOT NULL, so
# "we are done asking" is neither a fourth outcome nor a NULL. It does not need to be.
# Every candidate pool in `sync/` already gates on `next_attempt_at<=CURRENT_TIMESTAMP`
# and nothing else, so a *finite but long* horizon takes a row out of rotation with no
# migration, no new table and no touched query - and that same horizon maturing is what
# brings the row back, which is how a quarantine ends by itself.
#
# The horizon says how long; it cannot say why or under which decision, and a fate that
# is only a number is exactly the silent rejection this register was criticised for. So
# the name of the fate goes to `automation_decisions`, the journal that already carries
# `reverted_at` for un-doing one. Its `rule_id` is free text, so a new fate is a new
# constant and not a schema change.
#
# The decision, in one table. `scope` is how many rows one provider outage costs:
#
#   fate         cause                                   scope   journal row              wait
#   ----------   -------------------------------------   -----   ----------------------   ----------
#   await_retry  anything below the streak threshold      record  none                     ladder 1h..7d
#   quarantine   global_failure/stale_credentials/        source  defer.source_quarantine  hold, 6h
#                inactive_source                            (1)
#   exhausted    anything at or above the threshold       record  defer.source_exhausted   30d  (=no_match)
#   unsupported  unsupported_material                     record  defer.source_unsupported 180d (=found)
#
# Retention of the state this needs: `meta` holds at most one live pointer per source
# and one per record that reached a fate, and each is closed by the next answer, by a
# replacement fate, or by `release_source_fate`. Journal rows are append-only because
# the journal is the audit trail (`common/history_retention.py` prunes the register and
# nothing prunes the journal), which is exactly why a source-scoped fate must be filed
# once per outage and not once per film.
CAUSE_TRANSIENT = "transient"
CAUSE_GLOBAL_FAILURE = "global_failure"
CAUSE_STALE_CREDENTIALS = "stale_credentials"
CAUSE_INACTIVE_SOURCE = "inactive_source"
CAUSE_UNSUPPORTED_MATERIAL = "unsupported_material"
CAUSES = (CAUSE_TRANSIENT, CAUSE_GLOBAL_FAILURE, CAUSE_STALE_CREDENTIALS,
          CAUSE_INACTIVE_SOURCE, CAUSE_UNSUPPORTED_MATERIAL)

FATE_AWAIT_RETRY = "await_retry"
FATE_QUARANTINE = "quarantine"
FATE_EXHAUSTED = "exhausted"
FATE_UNSUPPORTED = "unsupported"
FATES = (FATE_AWAIT_RETRY, FATE_QUARANTINE, FATE_EXHAUSTED, FATE_UNSUPPORTED)

#: Whose state a fate describes. A source that is unreachable is one fact about one
#: source; a film that cannot be decoded or has run out of retries is a fact about that
#: record. Without the distinction, one outage is worth one journal row per film.
SCOPE_SOURCE = "source"
SCOPE_RECORD = "record"

#: Only a fate that is a decision gets a journal row. An ordinary backoff is not news.
FATE_RULE_IDS = {
    FATE_QUARANTINE: "defer.source_quarantine",
    FATE_EXHAUSTED: "defer.source_exhausted",
    FATE_UNSUPPORTED: "defer.source_unsupported",
}
FATE_KIND = "source_attempt"
FATE_ACTOR = "source-fate"
FATE_ANSWERED = "source-fate:answered"
FATE_SUPERSEDER = "source-fate:superseded"
FATE_RELEASER = "source-fate:released"

# `meta` carries the two live pointers, and both use one value shape
# `until|cause|decision_id|fate`: when the state stops being true, which failure made
# it true, and which journal row names it. `entity_key` comes last in the record key
# because it is the only part that can itself contain a colon.
SOURCE_HOLD_META_PREFIX = "external_source_hold:"
RECORD_FATE_META_PREFIX = "external_record_fate:"

# Both thresholds are a judgement about one provider, not about the code, so they are
# read from the environment: an operator who sees a source flapping for nine hours
# lengthens the hold without a release, and the shipped defaults stay what the field
# data supports. The clamps keep a typo from turning a hold into a block (or a retry
# into an instant verdict) - `ERROR_RETRY_MAX_SECONDS` is the same ceiling the ladder
# already refuses to cross.
SOURCE_HOLD_SECONDS_ENV = "EXTERNAL_SOURCE_HOLD_SECONDS"
SOURCE_ERROR_MAX_STREAK_ENV = "EXTERNAL_SOURCE_ERROR_MAX_STREAK"
#: Six hours outlasts a deploy, a certificate rotation and a short upstream incident,
#: while still returning every film to the pool four times a day.
DEFAULT_SOURCE_HOLD_SECONDS = 6 * 3600
#: Chronic rows in the field start at a streak of 5 and ran to 17; five ladder steps
#: (1 h through 32 h) already outlast a maintenance window, so a sixth is not a passing
#: bad hour.
DEFAULT_SOURCE_ERROR_MAX_STREAK = 6
#: Both re-audit horizons reuse a window the register already uses for a conclusion, so
#: the ledger has two refresh cadences and not four.
EXHAUSTED_RECHECK_SECONDS = NO_MATCH_REFRESH_SECONDS
UNSUPPORTED_RECHECK_SECONDS = FOUND_REFRESH_SECONDS
#: How much of a failure a journal row may repeat. The register keeps the full
#: sanitized detail; the journal only needs enough to tell two episodes apart.
ERROR_NOTE_MAX_LENGTH = 160

# The failure codes `common/job_failures.py` and `common/transfer_priority.py` already
# assign, translated to a cause. Naming them here is what makes the classification
# auditable: a code is a decision our own layer already took, while a word inside a
# provider's sentence is not. The artwork and file codes stay out on purpose - they
# describe our own library, and reading them as a source failure would quarantine a
# healthy provider because a local file is missing.
_CODE_CAUSES = {
    "connection_failed": CAUSE_GLOBAL_FAILURE,
    "remote_service_failed": CAUSE_GLOBAL_FAILURE,
    "telegram_history_failed": CAUSE_GLOBAL_FAILURE,
    "permission_denied": CAUSE_STALE_CREDENTIALS,
    "source_unavailable": CAUSE_INACTIVE_SOURCE,
    "operation_timeout": CAUSE_TRANSIENT,
    "sync_failed": CAUSE_TRANSIENT,
    "file_missing": CAUSE_TRANSIENT,
    "stale_operation": CAUSE_TRANSIENT,
    "attempts_exhausted": CAUSE_TRANSIENT,
}

# Names the HTTP and Telegram layers raise for a source that is not there or not ours
# any more. A bare `TimeoutError` is deliberately absent from both lists: one slow
# request is a property of that request, and quarantining a working source on it would
# hide films that a later pass would have enriched.
_CREDENTIAL_NAMES = frozenset({
    "AuthenticationError", "AuthKeyDeregisteredError", "AuthKeyInvalidError",
    "SessionExpiredError", "SessionRevokedError", "UnauthorizedError", "ForbiddenError",
    "PermissionDeniedError", "InvalidTokenError",
})
_CONNECTIVITY_NAMES = frozenset({
    "ConnectError", "ConnectTimeout", "ConnectionError", "ConnectionRefusedError",
    "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError", "SSLError",
    "SSLCertVerificationError", "DNSError", "gaierror", "NewConnectionError",
    "RemoteDisconnected", "ServiceUnavailableError", "ServerError", "TransportError",
})
#: The built-in family a connectivity failure belongs to, so a wrapper that keeps the
#: base class is still read as one.
_CONNECTIVITY_BASES = (ConnectionError, BrokenPipeError)
_CREDENTIAL_PHRASES = (
    "unauthorized", "forbidden", "invalid token", "invalid hash", "authkey", "api key",
    "apikey", "token expired", "session expired", "credentials rejected",
)
# Last resort, for a register row written before causes were structured. Every pattern
# is anchored on the fact that makes it a source failure: a bare "http 5" also matched
# "http 58" and "5012", and a bare "rate limit" matched a message about the size of a
# field. Statuses are read whole, and only phrases that cannot mean anything else are
# kept.
_GLOBAL_PHRASES = (
    "connection refused", "could not connect", "couldn't connect", "connection error",
    "connecterror", "network is unreachable", "name or service not known",
    "temporary failure in name resolution", "no route to host", "connection reset",
    "service unavailable", "temporarily unavailable", "bad gateway", "gateway timeout",
    "gateway time-out", "too many requests", "rate limit exceeded", "flood wait",
    "floodwait",
)
_STATUS_RE = re.compile(r"\b(?:http|status(?:\s+code)?|error\s+code)\W+(\d{3})\b", re.IGNORECASE)

_SECRET_VALUE_RE = re.compile(
    r"(?i)\b(?:authorization|api[_-]?key|token|password|secret)\b"
    r"([\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
_BEARER_VALUE_RE = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def _positive_setting(name: str, default: int, floor: int, ceiling: int) -> int:
    """One integer from the environment, clamped into the range that stays sane.

    A value that is not a number, or is zero or negative, is no setting at all: the
    default is what the field data supports, and guessing a smaller window out of a
    typo would turn a hold into a hammer.
    """
    try:
        value = int(float(os.environ.get(name) or 0))
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return max(floor, min(ceiling, value))


def source_hold_seconds() -> int:
    """How long an unreachable source stays held. Configurable, clamped, never a block."""
    return _positive_setting(SOURCE_HOLD_SECONDS_ENV, DEFAULT_SOURCE_HOLD_SECONDS,
                             60, ERROR_RETRY_MAX_SECONDS)


def source_error_max_streak() -> int:
    """Consecutive failures after which asking again is a decision and not a retry."""
    return _positive_setting(SOURCE_ERROR_MAX_STREAK_ENV, DEFAULT_SOURCE_ERROR_MAX_STREAK,
                             2, 1000)


def _safe_error_detail(error: Exception | None) -> str:
    """Keep a short actionable exception message without credential material."""
    if error is None:
        return ""
    detail = str(error).strip()
    if not detail:
        return ""
    detail = _BEARER_VALUE_RE.sub("Bearer [redacted]", detail)
    detail = _SECRET_VALUE_RE.sub(lambda match: match.group(1) + "[redacted]", detail)

    def strip_url_query(match: re.Match[str]) -> str:
        url = match.group(0).rstrip(".,)")
        suffix = match.group(0)[len(url):]
        return url.split("?", 1)[0].split("#", 1)[0] + suffix

    detail = _URL_RE.sub(strip_url_query, detail)
    detail = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", detail)
    detail = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", detail)
    detail = " ".join(detail.split())
    return detail[:ERROR_DETAIL_MAX_LENGTH]


def _safe_error_detail_text(detail: str | None) -> str:
    """Sanitize a caller-supplied note the same way exception text is sanitized."""
    if not detail:
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", str(detail))
    return " ".join(cleaned.split())[:ERROR_DETAIL_MAX_LENGTH]


def _status_cause(status: int) -> str:
    """A source that answered with a number still answered badly.

    404 stays `transient`: it is the source saying it does not know this record, which
    is an answer about the record and not an outage of the source.
    """
    if status in (401, 403):
        return CAUSE_STALE_CREDENTIALS
    if status in (408, 425, 429) or 500 <= status <= 599:
        return CAUSE_GLOBAL_FAILURE
    return CAUSE_TRANSIENT


def _name_cause(name: str) -> str:
    text = str(name or "").strip()
    if text in _CREDENTIAL_NAMES:
        return CAUSE_STALE_CREDENTIALS
    if text in _CONNECTIVITY_NAMES:
        return CAUSE_GLOBAL_FAILURE
    return ""


def _code_cause(token) -> str:
    """A class our own layers already named: a failure code, an exception name, a status."""
    if token is None or isinstance(token, bool):
        return ""
    if isinstance(token, int):
        return _status_cause(token)
    text = str(token).strip()
    if text.isdigit():
        return _status_cause(int(text))
    return _name_cause(text) or _CODE_CAUSES.get(text.casefold(), "")


def _response_status(error) -> int | None:
    """The HTTP status an exception carries, on itself or on the response inside it."""
    for holder in (error, getattr(error, "response", None)):
        if holder is None:
            continue
        value = getattr(holder, "status_code", None)
        if value is None:
            value = getattr(holder, "status", None)
        try:
            status = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if 100 <= status <= 599:
            return status
    return None


def _chain_names(error, depth: int = 4):
    """The exception and what it was raised from, to a bounded depth, once each."""
    seen, current = {id(error)}, error
    for _ in range(depth):
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        if current is None or id(current) in seen:
            return
        seen.add(id(current))
        yield current


def _exception_cause(error) -> str:
    status = _response_status(error)
    if status is not None:
        return _status_cause(status)
    direct = (_code_cause(getattr(error, "code", None)) or _name_cause(type(error).__name__)
              or (CAUSE_GLOBAL_FAILURE if isinstance(error, _CONNECTIVITY_BASES) else ""))
    if direct:
        return direct
    for wrapped in _chain_names(error):
        named = (_name_cause(type(wrapped).__name__)
                 or _code_cause(getattr(wrapped, "code", None))
                 or (CAUSE_GLOBAL_FAILURE if isinstance(wrapped, _CONNECTIVITY_BASES) else ""))
        if named:
            return named
    return ""


def _text_cause(body) -> str:
    """What a message says, when nothing structured survived to say it."""
    text = " ".join(str(body or "").casefold().split())
    if not text:
        return ""
    status = _STATUS_RE.search(text)
    if status:
        return _status_cause(int(status.group(1)))
    if any(marker in text for marker in _CREDENTIAL_PHRASES):
        return CAUSE_STALE_CREDENTIALS
    if any(marker in text for marker in _GLOBAL_PHRASES):
        return CAUSE_GLOBAL_FAILURE
    return ""


def classify_source_error(error: Exception | None = None, *, code: str | None = None,
                          detail: str | None = None, cause: str | None = None) -> str:
    """Say why an attempt failed, reading structure first and prose last.

    The order is the confidence order. `cause` is the caller's own verdict and wins:
    only a caller knows that a source is switched off, or that these particular bytes
    will not decode however often they are asked. Then a `code` - the failure code
    `common/job_failures.py` assigns, or the type name the register already stores. Then
    the live exception: an HTTP status it carries, its own type name, and the chain it
    was raised from. A message is read last and only through anchored patterns, because
    a provider's sentence is the one input here that nobody owns. Anything unrecognised
    stays `transient`, because a misread cause holds a film out of rotation for a week.
    """
    if cause is not None:
        declared = str(cause).strip().lower()
        if declared not in CAUSES:
            raise ValueError("unsupported source error cause")
        return declared
    if error is not None:
        return (_exception_cause(error)
                or _text_cause(detail if detail is not None else error)
                or CAUSE_TRANSIENT)
    return _code_cause(code) or _text_cause(detail) or CAUSE_TRANSIENT


def source_fate(cause: str, *, error_streak: int, retry_seconds: int | None = None,
                hold_seconds: int | None = None) -> dict:
    """The bounded wait this row gets, the fate that names it, and whose state it is.

    Pure: the caller's `retry_seconds` still sets the transient wait, because a caller
    that knows a retry costs a whole download knows something this module does not. A
    source-wide hold raises any wait that is shorter than it - an unrecognised failure
    from a source that is known to be unreachable must not re-ask every hour either.
    """
    streak = max(0, int(error_streak))
    hold = max(0, int(hold_seconds or 0))
    cause = str(cause or "") if str(cause or "") in CAUSES else CAUSE_TRANSIENT
    if cause == CAUSE_UNSUPPORTED_MATERIAL:
        # Nothing about the source is in question, so its outage window does not apply.
        return {"fate": FATE_UNSUPPORTED, "cause": cause, "scope": SCOPE_RECORD,
                "seconds": UNSUPPORTED_RECHECK_SECONDS, "decided": True}
    if cause in (CAUSE_GLOBAL_FAILURE, CAUSE_STALE_CREDENTIALS, CAUSE_INACTIVE_SOURCE):
        # Never shorter than the source's own hold, never past the ceiling the register
        # already refuses to cross: a quarantine that cannot end is a block, not a hold.
        return {"fate": FATE_QUARANTINE, "cause": cause, "scope": SCOPE_SOURCE,
                "seconds": min(ERROR_RETRY_MAX_SECONDS, max(source_hold_seconds(), hold)),
                "decided": True}
    if streak >= source_error_max_streak():
        return {"fate": FATE_EXHAUSTED, "cause": cause, "scope": SCOPE_RECORD,
                "seconds": EXHAUSTED_RECHECK_SECONDS, "decided": True}
    if retry_seconds is not None:
        return {"fate": FATE_AWAIT_RETRY, "cause": cause, "scope": SCOPE_RECORD,
                "seconds": max(0, min(ERROR_RETRY_MAX_SECONDS, max(int(retry_seconds), hold))),
                "decided": False}
    ladder = min(ERROR_RETRY_BASE_SECONDS * (2 ** min(streak - 1, 16)), ERROR_RETRY_MAX_SECONDS)
    return {"fate": FATE_AWAIT_RETRY, "cause": cause, "scope": SCOPE_RECORD,
            "seconds": max(ladder, min(ERROR_RETRY_MAX_SECONDS, hold)), "decided": False}


def _fate_reason(fate: str, *, source: str, cause: str, streak: int, seconds: int) -> str:
    hours = max(1, int(seconds) // 3600)
    days = max(1, int(seconds) // 86400)
    if fate == FATE_QUARANTINE:
        return (f"{source} did not answer as a source ({cause}); its attempts wait {hours} h "
                "and are probed again on their own, one film at a time as they come due.")
    if fate == FATE_EXHAUSTED:
        return (f"{source} failed {streak} attempts in a row for this record; it is asked "
                f"again in {days} days instead of every week, and an answer changes that.")
    return (f"{source} cannot pass this material ({cause}); it is re-audited in {days} days "
            "instead of being fetched again on every pass.")


def _source_key(source: str) -> str:
    return SOURCE_HOLD_META_PREFIX + str(source or "").strip().casefold()


def _record_key(entity_type: str, key: str, source: str) -> str:
    return f"{RECORD_FATE_META_PREFIX}{entity_type}:{source}:{key}"


def _read_state(conn, mkey: str) -> dict | None:
    """The live state behind one pointer key, or None when nothing is being held.

    A row that cannot be parsed is no state at all: the worst it could do is let the
    next failure reopen an episode, and reopening is bounded by the hold.
    """
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=%s", (mkey,)).fetchone()
    except Exception:
        return None
    if not row or row[0] is None:
        return None
    parts = [str(field).strip() for field in str(row[0]).split("|")]
    try:
        until = int(float(parts[0]))
    except (IndexError, ValueError):
        return None
    return {"until": until, "cause": parts[1] if len(parts) > 1 else "",
            "decision_id": parts[2] if len(parts) > 2 else "",
            "fate": parts[3] if len(parts) > 3 else ""}


def _write_state(conn, mkey: str, until: int, verdict: dict, decision_id: str) -> None:
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (%s,%s)"
        " ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
        (mkey, "|".join((str(int(until)), str(verdict["cause"]), str(decision_id),
                        str(verdict["fate"])))),
    )


def source_hold_remaining(conn, source: str, now: int) -> int:
    """Seconds before this source is worth asking again, 0 when nothing holds it."""
    state = _read_state(conn, _source_key(source))
    if not state:
        return 0
    return max(0, int(state["until"]) - int(now))


def _close_state(conn, mkey: str, now: int, reason: str, state: dict | None = None) -> int:
    """Retire the journal row a pointer names, then drop the pointer.

    Closing by `decision_id` is a primary-key update, so retiring a fate costs one
    indexed row and never a search of the journal - which matters because the journal
    is append-only and outlives every register row.
    """
    found = state if state is not None else _read_state(conn, mkey)
    conn.execute("DELETE FROM meta WHERE key=%s", (mkey,))
    if not found or not found["decision_id"]:
        return 0
    cur = conn.execute(
        "UPDATE automation_decisions SET reverted_at=to_timestamp(%s), reverted_by=%s"
        " WHERE decision_id=%s AND reverted_at IS NULL",
        (now, reason, found["decision_id"]))
    return int(getattr(cur, "rowcount", 0) or 0)


def _insert_fate(conn, *, entity_type: str, key: str, source: str, rule_id: str,
                 verdict: dict, streak: int, error_code: str) -> str:
    """File one fate row, and hand back the id the pointer will need to close it.

    `changed=false`, `proposal_id=NULL` and `decision='defer'` are what keep this a
    record of an automatic choice instead of a task: no proposal is created, so nothing
    here can move a qualification onto a person.
    """
    seconds = int(verdict["seconds"])
    details = {
        "entity_type": entity_type, "source": source, "cause": str(verdict["cause"]),
        "fate": str(verdict["fate"]), "scope": str(verdict["scope"]),
        "error_streak": int(streak), "recheck_seconds": seconds,
        "last_error_code": str(error_code or "")[:80],
        "note": str(verdict.get("note") or "")[:ERROR_NOTE_MAX_LENGTH],
    }
    if entity_type != "video":
        # A performer has no video_id column to point at, so the key goes in details.
        details["entity_key"] = key
    row = conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id, rule_version,"
        " decision, outcome, reason, changed, details, actor)"
        " VALUES (NULL, %s, %s, %s, 1, 'defer', 'closed', %s, false, %s::jsonb, %s)"
        " RETURNING decision_id",
        (key if entity_type == "video" else None, FATE_KIND, rule_id,
         _fate_reason(verdict["fate"], source=source, cause=str(verdict["cause"]),
                      streak=streak, seconds=seconds),
         json.dumps(details, sort_keys=True), FATE_ACTOR),
    ).fetchone()
    return "" if row is None else str(row[0])


def _file_fate(conn, *, entity_type: str, key: str, source: str, verdict: dict,
               streak: int, error_code: str, now: int) -> None:
    """One journal row for one new verdict, and the pointer that names it again.

    Called only when the verdict is new, so this is an insert and not an update: the
    journal keeps the history of a source being unreliable, while the pointer says what
    is true now. If two writers ever file the same verdict at once, the extra row is
    inert (`changed=false`, no proposal, counted by no query) and the next answer closes
    the row the surviving pointer names.
    """
    rule_id = FATE_RULE_IDS.get(str(verdict["fate"]))
    if rule_id is None:
        return
    source_scope = verdict["scope"] == SCOPE_SOURCE
    mkey = _source_key(source) if source_scope else _record_key(entity_type, key, source)
    stale = _read_state(conn, mkey)
    if stale is not None:
        _close_state(conn, mkey, now, FATE_SUPERSEDER, state=stale)
    subject_type, subject_key = ("source", "") if source_scope else (entity_type, key)
    decision_id = _insert_fate(conn, entity_type=subject_type, key=subject_key, source=source,
                               rule_id=rule_id, verdict=verdict, streak=streak,
                               error_code=error_code)
    _write_state(conn, mkey, now + int(verdict["seconds"]), verdict, decision_id)


def _retire_answer(conn, *, entity_type: str, key: str, source: str, previous, episode,
                   now: int) -> None:
    """The source answered, so every decision it had been holding is withdrawn."""
    if previous and previous[1] == "error":
        _close_state(conn, _record_key(entity_type, key, source), now, FATE_ANSWERED)
    if episode is not None:
        # The hold is the source's state: leaving it behind would hide films for hours
        # after the provider came back, whoever this record belonged to.
        _close_state(conn, _source_key(source), now, FATE_ANSWERED, state=episode)


def release_source_fate(conn, *, entity_type: str, entity_key: str, source: str,
                        now: int | None = None, drop_source_hold: bool = False,
                        actor: str = "operator") -> dict:
    """Undo a fate by hand or from a repair pass: the record is due again at once.

    This is the override: a person who knows the source is fixed, or that this film is
    worth asking again, says so here instead of editing a row. Reversible and idempotent
    - a subject that holds no fate changes nothing - and it never writes a success it did
    not observe: `outcome` stays `error` and `attempt_count` is untouched, so the ledger
    still shows the failures that led to the decision. `reverted_by` records who asked,
    which is what separates an override from an automatic close.
    """
    key = str(entity_key or "").strip()
    if not key:
        raise ValueError("entity key is required")
    timestamp = int(time.time()) if now is None else int(now)
    releaser = f"{FATE_RELEASER}:{str(actor or 'operator')[:80]}"
    with conn:
        closed = _close_state(conn, _record_key(entity_type, key, source), timestamp, releaser)
        if entity_type == "video":
            # Anything the pointer missed, found through the journal's own video index.
            cur = conn.execute(
                "UPDATE automation_decisions SET reverted_at=to_timestamp(%s), reverted_by=%s"
                " WHERE rule_id = ANY(%s) AND video_id=%s AND reverted_at IS NULL",
                (timestamp, releaser, sorted(FATE_RULE_IDS.values()), key))
            closed += int(getattr(cur, "rowcount", 0) or 0)
        if drop_source_hold:
            closed += _close_state(conn, _source_key(source), timestamp, releaser)
        conn.execute(
            "UPDATE external_metadata_attempts SET next_attempt_at=to_timestamp(%s),"
            " updated_at=to_timestamp(%s)"
            " WHERE entity_type=%s AND entity_key=%s AND source=%s AND outcome='error'",
            (timestamp, timestamp, entity_type, key, source))
    return {"ok": True, "entity_type": entity_type, "entity_key": key, "source": source,
            "fates_closed": closed, "due_at": timestamp}


def _blank_verdict() -> dict:
    return {"fate": None, "cause": None, "scope": SCOPE_RECORD, "seconds": 0,
            "decided": False, "episode": False, "note": ""}


def _error_verdict(previous, *, error: Exception | None, error_code: str, error_detail: str,
                   error_streak: int, retry_seconds: int | None, held: int,
                   cause: str | None, live_record_fate=None) -> dict:
    """One attempt's fate, and whether anybody has to hear about it.

    `decided` is the whole noise control. A source-scoped verdict is news once per
    outage - while the hold is live, every further film of the same provider is the
    same news, so it costs no journal row, no `meta` write and no warning. A
    record-scoped verdict is news when the record's own fate changes: the row before
    this attempt is read from the register, so a crash and a replay say the same thing
    and write nothing.

    `live_record_fate` is read only when the register alone would silence the verdict,
    because the register can only say what the last attempt computed, not what was ever
    filed. A row aged under the old ladder agrees with its own successor while the
    journal holds no name for either, and a month-long wait nobody can point at is the
    silent rejection this table exists to prevent.
    """
    read_cause = classify_source_error(error, code=error_code, detail=error_detail, cause=cause)
    verdict = source_fate(read_cause, error_streak=error_streak,
                          retry_seconds=retry_seconds if error is not None else None,
                          hold_seconds=held)
    verdict["note"] = _failure_note(error_code, error_detail)
    if not verdict["decided"]:
        verdict["episode"] = False
        return verdict
    if verdict["scope"] == SCOPE_SOURCE:
        verdict["decided"] = verdict["episode"] = held <= 0
        return verdict
    verdict["episode"] = True
    if not previous or previous[1] != "error":
        return verdict
    earlier = classify_source_error(code=previous[3], detail=previous[4])
    before = source_fate(earlier, error_streak=int(previous[2] or 0), hold_seconds=held)
    if before["fate"] != verdict["fate"] or before["cause"] != verdict["cause"]:
        return verdict
    named = live_record_fate() if live_record_fate is not None else None
    if named is not None and str(named.get("fate") or "") == str(verdict["fate"]):
        verdict["decided"] = verdict["episode"] = False
    return verdict


def _failure_note(error_code: str, error_detail: str) -> str:
    """A short line for the journal. The register already keeps the sanitized detail."""
    code = str(error_code or "")[:40]
    body = " ".join(str(error_detail or "").split())[:ERROR_NOTE_MAX_LENGTH]
    return f"{code}: {body}"[:ERROR_NOTE_MAX_LENGTH] if body else code


def record_attempt(conn, entity_type: str, entity_key: str, source: str,
                   outcome: str, *, error: Exception | None = None,
                   detail: str | None = None,
                   now: int | None = None,
                   retry_seconds: int | None = None,
                   cause: str | None = None) -> dict:
    """Persist an outcome and a short sanitized exception message.

    Empty results are retried monthly because source catalogues change. Errors
    use bounded exponential backoff; a caller that knows the failure cannot pass
    on its own (a film that will not decode) sets `retry_seconds` instead of
    paying for the same download again tomorrow. Successful records are refreshed
    twice a year. Error details are sanitized and length-limited; upstream response
    bodies are never stored. The sync runner is single-writer, while the
    primary key also makes this safe to call repeatedly after a crash/retry.

    A repeated error stops being a retry and becomes a decision: `cause` and the
    streak pick a fate, the fate is a finite horizon the candidate pools already
    honour, and `automation_decisions` carries its name. An answer from the source
    closes that decision again, so nothing here needs a person to unwind it.
    Returns the verdict, which is what a caller logs - and `episode` says whether
    this attempt is the one worth logging at warning level.
    """
    if outcome not in {"found", "no_match", "error"}:
        raise ValueError("unsupported external metadata outcome")
    key = str(entity_key or "").strip()
    if not key:
        raise ValueError("entity key is required")
    timestamp = int(time.time()) if now is None else int(now)
    previous = conn.execute(
        "SELECT attempt_count,outcome,error_streak,last_error_code,last_error_detail "
        "FROM external_metadata_attempts "
        "WHERE entity_type=%s AND entity_key=%s AND source=%s",
        (entity_type, key, source),
    ).fetchone()
    episode = _read_state(conn, _source_key(source))
    held = (int(episode["until"]) - timestamp
            if episode and int(episode["until"]) > timestamp else 0)
    attempts = int(previous[0] or 0) + 1 if previous else 1
    error_streak = int(previous[2] or 0) + 1 if previous and previous[1] == "error" else int(outcome == "error")
    error_code = type(error).__name__ if error is not None else ""
    error_detail = _safe_error_detail(error) if error is not None else _safe_error_detail_text(detail)
    verdict = _blank_verdict()
    answer = outcome in {"found", "no_match"}
    if outcome == "found":
        delay = FOUND_REFRESH_SECONDS
    elif outcome == "no_match":
        delay = NO_MATCH_REFRESH_SECONDS
    else:
        verdict = _error_verdict(previous, error=error, error_code=error_code,
                                 error_detail=error_detail, error_streak=error_streak,
                                 retry_seconds=retry_seconds, held=held, cause=cause,
                                 live_record_fate=lambda: _read_state(
                                     conn, _record_key(entity_type, key, source)))
        delay = int(verdict["seconds"])
    with conn:
        if answer:
            _retire_answer(conn, entity_type=entity_type, key=key, source=source,
                           previous=previous, episode=episode, now=timestamp)
        elif verdict["decided"]:
            _file_fate(conn, entity_type=entity_type, key=key, source=source, verdict=verdict,
                       streak=error_streak, error_code=error_code, now=timestamp)
        conn.execute(
            """INSERT INTO external_metadata_attempts
                   (entity_type,entity_key,source,outcome,attempt_count,error_streak,
                    last_attempt_at,next_attempt_at,last_error_code,last_error_detail,updated_at)
               VALUES (%s,%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s),%s,%s,to_timestamp(%s))
               ON CONFLICT(entity_type,entity_key,source) DO UPDATE SET
                   outcome=EXCLUDED.outcome,attempt_count=EXCLUDED.attempt_count,
                   error_streak=EXCLUDED.error_streak,
                   last_attempt_at=EXCLUDED.last_attempt_at,
                   next_attempt_at=EXCLUDED.next_attempt_at,
                   last_error_code=EXCLUDED.last_error_code,
                   last_error_detail=EXCLUDED.last_error_detail,
                   updated_at=EXCLUDED.updated_at""",
            (entity_type, key, source, outcome, attempts, error_streak, timestamp,
             timestamp + delay, error_code[:80], error_detail, timestamp),
        )
    return verdict


def entity_key(name: str) -> str:
    """Normalize performer identity keys for cross-source attempt joins."""
    return str(name or "").strip().casefold()
