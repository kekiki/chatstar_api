import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def reward_api(tmp_path, monkeypatch):
    for key, value in {
        "ENV_MODE": "develop", "DATABASE_URL": "sqlite://", "SECRET_KEY": "test-secret",
        **{f"R2_{key}": "test" for key in (
            "ACCESS_KEY", "SECRET_KEY", "ACCOUNT_ID", "BUCKET_NAME", "ENDPOINT", "PUBLIC_DOMAIN",
        )},
    }.items():
        monkeypatch.setenv(key, value)

    from app import activity, database
    from app.models import AppList, User
    from app.routers import auth, chat, users
    from app.security import create_token

    path = tmp_path / "welcome.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, "engine", engine)
    for module in (activity, database, chat):
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(activity, "_tracked_users", set())
    monkeypatch.setattr(chat, "solicit_chat_task", AsyncMock())

    @asynccontextmanager
    async def lifespan(_):
        try:
            await database.init_db_tables()
            async with sessions.begin() as db:
                db.add(AppList(package_name="com.example.welcome"))
            yield
        finally:
            await engine.dispose()

    app = FastAPI(lifespan=lifespan)
    for router in (auth, chat, users):
        app.include_router(router.router)

    def query(sql, params=()):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute(sql, params).fetchall()

    def wallet(user_id):
        return query("""SELECT balance, call_card_num, match_card_num, chat_card_num, is_reward_received
                        FROM app_users WHERE user_id = ?""", (user_id,))

    with TestClient(app) as client:
        def insert_users(*users):
            async def insert():
                async with sessions.begin() as db:
                    db.add_all([User(login_session_id="fixture", **user) for user in users])

            client.portal.call(insert)

        def login(device_id):
            response = client.post("/api/auth/loginGuest", headers={
                "device-id": device_id,
                "package-name": "com.example.welcome",
                "cf-connecting-ip": "2001:db8::42",
                "user-agent": "ChatStar,1.0",
            })
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            return data["user"]["user_id"], data["accessToken"]

        def connect(token):
            with client.websocket_connect(f"/api/ws/connect?token={token}") as ws:
                ws.send_json({"action": "ping"})
                events = []
                while (message := ws.receive_json())["event"] != "error":
                    events.append(message)
                return events

        def delete(token):
            response = client.post("/api/user/deleteAccount", headers={"Authorization": f"Bearer {token}"})
            assert response.json()["code"] == 200

        yield SimpleNamespace(insert=insert_users, login=login, connect=connect, delete=delete,
                              wallet=wallet, query=query, sessions=sessions, run=client.portal.call,
                              init_db=database.init_db_tables,
                              token=lambda uid: create_token({"sub": str(uid), "sid": "fixture"}))


def test_same_device_cannot_claim_again_after_deletion_and_reregistration(reward_api):
    api = reward_api
    user_id, token = api.login("registered-device")
    assert api.connect(token)[-1] == {
        "event": "ws_event_new_user_reward",
        "data": {"balance": 100, "call_card_num": 3, "match_card_num": 3, "chat_card_num": 5},
    }
    assert api.wallet(user_id) == [(100, 3, 3, 5, 1)]
    assert api.connect(token) == []
    api.delete(token)
    assert api.wallet(user_id) == []

    new_id, new_token = api.login("registered-device")
    assert new_id != user_id
    assert api.connect(new_token) == []
    assert api.wallet(new_id) == [(0, 0, 0, 0, 0)]
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(1,)]
    assert api.query("SELECT user_id, asset_type, amount FROM app_transactions ORDER BY id") == [
        (user_id, 0, 100), (user_id, 2, 3), (user_id, 3, 3), (user_id, 4, 5),
    ]

    other_id, other_token = api.login("different-device")
    assert api.connect(other_token)[-1]["event"] == "ws_event_new_user_reward"
    assert api.wallet(other_id) == [(100, 3, 3, 5, 1)]


def test_review_and_missing_device_do_not_claim_reward(reward_api):
    api = reward_api
    api.insert({"user_id": 42, "device_id": "shared", "is_review": True},
               {"user_id": 43, "device_id": "  "}, {"user_id": 44, "device_id": "shared"})
    assert api.connect(api.token(42)) == []
    assert api.connect(api.token(43)) == []
    assert api.wallet(42) == api.wallet(43) == [(0, 0, 0, 0, 0)]
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(0,)]
    assert api.connect(api.token(44))[-1]["event"] == "ws_event_new_user_reward"


def test_migration_backfills_prior_claims_and_is_idempotent(reward_api):
    api = reward_api
    api.insert({"user_id": 42, "device_id": " old-device ", "is_reward_received": True},
               {"user_id": 43, "device_id": "old-device"})
    api.run(api.init_db)
    api.run(api.init_db)
    api.delete(api.token(42))
    assert api.connect(api.token(43)) == []
    assert api.wallet(43) == [(0, 0, 0, 0, 0)]
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(1,)]
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]


def test_device_claim_rolls_back_and_only_one_concurrent_grant_succeeds(reward_api):
    from app.welcome_rewards import grant_welcome_reward

    api = reward_api
    api.insert({"user_id": 42, "device_id": "shared"}, {"user_id": 43, "device_id": "shared"})

    async def grant(user_id):
        async with api.sessions.begin() as db:
            return await grant_welcome_reward(db, user_id) is not None

    async def run():
        async with api.sessions() as db:
            assert await grant_welcome_reward(db, 42) is not None
            await db.rollback()
        return await asyncio.gather(grant(42), grant(43))

    assert sum(api.run(run)) == 1
    assert sorted([api.wallet(42)[0], api.wallet(43)[0]]) == [(0, 0, 0, 0, 0), (100, 3, 3, 5, 1)]
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(1,)]
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(4,)]
