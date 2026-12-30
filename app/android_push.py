"""Session-bound Android push fallback via FCM HTTP v1."""
import asyncio
import json
import logging
import os
import re
from functools import lru_cache
from threading import Lock
from time import time

import google.auth
import httpx
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials
from sqlalchemy import select, update

from app import android_push_preview, database
from app.logging_config import log_event
from app.media_playback import managed_object_key, r2_public_url
from app.models import User
from app.models.user_block import UserBlock

logger = logging.getLogger(__name__)
_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
_refresh_lock = Lock()


def project_id() -> str:
    value = os.getenv('FCM_PROJECT_ID', '').strip()
    return value if re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', value) else ''


@lru_cache(maxsize=1)
def _credentials():
    raw = os.getenv('FCM_SERVICE_ACCOUNT_JSON')
    if raw:
        return Credentials.from_service_account_info(json.loads(raw), scopes=[_SCOPE])
    return google.auth.default(scopes=[_SCOPE])[0]


def _access_token() -> str:
    with _refresh_lock:
        credential = _credentials()
        # Use the credentials' expiration and refresh handling, including ADC.
        headers = {}
        credential.before_request(_AuthRequest(), 'POST', '', headers)
        return headers['authorization']


class _AuthRequest(Request):
    def __call__(self, *args, **kwargs):
        kwargs['timeout'] = 3
        return super().__call__(*args, **kwargs)


async def _send(user_id: int, kind: str, payload: dict[str, str], *, ttl: int,
                sender_id: int | None = None, chat_preview: tuple[str, str] | None = None) -> bool:
    project = project_id()
    if not project or ttl <= 0:
        return False
    try:
        async with database.AsyncSessionLocal() as db:
            query = select(User.firebase_token, User.login_session_id).where(
                User.user_id == user_id, User.firebase_token.is_not(None),
                User.firebase_token != '', User.login_session_id.is_not(None),
            )
            if sender_id is not None:
                query = query.where(
                    User.do_not_disturb_until <= int(time()),
                    ~select(UserBlock.id).where(
                        UserBlock.user_id == user_id, UserBlock.block_user_id == sender_id,
                    ).exists(),
                )
            row = (await db.execute(query)).one_or_none()
        if row is None:
            return False
        token, sid = row
        if kind == 'call' and sender_id is not None:
            try:
                async with database.AsyncSessionLocal() as db:
                    caller = (await db.execute(select(User.nickname, User.age, User.country, User.avatar).where(
                        User.user_id == sender_id))).one_or_none()
                if caller:
                    nickname, age, country, avatar = caller
                    avatar_key = managed_object_key(avatar)
                    payload = {**payload, 'caller_name': (nickname or '')[:120],
                               'caller_age': str(age or ''), 'caller_country': (country or '')[:64]}
                    if avatar_key:
                        avatar_url = r2_public_url(avatar_key)
                        if len(avatar_url) <= 1024:
                            payload['caller_avatar'] = avatar_url
            except Exception as error:
                log_event(logger, logging.WARNING, 'fcm.preview_failed', kind=kind, error_type=type(error).__name__)
        if kind == 'chat' and sender_id is not None and chat_preview:
            try:
                async with database.AsyncSessionLocal() as db:
                    nickname = await db.scalar(select(User.nickname).where(User.user_id == sender_id))
                message_type, content = chat_preview
                payload = {**payload, **android_push_preview.preview_fields(nickname or '', message_type, content)}
            except Exception as error:
                log_event(logger, logging.WARNING, 'fcm.preview_failed', error_type=type(error).__name__)

        authorization = await asyncio.to_thread(_access_token)
        async with httpx.AsyncClient(timeout=3) as http:
            response = await http.post(
                f'https://fcm.googleapis.com/v1/projects/{project}/messages:send',
                headers={'Authorization': authorization},
                json={'message': {
                    'token': token,
                    'data': {'kind': kind, 'account': str(user_id), 'session': sid, **payload},
                    'android': {'priority': 'high', 'ttl': f'{ttl}s'},
                }},
            )
        if response.is_success:
            return True
        if response.status_code == 404:
            details = response.json().get('error', {}).get('details', [])
            if any(isinstance(detail, dict) and detail.get('errorCode') == 'UNREGISTERED' for detail in details):
                async with database.AsyncSessionLocal.begin() as db:
                    await db.execute(update(User).where(
                        User.user_id == user_id, User.login_session_id == sid, User.firebase_token == token,
                    ).values(firebase_token=None))
        log_event(logger, logging.WARNING, 'fcm.send_rejected', kind=kind, status_code=response.status_code)
    except Exception as error:
        # HTTP error bodies and credential exceptions can contain tokens.
        log_event(logger, logging.WARNING, 'fcm.send_failed', kind=kind, error_type=type(error).__name__)
    return False


async def send_chat(user_id: int, sender_id: int, message_id: str,
                    *, preview: tuple[str, str] | None = None) -> bool:
    return await _send(user_id, 'chat', {'peer': str(sender_id), 'message': message_id},
                       ttl=3600, sender_id=sender_id, chat_preview=preview)


async def send_call(user_id: int, caller_id: int, call_id: str, expires_at: int) -> bool:
    return await _send(user_id, 'call', {'call': call_id, 'expires_at': str(expires_at)},
                       ttl=expires_at - int(time()), sender_id=caller_id)


async def cancel_call(user_id: int, call_id: str, expires_at: int) -> bool:
    return await _send(user_id, 'call_end', {'call': call_id, 'expires_at': str(expires_at)},
                       ttl=expires_at - int(time()))


async def send_appointment_reminder(host_id: int, booking_id: str, guest_name: str, starts_at: int) -> bool:
    return await _send(host_id, 'booking_reminder', {
        'booking': booking_id, 'guest_name': android_push_preview.safe_notification_name(guest_name),
        'expires_at': str(starts_at),
    }, ttl=starts_at - int(time()))
