from contextlib import asynccontextmanager, closing
import sqlite3
from types import SimpleNamespace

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
    from app.models import Call, Gift, SimulatedBilling, User
    from app.routers import chat, gifts

    path = tmp_path / "chat-gift-billing.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(chat, "background_chat_task", lambda **kwargs: None)
    monkeypatch.setattr(gifts, "background_chat_task", lambda **kwargs: None)

    @asynccontextmanager
    async def lifespan(_):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(database.Base.metadata.create_all)
            async with sessions.begin() as db:
                db.add_all([
                    User(user_id=10, balance=20, chat_card_num=1),
                    User(user_id=20, balance=0, is_anchor=True),
                    User(user_id=30, balance=0, is_anchor=True),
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
    app.dependency_overrides[chat.current_user] = current_user
    app.dependency_overrides[gifts.current_user] = current_user
    with TestClient(app) as client:
        def query(sql):
            with closing(sqlite3.connect(path)) as conn, conn:
                return conn.execute(sql).fetchall()

        yield SimpleNamespace(client=client, query=query)


def test_chat_card_charges_user_and_credits_anchor(billing_api):
    response = billing_api.client.post("/api/chat/send", json={"receiver_id": 20, "content": "hello"})
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 200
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


def test_gift_payment_credits_anchor(billing_api):
    response = billing_api.client.post("/api/user/sendGift", json={"user_id": 20, "gift_id": 1, "num": 1})
    assert response.json()["code"] == 200
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=10") == [(5,)]
    assert billing_api.query("SELECT balance FROM app_users WHERE user_id=20") == [(15,)]
    assert billing_api.query("SELECT user_id, amount, transaction_type FROM app_transactions ORDER BY id") == [
        (10, -15, 1), (20, 15, 1)
    ]
