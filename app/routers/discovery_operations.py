"""One operations placement, not a generic ads or booking service."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_readonly
from app.host_booking_schedule import LEAD, eligible_host, enabled, utc
from app.models import HostBookingSlot, User
from app.models.app_config import AppConfig
from app.security import current_user_readonly

router = APIRouter(prefix='/api/discovery', tags=['discovery'])
CONFIG_KEY = 'discovery_operations_v2'
DEFAULT_PACKAGE = 'com.chatstar.kekiki'
DEFAULT_EMAIL = 'nilingqi623@gmail.com'
DB = Annotated[AsyncSession, Depends(get_db_readonly, scope='function')]
Viewer = Annotated[User, Depends(current_user_readonly)]
CONTACT_PATTERNS = {
    'email': re.compile(r'[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}'),
    'whatsapp': re.compile(r'\+[1-9][0-9]{7,14}'),
    'telegram': re.compile(r'[A-Za-z][A-Za-z0-9_]{4,31}'),
}


@dataclass(frozen=True)
class BookableSlot:
    id: str
    host_name: str
    starts_at: datetime
    minutes: int
    price_diamonds: int


async def bookable_slots(db: DB, viewer: Viewer) -> tuple[BookableSlot, ...]:
    # Preview rollout only. Do not advertise an ability to submit an appointment.
    if not enabled() or viewer.is_review is not False or viewer.is_anchor:
        return ()
    cutoff = datetime.now(timezone.utc) + LEAD
    rows = await db.execute(select(HostBookingSlot, User.nickname, User.call_price).join(
        User, User.id == HostBookingSlot.host_id,
    ).where(
        *eligible_host(), User.package_name == viewer.package_name,
        User.call_price > 0, func.trim(User.nickname) != '',
        HostBookingSlot.status == 'open', HostBookingSlot.starts_at >= cutoff.timestamp(),
    ).order_by(HostBookingSlot.starts_at, HostBookingSlot.id).limit(20))
    return tuple(BookableSlot(row.id, name, utc(row.starts_at), row.minutes, price * row.minutes)
                 for row, name, price in rows)


def operations_settings(raw: str | None, package_name: str) -> dict:
    if raw is None:
        if package_name != DEFAULT_PACKAGE:
            return {}
        return {'recruitment_enabled': True, 'booking_enabled': True,
                'contacts': [{'kind': 'email', 'value': DEFAULT_EMAIL, 'enabled': True}]}
    try:
        settings = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def public_contacts(settings: dict) -> list[dict]:
    configured = settings.get('contacts')
    if not isinstance(configured, list):
        return []
    contacts = {}
    for channel in configured:
        if not isinstance(channel, dict) or channel.get('enabled') is not True:
            continue
        kind, value = channel.get('kind'), channel.get('value')
        if (not isinstance(kind, str) or kind not in CONTACT_PATTERNS
                or not isinstance(value, str) or len(value) > 254
                or not CONTACT_PATTERNS[kind].fullmatch(value)):
            continue
        contacts.setdefault(kind, {'kind': kind, 'value': value})
    return list(contacts.values())


@router.get('/operations')
async def discovery_operations(response: Response, db: DB, viewer: Viewer,
                               inventory: Annotated[tuple[BookableSlot, ...], Depends(bookable_slots)]):
    response.headers['Cache-Control'] = 'no-store'
    raw = await db.scalar(select(AppConfig.value).where(
        AppConfig.package_name == viewer.package_name, AppConfig.key == CONFIG_KEY,
    ).order_by(AppConfig.id.desc()).limit(1))
    settings = operations_settings(raw, viewer.package_name)
    contacts = public_contacts(settings) if settings.get('recruitment_enabled') is True else []
    cards = []
    slots = []
    if not getattr(viewer, 'is_review', False) and settings.get('booking_enabled') is True:
        cutoff = datetime.now(timezone.utc) + LEAD
        for slot in sorted((item for item in inventory if item.starts_at.tzinfo is not None),
                           key=lambda item: item.starts_at):
            if (slot.starts_at < cutoff or slot.minutes not in (3, 5, 10) or slot.price_diamonds <= 0
                    or not slot.id or not slot.host_name.strip()):
                continue
            slots.append({'id': slot.id, 'host_name': slot.host_name,
                          'starts_at': slot.starts_at.isoformat(), 'minutes': slot.minutes,
                          'price_diamonds': slot.price_diamonds})
            if len(slots) == 20:
                break
        if slots:
            cards.append('booking')
    if contacts:
        cards.append('recruitment')
    return {'code': 200, 'data': {'cards': cards, 'contacts': contacts, 'slots': slots}}
