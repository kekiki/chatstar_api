"""Keep R2 deletion work in the database until storage confirms each removal."""
import asyncio
import logging
from time import time

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from starlette.concurrency import run_in_threadpool

from app import config, database
from app.models import UserUpload
from app.r2_client import get_r2_client

logger = logging.getLogger(__name__)
POLL_SECONDS = 15
LEASE_SECONDS = 300
BATCH_SIZE = 50
# Allow requests that started just before the presigned PUT expired to finish.
DIRECT_UPLOAD_GRACE_SECONDS = 900


async def remember_legacy_upload(db, *, owner_id, bucket, key, private_storage):
    """Do not replace a recorded owner or resurrect a pending job."""
    insert = sqlite_insert if db.get_bind().dialect.name == 'sqlite' else postgres_insert
    await db.execute(insert(UserUpload).values(
        owner_account_id=owner_id, bucket=bucket, object_key=key, private_storage=private_storage,
    ).on_conflict_do_nothing(index_elements=[UserUpload.bucket, UserUpload.object_key]))


async def queue_account_uploads(db, account_ids):
    await db.execute(update(UserUpload).where(UserUpload.owner_account_id.in_(account_ids)).values(owner_account_id=None))


def delete_r2_upload(bucket, key, private_storage):
    # Use the upload credentials, not the private playback signer's read-only credentials.
    if private_storage:
        from app.profile_album import _album_writer

        if bucket != config.PRIVATE_PLAYBACK_R2_BUCKET:
            raise ValueError('Private upload bucket no longer matches configuration')
        client = _album_writer()
    else:
        public = get_r2_client()
        if bucket != public.bucket_name:
            raise ValueError('Public upload bucket no longer matches configuration')
        client = public.r2_client
    client.delete_object(Bucket=bucket, Key=key)


async def process_upload_deletions():
    """Lease jobs briefly so multiple API instances can drain the same queue."""
    async with database.AsyncSessionLocal() as db:
        jobs = (await db.execute(select(UserUpload.bucket, UserUpload.object_key, UserUpload.private_storage).where(
            UserUpload.owner_account_id.is_(None), UserUpload.delete_after <= int(time()),
        ).order_by(UserUpload.delete_after, UserUpload.bucket, UserUpload.object_key).limit(BATCH_SIZE))).all()

    for bucket, key, private_storage in jobs:
        now = int(time())
        lease_until = now + LEASE_SECONDS
        pending = (UserUpload.bucket == bucket, UserUpload.object_key == key, UserUpload.owner_account_id.is_(None))
        async with database.AsyncSessionLocal.begin() as db:
            attempts = await db.scalar(update(UserUpload).where(*pending, UserUpload.delete_after <= now)
                                       .values(delete_after=lease_until).returning(UserUpload.attempts))
        if attempts is None:
            continue
        leased = (*pending, UserUpload.delete_after == lease_until)
        try:
            await run_in_threadpool(delete_r2_upload, bucket, key, private_storage)
        except Exception as error:
            retry_after = int(time()) + min(60 * 2 ** min(attempts, 6), 3600)
            async with database.AsyncSessionLocal.begin() as db:
                await db.execute(update(UserUpload).where(*leased).values(attempts=attempts + 1, delete_after=retry_after))
            logger.warning('Account media cleanup will retry (attempt=%s, private=%s, error=%s)',
                           attempts + 1, private_storage, type(error).__name__)
        else:
            async with database.AsyncSessionLocal.begin() as db:
                await db.execute(delete(UserUpload).where(*leased))


async def monitor_upload_deletions():
    while True:
        try:
            await process_upload_deletions()
        except Exception:
            logger.warning('Account media cleanup could not process its queue')
        await asyncio.sleep(POLL_SECONDS)
