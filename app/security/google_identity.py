"""Verify Google access tokens and resolve identity directly from Google."""

import os
import re
from dataclasses import dataclass

import requests

_TOKENINFO_URL = 'https://www.googleapis.com/oauth2/v2/tokeninfo'
_USERINFO_URL = 'https://openidconnect.googleapis.com/v1/userinfo'


class GoogleIdentityInvalid(Exception):
    def __init__(self, reason: str = 'unspecified') -> None:
        super().__init__()
        self.reason = reason


class GoogleIdentityUnavailable(Exception):
    pass


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    nickname: str
    avatar: str
    email: str | None


def _google_json(session: requests.Session, method: str, url: str, **kwargs) -> dict:
    try:
        response = session.request(method, url, timeout=5, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise GoogleIdentityUnavailable from None
    if response.status_code in {400, 401, 403}:
        raise GoogleIdentityInvalid('tokeninfo_rejected' if url == _TOKENINFO_URL else 'userinfo_rejected')
    if response.status_code != 200:
        raise GoogleIdentityUnavailable
    try:
        data = response.json()
    except ValueError:
        raise GoogleIdentityUnavailable from None
    if not isinstance(data, dict):
        raise GoogleIdentityUnavailable
    return data


def verify_google_identity(token: str) -> GoogleIdentity:
    if not re.fullmatch(r'[A-Za-z0-9._~+/\-]{1,8192}={0,2}', token):
        raise GoogleIdentityInvalid('missing_token' if not token else 'invalid_token_format')
    allowed_clients = {value.strip() for value in os.getenv('GOOGLE_OAUTH_CLIENT_IDS', '').split(',') if value.strip()}
    if not allowed_clients:
        raise GoogleIdentityUnavailable

    with requests.Session() as session:
        # Avoid proxy/netrc overrides and keep credentials out of URLs and redirects.
        session.trust_env = False
        info = _google_json(session, 'POST', _TOKENINFO_URL, data={'access_token': token})
        for field in ('issued_to', 'audience'):
            client = info.get(field)
            if not isinstance(client, str) or client not in allowed_clients:
                raise GoogleIdentityInvalid(f'{field}_not_allowlisted')
        expires_in = info.get('expires_in')
        if type(expires_in) is not int or expires_in <= 0:
            raise GoogleIdentityInvalid('invalid_expiry')

        claims = _google_json(session, 'GET', _USERINFO_URL, headers={'Authorization': f'Bearer {token}'})

    subject = claims.get('sub')
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 128:
        raise GoogleIdentityInvalid('missing_or_invalid_subject')
    if 'user_id' in info and info['user_id'] != subject:
        raise GoogleIdentityInvalid('subject_mismatch')

    def text(claim: str, limit: int) -> str:
        value = claims.get(claim)
        return value[:limit] if isinstance(value, str) else ''

    email = text('email', 129) if claims.get('email_verified') is True else ''
    return GoogleIdentity(subject, text('name', 64), text('picture', 2048),
                          email if 0 < len(email) <= 128 else None)
