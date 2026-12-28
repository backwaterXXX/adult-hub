"""Which playback session a buffer advice request belongs to.

``GET /api/v1/playback/capabilities`` refuses every query parameter, so a TV player that wants
the reserve for the film in front of it has to say which session it will stream under.  That
name is the only thing the route accepts: the film itself is read from the transfer path's own
record, because a stream key is server vocabulary and a caller-supplied one would either be
unmatchable or somebody else's.

The value is bounded to the shape the byte counter already accepts, so the advice route and the
stream route cannot disagree about what "the same playback session" means.  Anything else is
dropped rather than sanitised: a client that cannot name its session is answered the way it
always was, and the answer says out loud that it is not bound to a film.
"""

from __future__ import annotations

import re
from typing import Mapping, Optional

# The same shape resolver/telegram_proxy.py accepts on the stream path.
PLAYBACK_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

PLAYBACK_SESSION_HEADER = "x-playback-session-id"


def advice_session(headers: Mapping[str, str]) -> Optional[str]:
    """The playback session the caller names, or ``None`` if it does not name a usable one."""
    raw = (headers.get(PLAYBACK_SESSION_HEADER) or "").strip()
    return raw if PLAYBACK_SESSION_RE.fullmatch(raw) else None


def unbound_advice_fields() -> dict:
    """The three binding keys, spelled out for an answer no session produced.

    The governor fallback in the capabilities route knows the process and nothing about who is
    watching, so it publishes the binding it can stand behind instead of leaving the client to
    assume the reserve it reads was counted for the film in front of it.
    """
    return {
        "advice_scope": "global",
        "advice_bound": False,
        "advice_item_id": None,
    }
