"""Refresh the display-only USD reference rates without calling out from user requests."""

import asyncio
import datetime as dt
import logging
import re
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app import database
from app.host_income_fx import validated_quote
from app.logging_config import log_event
from app.models.host_income_fx import HostIncomeFxSnapshot

_logger = logging.getLogger(__name__)
_RATES_URL = 'https://api.frankfurter.dev/v2/rates'
_REFRESH_HOUR_UTC = 20
_RETRY_SECONDS = 3600


def _cycle_start(now: dt.datetime) -> dt.datetime:
    cycle = now.replace(hour=_REFRESH_HOUR_UTC, minute=0, second=0, microsecond=0)
    return cycle if now >= cycle else cycle - dt.timedelta(days=1)


def _parse_rates(rows: object, now: dt.datetime) -> dict:
    rates = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or row.get('base') != 'USD':
                continue
            currency, day = row.get('quote'), row.get('date')
            if not isinstance(currency, str) or currency == 'USD' or not re.fullmatch(r'[A-Z]{3}', currency):
                continue
            if not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
                continue
            # The source provides a date, not an intraday timestamp. Preserve
            # each rate's own date, including on weekends and public holidays.
            stamp = f'{day}T00:00:00+00:00'
            quote = validated_quote(currency, stamp, row.get('rate'), now)
            if quote and (currency not in rates or stamp >= rates[currency]['as_of']):
                rates[currency] = {'as_of': stamp, 'rate': str(quote.units_per_usd)}
    if not rates:
        raise ValueError('FX provider returned no valid recent USD quotes')
    return rates


async def refresh_host_income_fx(client: httpx.AsyncClient, *, session_factory=None,
                                 now: dt.datetime | None = None) -> bool:
    """Fetch at most once per successful daily cycle; keep last valid rates on errors."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cycle = _cycle_start(now).replace(tzinfo=None)
    checked_at = now.replace(tzinfo=None)
    factory = session_factory or database.AsyncSessionLocal
    async with factory() as db:
        last = await db.scalar(select(HostIncomeFxSnapshot.refreshed_at).where(HostIncomeFxSnapshot.id == 1))
    if last is not None and last >= cycle:
        return False

    # No open DB transaction during the external request.
    async with asyncio.timeout(15):
        response = await client.get(_RATES_URL, params={'base': 'USD'})
        response.raise_for_status()
    rates = _parse_rates(response.json(parse_float=Decimal), now)

    async with factory.begin() as db:
        # Concurrent API instances can both fetch, but only one writes a cycle.
        # The first insert also takes SQLite's write lock before reading state.
        insert = pg_insert if db.get_bind().dialect.name == 'postgresql' else sqlite_insert
        await db.execute(insert(HostIncomeFxSnapshot).values(id=1, refreshed_at=dt.datetime(1970, 1, 1), quotes={})
                         .on_conflict_do_nothing(index_elements=[HostIncomeFxSnapshot.id]))
        state = await db.get(HostIncomeFxSnapshot, 1, with_for_update=True)
        if state.refreshed_at >= cycle:
            return False
        state.quotes = {**state.quotes, **{
            code: quote for code, quote in rates.items()
            if code not in state.quotes or quote['as_of'] >= state.quotes[code]['as_of']
        }}
        state.refreshed_at = checked_at
    log_event(_logger, logging.INFO, 'host_income_fx.refreshed', quote_count=len(rates))
    return True


async def monitor_host_income_fx() -> None:
    """Catch up on startup, then refresh at 20:00 UTC daily; retry failures hourly."""
    async with httpx.AsyncClient(timeout=8) as client:
        while True:
            now = dt.datetime.now(dt.timezone.utc)
            try:
                await refresh_host_income_fx(client, now=now)
            except Exception:
                log_event(_logger, logging.WARNING, 'host_income_fx.refresh_failed', exc_info=True)
                delay = _RETRY_SECONDS
            else:
                next_cycle = _cycle_start(now) + dt.timedelta(days=1)
                delay = max(0, (next_cycle - dt.datetime.now(dt.timezone.utc)).total_seconds())
            await asyncio.sleep(delay)
