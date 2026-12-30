from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def bookings(monkeypatch, tmp_path):
    settings = {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'booking-test',
                'BOOKING_CHECKOUT_SANDBOX_ENABLED': '1'}
    for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID', 'R2_BUCKET_NAME', 'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN'):
        settings[key] = 'test'
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    from app import database, host_appointments
    from app.models import HostApplication, HostSettlementConfig, User
    from app.models.app_config import AppConfig
    from app.routers import discovery_operations, host_appointments as orders, host_booking_schedule
    from app.security.jwt import create_token
    monkeypatch.setattr(host_appointments, 'ENV_MODE', 'develop')
    monkeypatch.setattr('app.security.jwt.schedule_user_activity', lambda *_args: None)
    at = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    monkeypatch.setattr(host_appointments, 'now', lambda: at)
    path = tmp_path / 'booking-orders.sqlite'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(database, 'AsyncSessionLocal', sessions)
    test_package, main_package = 'com.example.abtest', 'com.chatstar.kekiki'

    @asynccontextmanager
    async def lifespan(_app):
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        async with sessions.begin() as db:
            for index, package, host, review, balance in (
                (1, test_package, True, False, 0), (2, test_package, False, False, 30_000),
                (3, test_package, False, False, 30_000), (4, main_package, False, False, 30_000),
                (5, test_package, True, False, 0), (6, test_package, False, True, 30_000),
                (7, test_package, False, False, 100), (8, main_package, True, False, 99),
                (9, main_package, False, False, 30_000), (10, main_package, False, True, 30_000),
                (11, main_package, True, False, 0),
            ):
                db.add(User(id=index, user_id=100 + index, package_name=package, login_session_id='bookings-sid',
                            is_anchor=host, is_real=True, is_review=review, balance=balance, call_price=2400,
                            nickname=f'User {index}'))
            for package in (test_package, main_package):
                db.add(AppConfig(package_name=package, key='discovery_operations_v2', value=json.dumps({
                    'banners': [{'enabled': True, 'title': 'Booking', 'link_url': '/discovery/booking',
                                 'background_url': 'https://example.test/banner.png'}],
                })))
            db.add(HostSettlementConfig(id=1, call_share_bps=7000, diamonds_per_usd=7000))
            for index in (8, 11):
                db.add(HostApplication(account_id=index, user_id=100 + index, country='PH', languages='en',
                                       status='active', updated_at=at.replace(tzinfo=None)))
        yield
        await engine.dispose()

    async def write():
        async with sessions.begin() as db:
            yield db

    async def read():
        async with sessions() as db:
            yield db

    def auth(index):
        return {'Authorization': 'Bearer ' + create_token({'sub': str(100 + index), 'sid': 'bookings-sid'})}

    app = FastAPI(lifespan=lifespan)
    for module in (orders, host_booking_schedule, discovery_operations):
        app.include_router(module.router)
    app.dependency_overrides.update({database.get_db: write, database.get_db_readonly: read})
    with TestClient(app, headers=auth(2)) as client:
        yield SimpleNamespace(client=client, at=at, path=path, auth=auth, logic=host_appointments,
                              sessions=sessions, orders=orders)


def data(response):
    assert response.status_code == 200, response.text
    return response.json()['data']


def offer(b, index=1, enabled=True):
    return data(b.client.put('/api/host/bookings/availability', headers=b.auth(index),
                             json={'accepting_bookings': enabled}))


def request(b, *, hour=2, offset=0, minutes=3, host=101, price=2400):
    return {'host_user_id': host, 'minutes': minutes, 'expected_minute_price': price,
            'request_key': str(uuid4()), 'starts_at': (b.at + timedelta(hours=hour, minutes=offset)).isoformat()}


def balance(b, index=2):
    with sqlite3.connect(b.path) as db:
        return db.execute('SELECT balance FROM app_users WHERE id=?', (index,)).fetchone()[0]


def test_opt_in_banner_and_separate_guest_management(bookings):
    b = bookings
    path = '/api/discovery/operations'
    header = {'X-Booking-UI': 'checkout'}
    assert data(b.client.get(path, headers=header))['banners'] == []
    assert data(b.client.get('/api/bookings/hosts'))['hosts'] == []
    offer(b)
    assert data(b.client.get(path, headers=header))['banners'][0]['link_url'] == '/discovery/booking'
    assert data(b.client.get(path))['banners'] == []  # Older apps only get published preview slots.
    catalogue = data(b.client.get('/api/bookings/hosts'))
    assert [h['user_id'] for h in catalogue['hosts']] == [101]
    assert catalogue['balance'] == 30_000
    assert data(b.client.get('/api/bookings'))['bookings'] == []

    payload = request(b)
    row = data(b.client.post('/api/bookings', json=payload))
    assert row['status'] == 'reserved' and row['total'] == 7_200
    assert balance(b) == 22_800
    assert data(b.client.post('/api/bookings', json=payload)) == row
    assert data(b.client.get('/api/bookings'))['bookings'] == [row | {'peer_user_id': 101, 'peer_avatar': None, 'server_now': b.at.isoformat()}]
    assert data(b.client.get('/api/bookings', headers=b.auth(3)))['bookings'] == []
    assert b.client.post(f"/api/bookings/{row['id']}/cancel", headers=b.auth(3)).status_code == 404
    assert offer(b, enabled=False)['bookings'][0]['name'] == 'User 2'
    assert data(b.client.get(path, headers=header))['banners'] == []

    cancel = f"/api/bookings/{row['id']}/cancel"
    result = data(b.client.post(cancel))
    assert result['status'] == 'cancelled' and result['resolution'] == 'free_cancel'
    assert data(b.client.post(cancel)) == result
    assert balance(b) == 30_000 and balance(b, 1) == 0
    with sqlite3.connect(b.path) as db:
        assert db.execute('SELECT amount FROM app_transactions ORDER BY id').fetchall() == [(-7200,), (7200,)]


def test_enforces_price_time_balance_and_concurrent_host_overlap(bookings):
    b = bookings
    offer(b)
    for kwargs, problem in (({'price': 2390}, 'booking_price_changed'),
                            ({'hour': 0}, 'slot_time_out_of_range'),
                            ({'hour': 800}, 'slot_time_out_of_range'),
                            ({'host': 105}, 'booking_host_unavailable')):
        response = b.client.post('/api/bookings', json=request(b, **kwargs))
        assert response.json()['detail'] == problem
    assert b.client.post('/api/bookings', headers=b.auth(7), json=request(b)).json()['detail'] == 'booking_insufficient_balance'

    def reserve(index):
        return b.client.post('/api/bookings', headers=b.auth(index), json=request(b, minutes=5, offset=index))

    with ThreadPoolExecutor(2) as workers:
        responses = list(workers.map(reserve, (2, 3)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    loser = next(r for r in responses if r.status_code == 409)
    assert loser.json()['detail'] == 'booking_time_taken'
    winner_index = 2 if responses[0].status_code == 200 else 3
    assert balance(b, winner_index) == 18_000
    later = data(b.client.post('/api/bookings', headers=b.auth(winner_index), json=request(b, hour=4)))
    assert later['status'] == 'reserved' and balance(b, winner_index) == 10_800
    assert b.client.post('/api/bookings', headers=b.auth(5), json=request(b)).status_code == 403


def test_sandbox_is_isolated_from_live_wallets_and_no_show_is_not_inferred(bookings, monkeypatch):
    b = bookings
    offer(b)
    catalogue = data(b.client.get('/api/bookings/hosts', headers=b.auth(4)))
    assert not catalogue['sandbox'] and catalogue['balance'] is None and catalogue['hosts'] == []
    assert b.client.post('/api/bookings', headers=b.auth(4), json=request(b)).status_code == 404
    live_headers = {**b.auth(4), 'X-Booking-UI': 'settlement'}
    assert data(b.client.get('/api/bookings/hosts', headers=live_headers))['hosts'] == []
    response = b.client.post('/api/bookings', headers=live_headers, json=request(b))
    assert response.status_code == 409 and response.json()['detail'] == 'booking_host_unavailable'
    assert balance(b, 4) == 30_000
    assert b.client.post('/api/bookings', headers=b.auth(6), json=request(b)).status_code == 403
    monkeypatch.setattr(b.logic, 'ENV_MODE', 'production')
    assert b.client.post('/api/bookings', json=request(b)).status_code == 404
    monkeypatch.setattr(b.logic, 'ENV_MODE', 'develop')

    row = data(b.client.post('/api/bookings', json=request(b)))
    assert row['free_cancel_until'] == row['starts_at']
    monkeypatch.setattr(b.logic, 'now', lambda: b.at + timedelta(hours=1, minutes=57))
    monkeypatch.delenv('BOOKING_CHECKOUT_SANDBOX_ENABLED')
    response = data(b.client.post(f"/api/bookings/{row['id']}/cancel"))
    assert response['status'] == 'cancelled' and response['resolution'] == 'free_cancel'
    assert balance(b) == 30_000

    monkeypatch.setenv('BOOKING_CHECKOUT_SANDBOX_ENABLED', '1')
    row = data(b.client.post('/api/bookings', json=request(b, hour=4, minutes=10)))
    with sqlite3.connect(b.path) as db:
        db.execute('UPDATE app_users SET call_price=9000 WHERE id=1')
    monkeypatch.setattr(b.logic, 'now', lambda: b.at + timedelta(hours=4, minutes=6))
    b.client.portal.call(b.logic.release_expired_appointments)
    b.client.portal.call(b.logic.release_expired_appointments)
    released = next(r for r in data(b.client.get('/api/bookings'))['bookings'] if r['id'] == row['id'])
    assert released['status'] == 'released' and released['resolution'] == 'no_evidence'
    assert released['total'] == 24_000 and balance(b) == 30_000


@pytest.fixture
def live(bookings, monkeypatch):
    b = bookings
    monkeypatch.setattr(b.logic, 'ENV_MODE', 'production')
    b.clock = [b.at]
    b.online = {104: 'g', 108: 'h', 109: 'g2'}
    b.provider = [True]
    monkeypatch.setattr(b.logic, 'now', lambda: b.clock[0])
    monkeypatch.setattr(b.logic.ws_manager, 'session_presence_key', lambda uid, _sid: b.online.get(uid))

    async def healthy(*_):
        return b.provider[0]

    monkeypatch.setattr(b.orders, 'booking_rtc_healthy', healthy)
    b.headers = lambda uid: {**b.auth(uid), 'X-Booking-UI': 'settlement'}
    b.start = b.at + timedelta(hours=2)
    offer(b, index=8)
    return b


def test_live_guest_can_hold_multiple_nonoverlapping_bookings_with_independent_wallet_entries(live):
    b = live
    offer(b, index=11)
    headers = b.headers(4)
    first_payload = request(b, host=108)
    first = data(b.client.post('/api/bookings', headers=headers, json=first_payload))

    # Check both sides of the interval and the live-only grace period, even
    # when the same guest chooses a different host or another guest picks ours.
    for guest_index, host, offset in ((4, 111, 7), (4, 111, -7), (9, 108, 7)):
        response = b.client.post('/api/bookings', headers=b.headers(guest_index),
                                 json=request(b, host=host, offset=offset))
        assert response.status_code == 409 and response.json()['detail'] == 'booking_time_taken'
    assert balance(b, 4) == 22_800 and balance(b, 9) == 30_000

    # A 3-minute reservation and 5-minute grace block exactly 8 minutes.
    second_payload = request(b, host=111, offset=8)
    second = data(b.client.post('/api/bookings', headers=headers, json=second_payload))
    third = data(b.client.post('/api/bookings', headers=headers, json=request(b, host=108, offset=16)))
    assert data(b.client.post('/api/bookings', headers=headers, json=second_payload)) == second
    rejected = b.client.post('/api/bookings', headers=headers, json=request(b, host=108, hour=4, minutes=5))
    assert rejected.status_code == 409 and rejected.json()['detail'] == 'booking_insufficient_balance'
    assert balance(b, 4) == 8_400
    assert _wallet_ledger(b) == [(-7200,)] * 3

    cancelled = data(b.client.post(f"/api/bookings/{second['id']}/cancel", headers=headers))
    assert cancelled['refunded_diamonds'] == 7_200 and balance(b, 4) == 15_600
    replacement = data(b.client.post('/api/bookings', headers=headers, json=request(b, host=111, offset=8)))
    rows = data(b.client.get('/api/bookings', headers=headers))['bookings']
    assert [(row['id'], row['status']) for row in rows] == [
        (first['id'], 'reserved'), (replacement['id'], 'reserved'), (third['id'], 'reserved'),
        (second['id'], 'cancelled'),
    ]
    assert _wallet_ledger(b) == [(-7200,), (-7200,), (-7200,), (7200,), (-7200,)]


def test_concurrent_guest_overlap_across_different_live_hosts_only_reserves_one(live):
    b = live
    offer(b, index=11)

    def reserve(host):
        return b.client.post('/api/bookings', headers=b.headers(4), json=request(b, host=host))

    with ThreadPoolExecutor(2) as workers:
        responses = list(workers.map(reserve, (108, 111)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert next(r for r in responses if r.status_code == 409).json()['detail'] == 'booking_time_taken'
    rows = data(b.client.get('/api/bookings', headers=b.headers(4)))['bookings']
    assert len(rows) == 1 and balance(b, 4) == 22_800
    assert _wallet_ledger(b) == [(-7200,)]


def test_host_profile_books_only_eligible_hosts_and_shows_own_upcoming_orders(live):
    b = live
    offer(b, index=11)
    with sqlite3.connect(b.path) as db:
        db.execute("UPDATE app_users SET avatar='https://example.test/host.jpg' WHERE id=8")
    headers = b.headers(4)
    path = '/api/bookings/hosts/108'
    upcoming = f'{path}/upcoming'

    def host_data():
        return data(b.client.get(path, headers=headers))

    profile = host_data()
    assert profile['can_book'] and not profile['has_upcoming'] and profile['balance'] == 30_000
    assert profile['hosts'] == [{'user_id': 108, 'name': 'User 8', 'avatar': 'https://example.test/host.jpg',
                                 'minute_price': 2400}]
    assert data(b.client.get(path, headers=b.auth(4)))['hosts'] == []
    assert data(b.client.get('/api/bookings/hosts/101', headers=headers))['hosts'] == []
    first = data(b.client.post('/api/bookings', headers=headers, json=request(b, host=108)))
    cancelled = data(b.client.post('/api/bookings', headers=headers, json=request(b, host=108, hour=4)))
    data(b.client.post(f"/api/bookings/{cancelled['id']}/cancel", headers=headers))
    data(b.client.post('/api/bookings', headers=headers, json=request(b, host=111, hour=5)))

    assert host_data()['has_upcoming']
    rows = data(b.client.get(upcoming, headers=headers))['bookings']
    assert [row['id'] for row in rows] == [first['id']]
    assert rows[0]['peer_user_id'] == 108 and rows[0]['peer_avatar'] == 'https://example.test/host.jpg'
    assert data(b.client.get(upcoming, headers=b.headers(9)))['bookings'] == []
    assert not data(b.client.get(path, headers=b.headers(9)))['has_upcoming']

    offer(b, index=8, enabled=False)
    profile = host_data()
    assert not profile['can_book'] and not profile['hosts'] and profile['has_upcoming']
    b.clock[0] = b.start + timedelta(seconds=1)
    assert not host_data()['has_upcoming']
    assert data(b.client.get(upcoming, headers=headers))['bookings'] == []


def _book(b):
    return data(b.client.post('/api/bookings', headers=b.headers(4), json=request(b, host=108)))


def _ready(b, row, uid):
    return data(b.client.post(f"/api/bookings/{row['id']}/ready", headers=b.headers(uid)))


def _wallet_ledger(b):
    with sqlite3.connect(b.path) as db:
        return db.execute('SELECT amount FROM app_transactions WHERE user_id=104 ORDER BY id').fetchall()


def _earnings(b):
    with sqlite3.connect(b.path) as db:
        return db.execute('SELECT source_key, diamonds, usd_micros FROM host_earnings ORDER BY id').fetchall()


@pytest.mark.parametrize('terminal_status', ['cancelled', 'forfeited', 'released'])
def test_guest_can_delete_only_own_settled_history(live, terminal_status):
    b = live
    headers = b.headers(4)
    avatar = 'https://example.test/host.jpg?size=96'
    with sqlite3.connect(b.path) as db:
        db.execute('UPDATE app_users SET avatar=? WHERE id=8', (avatar,))

    order = _book(b)
    order_path = f"/api/bookings/{order['id']}"
    history_path = f'{order_path}/history'
    active = data(b.client.get('/api/bookings', headers=headers))['bookings'][0]
    assert (active['peer_user_id'], active['peer_avatar']) == (108, avatar)
    pending_delete = b.client.delete(history_path, headers=headers)
    assert pending_delete.status_code == 409 and pending_delete.json()['detail'] == 'booking_not_ended'

    if terminal_status == 'released':
        b.clock[0] = b.start + timedelta(minutes=6)
        b.client.portal.call(b.logic.release_expired_appointments)
    else:
        if terminal_status == 'forfeited':
            b.clock[0] = b.start - timedelta(minutes=1)
        cancelled = data(b.client.post(f'{order_path}/cancel', headers=headers))
        assert (cancelled['peer_user_id'], cancelled['peer_avatar']) == (108, avatar)

    past = data(b.client.get('/api/bookings', headers=headers))['bookings'][0]
    assert (past['status'], past['peer_avatar']) == (terminal_status, avatar)
    assert b.client.delete(history_path, headers=b.headers(9)).status_code == 404
    assert b.client.delete(history_path, headers=b.headers(8)).status_code == 403
    other = data(b.client.post('/api/bookings', headers=headers, json=request(b, host=108, hour=6)))

    def host_list():
        return data(b.client.get('/api/host/bookings', headers=b.auth(8)))['bookings']

    host_before = host_list()
    detail_before = data(b.client.get(order_path, headers=headers))
    wallet_before = (balance(b, 4), _wallet_ledger(b), _earnings(b))

    assert data(b.client.delete(history_path, headers=headers)) is True
    assert data(b.client.delete(history_path, headers=headers)) is True
    assert [row['id'] for row in data(b.client.get('/api/bookings', headers=headers))['bookings']] == [other['id']]
    assert host_list() == host_before
    assert data(b.client.get(order_path, headers=headers)) == detail_before
    assert (balance(b, 4), _wallet_ledger(b), _earnings(b)) == wallet_before


def test_live_booking_defaults_on_and_renders_only_for_eligible_clients(live):
    b = live
    assert b.client.post('/api/bookings', headers=b.auth(4), json=request(b, host=108)).status_code == 404
    assert data(b.client.get('/api/bookings/hosts', headers=b.auth(4)))['hosts'] == []
    assert not data(b.client.get('/api/discovery/operations', headers={**b.auth(4), 'X-Booking-UI': 'checkout'}))['banners']
    discovery = '/api/discovery/operations'
    operations = data(b.client.get(discovery, headers=b.headers(4)))
    assert operations['booking_checkout'] and operations['banners'][0]['link_url'] == '/discovery/booking'
    assert data(b.client.get(discovery, headers=b.headers(10)))['banners'] == []
    assert b.client.post('/api/bookings', headers=b.headers(10), json=request(b, host=108)).status_code == 403
    assert balance(b, 10) == 30_000

    offer(b, index=8, enabled=False)
    operations = data(b.client.get(discovery, headers=b.headers(4)))
    assert not operations['booking_checkout'] and operations['banners'] == []
    assert b.client.post('/api/bookings', headers=b.headers(4), json=request(b, host=108)).status_code == 409
    assert balance(b, 4) == 30_000
    offer(b, index=8)
    catalogue = data(b.client.get('/api/bookings/hosts', headers=b.headers(4)))
    assert not catalogue['sandbox'] and catalogue['can_book'] and catalogue['balance'] == 30_000
    row = _book(b)
    # No recharge history or origin ledger; spend the common balance once.
    assert row['total'] == 7200 and not row['sandbox'] and balance(b, 4) == 22_800
    assert _wallet_ledger(b) == [(-7200,)] and _earnings(b) == [] and balance(b, 8) == 99
    assert b.client.post('/api/bookings', headers=b.headers(9), json=request(b, host=108, offset=4)).status_code == 409
    assert data(b.client.get('/api/host/bookings', headers=b.auth(8)))['bookings'][0]['peer_user_id'] == 104


def test_appointment_reminder_is_one_session_bound_push_before_start(live, monkeypatch):
    import asyncio
    import httpx
    from app import android_push, appointment_reminders

    b = live
    offer(b, index=11)
    with sqlite3.connect(b.path) as db:
        for index in (4, 8, 9, 11):
            db.execute('UPDATE app_users SET firebase_token=? WHERE id=?', (f'token-{index}', index))
        db.execute('UPDATE app_users SET nickname=? WHERE id=4', (' Guest\nName ',))
    order = _book(b)
    cancelled = data(b.client.post('/api/bookings', headers=b.headers(9), json=request(b, host=111)))
    data(b.client.post(f"/api/bookings/{cancelled['id']}/cancel", headers=b.headers(9)))
    busy = data(b.client.post('/api/bookings', headers=b.headers(9), json=request(b, host=111, offset=1)))
    sandbox = data(b.client.post('/api/bookings', headers=b.headers(9), json=request(b, host=111, offset=10)))
    with sqlite3.connect(b.path) as db:
        db.execute("UPDATE host_appointments SET rtc_session_id='test-call' WHERE id=?", (busy['id'],))
        db.execute('UPDATE host_appointments SET sandbox=true WHERE id=?', (sandbox['id'],))
    messages = []

    class PushClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, *, headers, json):
            messages.append(json['message'])
            return httpx.Response(200)

    monkeypatch.setattr(appointment_reminders, 'now', lambda: b.clock[0])
    monkeypatch.setattr(android_push, 'time', lambda: b.clock[0].timestamp())
    monkeypatch.setattr(android_push, 'project_id', lambda: 'fixture')
    monkeypatch.setattr(android_push, '_access_token', lambda: 'Bearer fixture')
    monkeypatch.setattr(android_push.httpx, 'AsyncClient', PushClient)

    async def scan_twice():
        await asyncio.gather(*(appointment_reminders.remind_upcoming_appointments() for _ in range(2)))

    b.clock[0] = b.start - timedelta(minutes=5, seconds=1)
    b.client.portal.call(scan_twice)
    assert not messages
    b.clock[0] = b.start - timedelta(minutes=5)
    b.client.portal.call(scan_twice)
    b.clock[0] += timedelta(minutes=2)
    b.client.portal.call(scan_twice)
    b.clock[0] = b.start + timedelta(minutes=6)
    b.client.portal.call(scan_twice)
    assert messages == [{
        'token': 'token-8',
        'android': {'ttl': '300s', 'priority': 'high'},
        'data': {'kind': 'booking_reminder', 'booking': order['id'], 'guest_name': 'Guest Name',
                 'account': '108', 'session': 'bookings-sid', 'expires_at': str(int(b.start.timestamp()))},
    }]
    assert _detail(b, order, 8)['status'] == 'reserved'
    assert _wallet_ledger(b) == [(-7200,)] and _earnings(b) == []


@pytest.mark.parametrize('event,expected,net', [
    ('free_early', 'free_cancel', 0), ('free_boundary', 'free_cancel', 0),
    ('late_fraction', 'late_cancel_forfeited', 7200), ('late_no_checkin', 'late_cancel_forfeited', 7200),
    ('late_checked', 'late_cancel_forfeited', 7200), ('late_provider_down', 'late_cancel_forfeited', 7200),
    ('late_host_busy', 'late_cancel_forfeited', 7200), ('late_host_dnd', 'late_cancel_forfeited', 7200),
    ('late_host_unpayable', 'host_unavailable', 0), ('host_cancel', 'host_cancelled', 0),
    ('host_waited', 'guest_no_show', 7200), ('guest_waited', 'host_no_show', 0),
    ('both_absent', 'no_evidence', 0), ('both_ready_no_call', 'no_evidence', 0),
    ('host_gap', 'no_evidence', 0), ('host_reconnected', 'no_evidence', 0),
    ('host_provider_down', 'no_evidence', 0),
])
def test_live_automatic_settlement_is_conservative_and_idempotent(live, event, expected, net):
    b = live
    row = _book(b)
    cancel = f"/api/bookings/{row['id']}/cancel"
    assert datetime.fromisoformat(row['free_cancel_until']) == b.start - timedelta(minutes=5)
    if event.startswith('free_'):
        b.clock[0] = b.start - timedelta(minutes=6 if event == 'free_early' else 5)
        if event == 'free_boundary':
            _ready(b, row, 8)  # Exactly five minutes is free even if the host has signed in.
        data(b.client.post(cancel, headers=b.headers(4)))
    elif event.startswith('late_') or event == 'host_cancel':
        b.clock[0] = (b.start - timedelta(minutes=5) + timedelta(milliseconds=1)
                      if event == 'late_fraction' else b.start - timedelta(minutes=3))
        if event in ('late_checked', 'late_host_busy', 'late_host_dnd'):
            _ready(b, row, 8)
        if event == 'late_provider_down':
            b.provider[0] = False
        if event in ('late_host_busy', 'late_host_dnd', 'late_host_unpayable'):
            with sqlite3.connect(b.path) as db:
                if event == 'late_host_busy':
                    db.execute("INSERT INTO realtime_call_billing (session_id, caller_id, callee_id, is_match, price, "
                               "opened, finished, room_closed) VALUES ('busy', 108, 109, false, 2400, true, false, false)")
                elif event == 'late_host_dnd':
                    db.execute('UPDATE app_users SET do_not_disturb_until=? WHERE user_id=108',
                               (int(b.start.timestamp()),))
                else:
                    db.execute('DELETE FROM host_applications WHERE account_id=8')
        headers = b.headers(8 if event == 'host_cancel' else 4)
        result = data(b.client.post(cancel, headers=headers))
        assert data(b.client.post(cancel, headers=headers)) == result
        if net:
            assert result['status'] == 'forfeited'
    else:
        for seconds in range(-1, 301, 15):
            b.clock[0] = b.start + timedelta(seconds=max(seconds, 0))
            if event in ('guest_waited', 'both_ready_no_call'):
                _ready(b, row, 4)
            if event.startswith('host_') or event == 'both_ready_no_call':
                if event == 'host_gap' and 30 < seconds < 120:
                    continue
                if event == 'host_reconnected' and seconds >= 120:
                    b.online[108] = 'new-socket'
                _ready(b, row, 8)
        b.clock[0] = b.start + timedelta(minutes=5, seconds=3)
        if event == 'guest_waited':
            assert _ready(b, row, 4)['settled']
        elif event == 'host_provider_down':
            b.provider[0] = False
            assert b.client.post(f"/api/bookings/{row['id']}/ready", headers=b.headers(8)).status_code == 503
        elif event in ('host_waited', 'host_gap', 'host_reconnected', 'both_ready_no_call'):
            _ready(b, row, 8)
        b.clock[0] = b.start + timedelta(minutes=6)
        b.client.portal.call(b.logic.release_expired_appointments)
        b.client.portal.call(b.logic.release_expired_appointments)
    order = data(b.client.get('/api/bookings', headers=b.headers(4)))['bookings'][0]
    assert (order['resolution'], order['charged_diamonds'], order['refunded_diamonds']) == (expected, net, 7200 - net)
    assert balance(b, 4) == 30_000 - net and balance(b, 8) == 99
    assert _wallet_ledger(b) == ([(-7200,)] if net else [(-7200,), (7200,)])
    assert _earnings(b) == ([(f"booking:{row['id']}", 7200, 720_000)] if net else [])


def test_at_start_cancellation_does_not_turn_into_forfeit(live):
    b = live
    row = _book(b)
    b.clock[0] = b.start
    response = b.client.post(f"/api/bookings/{row['id']}/cancel", headers=b.headers(4))
    assert response.status_code == 409 and response.json()['detail'] == 'booking_started'
    assert _earnings(b) == [] and _wallet_ledger(b) == [(-7200,)]


@pytest.mark.parametrize('observed,claimed,expected', [(77, 77, 3080), (180, 180, 7200), (0, 0, 0)])
def test_booked_rtc_uses_prepayment_never_cards_or_renewal_and_settles_once(live, monkeypatch, observed, claimed, expected):
    b = live
    from app.realtime_billing import RealtimeMeter
    row = _book(b)
    b.clock[0] = b.start
    _ready(b, row, 8)
    assert _ready(b, row, 4)['can_join']
    from app import realtime_billing
    monkeypatch.setattr(realtime_billing, 'now', lambda: b.clock[0].replace(tzinfo=None))
    with sqlite3.connect(b.path) as db:
        db.execute('UPDATE app_users SET call_card_num=2 WHERE user_id=104')
    async def rtc():
        session = uuid4().hex
        call = SimpleNamespace(id=session, appointment_id=row['id'], payer_id=104,
                               caller=104, callee=108, is_match=False, price=1,
                               expected_sessions=('bookings-sid', 'bookings-sid'))
        meter = RealtimeMeter(b.sessions)
        assert await meter.reserve(call) is not False
        assert call.price == 2400
        duplicate = SimpleNamespace(**vars(call))
        duplicate.id = uuid4().hex
        assert await meter.reserve(duplicate) is False
        if observed:
            payment = await meter.open(session)
            assert payment.to_wire(2400, False)['remaining_ms'] == 180_000 and not payment.used_card
            assert await meter.acknowledge(session, 1)
            assert await meter.debit(session) is None
        end = (b.start + timedelta(seconds=observed)).replace(tzinfo=None)
        await meter.finish(session, end, reason='user_manual', booking_media_seconds=claimed)
        await meter.finish(session, end, reason='user_manual', booking_media_seconds=claimed)
    b.client.portal.call(rtc)
    order = data(b.client.get('/api/bookings', headers=b.headers(4)))['bookings'][0]
    assert order['status'] == ('completed' if expected else 'released')
    assert order['charged_diamonds'] == expected and order['refunded_diamonds'] == 7200 - expected
    assert balance(b, 4) == 30_000 - expected and balance(b, 8) == 99
    assert _earnings(b) == ([(f"booking:{row['id']}", expected, expected * 100)] if expected else [])
    with sqlite3.connect(b.path) as db:
        assert db.execute('SELECT call_card_num FROM app_users WHERE user_id=104').fetchone() == (2,)


def test_legacy_appointment_migration_keeps_existing_holds_sandboxed(bookings):
    from sqlalchemy import create_engine, inspect, text
    from app.database import _upgrade_host_appointments

    engine = create_engine('sqlite://')
    try:
        with engine.begin() as db:
            db.execute(text('CREATE TABLE host_appointments (id VARCHAR(32) PRIMARY KEY, hold_transaction_id INTEGER)'))
            db.execute(text("INSERT INTO host_appointments VALUES ('legacy', 42)"))
            _upgrade_host_appointments(db)
            _upgrade_host_appointments(db)
            row = db.execute(text('SELECT sandbox, hold_transaction_id, charged_diamonds, rtc_session_id, '
                                  'guest_history_hidden, host_reminder_claimed_at '
                                  'FROM host_appointments')).one()
            assert row == (True, 42, None, None, False, None)
            assert any(index['name'] == 'ix_host_appointments_rtc_session' and index['unique']
                       for index in inspect(db).get_indexes('host_appointments'))
    finally:
        engine.dispose()


def _book_automatically(b, *, payload=None):
    return data(b.client.post('/api/bookings', headers={**b.headers(4), 'X-Booking-Attendance': 'automatic'},
                              json=payload or request(b, host=108)))


def _detail(b, row, index):
    return data(b.client.get(f"/api/bookings/{row['id']}", headers=b.headers(index)))


def test_confirmed_appointment_creates_one_chat_card_as_the_guest(live, monkeypatch):
    from unittest.mock import AsyncMock
    from app.models import ChatMessage
    from app.models.message import MSG_TYPES
    from sqlalchemy import select

    b = live
    deliver = AsyncMock()
    monkeypatch.setattr(b.logic, 'deliver_pending_chat_messages', deliver)
    payload = request(b, host=108)
    row = _book_automatically(b, payload=payload)
    assert _book_automatically(b, payload=payload)['id'] == row['id']
    assert b.client.post('/api/bookings', headers=b.headers(4), json=request(b, host=108, offset=1)).status_code == 409

    async def stored():
        async with b.sessions() as db:
            return (await db.scalars(select(ChatMessage))).one()

    message = b.client.portal.call(stored)
    assert (message.sender_id, message.receiver_id, message.msg_type, message.replay_on_reconnect) == (104, 108, 'appointment', True)
    assert message.msg_type not in MSG_TYPES
    assert message.to_dict()['type'] == 'text'  # An older client still receives a readable notification.
    assert message.to_dict()['appointment'] == {'id': row['id'], 'starts_at': row['starts_at'], 'minutes': 3}
    deliver.assert_awaited_once_with(108, message_id=message.id)
    assert _detail(b, row, 8)['for_host'] is True
    assert _detail(b, row, 4)['for_host'] is False
    assert b.client.get(f"/api/bookings/{row['id']}", headers=b.headers(9)).status_code == 404
    data(b.client.post(f"/api/bookings/{row['id']}/cancel", headers=b.headers(8)))
    assert _detail(b, row, 4)['status'] == 'cancelled'


@pytest.mark.parametrize('event', ['full', 'late', 'reconnect', 'stale_final', 'rtc_outage', 'other_call'])
def test_automatic_attendance_charges_only_with_continuous_current_evidence(live, monkeypatch, event):
    from app.models.call_audit import CallAudit

    b = live
    row = _book_automatically(b)
    monkeypatch.setattr(b.logic.ws_manager, 'online_user_ids', lambda: set(b.online))
    presence = {'key': 'foreground-1', 'at': None}
    monkeypatch.setattr(b.logic.ws_manager, 'foreground_evidence',
                        lambda uid, _: (presence['key'], presence['at']) if uid == 108 and presence['at'] is not None else None)

    async def healthy():
        return b.provider[0]

    if event == 'other_call':
        async def add_call():
            async with b.sessions.begin() as db:
                t = b.start.replace(tzinfo=None) + timedelta(seconds=103)
                db.add(CallAudit(user_id=109, anchor_id=108, call_type='real', dialed_by='user',
                                 dialed_at=t, ended_at=t + timedelta(seconds=1)))
        b.client.portal.call(add_call)

    for sec in range(-10, 301, 10):
        b.clock[0] = b.start + timedelta(seconds=sec)
        if event == 'late' and sec <= 0:
            continue
        if event == 'rtc_outage':
            b.provider[0] = sec != 120
        if event == 'reconnect' and sec == 120:
            presence['key'] = 'foreground-2'
        if event != 'stale_final' or sec < 300:
            presence['at'] = b.clock[0].timestamp()
        b.client.portal.call(b.logic.observe_automatic_appointments, healthy)

    if event == 'stale_final':
        assert _detail(b, row, 4)['attendance'] == 'settling'
    b.clock[0] += timedelta(seconds=b.logic.AUTO_FINAL_GRACE)
    b.client.portal.call(b.logic.release_expired_appointments)
    b.client.portal.call(b.logic.release_expired_appointments)
    result = _detail(b, row, 4)
    charge = 7200 if event == 'full' else 0
    assert result['resolution'] == ('guest_no_show' if charge else 'no_evidence')
    assert (result['charged_diamonds'], result['refunded_diamonds']) == (charge, 7200 - charge)
    assert balance(b, 4) == 30_000 - charge
    assert _wallet_ledger(b) == ([(-7200,)] if charge else [(-7200,), (7200,)])


def test_guest_calls_without_ready_and_unanswered_call_refunds(live, monkeypatch):
    from app.realtime_billing import RealtimeMeter

    b = live
    monkeypatch.setattr(b.logic.ws_manager, 'foreground_evidence',
                        lambda uid, _: ('foreground', b.clock[0].timestamp()) if uid in b.online else None)
    row = _book_automatically(b)
    b.clock[0] = b.start - timedelta(minutes=4)
    assert _detail(b, row, 8)['attendance'] == 'waiting_guest'
    assert _detail(b, row, 4)['attendance'] == 'scheduled'
    b.clock[0] = b.start
    b.online.pop(108)
    assert _detail(b, row, 4)['attendance'] == 'host_offline'
    b.online[108] = 'late-host'
    with sqlite3.connect(b.path) as db:
        db.execute('UPDATE app_users SET do_not_disturb_until=? WHERE id=8', (int(b.start.timestamp()) + 120,))
    assert _detail(b, row, 4)['attendance'] == 'host_busy'
    b.clock[0] += timedelta(seconds=120)
    assert _detail(b, row, 4)['attendance'] == 'call'

    async def rtc():
        call = SimpleNamespace(id=uuid4().hex, appointment_id=row['id'], payer_id=104,
                               caller=104, callee=108, is_match=False, price=0,
                               expected_sessions=('bookings-sid', 'bookings-sid'))
        meter = RealtimeMeter(b.sessions)
        assert await meter.reserve(call) is not False
        assert call.price == 2400
        await meter.finish(call.id, b.clock[0].replace(tzinfo=None), reason='no_answer', booking_media_seconds=0)

    b.client.portal.call(rtc)
    assert _detail(b, row, 4)['refunded_diamonds'] == 7200
    assert _earnings(b) == []


def test_background_android_booked_host_is_callable_but_not_wait_proof(live, monkeypatch):
    from app.realtime_billing import RealtimeMeter

    b = live
    row = _book_automatically(b)
    b.clock[0] = b.start
    b.online[108] = 'android-host'
    monkeypatch.setattr(b.logic.ws_manager, 'foreground_evidence', lambda *_: None)
    assert _detail(b, row, 4)['attendance'] == 'host_offline'  # iOS / old build: unchanged
    monkeypatch.setattr(b.logic.ws_manager, 'has_android_call_alerts', lambda user, _: user == 108)
    assert _detail(b, row, 4)['attendance'] == 'call'
    assert _detail(b, row, 8)['attendance'] == 'waiting_guest'  # not the earnings countdown

    async def rtc():
        call = SimpleNamespace(id=uuid4().hex, appointment_id=row['id'], payer_id=104,
                               caller=104, callee=108, is_match=False, price=0,
                               expected_sessions=('bookings-sid', 'bookings-sid'))
        meter = RealtimeMeter(b.sessions)
        assert await meter.reserve(call) is not False
        await meter.finish(call.id, b.clock[0].replace(tzinfo=None), reason='no_answer', booking_media_seconds=0)

    b.client.portal.call(rtc)
    assert _detail(b, row, 4)['refunded_diamonds'] == 7200
    assert _earnings(b) == []


def test_foreground_wait_proof_is_distinct_from_socket_presence(bookings, monkeypatch):
    from app import ws_manager as socket_module

    clock = [1000]
    monkeypatch.setattr(socket_module, 'time', lambda: clock[0])

    async def exercise():
        manager = socket_module.WSManager()
        ws = object()
        await manager.connect(108, ws, 'active')
        assert manager.foreground_evidence(108, 'active') is None
        manager.observe_foreground(108, 'stale', ws, 'start')
        assert manager.foreground_evidence(108, 'active') is None
        manager.enable_android_call_alerts(108, 'stale', ws)
        assert not manager.has_android_call_alerts(108, 'active')
        manager.enable_android_call_alerts(108, 'active', ws)
        manager.observe_foreground(108, 'active', ws, 'start')
        original_key, timestamp = manager.foreground_evidence(108, 'active')
        assert timestamp == 1000
        clock[0] += 30
        manager.observe_foreground(108, 'active', ws, 'pulse')
        assert manager.foreground_evidence(108, 'active') == (original_key, clock[0])
        clock[0] += 36
        assert manager.is_session_online(108, 'active')
        assert manager.foreground_evidence(108, 'active') is None
        manager.observe_foreground(108, 'active', ws, 'pulse')
        assert manager.foreground_evidence(108, 'active')[0] != original_key
        manager.observe_foreground(108, 'active', ws, 'stop')
        assert manager.has_android_call_alerts(108, 'active')
        assert manager.foreground_evidence(108, 'active') is None
        manager.observe_foreground(108, 'active', ws, 'start')
        await manager.disconnect(108, ws)
        assert not manager.has_android_call_alerts(108, 'active')
        assert manager.foreground_evidence(108, 'active') is None

    bookings.client.portal.call(exercise)
