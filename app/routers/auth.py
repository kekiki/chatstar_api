"""
Authentication routes: register and login.
"""

import asyncio
import logging
import random
from time import time
from dataclasses import dataclass
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from faker import Faker

from app.activity import schedule_user_activity
from app.client_app_version import record_client_app_version
from app.database import get_db
from app.host_identity import hosting_binding, identity_flags
from app.host_settlement import HOST_INCOME_STATES
from app.logging_config import log_event
from app.media_playback import r2_public_url
from app.ip_location import IPLocationResult, ip_location
from app.models import AppList, AppReview, BlackWhiteDevice, BlackWhiteIp, BlackWhiteUser, User, UserFollow, UserLike
from app.models.black_white import BlackWhiteStatus
from app.profile_languages import PROFILE_LANGUAGES
from app.routers.acquisition import enroll as enroll_acquisition
from app.schemas import GoogleUserInfo, UserAgent, PasswordLoginRequest
from app.security import create_token, verify_password
from app.security.android_restore import invalid_proof, locked_user, revoke_restore_key
from app.security.identity_session import clear_identity_sessions, lock_identity_session, lock_login_pair
from app.security.client_ip import ip_list_keys, login_client_ip
from app.security.device_login import (
    GOOGLE_ALREADY_LINKED, GOOGLE_PROOF_REQUIRED, GUEST_UPDATE_REQUIRED, RECOVERY_REQUIRED, bind_default,
    bind_verified_account, credential_digest, default_account, has_google_identity,
    lock_device_login, matches_local_credential,
)
from app.security.google_identity import (
    GoogleIdentity, GoogleIdentityInvalid, GoogleIdentityUnavailable, verify_google_identity,
)
from app.welcome_rewards import grant_welcome_reward
from app.ws_manager import ws_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["auth"])
fake = Faker()

MALE_AVATAR_KEYS = tuple(f"defaults/avatars/{index}_m.jpg" for index in range(1, 31))


def _random_male_nickname() -> str:
    return fake.first_name()

def _random_male_avatar() -> str:
    return r2_public_url(random.choice(MALE_AVATAR_KEYS))


@dataclass(frozen=True)
class LoginSource:
    device_id: str
    package_name: str
    ip: str


def _deny_blacklisted_login(remarks: str) -> None:
    log_event(logger, logging.INFO, "auth.login_denied", reason="blacklist")
    raise HTTPException(403, detail=remarks if remarks.strip() else "Login is not allowed")


def _device_id(request: Request) -> str:
    device_id = request.headers.get("device-id")
    if not device_id or not device_id.strip():
        raise HTTPException(400, "Missing device_id header")
    if len(device_id) > 64:
        raise HTTPException(400, "Invalid device_id header")
    return device_id


async def _login_source(request: Request, db: AsyncSession) -> LoginSource:
    device_id = _device_id(request)
    package_name = request.headers.get("package-name")
    if not package_name:
        raise HTTPException(400, "Missing package_name header")

    client_ip = login_client_ip(request)
    # An empty string means a matching entry without remarks; NULL means no match.
    device_remarks = select(func.coalesce(BlackWhiteDevice.remarks, "")).where(
        BlackWhiteDevice.device_id == device_id,
        BlackWhiteDevice.status == BlackWhiteStatus.BLACK,
    ).order_by(BlackWhiteDevice.id.desc()).limit(1).scalar_subquery()
    ip_remarks = select(func.coalesce(BlackWhiteIp.remarks, "")).where(
        BlackWhiteIp.ip.in_(ip_list_keys(client_ip)),
        BlackWhiteIp.status == BlackWhiteStatus.BLACK,
    ).order_by(BlackWhiteIp.id.desc()).limit(1).scalar_subquery()
    remarks = await db.scalar(select(func.coalesce(device_remarks, ip_remarks)))
    if remarks is not None:
        _deny_blacklisted_login(remarks)
    return LoginSource(device_id, package_name, client_ip)


async def _check_login_user(db: AsyncSession, user_id: int) -> None:
    remarks = await db.scalar(select(func.coalesce(BlackWhiteUser.remarks, "")).where(
        BlackWhiteUser.user_id == user_id,
        BlackWhiteUser.status == BlackWhiteStatus.BLACK,
    ).order_by(BlackWhiteUser.id.desc()).limit(1))
    if remarks is not None:
        _deny_blacklisted_login(remarks)


async def _check_review_user(db: AsyncSession, user_id: int, device_id: str, agent: str, ip_info: IPLocationResult) -> bool:
    """Check whether the user should be marked for review."""
    # The list tables do not enforce unique identifiers. Prefer REVIEW when
    # several non-black entries exist for the same identifier.
    result = await db.execute(select(BlackWhiteUser).where(BlackWhiteUser.user_id == user_id)
                              .order_by(BlackWhiteUser.status).limit(1))
    black_white_user = result.scalar_one_or_none()
    if black_white_user and black_white_user.status == BlackWhiteStatus.REVIEW:
        return True

    result = await db.execute(select(BlackWhiteIp).where(BlackWhiteIp.ip == ip_info.ip)
                              .order_by(BlackWhiteIp.status).limit(1))
    black_white_ip = result.scalar_one_or_none()
    if black_white_ip and black_white_ip.status == BlackWhiteStatus.REVIEW:
        return True

    result = await db.execute(select(BlackWhiteDevice).where(BlackWhiteDevice.device_id == device_id)
                              .order_by(BlackWhiteDevice.status).limit(1))
    black_white_device = result.scalar_one_or_none()
    if black_white_device and black_white_device.status == BlackWhiteStatus.REVIEW:
        return True

    # With no supported IP lookup, the caller checks the app review configuration.
    if not ip_info.lookup_supported:
        return False

    is_review_user = False
    if len(ip_info.country) == 0 and len(ip_info.isp) == 0:
        is_review_user = True

    if not is_review_user:
        isp = ip_info.isp.lower()
        if "google" in isp or "apple" in isp:
            is_review_user = True

    if not is_review_user:
        agent_lower = agent.lower()
        is_device_check = "pad" in agent_lower or "tab" in agent_lower or "pixel" in agent_lower or "oneplus" in agent_lower or "google" in agent_lower
        is_country_check = ip_info.country in ["美国", "印度", "菲律宾"]
        if is_device_check and is_country_check:
            is_review_user = True

    if is_review_user:
        if not black_white_ip:
            black_white_ip = BlackWhiteIp(
                ip=ip_info.ip,
                status=BlackWhiteStatus.REVIEW,
                remarks=f"用户{user_id}注册IP归属ISP为{ip_info.isp}",
            )
            db.add(black_white_ip)
        if not black_white_device:
            black_white_device = BlackWhiteDevice(
                device_id=device_id,
                status=BlackWhiteStatus.REVIEW,
                remarks=f"用户{user_id}注册IP国家为[{ip_info.country}],设备为[{agent}]",
            )
            db.add(black_white_device)
        if not black_white_user:
            black_white_user = BlackWhiteUser(
                user_id=user_id,
                status=BlackWhiteStatus.REVIEW,
                remarks=f"注册IP国家为[{ip_info.country}],ISP为{ip_info.isp},设备为[{agent}]",
            )
            db.add(black_white_user)
        return True

    return is_review_user


async def _create_user(request: Request, db: AsyncSession, source: LoginSource, google_user: Optional[GoogleIdentity] = None) -> User:
    """Create a new user in the database."""
    device_id, package_name = source.device_id, source.package_name
    agent = request.headers.get("user-agent", "")
    requested_language = (request.headers.get("user-languageCode") or "").strip().lower()
    language_code, language_name = PROFILE_LANGUAGES.get(requested_language, PROFILE_LANGUAGES["en"])
    user_id = random.randint(1000000, 9999999) + 80000000
    await _check_login_user(db, user_id)
    ip_info = await asyncio.to_thread(ip_location.get_ip_location, source.ip)
    
    # Check if package_name exists in app_list
    result = await db.execute(select(AppList).where(AppList.package_name == package_name))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Invalid package_name")
    
    is_review = await _check_review_user(db, user_id, device_id, agent, ip_info)

    agent_model = UserAgent(agent)
    if not is_review:
        result = await db.execute(
            select(AppReview).where(
                AppReview.package_name == package_name,
                AppReview.app_version == agent_model.app_version,
            )
        )
        is_review = result.scalar_one_or_none() is not None

    if google_user:
        nickname = google_user.nickname if google_user.nickname else _random_male_nickname()
        google_id = google_user.subject
        email = google_user.email
        avatar = google_user.avatar
    else:
        nickname = _random_male_nickname()
        google_id = None
        email = None
        avatar = _random_male_avatar()

    user = User(
        user_id=user_id,
        device_id=device_id,
        package_name=package_name,
        ip=ip_info.ip,
        country=ip_info.country_en,
        nickname=nickname,
        google_id=google_id,
        email=email,
        avatar=avatar,
        agent=agent,
        language_name=language_name,
        language_code=language_code,
        is_review=is_review,
        is_real=True,
        is_anchor=False,
    )
    db.add(user)
    await grant_welcome_reward(db, user)
    return user


async def _get_user_counts(db: AsyncSession, user_id: int) -> dict:
    # 修复：原来用 asyncio.gather 在同一个 AsyncSession 上并发执行 3 个查询，
    # AsyncSession 非任务安全，高并发下会随机报错；改为单条 SQL 一次往返。
    follow_count = select(func.count()).select_from(UserFollow).where(UserFollow.user_id == user_id).scalar_subquery()
    fans_count = select(func.count()).select_from(UserFollow).where(UserFollow.follow_user_id == user_id).scalar_subquery()
    like_count = select(func.count()).select_from(UserLike).where(UserLike.like_user_id == user_id).scalar_subquery()
    result = await db.execute(
        select(
            follow_count.label("follow_count"),
            fans_count.label("fans_count"),
            like_count.label("like_count"),
        )
    )
    row = result.one()
    return {
        "follow_count": row.follow_count,
        "fans_count": row.fans_count,
        "like_count": row.like_count,
    }


async def _update_login_review(request: Request, db: AsyncSession, source: LoginSource, user: User) -> None:
    await _check_login_user(db, user.user_id)
    agent = request.headers.get("user-agent", "")
    ip_info = await asyncio.to_thread(ip_location.get_ip_location, source.ip)
    is_review = await _check_review_user(db, user.user_id, source.device_id, agent, ip_info)

    agent_model = UserAgent(agent)
    if not is_review:
        result = await db.execute(
            select(AppReview).where(
                AppReview.package_name == source.package_name,
                AppReview.app_version == agent_model.app_version,
            )
        )
        is_review = result.scalar_one_or_none() is not None

    user.is_review = is_review


async def _login_response(request: Request, db: AsyncSession, source: LoginSource, owner: User,
                          background_tasks: BackgroundTasks, method: str, *, registered: bool = False,
                          restored: bool = False, requested_host: tuple[int, int] | None = None,
                          device_digest: str | None = None):
    host = None
    target = owner
    if not registered:
        if owner.is_anchor and await hosting_binding(db, owner):
            raise HTTPException(401, 'Sign in with the original account')
        owner, host, binding = await lock_login_pair(db, owner)
        if owner is None:
            raise HTTPException(401, 'Login session is no longer active')
        if restored:
            # The restore key belongs to the original account, but an active
            # session can live on either side of the pair.
            if not owner.login_session_id and not (host and host.login_session_id):
                raise invalid_proof()

        await _update_login_review(request, db, source, owner)
        target = owner
        if (host and binding.status in HOST_INCOME_STATES
                and not (owner.is_anchor or owner.is_review or host.is_review)):
            await _check_login_user(db, host.user_id)
            target = host
        if requested_host is not None and (target is owner or (target.id, target.user_id) != requested_host):
            raise HTTPException(401, "Host sign-in is unavailable")
        if method == "password":
            await bind_verified_account(db, owner, source.device_id, device_digest)
        if not restored:
            await revoke_restore_key(db, owner.id)

    # Store with the login account even if the session opens as the linked host.
    record_client_app_version(owner, request.headers.get("user-agent", ""))
    owner.last_login_time = int(time())
    if target is not owner:
        # The admin anchor list represents the profile that receives the
        # session. Mirror the login snapshot there as well; the credential
        # owner remains the canonical account for authentication.
        target.last_login_time = owner.last_login_time
        target.last_app_version = owner.last_app_version
        target.last_app_build_number = owner.last_app_build_number
        target.last_app_version_reported_at = owner.last_app_version_reported_at
        if not target.package_name:
            target.package_name = owner.package_name
    revoked = clear_identity_sessions(owner, host)
    session_id = uuid4().hex
    target.login_session_id = session_id
    user_id, is_anchor, is_real = target.user_id, target.is_anchor, target.is_real
    token = create_token({"sub": str(user_id), "sid": session_id})
    if registered:
        await db.flush()
    user_dict = target.to_dict()
    user_dict["do_not_disturb_until"] = (target.do_not_disturb_until or 0
                                         if registered else target.do_not_disturb_until)
    user_dict.update(await _get_user_counts(db, user_id))
    user_dict.update({'has_legacy_linked_profile': False, 'has_host_income': False}
                     if registered else await identity_flags(db, target))
    if registered:
        enroll_acquisition(db, request, target, method)
    session = {"accessToken": token, "user": user_dict}
    if host:
        session["alternateUserId"] = owner.user_id if target is host else host.user_id
    await db.commit()
    for uid, previous_session in revoked:
        await ws_manager.revoke_session(uid, previous_session)
    schedule_user_activity(background_tasks, user_id, is_anchor, is_real)
    log_event(logger, logging.INFO, "auth.register" if registered else "auth.login",
              login_method=method, user_id=user_id)
    return {"code": 200, "data": session}


@router.post("/auth/loginGoogle")
async def login_google(request: Request, data: GoogleUserInfo, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db, scope="function")):
    """Verify the Google identity before resolving or upgrading a device account."""
    await _login_source(request, db)
    digest = credential_digest(request.headers)
    # Do not hold database connections or device locks during provider calls.
    await db.rollback()
    try:
        identity = await asyncio.to_thread(verify_google_identity, data.access_token)
    except GoogleIdentityInvalid as exc:
        log_event(logger, logging.WARNING, "auth.google_credential_rejected", reason=exc.reason)
        raise HTTPException(401, "Invalid Google sign-in credential") from None
    except GoogleIdentityUnavailable:
        log_event(logger, logging.WARNING, "auth.google_verification_unavailable")
        raise HTTPException(503, "Google sign-in is temporarily unavailable") from None

    # Recheck the blacklist after the external verification, under the device lock.
    device_id = _device_id(request)
    for attempt in range(2):
        await lock_device_login(db, device_id)
        source = await _login_source(request, db)
        user = await db.scalar(select(User).where(User.google_login_subject == identity.subject).with_for_update())
        if user is None:
            # Do not silently choose between duplicate legacy identities.
            legacy = (await db.scalars(select(User).where(User.google_id == identity.subject)
                                      .order_by(User.id).limit(2).with_for_update())).all()
            if len(legacy) > 1 or (legacy and legacy[0].google_login_subject not in (None, '', identity.subject)):
                log_event(logger, logging.WARNING, "auth.google_duplicate_legacy_subject")
                raise HTTPException(409, "This Google account requires account recovery")
            user = legacy[0] if legacy else None
        registered = False
        if user is not None:
            await bind_verified_account(db, user, source.device_id, digest)
        else:
            user = await default_account(db, source.device_id, lock=True)
            if user is None:
                user = await _create_user(request, db, source, identity)
                registered = True
            else:
                await _check_login_user(db, user.user_id)
                if not matches_local_credential(user, digest):
                    raise HTTPException(409, GOOGLE_PROOF_REQUIRED)
                if has_google_identity(user):
                    raise HTTPException(409, GOOGLE_ALREADY_LINKED)
                # Keep the original profile and all its data; only attach the identity.
                user.google_id = identity.subject
            bind_default(user, source.device_id, digest)
        user.google_login_subject = identity.subject
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            if attempt or not await db.scalar(select(User.id).where(User.google_login_subject == identity.subject)):
                raise
            # Another device just claimed this Google identity. Resolve it as
            # an existing account; never move either device's default binding.
            await db.rollback()
            continue
        return await _login_response(request, db, source, user, background_tasks, "google", registered=registered)


@router.post("/auth/loginGuest")
async def login_guest(
    request: Request, background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Open the device default, allowing same-device recovery only for pure guests."""
    await lock_device_login(db, _device_id(request))
    source = await _login_source(request, db)
    digest = credential_digest(request.headers)
    user = await default_account(db, source.device_id, lock=True)
    registered = user is None
    recovered_user_id = None
    if registered:
        user = await _create_user(request, db, source)
    else:
        await _check_login_user(db, user.user_id)
        if not matches_local_credential(user, digest):
            if digest is None:
                if user.password or has_google_identity(user):
                    # Legacy clients do not have a device credential. Keep the
                    # password/Google recovery path for them instead of making
                    # the device-id alone a silent account sign-in.
                    raise HTTPException(409, RECOVERY_REQUIRED)
                if user.login_device_credential_digest:
                    raise HTTPException(409, GUEST_UPDATE_REQUIRED)
            # A current client supplied an installation credential. Re-enroll
            # it even when the account also has a password or Google identity;
            # those accounts must not lose the one-click path after an app-data
            # restore or credential rotation.
            # The new credential is enrolled in the same transaction as the
            # session, and default_account already restricted this to the
            # account selected for this device.
            recovered_user_id = user.user_id
    bind_default(user, source.device_id, digest)
    await db.flush()
    result = await _login_response(request, db, source, user, background_tasks, "guest", registered=registered)
    if recovered_user_id is not None:
        log_event(logger, logging.INFO, "auth.device_credential_reenrolled", user_id=recovered_user_id)
    return result


@router.post("/auth/loginPassword")
async def login_password(request: Request, data: PasswordLoginRequest, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db, scope="function")):
    """Verify the password; only enroll the account when the device is available to it."""
    await lock_device_login(db, _device_id(request))
    source = await _login_source(request, db)
    digest = credential_digest(request.headers)
    requested = await db.scalar(select(User).where(User.user_id == data.user_id))
    if requested is None:
        raise HTTPException(401, "User not found")
    binding = await hosting_binding(db, requested)
    requested_host = None
    if binding is not None:
        # A historical host number is an alias for the original account's
        # password. Lock the credential owner before locking the host row.
        requested_host = (requested.id, data.user_id)
        owner = await db.get(User, binding.account_id, with_for_update=True, populate_existing=True)
        if owner is None or owner.user_id != binding.user_id:
            raise HTTPException(401, "Invalid password")
    else:
        owner = await locked_user(db, data.user_id)
    if owner is None or not owner.password or not verify_password(data.password, owner.password):
        raise HTTPException(401, "Invalid password")

    return await _login_response(request, db, source, owner, background_tasks, "password",
                                 requested_host=requested_host, device_digest=digest)


@router.post('/auth/switchIdentity', include_in_schema=False)
async def switch_identity():
    # Older clients may still show a cached switch button. Never rotate their session.
    raise HTTPException(410, 'Account identity switching has been retired')


@router.post("/auth/logout")
async def logout(authorization: str | None = Header(None), db: AsyncSession = Depends(get_db, scope="function")):
    owner, host, _, _ = await lock_identity_session(db, authorization)
    await revoke_restore_key(db, owner.id)
    revoked = clear_identity_sessions(owner, host)
    await db.commit()
    for uid, sid in revoked:
        await ws_manager.revoke_session(uid, sid)
    return {"code": 200}
