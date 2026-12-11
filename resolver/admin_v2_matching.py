"""Catalog matching funnel API for Admin v2."""

import logging

from fastapi import APIRouter, Query, Request

from resolver.admin_v2_errors import V2ErrorRoute

logger = logging.getLogger(__name__)


def _route_overview(router, admin):
    @router.get("/api/v2/matching/overview")
    async def overview(request: Request, channels: int = Query(8, ge=1, le=50),
                       strategies: int = Query(12, ge=1, le=50)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common.matching_overview import matching_overview
            return await admin.asyncio.to_thread(
                matching_overview, admin.HUB_DB_URL, channels=channels, strategies=strategies,
            )
        except Exception:
            logger.warning("Request failed in matching overview", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Matching overview is unavailable."},
                                      status_code=503)


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_overview(router, admin)
    return router
