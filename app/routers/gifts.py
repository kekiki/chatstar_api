import asyncio
import json
import logging
import random
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.call_summary import active_gift_audit
from app.models.call_summary import CallGift
from app.ai_settings import get_ai_settings
from app.host_identity import are_paired
from app.chat_delivery import deliver_pending_chat_messages, gift_message_content, is_ai_anchor, store_chat_message
from app.logging_config import log_event
from app.localized_text import LANGUAGE_HEADER
from app.host_settlement import HOST_BLOCKED_STATES, host_status, record_earning
from app.database import AsyncSessionLocal, get_db, get_db_readonly
from app.models import ChatMessage, Gift, GiftCharge, GiftRecord, HostSettlementConfig, User
from app.models.transaction import ASSET_DIAMOND, TRANSACTION_GIFT
from app.schemas import SendGiftRequest
from app.security import current_user, current_user_readonly
from app.tools import add_transaction, userinfo_assets_payload
from app.wallet import locked_wallet
from app.ws_manager import WS_EVENT_USER_ASSETS_CHANGED, ws_manager

from app.routers.tasks import add_task_progress
from app.models.task import TYPE_SEND_GIFT

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["gifts"])

GIFT_REPLY_MESSAGES = [
    "Thanks",
    "Thank you",
    "Thanks❤️",
    "Thank you❤️",
    "Thanks😘",
    "Thank you😘",
    "Thank you very much",
    "🌹🌹🌹",
    "Thank you for your gift.",
    "Thanks for your present.",
    "❤️❤️❤️❤️❤️❤️❤️❤️❤️❤️",
    "😘😘😘😘😘😘"
]

@router.get("/user/gifts")
async def get_gifts(
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
    language: Annotated[str | None, Header(alias=LANGUAGE_HEADER)] = None,
):
    """Get enabled gifts sorted by price. Anchors also receive their net income price."""
    result = await db.execute(select(Gift).where(Gift.enabled.is_(True)).order_by(Gift.gift_price.asc()))
    gifts = result.scalars().all()
    income_ratio = None
    if user.is_anchor and await host_status(db, user) == "active":
        config = (await db.execute(
            select(HostSettlementConfig.gift_share_bps, HostSettlementConfig.net_revenue_bps)
            .where(HostSettlementConfig.id == 1)
        )).one_or_none()
        if config:
            income_ratio = config[0] * config[1] / 100_000_000
    items = []
    for gift in gifts:
        item = gift.to_dict(language)
        if income_ratio is not None:
            item["anchor_price"] = max(1, int(round((gift.gift_price or 0) * income_ratio)))
        items.append(item)
    return {"code": 200, "data": items}


@router.post("/user/sendGift")
async def send_gift(
    data: SendGiftRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Send a gift to another user."""
    if data.user_id == user.user_id:
        raise HTTPException(status_code=400, detail="Cannot send gift to yourself")

    gift = await db.get(Gift, data.gift_id)
    if gift is None or not gift.enabled:
        raise HTTPException(status_code=404, detail="Gift not found")

    audit = (await active_gift_audit(db, data.call_ref, user.user_id, data.user_id)
             if data.call_ref else None)
    wallets = {}
    for wallet_id in sorted((user.user_id, data.user_id)):
        wallet = await locked_wallet(db, wallet_id)
        if wallet is None:
            raise HTTPException(status_code=404, detail="Receiver not found" if wallet_id == data.user_id else "User not found")
        wallets[wallet_id] = wallet
    user = wallets[user.user_id]
    receiver = wallets[data.user_id]
    request_message = None
    if data.request_message_id:
        request_message = await db.scalar(select(ChatMessage).where(
            ChatMessage.msg_no == data.request_message_id,
            ChatMessage.sender_id == receiver.user_id,
            ChatMessage.receiver_id == user.user_id,
            ChatMessage.msg_type == "gift_request",
        ).with_for_update())
        if request_message is None:
            raise HTTPException(404, "Gift request not found")
        request_payload = request_message.content_data()
        if not isinstance(request_payload, dict) or request_payload.get("claimed"):
            raise HTTPException(409, "Gift request has already been fulfilled")
        if request_payload.get("gift_id") != gift.id or int(request_payload.get("count", 1)) != data.num:
            raise HTTPException(409, "Gift request no longer matches")
    if await are_paired(db, user.user_id, data.user_id):
        raise HTTPException(400, 'Cannot send a gift between your own identities')
    status = await host_status(db, receiver)
    if status in HOST_BLOCKED_STATES:
        raise HTTPException(409, "This host is not accepting gifts")
    managed = status == 'active'
    if gift.gift_price is None or gift.gift_price < 0:
        raise HTTPException(409, 'This gift is not available')
    total_cost = gift.gift_price * data.num
    if (user.balance or 0) < total_cost:
        log_event(logger, logging.INFO, "gift.rejected", user_id=user.user_id, reason="insufficient_balance")
        return {"code": 2001, "msg": "Insufficient balance"}

    user.balance = (user.balance or 0) - total_cost
    debit = await add_transaction(user, -total_cost, asset_type=ASSET_DIAMOND,
                                  transaction_type=TRANSACTION_GIFT, db=db, notify=False)
    receiver_is_ai = is_ai_anchor(receiver)
    credits_receiver = receiver_is_ai and not managed
    if credits_receiver:
        receiver.balance = (receiver.balance or 0) + total_cost
        await add_transaction(receiver, total_cost, asset_type=ASSET_DIAMOND,
                              transaction_type=TRANSACTION_GIFT, db=db, notify=False)
    await add_task_progress(db, user.user_id, TYPE_SEND_GIFT, 1)

    record = GiftRecord(
        gift_id=gift.id,
        sender_id=user.user_id,
        receiver_id=receiver.user_id,
    )
    db.add(record)
    should_auto_reply = receiver_is_ai and not user.is_review and (await get_ai_settings(db)).auto_reply_enabled
    message = store_chat_message(db, user.user_id, receiver.user_id, "gift", gift_message_content(gift, data.num))
    await db.flush()
    db.add(GiftCharge(gift_record_id=record.id, debit_transaction_id=debit.id, gift_name=gift.display_name(),
                      quantity=data.num, unit_diamonds=gift.gift_price))
    if audit is not None:
        db.add(CallGift(gift_record_id=record.id, audit_id=audit.id,
                        wallet_income=total_cost if credits_receiver else 0))
    if request_message is not None:
        request_payload = request_message.content_data()
        request_payload["claimed"] = True
        request_message.content = json.dumps(request_payload, ensure_ascii=False)

    if managed:
        await record_earning(db, receiver, kind="gift", source_key=f"gift:{record.id}",
                             diamonds=total_cost, recognized=True,
                             gift_quantity=data.num, gift_unit_diamonds=gift.gift_price)
    message_id = message.id
    message_data = message.to_dict()
    gift_sender_id = user.user_id
    sender_assets = userinfo_assets_payload(user)
    anchor_id = receiver.user_id
    gift_id = gift.id
    receiver_assets = userinfo_assets_payload(receiver) if credits_receiver else None

    await db.commit()
    # AsyncSession expires ORM instances on commit by default. Keep the scalar
    # ID before committing so logging does not trigger an implicit lazy refresh.
    log_event(logger, logging.INFO, "gift.sent", user_id=gift_sender_id, amount=total_cost, gift_id=gift_id)
    background_tasks.add_task(ws_manager.send_to_user, gift_sender_id, WS_EVENT_USER_ASSETS_CHANGED, sender_assets)
    if credits_receiver:
        background_tasks.add_task(ws_manager.send_to_user, anchor_id, WS_EVENT_USER_ASSETS_CHANGED, receiver_assets)

    if should_auto_reply:
        background_tasks.add_task(background_chat_task, sender_id=anchor_id, receiver_id=gift_sender_id)
    elif not receiver_is_ai:
        background_tasks.add_task(deliver_pending_chat_messages, anchor_id, message_id=message_id)

    return {
        "code": 200,
        "data": message_data,
    }


async def background_chat_task(sender_id: int, receiver_id: int):
    try:
        delay_sec = random.uniform(5, 20)
        await asyncio.sleep(delay_sec)

        async with AsyncSessionLocal() as db:
            if not (await get_ai_settings(db)).auto_reply_enabled:
                return
            participants = await db.scalars(select(User).where(User.user_id.in_((sender_id, receiver_id))))
            users = {user.user_id: user for user in participants}
            anchor, recipient = users.get(sender_id), users.get(receiver_id)
            if not is_ai_anchor(anchor) or recipient is None or recipient.is_review:
                return

            reply_text = random.choice(GIFT_REPLY_MESSAGES)
            message = store_chat_message(db, sender_id, receiver_id, 'text', reply_text, replay_on_reconnect=True)
            await db.flush()
            message_id = message.id
            await db.commit()
        await deliver_pending_chat_messages(receiver_id, message_id=message_id)
    except Exception:
        log_event(logger, logging.ERROR, "gift.ai_reply.failed", user_id=receiver_id, exc_info=True)
