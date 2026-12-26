"""Why one extraction attempt failed, in a vocabulary that is safe to report.

The v0.8.20 night batch burned nineteen films on ``generation_failed`` and said
nothing else (``docs/local/raport-night-release-0820.md`` section 4.9): the
extraction child threw away its diagnostics, and the tool that spawned it mapped
every failure onto one bare reason. A batch summary has to name a cause a person can
act on, so every failure this route can report is a token from ``CAUSES`` below.

Two rules keep the report publishable:

* a classifier returns a token and never the text it matched, so no exception
  message, URL, filesystem path, film identifier or secret can ride into a summary;
* the vocabulary is closed. Anything unrecognised is ``unknown``, and the caller
  keeps its coarse reason instead of inventing a key from untrusted text.
"""

from __future__ import annotations

import re
from typing import Any, Optional

UNCLASSIFIED = "unknown"

# Every cause this module can name, with the sentence an operator reads for it.
CAUSES: dict[str, str] = {
    "resolver_unreachable": "nothing answered on the resolver address (connection refused or reset)",
    "resolver_unresolvable": "the resolver host does not resolve on this network",
    "resolver_timeout": "the resolver did not answer in time",
    "resolver_denied": "the resolver refused the request (access policy or token)",
    "resolver_route_missing": "the resolver answered but does not serve its admin playback route",
    "resolver_error": "the resolver answered with an error status or a broken response",
    "dependency_missing": "a python module the extraction needs is missing from this image",
    "ffmpeg_missing": "ffmpeg is not available to decode the frames",
    "out_of_memory": "the extraction process was killed for memory",
    "payload_invalid": "the extraction child could not read the job it was given",
    "process_died": "the extraction child exited without reporting a result",
    "output_unreadable": "the extraction child answered with something that is not a result",
    UNCLASSIFIED: "the failure carries no recognised cause",
}

# Codes that mean "something inside the child went wrong"; only these get a cause.
# ``extraction_failed`` is deliberately not one of them: it is the documented reason for
# a failure that carried no reason ("common.face_only_analysis.REASONS"), so suffixing it
# would print a key no report reader was ever told about.
SUFFIXABLE_CODES = frozenset({"generation_failed"})

# Exception names, read before any message so a wrapped cause still classifies.
_TYPE_CAUSES: dict[str, str] = {
    "ModuleNotFoundError": "dependency_missing",
    "ImportError": "dependency_missing",
    "MemoryError": "out_of_memory",
    "JSONDecodeError": "payload_invalid",
    "gaierror": "resolver_unresolvable",
    "NameResolutionError": "resolver_unresolvable",
    "ConnectError": "resolver_unreachable",
    "NetworkError": "resolver_unreachable",
    "ConnectTimeout": "resolver_timeout",
    "ReadTimeout": "resolver_timeout",
    "WriteTimeout": "resolver_timeout",
    "PoolTimeout": "resolver_timeout",
    # The base class of the client's timeouts, and the builtin: both can be raised with an
    # empty message, where no text is left to match.
    "TimeoutException": "resolver_timeout",
    "TimeoutError": "resolver_timeout",
    "RemoteProtocolError": "resolver_error",
    "ProtocolError": "resolver_error",
    "SSLError": "resolver_error",
    "ProxyError": "resolver_unreachable",
}

# A timeout is an event, so it is matched as one. The bare word "timeout" is not enough:
# it appears in the names this route reads (``KeyError: 'timeout_seconds'``) and in
# sentences about configuration ("invalid timeout configuration"), none of which say that
# anything failed to answer in time.
_TIMEOUT_RE = re.compile(
    r"timed out|timeouterror|deadline exceeded"
    r"|\b(?:read|connect|connection|pool|write|request|socket|operation)\s+timeout\b"
    r"|\btimeout\b\s*(?:expired|exceeded|reached|triggered)"
    r"|\btimeout\b\s+after\s+\d",
    re.IGNORECASE,
)
# A traceback names its exception on a line of its own, and that name can be all the
# message there is ("httpx.ConnectTimeout: "). Line-start anchoring keeps a quoted
# `'timeout'` from a dumped mapping or a key name out of the classifier.
_TIMEOUT_EXC_RE = re.compile(
    r"(?m)^\s*(?:[a-z_][a-z0-9_]*\.)*[a-z_]*timeout[a-z_]*\s*:",
    re.IGNORECASE,
)

# Marked on the exception or child-process text, in the order they are tried. A marker is
# a substring, or a compiled pattern where a substring would match too much.
_MESSAGE_CAUSES: tuple[tuple[str, tuple[Any, ...]], ...] = (
    ("dependency_missing", ("modulenotfounderror", "importerror")),
    ("payload_invalid", ("jsondecodeerror", "expecting value: line 1 column 1")),
    ("ffmpeg_missing", ("ffmpeg is required", "ffmpeg not found", "'ffmpeg'")),
    ("out_of_memory", ("memoryerror", "cannot allocate memory", "out of memory", "oomkilled")),
    ("resolver_unresolvable", ("nodename nor servname", "name or service not known",
                               "temporary failure in name resolution", "failed to resolve", "gaierror")),
    ("resolver_unreachable", ("connection refused", "connection reset", "connection aborted",
                              "error connecting to", "failed to establish a new connection",
                              "connecterror", "no route to host", "target machine actively refused")),
    ("resolver_timeout", (_TIMEOUT_RE, _TIMEOUT_EXC_RE)),
    ("resolver_error", ("remote end closed connection", "incomplete read", "chunkedencoding",
                        "protocolerror", "too many redirects")),
)


def _marked(text: str, markers: tuple[Any, ...]) -> bool:
    return any(marker.search(text) if isinstance(marker, re.Pattern) else marker in text
               for marker in markers)


# "Resolver answered 401 for bytes 0-131071" and any explicit status the child names.
_ANSWERED_STATUS = re.compile(r"resolver answered (\d{3})", re.IGNORECASE)
_NAMED_STATUS = re.compile(r"\b(?:status(?:\s*code)?|http)\s*[=:]?\s*(4\d{2}|5\d{2})\b",
                           re.IGNORECASE)
_URL_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s\"'<>]+")
_PATH_RE = re.compile(r"(?:^|[\s=:])/(?:[\w.\-]+/)+[\w.\-]*")
# An address written without its scheme survives the URL pass above untouched, and a
# "user:pass@" pair in it is a credential the report must never carry.
_BARE_CREDENTIALS_RE = re.compile(r"\b[\w.\-+%]+:[^\s@/]+@")
# The value of an Authorization header is the token, not the word in front of it, so the
# scheme is consumed as well: "Bearer eyJ…" has to leave in one piece. A dumped mapping
# quotes the key and the value (`{'Authorization': 'Bearer aaaa bbbb'}`), and a quoted
# value runs to its closing quote, not to its first space - redacting only the first word
# printed the rest of the token (raport-recheck-2612 R1).
_SECRET_RE = re.compile(
    r"\b(pass(?:word|wd)?|secret|token|api[_-]?key|credentials?|authorization)\b(['\"]?)"
    r"\s*[:=]\s*"
    # Either a quoted run - which ends at its own quote, not at its first space - or a bare
    # value. A value that already starts with a bracket is one of the markers this function
    # wrote, so a second pass over the same text leaves it alone.
    r"(?:([\"'])[^\"']*\3|(?!\[)(?:basic\s+|bearer\s+|digest\s+|token\s+)?\S+)",
    re.IGNORECASE,
)


def safe_cause(value: Any) -> str:
    """Clamp anything a child reported to a known token, never to free text."""
    token = str(value or "").strip().lower()
    return token if token in CAUSES else UNCLASSIFIED


def from_status(status: Any) -> str:
    """Map an HTTP status the resolver answered with onto a cause."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return UNCLASSIFIED
    if code in (401, 403):
        return "resolver_denied"
    if code in (404, 405, 501) or 300 <= code < 400:
        # A redirect says the same thing a 404 does on this route: nothing is served
        # where the address points, and this caller does not follow the pointer.
        return "resolver_route_missing"
    if code == 408:
        return "resolver_timeout"
    return "resolver_error"


def _from_one(error: BaseException) -> str:
    name = type(error).__name__
    cause = _TYPE_CAUSES.get(name)
    if cause:
        return cause
    response = getattr(error, "response", None)
    if response is not None and getattr(response, "status_code", None) is not None:
        return from_status(response.status_code)
    text = str(error).lower()
    for pattern in (_ANSWERED_STATUS, _NAMED_STATUS):
        match = pattern.search(text)
        if match:
            return from_status(match.group(1))
    for cause, markers in _MESSAGE_CAUSES:
        if _marked(text, markers):
            return cause
    return ""


def from_exception(error: Optional[BaseException]) -> str:
    """Classify an exception, walking its cause chain for the innermost known reason."""
    seen: set[int] = set()
    current: Optional[BaseException] = error
    for _depth in range(6):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        cause = _from_one(current)
        if cause:
            return cause
        current = current.__cause__ or current.__context__
    return UNCLASSIFIED


def from_stderr(text: Optional[str], *, returncode: Optional[int] = None) -> str:
    """Classify a child that died before it could report, from its stderr alone.

    A child killed by the memory limit leaves no traceback, so its exit status is the
    only signal; a recognised message always wins over that guess.
    """
    lowered = str(text or "").lower()
    # A traceback from the range fetch carries the same "Resolver answered 302" sentence the
    # exception path reads. Skipping it left that child with a bare `generation_failed` - the
    # night of 0.8.20 again, only down the other road (raport-recheck-2612 R2).
    for pattern in (_ANSWERED_STATUS, _NAMED_STATUS):
        match = pattern.search(lowered)
        if match:
            return from_status(match.group(1))
    for cause, markers in _MESSAGE_CAUSES:
        if _marked(lowered, markers):
            return cause
    if returncode in (-9, 137, -11, 139):
        return "out_of_memory"
    return UNCLASSIFIED


def from_stdout(text: Optional[str]) -> str:
    """Classify a child that reported a result no caller can read.

    Nothing at all means the child died on the way out; something that is not a
    result means the report itself was lost (a print from a library, a partial write).
    """
    return "output_unreadable" if str(text or "").strip() else "process_died"


def reason_for(code: Optional[str], cause: Optional[str] = None) -> str:
    """One reason string for a batch report: the code, plus its cause when it has one.

    Only the catch-all codes are suffixed, so a documented reason (``timeout``,
    ``playback_deferred``) keeps the exact key a driver already greps for.
    """
    text = str(code or "").strip()
    token = safe_cause(cause)
    if not text:
        return "extraction_failed"
    if token == UNCLASSIFIED or text not in SUFFIXABLE_CODES:
        return text
    return f"{text}:{token}"


def sanitize_detail(value: Any) -> str:
    """Bound a diagnostic and strip URLs, filesystem paths, secrets and control characters.

    For the free-text field a caller keeps for itself (a queue row, a log line).
    A batch report never uses it: it uses a token from :func:`reason_for`.
    """
    detail = str(value or "")
    detail = _URL_RE.sub("[URL hidden]", detail)
    detail = _BARE_CREDENTIALS_RE.sub("[credentials hidden]", detail)
    detail = _PATH_RE.sub(" [path hidden]", detail)
    detail = _SECRET_RE.sub(r"\1\2: [hidden]", detail)
    detail = "".join(char if char.isprintable() or char in "\n\t" else " " for char in detail)
    return detail.strip()[:2000]
