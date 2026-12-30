"""Resolve real user presence from the socket registry and active calls."""
from datetime import datetime
from time import time

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import android_push
from app.ai_settings import get_ai_settings
from app.call_fees import SIMULATED_CALL_TYPES
from app.chat_delivery import is_ai_anchor
from app.host_settlement import HOST_EXIT_STATES, host_status_in
from app.models import Call, Media, SimulatedBilling, User
from app.online_status import BUSY, OFFLINE, ONLINE, PUSH_REACHABLE, get_online_status
from app.ws_manager import ws_manager


def active_simulated_viewers():
    now = datetime.now()
    return select(Call.user_id).outerjoin(SimulatedBilling, SimulatedBilling.call_id == Call.id).where(
        Call.is_ended.is_(False), Call.call_type.in_(SIMULATED_CALL_TYPES),
        or_((SimulatedBilling.billing_period > 0) & (SimulatedBilling.paid_until > now),
            SimulatedBilling.call_id.is_(None) & (Call.legacy_paid_until > now)),
    )


async def get_user_online_statuses(
    db: AsyncSession, users: list[User], *, live_media_user_ids: set[int] | None = None,
) -> dict[int, int]:
    """Batch database lookups, including paid playback where only the viewer is busy."""
    from app.routers.realtime_calls import sessions  # The RTC router imports user models and other routers.

    ai_ids = {user.user_id for user in users if is_ai_anchor(user)}
    ai_online = bool(ai_ids) and (await get_ai_settings(db)).anchors_online
    connected_ids = {user.user_id for user in users
                     if user.user_id not in ai_ids and (
                         ws_manager.is_session_online(user.user_id, user.login_session_id)
                         if user.is_anchor else ws_manager.is_online(user.user_id)
                     )}
    if live_media_user_ids is None:
        live_media_user_ids = set()
        if ai_online:
            live_media_user_ids = set(await db.scalars(select(Media.user_id).where(
                Media.user_id.in_(ai_ids), Media.is_video.is_(True), Media.video_type != 0,
            ).distinct()))

    simulated_candidates = {user.user_id for user in users if user.user_id in connected_ids and not user.is_anchor}
    in_playback = set()
    if simulated_candidates:
        in_playback = set(await db.scalars(
            active_simulated_viewers().where(Call.user_id.in_(simulated_candidates)).distinct(),
        ))

    now_ts = int(time())
    statuses = {}
    push_enabled = bool(android_push.project_id())
    for user in users:
        uid = user.user_id
        if uid in ai_ids:
            statuses[uid] = get_online_status(ai_online and uid in live_media_user_ids, user.fans_count)
        elif uid not in connected_ids:
            # Publish push reachability only for regular users. Old clients also
            # read these statuses and would otherwise offer a dead host dial.
            if not user.is_anchor and push_enabled and user.firebase_token and user.login_session_id:
                statuses[uid] = BUSY if uid in sessions.active or (user.do_not_disturb_until or 0) > now_ts else PUSH_REACHABLE
            else:
                statuses[uid] = OFFLINE
        else:
            rtc = sessions.active.get(uid)
            busy = uid in in_playback or (rtc is not None and (user.is_anchor or rtc.state == 'accepted'))
            statuses[uid] = BUSY if busy or (user.do_not_disturb_until or 0) > now_ts else ONLINE

    # Ending hosting changes published presence, not the account's socket session.
    non_offline_ids = {uid for uid, status in statuses.items() if status != OFFLINE}
    if non_offline_ids:
        exited_ids = await db.scalars(select(User.user_id).where(
            User.user_id.in_(non_offline_ids), host_status_in(User, HOST_EXIT_STATES),
        ))
        for uid in exited_ids:
            statuses[uid] = OFFLINE
    return statuses
