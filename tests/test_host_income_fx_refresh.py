import asyncio
import datetime as dt
import json
from decimal import Decimal

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
                       **{key: 'test' for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID',
                                                  'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN')}}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('HOST_INCOME_FX_JSON', '{}')


def rate(currency, value, day, base='USD'):
    return {'base': base, 'quote': currency, 'rate': value, 'date': day}


def test_refresh_stores_per_currency_dates_and_runs_once_per_cycle(tmp_path):
    from app.host_income_fx import stored_host_income_quote
    from app.host_income_fx_refresh import refresh_host_income_fx
    from app.models.host_income_fx import HostIncomeFxSnapshot

    async def run():
        database_url = f'sqlite+aiosqlite:///{tmp_path / "fx.sqlite3"}'
        engine = create_async_engine(database_url)
        factory = async_sessionmaker(engine)
        start = dt.datetime(2026, 12, 30, 20, tzinfo=dt.timezone.utc)
        hits = []
        rows = [rate('PHP', 60.125, '2026-12-30'), rate('PHP', 40, '2026-12-29'),
                rate('IDR', 16500, '2026-12-29'), rate('JPY', 150, '2026-12-30', base='EUR'),
                rate('VND', 26000, '2026-12-31'), rate('INR', -1, '2026-12-30')]

        def source(request):
            hits.append(request)
            return httpx.Response(200, json=rows)

        try:
            async with engine.begin() as conn:
                await conn.run_sync(HostIncomeFxSnapshot.__table__.create)
            async with httpx.AsyncClient(transport=httpx.MockTransport(source)) as client:
                assert await refresh_host_income_fx(client, session_factory=factory, now=start)
                assert hits[0].url.host == 'api.frankfurter.dev'
                assert hits[0].url.path == '/v2/rates' and hits[0].url.params['base'] == 'USD'
                await engine.dispose()  # Simulate restart with the same persisted data.
                new_engine = create_async_engine(database_url)
                try:
                    new_factory = async_sessionmaker(new_engine)
                    next_cycle = start + dt.timedelta(days=1)
                    assert not await refresh_host_income_fx(client, session_factory=new_factory,
                                                            now=next_cycle - dt.timedelta(seconds=1))
                    assert len(hits) == 1
                    rows[:] = [rate('PHP', 49, '2026-12-29'), rate('VND', 26000, '2026-12-31')]
                    assert await refresh_host_income_fx(client, session_factory=new_factory, now=next_cycle)
                    assert len(hits) == 2
                    async with new_factory() as db:
                        php = await stored_host_income_quote(db, 'Philippines', now=next_cycle)
                        assert php.units_per_usd == Decimal('60.125')
                        assert php.as_of == start.replace(hour=0)
                        assert php.minor_units(1_000_000) == 6013
                        idr = await stored_host_income_quote(db, 'ID', now=next_cycle)
                        assert idr.as_of == (start - dt.timedelta(days=1)).replace(hour=0)
                        vnd = await stored_host_income_quote(db, 'VN', now=next_cycle)
                        assert vnd.as_of == next_cycle.replace(hour=0)
                        for country in ('JP', 'IN', 'US', 'unknown'):
                            assert await stored_host_income_quote(db, country, now=next_cycle) is None
                finally:
                    await new_engine.dispose()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_failed_refresh_preserves_quotes_and_allows_retry_and_usd_fallback(monkeypatch):
    from app.host_income_fx import stored_host_income_quote
    from app.host_income_fx_refresh import refresh_host_income_fx
    from app.models.host_income_fx import HostIncomeFxSnapshot

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        factory = async_sessionmaker(engine)
        start = dt.datetime(2026, 12, 30, 20, tzinfo=dt.timezone.utc)
        tomorrow = start + dt.timedelta(days=1)
        responses = iter([
            (200, [rate('PHP', 60, '2026-12-30')]),
            (503, {'error': 'unavailable'}),
            (200, [rate('PHP', 50, '2026-12-20')]),
            (200, [rate('PHP', 61, '2026-12-31')]),
        ])

        def source(_):
            status, payload = next(responses)
            return httpx.Response(status, json=payload)

        try:
            async with engine.begin() as conn:
                await conn.run_sync(HostIncomeFxSnapshot.__table__.create)
            async with httpx.AsyncClient(transport=httpx.MockTransport(source)) as client:
                assert await refresh_host_income_fx(client, session_factory=factory, now=start)
                with pytest.raises(httpx.HTTPStatusError):
                    await refresh_host_income_fx(client, session_factory=factory, now=tomorrow)
                with pytest.raises(ValueError, match='no valid recent USD quotes'):
                    await refresh_host_income_fx(client, session_factory=factory, now=tomorrow + dt.timedelta(hours=1))
                async with factory() as db:
                    state = await db.get(HostIncomeFxSnapshot, 1)
                    assert state.refreshed_at == start.replace(tzinfo=None)
                    quote = await stored_host_income_quote(db, 'PH', now=tomorrow)
                    assert quote.units_per_usd == 60
                assert await refresh_host_income_fx(client, session_factory=factory, now=tomorrow + dt.timedelta(hours=2))
                async with factory() as db:
                    quote = await stored_host_income_quote(db, 'PH', now=tomorrow)
                    assert quote.units_per_usd == 61
                    expired = tomorrow + dt.timedelta(days=7)
                    assert await stored_host_income_quote(db, 'PH', now=expired) is None
                    monkeypatch.setenv('HOST_INCOME_FX_JSON', json.dumps({
                        'as_of': expired.isoformat(), 'usd_to_local': {'PHP': '62'},
                    }))
                    fallback = await stored_host_income_quote(db, 'PH', now=expired)
                    assert fallback.units_per_usd == 62
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_concurrent_refreshers_only_commit_one_snapshot(tmp_path):
    from app.host_income_fx_refresh import refresh_host_income_fx
    from app.models.host_income_fx import HostIncomeFxSnapshot

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "concurrent.sqlite3"}')
        factory = async_sessionmaker(engine)
        both_fetching = asyncio.Event()
        requests = 0
        now = dt.datetime(2026, 12, 30, 20, tzinfo=dt.timezone.utc)

        async def source(_):
            nonlocal requests
            requests += 1
            value = 59 + requests
            if requests == 2:
                both_fetching.set()
            await asyncio.wait_for(both_fetching.wait(), timeout=2)
            return httpx.Response(200, json=[rate('PHP', value, '2026-12-30')])

        try:
            async with engine.begin() as conn:
                await conn.run_sync(HostIncomeFxSnapshot.__table__.create)
            async with httpx.AsyncClient(transport=httpx.MockTransport(source)) as client:
                results = await asyncio.gather(*(
                    refresh_host_income_fx(client, session_factory=factory, now=now) for _ in range(2)
                ))
                assert sorted(results) == [False, True]
                async with factory() as db:
                    state = await db.get(HostIncomeFxSnapshot, 1)
                    assert state.quotes['PHP']['rate'] in ('60', '61')
        finally:
            await engine.dispose()

    asyncio.run(run())
