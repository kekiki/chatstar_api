from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def profile_api(tmp_path, monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    for var in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{var}', 'test')

    from app import database
    from app.models import User
    from app.routers import users

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "profiles.db"}')
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, 'AsyncSessionLocal', sessions)

    async def statuses(db, users, **kwargs):
        return {user.user_id: 1 for user in users}

    monkeypatch.setattr(users, 'get_user_online_statuses', statuses)

    @asynccontextmanager
    async def lifespan(_):
        async with engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
        async with sessions.begin() as db:
            db.add_all([
                User(user_id=10, tags=' Travel , ,Music'),
                User(user_id=20, is_anchor=True, is_real=True, call_price=3600),
            ])
        yield
        await engine.dispose()

    async def owner(user_id: int = Header(10), db=Depends(database.get_db, scope='function')):
        return await db.scalar(select(User).where(User.user_id == user_id))

    app = FastAPI(lifespan=lifespan)
    app.include_router(users.router)
    app.dependency_overrides[users.current_user] = owner
    app.dependency_overrides[users.current_user_readonly] = owner
    with TestClient(app) as client:
        yield client


_UPDATE = '/api/user/updateInfo'


def test_legacy_profile_update_leaves_tags_untouched(profile_api):
    client = profile_api
    response = client.post(_UPDATE, json={'nickname': 'New name', 'gender': 2})
    assert response.status_code == 200
    data = client.get('/api/user/info').json()['data']
    assert data['nickname'] == 'New name' and data['gender'] == 2
    assert data['tags'] == ' Travel , ,Music'


def test_editing_tags_preserves_order_and_updates_public_profile(profile_api):
    client = profile_api
    added = client.post(_UPDATE, json={'add_tag': '  摄影  '})
    assert added.json()['data']['tags'] == 'Travel,Music,摄影'
    removed = client.post(_UPDATE, json={'remove_tag': 'Music'})
    assert removed.json()['data']['tags'] == 'Travel,摄影'
    assert client.get('/api/user/info').json()['data']['tags'] == 'Travel,摄影'
    detail = client.get('/api/user/getUserDetail?user_id=10', headers={'user-id': '20'})
    assert detail.json()['data']['tags'] == 'Travel,摄影'

    # The authenticated owner, not a user-supplied ID, determines the target.
    edit_other = client.post(_UPDATE, headers={'user-id': '20'},
                             json={'user_id': 10, 'add_tag': 'Coffee'})
    assert edit_other.json()['data']['tags'] == 'Coffee'
    assert client.get('/api/user/info').json()['data']['tags'] == 'Travel,摄影'
    for tag in ('Travel', '摄影'):
        assert client.post(_UPDATE, json={'remove_tag': tag}).status_code == 200
    assert client.get('/api/user/info').json()['data']['tags'] == ''


def test_invalid_and_duplicate_tags_are_not_saved(profile_api):
    client = profile_api
    for payload in ({'add_tag': ' '}, {'add_tag': 'a,b'}, {'add_tag': 'a，b'},
                    {'add_tag': 'a\x00b'}, {'add_tag': 'a' * 33},
                    {'add_tag': 'Art', 'remove_tag': 'Music'}):
        assert client.post(_UPDATE, json=payload).status_code == 422
    assert client.post(_UPDATE, json={'add_tag': 'TRAVEL'}).status_code == 409
    assert client.get('/api/user/info').json()['data']['tags'] == ' Travel , ,Music'


def test_tag_limit_allows_deletion_then_addition(profile_api):
    client = profile_api
    for n in range(18):
        assert client.post(_UPDATE, json={'add_tag': f'#{n}'}).status_code == 200
    assert client.post(_UPDATE, json={'add_tag': 'Art'}).status_code == 409
    assert client.post(_UPDATE, json={'remove_tag': 'Travel'}).status_code == 200
    assert client.post(_UPDATE, json={'add_tag': 'Art'}).status_code == 200


def test_only_the_signed_in_anchor_can_set_their_price(profile_api):
    client = profile_api
    caller = {'user-id': '10'}
    anchor = {'user-id': '20'}
    rejected = client.post(_UPDATE, headers=caller,
                           json={'user_id': 20, 'is_anchor': True, 'call_price': 1800})
    assert rejected.status_code == 403
    assert client.get('/api/user/info', headers=anchor).json()['data']['call_price'] == 3600

    updated = client.post(_UPDATE, headers=anchor, json={'user_id': 10, 'call_price': 1800})
    assert updated.json()['data']['call_price'] == 1800
    assert client.get('/api/user/info', headers=caller).json()['data']['call_price'] == 3600
    detail = client.get('/api/user/getUserDetail?user_id=20', headers=caller)
    assert detail.json()['data']['call_price'] == 1800

    # Old clients send no price, so an ordinary profile edit leaves it alone.
    updated = client.post(_UPDATE, headers=anchor, json={'nickname': 'Host'})
    assert updated.json()['data']['call_price'] == 1800


def test_call_price_must_be_a_whole_number_within_the_self_service_range(profile_api):
    client = profile_api
    anchor = {'user-id': '20'}
    for invalid in (-1, 0, 999, 100_001, 1500.5, 1500.0, '1500', True):
        assert client.post(_UPDATE, headers=anchor, json={'call_price': invalid}).status_code == 422
    for valid in (1000, 100_000):
        result = client.post(_UPDATE, headers=anchor, json={'call_price': valid})
        assert result.json()['data']['call_price'] == valid
