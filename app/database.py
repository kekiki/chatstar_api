"""
Database configuration and session management.
"""
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from .config import DATABASE_URL


def build_async_engine_url(database_url: str):
    """Convert a Postgres URL to asyncpg format and normalize SSL args."""
    if database_url.startswith("sqlite"):
        async_url = database_url.replace("sqlite://", "sqlite+aiosqlite://", 1)
        return async_url, {"check_same_thread": False}

    if database_url.startswith("postgresql://"):
        async_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgres://"):
        async_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    else:
        async_url = database_url

    parsed = urlparse(async_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    connect_args = {}

    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    if sslmode in ("require", "verify-ca", "verify-full"):
        connect_args["ssl"] = True
    elif sslmode == "disable":
        connect_args["ssl"] = False

    cleaned_url = urlunparse(parsed._replace(query=urlencode(query)))
    return cleaned_url, connect_args


ASYNC_DATABASE_URL, ASYNC_CONNECT_ARGS = build_async_engine_url(DATABASE_URL)

engine_kwargs = {
    "echo": False,
    "pool_pre_ping": True,
}
if DATABASE_URL.startswith(("postgresql://", "postgres://")):
    engine_kwargs.update(
        {
            "pool_size": 10,
            "max_overflow": 20,
            "pool_recycle": 300,
        }
    )

engine = create_async_engine(
    ASYNC_DATABASE_URL,
    connect_args=ASYNC_CONNECT_ARGS,
    **engine_kwargs,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
)

Base = declarative_base()


def _upgrade_host_booking_slot_duration(sync_conn) -> None:
    """Allow the 3-minute pilot duration on an existing schedule table."""
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    if not inspector.has_table('host_booking_slots'):
        return
    constraints = inspector.get_check_constraints('host_booking_slots')
    old = next((item for item in constraints
                if item.get('name') == 'ck_host_booking_slot_minutes'
                and '5, 10' in (item.get('sqltext') or '')), None)
    if old is None:
        return
    if sync_conn.dialect.name == 'postgresql':
        sync_conn.execute(text('ALTER TABLE host_booking_slots DROP CONSTRAINT IF EXISTS ck_host_booking_slot_minutes'))
        sync_conn.execute(text(
            'ALTER TABLE host_booking_slots ADD CONSTRAINT ck_host_booking_slot_minutes '
            'CHECK (minutes IN (3, 5, 10))'
        ))
        return
    if sync_conn.dialect.name != 'sqlite':
        return
    # SQLite cannot alter a CHECK constraint. Rebuild this additive table while
    # preserving existing rows and the same named indexes.
    from app.models.host_booking_slot import HostBookingSlot

    for index in inspector.get_indexes('host_booking_slots'):
        name = index.get('name')
        if name:
            sync_conn.execute(text(f' DROP INDEX IF EXISTS "{name}"'.lstrip()))
    sync_conn.execute(text('ALTER TABLE host_booking_slots RENAME TO host_booking_slots_old'))
    HostBookingSlot.__table__.create(sync_conn)
    sync_conn.execute(text(
        'INSERT INTO host_booking_slots (id, host_id, starts_at, minutes, status, source) '
        'SELECT id, host_id, starts_at, minutes, status, source FROM host_booking_slots_old'
    ))
    sync_conn.execute(text('DROP TABLE host_booking_slots_old'))


def _upgrade_pay_orders(sync_conn) -> None:
    """Lightweight startup migration: add Google Play columns to existing tables.

    `create_all` does not alter existing tables, so add the Google Play
    columns and indexes manually (idempotent).
    """
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    if not inspector.has_table("pay_orders"):
        return
    columns = {c["name"] for c in inspector.get_columns("pay_orders")}
    if "purchase_token" not in columns:
        sync_conn.execute(text("ALTER TABLE pay_orders ADD COLUMN purchase_token VARCHAR"))
    if "google_order_id" not in columns:
        sync_conn.execute(text("ALTER TABLE pay_orders ADD COLUMN google_order_id VARCHAR"))
    if "google_granted_diamonds" not in columns:
        sync_conn.execute(text("ALTER TABLE pay_orders ADD COLUMN google_granted_diamonds INTEGER"))
    if "product_snapshot" not in columns:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE pay_orders ADD COLUMN{guard} product_snapshot JSON'))
    sync_conn.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_pay_orders_purchase_token ON pay_orders (purchase_token)")
    )
    sync_conn.execute(
        text("CREATE INDEX IF NOT EXISTS ix_pay_orders_google_order_id ON pay_orders (google_order_id)")
    )


def _upgrade_app_users(sync_conn) -> None:
    """Add the marker that distinguishes real hosts from simulated hosts."""
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    columns = {column["name"] for column in inspector.get_columns("app_users")}
    if "is_real" in columns:
        return
    if "supports_realtime_call" in columns:  # Preserve settings in local pilot databases.
        sync_conn.execute(text("ALTER TABLE app_users RENAME COLUMN supports_realtime_call TO is_real"))
        return
    # PostgreSQL guards concurrent upgrades; SQLite uses the inspection above.
    guard = " IF NOT EXISTS" if sync_conn.dialect.name == "postgresql" else ""
    sync_conn.execute(text(
        f"ALTER TABLE app_users ADD COLUMN{guard} is_real BOOLEAN NOT NULL DEFAULT FALSE"
    ))


def _upgrade_user_app_version(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name, definition in {
        'last_app_version': 'VARCHAR(64)',
        'last_app_build_number': 'VARCHAR(64)',
        'last_app_version_reported_at': 'BIGINT',
    }.items():
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} {name} {definition}'))


def _upgrade_user_login_time(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'last_login_time' not in columns:
        sync_conn.execute(text(
            f'ALTER TABLE app_users ADD COLUMN{guard} last_login_time BIGINT'
        ))


def _upgrade_call_billing(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for table, ddl in {
        'realtime_call_billing': {'payer_id': 'INTEGER', 'last_renewed_at': 'TIMESTAMP',
                                  'previous_paid_until': 'TIMESTAMP', 'billing_period': 'INTEGER',
                                  'applied_period': 'INTEGER',
                                  'host_usd_managed': 'BOOLEAN NOT NULL DEFAULT FALSE',
                                  'host_wallet_income_disabled': 'BOOLEAN NOT NULL DEFAULT FALSE',
                                  'card_income_supported': 'BOOLEAN NOT NULL DEFAULT FALSE',
                                  'card_income_enabled': 'BOOLEAN NOT NULL DEFAULT FALSE'},
        'simulated_call_billing': {'first_income_credited': 'BOOLEAN NOT NULL DEFAULT FALSE'},
        'call_audits': {'is_match': 'BOOLEAN', 'tracks_assets': 'BOOLEAN NOT NULL DEFAULT FALSE',
                        'connection_ms': 'INTEGER'},
        'app_calls': {'legacy_first_diamond_charge': 'INTEGER', 'legacy_call_price': 'INTEGER',
                      'legacy_paid_until': 'TIMESTAMP', 'legacy_income_credited': 'INTEGER NOT NULL DEFAULT 0',
                      'host_wallet_income_disabled': 'BOOLEAN NOT NULL DEFAULT FALSE'},
    }.items():
        columns = {column['name'] for column in inspector.get_columns(table)}
        for name, definition in ddl.items():
            if name not in columns:
                sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} {name} {definition}'))


def _upgrade_user_presence(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    if 'do_not_disturb_until' not in columns:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(
            f'ALTER TABLE app_users ADD COLUMN{guard} do_not_disturb_until INTEGER NOT NULL DEFAULT 0'
        ))


def _upgrade_user_login_session(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    if 'login_session_id' not in columns:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} login_session_id VARCHAR(32)'))


def _upgrade_user_login_credentials(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'google_login_subject' not in columns:
        sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} google_login_subject VARCHAR(128)'))
    sync_conn.execute(text(
        'CREATE UNIQUE INDEX IF NOT EXISTS ix_app_users_google_login_subject ON app_users (google_login_subject)'
    ))


def _upgrade_user_device_login(sync_conn):
    """Add the default-device association without rewriting historical registrations."""
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    columns = {column['name'] for column in inspector.get_columns('app_users')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name in ('login_device_id', 'login_device_credential_digest'):
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} {name} VARCHAR(64)'))
    sync_conn.execute(text(
        'CREATE UNIQUE INDEX IF NOT EXISTS ix_app_users_login_device_id ON app_users (login_device_id)'
    ))


def _upgrade_chat_message_replay(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('chat_messages')}
    postgres = sync_conn.dialect.name == 'postgresql'
    guard = ' IF NOT EXISTS' if postgres else ''
    for name in ('replay_on_reconnect', 'refresh_assets_on_delivery'):
        if name not in columns:
            sync_conn.execute(text(
                f'ALTER TABLE chat_messages ADD COLUMN{guard} {name} BOOLEAN NOT NULL DEFAULT FALSE'
            ))
    true_literal, false_literal = ('TRUE', 'FALSE') if postgres else ('1', '0')
    sync_conn.execute(text(
        'CREATE INDEX IF NOT EXISTS ix_chat_messages_pending_asset_refresh '
        'ON chat_messages (receiver_id, id) '
        f'WHERE refresh_assets_on_delivery IS {true_literal} AND is_delivered IS {false_literal}'
    ))
    sync_conn.execute(text(
        'CREATE INDEX IF NOT EXISTS ix_chat_messages_pending_replay '
        'ON chat_messages (receiver_id, sender_id, id) '
        f'WHERE replay_on_reconnect IS {true_literal} AND is_delivered IS {false_literal}'
    ))


def _upgrade_media_playback(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    private_storage = 'BOOLEAN NOT NULL DEFAULT FALSE'
    for table, definitions in {
        'app_medias': {'object_key': 'VARCHAR', 'private_storage': private_storage, 'album_position': 'INTEGER'},
        'app_calls': {'object_key': 'VARCHAR', 'media_id': 'INTEGER', 'private_storage': private_storage},
    }.items():
        columns = {column['name'] for column in inspector.get_columns(table)}
        for name, definition in definitions.items():
            if name not in columns:
                sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} {name} {definition}'))

    # Backfill only objects previously copied to the private bucket. Keep the
    # legacy allowlist for old call snapshots and their playback policies.
    from .config import PRIVATE_PLAYBACK_OBJECT_KEYS
    from .media_playback import managed_object_key

    if not PRIVATE_PLAYBACK_OBJECT_KEYS:
        return
    rows = sync_conn.execute(text(
        'SELECT id, object_key, url FROM app_medias '
        'WHERE private_storage = FALSE AND is_video = TRUE AND video_type IN (1, 2)'
    )).all()
    updates = []
    for media_id, object_key, url in rows:
        key = object_key or managed_object_key(url)
        if key in PRIVATE_PLAYBACK_OBJECT_KEYS:
            updates.append({'id': media_id, 'key': key, 'previous_key': object_key, 'previous_url': url})
    if updates:
        sync_conn.execute(text(
            "UPDATE app_medias SET private_storage = TRUE, object_key = :key, url = '' "
            'WHERE id = :id AND private_storage = FALSE AND is_video = TRUE AND video_type IN (1, 2) '
            'AND object_key IS NOT DISTINCT FROM :previous_key AND url IS NOT DISTINCT FROM :previous_url'
        ), updates)


def _upgrade_host_exit(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for table, name, definition in (
        ('host_applications', 'exit_requested_at', 'TIMESTAMP'),
        ('host_payouts', 'is_final', 'BOOLEAN NOT NULL DEFAULT FALSE'),
    ):
        if name not in {column['name'] for column in inspector.get_columns(table)}:
            sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} {name} {definition}'))
    sync_conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_host_final_payout '
                           'ON host_payouts (account_id) WHERE is_final = TRUE'))


def _upgrade_host_agreement(sync_conn):
    from sqlalchemy import inspect, text

    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    inspector = inspect(sync_conn)
    additions = (
        ('host_settlement_config', 'agreement_version', 'VARCHAR(32)'),
        ('host_settlement_config', 'agreement_draft', 'TEXT'),
        ('host_applications', 'paypal_agreement_version', 'VARCHAR(32)'),
    )
    for table, name, definition in additions:
        if name not in {column['name'] for column in inspector.get_columns(table)}:
            sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} {name} {definition}'))

    # ``create_all`` does not widen columns that were created by an older
    # release. PostgreSQL enforces VARCHAR lengths, so explicitly widen every
    # agreement-version column there. SQLite treats VARCHAR(n) as TEXT and
    # therefore needs no table rebuild for this additive change.
    if sync_conn.dialect.name == 'postgresql':
        for table, name in (
            ('host_settlement_config', 'agreement_version'),
            ('host_applications', 'paypal_agreement_version'),
            ('host_agreements', 'version'),
            ('host_agreement_acceptances', 'version'),
        ):
            sync_conn.execute(text(f'ALTER TABLE {table} ALTER COLUMN {name} TYPE VARCHAR(32)'))


def _upgrade_host_identity(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('host_applications')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name in ('host_account_id', 'host_user_id'):
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE host_applications ADD COLUMN{guard} {name} INTEGER'))
        sync_conn.execute(text(f'CREATE UNIQUE INDEX IF NOT EXISTS uq_host_applications_{name} '
                               f'ON host_applications ({name})'))


def _upgrade_host_rejection(sync_conn):
    from sqlalchemy import inspect, text

    if 'rejection_reason' not in {column['name'] for column in inspect(sync_conn).get_columns('host_applications')}:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE host_applications ADD COLUMN{guard} rejection_reason VARCHAR(500)'))


def _upgrade_host_card_income(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    columns = {column['name'] for column in inspector.get_columns('host_settlement_config')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'card_income_enabled' not in columns:
        sync_conn.execute(text(
            f'ALTER TABLE host_settlement_config ADD COLUMN{guard} '
            'card_income_enabled BOOLEAN NOT NULL DEFAULT FALSE'
        ))


def _upgrade_host_shares(sync_conn):
    from sqlalchemy import inspect, text

    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    inspector = inspect(sync_conn)
    # Old earnings used no net-revenue adjustment, so backfill only the factor (100%).
    for table, defaults in (
        # A newly created/empty installation starts at the approved 60% regular
        # host share. Existing earnings keep their historical 50% snapshot; the
        # guarded backfill below never rewrites a live config with history.
        ('host_settlement_config', {'call_share_bps': 6000, 'gift_share_bps': 6000, 'net_revenue_bps': 10000}),
        # Rows added to a legacy earnings table need a conservative historical
        # value because their original contract cannot be reconstructed.
        ('host_earnings', {'share_bps': 5000, 'net_revenue_bps': 10000}),
    ):
        columns = {column['name'] for column in inspector.get_columns(table)}
        for name, default in defaults.items():
            if name not in columns:
                sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} {name} '
                                       f'INTEGER NOT NULL DEFAULT {default} CHECK ({name} BETWEEN 0 AND 10000)'))

    # Fresh databases created before the 60%/70% launch decision can have the
    # old 50% singleton row. Upgrade it only when no earning exists yet; once
    # there is history, leave the operator's configured rate untouched so this
    # migration cannot silently change an active contract.
    if inspector.has_table('host_settlement_config') and inspector.has_table('host_earnings'):
        has_history = sync_conn.execute(text('SELECT 1 FROM host_earnings LIMIT 1')).first()
        if not has_history:
            sync_conn.execute(text('''UPDATE host_settlement_config
                SET call_share_bps = 6000, gift_share_bps = 6000
                WHERE id = 1 AND call_share_bps = 5000 AND gift_share_bps = 5000'''))


def _upgrade_host_recruitment_terms(sync_conn):
    """Add separate recruitment-period rates and an immutable per-host window."""
    from sqlalchemy import inspect, text

    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    inspector = inspect(sync_conn)
    config_columns = {column['name'] for column in inspector.get_columns('host_settlement_config')}
    for name, definition in {
        'recruiting_call_share_bps': "INTEGER NOT NULL DEFAULT 7000 CHECK (recruiting_call_share_bps BETWEEN 0 AND 10000)",
        'recruiting_gift_share_bps': "INTEGER NOT NULL DEFAULT 7000 CHECK (recruiting_gift_share_bps BETWEEN 0 AND 10000)",
        'recruiting_days': 'INTEGER NOT NULL DEFAULT 90',
    }.items():
        if name not in config_columns:
            sync_conn.execute(text(f'ALTER TABLE host_settlement_config ADD COLUMN{guard} {name} {definition}'))

    application_columns = {column['name'] for column in inspector.get_columns('host_applications')}
    for name, definition in {
        'recruiting_started_at': 'TIMESTAMP',
        'recruiting_until': 'TIMESTAMP',
    }.items():
        if name not in application_columns:
            sync_conn.execute(text(f'ALTER TABLE host_applications ADD COLUMN{guard} {name} {definition}'))
    sync_conn.execute(text('CREATE INDEX IF NOT EXISTS ix_host_applications_recruiting_until '
                           'ON host_applications (recruiting_until)'))


def _upgrade_package_payment_channels(sync_conn):
    from sqlalchemy import JSON, bindparam, inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('package_payment_channels')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'channels' not in columns:
        sync_conn.execute(text(f'ALTER TABLE package_payment_channels ADD COLUMN{guard} channels JSON'))
    update = text('''UPDATE package_payment_channels SET channels = :channels
                     WHERE channels IS NULL AND mode = :mode''').bindparams(bindparam('channels', type_=JSON))
    for mode, channels in {'google_play': ['google_play'], 'paypal': ['paypal'], 'both': ['google_play', 'paypal']}.items():
        sync_conn.execute(update, {'mode': mode, 'channels': channels})
    sync_conn.execute(text('UPDATE package_payment_channels SET channels = :channels WHERE channels IS NULL')
                      .bindparams(bindparam('channels', value=[], type_=JSON)))


def _upgrade_catalog_availability(sync_conn):
    """Keep existing products and gifts enabled by default."""
    from sqlalchemy import Text, inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for table in ('app_products', 'app_gifts'):
        if not inspector.has_table(table):
            continue
        columns = {column['name']: column['type'] for column in inspector.get_columns(table)}
        if 'enabled' not in columns:
            sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} enabled BOOLEAN NOT NULL DEFAULT TRUE'))
        if table == 'app_products':
            for name in ('start_version', 'end_version'):
                if name not in columns:
                    sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN{guard} {name} VARCHAR(32) NOT NULL DEFAULT '0'"))
            if 'catalog_created_at' not in columns:
                sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} catalog_created_at BIGINT'))

        elif (sync_conn.dialect.name == 'postgresql' and 'gift_name' in columns
              and not isinstance(columns['gift_name'], Text)):
            sync_conn.execute(text('ALTER TABLE app_gifts ALTER COLUMN gift_name TYPE TEXT'))


def _upgrade_product_channel_rewards(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_products')}
    if 'channel_rewards' not in columns:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE app_products ADD COLUMN{guard} channel_rewards JSON'))


def _upgrade_paypal_checkouts(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('paypal_checkouts')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name, definition in {
        'environment': "VARCHAR(8) NOT NULL DEFAULT 'sandbox'",
        'benefits': 'JSON',
        'vip_granted_until': 'INTEGER',
        'first_capture_started': 'BOOLEAN NOT NULL DEFAULT FALSE',
    }.items():
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE paypal_checkouts ADD COLUMN{guard} {name} {definition}'))


def _upgrade_host_guild_routing(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for table in ('host_earnings', 'realtime_call_billing'):
        if 'guild_membership_id' not in {col['name'] for col in inspector.get_columns(table)}:
            sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} guild_membership_id INTEGER'))


def _upgrade_independent_guild_commission(sync_conn):
    from sqlalchemy import inspect, text
    from app.models.host_guild import HostGuildMembership, MEMBERSHIP_TERMS_CHECK, MEMBERSHIP_TERMS_SQL

    table = HostGuildMembership.__table__
    inspector = inspect(sync_conn)
    columns = {col['name'] for col in inspector.get_columns(table.name)}
    if 'guild_commission_bps' in columns:
        return
    quote = sync_conn.dialect.identifier_preparer.quote
    if sync_conn.dialect.name == 'postgresql':
        # Serialize this upgrade when more than one API process starts.
        sync_conn.execute(text('LOCK TABLE host_guild_memberships IN ACCESS EXCLUSIVE MODE'))
        inspector = inspect(sync_conn)
        if any(col['name'] == 'guild_commission_bps' for col in inspector.get_columns(table.name)):
            return
        for constraint in inspector.get_check_constraints(table.name):
            rule = constraint.get('sqltext') or ''
            if all(token in rule for token in ('guild_collect', 'platform_split', 'host_bps', 'host_paypal')):
                sync_conn.execute(text(f"ALTER TABLE host_guild_memberships DROP CONSTRAINT {quote(constraint['name'])}"))
        sync_conn.execute(text('ALTER TABLE host_guild_memberships ADD COLUMN guild_commission_bps INTEGER'))
        sync_conn.execute(text(f'ALTER TABLE host_guild_memberships ADD CONSTRAINT {MEMBERSHIP_TERMS_CHECK} '
                               f'CHECK ({MEMBERSHIP_TERMS_SQL})'))
    elif sync_conn.dialect.name == 'sqlite':
        # No inbound foreign keys: earning and RTC snapshots store plain IDs.
        # Force a DML transaction before SQLite DDL so the replacement is atomic.
        sync_conn.execute(text('UPDATE host_guild_memberships SET id = id WHERE 0'))
        inspector = inspect(sync_conn)
        if any(col['name'] == 'guild_commission_bps' for col in inspector.get_columns(table.name)):
            return
        for index in inspector.get_indexes(table.name):
            sync_conn.execute(text(f"DROP INDEX {quote(index['name'])}"))
        sync_conn.execute(text('ALTER TABLE host_guild_memberships RENAME TO host_guild_memberships_before_commission'))
        table.create(sync_conn)
        old_columns = ', '.join(quote(col.name) for col in table.columns if col.name in columns)
        sync_conn.execute(text(f'INSERT INTO host_guild_memberships ({old_columns}) '
                               f'SELECT {old_columns} FROM host_guild_memberships_before_commission'))
        sync_conn.execute(text('DROP TABLE host_guild_memberships_before_commission'))


def _upgrade_welcome_reward_notice(sync_conn):
    from sqlalchemy import inspect, text

    if 'welcome_reward_notice' not in {col['name'] for col in inspect(sync_conn).get_columns('app_users')}:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        # Nullable with no default or backfill: existing accounts have no notice.
        sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} welcome_reward_notice JSON'))


def _upgrade_task_audience(sync_conn):
    from sqlalchemy import inspect, text

    if 'audience' not in {column['name'] for column in inspect(sync_conn).get_columns('app_tasks')}:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f"ALTER TABLE app_tasks ADD COLUMN{guard} audience VARCHAR(8) NOT NULL DEFAULT 'user'"))


def _upgrade_host_task_timezone(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    columns = {column['name'] for column in inspector.get_columns('app_users')}
    for name, definition in (('host_task_timezone', 'VARCHAR(64)'), ('host_task_timezone_set_at_ms', 'BIGINT')):
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} {name} {definition}'))
    if 'host_task_timezone' not in {column['name'] for column in inspector.get_columns('app_task_records')}:
        sync_conn.execute(text(f'ALTER TABLE app_task_records ADD COLUMN{guard} host_task_timezone VARCHAR(64)'))


def _upgrade_host_appointments(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('host_appointments')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name, definition in {
        'sandbox': 'BOOLEAN NOT NULL DEFAULT TRUE',
        'automatic_attendance': 'BOOLEAN NOT NULL DEFAULT FALSE',
        'guest_history_hidden': 'BOOLEAN NOT NULL DEFAULT FALSE',
        'host_reminder_claimed_at': 'BIGINT',
        'guest_wait_since': 'BIGINT', 'guest_seen_at': 'BIGINT',
        'host_wait_since': 'BIGINT', 'host_seen_at': 'BIGINT',
        'guest_presence_key': 'VARCHAR(128)', 'host_presence_key': 'VARCHAR(128)',
        'rtc_session_id': 'VARCHAR(32)', 'charged_diamonds': 'INTEGER', 'settled_at': 'BIGINT',
    }.items():
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE host_appointments ADD COLUMN{guard} {name} {definition}'))
    sync_conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ix_host_appointments_rtc_session '
                           'ON host_appointments (rtc_session_id)'))
    if sync_conn.dialect.name == 'postgresql':
        # The sandbox table had user FKs. Keep financial IDs but allow account deletion.
        preparer = sync_conn.dialect.identifier_preparer
        for fk in inspect(sync_conn).get_foreign_keys('host_appointments'):
            if fk['referred_table'] == 'app_users' and fk['constrained_columns'] in (['guest_id'], ['host_id']):
                name = preparer.quote(fk['name'])
                sync_conn.execute(text(f'ALTER TABLE host_appointments DROP CONSTRAINT IF EXISTS {name}'))


async def init_db_tables():
    """Create database tables for all registered models and run schema upgrades."""
    import app.models
    from sqlalchemy import text
    from app.host_task_timezone import backfill_host_task_timezones
    from app.welcome_rewards import backfill_claimed_devices

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_upgrade_host_appointments)
        await conn.run_sync(_upgrade_host_booking_slot_duration)
        await conn.run_sync(_upgrade_task_audience)
        await conn.run_sync(_upgrade_host_task_timezone)
        await conn.run_sync(_upgrade_package_payment_channels)
        await conn.run_sync(_upgrade_product_channel_rewards)
        await conn.run_sync(_upgrade_catalog_availability)
        await conn.run_sync(_upgrade_paypal_checkouts)
        await conn.execute(text("INSERT INTO host_settlement_config (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))
        await conn.run_sync(_upgrade_host_exit)
        await conn.run_sync(_upgrade_host_agreement)
        await conn.run_sync(_upgrade_host_identity)
        await conn.run_sync(_upgrade_host_rejection)
        await conn.run_sync(_upgrade_host_shares)
        await conn.run_sync(_upgrade_host_recruitment_terms)
        await conn.run_sync(_upgrade_host_guild_routing)
        await conn.run_sync(_upgrade_independent_guild_commission)
        await conn.run_sync(_upgrade_host_card_income)
        await conn.run_sync(_upgrade_pay_orders)
        await conn.run_sync(_upgrade_app_users)
        await conn.run_sync(_upgrade_welcome_reward_notice)
        await conn.run_sync(_upgrade_user_presence)
        await conn.run_sync(_upgrade_user_login_session)
        await conn.run_sync(_upgrade_user_login_credentials)
        await conn.run_sync(_upgrade_user_device_login)
        await conn.run_sync(_upgrade_user_app_version)
        await conn.run_sync(_upgrade_user_login_time)
        await conn.run_sync(_upgrade_chat_message_replay)
        await conn.run_sync(_upgrade_call_billing)
        await conn.run_sync(_upgrade_media_playback)
        await conn.run_sync(backfill_claimed_devices)
        await conn.run_sync(backfill_host_task_timezones)


# Use function-scoped Depends for these HTTP sessions. Routes and their auth
# dependencies must use the same scope to share a session and release its
# connection before response background tasks run.
async def get_db():
    """Dependency to get an async database session with transaction handling."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            if session.in_transaction():
                await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_db_readonly():
    """Dependency to get an async database session for read-only requests."""
    async with AsyncSessionLocal() as session:
        yield session
