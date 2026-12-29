"""Self-service slots for a signed-in host and a separate admin-only bridge."""
import os
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_db_readonly
from app.host_booking_schedule import (
    Batch, SlotTime, add_slots, booking_management, change_slot, enabled, find_host,
    host_data, now, set_accepting_bookings, slots_for_host,
)
from app.host_appointments import can_manage, checkout_enabled, list_bookings
from app.models import User
from app.security import current_user, current_user_readonly

router = APIRouter()
BOOKINGS = '/api/host/bookings'
SELF = '/api/host/booking-schedule'
ADMIN = '/internal/host-booking-schedule/{user_id}'
ReadDB = Annotated[AsyncSession, Depends(get_db_readonly, scope='function')]
WriteDB = Annotated[AsyncSession, Depends(get_db, scope='function')]
Reader = Annotated[User, Depends(current_user_readonly)]
Writer = Annotated[User, Depends(current_user)]
SlotId = Annotated[str, Path(pattern=r'^[0-9a-f]{32}$')]
UserId = Annotated[int, Path(gt=0, le=2_147_483_647)]
Package = Annotated[str, Query(min_length=1, max_length=100)]


def require_feature():
    if not enabled():
        raise HTTPException(404, 'schedule_disabled')


def require_admin(token: Annotated[str, Header(alias='X-Booking-Schedule-Token')] = ''):
    require_feature()
    secret = os.getenv('BOOKING_SCHEDULE_ADMIN_TOKEN', '')
    if not secret or len(token) > 256 or not compare_digest(token.encode(), secret.encode()):
        raise HTTPException(403, 'forbidden')


async def self_host(db, user, lock=False):
    host = await find_host(db, user.user_id, user.package_name, lock=lock)
    if host is None or host.id != user.id:
        raise HTTPException(403, 'schedule_for_real_hosts_only')
    return host


async def admin_host(db, user_id, package, lock=False):
    host = await find_host(db, user_id, package, lock=lock)
    if host is None:
        raise HTTPException(404, 'host_not_found')
    return host


def ok(response, data):
    response.headers['Cache-Control'] = 'no-store'
    return {'code': 200, 'data': data}


class BookingPreferencePayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    accepting_bookings: StrictBool


async def with_appointments(db, host, management):
    if can_manage(host):
        orders = await list_bookings(db, host, for_host=True)
        management['bookings'] = [*orders['bookings'], *management['bookings']]
        management['booking_orders_available'] = checkout_enabled(host)
    return management


@router.get(BOOKINGS)
async def get_bookings(response: Response, db: ReadDB, user: Reader):
    host = await self_host(db, user)
    return ok(response, await with_appointments(db, host, await booking_management(db, host)))


@router.put(BOOKINGS + '/availability')
async def update_booking_availability(payload: BookingPreferencePayload, response: Response,
                                      db: WriteDB, user: Writer):
    host = await self_host(db, user, lock=True)
    management = await set_accepting_bookings(db, host, payload.accepting_bookings)
    return ok(response, await with_appointments(db, host, management))


@router.get(SELF, dependencies=[Depends(require_feature)])
async def get_own(response: Response, db: ReadDB, user: Reader):
    host = await self_host(db, user)
    return ok(response, host_data(host, await slots_for_host(db, host, now())))


@router.post(SELF, dependencies=[Depends(require_feature)])
async def add_own(payload: SlotTime, response: Response, db: WriteDB, user: Writer):
    host = await self_host(db, user, lock=True)
    return ok(response, await add_slots(db, host, [payload], 'host'))


@router.put(SELF + '/{slot_id}', dependencies=[Depends(require_feature)])
async def edit_own(slot_id: SlotId, payload: SlotTime, response: Response, db: WriteDB, user: Writer):
    host = await self_host(db, user, lock=True)
    return ok(response, await change_slot(db, host, slot_id, payload))


@router.delete(SELF + '/{slot_id}', dependencies=[Depends(require_feature)])
async def close_own(slot_id: SlotId, response: Response, db: WriteDB, user: Writer):
    host = await self_host(db, user, lock=True)
    return ok(response, await change_slot(db, host, slot_id))


@router.get(ADMIN, dependencies=[Depends(require_admin)], include_in_schema=False)
async def get_admin(user_id: UserId, package: Package, response: Response, db: ReadDB):
    host = await admin_host(db, user_id, package)
    return ok(response, host_data(host, await slots_for_host(db, host, now())))


@router.post(ADMIN, dependencies=[Depends(require_admin)], include_in_schema=False)
async def add_admin(user_id: UserId, package: Package, payload: Batch, response: Response, db: WriteDB):
    host = await admin_host(db, user_id, package, lock=True)
    return ok(response, await add_slots(db, host, payload.slots, 'admin'))


@router.delete(ADMIN + '/{slot_id}', dependencies=[Depends(require_admin)], include_in_schema=False)
async def close_admin(user_id: UserId, slot_id: SlotId, package: Package, response: Response, db: WriteDB):
    host = await admin_host(db, user_id, package, lock=True)
    return ok(response, await change_slot(db, host, slot_id))
