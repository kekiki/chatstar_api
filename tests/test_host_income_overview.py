import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
                       **{key: 'test' for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID',
                                                  'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN')}}.items():
        monkeypatch.setenv(key, value)


def test_local_currency_uses_registered_country_and_disables_stale_rates(monkeypatch):
    from app.host_income_fx import host_income_quote

    now = dt.datetime(2026, 5, 2, tzinfo=dt.timezone.utc)
    snapshot = {'as_of': now.isoformat(), 'usd_to_local': {'PHP': '50.50', 'JPY': '100'}}
    monkeypatch.setenv('HOST_INCOME_FX_JSON', json.dumps(snapshot))
    php = host_income_quote('Philippines', now=now)
    assert php.metadata() == {'currency': 'PHP', 'fraction_digits': 2, 'updated_at': now.isoformat()}
    assert php.minor_units(250_000) == 1263
    assert php.minor_units(-250_000) == -1263
    assert host_income_quote('JP', now=now).minor_units(5_000) == 1
    assert host_income_quote('US', now=now) is None
    assert host_income_quote('unrecognized', now=now) is None
    assert host_income_quote('PH', now=now + dt.timedelta(days=8)) is None
    assert host_income_quote('PH', now=now - dt.timedelta(seconds=1)) is None
    monkeypatch.setenv('HOST_INCOME_FX_JSON', '{')
    assert host_income_quote('PH', now=now) is None


def test_income_summary_and_independent_filtered_history(monkeypatch):
    from fastapi import Response

    from app.database import Base
    from app.models import HostApplication, HostEarning, HostPayout, HostGuild, HostGuildMembership, HostEarningAllocation
    from app.routers.hosts import income

    now = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setenv('HOST_INCOME_FX_JSON', json.dumps({'as_of': now.isoformat(), 'usd_to_local': {'PHP': '50'}}))

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        factory = async_sessionmaker(engine)
        before = dt.datetime(2026, 4, 30, 15, 59)
        after = dt.datetime(2026, 4, 30, 16, 0)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add(HostApplication(account_id=11, user_id=101, country='Philippines', languages='English',
                                       status='active', updated_at=after))
                db.add(HostGuild(id=7, name='Example guild', paypal_email='guild@example.test',
                                 verified_by='test', verified_at=before))
                db.add(HostGuildMembership(id=5, host_account_id=11, host_user_id=101, guild_id=7, mode='guild_collect',
                                           host_bps=0, guild_paypal='guild@example.test', contract_reference='test',
                                           started_at=before, started_by='test'))

                def earning(key, kind, diamonds, usd, date, *, guild=None, account_id=11):
                    return HostEarning(account_id=account_id, source_key=key, kind=kind, diamonds=diamonds,
                                       usd_micros=usd, diamonds_per_usd=1000, recognized_at=date,
                                       guild_membership_id=guild)

                guild_earned = earning('guild:gift', 'gift', 4000, 4_000_000, after, guild=5)
                guild_split = earning('guild:call', 'call', 1000, 750_000, before, guild=5)
                guild_task = earning('guild:task', 'task', 120, 120_000, before, guild=5)
                call = f'call:{"a" * 32}'
                db.add_all([
                    earning('task:1', 'task', 200, 200_000, before),
                    earning(f'{call}:0', 'call', 100, 50_000, before),
                    earning(f'{call}:1', 'call', 300, 200_000, after),
                    earning('refund:1', 'refund', -20, -10_000, after),
                    earning('adjustment:1', 'adjustment', -2, -1_000, before),
                    earning('call:pending', 'call', 1000, 1_000_000, None),
                    earning('gift:other', 'gift', 9999, 9_999_000, after, account_id=12),
                    guild_earned, guild_split, guild_task,
                    *(earning(f'gift:{i}', 'gift', 10, 6_000, before) for i in range(26)),
                ])
                db.add(HostPayout(account_id=11, month='2026-04', gross_cents=30,
                                  paypal_email='host@example.test', due_on='2026-05-10',
                                  status='pending'))
                await db.flush()
                db.add(HostEarningAllocation(earning_id=guild_earned.id, recipient_kind='guild', recipient_id=7,
                                             paypal_email='guild@example.test', usd_micros=4_000_000, eligible_at=after))
                db.add_all([
                    HostEarningAllocation(earning_id=guild_split.id, recipient_kind='guild', recipient_id=7,
                                          paypal_email='guild@example.test', usd_micros=300_000, eligible_at=before),
                    HostEarningAllocation(earning_id=guild_split.id, recipient_kind='host', recipient_id=11,
                                          paypal_email='host@example.test', usd_micros=450_000, eligible_at=before),
                    HostEarningAllocation(earning_id=guild_task.id, recipient_kind='host', recipient_id=11,
                                          paypal_email='host@example.test', usd_micros=120_000, eligible_at=before),
                ])
            async with factory() as db:
                user = SimpleNamespace(id=11, user_id=101)

                async def data(**params):
                    return (await income(response=Response(), user=user, db=db, page=params.pop('page', 1), **params))['data']

                summary = await data(view='summary')
                assert summary['unbilled_diamonds'] == 280
                assert summary['awaiting_payment_cents'] == 30
                assert summary['unbilled_cents'] == 29
                assert summary['summary']['total'] == {'diamonds': 838, 'usd_micros': 595_000, 'local_minor': 2975}
                assert summary['summary']['by_kind'] == {
                    'task': {'diamonds': 200, 'usd_micros': 200_000, 'local_minor': 1000},
                    'call': {'diamonds': 400, 'usd_micros': 250_000, 'local_minor': 1250},
                    'gift': {'diamonds': 260, 'usd_micros': 156_000, 'local_minor': 780},
                    'refund': {'diamonds': -20, 'usd_micros': -10_000, 'local_minor': -50},
                    'other': {'diamonds': -2, 'usd_micros': -1_000, 'local_minor': -5},
                }
                assert summary['personal_summary'] == {
                    'total': {'usd_micros': 1_165_000, 'local_minor': 5825},
                    'by_kind': {
                        'task': {'usd_micros': 320_000, 'local_minor': 1600},
                        'call': {'usd_micros': 700_000, 'local_minor': 3500},
                        'gift': {'usd_micros': 156_000, 'local_minor': 780},
                        'refund': {'usd_micros': -10_000, 'local_minor': -50},
                        'other': {'usd_micros': -1_000, 'local_minor': -5},
                    },
                }
                assert summary['guild']['unbilled_cents'] == 57
                assert '_host_allocated_by_kind' not in summary['guild']
                assert summary['earnings'] == summary['payouts'] == []
                assert summary['more'] is False

                gifts = await data(view='earnings', kind='gift', month='2026-04')
                assert len(gifts['earnings']) == 25 and gifts['more'] is True
                assert gifts['payouts'] == [] and 'summary' not in gifts and 'personal_summary' not in gifts
                tail = await data(view='earnings', kind='gift', month='2026-04', page=2)
                assert len(tail['earnings']) == 1 and tail['more'] is False
                assert not gifts['guild']['earnings']
                may = await data(view='earnings', month='2026-05')
                assert {entry['kind'] for entry in may['earnings']} == {'call', 'refund'}
                call_row = next(row for row in may['earnings'] if row['kind'] == 'call')
                assert (call_row['diamonds'], call_row['local_minor'], may['fx']['currency']) == (400, 1250, 'PHP')
                assert (await data(view='earnings', kind='call', month='2026-04'))['earnings'] == []
                assert may['guild']['earnings'][0]['host_usd_micros'] is None

                bills = await data(view='payouts', month='2026-04')
                assert [bill['gross_cents'] for bill in bills['payouts']] == [30]
                assert bills['currency'] == 'USD' and bills['more'] is False
                assert bills['earnings'] == [] and 'summary' not in bills
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_call_income_preview_is_private_and_uses_settlement_terms(monkeypatch):
    from fastapi import Response
    from app.database import Base
    from app.models import HostApplication, HostIncomeFxSnapshot, HostSettlementConfig
    from app.routers.hosts import call_income_preview

    now = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setenv('HOST_INCOME_FX_JSON', '{}')

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        factory = async_sessionmaker(engine)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add(HostSettlementConfig(id=1, diamonds_per_usd=5000, net_revenue_bps=8500))
                db.add(HostIncomeFxSnapshot(id=1, refreshed_at=now.replace(tzinfo=None),
                                            quotes={'PHP': {'as_of': now.isoformat(), 'rate': '50'}}))
                db.add(HostApplication(account_id=11, user_id=101, status='active', languages='English',
                                       country='Philippines', updated_at=now.replace(tzinfo=None)))
            async with factory.begin() as db:
                user = SimpleNamespace(id=11, user_id=101, is_anchor=True, is_real=True, is_review=False, country='US')
                response = Response()
                result = await call_income_preview(response=response, diamonds=2400, user=user, db=db)
                assert response.headers['cache-control'] == 'no-store'
                assert result['data'] == {'usd_micros': 244_800, 'local_minor': 1224,
                                          'fx': {'currency': 'PHP', 'fraction_digits': 2, 'updated_at': now.isoformat()}}
                app = await db.get(HostApplication, 11)
                app.recruiting_until = now.replace(tzinfo=None) + dt.timedelta(days=1)
                result = await call_income_preview(response=Response(), diamonds=3000, user=user, db=db)
                assert result['data']['usd_micros'] == 357_000
                assert result['data']['local_minor'] == 1785
                await db.delete(await db.get(HostIncomeFxSnapshot, 1))
                await db.flush()
                result = await call_income_preview(response=Response(), diamonds=2400, user=user, db=db)
                assert result['data'] == {'usd_micros': 285_600}
                user.id = 12
                assert (await call_income_preview(response=Response(), diamonds=2400, user=user, db=db))['data'] is None
        finally:
            await engine.dispose()

    asyncio.run(run())
