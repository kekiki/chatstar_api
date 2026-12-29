from contextlib import asynccontextmanager
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def deletion_api(tmp_path, monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    for var in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{var}', 'test')

    from app import activity, config, database, profile_album, user_uploads
    from app.models import HostApplication, User
    from app.r2_client import R2Client
    from app.routers import users
    from app.security import create_token, get_hash

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "deletion.db"}')
    sessions = async_sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(database, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(activity, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(activity, '_tracked_users', set())
    monkeypatch.setattr(config, 'R2_BUCKET_NAME', 'public-bucket')
    monkeypatch.setattr(config, 'R2_PUBLIC_DOMAIN', 'https://public.example')
    monkeypatch.setattr(config, 'MEDIA_LEGACY_BASE_URLS', ('https://old.example/cdn',))
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_R2_BUCKET', 'private-bucket')
    monkeypatch.setattr(profile_album, 'sign_private_playback_url', lambda key, **_: f'https://private.example/{key}')
    monkeypatch.setattr(users, 'get_user_online_statuses', AsyncMock(return_value={10: 1, 11: 1}))
    clock = SimpleNamespace(now=10_000)
    monkeypatch.setattr(users, 'time', lambda: clock.now)
    monkeypatch.setattr(user_uploads, 'time', lambda: clock.now)
    files = set()
    attempts = []
    fail_deletes = set()
    upload_failure = set()

    class Storage:
        def __init__(self, bucket):
            self.bucket = bucket

        def generate_presigned_url(self, *, ClientMethod, Params, ExpiresIn):
            assert ClientMethod == 'put_object' and ExpiresIn == 3600
            assert Params['Bucket'] == self.bucket
            # Stand in for a subsequent client PUT.
            files.add((self.bucket, Params['Key']))
            return f'https://upload.example/{Params["Key"]}'

        def upload_fileobj(self, _, bucket, key, **kwargs):
            assert bucket == self.bucket
            files.add((bucket, key))
            if bucket in upload_failure:
                raise OSError('provider response lost after upload')

        def delete_object(self, *, Bucket, Key):
            assert Bucket == self.bucket
            attempts.append((Bucket, Key))
            if (Bucket, Key) in fail_deletes:
                raise OSError('storage unavailable')
            files.discard((Bucket, Key))

    public = object.__new__(R2Client)
    public.bucket_name, public.r2_client = 'public-bucket', Storage('public-bucket')
    for module in (users, profile_album, user_uploads):
        monkeypatch.setattr(module, 'get_r2_client', lambda: public)
    monkeypatch.setattr(profile_album, '_album_writer', lambda: Storage('private-bucket'))

    @asynccontextmanager
    async def lifespan(_):
        async with engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
        async with sessions.begin() as db:
            db.add_all([
                User(id=1, user_id=10, password=get_hash('test-password'), login_session_id='owner'),
                User(id=2, user_id=11, is_anchor=True, is_real=True, login_session_id='host'),
                User(id=3, user_id=30, login_session_id='peer', follow_count=2, fans_count=2, like_count=1),
                User(id=4, user_id=40, login_session_id='other'),
                HostApplication(account_id=1, user_id=10, host_account_id=2, host_user_id=11, status='active',
                                country='US', languages='en', contact_email='contact@example.test',
                                paypal_email='payout@example.test', updated_at=datetime(2026, 1, 1)),
            ])
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(lifespan=lifespan)
    app.include_router(users.router)

    def headers(uid=10):
        sid = {10: 'owner', 11: 'host', 30: 'peer', 40: 'other'}[uid]
        return {'Authorization': f'Bearer {create_token({"sub": str(uid), "sid": sid})}'}

    with TestClient(app) as client:
        def add(*rows):
            async def insert():
                async with sessions.begin() as db:
                    db.add_all(rows)
            client.portal.call(insert)

        def query(*columns):
            async def fetch():
                async with sessions() as db:
                    return (await db.execute(select(*columns))).all()
            return client.portal.call(fetch)

        def upload_avatar(uid):
            response = client.get('/api/user/uploadUrl?suffix=jpg', headers=headers(uid))
            assert response.status_code == 200, response.text
            assert response.headers['Cache-Control'] == 'private, no-store'
            return response.json()['data']['public_url']

        def upload_album(uid, private):
            return client.post(f'/api/user/album?is_video=false&is_vip={str(private).lower()}', headers=headers(uid),
                               files={'file': ('photo.jpg', b'\xff\xd8\xff' + bytes(32), 'image/jpeg')})

        yield SimpleNamespace(client=client, headers=headers, clock=clock, add=add, query=query, files=files,
                              upload_avatar=upload_avatar, upload_album=upload_album, attempts=attempts,
                              fail_deletes=fail_deletes, upload_failure=upload_failure,
                              run=lambda fn, *args: client.portal.call(fn, *args),
                              process=lambda: client.portal.call(user_uploads.process_upload_deletions))


@pytest.mark.parametrize('entry', ['app_host_session', 'web_password'])
def test_deletion_removes_both_profiles_and_only_cleans_owned_media(deletion_api, entry):
    from app.models import (
        AndroidAcquisition, ChatHistoryRule, ChatMessage, DailyUserActivity, DeviceWelcomeReward, HostApplication, Media,
        Order, Transaction, User, UserBlock, UserFollow, UserLike, UserUpload,
    )

    api = deletion_api
    client = api.client
    old_avatar = api.upload_avatar(10)
    assert client.post('/api/user/updateInfo', headers=api.headers(), json={'avatar': old_avatar}).status_code == 200
    new_avatar = api.upload_avatar(10)
    assert client.post('/api/user/updateInfo', headers=api.headers(), json={'avatar': new_avatar}).status_code == 200
    unrelated_avatar = api.upload_avatar(30)
    # Merely referencing some other user's key must not transfer deletion authority.
    assert client.post('/api/user/updateInfo', headers=api.headers(11), json={'avatar': unrelated_avatar}).status_code == 200

    before_album = api.files.copy()
    photo = api.upload_album(10, False)
    assert photo.status_code == 200, photo.text
    private_photo = api.upload_album(11, True)
    assert private_photo.status_code == 200, private_photo.text
    tracked_albums = api.files - before_album
    assert client.delete(f'/api/user/album/{photo.json()["data"]["id"]}', headers=api.headers()).status_code == 200

    legacy_public_key = f'profile-album/10/{uuid4()}.jpg'
    legacy_private_key = f'profile-album/11/{uuid4()}.mp4'
    other_prefix = f'profile-album/30/{uuid4()}.jpg'
    external_key = f'profile-album/10/{uuid4()}.jpg'
    untracked_shared = 'users/untracked.jpg'
    legacy_owned = {('public-bucket', legacy_public_key), ('private-bucket', legacy_private_key)}
    unowned = {('public-bucket', other_prefix), ('public-bucket', external_key),
               ('public-bucket', untracked_shared), ('public-bucket', 'default/avatar.png')}
    api.files.update(legacy_owned | unowned)
    api.add(
        Media(user_id=10, url=f'https://old.example/cdn/{legacy_public_key}'),
        Media(user_id=11, object_key=legacy_private_key, private_storage=True, is_video=True),
        Media(user_id=10, url=f'https://public.example/{other_prefix}'),
        Media(user_id=10, url=f'https://third-party.example/{external_key}'),
        Media(user_id=11, url=f'https://public.example/{untracked_shared}'),
        Media(user_id=30, url='https://public.example/default/avatar.png'),
        UserFollow(user_id=10, follow_user_id=30), UserFollow(user_id=11, follow_user_id=30),
        UserFollow(user_id=30, follow_user_id=11), UserFollow(user_id=30, follow_user_id=40),
        UserLike(user_id=11, like_user_id=30), UserLike(user_id=30, like_user_id=10),
        UserBlock(user_id=11, block_user_id=30), UserBlock(user_id=30, block_user_id=10),
        UserBlock(user_id=30, block_user_id=40),
        ChatMessage(sender_id=30, receiver_id=11), ChatMessage(sender_id=10, receiver_id=30),
        ChatMessage(sender_id=30, receiver_id=40), AndroidAcquisition(account_id=1, signup_method='guest'),
        ChatHistoryRule(account_id=1, peer_id=30, through_id=1, revision=1, cleared_at=100, keep_conversation=True),
        ChatHistoryRule(account_id=2, peer_id=30, through_id=1, revision=1, cleared_at=100, keep_conversation=False),
        ChatHistoryRule(account_id=3, peer_id=40, through_id=1, revision=1, cleared_at=100, keep_conversation=False),
        Order(user_id=10), Transaction(user_id=10), DeviceWelcomeReward(device_key='device-claim'),
    )

    if entry == 'app_host_session':
        response = client.post('/api/user/deleteAccount', headers=api.headers(11))
    else:
        url = '/api/user/deleteAccountWithAccountPassword'
        assert client.post(url, json={'username': 10, 'password': 'wrong'}).status_code == 401
        response = client.post(url, json={'username': 10, 'password': 'test-password'})
    assert response.status_code == 200, response.text
    assert client.get('/api/user/info', headers=api.headers(10)).status_code == 401
    assert client.get('/api/user/uploadUrl', headers=api.headers(11)).status_code == 401
    assert sorted(api.query(User.user_id)) == [(30,), (40,)]
    assert api.query(Media.user_id) == [(30,)]
    assert api.query(ChatMessage.sender_id, ChatMessage.receiver_id) == [(30, 40)]
    assert api.query(ChatHistoryRule.account_id, ChatHistoryRule.peer_id) == [(3, 40)]
    assert api.query(UserFollow.user_id, UserFollow.follow_user_id) == [(30, 40)]
    assert api.query(UserBlock.user_id, UserBlock.block_user_id) == [(30, 40)]
    assert api.query(UserLike.id) == []
    assert (30, 1, 0, 0) in api.query(User.user_id, User.follow_count, User.fans_count, User.like_count)
    assert api.query(AndroidAcquisition.account_id) == []
    assert api.query(HostApplication.status, HostApplication.contact_email, HostApplication.paypal_email) == [
        ('exiting', None, 'payout@example.test')]
    assert api.query(Order.user_id) == api.query(Transaction.user_id) == [(10,)]
    assert api.query(DeviceWelcomeReward.device_key) == [('device-claim',)]
    from app.activity import record_user_activity
    api.run(record_user_activity, date(2026, 1, 1), 10)
    assert set(api.query(DailyUserActivity.user_id)) <= {(30,), (40,)}

    assert api.attempts == []  # No network cleanup in the account transaction.
    api.process()
    assert set(api.attempts) == tracked_albums | legacy_owned
    assert any(owner_id is None for (owner_id,) in api.query(UserUpload.owner_account_id))
    api.clock.now += 3600 + 900
    api.process()
    assert api.files == unowned | {('public-bucket', unrelated_avatar.removeprefix('https://public.example/'))}
    assert api.query(UserUpload.owner_account_id) == [(3,)]


def test_incomplete_upload_and_failed_storage_delete_can_be_retried(deletion_api):
    from app.models import Media, UserUpload

    api = deletion_api
    api.upload_failure.add('private-bucket')
    assert api.upload_album(11, True).status_code == 503
    assert api.query(Media.id) == []
    assert len(api.files) == 1
    item = next(iter(api.files))
    api.fail_deletes.add(item)

    assert api.client.post('/api/user/deleteAccount', headers=api.headers()).status_code == 200
    api.process()
    assert api.attempts == [item]
    assert api.query(UserUpload.owner_account_id, UserUpload.attempts, UserUpload.delete_after) == [
        (None, 1, api.clock.now + 60),
    ]
    api.process()
    assert api.attempts == [item]
    api.clock.now += 60
    api.fail_deletes.clear()
    api.process()
    assert api.attempts == [item, item]
    assert not api.files
    assert api.query(UserUpload.owner_account_id) == []


def test_failed_account_transaction_keeps_ownership_and_media(deletion_api, monkeypatch):
    from app import account_deletion
    from app.models import Media, User, UserUpload

    api = deletion_api
    assert api.upload_album(10, False).status_code == 200
    queue = account_deletion.queue_account_uploads

    async def fail_after_queue(*args):
        await queue(*args)
        raise HTTPException(503, 'test rollback')

    monkeypatch.setattr(account_deletion, 'queue_account_uploads', fail_after_queue)
    assert api.client.post('/api/user/deleteAccount', headers=api.headers()).status_code == 503
    api.process()
    assert api.attempts == []
    assert api.query(UserUpload.owner_account_id) == [(1,)]
    assert api.query(Media.user_id) == [(10,)]
    assert (10,) in api.query(User.user_id)
