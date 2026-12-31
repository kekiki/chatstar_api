"""Invitation-only H5 signing with a single-use link as the authentication factor."""
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
from typing import Annotated, Literal
import unicodedata
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_db_readonly
from app.host_agreement import current_agreement
from app.host_settlement import lock_host_close
from app.models import (GuildSigningAgreement, HostAgreementAcceptance, HostApplication, HostGuild,
                        HostSettlementConfig, HostSigningInvitation)
from app.wallet import locked_wallet

ASSETS = Path(__file__).resolve().parent.parent / 'web' / 'host_signing'
HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'X-Robots-Tag': 'noindex, nofollow',
}
CONSENTS = {
    'personal': {
        'en': 'I have read and agree to this agreement. I confirm my PayPal email and intend to sign electronically using my typed name.',
        'zh': '我已阅读并同意本协议，确认填写的是本人的 PayPal 收款邮箱，并同意以输入的姓名进行电子签署。',
    },
    'guild': {
        'en': 'I have read and agree to this agreement. I confirm I am authorized to represent the named guild and intend to sign electronically using my typed name.',
        'zh': '我已阅读并同意本协议，确认我有权代表所列公会，并同意以输入的姓名进行电子签署。',
    },
}


class SigningRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request):
            try:
                response = await handle(request)
            except RequestValidationError:
                response = JSONResponse({'detail': 'invalid_input'}, status_code=422)
            except HTTPException as error:
                response = JSONResponse({'detail': error.detail}, status_code=error.status_code,
                                        headers=error.headers)
            except SQLAlchemyError:
                # Never expose recipient data, tokens, or agreement payloads in API errors.
                response = JSONResponse({'detail': 'unavailable'}, status_code=503)
            response.headers.update(HEADERS)
            return response

        return guarded


router = APIRouter(prefix='/host-signing', include_in_schema=False, route_class=SigningRoute)
Secret = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_-]{43}$')]
DB = Annotated[AsyncSession, Depends(get_db, scope='function')]
ReadDB = Annotated[AsyncSession, Depends(get_db_readonly, scope='function')]


class InvitationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    token: Secret


class SignRequest(InvitationRequest):
    sha256: Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    paypal_email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)] | None = None
    language: Literal['en', 'zh']
    accepted: StrictBool


def public_origin():
    try:
        parsed = urlsplit(os.getenv('HOST_SIGNING_PUBLIC_URL', '').strip())
        _ = parsed.port
        local = parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}
        if ((parsed.scheme != 'https' and not local) or not parsed.hostname or parsed.username is not None
                or parsed.path != '/host-signing' or parsed.query or parsed.fragment):
            return None
        origin = f'{parsed.scheme}://{parsed.netloc}'
        if (parsed.scheme, parsed.port) in {('https', 443), ('http', 80)}:
            origin = origin.rsplit(':', 1)[0]
        return origin
    except ValueError:
        return None


def browser(request: Request):
    configured = public_origin()
    if not configured:
        raise HTTPException(503, 'unavailable')
    if request.headers.get('origin') != configured:
        raise HTTPException(403, 'origin')
    return configured


Browser = Annotated[str, Depends(browser)]


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat()


def digest(value):
    return sha256(value.encode()).hexdigest()


def normalized_name(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


async def find_invitation(db, token, *, write=False):
    key = digest(token)
    stmt = select(HostSigningInvitation).where(HostSigningInvitation.token_digest == key)
    if write:
        if db.get_bind().dialect.name == 'sqlite':
            await db.execute(update(HostSigningInvitation).where(HostSigningInvitation.token_digest == key)
                             .values(signed_at=HostSigningInvitation.signed_at))
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


def check_open(invite, at):
    if invite is None or invite.revoked_at:
        raise HTTPException(404, 'invalid_link')
    if invite.signed_at:
        raise HTTPException(409, 'already_signed')
    if invite.expires_at <= at:
        raise HTTPException(410, 'invalid_link')


async def check_current_version(db, invite):
    if invite.kind == 'personal':
        version = await db.scalar(select(HostSettlementConfig.agreement_version).where(HostSettlementConfig.id == 1))
    else:
        version = await db.scalar(select(GuildSigningAgreement.version).order_by(GuildSigningAgreement.id.desc()).limit(1))
    if version != invite.agreement_version:
        raise HTTPException(409, 'agreement_changed')


def signing_data(invite):
    return {
        'status': 'pending', 'kind': invite.kind, 'party': invite.party, 'user_id': invite.user_id,
        'name': invite.signer_name, 'version': invite.agreement_version, 'body': invite.agreement_body,
        'sha256': invite.agreement_sha256, 'consent': CONSENTS[invite.kind],
    }


@router.get('')
async def signing_page():
    return FileResponse(ASSETS / 'index.html')


@router.get('/style.css')
async def signing_styles():
    return FileResponse(ASSETS / 'style.css', media_type='text/css')


@router.get('/page.js')
async def signing_script():
    return FileResponse(ASSETS / 'page.js', media_type='text/javascript')


@router.post('/status')
async def signing_status(payload: InvitationRequest, db: ReadDB, config: Browser):
    invite = await find_invitation(db, payload.token)
    if invite is not None and invite.signed_at:
        return {'status': 'signed'}
    check_open(invite, now())
    await check_current_version(db, invite)
    return signing_data(invite)


async def accept_personal(db, invite, paypal, at):
    user = await locked_wallet(db, invite.user_id)
    app = await db.get(HostApplication, invite.subject_id, with_for_update=True)
    if (not user or user.id != invite.subject_id or user.is_anchor or user.is_review or not app
            or app.user_id != invite.user_id or app.host_account_id is not None or app.status != 'approved'
            or not app.contact_email or app.contact_email.strip() != invite.email):
        raise HTTPException(409, 'application_changed')
    await lock_host_close(db)
    agreement = await current_agreement(db)
    if (not agreement or agreement.version != invite.agreement_version or agreement.sha256 != invite.agreement_sha256
            or agreement.body != invite.agreement_body):
        raise HTTPException(409, 'agreement_changed')
    record = await db.get(HostAgreementAcceptance, (app.account_id, app.user_id, agreement.version))
    if not record:
        db.add(HostAgreementAcceptance(account_id=app.account_id, user_id=app.user_id, version=agreement.version,
                                       sha256=agreement.sha256, accepted_at=at))
    elif record.sha256 != agreement.sha256:
        raise HTTPException(409, 'agreement_changed')
    app.paypal_email, app.paypal_agreement_version, app.updated_at = paypal, agreement.version, at


@router.post('/accept')
async def accept(payload: SignRequest, db: DB, config: Browser):
    invite = await find_invitation(db, payload.token, write=True)
    at = now()
    check_open(invite, at)
    await check_current_version(db, invite)
    if (not payload.accepted or payload.sha256 != invite.agreement_sha256
            or digest(invite.agreement_body) != invite.agreement_sha256):
        raise HTTPException(422, 'consent_required')
    if not payload.name.isprintable() or normalized_name(payload.name) != normalized_name(invite.signer_name):
        raise HTTPException(422, 'name_mismatch')
    if invite.kind == 'personal':
        if not payload.paypal_email or not re_email(payload.paypal_email):
            raise HTTPException(422, 'paypal_required')
        await accept_personal(db, invite, payload.paypal_email, at)
        invite.signed_paypal_email = payload.paypal_email
    else:
        if payload.paypal_email is not None:
            raise HTTPException(422, 'invalid_input')
        await lock_host_close(db)
        agreement = await db.scalar(select(GuildSigningAgreement).order_by(GuildSigningAgreement.id.desc()).limit(1))
        if not agreement or agreement.version != invite.agreement_version or agreement.sha256 != invite.agreement_sha256:
            raise HTTPException(409, 'agreement_changed')
        guild = await db.get(HostGuild, invite.subject_id)
        if not guild or guild.name != invite.party:
            raise HTTPException(409, 'application_changed')
    invite.signed_at, invite.signed_name = at, payload.name
    invite.consent_version, invite.consent_text = 'v1', CONSENTS[invite.kind][payload.language]
    return {'reference': 'CS-' + invite.id.upper(), 'signed_at': iso(at)}


def re_email(value):
    import re
    return bool(re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', value))
