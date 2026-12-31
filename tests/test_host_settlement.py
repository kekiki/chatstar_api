import asyncio
import datetime as dt
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
                       **{key: 'test' for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID',
                                                  'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN')}}.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize('linked', [False, True])
def test_beijing_month_close_carry_threshold_cents_and_idempotency(linked):
    from fastapi import Response

    from app.database import Base
    from app.host_settlement import close_month
    from app.models import HostApplication, HostEarning, HostPayout, HostSettlementConfig
    from app.routers.hosts import income

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            now = lambda month, day, hour: dt.datetime(2026, month, day, hour, tzinfo=dt.timezone.utc)
            earnings_id = 52 if linked else 12
            user = SimpleNamespace(id=earnings_id, user_id=100000052 if linked else 100, is_anchor=True)

            async def unbilled(db):
                data = (await income(page=1, response=Response(), user=user, db=db))['data']
                return data['unbilled_diamonds'], data['unbilled_cents']

            async with factory.begin() as db:
                db.add_all([HostSettlementConfig(id=1, diamonds_per_usd=1000),
                            HostApplication(account_id=12, user_id=100, country='Vietnam', languages='Vietnamese',
                                            host_account_id=52 if linked else None,
                                            host_user_id=100000052 if linked else None,
                                            paypal_email='host@example.org', status='active',
                                            updated_at=dt.datetime(2026, 3, 15))])
                db.add_all([HostEarning(account_id=earnings_id, source_key=f'gift:{i}', kind='gift', diamonds=20_000,
                                        diamonds_per_usd=1000, usd_micros=amount, recognized_at=at)
                            for i, (amount, at) in enumerate([
                                (7_003_000, dt.datetime(2026, 3, 31, 15, 59)),
                                (5_004_000, dt.datetime(2026, 3, 31, 16)),
                                (10_004_000, dt.datetime(2026, 4, 30, 16)),
                            ])])
            async with factory.begin() as db:
                assert await close_month(db, now(3, 31, 16)) == 0
                assert await unbilled(db) == (60_000, 2201)  # No statement: all diamonds carry over.
                assert await close_month(db, now(4, 30, 16)) == 1
                assert await close_month(db, now(4, 30, 16)) == 0
                first = await db.scalar(select(HostPayout))
                assert first.account_id == earnings_id
                assert (first.month, first.due_on, first.gross_cents, first.status) == ('2026-04', '2026-05-10', 1200, 'pending')
                assert await unbilled(db) == (20_000, 1001)  # Only the earning at the UTC+8 boundary remains.
            async with factory.begin() as db:
                assert await close_month(db, now(5, 31, 16)) == 1
                amounts = list(await db.scalars(select(HostPayout.gross_cents).order_by(HostPayout.month)))
                assert amounts == [1200, 1001]  # Fractions of a cent carry forward.
                assert await unbilled(db) == (0, 0)
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize('diamonds,rate,bps,expected', [
    (321, 1000, 5000, 160_500), (1, 3, 5000, 166_667), (1, 200, 3333, 1667),
    (1, 3, 0, 0), (1, 3, 10_000, 333_333),
])
def test_share_micros_rounds_half_up(diamonds, rate, bps, expected):
    from app.host_settlement import share_micros

    assert share_micros(diamonds, rate, bps) == expected


@pytest.mark.parametrize('diamonds,rate,share_bps,net_bps,expected', [
    (2_400, 5000, 6000, 8500, 244_800),
    (2_400, 5000, 7000, 8500, 285_600),
    (3_600, 5000, 6000, 8500, 367_200),
    (10_000, 1000, 5000, 8500, 4_250_000),
    (10_000, 1000, 5000, 7000, 3_500_000),
    (10_000, 1000, 5000, 0, 0),
    (1, 1_400_000, 10_000, 7000, 1),  # Exactly half a microdollar.
    (1, 1_000_000, 6000, 7000, 0),  # Rounding before applying the factor would give 1.
])
def test_share_micros_applies_net_revenue_before_rounding(diamonds, rate, share_bps, net_bps, expected):
    from app.host_settlement import share_micros

    assert share_micros(diamonds, rate, share_bps, net_bps) == expected


@pytest.mark.parametrize('is_match,with_card,first_diamonds', [
    (False, False, 1000), (False, True, 1000), (True, False, 0), (True, True, 333),
])
def test_rtc_cash_earned_only_after_ack_with_frozen_rate_and_no_diamond_credit(monkeypatch, is_match, with_card, first_diamonds):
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
                            HostSettlementConfig(id=1, diamonds_per_usd=1000, gift_share_bps=2000),
                            HostApplication(account_id=12, user_id=102, country='Laos', languages='English',
                                            status='active', paypal_email='host@example.org', updated_at=started)])
            meter = billing.RealtimeMeter(factory)
            call = SimpleNamespace(id='test', caller=101, callee=102, payer_id=101, price=1000, is_match=is_match)
            await meter.reserve(call)
            first = await meter.open(call.id)
            assert first is not None
            async with factory.begin() as db:
                events = list(await db.scalars(select(HostEarning)))
                assert len(events) == int(first_diamonds > 0)
                assert all(event.recognized_at is None for event in events)
                cfg = await db.get(HostSettlementConfig, 1)
                cfg.diamonds_per_usd, cfg.call_share_bps, cfg.net_revenue_bps = 2000, 3500, 8500
            assert await meter.acknowledge(call.id, 1)
            assert await meter.acknowledge(call.id, 1)
            monkeypatch.setattr(billing, 'now', lambda: first.paid_until)
            renewed = await meter.debit(call.id)
            assert renewed.period == 2
            assert renewed.host_current_income_amount()['usd_micros'] == first_diamonds * 600
            # The renewal captures today's terms; the acknowledged first
            # segment keeps its original terms, including match proration.
            view = billing.replace(renewed, applied_period=2, paid_until=first.paid_until)
            assert view.host_current_income_amount()['usd_micros'] == first_diamonds * 600 + 148_750
            async with factory() as db:
                second = await db.scalar(select(HostEarning).where(HostEarning.source_key == 'call:test:2'))
                assert (second.share_bps, second.net_revenue_bps, second.usd_micros, second.recognized_at) == (
                    3500, 8500, 148_750, None,
                )
            await meter.finish(call.id, first.paid_until)  # The second debit never received an acknowledgement.
            async with factory() as db:
                events = list(await db.scalars(select(HostEarning)))
                assert len(events) == int(first_diamonds > 0)
                if events:
                    assert events[0].recognized_at and events[0].diamonds == first_diamonds
                    assert events[0].usd_micros == first_diamonds * 600
                    assert events[0].diamonds_per_usd == 1000
                    assert events[0].share_bps == 6000
                    assert events[0].net_revenue_bps == 10_000
                assert (await db.get(User, 12)).balance == 0
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_exiting_host_finishes_accruing_in_existing_call_but_cannot_open_another(monkeypatch):
    from app import realtime_billing as billing
    from app.database import Base
    from app.host_settlement import has_open_call
    from app.models import HostApplication, HostEarning, HostSettlementConfig, User

    started = dt.datetime(2026, 4, 1)
    monkeypatch.setattr(billing, 'now', lambda: started)
    monkeypatch.setattr(billing, 'send_userinfo_assets_notification', lambda *args: asyncio.sleep(0))

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            async with factory.begin() as db:
                db.add_all([User(id=11, user_id=101, balance=3000),
                            User(id=12, user_id=102, balance=0, is_anchor=True, is_real=True),
                            HostSettlementConfig(id=1, diamonds_per_usd=1000),
                            HostApplication(account_id=12, user_id=102, country='Laos', languages='English',
                                            status='active', paypal_email='host@example.org', updated_at=started)])
            meter = billing.RealtimeMeter(factory)
            args = dict(caller=101, callee=102, payer_id=101, price=1000, is_match=False)
            await meter.reserve(SimpleNamespace(id='existing', **args))
            first = await meter.open('existing')
            assert first and await meter.acknowledge('existing', 1)
            async with factory.begin() as db:
                assert await has_open_call(db, 102)
                (await db.get(HostApplication, 12)).status = 'exiting'
            await meter.reserve(SimpleNamespace(id='new', **args))
            assert await meter.open('new') is None
            monkeypatch.setattr(billing, 'now', lambda: first.paid_until)
            assert (await meter.debit('existing')).period == 2
            assert await meter.acknowledge('existing', 2)
            await meter.finish('existing', first.paid_until)
            async with factory() as db:
                assert not await has_open_call(db, 102)
                events = list(await db.scalars(select(HostEarning).order_by(HostEarning.id)))
                # The second segment was purchased but had zero actual
                # duration, so it must not create host income.
                assert [(e.source_key, e.usd_micros) for e in events if e.recognized_at] == [
                    ('call:existing:1', 600_000),
                ]
                assert (await db.get(User, 11)).balance == 1000
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_final_settlement_schema_upgrade_preserves_old_statements_and_is_idempotent():
    from app.database import _upgrade_host_exit

    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE host_applications (account_id INT PRIMARY KEY)'))
        db.execute(text('CREATE TABLE host_payouts (account_id INT, month TEXT, UNIQUE (account_id, month))'))
        db.execute(text("INSERT INTO host_payouts VALUES (1, '2026-05')"))
        _upgrade_host_exit(db)
        _upgrade_host_exit(db)
        assert db.execute(text('SELECT is_final FROM host_payouts')).scalar_one() == 0
        db.execute(text("INSERT INTO host_payouts VALUES (1, 'final', TRUE)"))
        with pytest.raises(IntegrityError):
            db.execute(text("INSERT INTO host_payouts VALUES (1, 'other', TRUE)"))


def test_host_agreement_schema_upgrade_does_not_backfill_signatures():
    from app.database import Base, _upgrade_host_agreement
    from app.models import HostAgreement, HostAgreementAcceptance

    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE host_applications (account_id INT PRIMARY KEY, status TEXT, paypal_email TEXT)'))
        db.execute(text('CREATE TABLE host_settlement_config (id INT PRIMARY KEY, recruiting BOOLEAN)'))
        db.execute(text("INSERT INTO host_applications VALUES (1, 'approved', 'old@example.org')"))
        db.execute(text('INSERT INTO host_settlement_config VALUES (1, TRUE)'))
        Base.metadata.create_all(db, tables=[HostAgreement.__table__, HostAgreementAcceptance.__table__])
        for _ in range(2):
            _upgrade_host_agreement(db)
        assert db.execute(text('SELECT agreement_version FROM host_settlement_config')).scalar_one() is None
        assert db.execute(text('SELECT agreement_draft FROM host_settlement_config')).scalar_one() is None
        assert db.execute(text('SELECT paypal_email, paypal_agreement_version FROM host_applications')).one() == (
            'old@example.org', None)
        assert db.execute(text('SELECT COUNT(*) FROM host_agreement_acceptances')).scalar_one() == 0


def test_host_rejection_schema_upgrade_preserves_old_application_status():
    from app.database import _upgrade_host_rejection

    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE host_applications (account_id INT PRIMARY KEY, status TEXT)'))
        db.execute(text("INSERT INTO host_applications VALUES (1, 'rejected')"))
        _upgrade_host_rejection(db)
        _upgrade_host_rejection(db)
        assert db.execute(text('SELECT status, rejection_reason FROM host_applications')).one() == ('rejected', None)


def test_host_share_schema_upgrade_preserves_existing_config_and_earnings():
    from app.database import _upgrade_host_shares

    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE host_settlement_config (id INT PRIMARY KEY, diamonds_per_usd INT)'))
        db.execute(text('CREATE TABLE host_earnings (id INT PRIMARY KEY, usd_micros BIGINT)'))
        db.execute(text('INSERT INTO host_settlement_config VALUES (1, 750)'))
        db.execute(text('INSERT INTO host_earnings VALUES (1, 12345), (2, -12345)'))
        _upgrade_host_shares(db)
        assert db.execute(text('SELECT diamonds_per_usd, call_share_bps, gift_share_bps, net_revenue_bps '
                               'FROM host_settlement_config')).one() == (750, 6000, 6000, 10_000)
        db.execute(text('UPDATE host_settlement_config SET call_share_bps = 2500, net_revenue_bps = 8500'))
        _upgrade_host_shares(db)
        assert db.execute(text('SELECT call_share_bps, net_revenue_bps FROM host_settlement_config')).one() == (2500, 8500)
        assert db.execute(text('SELECT usd_micros, share_bps, net_revenue_bps FROM host_earnings ORDER BY id')).all() == [
            (12345, 5000, 10_000), (-12345, 5000, 10_000),
        ]
        with pytest.raises(IntegrityError):
            db.execute(text('UPDATE host_settlement_config SET gift_share_bps = 10001'))
        with pytest.raises(IntegrityError):
            db.execute(text('UPDATE host_settlement_config SET net_revenue_bps = 10001'))
        with pytest.raises(IntegrityError):
            db.execute(text('UPDATE host_earnings SET net_revenue_bps = -1'))


def test_recruitment_private_account_scoping_and_collects_paypal_after_approval(monkeypatch, tmp_path):
    from fastapi import Depends, FastAPI, Header
    from fastapi.testclient import TestClient
    from sqlalchemy import delete, update
    from app import database
    from app.models import HostAgreement, HostAgreementAcceptance, HostApplication, HostEarning, HostPayout, HostSettlementConfig, User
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

    async def publish(version, body):
        # Represent the Admin's committed publication in the shared database.
        digest = sha256(body.encode()).hexdigest()
        async with factory.begin() as db:
            await db.execute(delete(HostAgreementAcceptance))
            await db.execute(delete(HostAgreement))
            config = await db.get(HostSettlementConfig, 1)
            config.agreement_version = version
            db.add(HostAgreement(version=version, body=body, sha256=digest, published_at=dt.datetime(2026, 4, 1)))
        return digest

    async def seed_legacy_application():
        async with factory.begin() as db:
            db.add(HostApplication(account_id=11, user_id=101, country='Peru', languages='Spanish',
                                   contact_email='a@example.org', status='approved', updated_at=dt.datetime(2026, 4, 1)))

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
    app.include_router(hosts.public_router)
    app.dependency_overrides[hosts.current_user] = identity
    app.dependency_overrides[hosts.current_user_readonly] = identity
    try:
        with TestClient(app) as client:
            assert client.get('/api/host').json()['data']['recruiting'] is False
            empty = client.get('/host-agreement/')
            assert empty.status_code == 404 and empty.headers['Cache-Control'] == 'no-store'
            digest = asyncio.run(publish('host-v1', 'Host agreement host-v1'))
            consent = {'version': 'host-v1', 'sha256': digest, 'accepted': True}
            response = client.get('/api/host/agreement/host-v1')
            assert response.json()['data']['body'] == 'Host agreement host-v1'
            assert response.json()['data']['public_url'] == 'https://chatstarapp.xyz/host-agreement/'
            assert response.headers['Cache-Control'] == 'no-store'
            assert client.get('/api/host/income').status_code == 403
            other = client.get('/api/host', headers={'account': '12'})
            assert other.json()['data']['status'] is None
            assert other.headers['Cache-Control'] == 'no-store'
            asyncio.run(seed_legacy_application())
            assert client.post('/api/host/paypal', json={'email': 'usd@example.org'}).status_code == 409
            assert client.post('/api/host/agreement/accept', headers={'account': '12'}, json=consent).status_code == 409
            assert client.post('/api/host/agreement/accept', json=consent | {'account_id': 12}).status_code == 422
            assert client.post('/api/host/agreement/accept', json=consent | {'accepted': False}).status_code == 422
            assert client.post('/api/host/agreement/accept', json=consent | {'sha256': '0' * 64}).status_code == 409
            first = client.post('/api/host/agreement/accept', json=consent)
            assert first.status_code == 200
            assert client.post('/api/host/agreement/accept', json=consent).json() == first.json()
            assert client.post('/api/host/paypal', json={'email': 'usd@example.org'}).status_code == 200
            new_body = 'Host agreement host-v2\nThis is plain text: <script>alert(1)</script>'
            newer_digest = asyncio.run(publish('host-v2', new_body))
            assert client.get('/api/host/agreement/host-v1').status_code == 404
            assert client.get('/api/host/agreement/host-v1', headers={'account': '12'}).status_code == 404
            assert client.get('/api/host/agreement/host-v2').json()['data']['body'] == new_body
            public = client.get('/host-agreement/')
            assert public.status_code == 200 and public.headers['Cache-Control'] == 'no-store'
            assert 'Host agreement host-v2' in public.text and 'Host agreement host-v1' not in public.text
            assert '<script>' not in public.text and '&lt;script&gt;alert(1)&lt;/script&gt;' in public.text
            assert client.get('/api/host').json()['data']['agreement_acceptance'] is None
            assert client.get('/api/host', headers={'account': '12'}).json()['data']['agreement_acceptance'] is None
            assert client.get('/api/host').json()['data']['paypal_on_file'] is False
            assert client.post('/api/host/agreement/accept', json=consent).status_code == 409
            assert client.post('/api/host/paypal', json={'email': 'usd@example.org'}).status_code == 409
            assert client.post('/api/host/agreement/accept', json=consent | {'version': 'host-v2', 'sha256': newer_digest}).status_code == 200
            assert client.post('/api/host/paypal', json={'email': 'usd@example.org'}).status_code == 200

            async def check_acceptances():
                async with factory() as db:
                    records = (await db.scalars(select(HostAgreementAcceptance).order_by(HostAgreementAcceptance.version))).all()
                    assert [(r.account_id, r.user_id, r.version, r.sha256) for r in records] == [
                        (11, 101, 'host-v2', newer_digest)]

            asyncio.run(check_acceptances())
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
            assert client.post('/api/host/exit', headers={'account': '12'}).status_code == 409
            for _ in range(2):
                assert client.post('/api/host/exit').json()['data']['status'] == 'exiting'
            assert client.get('/api/host/income').json()['data']['unbilled_cents'] == 700

            async def confirm_final():
                from app.host_settlement import close_month
                async with factory.begin() as db:
                    app = await db.get(HostApplication, 11)
                    assert app.exit_requested_at is not None
                    db.add(HostEarning(account_id=11, source_key='gift:2', kind='gift', diamonds=10000,
                                       diamonds_per_usd=1000, usd_micros=5_000_000, recognized_at=dt.datetime(2026, 4, 13)))
                    await db.flush()
                    # Even when the balance crosses $10, only final settlement may issue it now.
                    assert await close_month(db, dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)) == 0
                    app.status = 'exited'
                    db.add(HostPayout(account_id=11, month='final', gross_cents=1200, status='held', is_final=True,
                                      paypal_email='usd@example.org', due_on='2026-07-10'))

            asyncio.run(confirm_final())
            income = client.get('/api/host/income').json()['data']
            assert income['unbilled_cents'] == 0
            assert income['unbilled_diamonds'] == 0
            assert income['awaiting_payment_cents'] == 2400
            assert income['payouts'][0]['is_final'] is True
            assert income['payouts'][0]['status'] == 'held'
            assert client.post('/api/host/exit').json()['data']['status'] == 'exited'
    finally:
        asyncio.run(engine.dispose())



def test_host_income_groups_confirmed_call_segments_before_pagination():
    from fastapi import Response

    from app.database import Base
    from app.models import HostApplication, HostEarning
    from app.routers.hosts import income

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            start = dt.datetime(2026, 4, 30, 15, 45, 37, 987654)  # The call crosses midnight in UTC+8.
            call = 'call:' + 'a' * 32
            other_call = 'call:' + 'b' * 32

            def earning(key, kind, diamonds, usd_micros, at, account_id=11):
                return HostEarning(source_key=key, kind=kind, diamonds=diamonds,
                                   usd_micros=usd_micros, recognized_at=at, account_id=account_id,
                                   diamonds_per_usd=1000)

            async with factory.begin() as db:
                db.add(HostApplication(account_id=11, user_id=101, country='Peru', languages='Spanish',
                                       status='active', updated_at=start))
                db.add_all([
                    earning(f'{call}:{period}', 'call', 600, 253_001, start + dt.timedelta(minutes=period))
                    for period in range(1, 28)
                ])
                db.add_all([
                    earning(f'{call}:28', 'call', 3600, 1_800_000, None),  # Not yet recognized.
                    earning(f'{other_call}:1', 'call', 100, 50_000, start),
                    earning(f'{other_call}:2', 'call', 100, 50_000, start + dt.timedelta(hours=1), account_id=12),
                    earning('refund:1', 'refund', -100, -50_000, start + dt.timedelta(hours=1)),
                    *(earning(f'gift:{i}', 'gift', i, i * 100, start - dt.timedelta(minutes=i))
                      for i in range(1, 24)),
                ])

            async with factory() as db:
                args = dict(response=Response(), user=SimpleNamespace(id=11, user_id=101), db=db)
                first = (await income(page=1, **args))['data']
                second = (await income(page=2, **args))['data']
                assert first['more'] and not second['more']
                assert len(first['earnings']) == 25
                assert first['earnings'][:3] == [
                    {'kind': 'refund', 'diamonds': -100, 'usd_micros': -50_000, 'date': '2026-05-01 00:45:37'},
                    {'kind': 'call', 'diamonds': 16_200, 'usd_micros': 6_831_027, 'date': '2026-05-01 00:12:37'},
                    {'kind': 'call', 'diamonds': 100, 'usd_micros': 50_000, 'date': '2026-04-30 23:45:37'},
                ]
                assert [item['diamonds'] for item in first['earnings'][3:]] == list(range(1, 23))
                assert second['earnings'] == [
                    {'kind': 'gift', 'diamonds': 23, 'usd_micros': 2300, 'date': '2026-04-30 23:22:37'},
                ]
                assert first['unbilled_cents'] == 685  # Unchanged ledger total, rounded down to cents.
                assert first['unbilled_diamonds'] == second['unbilled_diamonds'] == 16_476
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_identity_migration_preserves_legacy_applications_and_is_repeatable():
    from app.database import _upgrade_host_identity

    engine = create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE host_applications (account_id INTEGER PRIMARY KEY, user_id INTEGER)'))
        db.execute(text('INSERT INTO host_applications VALUES (1, 42)'))
        _upgrade_host_identity(db)
        _upgrade_host_identity(db)
        assert db.execute(text('SELECT * FROM host_applications')).one() == (1, 42, None, None)
        db.execute(text('UPDATE host_applications SET host_account_id=50, host_user_id=500'))
        with pytest.raises(IntegrityError):
            db.execute(text('INSERT INTO host_applications VALUES (2, 43, 50, 501)'))
        with pytest.raises(IntegrityError):
            db.execute(text('INSERT INTO host_applications VALUES (2, 43, 51, 500)'))
    engine.dispose()


def test_independent_commission_keeps_full_host_and_frozen_legacy_memberships(monkeypatch):
    from app.database import Base
    from app.host_settlement import adjust_call_earnings, close_month, record_appointment_earning, record_earning
    from app.models import (GuildSettlementStatement, HostApplication, HostEarning, HostEarningAllocation,
                            HostGuild, HostGuildMembership, HostSettlementConfig)

    at = dt.datetime(2026, 4, 1, 12)
    monkeypatch.setattr('app.host_settlement.utcnow', lambda: at)
    host = SimpleNamespace(id=1, user_id=43, is_real=True, is_anchor=True, is_review=False)

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, autoflush=False)
            async with factory.begin() as db:
                db.add_all([
                    HostGuild(id=9, name='Team', paypal_email='guild@example.org', verified_by='ops', verified_at=at),
                    HostSettlementConfig(id=1, diamonds_per_usd=1000, gift_share_bps=5000, call_share_bps=5000),
                    HostApplication(account_id=1, user_id=43, status='active', country='US', languages='English', updated_at=at),
                    HostGuildMembership(id=1, host_account_id=1, host_user_id=43, guild_id=9, mode='platform_split',
                                        host_bps=8000, host_paypal='host@example.org', guild_paypal='guild@example.org',
                                        contract_reference='LEGACY', started_at=at, started_by='ops'),
                ])
                await db.flush()
                await record_earning(db, host, kind='gift', source_key='gift:old', diamonds=20_000, recognized=True)
                legacy = await db.get(HostGuildMembership, 1)
                legacy.ended_at = at
                await db.flush()
                db.add(HostGuildMembership(id=2, host_account_id=1, host_user_id=43, guild_id=9, mode='platform_split',
                                           host_bps=10_000, guild_commission_bps=1000, host_paypal='host@example.org',
                                           guild_paypal='guild@example.org', contract_reference='NEW', started_at=at, started_by='ops'))
                await db.flush()
                await record_earning(db, host, kind='gift', source_key='gift:new', diamonds=40_000, recognized=True)
                await record_appointment_earning(db, host, 'one', 40_000)
                await record_earning(db, host, kind='call', source_key='call:rtc:1', diamonds=40_000,
                                     recognized=True, guild_membership_id=2)
                await db.flush()
                await adjust_call_earnings(db, 'rtc', 60, 30)
            async with factory.begin() as db:
                amounts = dict(((source, recipient), amount) for source, recipient, amount in (await db.execute(
                    select(HostEarning.source_key, HostEarningAllocation.recipient_kind, HostEarningAllocation.usd_micros)
                    .join(HostEarningAllocation, HostEarning.id == HostEarningAllocation.earning_id))).all())
                assert amounts == {
                    ('gift:old', 'host'): 8_000_000, ('gift:old', 'guild'): 2_000_000,
                    ('gift:new', 'host'): 20_000_000, ('gift:new', 'guild'): 4_000_000,
                    ('booking:one', 'host'): 20_000_000, ('booking:one', 'guild'): 4_000_000,
                    ('call:rtc:1', 'host'): 10_000_000, ('call:rtc:1', 'guild'): 2_000_000,
                }
                close_at = dt.datetime(2026, 5, 1, tzinfo=dt.timezone.utc)
                assert await close_month(db, close_at) == 2  # Host and guild both clear the $10 threshold.
                assert await close_month(db, close_at) == 0
                statements = (await db.scalars(select(GuildSettlementStatement).order_by(GuildSettlementStatement.recipient_kind))).all()
                assert [(s.recipient_kind, s.gross_cents) for s in statements] == [('guild', 1200), ('host', 5800)]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_guild_commission_sqlite_upgrade_keeps_existing_row_and_enforces_terms():
    from app.database import _upgrade_independent_guild_commission

    engine = create_engine('sqlite://')
    try:
        with engine.begin() as conn:
            conn.execute(text('CREATE TABLE host_guilds (id INTEGER PRIMARY KEY)'))
            conn.execute(text('INSERT INTO host_guilds VALUES (9)'))
            conn.execute(text('''CREATE TABLE host_guild_memberships (
                id INTEGER PRIMARY KEY, guild_id INTEGER, host_account_id INTEGER, host_user_id INTEGER,
                mode TEXT, host_bps INTEGER, host_paypal TEXT, guild_paypal TEXT, contract_reference TEXT,
                started_at DATETIME, started_by TEXT, ended_at DATETIME, ended_by TEXT,
                CHECK ((mode = 'guild_collect' AND host_bps = 0 AND host_paypal IS NULL) OR
                       (mode = 'platform_split' AND host_bps BETWEEN 1 AND 9999 AND host_paypal IS NOT NULL)))'''))
            conn.execute(text('''CREATE UNIQUE INDEX uq_current_host_guild_membership
                ON host_guild_memberships(host_account_id) WHERE ended_at IS NULL'''))
            conn.execute(text("""INSERT INTO host_guild_memberships VALUES
                (7, 9, 1, 43, 'guild_collect', 0, NULL, 'guild@example.org', 'legacy',
                 '2026-04-01', 'ops', '2026-05-01', 'ops')"""))
            _upgrade_independent_guild_commission(conn)
            _upgrade_independent_guild_commission(conn)
            assert conn.execute(text('SELECT id, contract_reference, guild_commission_bps FROM host_guild_memberships')).one() == (7, 'legacy', None)
            conn.execute(text("""INSERT INTO host_guild_memberships VALUES
                (8, 9, 1, 43, 'platform_split', 10000, 1000, 'host@example.org', 'guild@example.org',
                 'new', '2026-05-01', 'ops', NULL, NULL)"""))
            with pytest.raises(IntegrityError):
                conn.execute(text('UPDATE host_guild_memberships SET guild_commission_bps = NULL WHERE id = 8'))
    finally:
        engine.dispose()



def test_empty_legacy_config_upgrades_to_60_percent_without_history():
    from app.database import _upgrade_host_shares

    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE host_settlement_config (id INT PRIMARY KEY, diamonds_per_usd INT, call_share_bps INT NOT NULL DEFAULT 5000, gift_share_bps INT NOT NULL DEFAULT 5000, net_revenue_bps INT NOT NULL DEFAULT 10000)'))
        db.execute(text('CREATE TABLE host_earnings (id INT PRIMARY KEY, usd_micros BIGINT)'))
        db.execute(text('INSERT INTO host_settlement_config VALUES (1, 1000, 5000, 5000, 10000)'))
        _upgrade_host_shares(db)
        assert db.execute(text('SELECT call_share_bps, gift_share_bps FROM host_settlement_config')).one() == (6000, 6000)


@pytest.mark.parametrize('linked', [False, True])
def test_recruitment_period_uses_70_percent_and_then_regular_share(monkeypatch, linked):
    from app.database import Base
    from app.host_settlement import record_earning
    from app.models import HostApplication, HostEarning, HostSettlementConfig, User

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            at = dt.datetime(2026, 6, 1)
            monkeypatch.setattr('app.host_settlement.utcnow', lambda: at)
            async with factory.begin() as db:
                db.add_all([
                    User(id=12, user_id=102, balance=0, is_anchor=True, is_real=True),
                    HostSettlementConfig(id=1, diamonds_per_usd=5000, call_share_bps=6000,
                                         gift_share_bps=6000, recruiting_call_share_bps=7000,
                                         recruiting_gift_share_bps=7000, net_revenue_bps=8500),
                    HostApplication(account_id=9 if linked else 12, user_id=99 if linked else 102,
                                    host_account_id=12 if linked else None, host_user_id=102 if linked else None,
                                    country='US', languages='English',
                                    status='active', paypal_email='host@example.org', updated_at=at,
                                    recruiting_started_at=at, recruiting_until=at + dt.timedelta(days=90)),
                ])
                if linked:
                    db.add(User(id=9, user_id=99))
                host = await db.get(User, 12)
                await record_earning(db, host, kind='gift', source_key='gift:recruiting',
                                     diamonds=2400, recognized=True)
                await db.flush()
                first = await db.scalar(select(HostEarning).where(HostEarning.source_key == 'gift:recruiting'))
                assert (first.diamonds_per_usd, first.net_revenue_bps, first.share_bps, first.usd_micros) == (5000, 8500, 7000, 285_600)
                app = await db.get(HostApplication, 9 if linked else 12)
                app.recruiting_until = at - dt.timedelta(seconds=1)
                await record_earning(db, host, kind='gift', source_key='gift:regular',
                                     diamonds=2400, recognized=True)
                await db.flush()
                second = await db.scalar(select(HostEarning).where(HostEarning.source_key == 'gift:regular'))
                assert first.usd_micros == 285_600  # Previously recognized earnings do not change.
                assert (second.diamonds_per_usd, second.net_revenue_bps, second.share_bps, second.usd_micros) == (5000, 8500, 6000, 244_800)
        finally:
            await engine.dispose()

    asyncio.run(run())
