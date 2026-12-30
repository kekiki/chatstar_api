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
from sqlalchemy import func, or_, select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from app import android_push
from app.host_identity import paired_user_filter
from app.host_settlement import is_paused, not_paused
from app.database import get_db, get_db_readonly
from app.call_fees import call_price, initial_debit
from app.logging_config import log_event
from app.match_filters import MatchFilters, apply_match_filters, authorized_match_filters
from app.match_rotation import recent_skipped_match_peers
from app.media_playback import public_asset_url
from app.models import Call, CallAudit, User
from app.models.user_block import UserBlock
from app.presence import active_simulated_viewers
from app.realtime_billing import now as utc_now
from app.realtime_calls import BILLING_VERSION, LiveKitConfig, MediaReceipt, RealtimeCalls
from app.runtime_observability import RealtimeCallAction, count_realtime_call_action
from app.security import current_user, current_user_readonly
from app.ws_manager import ws_manager

router = APIRouter(prefix='/api/call/realtime', tags=['realtime calls'])
sessions = RealtimeCalls(push_invite=android_push.send_call, push_cancel=android_push.cancel_call)
logger = logging.getLogger(__name__)
MATCH_ATTEMPTS_PER_TIER = 3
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
    match_filters: MatchFilters | None = None
    media_receipts: bool = False
    card_income_supported: bool = False
    expected_call_price: int | None = Field(default=None, ge=0)
    appointment_id: UUID | None = None


MediaSid = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_\-]+$')]


class MediaReceiptBody(BaseModel):
    local_sid: MediaSid
    peer_sid: MediaSid
    video_sid: MediaSid
    audio_sid: MediaSid


class ConnectionReport(BaseModel):
    connection_ms: int = Field(strict=True, gt=0, le=300_000)


class Update(BaseModel):
    action: RealtimeCallAction
    end_reason: Literal['manual', 'client_error', 'client_disconnected', 'client_abandoned'] | None = None
    media_receipts: bool = False
    media_receipt: MediaReceiptBody | None = None
    billing_period: int | None = Field(default=None, ge=1)
    billing_version: int | None = None
    card_income_supported: bool = False


def ok(data: dict):
    return {'code': 200, 'data': data}


def invite_unavailable(reason: str):
    # Do not expose eligibility details (e.g. blocks) or credentials to callers.
    log_event(logger, logging.INFO, 'realtime_call.invite_unavailable', reason=reason)
    return ok({'state': 'unavailable'})


def eligible_realtime_peers(caller: User):
    caller_id = caller.user_id
    blocked = select(UserBlock.id).where(or_(
        (UserBlock.user_id == caller_id) & (UserBlock.block_user_id == User.user_id),
        (UserBlock.user_id == User.user_id) & (UserBlock.block_user_id == caller_id),
    )).correlate(User).exists()
    eligible_role = (User.is_anchor.is_not(True) if caller.is_anchor
                     else User.is_anchor.is_(True) & User.is_real.is_(True))
    return select(User).where(
        User.user_id != caller_id, eligible_role, ~blocked,
        not_paused(User), ~paired_user_filter(caller_id, User.user_id),
    )


@router.post('')
async def invite(data: Invite, user: CurrentUser, device: Device, settings: Settings,
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    if data.billing_version != BILLING_VERSION:
        return invite_unavailable('billing_version_mismatch')
    random_target = data.mode == 'match'
    if data.peer_id == user.user_id or random_target != (data.peer_id is None):
        return invite_unavailable('invalid_target')
    filters = authorized_match_filters(user, data.match_filters) if random_target else None
    caller_is_anchor = bool(user.is_anchor)
    if data.appointment_id is not None and (random_target or caller_is_anchor or not data.media_receipts
                                             or not settings.subscribe_on_accept):
        return invite_unavailable('booking_client_unsupported')
    if caller_is_anchor and not user.is_real:
        return ok({'state': 'no_match'}) if random_target else invite_unavailable('host_unavailable')
    # For an anchor, matching is only a way to pick a recipient for a direct call.
    match_billing = random_target and not caller_is_anchor
    caller_id = user.user_id
    if random_target and caller_id in sessions.active:
        return ok({'state': 'busy'})
    try:
        caller_price = call_price(user.call_price) if caller_is_anchor else None
    except (ValueError, OverflowError):
        return invite_unavailable('invalid_call_price')

    query = eligible_realtime_peers(user)
    if caller_is_anchor and await is_paused(db, user):
        return ok({'state': 'no_match'}) if random_target else invite_unavailable('host_unavailable')

    caller_name = user.nickname or ''
    caller_avatar = public_asset_url(user.avatar) or ''
    caller_session = user.login_session_id
    caller_age = getattr(user, 'age', None)
    caller_country = getattr(user, 'country', None) or ''

    async def dial(peer: User, price: int, *, allow_push: bool) -> dict:
        peer_id, peer_session = peer.user_id, peer.login_session_id
        peer_name, peer_avatar = peer.nickname or '', public_asset_url(peer.avatar) or ''
        android_call_alerts = ws_manager.has_android_call_alerts(peer_id, peer_session)
        background_alert = android_call_alerts and not ws_manager.foreground_evidence(peer_id, peer_session)
        # Release the read connection before reserving the call in a write transaction.
        await db.close()
        snapshot = await sessions.create(
            caller_id, peer_id, caller_name, caller_avatar, device.hex, settings,
            price=price, is_match=match_billing, payer_id=peer_id if caller_is_anchor else caller_id,
            caller_media_receipt=data.media_receipts, allow_push=allow_push,
            android_call_alerts=android_call_alerts, background_alert=background_alert,
            caller_age=caller_age, caller_country=caller_country,
            expected_sessions=(caller_session, peer_session),
            card_income_supported=bool(data.card_income_supported and caller_is_anchor),
            **({'appointment_id': data.appointment_id.hex} if data.appointment_id is not None else {}),
        )
        if random_target and 'call_id' in snapshot:
            snapshot.update(peer_id=peer_id, peer_name=peer_name, peer_avatar=peer_avatar)
        return snapshot

    if not random_target:
        peer = await db.scalar(query.where(User.user_id == data.peer_id).limit(1))
        if peer is None or bool(peer.is_anchor) == caller_is_anchor:
            return invite_unavailable('peer_ineligible')
        if (peer.do_not_disturb_until or 0) > int(time()):
            return ok({'state': 'busy'})
        if not caller_is_anchor:
            if not ws_manager.is_session_online(peer.user_id, peer.login_session_id):
                return invite_unavailable('host_socket_unavailable')
            if caller_id in sessions.active or peer.user_id in sessions.active:
                return ok({'state': 'busy'})
        if data.appointment_id is not None:
            # The locked booking supplies the price; no wallet or card preflight.
            return ok(await dial(peer, 0, allow_push=False))
        try:
            price = caller_price if caller_price is not None else call_price(peer.call_price)
        except (ValueError, OverflowError):
            return invite_unavailable('invalid_call_price')
        if not caller_is_anchor and data.expected_call_price is not None and data.expected_call_price != price:
            return ok({'state': 'price_changed', 'quoted_call_price': price})
        if not caller_is_anchor and initial_debit(user, price, False) is None:
            return ok({'state': 'payer_balance_insufficient'})
        # A host may still call regular users via push; a regular user dialing a
        # host must reach the current session over WebSocket or fail unbilled.
        return ok(await dial(peer, price, allow_push=caller_is_anchor))

    if caller_price is None and initial_debit(user, 0, True) is None:
        return ok({'state': 'payer_balance_insufficient'})
    query = apply_match_filters(query, filters).where(User.do_not_disturb_until <= int(time()))
    if caller_price is None:
        query = query.where(User.call_price >= 0,
                            User.user_id.not_in(recent_skipped_match_peers(caller_id, utc_now())))
    else:
        # Match initial_debit's ordinary call-card or diamond eligibility.
        in_playback = active_simulated_viewers().where(Call.user_id == User.user_id).correlate(User).exists()
        query = query.where(
            or_(User.call_card_num > 0, func.coalesce(User.balance, 0) >= caller_price), ~in_playback,
        )
    query = query.order_by(func.random()).limit(MATCH_ATTEMPTS_PER_TIER)

    # Try online peers by WebSocket first. Only anchor-initiated matches can
    # fall back to an offline device with a registered Android push session.
    for allow_push in (False, True):
        online = ws_manager.online_user_ids()
        excluded = sessions.active.keys() | {caller_id}
        if allow_push:
            if not caller_is_anchor or not android_push.project_id():
                break
            tier = query.where(
                User.user_id.not_in(online | excluded),
                User.firebase_token != '', User.login_session_id != '',
            )
        else:
            candidates = online - excluded
            if match_billing:
                candidates -= sessions.recent_match_skips(caller_id)
            if not candidates:
                continue
            tier = query.where(User.user_id.in_(candidates))
        for peer in await db.scalars(tier):
            if caller_id in sessions.active:
                return ok({'state': 'busy'})
            if match_billing and not ws_manager.is_session_online(peer.user_id, peer.login_session_id):
                continue
            try:
                price = caller_price if caller_price is not None else call_price(peer.call_price)
            except (ValueError, OverflowError):
                continue
            snapshot = await dial(peer, price, allow_push=allow_push)
            if snapshot['state'] not in ('unavailable', 'busy'):
                return ok(snapshot)
    return ok({'state': 'busy' if caller_id in sessions.active else 'no_match'})


@router.post('/{call_id}/connection', status_code=204)
async def report_connection(
    call_id: UUID, data: ConnectionReport, device: Device,
    user: Annotated[User, Depends(current_user)],
    db: AsyncSession = Depends(get_db, scope='function'),
):
    call = sessions.for_user(call_id.hex, user.user_id, device.hex)
    if call is None or call.caller != user.user_id:
        raise HTTPException(404, 'Call not found')
    # A caller can only see video once media has opened. Keep accepting reports
    # during the terminal retention window in case the user hangs up right away.
    if call.payment is None:
        raise HTTPException(409, 'Call media has not opened')
    await db.execute(sql_update(CallAudit).where(
        CallAudit.rtc_session_id == call.id, CallAudit.connection_ms.is_(None),
    ).values(connection_ms=data.connection_ms))
    return Response(status_code=204, headers={'Cache-Control': 'no-store'})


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
        sessions.accept(call, user_id, device.hex, settings,
                         callee_media_receipt=data.media_receipts,
                         card_income_supported=data.card_income_supported)
    elif data.action == 'decline':
        sessions.decline(call, user_id, device.hex, settings)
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
