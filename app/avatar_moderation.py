"""Gate the next avatar change of an account whose avatar was removed."""
from hashlib import sha256
from time import time

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value
from starlette.concurrency import run_in_threadpool

from app import config
from app.chat_delivery import SYSTEM_USER_ID, deliver_pending_chat_messages, store_chat_message
from app.media_playback import managed_object_key
from app.models import AvatarModerationEvent, User, UserUpload
from app.r2_client import get_r2_client

AVATAR_MAX_BYTES = 8 * 1024 * 1024


def avatar_fingerprint(url):
    if not url:
        return None
    # The same managed object can be returned with more than one delivery host.
    key = managed_object_key(url)
    return sha256((f'key:{key}' if key else f'url:{url}').encode()).hexdigest()


async def set_profile_avatar(db, user, url, background):
    # Admin takes the same account lock before changing public avatar or review state.
    row = (await db.execute(select(User.avatar).where(User.id == user.id).with_for_update())).one_or_none()
    if row is None:
        raise HTTPException(404, 'User not found')
    set_committed_value(user, 'avatar', row.avatar)
    latest = await db.scalar(select(AvatarModerationEvent).where(
        AvatarModerationEvent.account_id == user.id,
    ).order_by(AvatarModerationEvent.id.desc()).limit(1))
    fingerprint = avatar_fingerprint(url)
    if latest is not None and await db.scalar(select(AvatarModerationEvent.id).where(
        AvatarModerationEvent.account_id == user.id,
        AvatarModerationEvent.action.in_(('removed', 'rejected')),
        AvatarModerationEvent.fingerprint == fingerprint,
    ).limit(1)) is not None:
        raise HTTPException(422, 'This profile photo was previously removed. Choose a different photo.')
    if latest is None or latest.action in ('approved', 'cleared'):
        user.avatar = url
        return None
    if latest.blocked_until and latest.blocked_until > int(time()):
        raise HTTPException(403, 'Changing your profile photo is temporarily restricted. Contact ChatStar Support for help.')
    if latest.action == 'submitted':
        raise HTTPException(409, 'Your profile photo is already in review.')

    key = managed_object_key(url)
    if not key or not key.startswith('users/'):
        raise HTTPException(422, 'Upload a new profile photo in the app for review.')
    upload = await db.get(UserUpload, (config.R2_BUCKET_NAME, key))
    if upload is None or upload.owner_account_id != user.id or upload.private_storage:
        raise HTTPException(422, 'Upload a new profile photo in the app for review.')
    client = get_r2_client()
    try:
        metadata = await run_in_threadpool(client.r2_client.head_object, Bucket=client.bucket_name, Key=key)
    except ClientError as error:
        if error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') == 404:
            raise HTTPException(422, 'Upload the photo before submitting it for review.') from None
        raise HTTPException(503, 'Profile photo storage is unavailable. Try again later.') from None
    except BotoCoreError:
        raise HTTPException(503, 'Profile photo storage is unavailable. Try again later.') from None
    etag = metadata.get('ETag', '')
    if not etag or len(etag) > 128 or not 0 < metadata.get('ContentLength', 0) <= AVATAR_MAX_BYTES:
        raise HTTPException(422, 'Choose a profile photo under 8 MB.')

    db.add(AvatarModerationEvent(account_id=user.id, action='submitted', created_at=int(time()),
                                fingerprint=fingerprint, candidate_key=key, candidate_etag=etag))
    notice = ('新头像已提交审核。审核通过前，其他用户仍会看到默认头像。'
              if (user.language_code or '').startswith('zh') else
              'Your new profile photo is under review. Other users will see the default photo until it is approved.')
    message = store_chat_message(db, SYSTEM_USER_ID, user.user_id, 'text', notice, replay_on_reconnect=True)
    await db.flush()
    background.add_task(deliver_pending_chat_messages, user.user_id, message_id=message.id)
    # Current clients use the server-returned avatar, not the upload URL they just sent.
    return 'pending'
