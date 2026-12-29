"""Unified Telegram channel access probe, error classification, and multi-account aggregation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from typing import Any, Optional

from common import db
from common.config import get_telegram_metadata_timeout
from common.managed_sources import canonical_channel_id, channel_aliases
from resolver.providers.telegram_account_store import (
    TelegramChannelStateRecord,
    get_channel_access_state,
    list_accounts,
    list_channel_access,
    save_channel_access_state,
    set_channel_access,
)
from resolver.providers.telegram_authorization import authorized_account_ids
from resolver.providers.telegram_message_cache import (
    _client_session_key,
    _is_unknown_entity_error,
    _resolve_channel_entity,
)

logger = logging.getLogger(__name__)

CHANNEL_ACCESS_RECHECK_SECONDS = float(
    os.getenv("TELEGRAM_CHANNEL_RECHECK_SECONDS", "3600.0")
)
FULL_DENIAL_WINDOW_SECONDS = 3600.0
TRANSIENT_RETRY_DELAY_SECONDS = 300.0
EMPTY_MEDIA_REASON = "empty_media_confirmed"
KNOWN_POST_SAMPLE_SIZE = 3

ACCOUNT_ACCESS_DENIED_ERRORS = frozenset({
    "ChannelPrivateError",
    "ChatAdminRequiredError",
    "UserNotParticipantError",
    "UserBannedInChannelError",
    "ChannelBannedError",
    "UserKickedError",
    "ChatForbiddenError",
    "ChannelInvalidError",
    "PeerIdInvalidError",
    "UsernameInvalidError",
    "UsernameNotOccupiedError",
    "ChannelPublicGroupNaError",
})

CHANNEL_RESTRICTED_ERRORS = frozenset({
    "ChannelRestrictedError",
    "ChatRestrictedError",
})

SESSION_ERROR_NAMES = frozenset({
    "AuthKeyUnregisteredError",
    "SessionRevokedError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
    "UnauthorizedError",
})

# The subset with no transient reading: the server states the auth key itself is gone,
# so the session cannot serve any channel until it is re-created. UnauthorizedError is
# excluded because it also appears for a single rejected query on a live session.
SESSION_DEATH_NAMES = SESSION_ERROR_NAMES - {"UnauthorizedError"}

NETWORK_ERROR_NAMES = frozenset({
    "TimedOutError",
    "TimeoutError",
    "ServerError",
    "BadGatewayError",
    "ServiceUnavailableError",
    "InternalServerError",
    "ConnectionResetError",
    "BrokenPipeError",
    "ConnectionError",
    "NetworkError",
})

REASON_MESSAGES = {
    "": "Telegram read access confirmed.",
    "channel_private_unknown": "No access — reason unknown.",
    "account_channel_forbidden": "Telegram denied channel access for this account.",
    "account_read_banned": "Telegram confirmed a read ban for this account.",
    "account_read_denied": "Telegram denied read access for this account.",
    "invalid_channel_ref": "Channel identifier is invalid or unavailable for this account.",
    "channel_restricted": "Telegram confirmed channel-wide read restriction.",
    "flood_wait": "Telegram rate limit (FloodWait) active.",
    "timeout": "Telegram request timed out.",
    "transient_error": "Temporary Telegram or network error.",
    "session_error": "Telegram session is unavailable or unauthorized.",
    "entity_unresolved": "Channel entity could not be resolved in this session.",
    "no_enabled_accounts": "No enabled Telegram accounts are configured.",
    "legacy_unverified_denial": "Historical denial requires recheck.",
    EMPTY_MEDIA_REASON: "Telegram returned no videos and the sampled catalog posts were missing.",
}


def reason_message(reason_code: str, fallback: str = "") -> str:
    return REASON_MESSAGES.get(reason_code, fallback or "Telegram could not confirm read access.")


def classify_telegram_access_exception(exc: BaseException) -> tuple[str, str, bool, str]:
    """Classify a Telethon/provider exception into (status, reason_code, channel_wide, message).

    Never infers channel-wide restriction from generic CHANNEL_PRIVATE or missing
    session entities.
    """
    exc_type = type(exc).__name__

    seconds = getattr(exc, "seconds", None)
    if "floodwait" in exc_type.casefold() or seconds is not None:
        wait_s = int(seconds) if seconds else 30
        return "flood_wait", "flood_wait", False, f"Telegram rate limit (FloodWait {wait_s}s)."

    if exc_type in CHANNEL_RESTRICTED_ERRORS:
        return "no_access", "channel_restricted", True, REASON_MESSAGES["channel_restricted"]

    if exc_type == "ChannelPrivateError":
        return "no_access", "channel_private_unknown", False, REASON_MESSAGES["channel_private_unknown"]

    if exc_type in {
        "UserBannedInChannelError",
        "ChannelBannedError",
        "UserKickedError",
    }:
        return "no_access", "account_read_banned", False, REASON_MESSAGES["account_read_banned"]

    if exc_type in {
        "UserNotParticipantError",
        "ChatForbiddenError",
        "ChatAdminRequiredError",
    }:
        return "no_access", "account_read_denied", False, REASON_MESSAGES["account_read_denied"]

    if exc_type in {
        "ChannelInvalidError",
        "PeerIdInvalidError",
        "UsernameInvalidError",
        "UsernameNotOccupiedError",
        "ChannelPublicGroupNaError",
    }:
        return "unknown", "entity_unresolved", False, REASON_MESSAGES["entity_unresolved"]

    if exc_type in SESSION_ERROR_NAMES:
        return "temporary_error", "session_error", False, REASON_MESSAGES["session_error"]

    if isinstance(exc, (OSError, asyncio.TimeoutError, TimeoutError)) or exc_type in NETWORK_ERROR_NAMES:
        code = "timeout" if "timeout" in exc_type.casefold() or isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else "transient_error"
        return "temporary_error", code, False, REASON_MESSAGES[code]

    if isinstance(exc, ValueError) and _is_unknown_entity_error(exc):
        return "unknown", "entity_unresolved", False, REASON_MESSAGES["entity_unresolved"]

    return "temporary_error", "transient_error", False, REASON_MESSAGES["transient_error"]


def has_definitive_global_restriction_reason(entity: Any) -> bool:
    """Return True only when entity carries non-sensitive, non-empty all-platform restriction metadata."""
    if getattr(entity, "restricted", False) is not True:
        return False
    reasons = getattr(entity, "restriction_reason", None) or ()
    for reason_obj in reasons:
        platform = str(getattr(reason_obj, "platform", "") or "").strip().lower()
        reason = str(getattr(reason_obj, "reason", "") or "").strip().lower()
        if platform == "all" and reason and reason != "sensitive":
            return True
    return False


def inspect_channel_entity_access(entity: Any) -> Optional[tuple[str, str, bool, str]]:
    """Inspect a resolved Telethon entity for explicit account-level access restrictions.

    Never short-circuits on ``entity.restricted`` alone (e.g. ``sensitive`` age-gated
    flags); callers must still run the bounded ``get_messages(limit=1)`` read check.
    """
    if entity is None:
        return "unknown", "entity_unresolved", False, REASON_MESSAGES["entity_unresolved"]
    if type(entity).__name__ == "ChannelForbidden":
        return "no_access", "account_channel_forbidden", False, REASON_MESSAGES["account_channel_forbidden"]
    banned_rights = getattr(entity, "banned_rights", None)
    if getattr(banned_rights, "view_messages", False) is True:
        return "no_access", "account_read_banned", False, REASON_MESSAGES["account_read_banned"]
    return None


def _previous_account_status(account_id: str, canon_channel: str) -> Optional[str]:
    records = list_channel_access(account_id=account_id, channel_id=canon_channel)
    return records[0].access_status if records else None


def _sample_known_video_posts(channel_id: str) -> tuple[int, ...] | None:
    """Find recent imported posts for an independent history-empty check."""
    aliases = sorted(channel_aliases(channel_id))
    try:
        with db.connection(connect_timeout=3) as conn:
            rows = conn.execute(
                """
                WITH channel_posts AS (
                    SELECT id FROM videos WHERE provider='telegram' AND split_part(id, ':', 2) = ANY(%s)
                    UNION ALL
                    SELECT source_id FROM video_sources
                    WHERE provider='telegram' AND channel_id = ANY(%s)
                )
                SELECT DISTINCT split_part(id, ':', 3)::bigint AS post_id FROM channel_posts
                WHERE split_part(id, ':', 3) ~ '^[0-9]{1,15}$'
                ORDER BY post_id DESC LIMIT %s
                """,
                (aliases, aliases, KNOWN_POST_SAMPLE_SIZE),
            ).fetchall()
    except Exception:
        logger.warning("Could not load known Telegram posts for %s", channel_id, exc_info=True)
        return None
    return tuple(int(row[0]) for row in rows)


async def _channel_has_video(client, entity, known_posts: tuple[int, ...]) -> bool:
    from telethon.tl.types import InputMessagesFilterVideo, MessageEmpty

    if await client.get_messages(entity, filter=InputMessagesFilterVideo(), limit=1):
        return True
    if len(known_posts) < KNOWN_POST_SAMPLE_SIZE:
        raise ValueError("Not enough known posts to verify empty video history")
    messages = await client.get_messages(entity, ids=list(known_posts))
    if len(messages) != len(known_posts):
        raise ValueError("Telegram did not answer for every sampled post")
    return any(
        message is not None and not isinstance(message, MessageEmpty) for message in messages
    )


async def probe_single_account_channel_access(
    client: Any,
    account_id: str,
    channel_id: str,
    *,
    router: Any = None,
    known_posts: tuple[int, ...] | None = (),
    verify_media: bool = False,
) -> dict[str, Any]:
    """Run the unified entity-resolution + dialog-refresh + 1-message read check for one account."""
    canon = canonical_channel_id(str(channel_id).strip())
    client_key = _client_session_key(client, account_id)
    now = datetime.now(timezone.utc)
    prev_status = _previous_account_status(account_id, canon)
    entity = None
    try:
        if known_posts is None and not verify_media:
            raise RuntimeError("The channel's previous media evidence could not be rechecked")
        entity = await _resolve_channel_entity(client, str(channel_id).strip(), client_key, force_warmup=True)
        entity_issue = inspect_channel_entity_access(entity)
        if entity_issue is not None:
            status, code, channel_wide, msg = entity_issue
            set_channel_access(
                account_id, canon, status, msg,
                reason_code=code, recheck_required=False,
            )
            return {
                "account_id": account_id,
                "status": status,
                "reason_code": code,
                "channel_wide_restricted": channel_wide,
                "message": msg,
                "checked_at": now.isoformat(),
                "flood_wait_seconds": None,
            }
        empty_media = False
        if verify_media or (known_posts and len(known_posts) >= KNOWN_POST_SAMPLE_SIZE):
            empty_media = not await asyncio.wait_for(
                _channel_has_video(client, entity, known_posts or ()), timeout=get_telegram_metadata_timeout(),
            )
        else:
            await asyncio.wait_for(
                client.get_messages(entity, limit=1), timeout=get_telegram_metadata_timeout(),
            )
        reason = EMPTY_MEDIA_REASON if empty_media else ""
        set_channel_access(
            account_id, canon, "accessible", "",
            reason_code=reason, recheck_required=False,
        )
        if router is not None:
            record_success = getattr(router, "record_channel_success", None)
            if callable(record_success):
                record_success(account_id, canon)
        return {
            "account_id": account_id,
            "status": "no_media" if empty_media else "accessible",
            "reason_code": reason,
            "channel_wide_restricted": False,
            "message": REASON_MESSAGES[reason],
            "checked_at": now.isoformat(),
            "flood_wait_seconds": None,
        }
    except Exception as exc:
        if router is not None:
            router.handle_request_exception(account_id, canon, exc)
        status, code, channel_wide, msg = classify_telegram_access_exception(exc)
        if status == "no_access" and not channel_wide and entity is not None and has_definitive_global_restriction_reason(entity):
            channel_wide = True
            code = "channel_restricted"
            msg = REASON_MESSAGES["channel_restricted"]
        wait_seconds = getattr(exc, "seconds", None)
        # Preserve last confirmed status for transient/unresolved/flood_wait errors.
        persisted_status = status
        if status in ("temporary_error", "unknown", "flood_wait") and prev_status == "accessible":
            persisted_status = "accessible"
        set_channel_access(
            account_id, canon, persisted_status, msg,
            reason_code=code, recheck_required=(status in ("temporary_error", "unknown", "flood_wait")),
        )
        return {
            "account_id": account_id,
            "status": status,
            "reason_code": code,
            "channel_wide_restricted": channel_wide,
            "message": msg,
            "checked_at": now.isoformat(),
            "flood_wait_seconds": int(wait_seconds) if wait_seconds else None,
        }


async def probe_channel_access_across_accounts(  # noqa: C901
    channel_id: str,
    *,
    router: Any = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Check a channel across all enabled Telegram accounts and update durable channel state."""
    from resolver.providers.telegram_router import get_telegram_router

    active_router = router or get_telegram_router()
    canon = canonical_channel_id(str(channel_id).strip())
    now_dt = now or datetime.now(timezone.utc)

    existing_state = get_channel_access_state(canon)
    if existing_state and existing_state.status == "withdrawn":
        return {
            "channel_id": str(channel_id).strip(),
            "canonical_channel_id": canon,
            "status": "inaccessible",
            "channel_status": "withdrawn",
            "reason_code": existing_state.reason_code or "channel_restricted",
            "message": existing_state.reason_detail or REASON_MESSAGES["channel_restricted"],
            "checked_at": (existing_state.last_checked_at or now_dt).isoformat(),
            "decision_at": existing_state.to_dict()["decision_at"],
            "accounts": [],
        }

    accounts = [acc for acc in await asyncio.to_thread(list_accounts) if acc.enabled]
    if not accounts:
        state = existing_state or TelegramChannelStateRecord(channel_id=canon)
        state.last_checked_at = now_dt
        state.updated_at = now_dt
        state.reason_code = state.reason_code or "no_enabled_accounts"
        state.reason_detail = REASON_MESSAGES["no_enabled_accounts"]
        save_channel_access_state(state)
        return {
            "channel_id": str(channel_id).strip(),
            "canonical_channel_id": canon,
            "status": "unknown" if state.status not in ("hidden", "withdrawn") else state.status,
            "channel_status": state.status,
            "reason_code": state.reason_code,
            "message": REASON_MESSAGES["no_enabled_accounts"],
            "checked_at": now_dt.isoformat(),
            "decision_at": state.to_dict()["decision_at"],
            "accounts": [],
        }

    authorized = set(await authorized_account_ids([acc.account_id for acc in accounts]))
    known_posts = await asyncio.to_thread(_sample_known_video_posts, str(channel_id).strip())
    verify_media = bool(existing_state and existing_state.reason_code == EMPTY_MEDIA_REASON)

    async def _probe_account(acc) -> dict[str, Any]:
        a_id = acc.account_id
        if active_router.is_account_cooling_down(a_id):
            wait_s = int(active_router.get_cooldown_remaining(a_id))
            msg = f"Telegram rate limit (FloodWait {wait_s}s)."
            prev_acc = _previous_account_status(a_id, canon)
            persisted = "accessible" if prev_acc == "accessible" else "flood_wait"
            set_channel_access(a_id, canon, persisted, msg, reason_code="flood_wait", recheck_required=True)
            return {
                "account_id": a_id,
                "label": acc.label or a_id,
                "status": "flood_wait",
                "reason_code": "flood_wait",
                "channel_wide_restricted": False,
                "message": msg,
                "checked_at": now_dt.isoformat(),
                "flood_wait_seconds": wait_s,
            }
        if a_id not in authorized:
            msg = REASON_MESSAGES["session_error"]
            return {
                "account_id": a_id,
                "label": acc.label or a_id,
                "status": "temporary_error",
                "reason_code": "session_error",
                "channel_wide_restricted": False,
                "message": msg,
                "checked_at": now_dt.isoformat(),
                "flood_wait_seconds": None,
            }
        try:
            client = await active_router.get_client_for_account(a_id)
            res = await probe_single_account_channel_access(
                client, a_id, str(channel_id).strip(), router=active_router, known_posts=known_posts,
                verify_media=verify_media,
            )
            res["label"] = acc.label or a_id
            return res
        except Exception as exc:
            status, code, channel_wide, msg = classify_telegram_access_exception(exc)
            return {
                "account_id": a_id,
                "label": acc.label or a_id,
                "status": status,
                "reason_code": code,
                "channel_wide_restricted": channel_wide,
                "message": msg,
                "checked_at": now_dt.isoformat(),
                "flood_wait_seconds": None,
            }

    gathered = await asyncio.gather(*(_probe_account(acc) for acc in accounts), return_exceptions=True)
    account_results: list[dict[str, Any]] = []
    for acc, outcome in zip(accounts, gathered):
        if isinstance(outcome, BaseException):
            status, code, channel_wide, msg = classify_telegram_access_exception(outcome)
            account_results.append({
                "account_id": acc.account_id,
                "label": acc.label or acc.account_id,
                "status": status,
                "reason_code": code,
                "channel_wide_restricted": channel_wide,
                "message": msg,
                "checked_at": now_dt.isoformat(),
                "flood_wait_seconds": None,
            })
        else:
            account_results.append(outcome)

    prev = get_channel_access_state(canon) or TelegramChannelStateRecord(channel_id=canon)
    any_accessible = any(r["status"] == "accessible" for r in account_results)
    all_denied = bool(account_results) and all(r["status"] == "no_access" for r in account_results)
    all_media_missing = bool(account_results) and all(r["status"] == "no_media" for r in account_results)
    any_channel_restricted = any(r.get("channel_wide_restricted") for r in account_results)

    report_reason = None
    if any_accessible:
        next_state = TelegramChannelStateRecord(
            channel_id=canon,
            status="accessible",
            reason_code="",
            reason_detail="",
            consecutive_full_denials=0,
            first_denial_at=None,
            last_denial_at=prev.last_denial_at,
            last_confirmed_at=now_dt,
            last_checked_at=now_dt,
            next_retry_at=None,
            withdrawn_at=None,
            updated_at=now_dt,
        )
        ui_status = "accessible"
        ui_message = REASON_MESSAGES[""]
    elif all_denied and any_channel_restricted:
        next_state = TelegramChannelStateRecord(
            channel_id=canon,
            status="withdrawn",
            reason_code="channel_restricted",
            reason_detail=REASON_MESSAGES["channel_restricted"],
            consecutive_full_denials=prev.consecutive_full_denials + 1,
            first_denial_at=prev.first_denial_at or now_dt,
            last_denial_at=now_dt,
            last_confirmed_at=prev.last_confirmed_at,
            last_checked_at=now_dt,
            next_retry_at=None,
            withdrawn_at=prev.withdrawn_at or now_dt,
            updated_at=now_dt,
        )
        ui_status = "inaccessible"
        ui_message = REASON_MESSAGES["channel_restricted"]
    elif all_denied or all_media_missing:
        primary_reason = next((r["reason_code"] for r in account_results if r["reason_code"]), "channel_private_unknown")
        primary_detail = next((r["message"] for r in account_results if r["message"]), REASON_MESSAGES["channel_private_unknown"])
        confirmed_since_first = bool(
            prev.last_confirmed_at and prev.first_denial_at and prev.last_confirmed_at > prev.first_denial_at
        )
        reason_changed = (prev.reason_code == EMPTY_MEDIA_REASON) != all_media_missing
        if prev.consecutive_full_denials == 0 or prev.first_denial_at is None or confirmed_since_first or reason_changed:
            next_denials = 1
            first_denial = now_dt
            next_status = prev.status if prev.status in ("accessible", "hidden") else "unknown"
            # Do not block an accessible channel from syncing for an hour after a single denial.
            next_retry = None if next_status == "accessible" else now_dt + timedelta(seconds=FULL_DENIAL_WINDOW_SECONDS)
        elif (now_dt - prev.first_denial_at).total_seconds() >= FULL_DENIAL_WINDOW_SECONDS:
            next_denials = prev.consecutive_full_denials + 1
            first_denial = prev.first_denial_at
            next_status = "hidden"
            next_retry = now_dt + timedelta(seconds=CHANNEL_ACCESS_RECHECK_SECONDS)
        else:
            next_denials = prev.consecutive_full_denials
            first_denial = prev.first_denial_at
            next_status = prev.status if prev.status in ("accessible", "hidden") else "unknown"
            next_retry = None if next_status == "accessible" else prev.first_denial_at + timedelta(seconds=FULL_DENIAL_WINDOW_SECONDS)

        next_state = TelegramChannelStateRecord(
            channel_id=canon,
            status=next_status,
            reason_code=primary_reason,
            reason_detail=primary_detail,
            consecutive_full_denials=next_denials,
            first_denial_at=first_denial,
            last_denial_at=now_dt,
            last_confirmed_at=prev.last_confirmed_at,
            last_checked_at=now_dt,
            next_retry_at=next_retry,
            withdrawn_at=None,
            updated_at=now_dt,
        )
        ui_status = "unknown" if all_media_missing and next_status != "hidden" else "inaccessible"
        ui_message = primary_detail
    else:
        # Transient error / FloodWait / session issue / unresolved entity:
        # preserve last confirmed state and schedule retry respecting FloodWait.
        max_wait = max((int(r.get("flood_wait_seconds") or 0) for r in account_results), default=0)
        delay_seconds = max(max_wait, int(TRANSIENT_RETRY_DELAY_SECONDS))
        inconclusive = next((r for r in account_results if r["status"] in {"unknown", "temporary_error", "flood_wait"}), None)
        primary_reason = (inconclusive or {}).get("reason_code") or "transient_error"
        primary_detail = (inconclusive or {}).get("message") or REASON_MESSAGES["transient_error"]
        next_state = TelegramChannelStateRecord(
            channel_id=canon,
            status=prev.status or "unknown",
            reason_code=prev.reason_code if prev.reason_code == EMPTY_MEDIA_REASON else primary_reason,
            reason_detail=prev.reason_detail if prev.reason_code == EMPTY_MEDIA_REASON else primary_detail,
            consecutive_full_denials=prev.consecutive_full_denials,
            first_denial_at=prev.first_denial_at,
            last_denial_at=prev.last_denial_at,
            last_confirmed_at=prev.last_confirmed_at,
            last_checked_at=now_dt,
            next_retry_at=now_dt + timedelta(seconds=delay_seconds),
            withdrawn_at=prev.withdrawn_at,
            updated_at=now_dt,
        )
        ui_status = "unknown"
        ui_message = primary_detail
        report_reason = primary_reason

    save_channel_access_state(next_state)
    return {
        "channel_id": str(channel_id).strip(),
        "canonical_channel_id": canon,
        "status": ui_status,
        "channel_status": next_state.status,
        "reason_code": report_reason or next_state.reason_code,
        "message": ui_message,
        "checked_at": now_dt.isoformat(),
        "decision_at": next_state.to_dict()["decision_at"],
        "accounts": account_results,
    }
