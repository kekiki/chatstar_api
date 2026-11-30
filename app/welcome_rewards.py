"""Grant the first-connection reward at most once per registered device."""
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat_delivery import SYSTEM_USER_ID, store_chat_message
from app.models import DeviceWelcomeReward, User
from app.models.transaction import (
    ASSET_CALL_CARD, ASSET_CHAT_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, TRANSACTION_NEW_REWARD,
)
from app.tools import add_transaction, userinfo_assets_payload
from app.wallet import locked_wallet

_REWARD_ASSETS = (
    ("balance", 100, ASSET_DIAMOND),
    ("call_card_num", 3, ASSET_CALL_CARD),
    ("match_card_num", 3, ASSET_MATCH_CARD),
    ("chat_card_num", 5, ASSET_CHAT_CARD),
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


async def grant_welcome_reward(db: AsyncSession, user_id: int) -> tuple[int, dict] | None:
    """Stage the claim, wallet changes, ledger and welcome message for one commit."""
    user = await locked_wallet(db, user_id)
    if user is None or user.is_review or user.is_reward_received:
        return None
    key = _device_key(user.device_id)
    if key is None:
        return None

    claimed = await db.scalar(_insert_claim(db.get_bind().dialect.name).values(device_key=key)
                              .returning(DeviceWelcomeReward.device_key))
    if claimed is None:
        return None

    user.is_reward_received = True
    for field, amount, asset in _REWARD_ASSETS:
        setattr(user, field, (getattr(user, field) or 0) + amount)
        await add_transaction(user, amount, asset, TRANSACTION_NEW_REWARD, db, notify=False)

    message = store_chat_message(
        db, SYSTEM_USER_ID, user_id, "text",
        "Welcome to Chatstar. Here, you will make many new friends from different regions. Wish you a pleasant experience.",
    )
    await db.flush()
    return message.id, userinfo_assets_payload(user)
