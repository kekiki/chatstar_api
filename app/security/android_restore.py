"""Android Restore Credentials trust and challenge helpers."""
import hashlib
import hmac
import os
import re
import secrets
import struct
from time import time

from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn.helpers import bytes_to_base64url

from app.config import SECRET_KEY
from app.models import AndroidRestoreCredential, User
from app.security.jwt import decode_login_token, _extract_token

PACKAGE = "com.chatstar.kekiki"
RP_ID = "api.chatstarapp.xyz"
CHALLENGE_TTL_SECONDS = 300
_FINGERPRINT = re.compile(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}")


def fingerprints() -> tuple[str, ...]:
    configured = os.getenv("ANDROID_RESTORE_SHA256_CERT_FINGERPRINTS", "")
    values = tuple(dict.fromkeys(x.strip().upper() for x in configured.split(",") if x.strip()))
    if any(not _FINGERPRINT.fullmatch(value) for value in values):
        raise HTTPException(503, "Android Restore Credentials is not configured")
    return values


def trusted_origins(package: str | None) -> list[str]:
    values = fingerprints() if package == PACKAGE else ()
    if not values:
        raise HTTPException(404, "Android Restore Credentials is not enabled")
    return ["android:apk-key-hash:" + bytes_to_base64url(bytes.fromhex(value.replace(":", ""))) for value in values]


def user_handle(user_id: int) -> bytes:
    return user_id.to_bytes(8, "big")


def _tag(payload: bytes, purpose: str, binding: str) -> bytes:
    domain = f"chatstar:android-restore:v1:{RP_ID}:{PACKAGE}:{purpose}:{binding}:".encode()
    return hmac.digest(SECRET_KEY.encode(), domain + payload, "sha256")[:16]


def new_challenge(purpose: str, binding: str = "") -> str:
    payload = struct.pack(">Q", int(time()) + CHALLENGE_TTL_SECONDS) + secrets.token_bytes(24)
    return bytes_to_base64url(payload + _tag(payload, purpose, binding))


def invalid_proof() -> HTTPException:
    return HTTPException(401, "Invalid or expired Android restore credential")


def challenge_expiry(challenge: bytes, purpose: str, binding: str = "") -> int:
    if len(challenge) != 48 or not hmac.compare_digest(challenge[32:], _tag(challenge[:32], purpose, binding)):
        raise invalid_proof()
    expires_at = struct.unpack(">Q", challenge[:8])[0]
    if expires_at <= int(time()):
        raise invalid_proof()
    return expires_at


def challenge_digest(challenge: bytes) -> str:
    return hashlib.sha256(challenge).hexdigest()


def enrollment_binding(user: User, previous: AndroidRestoreCredential | None, *, session_id=None) -> str:
    # Invalidate outstanding enrollment options on login, password change or a successful enrollment.
    return f"{user.id}:{user.user_id}:{session_id or user.login_session_id}:{user.password or ''}:{previous.credential_id if previous else ''}"


async def begin_auth_write(db: AsyncSession) -> None:
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))


async def locked_user(db: AsyncSession, user_id: int) -> User | None:
    users = (await db.scalars(
        select(User).where(User.user_id == user_id).limit(2).with_for_update().execution_options(populate_existing=True)
    )).all()
    # An ambiguous public ID cannot safely be used as a session subject.
    return users[0] if len(users) == 1 else None


async def lock_current_session(db: AsyncSession, authorization: str | None) -> User:
    user_id, session_id = decode_login_token(_extract_token(authorization))
    await begin_auth_write(db)
    user = await locked_user(db, user_id)
    if user is None or user.login_session_id != session_id:
        raise HTTPException(401, "Login session is no longer active")
    return user


async def revoke_restore_key(db: AsyncSession, account_id: int) -> None:
    """Caller holds the account write lock (or is creating the account)."""
    await db.execute(delete(AndroidRestoreCredential).where(AndroidRestoreCredential.account_id == account_id))
