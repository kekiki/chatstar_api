"""Exercise the actual WebAuthn verifier with synthetic ES256 credentials."""
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from webauthn.helpers import bytes_to_base64url

PKG = "com.chatstar.kekiki"
RP = "api.chatstarapp.xyz"
FINGERPRINT = ":".join(["2A"] * 32)
ORIGIN = "android:apk-key-hash:" + bytes_to_base64url(bytes([42] * 32))
PREFIX = "/api/auth/androidRestore/"


class RestoreKey:
    def __init__(self, creation):
        self.user_handle = creation["user"]["id"]
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.raw_id = os.urandom(32)
        self.credential_id = bytes_to_base64url(self.raw_id)

    def _proof(self, client_data, **response):
        return {"credential": json.dumps({
            "id": self.credential_id, "rawId": self.credential_id, "type": "public-key",
            "response": {"clientDataJSON": bytes_to_base64url(client_data), **response},
        })}

    @staticmethod
    def _client_data(kind, challenge, origin):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}).encode()

    def registration(self, challenge):
        key = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: key.x.to_bytes(32, "big"), -3: key.y.to_bytes(32, "big")})
        authenticator_data = hashlib.sha256(RP.encode()).digest() + b"\x45" + bytes(4) + bytes(16)
        authenticator_data += len(self.raw_id).to_bytes(2, "big") + self.raw_id + cose
        attestation = cbor2.dumps({"fmt": "none", "authData": authenticator_data, "attStmt": {}})
        return self._proof(self._client_data("webauthn.create", challenge, ORIGIN),
                           attestationObject=bytes_to_base64url(attestation))

    def assertion(self, challenge, *, origin=ORIGIN, rp=RP, user_handle=None, flags=1, wrong_signature=False):
        # Restore has UP but intentionally no UV; allow both genuine UP and test UP=false.
        client_data = self._client_data("webauthn.get", challenge, origin)
        auth_data = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + bytes(4)
        key = ec.generate_private_key(ec.SECP256R1()) if wrong_signature else self.key
        signature = key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return self._proof(client_data, authenticatorData=bytes_to_base64url(auth_data),
                           signature=bytes_to_base64url(signature), userHandle=user_handle or self.user_handle)


@pytest.fixture
def app_client(monkeypatch, tmp_path):
    monkeypatch.setenv("ENV_MODE", "develop")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("SECRET_KEY", "test")
    for key in ("ACCESS_KEY", "SECRET_KEY", "ACCOUNT_ID", "BUCKET_NAME", "ENDPOINT", "PUBLIC_DOMAIN"):
        monkeypatch.setenv(f"R2_{key}", "test")
    monkeypatch.setenv("ANDROID_RESTORE_SHA256_CERT_FINGERPRINTS", FINGERPRINT)

    from app.database import Base, get_db, get_db_readonly
    from app.models import AppList
    from app.routers import android_restore, auth, users
    from main import android_asset_links

    monkeypatch.setattr("app.activity.record_user_activity", AsyncMock())
    monkeypatch.setattr(auth.ws_manager, "revoke_session", AsyncMock())
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restore.db'}")
    sessions = async_sessionmaker(engine, autoflush=False)

    @event.listens_for(engine.sync_engine, "connect")
    def enforce_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    @asynccontextmanager
    async def lifespan(_):
        async with engine.begin() as conn:
            # Match deployed databases: app_users.id is the only unique numeric key.
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX ix_app_users_user_id"))
            await conn.execute(text("CREATE INDEX ix_app_users_user_id ON app_users (user_id)"))
            # Keep the pre-existing User-to-AppList reference valid with FK checks on.
            await conn.execute(text("CREATE UNIQUE INDEX test_app_package_unique ON app_list (package_name)"))
        async with sessions.begin() as db:
            db.add(AppList(package_name=PKG, app_name="ChatStar"))
        yield
        await engine.dispose()

    async def database():
        async with sessions.begin() as db:
            yield db

    app = FastAPI(lifespan=lifespan)
    app.state.test_sessions = sessions
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(android_restore.router)
    app.add_api_route("/.well-known/assetlinks.json", android_asset_links)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_db_readonly] = database
    with TestClient(app, client=("192.0.2.10", 12345), headers={"package-name": PKG, "device-id": "old-device"}) as client:
        yield client


def _token(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]["accessToken"]


def _enroll(client, token):
    headers = {"Authorization": token}
    options = client.post(PREFIX + "registrationOptions", headers=headers)
    assert options.status_code == 200, options.text
    creation = options.json()["data"]
    key = RestoreKey(creation)
    proof = key.registration(creation["challenge"])
    response = client.post(PREFIX + "register", headers=headers, json=proof)
    assert response.status_code == 200, response.text
    return key, proof


def _challenge(client):
    return client.post(PREFIX + "authenticationOptions").json()["data"]["challenge"]


def test_guest_restore_returns_same_account_and_invalidates_old_session(app_client):
    client = app_client
    original = client.post("/api/auth/loginGuest")
    old_token = _token(original)
    key, registration = _enroll(client, old_token)
    assert client.post(PREFIX + "register", headers={"Authorization": old_token}, json=registration).status_code == 401
    challenge = _challenge(client)
    proof = key.assertion(challenge)
    restored = client.post(PREFIX + "authenticate", json=proof, headers={"device-id": "new-device"})
    token = _token(restored)
    assert token != old_token
    assert restored.json()["data"]["user"]["user_id"] == original.json()["data"]["user"]["user_id"]
    assert client.get("/api/user/info", headers={"Authorization": old_token}).status_code == 401
    assert client.get("/api/user/info", headers={"Authorization": token}).status_code == 200
    assert client.post(PREFIX + "authenticate", json=proof).status_code == 401
    assert client.post("/api/auth/logout", headers={"Authorization": old_token}).status_code == 401
    # A fresh challenge still works after migration: the OS transferred the same credId.
    restored_again = _token(client.post(PREFIX + "authenticate", json=key.assertion(_challenge(client))))
    assert client.post("/api/auth/logout", headers={"Authorization": restored_again}).status_code == 200
    assert client.get("/api/user/info", headers={"Authorization": restored_again}).status_code == 401
    assert client.post(PREFIX + "authenticate", json=key.assertion(_challenge(client))).status_code == 401


def test_linked_host_restore_uses_owner_key_while_host_session_is_active(app_client):
    from sqlalchemy import select

    from app.models import HostApplication, User

    client = app_client
    original = client.post('/api/auth/loginGuest')
    _token(original)
    user_id = original.json()['data']['user']['user_id']
    host_id = 100000042

    async def provision_host():
        async with client.app.state.test_sessions.begin() as db:
            owner = await db.scalar(select(User).where(User.user_id == user_id))
            host = User(user_id=host_id, is_anchor=True)
            db.add(host)
            await db.flush()
            db.add(HostApplication(account_id=owner.id, user_id=user_id, host_account_id=host.id,
                                   host_user_id=host_id, status='active', country='US', languages='English',
                                   updated_at=datetime.now(timezone.utc)))

    client.portal.call(provision_host)
    signed_in = client.post('/api/auth/loginGuest')
    previous = _token(signed_in)
    assert signed_in.json()['data']['user']['user_id'] == host_id
    key, _ = _enroll(client, previous)

    for _ in range(2):
        result = client.post(PREFIX + 'authenticate', json=key.assertion(_challenge(client)),
                             headers={'user-agent': 'ChatStar,3.2.1,321'})
        token = _token(result)
        assert result.json()['data']['user']['user_id'] == host_id
        assert result.json()['data']['alternateUserId'] == user_id
        assert client.get('/api/user/info', headers={'Authorization': previous}).status_code == 401
        previous = token

    async def versions():
        async with client.app.state.test_sessions() as db:
            return (await db.execute(select(User.user_id, User.last_app_version, User.last_app_build_number)
                                     .where(User.user_id.in_([user_id, host_id])).order_by(User.user_id))).all()

    assert client.portal.call(versions) == [(user_id, '3.2.1', '321'), (host_id, None, None)]
    assert client.post('/api/user/reportAppVersion', headers={'Authorization': previous,
                       'user-agent': 'ChatStar,3.2.2,322'}).status_code == 200
    assert client.portal.call(versions) == [(user_id, '3.2.2', '322'), (host_id, None, None)]
    assert client.post('/api/auth/logout', headers={'Authorization': previous}).status_code == 200
    assert client.post(PREFIX + 'authenticate', json=key.assertion(_challenge(client))).status_code == 401


def test_restore_fails_closed_when_public_user_id_is_ambiguous(app_client):
    from app.models import User

    login = app_client.post("/api/auth/loginGuest")
    token = _token(login)
    key, _ = _enroll(app_client, token)
    user_id = login.json()["data"]["user"]["user_id"]

    async def duplicate_public_id():
        async with app_client.app.state.test_sessions.begin() as db:
            db.add(User(user_id=user_id, package_name=PKG))

    app_client.portal.call(duplicate_public_id)
    assert app_client.post(PREFIX + "authenticate", json=key.assertion(_challenge(app_client))).status_code == 401
    assert app_client.post(PREFIX + "registrationOptions", headers={"Authorization": token}).status_code == 401


@pytest.mark.parametrize("change", [
    {"origin": "https://api.chatstarapp.xyz"}, {"rp": "other.invalid"}, {"user_handle": "AA"},
    {"flags": 0}, {"wrong_signature": True},
])
def test_restore_rejects_untrusted_proofs(app_client, change):
    token = _token(app_client.post("/api/auth/loginGuest"))
    key, _ = _enroll(app_client, token)
    challenge = _challenge(app_client)
    assert app_client.post(PREFIX + "authenticate", json=key.assertion(challenge, **change)).status_code == 401
    assert app_client.get("/api/user/info", headers={"Authorization": token}).status_code == 200
    assert app_client.post(PREFIX + "authenticate", json=key.assertion(challenge)).status_code == 200


@pytest.mark.parametrize("action", ["new_login", "set_password", "delete_account", "delete_by_password"])
def test_old_backups_are_revoked_on_account_lifecycle_changes(app_client, action):
    client = app_client
    login = client.post("/api/auth/loginGuest")
    headers = {"Authorization": _token(login)}
    password = {"password": "example-password"}
    if action == "delete_by_password":
        assert client.post("/api/user/setPassword", headers=headers, json=password).status_code == 200
    key, _ = _enroll(client, headers["Authorization"])
    if action == "new_login":
        response = client.post("/api/auth/loginGuest")
    elif action == "set_password":
        response = client.post("/api/user/setPassword", headers=headers, json=password)
    elif action == "delete_by_password":
        username = login.json()["data"]["user"]["user_id"]
        response = client.post("/api/user/deleteAccountWithAccountPassword", json={"username": username, **password})
    else:
        response = client.post("/api/user/deleteAccount", headers=headers)
    assert response.status_code == 200, response.text
    assert client.post(PREFIX + "authenticate", json=key.assertion(_challenge(client))).status_code == 401


def test_challenges_are_scoped_and_expire(app_client, monkeypatch):
    from app.security import android_restore

    token = _token(app_client.post("/api/auth/loginGuest"))
    key, _ = _enroll(app_client, token)
    assert app_client.post(PREFIX + "authenticationOptions", headers={"package-name": "other.app"}).status_code == 404
    challenge = _challenge(app_client)
    assert app_client.post(PREFIX + "register", json=key.registration(challenge), headers={"Authorization": token}).status_code == 401
    later = android_restore.time() + android_restore.CHALLENGE_TTL_SECONDS + 1
    monkeypatch.setattr(android_restore, "time", lambda: later)
    assert app_client.post(PREFIX + "authenticate", json=key.assertion(challenge)).status_code == 401


def test_asset_links_and_restore_fail_closed_without_the_play_signing_certificate(app_client, monkeypatch):
    response = app_client.get("/.well-known/assetlinks.json")
    assert response.headers["content-type"] == "application/json"
    assert response.json() == [{
        "relation": ["delegate_permission/common.get_login_creds"],
        "target": {"namespace": "android_app", "package_name": PKG, "sha256_cert_fingerprints": [FINGERPRINT]},
    }]
    monkeypatch.delenv("ANDROID_RESTORE_SHA256_CERT_FINGERPRINTS")
    assert app_client.get("/.well-known/assetlinks.json").status_code == 404
    assert app_client.post(PREFIX + "authenticationOptions").status_code == 404
    assert app_client.post("/api/auth/loginGuest").status_code == 200
