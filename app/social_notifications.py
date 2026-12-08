"""After-commit social notifications and opt-in AI anchor reactions."""

import random
from typing import Literal

from fastapi import BackgroundTasks
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat_delivery import SYSTEM_USER_ID, deliver_pending_chat_messages, is_ai_anchor, store_chat_message
from app.models import User, UserBlock, UserFollow, UserLike
from app.wallet import locked_wallet
from app.ws_manager import (
    WS_EVENT_USER_BE_FOLLOWED, WS_EVENT_USER_BE_LIKED, WS_EVENT_USER_SOCIAL_COUNTS_CHANGED, ws_manager,
)


async def lock_social_users(db: AsyncSession, actor_id: int, recipient_id: int) -> tuple[User | None, User | None]:
    """Serialize edits to both users, using the same locking order as calls."""
    users = {user_id: await locked_wallet(db, user_id) for user_id in sorted({actor_id, recipient_id})}
    return users[actor_id], users[recipient_id]


async def _social_pair_is_blocked(db: AsyncSession, actor_id: int, recipient_id: int) -> bool:
    return await db.scalar(select(UserBlock.id).where(or_(
        (UserBlock.user_id == recipient_id) & (UserBlock.block_user_id == actor_id),
        (UserBlock.user_id == actor_id) & (UserBlock.block_user_id == recipient_id),
    )).limit(1)) is not None


async def notify_social_counts_changed(
    db: AsyncSession, background: BackgroundTasks, actor: User, recipient: User,
) -> None:
    """Notify of a removal without a chat message or an increase badge."""
    if not is_ai_anchor(recipient) and not await _social_pair_is_blocked(db, actor.user_id, recipient.user_id):
        background.add_task(ws_manager.send_to_user, recipient.user_id, WS_EVENT_USER_SOCIAL_COUNTS_CHANGED, {})


async def notify_social_interaction(
    db: AsyncSession, background: BackgroundTasks, actor: User, recipient: User, action: Literal["follow", "like"],
) -> None:
    if is_ai_anchor(recipient) or await _social_pair_is_blocked(db, actor.user_id, recipient.user_id):
        return

    nickname = (actor.nickname or "").strip() or f"User {actor.user_id}"
    if action == "follow":
        text = f"{nickname}(ID:{actor.user_id}) followed you."
        event, data = WS_EVENT_USER_BE_FOLLOWED, {"fans_count": recipient.fans_count}
    else:
        text = f"{nickname}(ID:{actor.user_id}) liked you."
        event, data = WS_EVENT_USER_BE_LIKED, {"like_count": recipient.like_count}

    message = store_chat_message(db, SYSTEM_USER_ID, recipient.user_id, "text", text, replay_on_reconnect=True)
    await db.flush()
    # Counts are included for older app versions; updated clients treat this as a refresh hint.
    background.add_task(deliver_pending_chat_messages, recipient.user_id, message_id=message.id)
    background.add_task(ws_manager.send_to_user, recipient.user_id, event, data)


async def maybe_add_ai_reaction(db: AsyncSession, background: BackgroundTasks, user: User, anchor: User) -> None:
    """Let AI anchors reciprocate at most once per action while both rows are locked."""
    if not is_ai_anchor(anchor) or is_ai_anchor(user) or user.user_id == anchor.user_id:
        return

    if await _social_pair_is_blocked(db, anchor.user_id, user.user_id):
        return

    if random.random() < 0.5:
        if await db.scalar(select(UserFollow.id).where(
            UserFollow.user_id == anchor.user_id, UserFollow.follow_user_id == user.user_id,
        ).limit(1)) is not None:
            return
        db.add(UserFollow(user_id=anchor.user_id, follow_user_id=user.user_id))
        anchor.follow_count = (anchor.follow_count or 0) + 1
        user.fans_count = (user.fans_count or 0) + 1
        await notify_social_interaction(db, background, anchor, user, "follow")
    else:
        if await db.scalar(select(UserLike.id).where(
            UserLike.user_id == anchor.user_id, UserLike.like_user_id == user.user_id,
        ).limit(1)) is not None:
            return
        db.add(UserLike(user_id=anchor.user_id, like_user_id=user.user_id))
        user.like_count = (user.like_count or 0) + 1
        await notify_social_interaction(db, background, anchor, user, "like")
