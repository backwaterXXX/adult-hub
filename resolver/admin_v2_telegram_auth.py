"""Admin v2 Telegram web authentication endpoints."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from resolver.admin_v2_errors import V2ErrorRoute
from resolver.providers.telegram_account import DEFAULT_ACCOUNT_ID, validate_account_id
from resolver.providers.telegram_login import get_telegram_login_manager

logger = logging.getLogger(__name__)


def _json_resp(admin: Any, content: Any, status_code: int = 200) -> Any:
    factory = getattr(admin, "JSONResponse", None) or JSONResponse
    return factory(content, status_code=status_code)


# HTTP status for each refusal code of the replace-unauthorized-session action.
_REPLACE_ERROR_STATUS = {
    "invalid_account_id": 400,
    "not_found": 404,
    "account_disabled": 409,
    "login_in_progress": 409,
    "no_session_file": 409,
    "session_authorized": 409,
    "check_failed": 503,
    "move_failed": 500,
}


def _validate_endpoint_account(account_id_raw: Any, admin: Any):
    """Validate account_id format for Admin web endpoints."""
    raw_str = str(account_id_raw or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
    try:
        valid_id = validate_account_id(raw_str)
    except ValueError as exc:
        return None, _json_resp(
            admin,
            {"ok": False, "code": "invalid_account_id", "error": str(exc)},
            status_code=400,
        )
    return valid_id, None


def _internal_token(admin: Any) -> str:
    """Return the token guarding resolver-internal service routes."""
    raw = os.getenv("INTERNAL_API_TOKEN")
    if raw is None or raw == "":
        raw = admin._write_token() or ""
    return str(raw).strip()


def _verify_internal_access(admin: Any, request: Request, *, require_token: bool = False):
    """Authorize a call from another service (sync) to an internal route.

    The internal routes expose account/session state and used to be reachable
    by any client that could open the published resolver port. A shared service
    token is required. When no token is configured (private, pre-upgrade
    installs) only loopback callers are accepted, so publishing the port still
    does not expose them to the LAN.
    """
    token = _internal_token(admin)
    if token:
        supplied = request.headers.get("x-internal-token", "").strip()
        if not supplied:
            scheme, _, value = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() == "bearer":
                supplied = value.strip()
        if supplied and hmac.compare_digest(supplied.encode(), token.encode()):
            return None
        return _json_resp(
            admin,
            {"ok": False, "error": "Internal API access denied."},
            status_code=403,
        )
    client = getattr(getattr(request, "client", None), "host", "") or ""
    if not require_token and client in ("127.0.0.1", "::1", "localhost", "testclient", "testserver"):
        return None
    return _json_resp(
        admin,
        {"ok": False, "error": "Internal API access denied."},
        status_code=403,
    )


def _verify_write_access(admin: Any, request: Request):
    """Verify write authorization and CSRF protection for sensitive Telegram auth mutations."""
    if admin._admin_blocked(request):
        return _json_resp(admin, {"error": "Admin is only available locally."}, status_code=403)

    if not getattr(admin, "ENABLE_ADMIN", True):
        return _json_resp(admin, {"error": "Admin actions are disabled.", "read_only": True}, status_code=403)

    from resolver import admin_security

    if not admin_security.write_authorized(
        request,
        blocked=admin._admin_blocked(request),
        public=admin.ADMIN_PUBLIC,
    ):
        return _json_resp(admin, {"error": "Matching Origin required.", "read_only": False}, status_code=403)

    return None


async def _parse_json_body(request: Request) -> Dict[str, Any]:
    try:
        body = await request.body()
        if not body:
            return {}
        data = json.loads(body.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def _wake_sync_worker_if_possible(admin: Any) -> bool:
    if hasattr(admin, "_wake_worker") and callable(admin._wake_worker):
        try:
            admin._wake_worker("sync")
            logger.info("Signalled sync runner wake signal.")
            return True
        except Exception as exc:
            logger.warning("Could not wake sync runner: %s", exc)
            return False
    logger.info("Sync runner wake hook unavailable on admin module.")
    return False


async def _handle_internal_any_authorized(admin: Any) -> Any:
    """Report whether any enabled account is logged in. Used by the sync gate."""
    from resolver.providers.telegram_account_store import list_accounts
    from resolver.providers.telegram_authorization import authorized_account_ids

    try:
        accounts = await asyncio.to_thread(list_accounts)
        authorized = await authorized_account_ids([acc.account_id for acc in accounts])
    except Exception as exc:
        logger.warning("Telegram any-account authorization check failed (%s)", type(exc).__name__)
        return _json_resp(admin, {"ok": False, "error": "Telegram authorization check failed."}, status_code=503)
    return _json_resp(admin, {"ok": True, "authorized": bool(authorized), "accounts": authorized})


async def _handle_status(admin: Any, manager: Any, request: Request, account_id: str) -> Any:
    if admin._admin_blocked(request):
        client_host = getattr(getattr(request, "client", None), "host", "") or ""
        is_local = client_host in ("127.0.0.1", "::1", "localhost", "testclient", "testserver")
        if not is_local:
            return _json_resp(admin, {"error": "Admin is only available locally."}, status_code=403)
    account, err = _validate_endpoint_account(account_id, admin)
    if err:
        return err
    check_live_param = request.query_params.get("check_live", "true").lower() in ("true", "1", "yes")
    return await manager.get_status(account, check_live=check_live_param)


async def _handle_start(admin: Any, manager: Any, request: Request) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    data = await _parse_json_body(request)
    account, err = _validate_endpoint_account(data.get("account_id"), admin)
    if err:
        return err
    phone = str(data.get("phone") or "").strip()
    if not phone:
        return _json_resp(admin,
            {"ok": False, "code": "missing_phone", "error": "Phone number is required."},
            status_code=400,
        )
    res = await manager.start_login(phone, account_id=account)
    return _json_resp(admin, res, status_code=200 if res.get("ok") else 400)


async def _handle_code(admin: Any, manager: Any, request: Request) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    data = await _parse_json_body(request)
    account, err = _validate_endpoint_account(data.get("account_id"), admin)
    if err:
        return err
    code = str(data.get("code") or "").strip()
    if not code:
        return _json_resp(admin,
            {"ok": False, "code": "missing_code", "error": "Verification code is required."},
            status_code=400,
        )
    res = await manager.submit_code(code, account_id=account)
    if res.get("ok") and res.get("state") == "authorized":
        res["sync_notified"] = _wake_sync_worker_if_possible(admin)
    return _json_resp(admin, res, status_code=200 if res.get("ok") else 400)


async def _handle_password(admin: Any, manager: Any, request: Request) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    data = await _parse_json_body(request)
    account, err = _validate_endpoint_account(data.get("account_id"), admin)
    if err:
        return err
    password = data.get("password")
    if password is None or not isinstance(password, str) or len(password) == 0:
        return _json_resp(admin,
            {"ok": False, "code": "missing_password", "error": "2FA password is required."},
            status_code=400,
        )
    res = await manager.submit_password(password, account_id=account)
    if res.get("ok") and res.get("state") == "authorized":
        res["sync_notified"] = _wake_sync_worker_if_possible(admin)
    return _json_resp(admin, res, status_code=200 if res.get("ok") else 400)


async def _handle_resend(admin: Any, manager: Any, request: Request) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    data = await _parse_json_body(request)
    account, err = _validate_endpoint_account(data.get("account_id"), admin)
    if err:
        return err
    res = await manager.resend_code(account_id=account)
    return _json_resp(admin, res, status_code=200 if res.get("ok") else 400)


async def _handle_cancel(admin: Any, manager: Any, request: Request) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    data = await _parse_json_body(request)
    account, err = _validate_endpoint_account(data.get("account_id"), admin)
    if err:
        return err
    res = await manager.cancel_login(account_id=account)
    return _json_resp(admin, res, status_code=200)


async def _handle_list_accounts(admin: Any, manager: Any, request: Request) -> Any:
    if admin._admin_blocked(request):
        return _json_resp(admin, {"error": "Admin is only available locally."}, status_code=403)

    from resolver.providers.telegram_account_store import list_accounts, list_channel_access
    from resolver.providers.telegram_router import get_telegram_router

    router = get_telegram_router()
    check_live = request.query_params.get("check_live", "false").lower() in ("true", "1", "yes")

    accounts, access_records = await asyncio.gather(
        asyncio.to_thread(list_accounts),
        asyncio.to_thread(list_channel_access),
    )
    access_by_account: dict[str, list[dict]] = {}
    for r in access_records:
        access_by_account.setdefault(r.account_id, []).append(r.to_dict())

    account_list = []
    for acc in accounts:
        live_status = await manager.get_status(acc.account_id, check_live=check_live)
        cooldown_remaining = router.get_cooldown_remaining(acc.account_id)
        effective_status = "cooling_down" if cooldown_remaining > 0 else live_status.get("status", "unknown")
        if not acc.enabled:
            effective_status = "disabled"

        phone_mask = acc.phone_mask or live_status.get("phone_mask", "")
        metrics = router.get_account_metrics(acc.account_id)
        acc_channels = access_by_account.get(acc.account_id, [])
        accessible_count = sum(1 for c in acc_channels if c.get("access_status") == "accessible")
        inaccessible_count = sum(1 for c in acc_channels if c.get("access_status") in ("inaccessible", "no_access"))
        flood_count = sum(1 for c in acc_channels if c.get("access_status") == "flood_wait")

        account_list.append({
            "account_id": acc.account_id,
            "label": acc.label,
            "phone_mask": phone_mask,
            "enabled": acc.enabled,
            "status": effective_status,
            "authorized": bool(live_status.get("authorized", False)),
            "cooldown_seconds": cooldown_remaining,
            "has_session_file": bool(live_status.get("has_session_file", False)),
            "api_configured": bool(live_status.get("api_configured", True)),
            "metrics": metrics,
            "channel_summary": {
                "accessible": accessible_count,
                "inaccessible": inaccessible_count,
                "flood_wait": flood_count,
                "total": len(acc_channels),
            },
            "channels": acc_channels,
            "created_at": acc.created_at.isoformat() if acc.created_at else None,
            "updated_at": acc.updated_at.isoformat() if acc.updated_at else None,
        })

    return _json_resp(admin, {"ok": True, "accounts": account_list})


async def _handle_add_account(admin: Any, request: Request) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    data = await _parse_json_body(request)
    account_raw = data.get("account_id")
    account, err = _validate_endpoint_account(account_raw, admin)
    if err:
        return err

    from resolver.providers.telegram_account_store import create_account
    label = str(data.get("label") or "").strip() or account
    record = await asyncio.to_thread(create_account, account, label=label, enabled=True)
    if not record:
        return _json_resp(admin,
            {"ok": False, "code": "account_exists", "error": f"Account '{account}' already exists."},
            status_code=409,
        )

    return _json_resp(admin, {"ok": True, "account": record.to_dict()}, status_code=201)


async def _handle_update_account(admin: Any, request: Request, account_id: str) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    account, err = _validate_endpoint_account(account_id, admin)
    if err:
        return err

    from resolver.providers.telegram_account_store import get_account, update_account
    existing = await asyncio.to_thread(get_account, account)
    if not existing:
        return _json_resp(admin,
            {"ok": False, "code": "not_found", "error": f"Account '{account}' not found."},
            status_code=404,
        )

    data = await _parse_json_body(request)
    label = data.get("label")
    enabled = data.get("enabled")
    if enabled is not None:
        if not isinstance(enabled, bool):
            return _json_resp(admin,
                {"ok": False, "code": "invalid_enabled", "error": "Field 'enabled' must be a boolean."},
                status_code=400,
            )
    if label is not None:
        if not isinstance(label, str):
            return _json_resp(admin,
                {"ok": False, "code": "invalid_label", "error": "Field 'label' must be a string."},
                status_code=400,
            )
        label = label.strip() or existing.label

    updated = await asyncio.to_thread(update_account, account, label=label, enabled=enabled)
    return _json_resp(admin, {"ok": True, "account": updated.to_dict() if updated else existing.to_dict()})


async def _handle_delete_account(admin: Any, request: Request, account_id: str) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    account, err = _validate_endpoint_account(account_id, admin)
    if err:
        return err

    data = await _parse_json_body(request)
    confirmed = (
        data.get("confirm") is True
        or data.get("confirm_account_id") == account
        or request.query_params.get("confirm", "").lower() in ("true", "1", "yes")
    )
    if not confirmed:
        return _json_resp(admin,
            {
                "ok": False,
                "code": "confirmation_required",
                "error": f"Explicit confirmation is required to delete account '{account}'. Pass confirm: true.",
            },
            status_code=400,
        )

    from resolver.providers.telegram_account_store import delete_account
    from resolver.providers.telegram_authorization import invalidate as invalidate_account_authorization
    from resolver.providers.telegram_router import get_telegram_router

    router = get_telegram_router()
    await router.reset_account_client(account)
    try:
        deleted = await asyncio.to_thread(delete_account, account)
    except Exception as exc:
        return _json_resp(admin,
            {"ok": False, "code": "delete_failed", "error": f"Failed to delete account '{account}': {exc}"},
            status_code=500,
        )
    invalidate_account_authorization(account)
    if not deleted:
        return _json_resp(admin,
            {"ok": False, "code": "not_found", "error": f"Account '{account}' not found."},
            status_code=404,
        )
    return _json_resp(admin, {"ok": True, "account_id": account, "deleted": True})


async def _handle_test_account(admin: Any, manager: Any, request: Request, account_id: str) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    account, err = _validate_endpoint_account(account_id, admin)
    if err:
        return err

    from resolver.providers.telegram_config import _get_channels
    from resolver.providers.telegram_router import get_telegram_router

    router = get_telegram_router()
    status = await manager.get_status(account, check_live=True)
    channel_results = {}
    if status.get("authorized"):
        configured_channels = _get_channels() or []
        for ch in configured_channels:
            ch_status = await router.verify_channel_access(account, ch)
            channel_results[ch] = ch_status

    return _json_resp(admin, {
        "ok": True,
        "account_id": account,
        "authorized": bool(status.get("authorized", False)),
        "status": status.get("status", "unknown"),
        "channels": channel_results,
    })


async def _handle_replace_unauthorized_session(admin: Any, manager: Any, request: Request, account_id: str) -> Any:
    denied = _verify_write_access(admin, request)
    if denied:
        return denied
    account, err = _validate_endpoint_account(account_id, admin)
    if err:
        return err
    res = await manager.replace_unauthorized_session(account)
    status_code = 200 if res.get("ok") else _REPLACE_ERROR_STATUS.get(res.get("code"), 409)
    return _json_resp(admin, res, status_code=status_code)


async def _handle_channels_access(admin: Any, request: Request) -> Any:
    if admin._admin_blocked(request):
        return _json_resp(admin, {"error": "Admin is only available locally."}, status_code=403)

    import asyncio
    from resolver.providers.telegram_account_store import list_channel_access
    records = await asyncio.to_thread(list_channel_access)
    return _json_resp(admin, {"ok": True, "channels": [r.to_dict() for r in records]})


def _register_account_routes(router: APIRouter, admin: Any, manager: Any) -> None:
    @router.get("/api/v2/telegram/accounts")
    async def list_accounts_endpoint(request: Request):
        return await _handle_list_accounts(admin, manager, request)

    @router.post("/api/v2/telegram/accounts")
    async def add_account_endpoint(request: Request):
        return await _handle_add_account(admin, request)

    @router.patch("/api/v2/telegram/accounts/{account_id}")
    async def update_account_endpoint(request: Request, account_id: str):
        return await _handle_update_account(admin, request, account_id)

    @router.delete("/api/v2/telegram/accounts/{account_id}")
    async def delete_account_endpoint(request: Request, account_id: str):
        return await _handle_delete_account(admin, request, account_id)

    @router.post("/api/v2/telegram/accounts/{account_id}/test")
    async def test_account_endpoint(request: Request, account_id: str):
        return await _handle_test_account(admin, manager, request, account_id)

    @router.post("/api/v2/telegram/accounts/{account_id}/session/replace-unauthorized")
    async def replace_unauthorized_session_endpoint(request: Request, account_id: str):
        return await _handle_replace_unauthorized_session(admin, manager, request, account_id)

    @router.get("/api/v2/telegram/channels/access")
    async def channels_access_endpoint(request: Request):
        return await _handle_channels_access(admin, request)


async def _handle_internal_status(admin: Any, manager: Any, request: Request, account_id: str) -> Any:
    denied = _verify_internal_access(admin, request)
    if denied:
        return denied
    account, err = _validate_endpoint_account(account_id, admin)
    if err:
        return err
    check_live_param = request.query_params.get("check_live", "false").lower() in ("true", "1", "yes")
    return await manager.get_status(account, check_live=check_live_param)


def _register_auth_routes(router: APIRouter, admin: Any, manager: Any) -> None:  # noqa: C901
    @router.get("/api/v2/telegram/auth/status")
    async def get_status(request: Request, account_id: str = DEFAULT_ACCOUNT_ID):
        return await _handle_status(admin, manager, request, account_id)

    @router.get("/internal/telegram/auth/status")
    async def get_internal_status(request: Request, account_id: str = DEFAULT_ACCOUNT_ID):
        return await _handle_internal_status(admin, manager, request, account_id)

    @router.get("/internal/telegram/auth/any")
    async def get_internal_any_authorized(request: Request):
        denied = _verify_internal_access(admin, request)
        if denied:
            return denied
        return await _handle_internal_any_authorized(admin)

    @router.post("/internal/telegram/channels/check")
    async def internal_check_channel_access(request: Request):
        denied = _verify_internal_access(admin, request, require_token=True)
        if denied:
            return denied
        body = await request.json()
        channel_id = str((body or {}).get("source_id") or "").strip()
        if not channel_id:
            return _json_resp(admin, {"error": "source_id is required."}, status_code=400)
        from common.config import get_telegram_metadata_timeout
        from common.config_loader import load_config
        from common.managed_sources import canonical_channel_id
        from resolver.providers.telegram_channel_access import probe_channel_access_across_accounts
        import asyncio
        cfg = await asyncio.to_thread(load_config, str(admin.CONFIG_PATH))
        tg = cfg.get_source("telegram") if cfg else None
        canon = canonical_channel_id(channel_id)
        if not tg or not any(canonical_channel_id(ch.id) == canon for ch in tg.channels):
            return _json_resp(admin, {"error": "Channel is not configured."}, status_code=400)
        budget = max(20.0, float(get_telegram_metadata_timeout()) * 2.5 + 5.0)
        report = await asyncio.wait_for(probe_channel_access_across_accounts(channel_id), timeout=budget)
        return _json_resp(admin, {"ok": True, **report})

    @router.post("/internal/catalog/cache/clear")
    async def internal_clear_catalog_cache(request: Request):
        denied = _verify_internal_access(admin, request, require_token=True)
        if denied:
            return denied
        from resolver.catalog_cache import clear_query_caches
        clear_query_caches()
        return _json_resp(admin, {"ok": True})

    @router.post("/api/v2/telegram/auth/start")
    async def start_login(request: Request):
        return await _handle_start(admin, manager, request)

    @router.post("/api/v2/telegram/auth/code")
    async def submit_code(request: Request):
        return await _handle_code(admin, manager, request)

    @router.post("/api/v2/telegram/auth/password")
    async def submit_password(request: Request):
        return await _handle_password(admin, manager, request)

    @router.post("/api/v2/telegram/auth/resend")
    async def resend_code(request: Request):
        return await _handle_resend(admin, manager, request)

    @router.post("/api/v2/telegram/auth/cancel")
    async def cancel_login(request: Request):
        return await _handle_cancel(admin, manager, request)


def build_router(admin: Any) -> APIRouter:
    router = APIRouter(route_class=V2ErrorRoute)
    manager = get_telegram_login_manager()
    _register_account_routes(router, admin, manager)
    _register_auth_routes(router, admin, manager)
    return router
