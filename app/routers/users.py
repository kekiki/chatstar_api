"""
User information routes.
"""

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import false, func, select, delete, or_
from sqlalchemy.orm import load_only
from pydantic import BaseModel, StrictInt
from starlette.datastructures import UploadFile

import logging
import random
import datetime
import re
from hashlib import blake2b
from time import time
from typing import Annotated, Literal, Optional
from uuid import uuid4

from app.account_deletion import remove_account
from app.activity import schedule_user_activity
from app.ai_settings import get_ai_settings
from app.avatar_moderation import set_profile_avatar
from app.call_fees import call_price, initial_debit
from app.chat_delivery import is_ai_anchor
from app.client_app_version import record_client_app_version
from app.database import get_db, get_db_readonly
from app.host_identity import host_party, identity_flags, paired_user_filter
from app.host_settlement import HOST_EXIT_STATES, host_status_not_in, not_managed_host
from app.ip_location.country_names import (
    country_filter_labels, english_country_name, profile_country_choices, profile_country_code,
)
from app.logging_config import log_event
from app.localized_text import LANGUAGE_HEADER
from app.online_status import BUSY, LIVE, OFFLINE, ONLINE, PUSH_REACHABLE
from app.presence import get_user_online_statuses
from app.party import get_party_settings
from app.profile_album import (
    ALBUM_UPLOAD_LIMIT, album_filter, album_items, album_media_dict, album_order,
    lock_album_owner, remember_existing_album_item, reorder_album, store_album_upload,
)
from app.profile_languages import PROFILE_LANGUAGES
from app.profile_regions import ProfileRegion, profile_region_matches
from app.models import HostApplication, Media, User, UserFollow, UserLike, GiftRecord, Gift, UserUpload
from app.schemas import GoogleAttribution, GoogleTranslateRequest, DeleteAccountWithAccountPasswordRequest, SetPasswordRequest, UpdateFirebaseTokenRequest, UpdateUserInfoRequest
from app.security import current_user, current_user_readonly, get_hash, verify_password
from app.security.android_restore import begin_auth_write, lock_current_session, revoke_restore_key
from app.security.identity_session import lock_identity_session, lock_login_pair
from app.translator import Translator
from app.r2_client import get_r2_client
from app.user_uploads import DIRECT_UPLOAD_GRACE_SECONDS
from app.ws_manager import ws_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["users"])

# The country picker is localized to the interface language, not the profile language.
_INTERFACE_LOCALES = {"en", "id", "ar", "th", "vi", "hi", "fil", "es", "pt", "tr", "zh"}
_PROFILE_TAG_LIMIT = 20
_INVALID_PROFILE_TAG = re.compile(r"[,，\x00-\x1f\x7f-\x9f\u2028\u2029]")


async def _edit_profile_tag(db: AsyncSession, user: User, add: str | None, remove: str | None):
    if add is not None:
        if remove is not None or not add.strip() or _INVALID_PROFILE_TAG.search(add):
            raise HTTPException(status_code=422, detail="Add or remove one tag at a time")
        add = add.strip()

    # Work against the current value under a row lock, so simultaneous edits on
    # different devices don't replace one another. Keep the public CSV format.
    await db.refresh(user, attribute_names=["tags"], with_for_update=True)
    tags = [tag for part in (user.tags or "").split(",") if (tag := part.strip())]
    if add is not None:
        if any(tag.lower() == add.lower() for tag in tags):
            raise HTTPException(status_code=409, detail="Tag already exists")
        if len(set(tags)) >= _PROFILE_TAG_LIMIT:
            raise HTTPException(status_code=409, detail="Profile tag limit reached")
        tags.append(add)
    elif remove is not None:
        removed_tag = remove.strip()
        tags = [tag for tag in tags if tag != removed_tag]
    user.tags = ",".join(tags)

@router.get("/user/info")
async def get_user_info(user: User = Depends(current_user_readonly),
                        db: AsyncSession = Depends(get_db_readonly, scope="function")):
    """Get current user information."""
    statuses = await get_user_online_statuses(db, [user])
    return {"code": 200, "data": user.to_dict() | {
        "online_status": statuses[user.user_id], "do_not_disturb_until": user.do_not_disturb_until,
        **await identity_flags(db, user),
    }}

@router.get("/user/profileCountries")
async def get_profile_countries(
    locale: str = Query("en", max_length=16),
    user: User = Depends(current_user_readonly),
):
    """List selectable profile countries in the requested interface language."""
    return {"code": 200, "data": {
        "current_code": profile_country_code(user.country or ""),
        "countries": profile_country_choices(locale if locale in _INTERFACE_LOCALES else "en"),
    }}


@router.post("/user/reportAppVersion")
async def report_app_version(request: Request, authorization: str | None = Header(None),
                             db: AsyncSession = Depends(get_db, scope="function")):
    """Accept a version report from an app opening with a saved session."""
    owner, _, _, _ = await lock_identity_session(db, authorization)
    record_client_app_version(owner, request.headers.get("user-agent", ""))
    return {"code": 200}


@router.post("/user/updateInfo")
async def update_user_info(data: UpdateUserInfoRequest, background_tasks: BackgroundTasks, user: User = Depends(current_user),
                           db: AsyncSession = Depends(get_db, scope="function")):
    """Update current user information."""
    country = None
    if data.country_code is not None:
        code = profile_country_code(data.country_code.upper())
        if not code:
            raise HTTPException(status_code=422, detail="Unknown profile country code")
        country = english_country_name(code)
    language = None
    if data.language_code is not None:
        language = PROFILE_LANGUAGES.get(data.language_code.lower())
        if language is None:
            raise HTTPException(status_code=422, detail="Unsupported profile language code")
    if data.call_price is not None:
        await db.refresh(user, attribute_names=["is_anchor"], with_for_update=True)
        if not user.is_anchor:
            raise HTTPException(status_code=403, detail="Only anchors can change their call price")
    if data.add_tag is not None or data.remove_tag is not None:
        await _edit_profile_tag(db, user, data.add_tag, data.remove_tag)

    avatar_status = await set_profile_avatar(db, user, data.avatar, background_tasks) if data.avatar else None
    if data.nickname:
        user.nickname = data.nickname
    if data.birthday:
        user.birthday = data.birthday
    if data.gender is not None:
        user.gender = data.gender
    if country is not None:
        user.country = country
    if language is not None:
        user.language_code, user.language_name = language
    if data.call_price is not None:
        user.call_price = data.call_price
    if data.do_not_disturb is not None:
        user.do_not_disturb_until = int(time()) + 86400 if data.do_not_disturb else 0
        if data.do_not_disturb and user.is_anchor:
            from app.host_appointments import clear_host_wait

            await db.flush()  # Preserve the User → booking lock order.
            await clear_host_wait(db, user.id)
    statuses = await get_user_online_statuses(db, [user])
    return {"code": 200, "data": user.to_dict() | {
        "online_status": statuses[user.user_id], "do_not_disturb_until": user.do_not_disturb_until,
        **await identity_flags(db, user),
        **({"avatar_review_status": avatar_status} if avatar_status else {}),
    }}

class AlbumOrder(BaseModel):
    media_ids: list[StrictInt]


@router.get("/user/album")
async def get_album(response: Response, user: User = Depends(current_user_readonly),
                    db: AsyncSession = Depends(get_db_readonly, scope="function")):
    response.headers['Cache-Control'] = 'private, no-store'
    return {"code": 200, "data": [album_media_dict(item, can_view_vip=True)
                                  for item in await album_items(db, user.user_id)]}


@router.post("/user/album")
async def upload_album(request: Request, response: Response, is_video: bool, is_vip: bool,
                       user: User = Depends(current_user),
                       db: AsyncSession = Depends(get_db, scope="function")):
    # Authenticate and reject oversized bodies before parsing the file.
    size = request.headers.get('content-length', '')
    if not size.isascii() or not size.isdecimal() or len(size) > 10:
        raise HTTPException(status_code=411, detail='Content-Length is required')
    if int(size) > ALBUM_UPLOAD_LIMIT:
        raise HTTPException(status_code=413, detail='Profile album upload is too large')
    async with request.form(max_files=1, max_fields=0) as form:
        file = form.get('file')
        if not isinstance(file, UploadFile):
            raise HTTPException(status_code=422, detail='An album file is required')
        media = await store_album_upload(db, file, user=user, is_video=is_video, is_vip=is_vip)
    db.add(media)
    await db.flush()
    response.headers['Cache-Control'] = 'private, no-store'
    return {"code": 200, "data": album_media_dict(media, can_view_vip=True)}


@router.put("/user/album/order")
async def save_album_order(data: AlbumOrder, response: Response,
                           user: User = Depends(current_user),
                           db: AsyncSession = Depends(get_db, scope="function")):
    items = await reorder_album(db, user.user_id, data.media_ids)
    response.headers['Cache-Control'] = 'private, no-store'
    return {"code": 200, "data": [album_media_dict(item, can_view_vip=True) for item in items]}


@router.delete("/user/album/{media_id}")
async def delete_album_item(media_id: int, user: User = Depends(current_user),
                            db: AsyncSession = Depends(get_db, scope="function")):
    await lock_album_owner(db, account_id=user.id, user_id=user.user_id, session_id=user.login_session_id)
    removed = await db.scalar(delete(Media).where(
        Media.id == media_id, Media.user_id == user.user_id, album_filter(),
    ).returning(Media))
    if removed is None:
        raise HTTPException(status_code=404, detail='Profile album item not found')
    # Preserve ownership for account cleanup even after the album entry has been hidden.
    await remember_existing_album_item(db, user.id, removed)
    return {"code": 200}


@router.get("/user/uploadUrl")
async def get_upload_url(response: Response, background_tasks: BackgroundTasks,
                         authorization: str | None = Header(None),
                         suffix: str = Query('png', pattern=r'^[A-Za-z0-9]{1,16}$'),
                         db: AsyncSession = Depends(get_db, scope="function")):
    """Issue a PUT for an avatar or chat attachment and record ownership before returning it."""
    user = await lock_current_session(db, authorization)
    r2_client = get_r2_client()
    key = f'users/{uuid4()}.{suffix}'
    expires_in = 3600
    result = r2_client.presign_user_upload(key, expires_in)
    db.add(UserUpload(owner_account_id=user.id, bucket=r2_client.bucket_name, object_key=key,
                      private_storage=False, delete_after=int(time()) + expires_in + DIRECT_UPLOAD_GRACE_SECONDS))
    response.headers['Cache-Control'] = 'private, no-store'
    schedule_user_activity(background_tasks, user.user_id, user.is_anchor, user.is_real)
    return {"code": 200, "data": result}


@router.post("/user/googleAttribution")
async def set_user_attribution(
    attribution: GoogleAttribution,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Set user attribution."""
    user.install_referrer = attribution.install_referrer
    user.referrer_click_timestamp_seconds = attribution.referrer_click_timestamp_seconds
    user.install_begin_timestamp_seconds = attribution.install_begin_timestamp_seconds
    user.referrer_click_timestamp_server_seconds = attribution.referrer_click_timestamp_server_seconds
    user.install_begin_timestamp_server_seconds = attribution.install_begin_timestamp_server_seconds
    user.install_version = attribution.install_version
    user.google_play_instant = attribution.google_play_instant
    return {"code": 200, "msg": "success"}


@router.post("/user/setPassword")
async def set_password(data: SetPasswordRequest, authorization: str | None = Header(None), db: AsyncSession = Depends(get_db, scope="function")):
    """Set user password and invalidate old restore credentials."""
    user, _, _, _ = await lock_identity_session(db, authorization)
    await revoke_restore_key(db, user.id)
    user.password = get_hash(data.password)
    return {"code": 200, "data": {"message": "Password set successfully"}}

async def _finish_account_deletion(db, user, host, background_tasks, login_method):
    for user_id, session_id in await remove_account(db, user, host):
        background_tasks.add_task(ws_manager.revoke_session, user_id, session_id)
    log_event(logger, logging.INFO, "user.account_delete_requested", user_id=user.user_id, login_method=login_method)
    return {"code": 200, "data": {"message": "Account deleted successfully"}}


@router.post("/user/deleteAccount")
async def delete_account(background_tasks: BackgroundTasks, authorization: str | None = Header(None),
                         db: AsyncSession = Depends(get_db, scope="function")):
    """Delete the current user's account."""
    user, host, _, _ = await lock_identity_session(db, authorization)
    return await _finish_account_deletion(db, user, host, background_tasks, 'session')


@router.post("/user/deleteAccountWithAccountPassword")
async def delete_account_with_account_password(data: DeleteAccountWithAccountPasswordRequest,
                                               background_tasks: BackgroundTasks,
                                               db: AsyncSession = Depends(get_db, scope="function")):
    """Delete account with user_id and password."""
    await begin_auth_write(db)
    result = await db.execute(select(User).where(User.user_id == data.username).with_for_update())
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.password or not verify_password(data.password, user.password):
        raise HTTPException(status_code=401, detail="Invalid password")
    user, host, _ = await lock_login_pair(db, user)
    return await _finish_account_deletion(db, user, host, background_tasks, 'password')


@router.post("/user/updateFirebaseToken")
async def update_firebase_token(data: UpdateFirebaseTokenRequest, background_tasks: BackgroundTasks,
                                authorization: str | None = Header(None),
                                db: AsyncSession = Depends(get_db, scope="function")):
    """Register Android push for the current login, or clear it with an empty token."""
    user = await lock_current_session(db, authorization)
    user.firebase_token = data.firebase_token or None
    schedule_user_activity(background_tasks, user.user_id, user.is_anchor, user.is_real)
    return {"code": 200, "data": {"message": "update successfully"}}

@router.post("/user/translate")
async def translate(data: GoogleTranslateRequest, user: User = Depends(current_user_readonly)):
    """Translate text using Google Translate"""
    translator = Translator()
    res = await translator.translate(data.text, tl=data.target_language)
    return {"code": 200, "data": res}

@router.get("/party/config")
async def party_config(
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
):
    """Return the public Party switch without exposing per-video overrides."""
    settings = await get_party_settings(db, user.package_name)
    visible = bool(settings["enabled"] and not user.is_anchor and not user.is_review)
    return {"code": 200, "data": {
        "enabled": visible,
        "show_real_online": bool(settings["show_real_online"]),
        "show_recorded": bool(settings["show_recorded"]),
    }}


@router.get("/user/getUsers")
async def get_users(
    response: Response,
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
    sort_by: Literal["like_count", "created_time", "follow_count", "fans_count"] = Query(
        default="like_count", description="Legacy parameter; results are randomized within presence groups"
    ),
    country: Optional[str] = Query(default=None, description="Filter by country"),
    preferred_region: ProfileRegion | None = Query(
        default=None, description="Rank this profile region first without filtering out others",
    ),
    language_code: Optional[str] = Query(default=None, description="Filter by language code"),
    is_live: Optional[bool] = Query(default=None, description="Filter by is live"),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
):
    party_settings = await get_party_settings(db, user.package_name) if is_live else None
    if is_live and (user.is_anchor or user.is_review or not party_settings["enabled"]):
        response.headers["Cache-Control"] = "private, no-store"
        return {"code": 200, "data": {"items": [], "total": 0, "page": page,
                "page_size": page_size, "total_pages": 0}}
    conds = [User.is_anchor == False] if user.is_anchor else [User.is_anchor == True]
    conds.append(~paired_user_filter(user.user_id, User.user_id))
    # Final settlement may clear is_anchor; don't rediscover the account as a regular user.
    conds.append(host_status_not_in(User, HOST_EXIT_STATES))
    if user.is_review:
        conds.append(User.is_review == True)
    if country:
        conds.append(User.country.in_(country_filter_labels(country)))
    if language_code:
        conds.append(User.language_code == language_code)

    # Resolve presence for all matching users before taking a page. Only load the
    # fields needed for presence here; full profiles and media are loaded per page.
    has_live_media = select(Media.id).where(
        Media.user_id == User.user_id, Media.is_video.is_(True), Media.video_type != 0,
    ).exists()
    in_preferred_region = profile_region_matches(preferred_region) if preferred_region else false()
    candidates = (await db.execute(select(User, has_live_media, in_preferred_region).options(load_only(
        User.user_id, User.is_anchor, User.is_real, User.fans_count,
        User.firebase_token, User.login_session_id, User.do_not_disturb_until,
    )).where(*conds))).all()
    statuses = await get_user_online_statuses(
        db, [candidate for candidate, _, _ in candidates],
        live_media_user_ids={candidate.user_id for candidate, has_media, _ in candidates if has_media},
    )
    connected_online_ids = {
        candidate.user_id for candidate, _, _ in candidates
        if statuses[candidate.user_id] == ONLINE and not is_ai_anchor(candidate)
    }

    def presence_group(uid: int) -> int:
        status = statuses[uid]
        if status == BUSY or uid in connected_online_ids:
            return 0
        if status == PUSH_REACHABLE:
            return 1
        return 3 if status == OFFLINE else 2

    preferred_ids = {candidate.user_id for candidate, _, preferred in candidates if preferred}

    def discovery_group(uid: int) -> tuple[bool, int]:
        return uid not in preferred_ids, presence_group(uid)

    # A viewer-specific daily random rank keeps page membership stable while
    # the eligible users and their region and presence groups stay the same.
    seed = f"{user.user_id}:{int(time()) // 86400}:".encode()
    candidate_by_id = {candidate.user_id: candidate for candidate, _, _ in candidates}

    def party_visible(uid: int, status: int) -> bool:
        if not is_live:
            return True
        candidate = candidate_by_id[uid]
        if candidate.is_real:
            return bool(party_settings["show_real_online"] and status == ONLINE)
        return bool(party_settings["show_recorded"] and status in (ONLINE, LIVE))

    ordered_ids = sorted(
        (uid for uid, status in statuses.items() if party_visible(uid, status)),
        key=lambda uid: (*discovery_group(uid), blake2b(seed + str(uid).encode(), digest_size=8).digest(), uid),
    )
    total = len(ordered_ids)
    offset = (page - 1) * page_size
    anchor_user_ids = ordered_ids[offset:offset + page_size]
    if not anchor_user_ids:
        return {
            "code": 200,
            "data": {
                "items": [],
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": (total + page_size - 1) // page_size,
            },
        }

    # Refreshes can reshuffle a page without moving users across page boundaries.
    random.shuffle(anchor_user_ids)
    anchor_user_ids.sort(key=discovery_group)
    anchors_by_id = {anchor.user_id: anchor for anchor in await db.scalars(
        select(User).where(User.user_id.in_(anchor_user_ids))
    )}
    followed_result = await db.execute(
        select(UserFollow.follow_user_id).where(
            UserFollow.user_id == user.user_id,
            UserFollow.follow_user_id.in_(anchor_user_ids),
        )
    )
    followed_ids = set(followed_result.scalars().all())

    liked_result = await db.execute(
        select(UserLike.like_user_id).where(
            UserLike.user_id == user.user_id,
            UserLike.like_user_id.in_(anchor_user_ids),
        )
    )
    liked_ids = set(liked_result.scalars().all())

    response.headers['Cache-Control'] = 'private, no-store'
    media_result = await db.execute(
        select(Media).where(Media.user_id.in_(anchor_user_ids), album_filter()).order_by(*album_order())
    )
    media_map: dict[int, list] = {}
    for media in media_result.scalars().all():
        media_map.setdefault(media.user_id, []).append(media)
    party_media_map: dict[int, Media] = {}
    if is_live:
        party_result = await db.execute(select(Media).where(
            Media.user_id.in_(anchor_user_ids), Media.is_video.is_(True), Media.video_type != 0,
            or_(Media.url != "", Media.object_key != ""),
        ).order_by(Media.id))
        for media in party_result.scalars().all():
            party_media_map.setdefault(media.user_id, media)

    viewer_is_vip = user.is_vip
    items = []
    for anchor_id in anchor_user_ids:
        anchor = anchors_by_id.get(anchor_id)
        if anchor is None:
            continue
        anchor_dict = anchor.to_dict()
        anchor_dict["is_hot"] = anchor.fans_count > 100
        anchor_dict["is_new"] = anchor.created_time is not None and anchor.created_time > int((datetime.datetime.now() - datetime.timedelta(days=90)).timestamp())

        media_items = media_map.get(anchor.user_id, [])
        anchor_dict["media_list"] = [album_media_dict(m, can_view_vip=viewer_is_vip)
                                     for m in media_items]
        if is_live:
            anchor_dict["party_media_id"] = (party_media_map.get(anchor.user_id).id
                                             if party_media_map.get(anchor.user_id) is not None else None)

        anchor_dict["online_status"] = statuses[anchor.user_id]

        anchor_dict["is_followed"] = anchor.user_id in followed_ids
        anchor_dict["is_liked"] = anchor.user_id in liked_ids
        items.append(anchor_dict)

    return {
        "code": 200,
        "data": {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
        },
    }

@router.get("/user/getUserDetail")
async def get_user_detail(
    user_id: int,
    response: Response,
    preview: bool = False,
    current_user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
    language: Annotated[str | None, Header(alias=LANGUAGE_HEADER)] = None,
):
    if preview and user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="Only your own profile can be previewed")
    response.headers['Cache-Control'] = 'private, no-store'
    result = await db.execute(select(User).where(User.user_id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    viewer_is_vip = not preview and current_user.is_vip
    media_list = [album_media_dict(item, can_view_vip=viewer_is_vip)
                  for item in await album_items(db, user.user_id)]
    has_live_media = (await db.scalar(select(Media.id).where(
        Media.user_id == user.user_id, Media.is_video.is_(True), Media.video_type != 0,
    ).limit(1))) is not None

    gift_result = await db.execute(
        select(
            GiftRecord.gift_id,
            Gift.gift_name,
            Gift.gift_icon,
            Gift.gift_price,
            GiftRecord.receiver_id,
            func.count(GiftRecord.id).label("num"),
        )
        .join(Gift, Gift.id == GiftRecord.gift_id)
        .where(GiftRecord.receiver_id == user.user_id)
        .group_by(
            GiftRecord.gift_id,
            Gift.gift_name,
            Gift.gift_icon,
            Gift.gift_price,
            GiftRecord.receiver_id,
        ).order_by(Gift.gift_price.desc())
    )
    gift_map: dict[int, list] = {}
    for gift_id, gift_name, gift_icon, gift_price, receiver_id, gift_num in gift_result.all():
        gift = Gift(
            id=gift_id,
            gift_name=gift_name,
            gift_icon=gift_icon,
            gift_price=gift_price,
        )
        gift_dict = gift.to_dict(language)
        gift_dict["num"] = gift_num
        gift_map.setdefault(receiver_id, []).append(gift_dict)

    followed_result = await db.execute(
        select(UserFollow.follow_user_id).where(
            UserFollow.user_id == current_user.user_id,
            UserFollow.follow_user_id == user.user_id,
        )
    )
    followed_ids = set(followed_result.scalars().all())

    liked_result = await db.execute(
        select(UserLike.like_user_id).where(
            UserLike.user_id == current_user.user_id,
            UserLike.like_user_id == user.user_id,
        )
    )
    liked_ids = set(liked_result.scalars().all())
    
    anchor_dict = user.to_dict()
    anchor_dict["media_list"] = media_list
    anchor_dict["gift_list"] = gift_map.get(user.user_id, [])
    anchor_dict["is_hot"] = user.fans_count > 10000
    anchor_dict["is_new"] = user.created_time is not None and user.created_time > int((datetime.datetime.now() - datetime.timedelta(days=30)).timestamp())
    anchor_dict["is_followed"] = user.user_id in followed_ids
    anchor_dict["is_liked"] = user.user_id in liked_ids

    statuses = await get_user_online_statuses(db, [user], live_media_user_ids={user.user_id} if has_live_media else set())
    anchor_dict["online_status"] = statuses[user.user_id]

    return {"code": 200, "data": anchor_dict}


class AibCandidateRequest(BaseModel):
    supports_realtime: bool = False
    call_protocol: int = 1
    peer_id: int | None = None


def _aib_candidate_data(user: User, mode: str):
    return {
        "user_id": user.user_id,
        "mode": mode,
        "nickname": user.nickname or "",
        "avatar": user.resolved_avatar or "",
        "gender": user.gender,
        "is_real": bool(user.is_real),
        **({"realtime_ready": True} if mode == "realtime" else {}),
    }


async def _realtime_aib_candidates(request: Request, db: AsyncSession, caller: User,
                                  peer_id: int | None) -> list[User]:
    from app.routers import realtime_calls  # Shares the live signaling registry and eligibility query.
    from app.ws_manager import ws_manager

    if caller.is_anchor or caller.user_id in realtime_calls.sessions.active:
        return []
    # An unsolicited prompt requires a live session, not just a push token or an active host profile.
    online = ws_manager.online_user_ids() - realtime_calls.sessions.active.keys()
    if not online or (peer_id is not None and peer_id not in online):
        return []
    try:
        realtime_calls.config(request)
    except HTTPException as error:
        if error.status_code != 503:
            raise
        return []

    active_host = select(HostApplication.account_id).where(
        host_party(User), HostApplication.status == "active",
    ).correlate(User).exists()
    query = realtime_calls.eligible_realtime_peers(caller).where(
        active_host, User.user_id.in_(online),
        func.coalesce(User.do_not_disturb_until, 0) <= int(time()),
    )
    if peer_id is not None:
        query = query.where(User.user_id == peer_id)

    hosts = []
    for host in await db.scalars(query):
        if (caller.user_id in realtime_calls.sessions.active or
                host.user_id in realtime_calls.sessions.active or
                not ws_manager.is_session_online(host.user_id, host.login_session_id)):
            continue
        try:
            price = call_price(host.call_price)
        except (ValueError, OverflowError):
            continue
        if initial_debit(caller, price, False) is not None:
            hosts.append(host)
    return hosts


@router.post("/user/getAibCandidate")
async def get_aib_candidate(
    data: AibCandidateRequest,
    request: Request,
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope="function"),
):
    """Return an AIB candidate with an explicit legacy/realtime mode.

    Protocol 3 treats no eligible candidate as a normal, empty response.
    The original /user/getAibUser endpoint remains integer-only for old clients.
    """
    # EXISTS keeps one row per user without comparing PostgreSQL JSON columns
    # (e.g. welcome_reward_notice) using SELECT DISTINCT.
    has_aib_media = select(Media.id).where(
        Media.user_id == User.user_id,
        Media.video_type == 1,
        Media.is_video.is_(True),
        or_(Media.url != "", Media.object_key != ""),
    ).exists()
    normal_query = select(User).where(
        User.user_id != user.user_id,
        User.is_anchor.is_(True),
        User.is_real.is_(False),
        has_aib_media,
        not_managed_host(User),
    )
    if data.peer_id is not None:
        normal_query = normal_query.where(User.user_id == data.peer_id)
    candidates = []
    if (await get_ai_settings(db)).anchors_online:
        candidates.extend((candidate, "aib") for candidate in await db.scalars(normal_query))
    if data.supports_realtime and data.call_protocol >= 2:
        realtime = await _realtime_aib_candidates(request, db, user, data.peer_id)
        candidates.extend((candidate, "realtime") for candidate in realtime)

    if not candidates:
        if data.call_protocol >= 3:
            return {"code": 200, "data": None}
        raise HTTPException(status_code=400, detail="Create call failed")

    candidate, mode = random.choice(candidates)
    return {"code": 200, "data": _aib_candidate_data(candidate, mode)}


@router.post("/user/getAibUser")
async def get_aib_user(db: AsyncSession = Depends(get_db_readonly, scope="function")):
    # AIB is the legacy playback fallback. Never choose a managed/real host
    # here: real hosts must be reached through /api/call/realtime, otherwise the
    # incoming screen can accept a real host and then fall into /api/call/prepare.
    if not (await get_ai_settings(db)).anchors_online:
        raise HTTPException(status_code=400, detail="Create call failed")
    media_result = await db.execute(
        select(Media)
        .join(User, User.user_id == Media.user_id)
        .where(
            Media.video_type == 1,
            Media.is_video.is_(True),
            or_(Media.url != "", Media.object_key != ""),
            User.is_anchor.is_(True),
            User.is_real.is_(False),
            not_managed_host(User),
        )
    )
    medias = media_result.scalars().all()
    if len(medias) <= 0:
        raise HTTPException(status_code=400, detail="Create call failed")

    media = random.choice(medias)
    return {"code": 200, "data": media.user_id}
