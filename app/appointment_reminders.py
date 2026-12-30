"""Best-effort pre-start Android system alerts; independent of attendance and settlement."""
import asyncio
import logging

from sqlalchemy import select, update

from app import android_push, database
from app.host_appointments import CHECK_IN, LIVE_PACKAGE, now
from app.models import User
from app.models.host_appointment import HostAppointment

logger = logging.getLogger(__name__)
LEAD_SECONDS = int(CHECK_IN.total_seconds())
SCAN_INTERVAL = 5
BATCH_SIZE = 50
CONCURRENCY = 5


def _due(at):
    return (
        HostAppointment.status == 'reserved', HostAppointment.sandbox.is_(False),
        HostAppointment.rtc_session_id.is_(None), HostAppointment.host_reminder_claimed_at.is_(None),
        HostAppointment.starts_at > at, HostAppointment.starts_at <= at + LEAD_SECONDS,
    )


def _host_can_receive():
    return (
        User.package_name == LIVE_PACKAGE, User.is_anchor.is_(True), User.is_real.is_(True),
        User.is_review.is_(False), User.firebase_token.is_not(None), User.firebase_token != '',
        User.login_session_id.is_not(None), User.login_session_id != '',
    )


async def _remind(booking_id, host_id, limit):
    async with limit:
        at = int(now().timestamp())
        async with database.AsyncSessionLocal.begin() as db:
            # Atomically claim only a still-pending booking before contacting FCM.
            # Don't hold a booking lock during network I/O or re-send after an
            # ambiguous transport failure (the device may already have received it).
            host_public_id = select(User.user_id).where(
                User.id == HostAppointment.host_id, *_host_can_receive(),
            ).correlate(HostAppointment)
            row = (await db.execute(update(HostAppointment).where(
                HostAppointment.id == booking_id, HostAppointment.host_id == host_id,
                *_due(at), host_public_id.exists(),
            ).values(host_reminder_claimed_at=at).returning(
                HostAppointment.guest_name, HostAppointment.starts_at, host_public_id.scalar_subquery(),
            ))).one_or_none()
        if row is not None:
            guest_name, starts_at, public_id = row
            await android_push.send_appointment_reminder(public_id, booking_id, guest_name, starts_at)


async def remind_upcoming_appointments():
    if not android_push.project_id():
        return
    at = int(now().timestamp())
    async with database.AsyncSessionLocal() as db:
        rows = (await db.execute(select(HostAppointment.id, HostAppointment.host_id)
                                 .join(User, User.id == HostAppointment.host_id)
                                 .where(*_due(at), *_host_can_receive())
                                 .order_by(HostAppointment.starts_at, HostAppointment.id)
                                 .limit(BATCH_SIZE))).all()
    limit = asyncio.Semaphore(CONCURRENCY)
    results = await asyncio.gather(*(_remind(key, host_id, limit) for key, host_id in rows), return_exceptions=True)
    for error in results:
        if isinstance(error, Exception):
            logger.error('Could not claim appointment reminder', exc_info=error)


async def monitor_appointment_reminders():
    while True:
        try:
            await remind_upcoming_appointments()
        except Exception:
            logger.exception('Could not scan upcoming appointment reminders')
        await asyncio.sleep(SCAN_INTERVAL)
