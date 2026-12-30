from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import null

from test_user_activity import activity_api  # noqa: F401 - shared authenticated API fixture


ONLINE_TASK_SUPPORT = {'X-ChatStar-Online-Task': '1'}


def send_phase(socket, phase):
    socket.send_json({'action': 'task_online', 'data': {'phase': phase, 'minutes': 999}})
    socket.send_json({'action': 'ping'})  # Confirmation that the signal was processed.
    assert socket.receive_json()['event'] == 'error'


def test_online_milestones_are_independent_and_rewards_follow_audience(activity_api, monkeypatch):
    from app.models import HostApplication, HostSettlementConfig, Task
    from app.routers.tasks import add_task_progress

    api = activity_api
    api.clock.now = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
    monkeypatch.setattr('app.task_online_time.now', lambda: api.clock.now)
    monkeypatch.setattr('app.routers.tasks.now', lambda: api.clock.now)
    host_headers = {'Authorization': f'Bearer {api.token(43)}'}
    api.query('UPDATE app_users SET is_real=1, balance=0')
    api.query("UPDATE app_users SET host_task_timezone='America/Sao_Paulo', host_task_timezone_set_at_ms=? WHERE user_id=43",
              (int(api.clock.now.timestamp() * 1000),))
    host_id = api.query('SELECT id FROM app_users WHERE user_id=43')[0][0]

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                HostSettlementConfig(id=1, diamonds_per_usd=1000, gift_share_bps=4000, net_revenue_bps=8000),
                HostApplication(account_id=host_id, user_id=43, status='active', country='US', languages='English',
                                updated_at=api.clock.now.replace(tzinfo=None)),
                Task(id=10, category=1, type='online_duration', num=1, reward_diamonds=500),
                Task(id=20, category=1, type='online_duration', num=1, audience='host', reward_diamonds=1000),
                Task(id=21, category=1, type='online_duration', num=2, audience='host', reward_diamonds=2000),
                Task(id=30, category=2, type='rate_app', num=1, audience='host', reward_diamonds=100),
                Task(id=31, category=2, type='rate_app', num=1, reward_diamonds=100),
            ])
            await db.flush()
            assert await add_task_progress(db, 43, 'online_duration', 1000) == []
            assert [r.task_id for r in await add_task_progress(db, 43, 'rate_app')] == [30]

    api.client.portal.call(seed)

    def tasks(headers):
        result = api.client.get('/api/user/tasks', headers={**headers, **ONLINE_TASK_SUPPORT})
        assert result.status_code == 200, result.text
        return [(item['id'], item['progress'], item['status']) for item in result.json()['data']['daily']]

    def claim(task_id, headers):
        return api.client.post('/api/user/task/receive', headers=headers, json={'task_id': task_id})

    assert tasks(api.headers) == [(10, 0, 0)]
    assert tasks(host_headers) == [(20, 0, 0), (21, 0, 0)]
    assert claim(20, api.headers).status_code == 404
    assert claim(10, host_headers).status_code == 404
    assert claim(20, host_headers).json()['code'] == 400
    assert api.client.post('/api/user/task/report', headers=host_headers,
                           json={'type': 'online_duration', 'num': 1440}).json()['code'] == 400

    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(43)}') as host_socket:
        with api.client.websocket_connect(f'/api/ws/connect?token={api.token(42)}') as user_socket:
            for socket in (host_socket, user_socket):
                send_phase(socket, 'start')
            for _ in range(2):
                api.clock.now += timedelta(seconds=30)
                for socket in (host_socket, user_socket):
                    send_phase(socket, 'pulse')
            assert tasks(host_headers) == [(20, 1, 1), (21, 1, 0)]
            assert claim(21, host_headers).json()['code'] == 400
            assert claim(10, api.headers).json()['data']['credited_to_host_income'] is False
            assert claim(20, host_headers).json()['data']['credited_to_host_income'] is True
            assert claim(20, host_headers).json()['code'] == 400
            for _ in range(2):
                api.clock.now += timedelta(seconds=30)
                send_phase(host_socket, 'pulse')
            assert tasks(host_headers) == [(20, 1, 2), (21, 2, 1)]
            api.query("UPDATE host_applications SET status='paused'")
            assert claim(21, host_headers).status_code == 409
            api.query("UPDATE host_applications SET status='active'")
            with ThreadPoolExecutor(max_workers=2) as workers:
                a = workers.submit(claim, 21, host_headers)
                b = workers.submit(claim, 21, host_headers)
                assert sorted(r.result().json()['code'] for r in (a, b)) == [200, 400]
            assert tasks(host_headers) == [(20, 1, 2), (21, 2, 2)]

    assert api.query('SELECT balance FROM app_users ORDER BY user_id') == [(500,), (0,)]
    assert api.query('SELECT kind, diamonds, usd_micros, guild_membership_id FROM host_earnings ORDER BY id') == [
        ('task', 1000, 1_000_000, None), ('task', 2000, 2_000_000, None),
    ]
    income = api.client.get('/api/host/income', headers=host_headers).json()['data']
    assert income['unbilled_diamonds'] == 3000 and income['unbilled_cents'] == 300
    assert [entry['kind'] for entry in income['earnings']] == ['task', 'task']
    api.clock.now += timedelta(days=1)
    assert tasks(host_headers) == [(20, 0, 0), (21, 0, 0)]
    assert claim(20, host_headers).json()['code'] == 400


def test_online_clock_splits_midnight_and_ignores_overlap_and_background(activity_api, monkeypatch):
    api = activity_api
    api.clock.now = datetime(2026, 1, 1, 15, 59, 45, tzinfo=timezone.utc)
    monkeypatch.setattr('app.task_online_time.now', lambda: api.clock.now)
    endpoint = f'/api/ws/connect?token={api.token(42)}'
    with api.client.websocket_connect(endpoint) as a, api.client.websocket_connect(endpoint) as b:
        for socket in (a, b):
            send_phase(socket, 'start')
        api.clock.now += timedelta(seconds=30)
        for socket in (a, b):
            send_phase(socket, 'pulse')
        api.clock.now += timedelta(seconds=5)
        for socket in (a, b):
            send_phase(socket, 'stop')
        api.clock.now += timedelta(seconds=30)
        send_phase(a, 'start')
        api.clock.now += timedelta(seconds=60)
        send_phase(a, 'pulse')  # Gap too large to count.
        api.clock.now += timedelta(seconds=30)
        send_phase(a, 'pulse')
    # Reconnecting does not credit time before the first signal.
    api.clock.now += timedelta(seconds=10)
    with api.client.websocket_connect(endpoint) as socket:
        send_phase(socket, 'pulse')
        api.clock.now += timedelta(seconds=30)
        send_phase(socket, 'pulse')
    assert api.query('SELECT task_date, online_ms FROM daily_task_online_time ORDER BY task_date') == [
        ('2026-01-01', 15000), ('2026-01-02', 50000),
    ]


def test_host_daily_tasks_auto_use_the_account_local_day(activity_api, monkeypatch):
    from app.models import HostApplication, HostSettlementConfig, Task, TaskRecord
    from app.models.task import DailyTaskOnlineTime

    api = activity_api
    # UTC and Beijing are already January 2. In São Paulo it is still January 1.
    api.clock.now = datetime(2026, 1, 2, 2, 58, 50, tzinfo=timezone.utc)
    monkeypatch.setattr('app.task_online_time.now', lambda: api.clock.now)
    monkeypatch.setattr('app.routers.tasks.now', lambda: api.clock.now)
    headers = {'Authorization': f'Bearer {api.token(43)}'}
    api.query("UPDATE app_users SET is_real=1, country='Unknown Country' WHERE user_id=43")
    host_id = api.query('SELECT id FROM app_users WHERE user_id=43')[0][0]
    local_day = datetime(2026, 1, 1).date()

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                HostSettlementConfig(id=1, diamonds_per_usd=1000),
                HostApplication(account_id=host_id, user_id=43, status='active', country='Vietnam', languages='Vietnamese',
                                updated_at=api.clock.now.replace(tzinfo=None)),
                Task(id=20, category=1, type='online_duration', num=1, audience='host', reward_diamonds=1000),
                Task(id=21, category=1, type='rate_app', num=2, audience='host', reward_diamonds=1000),
                # Old host progress left by a rollout using a different calendar.
                TaskRecord(user_id=43, task_id=21, category=1, status=1, progress=2, task_date=local_day),
                DailyTaskOnlineTime(user_id=43, task_date=local_day, audience='host', online_ms=1800000,
                                    last_end_ms=int(api.clock.now.timestamp() * 1000) - 1),
            ])

    api.client.portal.call(seed)

    def tasks():
        result = api.client.get('/api/user/tasks', headers={**headers, **ONLINE_TASK_SUPPORT})
        assert result.status_code == 200, result.text
        return [(item['id'], item['progress'], item['status']) for item in result.json()['data']['daily']]

    def claim(task_id):
        return api.client.post('/api/user/task/receive', headers=headers, json={'task_id': task_id})

    def report():
        return api.client.post('/api/user/task/report', headers=headers, json={'type': 'rate_app'})

    assert tasks() == []
    assert claim(20).status_code == 409
    assert report().json()['code'] == 200
    assert api.query('SELECT task_date FROM app_task_records') == [('2026-01-01',)]

    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(43)}') as socket:
        send_phase(socket, 'start')
        api.clock.now += timedelta(seconds=10)
        cutover = int(api.clock.now.timestamp() * 1000)
        api.query("UPDATE app_users SET country='巴西' WHERE user_id=43")
        assert tasks() == [(20, 0, 0), (21, 0, 0)]
        assert api.query('SELECT host_task_timezone, host_task_timezone_set_at_ms FROM app_users WHERE user_id=43') == [
            ('America/Sao_Paulo', cutover),
        ]
        assert claim(21).json()['code'] == 400
        assert report().json()['code'] == 200
        assert tasks() == [(20, 0, 0), (21, 1, 0)]
        assert report().json()['code'] == 200
        assert claim(21).json()['code'] == 200
        # Profile correction after initialization doesn't change today's calendar
        # or allow a second award (in Vietnam it is already the next day).
        assert api.client.post('/api/user/updateInfo', headers=headers, json={'country_code': 'VN'}).json()['code'] == 200
        assert tasks() == [(20, 0, 0), (21, 2, 2)]
        assert claim(21).json()['msg'] == '奖励已领取过了'
        api.clock.now += timedelta(seconds=20)
        send_phase(socket, 'pulse')
        api.clock.now += timedelta(seconds=30)
        send_phase(socket, 'pulse')
        api.clock.now += timedelta(seconds=10)
        send_phase(socket, 'pulse')  # Exactly local midnight: the interval ended on the previous day.
        assert tasks() == [(20, 0, 0), (21, 0, 0)]
        assert claim(20).json()['code'] == 400
        assert report().json()['code'] == 200
        api.clock.now += timedelta(seconds=30)
        send_phase(socket, 'stop')

    assert api.query('SELECT task_date, online_ms FROM daily_task_online_time ORDER BY task_date') == [
        ('2026-01-01', 60_000), ('2026-01-02', 30_000),
    ]
    assert api.query('SELECT task_date, status FROM app_task_records ORDER BY task_date') == [
        ('2026-01-01', 2), ('2026-01-02', 0),
    ]
    assert api.query('SELECT source_key, usd_micros FROM host_earnings') == [(f'task:{host_id}:21:2026-01-01', 1_000_000)]
    assert api.query('SELECT country, host_task_timezone, host_task_timezone_set_at_ms FROM app_users WHERE user_id=43') == [
        ('Vietnam', 'America/Sao_Paulo', cutover),
    ]


def test_day_segmentation_counts_real_elapsed_time_through_dst_and_skipped_midnight(activity_api):
    from zoneinfo import ZoneInfo

    from app.task_online_time import _day_segments, epoch_ms

    def segments(zone, utc_transition):
        mid = epoch_ms(datetime.fromisoformat(utc_transition))
        return [(day.isoformat(), stop - start) for day, start, stop
                in _day_segments(mid - 15_000, mid + 15_000, ZoneInfo(zone))]

    # Santiago jumps from Saturday 23:59:59 straight to Sunday 01:00:00.
    assert segments('America/Santiago', '2026-09-06T04:00:00+00:00') == [
        ('2026-09-05', 15_000), ('2026-09-06', 15_000),
    ]
    # Returning from daylight saving repeats an hour; it doesn't duplicate time
    # or move the heartbeat to another civil day in New York.
    assert segments('America/New_York', '2026-11-01T06:00:00+00:00') == [('2026-11-01', 30_000)]
    assert segments('America/New_York', '2026-03-08T07:00:00+00:00') == [('2026-03-08', 30_000)]


@pytest.mark.parametrize(('country', 'expected'), [
    ('US', 'America/New_York'), (' united states ', 'America/New_York'),
    ('BR', 'America/Sao_Paulo'), ('巴西', 'America/Sao_Paulo'), ('越南', 'Asia/Ho_Chi_Minh'),
    ('ca', 'America/Toronto'), ('Australia', 'Australia/Sydney'),
    ('', None), (None, None), ('Unrecognized', None),
])
def test_country_timezone_normalizes_profile_values(activity_api, country, expected):
    from app.host_task_timezone import country_task_zone

    assert getattr(country_task_zone(country), 'key', None) == expected


def test_backfill_uses_profile_country_and_preserves_existing_calendars(activity_api, monkeypatch):
    from app.host_task_timezone import backfill_host_task_timezones
    from app.models import User

    api = activity_api
    api.query("UPDATE app_users SET is_real=1, country='United States' WHERE user_id=43")

    async def backfill():
        async with api.sessions.begin() as db:
            conn = await db.connection()
            await conn.run_sync(backfill_host_task_timezones)

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, is_real=True, country='AU',
                     host_task_timezone='Australia/Perth', host_task_timezone_set_at_ms=99),
                User(user_id=45, is_anchor=True, is_real=True, country=''),
                User(user_id=46, is_anchor=True, is_real=False, country='US'),
                User(user_id=47, is_anchor=True, is_real=True, country='AU', host_task_timezone_set_at_ms=10),
            ])

    api.client.portal.call(seed)
    monkeypatch.setattr('app.host_task_timezone.time_ns', lambda: 100_000_000)
    api.client.portal.call(backfill)
    api.query("UPDATE app_users SET country='VN' WHERE user_id IN (43, 45)")
    monkeypatch.setattr('app.host_task_timezone.time_ns', lambda: 200_000_000)
    api.client.portal.call(backfill)

    assert api.query('SELECT user_id, host_task_timezone, host_task_timezone_set_at_ms FROM app_users ORDER BY user_id') == [
        (42, None, None),
        (43, 'America/New_York', 100),
        (44, 'Australia/Perth', 99),
        (45, 'Asia/Ho_Chi_Minh', 200),
        (46, None, None),
        (47, None, 10),
    ]


def test_heartbeat_initializes_new_host_even_without_opening_tasks(activity_api, monkeypatch):
    api = activity_api
    monkeypatch.setattr('app.task_online_time.now', lambda: api.clock.now)
    api.query("UPDATE app_users SET is_real=1, country='VN' WHERE user_id=43")
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(43)}') as socket:
        send_phase(socket, 'start')
        api.clock.now += timedelta(seconds=30)
        send_phase(socket, 'pulse')
        assert api.query('SELECT host_task_timezone, host_task_timezone_set_at_ms FROM app_users WHERE user_id=43') == [
            ('Asia/Ho_Chi_Minh', int(api.clock.now.timestamp() * 1000)),
        ]
        assert api.query('SELECT online_ms FROM daily_task_online_time') == []
        api.clock.now += timedelta(seconds=30)
        send_phase(socket, 'pulse')
    assert api.query('SELECT online_ms FROM daily_task_online_time') == [(30_000,)]


@pytest.mark.parametrize('first_action', ['report', 'receive'])
def test_daily_task_actions_initialize_calendar_without_task_list(activity_api, monkeypatch, first_action):
    from app.models import Task

    api = activity_api
    monkeypatch.setattr('app.routers.tasks.now', lambda: api.clock.now)
    api.query("UPDATE app_users SET is_real=1, country='Indonesia' WHERE user_id=43")
    headers = {'Authorization': f'Bearer {api.token(43)}'}

    async def seed():
        async with api.sessions.begin() as db:
            db.add(Task(id=20, category=1, type='rate_app', num=1, audience='host', reward_diamonds=1000))

    api.client.portal.call(seed)
    payload = {'type': 'rate_app'} if first_action == 'report' else {'task_id': 20}
    response = api.client.post(f'/api/user/task/{first_action}', headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()['code'] == (200 if first_action == 'report' else 400)
    assert api.query('SELECT host_task_timezone FROM app_users WHERE user_id=43') == [('Asia/Jakarta',)]
    assert api.query('SELECT task_date, progress, status FROM app_task_records') == (
        [('2026-01-01', 1, 1)] if first_action == 'report' else []
    )


@pytest.mark.parametrize(('user_id', 'audience'), [(42, 'user'), (43, 'host')])
def test_online_tasks_are_hidden_from_clients_without_explicit_support(activity_api, user_id, audience):
    from app.models import Task

    api = activity_api
    if audience == 'host':
        api.query("UPDATE app_users SET is_real=1, country='VN' WHERE user_id=43")

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                Task(id=10, category=0, type=null(), num=1, audience=audience, reward_diamonds=100),
                Task(id=20, category=1, type='rate_app', num=1, audience=audience, reward_diamonds=200),
                Task(id=30, category=1, type='online_duration', num=30, audience=audience, reward_diamonds=1000),
            ])

    api.client.portal.call(seed)
    headers = {'Authorization': f'Bearer {api.token(user_id)}'}
    for capability in ({}, {'X-ChatStar-Online-Task': '0'}, ONLINE_TASK_SUPPORT):
        response = api.client.get('/api/user/tasks', headers={**headers, **capability})
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        payload = response.json()['data']
        assert [(item['id'], item['type']) for item in payload['signin']['items']] == [(10, None)]
        assert [item['id'] for item in payload['daily']] == ([20, 30] if capability == ONLINE_TASK_SUPPORT else [20])


def test_online_task_and_checkin_rewards_do_not_earn_guild_commission(activity_api, monkeypatch):
    from app.models import HostApplication, HostGuild, HostGuildMembership, HostSettlementConfig, Task
    from app.models.task import DailyTaskOnlineTime

    api = activity_api
    api.clock.now = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
    monkeypatch.setattr('app.routers.tasks.now', lambda: api.clock.now)
    at = api.clock.now.replace(tzinfo=None)
    epoch = int(api.clock.now.timestamp() * 1000)
    host_headers = {'Authorization': f'Bearer {api.token(43)}'}
    api.query('UPDATE app_users SET is_real=1, balance=0')
    api.query("UPDATE app_users SET host_task_timezone='Asia/Shanghai', host_task_timezone_set_at_ms=? WHERE user_id=43", (epoch - 61_000,))
    host_id = api.query('SELECT id FROM app_users WHERE user_id=43')[0][0]

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                HostSettlementConfig(id=1, diamonds_per_usd=1000),
                HostApplication(account_id=host_id, user_id=43, status='active', country='VN', languages='Vietnamese', updated_at=at),
                HostGuild(id=1, name='Team', paypal_email='team@example.org', verified_by='ops', verified_at=at),
                Task(id=1, category=0, num=1, audience='user', reward_diamonds=200),
                Task(id=2, category=0, num=1, audience='host', reward_diamonds=300),
                Task(id=3, category=1, num=1, type='online_duration', audience='host', reward_diamonds=600),
                DailyTaskOnlineTime(user_id=43, task_date=at.date(), audience='host', online_ms=60_000, last_end_ms=epoch),
            ])
            await db.flush()
            db.add(HostGuildMembership(id=2, guild_id=1, host_account_id=host_id, host_user_id=43,
                                       mode='platform_split', host_bps=10_000, guild_commission_bps=1000,
                                       host_paypal='host@example.org', guild_paypal='team@example.org',
                                       contract_reference='signed', started_at=at, started_by='ops'))

    api.client.portal.call(seed)
    for headers, diamonds in ((api.headers, 200), (host_headers, 300)):
        result = api.client.post('/api/user/signin', headers=headers)
        assert result.json()['data']['reward_diamonds'] == diamonds, result.text
        assert api.client.post('/api/user/signin', headers=headers).json()['code'] == 400
    def claim():
        return api.client.post('/api/user/task/receive', headers={**host_headers, **ONLINE_TASK_SUPPORT}, json={'task_id': 3})

    assert claim().json()['data']['reward_diamonds'] == 600
    assert claim().json()['code'] == 400
    assert api.query('SELECT balance FROM app_users ORDER BY user_id') == [(200,), (0,)]
    assert api.query('''SELECT e.diamonds, a.recipient_kind, a.usd_micros FROM host_earning_allocations a
                        JOIN host_earnings e ON e.id=a.earning_id ORDER BY e.diamonds, a.recipient_kind''') == [
        (300, 'host', 300_000), (600, 'host', 600_000),
    ]
    data = api.client.get('/api/host/income', headers=host_headers).json()['data']['guild']
    assert data['current']['commission_bps'] == 1000
    assert data['unbilled_cents'] == 90
    assert sorted(item['host_usd_micros'] for item in data['earnings']) == [300_000, 600_000]
