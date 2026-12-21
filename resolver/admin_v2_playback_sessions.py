"""Sanitized Admin V2 playback session diagnostics endpoint."""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Request

from common import db
from resolver.admin_v2_errors import V2ErrorRoute
from resolver.playback_session_diagnostics import read_playback_sessions

logger = logging.getLogger(__name__)


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)

    @router.get("/api/v2/playback/sessions")
    async def list_playback_sessions(
        request: Request,
        limit: int = 25,
        offset: int = 0,
        root_cause: Optional[str] = None,
        client_platform: Optional[str] = None,
    ):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."}, status_code=403)

        def _query():
            with db.connection(admin.HUB_DB_URL, connect_timeout=3) as conn:
                return read_playback_sessions(
                    conn,
                    limit=limit,
                    offset=offset,
                    root_cause=root_cause,
                    client_platform=client_platform,
                )

        try:
            return await asyncio.to_thread(_query)
        except Exception:
            logger.warning("Playback session diagnostics query failed", exc_info=True)
            return admin.JSONResponse(
                {"ok": False, "error": "Playback session diagnostics are unavailable."},
                status_code=503,
            )

    return router
