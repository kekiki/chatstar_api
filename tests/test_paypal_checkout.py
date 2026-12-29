import os
import time
import unittest
from base64 import b64encode
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'develop', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}), patch('dotenv.load_dotenv'):
    from app.database import Base, _upgrade_package_payment_channels, _upgrade_paypal_checkouts, get_db, get_db_readonly
    from app.models import Order, Product, Transaction, User
    from app.models.payment import PackagePaymentChannels, PayPalCheckout, PaymentChannelLogo
    from app.routers import orders, paypal_checkout as checkout


class PayPalSettingsTest(unittest.TestCase):
    environment = {
        'ENV_MODE': 'production',
        'PAYPAL_SANDBOX_ENABLED': '1',
        'PAYPAL_CLIENT_ID': 'client',
        'PAYPAL_CLIENT_SECRET': 'secret',
        'PAYPAL_MERCHANT_ID': 'MERCHANT',
        'PAYPAL_WEBHOOK_ID': 'webhook',
        'PAYPAL_RETURN_ORIGIN': 'https://api.chatstarapp.xyz/',
    }

    def test_sandbox_can_use_production_api_origin(self):
        with patch.dict(os.environ, self.environment, clear=True):
            config = checkout.paypal.settings()
        self.assertIsNotNone(config)
        self.assertEqual(config.return_origin, 'https://api.chatstarapp.xyz')
        self.assertEqual(checkout.paypal.API_ORIGIN, 'https://api-m.sandbox.paypal.com')

    def test_sandbox_requires_explicit_opt_in_and_a_valid_https_origin(self):
        for overrides in (
            {'PAYPAL_SANDBOX_ENABLED': '0'},
            {'PAYPAL_WEBHOOK_ID': ''},
            {'PAYPAL_RETURN_ORIGIN': 'http://api.chatstarapp.xyz'},
            {'PAYPAL_RETURN_ORIGIN': 'https://api.chatstarapp.xyz/api/order/paypal/return'},
        ):
            with self.subTest(overrides=overrides), patch.dict(os.environ, self.environment | overrides, clear=True):
                self.assertIsNone(checkout.paypal.settings())

    def test_live_uses_distinct_settings_and_can_keep_processing_webhooks_while_sales_are_paused(self):
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertIsNone(checkout.paypal.settings('live', for_webhook=True))
            os.environ.update({
                'PAYPAL_LIVE_CLIENT_ID': 'live-client',
                'PAYPAL_LIVE_CLIENT_SECRET': 'live-secret',
                'PAYPAL_LIVE_MERCHANT_ID': 'LIVE-MERCHANT',
                'PAYPAL_LIVE_WEBHOOK_ID': 'live-hook',
                'PAYPAL_LIVE_RETURN_ORIGIN': 'https://api.chatstarapp.xyz',
            })
            self.assertIsNone(checkout.paypal.settings('live'))
            self.assertEqual(checkout.paypal.settings('live', for_webhook=True).webhook_id, 'live-hook')
            os.environ['PAYPAL_LIVE_ENABLED'] = '1'
            live = checkout.paypal.settings('live')
            self.assertEqual(live.api_origin, 'https://api-m.paypal.com')
            self.assertEqual(live.client_id, 'live-client')
            self.assertEqual(checkout.paypal.settings().client_id, 'client')


class PayPalClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_error_logs_stage_and_status_without_payload(self):
        def provider(request):
            if request.url.path == '/v1/oauth2/token':
                return httpx.Response(200, json={'access_token': 'private-oauth-token'})
            return httpx.Response(422, json={'message': 'private-payment-error'})

        config = checkout.paypal.Settings('client', 'secret', 'merchant', 'webhook', 'https://example.test')
        async with httpx.AsyncClient(base_url=config.api_origin, transport=httpx.MockTransport(provider)) as http:
            with self.assertLogs('app.paypal', 'WARNING') as logs:
                with self.assertRaises(checkout.HTTPException):
                    await checkout.paypal.Client(http, config).call('POST', '/v2/checkout/orders/PRIVATEORDER/capture')
        self.assertEqual(logs.records[0].event_fields, {
            'operation': 'capture', 'environment': 'sandbox', 'provider_status': 422, 'reason': 'http_error',
        })
        record = str(logs.records[0].__dict__).lower()
        for value in ('private-oauth-token', 'private-payment-error', 'privateorder'):
            self.assertNotIn(value, record)


class PayPalCheckoutTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine)
        self.pkg = 'com.example.abtest'
        self.review_user = False
        self.headers = {'package-name': self.pkg}
        self.signature_headers = {f'paypal-{name}': 'test' for name in (
            'auth-algo', 'cert-url', 'transmission-id', 'transmission-sig', 'transmission-time',
        )}
        async with self.sessions.begin() as db:
            db.add_all([
                User(user_id=42, package_name=self.pkg, balance=10, total=10),
                Product(package_name=self.pkg, sku='normal', type=0, currency_price=3.49,
                        currency_code='USD', diamonds=100, reward_diamonds=10),
            ])

        async def session_override():
            async with self.sessions() as db:
                yield db
                await db.commit()

        async def user_override():
            async with self.sessions() as db:
                user = await db.scalar(select(User).where(User.user_id == 42))
                user.is_review = self.review_user
                return user

        api = FastAPI()
        api.include_router(checkout.router)
        api.include_router(orders.router)
        api.dependency_overrides.update({
            get_db: session_override, get_db_readonly: session_override,
            checkout.current_user: user_override, checkout.current_user_readonly: user_override,
        })
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        self.config = checkout.paypal.Settings('client', 'secret', 'MERCHANT', 'webhook', 'https://api.chatstarapp.xyz')
        self.live_config = replace(self.config, environment='live', webhook_id='live-hook', merchant_id='LIVEMERCHANT')
        self.settings = self.enterContext(patch.object(checkout.paypal, 'settings', side_effect=
                                                       lambda environment='sandbox', **_: self.live_config
                                                       if environment == 'live' else self.config))
        self.call = self.enterContext(patch.object(checkout.paypal.Client, 'call'))
        self.notify = self.enterContext(patch.object(checkout, 'send_userinfo_assets_notification'))

    async def configure(self, channels, package_name=None):
        async with self.sessions.begin() as db:
            await db.merge(PackagePaymentChannels(package_name=package_name or self.pkg,
                                                  mode='disabled', channels=channels))

    async def configure_product_rewards(self, rewards):
        async with self.sessions.begin() as db:
            product = await db.scalar(select(Product).where(Product.package_name == self.pkg, Product.sku == 'normal'))
            product.channel_rewards = rewards

    async def create_checkout(self, rewards=None):
        await self.configure(['paypal'])
        if rewards is not None:
            await self.configure_product_rewards(rewards)
        self.call.return_value = {'id': 'PAYPALORDER', 'links': [
            {'rel': 'payer-action', 'href': 'https://www.sandbox.paypal.com/checkoutnow?token=PAYPALORDER'},
        ]}
        response = await self.client.post('/api/order/paypal/create', headers=self.headers,
                                          json={'sku': 'normal', 'amount': '0.01', 'user_id': 999, 'reward_diamonds': 999})
        self.assertEqual(response.status_code, 200, response.text)
        self.reference = response.json()['data']['order_no']
        body = self.call.await_args.kwargs['body']
        request = body['purchase_units'][0]
        self.assertEqual(request['amount'], {'currency_code': 'USD', 'value': '3.49'})
        self.assertEqual(request['payee']['merchant_id'], 'MERCHANT')
        self.assertEqual(body['payment_source']['paypal']['experience_context']['return_url'],
                         'https://api.chatstarapp.xyz/api/order/paypal/return')
        async with self.sessions.begin() as db:
            product = await db.scalar(select(Product))
            product.currency_price = 9.99
            product.diamonds = 999

    async def provider_event(self, status='COMPLETED', *, signature='SUCCESS', price='3.49', merchant='MERCHANT',
                             event_type='PAYMENT.CAPTURE.COMPLETED', provider_id='PAYPALORDER'):
        async def provider_call(method, path, **kwargs):
            if path.endswith('verify-webhook-signature'):
                return {'verification_status': signature}
            if path.endswith('/capture'):
                return {}
            return {'id': provider_id, 'status': 'COMPLETED', 'purchase_units': [{
                'reference_id': self.reference, 'payee': {'merchant_id': merchant},
                'payments': {'captures': [{'id': 'CAPTURE', 'status': status, 'final_capture': True,
                                           'amount': {'currency_code': 'USD', 'value': price}}]},
            }]}

        self.call.side_effect = provider_call
        return await self.client.post('/api/order/paypal/webhook', headers=self.signature_headers, json={
            'event_type': event_type, 'resource': {'id': 'CAPTURE', 'supplementary_data': {
                'related_ids': {'order_id': provider_id, 'capture_id': 'CAPTURE'},
            }},
        })

    async def assert_wallet(self, balance, entries):
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(User.balance)), balance)
            self.assertEqual(list(await db.scalars(select(Transaction.amount).order_by(Transaction.id))), entries)

    async def test_channel_defaults_package_boundary_and_disabled(self):
        async def channels(package_name):
            result = await self.client.get('/api/order/channels', headers={'package-name': package_name})
            return [channel['id'] for channel in result.json()['data']['channels']]

        self.assertEqual(await channels(self.pkg), ['google_play'])
        await self.configure(['paypal', 'future_channel', 'google_play'])
        self.assertEqual(await channels(self.pkg), ['paypal', 'google_play'])
        with patch.object(checkout.paypal, 'settings', return_value=None):
            self.assertEqual(await channels(self.pkg), ['google_play'])
        await self.configure(['paypal', 'google_play'], 'com.chatstar.kekiki')
        self.assertEqual(await channels('com.chatstar.kekiki'), ['paypal', 'google_play'])
        await self.configure([])
        self.assertEqual(await channels(self.pkg), [])
        denied = await self.client.post('/api/order/create', headers=self.headers, json={'sku': 'normal', 'type': 0})
        self.assertEqual(denied.status_code, 403)

    async def test_catalog_rollout_splits_legacy_and_new_products_at_version_boundary(self):
        await self.configure(['google_play', 'paypal'])
        async with self.sessions.begin() as db:
            original = await db.scalar(select(Product))
            original.end_version = '2.10.0'
            db.add_all([
                Product(package_name=self.pkg, sku='new-ui', diamonds=1000, currency_price=19.99,
                        start_version='2.10.0'),
                Product(package_name=self.pkg, sku='hidden', diamonds=5, enabled=True),
                Product(package_name=self.pkg, sku='hidden', diamonds=5, enabled=False),
            ])

        async def products(headers):
            result = await self.client.get('/api/order/products', headers=self.headers | headers)
            self.assertEqual(result.status_code, 200, result.text)
            return [row['sku'] for row in result.json()['data']]

        self.assertEqual(await products({}), ['normal'])
        self.assertEqual(await products({'X-App-Version': 'invalid', 'user-agent': 'Kekiki,2.10,11'}), ['normal'])
        self.assertEqual(await products({'user-agent': 'Kekiki,2.10,11'}), ['new-ui'])
        self.assertEqual(await products({'user-agent': 'Kekiki,2.9.15,10'}), ['normal'])
        version = self.headers | {'X-App-Version': '2.10'}
        old_version = self.headers | {'X-App-Version': '2.9.15'}
        self.assertEqual(await products(version), ['new-ui'])
        self.assertEqual(await products({'X-App-Version': '3.0.0'}), ['new-ui'])
        self.assertEqual(await products(old_version), ['normal'])
        for sku, headers in (('new-ui', old_version), ('normal', version), ('hidden', version)):
            channels = await self.client.get('/api/order/channels', params={'sku': sku}, headers=headers)
            self.assertEqual(channels.json()['data']['channels'], [])
            for path in ('create', 'external/create'):
                denied = await self.client.post(f'/api/order/{path}', headers=headers, json={'sku': sku, 'type': 0})
                self.assertEqual(denied.status_code, 404, denied.text)
        self.call.assert_not_awaited()
        for index, (sku, headers) in enumerate((('normal', old_version), ('new-ui', version))):
            provider_id = f'PAYPALORDER{index}'
            self.call.return_value = {'id': provider_id, 'links': [
                {'rel': 'payer-action', 'href': f'https://www.sandbox.paypal.com/checkoutnow?token={provider_id}'},
            ]}
            channels = await self.client.get('/api/order/channels', params={'sku': sku}, headers=headers)
            self.assertEqual([item['id'] for item in channels.json()['data']['channels']], ['google_play', 'paypal'])
            for path in ('create', 'external/create'):
                order = await self.client.post(f'/api/order/{path}', headers=headers, json={'sku': sku, 'type': 0})
                self.assertEqual(order.status_code, 200, order.text)

    async def test_same_sku_routes_by_version_and_preserves_paid_order_terms(self):
        from app import google_refund
        from app.product_selection import get_product_for_order

        await self.configure(['google_play', 'paypal'])
        async with self.sessions.begin() as db:
            original = await db.scalar(select(Product))
            original.end_version = '2.10'
            original.call_card_num = 1
            db.add(Product(package_name=self.pkg, sku='normal', type=0, start_version='2.10.0',
                           catalog_created_at=int(time.time()), diamonds=1000, call_card_num=3, currency_price=19.99))
            legacy = Order(package_name=self.pkg, sku='normal', type=0, created_time=100)
            self.assertEqual((await get_product_for_order(db, legacy)).diamonds, 100)

        old = {'X-App-Version': '2.9.99'}
        new = {'X-App-Version': '2.10.0'}
        requests = []
        for index, (version, diamonds, cents) in enumerate((({}, 100, 349), (old, 100, 349), (new, 1000, 1999))):
            headers = self.headers | version
            payload = {'sku': 'normal', 'type': 0}
            catalog = await self.client.get('/api/order/products', headers=headers)
            product, = catalog.json()['data']
            self.assertEqual((product['sku'], product['diamonds']), ('normal', diamonds))
            if not version:
                continue
            channels = await self.client.get('/api/order/channels', params=payload, headers=headers)
            self.assertEqual([channel['id'] for channel in channels.json()['data']['channels']], ['google_play', 'paypal'])
            started = await self.client.post('/api/order/create', json=payload, headers=headers)
            self.assertEqual(started.status_code, 200, started.text)
            requests.append(started.json()['data']['transaction_no'])
            provider_id = f'REVISION{index}'
            self.call.return_value = {'id': provider_id, 'links': [
                {'rel': 'payer-action', 'href': f'https://www.sandbox.paypal.com/checkoutnow?token={provider_id}'},
            ]}
            external = await self.client.post('/api/order/external/create', json=payload, headers=headers)
            self.assertEqual(external.status_code, 200, external.text)
            async with self.sessions() as db:
                checkout_row = await db.scalar(select(PayPalCheckout).where(PayPalCheckout.paypal_order_id == provider_id))
                self.assertEqual((checkout_row.amount_cents, checkout_row.diamonds), (cents, diamonds))

        # Disable the newer version; never substitute the old same-SKU row for it.
        async with self.sessions.begin() as db:
            newer = await db.scalar(select(Product).where(Product.start_version == '2.10.0'))
            newer.enabled = False
        self.assertEqual((await self.client.get('/api/order/products', headers=self.headers | new)).json()['data'], [])
        denied = await self.client.post('/api/order/create', json={'sku': 'normal', 'type': 0}, headers=self.headers | new)
        self.assertEqual(denied.status_code, 404)

        # Verification from the new app still grants the original terms of the old order.
        async with self.sessions.begin() as db:
            await db.execute(delete(Product))
        for index, transaction_no in enumerate(requests):
            purchase = {'purchaseState': 0, 'orderId': f'GPA.{index}', 'obfuscatedExternalProfileId': transaction_no}
            with patch.object(orders.google_play, 'verify_purchase', return_value=purchase), patch(
                'app.routers.tasks.add_task_progress'
            ), patch('app.tools.send_system_chat_message'):
                verified = await self.client.post('/api/order/verify', headers=self.headers | new, json={
                    'transactionNo': transaction_no, 'purchaseToken': f'token{index}',
                })
            self.assertEqual(verified.status_code, 200, verified.text)
            self.assertTrue(verified.json()['data']['verified'])
        async with self.sessions() as db:
            user = await db.scalar(select(User))
            self.assertEqual((user.balance, user.call_card_num), (1120, 4))
        with patch.object(google_refund, 'AsyncSessionLocal', self.sessions), patch.object(google_refund, 'send_system_chat_message'):
            refund = await google_refund._process_voided_token('token0', self.pkg, 'GPA.0')
        self.assertEqual(refund['diamonds_revoked'], 110)
        async with self.sessions() as db:
            user = await db.scalar(select(User))
            self.assertEqual((user.balance, user.call_card_num), (1010, 3))

    async def test_disabling_product_does_not_affect_an_existing_paypal_checkout(self):
        await self.create_checkout()
        async with self.sessions.begin() as db:
            product = await db.scalar(select(Product))
            product.enabled = False
            product.start_version = '9.0'
        response = await self.provider_event()
        self.assertEqual(response.status_code, 200, response.text)
        await self.assert_wallet(110, [100])

    async def test_review_user_gets_no_channels_but_can_create_orders(self):
        self.review_user = True
        response = await self.client.get('/api/order/channels', headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'code': 200, 'data': {'channels': []}})

        await self.configure(['google_play', 'paypal'])
        response = await self.client.get('/api/order/channels', headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'code': 200, 'data': {'channels': []}})

        google_order = await self.client.post('/api/order/create', headers=self.headers,
                                              json={'sku': 'normal', 'type': 0})
        self.assertEqual(google_order.status_code, 200, google_order.text)
        self.call.return_value = {'id': 'REVIEWORDER', 'links': [
            {'rel': 'payer-action', 'href': 'https://www.sandbox.paypal.com/checkoutnow?token=REVIEWORDER'},
        ]}
        external_order = await self.client.post('/api/order/external/create', headers=self.headers,
                                                json={'sku': 'normal', 'channel': 'paypal'})
        self.assertEqual(external_order.status_code, 200, external_order.text)

    async def test_channel_logos_are_shared_and_channels_do_not_include_product_rewards(self):
        async with self.sessions.begin() as db:
            db.add(PaymentChannelLogo(channel='paypal', icon_url='https://example.test/images/payment.png'))
        await self.configure_product_rewards({'paypal': 27})
        await self.configure(['paypal', 'google_play'])
        await self.configure(['paypal'], 'com.chatstar.kekiki')

        response = await self.client.get('/api/order/channels', headers=self.headers)
        logo = 'https://example.test/images/payment.png'
        self.assertEqual(response.json()['data']['channels'], [
            {'id': 'paypal', 'title': 'PayPal', 'icon_url': logo},
            {'id': 'google_play', 'title': 'Google Play'},
        ])
        response = await self.client.get('/api/order/channels', headers={'package-name': 'com.chatstar.kekiki'})
        self.assertEqual(response.json()['data']['channels'], [
            {'id': 'paypal', 'title': 'PayPal', 'icon_url': logo},
        ])

    async def test_external_orders_snapshot_each_skus_reward_without_google_reward(self):
        await self.configure(['paypal'])
        await self.configure_product_rewards({'paypal': 27})
        async with self.sessions.begin() as db:
            db.add_all([
                Product(package_name=self.pkg, sku='large', type=0, diamonds=200, reward_diamonds=50,
                        currency_price=4.99, channel_rewards={'paypal': 60}),
                Product(package_name=self.pkg, sku='plain', type=0, diamonds=300, reward_diamonds=75, currency_price=5.99),
            ])
        products = (await self.client.get('/api/order/products', headers=self.headers)).json()['data']
        self.assertEqual({item['sku']: (item['reward_diamonds'], item['channel_rewards']) for item in products},
                         {'normal': (10, {'paypal': 27}), 'large': (50, {'paypal': 60}), 'plain': (75, {})})
        for sku in ('normal', 'large', 'plain'):
            provider_id = f'ORDER{sku.upper()}'
            self.call.return_value = {'id': provider_id, 'links': [
                {'rel': 'payer-action', 'href': f'https://www.sandbox.paypal.com/checkoutnow?token={provider_id}'},
            ]}
            response = await self.client.post('/api/order/external/create', headers=self.headers,
                                              json={'sku': sku, 'channel': 'paypal', 'reward_diamonds': 999})
            self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions() as db:
            rows = await db.execute(select(Order.sku, PayPalCheckout.diamonds).join(
                PayPalCheckout, PayPalCheckout.order_id == Order.id))
            self.assertEqual(dict(rows.tuples().all()), {'normal': 127, 'large': 260, 'plain': 300})

    async def add_special_products(self):
        async with self.sessions.begin() as db:
            user = await db.scalar(select(User))
            user.total = 0
            db.add_all([
                Product(package_name=self.pkg, sku='normal', type=1, diamonds=250, currency_price=6.49,
                        reward_diamonds=90, channel_rewards={'paypal': 50}, vip_days=1, call_card_num=2),
                Product(package_name=self.pkg, sku='normal', type=2, vip_days=7, diamonds=0, currency_price=9.49,
                        reward_diamonds=99, chat_card_num=4, match_card_num=2, channel_rewards={'paypal': 12}),
                Product(package_name=self.pkg, sku='vip-only', type=2, vip_days=7, currency_price=9.49),
                Product(package_name=self.pkg, sku='eur-vip', type=2, vip_days=7, currency_price=8.49, currency_code='EUR'),
            ])
        await self.configure(['google_play', 'paypal'])

    async def special_checkout(self, product_type, provider_id, sku='normal'):
        self.call.return_value = {'id': provider_id, 'links': [
            {'rel': 'payer-action', 'href': f'https://www.sandbox.paypal.com/checkoutnow?token={provider_id}'},
        ]}
        return await self.client.post('/api/order/external/create', headers=self.headers,
                                      json={'sku': sku, 'type': product_type, 'channel': 'paypal'})

    async def test_scoped_channels_are_filtered_by_product_and_first_purchase_eligibility(self):
        await self.add_special_products()
        for sku, product_type, expected in (
            ('normal', 0, ['google_play', 'paypal']), ('normal', 1, ['google_play', 'paypal']),
            ('normal', 2, ['google_play', 'paypal']), ('eur-vip', 2, ['google_play']),
            ('vip-only', 2, ['google_play', 'paypal']), ('vip-only', 1, []),
        ):
            response = await self.client.get('/api/order/channels', headers=self.headers,
                                             params={'sku': sku, 'type': product_type})
            self.assertEqual(response.status_code, 200, response.text)
            data = response.json()['data']
            self.assertEqual(data['product_type'], product_type)
            self.assertEqual([channel['id'] for channel in data['channels']], expected)
        self.review_user = True
        response = await self.client.get('/api/order/channels?sku=normal&type=2', headers=self.headers)
        self.assertEqual(response.json()['data']['channels'], [])
        self.assertEqual((await self.special_checkout(2, 'REVIEWVIP')).status_code, 200)

    async def test_vip_checkout_snapshots_vip_days_diamonds_and_cards_for_fulfillment_and_refund(self):
        await self.add_special_products()
        expiry = int(time.time()) + 10 * 86400
        async with self.sessions.begin() as db:
            user = await db.scalar(select(User))
            user.vip_expire_time = expiry
        response = await self.special_checkout(2, 'VIPORDER')
        self.assertEqual(response.status_code, 200, response.text)
        self.reference = response.json()['data']['order_no']
        self.assertEqual(self.call.await_args.kwargs['body']['purchase_units'][0]['amount']['value'], '9.49')
        async with self.sessions.begin() as db:
            await db.execute(text('DELETE FROM app_products WHERE type = 2'))
        for _attempt in range(2):
            response = await self.provider_event(price='9.49', provider_id='VIPORDER')
            self.assertEqual(response.status_code, 200, response.text)
        self.notify.assert_awaited_once()
        async with self.sessions.begin() as db:
            user = await db.scalar(select(User))
            self.assertEqual((user.balance, user.total, user.vip_expire_time, user.match_card_num, user.chat_card_num),
                             (22, 12, expiry + 7 * 86400, 2, 4))
            user.match_card_num = 0
            user.chat_card_num = 1
        history = (await self.client.get('/api/user/orders', headers=self.headers)).json()['data']['items'][0]
        self.assertEqual((history['type'], history['currency_price'], history['order_diamonds'], history['order_vip_days']),
                         (2, 9.49, 12, 7))
        for _attempt in range(2):
            response = await self.provider_event('REFUNDED', price='9.49', provider_id='VIPORDER',
                                                 event_type='PAYMENT.CAPTURE.REFUNDED')
            self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions() as db:
            user = await db.scalar(select(User))
            self.assertEqual((user.balance, user.total, user.vip_expire_time, user.match_card_num, user.chat_card_num),
                             (10, 12, expiry, 0, 0))
            entries = (await db.execute(select(Transaction.asset_type, Transaction.amount).order_by(Transaction.id))).all()
            self.assertEqual(entries, [(0, 12), (1, 7), (3, 2), (4, 4), (0, -12), (1, -7), (4, -1)])

    async def test_first_checkout_rechecks_eligibility_before_provider_capture(self):
        await self.add_special_products()
        first = await self.special_checkout(1, 'FIRSTONE')
        second = await self.special_checkout(1, 'FIRSTTWO')
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        path = '/api/order/paypal/webhook'
        self.reference = first.json()['data']['order_no']
        completed = {'id': 'FIRSTONE', 'status': 'COMPLETED', 'purchase_units': [{
            'reference_id': self.reference, 'payee': {'merchant_id': 'MERCHANT'},
            'payments': {'captures': [{'id': 'CAPTURE', 'status': 'COMPLETED', 'final_capture': True,
                                       'amount': {'currency_code': 'USD', 'value': '6.49'}}]},
        }]}
        self.call.side_effect = [{'verification_status': 'SUCCESS'}, {'id': 'FIRSTONE', 'status': 'APPROVED'},
                                 {}, completed]
        response = await self.client.post(path, headers=self.signature_headers, json={
            'event_type': 'CHECKOUT.ORDER.APPROVED', 'resource': {'id': 'FIRSTONE'},
        })
        self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions() as db:
            user = await db.scalar(select(User))
            self.assertEqual((user.balance, user.total, user.call_card_num), (310, 300, 2))
            self.assertGreater(user.vip_expire_time, int(time.time()))
        self.call.reset_mock()
        self.call.side_effect = [{'verification_status': 'SUCCESS'}, {'id': 'FIRSTTWO', 'status': 'APPROVED'}]
        response = await self.client.post(path, headers=self.signature_headers, json={
            'event_type': 'CHECKOUT.ORDER.APPROVED', 'resource': {'id': 'FIRSTTWO'},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.call.await_count, 2)
        self.notify.assert_awaited_once()
        self.assertEqual((await self.special_checkout(1, 'FIRSTTHREE')).status_code, 409)
        response = await self.client.post('/api/order/create', headers=self.headers, json={'sku': 'normal', 'type': 1})
        self.assertEqual(response.status_code, 409)
        response = await self.client.get('/api/order/channels?sku=normal&type=1', headers=self.headers)
        self.assertEqual(response.json()['data']['channels'], [])

    async def test_live_order_rejects_sandbox_approval_links_and_webhooks(self):
        await self.configure(['paypal'])
        headers = self.headers | {'X-ChatStar-PayPal-Environment': 'live'}
        url = '/api/order/paypal/create'
        self.call.return_value = {'id': 'LIVEORDER', 'links': [
            {'rel': 'payer-action', 'href': 'https://www.sandbox.paypal.com/checkoutnow?token=LIVEORDER'},
        ]}
        response = await self.client.post(url, headers=headers, json={'sku': 'normal'})
        self.assertEqual(response.status_code, 502)
        self.call.return_value['links'][0]['href'] = 'https://www.paypal.com/checkoutnow?token=LIVEORDER'
        response = await self.client.post(url, headers=headers, json={'sku': 'normal'})
        self.assertEqual(response.status_code, 200, response.text)
        order_no = response.json()['data']['order_no']
        body = self.call.await_args.kwargs['body']
        self.assertEqual(body['purchase_units'][0]['payee']['merchant_id'], 'LIVEMERCHANT')
        self.assertEqual(body['payment_source']['paypal']['experience_context']['return_url'],
                         'https://api.chatstarapp.xyz/api/order/paypal/live/return')
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(PayPalCheckout.environment)), 'live')
            self.assertEqual(await db.scalar(select(Order.pp_type)), 'PayPal Live')

        event = {'event_type': 'CHECKOUT.ORDER.APPROVED', 'resource': {'id': 'LIVEORDER'}}
        self.call.reset_mock()
        self.call.return_value = {'verification_status': 'SUCCESS'}
        response = await self.client.post('/api/order/paypal/webhook', headers=self.signature_headers, json=event)
        self.assertEqual(response.status_code, 200, response.text)
        self.call.assert_awaited_once()
        self.assertEqual(self.call.await_args.kwargs['body']['webhook_id'], 'webhook')
        await self.assert_wallet(10, [])

        approved = {'id': 'LIVEORDER', 'status': 'APPROVED'}
        completed = {'id': 'LIVEORDER', 'status': 'COMPLETED', 'purchase_units': [{
            'reference_id': order_no, 'payee': {'merchant_id': 'LIVEMERCHANT'},
            'payments': {'captures': [{'id': 'LIVECAPTURE', 'status': 'COMPLETED', 'final_capture': True,
                                       'amount': {'currency_code': 'USD', 'value': '3.49'}}]},
        }]}
        self.call.reset_mock()
        self.call.side_effect = [{'verification_status': 'SUCCESS'}, approved, {}, completed,
                                 {'verification_status': 'SUCCESS'}, completed]
        for _attempt in range(2):
            response = await self.client.post('/api/order/paypal/live/webhook', headers=self.signature_headers, json=event)
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.call.await_args_list[0].kwargs['body']['webhook_id'], 'live-hook')
        self.call.assert_any_await('POST', '/v2/checkout/orders/LIVEORDER/capture', request_id=f'{order_no}-cap', body={})
        await self.assert_wallet(110, [100])

    async def test_legacy_paypal_orders_keep_sandbox_environment_on_upgrade(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE paypal_checkouts (order_id INTEGER PRIMARY KEY)'))
            await conn.execute(text('INSERT INTO paypal_checkouts (order_id) VALUES (1)'))
            await conn.run_sync(_upgrade_paypal_checkouts)
            await conn.run_sync(_upgrade_paypal_checkouts)
            environment = await conn.scalar(text('SELECT environment FROM paypal_checkouts WHERE order_id = 1'))
        self.assertEqual(environment, 'sandbox')

    async def test_legacy_channel_modes_migrate_without_replacing_saved_lists(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        legacy = {
            'google_play': ['google_play'], 'paypal': ['paypal'],
            'both': ['google_play', 'paypal'], 'disabled': [], 'invalid': [],
        }
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE package_payment_channels (package_name TEXT PRIMARY KEY, mode TEXT NOT NULL)'))
            await conn.execute(text('INSERT INTO package_payment_channels VALUES (:package, :mode)'),
                               [{'package': mode, 'mode': mode} for mode in legacy])
            await conn.run_sync(_upgrade_package_payment_channels)
        async with async_sessionmaker(engine).begin() as db:
            rows = {row.package_name: row for row in await db.scalars(select(PackagePaymentChannels))}
            self.assertEqual({package: row.channels for package, row in rows.items()}, legacy)
            rows['both'].channels = ['paypal', 'google_play']
        async with engine.begin() as conn:
            await conn.run_sync(_upgrade_package_payment_channels)
            await conn.run_sync(_upgrade_package_payment_channels)
        async with async_sessionmaker(engine)() as db:
            row = await db.get(PackagePaymentChannels, 'both')
            self.assertEqual(row.channels, ['paypal', 'google_play'])

    async def test_return_page_and_invalid_signature_do_not_credit(self):
        await self.create_checkout()
        self.assertEqual((await self.client.get('/api/order/paypal/return?token=PAYPALORDER')).status_code, 200)
        response = await self.provider_event(signature='FAILURE')
        self.assertEqual(response.status_code, 400, response.text)
        await self.assert_wallet(10, [])

    async def test_return_and_cancel_pages_distinguish_environment_and_keep_strict_csp(self):
        for prefix, sandbox in (('/api/order/paypal', True), ('/api/order/paypal/live', False)):
            for route, heading in (('return', 'Check your payment'), ('cancel', 'Checkout closed')):
                with self.subTest(prefix=prefix, route=route):
                    response = await self.client.get(f'{prefix}/{route}?token=NOT-A-CONFIRMATION')
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f'<h1 id="payment-title">{heading}</h1>', response.text)
                    self.assertIn('Return to ChatStar', response.text)
                    self.assertEqual('class="badge sandbox"' in response.text, sandbox)
                    self.assertNotIn('Payment successful', response.text)
                    self.assertNotIn('NOT-A-CONFIRMATION', response.text)
                    self.assertEqual(response.headers['cache-control'], 'no-store')
                    self.assertEqual(response.headers['referrer-policy'], 'no-referrer')
                    stylesheet = response.text.split('<style>', 1)[1].split('</style>', 1)[0]
                    style_hash = b64encode(sha256(stylesheet.encode()).digest()).decode()
                    policy = response.headers['content-security-policy']
                    self.assertIn(f"style-src 'sha256-{style_hash}'", policy)
                    self.assertIn("default-src 'none'", policy)
                    self.assertIn("frame-ancestors 'none'", policy)
                    self.assertNotIn('unsafe-inline', policy)
        self.call.assert_not_called()
        await self.assert_wallet(10, [])

    async def test_pending_and_mismatched_capture_do_not_credit(self):
        await self.create_checkout()
        self.assertEqual((await self.provider_event('PENDING')).status_code, 200)
        with self.assertLogs(checkout.logger, 'WARNING') as logs:
            self.assertEqual((await self.provider_event(price='0.01')).status_code, 502)
            self.assertEqual((await self.provider_event(merchant='OTHER')).status_code, 502)
        self.assertEqual([log.event_fields['reason'] for log in logs.records], [
            'amount_or_currency_mismatch', 'reference_or_payee_mismatch',
        ])
        await self.assert_wallet(10, [])

    async def test_duplicate_capture_and_full_refund_are_idempotent(self):
        await self.create_checkout(rewards={'paypal': 1_000_001})
        await self.configure_product_rewards({'paypal': 999})
        with self.assertLogs(checkout.logger, 'INFO') as logs:
            self.assertEqual((await self.provider_event()).status_code, 200)
            self.assertEqual((await self.provider_event()).status_code, 200)
        settlements = [log.event_fields for log in logs.records if log.msg == 'order.external.settled']
        self.assertEqual(len(settlements), 1)
        self.assertEqual(settlements[0]['order_no'], self.reference)
        self.assertEqual(settlements[0]['outcome'], 'credited')
        await self.assert_wallet(1_000_111, [1_000_101])
        self.notify.assert_awaited_once()
        order_history = await self.client.get('/api/user/orders', headers=self.headers)
        self.assertEqual(order_history.json()['data']['items'][0]['currency_price'], 3.49)
        self.assertEqual(order_history.json()['data']['items'][0]['order_diamonds'], 1_000_101)
        for _attempt in range(2):
            self.assertEqual((await self.provider_event('REFUNDED', event_type='PAYMENT.CAPTURE.REFUNDED')).status_code, 200)
        await self.assert_wallet(10, [1_000_101, -1_000_101])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(Order.order_status)), 3)
            self.assertEqual(await db.scalar(select(PayPalCheckout.capture_id)), 'CAPTURE')

    async def test_approved_webhook_captures_with_stable_request_id(self):
        await self.create_checkout()
        self.call.side_effect = [
            {'verification_status': 'SUCCESS'}, {'status': 'APPROVED'}, {},
            {'id': 'PAYPALORDER', 'status': 'COMPLETED', 'purchase_units': [{
                'reference_id': self.reference, 'payee': {'merchant_id': 'MERCHANT'},
                'payments': {'captures': [{'id': 'CAPTURE', 'status': 'COMPLETED', 'final_capture': True,
                                           'amount': {'currency_code': 'USD', 'value': '3.49'}}]},
            }]},
        ]
        response = await self.client.post('/api/order/paypal/webhook', headers=self.signature_headers, json={
            'event_type': 'CHECKOUT.ORDER.APPROVED', 'resource': {'id': 'PAYPALORDER'},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.call.assert_any_await('POST', '/v2/checkout/orders/PAYPALORDER/capture',
                                   request_id=f'{self.reference}-cap', body={})
        await self.assert_wallet(110, [100])

    async def test_paypal_order_cannot_use_google_verify(self):
        await self.create_checkout()
        response = await self.client.post('/api/order/verify', headers=self.headers, json={
            'transactionNo': self.reference, 'purchaseToken': 'not-a-google-token',
        })
        self.assertEqual(response.status_code, 400)
