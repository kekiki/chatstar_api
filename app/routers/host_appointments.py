"""Guest checkout and self-service booking management."""
import httpx
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Path, Query, Request, Response

from app.host_appointments import (AppointmentRequest, appointment_detail, can_manage, cancel_appointment,
                                   catalogue, check_in, checkout_enabled, create_appointment, hide_guest_booking_history,
                                   host_catalogue, list_bookings, serialize, test_account, visible_to_guests)
from app.models import User
from app.routers.host_booking_schedule import ReadDB, Reader, WriteDB, Writer, ok
from app.routers.realtime_calls import load_config, sessions

router = APIRouter(prefix='/api/bookings', tags=['bookings'])
BookingId = Annotated[str, Path(pattern=r'^[0-9a-f]{32}$')]
HostUserId = Annotated[int, Path(ge=1, le=2_147_483_647)]
BookingUI = Annotated[str | None, Header(alias='X-Booking-UI')]
BookingAttendance = Annotated[str | None, Header(alias='X-Booking-Attendance')]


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


@router.get('/hosts/{host_user_id}')
async def get_host_catalogue(host_user_id: HostUserId, response: Response, db: ReadDB, viewer: Reader,
                             booking_ui: BookingUI = None):
    visible_to_guests(viewer)
    return ok(response, await host_catalogue(db, viewer, host_user_id, live_client=booking_ui == 'settlement'))


@router.get('/hosts/{host_user_id}/upcoming')
async def get_upcoming_host_bookings(host_user_id: HostUserId, response: Response, db: ReadDB, viewer: Reader,
                                     page: Annotated[int, Query(ge=1, le=100)] = 1, booking_ui: BookingUI = None):
    visible_to_guests(viewer)
    compatible = booking_ui == 'settlement' or test_account(viewer)
    rows = (await list_bookings(db, viewer, page=page, upcoming_host=host_user_id)
            if compatible and can_manage(viewer) else {'bookings': [], 'has_more': False})
    return ok(response, {**rows, 'sandbox': test_account(viewer), 'can_browse': False})


@router.get('/{booking_id}')
async def get_booking(booking_id: BookingId, response: Response, db: ReadDB, viewer: Reader):
    return ok(response, await appointment_detail(db, viewer, booking_id))


@router.post('')
async def submit_booking(payload: AppointmentRequest, response: Response, db: WriteDB, viewer: Writer,
                         background_tasks: BackgroundTasks, booking_ui: BookingUI = None,
                         attendance: BookingAttendance = None):
    visible_to_guests(viewer)
    if booking_ui != 'settlement' and not test_account(viewer):
        raise HTTPException(404, 'booking_not_open')
    row = await create_appointment(db, viewer, payload, automatic=attendance == 'automatic',
                                   background_tasks=background_tasks)
    return ok(response, serialize(row))


@router.post('/{booking_id}/cancel')
async def cancel_booking(booking_id: BookingId, response: Response, db: WriteDB, viewer: Writer,
                         booking_ui: BookingUI = None):
    if booking_ui != 'settlement' and not test_account(viewer):
        raise HTTPException(404, 'booking_not_found')
    row = await cancel_appointment(db, viewer, booking_id)
    for_host = viewer.id == row.host_id
    peer = await db.get(User, row.guest_id if for_host else row.host_id)
    return ok(response, serialize(row, for_host=for_host) | {
        'peer_user_id': peer.user_id if peer else None,
        'peer_avatar': peer.resolved_avatar if peer else None,
    })


@router.delete('/{booking_id}/history')
async def delete_booking_history(booking_id: BookingId, response: Response, db: WriteDB, viewer: Writer):
    visible_to_guests(viewer)
    await hide_guest_booking_history(db, viewer, booking_id)
    return ok(response, True)


async def booking_rtc_healthy(request, booking_id):
    return await rtc_healthy(getattr(request.app.state, 'livekit_http', None), booking_id)


async def rtc_healthy(client, probe_id='automatic'):
    if client is None:
        return False
    try:
        settings = load_config(client)
        # Do not record penalty-eligible presence while the RTC provider is unhealthy.
        return settings.subscribe_on_accept and await settings._room_request('ListRooms', f'booking-health-{probe_id}') is not None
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
