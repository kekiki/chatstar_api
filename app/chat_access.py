"""Free real-host chat, with a transactional allowance for first contacts."""
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ChatMessage, User, UserBlock, UserFollow
from app.models.app_config import AppConfig
from app.models.message import ChatIntroduction

# Absent or invalid config leaves the legacy behavior unchanged. Set to 3 for
# the pilot on the ordinary user's app package using the existing AppConfig UI.
CONFIG_KEY = 'free_host_chat_daily_limit_v2'
WAIT_FOR_REPLY, DAILY_LIMIT, MEDIA_LOCKED, RATE_LIMIT, UNAVAILABLE = range(2410, 2415)
CHAT_TYPES = ('text', 'image', 'video')


def pair_direction(first, second, a, b):
    return or_(and_(first == a, second == b), and_(first == b, second == a))


async def pair_is_blocked(db: AsyncSession, sender_id: int, receiver_id: int) -> bool:
    return (await db.scalar(select(UserBlock.id).where(
        pair_direction(UserBlock.user_id, UserBlock.block_user_id,
                       sender_id, receiver_id)).limit(1))) is not None


async def free_host_chat_limit(db: AsyncSession, sender: User, receiver: User) -> int | None:
    if sender.is_anchor == receiver.is_anchor or sender.is_review or receiver.is_review:
        return None
    host, ordinary = (sender, receiver) if sender.is_anchor else (receiver, sender)
    if not host.is_real or not ordinary.package_name:
        return None
    raw = await db.scalar(select(AppConfig.value).where(
        AppConfig.package_name == ordinary.package_name, AppConfig.key == CONFIG_KEY,
    ).order_by(AppConfig.id.desc()).limit(1))
    try:
        limit = int(raw)
    except (ValueError, TypeError):
        return None
    return limit if 1 <= limit <= 20 else None


async def _sent_text(db: AsyncSession, sender_id: int, receiver_id: int) -> bool:
    return (await db.scalar(select(ChatMessage.id).where(
        ChatMessage.sender_id == sender_id, ChatMessage.receiver_id == receiver_id,
        ChatMessage.msg_type == 'text', ChatMessage.replay_on_reconnect.is_(False),
    ).limit(1))) is not None


async def can_continue_chat(db: AsyncSession, sender_id: int, receiver_id: int,
                            *, for_media: bool = False) -> bool:
    # Offline-replayed automation is not consent. The recipient of an intro
    # can answer by text; media needs a two-way conversation or mutual follows.
    if await _sent_text(db, receiver_id, sender_id) and (
        not for_media or await _sent_text(db, sender_id, receiver_id)
    ):
        return True
    directions = await db.scalars(select(UserFollow.user_id).where(
        pair_direction(UserFollow.user_id, UserFollow.follow_user_id,
                       sender_id, receiver_id)).distinct())
    return len(directions.all()) == 2


async def free_message_rejection(db: AsyncSession, sender_id: int, receiver_id: int,
                                 msg_type: str, limit: int) -> int | None:
    """Called while holding the sender and recipient row locks, before storing."""
    now = datetime.now(timezone.utc)
    timestamp = int(now.timestamp())
    recent = await db.scalar(select(func.count()).select_from(ChatMessage).where(
        ChatMessage.sender_id == sender_id, ChatMessage.created_time > timestamp - 60,
        ChatMessage.msg_type.in_(CHAT_TYPES), ChatMessage.replay_on_reconnect.is_(False),
    ))
    if recent >= 20:
        return RATE_LIMIT
    if await can_continue_chat(db, sender_id, receiver_id, for_media=msg_type != 'text'):
        return None
    if msg_type != 'text':
        return MEDIA_LOCKED
    if (await _sent_text(db, sender_id, receiver_id)
            or await db.get(ChatIntroduction, (sender_id, receiver_id)) is not None):
        return WAIT_FOR_REPLY
    day_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    used = await db.scalar(select(func.count()).select_from(ChatIntroduction).where(
        ChatIntroduction.sender_id == sender_id, ChatIntroduction.created_time >= day_start,
    ))
    if used >= limit:
        return DAILY_LIMIT
    db.add(ChatIntroduction(sender_id=sender_id, receiver_id=receiver_id, created_time=timestamp))
    return None
