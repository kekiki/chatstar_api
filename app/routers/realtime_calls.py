"""Authenticated signaling and room credentials for LiveKit 1:1 calls."""
import logging
import os
from time import perf_counter, time
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import android_push
from app.host_identity import paired_user_filter
from app.host_settlement import is_paused, not_paused
from app.database import get_db_readonly
from app.call_fees import call_price, initial_debit
from app.logging_config import log_event
from app.media_playback import public_asset_url
from app.models import User
from app.models.user_block import UserBlock
from app.realtime_calls import BILLING_VERSION, LiveKitConfig, MediaReceipt, RealtimeCalls
from app.runtime_observability import RealtimeCallAction, count_realtime_call_action
from app.security import current_user_readonly
from app.ws_manager import ws_manager

router = APIRouter(prefix='/api/call/realtime', tags=['realtime calls'])
sessions = RealtimeCalls(push_invite=android_push.send_call, push_cancel=android_push.cancel_call)
logger = logging.getLogger(__name__)
Device = Annotated[UUID, Header(alias='X-ChatStar-Call-Client')]
CurrentUser = Annotated[User, Depends(current_user_readonly)]


def load_config(client: httpx.AsyncClient) -> LiveKitConfig:
    url = os.getenv('LIVEKIT_URL', '').strip()
    key = os.getenv('LIVEKIT_API_KEY', '').strip()
    secret = os.getenv('LIVEKIT_API_SECRET', '').strip()
    parsed = urlsplit(url)
    if (parsed.scheme != 'wss' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not key or not secret):
        raise HTTPException(503, 'Real-time calls not configured')
    return LiveKitConfig(url, key, secret, client,
                         permission_first=os.getenv('REALTIME_CALL_PERMISSION_FIRST') == '1',
                         subscribe_on_accept=os.getenv('REALTIME_CALL_SUBSCRIBE_ON_ACCEPT', '1') == '1')


def config(request: Request) -> LiveKitConfig:
    return load_config(request.app.state.livekit_http)


Settings = Annotated[LiveKitConfig, Depends(config)]


class Invite(BaseModel):
    peer_id: int | None = Field(default=None, gt=0, le=2_147_483_647)
    billing_version: int | None = None
    mode: Literal['direct', 'match'] = 'direct'
    media_receipts: bool = False


MediaSid = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_\-]+$')]


class MediaReceiptBody(BaseModel):
    local_sid: MediaSid
    peer_sid: MediaSid
    video_sid: MediaSid
    audio_sid: MediaSid


class Update(BaseModel):
    action: RealtimeCallAction
    end_reason: Literal['manual', 'client_error', 'client_disconnected', 'client_abandoned'] | None = None
    media_receipts: bool = False
    media_receipt: MediaReceiptBody | None = None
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
    random_target = data.mode == 'match'
    if data.peer_id == user.user_id or random_target != (data.peer_id is None):
        return invite_unavailable('invalid_target')
    caller_is_anchor = bool(user.is_anchor)
    if caller_is_anchor and not user.is_real:
        return ok({'state': 'no_match'}) if random_target else invite_unavailable('host_unavailable')
    # For an anchor, matching is only a way to pick a recipient for a direct call.
    match_billing = random_target and not caller_is_anchor
    candidates = (ws_manager.online_user_ids() - sessions.active.keys() - {user.user_id}
                  if random_target else {data.peer_id})
    if not candidates:
        return ok({'state': 'no_match'})
    try:
        caller_price = call_price(user.call_price) if caller_is_anchor else None
    except (ValueError, OverflowError):
        return invite_unavailable('invalid_call_price')

    blocked = select(UserBlock.id).where(or_(
        (UserBlock.user_id == user.user_id) & (UserBlock.block_user_id == User.user_id),
        (UserBlock.user_id == User.user_id) & (UserBlock.block_user_id == user.user_id),
    )).correlate(User).exists()
    if caller_is_anchor:
        eligible_role = User.is_anchor.is_not(True)
    else:
        eligible_role = User.is_anchor.is_(True) & User.is_real.is_(True)
    query = select(User).where(User.user_id.in_(candidates), eligible_role, ~blocked, not_paused(User))
    query = query.where(~paired_user_filter(user.user_id, User.user_id))
    if caller_is_anchor and await is_paused(db, user):
        return ok({'state': 'no_match'}) if random_target else invite_unavailable('host_unavailable')
    if random_target:
        query = query.where(User.do_not_disturb_until <= int(time()))
        if caller_price is None:
            query = query.where(User.call_price >= 0)
        else:
            # Match initial_debit's ordinary call-card or diamond eligibility.
            query = query.where(or_(User.call_card_num > 0, func.coalesce(User.balance, 0) >= caller_price))
        query = query.order_by(func.random())
    peer = await db.scalar(query.limit(1))
    if peer is None or bool(peer.is_anchor) == caller_is_anchor:
        return ok({'state': 'no_match'}) if random_target else invite_unavailable('peer_ineligible')
    if (peer.do_not_disturb_until or 0) > int(time()):
        return ok({'state': 'no_match' if random_target else 'busy'})
    try:
        price = caller_price if caller_price is not None else call_price(peer.call_price)
    except (ValueError, OverflowError):
        return invite_unavailable('invalid_call_price')
    payer_id = peer.user_id if caller_is_anchor else user.user_id
    if not caller_is_anchor and initial_debit(user, price, match_billing) is None:
        return ok({'state': 'payer_balance_insufficient'})
    caller_id, caller_name, caller_avatar = user.user_id, user.nickname or '', public_asset_url(user.avatar) or ''
    peer_id, peer_name, peer_avatar = peer.user_id, peer.nickname or '', public_asset_url(peer.avatar) or ''
    # Release the read connection before reserving the call in a write transaction.
    caller_session = user.login_session_id
    callee_session = peer.login_session_id
    await db.close()
    snapshot = await sessions.create(caller_id, peer_id, caller_name, caller_avatar,
                                     device.hex, settings, price=price, is_match=match_billing, payer_id=payer_id,
                                     caller_media_receipt=data.media_receipts, allow_push=not random_target,
                                     expected_sessions=(caller_session, callee_session))
    if random_target and 'call_id' in snapshot:
        snapshot.update(peer_id=peer_id, peer_name=peer_name, peer_avatar=peer_avatar)
    return ok(snapshot)


@router.post('/{call_id}')
async def update(call_id: UUID, data: Update, user: CurrentUser, device: Device,
                 settings: Settings, response: Response,
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    count_realtime_call_action(data.action)
    response.headers['Cache-Control'] = 'no-store'
    if data.billing_version != BILLING_VERSION:
        return ok({'state': 'unavailable'})
    user_id = user.user_id
    call = sessions.for_user(call_id.hex, user_id, device.hex)
    if call is None:
        raise HTTPException(404, 'Call not found')
    if data.action == 'accept':
        sessions.accept(call, user_id, device.hex, settings, callee_media_receipt=data.media_receipts)
    elif data.action == 'end':
        sessions.end(call, user_id, device.hex, settings, end_reason=data.end_reason)
    else:
        sessions.heartbeat(call, user_id, device.hex, settings)
        if data.action == 'mediaReady':
            receipt = MediaReceipt(**data.media_receipt.model_dump()) if data.media_receipt else None
            accepted = sessions.confirm_media(call, user_id, device.hex, receipt)
            if accepted and call.subscribe_on_accept:
                # Return the authoritative open/terminal snapshot if it becomes
                # available without another HTTP round trip. Release the read
                # connection before the first debit gets its own transaction.
                await db.close()
                started = perf_counter()
                await sessions.wait_for_media_setup_reply(call)
                snapshot = sessions.snapshot(call, user_id, device.hex)
                outcome = ('open' if snapshot.get('media_open') else
                           'pending' if snapshot['state'] == 'accepted' else 'terminal')
                log_event(logger, logging.INFO, 'realtime_call.media_receipt_reply', call_id=call.id,
                          operation='caller' if user_id == call.caller else 'callee', outcome=outcome,
                          duration_ms=round((perf_counter() - started) * 1000, 2))
                return ok(snapshot)
    if data.action == 'paymentApplied':
        await db.close()  # The meter uses its own short write transaction.
        acknowledged = data.billing_period is not None and await sessions.acknowledge_payment(
            call, user_id, device.hex, data.billing_period)
        return ok(sessions.snapshot(call, user_id, device.hex) | {'payment_applied': acknowledged})
    snapshot = sessions.snapshot(call, user_id, device.hex)
    if (data.action == 'warmup' and snapshot['state'] == 'ringing'
            and user_id == call.caller and not call.warmup_issued
            and not (settings.subscribe_on_accept and call.caller_media_receipt)
            and os.getenv('REALTIME_CALL_WARMUP') == '1'):
        # Only the dialing device may preconnect. The token cannot subscribe
        # and no recipient token is available before that recipient accepts.
        call.warmup_issued = True
        snapshot.update(settings.join(call.room, user_id, warmup=True), billing_version=BILLING_VERSION)
    elif data.action in ('join', 'accept') and snapshot['state'] == 'accepted':
        snapshot.update(settings.join(call.room, user_id, subscribe=call.subscribe_on_accept))
    return ok(snapshot)
