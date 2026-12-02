"""Account-scoped handoff between authenticated Adult Hub players."""

from contextlib import contextmanager
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from common.client_auth.service import AuthenticationFailed
from resolver.client_catalog import query_catalog_video_detail

router = APIRouter(prefix="/api/v1/handoff")


class Receiver(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    busy: bool


class Send(BaseModel):
    receiver_id: Annotated[str, Field(pattern=r"^sess_[0-9a-f]{32}$")]
    video_id: Annotated[str, Field(min_length=1, max_length=512)]
    position_seconds: Annotated[int, Field(strict=True, ge=0, le=604800)]


class Acknowledgment(BaseModel):
    status: Literal["started", "failed"]


@contextmanager
def authenticated(request):
    from resolver.desktop_api import _db_connection, _extract_bearer_token, _verify_client_session

    try:
        bearer = _extract_bearer_token(request)
        conn = _db_connection(request)
        try:
            with conn:
                yield conn, _verify_client_session(conn, bearer)
        finally:
            conn.close()
    except AuthenticationFailed as exc:
        raise HTTPException(401, str(exc)) from exc


@router.get("/receivers")
def receivers(request: Request):
    with authenticated(request) as (conn, session):
        rows = conn.execute("""
            SELECT r.session_id, r.name
            FROM client_playback_receivers r JOIN client_sessions s ON r.session_id = s.id
            WHERE s.user_id = %s AND s.id <> %s AND s.revoked_at IS NULL
              AND s.access_expires_at > now() AND r.available_until > now() AND NOT r.busy
              AND NOT (coalesce(r.status IN ('pending', 'claimed'), false) AND r.request_expires_at > now())
            ORDER BY r.name, r.session_id
        """, (session["user_id"], session["session_id"])).fetchall()
        return {"items": [{"id": row[0], "name": row[1]} for row in rows]}


@router.post("/send")
def send(request: Request, body: Send):
    with authenticated(request) as (conn, session):
        item = query_catalog_video_detail(conn, body.video_id, user_id=session["user_id"])
        if item is None:
            raise HTTPException(404, "Video unavailable")
        request_id = uuid4()
        row = conn.execute("""
            UPDATE client_playback_receivers r
            SET request_id = %s, sender_id = %s, video_id = %s, position_seconds = %s,
                status = 'pending', request_expires_at = now() + interval '40 seconds'
            FROM client_sessions s
            WHERE r.session_id = s.id AND s.id = %s AND s.user_id = %s AND s.id <> %s
              AND s.revoked_at IS NULL AND s.access_expires_at > now()
              AND r.available_until > now() AND NOT r.busy
              AND NOT (coalesce(r.status IN ('pending', 'claimed'), false) AND r.request_expires_at > now())
            RETURNING r.request_id
        """, (request_id, session["session_id"], item.id, body.position_seconds,
              body.receiver_id, session["user_id"], session["session_id"])).fetchone()
        if row is None:
            raise HTTPException(409, "Device unavailable or busy")
        return {"id": request_id}


@router.get("/status/{request_id}")
def status(request: Request, request_id: UUID):
    with authenticated(request) as (conn, session):
        row = conn.execute("""
            SELECT status FROM client_playback_receivers
            WHERE request_id = %s AND sender_id = %s AND request_expires_at > now()
        """, (request_id, session["session_id"])).fetchone()
        return {"status": row[0] if row else "expired"}


@router.put("/receive")
def receive(request: Request, body: Receiver):
    with authenticated(request) as (conn, session):
        session_id = session["session_id"]
        conn.execute("""
            INSERT INTO client_playback_receivers AS r (session_id, name, available_until, busy)
            VALUES (%s, %s, now() + interval '15 seconds', %s)
            ON CONFLICT (session_id) DO UPDATE SET
                name = excluded.name, available_until = excluded.available_until, busy = excluded.busy,
                status = CASE WHEN r.available_until <= now() AND r.status IN ('pending', 'claimed')
                              THEN 'failed' ELSE r.status END
        """, (session_id, body.name, body.busy))
        row = conn.execute("""
            UPDATE client_playback_receivers r
            SET status = CASE WHEN r.busy THEN 'failed' ELSE 'claimed' END
            FROM client_sessions s
            WHERE r.session_id = %s AND r.status = 'pending' AND r.request_expires_at > now()
              AND s.id = r.sender_id AND s.revoked_at IS NULL
            RETURNING r.request_id, r.video_id, r.position_seconds, r.status
        """, (session_id,)).fetchone()
        if not row or row[3] != "claimed":
            return {"command": None}
        return {"command": {"id": row[0], "video_id": row[1], "position_seconds": row[2]}}


@router.delete("/receive")
def stop_receiving(request: Request):
    with authenticated(request) as (conn, session):
        conn.execute("""
            UPDATE client_playback_receivers SET available_until = now(),
                status = CASE WHEN status IN ('pending', 'claimed') THEN 'failed' ELSE status END
            WHERE session_id = %s
        """, (session["session_id"],))
        return {"ok": True}


@router.put("/receive/{request_id}")
def acknowledge(request: Request, request_id: UUID, body: Acknowledgment):
    with authenticated(request) as (conn, session):
        row = conn.execute("""
            UPDATE client_playback_receivers
            SET status = %s, busy = %s
            WHERE session_id = %s AND request_id = %s AND (status = 'claimed' OR status = %s)
              AND request_expires_at > now()
            RETURNING request_id
        """, (body.status, body.status == "started", session["session_id"], request_id, body.status)).fetchone()
        if not row:
            raise HTTPException(409, "Handoff expired or unavailable")
        return {"ok": True}
