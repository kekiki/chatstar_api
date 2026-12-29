"""Grant the configured registration reward at most once per device."""
from hashlib import sha256

from sqlalchemy import inspect, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat_delivery import SYSTEM_USER_ID, store_chat_message
from app.models import AppNewUserReward, DeviceWelcomeReward, User
from app.models.transaction import (
    ASSET_CALL_CARD, ASSET_CHAT_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, TRANSACTION_NEW_REWARD,
)
from app.tools import add_transaction

_REWARD_ASSETS = (
    ("balance", "diamonds", ASSET_DIAMOND),
    ("call_card_num", "call_cards", ASSET_CALL_CARD),
    ("match_card_num", "match_cards", ASSET_MATCH_CARD),
    ("chat_card_num", "chat_cards", ASSET_CHAT_CARD),
)


def _device_key(device_id: str | None) -> str | None:
    normalized = (device_id or "").strip()
    return sha256(normalized.encode("utf-8")).hexdigest() if normalized else None


def _insert_claim(dialect_name: str):
    insert = sqlite_insert if dialect_name == "sqlite" else postgres_insert
    return insert(DeviceWelcomeReward).on_conflict_do_nothing(index_elements=["device_key"])


def backfill_claimed_devices(conn: Connection) -> None:
    """Record grants made before device-level tracking, without reissuing assets."""
    device_ids = conn.scalars(
        select(User.device_id).where(User.is_reward_received.is_(True), User.device_id.is_not(None))
        .distinct().order_by(User.device_id)
    )
    for batch in device_ids.partitions(500):
        keys = {key for device_id in batch if (key := _device_key(device_id))}
        if keys:
            conn.execute(_insert_claim(conn.dialect.name), [{"device_key": key} for key in sorted(keys)])


async def grant_welcome_reward(db: AsyncSession, user: User) -> None:
    """Stage the first grant in the transaction that creates the account."""
    if not inspect(user).pending or user.is_review or user.is_reward_received:
        return
    key = _device_key(user.device_id)
    if key is None:
        return

    config = await db.get(AppNewUserReward, user.package_name)
    if config is None or not config.enabled:
        return
    amounts = {field: getattr(config, column) for field, column, _ in _REWARD_ASSETS}
    if not any(amounts.values()):
        return

    claimed = await db.scalar(_insert_claim(db.get_bind().dialect.name).values(device_key=key)
                              .returning(DeviceWelcomeReward.device_key))
    if claimed is None:
        return

    user.is_reward_received = True
    user.welcome_reward_notice = amounts
    for field, _, asset in _REWARD_ASSETS:
        amount = amounts[field]
        if amount:
            setattr(user, field, (getattr(user, field) or 0) + amount)
            await add_transaction(user, amount, asset, TRANSACTION_NEW_REWARD, db, notify=False)

    store_chat_message(
        db, SYSTEM_USER_ID, user.user_id, "text",
        "Welcome to Chatstar. Here, you will make many new friends from different regions. Wish you a pleasant experience.",
        replay_on_reconnect=True,
    )


async def take_welcome_reward_notice(db: AsyncSession, user: User, session_id: str) -> dict | None:
    """Consume the popup payload once, without granting or modifying any assets."""
    notice = user.welcome_reward_notice
    if not notice:
        return None
    taken = await db.scalar(update(User).where(
        User.user_id == user.user_id,
        User.login_session_id == session_id,
        User.welcome_reward_notice.is_not(None),
    ).values(welcome_reward_notice=None).returning(User.user_id).execution_options(synchronize_session=False))
    return notice if taken is not None else None
