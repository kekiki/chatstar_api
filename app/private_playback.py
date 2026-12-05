"""Issue single-object GET capabilities; callers must authorize playback first."""
import logging
from functools import lru_cache
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from fastapi import HTTPException

from app import config
from app.logging_config import log_event
from app.media_playback import is_valid_object_key

logger = logging.getLogger(__name__)
LONG_PLAYBACK_TTL_SECONDS = 7200


def validate_private_playback_settings(*, require_credentials: bool = False) -> None:
    if not (require_credentials or config.PRIVATE_PLAYBACK_OBJECT_KEYS
            or config.PRIVATE_PLAYBACK_LONG_OBJECT_KEYS or config.PRIVATE_PLAYBACK_R2_BUCKET
            or config.PRIVATE_PLAYBACK_R2_ACCESS_KEY or config.PRIVATE_PLAYBACK_R2_SECRET_KEY):
        return
    if not all(is_valid_object_key(key) for key in config.PRIVATE_PLAYBACK_OBJECT_KEYS):
        raise ValueError('PRIVATE_PLAYBACK_OBJECT_KEYS contains an invalid object key')
    if not config.PRIVATE_PLAYBACK_LONG_OBJECT_KEYS <= config.PRIVATE_PLAYBACK_OBJECT_KEYS:
        raise ValueError('Long playback keys must be enabled for private playback')
    bucket = config.PRIVATE_PLAYBACK_R2_BUCKET
    if not bucket or bucket == config.R2_BUCKET_NAME:
        raise ValueError('Private playback requires a bucket separate from the public R2 bucket')
    if not config.PRIVATE_PLAYBACK_R2_ACCESS_KEY or not config.PRIVATE_PLAYBACK_R2_SECRET_KEY:
        raise ValueError('Private playback requires dedicated R2 credentials')
    endpoint = urlsplit(config.R2_ENDPOINT)
    if (endpoint.scheme != 'https' or not endpoint.hostname
            or not endpoint.hostname.endswith('.r2.cloudflarestorage.com')
            or endpoint.netloc != endpoint.hostname or endpoint.path not in ('', '/')
            or endpoint.query or endpoint.fragment):
        raise ValueError('Private playback requires an HTTPS R2 S3 API endpoint')
    if not 180 <= int(config.PRIVATE_PLAYBACK_TTL_SECONDS) <= 3600:
        raise ValueError('PRIVATE_PLAYBACK_TTL_SECONDS must be between 180 and 3600')


@lru_cache(maxsize=1)
def _signing_client():
    return boto3.client(
        's3',
        endpoint_url=config.R2_ENDPOINT,
        region_name='auto',
        aws_access_key_id=config.PRIVATE_PLAYBACK_R2_ACCESS_KEY,
        aws_secret_access_key=config.PRIVATE_PLAYBACK_R2_SECRET_KEY,
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}),
    )


def sign_private_playback_url(key: str, *, private_storage: bool = False) -> str:
    """Call only with a previously authorized media key or call snapshot."""
    if not is_valid_object_key(key) or not (private_storage or key in config.PRIVATE_PLAYBACK_OBJECT_KEYS):
        raise ValueError('Object is not enabled for private playback')
    try:
        validate_private_playback_settings(require_credentials=True)
        ttl = int(config.PRIVATE_PLAYBACK_TTL_SECONDS)
        if key in config.PRIVATE_PLAYBACK_LONG_OBJECT_KEYS:
            ttl = LONG_PLAYBACK_TTL_SECONDS
        return _signing_client().generate_presigned_url(
            'get_object', Params={'Bucket': config.PRIVATE_PLAYBACK_R2_BUCKET, 'Key': key},
            ExpiresIn=ttl, HttpMethod='GET',
        )
    except Exception as error:
        # Never fall back to a public URL or log signing material.
        log_event(logger, logging.ERROR, 'storage.r2.failed', operation='presign_playback',
                  error_type=type(error).__name__)
        raise HTTPException(status_code=503, detail='Private playback is unavailable') from None
