"""Measure foreground time from consecutive authenticated WebSocket signals."""
import datetime as dt
import logging

from sqlalchemy.exc import SQLAlchemyError

from app import database
from app.activity import REPORT_TZ
from app.host_task_timezone import initialize_host_task_zone
from app.models.task import DailyTaskOnlineTime, task_audience
from app.wallet import locked_wallet

logger = logging.getLogger(__name__)
MAX_GAP = dt.timedelta(seconds=45)  # Client normally reports every 30 seconds.
UTC_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
MILLISECOND = dt.timedelta(milliseconds=1)


def now():
    return dt.datetime.now(dt.timezone.utc)


def epoch_ms(timestamp):
    return (timestamp - UTC_EPOCH) // MILLISECOND


def task_day(timestamp, zone=REPORT_TZ):
    return timestamp.astimezone(zone).date()


def _day_segments(start_ms, end_ms, zone):
    """Split a short UTC heartbeat interval when its civil date changes.

    Search the UTC timeline rather than assuming a day lasts 24 hours or that
    local 00:00 exists (some zones change clocks at midnight).
    """
    def day_at(ms):
        return task_day(UTC_EPOCH + ms * MILLISECOND, zone)

    while start_ms < end_ms:
        day = day_at(start_ms)
        if day_at(end_ms - 1) == day:
            yield day, start_ms, end_ms
            return
        first, last = start_ms + 1, end_ms - 1
        while first < last:
            mid = (first + last) // 2
            if day_at(mid) == day:
                first = mid + 1
            else:
                last = mid
        yield day, start_ms, first
        start_ms = first


async def online_minutes(db, user, day):
    row = await db.get(DailyTaskOnlineTime, (user.user_id, day, task_audience(user)))
    if row is None:
        return 0
    if user.is_anchor:
        cutover = user.host_task_timezone_set_at_ms
        if cutover is None or row.last_end_ms <= cutover:
            return 0
    return row.online_ms // 60_000


async def record_interval(db, user_id, session_id, start, end):
    if not dt.timedelta(0) < end - start <= MAX_GAP:
        return
    # Serialize by account across sockets/workers and validate the active login
    # under the same lock. Neither elapsed time nor identity comes from the client.
    user = await locked_wallet(db, user_id)
    if not user or user.login_session_id != session_id:
        return
    zone = initialize_host_task_zone(user, epoch_ms(now())) if user.is_anchor else REPORT_TZ
    if zone is None:
        return
    start_ms, end_ms = epoch_ms(start), epoch_ms(end)
    cutover = user.host_task_timezone_set_at_ms if user.is_anchor else None
    if cutover is not None:
        start_ms = max(start_ms, cutover)
    audience = task_audience(user)
    for day, first_ms, stop_ms in _day_segments(start_ms, end_ms, zone):
        row = await db.get(DailyTaskOnlineTime, (user_id, day, audience))
        if row is None:
            db.add(DailyTaskOnlineTime(user_id=user_id, task_date=day, audience=audience,
                                       online_ms=stop_ms - first_ms, last_end_ms=stop_ms))
        elif cutover is not None and row.last_end_ms <= cutover:
            # Do not reuse minutes accumulated before the account calendar was set.
            row.online_ms, row.last_end_ms = stop_ms - first_ms, stop_ms
        elif stop_ms > row.last_end_ms:
            # Overlapping sockets must not multiply the same time interval.
            row.online_ms += stop_ms - max(first_ms, row.last_end_ms)
            row.last_end_ms = stop_ms


class OnlineTaskClock:
    """A new connection/foreground period must start a fresh measurement."""

    def __init__(self):
        self.previous = None

    async def observe(self, user_id, session_id, phase):
        timestamp = now()
        if phase == "start":
            self.previous = timestamp
            return
        previous = self.previous
        if previous is None:
            return
        self.previous = None if phase == "stop" else timestamp
        if not dt.timedelta(0) < timestamp - previous <= MAX_GAP:
            return
        try:
            async with database.AsyncSessionLocal.begin() as db:
                await record_interval(db, user_id, session_id, previous, timestamp)
        except SQLAlchemyError:
            logger.exception("Failed to record online task time")
