"""Verify Android Restore Credentials and issue ordinary ChatStar sessions."""
import logging
from binascii import Error as Base64Error
from time import time

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn import verify_authentication_response, verify_registration_response
from webauthn.helpers import (
    bytes_to_base64url, parse_authentication_credential_json, parse_client_data_json,
    parse_registration_credential_json,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.exceptions import WebAuthnException

from app.database import get_db
from app.logging_config import log_event
from app.models import AndroidRestoreChallengeUse, AndroidRestoreCredential, User
from app.security.identity_session import lock_identity_session
from app.routers.auth import _login_response, _login_source, _query_user
from app.security.android_restore import (
    CHALLENGE_TTL_SECONDS, RP_ID, begin_auth_write, challenge_digest, challenge_expiry,
    enrollment_binding, invalid_proof, locked_user, new_challenge,
    trusted_origins, user_handle,
)

router = APIRouter(prefix="/api/auth/androidRestore", tags=["auth"])
logger = logging.getLogger(__name__)


class RestoreProof(BaseModel):
    credential: str = Field(min_length=1, max_length=32768)


def _native_challenge(client_data_json: bytes) -> bytes:
    client_data = parse_client_data_json(client_data_json)
    if client_data.cross_origin:
        raise invalid_proof()
    return client_data.challenge


@router.post("/registrationOptions")
async def registration_options(
    request: Request, response: Response, authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    trusted_origins(request.headers.get("package-name"))
    user, _, _, actor = await lock_identity_session(db, authorization)
    previous = await db.get(AndroidRestoreCredential, user.id)
    handle = bytes_to_base64url(user_handle(user.user_id))
    response.headers["Cache-Control"] = "no-store"
    return {"code": 200, "data": {
        "challenge": new_challenge("register", enrollment_binding(user, previous, session_id=actor.login_session_id)),
        "rp": {"id": RP_ID, "name": "ChatStar"},
        "user": {"id": handle, "name": f"chatstar-{user.user_id}", "displayName": "ChatStar"},
        "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
        "timeout": CHALLENGE_TTL_SECONDS * 1000,
        "attestation": "none",
        "excludeCredentials": [],
        "authenticatorSelection": {
            "requireResidentKey": True, "residentKey": "required", "userVerification": "required",
        },
    }}


@router.post("/register")
async def register(
    request: Request, data: RestoreProof, authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    origins = trusted_origins(request.headers.get("package-name"))
    user, _, _, actor = await lock_identity_session(db, authorization)
    previous = await db.get(AndroidRestoreCredential, user.id)
    try:
        credential = parse_registration_credential_json(data.credential)
        challenge = _native_challenge(credential.response.client_data_json)
        challenge_expiry(challenge, "register", enrollment_binding(user, previous, session_id=actor.login_session_id))
        verified = verify_registration_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=origins, supported_pub_key_algs=[COSEAlgorithmIdentifier.ECDSA_SHA_256],
        )
        credential_id = bytes_to_base64url(verified.credential_id)
        if not 1 <= len(verified.credential_id) <= 1023 or (previous and previous.credential_id == credential_id):
            raise invalid_proof()
    except (WebAuthnException, Base64Error, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise invalid_proof() from exc

    key = previous or AndroidRestoreCredential(account_id=user.id)
    key.credential_id = credential_id
    key.public_key = verified.credential_public_key
    key.sign_count = verified.sign_count
    db.add(key)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise invalid_proof() from exc
    user_id = user.user_id
    await db.commit()
    log_event(logger, logging.INFO, "auth.restore_key_registered", user_id=user_id)
    return {"code": 200}


@router.post("/authenticationOptions")
async def authentication_options(request: Request, response: Response):
    trusted_origins(request.headers.get("package-name"))
    # No DB writes until a valid assertion is presented.
    response.headers["Cache-Control"] = "no-store"
    return {"code": 200, "data": {
        "challenge": new_challenge("authenticate"), "rpId": RP_ID,
        "allowCredentials": [], "userVerification": "discouraged",
        "timeout": CHALLENGE_TTL_SECONDS * 1000,
    }}


@router.post("/authenticate")
async def authenticate(
    request: Request, response: Response, data: RestoreProof, background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    origins = trusted_origins(request.headers.get("package-name"))
    try:
        credential = parse_authentication_credential_json(data.credential)
        challenge = _native_challenge(credential.response.client_data_json)
        expires_at = challenge_expiry(challenge, "authenticate")
        if not 1 <= len(credential.raw_id) <= 1023:
            raise invalid_proof()
    except (WebAuthnException, Base64Error, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise invalid_proof() from exc

    # Use the same lock order as ordinary sign-in, sign-out and account deletion.
    await begin_auth_write(db)
    credential_id = bytes_to_base64url(credential.raw_id)
    owner = (await db.execute(
        select(User.id, User.user_id)
        .join(AndroidRestoreCredential, AndroidRestoreCredential.account_id == User.id)
        .where(AndroidRestoreCredential.credential_id == credential_id)
    )).one_or_none()
    if owner is None or owner.user_id is None:
        raise invalid_proof()
    user_id = owner.user_id
    user = await locked_user(db, user_id)
    if user is None or user.id != owner.id or not user.login_session_id:
        raise invalid_proof()
    key = await db.get(AndroidRestoreCredential, user.id)
    if key is None or key.credential_id != credential_id:
        raise invalid_proof()
    if credential.response.user_handle != user_handle(user_id):
        raise invalid_proof()
    source = await _login_source(request, db)
    try:
        verified = verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=origins, credential_public_key=key.public_key,
            credential_current_sign_count=key.sign_count, require_user_verification=False,
        )
    except (WebAuthnException, Base64Error, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise invalid_proof() from exc

    # Consume the challenge in the same transaction as the session rotation.
    digest = challenge_digest(challenge)
    challenge_expiry(challenge, "authenticate")
    if await db.get(AndroidRestoreChallengeUse, digest) is not None:
        raise invalid_proof()
    key.sign_count = verified.new_sign_count
    await db.execute(delete(AndroidRestoreChallengeUse).where(AndroidRestoreChallengeUse.expires_at <= int(time())))
    db.add(AndroidRestoreChallengeUse(digest=digest, expires_at=expires_at))
    try:
        await db.flush()
    except IntegrityError as exc:
        raise invalid_proof() from exc
    profile = await _query_user(request, db, source, user)
    response.headers["Cache-Control"] = "no-store"
    return await _login_response(db, user, profile, background_tasks, "android_restore", keep_restore_key=True)
