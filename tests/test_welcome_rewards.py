import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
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
    from app.models import AppList, AppNewUserReward, AppReview, User
    from app.routers import auth, chat, users
    from app.security import create_token
    from app.security.google_identity import GoogleIdentity

    path = tmp_path / "welcome.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, "engine", engine)
    for module in (activity, database, chat):
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(activity, "_tracked_users", set())
    monkeypatch.setattr(chat, "solicit_chat_task", AsyncMock())
    monkeypatch.setattr(auth, "verify_google_identity", lambda token: GoogleIdentity(token, "Google user", "", None))

    @asynccontextmanager
    async def lifespan(_):
        try:
            await database.init_db_tables()
            async with sessions.begin() as db:
                db.add_all([AppList(package_name=package) for package in ("com.example.welcome", "com.example.other")])
                db.add(AppReview(package_name="com.example.welcome", app_version="9.0"))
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

    with TestClient(app, client=("2001:db8::42", 12345)) as client:
        def insert_users(*users):
            async def insert():
                async with sessions.begin() as db:
                    db.add_all([User(login_session_id="fixture", **user) for user in users])

            client.portal.call(insert)

        def configure(package="com.example.welcome", *, enabled=True, diamonds=100,
                      call_cards=1, match_cards=2, chat_cards=3):
            async def save():
                async with sessions.begin() as db:
                    await db.merge(AppNewUserReward(package_name=package, enabled=enabled, diamonds=diamonds,
                                                   call_cards=call_cards, match_cards=match_cards, chat_cards=chat_cards))

            client.portal.call(save)

        def login(device_id, package="com.example.welcome", *, version="1.0", google=None):
            response = client.post("/api/auth/loginGuest" if google is None else "/api/auth/loginGoogle", headers={
                "device-id": device_id,
                "package-name": package,
                "user-agent": f"ChatStar,{version}",
            }, json={"access_token": google} if google is not None else None)
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            return data["user"], data["accessToken"]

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

        yield SimpleNamespace(insert=insert_users, configure=configure, login=login, connect=connect, delete=delete,
                              wallet=wallet, query=query, sessions=sessions, run=client.portal.call,
                              engine=engine, init_db=database.init_db_tables,
                              token=lambda uid: create_token({"sub": str(uid), "sid": "fixture"}))


EMPTY_WALLET = [(0, 0, 0, 0, 0)]


def test_registration_grants_configured_assets_and_notifies_only_once(reward_api):
    api = reward_api
    api.configure(call_cards=0)
    user, token = api.login("registered-device")
    user_id = user["user_id"]
    amounts = {"balance": 100, "call_card_num": 0, "match_card_num": 2, "chat_card_num": 3}
    assert {key: user[key] for key in amounts} == amounts
    assert api.wallet(user_id) == [(100, 0, 2, 3, 1)]  # Already credited before WebSocket.
    api.configure(enabled=False, diamonds=2_000)
    assert api.connect(token)[-1] == {"event": "ws_event_new_user_reward", "data": amounts}
    assert api.connect(token) == []
    assert api.query("SELECT user_id, asset_type, amount FROM app_transactions ORDER BY id") == [
        (user_id, 0, 100), (user_id, 3, 2), (user_id, 4, 3),
    ]
    assert api.query("SELECT COUNT(*) FROM chat_messages WHERE receiver_id = ?", (user_id,)) == [(1,)]


def test_device_claim_is_kept_after_account_deletion_and_across_apps(reward_api):
    api = reward_api
    api.configure()
    api.configure("com.example.other", diamonds=40)
    user, token = api.login("registered-device")
    api.delete(token)
    assert api.wallet(user["user_id"]) == []

    new_user, new_token = api.login("registered-device", "com.example.other")
    assert new_user["user_id"] != user["user_id"]
    assert api.wallet(new_user["user_id"]) == EMPTY_WALLET
    assert api.connect(new_token) == []
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(1,)]

    other_user, _ = api.login("new-device", "com.example.other")
    assert api.wallet(other_user["user_id"]) == [(40, 1, 2, 3, 1)]


def test_missing_disabled_and_zero_configs_do_not_grant_or_backfill(reward_api):
    api = reward_api
    unconfigured, _ = api.login("before-config")
    api.configure(enabled=False)
    disabled, _ = api.login("during-disabled")
    api.configure(diamonds=0, call_cards=0, match_cards=0, chat_cards=0)
    zero, _ = api.login("during-all-zero")
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(0,)]

    api.configure()
    for device, previous in (("before-config", unconfigured), ("during-disabled", disabled), ("during-all-zero", zero)):
        user, token = api.login(device)
        assert user["user_id"] == previous["user_id"]
        assert api.connect(token) == []
        assert api.wallet(user["user_id"]) == EMPTY_WALLET

    other, _ = api.login("other-app", "com.example.other")
    assert api.wallet(other["user_id"]) == EMPTY_WALLET
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]


def test_review_registration_never_grants_even_if_later_not_under_review(reward_api):
    api = reward_api
    api.configure()
    user, token = api.login("review-device", version="9.0")
    assert user["r_flag"] is True
    assert api.connect(token) == []
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(0,)]
    user, token = api.login("review-device")
    assert user["r_flag"] is False
    assert api.connect(token) == []
    assert api.wallet(user["user_id"]) == EMPTY_WALLET


def test_google_grants_only_on_new_account_and_never_on_legacy_binding(reward_api):
    api = reward_api
    api.configure()
    api.insert({"user_id": 42, "device_id": "legacy", "google_id": "legacy-subject",
                "package_name": "com.example.welcome", "balance": 12})
    legacy, token = api.login("legacy", google="legacy-subject")
    assert legacy["user_id"] == 42
    assert api.connect(token) == []
    assert api.wallet(42) == [(12, 0, 0, 0, 0)]

    new, _ = api.login("new-google", google="new-subject")
    again, token = api.login("different-device", google="new-subject")
    assert new["user_id"] == again["user_id"]
    assert api.wallet(new["user_id"]) == [(100, 1, 2, 3, 1)]
    assert api.connect(token)[-1]["event"] == "ws_event_new_user_reward"
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(4,)]


def test_migration_preserves_old_wallets_and_backfills_only_device_claims(reward_api):
    api = reward_api
    api.configure()
    api.insert({"user_id": 42, "device_id": " old-device ", "is_reward_received": True},
               {"user_id": 43, "device_id": "old-existing", "balance": 50, "call_card_num": 4,
                "package_name": "com.example.welcome"})

    async def drop_notice_column():
        async with api.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE app_users DROP COLUMN welcome_reward_notice"))

    api.run(drop_notice_column)
    api.run(api.init_db)
    api.run(api.init_db)
    api.delete(api.token(42))
    assert api.connect(api.token(43)) == []
    assert api.wallet(43) == [(50, 4, 0, 0, 0)]
    new, _ = api.login("old-device")
    assert api.wallet(new["user_id"]) == EMPTY_WALLET
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(1,)]
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(0,)]


def test_new_account_and_reward_roll_back_and_only_one_device_claim_succeeds(reward_api):
    from app.models import User
    from app.welcome_rewards import grant_welcome_reward

    api = reward_api
    api.configure()

    async def grant(db, user_id):
        user = User(user_id=user_id, device_id="shared", package_name="com.example.welcome")
        db.add(user)
        await grant_welcome_reward(db, user)
        await db.flush()
        return user.is_reward_received

    async def register(user_id):
        async with api.sessions.begin() as db:
            return await grant(db, user_id)

    async def run():
        async with api.sessions() as db:
            assert await grant(db, 41)
            await db.rollback()
        return await asyncio.gather(register(42), register(43))

    assert sum(api.run(run)) == 1
    assert api.wallet(41) == []
    assert sorted([api.wallet(42)[0], api.wallet(43)[0]]) == [(0, 0, 0, 0, 0), (100, 1, 2, 3, 1)]
    assert api.query("SELECT COUNT(*) FROM device_welcome_rewards") == [(1,)]
    assert api.query("SELECT COUNT(*) FROM app_transactions") == [(4,)]
