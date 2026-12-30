"""
Send chat messages via REST and deliver them over WebSocket.
"""
import asyncio
import datetime
import json
import logging
import re
import uuid
import random
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, BackgroundTasks
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.host_identity import are_paired
from app.host_settlement import HOST_EXIT_STATES, host_status, host_status_not_in
from app.activity import track_user_activity
from app.ai_settings import get_ai_settings
from app.chat_access import (
    CHAT_TYPES, UNAVAILABLE, can_send_chat_media, free_host_chat_enabled,
    free_message_rejection, pair_is_blocked,
)
from app.chat_delivery import (
    SYSTEM_USER_ID, deliver_pending_chat_messages, gift_message_content, gift_request_message_content, is_ai_anchor,
    send_live_chat_text, store_chat_message,
)
from app.chat_history import ALL_PEERS, history_rules, update_history_rule, visible_chat_message
from app.chat_redaction import redact_chat_text
from app.logging_config import log_event
from app.media_playback import public_asset_url
from app.database import AsyncSessionLocal, get_db, get_db_readonly
from app.models import Gift, User, UserBlock, ChatMessage, Call, SimulatedBilling, RealtimeBilling, HostSettlementConfig
from app.models.transaction import ASSET_DIAMOND, ASSET_CHAT_CARD, TRANSACTION_CHAT
from app.schemas import SendMessageRequest
from app.security import current_user_readonly, current_user
from app.security.jwt import LOGIN_REQUIRED_DETAIL, decode_login_token
from app.task_online_time import OnlineTaskClock
from app.tools import add_transaction, send_chat_message, send_new_user_reward_notification, userinfo_assets_payload
from app.wallet import locked_wallet
from app.welcome_rewards import take_welcome_reward_notice
from app.ws_manager import WS_EVENT_USER_ASSETS_CHANGED, WS_SESSION_REPLACED, ws_manager
from app.openai_client import ai_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["chat"])


async def _build_content(db: AsyncSession, data: SendMessageRequest, sender: User) -> str:
    """Build the stored content string for each message type."""
    if data.msg_type == "text":
        if not data.content or not data.content.strip():
            raise HTTPException(400, "content is required for text message")
        return redact_chat_text(data.content)
    if data.msg_type in ("image", "video"):
        if not data.media_url:
            raise HTTPException(400, f"media_url is required for {data.msg_type} message")
        payload = {
            "media_url": data.media_url,
            "media_cover": data.media_cover,
        }
        return json.dumps({k: v for k, v in payload.items() if v is not None}, ensure_ascii=False)
    if data.msg_type in ("gift", "gift_request"):
        if not data.gift_id:
            raise HTTPException(400, "gift_id is required for gift message")
        gift = await db.get(Gift, data.gift_id)
        if gift is None or not gift.enabled:
            raise HTTPException(404, "Gift not found")
        count = max(1, data.gift_count)
        if data.msg_type == "gift":
            return gift_message_content(gift, count)
        if not sender.is_anchor:
            raise HTTPException(403, "Only anchors can request gifts")
        status = await host_status(db, sender)
        income_price = gift.gift_price or 0
        if status == "active":
            config = (await db.execute(
                select(HostSettlementConfig.gift_share_bps, HostSettlementConfig.net_revenue_bps)
                .where(HostSettlementConfig.id == 1)
            )).one_or_none()
            if config:
                share_bps, net_revenue_bps = config
                income_price = max(1, int(round(
                    income_price * share_bps * net_revenue_bps / 100_000_000
                )))
        return gift_request_message_content(gift, count, income_price)
    raise HTTPException(400, f"unsupported msg_type: {data.msg_type}")


CHAT_MESSAGE_DIAMOND_COST = 10


@router.get("/chat/history")
async def get_chat_history(
    response: Response,
    before_id: int | None = Query(None, gt=0, le=2**31 - 1),
    limit: int = Query(100, ge=1, le=200),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Restore both sides of the user's own chats without changing delivery state."""
    response.headers["Cache-Control"] = "private, no-store"
    user_id = user.user_id
    peer_id = case((ChatMessage.sender_id == user_id, ChatMessage.receiver_id), else_=ChatMessage.sender_id)
    blocked = select(UserBlock.id).where(
        UserBlock.user_id == user_id, UserBlock.block_user_id == peer_id,
    ).exists()
    query = (
        select(ChatMessage, User.nickname, User.avatar)
        .outerjoin(User, User.user_id == peer_id)
        .where(or_(ChatMessage.sender_id == user_id, ChatMessage.receiver_id == user_id), ~blocked,
               visible_chat_message(peer_id, account_id=user.id))
        .order_by(ChatMessage.id.desc())
        .limit(limit + 1)
    )
    if before_id is not None:
        query = query.where(ChatMessage.id < before_id)
    rows = (await db.execute(query)).all()
    next_before_id = rows[limit - 1][0].id if len(rows) > limit else None
    messages, peers = [], {}
    for message, nickname, avatar in rows[:limit]:
        outgoing = message.sender_id == user_id
        other_id = message.receiver_id if outgoing else message.sender_id
        messages.append(message.to_dict() | {"user_id": other_id, "is_self_sent": outgoing})
        if other_id not in peers:
            peers[other_id] = {"user_id": other_id, "nickname": nickname or "", "avatar": public_asset_url(avatar) or ""}
    return {"code": 200, "data": {
        "messages": messages, "peers": list(peers.values()), "next_before_id": next_before_id,
    }}


class ChatHistoryChange(BaseModel):
    model_config = ConfigDict(extra='forbid')

    peer_id: int = Field(strict=True, ge=ALL_PEERS, le=2**31 - 1)
    action: Literal['clear', 'delete']


@router.get('/chat/history/preferences')
async def get_chat_history_preferences(
    response: Response,
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope='function'),
):
    response.headers['Cache-Control'] = 'private, no-store'
    return {'code': 200, 'data': await history_rules(db, user, SYSTEM_USER_ID)}


@router.post('/chat/history/preferences')
async def change_chat_history_preferences(
    data: ChatHistoryChange,
    response: Response,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope='function'),
):
    response.headers['Cache-Control'] = 'private, no-store'
    if data.peer_id == user.user_id or (data.peer_id == ALL_PEERS and data.action != 'delete'):
        raise HTTPException(422, 'Invalid chat scope')
    if data.peer_id not in (ALL_PEERS, SYSTEM_USER_ID) and data.action == 'clear':
        if await db.scalar(select(User.id).where(User.user_id == data.peer_id)) is None:
            raise HTTPException(404, 'Conversation not found')
    await update_history_rule(db, user, data.peer_id, keep=data.action == 'clear')
    return {'code': 200, 'data': await history_rules(db, user, SYSTEM_USER_ID)}


@router.get("/chat/incoming/{message_id}")
async def get_incoming_message(
    message_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Resolve an incoming push without changing WebSocket replay state."""
    if re.fullmatch(r"[0-9a-f]{32}", message_id) is None:
        raise HTTPException(404, "message not found")
    message = await db.scalar(select(ChatMessage).where(
        ChatMessage.msg_no == message_id,
        ChatMessage.receiver_id == user.user_id,
        visible_chat_message(ChatMessage.sender_id, account_id=user.id),
    ))
    if message is None:
        raise HTTPException(404, "message not found")
    return {"code": 200, "data": message.to_dict() | {"user_id": message.sender_id}}


@router.get("/chat/policy/{peer_id}")
async def chat_policy(peer_id: int, response: Response,
                      user: User = Depends(current_user_readonly),
                      db: AsyncSession = Depends(get_db_readonly, scope="function")):
    response.headers['Cache-Control'] = 'no-store'
    peer = await db.scalar(select(User).where(User.user_id == peer_id))
    free = bool(peer and peer_id not in (user.user_id, SYSTEM_USER_ID)
                and await free_host_chat_enabled(db, user, peer))
    media = free and not await pair_is_blocked(db, user.user_id, peer_id) and (
        await can_send_chat_media(db, user.user_id, peer_id))
    return {'code': 200, 'data': {'free_chat': free, 'media_allowed': media}}


@router.post("/chat/send-free")
@router.post("/chat/send")
async def send_message(
    data: SendMessageRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Send a one-to-one chat message (text/image/video/gift/gift_request)."""
    require_free = request.url.path.endswith('/send-free')
    if require_free and (data.call_id is not None or data.msg_type not in CHAT_TYPES):
        return {'code': UNAVAILABLE}
    if data.receiver_id == user.user_id:
        raise HTTPException(400, "cannot send message to yourself")
    if data.receiver_id == SYSTEM_USER_ID:
        return {'code': UNAVAILABLE}

    if await are_paired(db, user.user_id, data.receiver_id):
        raise HTTPException(400, 'Cannot message your own identities')
    if await pair_is_blocked(db, user.user_id, data.receiver_id):
        return {'code': UNAVAILABLE}
    content = await _build_content(db, data, user)
    if data.msg_type == "gift_request":
        recipient = await db.scalar(select(User).where(User.user_id == data.receiver_id))
        if recipient is None:
            raise HTTPException(404, "Receiver not found")
        if recipient.is_anchor:
            raise HTTPException(400, "Gift requests can only be sent to users")
    call_active = False
    if data.call_id is not None:
        if isinstance(data.call_id, int):
            now = datetime.datetime.now()
            call = await db.get(Call, data.call_id)
            if call is None or call.is_ended or {call.user_id, call.anchor_id} != {user.user_id, data.receiver_id}:
                raise HTTPException(status_code=409, detail="Call is not active for these participants")
            billing = await db.get(SimulatedBilling, call.id)
            if billing is not None:
                call_active = billing.billing_period > 0 and billing.paid_until is not None and billing.paid_until > now
            else:
                paid_until = call.legacy_paid_until or (
                    max(call.created_time, call.updated_time) + datetime.timedelta(seconds=20 if call.call_type == 2 else 60)
                )
                call_active = paid_until > now
        else:
            try:
                session_id = uuid.UUID(data.call_id).hex
            except ValueError as exc:
                raise HTTPException(status_code=409, detail="Invalid call ID") from exc
            realtime = await db.get(RealtimeBilling, session_id)
            # RTC billing persists UTC timestamps without timezone metadata.
            now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            call_active = bool(
                realtime and realtime.opened and not realtime.finished and not realtime.room_closed
                and {realtime.caller_id, realtime.callee_id} == {user.user_id, data.receiver_id}
                and realtime.paid_until is not None and realtime.paid_until > now
            )
        if not call_active:
            raise HTTPException(status_code=409, detail="Call is not currently paid")

    sender_id = user.user_id
    receiver_id = data.receiver_id
    receiver = None
    anchor_income = 0
    if require_free and user.is_review:
        return {'code': UNAVAILABLE}
    if not call_active and not user.is_review:
        # Stable row locking serializes legacy billing and the free-chat burst guard.
        wallets = {}
        for wallet_id in sorted((sender_id, receiver_id)):
            wallet = await locked_wallet(db, wallet_id)
            if wallet is None:
                raise HTTPException(status_code=404, detail="User not found")
            wallets[wallet_id] = wallet
        user = wallets[sender_id]
        receiver = wallets[receiver_id]
        free_chat = data.msg_type in CHAT_TYPES and await free_host_chat_enabled(db, user, receiver)
        if require_free and not free_chat:
            return {'code': UNAVAILABLE}
        if free_chat:
            code = await free_message_rejection(db, user, receiver_id, data.msg_type)
            if code is not None:
                return {'code': code}
        elif not user.is_anchor:
            if (user.chat_card_num or 0) > 0:
                user.chat_card_num -= 1
                await add_transaction(user, -1, asset_type=ASSET_CHAT_CARD, transaction_type=TRANSACTION_CHAT, db=db)
            elif (user.balance or 0) >= CHAT_MESSAGE_DIAMOND_COST:
                user.balance -= CHAT_MESSAGE_DIAMOND_COST
                await add_transaction(user, -CHAT_MESSAGE_DIAMOND_COST, asset_type=ASSET_DIAMOND, transaction_type=TRANSACTION_CHAT, db=db)
            else:
                return {"code": 2001, "msg": "Insufficient balance"}
            if is_ai_anchor(receiver):
                receiver.balance = (receiver.balance or 0) + CHAT_MESSAGE_DIAMOND_COST
                await add_transaction(receiver, CHAT_MESSAGE_DIAMOND_COST, asset_type=ASSET_DIAMOND,
                                      transaction_type=TRANSACTION_CHAT, db=db, notify=False)
                anchor_income = CHAT_MESSAGE_DIAMOND_COST

    if receiver is None:
        receiver = await db.scalar(select(User).where(User.user_id == receiver_id))
        if receiver is None:
            raise HTTPException(status_code=404, detail="Receiver not found")

    message = store_chat_message(db, sender_id, receiver_id, data.msg_type, content)
    await db.flush()

    message_dict = message.to_dict()
    before_id = message.id
    receiver_assets = userinfo_assets_payload(receiver) if anchor_income else None
    receiver_is_ai = is_ai_anchor(receiver)
    should_auto_reply = (receiver_is_ai and not (user.is_review or receiver.is_review)
                         and (await get_ai_settings(db)).auto_reply_enabled)

    await db.commit()

    if anchor_income:
        background_tasks.add_task(ws_manager.send_to_user, receiver_id, WS_EVENT_USER_ASSETS_CHANGED, receiver_assets)

    if should_auto_reply:
        background_tasks.add_task(background_chat_task, sender_id=sender_id, receiver_id=receiver_id,
                                  content=content, before_id=before_id, msg_type=data.msg_type)
    elif not receiver_is_ai:
        background_tasks.add_task(deliver_pending_chat_messages, receiver_id, message_id=before_id)

    return {"code": 200, "data": message_dict}


def _readable_profile_field(value: Optional[str], limit: int = 200) -> str:
    """Normalize a free-form profile field (plain text or JSON) to readable text."""
    if not value or not value.strip():
        return ""
    text = value.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            text = ", ".join(str(x) for x in parsed if x)
        elif isinstance(parsed, dict):
            text = ", ".join(str(v) for v in parsed.values() if v)
    except (ValueError, TypeError):
        pass
    return text[:limit].strip()


def _build_role_desc(anchor: User) -> str:
    """Build the AI anchor persona from her profile."""
    parts = [f"You are {anchor.nickname or 'a lovely streamer'}, a warm and friendly {anchor.age or 22}-year-old female streamer on a global social app."]
    if anchor.country:
        parts.append(f"You live in {anchor.country}.")
    tags = _readable_profile_field(anchor.tags)
    if tags:
        parts.append(f"Your personality and interests: {tags}.")
    info = _readable_profile_field(anchor.info)
    if info:
        parts.append(f"Your self-introduction: {info}.")
    return " ".join(parts)


def _build_ai_input(msg_type: str, content: str) -> str:
    """把收到的消息转成 AI 对话输入; 非文本消息转为事件描述。"""
    if msg_type == "text":
        return content
    if msg_type == "gift":
        gift_desc = ""
        try:
            payload = json.loads(content)
            if isinstance(payload, dict) and payload.get("gift_name"):
                count = payload.get("count") or 1
                gift_desc = f" {payload['gift_name']}" + (f" x{count}" if isinstance(count, int) and count > 1 else "")
        except (ValueError, TypeError):
            pass
        return f"(He just sent you a virtual gift{gift_desc} in your chat. React sweetly surprised and thank him warmly, maybe tease him a little.)"
    if msg_type == "image":
        return "(He just sent you a photo in your chat. React warmly with playful curiosity or a sweet compliment, and ask him about it.)"
    if msg_type == "video":
        return "(He just sent you a short video in your chat. React warmly with playful curiosity and ask him about it.)"
    return content


async def background_chat_task(sender_id: int, receiver_id: int, content: str, before_id: int, msg_type: str = "text"):
    try:
        delay_sec = random.uniform(5, 30)
        await asyncio.sleep(delay_sec)

        async with AsyncSessionLocal() as db:
            if not (await get_ai_settings(db)).auto_reply_enabled:
                return
            result = await db.execute(select(User).where(User.user_id == receiver_id))
            anchor = result.scalar_one_or_none()
            if not is_ai_anchor(anchor) or anchor.is_review:
                return

            lang_code = anchor.language_code
            role_desc = _build_role_desc(anchor)

            conds = [
                or_(
                    and_(ChatMessage.sender_id == sender_id, ChatMessage.receiver_id == receiver_id),
                    and_(ChatMessage.sender_id == receiver_id, ChatMessage.receiver_id == sender_id),
                ),
                ChatMessage.id < before_id,
            ]
            result = await db.execute(
                select(ChatMessage).where(*conds).order_by(desc(ChatMessage.id)).limit(6)
            )
            messages = result.scalars().all()
            if len(messages) > 0 and messages[-1].sender_id == sender_id:
                log_event(logger, logging.DEBUG, "chat.ai_reply.skipped", user_id=sender_id, reason="already_replied")
                return

            history_msgs = []
            for r in messages:
                if r.msg_type == 'text':
                    role = 'assistant' if r.sender_id != sender_id else 'user'
                    history_msgs.append({"role": role, "content": r.content})

        ai_input = _build_ai_input(msg_type, content)
        reply_text = await ai_client.chat_endpoint(content=ai_input, lang_code=lang_code, role_desc=role_desc,
                                                   history_messages=history_msgs)
        if not reply_text:
            return

        async with AsyncSessionLocal() as db:
            if not (await get_ai_settings(db)).auto_reply_enabled:
                return
            message = store_chat_message(db, receiver_id, sender_id, 'text', reply_text, replay_on_reconnect=True)
            await db.flush()
            message_id = message.id
            await db.commit()
        await deliver_pending_chat_messages(sender_id, message_id=message_id)
    except Exception:
        log_event(logger, logging.ERROR, "chat.ai_reply.failed", user_id=sender_id, exc_info=True)


# ---------- 话术任务: 用户 WS 在线时由随机主播主动发消息引导聊天 ----------

SOLICIT_RECENT_ANCHOR_LIMIT = 5            # 短期内不重复选取的主播数
SOLICIT_SETTINGS_RECHECK_SECONDS = 30     # 关闭时定期检查是否重新开启

SOLICIT_OPENERS = [
    "You just noticed a fan you like is online. Send him a short sweet hello and invite him to chat with you now.",
    "You are a little bored tonight and want someone fun to talk to. Text a fan a playful message to start a chat.",
    "You saw a fan online you'd love to know better. Send him a warm, slightly flirty message to catch his attention.",
    "You want a fan to notice you. Send an inviting, teasingly sweet message to draw him into a chat.",
]

# 每个用户一个话术任务, 多端连接只启动一个
_solicit_tasks: dict = {}

# 每个用户当天已收到的话术条数: user_id -> [日期, 条数]
_solicit_daily_sent: dict = {}


def _get_solicit_sent_today(user_id: int) -> int:
    """获取用户当天已收到的话术条数, 跨天自动归零并清理过期记录。"""
    today = datetime.date.today()
    record = _solicit_daily_sent.get(user_id)
    if not record or record[0] != today:
        for uid, rec in list(_solicit_daily_sent.items()):
            if rec[0] != today:
                del _solicit_daily_sent[uid]
        _solicit_daily_sent[user_id] = [today, 0]
        return 0
    return record[1]


def _incr_solicit_sent_today(user_id: int) -> None:
    """话术发送成功后计数+1。"""
    _get_solicit_sent_today(user_id)
    _solicit_daily_sent[user_id][1] += 1


async def _user_replied_today(db: AsyncSession, user_id: int) -> bool:
    """用户当天是否发过消息(回复过), 发过则不再推送话术。"""
    today_start = int(datetime.datetime.combine(datetime.date.today(), datetime.time.min).timestamp())
    result = await db.execute(
        select(ChatMessage.id)
        .where(ChatMessage.sender_id == user_id, ChatMessage.created_time >= today_start)
        .limit(1)
    )
    return result.first() is not None


async def _pick_random_anchor(db: AsyncSession, user_id: int, recent_anchor_ids: set) -> Optional[User]:
    """随机选取 AI 主播或当前在线的真人主播，避开近期已发过的。"""
    query = select(User).where(
        User.is_anchor.is_(True), User.is_review.is_(False), User.user_id != user_id,
        host_status_not_in(User, HOST_EXIT_STATES),
        or_(User.is_real.is_(False), User.user_id.in_(ws_manager.online_user_ids())),
    ).order_by(func.random()).limit(1)
    if recent_anchor_ids:
        query = query.where(User.user_id.not_in(recent_anchor_ids))
    while True:
        anchor = await db.scalar(query)
        if anchor is None or not anchor.is_real:
            return anchor
        if ws_manager.is_session_online(anchor.user_id, anchor.login_session_id):
            return anchor
        # A stale or disconnected socket should not prevent picking another candidate.
        query = query.where(User.user_id != anchor.user_id)


async def _send_solicit_message(db: AsyncSession, anchor: User, user_id: int) -> bool:
    if anchor.is_real and not ws_manager.is_session_online(anchor.user_id, anchor.login_session_id):
        return False
    text = await ai_client.chat_endpoint(
        content=random.choice(SOLICIT_OPENERS),
        lang_code=anchor.language_code,
        role_desc=_build_role_desc(anchor),
        history_messages=[],
    )
    if not text:
        return False
    # Generation can finish after an administrator disables greetings or lowers the daily cap.
    settings = await get_ai_settings(db)
    if not settings.greetings_enabled or _get_solicit_sent_today(user_id) >= settings.greeting_daily_limit:
        return False

    if anchor.is_real:
        # Generation takes time: recheck both eligibility and the original login before sending.
        eligible_session = await db.scalar(select(User.login_session_id).where(
            User.id == anchor.id, User.user_id == anchor.user_id,
            User.is_anchor.is_(True), User.is_real.is_(True), User.is_review.is_(False),
            host_status_not_in(User, HOST_EXIT_STATES),
        ))
        if eligible_session != anchor.login_session_id or not ws_manager.is_session_online(anchor.user_id, eligible_session):
            return False
        return await send_live_chat_text(anchor.user_id, user_id, text, sender_nickname=anchor.nickname)

    await send_chat_message(db=db, sender_id=anchor.user_id, receiver_id=user_id, msg_type='text', content=text)
    await db.commit()
    return True


async def solicit_chat_task(user_id: int):
    """周期性给在线且当天未回复、未达到每日上限的用户发送话术。"""
    recent_anchor_ids: set = set()
    interval = 0.0
    cadence = None
    try:
        while True:
            delay = SOLICIT_SETTINGS_RECHECK_SECONDS
            try:
                async with AsyncSessionLocal() as db:
                    user = await db.scalar(select(User).where(User.user_id == user_id))
                    # 用户不存在/审核模式/用户本身是主播时终止任务
                    if not user or user.is_review or user.is_anchor:
                        return
                    settings = await get_ai_settings(db)
                    if not settings.greetings_enabled:
                        cadence = None
                    else:
                        new_cadence = (settings.greeting_initial_min_seconds, settings.greeting_initial_max_seconds,
                                       settings.greeting_growth, settings.greeting_max_interval_seconds)
                        if cadence != new_cadence:
                            interval = random.uniform(*new_cadence[:2])
                        if cadence is None:
                            delay = random.uniform(settings.greeting_first_min_seconds,
                                                   settings.greeting_first_max_seconds)
                        else:
                            interval = min(interval * settings.greeting_growth, settings.greeting_max_interval_seconds)
                            delay = random.uniform(interval * 0.8, interval * 1.2)
                            if (_get_solicit_sent_today(user_id) < settings.greeting_daily_limit
                                    and not await _user_replied_today(db, user_id)):
                                anchor = await _pick_random_anchor(db, user_id, recent_anchor_ids)
                                if anchor:
                                    # 发送可能提交事务并使 ORM 对象过期，先取出主播 ID。
                                    anchor_user_id = anchor.user_id
                                    if await _send_solicit_message(db, anchor, user_id):
                                        _incr_solicit_sent_today(user_id)
                                        recent_anchor_ids.add(anchor_user_id)
                                        if len(recent_anchor_ids) > SOLICIT_RECENT_ANCHOR_LIMIT:
                                            recent_anchor_ids.pop()
                        cadence = new_cadence
            except Exception:
                # 单轮失败不终止任务, 等下一轮重试
                log_event(logger, logging.ERROR, "chat.solicit.failed", user_id=user_id, exc_info=True)
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        pass


# async def build_conversations(db: AsyncSession, user_id: int) -> list:
#     """Build recent conversations with last message and unread count."""
#     result = await db.execute(
#         select(ChatMessage)
#         .where(or_(ChatMessage.sender_id == user_id, ChatMessage.receiver_id == user_id))
#         .order_by(desc(ChatMessage.id))
#         .limit(1000)
#     )
#     convs = {}
#     for m in result.scalars().all():
#         peer_id = m.receiver_id if m.sender_id == user_id else m.sender_id
#         conv = convs.get(peer_id)
#         if not conv:
#             conv = {"peer_id": peer_id, "last_message": m.to_dict(), "unread_count": 0}
#             convs[peer_id] = conv
#         if m.receiver_id == user_id and not m.is_read:
#             conv["unread_count"] += 1
#     items = list(convs.values())
#     if items:
#         peer_result = await db.execute(select(User).where(User.user_id.in_([c["peer_id"] for c in items])))
#         peers = {u.user_id: u for u in peer_result.scalars().all()}
#         for conv in items:
#             peer = peers.get(conv["peer_id"])
#             if peer:
#                 conv["nickname"] = peer.nickname
#                 conv["avatar"] = peer.avatar
#                 conv["is_anchor"] = peer.is_anchor
#     return items


# @router.get("/chat/history")
# async def chat_history(
#     peer_id: int,
#     before_id: Optional[int] = None,
#     limit: int = Query(50, le=200),
#     user: User = Depends(current_user_readonly),
#     db: AsyncSession = Depends(get_db_readonly, scope="function"),
# ):
#     """Get paginated message history with a peer, newest first."""
#     conds = [
#         or_(
#             and_(ChatMessage.sender_id == user.user_id, ChatMessage.receiver_id == peer_id),
#             and_(ChatMessage.sender_id == peer_id, ChatMessage.receiver_id == user.user_id),
#         )
#     ]
#     if before_id:
#         conds.append(ChatMessage.id < before_id)
#     result = await db.execute(
#         select(ChatMessage).where(*conds).order_by(desc(ChatMessage.id)).limit(limit)
#     )
#     messages = result.scalars().all()
#     return {"code": 200, "data": [m.to_dict() | {"user_id": peer_id, 'is_self_sent': m.sender_id == user.user_id} for m in messages]}


async def _handle_ws_action(user_id: int, raw: str, websocket: WebSocket | None = None,
                            session_id: str = "", online_clock: OnlineTaskClock | None = None) -> dict | None:
    """Handle client actions, including replacement of the visible presence set."""
    from app.presence_subscriptions import MAX_PRESENCE_IDS, presence_subscriptions

    try:
        frame = json.loads(raw)
    except ValueError:
        return {"event": "error", "data": {"msg": "invalid json"}}
    if not isinstance(frame, dict):
        return {"event": "error", "data": {"msg": "invalid action frame"}}
    action = frame.get("action")
    if action == "task_online" and online_clock is not None:
        data = frame.get("data")
        phase = data.get("phase") if isinstance(data, dict) else None
        if phase in ("start", "pulse", "stop"):
            if websocket is not None:
                # Foreground connection evidence is also used for booked calls;
                # task reward eligibility is checked independently below.
                if data.get('android_call_alerts') is True:
                    ws_manager.enable_android_call_alerts(user_id, session_id, websocket)
                ws_manager.observe_foreground(user_id, session_id, websocket, phase)
            await online_clock.observe(user_id, session_id, phase)
        return None
    if action == "subscribe_presence" and websocket is not None:
        data = frame.get("data")
        if not isinstance(data, dict):
            return {"event": "error", "data": {"msg": "data must be an object"}}
        ids = data.get("user_ids")
        revision = data.get("subscription_id", 0)
        if (not isinstance(ids, list) or len(ids) > MAX_PRESENCE_IDS
                or any(type(uid) is not int or uid <= 0 or uid > 9223372036854775807 for uid in ids)
                or type(revision) is not int or revision < 0):
            return {"event": "error", "data": {"msg": f"user_ids must contain at most {MAX_PRESENCE_IDS} positive IDs and subscription_id must be a nonnegative integer"}}
        await presence_subscriptions.subscribe(user_id, session_id, websocket, set(ids), revision)
        return None
    # 启动命令已经添加了心跳
    # if action == "ping":
    #     return {"event": "pong", "data": {}}

    # if action == "read_messages":
    #     data = frame.get("data") or {}
    #     peer_id = data.get("peer_id")
    #     if not peer_id:
    #         return {"event": "error", "data": {"msg": "peer_id is required"}}
    #     async with AsyncSessionLocal() as db:
    #         try:
    #             result = await db.execute(
    #                 update(ChatMessage)
    #                 .where(
    #                     ChatMessage.receiver_id == user_id,
    #                     ChatMessage.sender_id == int(peer_id),
    #                     ChatMessage.is_read.is_(False),
    #                 )
    #                 .values(is_read=True)
    #             )
    #             await db.commit()
    #             updated = result.rowcount
    #         except Exception as e:
    #             await db.rollback()
    #             logger.exception("ws read_messages failed")
    #             return {"event": "error", "data": {"msg": str(e)}}
    #     return {"event": "read_ack", "data": {"peer_id": int(peer_id), "updated": updated}}
    # if action == "get_conversations":
    #     async with AsyncSessionLocal() as db:
    #         try:
    #             items = await build_conversations(db, user_id)
    #         except Exception as e:
    #             logger.exception("ws get_conversations failed")
    #             return {"event": "error", "data": {"msg": str(e)}}
    #     return {"event": "conversations", "data": items}
    return {"event": "error", "data": {"msg": f"unknown action: {action}"}}


@router.websocket("/ws/connect")
async def ws_connect(websocket: WebSocket, token: str = Query(...)):
    """Receive chat and notification events and replay undelivered human chat on connect."""
    try:
        user_id, session_id = decode_login_token(token)
    except HTTPException as exc:
        log_event(logger, logging.WARNING, "websocket.rejected", reason="invalid_token")
        if exc.detail == LOGIN_REQUIRED_DETAIL:
            # A signed pre-upgrade token needs a close frame so Flutter can log out.
            await websocket.accept()
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        async with AsyncSessionLocal() as db:
            current_session = await db.scalar(
                select(User.login_session_id).where(User.user_id == user_id).with_for_update())
            if current_session == session_id:
                await ws_manager.connect(user_id, websocket, session_id)
        if current_session != session_id:
            await websocket.close(code=WS_SESSION_REPLACED)
            return

        log_event(logger, logging.INFO, "websocket.connected", user_id=user_id)
        # Reconnects in the same login session share one opener task.
        task = _solicit_tasks.get(user_id)
        if task is None or task.done():
            _solicit_tasks[user_id] = asyncio.create_task(solicit_chat_task(user_id))
        # await websocket.send_text(json.dumps({
        #             "event": "init",
        #             "data": {},
        #         }, ensure_ascii=False))
        
        
        reward_notice = None
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(User).where(User.user_id == user_id))
            user = result.scalar_one_or_none()
            activity_user = (user.user_id, user.is_anchor, user.is_real) if user is not None else None
            replay_offline = user is not None and not is_ai_anchor(user)
            if user is not None:
                reward_notice = await take_welcome_reward_notice(db, user, session_id)
                if reward_notice is not None:
                    await db.commit()

        if replay_offline:
            await deliver_pending_chat_messages(user_id)

        if reward_notice is not None:
            await send_new_user_reward_notification(user_id, reward_notice)

        # Record only after the connection setup session has been released.
        if activity_user is not None:
            await track_user_activity(*activity_user)

        # Uvicorn handles protocol Ping/Pong and detects dead connections.
        # Text frames are only application actions: an idle client must still
        # stay registered to receive pushes (e.g. an incoming video call).
        online_clock = OnlineTaskClock()
        while True:
            raw = await websocket.receive_text()
            async with AsyncSessionLocal() as db:
                current_session = await db.scalar(select(User.login_session_id).where(User.user_id == user_id))
            if current_session != session_id:
                await ws_manager.revoke_session(user_id, session_id)
                return
            ack = await _handle_ws_action(user_id, raw, websocket, session_id, online_clock)
            if activity_user is not None:
                await track_user_activity(*activity_user)
            if ack is not None:
                await websocket.send_text(json.dumps(ack, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    except Exception:
        log_event(logger, logging.ERROR, "websocket.failed", user_id=user_id, exc_info=True)
    finally:
        await ws_manager.disconnect(user_id, websocket)
        # 用户所有连接都断开后, 取消话术任务
        if not ws_manager.is_online(user_id) and user_id in _solicit_tasks:
            _solicit_tasks.pop(user_id).cancel()
