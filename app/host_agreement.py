"""Versioned host agreement and evidence of authenticated acceptance."""
import datetime as dt
import hashlib
import re

from sqlalchemy import select

from app.host_settlement import lock_host_close, utcnow
from app.models import HostAgreement, HostAgreementAcceptance

VERSION_PATTERN = r'^v[1-9][0-9]{0,7}$'


def public_url(version: str) -> str:
    return f'https://chatstarapp.xyz/host-agreement/{version}/'


def acceptance_data(acceptance):
    if acceptance is None:
        return None
    return {'version': acceptance.version, 'public_url': public_url(acceptance.version),
            'accepted_at': acceptance.accepted_at.replace(tzinfo=dt.timezone.utc).isoformat()}


async def latest_acceptance(db, user):
    return await db.scalar(select(HostAgreementAcceptance).where(
        HostAgreementAcceptance.account_id == user.id,
        HostAgreementAcceptance.user_id == user.user_id,
    ).order_by(HostAgreementAcceptance.accepted_at.desc()).limit(1))


async def current_agreement(db, config):
    return await db.get(HostAgreement, config.agreement_version) if config and config.agreement_version else None


async def matching_acceptance(db, user, agreement):
    if agreement is None:
        return None
    record = await db.get(HostAgreementAcceptance, (user.id, user.user_id, agreement.version))
    return record if record and record.sha256 == agreement.sha256 else None


async def publish_agreement(db, version: str, source: bytes):
    """Called explicitly after approval and website deployment. Never edit an old version."""
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError('Invalid version')
    body = source.decode('utf-8')
    if not body.strip() or len(source) > 100_000:
        raise ValueError('Invalid agreement body')
    config = await lock_host_close(db)
    if config is None:
        raise ValueError('Set up the settlement schema first')
    existing = await db.get(HostAgreement, version)
    digest = hashlib.sha256(source).hexdigest()
    if existing is not None and (existing.sha256 != digest or existing.body != body):
        raise ValueError('This version is immutable; publish a new version instead')
    if config.agreement_version and int(version[1:]) < int(config.agreement_version[1:]):
        raise ValueError('Cannot roll back the current agreement version')
    if existing is None:
        db.add(HostAgreement(version=version, body=body, sha256=digest, published_at=utcnow()))
    config.agreement_version = version
    return digest
