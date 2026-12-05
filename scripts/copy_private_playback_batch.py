"""Copy a reviewed batch between R2 buckets using temporary S3 credentials."""
import argparse
from getpass import GetPassWarning, getpass
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
import warnings

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import dotenv_values

PUBLIC_BUCKET = 'chatstar'
PRIVATE_BUCKET = 'chatstar-private'
SOURCE_MIME = 'video/mp4'


def load_plan(path):
    rows = json.loads(path.read_text())
    keys = {row['key'] for row in rows}
    ids = {row['media_id'] for row in rows}
    if not rows or len(rows) != len(keys) or len(rows) != len(ids):
        raise ValueError('The plan needs unique media IDs and object keys')
    for row in rows:
        if not re.fullmatch(r'uploads/[a-f0-9-]{36}\.mp4', row['key']):
            raise ValueError('The plan contains an unexpected object key')
        if row['media_id'] == 222 or row['size'] <= 0:
            raise ValueError('The plan contains an already migrated or empty video')
    return rows


def r2_client():
    settings = dotenv_values(Path(__file__).resolve().parents[1] / '.env')
    endpoint_url = settings.get('R2_ENDPOINT') or ''
    endpoint = urlsplit(endpoint_url)
    if (endpoint.scheme != 'https' or endpoint.hostname != endpoint.netloc
            or not re.fullmatch(r'[a-z0-9.-]+\.r2\.cloudflarestorage\.com', endpoint.netloc)
            or endpoint.path not in ('', '/') or endpoint.query or endpoint.fragment
            or settings.get('R2_BUCKET_NAME') != PUBLIC_BUCKET):
        raise ValueError('Check the source account and bucket in the API .env')

    if not sys.stdin.isatty():
        raise ValueError('Run this command in an interactive terminal')
    with warnings.catch_warnings():
        warnings.simplefilter('error', GetPassWarning)
        access_key = getpass('Temporary Access Key ID: ').strip()
        secret_key = getpass('Temporary Secret Access Key: ').strip()
    if not access_key or not secret_key:
        raise ValueError('Both temporary credentials are required')

    client = boto3.client('s3', endpoint_url=endpoint_url, region_name='auto',
                          aws_access_key_id=access_key, aws_secret_access_key=secret_key,
                          config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                                        connect_timeout=8, read_timeout=60,
                                        retries={'total_max_attempts': 2}))

    def protect_destination(params, **_):
        params['headers']['cf-copy-destination-if-none-match'] = '*'

    client.meta.events.register('before-call.s3.CopyObject', protect_destination)
    return client


def existing_destination(client, key):
    try:
        return client.head_object(Bucket=PRIVATE_BUCKET, Key=key)
    except ClientError as error:
        if error.response['ResponseMetadata']['HTTPStatusCode'] != 404:
            raise
        return None


def content_fingerprint(head):
    return head['ContentLength'], head['ContentType'], head['ETag']


def copy_one(client, row):
    key = row['key']
    source = client.head_object(Bucket=PUBLIC_BUCKET, Key=key)
    expected = content_fingerprint(source)
    if expected[:2] != (row['size'], SOURCE_MIME) or not re.fullmatch(r'"[0-9a-f]{32}"', expected[2]):
        raise ValueError('Source size, Content-Type or ETag differs from the reviewed plan')

    destination = existing_destination(client, key)
    result = 'already copied'
    if destination is None:
        try:
            client.copy_object(Bucket=PRIVATE_BUCKET, Key=key,
                               CopySource={'Bucket': PUBLIC_BUCKET, 'Key': key},
                               CopySourceIfMatch=source['ETag'], MetadataDirective='COPY')
            result = 'copied'
        except ClientError as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] != 412:
                raise
        destination = existing_destination(client, key)
    if destination is None or content_fingerprint(destination) != expected:
        raise ValueError('Private copy does not match the source')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    args = parser.parse_args()
    try:
        rows = load_plan(args.plan)
        client = r2_client()
    except (OSError, ValueError, GetPassWarning) as error:
        parser.exit(1, f'{error}\n')
    verified = 0
    for row in rows:
        try:
            result = copy_one(client, row)
        except ClientError as error:
            status = error.response['ResponseMetadata']['HTTPStatusCode']
            print(f"media_id={row['media_id']} error=HTTP_{status}", flush=True)
            break
        except (ValueError, BotoCoreError) as error:
            detail = str(error) if isinstance(error, ValueError) else type(error).__name__
            print(f"media_id={row['media_id']} error={detail}", flush=True)
            break
        print(f"media_id={row['media_id']} {result} and verified", flush=True)
        verified += 1
    print(f'verified={verified}/{len(rows)}')
    return int(verified != len(rows))


if __name__ == '__main__':
    sys.exit(main())
