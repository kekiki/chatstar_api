"""Store chat messages and deliver committed messages to human recipients."""
import asyncio
import json
import logging
from time import time
from uuid import uuid4
from weakref import WeakValueDictionary

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import android_push, database
from app.chat_history import visible_chat_message
from app.logging_config import log_event
from app.models import ChatMessage, Gift, User
from app.models.message import APPOINTMENT_MESSAGE
from app.ws_manager import WS_EVENT_SEND_CHAT_MESSAGE, WS_EVENT_USER_ASSETS_CHANGED, ws_manager

logger = logging.getLogger(__name__)
REPLAY_BATCH_SIZE = 500
SYSTEM_DELIVERY_POLL_SECONDS = 2
SYSTEM_USER_ID = 999999
_delivery_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def is_ai_anchor(user: User | None) -> bool:
    return bool(user and user.is_anchor and not user.is_real)


def gift_message_content(gift: Gift, count: int) -> str:
    payload = gift.to_dict()
    payload["gift_id"] = payload.pop("id")
    payload["count"] = count
    return json.dumps(payload, ensure_ascii=False)


def gift_request_message_content(gift: Gift, count: int, income_price: int) -> str:
    payload = gift.to_dict()
    payload["gift_id"] = payload.pop("id")
    payload["count"] = count
    payload["income_price"] = income_price
    payload["claimed"] = False
    return json.dumps(payload, ensure_ascii=False)


def store_chat_message(db: AsyncSession, sender_id: int, receiver_id: int, msg_type: str, content: str,
                       *, replay_on_reconnect: bool = False) -> ChatMessage:
    message = ChatMessage(msg_no=uuid4().hex, sender_id=sender_id, receiver_id=receiver_id,
                          msg_type=msg_type, content=content, replay_on_reconnect=replay_on_reconnect)
    db.add(message)
    return message


def chat_message_event_data(message: ChatMessage, sender_nickname: str | None) -> dict:
    data = message.to_dict() | {"user_id": message.sender_id}
    if message.sender_id != SYSTEM_USER_ID and sender_nickname:
        # Delivery metadata, not a snapshot persisted in chat history.
        data["sender_nickname"] = sender_nickname
    return data


async def send_live_chat_text(sender_id: int, receiver_id: int, content: str,
                              *, sender_nickname: str | None = None) -> bool:
    """Push a text message over WebSocket only, with no history or offline replay."""
    message = ChatMessage(msg_no=uuid4().hex, sender_id=sender_id, receiver_id=receiver_id,
                          msg_type="text", content=content, created_time=int(time()))
    return bool(await ws_manager.send_to_user(
        receiver_id, WS_EVENT_SEND_CHAT_MESSAGE, chat_message_event_data(message, sender_nickname),
    ))


async def deliver_pending_chat_messages(receiver_id: int, *, message_id: int | None = None) -> None:
    """Push a just-committed message or replay offline messages on reconnect."""
    if not ws_manager.is_online(receiver_id) and (message_id is None or not android_push.project_id()):
        return

    # A reconnect and a send can race in the same worker; don't push the same row twice.
    lock = _delivery_locks.setdefault(receiver_id, asyncio.Lock())
    async with lock:
        try:
            query = select(ChatMessage, User.nickname).outerjoin(
                User, User.user_id == ChatMessage.sender_id,
            ).where(
                ChatMessage.receiver_id == receiver_id, ChatMessage.is_delivered.is_(False),
                visible_chat_message(ChatMessage.sender_id),
            )
            if message_id is not None:
                query = query.where(ChatMessage.id == message_id)
            else:
                # Replay human chat and explicitly queued messages, excluding
                # unsolicited AI openers and legacy system messages.
                query = query.where(or_(
                    ChatMessage.replay_on_reconnect.is_(True),
                    and_(User.user_id.is_not(None), ChatMessage.sender_id != SYSTEM_USER_ID,
                         or_(User.is_anchor.is_not(True), User.is_real.is_(True))),
                ))
                # Bound this replay to the backlog present at reconnect. New sends
                # have their own delivery tasks waiting on the same recipient lock.
                async with database.AsyncSessionLocal() as db:
                    last_pending_id = await db.scalar(
                        query.with_only_columns(ChatMessage.id).order_by(ChatMessage.id.desc()).limit(1)
                    )
                if last_pending_id is None:
                    return
                query = query.where(ChatMessage.id <= last_pending_id)

            batch_size = 1 if message_id is not None else REPLAY_BATCH_SIZE
            query = query.order_by(ChatMessage.id.asc()).limit(batch_size)
            while True:
                async with database.AsyncSessionLocal() as db:
                    messages = (await db.execute(query)).all()

                delivered_ids = []
                for message, sender_nickname in messages:
                    if message.refresh_assets_on_delivery and not await _deliver_assets(receiver_id):
                        break
                    delivered = await ws_manager.send_to_user(
                        receiver_id, WS_EVENT_SEND_CHAT_MESSAGE, chat_message_event_data(message, sender_nickname),
                    )
                    if not delivered:
                        if message_id is not None and not message.refresh_assets_on_delivery:
                            await android_push.send_chat(
                                receiver_id, message.sender_id, message.msg_no,
                                preview=(('text', message.appointment_preview()) if message.msg_type == APPOINTMENT_MESSAGE
                                         else (message.msg_type, message.content or '')),
                            )
                        # FCM carries a notification only. Keep the row available for WS replay.
                        break
                    delivered_ids.append(message.id)

                if delivered_ids:
                    async with database.AsyncSessionLocal.begin() as db:
                        await db.execute(update(ChatMessage).where(ChatMessage.id.in_(delivered_ids))
                                         .values(is_delivered=True))
                if len(delivered_ids) < batch_size or message_id is not None:
                    return
        except Exception:
            log_event(logger, logging.ERROR, "chat.delivery_failed", user_id=receiver_id, exc_info=True)


async def _deliver_assets(receiver_id: int) -> int:
    from app.tools import userinfo_assets_payload

    # Read the current wallet after commit, including any subsequent spending.
    async with database.AsyncSessionLocal() as db:
        user = await db.scalar(select(User).where(User.user_id == receiver_id))
        if user is None:
            return 0
        assets = userinfo_assets_payload(user)
    return await ws_manager.send_to_user(receiver_id, WS_EVENT_USER_ASSETS_CHANGED, assets)


async def deliver_online_system_messages() -> None:
    """Bridge queued admin messages and booking cards to the socket worker."""
    online_ids = list(ws_manager.online_user_ids())
    for start in range(0, len(online_ids), REPLAY_BATCH_SIZE):
        async with database.AsyncSessionLocal() as db:
            pending = (await db.execute(
                select(ChatMessage.id, ChatMessage.receiver_id).where(
                    ChatMessage.receiver_id.in_(online_ids[start:start + REPLAY_BATCH_SIZE]),
                    ChatMessage.is_delivered.is_(False),
                    or_(ChatMessage.sender_id == SYSTEM_USER_ID, ChatMessage.msg_type == APPOINTMENT_MESSAGE),
                    ChatMessage.replay_on_reconnect.is_(True),
                    visible_chat_message(ChatMessage.sender_id),
                ).order_by(ChatMessage.id).limit(REPLAY_BATCH_SIZE)
            )).all()
        for message_id, receiver_id in pending:
            if ws_manager.is_online(receiver_id):
                await deliver_pending_chat_messages(receiver_id, message_id=message_id)


async def monitor_online_system_messages() -> None:
    while True:
        try:
            await deliver_online_system_messages()
        except Exception:
            log_event(logger, logging.ERROR, "chat.system_delivery_poll_failed", exc_info=True)
        await asyncio.sleep(SYSTEM_DELIVERY_POLL_SECONDS)
