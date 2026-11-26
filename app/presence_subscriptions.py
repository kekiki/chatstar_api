"""Socket-scoped subscriptions to real accounts currently visible to a client."""
import asyncio
import json
import logging
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy import select

from app import database
from app.chat_delivery import is_ai_anchor
from app.models import User
from app.presence import get_user_online_statuses
from app.online_status import OFFLINE
from app.ws_manager import ws_manager

logger = logging.getLogger(__name__)
PRESENCE_EVENT = "ws_event_presence"
MAX_PRESENCE_IDS = 50
PRESENCE_REFRESH_INTERVAL = 5
PRESENCE_SEND_TIMEOUT = 3


@dataclass
class PresenceSubscription:
    user_id: int
    session_id: str
    user_ids: set[int]
    subscription_id: int
    last: dict[int, int] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class PresenceSubscriptions:
    def __init__(self):
        self._subscriptions: dict[WebSocket, PresenceSubscription] = {}
        self._snapshot_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()

    def discard(self, websocket: WebSocket) -> None:
        self._subscriptions.pop(websocket, None)

    async def subscribe(self, user_id: int, session_id: str, websocket: WebSocket,
                        user_ids: set[int], subscription_id: int) -> None:
        # Serialize database snapshots, then send independently for each socket.
        async with self._snapshot_lock:
            async with database.AsyncSessionLocal() as db:
                users = list(await db.scalars(select(User).where(User.user_id.in_(user_ids)))) if user_ids else []
                users = [user for user in users if not is_ai_anchor(user)]
                statuses = await get_user_online_statuses(db, users)
            sub = PresenceSubscription(user_id, session_id, set(statuses), subscription_id)
            previous = self._subscriptions.get(websocket)
            if previous is not None:
                sub.send_lock = previous.send_lock
            self._subscriptions[websocket] = sub
        await self._send(websocket, sub, statuses, snapshot=True)
        if not sub.user_ids and self._subscriptions.get(websocket) is sub:
            self.discard(websocket)

    async def _send(self, websocket: WebSocket, sub: PresenceSubscription,
                    statuses: dict[int, int], *, snapshot: bool = False) -> None:
        async with sub.send_lock:
            # A completed read for a replaced subscription must leave the new set intact.
            if self._subscriptions.get(websocket) is not sub:
                return
            if not ws_manager.is_connected(sub.user_id, websocket, sub.session_id):
                self.discard(websocket)
                return
            changes = statuses if snapshot else {
                uid: statuses.get(uid, OFFLINE) for uid in sub.user_ids
                if sub.last.get(uid) != statuses.get(uid, OFFLINE)
            }
            if not snapshot and not changes:
                return
            payload = {"event": PRESENCE_EVENT, "data": {
                "subscription_id": sub.subscription_id,
                "items": [{"user_id": uid, "online_status": status} for uid, status in sorted(changes.items())],
            }}
            try:
                await asyncio.wait_for(websocket.send_text(json.dumps(payload)), timeout=PRESENCE_SEND_TIMEOUT)
                sub.last.update(changes)
            except (OSError, RuntimeError, TimeoutError, WebSocketDisconnect):
                await ws_manager.disconnect(sub.user_id, websocket)
                try:
                    # 1011 allows Flutter's existing retry path to restore subscriptions.
                    await asyncio.wait_for(websocket.close(code=1011), timeout=PRESENCE_SEND_TIMEOUT)
                except (OSError, RuntimeError, TimeoutError, WebSocketDisconnect):
                    pass

    async def refresh(self) -> None:
        # Keep batches ordered while subscription requests can proceed during sends.
        async with self._refresh_lock:
            async with self._snapshot_lock:
                snapshot = list(self._subscriptions.items())
                if not snapshot:
                    return
                target_ids = set().union(*(sub.user_ids for _, sub in snapshot))
                subscriber_ids = {sub.user_id for _, sub in snapshot}
                async with database.AsyncSessionLocal() as db:
                    users = list(await db.scalars(select(User).where(User.user_id.in_(target_ids | subscriber_ids))))
                    sessions = {user.user_id: user.login_session_id for user in users}
                    targets = [user for user in users if user.user_id in target_ids and not is_ai_anchor(user)]
                    statuses = await get_user_online_statuses(db, targets)
            # Release the DB connection and snapshot lock before any network I/O.
            pending = []
            for websocket, sub in snapshot:
                if sessions.get(sub.user_id) != sub.session_id:
                    pending.append(ws_manager.revoke_session(sub.user_id, sub.session_id))
                else:
                    pending.append(self._send(websocket, sub, statuses))
            await asyncio.gather(*pending)

    async def monitor(self) -> None:
        loop = asyncio.get_running_loop()
        next_check = loop.time() + PRESENCE_REFRESH_INTERVAL
        while True:
            await asyncio.sleep(max(0, next_check - loop.time()))
            next_check = loop.time() + PRESENCE_REFRESH_INTERVAL
            try:
                await self.refresh()
            except Exception:
                logger.exception("Presence subscription refresh failed")


presence_subscriptions = PresenceSubscriptions()
