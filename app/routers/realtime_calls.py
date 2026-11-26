"""Authenticated signaling and room credentials for LiveKit 1:1 calls."""
import logging
import os
from time import time
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_readonly
from app.call_fees import CREATE_MATCH_PRICE, call_price, initial_debit
from app.logging_config import log_event
from app.models import User
from app.models.user_block import UserBlock
from app.realtime_calls import BILLING_VERSION, LiveKitConfig, RealtimeCalls
from app.security import current_user_readonly
from app.ws_manager import ws_manager

router = APIRouter(prefix='/api/call/realtime', tags=['realtime calls'])
sessions = RealtimeCalls()
logger = logging.getLogger(__name__)
Device = Annotated[UUID, Header(alias='X-ChatStar-Call-Client')]
CurrentUser = Annotated[User, Depends(current_user_readonly)]


def config() -> LiveKitConfig:
    url = os.getenv('LIVEKIT_URL', '').strip()
    key = os.getenv('LIVEKIT_API_KEY', '').strip()
    secret = os.getenv('LIVEKIT_API_SECRET', '').strip()
    parsed = urlsplit(url)
    if (parsed.scheme != 'wss' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not key or not secret):
        raise HTTPException(503, 'Real-time calls not configured')
    return LiveKitConfig(url, key, secret)


Settings = Annotated[LiveKitConfig, Depends(config)]


class Invite(BaseModel):
    peer_id: int | None = Field(default=None, gt=0, le=2_147_483_647)
    billing_version: int | None = None
    mode: Literal['direct', 'match'] = 'direct'


class Update(BaseModel):
    action: Literal['status', 'accept', 'end', 'join', 'mediaReady', 'paymentApplied']
    billing_period: int | None = Field(default=None, ge=1)
    billing_version: int | None = None


def ok(data: dict):
    return {'code': 200, 'data': data}


def invite_unavailable(reason: str):
    # Do not expose eligibility details (e.g. blocks) or credentials to callers.
    log_event(logger, logging.INFO, 'realtime_call.invite_unavailable', reason=reason)
    return ok({'state': 'unavailable'})


@router.post('')
async def invite(data: Invite, user: CurrentUser, device: Device, settings: Settings,
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    if data.billing_version != BILLING_VERSION:
        return invite_unavailable('billing_version_mismatch')
    is_match = data.mode == 'match'
    if data.peer_id == user.user_id or is_match != (data.peer_id is None):
        return invite_unavailable('invalid_target')
    caller_is_anchor = bool(user.is_anchor)
    candidates = (ws_manager.online_user_ids() - sessions.active.keys() - {user.user_id}
                  if is_match else {data.peer_id})
    blocked = select(UserBlock.id).where(or_(
        (UserBlock.user_id == user.user_id) & (UserBlock.block_user_id == User.user_id),
        (UserBlock.user_id == User.user_id) & (UserBlock.block_user_id == user.user_id),
    )).correlate(User).exists()
    if not candidates:
        return ok({'state': 'no_match'})
    opposite_role = User.is_anchor.is_not(True) if caller_is_anchor else User.is_anchor.is_(True)
    query = select(User).where(User.user_id.in_(candidates), User.is_real.is_(True), opposite_role, ~blocked)
    if is_match:
        query = query.where(User.do_not_disturb_until <= int(time()))
        if not caller_is_anchor:
            query = query.where(User.call_price >= 0)
        if caller_is_anchor:
            query = query.where(or_(User.match_card_num > 0, User.balance >= CREATE_MATCH_PRICE))
        query = query.order_by(func.random())
    peer = await db.scalar(query.limit(1))
    if peer is None or bool(peer.is_anchor) == caller_is_anchor:
        return ok({'state': 'no_match'}) if is_match else invite_unavailable('peer_ineligible')
    if (peer.do_not_disturb_until or 0) > int(time()):
        return ok({'state': 'no_match' if is_match else 'busy'})
    try:
        price = call_price(user.call_price if caller_is_anchor else peer.call_price)
    except (ValueError, OverflowError):
        return invite_unavailable('invalid_call_price')
    payer_id = peer.user_id if caller_is_anchor else user.user_id
    if not caller_is_anchor and initial_debit(user, price, is_match) is None:
        return ok({'state': 'payer_balance_insufficient'})
    caller_id, caller_name, caller_avatar = user.user_id, user.nickname or '', user.avatar or ''
    peer_id, peer_name, peer_avatar = peer.user_id, peer.nickname or '', peer.avatar or ''
    # Release the read connection before reserving the call in a write transaction.
    await db.close()
    snapshot = await sessions.create(caller_id, peer_id, caller_name, caller_avatar,
                                     device.hex, settings, price=price, is_match=is_match, payer_id=payer_id)
    if is_match and 'call_id' in snapshot:
        snapshot.update(peer_id=peer_id, peer_name=peer_name, peer_avatar=peer_avatar)
    return ok(snapshot)


@router.post('/{call_id}')
async def update(call_id: UUID, data: Update, user: CurrentUser, device: Device,
                 settings: Settings, response: Response,
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    response.headers['Cache-Control'] = 'no-store'
    if data.billing_version != BILLING_VERSION:
        return ok({'state': 'unavailable'})
    call = sessions.for_user(call_id.hex, user.user_id, device.hex)
    if call is None:
        raise HTTPException(404, 'Call not found')
    if data.action == 'accept':
        sessions.accept(call, user.user_id, device.hex, settings)
    elif data.action == 'end':
        sessions.end(call, user.user_id, device.hex, settings)
    else:
        sessions.heartbeat(call, user.user_id, device.hex, settings)
        if data.action == 'mediaReady':
            sessions.confirm_media(call, user.user_id, device.hex)
    if data.action == 'paymentApplied':
        user_id = user.user_id
        await db.close()  # The meter uses its own short write transaction.
        acknowledged = data.billing_period is not None and await sessions.acknowledge_payment(
            call, user_id, device.hex, data.billing_period)
        return ok(sessions.snapshot(call, user_id, device.hex) | {'payment_applied': acknowledged})
    snapshot = sessions.snapshot(call, user.user_id, device.hex)
    if data.action == 'join' and snapshot['state'] == 'accepted':
        snapshot.update(settings.join(call.room, user.user_id))
    return ok(snapshot)
