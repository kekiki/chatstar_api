import re
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import paypal
from app.database import get_db, get_db_readonly
from app.models import Order, User
from app.models.order import ORDER_STATUS_FAILED, ORDER_STATUS_PAID, ORDER_STATUS_PENDING, ORDER_STATUS_REFUNDED, PAYPAL_PROVIDER_ID
from app.models.payment import PackagePaymentChannels, PayPalCheckout
from app.models.transaction import ASSET_DIAMOND, TRANSACTION_PURCHASE, TRANSACTION_REFUND
from app.payment_channels import PAYPAL, channel_descriptors, enabled_channels, external_channel_reward
from app.product_selection import get_product_for_order
from app.security import current_user, current_user_readonly
from app.tools import add_transaction, send_userinfo_assets_notification
from app.wallet import locked_wallet

router = APIRouter(prefix='/api/order', tags=['payments'])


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
    path: str | None = Field(default=None, max_length=250)


def require_settings(environment: paypal.Environment, *, for_webhook: bool = False) -> paypal.Settings:
    config = paypal.settings(environment, for_webhook=for_webhook)
    if config is None:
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


@router.get('/channels')
async def get_channels(
    request: Request,
    user: User = Depends(current_user_readonly),
    db: AsyncSession = Depends(get_db_readonly, scope='function'),
):
    if user.is_review:
        return {'code': 200, 'data': {'channels': []}}
    package_name = request.headers.get('package-name', '')
    environment = _payment_environment(request)
    row = await db.get(PackagePaymentChannels, package_name)
    channels = await channel_descriptors(db, row, paypal_ready=paypal.settings(environment) is not None)
    return {'code': 200, 'data': {'channels': channels}}


@router.post('/external/create')
@router.post('/paypal/create')
async def create_checkout(
    request: Request,
    data: CheckoutRequest,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope='function'),
):
    environment = _payment_environment(request)
    config = require_settings(environment)
    package_name = request.headers.get('package-name')
    row = await db.get(PackagePaymentChannels, package_name) if package_name else None
    if (data.channel != PAYPAL or user.is_anchor
            or PAYPAL not in enabled_channels(row, paypal_ready=True)):
        raise HTTPException(403, 'Payment channel is not available for this package')

    reference = uuid.uuid4().hex
    now = int(time.time())
    order = Order(package_name=package_name, user_id=user.user_id, sku=data.sku, type=0,
                  order_no=reference, transaction_no=reference, path=data.path, currency_code='USD',
                  pp_id=PAYPAL_PROVIDER_ID, pp_type=config.label, order_status=ORDER_STATUS_PENDING,
                  created_time=now, updated_time=now, agent=request.headers.get('user-agent', ''))
    product = await get_product_for_order(db, order)
    if (not product or product.currency_code != 'USD' or not product.diamonds or product.diamonds <= 0
            or any((product.vip_days, product.call_card_num, product.match_card_num, product.chat_card_num))):
        raise HTTPException(400, 'Only ordinary USD diamond packages are supported by PayPal')
    try:
        amount_cents = paypal.usd_cents(product.currency_price)
    except ValueError:
        raise HTTPException(409, 'Invalid diamond package price') from None
    diamonds = product.diamonds + external_channel_reward(product, PAYPAL)
    callback_origin = f'{config.return_origin}{config.callback_prefix}'
    body = {
        'intent': 'CAPTURE',
        'purchase_units': [{
            'reference_id': reference, 'custom_id': reference, 'description': f'ChatStar diamonds ({config.label})',
            'payee': {'merchant_id': config.merchant_id},
            'amount': {'currency_code': 'USD', 'value': paypal.usd(amount_cents)},
        }],
        'payment_source': {'paypal': {'experience_context': {
            'shipping_preference': 'NO_SHIPPING', 'user_action': 'PAY_NOW',
            'return_url': f'{callback_origin}/return',
            'cancel_url': f'{callback_origin}/cancel',
        }}},
    }
    async with httpx.AsyncClient(base_url=config.api_origin, timeout=12) as http:
        payload = await paypal.Client(http, config).call('POST', '/v2/checkout/orders', request_id=reference, body=body)
    paypal_order_id = provider_id(payload.get('id'))
    if not paypal_order_id:
        raise HTTPException(502, 'PayPal did not return an order ID')
    checkout_url = approval_url(payload, paypal_order_id, config)
    db.add(order)
    await db.flush()
    db.add(PayPalCheckout(order_id=order.id, paypal_order_id=paypal_order_id, environment=config.environment,
                          amount_cents=amount_cents, diamonds=diamonds))
    return {'code': 200, 'data': {'order_no': reference, 'checkout_url': checkout_url}}


async def checkout_for(db: AsyncSession, environment: paypal.Environment, *,
                       paypal_order_id: str | None = None, capture_id: str | None = None):
    if not paypal_order_id and not capture_id:
        return None
    condition = (PayPalCheckout.paypal_order_id == paypal_order_id if paypal_order_id
                 else PayPalCheckout.capture_id == capture_id)
    return (await db.execute(select(PayPalCheckout, Order).join(Order, PayPalCheckout.order_id == Order.id)
                             .where(condition, PayPalCheckout.environment == environment))).one_or_none()


async def apply_capture(db: AsyncSession, order_id: int, payload: dict, config: paypal.Settings):
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(update(PayPalCheckout).where(PayPalCheckout.order_id == order_id)
                         .values(amount_cents=PayPalCheckout.amount_cents).execution_options(synchronize_session=False))
    checkout, order = (await db.execute(
        select(PayPalCheckout, Order).join(Order, PayPalCheckout.order_id == Order.id)
        .where(PayPalCheckout.order_id == order_id).with_for_update().execution_options(populate_existing=True)
    )).one()
    if order.order_status == ORDER_STATUS_REFUNDED:
        return None

    units = payload.get('purchase_units', [])
    if payload.get('id') != checkout.paypal_order_id or len(units) != 1:
        raise HTTPException(502, 'PayPal order did not match the checkout')
    unit = units[0]
    captures = unit.get('payments', {}).get('captures', [])
    if not captures:
        return None
    if (len(captures) != 1 or unit.get('reference_id') != order.order_no
            or unit.get('payee', {}).get('merchant_id') != config.merchant_id):
        raise HTTPException(502, 'PayPal payment did not match the checkout')
    capture = captures[0]
    capture_id = provider_id(capture.get('id'))
    amount = capture.get('amount', {})
    try:
        matches_amount = amount.get('currency_code') == 'USD' and paypal.usd_cents(amount.get('value')) == checkout.amount_cents
    except ValueError:
        matches_amount = False
    if (not capture_id or (checkout.capture_id and checkout.capture_id != capture_id)
            or not matches_amount or capture.get('final_capture') is not True):
        raise HTTPException(502, 'PayPal capture did not match the checkout')

    checkout.capture_id = capture_id
    status = capture.get('status')
    if status in {'DECLINED', 'FAILED'} and order.order_status == ORDER_STATUS_PENDING:
        order.order_status = ORDER_STATUS_FAILED
        order.updated_time = int(time.time())
    if status in {'REFUNDED', 'REVERSED'}:
        return await refund_checkout(db, checkout, order)
    if status != 'COMPLETED' or payload.get('status') != 'COMPLETED' or order.order_status != ORDER_STATUS_PENDING:
        return None

    user = await locked_wallet(db, order.user_id)
    if user is None:
        raise HTTPException(404, 'Checkout account not found')
    order.order_status = ORDER_STATUS_PAID
    order.updated_time = int(time.time())
    user.balance = (user.balance or 0) + checkout.diamonds
    user.total = (user.total or 0) + checkout.diamonds
    await add_transaction(user, checkout.diamonds, ASSET_DIAMOND, TRANSACTION_PURCHASE, db, notify=False)
    return user


async def refund_checkout(db: AsyncSession, checkout: PayPalCheckout, order: Order):
    user = None
    if order.order_status == ORDER_STATUS_PAID:
        user = await locked_wallet(db, order.user_id)
        if user is not None:
            revoked = min(max(user.balance or 0, 0), checkout.diamonds)
            if revoked:
                user.balance -= revoked
                await add_transaction(user, -revoked, ASSET_DIAMOND, TRANSACTION_REFUND, db, notify=False)
    order.order_status = ORDER_STATUS_REFUNDED
    order.updated_time = int(time.time())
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
            raise HTTPException(400, 'Invalid PayPal webhook signature')

        event_type = event.get('event_type')
        if event_type not in ('CHECKOUT.ORDER.APPROVED', 'PAYMENT.CAPTURE.COMPLETED', 'PAYMENT.CAPTURE.PENDING',
                              'PAYMENT.CAPTURE.DECLINED', 'PAYMENT.CAPTURE.REFUNDED', 'PAYMENT.CAPTURE.REVERSED'):
            return {'received': True}
        paypal_order_id, capture_id = event_ids(event['resource'], event_type)
        match = await checkout_for(db, config.environment, paypal_order_id=paypal_order_id, capture_id=capture_id)
        if not match:
            return {'received': True}
        checkout, order = match
        if order.order_status == ORDER_STATUS_REFUNDED:
            return {'received': True}
        path = f'/v2/checkout/orders/{checkout.paypal_order_id}'
        payload = await client.call('GET', path)
        if event_type == 'CHECKOUT.ORDER.APPROVED' and payload.get('status') == 'APPROVED':
            try:
                await client.call('POST', f'{path}/capture', request_id=f'{order.order_no}-cap', body={})
            except HTTPException:
                payload = await client.call('GET', path)
                if payload.get('status') != 'COMPLETED':
                    raise
            else:
                payload = await client.call('GET', path)
        user = await apply_capture(db, order.id, payload, config)
        if user is not None:
            await db.commit()
            await db.refresh(user)
            background.add_task(send_userinfo_assets_notification, user)
    return {'received': True}


@router.get('/paypal/return', response_class=HTMLResponse, include_in_schema=False)
async def return_page():
    return payment_page('Payment submitted. Return to ChatStar and check your balance or order history.')


@router.get('/paypal/cancel', response_class=HTMLResponse, include_in_schema=False)
async def cancel_page():
    return payment_page('Checkout was closed. Return to ChatStar to check your order or try again.')


@router.get('/paypal/live/return', response_class=HTMLResponse, include_in_schema=False)
async def live_return_page():
    return payment_page('Payment submitted. Return to ChatStar and check your balance or order history.', live=True)


@router.get('/paypal/live/cancel', response_class=HTMLResponse, include_in_schema=False)
async def live_cancel_page():
    return payment_page('Checkout was closed. Return to ChatStar to check your order or try again.', live=True)


def payment_page(message: str, *, live: bool = False) -> HTMLResponse:
    title = 'ChatStar · PayPal' if live else 'ChatStar · PayPal Sandbox'
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{title}</title><main><h1>{title}</h1><p>{message}</p></main></html>',
        headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                 'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"},
    )
