"""Discovery-page operations placements and configurable full-width banners."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_readonly
from app.host_appointments import has_bookable_hosts, test_account
from app.host_booking_schedule import LEAD, eligible_host, enabled, utc
from app.models import HostBookingSlot, User
from app.models.app_config import AppConfig
from app.localized_text import LANGUAGE_HEADER, localized_parts, localized_text
from app.models.host_booking_slot import HostBookingPreference
from app.security import current_user_readonly

router = APIRouter(prefix='/api/discovery', tags=['discovery'])
CONFIG_KEY = 'discovery_operations_v2'
DEFAULT_PACKAGE = 'com.chatstar.kekiki'
DEFAULT_EMAIL = 'nilingqi623@gmail.com'
MAX_BANNERS = 20
MAX_URL_LENGTH = 8192
MAX_TITLE_LENGTH = 120
# Keep in sync with admin and ChatstarBannerRoute.
BOOKING_ROUTE = '/discovery/booking'
COOPERATION_ROUTE = '/discovery/cooperation'
CONSUMER_ROUTES = {BOOKING_ROUTE, '/storePage', '/vipPage'}
BANNER_ROUTES = CONSUMER_ROUTES | {COOPERATION_ROUTE}
DB = Annotated[AsyncSession, Depends(get_db_readonly, scope='function')]
Viewer = Annotated[User, Depends(current_user_readonly)]
CONTACT_PATTERNS = {
    'email': re.compile(r'[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}'),
    'whatsapp': re.compile(r'\+[1-9][0-9]{7,14}'),
    'telegram': re.compile(r'[A-Za-z][A-Za-z0-9_]{4,31}'),
}
VERSION_PATTERN = re.compile(r'^(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){0,3}$')


@dataclass(frozen=True)
class BookableSlot:
    id: str
    host_name: str
    starts_at: datetime
    minutes: int
    price_diamonds: int


def _http_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > MAX_URL_LENGTH or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in {'http', 'https'} and parsed.hostname else None
    except ValueError:
        return None


def _version(value: object) -> tuple[int, ...] | None:
    if value is None:
        return (0,)
    text = str(value).strip()
    if not text or text == '0':
        return (0,)
    if not VERSION_PATTERN.fullmatch(text):
        return None
    return tuple(int(part) for part in text.split('.'))


def _version_at_least(current: object, start: object) -> bool:
    required = _version(start)
    if required is None:
        return False
    if required == (0,):
        return True
    actual = _version(current)
    if actual is None or actual == (0,):
        return False
    width = max(len(actual), len(required))
    return actual + (0,) * (width - len(actual)) >= required + (0,) * (width - len(required))


async def bookable_slots(db: DB, viewer: Viewer) -> tuple[BookableSlot, ...]:
    # Preview rollout only. Do not advertise an ability to submit an appointment.
    if not enabled() or viewer.is_review is not False or viewer.is_anchor:
        return ()
    cutoff = datetime.now(timezone.utc) + LEAD
    # Hosts who switched to the new appointment mode no longer publish manual slots.
    # Do not create public availability from the preference until paid bookings exist.
    switched_modes = select(HostBookingPreference.host_id).where(
        HostBookingPreference.host_id == User.id,
    ).correlate(User).exists()
    rows = await db.execute(select(HostBookingSlot, User.nickname, User.call_price).join(
        User, User.id == HostBookingSlot.host_id,
    ).where(
        *eligible_host(), ~switched_modes, User.package_name == viewer.package_name,
        User.call_price > 0, func.trim(User.nickname) != '',
        HostBookingSlot.status == 'open', HostBookingSlot.starts_at >= cutoff.timestamp(),
    ).order_by(HostBookingSlot.starts_at, HostBookingSlot.id).limit(20))
    return tuple(BookableSlot(row.id, name, utc(row.starts_at), row.minutes, price * row.minutes)
                 for row, name, price in rows)


def operations_settings(raw: str | None, package_name: str) -> dict:
    if raw is None:
        if package_name != DEFAULT_PACKAGE:
            return {}
        # Keep the legacy default for old app versions. The first save in the
        # new admin Banner editor writes a `banners` key and takes over fully.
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


def public_banners(settings: dict, viewer: Viewer, app_version: str | None = None,
                   language: str | None = None) -> list[dict]:
    configured = settings.get('banners')
    if not isinstance(configured, list) or getattr(viewer, 'is_review', False):
        return []
    result = []
    for index, banner in enumerate(configured[:MAX_BANNERS]):
        if not isinstance(banner, dict) or banner.get('enabled') is not True:
            continue
        if getattr(viewer, 'is_anchor', False) and banner.get('host_visible') is not True:
            continue
        raw_title = banner.get('title')
        if not isinstance(raw_title, str):
            continue
        parts = localized_parts(raw_title) or [raw_title.strip()]
        title = localized_text(raw_title, language)
        background_url = _http_url(banner.get('background_url'))
        link_url = banner.get('link_url')
        link_url = link_url.strip() if isinstance(link_url, str) else ''
        if link_url in CONSUMER_ROUTES and viewer.is_anchor:
            continue
        if link_url not in BANNER_ROUTES:
            link_url = _http_url(link_url)
        if (not title or any(len(part) > MAX_TITLE_LENGTH for part in parts)
                or background_url is None or link_url is None
                or not _version_at_least(app_version or getattr(viewer, 'last_app_version', None),
                                      banner.get('start_version', '0'))):
            continue
        try:
            sort = int(banner.get('sort', index))
        except (TypeError, ValueError):
            sort = index
        result.append({'id': str(banner.get('id') or f'banner-{index + 1}'),
                       'sort': sort, 'background_url': background_url,
                       'title': title, 'link_url': link_url})
    result.sort(key=lambda item: (item['sort'], item['id']))
    for banner in result:
        banner.pop('sort', None)
    return result


def public_slots(inventory: tuple[BookableSlot, ...]) -> list[dict]:
    slots = []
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
    return slots


@router.get('/operations')
async def discovery_operations(response: Response, db: DB, viewer: Viewer,
                               inventory: Annotated[tuple[BookableSlot, ...], Depends(bookable_slots)],
                               app_version: Annotated[str | None, Header(alias='X-App-Version')] = None,
                               booking_ui: Annotated[str | None, Header(alias='X-Booking-UI')] = None,
                               language: Annotated[str | None, Header(alias=LANGUAGE_HEADER)] = None):
    response.headers['Cache-Control'] = 'no-store'
    raw = await db.scalar(select(AppConfig.value).where(
        AppConfig.package_name == viewer.package_name, AppConfig.key == CONFIG_KEY,
    ).order_by(AppConfig.id.desc()).limit(1))
    settings = operations_settings(raw, viewer.package_name)

    modern_booking = booking_ui in ('checkout', 'settlement')
    can_book = (booking_ui == 'settlement' or (modern_booking and test_account(viewer))) and await has_bookable_hosts(db, viewer)

    # Generic banners replace legacy cards, but can reuse their destinations.
    if 'banners' in settings:
        banners = public_banners(settings, viewer, app_version, language)
        targets = {banner['link_url'] for banner in banners}
        contacts = []
        if COOPERATION_ROUTE in targets:
            contact_settings = settings if 'contacts' in settings else operations_settings(None, viewer.package_name)
            contacts = public_contacts(contact_settings)
        slots = public_slots(inventory) if not modern_booking and BOOKING_ROUTE in targets else []
        banners = [banner for banner in banners
                   if (banner['link_url'] != BOOKING_ROUTE or can_book or slots)
                   and (banner['link_url'] != COOPERATION_ROUTE or contacts)]
        return {'code': 200, 'data': {'banners': banners,
                                      'cards': [], 'contacts': contacts, 'slots': slots,
                                      **({'booking_checkout': can_book} if modern_booking else {})}}

    contacts = public_contacts(settings) if settings.get('recruitment_enabled') is True else []
    slots = (public_slots(inventory)
             if not modern_booking and not viewer.is_review and settings.get('booking_enabled') is True else [])
    cards = (['booking'] if slots or (can_book and settings.get('booking_enabled') is True) else [])
    if contacts:
        cards.append('recruitment')
    return {'code': 200, 'data': {'cards': cards, 'contacts': contacts, 'slots': slots,
                                  **({'booking_checkout': can_book} if modern_booking else {})}}
