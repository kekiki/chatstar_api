"""Display-only USD conversion. Never used by billing or payouts."""

import datetime as dt
import json
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from babel.numbers import get_currency_precision, get_territory_currencies
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ip_location.country_names import profile_country_code
from app.models.host_income_fx import HostIncomeFxSnapshot

_MAX_QUOTE_AGE = dt.timedelta(days=7)


@dataclass(frozen=True)
class HostIncomeQuote:
    currency: str
    fraction_digits: int
    as_of: dt.datetime
    units_per_usd: Decimal

    def minor_units(self, usd_micros: int) -> int:
        scaled = Decimal(usd_micros).scaleb(self.fraction_digits - 6) * self.units_per_usd
        return int(scaled.to_integral_value(rounding=ROUND_HALF_UP))

    def metadata(self) -> dict:
        return {'currency': self.currency, 'fraction_digits': self.fraction_digits,
                'updated_at': self.as_of.isoformat()}


def host_income_amount(usd_micros: int, quote: HostIncomeQuote | None) -> dict:
    """USD is authoritative; the optional local amount is display only."""
    data = {'usd_micros': usd_micros}
    if quote is not None:
        data.update(local_minor=quote.minor_units(usd_micros), fx=quote.metadata())
    return data


def _local_currency(country: str | None, now: dt.datetime) -> str | None:
    territory = profile_country_code(country or '')
    if not territory:
        return None
    currencies = get_territory_currencies(territory, now.date(), now.date())
    return currencies[0] if len(currencies) == 1 and currencies[0] != 'USD' else None


def validated_quote(currency: str, as_of: object, value: object, now: dt.datetime) -> HostIncomeQuote | None:
    try:
        quoted_at = dt.datetime.fromisoformat(as_of) if isinstance(as_of, str) else None
        if quoted_at is None or quoted_at.tzinfo is None or not dt.timedelta(0) <= now - quoted_at <= _MAX_QUOTE_AGE:
            return None
        rate = Decimal(str(value))
        if not rate.is_finite() or not Decimal('0.000001') <= rate <= Decimal('1000000000'):
            return None
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    return HostIncomeQuote(currency, get_currency_precision(currency), quoted_at, rate)


def _environment_quote(currency: str, now: dt.datetime) -> HostIncomeQuote | None:
    try:
        snapshot = json.loads(os.environ.get('HOST_INCOME_FX_JSON', '{}'), parse_float=Decimal)
        rate = snapshot['usd_to_local'][currency]
        return validated_quote(currency, snapshot['as_of'], rate, now)
    except (KeyError, TypeError, ValueError):
        return None


def host_income_quote(country: str | None, *, now: dt.datetime | None = None) -> HostIncomeQuote | None:
    """Manual fallback: never guess a currency or use an undated/stale quote."""
    now = now if now is not None else dt.datetime.now(dt.timezone.utc)
    currency = _local_currency(country, now)
    return _environment_quote(currency, now) if currency else None


async def stored_host_income_quote(db: AsyncSession, country: str | None, *,
                                   now: dt.datetime | None = None) -> HostIncomeQuote | None:
    now = now if now is not None else dt.datetime.now(dt.timezone.utc)
    currency = _local_currency(country, now)
    if not currency:
        return None
    raw = await db.scalar(select(HostIncomeFxSnapshot.quotes[currency]).where(HostIncomeFxSnapshot.id == 1))
    if isinstance(raw, dict):
        quote = validated_quote(currency, raw.get('as_of'), raw.get('rate'), now)
        if quote is not None:
            return quote
    return _environment_quote(currency, now)
