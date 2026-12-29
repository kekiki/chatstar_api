import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def operations_api(monkeypatch, tmp_path):
    for key, value in {'ENV_MODE': 'develop', 'DATABASE_URL': 'sqlite://',
                       'SECRET_KEY': 'test-secret'}.items():
        monkeypatch.setenv(key, value)
    for key in ('R2_ACCESS_KEY', 'R2_SECRET_KEY', 'R2_ACCOUNT_ID', 'R2_BUCKET_NAME',
                'R2_ENDPOINT', 'R2_PUBLIC_DOMAIN'):
        monkeypatch.setenv(key, 'test')
    from contextlib import asynccontextmanager
    from app.routers import discovery_operations as operations

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "operations.sqlite"}')
    db_factory = async_sessionmaker(engine)
    state = SimpleNamespace(slots=(), package='com.chatstar.kekiki',
                           viewer=SimpleNamespace(package_name='com.chatstar.kekiki',
                                                  is_review=False, is_anchor=False,
                                                  last_app_version=None))

    @asynccontextmanager
    async def lifespan(_app):
        async with engine.begin() as connection:
            await connection.run_sync(operations.AppConfig.__table__.create)
        yield
        await engine.dispose()

    async def db():
        async with db_factory() as session:
            yield session

    def configure(settings, package=None):
        import sqlite3
        with sqlite3.connect(tmp_path / 'operations.sqlite') as conn:
            conn.execute('INSERT INTO app_config (package_name, key, value) VALUES (?, ?, ?)',
                         (package or state.package, operations.CONFIG_KEY, json.dumps(settings)))

    app = FastAPI(lifespan=lifespan)
    app.include_router(operations.router)
    app.dependency_overrides[operations.get_db_readonly] = db
    app.dependency_overrides[operations.current_user_readonly] = lambda: state.viewer
    with TestClient(app) as client:
        def get(*, production_inventory=False, app_version=None, language=None):
            state.viewer.package_name = state.package
            if production_inventory:
                app.dependency_overrides.pop(operations.bookable_slots, None)
            else:
                app.dependency_overrides[operations.bookable_slots] = lambda: state.slots
            headers = {key: value for key, value in (('X-App-Version', app_version), ('user-languageCode', language)) if value}
            result = client.get('/api/discovery/operations', headers=headers)
            assert result.status_code == 200, result.text
            assert result.headers['cache-control'] == 'no-store'
            return result.json()['data']

        def slot(slot_id='slot-1', minutes_ahead=180, duration=5, price=18000):
            return operations.BookableSlot(slot_id, 'Scheduled Host',
                datetime.now(timezone.utc) + timedelta(minutes=minutes_ahead), duration, price)

        yield SimpleNamespace(get=get, configure=configure, state=state, slot=slot)


def test_defaults_and_unbookable_inventory_do_not_display_a_booking_banner(operations_api):
    api = operations_api
    assert api.get(production_inventory=True) == {'cards': ['recruitment'], 'slots': [], 'contacts': [
        {'kind': 'email', 'value': 'nilingqi623@gmail.com'}]}
    api.state.slots = (api.slot(minutes_ahead=40), api.slot(duration=7), api.slot(price=0))
    assert api.get()['cards'] == ['recruitment']
    api.configure({'booking_enabled': True, 'recruitment_enabled': False})
    assert api.get() == {'cards': [], 'slots': [], 'contacts': []}


def test_booking_banner_is_first_only_when_the_reservation_adapter_returns_inventory(operations_api):
    api = operations_api
    api.state.slots = (api.slot('late', 200), api.slot('three', 160, 3, 10800), api.slot('too-soon', 30), api.slot('first', 120))
    data = api.get()
    assert data['cards'] == ['booking', 'recruitment']
    assert [item['id'] for item in data['slots']] == ['first', 'three', 'late']
    assert data['slots'][0]['price_diamonds'] == 18000
    api.configure({'booking_enabled': True, 'recruitment_enabled': False})
    assert api.get()['cards'] == ['booking']
    assert api.get(production_inventory=True) == {'cards': [], 'slots': [], 'contacts': []}
    api.configure({'booking_enabled': False, 'recruitment_enabled': False})
    assert api.get() == {'cards': [], 'slots': [], 'contacts': []}


def test_only_enabled_safe_contacts_for_the_authenticated_app_are_public(operations_api):
    api = operations_api
    api.configure({'booking_enabled': False}, package='other-app')
    api.configure({'recruitment_enabled': True, 'contacts': [
        {'kind': 'telegram', 'enabled': True, 'value': 'ChatstarOfficial'},
        {'kind': 'email', 'enabled': False, 'value': 'private@example.test'},
        {'kind': 'whatsapp', 'enabled': True, 'value': 'javascript:malicious'},
        {'kind': 'email', 'enabled': True, 'value': 'public@example.test'},
        {'kind': 'telegram', 'enabled': True, 'value': 'DuplicateChannel'},
    ]})
    assert api.get() == {'cards': ['recruitment'], 'slots': [], 'contacts': [
        {'kind': 'telegram', 'value': 'ChatstarOfficial'},
        {'kind': 'email', 'value': 'public@example.test'},
    ]}

    api.state.package = 'unconfigured-app'
    assert api.get() == {'cards': [], 'slots': [], 'contacts': []}


def test_generic_banners_filter_by_enabled_version_host_visibility_and_review(operations_api):
    api = operations_api
    api.configure({'banners': [
        {'id': 'old', 'sort': 2, 'background_url': 'https://cdn.example/old.webp',
         'title': 'Old', 'link_url': 'https://example/old', 'enabled': True,
         'start_version': '1.0.2', 'host_visible': True},
        {'id': 'first', 'sort': 1, 'background_url': 'https://cdn.example/first.webp',
         'title': 'First', 'link_url': 'https://example/first', 'enabled': True,
         'start_version': '0', 'host_visible': False},
        {'id': 'off', 'sort': 0, 'background_url': 'https://cdn.example/off.webp',
         'title': 'Off', 'link_url': 'https://example/off', 'enabled': False},
        {'id': 'bad', 'sort': 0, 'background_url': 'javascript:bad',
         'title': 'Bad', 'link_url': 'https://example/bad', 'enabled': True},
    ]})
    assert [banner['id'] for banner in api.get(app_version='1.0.1')['banners']] == ['first']
    api.state.viewer.is_anchor = True
    assert [banner['id'] for banner in api.get(app_version='1.0.2')['banners']] == ['old']

def test_generic_banner_response_is_empty_for_review_and_requires_http_urls(operations_api):
    api = operations_api
    api.configure({'banners': [
        {'id': 'review', 'background_url': 'https://cdn.example/banner.webp',
         'title': 'Review hidden', 'link_url': 'https://example.test',
         'enabled': True, 'start_version': '0'},
    ]})
    api.state.viewer.is_review = True
    assert api.get()['banners'] == []


def test_native_banners_respect_destination_availability_and_keep_web_links(operations_api):
    api = operations_api
    routes = ['/discovery/booking', '/discovery/cooperation', '/storePage', '/vipPage',
              'https://example.test/path?q=' + 'a' * 600, '/callGoing', '//example.test', 'https://[bad']
    api.configure({'banners': [
        {'id': str(index), 'background_url': 'https://cdn.example/banner.webp', 'title': 'Banner',
         'link_url': route, 'enabled': True, 'host_visible': True, 'start_version': '1.0.3'}
        for index, route in enumerate(routes)
    ]})
    assert api.get(app_version='1.0.2')['banners'] == []
    data = api.get(app_version='1.0.3')
    assert [b['link_url'] for b in data['banners']] == routes[1:5]
    assert data['slots'] == []
    assert data['cards'] == []
    assert data['contacts'] == [{'kind': 'email', 'value': 'nilingqi623@gmail.com'}]
    api.state.slots = (api.slot(),)
    data = api.get(app_version='1.0.3')
    assert [b['link_url'] for b in data['banners']] == routes[:5]
    assert [slot['id'] for slot in data['slots']] == ['slot-1']
    api.state.viewer.is_anchor = True
    data = api.get(app_version='1.0.3')
    assert [b['link_url'] for b in data['banners']] == [routes[1], routes[4]]
    assert data['slots'] == []
    api.state.viewer.is_review = True
    assert api.get(app_version='1.0.3') == {'banners': [], 'cards': [], 'contacts': [], 'slots': []}


def test_multilingual_banner_uses_requested_language_and_skips_empty_translations(operations_api):
    api = operations_api
    parts = ['Book a video call with participating hosts and discover your next conversation.',
             'Pesan panggilan video sekarang', 'احجز مكالمة فيديو', '', 'Đặt cuộc gọi', 'कॉल बुक करें',
             'Mag-book ng tawag', 'Reserva una llamada', 'Agendar uma chamada', 'Arama planla', '预约通话']
    api.configure({'banners': [{'id': 'local', 'title': '|'.join(parts), 'background_url': 'https://example.test/bg',
        'link_url': 'https://example.test/link', 'enabled': True}]})
    for language, index in [('ar', 2), ('zh-CN', 10), ('fil', 6), ('th', 0), ('unknown', 0), (None, 0)]:
        banner, = api.get(language=language)['banners']
        assert banner['title'] == parts[index]
