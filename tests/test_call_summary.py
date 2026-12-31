import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from test_user_activity import activity_api  # noqa: F401


class SummaryCall(NamedTuple):
    call_id: int
    audit_id: int
    rtc: str


def seed_call(api, *, call_id=101, connected=True, ended=True, is_simulated=False, tracked=True):
    from app.models import Call, CallAudit, RealtimeBilling, User
    from sqlalchemy import update

    at = datetime(2026, 1, 1, 12)
    rtc = f'{call_id:032x}'

    async def run():
        async with api.sessions.begin() as db:
            await db.execute(update(User).where(User.user_id == 42).values(balance=1000))
            audit = CallAudit(id=call_id, call_id=call_id if connected else None, user_id=42, anchor_id=43,
                              rtc_session_id=None if is_simulated else rtc, call_type='ai' if is_simulated else 'real',
                              tracks_assets=tracked, dialed_by='user', dialed_at=at)
            if ended:
                audit.finish(reason='manual', ended_at=at + timedelta(seconds=25),
                             duration_seconds=25 if connected else 0)
            db.add(audit)
            if connected:
                db.add(Call(id=call_id, user_id=42, anchor_id=43, call_type=0 if is_simulated else 4,
                            is_ended=ended, is_paid=True, created_time=at, updated_time=at + timedelta(seconds=25)))
            if not is_simulated:
                db.add(RealtimeBilling(session_id=rtc, caller_id=42, callee_id=43, payer_id=42, is_match=False,
                                       price=120, call_id=call_id if connected else None, opened=connected, finished=ended,
                                       billing_period=int(connected), applied_period=int(connected), first_seconds=60,
                                       first_asset=0, first_amount=120))
    api.client.portal.call(run)
    return SummaryCall(call_id, call_id, rtc)


def get_summary(api, ref, headers=None):
    return api.client.get(f'/api/call/summary/{ref}', headers=headers or api.headers)


def test_committed_net_debits_cards_and_host_income(activity_api):
    api = activity_api
    call = seed_call(api)
    host = {'Authorization': f'Bearer {api.token(43)}'}
    api.query("""INSERT INTO app_transactions (id, user_id, amount, asset_type, transaction_type) VALUES
              (1, 42, -120, 0, 4), (2, 42, 20, 0, 8), (3, 42, -1, 2, 4), (4, 42, -80, 0, 1)""")
    api.query('INSERT INTO call_audit_transactions (transaction_id, call_audit_id) VALUES (1, ?), (2, ?), (3, ?)',
              (call.audit_id,) * 3)
    via_session = get_summary(api, f'rtc:{call.rtc}')
    via_history = get_summary(api, call.call_id)
    assert via_session.status_code == 200, via_session.text
    assert via_session.json() == via_history.json()
    data = via_history.json()['data']
    assert (data['duration_seconds'], data['call_diamonds'], data['call_cards'], data['gift_diamonds']) == (25, 100, 1, 0)
    host_data = get_summary(api, call.call_id, host).json()['data']
    assert host_data['status'] == 'settled'
    assert host_data['call_diamonds'] == 40
    assert host_data['host'] and not host_data['can_rate']
    assert 'call_cards' not in host_data
    assert 'host_earnings' not in host_data  # A wallet credit is not a USD payout.
    assert 'host_earnings' not in data


def test_pending_unanswered_and_unauthorized_never_invent_figures(activity_api):
    api = activity_api
    open_call = seed_call(api, ended=False)
    missed = seed_call(api, call_id=102, connected=False)
    simulated = seed_call(api, call_id=103, is_simulated=True, tracked=False)
    host = {'Authorization': f'Bearer {api.token(43)}'}
    data = get_summary(api, open_call.call_id).json()['data']
    assert data['status'] == 'settling' and 'call_diamonds' not in data
    assert 'host_earnings' not in get_summary(api, open_call.call_id, host).json()['data']
    assert get_summary(api, 2147483649).status_code == 404
    assert get_summary(api, simulated.call_id, host).status_code == 404
    assert get_summary(api, simulated.call_id).json()['data']['status'] == 'unavailable'
    data = get_summary(api, -missed.audit_id).json()['data']
    assert (data['status'], data['connected'], data['can_rate'], data['call_diamonds']) == ('settled', False, False, 0)
    assert api.client.post(f'/api/call/summary/{-missed.audit_id}/feedback', headers=api.headers,
                           json={'stars': 5, 'arm_review': True}).status_code == 409


def test_rating_invitation_is_only_armed_on_five_and_is_atomic_per_account(activity_api):
    api = activity_api
    dev, low, prod, next_call = (seed_call(api, call_id=i) for i in range(101, 105))
    production = {**api.headers, 'package-name': 'com.chatstar.kekiki'}
    development = {**api.headers, 'package-name': 'com.example.abtest'}
    host = {'Authorization': f'Bearer {api.token(43)}', 'package-name': 'com.chatstar.kekiki'}
    pending = '/api/call/app-review-invitation'

    def rate(call, stars, arm_review, headers=None):
        return api.client.post(f'/api/call/summary/{call.call_id}/feedback', headers=headers or production,
                               json=dict(stars=stars, arm_review=arm_review))

    assert rate(dev, 5, True, development).json()['data']['stars'] == 5
    assert rate(low, 4, True).json()['data']['stars'] == 4
    assert rate(low, 5, True).json()['data']['stars'] == 4  # Review is immutable per call.
    assert rate(prod, 6, True).status_code == 422
    assert rate(prod, 5, True, host).status_code == 404
    assert api.client.get(pending, headers=production).json()['data']['pending'] is False
    assert rate(prod, 5, True).json()['data']['stars'] == 5
    assert api.client.get(pending, headers=production).json()['data']['pending'] is True
    assert api.client.get(pending, headers=host).json()['data']['pending'] is False
    assert api.client.post(f'{pending}/claim', headers=development).json()['data']['granted'] is False

    def claim():
        return api.client.post(f'{pending}/claim', headers=production).json()['data']['granted']

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(claim), pool.submit(claim)]
        assert sorted(request.result() for request in requests) == [False, True]
    assert api.query('SELECT user_id, claimed_at IS NOT NULL FROM call_review_invitations') == [(42, 1)]
    assert rate(next_call, 5, True).json()['data']['stars'] == 5
    assert api.client.get(pending, headers=production).json()['data']['pending'] is False
    assert claim() is False


def test_gift_and_report_use_explicit_call_context(activity_api, monkeypatch):
    from unittest.mock import AsyncMock

    api = activity_api
    call = seed_call(api, ended=False)
    monkeypatch.setattr('app.routers.gifts.background_chat_task', AsyncMock())
    monkeypatch.setattr('app.routers.gifts.deliver_pending_chat_messages', AsyncMock())
    api.query("INSERT INTO app_gifts (id, gift_name, gift_price) VALUES (1, 'Rose', 15)")
    api.query('UPDATE app_users SET is_real=1 WHERE user_id=43')
    gif = {'user_id': 43, 'gift_id': 1, 'num': 2}
    for extra in ({}, {'call_ref': f'rtc:{call.rtc}'}):
        res = api.client.post('/api/user/sendGift', headers=api.headers, json={**gif, **extra})
        assert res.status_code == 200 and res.json()['code'] == 200, res.text
    api.query('UPDATE realtime_call_billing SET finished=1 WHERE call_id=?', (call.call_id,))
    res = api.client.post('/api/user/sendGift', headers=api.headers, json={**gif, 'call_ref': f'rtc:{call.rtc}'})
    assert res.status_code == 409
    assert get_summary(api, call.call_id).json()['data']['gift_diamonds'] == 30
    report = api.client.post('/api/user/report', headers=api.headers,
                             json={'target_user_id': 43, 'reason': 'Spam', 'call_ref': str(call.call_id)})
    assert report.json()['code'] == 200
    assert api.query('SELECT audit_id FROM call_reports') == [(call.audit_id,)]


def test_managed_income_uses_recognized_segments_and_linked_gift_earnings(activity_api, monkeypatch):
    from unittest.mock import AsyncMock

    api = activity_api
    call = seed_call(api, ended=False)
    host_id = api.query('SELECT id FROM app_users WHERE user_id=43')[0][0]
    host = {'Authorization': f'Bearer {api.token(43)}'}
    api.query('UPDATE app_users SET is_real=1 WHERE user_id=43')
    api.query("INSERT INTO host_applications (account_id, user_id, status, country, languages, updated_at) "
              "VALUES (?, 43, 'active', 'VN', 'Vietnamese', '2026-01-01')", (host_id,))
    api.query('INSERT INTO host_settlement_config (id, diamonds_per_usd) VALUES (1, 1000)')
    api.query("INSERT INTO app_gifts (id, gift_name, gift_price) VALUES (1, 'Rose', 15)")
    monkeypatch.setattr('app.routers.gifts.deliver_pending_chat_messages', AsyncMock())
    gif = {'user_id': 43, 'gift_id': 1, 'num': 2}
    for extra in ({}, {'call_ref': f'rtc:{call.rtc}'}):
        res = api.client.post('/api/user/sendGift', headers=api.headers, json={**gif, **extra})
        assert res.status_code == 200 and res.json()['code'] == 200, res.text
    api.query('UPDATE realtime_call_billing SET finished=1, host_usd_managed=1 WHERE call_id=?', (call.call_id,))
    api.query("""INSERT INTO host_earnings
              (account_id, source_key, kind, diamonds, diamonds_per_usd, usd_micros, recognized_at)
              VALUES (?, ?, 'call', 60, 1000, 30000, '2026-01-01'), (?, ?, 'call', 120, 1000, 60000, NULL)""",
              (host_id, f'call:{call.rtc}:1', host_id, f'call:{call.rtc}:2'))
    result = get_summary(api, call.call_id, host).json()['data']
    assert (result['call_diamonds'], result['gift_diamonds'], result['earnings_recorded']) == (60, 30, True)
    monkeypatch.setenv('HOST_INCOME_FX_JSON', json.dumps({
        'as_of': datetime.now(timezone.utc).isoformat(), 'usd_to_local': {'VND': 25000},
    }))
    earnings = get_summary(api, call.call_id, host).json()['data']['host_earnings']
    assert {kind: (value['usd_micros'], value['local_minor']) for kind, value in earnings.items()} == {
        'call': (30_000, 750), 'gift': (18_000, 450), 'total': (48_000, 1200),
    }
    assert earnings['total']['fx']['currency'] == 'VND'
    assert 'host_earnings' not in get_summary(api, call.call_id).json()['data']


def test_managed_summary_uses_personal_allocations_and_their_exact_reversals(activity_api):
    api = activity_api
    call = seed_call(api)
    host_id = api.query('SELECT id FROM app_users WHERE user_id=43')[0][0]
    host = {'Authorization': f'Bearer {api.token(43)}'}
    api.query('UPDATE realtime_call_billing SET host_usd_managed=1 WHERE call_id=?', (call.call_id,))
    api.query("""INSERT INTO host_earnings
              (id, account_id, source_key, kind, diamonds, diamonds_per_usd, usd_micros,
               guild_membership_id, recognized_at, reversal_of)
              VALUES (1, ?, ?, 'call', 100, 1000, 60000, 7, '2026-01-01', NULL),
                     (2, ?, ?, 'call', 100, 1000, 60000, 7, '2026-01-01', NULL),
                     (3, ?, 'test:refund', 'refund', -100, 1000, -60000, 7, '2026-01-02', 2),
                     (4, ?, ?, 'call', 100, 1000, 60000, NULL, '2026-01-01', NULL)""",
              (host_id, f'call:{call.rtc}:1', host_id, f'call:{call.rtc}:2', host_id,
               host_id, f'call:{999:032x}:1'))
    for earning_id, personal, guild in ((1, 20_000, 40_000), (2, 20_000, 40_000), (3, -20_000, -40_000)):
        api.query("""INSERT INTO host_earning_allocations
                  (earning_id, recipient_kind, recipient_id, paypal_email, usd_micros, eligible_at)
                  VALUES (?, 'host', ?, 'host@example.test', ?, '2026-01-02'),
                         (?, 'guild', 8, 'guild@example.test', ?, '2026-01-02')""",
                  (earning_id, host_id, personal, earning_id, guild))
    data = get_summary(api, call.call_id, host).json()['data']
    assert data['host_earnings'] == {'call': {'usd_micros': 20_000}, 'gift': {'usd_micros': 0},
                                     'total': {'usd_micros': 20_000}}
    api.query("DELETE FROM host_earning_allocations WHERE recipient_kind = 'host'")
    data = get_summary(api, call.call_id, host).json()['data']
    assert data['earnings_recorded']
    assert data['host_earnings'] == {'gift': {'usd_micros': 0}}


def test_booking_summary_waits_for_settlement_and_separates_earnings_from_charges(activity_api):
    api = activity_api
    call = seed_call(api, tracked=False)
    host_id = api.query('SELECT id FROM app_users WHERE user_id=43')[0][0]
    host = {'Authorization': f'Bearer {api.token(43)}'}
    api.query('INSERT INTO app_transactions (id, user_id, amount, asset_type, transaction_type) '
              'VALUES (1, 42, -300, 0, 4)')
    api.query("""INSERT INTO host_appointments
              (id, host_id, guest_id, request_key, starts_at, minutes, minute_price, host_name, guest_name,
               status, hold_transaction_id, rtc_session_id, sandbox)
              VALUES ('booking1', 43, 42, 'test', 1767268800, 3, 100, 'Host', 'Caller', 'released', 1, ?, 0)""",
              (call.rtc,))
    data = get_summary(api, call.call_id, host).json()['data']
    assert data['status'] == 'settling' and 'host_earnings' not in data

    api.query("UPDATE host_appointments SET charged_diamonds=200, settled_at=1767268850 WHERE id='booking1'")
    api.query("""INSERT INTO host_earnings
              (account_id, source_key, kind, diamonds, diamonds_per_usd, usd_micros, recognized_at)
              VALUES (?, 'booking:booking1', 'call', 200, 1000, 120000, '2026-01-01')""", (host_id,))
    host_data = get_summary(api, call.call_id, host).json()['data']
    caller_data = get_summary(api, call.call_id).json()['data']
    assert host_data['host_earnings']['total'] == {'usd_micros': 120_000}
    assert caller_data['call_diamonds'] == 200 and 'host_earnings' not in caller_data
