"""ML run statistics route for the Admin v2 maintenance panel.

The skin only decides who may look and how a failure is reported; every figure
comes from ``common.ml_run_stats``, which runs one read-only transaction. There
is deliberately no POST here: the panel cannot start, stop, or apply anything.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from common.ml_run_stats import CHANNELS, DEFAULT_PERIOD, ml_run_statistics
from resolver.admin_v2_errors import V2ErrorRoute

logger = logging.getLogger(__name__)

_UNAVAILABLE_MESSAGE = "ML statistics could not be read. Nothing was started or changed."


def _failure(http_status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=http_status,
                        content={"ok": False, "error": code, "message": message})


def _read_denied(admin, request: Request) -> JSONResponse | None:
    """Refuse an unauthenticated read before a single query runs."""
    if admin._admin_blocked(request):
        return _failure(403, "forbidden", "Admin is only available locally.")
    return None


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)

    @router.get("/api/v2/ml/run-stats")
    async def ml_run_stats(
        request: Request,
        period: str = DEFAULT_PERIOD,
        channel: str = "all",
        date_from: str = "",
        date_to: str = "",
    ):
        denied = _read_denied(admin, request)
        if denied is not None:
            return denied
        if channel not in CHANNELS:
            return _failure(400, "invalid_channel",
                            f"channel must be one of {', '.join(sorted(CHANNELS))}.")
        try:
            return await asyncio.to_thread(
                ml_run_statistics, admin.HUB_DB_URL,
                period=period, channel=channel,
                date_from=date_from or None, date_to=date_to or None,
            )
        except ValueError as exc:
            # A bad period or range is the caller's mistake, not a server fault.
            return _failure(400, "invalid_window", str(exc))
        except Exception:
            logger.warning("Request failed in ml_run_stats", exc_info=True)
            return _failure(503, "statistics_unavailable", _UNAVAILABLE_MESSAGE)

    return router
