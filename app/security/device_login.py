"""Default account selection and local installation credentials for sign-in."""
import hashlib
import hmac
import re
from collections.abc import Mapping

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User
from app.security.android_restore import begin_auth_write


CREDENTIAL_HEADER = 'X-ChatStar-Device-Credential'
RECOVERY_REQUIRED = 'Quick login is unavailable. Sign in with this device account\'s password or Google account.'
GUEST_UPDATE_REQUIRED = 'Update ChatStar to restore quick login on this device.'
GOOGLE_PROOF_REQUIRED = 'Sign in to this device\'s existing account first, then retry Google sign-in.'
GOOGLE_ALREADY_LINKED = 'This device account is already linked to another Google account.'


def credential_digest(headers: Mapping[str, str]) -> str | None:
    value = headers.get(CREDENTIAL_HEADER)
    if value is None:
        return None  # Older apps can still use account credentials and unsealed guest accounts.
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', value):
        raise HTTPException(400, 'Invalid device credential')
    return hashlib.sha256(value.encode('ascii')).hexdigest()


async def lock_device_login(db: AsyncSession, device_id: str) -> None:
    await begin_auth_write(db)
    if db.get_bind().dialect.name == 'postgresql':
        # Reuse the historical guest lock key. All login methods now take this
        # lock before resolving the default; keep User row locks ordered after it.
        digest = hashlib.sha256(f'guest-login:{device_id}'.encode()).digest()
        lock_id = int.from_bytes(digest[:8], byteorder='big', signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(lock_id)))


def has_google_identity(user: User) -> bool:
    return bool(user.google_login_subject or user.google_id)


async def default_account(db: AsyncSession, device_id: str, *, lock: bool = False) -> User | None:
    # An explicit default takes precedence. For older rows, preserve the old
    # quick-login choice (oldest guest), then fall back to a Google-only row.
    has_google = or_(func.coalesce(User.google_id, '') != '', func.coalesce(User.google_login_subject, '') != '')
    stmt = select(User).where(or_(
        User.login_device_id == device_id,
        (User.login_device_id.is_(None) & (User.device_id == device_id)),
    )).order_by(User.login_device_id.is_(None), has_google, User.id).limit(1)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(stmt)


def matches_local_credential(user: User, digest: str | None) -> bool:
    return bool(digest and user.login_device_credential_digest
                and hmac.compare_digest(user.login_device_credential_digest, digest))


def bind_default(user: User, device_id: str, digest: str | None) -> None:
    user.login_device_id = device_id
    # Old clients cannot replace or erase an enrolled credential.
    if digest:
        user.login_device_credential_digest = digest


async def bind_verified_account(db: AsyncSession, user: User, device_id: str, digest: str | None) -> None:
    """Caller holds both the device lock and the verified account row lock."""
    if user.login_device_id is not None:
        if user.login_device_id == device_id:
            bind_default(user, device_id, digest)
        return
    # A pre-upgrade registration on another device remains associated there.
    if (user.device_id or '').strip() and user.device_id != device_id:
        return
    current = await default_account(db, device_id)
    if current is None or current.id == user.id:
        bind_default(user, device_id, digest)
