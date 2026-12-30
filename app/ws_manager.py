"""
WebSocket connection manager for chat messages and notifications.
"""
import asyncio
import json
import logging
from time import time
from typing import Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app import database
from app.logging_config import log_event
from app.models import User

logger = logging.getLogger(__name__)

WS_EVENT_SEND_CHAT_MESSAGE = 'ws_event_send_chat_message' #发送聊天消息
WS_EVENT_USER_ASSETS_CHANGED = 'ws_event_user_assets_changed' #用户资产发生变化
WS_EVENT_NEW_USER_REWARD = 'ws_event_new_user_reward' #新用户奖励
WS_EVENT_USER_BE_FOLLOWED = 'ws_event_user_be_followed' #用户被关注
WS_EVENT_USER_BE_LIKED = 'ws_event_user_be_liked' #用户被点赞
WS_EVENT_USER_SOCIAL_COUNTS_CHANGED = 'ws_event_user_social_counts_changed'
WS_SESSION_REPLACED = 4409
FOREGROUND_TTL = 35  # Clients pulse every 30 seconds while resumed.


class WSManager:
    """Track sockets by account and login session, including reconnect overlap."""

    def __init__(self):
        self._connections: dict[int, dict[WebSocket, str]] = {}
        self._presence_keys: dict[tuple[int, str], str] = {}
        self._foreground: dict[WebSocket, tuple[str, float]] = {}
        self._android_call_alerts: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, user_id: int, websocket: WebSocket, session_id: str) -> None:
        async with self._lock:
            self._presence_keys.setdefault((user_id, session_id), uuid4().hex)
            self._connections.setdefault(user_id, {})[websocket] = session_id

    async def disconnect(self, user_id: int, websocket: WebSocket) -> None:
        from app.presence_subscriptions import presence_subscriptions
        presence_subscriptions.discard(websocket)
        async with self._lock:
            self._foreground.pop(websocket, None)
            self._android_call_alerts.discard(websocket)
            sockets = self._connections.get(user_id)
            if sockets:
                sid = sockets.pop(websocket, None)
                if sid is not None and sid not in sockets.values():
                    self._presence_keys.pop((user_id, sid), None)
                if not sockets:
                    self._connections.pop(user_id, None)

    def is_connected(self, user_id: int, websocket: WebSocket, session_id: str) -> bool:
        return self._connections.get(user_id, {}).get(websocket) == session_id

    def is_online(self, user_id: int) -> bool:
        return bool(self._connections.get(user_id))

    def is_session_online(self, user_id: int, session_id: str | None) -> bool:
        return bool(session_id and session_id in self._connections.get(user_id, {}).values())

    def session_presence_key(self, user_id: int, session_id: str | None) -> str | None:
        return self._presence_keys.get((user_id, session_id)) if session_id else None

    def enable_android_call_alerts(self, user_id: int, session_id: str, websocket: WebSocket) -> None:
        if self.is_connected(user_id, websocket, session_id):
            self._android_call_alerts.add(websocket)

    def has_android_call_alerts(self, user_id: int, session_id: str | None) -> bool:
        return bool(session_id and any(sid == session_id and ws in self._android_call_alerts
                                       for ws, sid in self._connections.get(user_id, {}).items()))

    def observe_foreground(self, user_id: int, session_id: str, websocket: WebSocket, phase: str) -> None:
        if not self.is_connected(user_id, websocket, session_id):
            return
        if phase == 'stop':
            self._foreground.pop(websocket, None)
            return
        at = time()
        previous = self._foreground.get(websocket)
        uninterrupted = previous and 0 <= at - previous[1] <= FOREGROUND_TTL and phase == 'pulse'
        self._foreground[websocket] = (previous[0] if uninterrupted else uuid4().hex, at)

    def foreground_evidence(self, user_id: int, session_id: str | None) -> tuple[str, float] | None:
        at = time()
        samples = (self._foreground[ws] for ws, sid in self._connections.get(user_id, {}).items()
                   if sid == session_id and ws in self._foreground)
        return max((point for point in samples if 0 <= at - point[1] <= FOREGROUND_TTL),
                   key=lambda point: point[1], default=None)

    def online_user_ids(self) -> set[int]:
        return set(self._connections)

    async def revoke_session(self, user_id: int, session_id: str) -> None:
        async with self._lock:
            self._presence_keys.pop((user_id, session_id), None)
            sockets = self._connections.get(user_id)
            if not sockets:
                return
            revoked = [ws for ws, sid in sockets.items() if sid == session_id]
            for ws in revoked:
                self._foreground.pop(ws, None)
                self._android_call_alerts.discard(ws)
                sockets.pop(ws)
            if not sockets:
                self._connections.pop(user_id)

        # Detach before closing; an in-flight reconnect can register independently.
        from app.presence_subscriptions import presence_subscriptions
        for ws in revoked:
            presence_subscriptions.discard(ws)
            try:
                await asyncio.wait_for(ws.close(code=WS_SESSION_REPLACED), timeout=3)
            except (OSError, RuntimeError, WebSocketDisconnect, TimeoutError):
                pass  # The peer may already have disconnected.

    async def revalidate_connections(self) -> None:
        """Close idle sockets revoked by a login on another worker."""
        snapshot = [(uid, set(sockets.values())) for uid, sockets in self._connections.items()]
        for start in range(0, len(snapshot), 500):
            batch = snapshot[start:start + 500]
            async with database.AsyncSessionLocal() as db:
                rows = await db.execute(select(User.user_id, User.login_session_id).where(
                    User.user_id.in_([uid for uid, _ in batch])))
                current = {uid: sid for uid, sid in rows}
            for uid, session_ids in batch:
                for sid in session_ids - {current.get(uid)}:
                    await self.revoke_session(uid, sid)

    async def monitor_sessions(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.revalidate_connections()
            except SQLAlchemyError:
                log_event(logger, logging.WARNING, "websocket.session_check_failed", exc_info=True)

    async def send_to_user(self, user_id: int, event: str, data: Any) -> int:
        """Send only to the active login, even before remote revocation is polled."""
        sockets = list((self._connections.get(user_id) or {}).items())
        if not sockets:
            return 0
        try:
            async with database.AsyncSessionLocal() as db:
                current = await db.scalar(select(User.login_session_id).where(User.user_id == user_id))
        except SQLAlchemyError:
            log_event(logger, logging.WARNING, "websocket.session_check_failed", user_id=user_id, exc_info=True)
            return 0

        for session_id in {sid for _, sid in sockets if sid != current}:
            await self.revoke_session(user_id, session_id)

        payload = json.dumps({"event": event, "data": data}, ensure_ascii=False)
        delivered = 0
        for ws, session_id in sockets:
            if session_id != current or self._connections.get(user_id, {}).get(ws) != session_id:
                continue
            try:
                await ws.send_text(payload)
                delivered += 1
            except Exception as e:
                log_event(logger, logging.WARNING, "websocket.send_failed", user_id=user_id, error_type=type(e).__name__)
                await self.disconnect(user_id, ws)
        return delivered


ws_manager = WSManager()
