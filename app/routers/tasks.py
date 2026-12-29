"""
Task routes: task list with progress, signin, progress report, reward claim.
"""
import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.host_settlement import record_earning
from app.host_task_timezone import host_task_zone, initialize_host_task_zone, pending_host_task_zone
from app.models import Task, TaskRecord, User
from app.models.task import (
    CATEGORY_SIGNIN, CATEGORY_DAILY, CATEGORY_NEWCOMER,
    AUDIENCE_HOST, STATUS_DOING, STATUS_CLAIMABLE, STATUS_CLAIMED,
    TYPE_ONLINE_DURATION, TYPE_RATE_APP, task_audience,
)
from app.models.transaction import ASSET_DIAMOND, ASSET_CALL_CARD, ASSET_MATCH_CARD, ASSET_CHAT_CARD, TRANSACTION_TASK
from app.schemas import TaskReportRequest, TaskReceiveRequest
from app.security import current_user
from app.task_online_time import epoch_ms, now, online_minutes, task_day
from app.tools import add_transaction
from app.wallet import locked_wallet

router = APIRouter(prefix="/api", tags=["tasks"])

SIGNIN_CYCLE_DAYS = 7


def _signin_streak_day(latest: TaskRecord | None, today: datetime.date) -> int:
    """Count completed days in the active cycle, keeping day seven until tomorrow."""
    if latest is None:
        return 0
    if latest.task_date == today:
        return latest.progress or 0
    if latest.task_date == today - datetime.timedelta(days=1):
        return (latest.progress or 0) % SIGNIN_CYCLE_DAYS
    return 0


def _reward_dict(task: Task) -> dict:
    return {
        "reward_diamonds": task.reward_diamonds or 0,
        "call_card_num": task.call_card_num or 0,
        "match_card_num": task.match_card_num or 0,
        "chat_card_num": task.chat_card_num or 0,
        "credited_to_host_income": task.audience == AUDIENCE_HOST,
    }


async def _grant_reward(db: AsyncSession, user: User, task: Task, task_date: datetime.date | None) -> None:
    reward_diamonds = task.reward_diamonds or 0
    if task.audience == AUDIENCE_HOST:
        earning = await record_earning(
            db, user, kind="task", source_key=f"task:{user.id}:{task.id}:{task_date or 'once'}",
            diamonds=reward_diamonds, recognized=True,
        )
        if earning is None:
            raise HTTPException(status_code=409, detail="主播收益暂不可入账，请确认主播状态和结算配置")
        return
    if reward_diamonds > 0:
        user.balance = (user.balance or 0) + reward_diamonds
        await add_transaction(user, reward_diamonds, asset_type=ASSET_DIAMOND, transaction_type=TRANSACTION_TASK, db=db)

    call_card_num = (task.call_card_num or 0)
    if call_card_num > 0:
        user.call_card_num = (user.call_card_num or 0) + call_card_num
        await add_transaction(user, call_card_num, asset_type=ASSET_CALL_CARD, transaction_type=TRANSACTION_TASK, db=db)

    match_card_num = (task.match_card_num or 0)
    if match_card_num > 0:
        user.match_card_num = (user.match_card_num or 0) + match_card_num
        await add_transaction(user, match_card_num, asset_type=ASSET_MATCH_CARD, transaction_type=TRANSACTION_TASK, db=db)

    chat_card_num = (task.chat_card_num or 0)
    if chat_card_num > 0:
        user.chat_card_num = (user.chat_card_num or 0) + chat_card_num
        await add_transaction(user, chat_card_num, asset_type=ASSET_CHAT_CARD, transaction_type=TRANSACTION_TASK, db=db)


async def _get_record(db: AsyncSession, user_id: int, task: Task, today: datetime.date | None) -> TaskRecord | None:
    query = select(TaskRecord).where(TaskRecord.user_id == user_id, TaskRecord.task_id == task.id)
    if task.category == CATEGORY_DAILY:
        query = query.where(TaskRecord.task_date == today)
    else:
        query = query.where(TaskRecord.task_date.is_(None))
    result = await db.execute(query)
    return result.scalar_one_or_none()


def _daily_task_dates(user):
    """Return the event and online days without changing legacy user calendars."""
    instant = now()
    if user.is_anchor:
        zone = host_task_zone(user)
        if zone is None or epoch_ms(instant) < user.host_task_timezone_set_at_ms:
            return None, None
        day = task_day(instant, zone)
        return day, day
    return datetime.date.today(), task_day(instant)


def _daily_record(record, user):
    # Keep a legacy claim as a duplicate-claim guard, but don't carry legacy
    # unclaimed progress into the new account-local calendar.
    if (record and user.is_anchor and record.status != STATUS_CLAIMED
            and record.host_task_timezone != user.host_task_timezone):
        return None
    return record


async def add_task_progress(db: AsyncSession, user_id: int, event_type: str, num: int = 1) -> list:
    """Increment progress for daily/newcomer tasks matching the event type."""
    if event_type == TYPE_ONLINE_DURATION:
        return []
    user = (await db.execute(select(User.is_anchor, User.is_real, User.host_task_timezone,
                                    User.host_task_timezone_set_at_ms, User.country)
                             .where(User.user_id == user_id))).one_or_none()
    if user is None:
        return []
    if pending_host_task_zone(user) is not None:
        # The lock reloads the account; do not discard pending wallet/profile writes
        # from the event that triggered progress.
        await db.flush()
        user = await locked_wallet(db, user_id)
        if user is None:
            return []
        initialize_host_task_zone(user, epoch_ms(now()))
    today, _ = _daily_task_dates(user)
    categories = [CATEGORY_DAILY, CATEGORY_NEWCOMER] if today is not None else [CATEGORY_NEWCOMER]
    result = await db.execute(
        select(Task).where(
            Task.audience == task_audience(user),
            Task.type == event_type,
            Task.category.in_(categories),
            Task.status == 1,
        )
    )
    updated = []
    for task in result.scalars().all():
        daily = task.category == CATEGORY_DAILY
        record = await _get_record(db, user_id, task, today)
        if record is None:
            record = TaskRecord(
                user_id=user_id, task_id=task.id, category=task.category,
                progress=0, status=STATUS_DOING, task_date=today if daily else None,
            )
            db.add(record)
            await db.flush()
        if record.status == STATUS_CLAIMED:
            continue
        if daily and user.is_anchor:
            if _daily_record(record, user) is None:
                record.progress, record.status = 0, STATUS_DOING
            record.host_task_timezone = user.host_task_timezone
        target = task.num or 1
        record.progress = min((record.progress or 0) + num, target)
        if record.progress >= target:
            record.status = STATUS_CLAIMABLE
        record.updated_time = datetime.datetime.now()
        updated.append(record)
    return updated


def _online_progress(task, record, minutes):
    if record and record.status == STATUS_CLAIMED:
        return record.progress, STATUS_CLAIMED
    target = max(1, task.num or 0)
    return min(minutes, target), STATUS_CLAIMABLE if minutes >= target else STATUS_DOING


@router.get("/user/tasks")
async def get_tasks(
    response: Response,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
    online_task_support: str | None = Header(None, alias="X-ChatStar-Online-Task"),
):
    """Get all tasks with the current user's progress, grouped by category."""
    response.headers["Cache-Control"] = "private, no-store"
    if pending_host_task_zone(user) is not None:
        session_id = user.login_session_id
        user = await locked_wallet(db, user.user_id)
        if user is None or user.login_session_id != session_id:
            raise HTTPException(status_code=401, detail="Login session is no longer active")
        initialize_host_task_zone(user, epoch_ms(now()))
    today = datetime.date.today()
    daily_day, online_day = _daily_task_dates(user)

    query = select(Task).where(Task.status == 1, Task.audience == task_audience(user))
    if online_task_support != "1":
        # Legacy clients render unknown task types without a title or action.
        # Keep tasks with a null type (e.g. legacy sign-in configurations).
        query = query.where(Task.type.is_distinct_from(TYPE_ONLINE_DURATION))
    tasks = (await db.scalars(query.order_by(Task.category, Task.sort, Task.id))).all()
    minutes = 0
    if online_day is not None and any(t.type == TYPE_ONLINE_DURATION for t in tasks):
        minutes = await online_minutes(db, user, online_day)
    daily_dates = {day for day in (daily_day, online_day) if day is not None}

    record_result = await db.execute(
        select(TaskRecord).where(
            TaskRecord.user_id == user.user_id,
            (TaskRecord.category != CATEGORY_DAILY) | TaskRecord.task_date.in_(daily_dates),
        )
    )
    records = record_result.scalars().all()

    signin_records = [r for r in records if r.category == CATEGORY_SIGNIN]
    latest_signin = max(signin_records, key=lambda r: (r.task_date, r.id), default=None)

    signed_today = latest_signin is not None and latest_signin.task_date == today
    streak_day = _signin_streak_day(latest_signin, today)

    record_map = {}
    for r in records:
        if r.category in (CATEGORY_DAILY, CATEGORY_NEWCOMER):
            record_map[r.task_id, r.task_date] = r

    signin_items = []
    daily_items = []
    newcomer_items = []
    for task in tasks:
        item = task.to_dict()
        if task.category == CATEGORY_SIGNIN:
            item["status"] = STATUS_CLAIMED if task.num <= streak_day else (STATUS_CLAIMABLE if task.num == streak_day + 1 and not signed_today else STATUS_DOING)
            signin_items.append(item)
        elif task.category == CATEGORY_DAILY:
            if daily_day is None:
                continue
            if task.type == TYPE_ONLINE_DURATION:
                record = _daily_record(record_map.get((task.id, online_day)), user)
                item["progress"], item["status"] = _online_progress(task, record, minutes)
            else:
                record = _daily_record(record_map.get((task.id, daily_day)), user)
                item["progress"] = record.progress if record else 0
                item["status"] = record.status if record else STATUS_DOING
            daily_items.append(item)
        else:
            record = record_map.get((task.id, None))
            item["progress"] = record.progress if record else 0
            item["status"] = record.status if record else STATUS_DOING
            newcomer_items.append(item)

    return {
        "code": 200,
        "data": {
            "signin": {
                "signed_today": signed_today,
                "streak_day": streak_day,
                "cycle_days": SIGNIN_CYCLE_DAYS,
                "items": signin_items,
            },
            "daily": daily_items,
            "newcomer": newcomer_items,
        },
    }

@router.post("/user/signin")
async def signin(user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")):
    """Sign in for the current user. 7-day cycle, streak resets if a day is missed."""
    user = await locked_wallet(db, user.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    today = datetime.date.today()

    result = await db.execute(
        select(TaskRecord)
        .where(TaskRecord.user_id == user.user_id, TaskRecord.category == CATEGORY_SIGNIN)
        .order_by(TaskRecord.task_date.desc(), TaskRecord.id.desc())
    )
    latest = result.scalars().first()

    if latest and latest.task_date == today:
        return {"code": 400, "msg": "今天已经签到过了"}

    day = _signin_streak_day(latest, today) + 1

    task_result = await db.execute(
        select(Task).where(Task.category == CATEGORY_SIGNIN, Task.num == day, Task.status == 1,
                           Task.audience == task_audience(user)).order_by(Task.sort, Task.id)
    )
    task = task_result.scalars().first()
    if not task:
        raise HTTPException(status_code=404, detail=f"第{day}天的签到任务未配置")

    record = TaskRecord(
        user_id=user.user_id,
        task_id=task.id,
        category=CATEGORY_SIGNIN,
        progress=day,
        status=STATUS_CLAIMED,
        task_date=today,
    )
    db.add(record)
    await _grant_reward(db, user, task, today)

    return {
        "code": 200,
        "data": _reward_dict(task),
    }


@router.post("/user/task/report")
async def report_task_progress(data: TaskReportRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")):
    """Record a single store review prompt opened by the client."""
    if data.type == "signin":
        return {"code": 400, "msg": "签到任务请调用 /api/user/signin"}
    if data.type != TYPE_RATE_APP or data.num != 1:
        return {"code": 400, "msg": "Only a single app review prompt can be reported"}
    user = await locked_wallet(db, user.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    await add_task_progress(db, user.user_id, TYPE_RATE_APP)
    return {"code": 200, "data": {}}


@router.post("/user/task/receive")
async def receive_task_reward(data: TaskReceiveRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")):
    """Claim the reward of a completed daily/newcomer task."""
    user = await locked_wallet(db, user.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    task = await db.get(Task, data.task_id)
    if not task or task.status != 1 or task.audience != task_audience(user):
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.category == CATEGORY_SIGNIN:
        return {"code": 400, "msg": "签到奖励在签到时自动发放"}

    daily = task.category == CATEGORY_DAILY
    online_task = daily and task.type == TYPE_ONLINE_DURATION
    task_date = None
    if daily:
        initialize_host_task_zone(user, epoch_ms(now()))
        daily_day, online_day = _daily_task_dates(user)
        task_date = online_day if online_task else daily_day
        if task_date is None:
            raise HTTPException(status_code=409, detail="No task time zone is available for this host profile country")
    record = await _get_record(db, user.user_id, task, task_date)
    if record and record.status == STATUS_CLAIMED:
        return {"code": 400, "msg": "奖励已领取过了"}

    if online_task:
        progress, status = _online_progress(task, record, await online_minutes(db, user, task_date))
    else:
        current_record = _daily_record(record, user) if daily else record
        progress, status = (current_record.progress, current_record.status) if current_record else (0, STATUS_DOING)
    if status != STATUS_CLAIMABLE:
        return {"code": 400, "msg": "任务还未完成"}

    await _grant_reward(db, user, task, task_date)
    if record is None:
        record = TaskRecord(user_id=user.user_id, task_id=task.id, category=task.category, task_date=task_date)
        db.add(record)
    if daily and user.is_anchor:
        record.host_task_timezone = user.host_task_timezone
    record.progress = progress
    record.status = STATUS_CLAIMED
    record.updated_time = datetime.datetime.now()

    return {"code": 200, "data": _reward_dict(task)}
