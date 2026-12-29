from fastapi.testclient import TestClient


def test_retired_web_routes_return_not_found(monkeypatch):
    for name, value in {
        'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://', 'SECRET_KEY': 'test',
        **{f'R2_{key}': 'test' for key in (
            'ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN',
        )},
    }.items():
        monkeypatch.setenv(name, value)

    from main import app

    client = TestClient(app, follow_redirects=False)
    for path in ('/privacy', '/terms', '/child-safety'):
        assert client.get(path).status_code == 404, path
    assert client.get('/health').json() == {'status': 'ok'}
