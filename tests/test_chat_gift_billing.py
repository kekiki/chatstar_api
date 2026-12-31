import asyncio
from contextlib import asynccontextmanager, closing, nullcontext
from datetime import date, datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Depends, FastAPI, Header
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def billing_api(tmp_path, monkeypatch):
    monkeypatch.setenv("ENV_MODE", "develop")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    for key in ("R2_ACCESS_KEY", "R2_SECRET_KEY", "R2_ACCOUNT_ID", "R2_BUCKET_NAME",
                "R2_ENDPOINT", "R2_PUBLIC_DOMAIN"):
        monkeypatch.setenv(key, "test")

    from app import database
    from app.models import Gift, User
    from app.routers import chat, gifts, tasks, transactions
    from app.security.jwt import create_token

    path = tmp_path / "chat-gift-billing.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(chat, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(gifts, "AsyncSessionLocal", sessions)
    real_chat_reply, real_gift_reply = chat.background_chat_task, gifts.background_chat_task
    real_solicit = chat.solicit_chat_task
    monkeypatch.setattr(chat, '_solicit_daily_sent', {})
    chat_reply, gift_reply = AsyncMock(), AsyncMock()
    monkeypatch.setattr(chat, "background_chat_task", chat_reply)
    monkeypatch.setattr(gifts, "background_chat_task", gift_reply)
    monkeypatch.setattr(chat, "solicit_chat_task", AsyncMock())
    monkeypatch.setattr(chat, "track_user_activity", AsyncMock())

    @asynccontextmanager
    async def lifespan(_):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(database.Base.metadata.create_all)
            async with sessions.begin() as db:
                db.add_all([
                    User(user_id=10, balance=20, chat_card_num=1, is_reward_received=True,
                         login_session_id="fixture"),
                    User(user_id=20, balance=0, is_anchor=True),
                    User(user_id=30, balance=0, is_anchor=True, is_real=True, is_reward_received=True,
                         login_session_id="fixture"),
                    Gift(id=1, gift_name="Rose", gift_price=15),
                ])
            yield
        finally:
            await engine.dispose()

    async def current_user(user_id: int = Header(10), db=Depends(database.get_db, scope="function")):
        return await db.scalar(select(User).where(User.user_id == user_id))

    app = FastAPI(lifespan=lifespan)
    app.include_router(chat.router)
    app.include_router(gifts.router)
    app.include_router(tasks.router)
    app.include_router(transactions.router)
    app.dependency_overrides[chat.current_user] = current_user
    app.dependency_overrides[chat.current_user_readonly] = current_user
    app.dependency_overrides[chat.get_db_readonly] = database.get_db
    app.dependency_overrides[gifts.current_user] = current_user
    app.dependency_overrides[transactions.current_user_readonly] = current_user
    with TestClient(app) as client:
        def query(sql, params=()):
            with closing(sqlite3.connect(path)) as conn, conn:
                return conn.execute(sql, params).fetchall()

        def connect(user_id):
            token = create_token({"sub": str(user_id), "sid": "fixture"})
            return client.websocket_connect(f"/api/ws/connect?token={token}")

        yield SimpleNamespace(client=client, query=query, connect=connect, chat_reply=chat_reply,
                              gift_reply=gift_reply, sessions=sessions, real_chat_reply=real_chat_reply,
                              real_gift_reply=real_gift_reply, real_solicit=real_solicit)


def test_transactions_are_paginated_newest_first(billing_api):
    billing_api.query("""INSERT INTO app_transactions (id, user_id, amount, created_time) VALUES
        (1, 10, -10, '2026-01-02 12:00:00'),
        (2, 10, -15, '2026-01-02 12:00:00'),
        (3, 10, 100, '2026-01-01 12:00:00'),
        (4, 20, 15, '2026-01-03 12:00:00')
    """)
    for page, expected_ids in enumerate(([2], [1], [3]), start=1):
        response = billing_api.client.get("/api/user/transactions", params={"page": page, "page_size": 1})
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total"] == 3
        assert [item["id"] for item in data["items"]] == expected_ids


def test_chat_card_charges_user_and_credits_anchor(billing_api):
    response = billing_api.client.post("/api/chat/send", json={"receiver_id": 20, "content": "hello 12345"})
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 200
    assert billing_api.chat_reply.call_args.kwargs["content"] == "hello ***"
    assert billing_api.query("SELECT balance, chat_card_num FROM app_users WHERE user_id=10") == [(20, 0)]
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=20") == [(10,)]
    assert billing_api.query("SELECT user_id, amount, asset_type, transaction_type FROM app_transactions ORDER BY id") == [
        (10, -1, 4, 2), (20, 10, 0, 2)
    ]


def test_chat_diamond_charges_ten_and_anchor_message_is_free(billing_api):
    billing_api.query("UPDATE app_users SET chat_card_num=0 WHERE user_id=10")
    response = billing_api.client.post("/api/chat/send", json={"receiver_id": 20, "content": "hello"})
    assert response.json()["code"] == 200
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=10") == [(10,)]
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=20") == [(10,)]

    response = billing_api.client.post("/api/chat/send", headers={"user-id": "20"},
                                       json={"receiver_id": 10, "content": "reply"})
    assert response.json()["code"] == 200
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=20") == [(10,)]
    assert billing_api.query("SELECT COUNT(*) FROM app_transactions WHERE user_id=20") == [(1,)]


@pytest.mark.parametrize("msg_type, extension", [("image", "jpg"), ("video", "mp4")])
@pytest.mark.parametrize("chat_cards", [0, 1])
def test_anchor_can_send_media_without_spending(billing_api, msg_type, extension, chat_cards):
    billing_api.query("UPDATE app_users SET chat_card_num=? WHERE user_id=30", (chat_cards,))
    media_url = f"https://example.test/chat-media.{extension}"
    response = billing_api.client.post(
        "/api/chat/send",
        headers={"user-id": "30"},
        json={"receiver_id": 10, "msg_type": msg_type, "media_url": media_url},
    )
    assert response.status_code == 200, response.text
    message = response.json()
    assert message["code"] == 200
    assert message["data"]["type"] == msg_type
    assert message["data"]["content"] == {"media_url": media_url}
    assert billing_api.query("SELECT balance, chat_card_num FROM app_users WHERE user_id=30") == [(0, chat_cards)]
    assert billing_api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]


def test_active_call_message_is_free_and_invalid_call_id_is_rejected(billing_api):
    billing_api.query("""INSERT INTO app_calls (id, user_id, anchor_id, is_ended, is_paid, created_time, updated_time)
                        VALUES (100, 10, 20, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""")
    billing_api.query("""INSERT INTO simulated_call_billing
                        (call_id, call_price, start_expires_at, paid_until, billing_period,
                         used_card, free_seconds, first_income_credited)
                        VALUES (100, 10, CURRENT_TIMESTAMP, datetime('now', '+9 hours'), 1, 0, 60, 0)""")
    response = billing_api.client.post("/api/chat/send", json={"receiver_id": 20, "call_id": 100, "content": "hi"})
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 200
    assert billing_api.query("SELECT chat_card_num FROM app_users WHERE user_id=10") == [(1,)]
    assert billing_api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]

    response = billing_api.client.post("/api/chat/send", json={"receiver_id": 20, "call_id": 999, "content": "hi"})
    assert response.status_code == 409


@pytest.mark.parametrize(("offset_hours", "remaining_seconds", "expected_status"), [
    (8, 60, 200),
    (-5, -60, 409),
])
def test_rtc_chat_validates_utc_expiry(billing_api, monkeypatch, offset_hours, remaining_seconds, expected_status):
    from app.routers import chat

    utc_now = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
    local_zone = timezone(timedelta(hours=offset_hours))

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc_now.astimezone(tz) if tz is not None else utc_now.astimezone(local_zone).replace(tzinfo=None)

    monkeypatch.setattr(chat, "datetime", SimpleNamespace(datetime=FixedDatetime, timezone=timezone))
    paid_until = (utc_now + timedelta(seconds=remaining_seconds)).replace(tzinfo=None)
    session_id = "a0a00000000000000000000000000001"
    billing_api.query(
        """INSERT INTO realtime_call_billing
           (session_id, caller_id, callee_id, is_match, price, paid_until, opened, finished, room_closed)
           VALUES (?, 10, 30, 0, 100, ?, 1, 0, 0)""",
        (session_id, paid_until.isoformat(sep=" ")),
    )

    response = billing_api.client.post("/api/chat/send", json={
        "receiver_id": 30, "call_id": session_id, "content": "hello",
    })
    assert response.status_code == expected_status, response.text
    assert billing_api.query("SELECT COUNT(*) FROM chat_messages") == [(int(expected_status == 200),)]
    assert billing_api.query("SELECT chat_card_num FROM app_users WHERE user_id = 10") == [(1,)]
    assert billing_api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]


def test_multilingual_gift_catalog_and_message_snapshot(billing_api):
    api = billing_api
    translations = 'Rose|Mawar|وردة|กุหลาบ|Hoa hồng|गुलाब|Rosas|Rosa|Rosa|Gül|玫瑰'
    api.query('UPDATE app_gifts SET gift_name=? WHERE id=1', (translations,))
    for language, expected in [('en', 'Rose'), ('zh', '玫瑰'), ('ar', 'وردة'), ('fil', 'Rosas')]:
        response = api.client.get('/api/user/gifts', headers={'user-languageCode': language})
        assert response.status_code == 200, response.text
        assert response.json()['data'][0]['gift_name'] == expected
    response = api.client.post('/api/user/sendGift', json={'user_id': 30, 'gift_id': 1})
    assert response.status_code == 200, response.text
    payload = response.json()['data']['content']
    assert payload['gift_name'] == 'Rose'
    assert payload['gift_name_translations'] == translations
    assert api.query('SELECT gift_name FROM app_gift_record_charges') == [('Rose',)]


def test_gift_switch_applies_to_listing_sending_and_gift_requests(billing_api):
    api = billing_api
    api.query("INSERT INTO app_gifts (id, gift_name, gift_price, enabled) VALUES (2, 'Hidden', 1, 0)")

    for headers in ({}, {'X-App-Version': '9.0'}):
        response = api.client.get('/api/user/gifts', headers=headers)
        assert response.status_code == 200, response.text
        assert [item['id'] for item in response.json()['data']] == [1]
        sent = api.client.post('/api/user/sendGift', headers=headers, json={'user_id': 20, 'gift_id': 2})
        assert sent.status_code == 404
        requested = api.client.post('/api/chat/send', headers=headers | {'user-id': '30'},
                                    json={'receiver_id': 10, 'msg_type': 'gift_request', 'gift_id': 2})
        assert requested.status_code == 404
    assert api.query('SELECT COUNT(*) FROM app_transactions') == [(0,)]
    assert api.query('SELECT COUNT(*) FROM chat_messages') == [(0,)]
    api.query('UPDATE app_gifts SET enabled=TRUE WHERE id=2')
    sent = api.client.post('/api/user/sendGift', json={'user_id': 20, 'gift_id': 2})
    assert sent.json()['code'] == 200
    assert api.query('SELECT balance FROM app_users WHERE user_id=10') == [(19,)]


def test_gift_payment_credits_anchor(billing_api):
    response = billing_api.client.post("/api/user/sendGift", json={"user_id": 20, "gift_id": 1, "num": 1})
    assert response.json()["code"] == 200
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=10") == [(5,)]
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=20") == [(15,)]
    assert billing_api.query("SELECT user_id, amount, transaction_type FROM app_transactions ORDER BY id") == [
        (10, -15, 1), (20, 15, 1)
    ]


@pytest.mark.parametrize("message", [
    {"content": "hello"},
    {"msg_type": "image", "media_url": "https://example.test/image-12345.jpg"},
    {"msg_type": "video", "media_url": "https://example.test/video-12345.mp4",
     "media_cover": "https://example.test/cover-12345.jpg"},
    {"msg_type": "gift", "gift_id": 1, "gift_count": 2},
])
def test_chat_to_real_anchor_delivers_original_message_without_ai_reply(billing_api, message):
    api = billing_api
    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        ws.receive_json()  # Wait for socket setup before sending.
        response = api.client.post("/api/chat/send", json={"receiver_id": 30, **message}).json()
        assert response["code"] == 200
        content = response["data"]["content"]
        if "media_url" in message:
            assert content == {key: message[key] for key in ("media_url", "media_cover") if key in message}
        elif "gift_id" in message:
            assert (content["gift_id"], content["count"]) == (message["gift_id"], message["gift_count"])
        else:
            assert content == message["content"]
        assert ws.receive_json() == {
            "event": "ws_event_send_chat_message", "data": response["data"] | {"user_id": 10},
        }
    assert api.query("SELECT sender_id, receiver_id, is_delivered FROM chat_messages") == [(10, 30, 1)]
    api.chat_reply.assert_not_awaited()


def test_chat_text_is_redacted_in_response_storage_delivery_and_history(billing_api):
    api = billing_api
    expected = "代码 ***，电话 ***，链接 ***。"
    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        ws.receive_json()
        response = api.client.post("/api/chat/send", json={
            "receiver_id": 30, "content": "代码 12345，电话 +1 (202) 555-0123，链接 https://example.com/a12345。",
        })
        assert response.status_code == 200
        assert response.json()["data"]["content"] == expected
        event = ws.receive_json()
        assert event["event"] == "ws_event_send_chat_message"
        assert event["data"]["content"] == expected
    assert api.query("SELECT content FROM chat_messages") == [(expected,)]
    for user_id in (10, 30):
        history = api.client.get("/api/chat/history", headers={"user-id": str(user_id)}).json()
        assert [message["content"] for message in history["data"]["messages"]] == [expected]


def test_real_anchor_reply_is_delivered_to_ordinary_user_without_ai_reply(billing_api):
    api = billing_api
    with api.connect(10) as ws:
        ws.send_json({"action": "ping"})
        ws.receive_json()
        for i, nickname in enumerate(("Old anchor name", "New anchor name")):
            api.query("UPDATE app_users SET nickname = ? WHERE user_id = 30", (nickname,))
            response = api.client.post("/api/chat/send", headers={"user-id": "30"},
                                       json={"receiver_id": 10, "content": f"real reply {i}"}).json()
            assert response["code"] == 200
            assert "sender_nickname" not in response["data"]
            assert ws.receive_json() == {
                "event": "ws_event_send_chat_message",
                "data": response["data"] | {"user_id": 30, "sender_nickname": nickname},
            }
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]
    api.chat_reply.assert_not_awaited()


def test_fcm_fallback_does_not_mark_message_delivered_before_reconnect(billing_api, monkeypatch):
    import httpx
    from app import android_push

    api = billing_api
    monkeypatch.setenv('FCM_PROJECT_ID', 'chatstar-test')
    api.query("UPDATE app_users SET nickname = 'Sky' WHERE user_id = 10")
    api.query("UPDATE app_users SET firebase_token = 'test-device-token' WHERE user_id = 30")
    monkeypatch.setattr(android_push, '_access_token', lambda: 'Bearer mock')
    request = AsyncMock(return_value=httpx.Response(200, json={'name': 'accepted'}))
    monkeypatch.setattr(httpx.AsyncClient, 'post', request)

    response = api.client.post('/api/chat/send', json={'receiver_id': 30, 'content': 'Private text'}).json()
    assert response['code'] == 200
    assert api.query('SELECT is_delivered FROM chat_messages') == [(0,)]
    request.assert_awaited_once()
    assert request.call_args.kwargs['json']['message']['data'] == {
        'kind': 'chat', 'account': '30', 'session': 'fixture', 'peer': '10',
        'message': response['data']['id'],
        'preview_type': 'text', 'preview_title': 'Sky', 'preview_text': 'Private text',
    }
    lookup_path = f"/api/chat/incoming/{response['data']['id']}"
    lookup = api.client.get(lookup_path, headers={'user-id': '30'})
    assert lookup.json() == {'code': 200, 'data': response['data'] | {'user_id': 10}}
    assert api.client.get(lookup_path, headers={'user-id': '10'}).status_code == 404
    assert api.client.get('/api/chat/incoming/invalid', headers={'user-id': '30'}).status_code == 404
    assert api.query('SELECT is_delivered FROM chat_messages') == [(0,)]
    api.query("UPDATE app_users SET nickname = 'New Sky' WHERE user_id = 10")
    with api.connect(30) as ws:
        replayed = ws.receive_json()['data']
        assert replayed['content'] == 'Private text'
        assert replayed['sender_nickname'] == 'New Sky'
        ws.send_json({'action': 'ping'})
        assert ws.receive_json()['event'] == 'error'
    assert api.query('SELECT is_delivered FROM chat_messages') == [(1,)]
    request.assert_awaited_once()


def test_fcm_preview_truncates_text_without_sharing_media_urls_or_gift_details():
    from app.android_push_preview import preview_fields

    fields = preview_fields('Alice\n1234567890', 'text', '\u202eCall 9876543210\n' + '🌟' * 150)
    assert fields['preview_title'] == 'Alice ***'
    assert fields['preview_text'].startswith('Call *** 🌟')
    assert fields['preview_text'].endswith('…')
    assert len(fields['preview_text']) == 120
    for kind in ('image', 'video', 'gift'):
        assert preview_fields('Alice', kind, 'https://example.com/private') == {
            'preview_type': kind, 'preview_title': 'Alice',
        }
    assert preview_fields('Alice', 'unknown', 'text') == {}


def test_paid_gift_to_real_anchor_is_delivered_on_reconnect(billing_api):
    api = billing_api
    api.query("UPDATE app_users SET balance = 50 WHERE user_id = 10")
    response = api.client.post("/api/user/sendGift", json={"user_id": 30, "gift_id": 1, "num": 2})
    sent = response.json()
    assert sent["code"] == 200
    assert api.query("SELECT sender_id, receiver_id, is_delivered FROM chat_messages") == [(10, 30, 0)]
    assert api.query("SELECT user_id, amount FROM app_transactions ORDER BY id") == [(10, -30)]
    api.query("UPDATE app_gifts SET gift_name='New name', gift_price=99 WHERE id=1")
    assert api.query("""SELECT r.sender_id, r.receiver_id, c.gift_name, c.quantity, c.unit_diamonds,
            t.user_id, t.amount, t.asset_type, t.transaction_type
        FROM app_gift_records r JOIN app_gift_record_charges c ON c.gift_record_id = r.id
        JOIN app_transactions t ON t.id = c.debit_transaction_id""") == [(10, 30, 'Rose', 2, 15, 10, -30, 0, 1)]

    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        push = ws.receive_json()
        assert push["event"] == "ws_event_send_chat_message"
        assert push["data"] == sent["data"] | {"user_id": 10}
        assert push["data"]["type"] == "gift"
        assert push["data"]["content"] == {
            "gift_id": 1, "gift_name": "Rose", "gift_price": 15, "count": 2,
            "gift_icon": None, "gift_animation": None,
        }
        assert ws.receive_json()["event"] == "error"  # Socket loop resumed after replay.

    assert api.query("SELECT is_delivered FROM chat_messages") == [(1,)]
    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        assert ws.receive_json()["event"] == "error"  # Delivered messages are not replayed again.
    assert api.query("SELECT user_id, amount FROM app_transactions ORDER BY id") == [(10, -30)]
    api.gift_reply.assert_not_awaited()


def test_failed_gifts_do_not_create_a_charge_snapshot(billing_api):
    api = billing_api
    gift = {"user_id": 30, "gift_id": 1, "num": 2}
    assert api.client.post("/api/user/sendGift", json=gift).json()["code"] == 2001
    api.query("UPDATE app_gifts SET gift_price=-5 WHERE id=1")
    assert api.client.post("/api/user/sendGift", json=gift).status_code == 409
    for table in ("app_gift_records", "app_gift_record_charges", "app_transactions", "chat_messages"):
        assert api.query(f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert api.query("SELECT balance FROM app_users WHERE user_id=10") == [(20,)]


def test_gift_charge_snapshot_is_part_of_the_gift_transaction(billing_api):
    from sqlalchemy.exc import IntegrityError

    api = billing_api
    api.query("""CREATE TRIGGER reject_snapshot BEFORE INSERT ON app_gift_record_charges
                 BEGIN SELECT RAISE(ABORT, 'reject snapshot'); END""")
    with pytest.raises(IntegrityError):
        api.client.post("/api/user/sendGift", json={"user_id": 30, "gift_id": 1, "num": 1})
    for table in ("app_gift_records", "app_gift_record_charges", "app_transactions", "chat_messages"):
        assert api.query(f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert api.query("SELECT balance FROM app_users WHERE user_id IN (10, 30) ORDER BY user_id") == [(20,), (0,)]


def test_one_reconnect_replays_all_offline_message_batches(billing_api):
    from app.chat_delivery import store_chat_message

    api = billing_api

    async def seed_messages():
        async with api.sessions.begin() as db:
            for index in range(501):
                store_chat_message(db, 10, 30, "text", str(index))
            store_chat_message(db, 20, 30, "text", "AI opener")

    api.client.portal.call(seed_messages)

    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        for index in range(501):
            push = ws.receive_json()
            assert push["event"] == "ws_event_send_chat_message"
            assert push["data"]["content"] == str(index)
        assert ws.receive_json()["event"] == "error"

    assert api.query("SELECT sender_id, COUNT(*) FROM chat_messages WHERE is_delivered = 0 GROUP BY sender_id") == [(20, 1)]
    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        assert ws.receive_json()["event"] == "error"


def test_paid_gift_to_online_real_anchor_only_delivers_after_success(billing_api):
    api = billing_api
    with api.connect(30) as ws:
        ws.send_json({"action": "ping"})
        ws.receive_json()
        gift = {"user_id": 30, "gift_id": 1}
        assert api.client.post("/api/user/sendGift", json=gift | {"num": 2}).json()["code"] == 2001
        assert api.client.post("/api/user/sendGift", json=gift).json()["code"] == 200
        push = ws.receive_json()
        assert push["event"] == "ws_event_send_chat_message"
        assert push["data"]["type"] == "gift"
        assert push["data"]["content"]["count"] == 1
    assert api.query("SELECT sender_id, receiver_id, is_delivered FROM chat_messages") == [(10, 30, 1)]
    api.gift_reply.assert_not_awaited()


def test_ai_anchor_keeps_chat_and_paid_gift_auto_replies(billing_api):
    api = billing_api
    assert api.client.post("/api/chat/send", json={"receiver_id": 20, "content": "hello"}).json()["code"] == 200
    assert api.client.post("/api/user/sendGift", json={"user_id": 20, "gift_id": 1}).json()["code"] == 200
    api.chat_reply.assert_awaited_once()
    api.gift_reply.assert_awaited_once_with(sender_id=20, receiver_id=10)


def test_solicitation_excludes_offline_real_anchor_even_with_push(billing_api, monkeypatch):
    from app import android_push
    from app.routers.chat import _pick_random_anchor

    api = billing_api
    monkeypatch.setattr(android_push, "project_id", lambda: "fixture")
    api.query("UPDATE app_users SET firebase_token = 'device-token' WHERE user_id = 30")

    async def pick(recent=()):
        async with api.sessions() as db:
            return await _pick_random_anchor(db, 10, set(recent))

    assert api.client.portal.call(pick).user_id == 20
    assert api.client.portal.call(pick, {20}) is None

    with api.connect(30) as anchor_socket:
        anchor_socket.send_json({"action": "ping"})
        assert anchor_socket.receive_json()["event"] == "error"
        anchor = api.client.portal.call(pick, {20})
        assert anchor is not None and anchor.user_id == 30 and anchor.is_real
        api.query("UPDATE app_users SET login_session_id = 'replaced' WHERE user_id = 30")
        assert api.client.portal.call(pick, {20}) is None  # A superseded socket is not online.
        assert api.client.portal.call(pick).user_id == 20
        api.query("UPDATE app_users SET login_session_id = 'fixture' WHERE user_id = 30")
        api.query("""INSERT INTO host_applications (account_id, user_id, country, languages, status, updated_at)
            SELECT id, user_id, 'US', 'English', 'exiting', '2026-12-26 00:00:00' FROM app_users WHERE user_id = 30""")
        assert api.client.portal.call(pick, {20}) is None  # Exit overrides a live socket.


@pytest.mark.parametrize("changed", ["disconnect", "exiting"])
def test_real_anchor_opener_is_dropped_if_eligibility_changes_during_generation(billing_api, monkeypatch, changed):
    from app.models import User
    from app.routers import chat

    api = billing_api
    sender_online = True
    monkeypatch.setattr(chat.ws_manager, "is_session_online", lambda uid, sid: sender_online)
    send = AsyncMock()
    monkeypatch.setattr(chat, "send_live_chat_text", send)

    async def generate(**_):
        nonlocal sender_online
        if changed == "disconnect":
            sender_online = False
        else:
            api.query("UPDATE host_applications SET status = 'exiting' WHERE user_id = 30")
        return "Hello!"

    ai = AsyncMock(side_effect=generate)
    monkeypatch.setattr(chat.ai_client, "chat_endpoint", ai)
    api.query("""INSERT INTO host_applications (account_id, user_id, country, languages, status, updated_at)
        SELECT id, user_id, 'US', 'English', 'active', '2026-12-26 00:00:00' FROM app_users WHERE user_id = 30""")

    async def send_opener():
        async with api.sessions() as db:
            anchor = await db.scalar(select(User).where(User.user_id == 30))
            return await chat._send_solicit_message(db, anchor, 10)

    assert api.client.portal.call(send_opener) is False
    ai.assert_awaited_once()
    send.assert_not_awaited()
    assert api.query("SELECT id FROM chat_messages") == []


@pytest.mark.parametrize("anchor_id, sender_online, online", [(30, True, True), (30, True, False),
                                                           (30, False, True), (20, False, True)])
def test_real_anchor_solicitation_is_live_only(billing_api, monkeypatch, anchor_id, sender_online, online):
    from app.models import User
    from app.routers import chat

    api = billing_api
    text = "Hello, want to chat?"
    api.query("UPDATE app_users SET nickname = 'Host' WHERE user_id = ?", (anchor_id,))
    ai = AsyncMock(return_value=text)
    monkeypatch.setattr(chat.ai_client, "chat_endpoint", ai)

    async def send_opener():
        async with api.sessions() as db:
            anchor = await db.scalar(select(User).where(User.user_id == anchor_id))
            return await chat._send_solicit_message(db, anchor, 10)

    with (
        api.connect(30) if sender_online else nullcontext() as anchor_socket,
        api.connect(10) if online else nullcontext() as ws,
    ):
        if anchor_socket is not None:
            anchor_socket.send_json({"action": "ping"})
            assert anchor_socket.receive_json()["event"] == "error"
        if ws is not None:
            ws.send_json({"action": "ping"})
            assert ws.receive_json()["event"] == "error"

        if anchor_id == 30 and not sender_online:
            assert api.client.portal.call(send_opener) is False
            ai.assert_not_awaited()
        else:
            assert api.client.portal.call(send_opener) is online
        if ws is not None and (anchor_id == 20 or sender_online):
            push = ws.receive_json()
            assert push["event"] == "ws_event_send_chat_message"
            data = push["data"]
            assert data["content"] == text
            assert data["type"] == "text"
            assert data["user_id"] == anchor_id
            assert data["sender_nickname"] == "Host"
            assert len(data["id"]) == 32
            assert data["timestamp"] > 0
            if anchor_id == 30:
                assert data["sequence"] is None

    history = api.client.get("/api/chat/history").json()["data"]["messages"]
    if anchor_id == 30:
        assert api.query("SELECT id FROM chat_messages") == []
        assert history == []
        with api.connect(10) as ws:
            ws.send_json({"action": "ping"})
            assert ws.receive_json()["event"] == "error"
    else:
        assert api.query("SELECT sender_id, receiver_id, content FROM chat_messages") == [(20, 10, text)]
        assert [message["id"] for message in history] == [data["id"]]


def test_review_account_exchanges_text_and_gifts_with_real_peer_during_call(billing_api):
    api = billing_api
    session_id = "a0a00000000000000000000000000001"
    api.query("UPDATE app_users SET is_review = 1, balance = 30 WHERE user_id = 30")
    api.query("UPDATE app_users SET balance = 50, chat_card_num = 0 WHERE user_id = 10")
    api.query(f"""INSERT INTO realtime_call_billing
        (session_id, caller_id, callee_id, is_match, price, paid_until, opened, finished, room_closed)
        VALUES ('{session_id}', 10, 30, 0, 100, '9999-12-31 00:00:00', 1, 0, 0)""")

    with api.connect(10) as guest, api.connect(30) as anchor:
        for socket in (guest, anchor):
            socket.send_json({"action": "ping"})
            assert socket.receive_json()["event"] == "error"

        for sender_id, receiver_id, socket in ((10, 30, anchor), (30, 10, guest)):
            response = api.client.post("/api/chat/send", headers={"user-id": str(sender_id)}, json={
                "receiver_id": receiver_id, "call_id": session_id, "content": f"hello from {sender_id}",
            }).json()
            assert response["code"] == 200
            assert socket.receive_json() == {
                "event": "ws_event_send_chat_message", "data": response["data"] | {"user_id": sender_id},
            }
        assert api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]

        for sender_id, receiver_id, source, socket in ((10, 30, guest, anchor), (30, 10, anchor, guest)):
            response = api.client.post("/api/user/sendGift", headers={"user-id": str(sender_id)}, json={
                "user_id": receiver_id, "gift_id": 1, "num": 2,
            })
            assert response.json()["code"] == 200
            assert source.receive_json()["event"] == "ws_event_user_assets_changed"
            push = socket.receive_json()
            assert push["event"] == "ws_event_send_chat_message"
            assert push["data"]["type"] == "gift"
            assert push["data"]["user_id"] == sender_id
            assert push["data"]["content"]["count"] == 2

    assert api.query("SELECT COUNT(*) FROM chat_messages WHERE is_delivered = 1") == [(4,)]
    assert api.query("SELECT user_id, amount FROM app_transactions ORDER BY id") == [(10, -30), (30, -30)]
    api.chat_reply.assert_not_awaited()
    api.gift_reply.assert_not_awaited()


def test_review_sender_does_not_receive_automated_chat_or_gift_replies(billing_api):
    api = billing_api
    api.query("UPDATE app_users SET is_review = 1 WHERE user_id = 10")
    assert api.client.post("/api/chat/send", json={"receiver_id": 20, "content": "hello"}).json()["code"] == 200
    assert api.client.post("/api/user/sendGift", json={"user_id": 20, "gift_id": 1}).json()["code"] == 200
    api.chat_reply.assert_not_awaited()
    api.gift_reply.assert_not_awaited()


@pytest.mark.parametrize("event_type", [
    "follow_users", "unlock_vip", "first_recharge", "active_call", "send_gift",
    "match_times", "recharge_times", "signin", "unrecognized",
])
def test_task_report_rejects_non_client_events(billing_api, event_type):
    api = billing_api
    api.query("INSERT INTO app_tasks (id, type, category, num, status) VALUES (100, ?, 1, 1, 1)", (event_type,))

    response = api.client.post("/api/user/task/report", json={"type": event_type, "num": 1})

    assert response.json()["code"] == 400
    assert api.query("SELECT COUNT(*) FROM app_task_records") == [(0,)]


def test_task_report_accepts_one_review_prompt(billing_api):
    api = billing_api
    api.query("INSERT INTO app_tasks (id, type, category, num, status) VALUES (100, 'rate_app', 2, 1, 1)")

    response = api.client.post("/api/user/task/report", json={"type": "rate_app", "num": 2})
    assert response.json()["code"] == 400
    assert api.query("SELECT COUNT(*) FROM app_task_records") == [(0,)]

    response = api.client.post("/api/user/task/report", json={"type": "rate_app", "num": 1})
    assert response.json()["code"] == 200
    assert api.query("SELECT task_id, progress, status FROM app_task_records") == [(100, 1, 1)]


def test_signin_list_starts_a_new_cycle_the_day_after_day_seven(billing_api, monkeypatch):
    from app.models.task import STATUS_CLAIMABLE, STATUS_CLAIMED, STATUS_DOING
    from app.routers import tasks

    api = billing_api
    today = date(2026, 1, 1)
    monkeypatch.setattr(tasks, "datetime", SimpleNamespace(
        date=SimpleNamespace(today=lambda: today), timedelta=timedelta,
    ))
    for day in range(1, 8):
        api.query("INSERT INTO app_tasks (id, category, num, sort, status, reward_diamonds) "
                  "VALUES (?, 0, ?, ?, 1, ?)", (day, day, day, day))

    def assert_signin_list(signed_today, streak, statuses):
        response = api.client.get("/api/user/tasks")
        assert response.status_code == 200, response.text
        signin = response.json()["data"]["signin"]
        assert signin["signed_today"] is signed_today
        assert signin["streak_day"] == streak
        assert [(item["num"], item["status"]) for item in signin["items"]] == list(enumerate(statuses, 1))

    for day in range(1, 8):
        assert_signin_list(False, day - 1, [STATUS_CLAIMED] * (day - 1)
                           + [STATUS_CLAIMABLE] + [STATUS_DOING] * (7 - day))
        assert api.client.post("/api/user/signin").json()["data"]["reward_diamonds"] == day
        assert_signin_list(True, day, [STATUS_CLAIMED] * day + [STATUS_DOING] * (7 - day))
        today += timedelta(days=1)

    assert_signin_list(False, 0, [STATUS_CLAIMABLE] + [STATUS_DOING] * 6)
    assert api.client.post("/api/user/signin").json()["data"]["reward_diamonds"] == 1
    assert_signin_list(True, 1, [STATUS_CLAIMED] + [STATUS_DOING] * 6)
    assert api.client.post("/api/user/signin").json()["code"] == 400
    assert api.query("SELECT progress FROM app_task_records ORDER BY id") == [(day,) for day in range(1, 8)] + [(1,)]


def test_completed_gift_updates_task_progress(billing_api):
    api = billing_api
    api.query("INSERT INTO app_tasks (id, type, category, num, status) VALUES (100, 'send_gift', 1, 1, 1)")

    response = api.client.post("/api/user/sendGift", json={"user_id": 30, "gift_id": 1, "num": 1})

    assert response.json()["code"] == 200
    assert api.query("SELECT task_id, progress, status FROM app_task_records") == [(100, 1, 1)]


@pytest.mark.parametrize('chat_cards', [0, 1])
@pytest.mark.parametrize('managed', [False, True])
def test_chat_to_real_host_charges_sender_without_creating_host_income(billing_api, chat_cards, managed):
    api = billing_api
    api.query('UPDATE app_users SET chat_card_num = ? WHERE user_id = 10', (chat_cards,))
    api.query('UPDATE app_users SET balance = 9 WHERE user_id = 30')
    if managed:
        api.query("""INSERT INTO host_applications (account_id, user_id, country, languages, status, updated_at)
            SELECT id, user_id, 'Philippines', 'English', 'active', '2026-03-01' FROM app_users WHERE user_id = 30""")
        api.query('INSERT INTO host_settlement_config (id, diamonds_per_usd) VALUES (1, 1000)')

    response = api.client.post('/api/chat/send', json={'receiver_id': 30, 'content': 'hello'})

    assert response.status_code == 200 and response.json()['code'] == 200
    assert api.query('SELECT balance, chat_card_num FROM app_users WHERE user_id = 10') == [
        (20 if chat_cards else 10, 0),
    ]
    assert api.query('SELECT balance FROM app_users WHERE user_id = 30') == [(9,)]
    assert api.query('SELECT user_id, amount FROM app_transactions') == [(10, -1 if chat_cards else -10)]
    assert api.query('SELECT COUNT(*) FROM host_earnings') == [(0,)]
    assert api.query('SELECT COUNT(*) FROM chat_messages') == [(1,)]


def test_gift_to_real_host_without_settlement_only_charges_sender(billing_api):
    api = billing_api
    api.query('UPDATE app_users SET balance = 9 WHERE user_id = 30')

    response = api.client.post('/api/user/sendGift', json={'user_id': 30, 'gift_id': 1, 'num': 1})

    assert response.status_code == 200 and response.json()['code'] == 200
    assert api.query('SELECT balance FROM app_users WHERE user_id = 10') == [(5,)]
    assert api.query('SELECT balance FROM app_users WHERE user_id = 30') == [(9,)]
    assert api.query('SELECT user_id, amount FROM app_transactions') == [(10, -15)]
    assert api.query('SELECT COUNT(*) FROM host_earnings') == [(0,)]
    assert api.query('SELECT COUNT(*) FROM app_gift_records') == [(1,)]


def test_managed_host_gift_uses_spend_even_without_a_purchase(billing_api):
    billing_api.query('UPDATE app_users SET balance = 45 WHERE user_id = 10')
    billing_api.query("""INSERT INTO host_settlement_config (id, diamonds_per_usd, gift_share_bps, net_revenue_bps)
        VALUES (1, 5000, 6000, 8500)""")
    assert billing_api.query('SELECT COUNT(*) FROM pay_orders') == [(0,)]
    billing_api.query("""INSERT INTO host_applications (account_id, user_id, country, languages, status, updated_at)
        SELECT id, user_id, 'Philippines', 'English', 'active', '2026-03-01' FROM app_users WHERE user_id=30""")
    response = billing_api.client.post('/api/user/sendGift', json={'gift_id': 1, 'user_id': 30, 'num': 1})
    assert response.status_code == 200 and response.json()['code'] == 200
    billing_api.query('UPDATE host_settlement_config SET gift_share_bps = 3333, net_revenue_bps = 7000 WHERE id = 1')
    response = billing_api.client.post('/api/user/sendGift', json={'gift_id': 1, 'user_id': 30, 'num': 2})
    assert response.status_code == 200 and response.json()['code'] == 200
    assert billing_api.query('SELECT diamonds, share_bps, net_revenue_bps, usd_micros, kind FROM host_earnings ORDER BY id') == [
        (15, 6000, 8500, 1530, 'gift'), (30, 3333, 7000, 1400, 'gift'),
    ]
    assert billing_api.query('SELECT balance FROM app_users WHERE user_id=30') == [(0,)]
    assert billing_api.query('SELECT balance FROM app_users WHERE user_id=10') == [(0,)]
    billing_api.query("UPDATE host_applications SET status='paused'")
    response = billing_api.client.post('/api/user/sendGift', json={'gift_id': 1, 'user_id': 30})
    assert response.status_code == 409
    assert billing_api.query('SELECT COUNT(*) FROM host_earnings') == [(2,)]


def test_history_pages_include_sent_received_and_system_messages_without_cross_account_leaks(billing_api):
    api = billing_api
    api.query("UPDATE app_users SET nickname = 'Anchor' WHERE user_id = 30")
    api.query("""INSERT INTO chat_messages (id, msg_no, sender_id, receiver_id, msg_type, content,
                  is_delivered, is_read, created_time) VALUES
        (1, 'old', 10, 30, 'text', 'sent', 1, 0, 100),
        (2, 'system', 999999, 10, 'text', 'system', 1, 0, 100),
        (3, 'private', 20, 30, 'text', 'private', 0, 0, 100),
        (4, 'new', 30, 10, 'image', '{"media_url":"https://example.com/photo.jpg"}', 0, 0, 100),
        (5, 'blocked', 20, 10, 'text', 'blocked', 0, 0, 100)
    """)
    api.query("INSERT INTO app_user_blocks (user_id, block_user_id) VALUES (10, 20)")
    before = api.query("SELECT id, is_delivered, is_read FROM chat_messages ORDER BY id")

    page = api.client.get("/api/chat/history", params={"limit": 2}).json()["data"]
    assert page["next_before_id"] == 2
    assert [row["id"] for row in page["messages"]] == ["new", "system"]
    assert page["messages"][0] == {
        "id": "new", "sequence": 4, "user_id": 30, "is_self_sent": False, "type": "image",
        "content": {"media_url": "https://example.com/photo.jpg"}, "timestamp": 100,
    }
    assert page["peers"] == [
        {"user_id": 30, "nickname": "Anchor", "avatar": ""},
        {"user_id": 999999, "nickname": "", "avatar": ""},
    ]
    last = api.client.get("/api/chat/history", params={"before_id": page["next_before_id"]}).json()["data"]
    assert last["next_before_id"] is None
    assert [(m["id"], m["user_id"], m["is_self_sent"]) for m in last["messages"]] == [("old", 30, True)]
    peer = api.client.get("/api/chat/history", headers={"user-id": "30"}).json()["data"]
    assert [(m["id"], m["user_id"], m["is_self_sent"]) for m in peer["messages"]] == [
        ("new", 10, True), ("private", 20, False), ("old", 10, False),
    ]
    assert api.query("SELECT id, is_delivered, is_read FROM chat_messages ORDER BY id") == before


def test_paid_gift_to_ai_anchor_returns_same_message_as_history(billing_api):
    api = billing_api
    api.query("UPDATE app_users SET balance = 100 WHERE user_id = 10")
    sent = api.client.post("/api/user/sendGift", json={"user_id": 20, "gift_id": 1, "num": 2}).json()
    assert sent["code"] == 200
    assert sent["data"]["content"]["count"] == 2
    history = api.client.get("/api/chat/history").json()["data"]
    assert history["messages"] == [sent["data"] | {"user_id": 20, "is_self_sent": True}]
    api.gift_reply.assert_awaited_once_with(sender_id=20, receiver_id=10)


def _enable_free_chat(api, value='1'):
    api.query("UPDATE app_users SET package_name='com.chatstar.kekiki', balance=0 WHERE user_id=10")
    api.query("INSERT INTO app_config (package_name, key, value) VALUES (?, ?, ?)",
              ('com.chatstar.kekiki', 'free_host_chat_enabled_v2', value))


def _send_chat(api, to, sender=10, *, kind='text', protected=True):
    return api.client.post('/api/chat/send-free' if protected else '/api/chat/send',
                           headers={'user-id': str(sender)}, json={
                               'receiver_id': to, 'msg_type': kind, 'content': 'Hello',
                               'media_url': 'https://example.test/file',
                           }).json()['code']


@pytest.mark.parametrize('cards', [0, 1])
def test_real_chat_text_is_free_without_reply_or_daily_contact_cap(billing_api, cards):
    api = billing_api
    _enable_free_chat(api)
    api.query('UPDATE app_users SET chat_card_num=? WHERE user_id=10', (cards,))
    for peer in range(31, 35):
        api.query('INSERT INTO app_users (user_id, is_anchor, is_real) VALUES (?, 1, 1)', (peer,))
    policy = api.client.get('/api/chat/policy/30')
    assert policy.headers['cache-control'] == 'no-store'
    assert policy.json()['data'] == {'free_chat': True, 'media_allowed': False}
    for peer in range(30, 35):
        assert _send_chat(api, peer) == 200
    for protected in (True, False):
        assert _send_chat(api, 30, protected=protected) == 200
    assert api.query('SELECT COUNT(*) FROM chat_messages WHERE sender_id=10') == [(7,)]
    assert api.query('SELECT balance, chat_card_num FROM app_users WHERE user_id=10') == [(0, cards)]
    assert api.query('SELECT COUNT(*) FROM app_transactions') == [(0,)]
    api.chat_reply.assert_not_awaited()


@pytest.mark.parametrize('consent', ['mutual_follow', 'reply'])
def test_free_chat_images_require_vip_or_host_and_contact_consent_video_disabled(billing_api, consent):
    api = billing_api
    _enable_free_chat(api)
    assert _send_chat(api, 30, kind='image') == 2412
    assert _send_chat(api, 30) == 200
    assert _send_chat(api, 10, sender=30, kind='image') == 2412
    if consent == 'reply':
        api.query("""INSERT INTO chat_messages (sender_id, receiver_id, msg_type, content, replay_on_reconnect)
                      VALUES (30, 10, 'text', 'auto response', 1)""")
        assert _send_chat(api, 30, kind='image') == 2412
        assert _send_chat(api, 10, sender=30) == 200
    else:
        api.query('INSERT INTO app_user_follows (user_id, follow_user_id) VALUES (10,30), (10,30)')
        assert _send_chat(api, 30, kind='image') == 2412  # duplicates are not mutual
        api.query('INSERT INTO app_user_follows (user_id, follow_user_id) VALUES (30,10)')
    assert api.client.get('/api/chat/policy/30').json()['data']['media_allowed'] is True
    for protected in (True, False):
        assert _send_chat(api, 30, kind='image', protected=protected) == 2415
        assert _send_chat(api, 10, sender=30, kind='video', protected=protected) == 2414
    api.query("UPDATE app_users SET vip_expire_time=unixepoch()+3600 WHERE user_id=10")
    assert _send_chat(api, 30, kind='image') == 200
    assert _send_chat(api, 10, sender=30, kind='image') == 200
    assert _send_chat(api, 30, kind='video') == 2414
    api.query("UPDATE app_users SET vip_expire_time=unixepoch()-1 WHERE user_id=10")
    assert _send_chat(api, 30, kind='image') == 2415
    assert api.query('SELECT COUNT(*) FROM app_transactions') == [(0,)]


@pytest.mark.parametrize('blocker, blocked', [(10, 30), (30, 10)])
def test_free_text_respects_blocks_in_both_directions(billing_api, blocker, blocked):
    api = billing_api
    _enable_free_chat(api)
    api.query('INSERT INTO app_user_blocks (user_id, block_user_id) VALUES (?,?)', (blocker, blocked))
    assert _send_chat(api, 30) == 2414
    assert _send_chat(api, 10, sender=30, protected=False) == 2414
    assert api.query('SELECT COUNT(*) FROM chat_messages') == [(0,)]
    assert api.query('SELECT COUNT(*) FROM app_transactions') == [(0,)]


def test_free_chat_fail_closed_legacy_and_ai_unchanged(billing_api):
    api = billing_api
    assert _send_chat(api, 30) == 2414
    assert api.client.get('/api/chat/policy/30').json()['data']['free_chat'] is False
    _enable_free_chat(api)
    assert _send_chat(api, 20) == 2414
    assert api.query('SELECT chat_card_num FROM app_users WHERE user_id=10') == [(1,)]
    assert _send_chat(api, 20, protected=False) == 200  # AI chat is a separate legacy flow
    assert api.query('SELECT chat_card_num FROM app_users WHERE user_id=10') == [(0,)]
    api.chat_reply.assert_awaited_once()
    api.query("UPDATE app_config SET value='0'")
    assert _send_chat(api, 30) == 2414  # a stale free composer cannot charge by accident
    assert api.client.get('/api/chat/policy/30').json()['data']['free_chat'] is False
    assert api.query('SELECT COUNT(*) FROM app_transactions WHERE user_id=10') == [(1,)]


def test_parallel_free_text_cannot_bypass_burst_guard_and_window_reopens(billing_api):
    from concurrent.futures import ThreadPoolExecutor

    api = billing_api
    _enable_free_chat(api)
    api.query('INSERT INTO app_users (user_id, is_anchor, is_real) VALUES (31,1,1)')
    for _ in range(19):
        assert _send_chat(api, 30) == 200
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(lambda host: _send_chat(api, host), (30, 31)))
    assert codes == [200, 2413]
    assert _send_chat(api, 30, protected=False) == 2413
    assert api.query('SELECT COUNT(*) FROM chat_messages WHERE sender_id=10') == [(20,)]
    api.query('UPDATE chat_messages SET created_time = created_time - 61')
    assert _send_chat(api, 31) == 200
    assert api.query('SELECT COUNT(*) FROM app_transactions') == [(0,)]


def test_gifts_still_debit_diamonds_when_free_chat_is_enabled(billing_api):
    api = billing_api
    _enable_free_chat(api)
    api.query('UPDATE app_users SET balance=20 WHERE user_id=10')
    response = api.client.post('/api/user/sendGift', json={'user_id': 30, 'gift_id': 1, 'num': 1})
    assert response.json()['code'] == 200
    assert api.query('SELECT balance, chat_card_num FROM app_users WHERE user_id=10') == [(5, 1)]
    assert api.query('SELECT amount FROM app_transactions WHERE user_id=10') == [(-15,)]


def test_chat_clear_survives_history_restore_and_preserves_other_viewer(billing_api):
    api = billing_api
    sender, peer, unrelated = 10, 30, 20
    path = '/api/chat/history/preferences'
    old_incoming = 'a' * 32
    new_incoming = 'b' * 32
    api.query('''INSERT INTO chat_messages (id, msg_no, sender_id, receiver_id, msg_type, content,
                  is_delivered, is_read, created_time) VALUES
        (1, 'old-outgoing', 10, 30, 'text', 'old outgoing', 1, 0, 100),
        (2, ?, 30, 10, 'text', 'old incoming', 0, 0, 100),
        (3, 'other-chat', 20, 10, 'text', 'another chat', 1, 0, 100)
    ''', (old_incoming,))
    changed = api.client.post(path, json={'peer_id': peer, 'action': 'clear'})
    assert changed.status_code == 200
    assert changed.headers['cache-control'] == 'private, no-store'
    rules = changed.json()['data']['rules']
    assert [(r['peer_id'], r['through_id'], r['keep_conversation']) for r in rules] == [(peer, 2, True)]
    assert api.client.get(path).json()['data']['rules'] == rules
    for other in (peer, unrelated):
        assert api.client.get(path, headers={'user-id': str(other)}).json()['data']['rules'] == []
    assert api.client.get(f'/api/chat/incoming/{old_incoming}').status_code == 404
    api.query('''INSERT INTO chat_messages (id, msg_no, sender_id, receiver_id, msg_type, content,
                  is_delivered, is_read, created_time) VALUES
        (4, ?, 30, 10, 'text', 'new incoming', 0, 0, 100)
    ''', (new_incoming,))
    assert api.client.get(f'/api/chat/incoming/{new_incoming}').status_code == 200
    # Reconnect cannot replay the older unseen message that the viewer cleared.
    with api.connect(sender) as ws:
        assert ws.receive_json()['data']['id'] == new_incoming
        ws.send_json({'action': 'ping'})
        assert ws.receive_json()['event'] == 'error'
    assert api.query('SELECT is_delivered FROM chat_messages WHERE id = 2') == [(0,)]

    def restored(user_id, **params):
        page = api.client.get('/api/chat/history', headers={'user-id': str(user_id)}, params=params).json()['data']
        return [m['id'] for m in page['messages']], page['next_before_id']

    assert restored(sender, limit=1) == ([new_incoming], 4)
    assert restored(sender, limit=1, before_id=4) == (['other-chat'], None)
    assert restored(peer) == ([new_incoming, old_incoming, 'old-outgoing'], None)

    removed = api.client.post(path, json={'peer_id': peer, 'action': 'delete'}).json()['data']['rules']
    assert [(r['through_id'], r['revision'], r['keep_conversation']) for r in removed] == [(4, 2, False)]
    assert restored(sender) == (['other-chat'], None)
    assert restored(peer) == ([new_incoming, old_incoming, 'old-outgoing'], None)
    assert api.query('SELECT count(*) FROM chat_messages') == [(4,)]


def test_clear_all_has_its_own_cutoff_and_rejects_invalid_scope(billing_api):
    api = billing_api
    path = '/api/chat/history/preferences'
    for body in ({'peer_id': 10, 'action': 'clear'}, {'peer_id': 0, 'action': 'clear'},
                 {'peer_id': -1, 'action': 'delete'}, {'peer_id': 30, 'action': 'invalid'},
                 {'peer_id': 30, 'action': 'delete', 'viewer_id': 20}):
        assert api.client.post(path, json=body).status_code == 422
    api.query('''INSERT INTO chat_messages (id, msg_no, sender_id, receiver_id, msg_type, content) VALUES
        (11, 'system-before', 999999, 10, 'text', 'old system'),
        (12, 'peer-before', 30, 10, 'text', 'old peer'),
        (13, 'other-account', 30, 20, 'text', 'private')
    ''')
    api.client.post(path, json={'peer_id': 30, 'action': 'clear'}).raise_for_status()
    data = api.client.post(path, json={'peer_id': 0, 'action': 'delete'}).json()['data']
    assert [(r['peer_id'], r['through_id'], r['revision']) for r in data['rules']] == [(0, 12, 2)]
    assert api.client.get('/api/chat/history').json()['data']['messages'] == []
    api.query('''INSERT INTO chat_messages (id, msg_no, sender_id, receiver_id, msg_type, content) VALUES
        (14, 'system-after', 999999, 10, 'text', 'new system'),
        (15, 'peer-after', 30, 10, 'text', 'new peer')
    ''')
    data = api.client.post(path, json={'peer_id': 30, 'action': 'clear'}).json()['data']
    assert [(r['peer_id'], r['through_id'], r['revision']) for r in data['rules']] == [(0, 12, 2), (30, 15, 3)]
    assert [m['id'] for m in api.client.get('/api/chat/history').json()['data']['messages']] == ['system-after']


def _save_ai_settings(api, **changes):
    from app.models.ai_settings import AISettings, default_ai_settings

    async def save():
        async with api.sessions.begin() as db:
            settings = await db.get(AISettings, 1)
            if settings is None:
                settings = default_ai_settings()
                db.add(settings)
            for name, value in changes.items():
                setattr(settings, name, value)

    api.client.portal.call(save)


def test_disabling_ai_replies_preserves_chat_and_gift_billing(billing_api):
    api = billing_api
    _save_ai_settings(api, auto_reply_enabled=False)
    assert api.client.post('/api/chat/send', json={'receiver_id': 20, 'content': 'hello'}).json()['code'] == 200
    assert api.client.post('/api/user/sendGift', json={'user_id': 20, 'gift_id': 1}).json()['code'] == 200
    api.chat_reply.assert_not_awaited()
    api.gift_reply.assert_not_awaited()
    assert api.query('SELECT sender_id, receiver_id, msg_type FROM chat_messages ORDER BY id') == [
        (10, 20, 'text'), (10, 20, 'gift'),
    ]
    assert api.query('SELECT balance, chat_card_num FROM app_users WHERE user_id = 10') == [(5, 0)]


def test_disabling_ai_replies_during_delay_blocks_queued_chat_and_gift_replies(billing_api, monkeypatch):
    from app.routers import chat, gifts

    api = billing_api
    ai = AsyncMock(return_value='An automated reply')
    monkeypatch.setattr(chat.ai_client, 'chat_endpoint', ai)

    async def disable(_delay):
        api.query('UPDATE ai_settings SET auto_reply_enabled = 0')

    for module, reply, args in ((chat, api.real_chat_reply, (10, 20, 'hi', 1)),
                                 (gifts, api.real_gift_reply, (20, 10))):
        _save_ai_settings(api, auto_reply_enabled=True)
        monkeypatch.setattr(module, 'asyncio', SimpleNamespace(sleep=disable))
        api.client.portal.call(reply, *args)
    ai.assert_not_awaited()
    assert api.query('SELECT id FROM chat_messages') == []


def test_disabling_ai_replies_during_generation_discards_the_reply(billing_api, monkeypatch):
    from app.routers import chat

    api = billing_api
    _save_ai_settings(api, auto_reply_enabled=True)

    async def generate(**kwargs):
        api.query('UPDATE ai_settings SET auto_reply_enabled = 0')
        return 'An automated reply'

    ai = AsyncMock(side_effect=generate)
    monkeypatch.setattr(chat.ai_client, 'chat_endpoint', ai)
    monkeypatch.setattr(chat, 'asyncio', SimpleNamespace(sleep=AsyncMock()))
    api.client.portal.call(api.real_chat_reply, 10, 20, 'hi', 1)
    ai.assert_awaited_once()
    assert api.query('SELECT id FROM chat_messages') == []


@pytest.mark.parametrize('anchor_id', [20, 30])
def test_disabling_greetings_during_generation_discards_the_message(billing_api, monkeypatch, anchor_id):
    from app.models import User
    from app.routers import chat

    api = billing_api
    _save_ai_settings(api, greetings_enabled=True, auto_reply_enabled=False)

    async def generate(**kwargs):
        api.query('UPDATE ai_settings SET greetings_enabled = 0')
        return 'An automated greeting'

    ai = AsyncMock(side_effect=generate)
    live_send = AsyncMock()
    monkeypatch.setattr(chat.ai_client, 'chat_endpoint', ai)
    monkeypatch.setattr(chat, 'send_live_chat_text', live_send)
    monkeypatch.setattr(chat.ws_manager, 'is_session_online', lambda *args: True)

    async def send_greeting():
        async with api.sessions() as db:
            anchor = await db.scalar(select(User).where(User.user_id == anchor_id))
            return await chat._send_solicit_message(db, anchor, 10)

    assert api.client.portal.call(send_greeting) is False
    ai.assert_awaited_once()
    live_send.assert_not_awaited()
    assert api.query('SELECT id FROM chat_messages') == []


def test_greeting_scheduler_uses_saved_delays_and_daily_cap(billing_api, monkeypatch):
    from app.routers import chat

    api = billing_api
    _save_ai_settings(api, greeting_first_min_seconds=3, greeting_first_max_seconds=5,
                      greeting_initial_min_seconds=4, greeting_initial_max_seconds=8,
                      greeting_growth=3, greeting_max_interval_seconds=20, greeting_daily_limit=1)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(chat, '_send_solicit_message', send)
    sleeps, ranges = [], []

    def uniform(low, high):
        ranges.append((low, high))
        return low

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(chat, 'asyncio', SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr(chat.random, 'uniform', uniform)
    api.client.portal.call(api.real_solicit, 10)
    assert sleeps == pytest.approx([3, 9.6, 16])
    assert ranges[0:2] == [(4, 8), (3, 5)]
    assert ranges[2] == pytest.approx((9.6, 14.4))
    assert ranges[3] == (16, 24)
    send.assert_awaited_once()


def test_greeting_scheduler_rechecks_switch_before_sending_to_an_already_online_user(billing_api, monkeypatch):
    from app.routers import chat

    api = billing_api
    _save_ai_settings(api, greetings_enabled=True)
    pick = AsyncMock()
    monkeypatch.setattr(chat, '_pick_random_anchor', pick)
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            api.query('UPDATE ai_settings SET greetings_enabled = 0')
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(chat, 'asyncio', SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    api.client.portal.call(api.real_solicit, 10)
    assert 8 <= sleeps[0] <= 15
    assert sleeps[1:] == [chat.SOLICIT_SETTINGS_RECHECK_SECONDS]
    pick.assert_not_awaited()
