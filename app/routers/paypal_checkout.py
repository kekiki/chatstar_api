import logging
import re
import time
import uuid
from typing import NoReturn
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import paypal
from app.catalog_availability import request_app_version
from app.database import get_db, get_db_readonly
from app.first_recharge import first_recharge_available
from app.logging_config import log_event
from app.models import Order, User
from app.models.order import ORDER_STATUS_FAILED, ORDER_STATUS_PAID, ORDER_STATUS_PENDING, ORDER_STATUS_REFUNDED, PAYPAL_PROVIDER_ID
from app.models.payment import PackagePaymentChannels, PayPalCheckout
from app.models.task import TYPE_FIRST_RECHARGE, TYPE_RECHARGE_TIMES, TYPE_UNLOCK_VIP
from app.models.transaction import (
    ASSET_CALL_CARD, ASSET_CHAT_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, ASSET_VIP,
    TRANSACTION_PURCHASE, TRANSACTION_REFUND,
)
from app.payment_channels import PAYPAL, channel_descriptors, enabled_channels, external_channel_reward
from app.payment_return_page import payment_page
from app.product_selection import get_product_for_purchase, snapshot_product
from app.security import current_user, current_user_readonly
from app.tools import add_transaction, send_userinfo_assets_notification
from app.wallet import locked_wallet

router = APIRouter(prefix='/api/order', tags=['payments'])
logger = logging.getLogger(__name__)
SECONDS_PER_DAY = 86400
CARD_ASSETS = {
    'call_card_num': ASSET_CALL_CARD,
    'match_card_num': ASSET_MATCH_CARD,
    'chat_card_num': ASSET_CHAT_CARD,
}


def _payment_environment(request: Request) -> paypal.Environment:
    value = (request.headers.get('x-chatstar-payment-environment')
             or request.headers.get('x-chatstar-paypal-environment')
             or 'sandbox')
    if value not in ('sandbox', 'live'):
        raise HTTPException(400, 'Invalid payment environment')
    return value


class CheckoutRequest(BaseModel):
    channel: str = Field(default=PAYPAL, min_length=1, max_length=64)
    sku: str = Field(min_length=1, max_length=250)
    type: int = Field(default=0, ge=0, le=2)
    path: str | None = Field(default=None, max_length=250)


def require_settings(environment: paypal.Environment, *, for_webhook: bool = False) -> paypal.Settings:
    config = paypal.settings(environment, for_webhook=for_webhook)
    if config is None:
        log_event(logger, logging.WARNING, 'order.external.unavailable', environment=environment,
                  operation='webhook' if for_webhook else 'create_order', reason='provider_disabled_or_unconfigured')
        raise HTTPException(503, f'PayPal {environment} is not available')
    return config


def provider_id(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9]{1,64}', value) else None


def approval_url(payload: dict, paypal_order_id: str, config: paypal.Settings) -> str:
    for link in payload.get('links', []):
        href = link.get('href', '')
        parts = urlsplit(href)
        if (link.get('rel') in {'payer-action', 'approve'} and parts.scheme == 'https'
                and parts.netloc in config.checkout_hosts
                and parts.path == '/checkoutnow' and parse_qs(parts.query).get('token') == [paypal_order_id]):
            return href
    raise HTTPException(502, f'{config.label} did not return a valid checkout link')


def checkout_terms(product) -> tuple[int, int, dict[str, int]]:
    if not product or product.currency_code != 'USD':
        raise ValueError('External checkout requires a USD product')
    benefits = {name: getattr(product, name) or 0 for name in ('vip_days', *CARD_ASSETS)}
    base_diamonds = product.diamonds or 0
    if min(base_diamonds, *benefits.values()) < 0 or (product.type == 2 and not benefits['vip_days']):
        raise ValueError('Invalid product benefits')
    diamonds = base_diamonds + external_channel_reward(product, PAYPAL)
    if not diamonds and not any(benefits.values()):
        raise ValueError('Product has no payable benefits')
    return paypal.usd_cents(product.currency_price), diamonds, benefits


@router.get('/channels')
async def get_channels(
    request: Request,
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope='function'),
    sku: str | None = Query(None, min_length=1, max_length=250),
    type: int = Query(0, ge=0, le=2),
):
    data = {'channels': []}
    if sku is not None:
        data['product_type'] = type
    if user.is_review:
        return {'code': 200, 'data': data}
    package_name = request.headers.get('package-name', '')
    environment = _payment_environment(request)
    row = await db.get(PackagePaymentChannels, package_name)
    paypal_ready = paypal.settings(environment) is not None
    if sku is not None:
        product = await get_product_for_purchase(db, package_name, sku, type, request_app_version(request.headers))
        if product is None or (type == 1 and not await first_recharge_available(db, user)):
            return {'code': 200, 'data': data}
        if paypal_ready:
            try:
                checkout_terms(product)
            except ValueError:
                paypal_ready = False
    data['channels'] = await channel_descriptors(db, row, paypal_ready=paypal_ready)
    return {'code': 200, 'data': data}


@router.post('/external/create')
@router.post('/paypal/create')
async def create_checkout(
    request: Request,
    data: CheckoutRequest,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope='function'),
):
    environment = _payment_environment(request)
    package_name = request.headers.get('package-name')
    context = dict(package_name=package_name, sku=data.sku, product_type=data.type, environment=environment)
    log_event(logger, logging.INFO, 'order.external.create_requested', **context)
    config = require_settings(environment)
    row = await db.get(PackagePaymentChannels, package_name) if package_name else None
    if (data.channel != PAYPAL or user.is_anchor
            or PAYPAL not in enabled_channels(row, paypal_ready=True)):
        log_event(logger, logging.WARNING, 'order.external.create_rejected', reason='channel_unavailable', **context)
        raise HTTPException(403, 'Payment channel is not available for this package')

    reference = uuid.uuid4().hex
    now = int(time.time())
    order = Order(package_name=package_name, user_id=user.user_id, sku=data.sku, type=data.type,
                  order_no=reference, transaction_no=reference, path=data.path, currency_code='USD',
                  pp_id=PAYPAL_PROVIDER_ID, pp_type=config.label, order_status=ORDER_STATUS_PENDING,
                  created_time=now, updated_time=now, agent=request.headers.get('user-agent', ''))
    product = await get_product_for_purchase(db, package_name, data.sku, data.type, request_app_version(request.headers))
    if product is None:
        raise HTTPException(404, 'Product is not available')
    try:
        amount_cents, diamonds, benefits = checkout_terms(product)
    except ValueError as error:
        log_event(logger, logging.WARNING, 'order.external.create_rejected', reason='invalid_product', **context)
        raise HTTPException(400, str(error)) from None
    if data.type == 1 and not await first_recharge_available(db, user):
        log_event(logger, logging.WARNING, 'order.external.create_rejected', reason='first_recharge_unavailable', **context)
        raise HTTPException(409, 'First recharge is no longer available')
    product_title = ('diamonds', 'first recharge', 'VIP')[data.type]
    callback_origin = f'{config.return_origin}{config.callback_prefix}'
    body = {
        'intent': 'CAPTURE',
        'purchase_units': [{
            'reference_id': reference, 'custom_id': reference, 'description': f'ChatStar {product_title} ({config.label})',
            'payee': {'merchant_id': config.merchant_id},
            'amount': {'currency_code': 'USD', 'value': paypal.usd(amount_cents)},
        }],
        'payment_source': {'paypal': {'experience_context': {
            'shipping_preference': 'NO_SHIPPING', 'user_action': 'PAY_NOW',
            'return_url': f'{callback_origin}/return',
            'cancel_url': f'{callback_origin}/cancel',
        }}},
    }
    try:
        async with httpx.AsyncClient(base_url=config.api_origin, timeout=12) as http:
            payload = await paypal.Client(http, config).call('POST', '/v2/checkout/orders', request_id=reference, body=body)
        paypal_order_id = provider_id(payload.get('id'))
        if not paypal_order_id:
            raise HTTPException(502, 'PayPal did not return an order ID')
        checkout_url = approval_url(payload, paypal_order_id, config)
    except HTTPException as error:
        log_event(logger, logging.WARNING, 'order.external.create_failed', order_no=reference,
                  status=error.status_code, reason='provider_request_or_approval_failed', **context)
        raise
    order.product_snapshot = snapshot_product(product)
    db.add(order)
    await db.flush()
    db.add(PayPalCheckout(order_id=order.id, paypal_order_id=paypal_order_id, environment=config.environment,
                          amount_cents=amount_cents, diamonds=diamonds, benefits=benefits))
    await db.flush()
    log_event(logger, logging.INFO, 'order.external.created', order_no=reference, **context)
    return {'code': 200, 'data': {'order_no': reference, 'checkout_url': checkout_url}}


async def checkout_for(db: AsyncSession, environment: paypal.Environment, *,
                       paypal_order_id: str | None = None, capture_id: str | None = None):
    if not paypal_order_id and not capture_id:
        return None
    condition = (PayPalCheckout.paypal_order_id == paypal_order_id if paypal_order_id
                 else PayPalCheckout.capture_id == capture_id)
    return (await db.execute(select(PayPalCheckout, Order).join(Order, PayPalCheckout.order_id == Order.id)
                             .where(condition, PayPalCheckout.environment == environment))).one_or_none()


async def lock_checkout(db: AsyncSession, order_id: int):
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(update(PayPalCheckout).where(PayPalCheckout.order_id == order_id)
                         .values(amount_cents=PayPalCheckout.amount_cents).execution_options(synchronize_session=False))
    return (await db.execute(
        select(PayPalCheckout, Order).join(Order, PayPalCheckout.order_id == Order.id)
        .where(PayPalCheckout.order_id == order_id).with_for_update().execution_options(populate_existing=True)
    )).one()


async def reserve_first_capture(db: AsyncSession, order_id: int) -> bool:
    checkout, order = await lock_checkout(db, order_id)
    if order.order_status != ORDER_STATUS_PENDING:
        return False
    if not checkout.first_capture_started:
        account = await locked_wallet(db, order.user_id)
        if not account or not await first_recharge_available(db, account, order_id=order_id):
            order.order_status = ORDER_STATUS_FAILED
            order.updated_time = int(time.time())
            log_event(logger, logging.WARNING, 'order.external.capture_skipped', order_no=order.order_no,
                      environment=checkout.environment, reason='first_recharge_unavailable')
            return False
        checkout.first_capture_started = True
    await db.commit()
    return True


async def apply_capture(db: AsyncSession, order_id: int, payload: dict, config: paypal.Settings):
    checkout, order = await lock_checkout(db, order_id)
    if order.order_status == ORDER_STATUS_REFUNDED:
        return None

    def reject(reason: str, status: int, message: str) -> NoReturn:
        log_event(logger, logging.WARNING, 'order.external.capture_rejected', order_no=order.order_no,
                  environment=config.environment, reason=reason, status=status)
        raise HTTPException(status, message)

    units = payload.get('purchase_units', [])
    if payload.get('id') != checkout.paypal_order_id or len(units) != 1:
        reject('order_mismatch', 502, 'PayPal order did not match the checkout')
    unit = units[0]
    captures = unit.get('payments', {}).get('captures', [])
    if not captures:
        return None
    if (len(captures) != 1 or unit.get('reference_id') != order.order_no
            or unit.get('payee', {}).get('merchant_id') != config.merchant_id):
        reject('reference_or_payee_mismatch', 502, 'PayPal payment did not match the checkout')
    capture = captures[0]
    capture_id = provider_id(capture.get('id'))
    amount = capture.get('amount', {})
    try:
        matches_amount = amount.get('currency_code') == 'USD' and paypal.usd_cents(amount.get('value')) == checkout.amount_cents
    except ValueError:
        matches_amount = False
    if not matches_amount:
        reject('amount_or_currency_mismatch', 502, 'PayPal capture did not match the checkout')
    if (not capture_id or (checkout.capture_id and checkout.capture_id != capture_id)
            or capture.get('final_capture') is not True):
        reject('invalid_capture', 502, 'PayPal capture did not match the checkout')

    checkout.capture_id = capture_id
    status = capture.get('status')
    if status in {'DECLINED', 'FAILED'} and order.order_status == ORDER_STATUS_PENDING:
        order.order_status = ORDER_STATUS_FAILED
        order.updated_time = int(time.time())
    if status in {'REFUNDED', 'REVERSED'}:
        log_event(logger, logging.INFO, 'order.external.refund_detected', order_no=order.order_no,
                  environment=config.environment, outcome=status.lower())
        return await refund_checkout(db, checkout, order)
    if status != 'COMPLETED' or payload.get('status') != 'COMPLETED' or order.order_status != ORDER_STATUS_PENDING:
        log_event(logger, logging.INFO, 'order.external.capture_not_credited', order_no=order.order_no,
                  environment=config.environment, order_status=order.order_status,
                  provider_status=status if status in {'PENDING', 'DECLINED', 'FAILED', 'COMPLETED', 'PARTIALLY_REFUNDED'} else 'unknown')
        return None

    user = await locked_wallet(db, order.user_id)
    if user is None:
        reject('account_not_found', 404, 'Checkout account not found')
    from app.routers.tasks import add_task_progress

    await add_task_progress(db, user.user_id, TYPE_UNLOCK_VIP if order.isVip() else TYPE_RECHARGE_TIMES)
    if order.type == 1 or (checkout.diamonds and not user.total):
        await add_task_progress(db, user.user_id, TYPE_FIRST_RECHARGE)
    order.order_status = ORDER_STATUS_PAID
    order.updated_time = int(time.time())
    benefits = checkout.benefits or {}
    if checkout.diamonds:
        user.balance = (user.balance or 0) + checkout.diamonds
        user.total = (user.total or 0) + checkout.diamonds
        await add_transaction(user, checkout.diamonds, ASSET_DIAMOND, TRANSACTION_PURCHASE, db, notify=False)
    if days := benefits.get('vip_days', 0):
        user.vip_expire_time = max(user.vip_expire_time or 0, order.updated_time) + days * SECONDS_PER_DAY
        checkout.vip_granted_until = user.vip_expire_time
        await add_transaction(user, days, ASSET_VIP, TRANSACTION_PURCHASE, db, notify=False)
    for name, asset in CARD_ASSETS.items():
        if amount := benefits.get(name, 0):
            setattr(user, name, (getattr(user, name) or 0) + amount)
            await add_transaction(user, amount, asset, TRANSACTION_PURCHASE, db, notify=False)
    return user


async def refund_checkout(db: AsyncSession, checkout: PayPalCheckout, order: Order):
    user = None
    now = int(time.time())
    if order.order_status == ORDER_STATUS_PAID:
        user = await locked_wallet(db, order.user_id)
        if user is not None:
            revoked = min(max(user.balance or 0, 0), checkout.diamonds)
            if revoked:
                user.balance -= revoked
                await add_transaction(user, -revoked, ASSET_DIAMOND, TRANSACTION_REFUND, db, notify=False)
            benefits = checkout.benefits or {}
            vip_seconds = min(
                benefits.get('vip_days', 0) * SECONDS_PER_DAY,
                max(0, (checkout.vip_granted_until or 0) - now),
                max(0, (user.vip_expire_time or 0) - now),
            )
            if vip_seconds:
                user.vip_expire_time -= vip_seconds
                days_revoked = (vip_seconds + SECONDS_PER_DAY - 1) // SECONDS_PER_DAY
                await add_transaction(user, -days_revoked, ASSET_VIP, TRANSACTION_REFUND, db, notify=False)
            for name, asset in CARD_ASSETS.items():
                amount = min(max(0, getattr(user, name) or 0), benefits.get(name, 0))
                if amount:
                    setattr(user, name, getattr(user, name) - amount)
                    await add_transaction(user, -amount, asset, TRANSACTION_REFUND, db, notify=False)
    order.order_status = ORDER_STATUS_REFUNDED
    order.updated_time = now
    return user


def event_ids(resource: dict, event_type: str) -> tuple[str | None, str | None]:
    if event_type == 'CHECKOUT.ORDER.APPROVED':
        return provider_id(resource.get('id')), None
    related = resource.get('supplementary_data', {}).get('related_ids', {})
    capture_id = provider_id(related.get('capture_id')) or provider_id(resource.get('id'))
    if event_type == 'PAYMENT.CAPTURE.REFUNDED' and not related.get('capture_id'):
        capture_id = next((match.group(1) for link in resource.get('links', []) if link.get('rel') == 'up'
                           and (match := re.search(r'/v2/payments/captures/([A-Za-z0-9]{1,64})$', link.get('href', '')))), None)
    return provider_id(related.get('order_id')), capture_id


@router.post('/paypal/webhook')
async def webhook(request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db, scope='function')):
    return await process_webhook(request, background, db, require_settings('sandbox', for_webhook=True))


@router.post('/paypal/live/webhook')
async def live_webhook(request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db, scope='function')):
    return await process_webhook(request, background, db, require_settings('live', for_webhook=True))


async def process_webhook(request: Request, background: BackgroundTasks, db: AsyncSession, config: paypal.Settings):
    header_names = ('auth_algo', 'cert_url', 'transmission_id', 'transmission_sig', 'transmission_time')
    headers = {name: request.headers.get(f"paypal-{name.replace('_', '-')}") for name in header_names}
    if not all(headers.values()):
        log_event(logger, logging.WARNING, 'order.external.webhook_rejected', environment=config.environment,
                  reason='missing_signature_headers')
        raise HTTPException(400, 'Missing PayPal signature headers')
    try:
        event = await request.json()
    except ValueError:
        raise HTTPException(400, 'Invalid PayPal event') from None
    if not isinstance(event, dict) or not isinstance(event.get('resource'), dict):
        raise HTTPException(400, 'Invalid PayPal event')

    async with httpx.AsyncClient(base_url=config.api_origin, timeout=12) as http:
        client = paypal.Client(http, config)
        verified = await client.call('POST', '/v1/notifications/verify-webhook-signature', body={
            **headers, 'webhook_id': config.webhook_id, 'webhook_event': event,
        })
        if verified.get('verification_status') != 'SUCCESS':
            log_event(logger, logging.WARNING, 'order.external.webhook_rejected', environment=config.environment,
                      reason='invalid_signature')
            raise HTTPException(400, 'Invalid PayPal webhook signature')

        event_type = event.get('event_type')
        if event_type not in ('CHECKOUT.ORDER.APPROVED', 'PAYMENT.CAPTURE.COMPLETED', 'PAYMENT.CAPTURE.PENDING',
                              'PAYMENT.CAPTURE.DECLINED', 'PAYMENT.CAPTURE.REFUNDED', 'PAYMENT.CAPTURE.REVERSED'):
            return {'received': True}
        paypal_order_id, capture_id = event_ids(event['resource'], event_type)
        match = await checkout_for(db, config.environment, paypal_order_id=paypal_order_id, capture_id=capture_id)
        if not match:
            log_event(logger, logging.INFO, 'order.external.webhook_unmatched', environment=config.environment,
                      operation=event_type)
            return {'received': True}
        checkout, order = match
        if order.order_status == ORDER_STATUS_REFUNDED:
            return {'received': True}
        order_id, order_no = order.id, order.order_no
        context = dict(order_no=order_no, environment=config.environment, operation=event_type,
                       package_name=order.package_name, sku=order.sku, product_type=order.type)
        log_event(logger, logging.INFO, 'order.external.webhook_received', **context)
        path = f'/v2/checkout/orders/{checkout.paypal_order_id}'
        payload = await client.call('GET', path)
        if event_type == 'CHECKOUT.ORDER.APPROVED' and payload.get('status') == 'APPROVED':
            if order.type == 1 and not await reserve_first_capture(db, order_id):
                return {'received': True}
            try:
                await client.call('POST', f'{path}/capture', request_id=f'{order_no}-cap', body={})
            except HTTPException:
                payload = await client.call('GET', path)
                if payload.get('status') != 'COMPLETED':
                    raise
            else:
                payload = await client.call('GET', path)
        user = await apply_capture(db, order_id, payload, config)
        if user is not None:
            order_status = order.order_status
            diamonds = checkout.diamonds
            await db.commit()
            log_event(logger, logging.INFO, 'order.external.settled', order_status=order_status,
                      outcome='credited' if order_status == ORDER_STATUS_PAID else 'refunded',
                      diamonds_granted=diamonds if order_status == ORDER_STATUS_PAID else None, **context)
            await db.refresh(user)
            background.add_task(send_userinfo_assets_notification, user)
    return {'received': True}


@router.get('/paypal/return', response_class=HTMLResponse, include_in_schema=False)
async def return_page():
    return payment_page()


@router.get('/paypal/cancel', response_class=HTMLResponse, include_in_schema=False)
async def cancel_page():
    return payment_page(cancelled=True)


@router.get('/paypal/live/return', response_class=HTMLResponse, include_in_schema=False)
async def live_return_page():
    return payment_page(live=True)


@router.get('/paypal/live/cancel', response_class=HTMLResponse, include_in_schema=False)
async def live_cancel_page():
    return payment_page(live=True, cancelled=True)
