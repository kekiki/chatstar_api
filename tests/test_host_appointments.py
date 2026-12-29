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
            db.add(HostApplication(account_id=8, user_id=108, country='PH', languages='en',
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
    assert data(b.client.get('/api/bookings'))['bookings'] == [row | {'peer_user_id': 101}]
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
    assert b.client.post('/api/bookings', headers=b.auth(winner_index), json=request(b, hour=4)).json()['detail'] == 'booking_existing_appointment'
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
            row = db.execute(text('SELECT sandbox, hold_transaction_id, charged_diamonds, rtc_session_id '
                                  'FROM host_appointments')).one()
            assert row == (True, 42, None, None)
            assert any(index['name'] == 'ix_host_appointments_rtc_session' and index['unique']
                       for index in inspect(db).get_indexes('host_appointments'))
    finally:
        engine.dispose()
