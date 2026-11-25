"""Authenticated signaling and room credentials for LiveKit 1:1 calls."""
import os
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_readonly
from app.models import User
from app.models.user_block import UserBlock
from app.realtime_calls import LiveKitConfig, RealtimeCalls
from app.security import current_user_readonly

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
    peer_id: int = Field(gt=0, le=2_147_483_647)


class Update(BaseModel):
    action: Literal['status', 'accept', 'end', 'join']


def ok(data: dict):
    return {'code': 200, 'data': data}


@router.post('')
async def invite(data: Invite, user: CurrentUser, device: Device, settings: Settings,
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    if data.peer_id == user.user_id:
        return ok({'state': 'unavailable'})
    peer = await db.scalar(select(User.user_id).where(User.user_id == data.peer_id))
    block = await db.scalar(select(UserBlock.id).where(or_(
        (UserBlock.user_id == user.user_id) & (UserBlock.block_user_id == data.peer_id),
        (UserBlock.user_id == data.peer_id) & (UserBlock.block_user_id == user.user_id),
    )).limit(1))
    if peer is None or block is not None:
        return ok({'state': 'unavailable'})
    return ok(await sessions.create(user.user_id, data.peer_id, user.nickname or '', user.avatar or '',
                                    device.hex, settings))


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
