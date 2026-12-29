import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def test_login_credential_migration_preserves_legacy_duplicates_and_enforces_new_uniqueness(monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test')
    for key in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{key}', 'test')
    from app.database import _upgrade_user_login_credentials

    engine = create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE app_users (user_id INTEGER PRIMARY KEY, google_id VARCHAR(128))'))
        db.execute(text("INSERT INTO app_users VALUES (1, 'legacy-sub'), (2, 'legacy-sub')"))
        _upgrade_user_login_credentials(db)
        _upgrade_user_login_credentials(db)
        indexes = {index['name']: index['unique'] for index in inspect(db).get_indexes('app_users')}
        assert indexes == {'ix_app_users_google_login_subject': 1}
        assert db.execute(text('SELECT google_id, google_login_subject FROM app_users')).all() == [
            ('legacy-sub', None), ('legacy-sub', None),
        ]
        db.execute(text("UPDATE app_users SET google_login_subject='unique-value' WHERE user_id=1"))
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(text("UPDATE app_users SET google_login_subject='unique-value' WHERE user_id=2"))
    engine.dispose()


def test_client_version_migration_does_not_backfill_or_replace_registration_data(monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test')
    for key in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        monkeypatch.setenv(f'R2_{key}', 'test')
    from app.database import _upgrade_user_app_version

    engine = create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE app_users (id INTEGER PRIMARY KEY, agent VARCHAR(255))'))
        db.execute(text("INSERT INTO app_users VALUES (1, 'ChatStar,1.2.3,123')"))
        _upgrade_user_app_version(db)
        _upgrade_user_app_version(db)
        assert db.execute(text('SELECT agent, last_app_version, last_app_build_number, '
                               'last_app_version_reported_at FROM app_users')).one() == ('ChatStar,1.2.3,123', None, None, None)
    engine.dispose()


def test_device_login_migration_preserves_duplicate_registration_devices(monkeypatch):
    monkeypatch.setenv('ENV_MODE', 'develop')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('SECRET_KEY', 'test')
    from app.database import _upgrade_user_device_login

    engine = create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE app_users (id INTEGER PRIMARY KEY, device_id VARCHAR(64))'))
        db.execute(text("INSERT INTO app_users VALUES (1, 'old-device'), (2, 'old-device'), (3, NULL)"))
        _upgrade_user_device_login(db)
        _upgrade_user_device_login(db)
        assert db.execute(text('SELECT device_id, login_device_id, login_device_credential_digest FROM app_users')).all() == [
            ('old-device', None, None), ('old-device', None, None), (None, None, None),
        ]
        db.execute(text("UPDATE app_users SET login_device_id='old-device' WHERE id=1"))
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(text("UPDATE app_users SET login_device_id='old-device' WHERE id=2"))
    engine.dispose()
