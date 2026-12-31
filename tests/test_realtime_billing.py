import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def environment(monkeypatch):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
                       **{key: 'test' for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID',
                                                  'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN')}}.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(('seconds', 'expected'), [
    (0, 0), (9, 0), (10, 600), (19, 600), (20, 1200), (59, 3000), (60, 3600),
])
def test_host_income_rounds_down_to_ten_seconds(environment, seconds, expected):
    from app.call_fees import prorated_income

    assert prorated_income(3600, seconds) == expected


def test_realtime_host_current_income_is_cumulative_and_ten_second_rounded(environment, monkeypatch):
    from app import realtime_billing as billing

    fixed_time = datetime(2026, 11, 25, 12)
    clock = SimpleNamespace(now=fixed_time)
    monkeypatch.setattr(billing, 'now', lambda: clock.now)

    payment = billing.MeterUpdate(
        fixed_time + timedelta(seconds=60), False, 0, True, applied_period=1,
    )
    clock.now += timedelta(seconds=9)
    assert payment.host_current_income(3600, False) == 0
    clock.now += timedelta(seconds=1)
    assert payment.host_current_income(3600, False) == 600
    clock.now += timedelta(seconds=50)
    assert payment.host_current_income(3600, False) == 3600

    card = billing.MeterUpdate(
        fixed_time + timedelta(seconds=60), True, 60, True,
        host_free_call_card=True, applied_period=1,
    )
    clock.now = fixed_time + timedelta(seconds=30)
    assert card.host_current_income(3600, False) == 0

    pending = billing.MeterUpdate(
        fixed_time + timedelta(seconds=60), False, 0, True, applied_period=0,
    )
    assert pending.host_current_income(3600, False) == 0


@pytest.mark.parametrize('applied_period,elapsed,expected', [(1, 0, 1200), (2, 10, 1800)])
def test_realtime_income_keeps_only_twenty_seconds_of_match_card_after_renewal(
    environment, monkeypatch, applied_period, elapsed, expected,
):
    from app import realtime_billing as billing

    renewed_at = datetime(2026, 11, 25, 12)
    monkeypatch.setattr(billing, 'now', lambda: renewed_at + timedelta(seconds=elapsed))
    payment = billing.MeterUpdate(renewed_at + timedelta(seconds=60), True, 20, True,
                                  period=2, card_income_enabled=True, applied_period=applied_period)
    assert payment.host_current_income(3600, True) == expected


def test_partial_realtime_host_income_does_not_change_user_debit(environment, tmp_path, monkeypatch):
    from app.database import Base
    from app.models import Transaction, User
    from app import realtime_billing as billing

    fixed_time = datetime(2026, 11, 25, 12)
    clock = SimpleNamespace(now=fixed_time)
    monkeypatch.setattr(billing, 'now', lambda: clock.now)

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "partial.sqlite"}')
        factory = async_sessionmaker(engine)
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(user_id=1, balance=1000), User(user_id=2, is_anchor=True)])

            meter = billing.RealtimeMeter(factory)
            await meter.reserve(SimpleNamespace(id='partial', caller=2, callee=1, payer_id=1,
                                               price=600, is_match=False))
            opened = await meter.open('partial')
            assert opened and await meter.acknowledge('partial', opened.period)
            clock.now += timedelta(seconds=10)
            await meter.finish('partial', clock.now, reason='manual', ended_by='user')

            async with factory() as db:
                assert (await db.scalar(select(User.balance).where(User.user_id == 1))) == 400
                assert (await db.scalar(select(User.balance).where(User.user_id == 2))) == 100
                rows = list(await db.scalars(select(Transaction).order_by(Transaction.id)))
                assert [(row.user_id, row.amount) for row in rows] == [(1, -600), (2, 600), (2, -500)]
        finally:
            await engine.dispose()

    asyncio.run(run())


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
                db.add(User(user_id=2, is_anchor=True))
            await meter.reserve(SimpleNamespace(id='test', caller=2, callee=1, payer_id=1, price=600, is_match=is_match))
            async with factory() as db:
                assert not (await db.scalars(select(Transaction))).all()
            assert await meter.debit('test') is None
            opened, dup = await asyncio.gather(meter.open('test'), meter.open('test'))
            assert opened == dup
            async with factory() as db:
                assert await db.scalar(select(User.balance).where(User.user_id == 2)) == (0 if is_match else 600)
            assert opened.used_card == with_card
            assert opened.paid_until == fixed_time + timedelta(seconds=seconds)
            assert await meter.acknowledge('test', opened.period)
            clock.now += timedelta(seconds=seconds - 1)
            assert await meter.debit('test') == opened
            clock.now += timedelta(seconds=1)
            renewal, dup = await asyncio.gather(meter.debit('test'), meter.debit('test'))
            assert renewal == dup
            assert renewal.paid_until == clock.now + timedelta(seconds=60)
            assert renewal.period == 2
            assert not await meter.acknowledge('test', opened.period)
            assert await meter.acknowledge('test', renewal.period)
            clock.now += timedelta(seconds=60)
            assert await meter.debit('test') is None
            await meter.finish('test', clock.now)
            async with factory() as db:
                rows = (await db.scalars(select(Transaction).order_by(Transaction.id))).all()
                assert [(r.asset_type, r.amount) for r in rows if r.user_id == 1] == [(first_asset, -first_amount), (0, -600)]
                assert [r.amount for r in rows if r.user_id == 2] == ([600] if is_match else [600, 600])
                assert await db.scalar(select(User.balance).where(User.user_id == 2)) == (600 if is_match else 1200)
                call = await db.scalar(select(Call))
                assert (call.user_id, call.anchor_id) == (1, 2)
                assert call.is_ended and call.call_type == (5 if is_match else 4)
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize('managed,match,caller,with_card,card_notice,match_notice', [
    (True, False, 2, True, False, False),
    (False, False, 2, True, False, False),
    (True, False, 1, False, False, False),
    (True, True, 1, True, False, False),
    (True, True, 1, False, False, True),
    (False, True, 1, True, False, True),
    (False, True, 1, False, False, True),
    # A host using match to pick a recipient still has direct-call billing.
    (True, False, 2, False, False, False),
])
def test_first_segment_notices_use_committed_billing_and_are_host_only(
    environment, monkeypatch, managed, match, caller, with_card, card_notice, match_notice,
):
    from app.database import Base
    from app.models import HostApplication, HostEarning, HostSettlementConfig, User
    from app import realtime_billing as billing
    from app.realtime_calls import RealtimeCall, RealtimeCalls

    notice_keys = {'host_free_call_card', 'host_free_match_seconds'}
    fixed_time = datetime(2026, 11, 25, 12)
    clock = SimpleNamespace(now=fixed_time)
    monkeypatch.setattr(billing, 'now', lambda: clock.now)

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        factory = async_sessionmaker(engine)
        meter = billing.RealtimeMeter(factory)
        calls = RealtimeCalls(meter=meter)
        call = RealtimeCall('test', caller, 3 - caller, '', '', {2: 'host', 1: 'payer'}, 0,
                            state='accepted', price=600, is_match=match, payer_id=1)
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(id=1, user_id=1, balance=1200, call_card_num=int(with_card),
                                 match_card_num=int(with_card)),
                            User(id=2, user_id=2, is_anchor=True, is_real=True)])
                if managed:
                    db.add_all([HostApplication(account_id=2, user_id=2, status='active', country='US',
                                                languages='English', updated_at=fixed_time),
                                HostSettlementConfig(id=1, diamonds_per_usd=1200)])
            await meter.reserve(call)
            assert notice_keys.isdisjoint(calls.snapshot(call, 2, 'host'))
            call.payment = await meter.open(call.id)
            payer = calls.snapshot(call, 1, 'payer')
            host = calls.snapshot(call, 2, 'host')
            assert payer['payment']['used_card'] is with_card
            assert notice_keys.isdisjoint(payer) and 'payment' not in host
            assert host.get('host_free_call_card', False) is card_notice
            if match_notice:
                assert host['host_free_match_seconds'] == payer['payment']['free_seconds'] == 20
                async with factory() as db:
                    payer_wallet = await db.get(User, 1)
                    assert payer_wallet.call_card_num == int(with_card)
                    assert payer_wallet.match_card_num == 0
                    assert payer_wallet.balance == (1200 if with_card else 800)
                    assert (await db.get(User, 2)).balance == 0
                    assert await db.scalar(select(HostEarning)) is None
            else:
                assert 'host_free_match_seconds' not in host
            assert notice_keys.isdisjoint(calls.snapshot(call, 2, 'other-device'))
            if card_notice:
                async with factory() as db:
                    assert await db.scalar(select(User.call_card_num).where(User.id == 1)) == 0
                    assert await db.scalar(select(HostEarning)) is None
            assert await meter.acknowledge(call.id, call.payment.period)
            clock.now = call.payment.paid_until
            call.payment = await meter.debit(call.id)
            assert call.payment.period == 2
            assert notice_keys.isdisjoint(calls.snapshot(call, 2, 'host'))
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize('match,with_card,supported,acknowledged,elapsed,earned_diamonds', [
    (True, True, True, True, 10, 600),
    (True, True, False, True, 20, 1200),
    (True, False, False, True, 10, None),
    (False, True, True, True, 10, 600),
    (False, True, False, True, 60, 3600),
    (False, True, False, True, 9, None),
    (False, True, False, False, 10, None),
])
def test_user_initiated_card_income_is_independent_of_client_capability(
    environment, monkeypatch, match, with_card, supported, acknowledged, elapsed, earned_diamonds,
):
    from app import realtime_billing as billing, realtime_calls as service
    from app.database import Base
    from app.models import HostApplication, HostEarning, HostIncomeFxSnapshot, HostSettlementConfig, RealtimeBilling, User

    clock = SimpleNamespace(now=datetime(2026, 11, 25, 12))
    monkeypatch.setattr(billing, 'now', lambda: clock.now)
    monkeypatch.setattr(service, 'now', lambda: clock.now)

    quote_time = datetime.now(timezone.utc)
    quoted_at = quote_time.isoformat()
    monkeypatch.delenv('HOST_INCOME_FX_JSON', raising=False)

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        factory = async_sessionmaker(engine)
        calls = service.RealtimeCalls(AsyncMock(return_value=1), billing.RealtimeMeter(factory))
        pair = {str(user): {'sid': f'participant-{user}', 'identity': str(user),
                           'permission': {'canSubscribe': True}, 'tracks': [
            {'source': 'CAMERA', 'sid': f'video-{user}'},
            {'source': 'MICROPHONE', 'sid': f'audio-{user}'},
        ]} for user in (1, 2)}
        config = SimpleNamespace(permission_first=False, subscribe_on_accept=True,
                                 participants=AsyncMock(return_value=pair), delete_room=AsyncMock())
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(id=1, user_id=1, balance=5000, call_card_num=int(with_card and not match),
                                 match_card_num=int(with_card and match)),
                            User(id=2, user_id=2, is_anchor=True, is_real=True),
                            HostApplication(account_id=2, user_id=2, status='active', country='PH',
                                            languages='English', updated_at=clock.now),
                            HostSettlementConfig(id=1, diamonds_per_usd=5000, net_revenue_bps=8500),
                            HostIncomeFxSnapshot(id=1, refreshed_at=quote_time.replace(tzinfo=None),
                                                 quotes={'PHP': {'as_of': quoted_at, 'rate': '50'}})])
            invitation = await calls.create(1, 2, '', '', 'payer', config, payer_id=1, price=3600,
                                            is_match=match, caller_media_receipt=True)
            call = calls.calls[invitation['call_id']]
            try:
                calls.accept(call, 2, 'host', config, callee_media_receipt=True, card_income_supported=supported)
                for user, device, peer in ((1, 'payer', 2), (2, 'host', 1)):
                    assert calls.confirm_media(call, user, device, service.MediaReceipt(
                        f'participant-{user}', f'participant-{peer}', f'video-{peer}', f'audio-{peer}'))
                async with asyncio.timeout(2):
                    await call.media_setup_resolved.wait()
                payer = calls.snapshot(call, 1, 'payer')['payment']
                assert (payer['used_card'], payer['free_seconds']) == (with_card, 20 if match else 60)
                host = calls.snapshot(call, 2, 'host')
                notice = 'host_free_match_seconds' if match else 'host_free_call_card'
                assert (notice in host) == (match and not with_card)
                assert host['host_current_income'] == 0
                assert host['host_current_income_money']['usd_micros'] == 0
                assert 'host_current_income_money' not in calls.snapshot(call, 1, 'payer')
                async with factory.begin() as db:
                    fx = await db.get(HostIncomeFxSnapshot, 1)
                    fx.quotes = {'PHP': {'as_of': quoted_at, 'rate': '60'}}
                # An open call keeps its first quote after the snapshot changes.
                if acknowledged:
                    assert await calls.acknowledge_payment(call, 1, 'payer', 1)
                clock.now += timedelta(seconds=elapsed)
                host = calls.snapshot(call, 2, 'host')
                assert host['host_current_income'] == (earned_diamonds or 0)
                micros = (earned_diamonds or 0) * 102
                assert host['host_current_income_money'] == {
                    'usd_micros': micros, 'local_minor': (micros + 100) // 200,
                    'fx': {'currency': 'PHP', 'fraction_digits': 2, 'updated_at': quoted_at},
                }
            finally:
                calls.end(call, 1, 'payer', config)
                await asyncio.gather(*tuple(calls.tasks), return_exceptions=True)

            async with factory() as db:
                row = await db.get(RealtimeBilling, call.id)
                assert row.card_income_enabled is with_card
                payer = await db.get(User, 1)
                assert payer.balance == (5000 if with_card else 4600)
                assert payer.call_card_num == int(with_card and not match and not acknowledged)
                assert payer.match_card_num == int(with_card and match and not acknowledged)
                earning = await db.scalar(select(HostEarning))
                assert (earning.diamonds if earning else None) == earned_diamonds
                if earning:
                    assert earning.recognized_at is not None
                    assert (earning.diamonds_per_usd, earning.net_revenue_bps, earning.share_bps) == (5000, 8500, 6000)
                    assert earning.usd_micros == earned_diamonds * 102
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize('caller_id,is_match,expected_progress', [
    (1, False, [(1, 20)]),
    (2, False, []),
    (1, True, [(2, 1)]),
])
def test_call_task_progress_requires_the_payer_to_initiate_a_direct_call(
    environment, monkeypatch, caller_id, is_match, expected_progress,
):
    from app import realtime_billing as billing
    from app.database import Base
    from app.models import Task, TaskRecord, User
    from app.models.task import CATEGORY_DAILY, TYPE_ACTIVE_CALL, TYPE_MATCH_TIMES

    started = datetime(2026, 11, 25, 12)
    monkeypatch.setattr(billing, 'now', lambda: started)

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine)
            async with factory.begin() as db:
                db.add_all([
                    User(user_id=1, balance=600, is_anchor=False),
                    User(user_id=2, is_anchor=True),
                    Task(id=1, category=CATEGORY_DAILY, type=TYPE_ACTIVE_CALL, num=20),
                    Task(id=2, category=CATEGORY_DAILY, type=TYPE_MATCH_TIMES, num=1),
                ])

            meter = billing.RealtimeMeter(factory)
            call = SimpleNamespace(id='test', caller=caller_id, callee=3 - caller_id,
                                   payer_id=1, price=600, is_match=is_match)
            await meter.reserve(call)
            payment = await meter.open(call.id)
            assert payment is not None
            assert await meter.acknowledge(call.id, payment.period)
            await meter.finish(call.id, started + timedelta(seconds=20))

            async with factory() as db:
                result = await db.execute(select(TaskRecord.user_id, TaskRecord.task_id, TaskRecord.progress))
                assert result.all() == [(1, task_id, progress) for task_id, progress in expected_progress]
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
                db.add_all([User(user_id=1, balance=1000), User(user_id=2, is_anchor=True), Gift(id=1, gift_price=100)])
            await meter.reserve(SimpleNamespace(id='test', caller=1, callee=2, payer_id=1, price=600, is_match=False))

            async with factory() as db:
                user = await db.scalar(select(User).where(User.user_id == 1))
                assert user.balance == 1000
                assert await meter.open('test') is not None
                data = SendGiftRequest(user_id=2, gift_id=1)
                result = await send_gift(data, BackgroundTasks(), user, db)
                assert result['code'] == 200

            async with factory() as db:
                assert await db.scalar(select(User.balance).where(User.user_id == 1)) == 300
                assert list(await db.scalars(select(Transaction.amount).where(Transaction.user_id == 1).order_by(Transaction.id))) == [-600, -100]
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

        async def finish(*_, **__):
            settling.set()
            await settled.wait()

        async def delete_room(_):
            closing.set()

        meter = SimpleNamespace(reserve=AsyncMock(), finish=AsyncMock(side_effect=finish), room_closed=AsyncMock())
        config = SimpleNamespace(delete_room=AsyncMock(side_effect=delete_room))
        store = RealtimeCalls(AsyncMock(return_value=1), meter)
        store._bill = _bill
        invitation = await store.create(1, 2, '', '', 'a', config, payer_id=1)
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


@pytest.mark.parametrize('subscribe_field', ['canSubscribe', 'can_subscribe'])
@pytest.mark.parametrize('renewal_media', [
    'unsubscribed', 'missing_tracks', 'camera_muted', 'missing_participant',
    'participant_recovers', 'subscription_recovers', 'tracks_republished',
    'transient_service_error', 'persistent_service_error', 'stalled_service', 'hangup_during_recheck',
])
def test_rtc_restores_subscriptions_during_paid_period_without_recharging(
        environment, monkeypatch, caplog, subscribe_field, renewal_media):
    from app import realtime_calls as service
    from app.realtime_billing import MeterUpdate

    monkeypatch.setattr(service, 'MEDIA_POLL_SECONDS', 0.01)
    monkeypatch.setattr(service, 'RENEWAL_RECOVERY_SECONDS', 0.15)
    monkeypatch.setattr(service, 'RENEWAL_RECHECK_SECONDS', 0.01)
    caplog.set_level(logging.INFO, logger=service.__name__)

    async def run():
        clock = SimpleNamespace(now=datetime(2026, 11, 25, 12))
        monkeypatch.setattr(service, 'now', lambda: clock.now)
        restored = asyncio.Event()
        rejoined = asyncio.Event()
        peers = {str(user): {'permission': {subscribe_field: False}, 'tracks': [
            {'source': 'CAMERA', 'sid': f'video-{user}'}, {'source': 'MICROPHONE', 'sid': f'audio-{user}'},
        ]} for user in (1, 2)}

        async def grant(_room, user, _peer):
            peers[str(user)]['permission'][subscribe_field] = True
            if rejoined.is_set():
                restored.set()

        config = SimpleNamespace(permission_first=False, participants=AsyncMock(return_value=peers),
                                 open_media=AsyncMock(side_effect=grant), delete_room=AsyncMock())
        deadline = clock.now + timedelta(seconds=60)
        meter = SimpleNamespace(reserve=AsyncMock(), finish=AsyncMock(), room_closed=AsyncMock(),
                                debit=AsyncMock(return_value=MeterUpdate(
                                    deadline + timedelta(seconds=60), False, 0, False, period=2)),
                                open=AsyncMock(return_value=MeterUpdate(deadline, False, 0, True)),
                                acknowledge=AsyncMock(return_value=True))
        store = service.RealtimeCalls(AsyncMock(return_value=1), meter)
        invitation = await store.create(1, 2, '', '', 'a', config, payer_id=1)
        call = store.calls[invitation['call_id']]
        store.accept(call, 2, 'b', config)
        try:
            async with asyncio.timeout(2):
                while not call.verifying_media:
                    await asyncio.sleep(0.001)
                store.confirm_media(call, 1, 'a')
                store.confirm_media(call, 2, 'b')
                while call.payment is None:
                    await asyncio.sleep(0.001)
                assert await store.acknowledge_payment(call, 1, 'a', call.payment.period)
                rejoined.set()
                peers['2'] = peers['2'] | {'permission': {subscribe_field: False}}
                await restored.wait()
                assert peers['2']['permission'][subscribe_field]
                assert config.open_media.await_args.args == (call.room, 2, peers['1'])
                assert config.open_media.await_count == 3
                meter.debit.assert_not_awaited()

                clock.now = deadline
                config.participants.reset_mock()
                if renewal_media in ('participant_recovers', 'subscription_recovers', 'tracks_republished'):
                    first_pair = dict(peers)
                    if renewal_media == 'participant_recovers':
                        first_pair.pop('2')
                    elif renewal_media == 'subscription_recovers':
                        peers['2']['permission'][subscribe_field] = False
                    else:
                        first_pair['2'] = {**peers['2'], 'tracks': []}

                    async def read_snapshot(_room):
                        if config.participants.await_count <= 2:
                            meter.debit.assert_not_awaited()
                        return first_pair if config.participants.await_count == 1 else peers

                    config.participants.side_effect = read_snapshot
                    while call.payment.period == 1:
                        await asyncio.sleep(0.001)
                    meter.debit.assert_awaited_once_with(call.id)
                    assert config.participants.await_count >= 2
                    assert config.open_media.await_count == (4 if renewal_media == 'subscription_recovers' else 3)
                    event, = [r.event_fields for r in caplog.records
                              if r.getMessage() == 'realtime_call.renewal_check']
                    assert event['outcome'] == 'recovered' and event['attempt_count'] == 2
                    return
                if renewal_media == 'transient_service_error':
                    monkeypatch.setattr(service, 'PARTICIPANT_RETRY_DELAYS', (0,))
                    config.participants.side_effect = [httpx.ConnectTimeout('temporary'), peers]
                    while call.payment.period == 1:
                        await asyncio.sleep(0.001)
                    meter.debit.assert_awaited_once_with(call.id)
                    assert config.participants.await_count >= 2
                    assert call.state == 'accepted'
                    return
                if renewal_media == 'persistent_service_error':
                    monkeypatch.setattr(service, 'PARTICIPANT_RETRY_DELAYS', (0,))
                    config.participants.side_effect = httpx.ConnectTimeout('unavailable')
                    await call.billing_task
                    assert call.state == 'media_failed'
                    assert call.audit_reason == 'renewal_livekit_unavailable'
                    assert meter.debit.await_count == 0
                    return
                if renewal_media in ('stalled_service', 'hangup_during_recheck'):
                    checking = asyncio.Event()

                    async def stall(_room):
                        checking.set()
                        await asyncio.Future()

                    config.participants.side_effect = stall
                    await checking.wait()
                    assert call.state == 'accepted'
                    if renewal_media == 'hangup_during_recheck':
                        store.end(call, 1, 'a', config, end_reason='manual')
                        await asyncio.gather(call.billing_task, return_exceptions=True)
                        assert call.audit_reason == 'user_manual'
                    else:
                        await call.billing_task
                        assert call.audit_reason == 'renewal_livekit_unavailable'
                    meter.debit.assert_not_awaited()
                    return
                if renewal_media == 'camera_muted':
                    peers['2']['tracks'][0]['muted'] = True
                    while call.payment.period == 1:
                        await asyncio.sleep(0.001)
                    meter.debit.assert_awaited_once_with(call.id)
                    assert call.state == 'accepted'
                    return
                if renewal_media == 'unsubscribed':
                    peers['2']['permission'][subscribe_field] = False
                    config.open_media.side_effect = RuntimeError('permission unavailable')
                    reason = 'renewal_subscription_missing'
                elif renewal_media == 'missing_participant':
                    peers.pop('2')
                    reason = 'participant_left'
                else:
                    peers['2']['tracks'] = []
                    reason = 'renewal_tracks_missing'
                await call.billing_task
                assert call.state == ('ended' if reason == 'participant_left' else 'media_failed')
                assert call.audit_reason == reason
                assert config.participants.await_count >= 2
                event, = [r.event_fields for r in caplog.records
                          if r.getMessage() == 'realtime_call.renewal_check']
                assert event['reason'] == reason and event['billing_period'] == 1
                meter.debit.assert_not_awaited()
        finally:
            store.end(call, 1, 'a', config)
            while store.tasks:
                await asyncio.gather(*tuple(store.tasks), return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('outcome', [
    'never_connected', 'room_service_timeout', 'callee_ended_during_setup', 'grant_failed',
    'one_receiver', 'no_ack', 'connected',
    'permission_revoked', 'subscription_retry_and_repair', 'auto_subscribed', 'explicit_fallback',
    'direct_receipts', 'direct_repair', 'stale_direct_receipt', 'replaced_direct_participant',
    'direct_one_receiver', 'replaced_legacy_track', 'direct_retry_identity', 'direct_stale_snapshot',
])
def test_media_gate_and_cleanup(environment, tmp_path, monkeypatch, caplog, outcome):
    from app.database import Base
    from app.models import Call, CallAudit, User, Transaction
    from app.realtime_billing import RealtimeMeter
    from app import realtime_calls as service

    if outcome in ('never_connected', 'room_service_timeout'):
        monkeypatch.setattr(service, 'MEDIA_READY_SECONDS', 0.1)
    if outcome == 'one_receiver':
        monkeypatch.setattr(service, 'MEDIA_CONFIRM_SECONDS', 0.1)
    if outcome == 'no_ack':
        monkeypatch.setattr(service, 'PAYMENT_ACK_SECONDS', 0.1)
    if outcome == 'subscription_retry_and_repair':
        monkeypatch.setattr(service, 'MEDIA_REPAIR_DELAY_SECONDS', 0.1)
    if outcome == 'explicit_fallback':
        monkeypatch.setattr(service, 'MEDIA_AUTO_SUBSCRIBE_GRACE_SECONDS', 0.1)
    monkeypatch.setattr(service, 'MEDIA_SETUP_POLL_SECONDS', 0.01)
    monkeypatch.setattr(service, 'MEDIA_DIRECT_REPAIR_DELAYS', () if outcome == 'direct_stale_snapshot' else (0.1,))
    if outcome == 'direct_one_receiver':
        monkeypatch.setattr(service, 'MEDIA_ACCEPT_TO_CONFIRM_SECONDS', 0.2)

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "rtc.sqlite"}')
        factory = async_sessionmaker(engine)
        meter = RealtimeMeter(factory)
        store = service.RealtimeCalls(AsyncMock(return_value=1), meter)
        direct = outcome.startswith('direct_') or outcome in ('stale_direct_receipt', 'replaced_direct_participant')
        pair = {str(user): {'sid': f'participant-{user}', 'identity': str(user),
                           'permission': {'canSubscribe': direct}, 'tracks': [
            {'source': 'CAMERA', 'sid': f'video-{user}'},
            {'source': 'MICROPHONE', 'sid': f'audio-{user}'},
        ]} for user in (1, 2)}

        if outcome == 'direct_retry_identity':
            # Attempt one arrived late, after the new identity has published.
            loser = {'identity': '2', 'sid': 'abandoned', 'permission': {'canSubscribe': True}, 'tracks': []}
            pair['2-retry'] = pair['2'] | {'identity': '2-retry'}
            pair['2'] = loser

        grants = {1: 0, 2: 0}
        repaired = asyncio.Event()
        sampled_missing_camera = asyncio.Event()
        sampled_stale_pair = asyncio.Event()
        return_stale_pair = asyncio.Event()

        async def grant(_room, user, _peer):
            grants[user] += 1
            if outcome == 'grant_failed' and user == 2:
                raise RuntimeError('participant left')
            if outcome == 'subscription_retry_and_repair' and user == 2:
                if grants[user] == 1:
                    raise httpx.ReadTimeout('transient RoomService issue')
                if grants[user] == 3:
                    repaired.set()
            pair[str(user)]['permission']['canSubscribe'] = True

        times_called = 0

        async def participants(_room):
            nonlocal times_called
            times_called += 1
            if outcome == 'never_connected':
                return {'1': pair['1']}
            if outcome == 'room_service_timeout':
                raise httpx.ReadTimeout('RoomService unavailable throughout setup')
            if outcome == 'direct_stale_snapshot' and times_called == 1:
                # The caller sees the callee's tracks, but the caller's audio
                # is not yet in the sample taken before the callee's receipt.
                stale_pair = pair | {'1': pair['1'] | {'tracks': pair['1']['tracks'][:1]}}
                sampled_stale_pair.set()
                await return_stale_pair.wait()
                return stale_pair
            if outcome == 'callee_ended_during_setup':
                sampled_missing_camera.set()
                return {**pair, '2': {'tracks': [{'source': 2}]}}
            if outcome == 'connected' and times_called in (1, 3, 5):
                raise httpx.ReadTimeout('Transient RoomService timeout')
            return pair

        async def grant_only(room, user):
            await grant(room, user, None)

        async def subscribe(_room, _user, _peer):
            repaired.set()
            # Media receipt can complete before the fallback RPC responds.
            await asyncio.Future()

        permission_first = outcome in ('auto_subscribed', 'explicit_fallback')
        config = SimpleNamespace(
            permission_first=permission_first, subscribe_on_accept=direct,
            participants=AsyncMock(side_effect=participants),
            open_media=AsyncMock(side_effect=grant), delete_room=AsyncMock(),
            grant_subscription=AsyncMock(side_effect=grant_only),
            subscribe_to_peer=AsyncMock(side_effect=subscribe),
        )
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(user_id=1, call_card_num=1), User(user_id=2, is_anchor=True)])
            invitation = await store.create(1, 2, '', '', 'a', config, payer_id=1, price=600,
                                            caller_media_receipt=direct)
            call = store.calls[invitation['call_id']]
            assert store.snapshot(call, 1, 'a')['state'] == 'ringing'
            store.accept(call, 2, 'b', config, callee_media_receipt=direct)
            assert not store.snapshot(call, 1, 'a')['media_open']
            async with asyncio.timeout(3):
                if outcome == 'callee_ended_during_setup':
                    await sampled_missing_camera.wait()
                    store.end(call, 2, 'b', config, end_reason='manual')
                    config.open_media.assert_not_awaited()
                elif outcome not in ('never_connected', 'room_service_timeout', 'grant_failed'):
                    while not call.verifying_media:
                        await asyncio.sleep(.001)
                    assert store.snapshot(call, 1, 'a')['media_verifying']
                    assert config.participants.await_count == (0 if direct else 2 if outcome == 'connected' else 1)
                    caller_receipt = service.MediaReceipt('participant-1', 'participant-2', 'video-2', 'audio-2')
                    callee_receipt = service.MediaReceipt('participant-2', 'participant-1', 'video-1', 'audio-1')
                    store.confirm_media(call, 1, 'a', caller_receipt)
                    store.confirm_media(call, 2, 'wrong_device', callee_receipt)
                    if outcome == 'direct_receipts':
                        async with asyncio.timeout(1):
                            while config.participants.await_count == 0:
                                await asyncio.sleep(.001)
                    if outcome == 'direct_stale_snapshot':
                        await sampled_stale_pair.wait()
                    assert call.media_receivers == {1}
                    async with factory() as db:
                        assert await db.scalar(select(Transaction)) is None
                    if outcome == 'permission_revoked':
                        pair['2']['permission']['canSubscribe'] = False
                    if outcome == 'subscription_retry_and_repair':
                        await repaired.wait()
                        assert grants == {1: 1, 2: 3}
                    if outcome in ('explicit_fallback', 'direct_repair'):
                        await repaired.wait()
                        target = '2' if direct else 2
                        config.subscribe_to_peer.assert_awaited_once_with(call.room, target, pair['1'])
                    if outcome in ('stale_direct_receipt', 'replaced_legacy_track'):
                        pair['2']['tracks'][0]['sid'] = 'replacement-camera'
                    if outcome == 'replaced_direct_participant':
                        pair['2']['sid'] = 'replacement-participant'
                    if outcome not in ('one_receiver', 'direct_one_receiver'):
                        store.confirm_media(call, 2, 'b', callee_receipt)
                    if outcome == 'direct_stale_snapshot':
                        return_stale_pair.set()
                success = permission_first or outcome in (
                    'connected', 'subscription_retry_and_repair', 'direct_receipts', 'direct_repair', 'direct_retry_identity',
                    'direct_stale_snapshot',
                )
                if success:
                    while call.payment is None and call.state == 'accepted':
                        await asyncio.sleep(.01)
                    assert store.snapshot(call, 1, 'a')['payment']['used_card']
                    assert 'payment' not in store.snapshot(call, 2, 'b')
                    assert not await store.acknowledge_payment(call, 2, 'b', 1)
                    assert not await store.acknowledge_payment(call, 1, 'wrong_device', 1)
                    assert await store.acknowledge_payment(call, 1, 'a', 1)
                    assert await store.acknowledge_payment(call, 1, 'a', 1)
                    # Wait for the billing task to observe the ack and enter the paid loop.
                    while config.participants.await_count < (5 if outcome == 'connected' else
                                                             2 if outcome in ('direct_receipts', 'direct_retry_identity') else 3):
                        await asyncio.sleep(.001)
                    if permission_first:
                        config.open_media.assert_not_awaited()
                        assert grants == {1: 1, 2: 1}
                    if direct:
                        config.open_media.assert_not_awaited()
                        config.grant_subscription.assert_not_awaited()
                    if outcome in ('auto_subscribed', 'direct_receipts'):
                        config.subscribe_to_peer.assert_not_awaited()
                    store.end(call, 1, 'a', config, end_reason='manual')
                elif outcome != 'callee_ended_during_setup':
                    assert call.billing_task is not None
                    await call.billing_task
                    assert call.state == 'media_failed'
                while store.tasks:
                    await asyncio.gather(*tuple(store.tasks), return_exceptions=True)
            async with factory() as db:
                assert (await db.scalar(select(User).where(User.user_id == 1))).call_card_num == int(not success)
                rows = (await db.scalars(select(Transaction).order_by(Transaction.id))).all()
                amounts = {'never_connected': [], 'room_service_timeout': [], 'grant_failed': [],
                           'callee_ended_during_setup': [],
                           'one_receiver': [], 'no_ack': [-1, 600, 1, -600],
                           # The call is ended immediately after media setup. The user still
                           # pays the original card/diamond segment, but the host income is
                           # reversed because less than ten seconds were actually spoken.
                           'connected': [-1, 600, -600],
                           'permission_revoked': [], 'subscription_retry_and_repair': [-1, 600, -600],
                           'auto_subscribed': [-1, 600, -600], 'explicit_fallback': [-1, 600, -600],
                           'direct_receipts': [-1, 600, -600], 'direct_repair': [-1, 600, -600],
                           'stale_direct_receipt': [], 'replaced_direct_participant': [],
                           'direct_one_receiver': [], 'replaced_legacy_track': [],
                           'direct_retry_identity': [-1, 600, -600],
                           'direct_stale_snapshot': [-1, 600, -600]}
                assert [row.amount for row in rows] == amounts[outcome]
                assert (await db.scalar(select(Call)) is not None) == success
                audit = await db.scalar(select(CallAudit))
                assert (audit.user_id, audit.anchor_id, audit.call_type, audit.dialed_by) == (1, 2, 'real', 'user')
                assert audit.ended_at >= audit.dialed_at
                assert (audit.call_id is not None) == success
                if success:
                    assert (audit.ended_by, audit.end_reason) == ('user', 'user_manual')
                elif outcome == 'callee_ended_during_setup':
                    assert (audit.ended_by, audit.end_reason, audit.duration_seconds) == ('anchor', 'anchor_manual', 0)
                else:
                    assert audit.ended_by is None and audit.duration_seconds == 0
                    assert audit.end_reason not in (None, 'user_manual', 'anchor_manual')
            config.delete_room.assert_awaited_once_with(call.room)
        finally:
            await engine.dispose()

    with caplog.at_level(logging.INFO, logger=service.__name__):
        asyncio.run(run())
    expected = {
        'never_connected': ('publish_tracks_timeout', 0),
        'room_service_timeout': ('publish_tracks_timeout', 0),
        'callee_ended_during_setup': ('callee_ended', 0),
        'grant_failed': ('enable_subscriptions', 0),
        'one_receiver': ('confirm_media_timeout', 1),
        'permission_revoked': ('verify_participants', 2),
        'no_ack': ('payment_acknowledgement_timeout', 2),
        'connected': ('caller_ended', 2),
        'subscription_retry_and_repair': ('caller_ended', 2),
        'auto_subscribed': ('caller_ended', 2),
        'explicit_fallback': ('caller_ended', 2),
        'direct_receipts': ('caller_ended', 2),
        'direct_repair': ('caller_ended', 2),
        'stale_direct_receipt': ('verify_participants', 2),
        'replaced_direct_participant': ('verify_participants', 2),
        'direct_one_receiver': ('confirm_media_timeout', 1),
        'direct_retry_identity': ('caller_ended', 2),
        'direct_stale_snapshot': ('caller_ended', 2),
        'replaced_legacy_track': ('verify_participants', 2),
    }
    finished, = [record.event_fields for record in caplog.records
                 if record.getMessage() == 'realtime_call.finished']
    assert (finished['reason'], finished['media_receivers']) == expected[outcome]
    from app.logging_config import AppLogFormatter

    samples = [json.loads(AppLogFormatter(as_json=True).format(record)) for record in caplog.records
                     if record.getMessage() == 'realtime_call.setup_track_checks']
    if outcome.startswith('direct_') or outcome in ('stale_direct_receipt', 'replaced_direct_participant'):
        assert not samples
        return
    track_checks, = samples
    expected_tracks = {
        'never_connected': ('both_published', 'not_active'),
        'room_service_timeout': ('not_sampled', 'not_sampled'),
        'callee_ended_during_setup': ('both_published', 'microphone_only'),
    }
    assert (track_checks['caller_track_state'], track_checks['callee_track_state']) == expected_tracks.get(
        outcome, ('both_published', 'both_published'))
    if outcome == 'connected':
        assert (track_checks['attempt_count'], track_checks['both_active_count'], track_checks['error_count']) == (2, 1, 1)
        timings = [record.event_fields for record in caplog.records
                   if record.getMessage() == 'realtime_call.setup_phase']
        assert [item['operation'] for item in timings] == [
            'publish_tracks', 'enable_subscriptions', 'confirm_media', 'verify_participants',
            'first_debit', 'payment_acknowledgement',
        ]
        elapsed = [item['elapsed_ms'] for item in timings]
        assert elapsed == sorted(elapsed)


@pytest.mark.parametrize('phase', ['first', 'renewal'])
def test_hangup_after_commit_reverses_unpublished_segment(environment, tmp_path, monkeypatch, phase):
    from app import realtime_billing as billing, realtime_calls as service
    from app.database import Base
    from app.models import Call, Transaction, User

    clock = SimpleNamespace(now=datetime(2026, 11, 25, 12))
    monkeypatch.setattr(billing, 'now', lambda: clock.now)
    monkeypatch.setattr(service, 'now', lambda: clock.now)
    monkeypatch.setattr(service, 'MEDIA_POLL_SECONDS', 0.005)

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "hangup.sqlite"}')
        factory = async_sessionmaker(engine)
        meter = billing.RealtimeMeter(factory)
        payout_committed = asyncio.Event()
        block = phase == 'first'

        async def halt_after_commit(*wallets):
            if wallets and block and not payout_committed.is_set():
                payout_committed.set()
                await asyncio.Future()

        monkeypatch.setattr(meter, '_notify', halt_after_commit)
        peers = {str(uid): {'permission': {}, 'tracks': [{'source': 'CAMERA'}, {'source': 'MICROPHONE'}]}
                 for uid in (1, 2)}

        async def grant(_, uid, __):
            peers[str(uid)]['permission']['canSubscribe'] = True

        config = SimpleNamespace(permission_first=False, participants=AsyncMock(return_value=peers),
                                 open_media=AsyncMock(side_effect=grant), delete_room=AsyncMock())
        store = service.RealtimeCalls(AsyncMock(return_value=1), meter)
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(user_id=1, balance=1000, call_card_num=1), User(user_id=2, is_anchor=True)])
            invite = await store.create(2, 1, '', '', 'anchor', config, payer_id=1, price=600)
            call = store.calls[invite['call_id']]
            store.accept(call, 1, 'payer', config)
            async with asyncio.timeout(3):
                while not call.verifying_media:
                    await asyncio.sleep(.001)
                store.confirm_media(call, 2, 'anchor')
                store.confirm_media(call, 1, 'payer')
                if phase == 'renewal':
                    while call.payment is None:
                        await asyncio.sleep(.001)
                    assert await store.acknowledge_payment(call, 1, 'payer', call.payment.period)
                    block = True
                    clock.now = call.payment.paid_until
                await payout_committed.wait()
                async with factory() as db:
                    amounts = list(await db.scalars(select(User.balance).order_by(User.user_id)))
                    assert amounts == ([1000, 600] if phase == 'first' else [400, 1200])
                # Wall time is already after the segment's timestamp. The
                # payer has not acknowledged receipt of this period.
                clock.now += timedelta(milliseconds=10)
                store.end(call, 1, 'payer', config)
                while store.tasks:
                    await asyncio.gather(*tuple(store.tasks), return_exceptions=True)
            await meter.finish(call.id, clock.now)  # Retrying cleanup must not refund twice.
            async with factory() as db:
                user, anchor = (await db.scalars(select(User).order_by(User.user_id))).all()
                record = await db.scalar(select(Call))
                rows = (await db.scalars(select(Transaction).order_by(Transaction.id))).all()
                from app.models import CallAudit, CallAuditTransaction
                audit = await db.scalar(select(CallAudit))
                assert audit.is_match is False and audit.tracks_assets is True
                linked = (await db.scalars(select(Transaction).join(CallAuditTransaction)
                                           .where(CallAuditTransaction.call_audit_id == audit.id)
                                           .order_by(Transaction.id))).all()
                assert [(r.user_id, r.amount) for r in linked] == [(r.user_id, r.amount) for r in rows if r.user_id == 1]
                assert user.balance == 1000
                if phase == 'first':
                    assert user.call_card_num == 1 and anchor.balance == 0 and record is None
                    assert [(r.user_id, r.amount) for r in rows] == [(1, -1), (2, 600), (1, 1), (2, -600)]
                else:
                    assert user.call_card_num == 0 and anchor.balance == 600
                    assert record.is_ended and not record.is_paid
                    assert (record.updated_time - record.created_time).total_seconds() == 60
                    assert [(r.user_id, r.amount) for r in rows] == [
                        (1, -1), (2, 600), (1, -600), (2, 600), (1, 600), (2, -600)]
            config.delete_room.assert_awaited_once_with(call.room)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_billing_schema_migration_preserves_existing_calls(environment):
    from sqlalchemy import create_engine, inspect, text

    from app.database import _upgrade_call_billing

    engine = create_engine('sqlite://')
    try:
        with engine.begin() as db:
            db.execute(text('CREATE TABLE realtime_call_billing (session_id TEXT PRIMARY KEY)'))
            db.execute(text('CREATE TABLE simulated_call_billing (call_id INTEGER PRIMARY KEY)'))
            db.execute(text('CREATE TABLE app_calls (id INTEGER PRIMARY KEY)'))
            db.execute(text('CREATE TABLE call_audits (id INTEGER PRIMARY KEY)'))
            db.execute(text('INSERT INTO call_audits VALUES (1)'))
            db.execute(text("INSERT INTO realtime_call_billing VALUES ('existing')"))
            db.execute(text('INSERT INTO simulated_call_billing VALUES (1)'))
            db.execute(text('INSERT INTO app_calls VALUES (1)'))

            _upgrade_call_billing(db)
            _upgrade_call_billing(db)

            columns = {col['name'] for col in inspect(db).get_columns('realtime_call_billing')}
            assert {'payer_id', 'last_renewed_at', 'previous_paid_until', 'billing_period', 'applied_period'} <= columns
            assert db.execute(text('SELECT session_id, payer_id, host_wallet_income_disabled '
                                   'FROM realtime_call_billing')).one() == ('existing', None, False)
            assert db.execute(text('SELECT call_id, first_income_credited FROM simulated_call_billing')).one() == (1, False)
            assert db.execute(text('SELECT id, legacy_first_diamond_charge, host_wallet_income_disabled '
                                   'FROM app_calls')).one() == (1, None, False)
            assert db.execute(text('SELECT id, is_match, tracks_assets, connection_ms '
                                   'FROM call_audits')).one() == (1, None, False, None)
    finally:
        engine.dispose()


@pytest.mark.parametrize('pending_phase', ['first', 'renewal', 'none'])
@pytest.mark.parametrize('is_real', [False, True])
def test_restart_reconciles_using_persisted_payment_acknowledgement(
    environment, tmp_path, monkeypatch, pending_phase, is_real,
):
    from app import realtime_billing as billing
    from app.database import Base
    from app.models import Call, CallAudit, HostEarning, Transaction, User
    from app.realtime_calls import RealtimeCalls

    clock = SimpleNamespace(now=datetime(2026, 11, 25, 12))
    monkeypatch.setattr(billing, 'now', lambda: clock.now)

    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "recovery.sqlite"}')
        factory = async_sessionmaker(engine)
        meter = billing.RealtimeMeter(factory)
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                db.add_all([User(user_id=1, balance=1500), User(user_id=2, is_anchor=True, is_real=is_real, balance=7)])
            await meter.reserve(SimpleNamespace(id='rtc', caller=2, callee=1, payer_id=1, price=600, is_match=False))
            first = await meter.open('rtc')
            if pending_phase != 'first':
                assert await meter.acknowledge('rtc', first.period)
                clock.now = first.paid_until
                if is_real:
                    repeated_open = await meter.open('rtc')
                    assert repeated_open.host_current_income(600, False) == 0
                second = await meter.debit('rtc')
                assert second.period == 2
                if pending_phase == 'none':
                    assert await meter.acknowledge('rtc', second.period)
            # A new service has no in-memory session, even if the old service
            # exited after the wallet transaction and before sending a reply.
            clock.now += timedelta(seconds=1)
            restarted = RealtimeCalls(meter=billing.RealtimeMeter(factory))
            config = SimpleNamespace(delete_room=AsyncMock())
            for _ in range(2):
                await restarted._cleanup('rtc', config, clock.now)
            debited = {'first': 0, 'renewal': 600, 'none': 1200}[pending_phase]
            earned = 0 if is_real or pending_phase == 'first' else 600
            async with factory() as db:
                assert list(await db.scalars(select(User.balance).order_by(User.user_id))) == [1500 - debited, 7 + earned]
                audit = await db.scalar(select(CallAudit))
                assert (audit.user_id, audit.anchor_id, audit.dialed_by) == (1, 2, 'anchor')
                assert (audit.end_reason, audit.ended_at, audit.ended_by) == ('service_restart', None, None)
                record = await db.scalar(select(Call))
                assert (record is not None) == (pending_phase != 'first')
                if pending_phase == 'renewal':
                    assert record.updated_time == first.paid_until
                rows = (await db.scalars(select(Transaction))).all()
                assert sum(row.amount for row in rows if row.user_id == 1) == -debited
                assert sum(row.amount for row in rows if row.user_id == 2) == earned
                if is_real:
                    assert not any(row.user_id == 2 for row in rows)
                    assert await db.scalar(select(HostEarning)) is None
        finally:
            await engine.dispose()

    asyncio.run(run())
