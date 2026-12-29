"""AgentOS API v1 — Streaming & WebSocket Events routes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect, status

from backend.app.auth.service import AuthService
from backend.app.config.settings import settings
from backend.app.security.rate_limit import RateLimiter
from backend.app.services.event_service import EventService

events_v1 = APIRouter(prefix="/events", tags=["v1-events"])


@events_v1.websocket("/stream/{task_id}")
async def stream_task_events_ws(
    websocket: WebSocket,
    task_id: str,
    token: Optional[str] = Query(None),
    last_event_id: Optional[str] = Query(None),
):
    """
    Harden WebSocket streaming endpoint:
    - Verifies authentication token when AUTH_ENABLED is True
    - Enforces connection rate limits
    - Supports event replay from last_event_id for reconnecting clients
    """
    client_ip = websocket.client.host if websocket.client else "unknown"

    # Rate limit check for websocket handshakes
    try:
        RateLimiter.check_rate_limit(client_ip, domain="ws", limit=5, window_seconds=60)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Rate limit exceeded")
        return

    # Authentication verification
    if settings.AUTH_ENABLED:
        if not token:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Authentication token required")
            return
        user = AuthService.authenticate_key(token)
        if not user:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired session token")
            return

    if settings.AUTH_ENABLED:
        from backend.app.services.task_access_service import TaskAccessService
        try:
            TaskAccessService.require_task_access(task_id, user)
        except HTTPException:
            await websocket.close(code=1008, reason="Task not found")
            return
    await websocket.accept()
    try:
        # Send initial connection event
        await websocket.send_json({
            "event_type": "STREAM_CONNECTED",
            "task_id": task_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

        # Replay and tail the existing durable event log. Offset advances only
        # after delivery; reconnects replay until their acknowledged event ID.
        import asyncio
        offset = 0
        replaying = bool(last_event_id)
        while True:
            events = await asyncio.to_thread(EventService.list_events, task_id, 100, offset)
            for ev in events:
                offset += 1
                if replaying:
                    if ev.get("event_id") == last_event_id:
                        replaying = False
                    continue
                ev_data = dict(ev)
                if isinstance(ev_data.get("timestamp"), datetime):
                    ev_data["timestamp"] = ev_data["timestamp"].isoformat()
                await websocket.send_json(ev_data)
            if len(events) == 100:
                continue
            if replaying:
                # Cursor no longer exists: replay history; the client deduplicates.
                replaying = False
                offset = 0
                continue
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=0.5)
                if data == "ping":
                    await websocket.send_text("pong")
            except asyncio.TimeoutError:
                pass
    except WebSocketDisconnect:
        pass
