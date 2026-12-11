from contextlib import asynccontextmanager
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Depends, FastAPI, Header
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def album_api(tmp_path, monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    for var in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{var}', 'test')

    from app import config, database, profile_album
    from app.models import Media, User
    from app.routers import users

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "album.db"}')
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(config, 'R2_PUBLIC_DOMAIN', 'https://public.example')
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_R2_BUCKET', 'private-bucket')
    monkeypatch.setattr(users, 'get_user_online_statuses', AsyncMock(return_value={10: 1}))
    signed = []
    uploaded = []

    def sign(key, *, private_storage):
        assert private_storage
        signed.append(key)
        return f'https://private.example/{key}?X-Amz-Signature=test'

    def store(file, bucket, key, *, ExtraArgs):
        uploaded.append((file.read(), bucket, key, ExtraArgs['ContentType']))

    storage = SimpleNamespace(upload_fileobj=store)
    monkeypatch.setattr(profile_album, '_album_writer', lambda: storage)
    monkeypatch.setattr(profile_album, 'get_r2_client', lambda: SimpleNamespace(
        r2_client=storage, bucket_name='public-bucket',
    ))
    monkeypatch.setattr(profile_album, 'sign_private_playback_url', sign)

    @asynccontextmanager
    async def lifespan(_):
        async with engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
        async with sessions.begin() as db:
            db.add_all([
                User(user_id=10, is_anchor=True, vip_expire_time=int(time()) + 3600),
                User(user_id=20), User(user_id=30, vip_expire_time=int(time()) + 3600),
                Media(id=1, user_id=10, url='https://public.example/photo.jpg'),
                Media(id=2, user_id=10, is_vip=True, is_video=True, video_type=0,
                      url='https://public.example/legacy.mp4', cover='https://public.example/legacy.jpg'),
                Media(id=3, user_id=10, is_video=True, video_type=1, url='https://public.example/call.mp4'),
                Media(id=4, user_id=20, url='https://public.example/another-user.jpg'),
                Media(id=5, user_id=10, is_video=True, video_type=2, url='https://public.example/live.mp4'),
            ])
        yield
        await engine.dispose()

    async def viewer(user_id: int = Header(10), db=Depends(database.get_db_readonly, scope='function')):
        return await db.scalar(select(User).where(User.user_id == user_id))

    app = FastAPI(lifespan=lifespan)
    app.include_router(users.router)
    app.dependency_overrides[users.current_user] = viewer
    app.dependency_overrides[users.current_user_readonly] = viewer
    with TestClient(app) as client:
        yield client, uploaded, signed


def media_ids(items):
    return [item['id'] for item in items]


def test_album_is_owner_only_and_order_is_persisted_in_detail(album_api):
    client, _, _ = album_api
    assert media_ids(client.get('/api/user/album').json()['data']) == [1, 2]
    assert media_ids(client.get('/api/user/album', headers={'user-id': '20'}).json()['data']) == [4]
    for invalid in ([2, 4], [1, 3], [2, 2], [1]):
        assert client.put('/api/user/album/order', json={'media_ids': invalid}).status_code == 409
    assert client.put('/api/user/album/order', json={'media_ids': [2, 1]}).status_code == 200
    assert media_ids(client.get('/api/user/album').json()['data']) == [2, 1]
    detail = client.get('/api/user/getUserDetail?user_id=10', headers={'user-id': '20'}).json()['data']
    assert media_ids(detail['media_list']) == [2, 1]
    locked = detail['media_list'][0]
    assert locked['is_vip'] and locked['url'] == locked['cover'] == ''


def test_album_delete_is_owner_only_and_removes_media_from_details(album_api):
    client, _, _ = album_api
    album = '/api/user/album'
    other_user = {'user-id': '20'}
    assert client.put(f'{album}/order', json={'media_ids': [2, 1]}).status_code == 200
    assert client.delete(f'{album}/2', headers=other_user).status_code == 404
    for excluded_id in (3, 4, 5, 999):
        assert client.delete(f'{album}/{excluded_id}').status_code == 404
    assert media_ids(client.get(album).json()['data']) == [2, 1]

    assert client.delete(f'{album}/2').json()['code'] == 200
    assert client.delete(f'{album}/2').status_code == 404
    assert media_ids(client.get(album).json()['data']) == [1]
    assert media_ids(client.get(album, headers=other_user).json()['data']) == [4]
    detail_url = '/api/user/getUserDetail?user_id=10'
    for detail in (client.get(detail_url, headers=other_user),
                   client.get(f'{detail_url}&preview=true')):
        assert media_ids(detail.json()['data']['media_list']) == [1]
    assert client.put(f'{album}/order', json={'media_ids': [2, 1]}).status_code == 409
    assert client.put(f'{album}/order', json={'media_ids': [1]}).status_code == 200


def test_upload_private_media_and_preview_visitor_permissions(album_api):
    client, uploaded, signed = album_api
    movie = b'\x00\x00\x00\x18ftypmp42' + bytes(32)
    result = client.post('/api/user/album?is_video=true&is_vip=true',
                         files={'file': ('video.mp4', movie, 'video/mp4')})
    assert result.status_code == 200, result.text
    assert result.headers['Cache-Control'] == 'private, no-store'
    data = result.json()['data']
    assert data['user_id'] == 10 and data['is_vip'] and data['is_video']
    key = uploaded[0][2]
    assert key.startswith('profile-album/10/')
    assert uploaded == [(movie, 'private-bucket', key, 'video/mp4')]
    assert signed == [key]
    signed.clear()

    url = '/api/user/getUserDetail?user_id=10'
    assert client.get(url + '&preview=true', headers={'user-id': '30'}).status_code == 403
    for response in (client.get(url + '&preview=true'), client.get(url, headers={'user-id': '20'})):
        locked = response.json()['data']['media_list'][-1]
        assert locked['id'] == data['id'] and locked['url'] == locked['cover'] == ''
    assert signed == []
    vip_detail = client.get(url, headers={'user-id': '30'}).json()['data']['media_list']
    assert vip_detail[-1]['url'] == data['url']
    # An owner who isn't a VIP can still view their own private album.
    jpg = b'\xff\xd8\xff' + bytes(32)
    own = client.post('/api/user/album?is_video=false&is_vip=true', headers={'user-id': '20'},
                      files={'file': ('photo.jpg', jpg, 'image/jpeg')}).json()['data']
    assert client.get('/api/user/album', headers={'user-id': '20'}).json()['data'][-1]['url'] == own['url']


def test_public_upload_uses_public_bucket_and_rejects_invalid_types(album_api):
    client, uploaded, _ = album_api
    url = '/api/user/album?is_video=false&is_vip=false'
    assert client.post(url, files={'file': ('fake.jpg', b'not a photo', 'image/jpeg')}).status_code == 415
    assert client.post(url, files={'file': ('empty.jpg', b'', 'image/jpeg')}).status_code == 413
    assert uploaded == []
    jpeg = b'\xff\xd8\xff' + bytes(32)
    response = client.post(url, files={'file': ('photo.jpg', jpeg, 'image/jpeg')})
    assert response.status_code == 200, response.text
    assert uploaded[0][1] == 'public-bucket'
    album = client.get('/api/user/getUserDetail?user_id=10', headers={'user-id': '20'}).json()['data']['media_list']
    assert album[-1]['url'] == f'https://public.example/{uploaded[0][2]}'
