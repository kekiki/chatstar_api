from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import Integer, case, func, literal, or_, select, update
from typing import Optional

from app import config
from app.ai_settings import get_ai_settings
from app.host_identity import are_paired
from app.host_settlement import HOST_INCOME_STATES, host_status, not_managed_host
from app.call_fees import (
    CALL_TYPE_AIB, CALL_TYPE_CALL, CALL_TYPE_LIVE, CALL_TYPE_MATCH, CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH,
    MATCH_FREE_SECONDS, RTC_CALL_TYPES, SIMULATED_CALL_TYPES,
    CallDebit, anchor_income, apply_call_debit, call_price as whole_price, call_wallets, change_anchor_income,
    initial_debit, prorated_income, refund_call_debit,
)
from app.chat_delivery import is_ai_anchor
from app.logging_config import log_event
from app.match_filters import NO_FILTERED_MATCH, apply_match_filters, authorized_match_filters
from app.match_rotation import recent_skipped_match_peers
from app.media_playback import managed_object_key, protected_video_key
from app.private_playback import sign_private_playback_url
from app.presence import get_user_online_statuses
from app.party import (get_party_settings, recorded_call_price, recorded_is_free_for_viewer,
                      recorded_settings_for_media)
from app.schemas import CreateCallRequest, RenewCallRequest, HangupCallRequest
from app.models import User, Call, CallAudit, Media, RealtimeBilling, SimulatedBilling
from app.models.transaction import ASSET_DIAMOND, TRANSACTION_LIVE, TRANSACTION_REFUND
from app.database import get_db, get_db_readonly
from app.security import current_user, current_user_readonly
from app.social_notifications import lock_social_users, maybe_add_ai_reaction
from app.tools import add_transaction, userinfo_assets_payload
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

SIMULATED_START_WINDOW = datetime.timedelta(minutes=2)
LEGACY_LIVE_REENTRY_WINDOW = datetime.timedelta(hours=6)


def _legacy_live_cutoff():
    return datetime.datetime.now() - LEGACY_LIVE_REENTRY_WINDOW


def _legacy_live_retired():
    return HTTPException(status_code=410, detail="Legacy live ticket sales have ended")


def _legacy_live_paid_access(call):
    if not call.is_paid or call.created_time <= _legacy_live_cutoff():
        raise _legacy_live_retired()
    return {"code": 200, "data": {}}


def _video_available():
    return or_(Media.object_key != "", Media.url != "")


def _playback_source(media: Media):
    key = media.object_key
    if not key and not media.private_storage:
        key = managed_object_key(media.url)
    return {
        "object_key": key, "url": "" if key or media.private_storage else (media.url or ""),
        "media_id": media.id, "private_storage": media.private_storage,
    }


def _allows_private_live_preview(media, viewer, anchor):
    return (not viewer.is_anchor and anchor.is_anchor and viewer.user_id != anchor.user_id
            and media is not None and media.user_id == anchor.user_id and media.is_video
            and (media.video_type == 2 or (
                media.video_type == 1 and (
                    media.id in config.PRIVATE_PLAYBACK_LIVE_PREVIEW_MEDIA_IDS
                    or (media.private_storage and media.protected_object_key is not None
                        and media.protected_object_key not in config.PRIVATE_PLAYBACK_OBJECT_KEYS)
                )
            )))


def _playback_data(call: Call, response: Response, signed_url: str | None = None):
    result = call.to_dict()
    if call.private_storage and not call.protected_object_key and not call.is_ended:
        raise HTTPException(status_code=503, detail='Private playback is unavailable')
    if call.protected_object_key and not call.is_ended:
        result['url'] = signed_url or sign_private_playback_url(
            call.protected_object_key, private_storage=call.private_storage,
        )
        response.headers['Cache-Control'] = 'private, no-store'
    return result


def _preauthorize_private_url(source):
    # Sign before any legacy debit so a local signing failure cannot deduct funds.
    private_storage = source['private_storage']
    key = protected_video_key(source['object_key'], source['url'], private_storage=private_storage)
    if private_storage and not key:
        raise HTTPException(status_code=503, detail='Private playback is unavailable')
    return sign_private_playback_url(key, private_storage=private_storage) if key else None


def _call_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _record_simulated_dial(db, call, dialed_at):
    audit = CallAudit(call_id=call.id, user_id=call.user_id, anchor_id=call.anchor_id,
                      call_type='ai', is_match=call.call_type == CALL_TYPE_MATCH, tracks_assets=True,
                      dialed_by='user', dialed_at=dialed_at)
    db.add(audit)
    return audit


async def _simulated_audit(db, call):
    if call.call_type in SIMULATED_CALL_TYPES:  # Live preview isn't a 1:1 call.
        return await db.scalar(select(CallAudit).where(CallAudit.call_id == call.id))


def _finish_simulated_audit(audit, reason, ended_at, duration):
    if audit is not None:
        audit.finish(reason=reason, ended_at=ended_at, duration_seconds=duration,
                     ended_by='user' if reason == 'user_manual' else None)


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


def _income_target(price: int, is_match: bool, duration: float, periods: int, first_seconds: int) -> int:
    """Return host income for completed ten-second intervals only."""
    duration = max(0, int(duration or 0))
    first_seconds = max(1, int(first_seconds or 60))
    total = 0
    for period in range(1, max(0, periods) + 1):
        base = 0 if period == 1 and is_match else price
        segment_start = 0 if period == 1 else first_seconds + (period - 2) * 60
        segment_limit = first_seconds if period == 1 else 60
        segment_seconds = min(segment_limit, max(0, duration - segment_start))
        total += prorated_income(base, segment_seconds)
    return total


def _simulated_income_baseline(call: Call, billing: SimulatedBilling) -> int:
    if call.host_wallet_income_disabled:
        return 0
    first_income = 0 if call.call_type == CALL_TYPE_MATCH else billing.call_price
    return first_income + max(0, billing.billing_period - 1) * billing.call_price


def _legacy_income_baseline(call: Call) -> int:
    if call.call_type == CALL_TYPE_LIVE or call.host_wallet_income_disabled:
        return 0
    # New legacy calls persist this exact total. The fallback supports rows
    # created before the field was introduced without changing their debit.
    if call.legacy_income_credited:
        return call.legacy_income_credited
    return 0 if call.call_type == CALL_TYPE_MATCH else (call.legacy_call_price or 0)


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
    response: Response,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Select a video and quote a price without taking a card or diamonds."""
    if data.call_type not in SIMULATED_CALL_TYPES:
        raise HTTPException(status_code=400, detail="Not a simulated call type")
    if user.is_anchor:
        raise HTTPException(status_code=400, detail="Simulated calls require a regular user and an anchor video")

    is_match = data.call_type == CALL_TYPE_MATCH
    filters = authorized_match_filters(user, data.match_filters) if is_match else None
    if data.call_type == CALL_TYPE_AIB:
        # AIB is the legacy playback flow. A real/managed host must never be
        # admitted here: the client version in the field cannot turn a
        # /call/prepare response into a LiveKit session. The AIB candidate
        # endpoint also filters these users, but keep this guard for stale
        # screens and old cached candidate IDs.
        target = await db.scalar(select(User).where(User.user_id == data.peer_id))
        if target is not None and (target.is_real or await host_status(db, target) in (*HOST_INCOME_STATES, 'closed')):
            log_event(logger, logging.INFO, 'call.prepare_rejected', user_id=user.user_id,
                      peer_id=data.peer_id, call_type=data.call_type,
                      reason='real_host_requires_realtime')
            raise HTTPException(status_code=409, detail='Real-time call is required')

    query = select(Media, User.call_price).join(User, User.user_id == Media.user_id).where(
        Media.video_type == 1, Media.is_video.is_(True), _video_available(),
        User.is_anchor.is_(True), User.call_price >= 0, not_managed_host(User),
    )
    if is_match or data.call_type == CALL_TYPE_AIB:
        # The app tries real-time matching first; playback is the AI fallback.
        # AIB must remain a playback-only path even for old clients.
        query = query.where(User.is_real.is_(False))
    else:
        query = query.where(Media.user_id == data.peer_id)
    if is_match:
        query = query.where(User.user_id.not_in(recent_skipped_match_peers(user.user_id, _call_now())))
    if not (await get_ai_settings(db)).anchors_online:
        query = query.where(User.is_real.is_(True))
    candidates = (await db.execute(apply_match_filters(query, filters))).all()
    if not candidates:
        if filters is not None:
            return {"code": NO_FILTERED_MATCH, "message": "No match for the selected filters"}
        raise HTTPException(status_code=400, detail="No call video available")
    media, quoted_price = random.choice(candidates)
    price = whole_price(quoted_price)
    if initial_debit(user, price, is_match) is None:
        return {"code": 2001, "msg": "Insufficient balance"}

    dialed_at = _call_now()
    call = Call(user_id=user.user_id, anchor_id=media.user_id, call_type=data.call_type,
                created_time=dialed_at, updated_time=dialed_at, **_playback_source(media))
    db.add(call)
    await db.flush()
    _record_simulated_dial(db, call, dialed_at)
    db.add(SimulatedBilling(call_id=call.id, call_price=price, start_expires_at=dialed_at + SIMULATED_START_WINDOW))
    return {"code": 200, "data": _playback_data(call, response) | {"call_price": price, "billing_pending": True}}


@router.post("/call/create")
async def createCall(
    data: CreateCallRequest,
    background: BackgroundTasks,
    response: Response,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function")
):
    """Create a call."""

    if data.call_type in RTC_CALL_TYPES:
        raise HTTPException(status_code=400, detail="Use the real-time call endpoint")
    if data.call_type not in (*SIMULATED_CALL_TYPES, CALL_TYPE_LIVE):
        raise HTTPException(status_code=400, detail="Invalid call type")
    if data.call_type != CALL_TYPE_LIVE and user.is_anchor:
        raise HTTPException(status_code=400, detail="Simulated calls require a regular payer")

    if data.call_type != CALL_TYPE_MATCH:
        peer = await db.scalar(select(User).where(User.user_id == data.peer_id))
        if peer is not None and await host_status(db, peer) in (*HOST_INCOME_STATES, 'closed'):
            raise HTTPException(409, 'This host can only be reached through real-time calls')

    used_card = False
    call_price = 0
    free_seconds = 0
    if data.call_type == CALL_TYPE_MATCH:
        filters = authorized_match_filters(user, data.match_filters)
        if not (await get_ai_settings(db)).anchors_online:
            if filters is not None:
                return {"code": NO_FILTERED_MATCH, "message": "No match for the selected filters"}
            raise HTTPException(status_code=400, detail="Create match call failed")
        query = select(Media).join(User, User.user_id == Media.user_id).where(
            Media.video_type == 1, Media.is_video.is_(True), _video_available(),
            User.is_anchor.is_(True), User.is_real.is_(False), User.call_price >= 0, not_managed_host(User))
        media_result = await db.execute(apply_match_filters(query, filters))
        medias = media_result.scalars().all()
        if not medias:
            if filters is not None:
                return {"code": NO_FILTERED_MATCH, "message": "No match for the selected filters"}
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
        source = _playback_source(media)
        signed_url = _preauthorize_private_url(source)
        await add_task_progress(db, user.user_id, TYPE_MATCH_TIMES, 1)
        used_card = debit.used_card
        try:
            call_price = whole_price(anchor.call_price)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call price") from exc
        free_seconds = MATCH_FREE_SECONDS
        call = Call(
            user_id=user.user_id,
            anchor_id=media.user_id,
            **source,
            call_type=data.call_type,
            legacy_first_diamond_charge=0,
            legacy_call_price=call_price,
            created_time=_call_now(),
            updated_time=_call_now(),
        )
        db.add(call)
        await db.flush()
        audit = _record_simulated_dial(db, call, call.created_time)
        await apply_call_debit(db, user, debit, True, notify=False, audit=audit)
        _notify_assets_after_commit(background, user)
        await maybe_add_ai_reaction(db, background, user, anchor)
        log_event(logger, logging.INFO, "call.created", user_id=user.user_id, call_id=call.id, call_type=call.call_type)

        return {
            "code": 200,
            "data": _playback_data(call, response, signed_url) | {'used_card': used_card, 'call_price': call_price, 'free_seconds': free_seconds},
        }
        
    elif data.call_type == CALL_TYPE_LIVE:
        if await are_paired(db, user.user_id, data.peer_id):
            raise HTTPException(400, 'Cannot call between your own identities')
        anchor = await db.scalar(select(User).where(User.user_id == data.peer_id))
        if not anchor:
            raise HTTPException(status_code=404, detail="User not found")
        if anchor.is_real:
            raise HTTPException(status_code=409, detail="Real-time call is required")

        party_settings = await get_party_settings(db, user.package_name)
        if not party_settings["enabled"] or not party_settings["show_recorded"]:
            raise HTTPException(status_code=410, detail="Recorded Party is unavailable")
        if is_ai_anchor(anchor) and not (await get_ai_settings(db)).anchors_online:
            raise HTTPException(status_code=409, detail="Anchor is offline")

        recent_calls = select(Call).where(
            Call.user_id == user.user_id,
            Call.anchor_id == data.peer_id,
            Call.call_type == CALL_TYPE_LIVE,
            Call.created_time > _legacy_live_cutoff(),
        )
        result = await db.execute(recent_calls.order_by(Call.created_time.desc()).limit(1))
        recent_call = result.scalar_one_or_none()
        # Selecting another Party video must create a new playback session so
        # its own pricing override is honored.
        if recent_call is not None and data.media_id is not None and recent_call.media_id != data.media_id:
            recent_call = None
        if recent_call and (snapshot_key := recent_call.protected_object_key):
            if user.is_anchor or not anchor.is_anchor or user.user_id == anchor.user_id:
                raise HTTPException(status_code=403, detail="Private live playback is unavailable")
            selected = await db.get(Media, recent_call.media_id) if recent_call.media_id is not None else None
            if (not _allows_private_live_preview(selected, user, anchor)
                    or selected.protected_object_key != snapshot_key):
                recent_call = None
        if recent_call:
            pricing = recorded_settings_for_media(party_settings, recent_call.media_id)
            is_free = recorded_is_free_for_viewer(user, pricing)
            return {
                "code": 200,
                "data": _playback_data(recent_call, response) | {
                    'call_price': recent_call.legacy_call_price or recorded_call_price(anchor.call_price, pricing),
                    'free_seconds': 0 if is_free else pricing["free_seconds"],
                    'is_paid': bool(is_free or recent_call.is_paid),
                },
            }

        media_query = select(Media).where(
            Media.user_id == data.peer_id, Media.video_type != 0, Media.is_video.is_(True), _video_available(),
        )
        if data.media_id is not None:
            media_query = media_query.where(Media.id == data.media_id)
        media_result = await db.execute(media_query)
        medias = [media for media in media_result.scalars() if (
            (not media.private_storage and not media.protected_object_key)
            or (media.protected_object_key and _allows_private_live_preview(media, user, anchor))
        )]
        if not medias:
            raise HTTPException(status_code=400, detail="Create live call failed")

        media = medias[0] if data.media_id is not None else random.choice(medias)
        pricing = recorded_settings_for_media(party_settings, media.id)
        is_free = recorded_is_free_for_viewer(user, pricing)
        price = recorded_call_price(anchor.call_price, pricing)
        call = Call(
            user_id=user.user_id,
            anchor_id=media.user_id,
            **_playback_source(media),
            call_type=data.call_type,
            legacy_call_price=price,
        )
        db.add(call)
        if is_ai_anchor(anchor):
            viewer, live_anchor = await lock_social_users(db, user.user_id, anchor.user_id)
            if viewer is not None and live_anchor is not None:
                await maybe_add_ai_reaction(db, background, viewer, live_anchor)
        await db.flush()
        log_event(logger, logging.INFO, "call.created", user_id=user.user_id, call_id=call.id, call_type=call.call_type)

        return {
            "code": 200,
            "data": _playback_data(call, response) | {
                'call_price': price,
                'free_seconds': 0 if is_free else pricing["free_seconds"],
                # This is a viewer entitlement flag. The persisted call remains unpaid
                # so ending a free playback can never trigger a refund.
                'is_paid': bool(is_free),
            },
        }
    
    else:
        media_result = await db.execute(select(Media).where(Media.user_id == data.peer_id, Media.video_type == 1, Media.is_video == True, _video_available()))
        medias = media_result.scalars().all()
        if len(medias) <= 0:
            raise HTTPException(status_code=400, detail="Create call failed")

        user, anchor = await call_wallets(db, user.user_id, data.peer_id)
        if user is None:
            raise HTTPException(status_code=409, detail="Invalid call participants")
        if is_ai_anchor(anchor) and not (await get_ai_settings(db)).anchors_online:
            raise HTTPException(status_code=409, detail="Anchor is offline")
        try:
            call_price = whole_price(anchor.call_price)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call price") from exc
        debit = initial_debit(user, call_price, False)
        if debit is None:
            log_event(logger, logging.INFO, "call.rejected", operation="create",
                      user_id=user.user_id, reason="insufficient_balance", call_type=data.call_type)
            return {"code": 2001, "msg": "Insufficient balance"}
        media = random.choice(medias)
        source = _playback_source(media)
        signed_url = _preauthorize_private_url(source)
        used_card = debit.used_card
        free_seconds = debit.initial_free_seconds
        is_paid = not used_card

        call = Call(
            user_id=user.user_id,
            anchor_id=media.user_id,
            **source,
            call_type=data.call_type,
            is_paid=is_paid,
            legacy_first_diamond_charge=0 if used_card else debit.amount,
            host_wallet_income_disabled=bool(anchor.is_real),
            legacy_call_price=call_price,
            created_time=_call_now(),
            updated_time=_call_now(),
        )
        db.add(call)
        await db.flush()
        audit = _record_simulated_dial(db, call, call.created_time)
        await apply_call_debit(db, user, debit, False, notify=False, audit=audit)
        income = (anchor_income(debit, call_price, is_match=False, first=True)
                  if not call.host_wallet_income_disabled else 0)
        await change_anchor_income(db, anchor, income, False)
        call.legacy_income_credited = income
        _notify_assets_after_commit(background, user)
        if income:
            _notify_assets_after_commit(background, anchor)
        await maybe_add_ai_reaction(db, background, user, anchor)
        log_event(logger, logging.INFO, "call.created", user_id=user.user_id, call_id=call.id, call_type=call.call_type)

        return {
            "code": 200,
            "data": _playback_data(call, response, signed_url) | {'used_card': used_card, 'call_price': call_price, 'free_seconds': free_seconds},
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
        audit = await _simulated_audit(db, call)
        if (wallet.balance or 0) < billing.call_price:
            call.is_ended = True
            call.updated_time = billing.paid_until
            duration = int(_simulated_duration(billing, call.updated_time))
            _finish_simulated_audit(audit, 'insufficient_balance', now, duration)
            if call.call_type == CALL_TYPE_CALL:
                await add_task_progress(db, user.user_id, TYPE_ACTIVE_CALL, duration)
            return {"code": 2001, "msg": "Insufficient balance"}
        debit = CallDebit(ASSET_DIAMOND, billing.call_price, 60)
        is_match = call.call_type == CALL_TYPE_MATCH
        await apply_call_debit(db, wallet, debit, is_match, notify=False, audit=audit)
        income = 0 if call.host_wallet_income_disabled else debit.amount
        await change_anchor_income(db, anchor, income, is_match)
        now = _call_now()
        billing.billing_period += 1
        billing.paid_until = now + datetime.timedelta(seconds=debit.seconds)
        call.updated_time = now
        call.is_paid = True
        _notify_assets_after_commit(background, wallet)
        if income:
            _notify_assets_after_commit(background, anchor)
        return _simulated_payment_state(billing, now)

    result = await db.execute(select(User).where(User.user_id == call.anchor_id))
    anchor = result.scalar_one_or_none()
    if not anchor:
        raise HTTPException(status_code=404, detail="Anchor not found")
        
    if call.call_type == CALL_TYPE_LIVE:
        party_settings = await get_party_settings(db, user.package_name)
        pricing = recorded_settings_for_media(party_settings, call.media_id)
        if recorded_is_free_for_viewer(user, pricing) or (call.legacy_call_price or 0) <= 0:
            return {"code": 200, "data": {}}
        if call.is_paid:
            return {"code": 200, "data": {}}
        await locked_wallet(db, user.user_id)
        free_seconds = max(0, int(pricing.get("free_seconds", 30)))
        elapsed = (call.updated_time - call.created_time).total_seconds()
        if free_seconds <= 0 or elapsed >= free_seconds:
            live_price = call.legacy_call_price or recorded_call_price(anchor.call_price, pricing)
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
            await apply_call_debit(db, user, CallDebit(ASSET_DIAMOND, price, 60), is_match,
                                   notify=False, audit=await _simulated_audit(db, call))
            income = 0 if call.host_wallet_income_disabled else price
            await change_anchor_income(db, anchor, income, is_match)
            call.legacy_income_credited = _legacy_income_baseline(call) + income
            if price:
                _notify_assets_after_commit(background, user)
            if income:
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
        if is_ai_anchor(anchor) and not (await get_ai_settings(db)).anchors_online:
            raise HTTPException(status_code=409, detail="Anchor is offline")
        now = _call_now()
        if now >= billing.start_expires_at:
            raise HTTPException(status_code=409, detail="Call preparation expired")
        is_match = call.call_type == CALL_TYPE_MATCH
        debit = initial_debit(wallet, billing.call_price, is_match)
        if debit is None:
            return {"code": 2001, "msg": "Insufficient balance"}
        if is_match:
            await add_task_progress(db, user.user_id, TYPE_MATCH_TIMES, 1)
        await apply_call_debit(db, wallet, debit, is_match, notify=False, audit=await _simulated_audit(db, call))
        call.host_wallet_income_disabled = bool(anchor.is_real)
        income = (anchor_income(debit, billing.call_price, is_match=is_match, first=True)
                  if not call.host_wallet_income_disabled else 0)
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
        await maybe_add_ai_reaction(db, background, wallet, anchor)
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

    audit = await _simulated_audit(db, call)
    call.is_ended = True
    ended_at = _call_now()
    call.updated_time = ended_at
    reason = 'user_manual' if data.end_reason == 'manual' else (data.end_reason or 'client_end_unclassified')
    if billing is not None and billing.billing_period == 0:
        _finish_simulated_audit(audit, reason, ended_at, 0)
        return {"code": 200, "data": {}}

    if billing is not None:
        call.updated_time = min(call.updated_time, billing.paid_until)
        duration = _simulated_duration(billing, call.updated_time)
    else:
        duration = (call.updated_time - call.created_time).total_seconds()

    _finish_simulated_audit(audit, reason, ended_at, duration)

    income_credited = (_simulated_income_baseline(call, billing) if billing is not None
                       else _legacy_income_baseline(call))
    refund_income = False
    if not data.user_hangup and call.is_paid and (ended_at - call.created_time).total_seconds() < 30:
        refund_income = True
        if billing is None and call.legacy_first_diamond_charge is None:
            anchor = await db.scalar(select(User).where(User.user_id == call.anchor_id))
            if not anchor:
                raise HTTPException(status_code=404, detail="Anchor not found")
            # Keep the legacy ledger amount, using the saved quote if available.
            price = call.legacy_call_price if call.legacy_call_price is not None else anchor.call_price
            await add_transaction(user, price, asset_type=ASSET_DIAMOND,
                                  transaction_type=TRANSACTION_REFUND, db=db)
        else:
            if billing is None:
                refund_price = call.legacy_first_diamond_charge
                reverse_income = refund_price > 0 and not call.host_wallet_income_disabled
            else:
                refund_price = billing.call_price if billing.billing_period == 1 and not billing.used_card else 0
                reverse_income = billing.first_income_credited
            ids = (call.user_id, call.anchor_id) if reverse_income else (call.user_id,)
            if refund_price <= 0:
                ids = ()
            wallets = {uid: await locked_wallet(db, uid) for uid in sorted(ids)}
            if (wallet := wallets.get(call.user_id)) is not None:
                await refund_call_debit(db, wallet, CallDebit(ASSET_DIAMOND, refund_price, 60), audit=audit)
                _notify_assets_after_commit(background, wallet)
            if (anchor := wallets.get(call.anchor_id)) is not None:
                await change_anchor_income(db, anchor, -refund_price, False)
                income_credited -= refund_price
                _notify_assets_after_commit(background, anchor)

    if income_credited:
        if billing is not None:
            first_seconds = billing.free_seconds or (MATCH_FREE_SECONDS if call.call_type == CALL_TYPE_MATCH else 60)
            periods = billing.billing_period
            target_income = 0 if refund_income else _income_target(
                billing.call_price, call.call_type == CALL_TYPE_MATCH, duration, periods, first_seconds
            )
        else:
            price = call.legacy_call_price or 0
            first_income = 0 if call.call_type == CALL_TYPE_MATCH else price
            renewals = ((income_credited - first_income) // price) if price else 0
            periods = max(1, 1 + renewals)
            first_seconds = MATCH_FREE_SECONDS if call.call_type == CALL_TYPE_MATCH else 60
            target_income = 0 if refund_income else _income_target(
                price, call.call_type == CALL_TYPE_MATCH, duration, periods, first_seconds
            )
        delta = target_income - income_credited
        if delta:
            _, anchor = await call_wallets(db, call.user_id, call.anchor_id)
            if anchor is not None:
                await change_anchor_income(db, anchor, delta, call.call_type == CALL_TYPE_MATCH)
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
    """Get paginated calls and completed unanswered attempts for a user, newest first.

    Only the current user's own records can be queried; passing another
    user's ID is rejected.
    """
    target_user_id = user_id if user_id is not None else user.user_id
    if target_user_id != user.user_id:
        raise HTTPException(status_code=403, detail="Permission denied")

    # For RTC, user_id is the payer even when the anchor initiated the call.
    # Simulated calls only involve the viewer and stay in their history.
    call_peer_id = case((Call.user_id == target_user_id, Call.anchor_id), else_=Call.user_id)
    calls = select(
        Call.id.label("call_id"), literal(None, Integer).label("audit_id"), Call.created_time,
        call_peer_id.label("peer_id"),
    ).where(
        or_(Call.user_id == target_user_id,
            (Call.anchor_id == target_user_id) & Call.call_type.in_(RTC_CALL_TYPES)),
        Call.call_type != CALL_TYPE_LIVE,
        ~select(SimulatedBilling.call_id).where(
            SimulatedBilling.call_id == Call.id, SimulatedBilling.billing_period == 0,
        ).correlate(Call).exists(),
        ~select(RealtimeBilling.session_id).where(
            RealtimeBilling.call_id == Call.id, or_(RealtimeBilling.opened.is_(False),
                (RealtimeBilling.billing_period == 1) & (RealtimeBilling.applied_period == 0)),
        ).exists(),
    )
    # Unanswered RTC attempts have no billable Call. Unanswered playback has one,
    # but its billing never started. Neither overlaps the existing history above.
    audit_peer_id = case((CallAudit.user_id == target_user_id, CallAudit.anchor_id), else_=CallAudit.user_id)
    attempts = (
        select(CallAudit.call_id, CallAudit.id, CallAudit.dialed_at, audit_peer_id)
        .outerjoin(SimulatedBilling, SimulatedBilling.call_id == CallAudit.call_id)
        .where(
            CallAudit.ended_at.is_not(None), CallAudit.duration_seconds == 0,
            or_(
                (CallAudit.call_type == "real") & CallAudit.call_id.is_(None)
                & or_(CallAudit.user_id == target_user_id, CallAudit.anchor_id == target_user_id),
                (CallAudit.call_type == "ai") & (CallAudit.user_id == target_user_id)
                & (SimulatedBilling.billing_period == 0),
            ),
            # Existing apps require a peer_info object to decode a record.
            select(User.user_id).where(User.user_id == audit_peer_id).exists(),
        )
    )
    history = calls.union_all(attempts).subquery()
    total = await db.scalar(select(func.count()).select_from(history))
    page_order = (history.c.created_time.desc(), history.c.call_id.desc().nulls_last(), history.c.audit_id.desc())
    page_rows = (
        select(history).order_by(*page_order).offset((page - 1) * page_size).limit(page_size)
    ).subquery()
    result = await db.execute(
        select(Call, CallAudit, SimulatedBilling, page_rows.c.peer_id).select_from(page_rows)
        .outerjoin(Call, Call.id == page_rows.c.call_id)
        .outerjoin(CallAudit, CallAudit.id == page_rows.c.audit_id)
        .outerjoin(SimulatedBilling, SimulatedBilling.call_id == Call.id)
        .order_by(page_rows.c.created_time.desc(), page_rows.c.call_id.desc().nulls_last(), page_rows.c.audit_id.desc())
    )
    records = result.all()

    # 批量取对端用户信息，避免 N+1 查询
    peer_ids = {peer_id for _, _, _, peer_id in records if peer_id}
    peers = {}
    if peer_ids:
        peer_result = await db.execute(select(User).where(User.user_id.in_(peer_ids)))
        peers = {peer.user_id: peer for peer in peer_result.scalars().all()}

    online_statuses = await get_user_online_statuses(db, list(peers.values()))

    items = []
    for call, audit, billing, peer_id in records:
        peer = peers.get(peer_id)
        if audit is not None:
            # Audit-only RTC entries need an integer display ID without colliding with real Call IDs.
            item = {
                "call_id": call.id if call is not None else -audit.id,
                "call_type": call.call_type if call is not None else (
                    CALL_TYPE_RTC_MATCH if audit.is_match else CALL_TYPE_RTC
                ),
                "is_ended": True,
                "is_paid": False,
                "duration_seconds": 0,
                "created_time": int(audit.dialed_at.timestamp()),
                "updated_time": int(audit.ended_at.timestamp()),
            }
        else:
            duration_seconds = 0
            if call.is_ended and call.created_time and call.updated_time:
                if billing is not None:
                    duration_seconds = int(_simulated_duration(billing, call.updated_time))
                else:
                    duration_seconds = max(0, int((call.updated_time - call.created_time).total_seconds()))
            item = {
                "call_id": call.id,
                "call_type": call.call_type,
                "is_ended": call.is_ended,
                "is_paid": call.is_paid,
                "duration_seconds": duration_seconds,
                "created_time": int(call.created_time.timestamp()) if call.created_time else None,
                "updated_time": int(call.updated_time.timestamp()) if call.updated_time else None,
            }
        items.append({
            **item,
            "peer_id": peer_id,
            "peer_info": {
                "user_id": peer.user_id,
                "nickname": peer.nickname,
                "avatar": peer.resolved_avatar,
                "gender": peer.gender,
                "is_anchor": bool(peer.is_anchor),
                "is_real": bool(peer.is_real),
                "online_status": online_statuses[peer.user_id],
            } if peer is not None else None,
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
