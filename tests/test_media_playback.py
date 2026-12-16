import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine


@pytest.fixture
def playback(monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    for value in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{value}', 'test')

    from app import config, media_playback

    monkeypatch.setattr(config, 'MEDIA_PLAYBACK_BASE_URL', 'https://new.example.test/videos/')
    monkeypatch.setattr(config, 'R2_PUBLIC_DOMAIN', 'https://uploads.example.test')
    monkeypatch.setattr(config, 'MEDIA_LEGACY_BASE_URLS', ('https://old.example.test/r2',))
    # Tests that exercise the private backfill supply their own object keys.
    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_OBJECT_KEYS', frozenset())
    return media_playback


def test_player_url_resolves_only_known_origins_and_prefixes(playback):
    url = 'https://OLD.example.test:443/r2/主播/a%20b%2523.mp4'
    assert playback.managed_object_key(url) == '主播/a b%23.mp4'
    assert playback.playback_url(None, url, allow_legacy_rewrite=True) == (
        'https://new.example.test/videos/%E4%B8%BB%E6%92%AD/a%20b%2523.mp4'
    )
    assert playback.playback_url(None, url, allow_legacy_rewrite=False) == url
    assert playback.managed_object_key('https://uploads.example.test/path/video.mp4') == 'path/video.mp4'
    for other in (
        'https://old.example.test.evil.test/r2/call.mp4',
        'https://old.example.test:444/r2/call.mp4',
        'https://old.example.test/r2-other/call.mp4',
        'https://old.example.test/r2/call.mp4?X-Amz-Signature=keep',
        'https://old.example.test/r2/call.mp4#t=1',
        'https://old.example.test/r2/%2e%2e/call.mp4',
        'https://user@old.example.test/r2/call.mp4',
    ):
        assert playback.managed_object_key(other) is None
        assert playback.playback_url(None, other, allow_legacy_rewrite=True) == other


def test_additive_upgrade_is_idempotent_and_keeps_legacy_urls(playback):
    from app.database import _upgrade_media_playback
    from app.models.call import Call

    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE app_medias (id INTEGER PRIMARY KEY, url VARCHAR)'))
        db.execute(text('CREATE TABLE app_calls (id INTEGER PRIMARY KEY, url VARCHAR)'))
        db.execute(text("INSERT INTO app_medias VALUES (1, 'https://old.example.test/r2/video.mp4')"))
        db.execute(text("INSERT INTO app_calls VALUES (1, 'https://old.example.test/r2/video.mp4')"))
        _upgrade_media_playback(db)
        _upgrade_media_playback(db)
        assert db.execute(text('SELECT url, object_key FROM app_medias')).one() == (
            'https://old.example.test/r2/video.mp4', None
        )
        url, key, media_id = db.execute(text('SELECT url, object_key, media_id FROM app_calls')).one()
        assert Call(url=url, object_key=key, media_id=media_id).to_dict()['url'] == (
            'https://new.example.test/videos/video.mp4'
        )


def test_upgrade_marks_only_migrated_simulated_media(playback, monkeypatch):
    from app import config
    from app.database import _upgrade_media_playback

    monkeypatch.setattr(config, 'PRIVATE_PLAYBACK_OBJECT_KEYS', frozenset({'uploads/migrated.mp4'}))
    with create_engine('sqlite://').begin() as db:
        db.execute(text('CREATE TABLE app_medias (id INTEGER PRIMARY KEY, object_key VARCHAR, is_video BOOLEAN, video_type INTEGER, url VARCHAR)'))
        db.execute(text('CREATE TABLE app_calls (id INTEGER PRIMARY KEY)'))
        db.execute(text("INSERT INTO app_medias VALUES (1, 'uploads/migrated.mp4', TRUE, 1, NULL), "
                        "(2, 'uploads/migrated.mp4', TRUE, 0, NULL), (3, 'uploads/public.mp4', TRUE, 2, NULL), "
                        "(4, NULL, TRUE, 2, 'https://old.example.test/r2/uploads/migrated.mp4'), "
                        "(5, NULL, TRUE, 2, 'https://other.example.test/r2/uploads/migrated.mp4')"))
        _upgrade_media_playback(db)
        _upgrade_media_playback(db)
        assert db.execute(text('SELECT private_storage FROM app_medias ORDER BY id')).scalars().all() == [1, 0, 0, 1, 0]
        assert db.execute(text('SELECT object_key, url FROM app_medias WHERE id = 4')).one() == ('uploads/migrated.mp4', '')


@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.anyio
async def test_backfill_dry_run_then_converts_only_managed_call_and_live_videos(playback, anyio_backend):
    from app.models.media import Media
    from scripts.backfill_media_object_keys import backfill

    engine = create_async_engine('sqlite+aiosqlite://')
    old = 'https://old.example.test/r2/video.mp4'
    third_party = 'https://external.example.test/video.mp4'
    try:
        async with engine.begin() as db:
            await db.run_sync(Media.__table__.create)
            await db.execute(Media.__table__.insert(), [
                dict(id=1, url=old, video_type=1, is_video=True),
                dict(id=2, url=old, video_type=2, is_video=True),
                dict(id=3, url=third_party, video_type=1, is_video=True),
                dict(id=4, url=old, video_type=0, is_video=True),
                dict(id=5, url=old, video_type=1, is_video=False),
            ])
        assert await backfill(engine, batch_size=1) == dict(convertible=2, updated=0, unmatched=1, changed=0)
        async with engine.connect() as db:
            assert (await db.scalar(text('SELECT url FROM app_medias WHERE id = 1'))) == old
        assert await backfill(engine, apply=True, batch_size=1) == dict(convertible=2, updated=2, unmatched=1, changed=0)
        assert await backfill(engine, apply=True) == dict(convertible=0, updated=0, unmatched=1, changed=0)
        async with engine.connect() as db:
            assert (await db.execute(text('SELECT url, object_key FROM app_medias ORDER BY id'))).all() == [
                ('', 'video.mp4'), ('', 'video.mp4'), (third_party, None), (old, None), (old, None),
            ]
    finally:
        await engine.dispose()


def test_public_asset_responses_rebase_legacy_images_without_changing_rows(playback, monkeypatch):
    import json
    from app.models.gift import Gift
    from app.models.media import Media
    from app.models.message import ChatMessage
    from app.models.user import User
    from app.routers import auth

    old = 'https://old.example.test/r2'
    public = 'https://uploads.example.test'
    avatar = f'{old}/users/a%20b.jpg'
    cover = f'{old}/uploads/cover.webp'
    external = 'https://google.example.test/avatar.jpg?token=keep'
    signed = f'{old}/uploads/cover.webp?X-Amz-Signature=keep'
    user = User(user_id=1, avatar=avatar)
    media = Media(url=f'{old}/uploads/photo.webp', cover=cover, is_video=False, video_type=0)
    assert user.to_dict()['avatar'] == f'{public}/users/a%20b.jpg'
    assert user.avatar == avatar
    assert User(avatar=None).to_dict()['avatar'] is None
    assert Media(url=external).to_dict()['url'] == external
    assert media.to_dict()['url'] == f'{public}/uploads/photo.webp'
    assert media.to_dict()['cover'] == f'{public}/uploads/cover.webp'
    assert media.cover == cover
    assert media.url == f'{old}/uploads/photo.webp'
    assert Gift(gift_icon=cover, gift_animation=signed).to_dict()['gift_icon'] == f'{public}/uploads/cover.webp'
    assert playback.public_asset_url(signed) == signed
    assert playback.public_asset_url('https://old.example.test.evil.test/r2/image.webp') == (
        'https://old.example.test.evil.test/r2/image.webp'
    )

    content = json.dumps({'media_url': avatar, 'media_cover': signed, 'note': avatar})
    message = ChatMessage(msg_type='image', content=content)
    assert message.to_dict()['content'] == {
        'media_url': f'{public}/users/a%20b.jpg', 'media_cover': signed, 'note': avatar,
    }
    assert message.content == content
    assert ChatMessage(msg_type='text', content=avatar).to_dict()['content'] == avatar
    monkeypatch.setattr(auth.random, 'choice', lambda values: values[0])
    assert auth._random_male_avatar() == f'{public}/defaults/avatars/1_m.jpg'
