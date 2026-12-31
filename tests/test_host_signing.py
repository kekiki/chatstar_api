"""Exercise the single-use browser link with real transactions."""
import asyncio
from datetime import timedelta
import secrets

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

ORIGIN = 'https://sign.example.org'


@pytest.fixture
def signing(tmp_path, monkeypatch):
    env = dict(ENV_MODE='develop', DATABASE_URL='sqlite://', SECRET_KEY='test',
               HOST_SIGNING_PUBLIC_URL=ORIGIN + '/host-signing')
    for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'):
        env[f'R2_{name}'] = 'test'
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    from app.database import Base, get_db, get_db_readonly
    from app.models import GuildSigningAgreement, HostAgreement, HostAgreementAcceptance, HostApplication, HostGuild
    from app.models import HostSettlementConfig, HostSigningInvitation, User
    from app.routers import host_signing as routes

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "signing.db"}', poolclass=NullPool)
    sessions = async_sessionmaker(engine)
    tokens = {kind: secrets.token_urlsafe(32) for kind in ('personal', 'guild')}
    agreement = 'Test agreement\n<script>Not executable.</script>'
    at = routes.now()

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions.begin() as db:
            db.add_all([User(id=12, user_id=1234, is_anchor=False, is_review=False),
                        HostSettlementConfig(id=1, agreement_version='host-v1'),
                        HostAgreement(version='host-v1', body=agreement, sha256=routes.digest(agreement), published_at=at),
                        HostApplication(account_id=12, user_id=1234, country='Test', languages='English',
                                        contact_email='host@example.org', status='approved', updated_at=at),
                        HostGuild(id=19, name='Test guild', paypal_email='guild-paypal@example.org',
                                  verified_at=at, verified_by='admin'),
                        GuildSigningAgreement(version='agency-v1', body=agreement, sha256=routes.digest(agreement),
                                              published_at=at, published_by='admin')])
            for kind, token in tokens.items():
                db.add(HostSigningInvitation(id=kind, token_digest=routes.digest(token), kind=kind,
                        subject_id=12 if kind == 'personal' else 19, user_id=1234 if kind == 'personal' else None,
                        party='Test Name' if kind == 'personal' else 'Test guild', signer_name='Test Name',
                        email='host@example.org' if kind == 'personal' else 'guild@example.org',
                        agreement_version='host-v1' if kind == 'personal' else 'agency-v1', agreement_body=agreement,
                        agreement_sha256=routes.digest(agreement), created_at=at, created_by='admin',
                        expires_at=at + timedelta(days=7)))

    async def write_db():
        async with sessions.begin() as db:
            yield db

    async def read_db():
        async with sessions() as db:
            yield db

    async def snapshot(kind):
        async with sessions() as db:
            return (await db.get(HostSigningInvitation, kind), await db.get(HostApplication, 12),
                    await db.get(User, 12), await db.get(HostAgreementAcceptance, (12, 1234, 'host-v1')))

    async def change(model, key, value, values):
        async with sessions.begin() as db:
            await db.execute(update(model).where(key == value).values(**values))

    asyncio.run(seed())
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides.update({get_db: write_db, get_db_readonly: read_db})
    with TestClient(app, follow_redirects=False) as client:
        def post(action, kind='personal', **data):
            return client.post(f'/host-signing/{action}', json={'token': tokens[kind], **data}, headers={'Origin': ORIGIN})

        def ready(kind='personal'):
            response = post('status', kind)
            assert response.status_code == 200
            return response.json()

        yield dict(post=post, ready=ready, client=client, tokens=tokens, agreement=agreement,
                   snapshot=lambda kind='personal': asyncio.run(snapshot(kind)), routes=routes,
                   alter=lambda model, key, value, **values: asyncio.run(change(model, key, value, values)))
    asyncio.run(engine.dispose())


def signature(record, **updates):
    return dict(sha256=record['sha256'], name='Test Name', language='en', accepted=True) | updates


def test_personal_link_shows_agreement_and_saves_evidence(signing):
    post, client = signing['post'], signing['client']
    page = client.get('/host-signing')
    assert page.status_code == 200 and 'name="viewport"' in page.text
    assert page.headers['referrer-policy'] == 'no-referrer'
    assert "frame-ancestors 'none'" in page.headers['content-security-policy']
    assert client.get('/host-signing/page.js').status_code == 200
    assert client.post('/host-signing/status', json={'token': signing['tokens']['personal']},
                       headers={'Origin': 'https://another.example.org'}).status_code == 403
    record = signing['ready']()
    assert record['body'] == signing['agreement'] and record['user_id'] == 1234
    assert post('code').status_code == 404
    assert post('verify', code='123456').status_code == 404
    assert post('accept', **signature(record, accepted=False)).json()['detail'] == 'consent_required'
    assert post('accept', **signature(record, name='Other', paypal_email='payout@example.org')).json()['detail'] == 'name_mismatch'
    assert post('accept', **signature(record)).json()['detail'] == 'paypal_required'
    result = post('accept', **signature(record, language='zh', paypal_email='payout@example.org'))
    assert result.status_code == 200 and result.json()['reference'] == 'CS-PERSONAL'
    assert result.headers['cache-control'] == 'no-store'
    assert post('accept', **signature(record, paypal_email='payout@example.org')).status_code == 409
    assert post('status').json() == {'status': 'signed'}
    invite, app, user, acceptance = signing['snapshot']()
    assert invite.signed_name == 'Test Name' and invite.agreement_body == record['body']
    assert invite.consent_text == record['consent']['zh']
    assert app.status == 'approved' and not user.is_anchor
    assert (app.paypal_email, app.paypal_agreement_version) == ('payout@example.org', 'host-v1')
    assert acceptance.sha256 == record['sha256']


def test_guild_link_does_not_touch_host(signing):
    post = signing['post']
    record = signing['ready']('guild')
    assert record['party'] == 'Test guild' and record['user_id'] is None
    assert post('accept', 'guild', **signature(record)).status_code == 200
    invite, app, user, acceptance = signing['snapshot']('guild')
    assert invite.subject_id == 19 and invite.signed_at and invite.consent_text == record['consent']['en']
    assert not app.paypal_email and not user.is_anchor and acceptance is None


def test_expiry_revocation_and_contract_version_change(signing, monkeypatch):
    from app.models import GuildSigningAgreement, HostSigningInvitation

    routes = signing['routes']
    old_now = routes.now()
    monkeypatch.setattr(routes, 'now', lambda: old_now + timedelta(days=8))
    assert signing['post']('status').json()['detail'] == 'invalid_link'

    monkeypatch.setattr(routes, 'now', lambda: old_now)
    signing['alter'](HostSigningInvitation, HostSigningInvitation.id, 'personal', revoked_at=routes.now())
    assert signing['post']('status').status_code == 404

    record = signing['ready']('guild')
    signing['alter'](GuildSigningAgreement, GuildSigningAgreement.version, 'agency-v1', version='agency-v2')
    assert signing['post']('accept', 'guild', **signature(record)).json()['detail'] == 'agreement_changed'
    assert signing['post']('status', 'guild').json()['detail'] == 'agreement_changed'
