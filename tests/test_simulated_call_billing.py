from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta
import sqlite3
from time import time
from types import SimpleNamespace

from fastapi import Depends, FastAPI, Header
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def playback_api(tmp_path, monkeypatch):
    monkeypatch.setenv("ENV_MODE", "develop")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    for key in ("R2_ACCESS_KEY", "R2_SECRET_KEY", "R2_ACCOUNT_ID", "R2_BUCKET_NAME",
                "R2_ENDPOINT", "R2_PUBLIC_DOMAIN"):
        monkeypatch.setenv(key, "test")

    from app import database
    from app.models import Media, Task, User
    from app.models.task import CATEGORY_DAILY, TYPE_MATCH_TIMES
    from app.routers import calls, transactions

    path = tmp_path / "playback.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    clock = SimpleNamespace(now=datetime(2026, 11, 25, 12))
    monkeypatch.setattr(calls, "_call_now", lambda: clock.now)

    @asynccontextmanager
    async def lifespan(_):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(database.Base.metadata.create_all)
            async with sessions.begin() as db:
                db.add_all([
                    User(user_id=42, balance=1500, call_card_num=1, match_card_num=1),
                    User(user_id=43, is_anchor=True, call_price=600),
                    Media(user_id=43, is_video=True, video_type=1, url="https://example.test/call.mp4"),
                    Task(type=TYPE_MATCH_TIMES, category=CATEGORY_DAILY, num=10),
                ])
            yield
        finally:
            await engine.dispose()

    async def current_user(user_id: int = Header(42),
                           db=Depends(database.get_db, scope="function")):
        return await db.scalar(select(User).where(User.user_id == user_id))

    async def current_user_readonly(user_id: int = Header(42),
                                    db=Depends(database.get_db_readonly, scope="function")):
        return await db.scalar(select(User).where(User.user_id == user_id))

    def query(sql, *params):
        with closing(sqlite3.connect(path)) as conn, conn:
            return conn.execute(sql, params).fetchall()

    def advance(seconds):
        clock.now += timedelta(seconds=seconds)

    app = FastAPI(lifespan=lifespan)
    app.include_router(calls.router)
    app.include_router(transactions.router)
    app.dependency_overrides[calls.current_user] = current_user
    app.dependency_overrides[calls.current_user_readonly] = current_user_readonly
    with TestClient(app) as client:
        def post(action, **data):
            return client.post(f"/api/call/{action}", json=data)

        def prepare(call_type=0):
            data = post("prepare", call_type=call_type, peer_id=43).json()["data"]
            assert data["billing_pending"] is True
            return data["call_id"]

        def records():
            return client.get("/api/call/records").json()["data"]["items"]

        def wallet():
            return query("SELECT balance, call_card_num, match_card_num FROM app_users WHERE user_id = 42")[0]

        def ledger():
            return query("SELECT amount, asset_type, transaction_type FROM app_transactions WHERE user_id = 42 ORDER BY id")

        yield SimpleNamespace(client=client, post=post, prepare=prepare, advance=advance,
                              query=query, wallet=wallet, ledger=ledger, records=records)


@pytest.mark.parametrize('prepared', [False, True])
@pytest.mark.parametrize('short_failure', [False, True])
def test_real_host_playback_has_no_wallet_credit_or_reversal(playback_api, prepared, short_failure):
    api = playback_api
    api.query('UPDATE app_users SET is_real = 1, balance = 13 WHERE user_id = 43')
    api.query('UPDATE app_users SET call_card_num = 0 WHERE user_id = 42')
    if prepared:
        call_id = api.prepare()
        assert api.post('start', call_id=call_id).json()['code'] == 200
    else:
        call_id = api.post('create', call_type=0, peer_id=43).json()['data']['call_id']
    assert api.wallet()[0] == 900
    if not short_failure:
        api.advance(60)
        params = {'billing_period': 1} if prepared else {}
        assert api.post('renew', call_id=call_id, **params).json()['code'] == 200
        assert api.wallet()[0] == 300
    api.advance(15)
    assert api.post('end', call_id=call_id, user_hangup=not short_failure).json()['code'] == 200
    assert api.wallet()[0] == (1500 if short_failure else 300)
    assert api.query('SELECT balance FROM app_users WHERE user_id = 43') == [(13,)]
    assert api.query('SELECT amount FROM app_transactions WHERE user_id = 43') == []
    assert api.query('SELECT COUNT(*) FROM host_earnings') == [(0,)]


def test_pending_playback_does_not_charge_and_cancel_does_not_open(playback_api):
    api = playback_api
    call_id = api.prepare()
    assert api.wallet() == (1500, 1, 1)
    assert api.ledger() == []
    assert api.records() == []
    assert api.post("renew", call_id=call_id, billing_period=1).status_code == 409
    assert api.client.post("/api/call/start", json={"call_id": call_id}, headers={"user-id": "43"}).status_code == 403
    api.advance(5)
    assert api.post("end", call_id=call_id, user_hangup=False).json()["code"] == 200
    assert api.post("start", call_id=call_id).status_code == 409
    record, = api.records()
    assert (record["call_id"], record["peer_id"], record["call_type"]) == (call_id, 43, 0)
    assert record["is_ended"] is True and record["is_paid"] is False
    assert record["updated_time"] - record["created_time"] == 5
    assert record["duration_seconds"] == 0
    assert api.client.get("/api/call/records", headers={"user-id": "43"}).json()["data"]["items"] == []
    assert api.ledger() == []


@pytest.mark.parametrize(('reason', 'expected_reason', 'party'), [
    ('manual', 'user_manual', 'user'),
    ('playback_failed', 'playback_failed', None),
    ('playback_completed', 'playback_completed', None),
    (None, 'client_end_unclassified', None),
])
def test_audit_keeps_dial_time_and_end_reason_without_changing_billing(playback_api, reason, expected_reason, party):
    api = playback_api
    call_id = api.prepare()
    api.advance(5)  # Dialing time is distinct from playback start.
    assert api.post('start', call_id=call_id).json()['code'] == 200
    api.advance(20)
    assert api.post('end', call_id=call_id, user_hangup=True, end_reason=reason).json()['code'] == 200
    assert api.post('end', call_id=call_id, user_hangup=True, end_reason='manual').json()['code'] == 200
    assert api.query("""
        SELECT user_id, anchor_id, call_type, dialed_by, ended_by, end_reason,
               dialed_at, ended_at, duration_seconds FROM call_audits WHERE call_id = ?
    """, call_id) == [(42, 43, 'ai', 'user', party, expected_reason,
                       '2026-11-25 12:00:00.000000', '2026-11-25 12:00:25.000000', 20)]
    assert api.records()[0]['duration_seconds'] == 20


def test_playback_renewal_audit_records_balance_failure_before_late_client_end(playback_api):
    api = playback_api
    call_id = api.prepare()
    assert api.post('start', call_id=call_id).json()['code'] == 200
    api.query('UPDATE app_users SET balance = 0 WHERE user_id = 42')
    api.advance(63)
    assert api.post('renew', call_id=call_id, billing_period=1).json()['code'] == 2001
    assert api.post('end', call_id=call_id, user_hangup=True, end_reason='manual').json()['code'] == 200
    assert api.query('SELECT end_reason, ended_by, ended_at, duration_seconds FROM call_audits') == [
        ('insufficient_balance', None, '2026-11-25 12:01:03.000000', 60),
    ]


@pytest.mark.parametrize(('call_type', 'asset', 'kind', 'first_seconds'), [(0, 2, 4, 60), (2, 3, 5, 20)])
def test_payment_segments_link_only_payer_debits_to_call(playback_api, call_type, asset, kind, first_seconds):
    api = playback_api
    call_id = api.prepare(call_type)
    assert api.post('start', call_id=call_id).json()['code'] == 200
    api.advance(first_seconds)
    assert api.post('renew', call_id=call_id, billing_period=1).json()['code'] == 200
    assert api.post('end', call_id=call_id, user_hangup=True, end_reason='manual').json()['code'] == 200
    assert api.query("""
        SELECT a.is_match, t.user_id, t.amount, t.asset_type, t.transaction_type
        FROM call_audits a JOIN call_audit_transactions l ON a.id = l.call_audit_id
        JOIN app_transactions t ON l.transaction_id = t.id WHERE a.call_id = ? ORDER BY t.id
    """, call_id) == [(int(call_type == 2), 42, -1, asset, kind), (int(call_type == 2), 42, -600, 0, kind)]


def test_refund_ledger_is_visible_to_client_with_the_original_asset_type(playback_api):
    api = playback_api
    for asset, amount in ((3, 1), (2, 1), (0, 600)):
        api.query("""
            INSERT INTO app_transactions (user_id, amount, asset_type, transaction_type, created_time)
            VALUES (42, ?, ?, 8, '2026-11-25 12:00:00.000000')
        """, amount, asset)
    response = api.client.get('/api/user/transactions')
    assert response.status_code == 200
    items = response.json()['data']['items']
    assert [(row['amount'], row['asset_type'], row['transaction_type']) for row in items] == [
        (600, 0, 8), (1, 2, 8), (1, 3, 8),
    ]
    assert api.client.get('/api/user/transactions', headers={'user-id': '43'}).json()['data']['items'] == []


def test_expired_preparation_does_not_charge(playback_api):
    api = playback_api
    call_id = api.prepare()
    api.advance(120)
    assert api.post("start", call_id=call_id).status_code == 409
    assert api.records() == []
    assert api.ledger() == []


def test_ordinary_card_is_debited_once_after_playback(playback_api):
    api = playback_api
    call_id = api.prepare()
    api.advance(10)  # Dialing is outside the paid segment.
    first = api.post("start", call_id=call_id).json()["data"]
    assert first == {"used_card": True, "free_seconds": 60, "billing_period": 1, "remaining_ms": 60000}
    api.advance(5)
    replay = api.post("start", call_id=call_id).json()["data"]
    assert replay == first | {"remaining_ms": 55000}
    assert api.wallet() == (1500, 0, 1)
    assert api.query("SELECT balance FROM app_users WHERE user_id = 43") == [(600,)]
    assert api.ledger() == [(-1, 2, 4)]
    assert [item["call_id"] for item in api.records()] == [call_id]


@pytest.mark.parametrize("is_real", [False, True])
@pytest.mark.parametrize("legacy_call_type", [None, 0, 2, 3])
def test_call_reactions_are_only_generated_by_ai_anchor(playback_api, monkeypatch, is_real, legacy_call_type):
    from app import social_notifications

    api = playback_api
    monkeypatch.setattr(social_notifications, "random", SimpleNamespace(random=lambda: 0.25))
    api.query(f"UPDATE app_users SET is_real = {int(is_real)}, nickname='Host' WHERE user_id=43")
    if legacy_call_type is None:
        call_id = api.prepare()
        assert api.query("SELECT COUNT(*) FROM chat_messages") == [(0,)]
        assert api.post("start", call_id=call_id).json()["code"] == 200
        assert api.post("start", call_id=call_id).json()["code"] == 200
    else:
        response = api.post("create", call_type=legacy_call_type, peer_id=43)
        if legacy_call_type == 2 and is_real:
            assert response.status_code == 400
        else:
            assert response.json()["code"] == 200
    assert api.query("SELECT user_id, follow_user_id FROM app_user_follows") == ([] if is_real else [(43, 42)])
    assert api.query("SELECT COUNT(*) FROM app_user_likes") == [(0,)]
    assert api.query("SELECT sender_id, receiver_id, content FROM chat_messages") == (
        [] if is_real else [(999999, 42, "Host(ID:43) followed you.")]
    )


@pytest.mark.parametrize('action', ['prepare', 'create'])
def test_simulated_matching_only_uses_ai_anchor_videos(playback_api, action):
    api = playback_api
    api.query('UPDATE app_users SET is_real=1 WHERE user_id=43')
    assert api.post(action, call_type=2).status_code == 400
    assert api.ledger() == []

    api.query('INSERT INTO app_users (user_id, is_anchor, is_real, call_price) VALUES (44, 1, 0, 600)')
    api.query("""INSERT INTO app_medias (user_id, is_video, video_type, url)
                 VALUES (44, 1, 1, 'https://example.test/ai-call.mp4')""")
    result = api.post(action, call_type=2).json()
    assert result['code'] == 200 and result['data']['peer_id'] == 44


@pytest.mark.parametrize('action', ['prepare', 'create'])
def test_ai_matching_applies_vip_filters_together_and_never_charges_for_no_result(playback_api, action):
    api = playback_api
    filters = {'age_min': 25, 'age_max': 35, 'region': 'latino', 'style': 'chat'}
    api.query("UPDATE app_users SET age=30, country='MX', tags='chatting lessons' WHERE user_id=43")
    api.query("""INSERT INTO app_users (user_id, is_anchor, is_real, call_price, age, country, tags)
                 VALUES (44, 1, 0, 600, 30, 'Brazil', 'Music， Chatting '),
                        (45, 1, 0, 600, 24, 'Mexico', 'chat'),
                        (46, 1, 0, 600, 30, 'US', 'chat')""")
    api.query("""INSERT INTO app_medias (user_id, is_video, video_type, url)
                 VALUES (44, 1, 1, 'https://example.test/44.mp4'),
                        (45, 1, 1, 'https://example.test/45.mp4'),
                        (46, 1, 1, 'https://example.test/46.mp4')""")
    assert api.post(action, call_type=2, match_filters=filters).status_code == 403
    api.query('UPDATE app_users SET vip_expire_time=? WHERE user_id=42', int(time()) - 1)
    assert api.post(action, call_type=2, match_filters=filters).status_code == 403
    api.query('UPDATE app_users SET vip_expire_time=? WHERE user_id=42', int(time()) + 3600)
    assert api.post(action, call_type=2, match_filters=filters | {'region': 'bogus'}).status_code == 422
    assert api.post(action, call_type=2, match_filters=filters | {'age_min': 36}).status_code == 422
    assert api.post(action, call_type=2, match_filters=filters | {'style': 'show'}).json()['code'] == 2002
    assert api.wallet() == (1500, 1, 1)
    assert api.ledger() == [] and api.records() == []

    result = api.post(action, call_type=2, match_filters=filters).json()
    assert result['code'] == 200 and result['data']['peer_id'] == 44
    if action == 'prepare':
        assert result['data']['billing_pending'] is True
        assert api.ledger() == []


def test_ai_fallback_rotates_after_manual_hangup_without_charging_failed_search(playback_api):
    api = playback_api
    api.query('UPDATE app_users SET match_card_num = 0 WHERE user_id = 42')
    first = api.post('prepare', call_type=2).json()['data']
    assert first['peer_id'] == 43 and api.ledger() == []
    assert api.post('start', call_id=first['call_id']).json()['data']['free_seconds'] == 20
    assert api.ledger() == [(-400, 0, 5)]
    assert api.post('end', call_id=first['call_id'], user_hangup=True, end_reason='manual').json()['code'] == 200

    assert api.post('prepare', call_type=2).status_code == 400
    assert api.ledger() == [(-400, 0, 5)]

    api.query('INSERT INTO app_users (user_id, is_anchor, is_real, call_price) VALUES (44, 1, 0, 600)')
    api.query("INSERT INTO app_medias (user_id, is_video, video_type, url) VALUES "
              "(44, 1, 1, 'https://example.test/other-call.mp4')")
    second = api.post('prepare', call_type=2).json()['data']
    assert second['peer_id'] == 44
    # Playback failure is not a manual skip and does not debit the prepared call.
    api.post('end', call_id=second['call_id'], user_hangup=False, end_reason='playback_failed')
    assert api.post('prepare', call_type=2).json()['data']['peer_id'] == 44
    assert api.ledger() == [(-400, 0, 5)]
    api.advance(600)
    api.query('DELETE FROM app_medias WHERE user_id=44')
    assert api.post('prepare', call_type=2).json()['data']['peer_id'] == 43


def test_ordinary_diamond_start_locks_price_and_rechecks_wallet(playback_api):
    api = playback_api
    api.query("UPDATE app_users SET call_card_num = 0 WHERE user_id = 42")
    call_id = api.prepare()
    api.query("UPDATE app_users SET call_price = 900 WHERE user_id = 43")
    api.query("UPDATE app_users SET balance = 599 WHERE user_id = 42")
    assert api.post("start", call_id=call_id).json()["code"] == 2001
    assert api.ledger() == []
    api.query("UPDATE app_users SET balance = 1199 WHERE user_id = 42")
    first = api.post("start", call_id=call_id).json()["data"]
    assert first == {"used_card": False, "free_seconds": 0, "billing_period": 1, "remaining_ms": 60000}
    api.advance(60)
    assert api.post("renew", call_id=call_id, billing_period=1).json()["code"] == 2001
    assert api.post("end", call_id=call_id, user_hangup=True).json()["code"] == 200
    assert api.records()[0]["is_ended"] is True
    assert api.records()[0]["duration_seconds"] == 60
    assert api.ledger() == [(-600, 0, 4)]


@pytest.mark.parametrize("with_card, first_transaction", [(True, (-1, 3, 5)), (False, (-400, 0, 5))])
def test_match_preserves_20_seconds_and_renewals_are_idempotent(playback_api, with_card, first_transaction):
    api = playback_api
    if not with_card:
        api.query("UPDATE app_users SET match_card_num = 0 WHERE user_id = 42")
    call_id = api.prepare(call_type=2)
    assert api.query("SELECT progress FROM app_task_records") == []
    assert api.ledger() == []
    first = api.post("start", call_id=call_id).json()["data"]
    assert first == {"used_card": with_card, "free_seconds": 20, "billing_period": 1, "remaining_ms": 20000}
    assert api.query("SELECT balance FROM app_users WHERE user_id = 43") == [(0,)]
    assert api.query("SELECT progress FROM app_task_records") == [(1,)]
    api.advance(19.999)
    assert api.post("renew", call_id=call_id, billing_period=1).json()["data"]["remaining_ms"] == 1
    assert api.ledger() == [first_transaction]
    api.advance(0.001)
    assert api.post("renew", call_id=call_id).status_code == 409
    assert api.post("renew", call_id=call_id, billing_period=2).status_code == 409
    renewed = api.post("renew", call_id=call_id, billing_period=1).json()["data"]
    assert renewed == first | {"billing_period": 2, "remaining_ms": 60000}
    assert api.post("renew", call_id=call_id, billing_period=1).json()["data"] == renewed
    api.advance(60)
    assert api.post("renew", call_id=call_id, billing_period=1).json()["data"]["remaining_ms"] == 0
    assert api.ledger() == [first_transaction, (-600, 0, 5)]
    assert api.query("SELECT balance FROM app_users WHERE user_id = 43") == [(600,)]


def test_old_create_and_live_keep_their_existing_contract(playback_api):
    api = playback_api
    legacy = api.post("create", call_type=0, peer_id=43).json()["data"]
    assert "billing_pending" not in legacy
    assert legacy["used_card"] is True
    assert api.ledger() == [(-1, 2, 4)]
    assert api.post("start", call_id=legacy["call_id"]).json()["data"] == {}
    assert api.post("renew", call_id=legacy["call_id"]).json()["data"] == {}
    assert api.ledger() == [(-1, 2, 4)]
    api.advance(60)
    assert api.post("renew", call_id=legacy["call_id"]).json()["data"] == {}
    assert api.ledger() == [(-1, 2, 4), (-600, 0, 4)]
    assert api.post("prepare", call_type=3, peer_id=43).status_code == 400
    live = api.post("create", call_type=3, peer_id=43).json()["data"]
    assert live["free_seconds"] == 30
    assert live["call_price"] == 720
    assert "billing_pending" not in live


def test_legacy_live_ticket_uses_the_existing_quote_after_a_price_edit(playback_api):
    api = playback_api
    api.query('UPDATE app_users SET balance=3000 WHERE user_id=42')
    live = api.post('create', call_type=3, peer_id=43).json()['data']
    assert live['call_price'] == 720
    api.query('UPDATE app_users SET call_price=900 WHERE user_id=43')
    reused = api.post('create', call_type=3, peer_id=43).json()['data']
    assert (reused['call_id'], reused['call_price']) == (live['call_id'], 720)
    assert api.post('renew', call_id=live['call_id']).json()['code'] == 200
    assert api.wallet()[0] == 2280
    assert api.post('end', call_id=live['call_id'], user_hangup=True).json()['code'] == 200
    assert api.query('SELECT balance FROM app_users WHERE user_id=43') == [(0,)]


def test_legacy_live_renew_checks_and_debits_the_quoted_whole_diamonds(playback_api):
    from app.models.transaction import ASSET_DIAMOND, TRANSACTION_LIVE

    api = playback_api
    api.query('UPDATE app_users SET call_price=601 WHERE user_id=43')
    api.query('UPDATE app_users SET balance=720 WHERE user_id=42')
    live = api.post('create', call_type=3, peer_id=43).json()['data']
    assert type(live['call_price']) is int and live['call_price'] == 721
    assert api.post('renew', call_id=live['call_id']).json()['code'] == 2001
    assert api.wallet()[0] == 720
    assert api.ledger() == []

    api.query('UPDATE app_users SET balance=721 WHERE user_id=42')
    assert api.post('renew', call_id=live['call_id']).json()['code'] == 200
    assert api.wallet()[0] == 0
    assert api.ledger() == [(-721, ASSET_DIAMOND, TRANSACTION_LIVE)]


def test_retired_live_sales_block_preview_and_renew_without_touching_wallet(playback_api, monkeypatch):
    from app import config

    api = playback_api
    unpaid = api.post('create', call_type=3, peer_id=43).json()['data']['call_id']
    monkeypatch.setattr(config, 'LEGACY_LIVE_TICKET_SALES_ENABLED', False)
    assert api.post('create', call_type=3, peer_id=43).status_code == 410
    assert api.post('start', call_id=unpaid).status_code == 410
    assert api.post('renew', call_id=unpaid).status_code == 410
    assert api.wallet()[0] == 1500
    assert api.ledger() == []
    assert api.post('end', call_id=unpaid, user_hangup=True).json()['code'] == 200

    direct = api.prepare()
    assert api.post('start', call_id=direct).json()['code'] == 200


def test_retired_live_sales_honor_paid_reentry_without_new_debit_or_extension(playback_api, monkeypatch):
    from app import config
    from app.models.transaction import ASSET_DIAMOND, TRANSACTION_LIVE

    api = playback_api
    call_id = api.post('create', call_type=3, peer_id=43).json()['data']['call_id']
    assert api.post('renew', call_id=call_id).json()['code'] == 200
    assert api.ledger() == [(-720, ASSET_DIAMOND, TRANSACTION_LIVE)]
    original_window = api.query('SELECT created_time FROM app_calls WHERE id = ?', call_id)
    monkeypatch.setattr(config, 'LEGACY_LIVE_TICKET_SALES_ENABLED', False)
    resumed = api.post('create', call_type=3, peer_id=43).json()['data']
    assert resumed['is_paid'] is True
    assert resumed['call_id'] == call_id
    assert api.post('start', call_id=call_id).json()['code'] == 200
    assert api.post('renew', call_id=call_id).json()['code'] == 200
    assert api.query('SELECT created_time FROM app_calls WHERE id = ?', call_id) == original_window

    expired_time = (datetime.now() - timedelta(hours=7)).isoformat(sep=' ')
    api.query('UPDATE app_calls SET created_time = ? WHERE id = ?', expired_time, call_id)
    assert api.post('create', call_type=3, peer_id=43).status_code == 410
    assert api.post('renew', call_id=call_id).status_code == 410
    assert api.wallet()[0] == 780
    assert api.ledger() == [(-720, ASSET_DIAMOND, TRANSACTION_LIVE)]


def test_parallel_start_and_renew_debit_once(playback_api):
    from concurrent.futures import ThreadPoolExecutor

    api = playback_api
    call_id = api.prepare()
    with ThreadPoolExecutor(max_workers=2) as executor:
        starts = list(executor.map(lambda _: api.post("start", call_id=call_id).json(), range(2)))
        assert starts[0] == starts[1]
        assert api.ledger() == [(-1, 2, 4)]

        api.advance(60)
        renewals = list(executor.map(
            lambda _: api.post("renew", call_id=call_id, billing_period=1).json(), range(2),
        ))
        assert renewals[0] == renewals[1]
        assert renewals[0]["data"]["billing_period"] == 2
        assert api.ledger() == [(-1, 2, 4), (-600, 0, 4)]
        assert api.query("SELECT amount FROM app_transactions WHERE user_id = 43 ORDER BY id") == [(600,), (600,)]


def test_early_disconnect_credits_the_locked_price_once(playback_api, monkeypatch):
    from app.routers.calls import ws_manager

    api = playback_api
    asset_updates = []

    async def capture_assets(user_id, event, data):
        if event == "ws_event_user_assets_changed" and user_id == 42:
            asset_updates.append((data["balance"], api.wallet()[0]))

    monkeypatch.setattr(ws_manager, "send_to_user", capture_assets)
    api.query("UPDATE app_users SET call_card_num = 0 WHERE user_id = 42")
    call_id = api.prepare()
    assert api.post("start", call_id=call_id).json()["code"] == 200
    assert api.wallet() == (900, 0, 1)
    assert api.query("SELECT balance FROM app_users WHERE user_id = 43") == [(600,)]
    api.query("UPDATE app_users SET call_price = 1200 WHERE user_id = 43")
    api.advance(5)
    for _ in range(2):
        assert api.post("end", call_id=call_id, user_hangup=False).json()["code"] == 200
    assert api.wallet() == (1500, 0, 1)
    assert api.ledger() == [(-600, 0, 4), (600, 0, 8)]
    assert asset_updates == [(900, 900), (1500, 1500)]
    assert api.query("SELECT balance FROM app_users WHERE user_id = 43") == [(0,)]
    assert api.query("SELECT amount FROM app_transactions WHERE user_id = 43 ORDER BY id") == [(600,), (-600,)]


@pytest.mark.parametrize("finish,expected_seconds", [("end", 60), ("failed_renewal", 60), ("late_renewal", 70)])
def test_duration_and_active_task_exclude_unpaid_time(playback_api, finish, expected_seconds):
    api = playback_api
    api.query("INSERT INTO app_tasks (category, type, num, status) VALUES (1, 'active_call', 10000, 1)")
    call_id = api.prepare()
    assert api.post("start", call_id=call_id).json()["code"] == 200
    api.advance(3600)
    if finish == "failed_renewal":
        api.query("UPDATE app_users SET balance = 0 WHERE user_id = 42")
        assert api.post("renew", call_id=call_id, billing_period=1).json()["code"] == 2001
    else:
        if finish == "late_renewal":
            assert api.post("renew", call_id=call_id, billing_period=1).json()["code"] == 200
            api.advance(10)
        assert api.post("end", call_id=call_id, user_hangup=True).json()["code"] == 200
    assert api.records()[0]["duration_seconds"] == expected_seconds
    assert api.query("SELECT progress FROM app_task_records") == [(expected_seconds,)]


def test_simulated_price_truncates_and_only_regular_users_pay(playback_api):
    api = playback_api
    assert api.client.post('/api/call/prepare', headers={'user-id': '43'},
                           json={'peer_id': 42, 'call_type': 0}).status_code == 400
    api.query('UPDATE app_users SET call_price = 600.99 WHERE user_id = 43')
    api.query('UPDATE app_users SET call_card_num = 0 WHERE user_id = 42')
    call_id = api.prepare()
    assert api.post('start', call_id=call_id).json()['code'] == 200
    assert api.wallet()[0] == 900
    assert api.query('SELECT balance FROM app_users WHERE user_id = 43') == [(600,)]
    assert api.query('SELECT amount FROM app_transactions ORDER BY id') == [(-600,), (600,)]


def test_legacy_direct_refund_reverses_original_income(playback_api):
    api = playback_api
    api.query('UPDATE app_users SET call_card_num = 0 WHERE user_id = 42')
    created = api.post('create', call_type=0, peer_id=43).json()['data']
    assert api.wallet()[0] == 900
    api.query('UPDATE app_users SET call_price = 1200 WHERE user_id = 43')
    api.post('start', call_id=created['call_id'])
    assert api.post('end', call_id=created['call_id'], user_hangup=False).json()['code'] == 200
    assert api.wallet()[0] == 1500
    assert api.query('SELECT balance FROM app_users WHERE user_id = 43') == [(0,)]
    assert api.query('SELECT amount FROM app_transactions ORDER BY id') == [(-600,), (600,), (600,), (-600,)]


@pytest.mark.parametrize('call_type,first_seconds', [(0, 60), (2, 20)])
def test_legacy_renew_checks_window_and_locks_original_quote(playback_api, call_type, first_seconds):
    api = playback_api
    created = api.post('create', call_type=call_type, peer_id=43).json()['data']
    call_id = created['call_id']
    assert created['used_card']
    assert api.post('renew', call_id=call_id).json() == {'code': 200, 'data': {}}
    assert api.wallet()[0] == 1500
    assert api.post('start', call_id=call_id).json()['code'] == 200
    api.query('UPDATE app_users SET call_price = 1200 WHERE user_id = 43')
    api.advance(first_seconds - 1)
    assert api.post('start', call_id=call_id).json()['code'] == 200
    assert api.post('renew', call_id=call_id).json()['code'] == 200
    assert api.wallet()[0] == 1500
    api.advance(1)
    for _ in range(3):
        assert api.post('renew', call_id=call_id).json() == {'code': 200, 'data': {}}
    assert api.wallet()[0] == 900
    api.advance(59)
    assert api.post('renew', call_id=call_id).json()['code'] == 200
    assert api.wallet()[0] == 900
    api.advance(1)
    assert api.post('renew', call_id=call_id).json()['code'] == 200
    assert api.wallet()[0] == 300
    assert api.query('SELECT balance FROM app_users WHERE user_id = 43') == [(1800 if call_type == 0 else 1200,)]


def test_playback_keeps_url_contract_for_managed_and_external_media(playback_api, monkeypatch):
    from app import config

    api = playback_api
    monkeypatch.setattr(config, 'MEDIA_PLAYBACK_BASE_URL', 'https://new.example.test')
    monkeypatch.setattr(config, 'MEDIA_LEGACY_BASE_URLS', ('https://old.example.test',))

    def prepare(expected_url, stored_key, stored_url):
        result = api.post('prepare', call_type=0, peer_id=43).json()['data']
        assert (result['url'], result['media_id']) == (expected_url, 1)
        assert api.query('SELECT object_key, url, media_id FROM app_calls ORDER BY id DESC LIMIT 1') == [
            (stored_key, stored_url, 1)
        ]

    prepare('https://example.test/call.mp4', None, 'https://example.test/call.mp4')
    api.query("UPDATE app_medias SET url='https://old.example.test/anchors/test%20video.mp4'")
    prepare('https://new.example.test/anchors/test%20video.mp4', 'anchors/test video.mp4', '')
    api.query("UPDATE app_medias SET object_key='anchors/test video.mp4', url=''")
    monkeypatch.setattr(config, 'MEDIA_PLAYBACK_BASE_URL', 'https://next.example.test/playback/')
    prepare('https://next.example.test/playback/anchors/test%20video.mp4', 'anchors/test video.mp4', '')
    legacy = api.post('create', call_type=0, peer_id=43).json()['data']
    assert (legacy['url'], legacy['media_id']) == ('https://next.example.test/playback/anchors/test%20video.mp4', 1)


@pytest.fixture
def private_pilot(playback_api, monkeypatch):
    from app import config, private_playback

    private_playback._signing_client.cache_clear()
    monkeypatch.setattr(config, 'R2_ENDPOINT', 'https://example.r2.cloudflarestorage.com')
    monkeypatch.setattr(config, 'R2_BUCKET_NAME', 'public-assets')
    monkeypatch.setattr(config, 'MEDIA_LEGACY_BASE_URLS', ('https://example.test',))
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_OBJECT_KEYS', frozenset({'call.mp4'}))
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_LIVE_PREVIEW_MEDIA_IDS', frozenset())
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_R2_BUCKET', 'private-videos')
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_R2_ACCESS_KEY', 'test-playback-access-key')
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_R2_SECRET_KEY', 'test-playback-secret-key')
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_TTL_SECONDS', '900')
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_LONG_OBJECT_KEYS', frozenset())
    yield playback_api
    private_playback._signing_client.cache_clear()


def test_private_playback_signs_only_the_call_response_and_does_not_persist_it(private_pilot):
    from urllib.parse import parse_qs, urlsplit
    from app.models import Call, Media

    api = private_pilot
    response = api.post('prepare', call_type=0, peer_id=43)
    data = response.json()['data']
    url = urlsplit(data['url'])
    assert (url.scheme, url.hostname, url.path) == (
        'https', 'example.r2.cloudflarestorage.com', '/private-videos/call.mp4',
    )
    query = parse_qs(url.query)
    assert query['X-Amz-Algorithm'] == ['AWS4-HMAC-SHA256']
    assert query['X-Amz-Expires'] == ['900']
    assert query['X-Amz-SignedHeaders'] == ['host']  # Android may make arbitrary Range requests.
    assert len(query['X-Amz-Signature'][0]) == 64
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert data['media_id'] == 1 and data['billing_pending'] is True
    assert api.ledger() == []
    assert api.query('SELECT url, object_key FROM app_calls') == [('', 'call.mp4')]
    assert Call(object_key='call.mp4').to_dict()['url'] == ''
    assert Media(url='https://example.test/call.mp4').to_dict()['url'] == ''
    assert Media(object_key='call.mp4', is_video=True, video_type=1).to_dict()['url'] == ''
    assert api.post('start', call_id=data['call_id']).json()['code'] == 200
    assert 'X-Amz-Signature' not in str(api.records())


def test_only_configured_long_recordings_get_a_two_hour_signature(private_pilot, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from app import config
    from app.private_playback import sign_private_playback_url, validate_private_playback_settings

    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_OBJECT_KEYS', frozenset({'call.mp4', 'long.mp4'}))
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_LONG_OBJECT_KEYS', frozenset({'long.mp4'}))
    for key, ttl in [('call.mp4', '900'), ('long.mp4', '7200')]:
        signature = sign_private_playback_url(key)
        assert parse_qs(urlsplit(signature).query)['X-Amz-Expires'] == [ttl]

    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_LONG_OBJECT_KEYS', frozenset({'unknown.mp4'}))
    with pytest.raises(ValueError, match='Long playback keys must be enabled'):
        validate_private_playback_settings()


def test_private_call_cannot_be_minted_through_live_preview_or_without_wallet_eligibility(private_pilot):
    api = private_pilot
    assert api.post('create', call_type=3, peer_id=43).status_code == 400
    # A live preview row created before the pilot must not bypass the new filter.
    api.query("INSERT INTO app_calls (user_id, anchor_id, call_type, url, media_id, created_time) "
              "VALUES (42, 43, 3, 'https://example.test/call.mp4', 1, CURRENT_TIMESTAMP)")
    assert api.post('create', call_type=3, peer_id=43).status_code == 400
    api.query('UPDATE app_users SET balance=0, call_card_num=0, match_card_num=0 WHERE user_id=42')
    assert api.post('prepare', call_type=0, peer_id=43).json()['code'] == 2001
    assert api.post('create', call_type=0, peer_id=43).json()['code'] == 2001
    assert api.post('prepare', call_type=2, peer_id=43).json()['code'] == 2001
    assert api.ledger() == []


def test_explicit_private_call_clip_still_works_in_legacy_live_preview(private_pilot, monkeypatch):
    from app import config

    api = private_pilot
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_LIVE_PREVIEW_MEDIA_IDS', frozenset({1}))
    api.query('UPDATE app_users SET balance=0, call_card_num=0 WHERE user_id=42')
    response = api.post('create', call_type=3, peer_id=43)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    live = response.json()['data']
    assert live['media_id'] == 1 and live['free_seconds'] == 30
    assert 'X-Amz-Signature=' in live['url']
    again = api.post('create', call_type=3, peer_id=43).json()['data']
    assert again['call_id'] == live['call_id'] and 'X-Amz-Signature=' in again['url']
    assert api.query('SELECT url, object_key, media_id FROM app_calls') == [('', 'call.mp4', 1)]
    assert api.post('prepare', call_type=0, peer_id=43).json()['code'] == 2001
    assert api.ledger() == []

    denied = api.client.post('/api/call/create', headers={'user-id': '43'}, json={'call_type': 3, 'peer_id': 43})
    assert denied.status_code in (400, 403)
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_LIVE_PREVIEW_MEDIA_IDS', frozenset())
    assert api.post('create', call_type=3, peer_id=43).status_code == 400


def test_private_live_clip_is_signed_for_an_active_preview_but_not_for_an_ended_one(private_pilot):
    api = private_pilot
    api.query('UPDATE app_medias SET video_type=2 WHERE id=1')
    response = api.post('create', call_type=3, peer_id=43)
    live = response.json()['data']
    assert 'X-Amz-Signature=' in live['url']
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert api.post('create', call_type=3, peer_id=43).json()['data']['call_id'] == live['call_id']
    api.query('UPDATE app_calls SET is_ended=TRUE')
    assert api.post('create', call_type=3, peer_id=43).json()['data']['url'] == ''
    denied = api.client.post('/api/call/create', headers={'user-id': '43'}, json={'call_type': 3, 'peer_id': 43})
    assert denied.status_code in (400, 403)


def test_private_playback_configuration_failure_never_falls_back_or_charges(private_pilot, monkeypatch):
    from app import config

    api = private_pilot
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_R2_BUCKET', config.R2_BUCKET_NAME)
    for action, call_type in (('prepare', 0), ('create', 0), ('create', 2)):
        response = api.post(action, call_type=call_type, peer_id=43)
        assert response.status_code == 503
        assert 'example.test' not in response.text
    assert api.wallet() == (1500, 1, 1)
    assert api.query('SELECT id FROM app_calls') == []
    assert api.ledger() == []


def test_new_private_clip_uses_database_marker_without_legacy_allowlist(private_pilot, monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from app import config
    from app.models import Call, Media
    from app.private_playback import sign_private_playback_url

    api = private_pilot
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_OBJECT_KEYS', frozenset())
    key = 'uploads/new.mp4'
    api.query('UPDATE app_medias SET url = ?, object_key = ?, private_storage = TRUE WHERE id=1', '', key)
    with pytest.raises(ValueError):
        sign_private_playback_url(key)

    def assert_private(response):
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        data = response.json()['data']
        signed = urlsplit(data['url'])
        assert signed.path == f'/private-videos/{key}'
        assert parse_qs(signed.query)['X-Amz-Expires'] == ['900']
        assert 'X-Amz-Signature' in signed.query
        return data

    assert_private(api.post('prepare', call_type=0, peer_id=43))
    live = assert_private(api.post('create', call_type=3, peer_id=43))
    assert assert_private(api.post('create', call_type=3, peer_id=43))['call_id'] == live['call_id']
    assert_private(api.post('create', call_type=0, peer_id=43))
    assert api.query('SELECT url, object_key, private_storage FROM app_calls') == [('', key, 1)] * 3
    assert Media(url='https://example.test/fallback.mp4', object_key=key, private_storage=True).to_dict()['url'] == ''
    assert Call(object_key=key, private_storage=True).to_dict()['url'] == ''
    assert 'X-Amz-Signature' not in str(api.records())

    api.query('UPDATE app_medias SET object_key = ? WHERE id=1', 'uploads/replacement.mp4')
    newer = api.post('create', call_type=3, peer_id=43).json()['data']
    assert newer['call_id'] != live['call_id']
    assert urlsplit(newer['url']).path == '/private-videos/uploads/replacement.mp4'


def test_ai_anchors_offline_blocks_new_calls_without_charging_or_ending_paid_calls(playback_api):
    from app.call_fees import CALL_TYPE_AIB, CALL_TYPE_CALL, CALL_TYPE_MATCH

    api = playback_api
    active = api.prepare()
    assert api.post('start', call_id=active).json()['code'] == 200
    pending = api.prepare()
    api.query('''INSERT INTO ai_settings (
        id, anchors_online, auto_reply_enabled, greetings_enabled, greeting_first_min_seconds,
        greeting_first_max_seconds, greeting_initial_min_seconds, greeting_initial_max_seconds,
        greeting_growth, greeting_max_interval_seconds, greeting_daily_limit
    ) VALUES (1, 0, 1, 1, 8, 15, 60, 120, 2, 600, 20)''')

    wallet = api.wallet()
    for call_type in (CALL_TYPE_CALL, CALL_TYPE_AIB, CALL_TYPE_MATCH):
        for action in ('prepare', 'create'):
            assert api.post(action, call_type=call_type, peer_id=43).status_code in (400, 409)
    assert api.post('start', call_id=pending).status_code == 409
    assert api.wallet() == wallet
    assert api.post('start', call_id=active).json()['code'] == 200
    assert api.post('end', call_id=active, user_hangup=False).json()['code'] == 200
