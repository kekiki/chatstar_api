import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def environment(monkeypatch):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
                       **{key: 'test' for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID',
                                                  'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN')}}.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize('is_match,with_card,seconds,first_asset,first_amount', [
    (False, True, 60, 2, 1), (False, False, 60, 0, 600),
    (True, True, 20, 3, 1), (True, False, 20, 0, 400),
])
def test_first_and_later_debits(environment, tmp_path, monkeypatch, is_match, with_card,
                                seconds, first_asset, first_amount):
    from app.database import Base
    from app.models import Call, User, Transaction
    from app import realtime_billing as billing

    fixed_time = datetime(2026, 11, 25, 12)
    clock = SimpleNamespace(now=fixed_time)
    monkeypatch.setattr(billing, 'now', lambda: clock.now)

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "meter.sqlite"}')
        factory = async_sessionmaker(engine)
        meter = billing.RealtimeMeter(factory)
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add(User(user_id=1, balance=650 + (first_amount if not with_card else 0),
                            call_card_num=int(with_card), match_card_num=int(with_card)))
            await meter.reserve(SimpleNamespace(id='test', caller=1, callee=2, price=600, is_match=is_match))
            async with factory() as db:
                assert not (await db.scalars(select(Transaction))).all()
            first, dup = await asyncio.gather(meter.debit('test'), meter.debit('test'))
            assert first == dup
            opened = await meter.open('test')
            assert opened.used_card == with_card
            assert opened.paid_until == fixed_time + timedelta(seconds=seconds)
            clock.now += timedelta(seconds=seconds - 1)
            assert await meter.debit('test') == opened
            clock.now += timedelta(seconds=1)
            renewal, dup = await asyncio.gather(meter.debit('test'), meter.debit('test'))
            assert renewal == dup
            assert renewal.paid_until == clock.now + timedelta(seconds=60)
            clock.now += timedelta(seconds=60)
            assert await meter.debit('test') is None
            await meter.finish('test', clock.now)
            async with factory() as db:
                rows = (await db.scalars(select(Transaction).order_by(Transaction.id))).all()
                assert [(r.asset_type, r.amount) for r in rows] == [(first_asset, -first_amount), (0, -600)]
                call = await db.scalar(select(Call))
                assert call.is_ended and call.call_type == (5 if is_match else 4)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_gift_refreshes_wallet_after_concurrent_rtc_debit(environment, tmp_path):
    from fastapi import BackgroundTasks

    from app.database import Base
    from app.models import Gift, Transaction, User
    from app.realtime_billing import RealtimeMeter
    from app.routers.gifts import send_gift
    from app.schemas import SendGiftRequest

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "wallet.sqlite"}')
        factory = async_sessionmaker(engine, autoflush=False)
        meter = RealtimeMeter(factory)
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(user_id=1, balance=1000), User(user_id=2), Gift(id=1, gift_price=100)])
            await meter.reserve(SimpleNamespace(id='test', caller=1, callee=2, price=600, is_match=False))

            async with factory() as db:
                user = await db.scalar(select(User).where(User.user_id == 1))
                assert user.balance == 1000
                assert await meter.debit('test') is not None
                data = SendGiftRequest(user_id=2, gift_id=1)
                result = await send_gift(data, BackgroundTasks(), user, db)
                assert result['code'] == 200

            async with factory() as db:
                assert await db.scalar(select(User.balance).where(User.user_id == 1)) == 300
                assert list(await db.scalars(select(Transaction.amount).order_by(Transaction.id))) == [-600, -100]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_room_closes_while_billing_cancellation_and_settlement_wait(environment):
    from app.realtime_calls import RealtimeCalls

    async def run():
        closing = asyncio.Event()
        billing = asyncio.Event()
        rolled_back = asyncio.Event()
        settling = asyncio.Event()
        settled = asyncio.Event()

        async def _bill(*_):
            billing.set()
            try:
                await asyncio.Future()
            finally:
                await rolled_back.wait()

        async def finish(*_):
            settling.set()
            await settled.wait()

        async def delete_room(_):
            closing.set()

        meter = SimpleNamespace(reserve=AsyncMock(), finish=AsyncMock(side_effect=finish), room_closed=AsyncMock())
        config = SimpleNamespace(delete_room=AsyncMock(side_effect=delete_room))
        store = RealtimeCalls(AsyncMock(return_value=1), meter)
        store._bill = _bill
        invitation = await store.create(1, 2, '', '', 'a', config)
        call = store.calls[invitation['call_id']]
        store.accept(call, 2, 'b', config)
        try:
            async with asyncio.timeout(2):
                await billing.wait()
                store.end(call, 1, 'a', config)
                await closing.wait()
                assert not settling.is_set()
                rolled_back.set()
                await settling.wait()
                config.delete_room.assert_awaited_once_with(call.room)
                meter.room_closed.assert_not_awaited()
        finally:
            rolled_back.set()
            settled.set()
            while store.tasks:
                await asyncio.gather(*tuple(store.tasks), return_exceptions=True)
        meter.room_closed.assert_awaited_once_with(call.id)

    asyncio.run(run())


def test_rtc_restores_subscriptions_during_paid_period_without_recharging(environment, monkeypatch):
    from app import realtime_calls as service
    from app.realtime_billing import MeterUpdate

    monkeypatch.setattr(service, 'MEDIA_POLL_SECONDS', 0.01)

    async def run():
        clock = SimpleNamespace(now=datetime(2026, 11, 25, 12))
        monkeypatch.setattr(service, 'now', lambda: clock.now)
        restored = asyncio.Event()
        rejoined = asyncio.Event()
        peers = {str(user): {'permission': {'canSubscribe': False}, 'tracks': [
            {'source': 'CAMERA', 'sid': f'video-{user}'}, {'source': 'MICROPHONE', 'sid': f'audio-{user}'},
        ]} for user in (1, 2)}

        async def grant(_room, user, _peer):
            peers[str(user)]['permission']['canSubscribe'] = True
            if rejoined.is_set():
                restored.set()

        config = SimpleNamespace(participants=AsyncMock(return_value=peers),
                                 open_media=AsyncMock(side_effect=grant), delete_room=AsyncMock())
        deadline = clock.now + timedelta(seconds=60)
        meter = SimpleNamespace(reserve=AsyncMock(), finish=AsyncMock(), room_closed=AsyncMock(),
                                debit=AsyncMock(return_value=MeterUpdate(deadline, False, 0, False)),
                                open=AsyncMock(return_value=MeterUpdate(deadline, False, 0, True)))
        store = service.RealtimeCalls(AsyncMock(return_value=1), meter)
        invitation = await store.create(1, 2, '', '', 'a', config)
        call = store.calls[invitation['call_id']]
        store.accept(call, 2, 'b', config)
        try:
            async with asyncio.timeout(2):
                while call.payment is None:
                    await asyncio.sleep(0.001)
                rejoined.set()
                peers['2'] = peers['2'] | {'permission': {'canSubscribe': False}}
                await restored.wait()
                assert peers['2']['permission']['canSubscribe']
                assert config.open_media.await_args.args == (call.room, 2, peers['1'])
                assert config.open_media.await_count == 3
                meter.debit.assert_awaited_once_with(call.id)

                # An unsubscribed participant after the deadline must not trigger a new debit.
                clock.now = deadline
                peers['2']['permission']['canSubscribe'] = False
                await call.billing_task
                assert call.state == 'ended'
                meter.debit.assert_awaited_once_with(call.id)
        finally:
            store.end(call, 1, 'a', config)
            while store.tasks:
                await asyncio.gather(*tuple(store.tasks), return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['never_connected', 'grant_failed', 'connected'])
def test_media_gate_and_cleanup(environment, tmp_path, monkeypatch, outcome):
    from app.database import Base
    from app.models import Call, User, Transaction
    from app.realtime_billing import RealtimeMeter
    from app import realtime_calls as service

    if outcome == 'never_connected':
        monkeypatch.setattr(service, 'MEDIA_READY_SECONDS', 0.05)

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "rtc.sqlite"}')
        factory = async_sessionmaker(engine)
        meter = RealtimeMeter(factory)
        store = service.RealtimeCalls(AsyncMock(return_value=1), meter)
        pair = {str(user): {'permission': {}, 'tracks': [
            {'source': 'CAMERA', 'sid': f'video-{user}'},
            {'source': 'MICROPHONE', 'sid': f'audio-{user}'},
        ]} for user in (1, 2)}

        async def grant(_room, user, _peer):
            if outcome == 'grant_failed' and user == 2:
                raise RuntimeError('participant left')
            pair[str(user)]['permission']['canSubscribe'] = True

        config = SimpleNamespace(
            participants=AsyncMock(return_value={'1': pair['1']} if outcome == 'never_connected' else pair),
            open_media=AsyncMock(side_effect=grant), delete_room=AsyncMock(),
        )
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add(User(user_id=1, call_card_num=1))
            invitation = await store.create(1, 2, '', '', 'a', config, price=600)
            call = store.calls[invitation['call_id']]
            assert store.snapshot(call, 1, 'a')['state'] == 'ringing'
            store.accept(call, 2, 'b', config)
            assert not store.snapshot(call, 1, 'a')['media_open']
            async with asyncio.timeout(3):
                if outcome == 'connected':
                    while call.payment is None and call.state == 'accepted':
                        await asyncio.sleep(.01)
                    assert store.snapshot(call, 1, 'a')['payment']['used_card']
                    assert 'payment' not in store.snapshot(call, 2, 'b')
                    store.end(call, 1, 'a', config)
                else:
                    assert call.billing_task is not None
                    await call.billing_task
                    assert call.state == 'media_failed'
                while store.tasks:
                    await asyncio.gather(*tuple(store.tasks), return_exceptions=True)
            async with factory() as db:
                assert (await db.scalar(select(User))).call_card_num == int(outcome != 'connected')
                rows = (await db.scalars(select(Transaction).order_by(Transaction.id))).all()
                amounts = {'never_connected': [], 'grant_failed': [-1, 1], 'connected': [-1]}
                assert [row.amount for row in rows] == amounts[outcome]
                assert (await db.scalar(select(Call)) is not None) == (outcome == 'connected')
            config.delete_room.assert_awaited_once_with(call.room)
        finally:
            await engine.dispose()

    asyncio.run(run())
