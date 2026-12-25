"""Cover-analysis statistics route for the Admin v2 ML panel.

Reads the private cover snapshot and a handful of live catalog counts, then
answers with aggregates only. There is no POST here and no parameter to accept:
the panel cannot ask for a film, a performer, a path or a period, so it cannot
be used to look anything up. Authentication is inherited from the admin token
middleware for ``/admin/api/v2/`` and re-checked here so a refused read never
opens a database connection.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from common.cover_ml_snapshot import cover_statistics
from resolver.admin_v2_errors import V2ErrorRoute

logger = logging.getLogger(__name__)

_UNAVAILABLE_MESSAGE = "Cover statistics could not be read. Nothing was started or changed."


def _failure(http_status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=http_status,
                        content={"ok": False, "error": code, "message": message})


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)

    @router.get("/api/v2/ml/cover-stats")
    async def ml_cover_stats(request: Request):
        if admin._admin_blocked(request):
            return _failure(403, "forbidden", "Admin is only available locally.")
        try:
            return await asyncio.to_thread(cover_statistics, admin.HUB_DB_URL)
        except Exception:
            # A snapshot path, a parse error or a query failure stays in the log:
            # the response must not repeat where a private file lives or why it broke.
            logger.warning("Request failed in ml_cover_stats", exc_info=True)
            return _failure(503, "cover_statistics_unavailable", _UNAVAILABLE_MESSAGE)

    return router
