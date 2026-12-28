"""Per-viewer deletion watermarks shared by history, push lookup and replay."""
from time import time

from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat_access import pair_direction
from app.media_playback import public_asset_url
from app.models import ChatHistoryRule, ChatMessage, User, UserBlock

ALL_PEERS = 0


def visible_chat_message(peer_id, *, account_id: int | None = None):
    scope = (ChatHistoryRule.account_id == account_id if account_id is not None else
             ChatHistoryRule.account_id.in_(select(User.id).where(User.user_id == ChatMessage.receiver_id)
                                            .correlate(ChatMessage)))
    return ~select(ChatHistoryRule.account_id).where(
        scope,
        or_(ChatHistoryRule.peer_id == ALL_PEERS, ChatHistoryRule.peer_id == peer_id),
        ChatHistoryRule.through_id >= ChatMessage.id,
    ).correlate(ChatMessage).exists()


async def history_rules(db: AsyncSession, viewer: User, system_id: int) -> dict:
    blocked = select(UserBlock.id).where(
        UserBlock.user_id == viewer.user_id, UserBlock.block_user_id == ChatHistoryRule.peer_id,
    ).correlate(ChatHistoryRule).exists()
    # Public IDs can be ambiguous in legacy data. Do not return duplicate
    # rules or pick profile metadata from an arbitrary account in that case.
    peer_account = (select(func.min(User.id)).where(User.user_id == ChatHistoryRule.peer_id)
                    .having(func.count(User.id) == 1).correlate(ChatHistoryRule).scalar_subquery())
    query = (select(ChatHistoryRule, User.id, User.nickname, User.avatar, blocked)
             .outerjoin(User, User.id == peer_account)
             .where(ChatHistoryRule.account_id == viewer.id)
             .order_by(ChatHistoryRule.revision))
    rows = (await db.execute(query)).all()
    rules = []
    for rule, existing_peer, nickname, avatar, is_blocked in rows:
        keep = rule.keep_conversation and not is_blocked and (existing_peer is not None or rule.peer_id == system_id)
        rules.append({'peer_id': rule.peer_id, 'through_id': rule.through_id,
                      'cleared_at': rule.cleared_at, 'revision': rule.revision, 'keep_conversation': keep,
                      'nickname': (nickname or '') if keep else '',
                      'avatar': (public_asset_url(avatar) or '') if keep else ''})
    return {'rules': rules}


async def update_history_rule(db: AsyncSession, viewer: User, peer_id: int, *, keep: bool):
    # Serialize mutations using the viewer's row, including the first write and
    # clear-all. A counterpart's rule uses a different lock and namespace.
    current = await db.scalar(select(User.id).where(
        User.id == viewer.id, User.login_session_id == viewer.login_session_id,
    ).with_for_update())
    if current is None:
        raise HTTPException(401, 'Login session is no longer active')
    viewer_id = viewer.user_id
    revision = await db.scalar(select(func.max(ChatHistoryRule.revision))
                               .where(ChatHistoryRule.account_id == viewer.id)) or 0
    message_filter = (or_(ChatMessage.sender_id == viewer_id, ChatMessage.receiver_id == viewer_id)
                      if peer_id == ALL_PEERS else
                      pair_direction(ChatMessage.sender_id, ChatMessage.receiver_id, viewer_id, peer_id))
    latest = await db.scalar(select(ChatMessage.id).where(message_filter).order_by(ChatMessage.id.desc()).limit(1)) or 0
    if peer_id == ALL_PEERS:
        # Messages may have been removed by account deletion. Never move an
        # existing cutoff backward. All older per-peer rules are superseded.
        prior = await db.scalar(select(func.max(ChatHistoryRule.through_id))
                                .where(ChatHistoryRule.account_id == viewer.id)) or 0
        latest = max(latest, prior)
        await db.execute(delete(ChatHistoryRule).where(ChatHistoryRule.account_id == viewer.id,
                                                       ChatHistoryRule.peer_id != ALL_PEERS))
    rule = await db.get(ChatHistoryRule, (viewer.id, peer_id))
    if rule is None:
        rule = ChatHistoryRule(account_id=viewer.id, peer_id=peer_id, through_id=0)
        db.add(rule)
    rule.through_id = max(rule.through_id, latest)
    rule.revision = revision + 1
    rule.cleared_at = int(time())
    rule.keep_conversation = keep
    await db.flush()
