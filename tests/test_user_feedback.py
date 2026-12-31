from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from test_account_deletion import deletion_api  # noqa: F401
from test_user_activity import activity_api  # noqa: F401


URL = '/api/user/feedback'
TEXT = '视频接通后对方听不到声音。\n再次接通仍有问题。'


def payload(**changes):
    return {'submission_id': uuid4().hex, 'category': 'technical', 'content': TEXT, **changes}


def test_feedback_requires_authentication_and_gets_context_from_session(activity_api):
    api = activity_api
    api.query("UPDATE app_users SET package_name='com.example.activity' WHERE user_id=43")
    body = payload(content=f'  {TEXT}  ')
    assert api.client.post(URL, json=body).status_code == 401
    assert api.client.get(URL, headers=api.headers).status_code == 405
    headers = {'Authorization': f'Bearer {api.token(43)}', 'X-App-Version': '1.2.3+4', 'package-name': 'spoofed'}
    result = api.client.post(URL, headers=headers, json=body)
    assert result.status_code == 200, result.text
    ticket_id = result.json()['data']['id']
    assert api.query('SELECT user_id, is_anchor, package_name, app_version, category, content, resolved_at '
                     'FROM app_user_feedback WHERE id = ?', (ticket_id,)) == [
        (43, 1, 'com.example.activity', '1.2.3+4', 'technical', TEXT, None),
    ]
    invalid_version = api.client.post(URL, headers={**headers, 'X-App-Version': '<script>'}, json=payload())
    assert invalid_version.status_code == 200
    assert api.query('SELECT app_version FROM app_user_feedback WHERE id = ?',
                     (invalid_version.json()['data']['id'],)) == [(None,)]


def test_feedback_validates_types_lengths_and_rejects_identity_overrides(activity_api):
    api = activity_api
    for changes in [
        {'content': '   '}, {'content': ' 1234 '}, {'content': 'a' * 1001}, {'content': '\x00hello'},
        {'content': ['text']}, {'submission_id': 'bad'}, {'category': 'invalid'}, {'user_id': 43},
    ]:
        result = api.client.post(URL, headers=api.headers, json=payload(**changes))
        assert result.status_code == 422, result.text
    assert api.query('SELECT COUNT(*) FROM app_user_feedback') == [(0,)]
    assert api.client.post(URL, headers=api.headers, json=payload(content=' 通话没声音 ')).status_code == 200
    assert api.client.post(URL, headers=api.headers, json=payload(content='a' * 1000)).status_code == 200


def test_feedback_retry_is_idempotent_per_account_even_at_rate_limit(activity_api):
    api = activity_api
    body = payload()

    def submit(data):
        return api.client.post(URL, headers=api.headers, json=data)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, retry = list(pool.map(submit, [body, body]))
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json()
    assert api.query('SELECT COUNT(*) FROM app_user_feedback') == [(1,)]
    assert submit({**body, 'content': 'A different message'}).status_code == 409
    for _ in range(4):
        assert submit(payload()).status_code == 200
    assert submit(payload()).status_code == 429
    assert submit(body).json() == first.json()

    headers = {'Authorization': f'Bearer {api.token(43)}'}
    other = api.client.post(URL, headers=headers, json=body)
    assert other.status_code == 200 and other.json() != first.json()
    expired = datetime.now(timezone.utc) - timedelta(hours=2)
    api.query('UPDATE app_user_feedback SET created_at = ? WHERE id = ?',
              (expired.replace(tzinfo=None), first.json()['data']['id']))
    assert submit(payload()).status_code == 200


def test_deleting_a_linked_account_removes_feedback_for_both_profiles(deletion_api):
    from app.models import UserFeedback

    api = deletion_api
    api.add(*(UserFeedback(account_id=account_id, user_id=user_id, submission_id=uuid4().hex,
                           category='other', content=TEXT, is_anchor=account_id == 2,
                           created_at=datetime(2026, 1, 1))
              for account_id, user_id in [(1, 10), (2, 11), (3, 30)]))
    result = api.client.post('/api/user/deleteAccount', headers=api.headers(11))
    assert result.status_code == 200, result.text
    assert api.query(UserFeedback.user_id) == [(30,)]
