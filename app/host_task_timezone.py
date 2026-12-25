"""Initialize an account's task calendar once, from its profile country."""
from time import time_ns
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from babel.core import get_global
from sqlalchemy import select, update

from app.ip_location.country_names import profile_country_code
from app.models.user import User

# Product defaults, not an inference about where a particular host lives.
# CLDR's territory zone list is not ordered by population or by capital city.
_TERRITORY_DEFAULTS = {
    "AQ": "Antarctica/McMurdo",
    "AR": "America/Argentina/Buenos_Aires",
    "AU": "Australia/Sydney",
    "BR": "America/Sao_Paulo",
    "CA": "America/Toronto",
    "CD": "Africa/Kinshasa",
    "CL": "America/Santiago",
    "CN": "Asia/Shanghai",
    "CY": "Asia/Nicosia",
    "DE": "Europe/Berlin",
    "EC": "America/Guayaquil",
    "ES": "Europe/Madrid",
    "FM": "Pacific/Pohnpei",
    "GL": "America/Nuuk",
    "ID": "Asia/Jakarta",
    "KI": "Pacific/Tarawa",
    "KZ": "Asia/Almaty",
    "MH": "Pacific/Majuro",
    "MN": "Asia/Ulaanbaatar",
    "MX": "America/Mexico_City",
    "MY": "Asia/Kuala_Lumpur",
    "NZ": "Pacific/Auckland",
    "PF": "Pacific/Tahiti",
    "PG": "Pacific/Port_Moresby",
    "PS": "Asia/Gaza",
    "PT": "Europe/Lisbon",
    "RU": "Europe/Moscow",
    "UA": "Europe/Kyiv",
    "UM": "Pacific/Wake",
    "US": "America/New_York",
    "UZ": "Asia/Tashkent",
    # Profile territories without their own entry in CLDR's territory_zones.
    "AC": "Atlantic/St_Helena",
    "EA": "Africa/Ceuta",
    "IC": "Atlantic/Canary",
    "TA": "Atlantic/St_Helena",
    "XK": "Europe/Belgrade",
}


def _zone(key):
    if not key:
        return None
    try:
        return ZoneInfo(key)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def country_task_zone(country: str | None) -> ZoneInfo | None:
    code = profile_country_code(country or "")
    if code in _TERRITORY_DEFAULTS:
        return _zone(_TERRITORY_DEFAULTS[code])
    zones = get_global("territory_zones").get(code, ())
    # For an unknown or newly ambiguous territory, fail closed instead of guessing.
    return _zone(zones[0]) if len(zones) == 1 else None


def pending_host_task_zone(user) -> ZoneInfo | None:
    if (user.is_anchor and user.is_real and user.host_task_timezone is None
            and user.host_task_timezone_set_at_ms is None):
        return country_task_zone(user.country)
    return None


def host_task_zone(user) -> ZoneInfo | None:
    if not user.is_anchor or not user.is_real or user.host_task_timezone_set_at_ms is None:
        return None
    # Never silently use a different calendar for eligibility or payout.
    return _zone(user.host_task_timezone)


def initialize_host_task_zone(user: User, cutover_ms: int) -> ZoneInfo | None:
    """Call with the account row locked; an existing calendar is immutable."""
    zone = pending_host_task_zone(user)
    if zone is None:
        return host_task_zone(user)
    user.host_task_timezone = zone.key
    user.host_task_timezone_set_at_ms = cutover_ms
    return zone


def backfill_host_task_timezones(conn):
    """Populate existing real hosts without overwriting saved calendars."""
    users = User.__table__
    c = users.c
    pending = (c.is_anchor.is_(True), c.is_real.is_(True),
               c.host_task_timezone.is_(None), c.host_task_timezone_set_at_ms.is_(None))
    countries = conn.scalars(select(c.country).where(*pending).distinct().order_by(c.country)).all()
    for country in countries:
        zone = country_task_zone(country)
        if zone is not None:
            # Recheck the profile and both fields at write time in case a request
            # initialized the account or changed its country after the scan.
            conn.execute(update(users).where(*pending, c.country == country).values(
                host_task_timezone=zone.key, host_task_timezone_set_at_ms=time_ns() // 1_000_000,
            ))
