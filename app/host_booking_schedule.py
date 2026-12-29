"""Shared host/admin scheduling rules; future reservations must use the same host lock."""
from datetime import datetime, timedelta, timezone
import os
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import case, select

from app.host_identity import host_party
from app.models import HostApplication, User
from app.models.host_booking_slot import HostBookingPreference, HostBookingSlot

LEAD = timedelta(hours=1)
HORIZON = timedelta(days=30)
MAX_SLOTS = 100


def enabled():
    return os.getenv('BOOKING_SCHEDULE_PREVIEW_ENABLED') == '1'


def eligible_host():
    inactive = select(HostApplication.account_id).where(
        host_party(User), HostApplication.status != 'active',
    ).correlate(User).exists()
    # Existing real hosts without an application row may also publish slots.
    return (User.is_anchor.is_(True), User.is_real.is_(True), User.is_review.is_(False), ~inactive)


class SlotTime(BaseModel):
    model_config = ConfigDict(extra='forbid')
    starts_at: AwareDatetime
    minutes: Literal[3, 5, 10]


class Batch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    slots: list[SlotTime] = Field(min_length=1, max_length=50)


def utc(value):
    return datetime.fromtimestamp(value, tz=timezone.utc)


def now():
    return datetime.now(timezone.utc)


def slot_data(slot):
    return {'id': slot.id, 'starts_at': utc(slot.starts_at).isoformat(), 'minutes': slot.minutes,
            'status': slot.status, 'source': slot.source}


async def find_host(db, user_id, package, *, lock=False):
    query = select(User).where(User.user_id == user_id, User.package_name == package, *eligible_host())
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def slots_for_host(db, host, at):
    # Include an in-progress interval for overlap checks; the management list
    # only displays intervals that have not ended.
    return list(await db.scalars(select(HostBookingSlot).where(
        HostBookingSlot.host_id == host.id, HostBookingSlot.status.in_(('open', 'reserved')),
        HostBookingSlot.starts_at + HostBookingSlot.minutes * 60 > at.timestamp(),
    ).order_by(HostBookingSlot.starts_at)))


def host_data(host, slots):
    return {'host_name': host.nickname or str(host.user_id), 'call_price': host.call_price,
            'slots': [slot_data(slot) for slot in slots]}


def intervals(payload, at):
    result = []
    for item in payload:
        stamp = item.starts_at.astimezone(timezone.utc)
        if stamp.second or stamp.microsecond or not at + LEAD <= stamp <= at + HORIZON:
            raise HTTPException(422, 'slot_time_out_of_range')
        result.append((int(stamp.timestamp()), item.minutes))
    return result


def check_overlap(existing, proposed):
    all_intervals = sorted([*existing, *proposed])
    for (start, minutes), (next_start, _) in zip(all_intervals, all_intervals[1:]):
        if start + minutes * 60 > next_start:
            raise HTTPException(409, 'slot_overlap')


async def add_slots(db, host, payload, source):
    at = now()
    proposed = intervals(payload, at)
    existing = await slots_for_host(db, host, at)
    if len(existing) + len(proposed) > MAX_SLOTS:
        raise HTTPException(422, 'slot_limit')
    check_overlap([(row.starts_at, row.minutes) for row in existing], proposed)
    new = [HostBookingSlot(id=uuid4().hex, host_id=host.id, starts_at=start,
                           minutes=minutes, status='open', source=source)
           for start, minutes in proposed]
    db.add_all(new)
    return host_data(host, sorted([*existing, *new], key=lambda slot: slot.starts_at))


async def mutable_slot(db, host, slot_id, at):
    slot = await db.get(HostBookingSlot, slot_id)
    if slot is None or slot.host_id != host.id:
        raise HTTPException(404, 'slot_not_found')
    if slot.status != 'open' or slot.starts_at <= at.timestamp():
        raise HTTPException(409, 'slot_not_editable')
    return slot


async def change_slot(db, host, slot_id, payload=None):
    at = now()
    slot = await mutable_slot(db, host, slot_id, at)
    rest = [item for item in await slots_for_host(db, host, at) if item.id != slot_id]
    if payload is None:
        slot.status = 'closed'
    else:
        proposed = intervals([payload], at)
        check_overlap([(row.starts_at, row.minutes) for row in rest], proposed)
        slot.starts_at, slot.minutes = proposed[0]
        rest.append(slot)
    return host_data(host, sorted(rest, key=lambda row: row.starts_at))


async def booking_management(db, host):
    preference = await db.get(HostBookingPreference, host.id)
    # Legacy availability is not a booking. Only confirmed/reserved rows are
    # shown here. Expired rows are retained without inferring completion.
    active = HostBookingSlot.starts_at + HostBookingSlot.minutes * 60 > now().timestamp()
    bookings = await db.scalars(select(HostBookingSlot).where(
        HostBookingSlot.host_id == host.id, HostBookingSlot.status == 'reserved',
    ).order_by(case((active, 0), else_=1),
               case((active, HostBookingSlot.starts_at), else_=-HostBookingSlot.starts_at),
               HostBookingSlot.id).limit(MAX_SLOTS))
    return {'accepting_bookings': bool(preference and preference.accepting_bookings),
            'booking_orders_available': False,  # No paid appointment checkout yet.
            'bookings': [slot_data(slot) for slot in bookings]}


async def set_accepting_bookings(db, host, accepting):
    # The route holds the same host row lock as the legacy scheduling path.
    preference = await db.get(HostBookingPreference, host.id)
    if preference is None:
        db.add(HostBookingPreference(host_id=host.id, accepting_bookings=accepting))
    else:
        preference.accepting_bookings = accepting
    await db.flush()
    return await booking_management(db, host)
