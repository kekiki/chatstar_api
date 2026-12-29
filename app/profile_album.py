"""Profile album selection, authorization and storage shared by user routes."""

import logging
import re
from functools import lru_cache
from uuid import uuid4

import boto3
from botocore.config import Config
from fastapi import HTTPException
from sqlalchemy import case, or_, select
from starlette.concurrency import run_in_threadpool

from app import config
from app.media_playback import managed_object_key, r2_public_url
from app.models import Media, User, UserUpload
from app.private_playback import sign_private_playback_url, validate_private_playback_settings
from app.r2_client import get_r2_client
from app.security.android_restore import begin_auth_write
from app.user_uploads import remember_legacy_upload

logger = logging.getLogger(__name__)
PHOTO_LIMIT = 10 * 1024 * 1024
VIDEO_LIMIT = 50 * 1024 * 1024
ALBUM_UPLOAD_LIMIT = VIDEO_LIMIT + 16 * 1024  # file plus multipart metadata


def album_filter():
    # Preserve old photo rows regardless of video_type; only ordinary videos belong here.
    return or_(Media.is_video.is_not(True), Media.video_type == 0)


def album_order():
    return (case((Media.album_position.is_(None), 1), else_=0), Media.album_position, Media.id)


async def album_items(db, user_id):
    return (await db.scalars(select(Media).where(
        Media.user_id == user_id, album_filter(),
    ).order_by(*album_order()))).all()


async def reorder_album(db, user_id, ordered_ids):
    # Serialize simultaneous reorders/uploads for this owner, not for other accounts.
    await db.execute(select(User.user_id).where(User.user_id == user_id).with_for_update())
    items = {item.id: item for item in await album_items(db, user_id)}
    if len(ordered_ids) != len(items) or set(ordered_ids) != items.keys():
        raise HTTPException(status_code=409, detail='The album has changed; reload and try again')
    for position, media_id in enumerate(ordered_ids):
        items[media_id].album_position = position
    return list(items[media_id] for media_id in ordered_ids)


def album_media_dict(media: Media, *, can_view_vip: bool):
    data = media.to_dict()
    if media.is_vip and not can_view_vip:
        return data | {'url': '', 'cover': ''}
    if media.private_storage and media.protected_object_key:
        try:
            data['url'] = sign_private_playback_url(media.protected_object_key, private_storage=True)
        except HTTPException:
            # One temporarily unavailable asset must not hide the entire profile.
            data['url'] = ''
    return data


def album_file_type(header: bytes, is_video: bool):
    """Accept JPEG and ISO BMFF movies; derive the stored MIME type from the bytes."""
    if not is_video and header.startswith(b'\xff\xd8\xff'):
        return 'jpg', 'image/jpeg'
    if is_video and len(header) >= 12 and header[4:8] == b'ftyp':
        brand = header[8:12]
        if brand == b'qt  ':
            return 'mov', 'video/quicktime'
        if brand in {b'isom', b'iso2', b'iso4', b'iso5', b'iso6', b'mp41', b'mp42', b'avc1', b'M4V ', b'MSNV'}:
            return 'mp4', 'video/mp4'
    raise HTTPException(status_code=415, detail='Unsupported profile album file format')


@lru_cache(maxsize=1)
def _album_writer():
    if not config.PROFILE_ALBUM_R2_ACCESS_KEY or not config.PROFILE_ALBUM_R2_SECRET_KEY:
        raise ValueError('Profile album writer credentials are missing')
    validate_private_playback_settings(require_credentials=True)
    return boto3.client(
        's3', endpoint_url=config.R2_ENDPOINT, region_name='auto',
        aws_access_key_id=config.PROFILE_ALBUM_R2_ACCESS_KEY,
        aws_secret_access_key=config.PROFILE_ALBUM_R2_SECRET_KEY,
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                      request_checksum_calculation='when_required'),
    )


async def lock_album_owner(db, *, account_id, user_id, session_id):
    await begin_auth_write(db)
    owner = await db.scalar(select(User.id).where(
        User.id == account_id, User.user_id == user_id, User.login_session_id == session_id,
    ).with_for_update())
    if owner is None:
        raise HTTPException(401, 'Login session is no longer active')


async def remember_existing_album_item(db, account_id, media):
    """Backfill only the server-generated album layout, not arbitrary legacy URLs."""
    if media.private_storage:
        bucket, key = config.PRIVATE_PLAYBACK_R2_BUCKET, media.object_key
    else:
        bucket, key = config.R2_BUCKET_NAME, managed_object_key(media.url)
    pattern = rf'profile-album/{media.user_id}/[a-f0-9]{{8}}-[a-f0-9]{{4}}-4[a-f0-9]{{3}}-[89ab][a-f0-9]{{3}}-[a-f0-9]{{12}}\.(jpg|mp4|mov)'
    if bucket and key and re.fullmatch(pattern, key):
        await remember_legacy_upload(db, owner_id=account_id, bucket=bucket, key=key,
                                     private_storage=bool(media.private_storage))


async def store_album_upload(db, file, *, user: User, is_video: bool, is_vip: bool):
    limit = VIDEO_LIMIT if is_video else PHOTO_LIMIT
    if not file.size or file.size > limit:
        raise HTTPException(status_code=413, detail='Profile album file is too large or empty')
    suffix, content_type = album_file_type(await file.read(32), is_video)
    await file.seek(0)
    account_id, user_id, session_id = user.id, user.user_id, user.login_session_id
    key = f'profile-album/{user_id}/{uuid4()}.{suffix}'
    try:
        if is_vip:
            client, bucket = _album_writer(), config.PRIVATE_PLAYBACK_R2_BUCKET
        else:
            public = get_r2_client()
            client, bucket = public.r2_client, public.bucket_name
    except Exception as error:
        logger.warning('Profile album storage unavailable (%s)', type(error).__name__)
        raise HTTPException(status_code=503, detail='Profile album storage is unavailable') from None

    await lock_album_owner(db, account_id=account_id, user_id=user_id, session_id=session_id)
    db.add(UserUpload(owner_account_id=account_id, bucket=bucket, object_key=key, private_storage=is_vip))
    # Commit ownership first so a crash or a failed media-row insert cannot lose the storage pointer.
    await db.commit()
    # A deletion between the two transactions owns the cleanup job and prevents this PUT.
    await lock_album_owner(db, account_id=account_id, user_id=user_id, session_id=session_id)
    try:
        await run_in_threadpool(client.upload_fileobj, file.file, bucket, key,
                               ExtraArgs={'ContentType': content_type})
    except Exception as error:
        logger.warning('Profile album upload unavailable (%s)', type(error).__name__)
        raise HTTPException(status_code=503, detail='Profile album storage is unavailable') from None

    return Media(user_id=user_id, is_video=is_video, is_vip=is_vip, video_type=0,
                 private_storage=is_vip, object_key=key if is_vip else None,
                 url='' if is_vip else r2_public_url(key))
