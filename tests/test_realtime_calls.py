import asyncio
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
    db = SimpleNamespace(
        close=AsyncMock(),
        scalar=AsyncMock(return_value=SimpleNamespace(user_id=2, call_price=600, nickname='', avatar='')),
    )

    async def test_user(x_test_user: int = Header(None)):
        if x_test_user is None:
            raise HTTPException(401)
        return SimpleNamespace(user_id=x_test_user, nickname='Caller', avatar='',
                               balance=1000, call_card_num=0, match_card_num=0)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.current_user_readonly] = test_user
    app.dependency_overrides[routes.get_db_readonly] = lambda: db
    return app, store, delivered, cleanup, db


def headers(user, device=None):
    return {'x-test-user': str(user), 'X-ChatStar-Call-Client': (device or uuid4()).hex}


def test_accept_join_and_hangup_are_limited_to_the_two_selected_clients(signaling):
    app, store, delivered, cleanup, _ = signaling

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee, other_callee_device, outsider = (headers(uid) for uid in (1, 2, 2, 3))
            path = '/api/call/realtime'
            assert (await client.post(path, headers={'X-ChatStar-Call-Client': uuid4().hex},
                                      json={'peer_id': 2, 'billing_version': 1})).status_code == 401
            invite = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 1})
            call_id = invite.json()['data']['call_id']
            assert invite.json()['data']['state'] == 'ringing'
            assert delivered.await_args.args == (2, 'ws_event_realtime_call', {
                'call_id': call_id, 'state': 'ringing', 'caller_id': 1,
                'caller_name': 'Caller', 'caller_avatar': '',
            })
            assert (await client.post(path, headers=headers(4), json={'peer_id': 2, 'billing_version': 1})).json()['data'] == {'state': 'busy'}

            async def update(device, action):
                return await client.post(f'{path}/{call_id}', headers=device, json={'action': action})

            assert (await update(outsider, 'join')).status_code == 404
            assert (await update(headers(1), 'status')).status_code == 404
            assert (await update(caller, 'accept')).json()['data']['state'] == 'ringing'
            assert 'token' not in (await update(callee, 'join')).json()['data']
            assert (await update(callee, 'accept')).json()['data']['state'] == 'accepted'
            assert (await update(other_callee_device, 'accept')).json()['data']['state'] == 'handled_elsewhere'
            assert 'token' not in (await update(other_callee_device, 'join')).json()['data']
            assert (await update(other_callee_device, 'end')).json()['data']['state'] == 'handled_elsewhere'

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

            assert (await update(caller, 'end')).json()['data']['state'] == 'ended'
            assert (await update(callee, 'join')).json()['data'] == {'call_id': call_id, 'state': 'ended'}
            assert not store.active
            if store.tasks:
                await asyncio.gather(*store.tasks)
            cleanup.assert_awaited_once_with(f'chatstar-1v1-{call_id}')
            assert all('token' not in args.args[-1] for args in delivered.await_args_list)

    asyncio.run(scenario())


def test_decline_cancel_timeout_and_unavailable(signaling, monkeypatch):
    from app import realtime_calls as service
    from app.routers.realtime_calls import config

    app, store, delivered, cleanup, db = signaling
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            caller, callee = headers(1), headers(2)
            path = '/api/call/realtime'

            async def invite():
                return (await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 1})).json()['data']

            for device, status in ((callee, 'rejected'), (caller, 'canceled')):
                call = await invite()
                reply = await client.post(f"{path}/{call['call_id']}", headers=device, json={'action': 'end'})
                assert reply.json()['data']['state'] == status

            # Run the same callback that the ring timer invokes without sleeping.
            call_id = (await invite())['call_id']
            store._expire(store.calls[call_id], config())
            result = await client.post(f'{path}/{call_id}', headers=caller, json={'action': 'status'})
            assert result.json()['data']['state'] == 'timeout'

            delivered.return_value = 0
            assert (await invite())['state'] == 'unavailable'
            db.scalar.side_effect = [None]  # The query excludes blocked peers.
            assert await invite() == {'state': 'unavailable'}
            assert not store.active
            if store.tasks:
                await asyncio.gather(*store.tasks)
            cleanup.assert_not_called()

    asyncio.run(scenario())


def test_heartbeat_from_one_client_does_not_keep_other_client_alive(signaling):
    from app.routers.realtime_calls import config

    _, store, _, cleanup, _ = signaling

    async def scenario():
        settings = config()
        caller, callee = uuid4().hex, uuid4().hex
        invitation = await store.create(1, 2, 'Caller', '', caller, settings)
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


def test_invitation_checks_recipients_realtime_capability(signaling):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.database import Base
    from app.models import User
    from app.routers.realtime_calls import get_db_readonly

    app, store, delivered, _, _ = signaling

    async def scenario():
        engine = create_async_engine('sqlite+aiosqlite://')
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with AsyncSession(engine, expire_on_commit=False) as db:
                legacy = User(user_id=2)
                realtime = User(user_id=3, is_real=True, call_price=600)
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
                result = await client.post(path, headers=caller, json={'peer_id': 2, 'billing_version': 1})
                assert result.json()['data'] == {'state': 'unavailable'}
                assert not store.active
                delivered.assert_not_called()

                result = await client.post(path, headers=caller, json={'peer_id': 3, 'billing_version': 1})
                assert result.json()['data']['state'] == 'ringing'
                delivered.assert_awaited_once()
                call_id = result.json()['data']['call_id']
                await client.post(f'{path}/{call_id}', headers=caller, json={'action': 'end'})
                if store.tasks:
                    await asyncio.gather(*store.tasks)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_matching_respects_presence_and_requires_billing_protocol(signaling, monkeypatch):
    from app.routers.realtime_calls import ws_manager

    app, store, delivered, _, db = signaling
    online = set()
    monkeypatch.setattr(ws_manager, 'online_user_ids', lambda: set(online))

    async def scenario():
        path = '/api/call/realtime'
        caller = headers(1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            legacy = await client.post(path, headers=caller, json={'peer_id': 2})
            assert legacy.json()['data'] == {'state': 'unavailable'}
            offline = await client.post(path, headers=caller, json={'billing_version': 1})
            assert offline.json()['data'] == {'state': 'no_match'}
            db.scalar.assert_not_awaited()
            delivered.assert_not_awaited()

            online.update((1, 2))
            matched = (await client.post(path, headers=caller, json={'billing_version': 1})).json()['data']
            assert matched['state'] == 'ringing' and matched['peer_id'] == 2
            call = store.calls[matched['call_id']]
            assert call.is_match and call.price == 600
            store.meter.reserve.assert_awaited_once_with(call)
            store.meter.debit.assert_not_awaited()
            await client.post(f'{path}/{call.id}', headers=caller, json={'action': 'end'})
            if store.tasks:
                await asyncio.gather(*tuple(store.tasks))

    asyncio.run(scenario())
