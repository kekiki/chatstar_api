"""Transactional account cleanup shared by in-app and password-based deletion."""
from fastapi import HTTPException
from sqlalchemy import case, delete, func, select, update

from app.host_appointments import redact_deleted_appointments
from app.host_guild import active_membership
from app.host_settlement import HOST_INCOME_STATES, has_unfinished_call, host_status, lock_host_close, utcnow
from app.models import (
    AndroidAcquisition, Call, CallAudit, CallFeedback, CallReviewInvitation, ChatHistoryRule, ChatMessage,
    DailyUserActivity, HostApplication, Media, TaskRecord,
    User, UserBlock, UserFeedback, UserFollow, UserLike, UserReport,
)
from app.models.task import DailyTaskOnlineTime
from app.profile_album import album_filter, remember_existing_album_item
from app.security.android_restore import revoke_restore_key
from app.security.identity_session import clear_identity_sessions
from app.user_uploads import queue_account_uploads


async def _remove_social_relationships(db, actor_ids):
    # Preserve other users' existing counts (which may include historical adjustments),
    # subtracting only the links that this deletion removes.
    for counter, survivor, removed in (
        (User.follow_count, UserFollow.user_id, UserFollow.follow_user_id),
        (User.fans_count, UserFollow.follow_user_id, UserFollow.user_id),
        (User.like_count, UserLike.like_user_id, UserLike.user_id),
    ):
        counterparty = select(survivor).where(removed.in_(actor_ids))
        removed_count = select(func.count()).where(survivor == User.user_id, removed.in_(actor_ids)).scalar_subquery()
        remaining = func.coalesce(counter, 0) - removed_count
        await db.execute(update(User).where(User.user_id.in_(counterparty), User.user_id.not_in(actor_ids))
                         .values({counter: case((remaining > 0, remaining), else_=0)}))

    for actor, target in ((UserFollow.user_id, UserFollow.follow_user_id), (UserLike.user_id, UserLike.like_user_id),
                          (UserBlock.user_id, UserBlock.block_user_id)):
        await db.execute(delete(actor.class_).where(actor.in_(actor_ids) | target.in_(actor_ids)))


async def remove_account(db, user, host):
    """Caller holds the login owner's lock and, when present, the host profile lock."""
    identities = (user, host) if host else (user,)
    actor_ids = [identity.user_id for identity in identities]
    account_ids = {identity.user_id: identity.id for identity in identities}
    await redact_deleted_appointments(db, account_ids.values())
    application_filter = (HostApplication.account_id == user.id, HostApplication.user_id == user.user_id)
    # Preserve the outstanding host settlement and unfinished call rules.
    if (await host_status(db, host or user)) in HOST_INCOME_STATES:
        for actor_id in actor_ids:
            if await has_unfinished_call(db, actor_id):
                raise HTTPException(409, 'End the current call before deleting your account')
        await lock_host_close(db)
        membership = await active_membership(db, host or user)
        if membership:
            membership.ended_at, membership.ended_by = utcnow(), 'account_deleted'
    await db.execute(delete(HostApplication).where(*application_filter,
                                                 ~HostApplication.status.in_((*HOST_INCOME_STATES, 'closed'))))
    await db.execute(update(HostApplication).where(*application_filter).values(
        status=case((HostApplication.status.in_(('active', 'paused')), 'exiting'), else_=HostApplication.status),
        exit_requested_at=case((HostApplication.status.in_(('active', 'paused')), utcnow()),
                               else_=HostApplication.exit_requested_at),
        contact_email=None,
    ))

    for account_id in account_ids.values():
        await revoke_restore_key(db, account_id)
    await db.execute(delete(AndroidAcquisition).where(AndroidAcquisition.account_id.in_(account_ids.values())))
    album = await db.scalars(select(Media).where(Media.user_id.in_(actor_ids), album_filter()))
    for media in album:
        await remember_existing_album_item(db, account_ids[media.user_id], media)
    # Detach the verified uploads in the same transaction that removes the account.
    await queue_account_uploads(db, account_ids.values())
    await db.execute(delete(Media).where(Media.user_id.in_(actor_ids)))
    await _remove_social_relationships(db, actor_ids)
    await db.execute(delete(DailyTaskOnlineTime).where(DailyTaskOnlineTime.user_id.in_(actor_ids)))
    await db.execute(delete(DailyUserActivity).where(DailyUserActivity.user_id.in_(actor_ids)))
    await db.execute(delete(ChatHistoryRule).where(ChatHistoryRule.account_id.in_(account_ids.values())))
    await db.execute(delete(ChatMessage).where(ChatMessage.sender_id.in_(actor_ids) | ChatMessage.receiver_id.in_(actor_ids)))
    await db.execute(delete(Call).where(Call.user_id.in_(actor_ids) | Call.anchor_id.in_(actor_ids)))
    await db.execute(delete(TaskRecord).where(TaskRecord.user_id.in_(actor_ids)))
    await db.execute(delete(CallFeedback).where(CallFeedback.audit_id.in_(
        select(CallAudit.id).where(CallAudit.user_id.in_(actor_ids)),
    )))
    await db.execute(delete(CallReviewInvitation).where(CallReviewInvitation.user_id.in_(actor_ids)))
    await db.execute(delete(UserReport).where(UserReport.user_id.in_(actor_ids) | UserReport.report_user_id.in_(actor_ids)))

    await db.execute(delete(UserFeedback).where(UserFeedback.account_id.in_(account_ids.values())))

    revoked = clear_identity_sessions(*identities)
    for identity in reversed(identities):
        await db.delete(identity)
    return revoked
