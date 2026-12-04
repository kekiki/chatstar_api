"""
Authentication routes: register and login.
"""

import asyncio
import hashlib
import logging
import random
from dataclasses import dataclass
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from faker import Faker

from app.activity import schedule_user_activity
from app.database import get_db
from app.logging_config import log_event
from app.ip_location import IPLocationResult, ip_location
from app.models import AppList, AppReview, BlackWhiteDevice, BlackWhiteIp, BlackWhiteUser, User, UserFollow, UserLike
from app.models.black_white import BlackWhiteStatus
from app.profile_languages import PROFILE_LANGUAGES
from app.schemas import GoogleUserInfo, UserAgent, PasswordLoginRequest
from app.security import create_token, verify_password
from app.security.android_restore import begin_auth_write, lock_current_session, revoke_restore_key
from app.security.client_ip import ip_list_keys, login_client_ip
from app.security.google_identity import (
    GoogleIdentity, GoogleIdentityInvalid, GoogleIdentityUnavailable, verify_google_identity,
)
from app.ws_manager import ws_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["auth"])
fake = Faker()

MALE_AVATARS = [
    "https://static.chatstarapp.xyz/defaults/avatars/1_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/2_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/3_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/4_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/5_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/6_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/7_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/8_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/9_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/10_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/11_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/12_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/13_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/14_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/15_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/16_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/17_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/18_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/19_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/20_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/21_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/22_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/23_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/24_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/25_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/26_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/27_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/28_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/29_m.jpg",
    "https://static.chatstarapp.xyz/defaults/avatars/30_m.jpg",
]

def _random_male_nickname() -> str:
    return fake.first_name()

def _random_male_avatar() -> str:
    return random.choice(MALE_AVATARS)


@dataclass(frozen=True)
class LoginSource:
    device_id: str
    package_name: str
    ip: str


def _deny_blacklisted_login(remarks: str) -> None:
    log_event(logger, logging.INFO, "auth.login_denied", reason="blacklist")
    raise HTTPException(403, detail=remarks if remarks.strip() else "Login is not allowed")


async def _login_source(request: Request, db: AsyncSession) -> LoginSource:
    device_id = request.headers.get("device-id")
    if not device_id or not device_id.strip():
        raise HTTPException(400, "Missing device_id header")
    if len(device_id) > 64:
        raise HTTPException(400, "Invalid device_id header")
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


async def _create_user(request: Request, db: AsyncSession, source: LoginSource, google_user: Optional[GoogleIdentity] = None) -> tuple[User, dict]:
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
    )
    db.add(user)

    user_dict = user.to_dict()
    user_dict["do_not_disturb_until"] = user.do_not_disturb_until or 0
    counts = await _get_user_counts(db, user_id)
    user_dict.update(counts)

    return user, user_dict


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


async def _query_user(
    request: Request, db: AsyncSession, source: LoginSource, user: User, *, check_blacklist: bool = True,
) -> dict:
    if check_blacklist:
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
    user_dict = user.to_dict()
    user_dict["do_not_disturb_until"] = user.do_not_disturb_until
    counts = await _get_user_counts(db, user.user_id)
    user_dict.update(counts)

    return user_dict


async def _login_response(db: AsyncSession, user: User, user_dict: dict,
                          background_tasks: BackgroundTasks, method: str, *, registered: bool = False,
                          keep_restore_key: bool = False):
    user_id, is_anchor = user.user_id, user.is_anchor
    previous_session = None
    if not registered:
        # Serialize with other logins and with WebSocket registration, even across workers.
        previous_session = await db.scalar(
            select(User.login_session_id).where(User.id == user.id).with_for_update()
        )
    if not registered and not keep_restore_key:
        await revoke_restore_key(db, user.id)
    session_id = uuid4().hex
    user.login_session_id = session_id
    token = create_token({"sub": str(user_id), "sid": session_id})
    await db.commit()
    if previous_session:
        # Target the replaced session, not sockets already opened by a newer login.
        await ws_manager.revoke_session(user_id, previous_session)
    schedule_user_activity(background_tasks, user_id, is_anchor)
    log_event(logger, logging.INFO, "auth.register" if registered else "auth.login",
              login_method=method, user_id=user_id)
    return {"code": 200, "data": {"accessToken": token, "user": user_dict}}


@router.post("/auth/loginGoogle")
async def login_google(request: Request, data: GoogleUserInfo, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db, scope="function")):
    """Login or register a user using Google account."""
    await _login_source(request, db)

    # Release the read-only transaction before calling Google's OAuth endpoints.
    await db.rollback()
    try:
        identity = await asyncio.to_thread(verify_google_identity, data.access_token)
    except GoogleIdentityInvalid as exc:
        log_event(logger, logging.WARNING, "auth.google_credential_rejected", reason=exc.reason)
        raise HTTPException(401, "Invalid Google sign-in credential") from None
    except GoogleIdentityUnavailable:
        log_event(logger, logging.WARNING, "auth.google_verification_unavailable")
        raise HTTPException(503, "Google sign-in is temporarily unavailable") from None

    # A blacklist change during the external verification must also take effect.
    source = await _login_source(request, db)
    user = await db.scalar(select(User).where(User.google_login_subject == identity.subject))
    if user is not None:
        await begin_auth_write(db)
        user_dict = await _query_user(request, db, source, user)
        return await _login_response(db, user, user_dict, background_tasks, "google")

    # Do not silently choose between duplicate legacy identities. Only an
    # unambiguous legacy account can be bound after a verified Google login.
    legacy = (await db.scalars(select(User).where(User.google_id == identity.subject).limit(2))).all()
    if len(legacy) > 1:
        log_event(logger, logging.WARNING, "auth.google_duplicate_legacy_subject")
        raise HTTPException(409, "This Google account requires account recovery")

    registered = not legacy
    if registered:
        user, user_dict = await _create_user(request, db, source, identity)
    else:
        user = legacy[0]
        user_dict = await _query_user(request, db, source, user)
    user.google_login_subject = identity.subject
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        # A simultaneous first login can win the unique insert. Re-read the
        # winner from a fresh transaction before issuing a session.
        await begin_auth_write(db)
        user = await db.scalar(select(User).where(User.google_login_subject == identity.subject))
        if user is None:
            raise
        source = await _login_source(request, db)
        user_dict = await _query_user(request, db, source, user)
        registered = False
    return await _login_response(db, user, user_dict, background_tasks, "google", registered=registered)


@router.post("/auth/loginGuest")
async def login_guest(
    request: Request, background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Sign in or register a guest using the device-id request header."""
    dialect = db.get_bind().dialect.name
    await begin_auth_write(db)
    source = await _login_source(request, db)
    if dialect == "postgresql":
        # Serialize registrations for the same device across API workers.
        digest = hashlib.sha256(f"guest-login:{source.device_id}".encode()).digest()
        lock_id = int.from_bytes(digest[:8], byteorder="big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(lock_id)))

    # Reuse the oldest guest if legacy data has multiple rows for a device.
    user = await db.scalar(select(User).where(
        User.device_id == source.device_id,
        or_(User.google_id.is_(None), User.google_id == ""),
        or_(User.google_login_subject.is_(None), User.google_login_subject == ""),
    ).order_by(User.id).limit(1).with_for_update())
    if user is not None:
        user_dict = await _query_user(request, db, source, user)
        return await _login_response(db, user, user_dict, background_tasks, "guest")

    user, user_dict = await _create_user(request, db, source)
    return await _login_response(db, user, user_dict, background_tasks, "guest", registered=True)


@router.post("/auth/loginPassword")
async def login_password(request: Request, data: PasswordLoginRequest, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db, scope="function")):
    """Login using user_id and password."""
    await begin_auth_write(db)
    source = await _login_source(request, db)

    result = await db.execute(select(User).where(User.user_id == data.user_id).with_for_update())
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    if not user.password:
        raise HTTPException(status_code=401, detail="Invalid password")

    if not verify_password(data.password, user.password):
        raise HTTPException(status_code=401, detail="Invalid password")

    user_dict = await _query_user(request, db, source, user)
    return await _login_response(db, user, user_dict, background_tasks, "password")


@router.post("/auth/logout")
async def logout(authorization: str | None = Header(None), db: AsyncSession = Depends(get_db, scope="function")):
    user = await lock_current_session(db, authorization)
    user_id, previous_session = user.user_id, user.login_session_id
    await revoke_restore_key(db, user.id)
    user.login_session_id = None
    await db.commit()
    await ws_manager.revoke_session(user_id, previous_session)
    return {"code": 200}
