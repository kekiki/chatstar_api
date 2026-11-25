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
    store = RealtimeCalls(delivered)
    monkeypatch.setattr(routes, 'sessions', store)
    db = SimpleNamespace(scalar=AsyncMock(side_effect=lambda statement: (
        None if 'app_user_blocks' in str(statement) else 2
    )))

    async def test_user(x_test_user: int = Header(None)):
        if x_test_user is None:
            raise HTTPException(401)
        return SimpleNamespace(user_id=x_test_user, nickname='Caller', avatar='')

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
                                      json={'peer_id': 2})).status_code == 401
            invite = await client.post(path, headers=caller, json={'peer_id': 2})
            call_id = invite.json()['data']['call_id']
            assert invite.json()['data']['state'] == 'ringing'
            assert delivered.await_args.args == (2, 'ws_event_realtime_call', {
                'call_id': call_id, 'state': 'ringing', 'caller_id': 1,
                'caller_name': 'Caller', 'caller_avatar': '',
            })
            assert (await client.post(path, headers=headers(4), json={'peer_id': 2})).json()['data'] == {'state': 'busy'}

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
                    'roomJoin': True, 'room': f'chatstar-1v1-{call_id}', 'canSubscribe': True,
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
                return (await client.post(path, headers=caller, json={'peer_id': 2})).json()['data']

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
            db.scalar.side_effect = [2, 99]  # A block in either direction.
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
        await asyncio.gather(*store.tasks)
        cleanup.assert_awaited_once_with(call.room)

    asyncio.run(scenario())
