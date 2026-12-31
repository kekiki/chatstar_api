import asyncio
import json
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Header, HTTPException
from jose import jwt


@pytest.fixture
def signaling(monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('LIVEKIT_URL', 'wss://livekit.example.test')
    monkeypatch.setenv('LIVEKIT_API_KEY', 'test-key')
    monkeypatch.setenv('LIVEKIT_API_SECRET', 'test-livekit-secret')
    from app.realtime_calls import LiveKitConfig, RealtimeCalls
    from app.routers import realtime_calls as routes

    delivered = AsyncMock(return_value=1)
    cleanup = AsyncMock()
    monkeypatch.setattr(LiveKitConfig, 'delete_room', cleanup)
    monkeypatch.setattr(LiveKitConfig, 'participants', AsyncMock(return_value={}))
    store = RealtimeCalls(delivered, meter=AsyncMock())
    monkeypatch.setattr(routes, 'sessions', store)
    monkeypatch.setattr(routes.ws_manager, 'is_session_online',
                        lambda uid, sid: (uid, sid) == (2, 'callee'))
    db = SimpleNamespace(
        close=AsyncMock(),
        scalar=AsyncMock(return_value=SimpleNamespace(user_id=2, login_session_id='callee', call_price=600, is_anchor=True,
                                                     nickname='', avatar='', do_not_disturb_until=0)),
    )

    db.scalars = AsyncMock(side_effect=lambda _: [db.scalar.return_value])

    async def test_user(x_test_user: int = Header(None)):
        if x_test_user is None:
            raise HTTPException(401)
        return SimpleNamespace(user_id=x_test_user, login_session_id='caller', nickname='Caller', avatar='',
                               balance=1000, call_card_num=0, match_card_num=0, is_anchor=False)

    app = FastAPI()
    app.state.livekit_http = AsyncMock(spec=httpx.AsyncClient)
    app.include_router(routes.router)
    app.dependency_overrides[routes.current_user_readonly] = test_user
    app.dependency_overrides[routes.get_db_readonly] = lambda: db
    return app, store, delivered, cleanup, db


def headers(user, device=None):
    return {'x-test-user': str(user), 'X-ChatStar-Call-Client': (device or uuid4()).hex}


@pytest.mark.parametrize('permission', [{'canSubscribe': True}, {'can_subscribe': True}, {'canSubscribe': False}])
def test_open_media_checks_subscription_grant_in_update_response(signaling, permission):
    from app.realtime_calls import LiveKitConfig

    methods = []

    def respond(request):
        method = request.url.path.rsplit('/', 1)[-1]
        methods.append(method)
        return httpx.Response(200, json={'permission': permission} if method == 'UpdateParticipant' else {})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            config = LiveKitConfig('wss://livekit.example.test', 'key', 'secret', client)
            if True in permission.values():
                await config.open_media('room', 1, {'tracks': [{'sid': 'track'}]})
                assert methods == ['UpdateParticipant', 'UpdateSubscriptions']
            else:
                with pytest.raises(RuntimeError, match='did not grant'):
                    await config.open_media('room', 1, {'tracks': [{'sid': 'track'}]})
                assert methods == ['UpdateParticipant']

    asyncio.run(scenario())


def test_room_rpc_logs_each_attempt_without_credentials_or_payload(signaling, monkeypatch, caplog):
    from app import realtime_calls as service
    from app.logging_config import AppLogFormatter

    attempts = 0
    call_id = uuid4().hex
    room = f'chatstar-1v1-{call_id}'
    monkeypatch.setattr(service, 'PARTICIPANT_RETRY_DELAYS', (0,))

    def respond(request):
        nonlocal attempts
        if request.url.path.endswith('/ListParticipants'):
            return httpx.Response(200, json={'participants': []})
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout('sensitive exception text', request=request)
        return httpx.Response(200, json={'permission': {'canSubscribe': True}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            config = service.LiveKitConfig('wss://livekit.example.test', 'key', 'secret', client)
            await config.participants(room)
            await service.room_operation_with_retry(config.grant_subscription, room, 42)

    with caplog.at_level(logging.INFO, logger=service.__name__):
        asyncio.run(scenario())
    formatter = AppLogFormatter(as_json=True)
    records = [json.loads(formatter.format(record)) for record in caplog.records
               if record.getMessage() == 'realtime_call.room_rpc']
    assert len(records) == 2
    for record in records:
        assert record['operation'] == 'UpdateParticipant'
        assert record['call_id'] == call_id
        assert record['duration_ms'] >= 0
        assert not {'user_id', 'message', 'exception'} & record.keys()
    assert records[0]['error_type'] == 'ReadTimeout'
    assert records[0]['outcome'] == 'error'
    assert records[1]['status'] == 200
    assert records[1]['outcome'] == 'ok'


def test_permission_first_is_opt_in(signaling, monkeypatch):
    from app.routers.realtime_calls import load_config

    client = signaling[0].state.livekit_http
    monkeypatch.delenv('REALTIME_CALL_PERMISSION_FIRST', raising=False)
    assert not load_config(client).permission_first
    monkeypatch.setenv('REALTIME_CALL_PERMISSION_FIRST', '1')
    assert load_config(client).permission_first


def test_update_counts_validated_actions_without_changing_responses(signaling, monkeypatch):
    from app import runtime_observability as runtime
    from app.realtime_calls import BILLING_VERSION

    app, _, _, _, _ = signaling
    counts = {'status': 0, 'join': 0}
    monkeypatch.setattr(runtime, '_action_counts', counts)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            path = f'/api/call/realtime/{uuid4()}'
            valid = {'action': 'status', 'billing_version': BILLING_VERSION}
            missing_call = await client.post(path, headers=headers(1), json=valid)
            assert missing_call.status_code == 404
            unsupported = await client.post(path, headers=headers(1), json={'action': 'join'})
            assert unsupported.json()['data'] == {'state': 'unavailable'}
            invalid = await client.post(path, headers=headers(1), json=valid | {'action': 'invalid'})
            assert invalid.status_code == 422
            unauthorized = await client.post(path, headers={'X-ChatStar-Call-Client': uuid4().hex}, json=valid)
            assert unauthorized.status_code == 401

    asyncio.run(run())
    assert counts == {'status': 1, 'join': 1}


def test_connection_report_is_caller_device_only_and_preserves_first_measurement(signaling):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.models import CallAudit
    from app.routers import realtime_calls as routes

    app, store, *_ = signaling
    caller_device = uuid4()
    call_id = uuid4().hex
    url = f'/api/call/realtime/{call_id}/connection'
    call = SimpleNamespace(id=call_id, caller=1, callee=2, devices={1: caller_device.hex},
                           payment=None, state='ringing')
    store.calls[call_id] = call

    async def scenario():
        engine = create_async_engine('sqlite+aiosqlite://')
        db_sessions = async_sessionmaker(engine)

        async def db_override():
            async with db_sessions.begin() as db:
                yield db

        app.dependency_overrides[routes.get_db] = db_override
        app.dependency_overrides[routes.current_user] = app.dependency_overrides[routes.current_user_readonly]
        try:
            async with engine.begin() as conn:
                await conn.run_sync(CallAudit.__table__.create)
            async with db_sessions.begin() as db:
                db.add(CallAudit(rtc_session_id=call_id, user_id=1, anchor_id=2, call_type='real',
                                 dialed_by='user', dialed_at=datetime(2026, 12, 1), duration_seconds=7))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                async def report(value, auth):
                    return (await client.post(url, json={'connection_ms': value}, headers=auth)).status_code

                caller = headers(1, caller_device)
                assert await report(1523, {'X-ChatStar-Call-Client': caller_device.hex}) == 401
                assert await report(1523, caller) == 409
                call.payment = object()
                call.state = 'ended'  # report may race a quick hangup
                for invalid in (-1, 0, 300001, 1.5, '1523', True):
                    assert await report(invalid, caller) == 422
                for unauthorized in (headers(1), headers(2), headers(3)):
                    assert await report(999, unauthorized) == 404
                assert await report(1523, caller) == 204
                assert await report(8245, caller) == 204
            async with db_sessions() as db:
                audit = await db.scalar(select(CallAudit))
                assert audit.connection_ms == 1523
                assert audit.duration_seconds == 7
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_direct_invite_does_not_ring_peer_in_do_not_disturb(signaling):
    from time import time

    app, store, delivered, _, db = signaling
    db.scalar.return_value.do_not_disturb_until = int(time()) + 60

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.post('/api/call/realtime', headers=headers(1),
                                         json={'peer_id': 2, 'billing_version': 3})
            assert response.json()['data'] == {'state': 'busy'}
            assert not store.active
            delivered.assert_not_awaited()

    asyncio.run(run())


def test_renewal_participant_check_retries_transient_room_service_errors(monkeypatch):
    from app.realtime_calls import participants_with_retry

    async def run():
        monkeypatch.setattr('app.realtime_calls.PARTICIPANT_RETRY_DELAYS', (0, 0))
        result = {'1': {'state': 'ACTIVE'}, '2': {'state': 'ACTIVE'}}
        participants = AsyncMock(side_effect=[httpx.ConnectTimeout('transient'), result])
        config = SimpleNamespace(participants=participants)

        assert await participants_with_retry(config, 'room') == result
        assert participants.await_count == 2

        participants.reset_mock(side_effect=True)
        participants.side_effect = httpx.ConnectTimeout('unavailable')
        with pytest.raises(httpx.ConnectTimeout):
            await participants_with_retry(config, 'room')
        assert participants.await_count == 3

        async def slow_room_service(_):
            await asyncio.Future()

        monkeypatch.setattr('app.realtime_calls.PARTICIPANT_RETRY_TIMEOUT_SECONDS', 0.01)
        participants.reset_mock(side_effect=True)
        participants.side_effect = slow_room_service
        with pytest.raises(TimeoutError):
            await participants_with_retry(config, 'room')
        participants.assert_awaited_once_with('room')

    asyncio.run(run())


def test_warmup_is_caller_only_and_cancel_closes_room(signaling, monkeypatch):
    app, store, delivered, cleanup, _ = signaling

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee = headers(1), headers(2)
            path = '/api/call/realtime'
            reply = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 3})
            call_id = reply.json()['data']['call_id']

            async def update(device, action):
                return await client.post(f'{path}/{call_id}', headers=device,
                                         json={'action': action, 'billing_version': 3})

            assert (await update(headers(1), 'warmup')).status_code == 404
            assert 'token' not in (await update(callee, 'warmup')).json()['data']
            monkeypatch.delenv('REALTIME_CALL_WARMUP', raising=False)
            assert 'token' not in (await update(caller, 'warmup')).json()['data']
            monkeypatch.setenv('REALTIME_CALL_WARMUP', '1')
            warmup = await update(caller, 'warmup')
            assert warmup.headers['cache-control'] == 'no-store'
            data = warmup.json()['data']
            claims = jwt.decode(data['token'], 'test-livekit-secret', algorithms=['HS256'])
            assert data['state'] == 'ringing' and claims['sub'] == '1'
            assert claims['video']['room'] == f'chatstar-1v1-{call_id}'
            assert claims['video']['canSubscribe'] is False
            assert claims['exp'] - claims['nbf'] == 12
            assert 'token' not in (await update(caller, 'warmup')).json()['data']
            assert (await update(caller, 'end')).json()['data']['state'] == 'canceled'
            assert 'token' not in (await update(caller, 'warmup')).json()['data']
            if store.tasks:
                await asyncio.gather(*store.tasks)
            cleanup.assert_awaited_once_with(f'chatstar-1v1-{call_id}')
            store.meter.open.assert_not_awaited()
            assert all('token' not in args.args[-1] for args in delivered.await_args_list)

    asyncio.run(scenario())


def test_accept_join_and_hangup_are_limited_to_the_two_selected_clients(signaling):
    from app.realtime_billing import MeterUpdate, now

    app, store, delivered, cleanup, _ = signaling

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee, other_callee_device, outsider = (headers(uid) for uid in (1, 2, 2, 3))
            path = '/api/call/realtime'
            assert (await client.post(path, headers={'X-ChatStar-Call-Client': uuid4().hex},
                                      json={'peer_id': 2, 'billing_version': 3})).status_code == 401
            invite = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 3})
            call_id = invite.json()['data']['call_id']
            assert invite.json()['data']['state'] == 'ringing'
            assert delivered.await_args.args == (2, 'ws_event_realtime_call', {
                'call_id': call_id, 'state': 'ringing', 'caller_id': 1,
                'caller_name': 'Caller', 'caller_avatar': '', 'billing_version': 3,
            })
            assert (await client.post(path, headers=headers(4), json={'peer_id': 2, 'billing_version': 3})).json()['data'] == {'state': 'busy'}

            async def update(device, action, **fields):
                return await client.post(f'{path}/{call_id}', headers=device,
                                         json={'action': action, 'billing_version': 3, **fields})

            assert (await update(outsider, 'join')).status_code == 404
            assert (await update(headers(1), 'status')).status_code == 404
            assert (await update(caller, 'accept')).json()['data']['state'] == 'ringing'
            assert 'token' not in (await update(callee, 'join')).json()['data']
            accepted = (await update(callee, 'accept')).json()['data']
            assert accepted['state'] == 'accepted'
            assert jwt.decode(accepted['token'], 'test-livekit-secret', algorithms=['HS256'])['sub'] == '2'
            assert (await update(other_callee_device, 'accept')).json()['data']['state'] == 'handled_elsewhere'
            assert 'token' not in (await update(other_callee_device, 'join')).json()['data']
            assert (await update(other_callee_device, 'end')).json()['data']['state'] == 'handled_elsewhere'
            assert (await update(callee, 'decline')).json()['data']['state'] == 'accepted'

            for uid, device in ((1, caller), (2, callee)):
                joined = await update(device, 'join')
                assert joined.headers['cache-control'] == 'no-store'
                assert joined.json()['data']['url'] == 'wss://livekit.example.test'
                claims = jwt.decode(joined.json()['data']['token'], 'test-livekit-secret', algorithms=['HS256'])
                assert claims['sub'] == str(uid)
                assert claims['iss'] == 'test-key'
                assert claims['exp'] - claims['nbf'] == 60
                assert claims['video'] == {
                    'roomJoin': True, 'room': f'chatstar-1v1-{call_id}', 'canSubscribe': False,
                    'canPublish': True, 'canPublishSources': ['camera', 'microphone'], 'canPublishData': False,
                }

            call = store.calls[call_id]
            call.payment = MeterUpdate(now(), False, 0, True, period=1)
            assert not (await update(callee, 'paymentApplied', billing_period=1)).json()['data']['payment_applied']
            assert not (await update(caller, 'paymentApplied', billing_period=2)).json()['data']['payment_applied']
            assert (await update(caller, 'paymentApplied', billing_period=1)).json()['data']['payment_applied']
            assert (await update(caller, 'paymentApplied', billing_period=1)).json()['data']['payment_applied']
            store.meter.acknowledge.assert_awaited_once_with(call_id, 1)

            assert (await update(caller, 'end')).json()['data']['state'] == 'ended'
            assert (await update(callee, 'join')).json()['data'] == {'call_id': call_id, 'state': 'ended'}
            assert not store.active
            if store.tasks:
                await asyncio.gather(*store.tasks)
            cleanup.assert_awaited_once_with(f'chatstar-1v1-{call_id}')
            assert all('token' not in args.args[-1] for args in delivered.await_args_list)

    asyncio.run(scenario())


@pytest.mark.parametrize('caller_support,callee_support,enabled', [
    (True, True, True), (True, False, True), (False, True, True), (True, True, False),
])
def test_receipt_capability_only_opens_subscription_for_selected_accepted_devices(
        signaling, monkeypatch, caller_support, callee_support, enabled):
    from app.realtime_calls import MEDIA_ACCEPT_TO_CONFIRM_SECONDS

    app, store, delivered, _, _ = signaling
    monkeypatch.setenv('REALTIME_CALL_SUBSCRIBE_ON_ACCEPT', str(int(enabled)))
    monkeypatch.setenv('REALTIME_CALL_WARMUP', '0')

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee, other = headers(1), headers(2), headers(2)
            path = '/api/call/realtime'
            call_id = (await client.post(path, headers=caller, json={
                'peer_id': 2, 'billing_version': 3, 'media_receipts': caller_support,
            })).json()['data']['call_id']

            async def update(device, action, **fields):
                return (await client.post(f'{path}/{call_id}', headers=device, json={
                    'action': action, 'billing_version': 3, **fields,
                })).json()['data']

            assert 'token' not in await update(caller, 'join')
            assert 'token' not in await update(callee, 'join')
            accepted = await update(callee, 'accept', media_receipts=callee_support)
            deadline = store.calls[call_id].media_setup_deadline
            assert 'token' not in await update(other, 'join')
            fast = enabled and caller_support and callee_support
            joined = await update(caller, 'join')
            for data in (accepted, joined):
                claims = jwt.decode(data['token'], 'test-livekit-secret', algorithms=['HS256'])
                assert claims['video']['canSubscribe'] is fast
                assert data.get('media_receipt_required', False) is fast
                assert data['media_verifying'] is fast
                if fast:
                    retry = jwt.decode(data['retry_token'], 'test-livekit-secret', algorithms=['HS256'])
                    assert retry['sub'] == f"{claims['sub']}-retry"
                    assert retry['video'] == claims['video']
                else:
                    assert 'retry_token' not in data
                    assert 'media_setup_remaining_ms' not in data
            assert store.calls[call_id].media_setup_deadline == deadline
            if fast:
                assert (0 < joined['media_setup_remaining_ms'] <= accepted['media_setup_remaining_ms']
                        <= MEDIA_ACCEPT_TO_CONFIRM_SECONDS * 1000)
                receipt = dict(local_sid='PA_a', peer_sid='PA_b', video_sid='TR_v', audio_sid='TR_a')
                await update(callee, 'mediaReady')
                await update(other, 'mediaReady', media_receipt=receipt)
                assert not store.calls[call_id].media_receivers
                monkeypatch.setattr('app.realtime_calls.MEDIA_RECEIPT_REPLY_SECONDS', 0)
                await update(caller, 'mediaReady', media_receipt=receipt)
                assert store.calls[call_id].media_receipts[1].video_sid == 'TR_v'
                store.meter.open.assert_not_awaited()
            assert all('token' not in args.args[-1] for args in delivered.await_args_list)
            await update(caller, 'end')
            if store.tasks:
                await asyncio.gather(*store.tasks, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['open', 'hangup', 'pending', 'invalid_tracks'])
def test_direct_receipt_reply_does_not_depend_on_ws_or_status(signaling, monkeypatch, caplog, outcome):
    from datetime import timedelta

    from app import realtime_calls as service
    from app.realtime_billing import MeterUpdate, now

    app, store, delivered, _, db = signaling
    monkeypatch.setenv('REALTIME_CALL_SUBSCRIBE_ON_ACCEPT', '1')
    monkeypatch.setattr(service, 'MEDIA_DIRECT_REPAIR_DELAYS', ())
    monkeypatch.setattr(service, 'MEDIA_RECEIPT_REPLY_SECONDS', .02 if outcome == 'pending' else 10)

    def participant(user_id):
        return {'identity': user_id, 'sid': f'participant-{user_id}', 'permission': {'canSubscribe': True},
                'tracks': [{'sid': f'video-{user_id}', 'source': 'CAMERA'},
                           {'sid': f'audio-{user_id}', 'source': 'MICROPHONE'}]}

    def receipt(local, remote):
        return {'local_sid': f'participant-{local}', 'peer_sid': f'participant-{remote}',
                'video_sid': f'video-{remote}', 'audio_sid': f'audio-{remote}'}

    async def scenario():
        verifying, allow_verify = asyncio.Event(), asyncio.Event()
        debiting, allow_debit = asyncio.Event(), asyncio.Event()

        async def participants(_config, _room):
            verifying.set()
            await allow_verify.wait()
            return {'1': participant('1'), '2': participant('2')}

        async def debit(_call_id, *, card_income_supported):
            debiting.set()
            await allow_debit.wait()
            return MeterUpdate(now() + timedelta(seconds=60), True, 60, True)

        store.meter.open.side_effect = debit
        monkeypatch.setattr(service.LiveKitConfig, 'participants', participants)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee, other = headers(1), headers(2), headers(2)
            path = '/api/call/realtime'
            invite = (await client.post(path, headers=caller, json={
                'peer_id': 2, 'billing_version': 3, 'media_receipts': True,
            })).json()['data']
            call = store.calls[invite['call_id']]

            async def update(device, action, **fields):
                return (await client.post(f'{path}/{call.id}', headers=device,
                                          json={'action': action, 'billing_version': 3, **fields})).json()['data']

            jobs = []
            try:
                await update(callee, 'accept', media_receipts=True)
                # Drop all subsequent notifications. No status request is issued.
                delivered.return_value = 0
                db.close.reset_mock()
                assert (await update(other, 'mediaReady', media_receipt=receipt(2, 1)))['state'] == 'handled_elsewhere'
                assert (await update(callee, 'mediaReady'))['media_open'] is False
                db.close.assert_not_awaited()

                first = asyncio.create_task(update(caller, 'mediaReady', media_receipt=receipt(1, 2)))
                jobs.append(first)
                await verifying.wait()
                assert call.media_receivers == {1}
                db.close.assert_awaited_once()
                store.meter.open.assert_not_awaited()
                if outcome == 'pending':
                    data = await first
                    assert data['media_open'] is False and data['media_verifying'] is True
                    return
                assert not first.done()
                if outcome == 'hangup':
                    await update(callee, 'end')
                    assert (await first)['state'] == 'ended'
                    store.meter.open.assert_not_awaited()
                    return

                peer_receipt = receipt(2, 1)
                if outcome == 'invalid_tracks':
                    peer_receipt['video_sid'] = 'wrong-track'
                second = asyncio.create_task(update(callee, 'mediaReady', media_receipt=peer_receipt))
                jobs.append(second)
                await call.media_confirmed.wait()
                store.meter.open.assert_not_awaited()
                allow_verify.set()
                if outcome == 'invalid_tracks':
                    assert all(data['state'] == 'media_failed' for data in await asyncio.gather(first, second))
                    store.meter.open.assert_not_awaited()
                    return

                await debiting.wait()
                assert not first.done() and not second.done()
                assert call.payment is None
                allow_debit.set()
                payer, peer = await asyncio.gather(first, second)
                assert payer['media_open'] and peer['media_open']
                assert payer['payment']['billing_period'] == 1 and 'payment' not in peer
                assert all('token' not in data and 'media_receipt' not in data for data in (payer, peer))
                store.meter.open.assert_awaited_once_with(call.id, card_income_supported=False)
                assert not call.payment_ack.is_set()
                assert (await update(caller, 'paymentApplied', billing_period=1))['payment_applied']
            finally:
                if call.state == 'accepted':
                    await update(caller, 'end')
                await asyncio.gather(*jobs, *tuple(store.tasks), return_exceptions=True)

    async def run():
        async with asyncio.timeout(2):
            await scenario()

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    replies = [record for record in caplog.records if record.getMessage() == 'realtime_call.media_receipt_reply']
    assert len(replies) == (2 if outcome in ('open', 'invalid_tracks') else 1)
    assert all(record.event_fields['outcome'] == ('terminal' if outcome in ('hangup', 'invalid_tracks') else outcome)
               for record in replies)


def test_background_android_can_receive_and_decline_a_live_socket_call(signaling, monkeypatch):
    from app.routers import realtime_calls as routes

    app, store, delivered, _, _ = signaling
    monkeypatch.setattr(routes.ws_manager, 'has_android_call_alerts', lambda uid, sid: (uid, sid) == (2, 'callee'))
    monkeypatch.setattr(routes.ws_manager, 'foreground_evidence', lambda *_: None)
    store.push_invite = AsyncMock(return_value=True)
    store.push_cancel = AsyncMock(return_value=True)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, host = headers(1), headers(2)
            path = '/api/call/realtime'
            invitation = (await client.post(path, headers=caller,
                                            json={'peer_id': 2, 'billing_version': 3})).json()['data']
            assert invitation['state'] == 'ringing'
            call_id = invitation['call_id']
            packet = delivered.await_args.args[-1]
            assert packet['call_id'] == call_id and packet['caller_name'] == 'Caller'
            assert 'caller_age' in packet and 'caller_country' in packet
            assert 'token' not in packet
            await asyncio.gather(*list(store.tasks))
            store.push_invite.assert_awaited_once_with(2, 1, call_id, packet['expires_at'])

            async def decline(client_headers):
                return await client.post(f'{path}/{call_id}', headers=client_headers,
                                         json={'action': 'decline', 'billing_version': 3})

            assert (await decline(headers(3))).status_code == 404
            assert (await decline(caller)).json()['data']['state'] == 'ringing'
            assert (await decline(host)).json()['data']['state'] == 'rejected'
            await asyncio.gather(*list(store.tasks))
            store.push_cancel.assert_awaited_once_with(2, call_id, packet['expires_at'])
            store.meter.open.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize('socket_online', [False, True], ids=['push-only', 'disconnect-race'])
def test_user_direct_call_never_pushes_host_or_opens_billing(signaling, monkeypatch, socket_online):
    from app.routers import realtime_calls as routes

    app, store, socket, _, db = signaling
    db.scalar.return_value.firebase_token = 'host-push'
    monkeypatch.setattr(routes.ws_manager, 'is_session_online', lambda uid, sid: socket_online)
    socket.return_value = 0
    store.push_invite = AsyncMock(return_value=True)
    store.push_cancel = AsyncMock(return_value=True)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            invite = await client.post('/api/call/realtime', headers=headers(1),
                                       json={'peer_id': 2, 'billing_version': 3})
            data = invite.json()['data']
            assert data['state'] == 'unavailable'
            assert not store.active
            if socket_online:
                assert data['call_id']
                socket.assert_any_await(2, 'ws_event_realtime_call', dict(
                    call_id=data['call_id'], state='ringing', caller_id=1, caller_name='Caller',
                    caller_avatar='', billing_version=3,
                ))
            else:
                assert 'call_id' not in data
                socket.assert_not_awaited()
                store.meter.reserve.assert_not_awaited()
            store.push_invite.assert_not_awaited()
            store.push_cancel.assert_not_awaited()
            store.meter.open.assert_not_awaited()
            await asyncio.gather(*store.tasks)

    asyncio.run(scenario())


@pytest.mark.parametrize('quote', [{}, {'expected_call_price': 750}], ids=['server-price', 'matching-quote'])
def test_user_direct_call_uses_server_price_before_ringing(signaling, quote):
    app, store, socket, _, db = signaling
    db.scalar.return_value.call_price = 750

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller = headers(1)
            path = '/api/call/realtime'
            payload = {'peer_id': 2, 'billing_version': 3}
            rejected = await client.post(path, headers=caller, json=payload | {'expected_call_price': 600})
            assert rejected.json()['data'] == {'state': 'price_changed', 'quoted_call_price': 750}
            assert not store.active
            socket.assert_not_awaited()
            store.meter.reserve.assert_not_awaited()

            accepted = await client.post(path, headers=caller, json=payload | quote)
            data = accepted.json()['data']
            assert data['state'] == 'ringing' and store.calls[data['call_id']].price == 750
            competing = await client.post(path, headers=headers(3), json=payload)
            assert competing.json()['data'] == {'state': 'busy'}
            store.meter.reserve.assert_awaited_once()
            store.meter.open.assert_not_awaited()
            await client.post(f"{path}/{data['call_id']}", headers=caller,
                              json={'action': 'end', 'billing_version': 3})
            await asyncio.gather(*store.tasks)

    asyncio.run(scenario())


def test_host_direct_call_still_uses_fcm_to_regular_user_and_cancels_push(signaling, monkeypatch):
    from app.routers import realtime_calls as routes

    app, store, socket, _, _ = signaling
    db = app.dependency_overrides[routes.get_db_readonly]()
    db.scalar.return_value.is_anchor = False

    async def test_user(x_test_user: int = Header(...)):
        return SimpleNamespace(user_id=x_test_user, is_anchor=x_test_user == 1, is_real=True,
                               call_price=600, nickname='Caller', avatar='', login_session_id='caller')

    app.dependency_overrides[routes.current_user_readonly] = test_user
    monkeypatch.setattr(routes, 'is_paused', AsyncMock(return_value=False))
    socket.return_value = 0
    store.push_invite = AsyncMock(return_value=True)
    store.push_cancel = AsyncMock(return_value=True)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee = headers(1), headers(2)
            path = '/api/call/realtime'
            invite = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 3})
            data = invite.json()['data']
            assert data['state'] == 'ringing'
            call_id = data['call_id']
            store.push_invite.assert_awaited_once()
            callee_id, caller_id, pushed_id, expiry = store.push_invite.call_args.args
            assert (callee_id, caller_id, pushed_id) == (2, 1, call_id)
            status = await client.post(f'{path}/{call_id}', headers=callee, json={'action': 'status', 'billing_version': 3})
            assert status.json()['data'] == {
                'call_id': call_id, 'state': 'ringing', 'peer_id': 1, 'peer_name': 'Caller', 'peer_avatar': '',
                'quoted_call_price': 600,
            }
            canceled = await client.post(f'{path}/{call_id}', headers=caller, json={'action': 'end', 'billing_version': 3})
            assert canceled.json()['data']['state'] == 'canceled'
            await asyncio.gather(*store.tasks)
            store.push_cancel.assert_awaited_once_with(2, call_id, expiry)

    asyncio.run(scenario())


def test_decline_cancel_timeout_and_unavailable(signaling, caplog):
    from app.routers.realtime_calls import load_config

    app, store, delivered, cleanup, db = signaling
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee = headers(1), headers(2)
            path = '/api/call/realtime'

            async def invite():
                return (await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 3})).json()['data']

            for device, status in ((callee, 'rejected'), (caller, 'canceled')):
                call = await invite()
                reply = await client.post(f"{path}/{call['call_id']}", headers=device, json={'action': 'end', 'billing_version': 3})
                assert reply.json()['data']['state'] == status

            # Run the same callback that the ring timer invokes without sleeping.
            call_id = (await invite())['call_id']
            store._expire(store.calls[call_id], load_config(app.state.livekit_http))
            result = await client.post(f'{path}/{call_id}', headers=caller, json={'action': 'status', 'billing_version': 3})
            assert result.json()['data']['state'] == 'timeout'

            delivered.return_value = 0
            undelivered = await invite()
            assert undelivered['state'] == 'unavailable' and undelivered['call_id']
            db.scalar.side_effect = [None]  # The query excludes blocked peers.
            assert await invite() == {'state': 'unavailable'}
            assert not store.active
            if store.tasks:
                await asyncio.gather(*store.tasks)
            cleanup.assert_not_called()

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    diagnostics = [record.event_fields for record in caplog.records
                   if record.getMessage() == 'realtime_call.invite_unavailable']
    assert [event['reason'] for event in diagnostics] == ['delivery_failed', 'peer_ineligible']
    assert diagnostics[0]['call_id']


@pytest.mark.parametrize(('invite', 'reason'), [
    ({'peer_id': 2, 'billing_version': 2}, 'billing_version_mismatch'),
    ({'peer_id': 1, 'billing_version': 3}, 'invalid_target'),
    ({'peer_id': 2, 'billing_version': 3}, 'invalid_call_price'),
])
def test_unavailable_invite_diagnostics_do_not_change_public_response(signaling, caplog, invite, reason):
    app, store, delivered, _, db = signaling
    db.scalar.return_value.call_price = -1

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            reply = await client.post('/api/call/realtime', headers=headers(1), json=invite)
            assert reply.json()['data'] == {'state': 'unavailable'}

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    diagnostics = [record.event_fields for record in caplog.records
                   if record.getMessage() == 'realtime_call.invite_unavailable']
    assert diagnostics == [{'reason': reason}]
    store.meter.reserve.assert_not_awaited()
    delivered.assert_not_awaited()


def test_heartbeat_from_one_client_does_not_keep_other_client_alive(signaling):
    from app.routers.realtime_calls import load_config

    app, store, _, cleanup, _ = signaling

    async def scenario():
        settings = load_config(app.state.livekit_http)
        caller, callee = uuid4().hex, uuid4().hex
        invitation = await store.create(1, 2, 'Caller', '', caller, settings, payer_id=1)
        call = store.calls[invitation['call_id']]
        store.accept(call, 2, callee, settings)
        initial_deadline = call.expires
        store.heartbeat(call, 1, caller, settings)
        assert call.leases[1] >= initial_deadline
        assert call.leases[2] == call.expires == initial_deadline

        store._expire(call, settings)
        assert store.snapshot(call, 1, caller)['state'] == 'ended'
        await asyncio.gather(call.billing_task, return_exceptions=True)
        await asyncio.gather(*store.tasks)
        cleanup.assert_awaited_once_with(call.room)

    asyncio.run(scenario())


def test_existing_users_default_to_simulated_calls_after_migration(signaling):
    from sqlalchemy import create_engine, text

    from app.database import _upgrade_app_users

    with create_engine('sqlite://').begin() as connection:
        connection.execute(text('CREATE TABLE app_users (user_id INTEGER PRIMARY KEY)'))
        connection.execute(text('INSERT INTO app_users (user_id) VALUES (2), (3)'))
        _upgrade_app_users(connection)
        connection.execute(text('UPDATE app_users SET is_real = TRUE WHERE user_id = 2'))
        _upgrade_app_users(connection)
        connection.execute(text('INSERT INTO app_users (user_id) VALUES (4)'))
        rows = connection.execute(text(
            'SELECT user_id, is_real FROM app_users ORDER BY user_id'
        )).all()
        assert rows == [(2, True), (3, False), (4, False)]



def test_rename_preserves_old_pilot_realtime_flags(signaling):
    from sqlalchemy import create_engine, inspect, text

    from app.database import _upgrade_app_users

    with create_engine('sqlite://').begin() as connection:
        connection.execute(text(
            'CREATE TABLE app_users (user_id INTEGER PRIMARY KEY, '
            'supports_realtime_call BOOLEAN NOT NULL DEFAULT FALSE)'
        ))
        connection.execute(text('INSERT INTO app_users VALUES (2, TRUE), (3, FALSE)'))
        _upgrade_app_users(connection)
        _upgrade_app_users(connection)
        assert {c['name'] for c in inspect(connection).get_columns('app_users')} == {'user_id', 'is_real'}
        rows = connection.execute(text('SELECT user_id, is_real FROM app_users ORDER BY user_id')).all()
        assert rows == [(2, True), (3, False)]


def test_invitation_checks_recipients_realtime_capability(signaling, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.database import Base
    from app.models import User
    from app.routers.realtime_calls import get_db_readonly, ws_manager

    app, store, delivered, _, _ = signaling
    monkeypatch.setattr(ws_manager, 'is_session_online',
                        lambda uid, sid: (uid, sid) == (3, 'current'))

    async def scenario():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with AsyncSession(engine, expire_on_commit=False) as db:
                legacy = User(user_id=2)
                realtime = User(user_id=3, is_real=True, is_anchor=True, call_price=600,
                                login_session_id='current')
                db.add_all([legacy, realtime])
                await db.commit()
                assert legacy.to_dict()['is_real'] is False
                assert realtime.to_dict()['is_real'] is True

            async def test_db():
                async with AsyncSession(engine) as db:
                    yield db

            app.dependency_overrides[get_db_readonly] = test_db
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                caller = headers(1)
                path = '/api/call/realtime'
                result = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 3})
                assert result.json()['data'] == {'state': 'unavailable'}
                assert not store.active
                delivered.assert_not_called()

                result = await client.post(path, headers=caller, json={'peer_id': 3, 'billing_version': 3})
                assert result.json()['data']['state'] == 'ringing'
                delivered.assert_awaited_once()
                call_id = result.json()['data']['call_id']
                await client.post(f'{path}/{call_id}', headers=caller, json={'action': 'end', 'billing_version': 3})
                if store.tasks:
                    await asyncio.gather(*store.tasks)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize('socket_reachable', [True, False])
def test_matching_respects_presence_and_requires_billing_protocol(signaling, monkeypatch, socket_reachable):
    from app.routers.realtime_calls import ws_manager

    app, store, delivered, _, db = signaling
    online = set()
    delivered.return_value = int(socket_reachable)
    store.push_invite = AsyncMock(return_value=True)
    monkeypatch.setenv('FCM_PROJECT_ID', 'chatstar-test')
    monkeypatch.setattr(ws_manager, 'online_user_ids', lambda: set(online))

    async def scenario():
        path = '/api/call/realtime'
        caller = headers(1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            legacy = await client.post(path, headers=caller, json={'peer_id': 2})
            assert legacy.json()['data'] == {'state': 'unavailable'}
            v2 = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 2})
            assert v2.json()['data'] == {'state': 'unavailable'}
            offline = await client.post(path, headers=caller, json={'billing_version': 3, 'mode': 'match'})
            assert offline.json()['data'] == {'state': 'no_match'}
            db.scalars.assert_not_awaited()
            delivered.assert_not_awaited()

            online.update((1, 2))
            matched = (await client.post(path, headers=caller, json={'billing_version': 3, 'mode': 'match'})).json()['data']
            store.push_invite.assert_not_awaited()
            if not socket_reachable:
                assert matched == {'state': 'no_match'}
                assert not store.active
                await asyncio.gather(*tuple(store.tasks))
                return
            assert matched['state'] == 'ringing' and matched['peer_id'] == 2
            call = store.calls[matched['call_id']]
            assert call.is_match and call.price == 600
            store.meter.reserve.assert_awaited_once_with(call)
            store.meter.debit.assert_not_awaited()
            await client.post(f'{path}/{call.id}', headers=caller, json={'action': 'end', 'billing_version': 3})
            if store.tasks:
                await asyncio.gather(*tuple(store.tasks))

    asyncio.run(scenario())


def test_anchor_can_invite_with_empty_wallet_and_uses_its_own_price(signaling, monkeypatch):
    from app.realtime_billing import MeterUpdate, now
    from app.routers import realtime_calls as routes

    app, store, delivered, _, db = signaling
    db.scalar.return_value = SimpleNamespace(user_id=1, login_session_id='callee', is_anchor=False, call_price=900, nickname='', avatar='',
                                             do_not_disturb_until=0)

    async def anchor_user():
        return SimpleNamespace(id=2, user_id=2, login_session_id='caller', is_anchor=True, is_real=True, call_price=601.99, balance=0, nickname='', avatar='')

    app.dependency_overrides[routes.current_user_readonly] = anchor_user
    monkeypatch.setattr(routes.ws_manager, 'online_user_ids', lambda: {1, 2})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            device = uuid4()
            path = '/api/call/realtime'
            for args in ({'peer_id': 1}, {'mode': 'match'}):
                reply = await client.post(path, headers=headers(2, device), json=args | {'billing_version': 3})
                call = store.calls[reply.json()['data']['call_id']]
                assert call.payer_id == 1 and call.price == 601
                assert not call.is_match
                assert delivered.await_args.args[-1]['offer'] == {'call_price': 601, 'is_match': False}
                call.state = 'accepted'
                call.devices[1] = 'payer'
                call.payment = MeterUpdate(now(), True, 60, True)
                assert 'payment' not in store.snapshot(call, 2, device.hex)
                assert store.snapshot(call, 1, 'payer')['payment']['call_price'] == 601
                call.state = 'payer_balance_insufficient'
                assert store.snapshot(call, 2, device.hex)['state'] == 'ended'
                assert store.snapshot(call, 1, 'payer')['state'] == 'payer_balance_insufficient'
                store.active.clear()

    asyncio.run(run())


def test_anchor_matching_prioritizes_eligible_online_users_then_falls_back_to_push(signaling, monkeypatch):
    from datetime import datetime, timedelta
    from time import time

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.database import Base
    from app.models import Call, User
    from app.models.user_block import UserBlock
    from app.routers.realtime_calls import current_user_readonly, get_db_readonly, ws_manager

    app, store, delivered, _, _ = signaling
    online = set()
    monkeypatch.setattr(ws_manager, 'online_user_ids', lambda: set(online))
    monkeypatch.setenv('FCM_PROJECT_ID', 'chatstar-test')
    store.push_invite = AsyncMock(return_value=True)
    store.push_cancel = AsyncMock(return_value=True)
    push_registration = {'firebase_token': 'test-token', 'login_session_id': 'test-session'}

    async def anchor():
        return SimpleNamespace(id=2, user_id=2, login_session_id='caller', nickname='Anchor', avatar='', is_anchor=True, is_real=True, call_price=600.99, balance=0)

    async def run():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with AsyncSession(engine) as db:
                db.add_all([
                    User(user_id=1, is_real=True, **push_registration, balance=599),
                    User(user_id=3, is_real=False, balance=0, call_card_num=1),
                    User(user_id=4, is_real=True, balance=600),
                    User(user_id=5, is_real=True, **push_registration, balance=0, match_card_num=1),
                    User(user_id=6, is_real=True, **push_registration, balance=400),
                    User(user_id=7, is_real=True, **push_registration, balance=1500, do_not_disturb_until=int(time()) + 60),
                    User(user_id=8, is_real=True, **push_registration, balance=1500),
                    User(user_id=9, is_real=True, **push_registration, balance=1500),
                    User(user_id=10, call_card_num=1, **push_registration),
                    User(user_id=11, balance=1500, **push_registration),
                    Call(user_id=11, call_type=0, legacy_paid_until=datetime.now() + timedelta(minutes=1)),
                    User(user_id=12, balance=1500, firebase_token='test-token'),
                    User(user_id=13, balance=1500, login_session_id='logged-in', firebase_token=''),
                    User(user_id=14, is_anchor=True, is_real=True, balance=1500, **push_registration),
                    User(user_id=15, balance=1500, **push_registration),
                    UserBlock(user_id=8, block_user_id=2),
                    UserBlock(user_id=2, block_user_id=9),
                ])
                await db.commit()

            async def read_db():
                async with AsyncSession(engine) as db:
                    yield db

            app.dependency_overrides[current_user_readonly] = anchor
            app.dependency_overrides[get_db_readonly] = read_db
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                path = '/api/call/realtime'
                device = headers(2)
                data = {'mode': 'match', 'billing_version': 3}
                direct = (await client.post(path, headers=device, json={
                    'peer_id': 3, 'billing_version': 3,
                })).json()['data']
                assert direct['state'] == 'ringing'
                assert store.calls[direct['call_id']].payer_id == 3
                await client.post(f"{path}/{direct['call_id']}", headers=device,
                                  json={'action': 'end', 'billing_version': 3})
                # User 15 is already ringing in another RTC call.
                store.active[15] = SimpleNamespace(state='ringing')
                ineligible = {1, 5, 6, 7, 8, 9, 11, 14, 15}
                for eligible in (3, 4):
                    online.clear()
                    online.update(ineligible | {eligible})
                    reply = (await client.post(path, headers=device, json=data)).json()['data']
                    assert reply['state'] == 'ringing' and reply['peer_id'] == eligible
                    call = store.calls[reply['call_id']]
                    assert call.payer_id == eligible and call.price == 600 and not call.is_match
                    assert delivered.await_args.args[0] == eligible
                    store.push_invite.assert_not_awaited()
                    await client.post(f"{path}/{reply['call_id']}", headers=device,
                                      json={'action': 'end', 'billing_version': 3})
                # All eligible online users have disconnected. Offline candidates
                # must still pass the same wallet, DND, block and busy checks.
                online.clear()
                delivered.side_effect = lambda uid, *_: int(uid in online)
                reply = (await client.post(path, headers=device, json=data)).json()['data']
                assert reply['state'] == 'ringing' and reply['peer_id'] == 10
                call = store.calls[reply['call_id']]
                assert (call.payer_id, call.price, call.is_match) == (10, 600, False)
                store.push_invite.assert_awaited_once_with(10, 2, call.id, call.pushed_until)
                await client.post(f'{path}/{call.id}', headers=device,
                                  json={'action': 'end', 'billing_version': 3})
                await asyncio.gather(*tuple(store.tasks))
                store.push_cancel.assert_awaited_once()

                # A stale socket doesn't prevent trying a push-reachable user.
                online.add(3)
                delivered.return_value = 0
                delivered.side_effect = None
                store.push_invite.reset_mock()
                reply = (await client.post(path, headers=device, json=data)).json()['data']
                assert reply['state'] == 'ringing' and reply['peer_id'] == 10
                store.push_invite.assert_awaited_once()
                await client.post(f"{path}/{reply['call_id']}", headers=device,
                                  json={'action': 'end', 'billing_version': 3})

                # Failed or disabled FCM must not leave a ringing session.
                online.clear()
                store.push_invite.reset_mock()
                store.push_invite.return_value = False
                assert (await client.post(path, headers=device, json=data)).json()['data'] == {'state': 'no_match'}
                assert set(store.active) == {15}
                store.push_invite.assert_awaited_once()
                monkeypatch.delenv('FCM_PROJECT_ID')
                store.push_invite.reset_mock()
                assert (await client.post(path, headers=device, json=data)).json()['data'] == {'state': 'no_match'}
                store.push_invite.assert_not_awaited()
        finally:
            while store.tasks:
                await asyncio.gather(*tuple(store.tasks), return_exceptions=True)
            await engine.dispose()

    asyncio.run(run())
