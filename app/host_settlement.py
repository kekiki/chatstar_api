"""USD host earnings and monthly PayPal statements; no provider calls."""
import asyncio
import datetime as dt
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.host_guild import active_membership, allocate, close_guild_statements
from app.host_identity import host_party
from app.call_fees import prorated_income
from app.models import HostApplication, HostEarning, HostEarningAllocation, HostGuildMembership, HostPayout, HostSettlementConfig, RealtimeBilling, User

TZ = ZoneInfo('Asia/Shanghai')
MICROS_PER_CENT = 10_000
MIN_PAYOUT_CENTS = 1_000
HOST_INCOME_STATES = ('active', 'paused', 'exiting', 'exited')
HOST_EXIT_STATES = ('exiting', 'exited', 'closed')
HOST_BLOCKED_STATES = ('paused', *HOST_EXIT_STATES)
logger = logging.getLogger(__name__)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def share_micros(diamonds: int, diamonds_per_usd: int, share_bps: int, net_revenue_bps: int = 10_000) -> int:
    # Apply both basis-point factors before rounding half up to a millionth of USD.
    divisor = diamonds_per_usd * 100  # 10_000 ** 2 / 1_000_000
    return (diamonds * share_bps * net_revenue_bps + divisor // 2) // divisor


def month_window(now: dt.datetime):
    local = now.astimezone(TZ)
    first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month = (first.date() - dt.timedelta(days=1)).strftime('%Y-%m')
    return month, first.astimezone(dt.timezone.utc).replace(tzinfo=None), first.date().replace(day=10).isoformat()


def not_managed_host(user):
    return ~select(HostApplication.account_id).where(
        host_party(user),
        HostApplication.status.in_((*HOST_INCOME_STATES, 'closed'))
    ).correlate(user).exists()


async def host_status(db: AsyncSession, user: User) -> str | None:
    return await db.scalar(select(HostApplication.status).where(host_party(user)))


def host_status_in(user, states):
    return select(HostApplication.account_id).where(
        host_party(user),
        HostApplication.status.in_(states)
    ).correlate(user).exists()


def host_status_not_in(user, states):
    return ~host_status_in(user, states)


def not_paused(user):
    return host_status_not_in(user, HOST_BLOCKED_STATES)


async def is_paused(db: AsyncSession, user: User) -> bool:
    return await host_status(db, user) in HOST_BLOCKED_STATES


async def has_open_call(db: AsyncSession, user_id: int) -> bool:
    return (await db.scalar(select(RealtimeBilling.session_id).where(
        RealtimeBilling.opened.is_(True), RealtimeBilling.finished.is_(False),
        or_(RealtimeBilling.caller_id == user_id, RealtimeBilling.callee_id == user_id),
    ).limit(1))) is not None


async def has_unfinished_call(db: AsyncSession, user_id: int) -> bool:
    return (await db.scalar(select(RealtimeBilling.session_id).where(
        RealtimeBilling.finished.is_(False),
        or_(RealtimeBilling.caller_id == user_id, RealtimeBilling.callee_id == user_id),
    ).limit(1))) is not None


async def record_earning(db, anchor, *, kind, source_key, diamonds, recognized,
                         gift_quantity=None, gift_unit_diamonds=None, existing_call=False, guild_membership_id=None):
    if diamonds <= 0 or anchor is None or not anchor.is_real or not anchor.is_anchor or anchor.is_review:
        return
    status = await host_status(db, anchor)
    if status != 'active' and not (existing_call and kind == 'call' and status == 'exiting'):
        return
    if kind == 'task':
        # Platform funds the full host reward. Tasks do not generate guild commission.
        rate = await db.scalar(select(HostSettlementConfig.diamonds_per_usd)
                               .where(HostSettlementConfig.id == 1).with_for_update(read=True))
        if not rate or rate <= 0:
            return
        share_bps = net_revenue_bps = 10_000
    else:
        # Calls and gifts use platform-wide USD settlement terms, not the
        # payer's purchase channel, order history, or provenance of the diamonds.
        share = {'call': HostSettlementConfig.call_share_bps, 'gift': HostSettlementConfig.gift_share_bps}[kind]
        config = (await db.execute(select(
            HostSettlementConfig.diamonds_per_usd,
            share,
            HostSettlementConfig.net_revenue_bps,
            HostSettlementConfig.recruiting_call_share_bps,
            HostSettlementConfig.recruiting_gift_share_bps,
        ).where(HostSettlementConfig.id == 1).with_for_update(read=True))).one_or_none()
        if not config or not config.diamonds_per_usd or config.diamonds_per_usd <= 0:
            raise RuntimeError('An active host has no settlement conversion rate')
        rate, share_bps, net_revenue_bps = config[:3]
        recruitment_share = (config.recruiting_call_share_bps if kind == 'call'
                             else config.recruiting_gift_share_bps)
        recruitment_until = await db.scalar(select(HostApplication.recruiting_until).where(
            host_party(anchor), HostApplication.status.in_(HOST_INCOME_STATES),
            HostApplication.recruiting_until > utcnow(),
        ).limit(1))
        if recruitment_until is not None:
            share_bps = recruitment_share
    membership = await active_membership(db, anchor) if kind in ('gift', 'task') else None
    if kind == 'task' and membership and membership.guild_commission_bps is None:
        # Legacy guild terms never receive or route task rewards.
        membership = None
    earning = HostEarning(account_id=anchor.id, kind=kind, source_key=source_key, diamonds=diamonds,
                          guild_membership_id=membership.id if membership else guild_membership_id,
                          diamonds_per_usd=rate, share_bps=share_bps, net_revenue_bps=net_revenue_bps,
                          usd_micros=share_micros(diamonds, rate, share_bps, net_revenue_bps),
                          gift_quantity=gift_quantity, gift_unit_diamonds=gift_unit_diamonds,
                          recognized_at=utcnow() if recognized else None)
    db.add(earning)
    if membership and recognized:
        await db.flush([earning])
        allocate(db, earning, membership, earning.recognized_at)
    return earning


async def record_appointment_earning(db, anchor, appointment_id, diamonds):
    """Route a finalized booking once using the configured call share, not user purchase prices."""
    membership = await active_membership(db, anchor)
    earning = await record_earning(
        db, anchor, kind='call', source_key=f'booking:{appointment_id}', diamonds=diamonds,
        recognized=True, existing_call=True, guild_membership_id=membership.id if membership else None,
    )
    if earning is not None and membership is not None:
        await db.flush([earning])
        allocate(db, earning, membership, earning.recognized_at)
    return earning


async def adjust_call_earnings(db, session_id, first_seconds, duration_seconds):
    """Prorate persisted RTC host earnings after the final call duration is known.

    User debits are intentionally untouched. Each earning keeps its original
    exchange-rate/share snapshot; only its diamond amount and derived USD value
    are reduced to complete ten-second intervals.
    """
    rows = list(await db.scalars(select(HostEarning).where(
        HostEarning.source_key.like(f'call:{session_id}:%')
    )))
    guild_call = any(earning.guild_membership_id is not None for earning in rows)
    if guild_call:
        # Eligibility is the actual finalization time, not the payer ack or a backdated end.
        await db.scalar(select(HostSettlementConfig.id).where(HostSettlementConfig.id == 1).with_for_update(read=True))
        finalized_at = utcnow()
    memberships = {}
    duration = max(0, int(duration_seconds or 0))
    first_seconds = max(1, int(first_seconds or 60))
    for earning in rows:
        try:
            period = int(earning.source_key.rsplit(':', 1)[1])
        except (ValueError, IndexError):
            continue
        segment_start = 0 if period == 1 else first_seconds + (period - 2) * 60
        segment_limit = first_seconds if period == 1 else 60
        segment_seconds = min(segment_limit, max(0, duration - segment_start))
        diamonds = prorated_income(earning.diamonds, segment_seconds)
        if diamonds <= 0:
            await db.delete(earning)
            continue
        earning.diamonds = diamonds
        earning.usd_micros = share_micros(
            diamonds, earning.diamonds_per_usd, earning.share_bps, earning.net_revenue_bps
        )
        mid = earning.guild_membership_id
        if mid is not None and earning.recognized_at is not None:
            if mid not in memberships:
                memberships[mid] = await db.get(HostGuildMembership, mid)
            if memberships[mid]:
                existing = list(await db.scalars(select(HostEarningAllocation).where(
                    HostEarningAllocation.earning_id == earning.id,
                    HostEarningAllocation.statement_id.is_(None),
                )))
                for allocation in existing:
                    await db.delete(allocation)
                allocate(db, earning, memberships[mid], finalized_at)


async def recognize_segment(db, session_id, period):
    # Share the monthly close lock until the recognized timestamp is committed.
    await db.scalar(select(HostSettlementConfig.id).where(HostSettlementConfig.id == 1).with_for_update(read=True))
    at = utcnow()
    rows = list(await db.scalars(select(HostEarning).where(
        HostEarning.source_key == f'call:{session_id}:{period}', HostEarning.recognized_at.is_(None)
    )))
    for earning in rows:
        earning.recognized_at = at


async def discard_segment(db, session_id, period):
    await db.execute(delete(HostEarning).where(
        HostEarning.source_key == f'call:{session_id}:{period}', HostEarning.recognized_at.is_(None)
    ))


async def lock_host_close(db):
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(update(HostSettlementConfig).where(HostSettlementConfig.id == 1)
                         .values(recruiting=HostSettlementConfig.recruiting))
    return await db.get(HostSettlementConfig, 1, with_for_update=True, populate_existing=True)


async def close_month(db, now: dt.datetime) -> int:
    """Generate statements for the latest closed month, including unpaid carryover."""
    month, cutoff, due_on = month_window(now)
    config = await lock_host_close(db)
    if config is None or (config.last_closed_month and config.last_closed_month >= month):
        return 0
    earned = select(HostEarning.account_id, func.sum(HostEarning.usd_micros).label('micros')).where(
        HostEarning.recognized_at < cutoff, HostEarning.guild_membership_id.is_(None)
    ).group_by(HostEarning.account_id).subquery()
    billed = select(HostPayout.account_id, func.sum(HostPayout.gross_cents).label('cents'),
                    func.max(HostPayout.month).label('last_month')).group_by(HostPayout.account_id).subquery()
    settlement_id = func.coalesce(HostApplication.host_account_id, HostApplication.account_id)
    eligible = await db.execute(select(settlement_id, HostApplication.paypal_email,
                                       earned.c.micros, func.coalesce(billed.c.cents, 0)).join(
        earned, earned.c.account_id == settlement_id
    ).outerjoin(billed, billed.c.account_id == settlement_id).where(
        HostApplication.paypal_email.is_not(None),
        HostApplication.status.not_in(('exiting', 'exited')),
        (billed.c.last_month.is_(None) | (billed.c.last_month < month)),
    ))
    count = 0
    for account_id, paypal_email, micros, billed_cents in eligible:
        cents = int(micros) // MICROS_PER_CENT - int(billed_cents)
        if cents >= MIN_PAYOUT_CENTS:
            db.add(HostPayout(account_id=account_id, month=month, gross_cents=cents,
                              paypal_email=paypal_email, due_on=due_on, status='pending'))
            count += 1
    count += await close_guild_statements(db, month, cutoff, due_on,
                                         minimum_cents=MIN_PAYOUT_CENTS, micros_per_cent=MICROS_PER_CENT)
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
