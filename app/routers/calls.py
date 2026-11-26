from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, or_, select, update
from typing import Optional

from app.call_fees import (
    CallDebit, MATCH_FREE_SECONDS, RTC_CALL_TYPES, anchor_income, apply_call_debit, call_price as whole_price,
    call_wallets, change_anchor_income, initial_debit, refund_call_debit,
)
from app.logging_config import log_event
from app.online_status import get_online_status
from app.schemas import CreateCallRequest, RenewCallRequest, HangupCallRequest
from app.models import User, Call, Media, RealtimeBilling, SimulatedBilling
from app.models.transaction import ASSET_DIAMOND, TRANSACTION_LIVE, TRANSACTION_REFUND
from app.database import get_db, get_db_readonly
from app.security import current_user, current_user_readonly
from app.tools import (
    add_transaction, send_user_be_followed_or_liked_notification,
    userinfo_assets_payload,
)
from app.wallet import locked_wallet
from app.ws_manager import WS_EVENT_USER_ASSETS_CHANGED, ws_manager
from app.routers.tasks import add_task_progress
from app.models.task import TYPE_MATCH_TIMES, TYPE_ACTIVE_CALL

import logging
import math
import random
import datetime

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["calls"])

CALL_TYPE_CALL=0
CALL_TYPE_AIB=1
CALL_TYPE_MATCH=2
CALL_TYPE_LIVE=3
SIMULATED_START_WINDOW = datetime.timedelta(minutes=2)


def _call_now():
    return datetime.datetime.now()


def _legacy_segment_seconds(call):
    return MATCH_FREE_SECONDS if call.call_type == CALL_TYPE_MATCH and not call.is_paid else 60


def _simulated_payment_state(billing: SimulatedBilling, now):
    return {"code": 200, "data": {
        "used_card": billing.used_card,
        "free_seconds": billing.free_seconds,
        "billing_period": billing.billing_period,
        "remaining_ms": max(0, math.ceil((billing.paid_until - now).total_seconds() * 1000)),
    }}


def _simulated_duration(billing: SimulatedBilling, ended_at: datetime.datetime) -> float:
    first_seconds = billing.free_seconds or 60
    completed_seconds = 0
    period_seconds = first_seconds
    if billing.billing_period > 1:
        period_seconds = 60
        completed_seconds = first_seconds + (billing.billing_period - 2) * period_seconds
    # A late renewal starts a new period at the time of purchase. The gap is unpaid.
    period_start = billing.paid_until - datetime.timedelta(seconds=period_seconds)
    elapsed = (min(ended_at, billing.paid_until) - period_start).total_seconds()
    return completed_seconds + max(0, elapsed)


def _notify_assets_after_commit(background: BackgroundTasks, user: User):
    background.add_task(ws_manager.send_to_user, user.user_id, WS_EVENT_USER_ASSETS_CHANGED,
                        userinfo_assets_payload(user))


async def _get_owned_call(db, call_id, user_id):
    # Serialize playback start, renew and hangup for the same call, including retries
    # reaching different workers. Wallet changes are also locked separately.
    owned = (Call.id == call_id, Call.user_id == user_id)
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Acquire its writer lock before reading state.
        await db.execute(update(Call).where(*owned).values(updated_time=Call.updated_time))
    call = await db.scalar(select(Call).where(*owned).with_for_update())
    if call is None:
        if await db.get(Call, call_id) is not None:
            raise HTTPException(status_code=403, detail="Permission denied")
        raise HTTPException(status_code=404, detail="Call not found")
    if call.call_type in RTC_CALL_TYPES:
        raise HTTPException(status_code=409, detail="Real-time call is managed by the server")
    return call


@router.post("/call/prepare")
async def prepare_call(
    data: CreateCallRequest,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Select a video and quote a price without taking a card or diamonds."""
    if data.call_type not in (CALL_TYPE_CALL, CALL_TYPE_AIB, CALL_TYPE_MATCH):
        raise HTTPException(status_code=400, detail="Not a simulated call type")
    if user.is_anchor:
        raise HTTPException(status_code=400, detail="Simulated calls require a regular user and an anchor video")

    is_match = data.call_type == CALL_TYPE_MATCH
    query = select(Media, User.call_price).join(User, User.user_id == Media.user_id).where(
        Media.video_type == 1, Media.is_video.is_(True), Media.url != "",
        User.is_anchor.is_(True), User.call_price >= 0,
    )
    if not is_match:
        query = query.where(Media.user_id == data.peer_id)
    candidates = (await db.execute(query)).all()
    if not candidates:
        raise HTTPException(status_code=400, detail="No call video available")
    media, quoted_price = random.choice(candidates)
    price = whole_price(quoted_price)
    if initial_debit(user, price, is_match) is None:
        return {"code": 2001, "msg": "Insufficient balance"}

    call = Call(user_id=user.user_id, anchor_id=media.user_id, url=media.url, call_type=data.call_type)
    db.add(call)
    await db.flush()
    db.add(SimulatedBilling(call_id=call.id, call_price=price, start_expires_at=_call_now() + SIMULATED_START_WINDOW))
    return {"code": 200, "data": call.to_dict() | {"call_price": price, "billing_pending": True}}


@router.post("/call/create")
async def createCall(
    data: CreateCallRequest,
    background: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function")
):
    """Create a call."""

    if data.call_type in RTC_CALL_TYPES:
        raise HTTPException(status_code=400, detail="Use the real-time call endpoint")
    if data.call_type != CALL_TYPE_LIVE and user.is_anchor:
        raise HTTPException(status_code=400, detail="Simulated calls require a regular payer")

    used_card = False
    call_price = 0
    free_seconds = 0
    if data.call_type == CALL_TYPE_MATCH:
        media_result = await db.execute(select(Media).join(User, User.user_id == Media.user_id).where(
            Media.video_type == 1, Media.is_video.is_(True), User.is_anchor.is_(True), User.call_price >= 0))
        medias = media_result.scalars().all()
        if len(medias) <= 0:
            raise HTTPException(status_code=400, detail="Create match call failed")
    
        media = random.choice(medias)
        user, anchor = await call_wallets(db, user.user_id, media.user_id)
        if user is None:
            raise HTTPException(status_code=409, detail="Invalid call participants")
        debit = initial_debit(user, 0, True)
        if debit is None:
            log_event(logger, logging.INFO, "call.rejected", operation="create",
                      user_id=user.user_id, reason="insufficient_balance", call_type=data.call_type)
            return {"code": 2001, "msg": "Insufficient balance"}
        await add_task_progress(db, user.user_id, TYPE_MATCH_TIMES, 1)
        await apply_call_debit(db, user, debit, True, notify=False)
        _notify_assets_after_commit(background, user)
        used_card = debit.used_card
        try:
            call_price = whole_price(anchor.call_price)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call price") from exc
        free_seconds = MATCH_FREE_SECONDS
        call = Call(
            user_id=user.user_id,
            anchor_id=media.user_id,
            url=media.url,
            call_type=data.call_type,
            legacy_first_diamond_charge=0,
            legacy_call_price=call_price,
            created_time=_call_now(),
            updated_time=_call_now(),
        )
        db.add(call)
        await send_user_be_followed_or_liked_notification(user, anchor, db, background=background)
        await db.flush()
        log_event(logger, logging.INFO, "call.created", user_id=user.user_id, call_id=call.id, call_type=call.call_type)

        return {
            "code": 200,
            "data": call.to_dict() | {'used_card': used_card, 'call_price': call_price, 'free_seconds': free_seconds},
        }
        
    elif data.call_type == CALL_TYPE_LIVE:
        result = await db.execute(select(User).where(User.user_id == data.peer_id))
        anchor = result.scalar_one_or_none()
        if not anchor:
            raise HTTPException(status_code=404, detail="User not found")

        call_price = anchor.call_price * 3
        recent_call_time = datetime.datetime.now() - datetime.timedelta(hours=6)
        result = await db.execute(
            select(Call)
            .where(
                Call.user_id == user.user_id,
                Call.anchor_id == data.peer_id,
                Call.call_type == data.call_type,
                Call.created_time > recent_call_time,
            )
            .order_by(Call.created_time.desc())
            .limit(1)
        )
        call = result.scalar_one_or_none()
        if call:
            return {
                "code": 200,
                "data": call.to_dict() | {'call_price': call_price},
            }

        free_seconds = 30
        media_result = await db.execute(select(Media).where(Media.user_id == data.peer_id, Media.video_type != 0, Media.is_video == True))
        medias = media_result.scalars().all()
        if len(medias) <= 0:
            raise HTTPException(status_code=400, detail="Create live call failed")

        media = random.choice(medias)
        call = Call(
            user_id=user.user_id,
            anchor_id=media.user_id,
            url=media.url,
            call_type=data.call_type,
        )
        db.add(call)
        await send_user_be_followed_or_liked_notification(user, anchor, db)
        await db.flush()
        log_event(logger, logging.INFO, "call.created", user_id=user.user_id, call_id=call.id, call_type=call.call_type)

        return {
            "code": 200,
            "data": call.to_dict() | {'call_price': call_price, 'free_seconds': free_seconds},
        }
    
    else:
        media_result = await db.execute(select(Media).where(Media.user_id == data.peer_id, Media.video_type == 1, Media.is_video == True))
        medias = media_result.scalars().all()
        if len(medias) <= 0:
            raise HTTPException(status_code=400, detail="Create call failed")

        user, anchor = await call_wallets(db, user.user_id, data.peer_id)
        if user is None:
            raise HTTPException(status_code=409, detail="Invalid call participants")
        try:
            call_price = whole_price(anchor.call_price)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call price") from exc
        debit = initial_debit(user, call_price, False)
        if debit is None:
            log_event(logger, logging.INFO, "call.rejected", operation="create",
                      user_id=user.user_id, reason="insufficient_balance", call_type=data.call_type)
            return {"code": 2001, "msg": "Insufficient balance"}
        await apply_call_debit(db, user, debit, False, notify=False)
        income = anchor_income(debit, call_price, is_match=False, first=True)
        await change_anchor_income(db, anchor, income, False)
        _notify_assets_after_commit(background, user)
        if income:
            _notify_assets_after_commit(background, anchor)
        used_card = debit.used_card
        free_seconds = debit.initial_free_seconds
        is_paid = not used_card

        media = random.choice(medias)
        call = Call(
            user_id=user.user_id,
            anchor_id=media.user_id,
            url=media.url,
            call_type=data.call_type,
            is_paid=is_paid,
            legacy_first_diamond_charge=0 if used_card else debit.amount,
            legacy_call_price=call_price,
            created_time=_call_now(),
            updated_time=_call_now(),
        )
        db.add(call)
        await send_user_be_followed_or_liked_notification(user, anchor, db, background=background)
        await db.flush()
        log_event(logger, logging.INFO, "call.created", user_id=user.user_id, call_id=call.id, call_type=call.call_type)

        return {
            "code": 200,
            "data": call.to_dict() | {'used_card': used_card, 'call_price': call_price, 'free_seconds': free_seconds},
        }


@router.post("/call/renew")
async def renewCall(
    data: RenewCallRequest,
    background: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function")
):
    call = await _get_owned_call(db, data.call_id, user.user_id)
    billing = await db.get(SimulatedBilling, call.id)
    if billing is not None:
        if call.is_ended or billing.billing_period == 0:
            raise HTTPException(status_code=409, detail="Call is not active")
        if data.billing_period is None or data.billing_period > billing.billing_period:
            raise HTTPException(status_code=409, detail="Invalid billing period")
        now = _call_now()
        if data.billing_period < billing.billing_period or now < billing.paid_until:
            return _simulated_payment_state(billing, now)

        wallet, anchor = await call_wallets(db, call.user_id, call.anchor_id)
        if wallet is None:
            raise HTTPException(status_code=409, detail="Invalid call participants")
        if (wallet.balance or 0) < billing.call_price:
            call.is_ended = True
            call.updated_time = billing.paid_until
            if call.call_type == CALL_TYPE_CALL:
                await add_task_progress(db, user.user_id, TYPE_ACTIVE_CALL,
                                        int(_simulated_duration(billing, call.updated_time)))
            return {"code": 2001, "msg": "Insufficient balance"}
        debit = CallDebit(ASSET_DIAMOND, billing.call_price, 60)
        is_match = call.call_type == CALL_TYPE_MATCH
        await apply_call_debit(db, wallet, debit, is_match, notify=False)
        await change_anchor_income(db, anchor, debit.amount, is_match)
        now = _call_now()
        billing.billing_period += 1
        billing.paid_until = now + datetime.timedelta(seconds=debit.seconds)
        call.updated_time = now
        call.is_paid = True
        _notify_assets_after_commit(background, wallet)
        if debit.amount:
            _notify_assets_after_commit(background, anchor)
        return _simulated_payment_state(billing, now)

    result = await db.execute(select(User).where(User.user_id == call.anchor_id))
    anchor = result.scalar_one_or_none()
    if not anchor:
        raise HTTPException(status_code=404, detail="Anchor not found")
        
    if call.call_type == CALL_TYPE_LIVE:
        await locked_wallet(db, user.user_id)
        if (call.updated_time - call.created_time).total_seconds() < 30:
            live_price = int(anchor.call_price * 3)
            if (user.balance or 0) >= live_price:
                user.balance = (user.balance or 0) - live_price
                await add_transaction(user, -live_price, asset_type=ASSET_DIAMOND, transaction_type=TRANSACTION_LIVE, db=db)
                call.updated_time = datetime.datetime.now()
                call.is_paid = True
            else:
                log_event(logger, logging.INFO, "call.rejected", operation="renew",
                          user_id=user.user_id, reason="insufficient_balance", call_id=call.id, call_type=call.call_type)
                return {"code": 2001, "msg": "Insufficient balance"}
    else:
        if call.is_ended:
            raise HTTPException(status_code=404, detail="Call did ended")

        # The old client sends only call_id. Lock the call and treat all
        # repeated requests within the same paid window as successful no-ops.
        now = _call_now()
        paid_until = call.legacy_paid_until or (
            max(call.created_time, call.updated_time) + datetime.timedelta(seconds=_legacy_segment_seconds(call))
        )
        if now < paid_until:
            return {"code": 200, "data": {}}
        user, anchor = await call_wallets(db, call.user_id, call.anchor_id)
        if user is None:
            raise HTTPException(status_code=409, detail="Invalid call participants")
        try:
            price = call.legacy_call_price if call.legacy_call_price is not None else whole_price(anchor.call_price)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call price") from exc
        if (user.balance or 0) >= price:
            is_match = call.call_type == CALL_TYPE_MATCH
            await apply_call_debit(db, user, CallDebit(ASSET_DIAMOND, price, 60), is_match, notify=False)
            await change_anchor_income(db, anchor, price, is_match)
            if price:
                _notify_assets_after_commit(background, user)
                _notify_assets_after_commit(background, anchor)
            call.updated_time = _call_now()
            call.legacy_paid_until = call.updated_time + datetime.timedelta(seconds=60)
            call.legacy_call_price = price
            call.is_paid = True
        else:
            log_event(logger, logging.INFO, "call.rejected", operation="renew",
                      user_id=user.user_id, reason="insufficient_balance", call_id=call.id, call_type=call.call_type)
            return {"code": 2001, "msg": "Insufficient balance"}

    return {
        "code": 200,
        "data": {},
    }

@router.post("/call/start")
async def startCall(
    data: RenewCallRequest,
    background: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function")
):
    call = await _get_owned_call(db, data.call_id, user.user_id)
    billing = await db.get(SimulatedBilling, call.id)
    if billing is not None:
        if call.is_ended:
            raise HTTPException(status_code=409, detail="Call is not active")
        now = _call_now()
        if billing.billing_period > 0:
            return _simulated_payment_state(billing, now)
        if now >= billing.start_expires_at:
            raise HTTPException(status_code=409, detail="Call preparation expired")

        wallet, anchor = await call_wallets(db, call.user_id, call.anchor_id)
        if wallet is None:
            raise HTTPException(status_code=409, detail="Invalid call participants")
        now = _call_now()
        if now >= billing.start_expires_at:
            raise HTTPException(status_code=409, detail="Call preparation expired")
        is_match = call.call_type == CALL_TYPE_MATCH
        debit = initial_debit(wallet, billing.call_price, is_match)
        if debit is None:
            return {"code": 2001, "msg": "Insufficient balance"}
        if is_match:
            await add_task_progress(db, user.user_id, TYPE_MATCH_TIMES, 1)
        await apply_call_debit(db, wallet, debit, is_match, notify=False)
        income = anchor_income(debit, billing.call_price, is_match=is_match, first=True)
        await change_anchor_income(db, anchor, income, is_match)
        billing.first_income_credited = income > 0
        now = _call_now()
        billing.used_card = debit.used_card
        billing.free_seconds = debit.initial_free_seconds
        billing.billing_period = 1
        billing.paid_until = now + datetime.timedelta(seconds=debit.seconds)
        call.created_time = now
        call.updated_time = now
        call.is_paid = not is_match and not debit.used_card
        _notify_assets_after_commit(background, wallet)
        if income:
            _notify_assets_after_commit(background, anchor)
        await send_user_be_followed_or_liked_notification(wallet, anchor, db, background=background)
        log_event(logger, logging.INFO, "call.playback_started", user_id=user.user_id, call_id=call.id)
        return _simulated_payment_state(billing, now)

    if call.call_type == CALL_TYPE_LIVE:
        call.created_time = datetime.datetime.now()
    elif call.is_ended:
        raise HTTPException(status_code=409, detail="Call is not active")
    elif call.legacy_paid_until is None:
        call.created_time = _call_now()
        call.updated_time = call.created_time
        call.legacy_paid_until = call.created_time + datetime.timedelta(seconds=_legacy_segment_seconds(call))
    log_event(logger, logging.DEBUG, "call.started", user_id=user.user_id, call_id=call.id)
    return {
        "code": 200,
        "data": {},
    }

@router.post("/call/end")
async def endCall(
    data: HangupCallRequest,
    background: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function")
):
    call = await _get_owned_call(db, data.call_id, user.user_id)
    billing = await db.get(SimulatedBilling, call.id)
    if call.is_ended:
        if billing is not None:
            return {"code": 200, "data": {}}
        raise HTTPException(status_code=404, detail="Call did ended")

    call.is_ended = True
    ended_at = _call_now()
    call.updated_time = ended_at
    if billing is not None and billing.billing_period == 0:
        return {"code": 200, "data": {}}

    if billing is not None:
        call.updated_time = min(call.updated_time, billing.paid_until)
        duration = _simulated_duration(billing, call.updated_time)
    else:
        duration = (call.updated_time - call.created_time).total_seconds()

    if not data.user_hangup and call.is_paid and (ended_at - call.created_time).total_seconds() < 30:
        if billing is None and call.legacy_first_diamond_charge is None:
            anchor = await db.scalar(select(User).where(User.user_id == call.anchor_id))
            if not anchor:
                raise HTTPException(status_code=404, detail="Anchor not found")
            # Legacy calls did not store the debited price. Preserve their ledger behavior.
            await add_transaction(user, anchor.call_price, asset_type=ASSET_DIAMOND,
                                  transaction_type=TRANSACTION_REFUND, db=db)
        else:
            if billing is None:
                refund_price = call.legacy_first_diamond_charge
                reverse_income = refund_price > 0
            else:
                refund_price = billing.call_price if billing.billing_period == 1 and not billing.used_card else 0
                reverse_income = billing.first_income_credited
            ids = (call.user_id, call.anchor_id) if reverse_income else (call.user_id,)
            if refund_price <= 0:
                ids = ()
            wallets = {uid: await locked_wallet(db, uid) for uid in sorted(ids)}
            if (wallet := wallets.get(call.user_id)) is not None:
                await refund_call_debit(db, wallet, CallDebit(ASSET_DIAMOND, refund_price, 60))
                _notify_assets_after_commit(background, wallet)
            if (anchor := wallets.get(call.anchor_id)) is not None:
                await change_anchor_income(db, anchor, -refund_price, False)
                _notify_assets_after_commit(background, anchor)

    if call.call_type == CALL_TYPE_CALL:
        await add_task_progress(db, user.user_id, TYPE_ACTIVE_CALL, int(duration))

    log_event(logger, logging.INFO, "call.ended", user_id=user.user_id, call_id=call.id,
              call_type=call.call_type, duration_ms=round(duration * 1000, 2))
    return {
        "code": 200,
        "data": {},
    }


@router.get("/call/records")
async def get_call_records(
    user_id: Optional[int] = Query(default=None, description="User ID, defaults to the current user"),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
):
    """Get paginated call records for a user, sorted by created_time desc.

    Only the current user's own records can be queried; passing another
    user's ID is rejected.
    """
    target_user_id = user_id if user_id is not None else user.user_id
    if target_user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Permission denied")

    base_query = select(Call).where(
        Call.user_id == target_user_id, Call.call_type != CALL_TYPE_LIVE,
        ~select(SimulatedBilling.call_id).where(
            SimulatedBilling.call_id == Call.id, SimulatedBilling.billing_period == 0,
        ).correlate(Call).exists(),
        ~select(RealtimeBilling.session_id).where(
            RealtimeBilling.call_id == Call.id, or_(RealtimeBilling.opened.is_(False),
                (RealtimeBilling.billing_period == 1) & (RealtimeBilling.applied_period == 0)),
        ).exists(),
    )
    total_result = await db.execute(select(func.count()).select_from(base_query.subquery()))
    total = total_result.scalar() or 0
    result = await db.execute(
        base_query.add_columns(SimulatedBilling).outerjoin(SimulatedBilling, SimulatedBilling.call_id == Call.id)
        .order_by(Call.created_time.desc()).offset((page - 1) * page_size).limit(page_size)
    )
    calls = result.all()

    # 批量取对端用户信息，避免 N+1 查询
    peer_ids = list({call.anchor_id for call, _ in calls if call.anchor_id})
    peers = {}
    if peer_ids:
        peer_result = await db.execute(select(User).where(User.user_id.in_(peer_ids)))
        peers = {peer.user_id: peer for peer in peer_result.scalars().all()}

    media_result = await db.execute(
        select(Media).where(Media.user_id.in_(peer_ids))
    )
    media_map: dict[int, list] = {}
    for media in media_result.scalars().all():
        media_map.setdefault(media.user_id, []).append(media)

    items = []
    for call, billing in calls:
        peer = peers.get(call.anchor_id)
        duration_seconds = 0
        if call.is_ended and call.created_time and call.updated_time:
            if billing is not None:
                duration_seconds = int(_simulated_duration(billing, call.updated_time))
            else:
                duration_seconds = max(0, int((call.updated_time - call.created_time).total_seconds()))

        if peer is None:
            items.append({
                "call_id": call.id,
                "peer_id": call.anchor_id,
                "call_type": call.call_type,
                "is_ended": call.is_ended,
                "is_paid": call.is_paid,
                "duration_seconds": duration_seconds,
                "created_time": int(call.created_time.timestamp()) if call.created_time else None,
                "updated_time": int(call.updated_time.timestamp()) if call.updated_time else None,
                "peer_info": None,
            })
            continue

        live_list = []
        for m in media_map.get(peer.user_id, []):
            if m.is_video and m.video_type != 0:
                live_list.append(m.to_dict())

        online_status = get_online_status(
            has_live_media=bool(live_list),
            fans_count=peer.fans_count,
        )

        items.append({
            "call_id": call.id,
            "peer_id": call.anchor_id,
            "call_type": call.call_type,
            "is_ended": call.is_ended,
            "is_paid": call.is_paid,
            "duration_seconds": duration_seconds,
            "created_time": int(call.created_time.timestamp()) if call.created_time else None,
            "updated_time": int(call.updated_time.timestamp()) if call.updated_time else None,
            "peer_info": {
                "user_id": peer.user_id,
                "nickname": peer.nickname,
                "avatar": peer.avatar,
                "is_real": bool(peer.is_real),
                "online_status": online_status,
            } if peer else None,
        })

    return {
        "code": 200,
        "data": {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
        },
    }
