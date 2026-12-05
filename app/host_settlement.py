"""USD host earnings and monthly PayPal statements; no provider calls."""
import asyncio
import datetime as dt
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.models import HostApplication, HostEarning, HostPayout, HostSettlementConfig, User

TZ = ZoneInfo('Asia/Shanghai')
MICROS_PER_CENT = 10_000
MIN_PAYOUT_CENTS = 1_000
logger = logging.getLogger(__name__)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def half_share_micros(diamonds: int, diamonds_per_usd: int) -> int:
    # 50%, rounded half up to a millionth of USD per consumption event.
    return (diamonds * 1_000_000 + diamonds_per_usd) // (2 * diamonds_per_usd)


def month_window(now: dt.datetime):
    local = now.astimezone(TZ)
    first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month = (first.date() - dt.timedelta(days=1)).strftime('%Y-%m')
    return month, first.astimezone(dt.timezone.utc).replace(tzinfo=None), first.date().replace(day=10).isoformat()


def not_managed_host(user):
    return ~select(HostApplication.account_id).where(
        HostApplication.account_id == user.id, HostApplication.user_id == user.user_id,
        HostApplication.status.in_(['active', 'paused', 'closed'])
    ).correlate(user).exists()


async def host_status(db: AsyncSession, user: User) -> str | None:
    app = await db.get(HostApplication, user.id)
    return app.status if app is not None and app.user_id == user.user_id else None


def not_paused(user):
    return ~select(HostApplication.account_id).where(
        HostApplication.account_id == user.id, HostApplication.user_id == user.user_id,
        HostApplication.status.in_(['paused', 'closed'])
    ).correlate(user).exists()


async def is_paused(db: AsyncSession, user: User) -> bool:
    return await host_status(db, user) in ('paused', 'closed')


async def record_earning(db, anchor, *, kind, source_key, diamonds, recognized,
                         gift_quantity=None, gift_unit_diamonds=None):
    if diamonds <= 0 or anchor is None or not anchor.is_real or not anchor.is_anchor or anchor.is_review:
        return
    if await host_status(db, anchor) != 'active':
        return
    rate = await db.scalar(select(HostSettlementConfig.diamonds_per_usd)
                           .where(HostSettlementConfig.id == 1).with_for_update(read=True))
    if not rate or rate <= 0:
        raise RuntimeError('An active host has no settlement conversion rate')
    db.add(HostEarning(account_id=anchor.id, kind=kind, source_key=source_key, diamonds=diamonds,
                       diamonds_per_usd=rate, usd_micros=half_share_micros(diamonds, rate),
                       gift_quantity=gift_quantity, gift_unit_diamonds=gift_unit_diamonds,
                       recognized_at=utcnow() if recognized else None))


async def recognize_segment(db, session_id, period):
    # Share the monthly close lock until the recognized timestamp is committed.
    await db.scalar(select(HostSettlementConfig.id).where(HostSettlementConfig.id == 1).with_for_update(read=True))
    await db.execute(update(HostEarning).where(
        HostEarning.source_key == f'call:{session_id}:{period}', HostEarning.recognized_at.is_(None)
    ).values(recognized_at=utcnow()))


async def discard_segment(db, session_id, period):
    await db.execute(delete(HostEarning).where(
        HostEarning.source_key == f'call:{session_id}:{period}', HostEarning.recognized_at.is_(None)
    ))


async def close_month(db, now: dt.datetime) -> int:
    """Generate statements for the latest closed month, including unpaid carryover."""
    month, cutoff, due_on = month_window(now)
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(update(HostSettlementConfig).where(HostSettlementConfig.id == 1)
                         .values(recruiting=HostSettlementConfig.recruiting))
    config = await db.get(HostSettlementConfig, 1, with_for_update=True)
    if config is None or (config.last_closed_month and config.last_closed_month >= month):
        return 0
    earned = select(HostEarning.account_id, func.sum(HostEarning.usd_micros).label('micros')).where(
        HostEarning.recognized_at < cutoff
    ).group_by(HostEarning.account_id).subquery()
    billed = select(HostPayout.account_id, func.sum(HostPayout.gross_cents).label('cents'),
                    func.max(HostPayout.month).label('last_month')).group_by(HostPayout.account_id).subquery()
    eligible = await db.execute(select(HostApplication.account_id, HostApplication.paypal_email,
                                       earned.c.micros, func.coalesce(billed.c.cents, 0)).join(
        earned, earned.c.account_id == HostApplication.account_id
    ).outerjoin(billed, billed.c.account_id == HostApplication.account_id).where(
        HostApplication.paypal_email.is_not(None),
        (billed.c.last_month.is_(None) | (billed.c.last_month < month)),
    ))
    count = 0
    for account_id, paypal_email, micros, billed_cents in eligible:
        cents = int(micros) // MICROS_PER_CENT - int(billed_cents)
        if cents >= MIN_PAYOUT_CENTS:
            db.add(HostPayout(account_id=account_id, month=month, gross_cents=cents,
                              paypal_email=paypal_email, due_on=due_on, status='pending'))
            count += 1
    config.last_closed_month = month
    await db.flush()
    return count


async def monitor_host_settlements():
    # Run on startup (catch-up), then at Beijing month boundaries; retry transient failures.
    while True:
        run_at = dt.datetime.now(TZ)
        try:
            async with database.AsyncSessionLocal.begin() as db:
                await close_month(db, run_at)
        except Exception:
            logger.exception('Host monthly settlement generation failed')
            await asyncio.sleep(300)
            continue
        first = run_at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        next_first = (first + dt.timedelta(days=32)).replace(day=1)
        await asyncio.sleep(max(1, (next_first - dt.datetime.now(TZ)).total_seconds()))
