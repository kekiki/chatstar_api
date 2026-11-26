"""Authenticated signaling and room credentials for LiveKit 1:1 calls."""
import os
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_readonly
from app.call_fees import initial_debit
from app.models import User
from app.models.user_block import UserBlock
from app.realtime_calls import LiveKitConfig, RealtimeCalls
from app.security import current_user_readonly
from app.ws_manager import ws_manager

router = APIRouter(prefix='/api/call/realtime', tags=['realtime calls'])
sessions = RealtimeCalls()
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
    billing_version: Literal[1] | None = None


class Update(BaseModel):
    action: Literal['status', 'accept', 'end', 'join']


def ok(data: dict):
    return {'code': 200, 'data': data}


@router.post('')
async def invite(data: Invite, user: CurrentUser, device: Device, settings: Settings,
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    if data.billing_version != 1:
        return ok({'state': 'unavailable'})
    if data.peer_id == user.user_id:
        return ok({'state': 'unavailable'})
    is_match = data.peer_id is None
    candidates = (ws_manager.online_user_ids() - sessions.active.keys() - {user.user_id}
                  if is_match else {data.peer_id})
    blocked = select(UserBlock.id).where(or_(
        (UserBlock.user_id == user.user_id) & (UserBlock.block_user_id == User.user_id),
        (UserBlock.user_id == User.user_id) & (UserBlock.block_user_id == user.user_id),
    )).correlate(User).exists()
    if not candidates:
        return ok({'state': 'no_match'})
    query = select(User).where(User.user_id.in_(candidates), User.is_real.is_(True),
                               User.call_price >= 0, ~blocked)
    if is_match:
        query = query.order_by(func.random())
    peer = await db.scalar(query.limit(1))
    if peer is None:
        return ok({'state': 'no_match' if is_match else 'unavailable'})
    if initial_debit(user, peer.call_price, is_match) is None:
        return ok({'state': 'caller_balance_insufficient'})
    caller_id, caller_name, caller_avatar = user.user_id, user.nickname or '', user.avatar or ''
    peer_id, peer_name, peer_avatar, price = peer.user_id, peer.nickname or '', peer.avatar or '', peer.call_price
    # Release the read connection before reserving the call in a write transaction.
    await db.close()
    snapshot = await sessions.create(caller_id, peer_id, caller_name, caller_avatar,
                                     device.hex, settings, price=price, is_match=is_match)
    if is_match and 'call_id' in snapshot:
        snapshot.update(peer_id=peer_id, peer_name=peer_name, peer_avatar=peer_avatar)
    return ok(snapshot)


@router.post('/{call_id}')
async def update(call_id: UUID, data: Update, user: CurrentUser, device: Device,
                 settings: Settings, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    call = sessions.for_user(call_id.hex, user.user_id, device.hex)
    if call is None:
        raise HTTPException(404, 'Call not found')
    if data.action == 'accept':
        sessions.accept(call, user.user_id, device.hex, settings)
    elif data.action == 'end':
        sessions.end(call, user.user_id, device.hex, settings)
    else:
        sessions.heartbeat(call, user.user_id, device.hex, settings)
    snapshot = sessions.snapshot(call, user.user_id, device.hex)
    if data.action == 'join' and snapshot['state'] == 'accepted':
        snapshot.update(settings.join(call.room, user.user_id))
    return ok(snapshot)
