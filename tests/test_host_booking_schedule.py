from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def schedule(monkeypatch, tmp_path):
    settings = {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test-secret',
                'BOOKING_SCHEDULE_PREVIEW_ENABLED': '1', 'BOOKING_SCHEDULE_ADMIN_TOKEN': 'admin-test-token'}
    for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID', 'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN'):
        settings[key] = 'test'
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    from app.database import Base, get_db, get_db_readonly
    from app.models import HostApplication, User
    from app.routers import discovery_operations as discovery, host_booking_schedule as booking
    from app.security.jwt import create_token
    monkeypatch.setattr('app.security.jwt.schedule_user_activity', lambda *_args: None)

    package = 'com.chatstar.kekiki'
    path = tmp_path / 'booking.sqlite'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    factory = async_sessionmaker(engine)

    @asynccontextmanager
    async def lifespan(_app):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as db:
            users = [
                User(id=1, user_id=51, package_name=package, nickname='Luna', is_anchor=True, is_real=True, call_price=4800),
                User(id=2, user_id=52, package_name=package, nickname='Mia', is_anchor=True, is_real=True),
                User(id=3, user_id=53, package_name=package, nickname='Viewer', is_real=True),
                User(id=4, user_id=54, package_name=package, nickname='Review', is_review=True),
                User(id=5, user_id=55, package_name=package, nickname='Recorded', is_anchor=True, is_real=False),
                User(id=6, user_id=56, package_name='other-app', nickname='Other', is_real=True),
                User(id=7, user_id=57, package_name=package, nickname='Paused', is_anchor=True, is_real=True),
            ]
            for user in users:
                user.login_session_id = 'test-session'
            db.add_all(users)
            await db.flush()
            db.add(HostApplication(account_id=7, user_id=57, status='paused', country='US',
                                   languages='English', updated_at=datetime.now(timezone.utc).replace(tzinfo=None)))
        yield
        await engine.dispose()

    async def write_db():
        async with factory.begin() as db:
            yield db

    async def read_db():
        async with factory() as db:
            yield db

    def auth(account):
        token = create_token({'sub': str(50 + account), 'sid': 'test-session'})
        return {'Authorization': f'Bearer {token}'}

    app = FastAPI(lifespan=lifespan)
    app.include_router(booking.router)
    app.include_router(discovery.router)
    app.dependency_overrides.update({get_db: write_db, get_db_readonly: read_db})
    with TestClient(app, headers=auth(1)) as client:
        yield SimpleNamespace(client=client, auth=auth, path=path, package=package, own=booking.SELF,
                              admin='/internal/host-booking-schedule/51',
                              token={'X-Booking-Schedule-Token': 'admin-test-token'})


def slot(ahead=120, duration=5):
    return {'starts_at': (datetime.now(timezone.utc) + timedelta(minutes=ahead))
            .replace(second=0, microsecond=0).isoformat(), 'minutes': duration}


def banner(s, account=3):
    response = s.client.get('/api/discovery/operations', headers=s.auth(account))
    assert response.status_code == 200, response.text
    return response.json()['data']


def data(result):
    assert result.status_code == 200, result.text
    return result.json()['data']


def test_schedule_updates_public_inventory_and_uses_hosts_current_price(schedule):
    s = schedule
    assert 'booking' not in banner(s)['cards']
    first, = data(s.client.post(s.own, json=slot(duration=3)))['slots']
    assert first['source'] == 'host'
    public = banner(s)
    assert public['cards'] == ['booking', 'recruitment']
    assert public['slots'][0] == {'id': first['id'], 'host_name': 'Luna',
                                  'starts_at': first['starts_at'], 'minutes': 3, 'price_diamonds': 14400}
    for account in (1, 4, 6):
        assert 'booking' not in banner(s, account)['cards']

    api = s.own + '/' + first['id']
    edited, = data(s.client.put(api, json=slot(150, 10)))['slots']
    assert edited['id'] == first['id'] and edited['minutes'] == 10
    assert banner(s)['slots'][0]['price_diamonds'] == 48000
    with sqlite3.connect(s.path) as db:
        db.execute('UPDATE app_users SET call_price=6000 WHERE id=1')
    assert banner(s)['slots'][0]['price_diamonds'] == 60000
    assert not data(s.client.delete(api))['slots']
    assert 'booking' not in banner(s)['cards']


def test_admin_and_host_share_slots_and_conflict_check_is_atomic(schedule):
    s = schedule
    args = {'headers': s.token, 'params': {'package': s.package}}
    original, = data(s.client.post(s.own, json=slot(120, 10)))['slots']
    assert data(s.client.get(s.admin, **args))['slots'] == [original]
    assert s.client.post(s.admin, **args, json={'slots': [slot(124), slot(150)]}).status_code == 409
    assert data(s.client.get(s.own))['slots'] == [original]
    assert s.client.post(s.admin, **args, json={'slots': [slot(150), slot(151)]}).status_code == 409
    saved = data(s.client.post(s.admin, **args, json={'slots': [slot(130), slot(150)]}))['slots']
    assert [row['source'] for row in saved] == ['host', 'admin', 'admin']
    assert data(s.client.get(s.own))['slots'] == saved
    assert len(data(s.client.delete(f"{s.admin}/{saved[1]['id']}", **args))['slots']) == 2
    assert len(banner(s)['slots']) == 2


def test_ownership_eligibility_reservations_and_disabled_rollout(schedule, monkeypatch):
    s = schedule
    assert s.client.get(s.own, headers={'Authorization': ''}).status_code == 401
    assert s.client.get(s.admin, params={'package': s.package}).status_code == 403
    assert s.client.get(s.admin, headers=s.token, params={'package': 'other-app'}).status_code == 404
    for account in (3, 4, 5, 7):
        assert s.client.post(s.own, headers=s.auth(account), json=slot()).status_code == 403
    for params in [slot(30), slot(120, 7), slot(120, 4), {'starts_at': slot()['starts_at'][:-6], 'minutes': 5}]:
        assert s.client.post(s.own, json=params).status_code == 422
    first, = data(s.client.post(s.own, json=slot()))['slots']
    api = s.own + '/' + first['id']
    wrong_user = s.auth(2)
    assert s.client.delete(api, headers=wrong_user).status_code == 404
    assert s.client.put(api, headers=wrong_user, json=slot(180)).status_code == 404
    with sqlite3.connect(s.path) as db:
        db.execute("UPDATE host_booking_slots SET status='reserved' WHERE id=?", (first['id'],))
    assert s.client.put(api, json=slot(180)).status_code == 409
    assert s.client.delete(api).status_code == 409
    assert s.client.delete(s.admin + '/' + first['id'], headers=s.token,
                           params={'package': s.package}).status_code == 409
    assert 'booking' not in banner(s)['cards']
    second = data(s.client.post(s.own, json=slot(180)))['slots'][1]
    assert [row['id'] for row in banner(s)['slots']] == [second['id']]
    with sqlite3.connect(s.path) as db:
        db.execute('INSERT INTO app_config (package_name, key, value) VALUES (?, ?, ?)',
                   (s.package, 'discovery_operations_v2', json.dumps({'booking_enabled': False})))
    assert not banner(s)['cards']
    monkeypatch.delenv('BOOKING_SCHEDULE_PREVIEW_ENABLED')
    assert s.client.get(s.own).status_code == 404
    assert s.client.get(s.admin, headers=s.token, params={'package': s.package}).status_code == 404


def test_booking_management_persists_switch_and_only_lists_own_confirmed_bookings(schedule, monkeypatch):
    s = schedule
    path = '/api/host/bookings'
    empty = {'accepting_bookings': False, 'booking_orders_available': False, 'bookings': []}
    assert data(s.client.get(path)) == empty
    data(s.client.post(s.own, json=slot(125, 3)))
    first, second = data(s.client.post(s.own, json=slot(145, 5)))['slots']
    _, _, third = data(s.client.post(s.own, json=slot(165, 10)))['slots']
    other, = data(s.client.post(s.own, headers=s.auth(2), json=slot(185)))['slots']
    with sqlite3.connect(s.path) as db:
        db.execute("UPDATE host_booking_slots SET status='reserved' WHERE id IN (?, ?, ?)",
                   (first['id'], second['id'], other['id']))
        db.execute('UPDATE host_booking_slots SET starts_at=? WHERE id=?',
                   (int(datetime.now(timezone.utc).timestamp()) - 900, first['id']))
    assert [r['id'] for r in banner(s)['slots']] == [third['id']]
    confirmed = data(s.client.get(path))['bookings']
    assert [r['id'] for r in confirmed] == [second['id'], first['id']]
    assert [r['id'] for r in data(s.client.get(path, headers=s.auth(2)))['bookings']] == [other['id']]

    response = s.client.put(f'{path}/availability', json={'accepting_bookings': True})
    assert response.headers['cache-control'] == 'no-store'
    assert data(response) == {**empty, 'accepting_bookings': True, 'bookings': confirmed}
    assert 'booking' not in banner(s)['cards']  # No stale manual slot or unimplemented checkout advertised.
    assert data(s.client.get(path))['accepting_bookings'] is True
    assert data(s.client.get(path, headers=s.auth(2)))['accepting_bookings'] is False

    monkeypatch.delenv('BOOKING_SCHEDULE_PREVIEW_ENABLED')
    response = s.client.put(f'{path}/availability', json={'accepting_bookings': False})
    assert data(response) == {**empty, 'bookings': confirmed}
    assert data(s.client.get(path)) == {**empty, 'bookings': confirmed}


def test_booking_management_requires_eligible_host_and_valid_boolean(schedule):
    s = schedule
    path = '/api/host/bookings'
    methods = ((s.client.get, path, {}), (s.client.put, f'{path}/availability',
                                         {'json': {'accepting_bookings': True}}))
    for method, url, kwargs in methods:
        assert method(url, headers={'Authorization': ''}, **kwargs).status_code == 401
        for account in (3, 4, 5, 7):
            assert method(url, headers=s.auth(account), **kwargs).status_code == 403
    for payload in ({}, {'accepting_bookings': 1}, {'accepting_bookings': 'false'},
                    {'accepting_bookings': True, 'host_id': 2}):
        assert s.client.put(f'{path}/availability', json=payload).status_code == 422
