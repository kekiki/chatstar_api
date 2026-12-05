"""Recruitment and private, read-only settlement data for the signed-in host."""
import datetime as dt
from typing import Annotated
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_db_readonly
from app.host_settlement import MIN_PAYOUT_CENTS, MICROS_PER_CENT, TZ, utcnow
from app.models import HostApplication, HostEarning, HostPayout, HostSettlementConfig, User
from app.security import current_user, current_user_readonly
from app.wallet import locked_wallet

router = APIRouter(prefix='/api/host', tags=['hosts'])
Email = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254)]


class Apply(BaseModel):
    country: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
    languages: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    contact_email: Email
    adult: bool


class PayPal(BaseModel):
    email: Email


def email_value(value: str) -> str:
    if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', value):
        raise HTTPException(422, 'Enter a valid email address')
    return value


def ok(data):
    return {'code': 200, 'data': data}


async def owned_application(db, user):
    app = await db.get(HostApplication, user.id)
    return app if app is not None and app.user_id == user.user_id else None


async def lock_account(db, user):
    # Serialize duplicate submissions and account deletion via the user's row.
    wallet = await locked_wallet(db, user.user_id)
    if wallet is None or wallet.id != user.id:
        raise HTTPException(404, 'Account not found')
    return wallet


@router.get('')
async def overview(response: Response, user: User = Depends(current_user_readonly),
                   db: AsyncSession = Depends(get_db_readonly, scope='function')):
    response.headers['Cache-Control'] = 'no-store'
    config = await db.get(HostSettlementConfig, 1)
    app = await owned_application(db, user)
    return ok({'recruiting': bool(config and config.recruiting), 'already_host': bool(user.is_anchor),
               'status': app.status if app else None, 'paypal_on_file': bool(app and app.paypal_email)})


@router.post('/apply')
async def apply(data: Apply, user: User = Depends(current_user),
                db: AsyncSession = Depends(get_db, scope='function')):
    user = await lock_account(db, user)
    app = await owned_application(db, user)
    if app and app.status == 'pending':
        return ok({'status': 'pending'})
    config = await db.get(HostSettlementConfig, 1)
    if not config or not config.recruiting:
        raise HTTPException(409, 'Recruitment is currently closed')
    if user.is_anchor or (app and app.status not in ('withdrawn', 'rejected')):
        raise HTTPException(409, 'This account already has a host application')
    if not data.adult:
        raise HTTPException(422, 'You must be 18 or older to apply')
    if app is None:
        app = HostApplication(account_id=user.id, user_id=user.user_id)
        db.add(app)
    app.country, app.languages, app.contact_email = data.country, data.languages, email_value(data.contact_email)
    app.status, app.updated_at, app.reviewed_by = 'pending', utcnow(), None
    return ok({'status': app.status})


@router.post('/withdraw')
async def withdraw(user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope='function')):
    await lock_account(db, user)
    app = await owned_application(db, user)
    if not app or app.status != 'pending':
        raise HTTPException(409, 'Only pending applications may be withdrawn')
    app.status, app.updated_at, app.contact_email = 'withdrawn', utcnow(), None
    return ok({'status': app.status})


@router.post('/paypal')
async def save_paypal(data: PayPal, user: User = Depends(current_user),
                      db: AsyncSession = Depends(get_db, scope='function')):
    await lock_account(db, user)
    app = await owned_application(db, user)
    if not app or app.status != 'approved':
        raise HTTPException(409, 'PayPal details may only be entered after approval and before activation')
    app.paypal_email, app.updated_at = email_value(data.email), utcnow()
    return ok({'paypal_on_file': True})


def _payout_response(row):
    return {'month': row.month, 'gross_cents': row.gross_cents, 'fee_cents': row.fee_cents,
            'due_on': row.due_on, 'status': row.status,
            'net_cents': row.gross_cents - row.fee_cents if row.fee_cents is not None else None}


@router.get('/income')
async def income(response: Response, page: int = Query(1, ge=1, le=10000),
                 user: User = Depends(current_user_readonly),
                 db: AsyncSession = Depends(get_db_readonly, scope='function')):
    response.headers['Cache-Control'] = 'no-store'
    app = await owned_application(db, user)
    if not app or app.status not in ('active', 'paused'):
        raise HTTPException(403, 'Host earnings are not available for this account')
    recognized = (HostEarning.account_id == user.id, HostEarning.recognized_at.is_not(None))
    total = await db.scalar(select(func.coalesce(func.sum(HostEarning.usd_micros), 0)).where(*recognized))
    billed, awaiting_payment = (await db.execute(select(
        func.coalesce(func.sum(HostPayout.gross_cents), 0),
        func.coalesce(func.sum(case((HostPayout.status != 'paid', HostPayout.gross_cents), else_=0)), 0),
    ).where(HostPayout.account_id == user.id))).one()
    offset = (page - 1) * 25
    earnings = list(await db.scalars(select(HostEarning).where(*recognized).order_by(
        HostEarning.recognized_at.desc(), HostEarning.id.desc()).offset(offset).limit(26)))
    payouts = list(await db.scalars(select(HostPayout).where(HostPayout.account_id == user.id).order_by(
        HostPayout.month.desc()).offset(offset).limit(26)))
    return ok({'currency': 'USD', 'minimum_cents': MIN_PAYOUT_CENTS,
               'unbilled_cents': int(total) // MICROS_PER_CENT - int(billed),
               'awaiting_payment_cents': int(awaiting_payment),
               'more': len(earnings) > 25 or len(payouts) > 25,
               'earnings': [{'kind': row.kind, 'usd_micros': row.usd_micros, 'diamonds': row.diamonds,
                             'date': row.recognized_at.replace(tzinfo=dt.timezone.utc).astimezone(TZ).date().isoformat()} for row in earnings[:25]],
               'payouts': [_payout_response(row) for row in payouts[:25]]})
