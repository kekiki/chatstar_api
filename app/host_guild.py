"""Route finalized USD earnings to guild/host payables and issue statements."""
from sqlalchemy import func, select, update

from app.models import GuildSettlementStatement as Statement, HostEarningAllocation as Allocation, HostGuildMembership


async def active_membership(db, host):
    return await db.scalar(select(HostGuildMembership).where(
        HostGuildMembership.host_account_id == host.id, HostGuildMembership.host_user_id == host.user_id,
        HostGuildMembership.ended_at.is_(None),
    ))


def allocate(db, earning, membership, eligible_at):
    """Round the host share once; the guild receives the exact remainder."""
    host_amount = (earning.usd_micros * membership.host_bps + 5000) // 10_000
    if membership.mode == 'platform_split':
        db.add(Allocation(earning_id=earning.id, recipient_kind='host', recipient_id=earning.account_id,
                          paypal_email=membership.host_paypal, usd_micros=host_amount, eligible_at=eligible_at))
    db.add(Allocation(earning_id=earning.id, recipient_kind='guild', recipient_id=membership.guild_id,
                      paypal_email=membership.guild_paypal, usd_micros=earning.usd_micros - host_amount,
                      eligible_at=eligible_at))


async def close_guild_statements(db, month, cutoff, due_on, *, minimum_cents, micros_per_cent):
    """Call while holding the settlement close lock; include subcent carry and refunds."""
    payee = (Allocation.recipient_kind, Allocation.recipient_id, Allocation.paypal_email)
    pending = Allocation.statement_id.is_(None) & (Allocation.eligible_at < cutoff)
    groups = (await db.execute(select(*payee, func.sum(Allocation.usd_micros)).where(pending)
                               .group_by(*payee))).all()
    count = 0
    for kind, recipient, email, amount in groups:
        statement_key = (Statement.recipient_kind == kind, Statement.recipient_id == recipient,
                         Statement.paypal_email == email)
        latest = await db.scalar(select(Statement).where(*statement_key).order_by(Statement.month.desc()).limit(1))
        if latest and latest.month >= month:
            continue
        carry = latest.carry_out_micros if latest else 0
        available = carry + int(amount)
        gross = available // micros_per_cent
        if gross < minimum_cents:
            continue
        bill = Statement(recipient_kind=kind, recipient_id=recipient, paypal_email=email,
                         month=month, gross_cents=gross, carry_in_micros=carry,
                         carry_out_micros=available - gross * micros_per_cent,
                         due_on=due_on, status='pending')
        db.add(bill)
        await db.flush()
        await db.execute(update(Allocation).where(
            pending, Allocation.recipient_kind == kind, Allocation.recipient_id == recipient,
            Allocation.paypal_email == email,
        ).values(statement_id=bill.id))
        count += 1
    return count
