"""Appointment holds in the guest wallet and separate host earnings."""
import asyncio
import json
import logging
import os
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import case, or_, select, update

from app import database
from app.chat_delivery import deliver_pending_chat_messages, store_chat_message
from app.config import ENV_MODE
from app.host_booking_schedule import HORIZON, LEAD, eligible_host, intervals, now, utc
from app.host_identity import are_paired
from app.host_settlement import has_unfinished_call, host_status, host_status_in, record_appointment_earning
from app.media_playback import public_asset_url
from app.models import HostSettlementConfig, User
from app.models.call_audit import CallAudit
from app.models.host_appointment import HostAppointment
from app.models.message import APPOINTMENT_MESSAGE
from app.models.host_booking_slot import HostBookingPreference, HostBookingSlot
from app.models.transaction import ASSET_DIAMOND, TRANSACTION_CALL, TRANSACTION_REFUND
from app.models.user_block import UserBlock
from app.tools import add_transaction, send_userinfo_assets_notification
from app.wallet import locked_wallet
from app.ws_manager import ws_manager

logger = logging.getLogger(__name__)
TEST_PACKAGE = 'com.example.abtest'
LIVE_PACKAGE = 'com.chatstar.kekiki'
GRACE = timedelta(minutes=5)
FREE_CANCEL = timedelta(minutes=5)
CHECK_IN = timedelta(minutes=5)
PRESENCE_TTL = 35
AUTO_FINAL_GRACE = 45  # Allow a final foreground heartbeat after the entry window closes.
GRACE_SECONDS = int(GRACE.total_seconds())
PAGE_SIZE = 50


class AppointmentRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    host_user_id: int = Field(strict=True, gt=0, le=2_147_483_647)
    request_key: UUID
    starts_at: AwareDatetime
    minutes: Literal[3, 5, 10]
    expected_minute_price: int = Field(strict=True, gt=0, le=214_748_364)


def test_account(user):
    return ENV_MODE == 'develop' and user.package_name == TEST_PACKAGE and not user.is_review


def checkout_enabled(user):
    if user.package_name == LIVE_PACKAGE:
        return not user.is_review
    return test_account(user) and os.getenv('BOOKING_CHECKOUT_SANDBOX_ENABLED') == '1'


def can_manage(user):
    # Access to existing orders is independent of whether new holds are allowed.
    return test_account(user) or (user.package_name == LIVE_PACKAGE and not user.is_review)


def visible_to_guests(user):
    if user.is_anchor or user.is_review:
        raise HTTPException(403, 'booking_for_guests_only')


def _catalogue(user):
    stmt = select(User).join(HostBookingPreference, HostBookingPreference.host_id == User.id).where(
        User.package_name == user.package_name, *eligible_host(),
        HostBookingPreference.accepting_bookings.is_(True),
        User.call_price > 0, User.call_price <= 214_748_364,
    )
    return stmt if test_account(user) else stmt.where(host_status_in(User, ('active',)),
        select(HostSettlementConfig.id).where(HostSettlementConfig.id == 1,
                                             HostSettlementConfig.diamonds_per_usd > 0).exists())


async def has_bookable_hosts(db, viewer):
    if not checkout_enabled(viewer) or viewer.is_anchor:
        return False
    return await db.scalar(_catalogue(viewer).with_only_columns(User.id).limit(1)) is not None


def _catalogue_data(viewer, hosts, *, is_open, at):
    return {'sandbox': test_account(viewer), 'can_book': is_open,
            'first_at': (at + LEAD).isoformat(), 'last_at': (at + HORIZON).isoformat(),
            'minutes': [3, 5, 10], 'balance': (viewer.balance or 0) if is_open else None,
            'hosts': [{'user_id': host.user_id, 'name': host.nickname or str(host.user_id),
                       'avatar': host.resolved_avatar, 'minute_price': host.call_price} for host in hosts]}


async def catalogue(db, viewer, *, live_client=False):
    is_open = (live_client or test_account(viewer)) and checkout_enabled(viewer)
    hosts = await db.scalars(_catalogue(viewer).order_by(User.id).limit(50)) if is_open else []
    return _catalogue_data(viewer, hosts, is_open=is_open, at=now())


def _upcoming_for_host(viewer, host_user_id, at):
    host_id = select(User.id).where(User.user_id == host_user_id, User.package_name == viewer.package_name)
    return (HostAppointment.guest_id == viewer.id, HostAppointment.host_id.in_(host_id),
            HostAppointment.status == 'reserved', HostAppointment.starts_at >= int(at.timestamp()))


async def host_catalogue(db, viewer, host_user_id, *, live_client=False):
    at = now()
    compatible = live_client or test_account(viewer)
    host = None
    if compatible and checkout_enabled(viewer):
        candidate = await db.scalar(_catalogue(viewer).where(User.user_id == host_user_id, User.id != viewer.id))
        if (candidate is not None and not await are_paired(db, viewer.user_id, candidate.user_id)
                and not await _pair_blocked(db, viewer, candidate)):
            host = candidate
    has_upcoming = compatible and can_manage(viewer) and bool(await db.scalar(
        select(HostAppointment.id).where(*_upcoming_for_host(viewer, host_user_id, at)).limit(1)))
    return _catalogue_data(viewer, [host] if host else [], is_open=host is not None, at=at) | {
        'has_upcoming': has_upcoming,
    }


def serialize(row, *, for_host=False, at=None):
    at = at or now()
    starts_at = utc(row.starts_at)
    total = row.minutes * row.minute_price
    waiting = row.status == 'reserved' and row.rtc_session_id is None
    can_cancel = waiting and at < starts_at
    status = row.status
    if row.resolution == 'completed':
        status = 'completed'
    elif row.resolution in ('guest_no_show', 'late_cancel_ready', 'late_cancel_forfeited'):
        status = 'forfeited'
    charged = row.charged_diamonds or 0
    return {'id': row.id, 'name': row.guest_name if for_host else row.host_name,
            'starts_at': starts_at.isoformat(),
            'minutes': row.minutes, 'minute_price': row.minute_price,
            'total': total, 'status': status, 'resolution': row.resolution, 'sandbox': row.sandbox,
            'charged_diamonds': charged,
            'refunded_diamonds': total - charged if row.refund_transaction_id is not None else 0,
            'wait_from': (starts_at - CHECK_IN).isoformat(),
            'check_in_at': (starts_at - CHECK_IN).isoformat(),  # Older apps use /ready.
            'join_until': (starts_at + GRACE).isoformat(),
            'can_check_in': not row.sandbox and waiting and
            starts_at - CHECK_IN <= at <= starts_at + GRACE + timedelta(seconds=PRESENCE_TTL),
            'can_cancel': can_cancel and (not for_host or not row.sandbox),
            'free_cancel_until': (starts_at if row.sandbox else starts_at - FREE_CANCEL).isoformat()}


async def list_bookings(db, account, *, for_host=False, page=1, upcoming_host=None):
    column = HostAppointment.host_id if for_host else HostAppointment.guest_id
    at = now()
    filters = (column == account.id,) if upcoming_host is None else _upcoming_for_host(account, upcoming_host, at)
    if not for_host:
        filters = (*filters, HostAppointment.guest_history_hidden.is_(False))
    active = HostAppointment.status == 'reserved'
    order = (case((active, 0), else_=1),
             case((active, HostAppointment.starts_at), else_=-HostAppointment.starts_at), HostAppointment.id)
    rows = list(await db.scalars(select(HostAppointment).where(*filters).order_by(*order)
                                 .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)))
    peers = {row.guest_id if for_host else row.host_id for row in rows[:PAGE_SIZE]}
    identities = await db.execute(select(User.id, User.user_id, User.avatar).where(User.id.in_(peers))) if peers else []
    identities = {account_id: (user_id, public_asset_url(avatar)) for account_id, user_id, avatar in identities}
    bookings = []
    for row in rows[:PAGE_SIZE]:
        peer_id, avatar = identities.get(row.guest_id if for_host else row.host_id, (None, None))
        bookings.append(serialize(row, for_host=for_host, at=at) | {'peer_user_id': peer_id, 'peer_avatar': avatar, 'server_now': at.isoformat()})
    return {'bookings': bookings, 'has_more': len(rows) > PAGE_SIZE}


async def hide_guest_booking_history(db, viewer, booking_id):
    if not can_manage(viewer):
        raise HTTPException(404, 'booking_not_found')
    row = await db.scalar(select(HostAppointment).where(HostAppointment.id == booking_id,
                          HostAppointment.guest_id == viewer.id).with_for_update())
    if row is None:
        raise HTTPException(404, 'booking_not_found')
    if row.status not in ('cancelled', 'released'):
        raise HTTPException(409, 'booking_not_ended')
    # Hide it from the guest's list only; keep details, chat references, and settlement intact.
    row.guest_history_hidden = True


async def create_appointment(db, viewer, request, *, automatic=False, background_tasks=None):
    if not checkout_enabled(viewer):
        raise HTTPException(404, 'booking_not_open')
    # Share the ordered wallet locks with RTC. Both account locks serialize
    # conflict checks across workers, even for the same guest with different hosts.
    expected_session = viewer.login_session_id
    wallets = {uid: await locked_wallet(db, uid) for uid in sorted({viewer.user_id, request.host_user_id})}
    guest = wallets[viewer.user_id]
    if (guest is None or guest.id != viewer.id or guest.login_session_id != expected_session
            or not checkout_enabled(guest)):
        raise HTTPException(403, 'booking_for_guests_only')
    visible_to_guests(guest)
    key = str(request.request_key)
    previous = await db.scalar(select(HostAppointment).where(HostAppointment.guest_id == guest.id,
                                                             HostAppointment.request_key == key))
    host = wallets[request.host_user_id]
    if previous is not None:
        if (host is None or host.id != previous.host_id or request.starts_at != utc(previous.starts_at)
                or request.minutes != previous.minutes or request.expected_minute_price != previous.minute_price):
            raise HTTPException(409, 'booking_request_reused')
        return previous
    if (host is None or host.id == guest.id or await are_paired(db, guest.user_id, request.host_user_id)
            or await _pair_blocked(db, guest, host)
            or await db.scalar(_catalogue(guest).with_only_columns(User.id).where(User.id == host.id)) is None):
        raise HTTPException(409, 'booking_host_unavailable')
    if request.expected_minute_price != host.call_price:
        raise HTTPException(409, 'booking_price_changed')
    at = now()
    [(start, minutes)] = intervals([request], at)
    parties = (guest.id, host.id)
    end = start + minutes * 60 + (0 if test_account(guest) else GRACE_SECONDS)
    existing_end = (HostAppointment.starts_at + HostAppointment.minutes * 60 +
                    case((HostAppointment.sandbox.is_(True), 0), else_=GRACE_SECONDS))
    # Include both parties' existing reservations (even after a role change).
    # Use half-open intervals so a booking can start when the prior one ends.
    if await db.scalar(select(HostAppointment.id).where(
        or_(HostAppointment.guest_id.in_(parties), HostAppointment.host_id.in_(parties)),
        HostAppointment.status == 'reserved',
        HostAppointment.starts_at < end,
        existing_end > start,
    ).limit(1)):
        raise HTTPException(409, 'booking_time_taken')
    if await db.scalar(select(HostBookingSlot.id).where(
        HostBookingSlot.host_id == host.id, HostBookingSlot.status == 'reserved',
        HostBookingSlot.starts_at < start + minutes * 60,
        HostBookingSlot.starts_at + HostBookingSlot.minutes * 60 > start,
    ).limit(1)):
        raise HTTPException(409, 'booking_time_taken')
    total = host.call_price * minutes
    if (guest.balance or 0) < total:
        raise HTTPException(409, 'booking_insufficient_balance')
    guest.balance -= total
    txn = await add_transaction(guest, -total, ASSET_DIAMOND, TRANSACTION_CALL, db, notify=False)
    await db.flush()
    row = HostAppointment(id=uuid4().hex, host_id=host.id, guest_id=guest.id, request_key=key,
                          host_name=host.nickname or str(host.user_id), guest_name=guest.nickname or str(guest.user_id),
                          starts_at=start, minutes=minutes, minute_price=host.call_price,
                          status='reserved', hold_transaction_id=txn.id, sandbox=test_account(guest),
                          automatic_attendance=automatic and not test_account(guest))
    db.add(row)
    # Hold, booking and message commit together. An idempotent retry returns
    # before this point, so it never creates or sends a second card.
    message = store_chat_message(db, guest.user_id, host.user_id, APPOINTMENT_MESSAGE, json.dumps({
        'id': row.id, 'starts_at': utc(start).isoformat(), 'minutes': minutes,
    }), replay_on_reconnect=True)
    await db.flush()
    if background_tasks is not None:
        background_tasks.add_task(deliver_pending_chat_messages, host.user_id, message_id=message.id)
    return row


def _presence_key(account):
    return ws_manager.session_presence_key(account.user_id, account.login_session_id)


def _online(account):
    return _presence_key(account) is not None


def _fresh(row, side, account, at):
    seen = getattr(row, f'{side}_seen_at')
    return (seen is not None and 0 <= at - seen <= PRESENCE_TTL and _online(account)
            and getattr(row, f'{side}_presence_key') == _presence_key(account))


def _waited(row, side, account):
    seen = getattr(row, f'{side}_seen_at')
    since = getattr(row, f'{side}_wait_since')
    deadline = row.starts_at + GRACE_SECONDS
    return (since is not None and since <= row.starts_at
            and seen is not None and deadline <= seen <= deadline + PRESENCE_TTL
            and _online(account) and getattr(row, f'{side}_presence_key') == _presence_key(account))


async def _parties_for_order(db, predicate, *, viewer=None):
    # Financial booking mutations lock both wallets before refreshing the order.
    # Use public ID order, including when called from the RTC meter.
    expected_session = viewer.login_session_id if viewer is not None else None
    lookup = await db.scalar(select(HostAppointment).where(predicate))
    if lookup is None or (viewer is not None and viewer.id not in (lookup.guest_id, lookup.host_id)):
        return None, None, None
    ids = (await db.execute(select(User.id, User.user_id).where(
        User.id.in_((lookup.guest_id, lookup.host_id))).order_by(User.user_id))).all()
    wallets = {key: await locked_wallet(db, uid) for key, uid in ids}
    row = await db.scalar(select(HostAppointment).where(predicate).with_for_update()
                          .execution_options(populate_existing=True))
    guest, host = wallets.get(lookup.guest_id), wallets.get(lookup.host_id)
    if (row is None or (viewer is not None and
            (wallets.get(viewer.id) is None or wallets[viewer.id].login_session_id != expected_session))):
        return None, None, None
    return row, guest, host


async def _settle(db, guest, host, row, *, status, reason, charge=0):
    if row.status != 'reserved':
        return row
    total = row.minutes * row.minute_price
    if row.sandbox:
        charge = 0
    if charge:
        earning = await record_appointment_earning(db, host, row.id, charge)
        if earning is None:
            # No payable destination: don't keep a charge that cannot be settled.
            charge, reason, status = 0, 'host_unavailable', 'released'
    refunded = total - charge
    if refunded:
        guest.balance = (guest.balance or 0) + refunded
        txn = await add_transaction(guest, refunded, ASSET_DIAMOND, TRANSACTION_REFUND, db, notify=False)
        await db.flush()
        row.refund_transaction_id = txn.id
    row.status, row.resolution = status, reason
    row.charged_diamonds, row.settled_at = charge, int(now().timestamp())
    return row


async def cancel_appointment(db, viewer, booking_id):
    if not can_manage(viewer):
        raise HTTPException(404, 'booking_not_found')
    row, guest, host = await _parties_for_order(db, HostAppointment.id == booking_id, viewer=viewer)
    if row is None or guest is None or (row.sandbox and viewer.id != row.guest_id):
        raise HTTPException(404, 'booking_not_found')
    if row.status != 'reserved':
        return row
    at = now().timestamp()
    late = at > row.starts_at - FREE_CANCEL.total_seconds()
    if row.rtc_session_id or at >= row.starts_at:
        if row.sandbox and at >= row.starts_at + GRACE_SECONDS:
            return await _settle(db, guest, host, row, status='released', reason='no_evidence')
        raise HTTPException(409, 'booking_started')
    if viewer.id == row.host_id:
        return await _settle(db, guest, host, row, status='cancelled', reason='host_cancelled')
    # An explicit guest cancellation has a fixed deadline, unlike a no-show.
    if late and not row.sandbox:
        return await _settle(db, guest, host, row, status='cancelled', reason='late_cancel_forfeited',
                             charge=row.minutes * row.minute_price)
    return await _settle(db, guest, host, row, status='cancelled', reason='free_cancel')


async def check_in(db, viewer, booking_id, *, rtc_healthy=True):
    row, guest, host = await _parties_for_order(db, HostAppointment.id == booking_id, viewer=viewer)
    if row is None or guest is None or host is None or row.sandbox or not can_manage(viewer):
        raise HTTPException(404, 'booking_not_found')
    at = int(now().timestamp())
    deadline = row.starts_at + GRACE_SECONDS
    if row.status != 'reserved':
        return {'can_join': False, 'settled': True}
    if row.automatic_attendance:
        # Old clients can still poll this endpoint but don't produce evidence.
        state = await attendance_state(db, row, guest, host, for_host=viewer.id == row.host_id)
        return {'can_join': rtc_healthy and state == 'call', 'settled': False}
    if (row.rtc_session_id or at < row.starts_at - int(CHECK_IN.total_seconds())
            or at > deadline + PRESENCE_TTL):
        raise HTTPException(409, 'booking_check_in_closed')
    is_host = viewer.id == row.host_id
    side, account = ('host', host) if is_host else ('guest', guest)
    if not _online(account) or (is_host and (not account.is_anchor or not account.is_real
                                            or (account.do_not_disturb_until or 0) > at)):
        raise HTTPException(409, 'booking_not_connected')
    if not _fresh(row, side, account, at):
        if at > deadline:
            raise HTTPException(409, 'booking_check_in_closed')
        setattr(row, f'{side}_wait_since', at)
    setattr(row, f'{side}_presence_key', _presence_key(account))
    setattr(row, f'{side}_seen_at', at)
    if rtc_healthy and at >= deadline and await _eligible_for_absence(db, guest, host):
        reason, charge = None, 0
        if is_host and row.guest_seen_at is None and _waited(row, side, account):
            reason, charge = 'guest_no_show', row.minutes * row.minute_price
        if not is_host and row.host_seen_at is None and _waited(row, side, account):
            reason = 'host_no_show'
        if reason:
            await _settle(db, guest, host, row, status='released', reason=reason, charge=charge)
            return {'can_join': False, 'settled': True}
    return {'can_join': rtc_healthy and not is_host and row.starts_at <= at < deadline and _fresh(row, 'host', host, at),
            'settled': False}


def _can_reach_booked_host(row, host):
    return _online(host) and (not row.automatic_attendance
                              or ws_manager.has_android_call_alerts(host.user_id, host.login_session_id)
                              or ws_manager.foreground_evidence(host.user_id, host.login_session_id) is not None)


async def link_realtime(db, call, guest, host):
    """Called with wallets locked, before an RTC invitation or room exists."""
    row = await db.scalar(select(HostAppointment).where(HostAppointment.id == call.appointment_id).with_for_update())
    at = int(now().timestamp())
    if (row is None or row.sandbox or row.status != 'reserved' or row.rtc_session_id
            or (row.guest_id, row.host_id) != (guest.id, host.id)
            or not row.starts_at <= at < row.starts_at + GRACE_SECONDS
            or not _can_reach_booked_host(row, host)
            or guest.is_anchor or not host.is_anchor
            or guest.is_review or host.is_review or not host.is_real or await host_status(db, host) != 'active'
            or (host.do_not_disturb_until or 0) > at):
        return False
    if await _pair_blocked(db, guest, host) or await has_unfinished_call(db, host.user_id):
        return False
    call.price = row.minute_price
    row.rtc_session_id = call.id
    return True


async def _pair_blocked(db, guest, host):
    return await db.scalar(select(UserBlock.id).where(or_(
        (UserBlock.user_id == guest.user_id) & (UserBlock.block_user_id == host.user_id),
        (UserBlock.user_id == host.user_id) & (UserBlock.block_user_id == guest.user_id),
    )).limit(1)) is not None


async def _eligible_for_absence(db, guest, host):
    return (not guest.is_anchor and not guest.is_review and not host.is_review and host.is_anchor
            and host.is_real and await host_status(db, host) == 'active'
            and (host.do_not_disturb_until or 0) <= now().timestamp()
            and not await has_unfinished_call(db, host.user_id)
            and not await _pair_blocked(db, guest, host)
            and not await are_paired(db, guest.user_id, host.user_id))


async def attendance_state(db, row, guest, host, *, for_host, at=None):
    from app.routers.realtime_calls import sessions

    at = int(now().timestamp()) if at is None else at
    if row.status != 'reserved' or row.sandbox:
        return 'inactive'
    if row.rtc_session_id:
        return 'call_in_progress'
    if at >= row.starts_at + GRACE_SECONDS:
        return 'settling'
    if at < row.starts_at:
        return 'waiting_guest' if for_host and at >= row.starts_at - int(CHECK_IN.total_seconds()) else 'scheduled'
    if host is None or not _can_reach_booked_host(row, host):
        return 'host_unavailable' if for_host else 'host_offline'
    available = (guest is not None and host.user_id not in sessions.active
                 and await _eligible_for_absence(db, guest, host))
    if for_host:
        if (available and row.automatic_attendance and row.host_wait_since is not None
                and row.host_wait_since <= row.starts_at and _automatic_sample_fresh(row, host, at)
                and not await _was_busy_during_wait(db, row, host)):
            return 'earnings_countdown'
        return 'waiting_guest' if available else 'host_unavailable'
    return 'call' if available else 'host_busy'


async def appointment_detail(db, viewer, booking_id):
    if not can_manage(viewer):
        raise HTTPException(404, 'booking_not_found')
    row = await db.scalar(select(HostAppointment).where(HostAppointment.id == booking_id,
                          or_(HostAppointment.guest_id == viewer.id, HostAppointment.host_id == viewer.id)))
    if row is None:
        raise HTTPException(404, 'booking_not_found')
    for_host = row.host_id == viewer.id
    peer = await db.get(User, row.guest_id if for_host else row.host_id)
    guest, host = (peer, viewer) if for_host else (viewer, peer)
    at = now()
    return serialize(row, for_host=for_host, at=at) | {
        'peer_user_id': peer.user_id if peer else None, 'peer_avatar': peer.resolved_avatar if peer else None,
        'for_host': for_host, 'server_now': at.isoformat(),
        'attendance': await attendance_state(db, row, guest, host, for_host=for_host, at=int(at.timestamp())),
    }


async def clear_host_wait(db, host_id):
    await db.execute(update(HostAppointment).where(
        HostAppointment.host_id == host_id, HostAppointment.automatic_attendance.is_(True),
        HostAppointment.status == 'reserved', HostAppointment.host_seen_at.is_not(None),
    ).values(host_wait_since=None, host_seen_at=None, host_presence_key=None))


async def _was_busy_during_wait(db, row, host):
    # A short call can finish between two samples; check durable RTC history.
    start = utc(row.starts_at).replace(tzinfo=None)
    return await db.scalar(select(CallAudit.id).where(
        or_(CallAudit.anchor_id == host.user_id, CallAudit.user_id == host.user_id),
        CallAudit.dialed_at < start + GRACE, or_(CallAudit.ended_at.is_(None), CallAudit.ended_at > start),
    ).limit(1)) is not None


def _automatic_sample_fresh(row, host, at, *, evidence=None):
    evidence = evidence or ws_manager.foreground_evidence(host.user_id, host.login_session_id)
    return (evidence is not None and row.host_presence_key == evidence[0] and row.host_seen_at is not None
            and 0 <= at - row.host_seen_at <= PRESENCE_TTL)


async def observe_automatic_appointments(rtc_healthy):
    from app.routers.realtime_calls import sessions

    at = int(now().timestamp())
    online = ws_manager.online_user_ids()
    if not online:
        return
    async with database.AsyncSessionLocal() as db:
        ids = (await db.scalars(select(HostAppointment.id).join(User, User.id == HostAppointment.host_id).where(
            HostAppointment.automatic_attendance.is_(True), HostAppointment.status == 'reserved',
            HostAppointment.rtc_session_id.is_(None), User.user_id.in_(online),
            HostAppointment.starts_at.between(at - GRACE_SECONDS - AUTO_FINAL_GRACE, at + int(CHECK_IN.total_seconds())),
        ).order_by(HostAppointment.starts_at))).all()
    if not ids:
        return
    healthy = await rtc_healthy()
    sampled_at = int(now().timestamp())
    for booking_id in ids:
        guest_to_notify = None
        async with database.AsyncSessionLocal(expire_on_commit=False) as db, db.begin():
            row, guest, host = await _parties_for_order(db, HostAppointment.id == booking_id)
            if row is None or guest is None or host is None or row.status != 'reserved' or row.rtc_session_id:
                continue
            at = int(now().timestamp())
            deadline = row.starts_at + GRACE_SECONDS
            # Only the worker with the authenticated socket may sample it.
            if not _online(host) or at > deadline + AUTO_FINAL_GRACE:
                continue
            eligible = (healthy and at - sampled_at <= PRESENCE_TTL and host.user_id not in sessions.active
                        and await _eligible_for_absence(db, guest, host))
            evidence = ws_manager.foreground_evidence(host.user_id, host.login_session_id) if eligible else None
            if evidence is None:
                row.host_wait_since = row.host_seen_at = row.host_presence_key = None
            else:
                if not _automatic_sample_fresh(row, host, at, evidence=evidence):
                    row.host_wait_since = at
                row.host_presence_key = evidence[0]
                row.host_seen_at = at
            if at >= deadline:
                proved = (evidence is not None and row.host_wait_since is not None
                          and row.host_wait_since <= row.starts_at
                          and row.guest_seen_at is None and not await _was_busy_during_wait(db, row, host))
                if proved and evidence[1] < deadline:
                    continue  # A stale socket alone does not prove the host stayed until the deadline.
                await _settle(db, guest, host, row, status='released',
                              reason='guest_no_show' if proved else 'no_evidence',
                              charge=row.minutes * row.minute_price if proved else 0)
                guest_to_notify = guest
        if guest_to_notify is not None:
            await send_userinfo_assets_notification(guest_to_notify)


async def finish_realtime(db, row, *, seconds):
    row, guest, host = await _parties_for_order(db, HostAppointment.id == row.id)
    if row is None or guest is None:
        raise RuntimeError('Booked RTC call lost its appointment')
    if host is None:
        seconds = 0
    charge = min(seconds, row.minutes * 60) * row.minute_price // 60
    await _settle(db, guest, host, row, status='released',
                  reason='completed' if charge else 'media_not_connected', charge=charge)
    return guest


async def release_expired_appointments():
    at = int(now().timestamp())
    async with database.AsyncSessionLocal() as db:
        overdue = (await db.scalars(select(HostAppointment.id).where(
            HostAppointment.status == 'reserved', HostAppointment.rtc_session_id.is_(None),
            or_((HostAppointment.sandbox.is_(True) & (HostAppointment.starts_at <= at - GRACE_SECONDS)),
                (HostAppointment.automatic_attendance.is_(True) & HostAppointment.host_seen_at.is_(None)
                 & (HostAppointment.starts_at <= at - GRACE_SECONDS)),
                (HostAppointment.automatic_attendance.is_(True)
                 & (HostAppointment.starts_at <= at - GRACE_SECONDS - AUTO_FINAL_GRACE)),
                (HostAppointment.automatic_attendance.is_(False)
                 & (HostAppointment.starts_at <= at - GRACE_SECONDS - PRESENCE_TTL)),
                ~select(User.id).where(User.id == HostAppointment.host_id).exists()),
        ).order_by(HostAppointment.starts_at).limit(100))).all()
    for booking_id in overdue:
        try:
            async with database.AsyncSessionLocal(expire_on_commit=False) as db, db.begin():
                row, guest, host = await _parties_for_order(db, HostAppointment.id == booking_id)
                if row is None or guest is None or row.status != 'reserved' or row.rtc_session_id:
                    continue
                if (host is not None and row.automatic_attendance and row.host_seen_at is not None
                        and at < row.starts_at + GRACE_SECONDS + AUTO_FINAL_GRACE):
                    continue  # A worker sampled the host since the initial scan.
                # No proof from a live worker with provider and presence evidence: refund.
                await _settle(db, guest, host, row, status='released',
                              reason='host_cancelled' if host is None else 'no_evidence')
            await send_userinfo_assets_notification(guest)
        except Exception:
            logger.exception('Could not settle expired appointment', extra={'booking_id': booking_id})


async def redact_deleted_appointments(db, account_ids):
    # The wallets are already locked by the account-deletion transaction.
    from app.models.realtime_billing import RealtimeBilling

    active = await db.scalar(select(HostAppointment.id).join(
        RealtimeBilling, RealtimeBilling.session_id == HostAppointment.rtc_session_id).where(
        HostAppointment.status == 'reserved', RealtimeBilling.finished.is_(False),
        or_(HostAppointment.host_id.in_(account_ids), HostAppointment.guest_id.in_(account_ids)),
    ).limit(1))
    if active:
        raise HTTPException(409, 'End the current call before deleting your account')
    await db.execute(update(HostAppointment).where(HostAppointment.host_id.in_(account_ids))
                     .values(host_name=''))
    await db.execute(update(HostAppointment).where(HostAppointment.guest_id.in_(account_ids))
                     .values(guest_name=''))
    await db.execute(update(HostAppointment).where(
        HostAppointment.guest_id.in_(account_ids), HostAppointment.status == 'reserved',
    ).values(status='cancelled', resolution='account_deleted', settled_at=int(now().timestamp())))


async def monitor_appointments(rtc_healthy):
    while True:
        try:
            await observe_automatic_appointments(rtc_healthy)
        except Exception:
            logger.exception('Could not sample automatic appointment attendance')
        try:
            await release_expired_appointments()
            await release_stale_rtc_appointments()
        except Exception:
            logger.exception('Could not scan expired appointments')
        await asyncio.sleep(5)


async def release_stale_rtc_appointments():
    """Refund linked but abandoned calls even if signaling recovery is unavailable."""
    from app.realtime_billing import RealtimeMeter, now as rtc_now

    cutoff = int(now().timestamp()) - GRACE_SECONDS - 90
    async with database.AsyncSessionLocal() as db:
        stale = (await db.scalars(select(HostAppointment.rtc_session_id).where(
            HostAppointment.status == 'reserved', HostAppointment.rtc_session_id.is_not(None),
            HostAppointment.starts_at + HostAppointment.minutes * 60 <= cutoff,
        ).limit(100))).all()
    for session_id in stale:
        await RealtimeMeter().finish(session_id, rtc_now(), reason='booking_rtc_recovery')
