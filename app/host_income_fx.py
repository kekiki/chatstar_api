"""Optional, display-only USD conversion for the host earnings overview."""

import datetime as dt
import json
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from babel.numbers import get_currency_precision, get_territory_currencies

from app.ip_location.country_names import profile_country_code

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


def host_income_quote(country: str | None, *, now: dt.datetime | None = None) -> HostIncomeQuote | None:
    """Fail closed: never guess a currency or use an undated/stale quote."""
    territory = profile_country_code(country or '')
    if not territory:
        return None
    now = now if now is not None else dt.datetime.now(dt.timezone.utc)
    try:
        snapshot = json.loads(os.environ.get('HOST_INCOME_FX_JSON', '{}'), parse_float=Decimal)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('usd_to_local'), dict):
            return None
        quoted_at = dt.datetime.fromisoformat(snapshot['as_of'])
        if quoted_at.tzinfo is None or not dt.timedelta(0) <= now - quoted_at <= _MAX_QUOTE_AGE:
            return None
        currencies = get_territory_currencies(territory, now.date(), now.date())
        if len(currencies) != 1 or currencies[0] == 'USD':
            return None
        currency = currencies[0]
        rate = Decimal(str(snapshot['usd_to_local'][currency]))
        if not rate.is_finite() or not Decimal('0.000001') <= rate <= Decimal('1000000000'):
            return None
    except (InvalidOperation, KeyError, TypeError, ValueError, OverflowError):
        return None
    return HostIncomeQuote(currency, get_currency_precision(currency), quoted_at, rate)
