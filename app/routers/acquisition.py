"""Opt-in Google Ads milestones; existing login, billing and RTC responses stay unchanged."""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.call_fees import RTC_CALL_TYPES
from app.database import get_db
from app.models import Call, Order, User
from app.models.acquisition import AndroidAcquisition
from app.models.order import ORDER_STATUS_PAID, PAYPAL_PROVIDER_ID
from app.models.payment import PayPalCheckout
from app.security import current_user
from app.security.android_restore import PACKAGE

router = APIRouter(prefix='/api/analytics', tags=['analytics'])
HEADER = 'x-chatstar-ads-analytics'
EventName = Literal['sign_up', 'first_real_call_connected', 'first_recharge_success']


def opted_in(request: Request) -> bool:
    return request.headers.get('package-name') == PACKAGE and request.headers.get(HEADER) == '1'


def enroll(db: AsyncSession, request: Request, user: User, method: str) -> None:
    # Called only in the new-account branch. No migration/backfill for build 20 accounts.
    if opted_in(request) and not (user.is_review or user.is_anchor):
        db.add(AndroidAcquisition(account_id=user.id, signup_method=method))


class Delivery(BaseModel):
    delivered: list[EventName] = Field(default_factory=list, max_length=3)


async def pending_events(db: AsyncSession, user: User, delivered: list[EventName]) -> dict:
    inactive = {'complete': True, 'events': []}
    if user.is_anchor or user.is_review:
        return inactive
    cohort = await db.get(AndroidAcquisition, user.id)
    if cohort is None:
        return inactive

    # The Call row of these types exists only after RTC confirms media and opens
    # billing, including card-funded calls. Simulated call types cannot qualify.
    call_ready = not cohort.real_call_sent and await db.scalar(select(
        select(Call.id).where(Call.user_id == user.user_id, Call.call_type.in_(RTC_CALL_TYPES)).exists()
    ))
    # A verified paid order and its wallet credit commit together. For external
    # checkout, this works whether settlement came from capture or a webhook.
    google = (Order.pp_id == 1) & Order.purchase_token.is_not(None) & (Order.google_granted_diamonds > 0)
    paypal = (Order.pp_id == PAYPAL_PROVIDER_ID) & select(PayPalCheckout.order_id).where(
        PayPalCheckout.order_id == Order.id, PayPalCheckout.environment == 'live',
        PayPalCheckout.capture_id.is_not(None), PayPalCheckout.diamonds > 0,
    ).exists()
    recharge_ready = not cohort.recharge_sent and await db.scalar(select(select(Order.id).where(
        Order.user_id == user.user_id, Order.package_name == PACKAGE,
        Order.order_status == ORDER_STATUS_PAID, or_(google, paypal),
    ).exists()))
    events = []
    for name, sent, ready, params in (
        ('sign_up', 'signup_sent', not cohort.signup_sent, {'method': cohort.signup_method}),
        ('first_real_call_connected', 'real_call_sent', call_ready, {}),
        ('first_recharge_success', 'recharge_sent', recharge_ready, {}),
    ):
        if ready:
            if name in delivered:
                setattr(cohort, sent, True)
            else:
                events.append({'name': name, 'params': params})
    return {'complete': cohort.signup_sent and cohort.real_call_sent and cohort.recharge_sent, 'events': events}


@router.post('/conversions')
async def conversions(request: Request, delivery: Delivery, user: User = Depends(current_user),
                      db: AsyncSession = Depends(get_db, scope='function')):
    data = await pending_events(db, user, delivery.delivered) if opted_in(request) else {'complete': True, 'events': []}
    return {'code': 200, 'data': data}
