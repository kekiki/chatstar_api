from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

PATH = '/api/presence'


@pytest.fixture
def presence_api(monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    for key in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{key}', 'test')
    from app.routers import admin_presence
    from main import api, app

    db = SimpleNamespace(scalars=AsyncMock(), get=AsyncMock(return_value=None))
    monkeypatch.setitem(api.dependency_overrides, admin_presence.get_db_readonly, lambda: db)
    client = TestClient(app)  # Do not start the real database or background monitors.
    try:
        yield client, db
    finally:
        client.close()


@pytest.mark.parametrize('ids', [[], [0], [2**31], [True], list(range(1, 102))])
def test_presence_rejects_invalid_batches(presence_api, ids):
    client, db = presence_api
    assert client.post(PATH, json={'user_ids': ids}).status_code == 422
    db.scalars.assert_not_awaited()


@pytest.mark.parametrize('ai_online', [True, False])
def test_public_presence_uses_app_statuses_and_omits_missing_users(presence_api, monkeypatch, ai_online):
    from app import presence
    from app.models import User
    from app.models.ai_settings import default_ai_settings

    client, db = presence_api
    if not ai_online:
        settings = default_ai_settings()
        settings.anchors_online = False
        db.get.return_value = settings
    monkeypatch.setattr(presence.ws_manager, 'is_session_online',
                        lambda uid, sid: uid in {1, 4} and sid == 'session')
    monkeypatch.setattr(presence.android_push, 'project_id', lambda: 'test-push')
    db.scalars.side_effect = [
        [
            User(user_id=1, is_anchor=True, is_real=True, login_session_id='session'),
            User(user_id=2, is_anchor=False),
            User(user_id=3, is_anchor=True, is_real=False, fans_count=2),
            User(user_id=4, is_anchor=True, is_real=True, login_session_id='session',
                 do_not_disturb_until=int(time()) + 60),
            User(user_id=5, is_anchor=False, firebase_token='device-token', login_session_id='session'),
        ],
        *([[3]] if ai_online else []),  # No live media lookup when AI anchors are offline.
        [],  # No accounts ending their hosting cooperation
    ]
    response = client.post(PATH, json={'user_ids': [1, 2, 3, 4, 5, 6, 1]})
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {'statuses': {'1': 0, '2': 1, '3': 2 if ai_online else 1, '4': 3, '5': 4}}
