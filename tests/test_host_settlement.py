import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
                       **{key: 'test' for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID',
                                                  'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN')}}.items():
        monkeypatch.setenv(key, value)


def test_beijing_month_close_carry_threshold_cents_and_idempotency():
    from app.database import Base
    from app.host_settlement import close_month, half_share_micros
    from app.models import HostApplication, HostEarning, HostPayout, HostSettlementConfig

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            assert half_share_micros(321, 1000) == 160_500
            assert half_share_micros(1, 3) == 166_667
            now = lambda month, day, hour: dt.datetime(2026, month, day, hour, tzinfo=dt.timezone.utc)
            async with factory.begin() as db:
                db.add_all([HostSettlementConfig(id=1, diamonds_per_usd=1000),
                            HostApplication(account_id=12, user_id=100, country='Vietnam', languages='Vietnamese',
                                            paypal_email='host@example.org', status='active',
                                            updated_at=dt.datetime(2026, 3, 15))])
                db.add_all([HostEarning(account_id=12, source_key=f'gift:{i}', kind='gift', diamonds=20_000,
                                        diamonds_per_usd=1000, usd_micros=amount, recognized_at=at)
                            for i, (amount, at) in enumerate([
                                (7_003_000, dt.datetime(2026, 3, 31, 15, 59)),
                                (5_004_000, dt.datetime(2026, 3, 31, 16)),
                                (10_004_000, dt.datetime(2026, 4, 30, 16)),
                            ])])
            async with factory.begin() as db:
                assert await close_month(db, now(3, 31, 16)) == 0
                assert await close_month(db, now(4, 30, 16)) == 1
                assert await close_month(db, now(4, 30, 16)) == 0
                first = await db.scalar(select(HostPayout))
                assert (first.month, first.due_on, first.gross_cents, first.status) == ('2026-04', '2026-05-10', 1200, 'pending')
            async with factory.begin() as db:
                assert await close_month(db, now(5, 31, 16)) == 1
                amounts = list(await db.scalars(select(HostPayout.gross_cents).order_by(HostPayout.month)))
                assert amounts == [1200, 1001]  # Fractions of a cent carry forward.
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize('is_match,with_card,first_eligible', [(False, False, True), (False, True, False), (True, False, False), (True, True, False)])
def test_rtc_cash_earned_only_after_ack_with_frozen_rate_and_no_diamond_credit(monkeypatch, is_match, with_card, first_eligible):
    from app import realtime_billing as billing
    from app.database import Base
    from app.models import HostApplication, HostEarning, HostSettlementConfig, User

    started = dt.datetime(2026, 4, 1, 5, 1)
    monkeypatch.setattr(billing, 'now', lambda: started)
    monkeypatch.setattr(billing, 'send_userinfo_assets_notification', lambda *args, **kwargs: asyncio.sleep(0))

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            async with factory.begin() as db:
                db.add_all([User(id=11, user_id=101, balance=20_000, match_card_num=int(with_card), call_card_num=int(with_card)),
                            User(id=12, user_id=102, balance=0, is_anchor=True, is_real=True),
                            HostSettlementConfig(id=1, diamonds_per_usd=1000),
                            HostApplication(account_id=12, user_id=102, country='Laos', languages='English',
                                            status='active', paypal_email='host@example.org', updated_at=started)])
            meter = billing.RealtimeMeter(factory)
            call = SimpleNamespace(id='test', caller=101, callee=102, payer_id=101, price=1000, is_match=is_match)
            await meter.reserve(call)
            first = await meter.open(call.id)
            assert first is not None
            async with factory.begin() as db:
                events = list(await db.scalars(select(HostEarning)))
                assert len(events) == first_eligible
                assert all(event.recognized_at is None for event in events)
                (await db.get(HostSettlementConfig, 1)).diamonds_per_usd = 2000
            assert await meter.acknowledge(call.id, 1)
            assert await meter.acknowledge(call.id, 1)
            monkeypatch.setattr(billing, 'now', lambda: first.paid_until)
            assert (await meter.debit(call.id)).period == 2
            await meter.finish(call.id, first.paid_until)  # The second debit never received an acknowledgement.
            async with factory() as db:
                events = list(await db.scalars(select(HostEarning)))
                assert len(events) == first_eligible
                if events:
                    assert events[0].recognized_at and events[0].usd_micros == 500_000
                    assert events[0].diamonds_per_usd == 1000
                assert (await db.get(User, 12)).balance == 0
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_recruitment_private_account_scoping_and_collects_paypal_after_approval(monkeypatch, tmp_path):
    from fastapi import Depends, FastAPI, Header
    from fastapi.testclient import TestClient
    from sqlalchemy import update
    from app import database
    from app.models import HostApplication, HostEarning, HostPayout, HostSettlementConfig, User
    from app.routers import hosts

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "recruitment.db"}')
    factory = async_sessionmaker(engine)
    monkeypatch.setattr(database, 'AsyncSessionLocal', factory)

    async def build():
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        async with factory.begin() as db:
            db.add_all([User(id=11, user_id=101), User(id=12, user_id=102),
                        HostSettlementConfig(id=1, recruiting=True)])

    async def approve():
        async with factory.begin() as db:
            await db.execute(update(HostApplication).where(HostApplication.account_id == 11).values(status='approved'))

    async def activate():
        async with factory.begin() as db:
            await db.execute(update(HostApplication).where(HostApplication.account_id == 11).values(status='active'))
            db.add_all([
                HostEarning(account_id=11, source_key='gift:1', kind='gift', diamonds=38000,
                            diamonds_per_usd=1000, usd_micros=19_000_000, recognized_at=dt.datetime(2026, 4, 12)),
                HostPayout(account_id=11, month='2026-04', gross_cents=1200, status='pending',
                           paypal_email='usd@example.org', due_on='2026-05-10'),
            ])

    async def identity(account: int = Header(11), db=Depends(database.get_db, scope='function')):
        return await db.get(User, account)

    asyncio.run(build())
    app = FastAPI()
    app.include_router(hosts.router)
    app.dependency_overrides[hosts.current_user] = identity
    app.dependency_overrides[hosts.current_user_readonly] = identity
    application = {'country': 'Peru', 'languages': 'Spanish', 'contact_email': 'a@example.org', 'adult': True}
    try:
        with TestClient(app) as client:
            assert client.post('/api/host/apply', json=application | {'adult': False}).status_code == 422
            assert client.post('/api/host/apply', json=application).json()['data']['status'] == 'pending'
            assert client.post('/api/host/paypal', json={'email': 'usd@example.org'}).status_code == 409
            assert client.get('/api/host/income').status_code == 403
            other = client.get('/api/host', headers={'account': '12'})
            assert other.json()['data']['status'] is None
            assert other.headers['Cache-Control'] == 'no-store'
            asyncio.run(approve())
            assert client.post('/api/host/paypal', json={'email': 'usd@example.org'}).status_code == 200
            overview = client.get('/api/host').json()['data']
            assert overview['paypal_on_file'] is True
            assert 'usd@example.org' not in str(overview)
            assert overview['already_host'] is False  # Approval alone does not grant the host role.
            asyncio.run(activate())
            earnings = client.get('/api/host/income').json()['data']
            assert earnings['awaiting_payment_cents'] == 1200
            assert earnings['unbilled_cents'] == 700
            assert earnings['payouts'][0]['net_cents'] is None
            assert 'usd@example.org' not in str(earnings)
            assert client.get('/api/host/income', headers={'account': '12'}).status_code == 403
    finally:
        asyncio.run(engine.dispose())
