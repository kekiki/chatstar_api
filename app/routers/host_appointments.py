"""Guest checkout and self-service booking management."""
import httpx
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request, Response

from app.host_appointments import (AppointmentRequest, can_manage, cancel_appointment, catalogue,
                                   check_in, checkout_enabled, create_appointment, list_bookings,
                                   serialize, test_account, visible_to_guests)
from app.routers.host_booking_schedule import ReadDB, Reader, WriteDB, Writer, ok
from app.routers.realtime_calls import load_config, sessions

router = APIRouter(prefix='/api/bookings', tags=['bookings'])
BookingId = Annotated[str, Path(pattern=r'^[0-9a-f]{32}$')]
BookingUI = Annotated[str | None, Header(alias='X-Booking-UI')]


@router.get('/hosts')
async def booking_hosts(response: Response, db: ReadDB, viewer: Reader, booking_ui: BookingUI = None):
    visible_to_guests(viewer)
    return ok(response, await catalogue(db, viewer, live_client=booking_ui == 'settlement'))


@router.get('')
async def get_bookings(response: Response, db: ReadDB, viewer: Reader,
                       page: Annotated[int, Query(ge=1, le=100)] = 1, booking_ui: BookingUI = None):
    visible_to_guests(viewer)
    compatible = booking_ui == 'settlement' or test_account(viewer)
    rows = await list_bookings(db, viewer, page=page) if compatible and can_manage(viewer) else {'bookings': [], 'has_more': False}
    return ok(response, {**rows, 'sandbox': test_account(viewer), 'can_browse': compatible and checkout_enabled(viewer)})


@router.post('')
async def submit_booking(payload: AppointmentRequest, response: Response, db: WriteDB, viewer: Writer,
                         booking_ui: BookingUI = None):
    visible_to_guests(viewer)
    if booking_ui != 'settlement' and not test_account(viewer):
        raise HTTPException(404, 'booking_not_open')
    return ok(response, serialize(await create_appointment(db, viewer, payload)))


@router.post('/{booking_id}/cancel')
async def cancel_booking(booking_id: BookingId, response: Response, db: WriteDB, viewer: Writer,
                         booking_ui: BookingUI = None):
    if booking_ui != 'settlement' and not test_account(viewer):
        raise HTTPException(404, 'booking_not_found')
    row = await cancel_appointment(db, viewer, booking_id)
    return ok(response, serialize(row, for_host=viewer.id == row.host_id))


async def booking_rtc_healthy(request, booking_id):
    client = getattr(request.app.state, 'livekit_http', None)
    if client is None:
        return False
    try:
        settings = load_config(client)
        # Do not record penalty-eligible presence while the RTC provider is unhealthy.
        return settings.subscribe_on_accept and await settings._room_request('ListRooms', f'booking-health-{booking_id}') is not None
    except (HTTPException, httpx.HTTPError, ValueError):
        return False


@router.post('/{booking_id}/ready')
async def mark_ready(booking_id: BookingId, request: Request, response: Response, db: WriteDB, viewer: Writer):
    if viewer.user_id in sessions.active:
        raise HTTPException(409, 'booking_busy')
    healthy = await booking_rtc_healthy(request, booking_id)
    if viewer.is_anchor and not healthy:
        raise HTTPException(503, 'booking_not_connected')
    return ok(response, await check_in(db, viewer, booking_id, rtc_healthy=healthy))
