"""Guild contracts and payable ledger. Historical recipient details are not live joins."""
from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text

from app.database import Base


class HostGuild(Base):
    __tablename__ = 'host_guilds'

    id = Column(Integer, primary_key=True)
    name = Column(String(120), unique=True, nullable=False)
    paypal_email = Column(String(254), nullable=False)
    verified_by = Column(String(128), nullable=False)
    verified_at = Column(DateTime, nullable=False)


class HostGuildMembership(Base):
    __tablename__ = 'host_guild_memberships'
    __table_args__ = (
        Index('uq_current_host_guild_membership', 'host_account_id', unique=True,
              postgresql_where=text('ended_at IS NULL'), sqlite_where=text('ended_at IS NULL')),
        CheckConstraint("(mode = 'guild_collect' AND host_bps = 0 AND host_paypal IS NULL) OR "
                        "(mode = 'platform_split' AND host_bps BETWEEN 1 AND 9999 AND host_paypal IS NOT NULL)"),
    )

    id = Column(Integer, primary_key=True)
    guild_id = Column(Integer, ForeignKey('host_guilds.id'), nullable=False, index=True)
    host_account_id = Column(Integer, nullable=False, index=True)
    host_user_id = Column(Integer, nullable=False)
    mode = Column(String(16), nullable=False)
    host_bps = Column(Integer, nullable=False)
    host_paypal = Column(String(254))
    guild_paypal = Column(String(254), nullable=False)
    # Reference to the signed agreement/consent verified by platform operations.
    contract_reference = Column(String(128), nullable=False)
    started_at = Column(DateTime, nullable=False)
    started_by = Column(String(128), nullable=False)
    ended_at = Column(DateTime)
    ended_by = Column(String(128))


class GuildSettlementStatement(Base):
    __tablename__ = 'guild_settlement_statements'
    __table_args__ = (UniqueConstraint('recipient_kind', 'recipient_id', 'paypal_email', 'month'),)

    id = Column(Integer, primary_key=True)
    recipient_kind = Column(String(8), nullable=False)
    recipient_id = Column(Integer, nullable=False)
    paypal_email = Column(String(254), nullable=False)
    month = Column(String(7), nullable=False)
    gross_cents = Column(BigInteger, nullable=False)
    carry_in_micros = Column(BigInteger, nullable=False)
    carry_out_micros = Column(BigInteger, nullable=False)
    due_on = Column(String(10), nullable=False)
    status = Column(String(16), nullable=False)
    fee_cents = Column(BigInteger)
    paypal_reference = Column(String(64), unique=True)
    paid_at = Column(DateTime)
    recorded_by = Column(String(128))


class HostEarningAllocation(Base):
    __tablename__ = 'host_earning_allocations'
    __table_args__ = (
        UniqueConstraint('earning_id', 'recipient_kind'),
        Index('ix_host_allocations_payee', 'recipient_kind', 'recipient_id', 'paypal_email'),
        CheckConstraint("recipient_kind IN ('guild', 'host')"),
    )

    id = Column(Integer, primary_key=True)
    earning_id = Column(Integer, ForeignKey('host_earnings.id'), nullable=False)
    recipient_kind = Column(String(8), nullable=False)
    recipient_id = Column(Integer, nullable=False)
    paypal_email = Column(String(254), nullable=False)
    usd_micros = Column(BigInteger, nullable=False)
    eligible_at = Column(DateTime, nullable=False, index=True)
    statement_id = Column(Integer, ForeignKey('guild_settlement_statements.id'), index=True)


class HostPersonalReactivation(Base):
    """Evidence for the explicit transition from guild settlement back to personal."""
    __tablename__ = 'host_personal_reactivations'

    id = Column(Integer, primary_key=True)
    host_account_id = Column(Integer, nullable=False, index=True)
    contract_reference = Column(String(128), nullable=False)
    paypal_email = Column(String(254), nullable=False)
    recorded_by = Column(String(128), nullable=False)
    recorded_at = Column(DateTime, nullable=False)
