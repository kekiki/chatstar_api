import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.websockets import WebSocketDisconnect


@pytest.fixture
def activity_api(tmp_path, monkeypatch, request):
    monkeypatch.setenv("ENV_MODE", "develop")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    for key in ("R2_ACCESS_KEY", "R2_SECRET_KEY", "R2_ACCOUNT_ID", "R2_BUCKET_NAME",
                "R2_ENDPOINT", "R2_PUBLIC_DOMAIN"):
        monkeypatch.setenv(key, "test")

    from app import activity, database
    from app.models import AppList, User
    from app.routers import admin_presence, auth, call_summary, calls, chat, gifts, hosts, social, tasks, user_feedback, users
    from app.security import create_token

    path = tmp_path / "activity.sqlite"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}", pool_size=getattr(request, "param", 1), max_overflow=0, pool_timeout=0.2,
    )
    sessions = async_sessionmaker(engine, autoflush=False)
    for module in (activity, database, chat):
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(activity, "_tracked_date", None)
    monkeypatch.setattr(activity, "_tracked_users", set())
    monkeypatch.setattr(chat, "solicit_chat_task", AsyncMock())

    # 23:59 in Shanghai; advancing two minutes crosses its date boundary.
    clock = SimpleNamespace(now=datetime(2026, 1, 1, 15, 59, tzinfo=timezone.utc))
    monkeypatch.setattr(activity, "datetime", SimpleNamespace(now=lambda tz: clock.now.astimezone(tz)))

    @asynccontextmanager
    async def lifespan(_):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(database.Base.metadata.create_all)
            async with sessions.begin() as db:
                db.add_all([
                    AppList(package_name="com.example.activity"),
                    User(user_id=42, is_anchor=False, is_reward_received=True, login_session_id="fixture"),
                    User(user_id=43, is_anchor=True, is_reward_received=True, login_session_id="fixture"),
                ])
            yield
        finally:
            await engine.dispose()

    def query(sql, params=()):
        with closing(sqlite3.connect(path)) as conn, conn:
            return conn.execute(sql, params).fetchall()

    def rows():
        return query("SELECT stat_date, user_id FROM daily_user_activity ORDER BY stat_date, user_id")

    def token(user_id):
        return create_token({"sub": str(user_id), "sid": "fixture"})

    app = FastAPI(lifespan=lifespan)
    for router in (admin_presence, auth, call_summary, calls, chat, gifts, hosts, social, tasks, user_feedback, users):
        app.include_router(router.router)
    with TestClient(app, client=("2001:db8::42", 12345)) as client:
        yield SimpleNamespace(client=client, activity=activity, clock=clock, query=query, rows=rows, sessions=sessions,
                              token=token, headers={"Authorization": f"Bearer {token(42)}"})


def test_login_and_saved_session_report_version_without_rewriting_registration(activity_api, monkeypatch):
    api = activity_api
    timestamp = 1700000000
    monkeypatch.setattr('app.client_app_version.time', lambda: timestamp)
    registration_agent = 'ChatStar,1.0.0,100,Phone,15,Brand,Brand'
    login_headers = {'device-id': 'test-device', 'package-name': 'com.example.activity'}
    registered = api.client.post('/api/auth/loginGuest', headers={**login_headers, 'user-agent': registration_agent})
    assert registered.status_code == 200, registered.text
    original = registered.json()['data']
    user_id = original['user']['user_id']
    assert api.client.post('/api/user/updateInfo', json={'country_code': 'CA', 'language_code': 'vi'},
                           headers={'Authorization': original['accessToken']}).status_code == 200

    def saved_version():
        return api.query('SELECT last_app_version, last_app_build_number, last_app_version_reported_at '
                         'FROM app_users WHERE user_id = ?', (user_id,))[0]

    assert saved_version() == ('1.0.0', '100', timestamp)
    timestamp += 1
    login = api.client.post('/api/auth/loginGuest', headers={**login_headers,
                            'user-agent': 'ChatStar,1.1.0,110,Phone,15,Brand,Brand', 'user-languageCode': 'en'})
    assert login.status_code == 200, login.text
    assert login.json()['data']['user']['user_id'] == user_id
    assert saved_version() == ('1.1.0', '110', timestamp)

    timestamp += 1
    startup = {'Authorization': login.json()['data']['accessToken'], 'user-agent': 'ChatStar,1.2.0,120'}
    assert api.client.get('/api/user/info', headers=startup).status_code == 200
    assert saved_version() == ('1.1.0', '110', timestamp - 1)
    assert api.client.post('/api/user/reportAppVersion', headers=startup).status_code == 200
    assert saved_version() == ('1.2.0', '120', timestamp)

    timestamp += 1
    for invalid_agent in ('', 'Mozilla/5.0', f'ChatStar,{"x" * 65},999', 'ChatStar,9.0,invalid build'):
        assert api.client.post('/api/user/reportAppVersion', headers={**startup, 'user-agent': invalid_agent}).status_code == 200
    assert api.client.post('/api/user/reportAppVersion', headers={**startup, 'Authorization': original['accessToken'],
                           'user-agent': 'ChatStar,9.0,999'}).status_code == 401
    assert api.client.post('/api/user/reportAppVersion').status_code == 401
    assert saved_version() == ('1.2.0', '120', timestamp - 1)
    assert api.query('SELECT agent, ip, country, language_code, device_id, package_name FROM app_users WHERE user_id = ?',
                     (user_id,)) == [(registration_agent, '2001:db8::42', 'Canada', 'vi', 'test-device', 'com.example.activity')]


def test_user_country_filter_matches_english_legacy_and_country_code(activity_api):
    from app.models import User

    api = activity_api

    async def seed_countries():
        async with api.sessions.begin() as db:
            db.add_all([User(user_id=user_id, is_anchor=True, country=country) for user_id, country in [
                (44, "美国"), (45, "United States"), (46, "US"), (47, "美國"),
                (48, "加拿大"), (49, "孟加拉"), (50, "Bangladesh"), (51, "北美地区"),
            ]])

    # The fixture already has one anchor using the model's default country code, US.
    api.client.portal.call(seed_countries)
    for label, expected in [
        ("United States", {43, 44, 45, 46, 47}), ("美国", {43, 44, 45, 46, 47}),
        ("US", {43, 44, 45, 46, 47}), ("Bangladesh", {49, 50}), ("北美地区", {51}),
    ]:
        response = api.client.get("/api/user/getUsers", headers=api.headers, params={"country": label})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["total"] == len(expected)
        assert {user["user_id"] for user in data["items"]} == expected


def test_get_users_prioritizes_preferred_profile_region_without_filtering(activity_api, monkeypatch):
    from app import presence
    from app.models import User
    from app.routers import users

    api = activity_api
    monkeypatch.setattr(users, 'time', lambda: 1_800_000_000)
    monkeypatch.setattr(users, 'random', SimpleNamespace(shuffle=list.reverse))
    monkeypatch.setattr(presence.ws_manager, 'is_session_online',
                        lambda uid, sid: uid in {43, 44} and sid == 'fixture')
    api.query('UPDATE app_users SET is_real=1 WHERE user_id=43')

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([User(user_id=uid, is_anchor=True, is_real=True, country=country,
                             login_session_id='fixture') for uid, country in [
                (44, ' 印度 '), (45, ' in '), (46, 'Brazil'), (47, 'NG'),
                (48, 'FR'), (49, 'AE'), (50, 'Unknown'),
            ]])

    api.client.portal.call(seed)

    def get_page(**params):
        response = api.client.get('/api/user/getUsers', headers=api.headers, params=params)
        assert response.status_code == 200, response.text
        data = response.json()['data']
        return data, [item['user_id'] for item in data['items']]

    all_ids = set(range(43, 51))
    _, recommended = get_page()
    assert set(recommended[:2]) == {43, 44}
    for region, expected in [
        ('asian', {44, 45, 49}), ('latino', {46}), ('african', {47}),
        ('europe', {48}), ('arab', {49}), ('indian', {44, 45}),
    ]:
        data, ordered = get_page(preferred_region=region)
        assert data['total'] == len(all_ids)
        assert set(ordered) == all_ids
        assert set(ordered[:len(expected)]) == expected

    # The preferred region takes precedence, with online status ordering within
    # each group. Other regions follow across pages without missing or repeated IDs.
    pages = [get_page(preferred_region='indian', page_size=1, page=page)
             for page in range(1, len(all_ids) + 1)]
    assert all(data['total_pages'] == len(all_ids) for data, _ in pages)
    paged = [uid for _, ids in pages for uid in ids]
    assert paged[:3] == [44, 45, 43]
    assert len(paged) == len(all_ids) and set(paged) == all_ids
    assert get_page(preferred_region='indian', country='US')[1] == [43]


def test_get_users_prioritizes_connected_anchors_and_does_not_advertise_push_only(activity_api, monkeypatch):
    from app import android_push, presence
    from app.models import Media, User
    from app.online_status import BUSY, LIVE, OFFLINE, ONLINE
    from app.routers import users

    api = activity_api
    connected_sessions = {uid: 'current' for uid in (44, 45, 51, 52, 53)} | {54: 'old'}
    monkeypatch.setattr(presence.ws_manager, "is_session_online",
                        lambda uid, sid: bool(sid and connected_sessions.get(uid) == sid))
    monkeypatch.setattr(android_push, "project_id", lambda: "fixture")
    monkeypatch.setattr(presence, "time", lambda: 1_800_000_000)
    monkeypatch.setattr(users, "time", lambda: 1_800_000_000)

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, is_real=True, login_session_id='current'),
                User(user_id=45, is_anchor=True, is_real=True, login_session_id='current',
                     do_not_disturb_until=1_800_000_001),
                User(user_id=46, is_anchor=True, is_real=True, firebase_token="push", login_session_id="fixture"),
                User(user_id=47, is_anchor=True, is_real=True, like_count=1000, fans_count=1000),
                User(user_id=48, is_anchor=True, is_real=True, follow_count=1000),
                User(user_id=49, is_anchor=True),
                User(user_id=50, is_anchor=True, fans_count=1),
                User(user_id=51, is_anchor=True, is_real=True, login_session_id='current', country="Canada"),
                User(user_id=52, is_anchor=True, is_real=True, login_session_id='current', language_code="th"),
                User(user_id=53, is_anchor=True, is_real=True, login_session_id='current'),
                User(user_id=54, is_anchor=True, is_real=True, firebase_token="push", login_session_id="fixture"),
                *(Media(user_id=uid, is_video=True, video_type=1) for uid in (43, 49, 50)),
            ])

    api.client.portal.call(seed)

    def get_page(**params):
        response = api.client.get("/api/user/getUsers", headers=api.headers, params={
            "country": "US", "language_code": "en", **params,
        })
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        return data, [(item["user_id"], item["online_status"]) for item in data["items"]]

    expected = {
        43: LIVE, 44: ONLINE, 45: BUSY, 46: OFFLINE, 47: OFFLINE,
        48: OFFLINE, 49: LIVE, 50: ONLINE, 53: ONLINE, 54: OFFLINE,
    }
    for sort_by in ("like_count", "created_time", "follow_count", "fans_count"):
        data, first = get_page(sort_by=sort_by, page_size=3)
        _, second = get_page(sort_by=sort_by, page_size=3, page=2)
        assert data["total"] == 10 and data["total_pages"] == 4
        assert len(first) == len(second) == 3
        assert dict(first) == {44: ONLINE, 45: BUSY, 53: ONLINE}
        assert dict(second) == {43: LIVE, 49: LIVE, 50: ONLINE}

    # Reverse each group deterministically to verify that shuffling a page
    # changes its internal order without undoing the presence priority.
    monkeypatch.setattr(users, "random", SimpleNamespace(shuffle=lambda ids: None))
    _, original = get_page(is_live=False)
    assert len(original) == 10 and dict(original) == expected
    assert {uid for uid, _ in original[:3]} == {44, 45, 53}
    assert {uid for uid, _ in original[-4:]} == {46, 47, 48, 54}
    assert [status == OFFLINE for _, status in original] == [False] * 6 + [True] * 4
    monkeypatch.setattr(users, "random", SimpleNamespace(shuffle=list.reverse))
    _, shuffled = get_page(is_live=False)
    assert shuffled == original[:3][::-1] + original[3:6][::-1] + original[6:][::-1]

    data, first_live = get_page(is_live=True, page_size=1)
    _, second_live = get_page(is_live=True, page_size=1, page=2)
    _, past_end = get_page(is_live=True, page_size=1, page=3)
    assert data["total"] == data["total_pages"] == 2
    assert len(first_live) == len(second_live) == 1 and dict(first_live + second_live) == {43: LIVE, 49: LIVE}
    assert past_end == []


def test_get_users_prioritizes_online_and_busy_regular_users_before_push(activity_api, monkeypatch):
    from app import android_push, presence
    from app.models import User
    from app.online_status import BUSY, OFFLINE, ONLINE, PUSH_REACHABLE

    api = activity_api
    monkeypatch.setattr(android_push, "project_id", lambda: "fixture")
    monkeypatch.setattr(presence.ws_manager, "is_online", {44, 46}.__contains__)
    monkeypatch.setattr(presence, "time", lambda: 1_800_000_000)

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_real=False, firebase_token="push", login_session_id="fixture"),
                User(user_id=45, is_real=False, firebase_token="push", login_session_id="fixture"),
                User(user_id=46, is_real=False, do_not_disturb_until=1_800_000_001),
                User(user_id=47, is_real=False, firebase_token="push", login_session_id="fixture",
                     do_not_disturb_until=1_800_000_001),
            ])

    api.client.portal.call(seed)

    def get_items(**params):
        response = api.client.get("/api/user/getUsers", headers={"Authorization": api.token(43)}, params=params)
        assert response.status_code == 200, response.text
        return [(item["user_id"], item["online_status"]) for item in response.json()["data"]["items"]]

    assert set(get_items(page=1, page_size=3)) == {(44, ONLINE), (46, BUSY), (47, BUSY)}
    assert get_items(page=2, page_size=3) == [(45, PUSH_REACHABLE), (42, OFFLINE)]


@pytest.mark.parametrize(("action", "verb", "event", "counter", "table", "column"), [
    ("follow", "followed", "ws_event_user_be_followed", "fans_count", "app_user_follows", "follow_user_id"),
    ("like", "liked", "ws_event_user_be_liked", "like_count", "app_user_likes", "like_user_id"),
])
def test_real_anchor_gets_system_notification_without_automatic_reciprocation(
    activity_api, action, verb, event, counter, table, column,
):
    api = activity_api
    api.query("UPDATE app_users SET is_real=1 WHERE user_id=43")
    api.query("UPDATE app_users SET nickname='Alex' WHERE user_id=42")
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(43)}") as socket:
        socket.send_json({"action": "ping"})
        assert socket.receive_json()["event"] == "error"
        args = {"headers": api.headers, "json": {"target_user_id": 43}}
        response = api.client.post(f"/api/user/{action}", **args)
        assert response.json()["code"] == 200
        push = socket.receive_json()
        assert push["event"] == "ws_event_send_chat_message"
        assert push["data"]["user_id"] == 999999
        assert push["data"]["type"] == "text"
        assert push["data"]["content"] == f"Alex(ID:42) {verb} you."
        assert socket.receive_json() == {"event": event, "data": {counter: 1}}

        assert api.client.post(f"/api/user/{action}", **args).json()["code"] == 400
        assert api.client.post(f"/api/user/un{action}", **args).json()["code"] == 200
        assert socket.receive_json() == {"event": "ws_event_user_social_counts_changed", "data": {}}
        socket.send_json({"action": "ping"})
        assert socket.receive_json()["event"] == "error"  # No chat notification on repeat or removal.

    assert api.query(f"SELECT user_id, {column} FROM {table}") == []
    assert api.query("SELECT COUNT(*) FROM app_user_follows") == [(0,)]
    assert api.query("SELECT COUNT(*) FROM app_user_likes") == [(0,)]
    assert api.query("SELECT sender_id, receiver_id, is_delivered FROM chat_messages") == [(999999, 43, 1)]


@pytest.mark.parametrize("action", ["follow", "like"])
@pytest.mark.parametrize("blocker, blocked_user", [(42, 43), (43, 42)])
def test_blocked_pair_does_not_get_reaction_notifications(activity_api, action, blocker, blocked_user):
    api = activity_api
    api.query("UPDATE app_users SET is_real=1 WHERE user_id=43")
    assert api.client.post("/api/user/block", headers={"Authorization": api.token(blocker)},
                           json={"target_user_id": blocked_user}).json()["code"] == 200
    args = {"headers": api.headers, "json": {"target_user_id": 43}}
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(43)}") as socket:
        assert api.client.post(f"/api/user/{action}", **args).json()["code"] == 200
        assert api.client.post(f"/api/user/un{action}", **args).json()["code"] == 200
        socket.send_json({"action": "ping"})
        assert socket.receive_json()["event"] == "error"
    assert api.query("SELECT sender_id, receiver_id FROM chat_messages") == []

    assert api.client.post("/api/user/unblock", headers={"Authorization": api.token(blocker)},
                           json={"target_user_id": blocked_user}).json()["code"] == 200
    assert api.client.post(f"/api/user/{action}", **args).json()["code"] == 200
    assert api.query("SELECT sender_id, receiver_id FROM chat_messages") == [(999999, 43)]


@pytest.mark.parametrize("chance", [0.25, 0.75])
def test_blocked_ai_anchor_does_not_reciprocate(activity_api, monkeypatch, chance):
    from app import social_notifications

    api = activity_api
    monkeypatch.setattr(social_notifications, "random", SimpleNamespace(random=lambda: chance))
    args = {"headers": api.headers, "json": {"target_user_id": 43}}
    assert api.client.post("/api/user/block", **args).json()["code"] == 200
    assert api.client.post("/api/user/follow", **args).json()["code"] == 200
    assert api.client.post("/api/user/like", **args).json()["code"] == 200
    assert api.query("SELECT user_id, follow_user_id FROM app_user_follows") == [(42, 43)]
    assert api.query("SELECT user_id, like_user_id FROM app_user_likes") == [(42, 43)]
    assert api.query("SELECT sender_id, receiver_id FROM chat_messages") == []


def test_real_anchor_manual_reactions_are_replayed_to_offline_user(activity_api):
    api = activity_api
    api.query("UPDATE app_users SET is_real=1, nickname='Robin' WHERE user_id=43")
    api.query("INSERT INTO chat_messages (sender_id, receiver_id, is_delivered, content) "
              "VALUES (999999, 42, 0, 'Old system message')")
    for action in ("follow", "like"):
        response = api.client.post(f"/api/user/{action}", headers={"Authorization": api.token(43)},
                                   json={"target_user_id": 42})
        assert response.json()["code"] == 200

    assert api.query("SELECT user_id, follow_user_id FROM app_user_follows") == [(43, 42)]
    assert api.query("SELECT user_id, like_user_id FROM app_user_likes") == [(43, 42)]
    assert api.query("SELECT is_delivered FROM chat_messages ORDER BY id") == [(0,), (0,), (0,)]
    for replay in (True, False):
        with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as socket:
            socket.send_json({"action": "ping"})
            if replay:
                for text in ("Robin(ID:43) followed you.", "Robin(ID:43) liked you."):
                    push = socket.receive_json()
                    assert push["event"] == "ws_event_send_chat_message"
                    assert push["data"]["user_id"] == 999999
                    assert push["data"]["content"] == text
            assert socket.receive_json()["event"] == "error"
    assert api.query("SELECT is_delivered FROM chat_messages ORDER BY id") == [(0,), (1,), (1,)]


@pytest.mark.parametrize(("chance", "verb", "counter"), [
    (0.25, "followed", "fans_count"),
    (0.75, "liked", "like_count"),
])
def test_only_ai_anchor_automatically_reacts_and_notifies_once(activity_api, monkeypatch, chance, verb, counter):
    from app import social_notifications

    api = activity_api
    monkeypatch.setattr(social_notifications, "random", SimpleNamespace(random=lambda: chance))
    api.query("UPDATE app_users SET nickname='AI Host' WHERE user_id=43")
    for action in ("follow", "like"):
        assert api.client.post(f"/api/user/{action}", headers=api.headers,
                               json={"target_user_id": 43}).json()["code"] == 200

    assert api.query("SELECT user_id, follow_user_id FROM app_user_follows WHERE user_id=43") == (
        [(43, 42)] if verb == "followed" else []
    )
    assert api.query("SELECT user_id, like_user_id FROM app_user_likes WHERE user_id=43") == (
        [(43, 42)] if verb == "liked" else []
    )
    assert api.query(f"SELECT {counter} FROM app_users WHERE user_id=42") == [(1,)]
    assert api.query("SELECT sender_id, receiver_id, content FROM chat_messages") == [
        (999999, 42, f"AI Host(ID:43) {verb} you."),
    ]


def test_social_notification_is_rolled_back_with_reaction(activity_api, monkeypatch):
    from fastapi import HTTPException
    from app.routers import social

    api = activity_api
    api.query("UPDATE app_users SET is_real=1 WHERE user_id=43")
    notify = social.notify_social_interaction

    async def fail_after_storing(*args):
        await notify(*args)
        raise HTTPException(409, "Test rollback")

    monkeypatch.setattr(social, "notify_social_interaction", fail_after_storing)
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(43)}") as socket:
        socket.send_json({"action": "ping"})
        assert socket.receive_json()["event"] == "error"
        response = api.client.post("/api/user/follow", headers=api.headers, json={"target_user_id": 43})
        assert response.status_code == 409
        socket.send_json({"action": "ping"})
        assert socket.receive_json()["event"] == "error"
    assert api.query("SELECT COUNT(*) FROM chat_messages") == [(0,)]
    assert api.query("SELECT COUNT(*) FROM app_user_follows") == [(0,)]


def test_read_only_request_records_activity_with_one_connection(activity_api):
    api = activity_api
    response = api.client.get("/api/user/tasks", headers=api.headers)
    assert response.status_code == 200
    assert api.rows() == [("2026-01-01", 42)]

    # A worker without a local cache must still deduplicate at the database.
    api.activity._tracked_users.clear()
    assert api.client.get("/api/user/info", headers=api.headers).status_code == 200
    assert api.rows() == [("2026-01-01", 42)]


def test_write_request_commits_before_recording_activity(activity_api, monkeypatch):
    api = activity_api
    record = api.activity.record_user_activity

    async def check_commit_then_record(stat_date, user_id):
        assert api.query("SELECT firebase_token FROM app_users WHERE user_id = ?", (user_id,)) == [("new-token",)]
        await record(stat_date, user_id)

    monkeypatch.setattr(api.activity, "record_user_activity", check_commit_then_record)
    response = api.client.post("/api/user/updateFirebaseToken", headers=api.headers,
                               json={"firebase_token": "new-token"})
    assert response.status_code == 200
    assert api.rows() == [("2026-01-01", 42)]


def test_update_profile_gender_persists_and_can_be_cleared(activity_api):
    api = activity_api
    endpoint = "/api/user/updateInfo"
    for gender in [2, 1, 0]:
        response = api.client.post(endpoint, headers=api.headers, json={"gender": gender})
        assert response.status_code == 200, response.text
        assert response.json()["data"]["gender"] == gender
        refreshed = api.client.get("/api/user/info", headers=api.headers)
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["data"]["gender"] == gender
        assert api.query("SELECT gender FROM app_users WHERE user_id = ?", (43,)) == [(0,)]


def test_updating_other_profile_fields_preserves_gender(activity_api):
    api = activity_api
    endpoint = "/api/user/updateInfo"
    assert api.client.post(endpoint, headers=api.headers, json={"gender": 2}).status_code == 200
    response = api.client.post(endpoint, headers=api.headers, json={"nickname": "Updated nickname"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["nickname"] == "Updated nickname"
    assert response.json()["data"]["gender"] == 2


@pytest.mark.parametrize("invalid", [-1, 3, True, 1.5, "2"])
def test_update_profile_rejects_invalid_gender(activity_api, invalid):
    api = activity_api
    response = api.client.post("/api/user/updateInfo", headers=api.headers, json={"gender": invalid})
    assert response.status_code == 422, response.text
    assert api.query("SELECT gender FROM app_users WHERE user_id = ?", (42,)) == [(0,)]


@pytest.mark.parametrize(("locale", "label"), [("es", "Estados Unidos"), ("zh", "美国"), ("unknown", "United States")])
def test_profile_country_catalog_uses_locale_and_current_country(activity_api, locale, label):
    api = activity_api
    endpoint = "/api/user/profileCountries"
    response = api.client.get(endpoint, headers=api.headers, params={"locale": locale})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["current_code"] == "US"  # Existing profiles can store a code.
    countries = {entry["code"]: entry for entry in data["countries"]}
    assert len(countries) >= 240
    assert countries["US"] == {"code": "US", "name": "United States", "label": label}
    assert {"EU", "ZZ", "XA", "XB"}.isdisjoint(countries)


def test_update_profile_country_and_language_independently(activity_api):
    api = activity_api
    endpoint = "/api/user/updateInfo"
    response = api.client.post(endpoint, headers=api.headers, json={"country_code": "mx"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["country"] == "Mexico"
    assert response.json()["data"]["language_code"] == "en"

    response = api.client.post(endpoint, headers=api.headers, json={"language_code": "es"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["country"] == "Mexico"
    assert response.json()["data"]["language_name"] == "español"

    refreshed = api.client.get("/api/user/info", headers=api.headers).json()["data"]
    assert (refreshed["country"], refreshed["language_code"], refreshed["language_name"]) == ("Mexico", "es", "español")
    assert api.client.get("/api/user/profileCountries", headers=api.headers).json()["data"]["current_code"] == "MX"
    assert api.query("SELECT country, language_code FROM app_users WHERE user_id = ?", (43,)) == [("US", "en")]


@pytest.mark.parametrize(("requested", "code", "name"), [
    ("JA", "ja", "日本語"),
    ("fr-ca", "fr-CA", "français (Canada)"),
    ("zh-HK", "zh-HK", "繁体中文（香港）"),
    ("sr-latn", "sr-Latn", "Srpski (Latin)"),
])
def test_profile_language_uses_canonical_translation_name_and_code(activity_api, requested, code, name):
    api = activity_api
    response = api.client.post("/api/user/updateInfo", headers=api.headers,
                               json={"language_code": requested, "language_name": "Untrusted label"})
    assert response.status_code == 200, response.text
    saved = response.json()["data"]
    assert (saved["language_code"], saved["language_name"]) == (code, name)
    assert api.query("SELECT language_code, language_name FROM app_users WHERE user_id = ?", (42,)) == [(code, name)]


@pytest.mark.parametrize("payload", [
    {"country_code": "ZZ"}, {"country_code": "EU"}, {"country_code": "Mexico"},
    {"country_code": 12}, {"language_code": "zz"}, {"language_code": []},
    {"language_code": ""}, {"language_code": "en-ZZ"},
    {"country_code": "MX", "language_code": "zz"},
])
def test_update_profile_rejects_invalid_country_or_language_without_writes(activity_api, payload):
    api = activity_api
    response = api.client.post("/api/user/updateInfo", headers=api.headers, json=payload | {"gender": 2})
    assert response.status_code == 422, response.text
    assert api.query("SELECT country, language_code, gender FROM app_users WHERE user_id = ?", (42,)) == [("US", "en", 0)]


def test_new_guest_login_records_activity_with_one_connection(activity_api):
    api = activity_api
    response = api.client.post("/api/auth/loginGuest", headers={
        "device-id": "activity-test-device",
        "package-name": "com.example.activity",
        "user-agent": "ChatStar,1.0",
    })
    assert response.status_code == 200
    profile = response.json()["data"]["user"]
    assert profile["is_anchor"] is False and profile["has_host_income"] is False
    user_id = profile["user_id"]
    assert api.rows() == [("2026-01-01", user_id)]


def _login_headers(device_id):
    return {"device-id": device_id, "package-name": "com.example.activity",
            "user-agent": "ChatStar,1.0"}


_DEVICE_CREDENTIAL = "a" * 43
_REPLACEMENT_CREDENTIAL = "b" * 43


def _device_login_headers(device_id, credential=_DEVICE_CREDENTIAL):
    return _login_headers(device_id) | {"X-ChatStar-Device-Credential": credential}


@pytest.fixture
def verify_test_google_identity(monkeypatch):
    from app.routers import auth
    from app.security.google_identity import GoogleIdentity

    def verify(token):
        assert token == "fixture"
        return GoogleIdentity("google-42", "Test", "", "test@example.com")

    monkeypatch.setattr(auth, "verify_google_identity", verify)


def test_pure_guest_reenrolls_credential_on_original_device(activity_api):
    api = activity_api
    device_id = "original-device"
    original = api.client.post("/api/auth/loginGuest", headers=_device_login_headers(device_id))
    assert original.status_code == 200, original.text
    first_login = original.json()["data"]
    user_id = first_login["user"]["user_id"]
    first_session = {"Authorization": f"Bearer {first_login['accessToken']}"}
    api.query("UPDATE app_users SET balance=250, nickname='Original' WHERE user_id=?", (user_id,))

    old_client = api.client.post("/api/auth/loginGuest", headers=_login_headers(device_id))
    assert old_client.status_code == 409
    assert api.client.get("/api/user/info", headers=first_session).status_code == 200

    replacement = _device_login_headers(device_id, _REPLACEMENT_CREDENTIAL)
    recovered = api.client.post("/api/auth/loginGuest", headers=replacement)
    assert recovered.status_code == 200, recovered.text
    user = recovered.json()["data"]["user"]
    assert (user["user_id"], user["balance"], user["nickname"]) == (user_id, 250, "Original")
    assert api.query("SELECT login_device_credential_digest FROM app_users WHERE user_id=?", (user_id,)) == [
        (sha256(_REPLACEMENT_CREDENTIAL.encode()).hexdigest(),),
    ]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(3,)]
    assert api.client.get("/api/user/info", headers=first_session).status_code == 401
    assert api.client.post("/api/auth/loginGuest", headers=replacement).json()["data"]["user"]["user_id"] == user_id

    other_device = _device_login_headers("different-device", _REPLACEMENT_CREDENTIAL)
    response = api.client.post("/api/auth/loginGuest", headers=other_device)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user"]["user_id"] != user_id


def test_guest_can_recover_same_account_after_setting_password(activity_api):
    api = activity_api
    headers = _device_login_headers("same-device")
    registered = api.client.post("/api/auth/loginGuest", headers=headers)
    assert registered.status_code == 200
    first_login = registered.json()["data"]
    user_id = first_login["user"]["user_id"]
    password = "test-password"
    changed = api.client.post("/api/user/setPassword",
                              headers=headers | {"Authorization": f"Bearer {first_login['accessToken']}"},
                              json={"password": password})
    assert changed.status_code == 200

    replacement = _device_login_headers("same-device", _REPLACEMENT_CREDENTIAL)
    recovered_with_replacement = api.client.post("/api/auth/loginGuest", headers=replacement)
    assert recovered_with_replacement.status_code == 200, recovered_with_replacement.text
    assert recovered_with_replacement.json()["data"]["user"]["user_id"] == user_id
    assert api.query("SELECT login_device_credential_digest FROM app_users WHERE user_id=?", (user_id,)) == [
        (sha256(_REPLACEMENT_CREDENTIAL.encode()).hexdigest(),),
    ]

    recovered = api.client.post("/api/auth/loginGuest", headers=headers)
    assert recovered.status_code == 200
    assert recovered.json()["data"]["user"]["user_id"] == user_id
    assert recovered.json()["data"]["user"]["has_password"] is True
    assert api.query("SELECT COUNT(*) FROM app_users") == [(3,)]

    other_device = api.client.post("/api/auth/loginGuest", headers=_login_headers("other-device"))
    assert other_device.status_code == 200
    assert other_device.json()["data"]["user"]["user_id"] != user_id
    password_login = api.client.post("/api/auth/loginPassword", headers=headers,
                                     json={"user_id": user_id, "password": password})
    assert password_login.status_code == 200
    assert password_login.json()["data"]["user"]["user_id"] == user_id


@pytest.mark.parametrize("google_binding", ["google_id", "google_login_subject"])
def test_legacy_google_default_allows_quick_login_instead_of_creating_a_guest(activity_api, google_binding):
    api = activity_api
    api.query(f"UPDATE app_users SET {google_binding}='google-sub', device_id='same-device' WHERE user_id = 42")

    response = api.client.post("/api/auth/loginGuest", headers=_device_login_headers("same-device"))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user"]["user_id"] == 42
    assert api.query("SELECT login_device_credential_digest FROM app_users WHERE user_id = 42") == [
        (sha256(_DEVICE_CREDENTIAL.encode()).hexdigest(),),
    ]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


def test_anchor_can_sign_in_with_device_id(activity_api):
    api = activity_api
    api.query("UPDATE app_users SET device_id='anchor-device' WHERE user_id=43")
    response = api.client.post("/api/auth/loginGuest", headers=_login_headers("anchor-device"))
    assert response.status_code == 200
    profile = response.json()["data"]["user"]
    assert profile["user_id"] == 43
    assert profile["is_anchor"] is True
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


def test_anchor_can_sign_in_with_google_subject(activity_api, verify_test_google_identity):
    api = activity_api
    api.query("UPDATE app_users SET google_id='google-42' WHERE user_id=43")

    for device in ("original-device", "replacement-device"):
        response = api.client.post("/api/auth/loginGoogle", headers=_login_headers(device),
                                   json={"access_token": "fixture"})
        assert response.status_code == 200
        profile = response.json()["data"]["user"]
        assert profile["user_id"] == 43
        assert profile["is_anchor"] is True

    assert api.query("SELECT google_login_subject FROM app_users WHERE user_id=43") == [("google-42",)]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


def test_guest_login_reuses_oldest_device_account_and_preserves_data(activity_api):
    api = activity_api
    api.query("UPDATE app_users SET device_id='same-device'")
    api.query("UPDATE app_users SET balance=250 WHERE user_id=42")

    response = api.client.post("/api/auth/loginGuest", headers=_login_headers("same-device"))
    assert response.status_code == 200
    user = response.json()["data"]["user"]
    assert user["user_id"] == 42
    assert user["balance"] == 250
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id=43") == [("fixture",)]


@pytest.mark.parametrize("device_id", [None, "", " "])
def test_guest_login_requires_a_valid_device_header(activity_api, device_id):
    api = activity_api
    headers = _login_headers(device_id) if device_id is not None else {"package-name": "com.example.activity"}
    response = api.client.post("/api/auth/loginGuest", headers=headers)
    assert response.status_code == 400
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


@pytest.mark.parametrize("method", ["Guest", "Google", "Password"])
def test_login_device_id_length_limit(activity_api, verify_test_google_identity, method):
    from app.security import get_hash

    api = activity_api
    body = {
        "Guest": None,
        "Google": {"access_token": "fixture"},
        "Password": {"user_id": 42, "password": "correct-password"},
    }[method]
    if method == "Password":
        api.query("UPDATE app_users SET password = ? WHERE user_id = 42", (get_hash("correct-password"),))

    path = f"/api/auth/login{method}"
    rejected = api.client.post(path, headers=_login_headers("a" * 65), json=body)
    assert rejected.status_code == 400, rejected.text
    assert rejected.json() == {"detail": "Invalid device_id header"}
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id = 42") == [("fixture",)]

    accepted = api.client.post(path, headers=_login_headers("a" * 64), json=body)
    assert accepted.status_code == 200, accepted.text


@pytest.mark.parametrize("activity_api", [2], indirect=True)
def test_concurrent_first_guest_logins_reuse_the_same_account(activity_api):
    api = activity_api
    headers = _login_headers("new-device")
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(api.client.post, "/api/auth/loginGuest", headers=headers) for _ in range(2)]
        responses = [request.result() for request in requests]
    for response in responses:
        assert response.status_code == 200, response.text
    ids = {response.json()["data"]["user"]["user_id"] for response in responses}
    assert len(ids) == 1
    assert api.query("SELECT user_id FROM app_users WHERE device_id='new-device'") == [(ids.pop(),)]


def test_ambiguous_legacy_google_identity_is_not_arbitrarily_bound(activity_api, verify_test_google_identity):
    api = activity_api
    api.query("UPDATE app_users SET google_id='google-42'")
    response = api.client.post("/api/auth/loginGoogle", headers=_login_headers("google-device"),
                               json={"access_token": "fixture"})
    assert response.status_code == 409
    assert api.query("SELECT google_login_subject, login_session_id FROM app_users") == [(None, "fixture")] * 2


@pytest.mark.parametrize("activity_api", [2], indirect=True)
def test_first_google_registration_reuses_concurrent_winner(activity_api, verify_test_google_identity):
    api = activity_api
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(api.client.post, "/api/auth/loginGoogle",
                               headers=_device_login_headers(device), json={"access_token": "fixture"})
                   for device in ("new-device-a", "new-device-b")]
        responses = [request.result() for request in pending]
    assert all(response.status_code == 200 for response in responses), [r.text for r in responses]
    ids = {response.json()["data"]["user"]["user_id"] for response in responses}
    assert len(ids) == 1
    assert api.query("SELECT COUNT(*) FROM app_users") == [(3,)]
    registration, bound = api.query(
        "SELECT device_id, login_device_id FROM app_users WHERE google_login_subject='google-42'"
    )[0]
    assert registration == bound and bound in ("new-device-a", "new-device-b")


@pytest.mark.parametrize("activity_api", [2], indirect=True)
def test_guest_and_google_first_logins_on_device_serialize(activity_api, verify_test_google_identity):
    api = activity_api
    headers = _device_login_headers("new-device")
    with ThreadPoolExecutor(max_workers=2) as pool:
        guest = pool.submit(api.client.post, "/api/auth/loginGuest", headers=headers)
        google = pool.submit(api.client.post, "/api/auth/loginGoogle", headers=headers,
                             json={"access_token": "fixture"})
        guest, google = guest.result(), google.result()
    assert guest.status_code == google.status_code == 200, (guest.text, google.text)
    user_id = guest.json()["data"]["user"]["user_id"]
    assert google.json()["data"]["user"]["user_id"] == user_id
    assert api.query("SELECT user_id, google_login_subject FROM app_users WHERE login_device_id='new-device'") == [
        (user_id, "google-42"),
    ]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(3,)]


def test_new_google_requires_local_proof_and_upgrades_existing_guest_in_place(activity_api, verify_test_google_identity):
    api = activity_api
    headers = _device_login_headers("same-device")
    api.query("UPDATE app_users SET device_id='same-device', nickname='Original', balance=250 WHERE user_id=42")
    for untrusted_headers in (_login_headers("same-device"), headers):
        # A newly supplied credential is not evidence that this legacy device
        # was previously enrolled, even when the Google token is valid.
        denied = api.client.post("/api/auth/loginGoogle", headers=untrusted_headers, json={"access_token": "fixture"})
        assert denied.status_code == 409
    guest = api.client.post("/api/auth/loginGuest", headers=headers)
    assert guest.json()["data"]["user"]["user_id"] == 42
    wrong_headers = _device_login_headers("same-device", _REPLACEMENT_CREDENTIAL)
    denied = api.client.post("/api/auth/loginGoogle", headers=wrong_headers, json={"access_token": "fixture"})
    assert denied.status_code == 409
    google = api.client.post("/api/auth/loginGoogle", headers=headers, json={"access_token": "fixture"})
    assert google.status_code == 200, google.text
    user = google.json()["data"]["user"]
    assert (user["user_id"], user["nickname"], user["balance"]) == (42, "Original", 250)
    assert api.query("SELECT google_id, google_login_subject FROM app_users WHERE user_id=42") == [
        ("google-42", "google-42"),
    ]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]
    # Legacy clients without a local credential still need Google/password
    # recovery, while current clients may re-enroll a rotated credential.
    denied = api.client.post("/api/auth/loginGuest", headers=_login_headers("same-device"))
    assert denied.status_code == 409
    replacement_login = api.client.post("/api/auth/loginGuest", headers=wrong_headers)
    assert replacement_login.status_code == 200, replacement_login.text
    assert replacement_login.json()["data"]["user"]["user_id"] == 42
    assert api.client.post("/api/auth/loginGuest", headers=headers).json()["data"]["user"]["user_id"] == 42


def test_new_google_identity_cannot_replace_an_existing_google_binding(activity_api, verify_test_google_identity):
    api = activity_api
    headers = _device_login_headers("same-device")
    api.client.post("/api/auth/loginGuest", headers=headers)
    api.query("UPDATE app_users SET google_id='different-provider-id' WHERE login_device_id='same-device'")
    response = api.client.post("/api/auth/loginGoogle", headers=headers, json={"access_token": "fixture"})
    assert response.status_code == 409
    assert api.query("SELECT google_id, google_login_subject FROM app_users WHERE login_device_id='same-device'") == [
        ("different-provider-id", None),
    ]


@pytest.mark.parametrize("method", ["Password", "Google"])
@pytest.mark.parametrize("existing_device", [None, "other-device"])
def test_verified_other_account_can_sign_in_without_replacing_current_default(
    activity_api, verify_test_google_identity, method, existing_device,
):
    from app.security import get_hash

    api = activity_api
    headers = _device_login_headers("local-device")
    guest = api.client.post("/api/auth/loginGuest", headers=headers).json()["data"]
    local_account = guest["user"]["user_id"]
    api.query("UPDATE app_users SET device_id=?, login_device_id=?, google_id=?, password=? WHERE user_id=42",
              (existing_device, existing_device, "google-42", get_hash("correct-password")))
    body = {"user_id": 42, "password": "correct-password"} if method == "Password" else {"access_token": "fixture"}
    alternate = api.client.post(f"/api/auth/login{method}", headers=headers, json=body)
    assert alternate.status_code == 200, alternate.text
    data = alternate.json()["data"]
    assert data["user"]["user_id"] == 42
    assert api.client.post("/api/auth/logout", headers={"Authorization": f"Bearer {data['accessToken']}"}).status_code == 200
    quick = api.client.post("/api/auth/loginGuest", headers=headers)
    assert quick.json()["data"]["user"]["user_id"] == local_account
    assert api.query("SELECT device_id, login_device_id, login_device_credential_digest FROM app_users WHERE user_id=42") == [
        (existing_device, existing_device, None),
    ]


@pytest.mark.parametrize("method", ["Password", "Google"])
def test_verified_credentials_recover_default_after_installation_credential_is_lost(
    activity_api, verify_test_google_identity, method,
):
    from app.security import get_hash

    api = activity_api
    api.query("UPDATE app_users SET device_id='same-device', google_id=?, password=? WHERE user_id=42",
              ("google-42", get_hash("correct-password")))
    headers = _device_login_headers("same-device")
    legacy_client = _login_headers("same-device")
    assert api.client.post("/api/auth/loginGuest", headers=legacy_client).status_code == 409
    body = {"user_id": 42, "password": "correct-password"} if method == "Password" else {"access_token": "fixture"}
    assert api.client.post(f"/api/auth/login{method}", headers=headers, json=body).status_code == 200
    replacement = _device_login_headers("same-device", _REPLACEMENT_CREDENTIAL)
    malformed = _device_login_headers("same-device", "bad-value")
    assert api.client.post("/api/auth/loginGuest", headers=malformed).status_code == 400
    response = api.client.post("/api/auth/loginGuest", headers=replacement)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user"]["user_id"] == 42
    assert api.query("SELECT login_device_credential_digest FROM app_users WHERE user_id=42") == [
        (sha256(_REPLACEMENT_CREDENTIAL.encode()).hexdigest(),),
    ]
    # A valid current-client credential on the same installation can also
    # re-enroll after a rotation, so the original installation remains usable.
    assert api.client.post("/api/auth/loginGuest", headers=headers).status_code == 200
    assert api.query("SELECT login_device_credential_digest FROM app_users WHERE user_id=42") == [
        (sha256(_DEVICE_CREDENTIAL.encode()).hexdigest(),),
    ]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


def test_first_password_login_can_bind_a_previously_unbound_account(activity_api):
    from app.security import get_hash

    api = activity_api
    headers = _device_login_headers("local-device")
    api.query("UPDATE app_users SET password=? WHERE user_id=42", (get_hash("correct-password"),))
    assert api.client.post("/api/auth/loginPassword", headers=headers,
                           json={"user_id": 42, "password": "wrong-password"}).status_code == 401
    assert api.query("SELECT login_device_id FROM app_users WHERE user_id=42") == [(None,)]
    response = api.client.post("/api/auth/loginPassword", headers=headers,
                               json={"user_id": 42, "password": "correct-password"})
    assert response.status_code == 200, response.text
    quick = api.client.post("/api/auth/loginGuest", headers=headers)
    assert quick.json()["data"]["user"]["user_id"] == 42
    assert api.query("SELECT device_id, login_device_id FROM app_users WHERE user_id=42") == [(None, "local-device")]


@pytest.mark.parametrize("body", [{}, {"id_token": "legacy-id-token"}, {"user_id": "google-42", "email": "test@example.com"}])
def test_google_login_requires_access_token(activity_api, body):
    api = activity_api
    response = api.client.post("/api/auth/loginGoogle", headers=_login_headers("google-device"), json=body)
    assert response.status_code == 401
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id=42") == [("fixture",)]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


def test_google_login_fails_closed_when_audience_not_configured(activity_api, monkeypatch):
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_IDS", raising=False)
    api = activity_api
    response = api.client.post("/api/auth/loginGoogle", headers=_login_headers("google-device"),
                               json={"access_token": "header.payload.signature"})
    assert response.status_code == 503
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id=42") == [("fixture",)]
    assert api.query("SELECT COUNT(*) FROM app_users") == [(2,)]


def test_google_login_rechecks_device_blacklist_after_verification(activity_api, monkeypatch):
    from app.routers import auth
    from app.security.google_identity import GoogleIdentity

    api = activity_api
    api.query("UPDATE app_users SET google_id = 'verified-subject' WHERE user_id = 42")

    def verify(token):
        api.query("INSERT INTO app_black_white_device (device_id, status, remarks) VALUES (?, 1, ?)",
                  ("google-device", "Device blocked during verification"))
        return GoogleIdentity("verified-subject", "Test", "", None)

    monkeypatch.setattr(auth, "verify_google_identity", verify)
    response = api.client.post("/api/auth/loginGoogle", headers=_login_headers("google-device"),
                               json={"access_token": "fixture"})
    assert response.status_code == 403
    assert response.json() == {"detail": "Device blocked during verification"}
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id=42") == [("fixture",)]


@pytest.mark.parametrize("already_linked", [True, False])
def test_google_login_uses_verified_subject_and_never_links_by_email(activity_api, monkeypatch, already_linked):
    from app.routers import auth
    from app.security.google_identity import GoogleIdentity

    api = activity_api
    api.query("UPDATE app_users SET google_id = ?, email = ? WHERE user_id = 42",
              ("verified-subject" if already_linked else None, "verified@example.com"))
    api.query("UPDATE app_users SET google_id = 'unused-subject' WHERE user_id = 43")
    monkeypatch.setattr(auth, "verify_google_identity", lambda token: GoogleIdentity(
        "verified-subject", "Verified Name", "https://example.com/avatar", "verified@example.com"))

    response = api.client.post("/api/auth/loginGoogle", headers=_login_headers("google-device"),
                               json={"access_token": "fixture", "user_id": "unused-subject",
                                     "nickname": "Not Verified", "email": "other@example.com"})
    assert response.status_code == 200, response.text
    profile = response.json()["data"]["user"]
    assert (profile["user_id"] == 42) is already_linked
    assert api.query("SELECT google_login_subject FROM app_users WHERE user_id=?", (profile["user_id"],)) == [("verified-subject",)]
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id=43") == [("fixture",)]
    if not already_linked:
        assert profile["nickname"] == "Verified Name"
        assert profile["email"] == "verified@example.com"
        assert api.query("SELECT login_session_id FROM app_users WHERE user_id=42") == [("fixture",)]
        assert api.query("SELECT google_id FROM app_users WHERE user_id = ?", (profile["user_id"],)) == [("verified-subject",)]


@pytest.mark.parametrize("method", ["Guest", "Google", "Password"])
@pytest.mark.parametrize("blocked", ["user", "device", "ip"])
def test_blacklist_blocks_existing_logins_without_replacing_session(
    activity_api, verify_test_google_identity, method, blocked,
):
    from app.security import get_hash

    api = activity_api
    if method == "Guest":
        api.query("UPDATE app_users SET device_id = 'registered-device' WHERE user_id = 42")
        api.query("DELETE FROM daily_user_activity")
    else:
        api.query("UPDATE app_users SET device_id = ?, google_id = ?, password = ? WHERE user_id = 42",
                  ("registered-device", "google-42", get_hash("correct-password")))
    device = "registered-device" if method == "Guest" else "current-device"
    body = {
        "Guest": None,
        "Google": {"access_token": "fixture"},
        "Password": {"user_id": 42, "password": "correct-password"},
    }[method]
    identifiers = [
        ("user", "user_id", 42),
        ("device", "device_id", device),
        ("ip", "ip", "2001:db8::42"),
    ]
    for kind, column, value in identifiers:
        insert = f"INSERT INTO app_black_white_{kind} ({column}, status, remarks) VALUES (?, ?, ?)"
        api.query(insert, (value, 2, "白名单备注"))
        if kind == blocked:
            # An older white row for this same identifier cannot override black.
            api.query(insert, (value, 1, "旧备注"))
            api.query(insert, (value, 1, f"{kind} 已被限制登录"))

    headers = _login_headers(device) | {
        "X-Forwarded-For": "192.0.2.5", "CF-Connecting-IP": "192.0.2.6",
        "X-Real-IP": "192.0.2.7", "Fly-Client-IP": "192.0.2.8",
    }
    response = api.client.post(f"/api/auth/login{method}", headers=headers, json=body)
    assert response.status_code == 403
    assert response.json() == {"detail": f"{blocked} 已被限制登录"}
    assert api.query("SELECT login_session_id FROM app_users WHERE user_id = 42") == [("fixture",)]
    assert api.rows() == []

    api.query(f"UPDATE app_black_white_{blocked} SET status = 0 WHERE status = 1")
    response = api.client.post(f"/api/auth/login{method}", headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["accessToken"]
    assert api.query("SELECT is_review FROM app_users WHERE user_id = 42") == [(1,)]


@pytest.mark.parametrize("method", ["Guest", "Google"])
@pytest.mark.parametrize("blocked", ["device", "ip"])
def test_blacklist_prevents_registration(activity_api, method, blocked):
    api = activity_api
    if blocked == "device":
        api.query("INSERT INTO app_black_white_device (device_id, status) VALUES ('unknown-device', 1)")
    else:
        api.query("INSERT INTO app_black_white_ip (ip, status) VALUES ('2001:0db8:0000:0000:0000:0000:0000:0042', 1)")
    body = None if method == "Guest" else {"access_token": "fixture"}
    response = api.client.post(f"/api/auth/login{method}", headers=_login_headers("unknown-device"), json=body)
    assert response.status_code == 403
    assert response.json() == {"detail": "Login is not allowed"}
    assert api.query("SELECT user_id FROM app_users ORDER BY user_id") == [(42,), (43,)]
    assert api.query("SELECT * FROM app_black_white_user") == []
    assert api.rows() == []


@pytest.mark.parametrize("remarks", [None, "", " \t ", "设备已被限制登录"])
def test_blacklisted_device_detail_takes_precedence_over_ip(activity_api, remarks):
    api = activity_api
    api.query("INSERT INTO app_black_white_device (device_id, status, remarks) VALUES ('blocked-device', 1, ?)",
              (remarks,))
    api.query("INSERT INTO app_black_white_ip (ip, status, remarks) VALUES ('2001:db8::42', 1, 'IP 已被限制登录')")

    response = api.client.post("/api/auth/loginGuest", headers=_login_headers("blocked-device"))
    assert response.status_code == 403
    assert response.json() == {"detail": remarks if remarks and remarks.strip() else "Login is not allowed"}


def test_blacklist_uses_verified_cloudflare_client_ip(activity_api, monkeypatch):
    from ipaddress import ip_network

    from app.security import client_ip

    api = activity_api
    monkeypatch.setattr(client_ip, "TRUST_FLY_PROXY", True)
    monkeypatch.setattr(client_ip, "CLOUDFLARE_NETWORKS", (ip_network("198.51.100.0/24"),))
    api.query("INSERT INTO app_black_white_ip (ip, status) VALUES ('192.0.2.42', 1)")
    api.query("INSERT INTO app_black_white_ip (ip, status) VALUES ('2001:db8::42', 1)")
    for fly_peer, cf_client, expected in [
        ("198.51.100.2", "::ffff:192.0.2.42", 403),
        ("2001:db8::42", "192.0.2.10", 403),
        ("198.51.100.2", "", 400),
        ("198.51.100.2", "192.0.2.10, 192.0.2.42", 400),
        ("", "192.0.2.10", 400),
        ("198.51.100.2", "2001:db8::5", 200),
    ]:
        response = api.client.post("/api/auth/loginGuest", headers=_login_headers("unknown-device") | {
            "Fly-Client-IP": fly_peer, "CF-Connecting-IP": cf_client,
            "X-Forwarded-For": "192.0.2.10",
        })
        assert response.status_code == expected, response.text
    assert api.query("SELECT ip FROM app_users WHERE device_id = 'unknown-device'") == [("2001:db8::5",)]


@pytest.mark.parametrize(("headers", "code", "name"), [
    ({"user-languageCode": "hi"}, "hi", "हिन्दी"),
    ({"user-languageCode": "ar"}, "ar", "العربية"),
    ({"user-languageCode": "ES", "user-languageName": "Legacy name"}, "es", "español"),
    ({"user-languageCode": "zz"}, "en", "English"),
    ({}, "en", "English"),
])
def test_guest_registration_resolves_profile_language_from_code(activity_api, headers, code, name):
    response = activity_api.client.post("/api/auth/loginGuest", headers=_login_headers("language-device") | headers)
    assert response.status_code == 200, response.text
    user = response.json()["data"]["user"]
    assert (user["language_code"], user["language_name"]) == (code, name)
    assert activity_api.query("SELECT language_code, language_name FROM app_users WHERE user_id = ?", (user["user_id"],)) == [(code, name)]


@pytest.mark.parametrize("method", ["Guest", "Google", "Password"])
def test_latest_login_revokes_previous_http_and_websocket_session(activity_api, verify_test_google_identity, method):
    from app.security import get_hash
    from app.ws_manager import WS_SESSION_REPLACED, ws_manager

    api = activity_api
    if method == "Guest":
        api.query("UPDATE app_users SET device_id = 'registered-device' WHERE user_id = 42")
    else:
        api.query("UPDATE app_users SET device_id = ?, google_id = ?, password = ? WHERE user_id = 42",
                  ("registered-device", "google-42", get_hash("correct-password")))
    assert api.client.post('/api/user/updateFirebaseToken', headers=api.headers,
                           json={'firebase_token': 'original-device-token'}).status_code == 200
    body = {
        "Guest": None,
        "Google": {"access_token": "fixture"},
        "Password": {"user_id": 42, "password": "correct-password"},
    }[method]
    # Guest login uses the device ID from the request header.
    device = "registered-device" if method == "Guest" else "new-device"
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as old:
        old.send_json({"action": "ping"})
        assert old.receive_json()["event"] == "error"
        if method == "Password":
            denied = api.client.post("/api/auth/loginPassword", headers=_login_headers(device),
                                     json=body | {"password": "wrong"})
            assert denied.status_code == 401
            assert api.client.get("/api/user/info", headers=api.headers).status_code == 200

        response = api.client.post(f"/api/auth/login{method}", headers=_login_headers(device), json=body)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["user"]["user_id"] == 42
        token = data["accessToken"]
        assert token != api.token(42)
        assert "login_session_id" not in data["user"]
        assert not ws_manager.is_online(42)
        with pytest.raises(WebSocketDisconnect) as closed:
            old.receive_json()
        assert closed.value.code == WS_SESSION_REPLACED

    assert api.query('SELECT firebase_token FROM app_users WHERE user_id = 42') == [(None,)]
    assert api.client.post('/api/user/updateFirebaseToken', headers=api.headers,
                           json={'firebase_token': 'stale-device-token'}).status_code == 401
    assert api.client.get("/api/user/info", headers=api.headers).status_code == 401
    assert api.client.post("/api/user/updateInfo", headers=api.headers,
                           json={"nickname": "not applied"}).status_code == 401
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as stale:
        with pytest.raises(WebSocketDisconnect) as closed:
            stale.receive_json()
        assert closed.value.code == WS_SESSION_REPLACED
    assert api.client.get("/api/user/info", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    with api.client.websocket_connect(f"/api/ws/connect?token={token}") as current:
        current.send_json({"action": "ping"})
        assert current.receive_json()["event"] == "error"
    assert api.query("SELECT device_id FROM app_users WHERE user_id = 42") == [("registered-device",)]


@pytest.mark.parametrize("check", ["poll", "send"])
def test_socket_on_another_worker_cannot_receive_replaced_session_events(activity_api, monkeypatch, check):
    from app.routers import chat
    from app.ws_manager import WS_SESSION_REPLACED, WSManager

    api = activity_api
    remote_sockets = WSManager()
    monkeypatch.setattr(chat, "ws_manager", remote_sockets)
    api.query("UPDATE app_users SET device_id = 'same-device' WHERE user_id = 42")
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as old:
        old.send_json({"action": "ping"})
        assert old.receive_json()["event"] == "error"
        response = api.client.post("/api/auth/loginGuest", headers=_login_headers("same-device"))
        assert response.status_code == 200, response.text
        assert remote_sockets.is_online(42)  # No in-process notification on this worker.
        if check == "poll":
            api.client.portal.call(remote_sockets.revalidate_connections)
        else:
            assert api.client.portal.call(remote_sockets.send_to_user, 42, "private", {}) == 0
        assert not remote_sockets.is_online(42)
        with pytest.raises(WebSocketDisconnect) as closed:
            old.receive_json()
        assert closed.value.code == WS_SESSION_REPLACED


def test_pre_upgrade_token_requires_relogin(activity_api):
    from app.security import create_token

    api = activity_api
    token = create_token({"sub": "42"})
    assert api.client.get("/api/user/info", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    with api.client.websocket_connect(f"/api/ws/connect?token={token}") as socket:
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
        assert closed.value.code == 4401


@pytest.mark.parametrize("method", ["Guest", "Google"])
def test_new_account_login_replaces_session_on_next_login(activity_api, verify_test_google_identity, method):
    api = activity_api
    body = None if method == "Guest" else {"access_token": "fixture"}
    responses = [api.client.post(f"/api/auth/login{method}",
                                 headers=_login_headers("new-device"), json=body) for _ in range(2)]
    for response in responses:
        assert response.status_code == 200, response.text
    first, latest = [response.json()["data"] for response in responses]
    assert first["user"]["user_id"] == latest["user"]["user_id"]
    assert first["accessToken"] != latest["accessToken"]
    for data, expected in [(first, 401), (latest, 200)]:
        response = api.client.get("/api/user/info", headers={"Authorization": data["accessToken"]})
        assert response.status_code == expected


def test_replacing_old_session_preserves_new_socket_during_disconnect(activity_api):
    from app.ws_manager import WSManager

    async def exercise():
        manager = WSManager()
        old_socket = AsyncMock()
        current_socket = AsyncMock()

        async def reconnect(**_):
            await manager.connect(42, current_socket, "new-session")
            await manager.disconnect(42, old_socket)

        old_socket.close.side_effect = reconnect
        await manager.connect(42, old_socket, "old-session")
        await manager.revoke_session(42, "old-session")
        await manager.revoke_session(42, "old-session")
        assert manager.is_online(42)
        current_socket.close.assert_not_called()
        await manager.disconnect(42, current_socket)
        assert not manager.is_online(42)

    activity_api.client.portal.call(exercise)


def test_websocket_connect_and_cross_midnight_message_record_activity(activity_api, monkeypatch):
    api = activity_api
    recorded = Event()
    record = api.activity.record_user_activity

    async def record_then_signal(stat_date, user_id):
        await record(stat_date, user_id)
        recorded.set()

    monkeypatch.setattr(api.activity, "record_user_activity", record_then_signal)
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as ws:
        assert recorded.wait(timeout=2), "authenticated handshake did not record activity"
        assert api.rows() == [("2026-01-01", 42)]

        api.clock.now += timedelta(minutes=2)
        ws.send_json({"action": "ping"})
        ws.receive_json()

    assert api.rows() == [("2026-01-01", 42), ("2026-01-02", 42)]


def test_android_call_push_includes_profile_and_only_managed_avatar(activity_api, monkeypatch):
    from time import time

    import httpx
    from sqlalchemy import select

    from app import android_push, config
    from app.models import User

    api = activity_api
    cdn = 'https://cdn.example.test'
    monkeypatch.setattr(config, 'R2_PUBLIC_DOMAIN', cdn)
    monkeypatch.setattr(android_push, 'project_id', lambda: 'fixture')
    monkeypatch.setattr(android_push, '_access_token', lambda: 'Bearer fixture')
    alerts = []

    class PushClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, *, headers, json):
            alerts.append(json['message']['data'])
            return httpx.Response(200)

    monkeypatch.setattr(android_push.httpx, 'AsyncClient', PushClient)

    async def exercise():
        async with api.sessions.begin() as db:
            caller = await db.scalar(select(User).where(User.user_id == 42))
            caller.nickname, caller.age, caller.country = 'Caller', 24, 'PH'
            caller.avatar = f'{cdn}/avatar/caller.jpg'
            db.add(User(user_id=44, firebase_token='push', login_session_id='receiver'))
        assert await android_push.send_call(44, 42, '0' * 32, int(time()) + 30)
        async with api.sessions.begin() as db:
            caller = await db.scalar(select(User).where(User.user_id == 42))
            caller.avatar = 'https://external.example.test/portrait.jpg'
        assert await android_push.send_call(44, 42, '1' * 32, int(time()) + 30)

    api.client.portal.call(exercise)
    assert alerts[0]['caller_name'] == 'Caller'
    assert alerts[0]['caller_age'] == '24'
    assert alerts[0]['caller_country'] == 'PH'
    assert alerts[0]['caller_avatar'] == f'{cdn}/avatar/caller.jpg'
    assert 'caller_avatar' not in alerts[1]


def test_websocket_can_receive_server_push_without_sending_text(activity_api, monkeypatch):
    from app.routers import chat
    from app.ws_manager import WSManager

    api = activity_api
    sockets = WSManager()
    ready = Event()

    async def mark_ready(*_):
        ready.set()

    async def push_after_idle():
        # Let the old zero-second receive deadline fire before attempting the push.
        await asyncio.sleep(0.01)
        return await sockets.send_to_user(42, "ws_event_realtime_call", {"state": "ringing"})

    monkeypatch.setattr(chat, "ws_manager", sockets)
    monkeypatch.setattr(chat, "track_user_activity", mark_ready)
    # Reproduce the old 90-second application deadline without waiting 90 seconds.
    monkeypatch.setattr(chat, "WS_IDLE_TIMEOUT", 0, raising=False)
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as ws:
        assert ready.wait(timeout=2), "socket setup did not finish"
        assert api.client.portal.call(push_after_idle) == 1
        assert ws.receive_json() == {"event": "ws_event_realtime_call", "data": {"state": "ringing"}}


def test_websocket_does_not_count_ai_anchors_or_invalid_tokens(activity_api):
    api = activity_api
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(43)}") as ws:
        ws.send_json({"action": "ping"})
        ws.receive_json()
    with pytest.raises(WebSocketDisconnect):
        with api.client.websocket_connect("/api/ws/connect?token=invalid"):
            pytest.fail("WebSocket accepted an invalid token")
    assert api.rows() == []


def test_real_anchor_activity_is_tracked_once_per_day(activity_api):
    api = activity_api
    api.query('UPDATE app_users SET is_real=TRUE WHERE user_id=43')
    headers = {'Authorization': f'Bearer {api.token(43)}'}
    assert api.client.get('/api/user/info', headers=headers).status_code == 200
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(43)}') as ws:
        ws.send_json({'action': 'ping'})
        ws.receive_json()
        assert api.rows() == [('2026-01-01', 43)]
        api.clock.now += timedelta(minutes=2)
        ws.send_json({'action': 'ping'})
        ws.receive_json()
        assert api.rows() == [('2026-01-01', 43), ('2026-01-02', 43)]


def test_presence_summary_filters_wallet_eligibility_to_idle_online_users(activity_api, monkeypatch):
    from app.models import User
    from app.routers import admin_presence, realtime_calls

    api = activity_api
    package = 'com.example.activity'

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=50, package_name=package, country='US', call_card_num=1, match_card_num=1),
                User(user_id=51, package_name=package, country='US', balance=2400),
                User(user_id=52, package_name=package, country='US', balance=400),
                User(user_id=53, package_name=package, country='US', balance=9999, do_not_disturb_until=2_000_000_000),
                User(user_id=54, package_name=package, country='US', is_anchor=True, is_real=True),
                User(user_id=55, package_name=package, country='US', is_anchor=True, is_real=False),
                User(user_id=56, package_name=package, country='JP', balance=9999),
                User(user_id=57, package_name=package, country='US', balance=9999),  # Not connected.
                User(user_id=58, package_name=package, country='US', balance=9999),  # In a call.
            ])

    api.client.portal.call(seed)
    online = {50, 51, 52, 53, 54, 55, 56, 58}
    monkeypatch.setattr(admin_presence.ws_manager, 'online_user_ids', lambda: online)
    monkeypatch.setattr(admin_presence.ws_manager, 'is_online', online.__contains__)
    monkeypatch.setattr(realtime_calls, 'sessions', SimpleNamespace(active={58: object()}))
    response = api.client.get('/api/presence/summary', params={'package': package, 'country': 'US'})
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == dict(online_users=5, online_anchors=1, matchable=3, callable=2, paid_callable=1)


def test_call_records_show_realtime_calls_to_both_participants(activity_api):
    from app.call_fees import CALL_TYPE_CALL, CALL_TYPE_LIVE, CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH
    from app.models import Call, RealtimeBilling, User

    api = activity_api

    async def seed():
        async with api.sessions.begin() as db:
            db.add(User(user_id=44, is_anchor=True, login_session_id="fixture"))
            for call_id, call_type, anchor_id in (
                (1, CALL_TYPE_RTC, 43),
                (2, CALL_TYPE_RTC_MATCH, 43),
                (3, CALL_TYPE_RTC, 43),
                (4, CALL_TYPE_CALL, 43),
                (5, CALL_TYPE_LIVE, 43),
                (6, CALL_TYPE_RTC, 44),
            ):
                db.add(Call(id=call_id, user_id=42, anchor_id=anchor_id, call_type=call_type,
                            created_time=datetime(2026, 1, 1, 0, call_id), is_ended=True))
            for call_id, caller_id, callee_id in ((1, 43, 42), (2, 42, 43), (3, 42, 43), (6, 42, 44)):
                db.add(RealtimeBilling(session_id=f"rtc-{call_id}", call_id=call_id,
                                       caller_id=caller_id, callee_id=callee_id, payer_id=42,
                                       is_match=call_id == 2, price=600, opened=True,
                                       billing_period=1, applied_period=0 if call_id == 3 else 1))

    api.client.portal.call(seed)
    anchor_headers = {"Authorization": f"Bearer {api.token(43)}"}

    def history(headers, **params):
        response = api.client.get("/api/call/records", headers=headers, params=params)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def entries(history_page):
        return [(item["call_id"], item["peer_id"], item["peer_info"]["user_id"])
                for item in history_page["items"]]

    assert entries(history(api.headers)) == [(6, 44, 44), (4, 43, 43), (2, 43, 43), (1, 43, 43)]
    first_page = history(anchor_headers, page_size=1)
    assert first_page["total"] == first_page["total_pages"] == 2
    assert entries(first_page) == [(2, 42, 42)]
    assert entries(history(anchor_headers, user_id=43, page=2, page_size=1)) == [(1, 42, 42)]
    assert api.client.get("/api/call/records", headers=anchor_headers, params={"user_id": 42}).status_code == 403


def test_call_records_include_finalized_unanswered_attempts_before_pagination(activity_api):
    from app.call_fees import CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH
    from app.models import Call, CallAudit, User
    from app.realtime_billing import RealtimeMeter

    api = activity_api
    dialed = datetime(2026, 1, 1, 10)
    ended = dialed + timedelta(seconds=30)
    meter = RealtimeMeter(api.sessions)

    async def seed():
        async with api.sessions.begin() as db:
            db.add(User(user_id=44, login_session_id="fixture"))
            db.add(Call(id=1, user_id=42, anchor_id=43, call_type=CALL_TYPE_RTC, is_ended=True, is_paid=True,
                        created_time=dialed - timedelta(seconds=60), updated_time=dialed))
            db.add(CallAudit(call_id=1, user_id=42, anchor_id=43, call_type="real", dialed_by="user",
                             dialed_at=dialed - timedelta(seconds=65), ended_at=dialed, duration_seconds=60))
        for session, caller, callee, is_match, reason in (
            ("timeout", 42, 43, False, "timeout"),
            ("reject", 43, 42, False, "user_manual"),
            ("cancel", 42, 43, True, "user_manual"),
            ("ringing", 42, 43, False, None),
        ):
            await meter.reserve(SimpleNamespace(id=session, caller=caller, callee=callee, payer_id=42, price=600,
                                                is_match=is_match, dialed_at=dialed))
            if reason:
                await meter.finish(session, ended, reason=reason)

    api.client.portal.call(seed)

    def history(user_id, page=1, page_size=20):
        response = api.client.get("/api/call/records", headers={"Authorization": f"Bearer {api.token(user_id)}"},
                                  params={"page": page, "page_size": page_size})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    first_page = history(42, page_size=2)
    second_page = history(42, page=2, page_size=2)
    assert first_page["total"] == second_page["total"] == 4
    assert first_page["total_pages"] == second_page["total_pages"] == 2
    records = first_page["items"] + second_page["items"]
    assert [record["call_id"] for record in records] == [-4, -3, -2, 1]
    assert [record["call_type"] for record in records] == [CALL_TYPE_RTC_MATCH] + [CALL_TYPE_RTC] * 3
    for record in records[:3]:
        assert record["is_ended"] is True and record["is_paid"] is False
        assert record["duration_seconds"] == 0
        assert record["created_time"] == int(dialed.timestamp())
        assert record["updated_time"] == int(ended.timestamp())
    assert records[-1]["duration_seconds"] == 60 and records[-1]["is_paid"] is True
    assert all(record["peer_id"] == record["peer_info"]["user_id"] == 43 for record in records)
    anchor_records = history(43)["items"]
    assert [record["call_id"] for record in anchor_records] == [-4, -3, -2, 1]
    assert all(record["peer_id"] == record["peer_info"]["user_id"] == 42 for record in anchor_records)
    assert history(44)["items"] == []
    assert api.query("SELECT id FROM app_calls") == [(1,)]
    assert api.query("SELECT id FROM app_transactions") == []


def test_presence_prioritizes_socket_then_call_or_do_not_disturb(activity_api, monkeypatch):
    from app import presence
    from app.models import Call, Media, User, UserFollow
    from app.online_status import BUSY, LIVE, OFFLINE, ONLINE
    from app.routers import realtime_calls, users

    api = activity_api
    now = [1_800_000_000]
    monkeypatch.setattr(users, "time", lambda: now[0])
    monkeypatch.setattr(presence, "time", lambda: now[0])
    monkeypatch.setattr(realtime_calls.sessions, "active", {})

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, is_real=True, is_reward_received=True, login_session_id="fixture", gender=2),
                Media(user_id=43, is_video=True, video_type=1),
                Media(user_id=44, is_video=True, video_type=1),
                UserFollow(user_id=42, follow_user_id=44),
                Call(user_id=42, anchor_id=44, call_type=0, is_ended=True),
            ])

    api.client.portal.call(seed)
    anchor_headers = {"Authorization": f"Bearer {api.token(44)}"}

    def detail(user_id):
        response = api.client.get("/api/user/getUserDetail", params={"user_id": user_id}, headers=api.headers)
        return response.json()["data"]["online_status"]

    def set_dnd(enabled):
        response = api.client.post("/api/user/updateInfo", headers=anchor_headers, json={"do_not_disturb": enabled})
        return response.json()["data"]

    def connect(user_id):
        return api.client.websocket_connect(f"/api/ws/connect?token={api.token(user_id)}")

    assert detail(42) == detail(44) == OFFLINE
    assert detail(43) == LIVE  # AI retains legacy media rules even without a socket.
    assert set_dnd(True)["online_status"] == OFFLINE
    assert set_dnd(False)["do_not_disturb_until"] == 0

    with connect(42) as user_socket, connect(44) as anchor_socket:
        for socket in (user_socket, anchor_socket):
            socket.send_json({"action": "ping"})
            socket.receive_json()

        assert detail(42) == detail(44) == ONLINE
        call = SimpleNamespace(state="ringing")
        realtime_calls.sessions.active.update({42: call, 44: call})
        assert detail(42) == ONLINE and detail(44) == BUSY
        call.state = "accepted"
        assert detail(42) == detail(44) == BUSY

        for route in ("/api/user/getUsers", "/api/user/follows"):
            items = api.client.get(route, headers=api.headers).json()["data"]["items"]
            assert {item["user_id"]: item["online_status"] for item in items}[44] == BUSY
        records = api.client.get("/api/call/records", headers=api.headers).json()["data"]["items"]
        assert records[0]["peer_info"]["online_status"] == BUSY
        assert records[0]["peer_info"]["gender"] == 2
        assert records[0]["peer_info"]["is_anchor"] is True

        realtime_calls.sessions.active.clear()
        state = set_dnd(True)
        assert state["online_status"] == BUSY and state["do_not_disturb_until"] == now[0] + 86400
        assert detail(44) == BUSY
        now[0] += 86400
        assert detail(44) == ONLINE

    assert set_dnd(True)["do_not_disturb_until"] > now[0]
    assert detail(44) == OFFLINE


def test_real_host_direct_invite_follows_current_websocket_without_charging_until_media(activity_api, monkeypatch):
    from sqlalchemy import select
    from app import android_push
    from app.models import User
    from app.online_status import OFFLINE, ONLINE
    from app.realtime_calls import EVENT, LiveKitConfig, RealtimeCalls
    from app.routers import realtime_calls

    api = activity_api
    api.client.app.include_router(realtime_calls.router)
    api.client.app.dependency_overrides[realtime_calls.config] = lambda: LiveKitConfig('', '', '', None)
    push = AsyncMock(return_value=True)
    store = RealtimeCalls(push_invite=push)
    monkeypatch.setattr(realtime_calls, 'sessions', store)
    monkeypatch.setattr(android_push, 'project_id', lambda: 'fixture')

    async def seed():
        async with api.sessions.begin() as db:
            caller = await db.scalar(select(User).where(User.user_id == 42))
            caller.balance = 1000
            db.add(User(user_id=44, is_anchor=True, is_real=True, balance=0,
                        is_reward_received=True, call_price=600, firebase_token='push',
                        login_session_id='fixture'))

    api.client.portal.call(seed)
    path = '/api/call/realtime'
    headers = api.headers | {'X-ChatStar-Call-Client': '087a4772-131f-450a-b99d-58446316bcff'}

    def invite():
        # Legacy request without an expected quote still follows the server gate.
        return api.client.post(path, headers=headers, json={'peer_id': 44, 'billing_version': 3}).json()['data']

    def host_status():
        return api.client.get('/api/user/getUserDetail', headers=headers,
                              params={'user_id': 44}).json()['data']['online_status']

    assert host_status() == OFFLINE
    assert invite() == {'state': 'unavailable'}
    assert api.query('SELECT COUNT(*) FROM realtime_call_billing') == [(0,)]
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(44)}') as host:
        host.send_json({'action': 'ping'})
        host.receive_json()
        assert host_status() == ONLINE
        ringing = invite()
        packet = host.receive_json()
        assert packet['event'] == EVENT
        assert packet['data']['call_id'] == ringing['call_id'] and ringing['state'] == 'ringing'
        canceled = api.client.post(f"{path}/{ringing['call_id']}", headers=headers,
                                   json={'action': 'end', 'billing_version': 3}).json()['data']
        assert canceled['state'] == 'canceled'

    assert host_status() == OFFLINE
    assert invite() == {'state': 'unavailable'}
    push.assert_not_awaited()
    assert api.query('SELECT balance FROM app_users WHERE user_id IN (42, 44) ORDER BY user_id') == [(1000,), (0,)]
    assert api.query('SELECT opened, billing_period FROM realtime_call_billing') == [(0, 0)]


def test_vip_filtered_match_keeps_real_host_priority_and_uses_same_filters_for_ai_fallback(activity_api, monkeypatch):
    from time import time

    from app.realtime_calls import LiveKitConfig, RealtimeCalls
    from app.routers import realtime_calls

    api = activity_api
    api.client.app.include_router(realtime_calls.router)
    api.client.app.dependency_overrides[realtime_calls.config] = lambda: LiveKitConfig('', '', '', None)
    store = RealtimeCalls(notify=AsyncMock(return_value=1), meter=AsyncMock())
    monkeypatch.setattr(realtime_calls, 'sessions', store)
    online = {44, 45, 46}
    monkeypatch.setattr(realtime_calls.ws_manager, 'online_user_ids', lambda: set(online))
    monkeypatch.setattr(realtime_calls.ws_manager, 'is_session_online',
                        lambda uid, sid: uid in online and sid == 'fixture')
    api.query("UPDATE app_users SET is_real=0, age=30, country='India', tags='才艺' WHERE user_id=43")
    api.query("UPDATE app_users SET match_card_num=1 WHERE user_id=42")
    api.query("""INSERT INTO app_users (user_id, is_anchor, is_real, call_price, age, country, tags, login_session_id)
                 VALUES (44, 1, 1, 600, 30, 'IN', 'Show', 'fixture'),
                        (45, 1, 1, 600, 31, 'ID', 'show', 'fixture'),
                        (46, 1, 1, 600, 32, 'India', 'casual', 'fixture')""")
    api.query("INSERT INTO app_medias (user_id, is_video, video_type, url) VALUES (43, 1, 1, 'https://example.test/ai.mp4')")

    filters = {'age_min': 28, 'age_max': 33, 'region': 'indian', 'style': 'show'}
    path = '/api/call/realtime'
    headers = api.headers | {'X-ChatStar-Call-Client': '087a4772-131f-450a-b99d-58446316bcff'}

    def match(**overrides):
        body = {'mode': 'match', 'billing_version': 3, 'match_filters': filters} | overrides
        return api.client.post(path, headers=headers, json=body)

    assert match().status_code == 403
    api.query('UPDATE app_users SET vip_expire_time=? WHERE user_id=42', (int(time()) + 3600,))
    assert match(match_filters=filters | {'age_max': 29}).json()['data'] == {'state': 'no_match'}
    call = match().json()['data']
    assert call['state'] == 'ringing' and call['peer_id'] == 44
    result = api.client.post(f"{path}/{call['call_id']}", headers=headers,
                             json={'action': 'end', 'billing_version': 3, 'end_reason': 'manual'})
    assert result.json()['data']['state'] == 'canceled'
    # The skipped real host is not retried, and the other online hosts do not
    # satisfy the criteria. The fallback still sees the exact same filters.
    assert match().json()['data'] == {'state': 'no_match'}
    fallback = api.client.post('/api/call/prepare', headers=headers,
                               json={'call_type': 2, 'match_filters': filters})
    assert fallback.json()['data']['peer_id'] == 43
    assert api.query('SELECT match_card_num FROM app_users WHERE user_id=42') == [(1,)]


@pytest.mark.parametrize('is_vip', [False, True])
def test_anchor_match_applies_age_and_region_but_ignores_style(activity_api, monkeypatch, is_vip):
    from time import time

    from app.realtime_calls import LiveKitConfig, RealtimeCalls
    from app.routers import realtime_calls

    api = activity_api
    api.client.app.include_router(realtime_calls.router)
    api.client.app.dependency_overrides[realtime_calls.config] = lambda: LiveKitConfig('', '', '', None)
    store = RealtimeCalls(notify=AsyncMock(return_value=1), meter=AsyncMock())
    monkeypatch.setattr(realtime_calls, 'sessions', store)
    monkeypatch.setattr(realtime_calls.ws_manager, 'online_user_ids', lambda: {42, 44, 45})
    monkeypatch.setattr(realtime_calls.android_push, 'project_id', lambda: None)
    api.query('UPDATE app_users SET is_real=1, call_price=600, vip_expire_time=? WHERE user_id=43',
              (int(time()) + 3600 if is_vip else 0,))
    api.query("UPDATE app_users SET balance=1000, age=30, country='MX', tags='casual' WHERE user_id=42")
    api.query("""INSERT INTO app_users (user_id, is_anchor, balance, age, country, tags, login_session_id)
                 VALUES (44, 0, 1000, 40, 'MX', 'show', 'fixture'),
                        (45, 0, 1000, 30, 'US', 'show', 'fixture')""")

    path = '/api/call/realtime'
    headers = {'Authorization': f'Bearer {api.token(43)}',
               'X-ChatStar-Call-Client': '087a4772-131f-450a-b99d-58446316bcff'}
    filters = {'age_min': 25, 'age_max': 35, 'region': 'latino', 'style': 'show'}

    def match(**overrides):
        return api.client.post(path, headers=headers, json={
            'mode': 'match', 'billing_version': 3, 'match_filters': filters | overrides,
        })

    assert match(age_max=29).json()['data'] == {'state': 'no_match'}
    assert match(region='indian').json()['data'] == {'state': 'no_match'}
    response = match()
    assert response.status_code == 200, response.text
    call = response.json()['data']
    assert call['state'] == 'ringing' and call['peer_id'] == 42
    assert api.client.post(f"{path}/{call['call_id']}", headers=headers,
                           json={'action': 'end', 'billing_version': 3}).json()['data']['state'] == 'canceled'


def test_rematch_rotates_real_hosts_even_before_end_audit_commits(activity_api, monkeypatch):
    from sqlalchemy import select
    from app.call_fees import CALL_TYPE_MATCH
    from app.models import Media, User
    from app.realtime_calls import LiveKitConfig, RealtimeCalls
    from app.routers import realtime_calls

    api = activity_api
    api.client.app.include_router(realtime_calls.router)
    api.client.app.dependency_overrides[realtime_calls.config] = lambda: LiveKitConfig('', '', '', None)
    # Do not write any audits: the immediate next request must use the in-flight skip.
    store = RealtimeCalls(notify=AsyncMock(return_value=1), meter=AsyncMock())
    monkeypatch.setattr(realtime_calls, 'sessions', store)
    online = {44}
    monkeypatch.setattr(realtime_calls.ws_manager, 'online_user_ids', lambda: set(online))
    monkeypatch.setattr(realtime_calls.ws_manager, 'is_session_online',
                        lambda uid, sid: uid in online and sid == 'fixture')

    async def seed():
        async with api.sessions.begin() as db:
            caller = await db.scalar(select(User).where(User.user_id == 42))
            caller.match_card_num = 1
            for uid in (44, 45):
                db.add(User(user_id=uid, is_anchor=True, is_real=True, call_price=600,
                            login_session_id='fixture'))
            db.add(Media(user_id=43, is_video=True, video_type=1, url='https://example.test/call.mp4'))

    api.client.portal.call(seed)
    path = '/api/call/realtime'
    headers = api.headers | {'X-ChatStar-Call-Client': '087a4772-131f-450a-b99d-58446316bcff'}

    def match():
        return api.client.post(path, headers=headers, json={'mode': 'match', 'billing_version': 3}).json()['data']

    def end(call, reason):
        result = api.client.post(f"{path}/{call['call_id']}", headers=headers,
                                 json={'action': 'end', 'billing_version': 3, 'end_reason': reason})
        assert result.json()['data']['state'] == 'canceled'

    first = match()
    assert first['peer_id'] == 44
    end(first, 'client_disconnected')
    retry = match()
    assert retry['peer_id'] == 44  # A disconnect is not a dislike.
    end(retry, 'manual')

    online.add(45)
    next_call = match()
    assert next_call['peer_id'] == 45
    end(next_call, 'manual')
    assert match() == {'state': 'no_match'}  # Does not ping-pong to either host.
    assert api.query('SELECT COUNT(*) FROM call_audits') == [(0,)]

    fallback = api.client.post('/api/call/prepare', headers=headers, json={'call_type': CALL_TYPE_MATCH}).json()['data']
    assert fallback['peer_id'] == 43 and fallback['billing_pending'] is True
    assert api.query('SELECT match_card_num FROM app_users WHERE user_id=42') == [(1,)]
    paid = api.client.post('/api/call/start', headers=headers, json={'call_id': fallback['call_id']}).json()['data']
    assert paid['used_card'] is True and paid['free_seconds'] == 20
    assert api.query('SELECT match_card_num FROM app_users WHERE user_id=42') == [(0,)]


def test_rematch_uses_persisted_skips_after_restart_and_only_for_its_caller(activity_api, monkeypatch):
    from app.models import CallAudit, User
    from app.realtime_calls import LiveKitConfig, RealtimeCalls
    from app.routers import realtime_calls

    api = activity_api
    api.client.app.include_router(realtime_calls.router)
    api.client.app.dependency_overrides[realtime_calls.config] = lambda: LiveKitConfig('', '', '', None)
    store = RealtimeCalls(notify=AsyncMock(return_value=1), meter=AsyncMock())
    monkeypatch.setattr(realtime_calls, 'sessions', store)
    monkeypatch.setattr(realtime_calls.ws_manager, 'online_user_ids', lambda: {44})
    monkeypatch.setattr(realtime_calls.ws_manager, 'is_session_online',
                        lambda uid, sid: uid == 44 and sid == 'fixture')
    ended_at = api.clock.now.replace(tzinfo=None)
    clock = [ended_at + timedelta(seconds=599)]
    monkeypatch.setattr(realtime_calls, 'utc_now', lambda: clock[0])

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, is_real=True, call_price=600, login_session_id='fixture'),
                User(user_id=45, match_card_num=1, login_session_id='fixture'),
                CallAudit(user_id=42, anchor_id=44, call_type='real', is_match=True,
                          dialed_by='user', dialed_at=ended_at - timedelta(seconds=45),
                          ended_by='user', end_reason='user_manual', ended_at=ended_at),
            ])

    api.client.portal.call(seed)
    api.query('UPDATE app_users SET balance=1000 WHERE user_id=42')
    path = '/api/call/realtime'

    def sign(user_id):
        return {'Authorization': api.token(user_id), 'X-ChatStar-Call-Client': '087a4772-131f-450a-b99d-58446316bcff'}

    def invite(user_id, **data):
        return api.client.post(path, headers=sign(user_id), json=data | {'billing_version': 3}).json()['data']

    def end(user_id, call):
        api.client.post(f"{path}/{call['call_id']}", headers=sign(user_id),
                        json={'action': 'end', 'billing_version': 3})

    assert invite(42, mode='match') == {'state': 'no_match'}
    direct = invite(42, peer_id=44)
    assert direct['state'] == 'ringing'  # Explicit direct dialing is not blocked.
    end(42, direct)
    other_user = invite(45, mode='match')
    assert other_user['peer_id'] == 44
    end(45, other_user)
    clock[0] += timedelta(seconds=1)
    expired = invite(42, mode='match')
    assert expired['peer_id'] == 44
    end(42, expired)


def test_exiting_host_disappears_from_discovery_but_remains_offline_in_social_lists(activity_api, monkeypatch):
    from app import android_push
    from app.models import HostApplication, User, UserFollow
    from app.online_status import OFFLINE, ONLINE
    from app.presence_subscriptions import presence_subscriptions

    api = activity_api
    monkeypatch.setattr(android_push, 'project_id', lambda: 'fixture')

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(id=44, user_id=44, is_anchor=True, is_real=True, is_reward_received=True,
                     login_session_id='fixture', firebase_token='device'),
                HostApplication(account_id=44, user_id=44, status='active', country='Laos', languages='English',
                                updated_at=api.clock.now.replace(tzinfo=None)),
                UserFollow(user_id=42, follow_user_id=44),
                UserFollow(user_id=44, follow_user_id=42),
            ])

    api.client.portal.call(seed)

    def headers(uid):
        return {'Authorization': f'Bearer {api.token(uid)}'}

    def check_social(expected):
        for route in ('/api/user/follows', '/api/user/fans'):
            data = api.client.get(route, headers=api.headers).json()['data']
            assert data['total'] == 1
            item, = data['items']
            assert (item['user_id'], item['online_status']) == (44, expected)
        detail = api.client.get('/api/user/getUserDetail', params={'user_id': 44}, headers=api.headers)
        assert detail.json()['data']['online_status'] == expected

    def discovery(viewer_id):
        data = api.client.get('/api/user/getUsers', headers=headers(viewer_id)).json()['data']
        assert data['total'] == len(data['items'])
        return {item['user_id'] for item in data['items']}

    def receive_status(socket):
        packet = socket.receive_json()
        assert packet['event'] == 'ws_event_presence'
        return packet['data']['items']

    check_social(OFFLINE)
    assert discovery(42) == {43, 44}
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(42)}') as viewer:
        with api.client.websocket_connect(f'/api/ws/connect?token={api.token(44)}') as host:
            host.send_json({'action': 'ping'})
            host.receive_json()
            viewer.send_json({'action': 'subscribe_presence', 'data': {'user_ids': [44], 'subscription_id': 1}})
            assert receive_status(viewer) == [{'user_id': 44, 'online_status': ONLINE}]
            check_social(ONLINE)

            response = api.client.post('/api/host/exit', headers=headers(44))
            assert response.status_code == 200, response.text
            assert discovery(42) == {43}
            check_social(OFFLINE)
            api.client.portal.call(presence_subscriptions.refresh)
            assert receive_status(viewer) == [{'user_id': 44, 'online_status': OFFLINE}]

            # Finalization demotes in-place hosts without removing their existing social links.
            api.query("UPDATE host_applications SET status='exited' WHERE account_id=44")
            api.query('UPDATE app_users SET is_anchor=0 WHERE id=44')
            assert discovery(43) == {42}
            check_social(OFFLINE)
            host.send_json({'action': 'ping'})
            host.receive_json()  # The account can still connect normally.
        check_social(OFFLINE)  # Push reachability cannot override the public offline state.


def test_closed_linked_host_is_offline_without_marking_its_login_account_offline(activity_api, monkeypatch):
    from app import presence
    from app.models import HostApplication, User, UserFollow
    from app.online_status import OFFLINE, ONLINE

    api = activity_api
    monkeypatch.setattr(presence.ws_manager, 'is_online', lambda uid: uid in {44, 45})

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(id=44, user_id=44),
                User(id=45, user_id=45, is_anchor=True, is_real=True),
                HostApplication(account_id=44, user_id=44, host_account_id=45, host_user_id=45,
                                status='closed', country='Laos', languages='English',
                                updated_at=api.clock.now.replace(tzinfo=None)),
                UserFollow(user_id=42, follow_user_id=44),
                UserFollow(user_id=42, follow_user_id=45),
            ])

    api.client.portal.call(seed)
    data = api.client.get('/api/user/follows', headers=api.headers).json()['data']
    assert {item['user_id']: item['online_status'] for item in data['items']} == {44: ONLINE, 45: OFFLINE}


def test_legacy_regular_user_can_be_reached_by_push(activity_api, monkeypatch):
    from app import android_push
    from app.online_status import OFFLINE, PUSH_REACHABLE

    api = activity_api
    monkeypatch.setattr(android_push, "project_id", lambda: "fixture")
    for session_id, expected in (("fixture", PUSH_REACHABLE), (None, OFFLINE)):
        api.query("UPDATE app_users SET is_real=0, firebase_token='fixture', login_session_id=? WHERE user_id=42",
                  (session_id,))
        response = api.client.get("/api/user/getUserDetail", headers={"Authorization": api.token(43)},
                                  params={"user_id": 42})
        assert response.status_code == 200
        assert response.json()["data"]["online_status"] == expected


def test_paid_simulated_playback_makes_only_viewer_busy(activity_api):
    from app.models import Call, SimulatedBilling, User
    from app.online_status import BUSY, ONLINE

    api = activity_api

    async def set_period(period):
        async with api.sessions.begin() as db:
            if period == 0:
                db.add_all([
                    User(user_id=44, is_anchor=True, is_real=True, is_reward_received=True,
                         login_session_id="fixture"),
                    Call(id=1, user_id=42, anchor_id=44, call_type=0),
                    SimulatedBilling(call_id=1, call_price=600, start_expires_at=datetime.now()),
                ])
            else:
                billing = await db.get(SimulatedBilling, 1)
                billing.billing_period = period
                billing.paid_until = datetime.now() + timedelta(seconds=60 if period == 1 else -1)

    def status(user_id):
        return api.client.get("/api/user/info", headers={"Authorization": f"Bearer {api.token(user_id)}"}).json()["data"]["online_status"]

    api.client.portal.call(set_period, 0)
    with api.client.websocket_connect(f"/api/ws/connect?token={api.token(42)}") as viewer, \
         api.client.websocket_connect(f"/api/ws/connect?token={api.token(44)}") as anchor:
        for socket in (viewer, anchor):
            socket.send_json({"action": "ping"})
            socket.receive_json()
        assert status(42) == ONLINE
        api.client.portal.call(set_period, 1)
        assert status(42) == BUSY and status(44) == ONLINE
        api.client.portal.call(set_period, 2)
        assert status(42) == ONLINE


def test_presence_migration_keeps_existing_accounts_out_of_do_not_disturb(activity_api):
    from sqlalchemy import create_engine, text

    from app.database import _upgrade_user_presence

    with create_engine("sqlite://").begin() as db:
        db.execute(text("CREATE TABLE app_users (user_id INTEGER PRIMARY KEY)"))
        db.execute(text("INSERT INTO app_users VALUES (42)"))
        _upgrade_user_presence(db)
        db.execute(text("UPDATE app_users SET do_not_disturb_until = 100 WHERE user_id = 42"))
        _upgrade_user_presence(db)
        db.execute(text("INSERT INTO app_users (user_id) VALUES (43)"))
        assert db.execute(text("SELECT user_id, do_not_disturb_until FROM app_users ORDER BY user_id")).all() == [
            (42, 100), (43, 0),
        ]


def test_login_session_migration_preserves_accounts_and_active_session(activity_api):
    from sqlalchemy import create_engine, text

    from app.database import _upgrade_user_login_session

    with create_engine("sqlite://").begin() as db:
        db.execute(text("CREATE TABLE app_users (user_id INTEGER PRIMARY KEY)"))
        db.execute(text("INSERT INTO app_users VALUES (42), (43)"))
        _upgrade_user_login_session(db)
        db.execute(text("UPDATE app_users SET login_session_id = 'active' WHERE user_id = 43"))
        _upgrade_user_login_session(db)
        assert db.execute(text("SELECT user_id, login_session_id FROM app_users ORDER BY user_id")).all() == [
            (42, None), (43, "active"),
        ]


def test_chat_message_replay_migration_preserves_legacy_delivery_policy(activity_api):
    from sqlalchemy import create_engine, inspect, text

    from app.database import _upgrade_chat_message_replay

    with create_engine("sqlite://").begin() as db:
        db.execute(text("CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, receiver_id INTEGER, sender_id INTEGER, "
                        "content TEXT, is_delivered BOOLEAN)"))
        db.execute(text("INSERT INTO chat_messages (id, content) VALUES (1, 'legacy')"))
        _upgrade_chat_message_replay(db)
        db.execute(text("INSERT INTO chat_messages (id, content, replay_on_reconnect) "
                        "VALUES (2, 'new notification', TRUE)"))
        _upgrade_chat_message_replay(db)
        assert db.execute(text("SELECT content, replay_on_reconnect, refresh_assets_on_delivery "
                               "FROM chat_messages ORDER BY id")).all() == [
            ("legacy", 0, 0), ("new notification", 1, 0),
        ]
        assert [index['name'] for index in inspect(db).get_indexes('chat_messages')] == [
            'ix_chat_messages_pending_asset_refresh',
            'ix_chat_messages_pending_replay',
        ]


def test_one_step_host_application_records_current_consent_and_payout_email(activity_api):
    from datetime import datetime, timezone
    from hashlib import sha256
    from sqlalchemy import delete
    from app.models import HostAgreement, HostAgreementAcceptance, HostSettlementConfig

    api = activity_api
    client, headers = api.client, api.headers

    async def publish(version):
        body = f'Agreement {version}'
        digest = sha256(body.encode()).hexdigest()
        async with api.sessions.begin() as db:
            await db.execute(delete(HostAgreementAcceptance))
            await db.execute(delete(HostAgreement))
            config = await db.get(HostSettlementConfig, 1)
            if config is None:
                config = HostSettlementConfig(id=1, recruiting=True, diamonds_per_usd=1000)
                db.add(config)
            config.agreement_version = version
            db.add(HostAgreement(version=version, body=body, sha256=digest,
                                 published_at=datetime.now(timezone.utc).replace(tzinfo=None)))
        return digest

    def submit(data):
        return client.post('/api/host/apply', headers=headers, json=data)

    consent = {'version': 'host-v1', 'sha256': api.client.portal.call(publish, 'host-v1'), 'accepted': True}
    base = {'country': 'Peru', 'languages': 'Spanish', 'contact_email': 'a@example.org',
            'adult': True, 'paypal_email': 'usd@example.org'}
    data = base | {'agreement': consent}
    assert submit(base).status_code == 422
    assert submit(data | {'adult': False}).status_code == 422
    assert submit(data | {'paypal_email': 'bad'}).status_code == 422
    assert submit(data | {'agreement': consent | {'accepted': False}}).status_code == 422
    assert submit(data | {'agreement': consent | {'sha256': '0' * 64}}).status_code == 409
    assert api.query('SELECT status FROM host_applications') == []
    assert api.query('SELECT version FROM host_agreement_acceptances') == []

    assert submit(data).json()['data']['status'] == 'pending'
    assert submit(data | {'paypal_email': 'other@example.org'}).json()['data']['status'] == 'pending'
    assert api.query('SELECT user_id, version, sha256 FROM host_agreement_acceptances') == [(42, 'host-v1', consent['sha256'])]
    assert api.query('SELECT paypal_email, paypal_agreement_version FROM host_applications') == [('usd@example.org', 'host-v1')]
    overview = client.get('/api/host', headers=headers).json()['data']
    assert overview['agreement_acceptance']['version'] == 'host-v1'
    assert overview['paypal_on_file'] is True and overview['already_host'] is False
    assert 'usd@example.org' not in str(overview)
    assert client.post('/api/host/agreement/accept', headers=headers, json=consent).status_code == 409
    assert client.post('/api/host/paypal', headers=headers, json={'email': 'usd@example.org'}).status_code == 409

    assert client.post('/api/host/withdraw', headers=headers).json()['data']['status'] == 'withdrawn'
    assert api.query('SELECT paypal_email, paypal_agreement_version FROM host_applications') == [(None, None)]
    digest = api.client.portal.call(publish, 'host-v2')
    assert submit(data).status_code == 409
    current_data = data | {'agreement': consent | {'version': 'host-v2', 'sha256': digest}}
    assert submit(current_data).json()['data']['status'] == 'pending'
    assert api.query('SELECT paypal_agreement_version FROM host_applications') == [('host-v2',)]

    api.query("UPDATE host_applications SET status = 'rejected', rejection_reason = ? WHERE user_id = 42",
              ('Please verify your payout email.',))
    rejected = client.get('/api/host', headers=headers).json()['data']
    assert (rejected['status'], rejected['rejection_reason']) == ('rejected', 'Please verify your payout email.')
    other = client.get('/api/host', headers={'Authorization': api.token(43)}).json()['data']
    assert other['status'] is None and other['rejection_reason'] is None
    assert submit(current_data).json()['data']['status'] == 'pending'
    assert api.query('SELECT status, rejection_reason FROM host_applications') == [('pending', None)]
    assert client.get('/api/host', headers=headers).json()['data']['rejection_reason'] is None


    # The admin approves the original row. The existing session now resolves
    # to the host role and reads settlements without a new token or account ID.
    api.query("UPDATE app_users SET is_anchor = TRUE, is_real = TRUE, balance = 987 WHERE user_id = 42")
    api.query("UPDATE host_applications SET status = 'active' WHERE user_id = 42")
    profile = client.get('/api/user/info', headers=headers).json()['data']
    assert profile['user_id'] == 42 and profile['balance'] == 987
    assert profile['is_anchor'] and profile['has_host_income']
    assert not profile['has_legacy_linked_profile']
    assert client.get('/api/host', headers=headers).json()['data']['has_host_income'] is True

    from app.realtime_billing import RealtimeMeter

    async def reserve_as_user():
        return await RealtimeMeter(api.sessions).reserve(SimpleNamespace(
            id='stale-preflight', caller=42, callee=43, payer_id=42, price=1000,
            is_match=False, expected_sessions=('fixture', 'fixture')))

    assert client.portal.call(reserve_as_user) is False
    assert api.query("SELECT session_id FROM realtime_call_billing WHERE session_id = 'stale-preflight'") == []
    assert client.get('/api/host/income', headers=headers).status_code == 200
    assert submit(current_data).status_code == 409
    assert client.post('/api/auth/switchIdentity', headers=headers, json={'identity': 'user'}).status_code == 410


@pytest.mark.parametrize('online', [True, False], ids=['online', 'reconnect'])
@pytest.mark.parametrize('content', ['Your host profile is active.', 'Your host application was not approved.\n\nReason: Update your details.'],
                         ids=['approval', 'rejection'])
def test_admin_host_review_pushes_only_system_chat(activity_api, online, content):
    from app.chat_delivery import deliver_online_system_messages
    from app.ws_manager import WS_EVENT_SEND_CHAT_MESSAGE

    api = activity_api
    endpoint = f'/api/ws/connect?token={api.token(42)}'

    def commit_admin_message():
        api.query("INSERT INTO chat_messages (msg_no, sender_id, receiver_id, msg_type, content, created_time, "
                  "is_delivered, is_read, replay_on_reconnect) VALUES ('host-review', 999999, 42, 'text', "
                  "?, 1700000000, FALSE, FALSE, TRUE)", (content,))

    if not online:
        commit_admin_message()
        api.client.portal.call(deliver_online_system_messages)
        assert api.query("SELECT is_delivered FROM chat_messages WHERE msg_no='host-review'") == [(0,)]
    with api.client.websocket_connect(endpoint) as ws:
        if online:
            ws.send_json({'action': 'ping'})
            ws.receive_json()
            commit_admin_message()
            api.client.portal.call(deliver_online_system_messages)
        event = ws.receive_json()
        assert event['event'] == WS_EVENT_SEND_CHAT_MESSAGE
        assert event['data']['id'] == 'host-review'
        assert event['data']['content'] == content
        ws.send_json({'action': 'ping'})
        assert ws.receive_json()['event'] != WS_EVENT_SEND_CHAT_MESSAGE
        assert api.query("SELECT is_delivered FROM chat_messages WHERE msg_no='host-review'") == [(1,)]


@pytest.mark.parametrize('online', [True, False], ids=['online', 'reconnect'])
def test_admin_recharge_pushes_committed_wallet_and_system_chat(activity_api, monkeypatch, online):
    from sqlalchemy import text

    from app import android_push
    from app.chat_delivery import deliver_online_system_messages
    from app.ws_manager import WS_EVENT_SEND_CHAT_MESSAGE, WS_EVENT_USER_ASSETS_CHANGED, ws_manager

    api = activity_api
    push = AsyncMock()
    monkeypatch.setattr(android_push, 'project_id', lambda: 'test-project')
    monkeypatch.setattr(android_push, 'send_chat', push)

    async def commit_admin_payment():
        async with api.sessions.begin() as db:
            await db.execute(text('UPDATE app_users SET balance = 125, total = 125 WHERE user_id = 42'))
            # Mirror the shared row written by admin, rather than enqueue via API chat helpers.
            await db.execute(text("INSERT INTO chat_messages "
                                  "(msg_no, sender_id, receiver_id, msg_type, content, created_time, "
                                  "is_delivered, is_read, replay_on_reconnect, refresh_assets_on_delivery) "
                                  "VALUES ('admin-recharge', 999999, 42, 'text', 'Recharge successful!', "
                                  "1700000000, FALSE, FALSE, TRUE, TRUE)"))
        async with api.sessions.begin() as db:
            await db.execute(text('UPDATE app_users SET balance = 100 WHERE user_id = 42'))

    delivery_status = "SELECT is_delivered FROM chat_messages WHERE msg_no = 'admin-recharge'"
    endpoint = f"/api/ws/connect?token={api.token(42)}"
    if not online:
        api.client.portal.call(commit_admin_payment)
        api.client.portal.call(deliver_online_system_messages)
        assert api.query(delivery_status) == [(0,)]

    with api.client.websocket_connect(endpoint) as ws:
        if online:
            ws.send_json({'action': 'ping'})
            ws.receive_json()
            api.client.portal.call(commit_admin_payment)
            # A failed asset send must not consume the notification. Use real WS on retry.
            with monkeypatch.context() as failure:
                failed_send = AsyncMock(return_value=0)
                failure.setattr(ws_manager, 'send_to_user', failed_send)
                api.client.portal.call(deliver_online_system_messages)
                failed_send.assert_awaited_once()
                assert failed_send.await_args.args[1] == WS_EVENT_USER_ASSETS_CHANGED
                assert api.query(delivery_status) == [(0,)]
            api.client.portal.call(deliver_online_system_messages)

        assets = ws.receive_json()
        assert assets['event'] == WS_EVENT_USER_ASSETS_CHANGED
        assert assets['data']['balance'] == 100  # Not an older grant amount or wallet snapshot.
        assert assets['data']['total'] == 125
        chat = ws.receive_json()
        assert chat['event'] == WS_EVENT_SEND_CHAT_MESSAGE
        assert chat['data']['id'] == 'admin-recharge'
        assert chat['data']['user_id'] == 999999
        assert chat['data']['content'] == 'Recharge successful!'
        # After replay has finished, a further poll must not send either packet again.
        ws.send_json({'action': 'ping'})
        assert ws.receive_json()['event'] not in (WS_EVENT_USER_ASSETS_CHANGED, WS_EVENT_SEND_CHAT_MESSAGE)
        with monkeypatch.context() as duplicate:
            unexpected_send = AsyncMock()
            duplicate.setattr(ws_manager, 'send_to_user', unexpected_send)
            api.client.portal.call(deliver_online_system_messages)
            unexpected_send.assert_not_awaited()
        assert api.query(delivery_status) == [(1,)]
    push.assert_not_awaited()


def test_presence_subscription_snapshot_changes_and_cleanup(activity_api, monkeypatch):
    from app import presence
    from app.models import User
    from app.online_status import BUSY, OFFLINE, ONLINE
    from app.presence_subscriptions import presence_subscriptions
    from app.routers import realtime_calls

    api = activity_api
    now = [1_800_000_000]
    monkeypatch.setattr(presence, 'time', lambda: now[0])
    monkeypatch.setattr(realtime_calls.sessions, 'active', {})

    async def seed():
        async with api.sessions.begin() as db:
            db.add(User(user_id=44, is_anchor=True, is_real=True,
                        is_reward_received=True, login_session_id='fixture'))
    api.client.portal.call(seed)

    def subscribe(ws, ids, revision):
        ws.send_json({'action': 'subscribe_presence', 'data': {
            'user_ids': ids, 'subscription_id': revision}})
        packet = ws.receive_json()
        assert packet['event'] == 'ws_event_presence'
        assert packet['data']['subscription_id'] == revision
        return {item['user_id']: item['online_status'] for item in packet['data']['items']}

    def refresh():
        api.client.portal.call(presence_subscriptions.refresh)

    def changes(ws):
        return {item['user_id']: item['online_status'] for item in ws.receive_json()['data']['items']}

    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(42)}') as viewer:
        # AI anchors and unknown IDs are excluded. Ordinary users with is_real=False remain eligible.
        assert subscribe(viewer, [42, 43, 44, 44, 999], 1) == {42: ONLINE, 44: OFFLINE}
        refresh()
        viewer.send_json({'action': 'ping'})
        assert viewer.receive_json()['event'] == 'error'  # No unchanged-state broadcast.
        with api.client.websocket_connect(f'/api/ws/connect?token={api.token(44)}') as anchor:
            anchor.send_json({'action': 'ping'})
            anchor.receive_json()
            refresh()
            assert changes(viewer) == {44: ONLINE}
            call = SimpleNamespace(state='accepted')
            realtime_calls.sessions.active.update({42: call, 44: call})
            refresh()
            assert changes(viewer) == {42: BUSY, 44: BUSY}
            realtime_calls.sessions.active.clear()
            api.query('UPDATE app_users SET do_not_disturb_until=? WHERE user_id=44', (now[0] + 10,))
            refresh()
            assert changes(viewer) == {42: ONLINE}
            now[0] += 10
            refresh()
            assert changes(viewer) == {44: ONLINE}
        refresh()
        assert changes(viewer) == {44: OFFLINE}
        assert subscribe(viewer, [42], 2) == {42: ONLINE}
        assert subscribe(viewer, [], 3) == {}
        assert not presence_subscriptions._subscriptions
    assert not presence_subscriptions._subscriptions


@pytest.mark.parametrize('data', [None, {}, {'user_ids': '42'}, {'user_ids': [True]},
                                    {'user_ids': [-1]}, {'user_ids': [2**64]},
                                    {'user_ids': list(range(1, 52))},
                                    {'user_ids': [42], 'subscription_id': True}])
def test_presence_subscription_validates_actions(activity_api, data):
    api = activity_api
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(42)}') as socket:
        socket.send_json({'action': 'subscribe_presence', 'data': data})
        assert socket.receive_json()['event'] == 'error'
        socket.send_json({'action': 'ping'})
        assert socket.receive_json()['event'] == 'error'


def test_presence_subscriptions_are_socket_scoped_and_revoked_with_session(activity_api):
    from app.presence_subscriptions import presence_subscriptions
    from app.ws_manager import ws_manager
    api = activity_api
    url = f'/api/ws/connect?token={api.token(42)}'
    with api.client.websocket_connect(url) as first, api.client.websocket_connect(url) as second:
        for socket, ids in ((first, [42]), (second, [43])):
            socket.send_json({'action': 'subscribe_presence', 'data': {'user_ids': ids}})
            packet = socket.receive_json()
            assert len(packet['data']['items']) == (1 if ids == [42] else 0)
        assert len(presence_subscriptions._subscriptions) == 1
        # A remote login can revoke the idle subscription before the session monitor runs.
        api.query("UPDATE app_users SET login_session_id='new-login' WHERE user_id=42")
        api.client.portal.call(presence_subscriptions.refresh)
        with pytest.raises(WebSocketDisconnect) as closed:
            first.receive_json()
        assert closed.value.code == 4409
        assert not presence_subscriptions._subscriptions
        assert not ws_manager.is_online(42)


def test_presence_monitor_pushes_without_client_polling(activity_api):
    from app.presence_subscriptions import presence_subscriptions
    api = activity_api
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(42)}') as socket:
        socket.send_json({'action': 'subscribe_presence', 'data': {'user_ids': [42]}})
        assert socket.receive_json()['data']['items'] == [{'user_id': 42, 'online_status': 0}]
        monitor = api.client.portal.start_task_soon(presence_subscriptions.monitor)
        try:
            api.query('UPDATE app_users SET do_not_disturb_until=9999999999 WHERE user_id=42')
            assert socket.receive_json()['data']['items'] == [{'user_id': 42, 'online_status': 3}]
        finally:
            monitor.cancel()


def test_presence_subscriptions_on_two_sockets_do_not_replace_each_other(activity_api):
    from app.presence_subscriptions import presence_subscriptions
    api = activity_api
    url = f'/api/ws/connect?token={api.token(42)}'
    with api.client.websocket_connect(url) as first, api.client.websocket_connect(url) as second:
        for socket in (first, second):
            socket.send_json({'action': 'subscribe_presence', 'data': {'user_ids': [42]}})
            socket.receive_json()
        assert len(presence_subscriptions._subscriptions) == 2
        first.send_json({'action': 'subscribe_presence', 'data': {'user_ids': []}})
        assert first.receive_json()['data']['items'] == []
        assert len(presence_subscriptions._subscriptions) == 1
        api.query('UPDATE app_users SET do_not_disturb_until=9999999999 WHERE user_id=42')
        api.client.portal.call(presence_subscriptions.refresh)
        assert second.receive_json()['data']['items'] == [{'user_id': 42, 'online_status': 3}]
        first.send_json({'action': 'ping'})
        assert first.receive_json()['event'] == 'error'
    assert not presence_subscriptions._subscriptions


def test_presence_subscription_accepts_fifty_ids(activity_api):
    api = activity_api
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(42)}') as socket:
        socket.send_json({'action': 'subscribe_presence', 'data': {'user_ids': list(range(1, 51))}})
        packet = socket.receive_json()
        assert packet['event'] == 'ws_event_presence'
        assert packet['data']['items'] == [{'user_id': 42, 'online_status': 0}]
        socket.send_json({'action': 'subscribe_presence', 'data': {'user_ids': list(range(1, 52))}})
        assert 'at most 50' in socket.receive_json()['data']['msg']


class _PresenceSocket:
    def __init__(self):
        self.send_text = AsyncMock()
        self.close = AsyncMock()


@pytest.fixture
def presence_registry(activity_api, monkeypatch):
    from app import presence_subscriptions as module
    from app.ws_manager import ws_manager

    registry = module.PresenceSubscriptions()
    monkeypatch.setattr(module, 'presence_subscriptions', registry)
    sockets = []

    async def connect():
        socket = _PresenceSocket()
        sockets.append(socket)
        await ws_manager.connect(42, socket, 'fixture')
        return socket

    yield SimpleNamespace(registry=registry, connect=connect, module=module, api=activity_api)

    async def cleanup():
        for socket in sockets:
            await ws_manager.disconnect(42, socket)

    activity_api.client.portal.call(cleanup)


def test_slow_presence_snapshot_allows_other_sockets_to_subscribe(presence_registry):
    state = presence_registry

    async def check():
        slow, healthy = await state.connect(), await state.connect()
        started, release = asyncio.Event(), asyncio.Event()

        async def send(payload):
            started.set()
            await release.wait()

        slow.send_text.side_effect = send
        pending = asyncio.create_task(state.registry.subscribe(42, 'fixture', slow, {42}, 1))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            await asyncio.wait_for(state.registry.subscribe(42, 'fixture', healthy, {42}, 1), timeout=1)
            healthy.send_text.assert_awaited_once()
            assert not pending.done()
        finally:
            release.set()
            await pending

    state.api.client.portal.call(check)


def test_slow_presence_refresh_allows_other_updates_and_new_subscriptions(presence_registry):
    state = presence_registry

    async def check():
        slow, healthy = await state.connect(), await state.connect()
        for socket in (slow, healthy):
            await state.registry.subscribe(42, 'fixture', socket, {42}, 1)
        started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send_slow(payload):
            started.set()
            await release.wait()

        async def send_healthy(payload):
            delivered.set()

        slow.send_text.side_effect = send_slow
        healthy.send_text.side_effect = send_healthy
        state.api.query('UPDATE app_users SET do_not_disturb_until=9999999999 WHERE user_id=42')
        pending = asyncio.create_task(state.registry.refresh())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            await asyncio.wait_for(delivered.wait(), timeout=1)
            newcomer = await state.connect()
            await asyncio.wait_for(state.registry.subscribe(42, 'fixture', newcomer, {42}, 1), timeout=1)
            newcomer.send_text.assert_awaited_once()
            assert not pending.done()
        finally:
            release.set()
            await pending
        assert state.registry._subscriptions[healthy].last == {42: 3}

    state.api.client.portal.call(check)


def test_replacing_presence_subscription_serializes_sends_and_ignores_old_work(presence_registry):
    import json

    state = presence_registry

    async def check():
        socket = await state.connect()
        started, release = asyncio.Event(), asyncio.Event()
        revisions = []

        async def send(payload):
            started.set()
            await release.wait()
            revisions.append(json.loads(payload)['data']['subscription_id'])

        socket.send_text.side_effect = send
        first = asyncio.create_task(state.registry.subscribe(42, 'fixture', socket, {42}, 1))
        second = None
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            previous = state.registry._subscriptions[socket]
            second = asyncio.create_task(state.registry.subscribe(42, 'fixture', socket, {42}, 2))

            async def wait_for_replacement():
                while state.registry._subscriptions[socket].subscription_id != 2:
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_replacement(), timeout=1)
            socket.send_text.assert_awaited_once()
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second is not None else []))
        assert revisions == [1, 2]
        current = state.registry._subscriptions[socket]
        await state.registry._send(socket, previous, {42: 1})
        assert state.registry._subscriptions[socket] is current
        assert revisions == [1, 2]

    state.api.client.portal.call(check)


@pytest.mark.parametrize('close_fails', [False, True])
def test_presence_send_timeout_closes_socket_and_allows_reconnect(presence_registry, monkeypatch, close_fails):
    from app.ws_manager import ws_manager

    state = presence_registry
    monkeypatch.setattr(state.module, 'PRESENCE_SEND_TIMEOUT', 0.01)

    async def check():
        socket = await state.connect()
        blocked = asyncio.Event()
        async def send(payload):
            await blocked.wait()

        socket.send_text.side_effect = send
        if close_fails:
            socket.close.side_effect = RuntimeError('transport already closed')
        await state.registry.subscribe(42, 'fixture', socket, {42}, 1)
        socket.close.assert_awaited_once_with(code=1011)
        assert socket not in state.registry._subscriptions
        assert not ws_manager.is_online(42)
        replacement = await state.connect()
        await state.registry.subscribe(42, 'fixture', replacement, {42}, 2)
        replacement.send_text.assert_awaited_once()
        assert ws_manager.is_online(42)

    state.api.client.portal.call(check)


def test_presence_monitor_checks_every_five_seconds(presence_registry, monkeypatch):
    state = presence_registry
    assert state.module.PRESENCE_REFRESH_INTERVAL == 5
    clock = SimpleNamespace(now=0.0)
    delays = []

    async def sleep(delay):
        delays.append(delay)
        clock.now += delay
        if len(delays) == 3:
            raise asyncio.CancelledError

    async def refresh():
        clock.now += 2

    monkeypatch.setattr(state.registry, 'refresh', refresh)
    monkeypatch.setattr(state.module, 'asyncio', SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock.now), sleep=sleep,
    ))

    async def check():
        with pytest.raises(asyncio.CancelledError):
            await state.registry.monitor()
        assert delays == [5, 3, 3]

    state.api.client.portal.call(check)


@pytest.fixture
def linked_login(activity_api):
    from sqlalchemy import select

    from app.models import HostApplication, User, UserFollow
    from app.security import get_hash

    api = activity_api
    host_uid = 100000042
    password = 'owner-password'

    async def seed():
        async with api.sessions.begin() as db:
            owner = await db.scalar(select(User).where(User.user_id == 42))
            owner.device_id = owner.login_device_id = 'bound-device'
            owner.login_device_credential_digest = sha256(_DEVICE_CREDENTIAL.encode()).hexdigest()
            owner.password = get_hash(password)
            owner.balance = 9000
            owner.firebase_token = 'owner-push'
            db.add_all([
                User(id=500, user_id=host_uid, is_anchor=True, balance=123, do_not_disturb_until=987,
                     login_session_id='fixture', firebase_token='host-push'),
                HostApplication(account_id=owner.id, user_id=42, host_account_id=500, host_user_id=host_uid,
                                status='active', country='US', languages='English', updated_at=datetime.now(timezone.utc)),
                UserFollow(user_id=host_uid, follow_user_id=43),
            ])

    api.client.portal.call(seed)
    return api, host_uid, password


@pytest.mark.parametrize('method', ['Guest', 'Password', 'HostPassword', 'Google', 'LegacyGoogle'])
def test_linked_account_logs_in_directly_as_host(linked_login, verify_test_google_identity, method):
    api, host_uid, password = linked_login
    payload = None
    if method in ('Password', 'HostPassword'):
        payload = {'user_id': host_uid if method == 'HostPassword' else 42, 'password': password}
        method = 'Password'
    elif method in ('Google', 'LegacyGoogle'):
        column = 'google_login_subject' if method == 'Google' else 'google_id'
        api.query(f"UPDATE app_users SET {column}='google-42' WHERE user_id=42")
        method, payload = 'Google', {'access_token': 'fixture'}

    response = api.client.post(f'/api/auth/login{method}', headers=_device_login_headers('bound-device'), json=payload)
    assert response.status_code == 200, response.text
    session = response.json()['data']
    profile = session['user']
    assert profile['user_id'] == host_uid and profile['is_anchor'] is True
    assert profile['balance'] == 123 and profile['follow_count'] == 1
    assert profile['do_not_disturb_until'] == 987
    assert profile['has_legacy_linked_profile'] and profile['has_password'] is True
    assert 'alternate_identity' not in profile
    assert session['alternateUserId'] == 42
    assert api.rows() == []
    assert api.query('SELECT balance, login_session_id, firebase_token FROM app_users WHERE user_id=42') == [(9000, None, None)]
    assert api.query('SELECT firebase_token FROM app_users WHERE user_id=?', (host_uid,)) == [(None,)]

    for token in (api.token(42), api.token(host_uid)):
        assert api.client.get('/api/user/info', headers={'Authorization': token}).status_code == 401
    active = {'Authorization': session['accessToken']}
    assert api.client.get('/api/user/info', headers=active).json()['data']['user_id'] == host_uid
    switched = api.client.post('/api/auth/switchIdentity', headers=active, json={'identity': 'user'})
    assert switched.status_code == 410, switched.text
    assert api.client.get('/api/user/info', headers=active).json()['data']['user_id'] == host_uid


def test_host_number_password_binds_only_original_account_even_after_exit(linked_login):
    api, host_uid, password = linked_login
    api.query('UPDATE app_users SET device_id=NULL, login_device_id=NULL, login_device_credential_digest=NULL WHERE user_id=42')
    api.query("UPDATE host_applications SET status='exited'")
    original_password = api.query('SELECT password FROM app_users WHERE user_id=42')[0][0]
    headers = _device_login_headers('fresh-device')
    result = api.client.post('/api/auth/loginPassword', headers=headers,
                             json={'user_id': host_uid, 'password': password})
    assert result.status_code == 200, result.text
    assert result.json()['data']['user']['user_id'] == host_uid
    assert api.query('SELECT user_id, login_device_id, login_device_credential_digest, password '
                     'FROM app_users WHERE user_id IN (42, ?) ORDER BY user_id', (host_uid,)) == [
        (42, 'fresh-device', sha256(_DEVICE_CREDENTIAL.encode()).hexdigest(), original_password),
        (host_uid, None, None, None),
    ]
    guest = api.client.post('/api/auth/loginGuest', headers=headers)
    assert guest.status_code == 200, guest.text
    assert guest.json()['data']['user']['user_id'] == host_uid


@pytest.mark.parametrize('rejection, status_code', [
    ('wrong_password', 401), ('blocked_owner', 403), ('blocked_host', 403),
    ('pending', 401), ('review_host', 401), ('review_device', 401),
    ('mismatched_owner', 401), ('mismatched_host', 401), ('not_anchor', 401),
])
def test_host_number_password_rejection_does_not_change_either_account(linked_login, rejection, status_code):
    api, host_uid, password = linked_login
    if rejection == 'wrong_password':
        password = 'wrong'
    elif rejection in ('blocked_owner', 'blocked_host'):
        api.query('INSERT INTO app_black_white_user (user_id, status) VALUES (?, 1)',
                  (42 if rejection == 'blocked_owner' else host_uid,))
    elif rejection == 'pending':
        api.query("UPDATE host_applications SET status='pending'")
    elif rejection == 'review_host':
        api.query('UPDATE app_users SET is_review=1 WHERE user_id=?', (host_uid,))
    elif rejection == 'review_device':
        api.query("INSERT INTO app_black_white_device (device_id, status) VALUES ('bound-device', 0)")
    elif rejection == 'mismatched_owner':
        api.query('UPDATE host_applications SET user_id=43')
    elif rejection == 'mismatched_host':
        api.query('UPDATE host_applications SET host_user_id=43')
    elif rejection == 'not_anchor':
        api.query('UPDATE app_users SET is_anchor=0 WHERE user_id=?', (host_uid,))
    snapshot = 'SELECT * FROM app_users WHERE user_id IN (42, ?) ORDER BY user_id'
    before = api.query(snapshot, (host_uid,))

    result = api.client.post('/api/auth/loginPassword',
                             headers=_device_login_headers('bound-device', _REPLACEMENT_CREDENTIAL),
                             json={'user_id': host_uid, 'password': password})

    assert result.status_code == status_code, result.text
    assert api.query(snapshot, (host_uid,)) == before


def test_host_number_password_rechecks_binding_after_discovery(linked_login, monkeypatch):
    from sqlalchemy import text

    from app.routers import auth

    api, host_uid, password = linked_login
    original_lookup = auth.hosting_binding

    async def change_status_after_lookup(db, user):
        binding = await original_lookup(db, user)
        if user.user_id == host_uid:
            assert binding.status == 'active'
            # Simulate a change after discovery without refreshing the ORM's cached row.
            await db.execute(text("UPDATE host_applications SET status='pending' WHERE host_user_id=:uid"),
                             {'uid': host_uid})
        return binding

    monkeypatch.setattr(auth, 'hosting_binding', change_status_after_lookup)
    result = api.client.post('/api/auth/loginPassword', headers=_device_login_headers('bound-device'),
                             json={'user_id': host_uid, 'password': password})
    assert result.status_code == 401, result.text
    assert api.query('SELECT login_session_id FROM app_users WHERE user_id=?', (host_uid,)) == [('fixture',)]


@pytest.mark.parametrize('unavailable', ['pending', 'closed', 'host_review', 'device_review', 'missing_host'])
def test_unavailable_host_keeps_user_mode_at_login(linked_login, unavailable):
    api, host_uid, _ = linked_login
    if unavailable == 'host_review':
        api.query('UPDATE app_users SET is_review=1 WHERE user_id=?', (host_uid,))
    elif unavailable == 'device_review':
        api.query("INSERT INTO app_black_white_device (device_id, status) VALUES ('bound-device', 0)")
    elif unavailable == 'missing_host':
        api.query('UPDATE host_applications SET host_user_id=NULL')
    else:
        api.query('UPDATE host_applications SET status=?', (unavailable,))

    result = api.client.post('/api/auth/loginGuest', headers=_device_login_headers('bound-device'))
    assert result.status_code == 200, result.text
    assert result.json()['data']['user']['user_id'] == 42


@pytest.mark.parametrize('blocked_id', [42, 100000042])
def test_linked_login_checks_both_identities_before_issuing_host_session(linked_login, blocked_id):
    api, _, _ = linked_login
    api.query('INSERT INTO app_black_white_user (user_id, status) VALUES (?, 1)', (blocked_id,))
    result = api.client.post('/api/auth/loginGuest', headers=_device_login_headers('bound-device'))
    assert result.status_code == 403


def test_linked_host_sessions_and_business_data_remain_separate(activity_api, monkeypatch):
    from sqlalchemy import select
    from app.models import Gift, HostApplication, HostPayout, HostSettlementConfig, User, UserFollow
    from app.routers import gifts, hosts, realtime_calls
    from app.realtime_billing import RealtimeMeter
    from app.realtime_calls import LiveKitConfig

    api = activity_api
    for module in (gifts, hosts, realtime_calls):
        api.client.app.include_router(module.router)
    api.client.app.dependency_overrides[realtime_calls.config] = lambda: LiveKitConfig('', '', '', None)
    monkeypatch.setattr(realtime_calls.ws_manager, 'online_user_ids', lambda: {42, 100000042})
    path = '/api/auth/switchIdentity'
    host_uid = 100000042

    async def seed():
        async with api.sessions.begin() as db:
            owner = await db.scalar(select(User).where(User.user_id == 42))
            owner.balance = 10000
            owner.firebase_token = 'old-fcm-token'
            owner.is_real = True
            db.add_all([User(id=500, user_id=host_uid, nickname='Independent host', is_anchor=True,
                             is_real=True, balance=0, is_reward_received=True),
                        UserFollow(user_id=42, follow_user_id=43),
                        User(user_id=44, balance=4000, login_session_id='fixture', is_real=True),
                        HostSettlementConfig(id=1, diamonds_per_usd=5000, net_revenue_bps=8500),
                        Gift(id=9, gift_name='Gift', gift_price=1000),
                        HostApplication(account_id=owner.id, user_id=42, status='approved',
                                        country='Indonesia', languages='Indonesian', updated_at=datetime(2026, 4, 1))])

    asyncio.run(seed())
    client = api.client
    old = api.headers
    assert client.post(path, headers=old, json={'identity': 'host'}).status_code == 410
    api.query('UPDATE host_applications SET host_account_id=500, host_user_id=?, status=\'active\', '
              "paypal_email='test@example.org'", (host_uid,))
    app = client.get('/api/host', headers=old).json()['data']
    assert app['has_host_income'] is False and app['already_host'] is False
    assert client.get('/api/host/income', headers=old).status_code == 403
    assert client.post('/api/host/exit', headers=old).status_code == 409
    assert client.get('/api/user/getUserDetail', headers=old, params={'user_id': host_uid}).status_code == 200
    info = client.get('/api/user/getUsers', headers=old).json()['data']
    assert host_uid not in [item['user_id'] for item in info['items']]
    other_host = {'Authorization': api.token(43)}
    public = client.get('/api/user/getUserDetail', headers=other_host, params={'user_id': host_uid}).json()['data']
    assert 'has_legacy_linked_profile' not in public and 'host_account_id' not in public

    for url, body in [('/api/user/sendGift', {'user_id': host_uid, 'gift_id': 9}),
                      ('/api/chat/send', {'receiver_id': host_uid, 'content': 'hello'}),
                      ('/api/user/follow', {'target_user_id': host_uid}),
                      ('/api/user/like', {'target_user_id': host_uid})]:
        assert client.post(url, headers=old, json=body).status_code == 400
    call_headers = old | {'X-ChatStar-Call-Client': '087a4772-131f-450a-b99d-58446316bcff'}
    result = client.post('/api/call/realtime', headers=call_headers, json={'peer_id': host_uid, 'billing_version': 3})
    assert result.json()['data']['state'] == 'unavailable'
    assert api.query('SELECT balance FROM app_users WHERE user_id=42') == [(10000,)]
    assert api.query('SELECT COUNT(*) FROM app_user_follows WHERE user_id=42') == [(1,)]

    async def reserve(call_id, expected_sessions):
        return await RealtimeMeter(api.sessions).reserve(SimpleNamespace(
            id=call_id, caller=42, callee=43, payer_id=42, price=1000,
            is_match=False, expected_sessions=expected_sessions))

    api.query("UPDATE app_users SET device_id='bound-device' WHERE user_id=42")
    response = client.post('/api/auth/loginGuest', headers=_device_login_headers('bound-device'))
    assert response.status_code == 200, response.text
    session = response.json()['data']
    assert session['user']['user_id'] == host_uid
    assert session['user']['balance'] == 0 and session['user']['follow_count'] == 0
    assert session['user']['has_legacy_linked_profile'] is True
    assert api.query('SELECT login_session_id, firebase_token FROM app_users WHERE user_id=42') == [(None, None)]
    assert client.get('/api/user/info', headers=old).status_code == 401
    assert asyncio.run(reserve('late', ('fixture', 'fixture'))) is False

    host = {'Authorization': session['accessToken']}
    result = client.post('/api/user/sendGift', headers={'Authorization': api.token(44)},
                         json={'user_id': host_uid, 'gift_id': 9})
    assert result.json()['code'] == 200
    assert api.query('SELECT account_id, usd_micros FROM host_earnings') == [(500, 102_000)]
    assert api.query('SELECT balance FROM app_users WHERE user_id=?', (host_uid,)) == [(0,)]
    assert client.get('/api/host/income', headers=host).json()['data']['unbilled_cents'] == 10

    async def seed_bill():
        async with api.sessions.begin() as db:
            db.add(HostPayout(account_id=500, month='2026-04', gross_cents=1200, status='pending',
                              paypal_email='test@example.org', due_on='2026-05-10'))

    asyncio.run(seed_bill())
    assert client.get('/api/host/income', headers=host).json()['data']['awaiting_payment_cents'] == 1200
    assert client.post('/api/host/exit', headers=host).json()['data']['status'] == 'exiting'
    api.query("UPDATE host_applications SET status='exited'")
    assert client.get('/api/host/income', headers=host).json()['data']['awaiting_payment_cents'] == 1200
    assert client.post(path, headers=host, json={'identity': 'user'}).status_code == 410
    assert client.get('/api/host/income', headers=host).status_code == 200
    assert api.query('SELECT balance FROM app_users WHERE user_id=42') == [(10000,)]
    assert client.post('/api/user/setPassword', headers=host, json={'password': 'owner-test-password'}).status_code == 200
    assert api.query('SELECT password FROM app_users WHERE user_id=?', (host_uid,)) == [(None,)]
    logged_in = client.post('/api/auth/loginPassword', headers=_device_login_headers('bound-device'),
                            json={'user_id': 42, 'password': 'owner-test-password'})
    assert logged_in.status_code == 200, logged_in.text
    assert logged_in.json()['data']['user']['user_id'] == host_uid
    assert client.get('/api/user/info', headers=host).status_code == 401


def test_aib_user_excludes_real_and_managed_hosts(activity_api):
    from app.models import HostApplication, Media, User

    api = activity_api

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, is_real=True),
                User(user_id=45, is_anchor=True, is_real=False),
                User(user_id=46, is_anchor=True, is_real=True),
                HostApplication(
                    account_id=44,
                    user_id=44,
                    host_user_id=44,
                    country="US",
                    languages="en",
                    status="active",
                    updated_at=datetime.now(),
                ),
                Media(user_id=44, url="https://example.test/real.mp4", is_video=True, video_type=1),
                Media(user_id=45, url="https://example.test/legacy.mp4", is_video=True, video_type=1),
                Media(user_id=46, url="https://example.test/real-unmanaged.mp4", is_video=True, video_type=1),
            ])

    api.client.portal.call(seed)
    response = api.client.post("/api/user/getAibUser")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == 45


def test_aib_prepare_rejects_real_host_without_debiting(activity_api):
    from app.models import HostApplication, Media, User

    api = activity_api

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, is_real=True, call_price=2400),
                HostApplication(
                    account_id=44,
                    user_id=44,
                    host_user_id=44,
                    country="US",
                    languages="en",
                    status="active",
                    updated_at=datetime.now(),
                ),
                Media(user_id=44, url="https://example.test/real.mp4", is_video=True, video_type=1),
            ])

    api.client.portal.call(seed)
    response = api.client.post(
        "/api/call/prepare",
        json={"call_type": 1, "peer_id": 44},
        headers=api.headers,
    )
    assert response.status_code == 409, response.text
    assert api.query("SELECT COUNT(*) FROM app_calls")[0][0] == 0


@pytest.fixture
def callable_aib_host(activity_api, monkeypatch):
    from app.models import HostApplication, User
    from app.routers import realtime_calls
    from app.ws_manager import ws_manager
    from sqlalchemy import select

    api = activity_api

    async def seed():
        async with api.sessions.begin() as db:
            viewer = await db.scalar(select(User).where(User.user_id == 42))
            viewer.balance = 1000
            real = User(user_id=44, is_anchor=True, is_real=True, nickname="Real host",
                        login_session_id="host-session", call_price=60)
            db.add(real)
            await db.flush()
            db.add(HostApplication(
                account_id=real.id,
                user_id=44,
                country="US",
                languages="en",
                status="active",
                updated_at=datetime.now(),
            ))

    api.client.portal.call(seed)
    monkeypatch.setattr(realtime_calls, "config", lambda request: object())
    monkeypatch.setattr(realtime_calls.sessions, "active", {})
    monkeypatch.setattr(ws_manager, "_connections", {44: {object(): "host-session"}})
    return api


@pytest.mark.parametrize("protocol", [2, 3])
def test_aib_candidate_returns_preflighted_realtime_mode(callable_aib_host, protocol):
    api = callable_aib_host
    response = api.client.post(
        "/api/user/getAibCandidate",
        json={"supports_realtime": True, "call_protocol": protocol, "peer_id": 44},
        headers=api.headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {
        "user_id": 44,
        "mode": "realtime",
        "nickname": "Real host",
        "avatar": "",
        "gender": 0,
        "is_real": True,
        "realtime_ready": True,
    }
    assert not api.query("SELECT session_id FROM realtime_call_billing")


@pytest.mark.parametrize("reason", ["blocked", "blocked_by_host", "paired", "paused", "busy", "offline",
                                     "stale_login", "do_not_disturb", "invalid_price", "too_expensive",
                                     "not_configured"])
def test_aib_candidate_skips_unavailable_real_host(callable_aib_host, monkeypatch, reason):
    from fastapi import HTTPException
    from sqlalchemy import select
    from app.models import HostApplication, User
    from app.models.user_block import UserBlock
    from app.routers import realtime_calls
    from app.ws_manager import ws_manager

    api = callable_aib_host

    async def make_unavailable():
        async with api.sessions.begin() as db:
            host = await db.scalar(select(User).where(User.user_id == 44))
            if reason in ("blocked", "blocked_by_host"):
                source, target = (42, 44) if reason == "blocked" else (44, 42)
                db.add(UserBlock(user_id=source, block_user_id=target))
            elif reason == "paired":
                owner = await db.scalar(select(User).where(User.user_id == 42))
                application = await db.get(HostApplication, host.id)
                await db.delete(application)
                db.add(HostApplication(account_id=owner.id, user_id=42, host_account_id=host.id,
                                       host_user_id=44, country="US", languages="en", status="active",
                                       updated_at=datetime.now()))
            elif reason == "paused":
                application = await db.get(HostApplication, host.id)
                application.status = "paused"
            elif reason == "stale_login":
                host.login_session_id = "new-login-session"
            elif reason == "do_not_disturb":
                host.do_not_disturb_until = int(datetime.now().timestamp()) + 60
            elif reason == "invalid_price":
                host.call_price = -1
            elif reason == "too_expensive":
                host.call_price = 2000

    if reason == "busy":
        realtime_calls.sessions.active[44] = object()
    elif reason == "offline":
        ws_manager._connections.clear()
    elif reason == "not_configured":
        def no_realtime_config(request):
            raise HTTPException(503, "Real-time calls not configured")

        monkeypatch.setattr(realtime_calls, "config", no_realtime_config)
    api.client.portal.call(make_unavailable)
    for target in ({"peer_id": 44}, {}):
        response = api.client.post(
            "/api/user/getAibCandidate",
            json={"supports_realtime": True, "call_protocol": 3, **target},
            headers=api.headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"] is None


def test_aib_candidate_weights_each_simulated_host_once(activity_api, monkeypatch):
    from app.models import Media, User
    from app.routers import users

    api = activity_api

    async def seed():
        async with api.sessions.begin() as db:
            db.add_all([
                User(user_id=44, is_anchor=True, welcome_reward_notice={"diamonds": 100}),
                User(user_id=45, is_anchor=True),
                User(user_id=46, is_anchor=True),
                Media(user_id=44, url="https://example.test/first.mp4", is_video=True, video_type=1),
                Media(user_id=44, url="https://example.test/second.mp4", is_video=True, video_type=1),
                Media(user_id=45, object_key="uploads/call.mp4", is_video=True, video_type=1),
                Media(user_id=46, url="", object_key="", is_video=True, video_type=1),
                Media(user_id=46, url="https://example.test/live.mp4", is_video=True, video_type=2),
            ])

    def choose(candidates):
        assert sorted((candidate.user_id, mode) for candidate, mode in candidates) == [(44, "aib"), (45, "aib")]
        return next(entry for entry in candidates if entry[0].user_id == 44)

    api.client.portal.call(seed)
    monkeypatch.setattr(users, "random", SimpleNamespace(choice=choose))
    response = api.client.post(
        "/api/user/getAibCandidate",
        json={"supports_realtime": False, "call_protocol": 3},
        headers=api.headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user_id"] == 44
    assert response.json()["data"]["mode"] == "aib"


def test_aib_candidate_legacy_capability_excludes_realtime_hosts(activity_api):
    from app.models import HostApplication, Media, User

    api = activity_api

    async def seed():
        async with api.sessions.begin() as db:
            real = User(user_id=44, is_anchor=True, is_real=True)
            db.add_all([
                real,
                User(user_id=45, is_anchor=True, is_real=False),
                Media(user_id=45, url="https://example.test/aib.mp4", is_video=True, video_type=1),
            ])
            await db.flush()
            db.add(HostApplication(
                account_id=real.id,
                user_id=44,
                country="US",
                languages="en",
                status="active",
                updated_at=datetime.now(),
            ))

    api.client.portal.call(seed)
    response = api.client.post(
        "/api/user/getAibCandidate",
        json={"supports_realtime": False, "call_protocol": 1},
        headers=api.headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user_id"] == 45
    assert response.json()["data"]["mode"] == "aib"


def test_booking_chat_card_reaches_online_host_after_commit(activity_api):
    import json

    from app.chat_delivery import deliver_online_system_messages
    from app.ws_manager import WS_EVENT_SEND_CHAT_MESSAGE

    api = activity_api
    payload = {'id': 'b9634f442c9a4fd6aea4f143058f8753', 'starts_at': '2026-08-05T14:00:00+00:00', 'minutes': 3}
    with api.client.websocket_connect(f'/api/ws/connect?token={api.token(43)}') as ws:
        ws.send_json({'action': 'ping'})
        ws.receive_json()
        api.query("INSERT INTO chat_messages (msg_no, sender_id, receiver_id, msg_type, content, created_time, "
                  "is_delivered, is_read, replay_on_reconnect) VALUES ('booking-card', 42, 43, 'appointment', "
                  "?, 1700000000, FALSE, FALSE, TRUE)", (json.dumps(payload),))
        api.client.portal.call(deliver_online_system_messages)
        event = ws.receive_json()
        assert event['event'] == WS_EVENT_SEND_CHAT_MESSAGE
        assert event['data']['user_id'] == 42
        assert event['data']['type'] == 'text'
        assert event['data']['appointment'] == payload
        api.client.portal.call(deliver_online_system_messages)
        ws.send_json({'action': 'ping'})
        assert ws.receive_json()['event'] != WS_EVENT_SEND_CHAT_MESSAGE
    assert api.query("SELECT is_delivered FROM chat_messages WHERE msg_no='booking-card'") == [(1,)]


def test_avatar_moderation_keeps_default_until_next_upload_is_approved(activity_api, monkeypatch):
    from app import config
    from app.avatar_moderation import avatar_fingerprint
    from app.models import AvatarModerationEvent, User, UserUpload
    from sqlalchemy import select

    api = activity_api
    monkeypatch.setattr(config, 'R2_PUBLIC_DOMAIN', 'https://cdn.example.test')
    monkeypatch.setattr(config, 'MEDIA_LEGACY_BASE_URLS', ('https://legacy.example.test',))
    default = 'https://cdn.example.test/defaults/avatars/1_m.jpg'
    removed = 'https://cdn.example.test/users/removed.jpg'
    submitted = 'https://cdn.example.test/users/submitted.jpg'
    head = AsyncMock(return_value={'ETag': '"v1"', 'ContentLength': 105})
    monkeypatch.setattr('app.avatar_moderation.run_in_threadpool', head)
    monkeypatch.setattr('app.avatar_moderation.get_r2_client', lambda: SimpleNamespace(
        bucket_name=config.R2_BUCKET_NAME, r2_client=SimpleNamespace(head_object=object()),
    ))
    deliver = AsyncMock()
    monkeypatch.setattr('app.avatar_moderation.deliver_pending_chat_messages', deliver)

    async def setup():
        async with api.sessions.begin() as db:
            user = await db.scalar(select(User).where(User.user_id == 42))
            other = await db.scalar(select(User).where(User.user_id == 43))
            user.avatar = default
            db.add_all([
                AvatarModerationEvent(account_id=user.id, action='removed', reason='sexual_content', created_at=1,
                                      fingerprint=avatar_fingerprint(removed), blocked_until=2_000_000_000),
                UserUpload(bucket=config.R2_BUCKET_NAME, object_key='users/submitted.jpg', owner_account_id=user.id,
                           private_storage=False),
                UserUpload(bucket=config.R2_BUCKET_NAME, object_key='users/other.jpg', owner_account_id=other.id,
                           private_storage=False),
            ])
    asyncio.run(setup())

    def edit(avatar):
        return api.client.post('/api/user/updateInfo', headers=api.headers, json={'avatar': avatar})

    assert edit(submitted).status_code == 403
    assert head.await_count == 0
    monkeypatch.setattr('app.avatar_moderation.time', lambda: 2_000_000_001)
    assert edit('https://legacy.example.test/users/removed.jpg').status_code == 422
    assert edit('https://cdn.example.test/users/other.jpg').status_code == 422
    assert edit('https://outside.example.test/new.jpg').status_code == 422
    assert head.await_count == 0
    response = edit(submitted)
    assert response.status_code == 200, response.text
    assert response.json()['data']['avatar'] == default
    assert response.json()['data']['avatar_review_status'] == 'pending'
    assert edit(submitted).status_code == 409
    assert head.await_count == deliver.await_count == 1
    assert api.query('SELECT action, candidate_key, candidate_etag FROM avatar_moderation_events ORDER BY id') == [
        ('removed', None, None), ('submitted', 'users/submitted.jpg', '"v1"'),
    ]
    assert api.query('SELECT sender_id, receiver_id FROM chat_messages WHERE replay_on_reconnect') == [(999999, 42)]
    assert api.client.get('/api/user/info', headers=api.headers).json()['data']['avatar'] == default
    assert api.client.post('/api/user/updateInfo', headers=api.headers, json={'nickname': 'Still usable'}).status_code == 200


def test_user_report_snapshots_the_avatar_before_a_later_edit(activity_api):
    from app.avatar_moderation import avatar_fingerprint

    api = activity_api
    old = 'https://example.test/before.jpg'
    newer = 'https://example.test/after.jpg'
    headers = {'Authorization': f'Bearer {api.token(43)}'}
    assert api.client.post('/api/user/updateInfo', headers=headers, json={'avatar': old}).status_code == 200
    report = api.client.post('/api/user/report', headers=api.headers, json={'target_user_id': 43, 'reason': 'photo'})
    assert report.status_code == 200, report.text
    assert api.client.post('/api/user/updateInfo', headers=headers, json={'avatar': newer}).status_code == 200
    assert api.query('SELECT fingerprint FROM avatar_report_snapshots') == [(avatar_fingerprint(old),)]
