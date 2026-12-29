import os
import unittest
from unittest.mock import Mock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

with patch.dict(os.environ, {
    'ENV_MODE': 'develop', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}), patch('dotenv.load_dotenv'):
    from app.call_fees import CALL_TYPE_AIB, CALL_TYPE_RTC, CALL_TYPE_RTC_MATCH
    from app.database import Base
    from app.models import AndroidAcquisition, Call, Order, User
    from app.models.order import ORDER_STATUS_PAID, ORDER_STATUS_PENDING, ORDER_STATUS_REFUNDED, PAYPAL_PROVIDER_ID
    from app.models.payment import PayPalCheckout
    from app.routers.acquisition import PACKAGE, enroll, pending_events


def request(package=PACKAGE, *, enabled=True):
    headers = [(b'package-name', package.encode())]
    if enabled:
        headers.append((b'x-chatstar-ads-analytics', b'1'))
    return Request({'type': 'http', 'headers': headers})


class AcquisitionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_build_20_and_develop_do_not_enroll(self):
        db = Mock()
        user = User(id=1, user_id=41)
        for req in (request(enabled=False), request('com.example.abtest')):
            enroll(db, req, user, 'guest')
        enroll(db, request(), User(id=2, is_review=True), 'guest')
        enroll(db, request(), User(id=3, is_anchor=True), 'google')
        db.add.assert_not_called()
        async with self.sessions() as session:
            self.assertEqual(await pending_events(session, user, []), {'complete': True, 'events': []})

    async def test_only_real_connections_and_credited_diamonds_can_be_delivered(self):
        async with self.sessions.begin() as db:
            user = User(id=1, user_id=41)
            db.add(user)
            await db.flush()
            enroll(db, request(), user, 'guest')
            db.add_all([
                Call(user_id=41, call_type=CALL_TYPE_AIB),
                Call(user_id=99, call_type=CALL_TYPE_RTC),
                Order(user_id=41, package_name=PACKAGE, order_status=ORDER_STATUS_PENDING, google_granted_diamonds=100),
                Order(user_id=41, package_name=PACKAGE, order_status=ORDER_STATUS_REFUNDED, google_granted_diamonds=100),
                Order(user_id=41, package_name=PACKAGE, order_status=ORDER_STATUS_PAID, google_granted_diamonds=0),
                Order(user_id=99, package_name=PACKAGE, order_status=ORDER_STATUS_PAID, purchase_token='other', google_granted_diamonds=100),
                Order(user_id=41, package_name=PACKAGE, order_status=ORDER_STATUS_PAID, google_granted_diamonds=100),  # unverified/manual
            ])
        async with self.sessions.begin() as db:
            user = await db.get(User, 1)
            signup = {'complete': False, 'events': [{'name': 'sign_up', 'params': {'method': 'guest'}}]}
            self.assertEqual(await pending_events(db, user, []), signup)
            self.assertEqual(await pending_events(db, user, ['first_recharge_success', 'first_real_call_connected']), signup)
            self.assertEqual(await pending_events(db, user, ['sign_up']), {'complete': False, 'events': []})
            db.add(Call(user_id=41, call_type=CALL_TYPE_RTC_MATCH))  # uncharged/card call also counts
            db.add(Order(user_id=41, package_name=PACKAGE, order_status=ORDER_STATUS_PAID, purchase_token='verified', google_granted_diamonds=100))
        async with self.sessions.begin() as db:
            user = await db.get(User, 1)
            response = await pending_events(db, user, [])
            self.assertEqual([item['name'] for item in response['events']], ['first_real_call_connected', 'first_recharge_success'])
            complete = {'complete': True, 'events': []}
            self.assertEqual(await pending_events(db, user, ['first_real_call_connected', 'first_recharge_success']), complete)
        async with self.sessions() as db:
            self.assertEqual(await pending_events(db, await db.get(User, 1), []), complete)

    async def test_paypal_sandbox_does_not_count(self):
        async with self.sessions.begin() as db:
            user = User(id=1, user_id=41)
            db.add(user)
            await db.flush()
            db.add(AndroidAcquisition(account_id=1, signup_method='google', signup_sent=True))
            for id_, env in enumerate(('sandbox', 'live'), 1):
                db.add(Order(id=id_, user_id=41, package_name=PACKAGE, pp_id=PAYPAL_PROVIDER_ID,
                             order_status=ORDER_STATUS_PAID if env == 'sandbox' else ORDER_STATUS_PENDING))
                db.add(PayPalCheckout(order_id=id_, paypal_order_id=str(id_), capture_id=f'capture-{id_}', environment=env, amount_cents=199, diamonds=100))
        async with self.sessions.begin() as db:
            user = await db.get(User, 1)
            self.assertEqual(await pending_events(db, user, []), {'complete': False, 'events': []})
            (await db.get(Order, 2)).order_status = ORDER_STATUS_PAID
        async with self.sessions() as db:
            self.assertEqual((await pending_events(db, await db.get(User, 1), []))['events'], [
                {'name': 'first_recharge_success', 'params': {}},
            ])
