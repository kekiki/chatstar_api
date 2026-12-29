"""Free real-host chat with burst throttling and stranger media protection."""
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ChatMessage, User, UserBlock, UserFollow
from app.models.app_config import AppConfig

# Enable on the ordinary user's app package through the existing AppConfig UI.
# Missing or disabled config preserves the legacy behavior.
CONFIG_KEY = 'free_host_chat_enabled_v2'
MEDIA_LOCKED, RATE_LIMIT, UNAVAILABLE, IMAGE_VIP_REQUIRED = 2412, 2413, 2414, 2415
CHAT_TYPES = ('text', 'image', 'video')


def pair_direction(first, second, a, b):
    return or_(and_(first == a, second == b), and_(first == b, second == a))


async def pair_is_blocked(db: AsyncSession, sender_id: int, receiver_id: int) -> bool:
    return (await db.scalar(select(UserBlock.id).where(
        pair_direction(UserBlock.user_id, UserBlock.block_user_id,
                       sender_id, receiver_id)).limit(1))) is not None


async def free_host_chat_enabled(db: AsyncSession, sender: User, receiver: User) -> bool:
    if sender.is_anchor == receiver.is_anchor or sender.is_review or receiver.is_review:
        return False
    host, ordinary = (sender, receiver) if sender.is_anchor else (receiver, sender)
    if not host.is_real or not ordinary.package_name:
        return False
    raw = await db.scalar(select(AppConfig.value).where(
        AppConfig.package_name == ordinary.package_name, AppConfig.key == CONFIG_KEY,
    ).order_by(AppConfig.id.desc()).limit(1))
    return raw == '1'


async def _sent_text(db: AsyncSession, sender_id: int, receiver_id: int) -> bool:
    return (await db.scalar(select(ChatMessage.id).where(
        ChatMessage.sender_id == sender_id, ChatMessage.receiver_id == receiver_id,
        ChatMessage.msg_type == 'text', ChatMessage.replay_on_reconnect.is_(False),
    ).limit(1))) is not None


async def can_send_chat_media(db: AsyncSession, sender_id: int, receiver_id: int) -> bool:
    # Offline-replayed automation is not consent. Media needs a genuine
    # two-way text conversation or mutual follows; text itself has no such gate.
    if await _sent_text(db, receiver_id, sender_id) and await _sent_text(db, sender_id, receiver_id):
        return True
    directions = await db.scalars(select(UserFollow.user_id).where(
        pair_direction(UserFollow.user_id, UserFollow.follow_user_id,
                       sender_id, receiver_id)).distinct())
    return len(directions.all()) == 2


async def free_message_rejection(db: AsyncSession, sender: User, receiver_id: int,
                                 msg_type: str) -> int | None:
    """Called while holding the sender and recipient row locks, before storing."""
    if msg_type == 'video':
        return UNAVAILABLE
    if msg_type == 'image':
        if not await can_send_chat_media(db, sender.user_id, receiver_id):
            return MEDIA_LOCKED
        if not (sender.is_anchor or sender.is_vip):
            return IMAGE_VIP_REQUIRED
    now = datetime.now(timezone.utc)
    timestamp = int(now.timestamp())
    recent = await db.scalar(select(func.count()).select_from(ChatMessage).where(
        ChatMessage.sender_id == sender.user_id, ChatMessage.created_time > timestamp - 60,
        ChatMessage.msg_type.in_(CHAT_TYPES), ChatMessage.replay_on_reconnect.is_(False),
    ))
    if recent >= 20:
        return RATE_LIMIT
    return None
