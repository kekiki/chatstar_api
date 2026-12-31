"""Private host recruitment and USD settlement. The API owns these shared tables."""
from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, DateTime, Index, Integer, String, Text, UniqueConstraint, false, text
from sqlalchemy.orm import deferred

from app.database import Base


class HostSettlementConfig(Base):
    __tablename__ = 'host_settlement_config'

    id = Column(Integer, primary_key=True)
    recruiting = Column(Boolean, nullable=False, server_default=false())
    diamonds_per_usd = Column(Integer)
    call_share_bps = Column(Integer, CheckConstraint('call_share_bps BETWEEN 0 AND 10000'),
                            nullable=False, server_default='6000')
    gift_share_bps = Column(Integer, CheckConstraint('gift_share_bps BETWEEN 0 AND 10000'),
                            nullable=False, server_default='6000')
    net_revenue_bps = Column(Integer, CheckConstraint('net_revenue_bps BETWEEN 0 AND 10000'),
                             nullable=False, server_default='10000')
    # Recruitment terms are deliberately separate from the regular share. A host
    # gets the recruitment rate only while HostApplication.recruiting_until is
    # still in the future; each earning snapshots the selected rate.
    recruiting_call_share_bps = Column(Integer, CheckConstraint('recruiting_call_share_bps BETWEEN 0 AND 10000'),
                                       nullable=False, server_default='7000')
    recruiting_gift_share_bps = Column(Integer, CheckConstraint('recruiting_gift_share_bps BETWEEN 0 AND 10000'),
                                       nullable=False, server_default='7000')
    recruiting_days = Column(Integer, nullable=False, server_default='90')
    # When enabled, supported clients let call/match cards create a one-minute
    # call earning instead of treating the card segment as host-free.
    card_income_enabled = Column(Boolean, nullable=False, server_default=false())
    last_closed_month = Column(String(7))
    agreement_version = Column(String(32))
    agreement_draft = deferred(Column(Text))


class HostApplication(Base):
    __tablename__ = 'host_applications'
    __table_args__ = (Index('uq_host_applications_host_account_id', 'host_account_id', unique=True),
                      Index('uq_host_applications_host_user_id', 'host_user_id', unique=True))

    account_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, nullable=False, index=True)
    # Both identifiers are retained even after account deletion, for reconciliation.
    host_account_id = Column(Integer)
    host_user_id = Column(Integer)
    country = Column(String(80), nullable=False)
    languages = Column(String(120), nullable=False)
    contact_email = Column(String(254))
    paypal_email = Column(String(254))
    paypal_agreement_version = Column(String(32))
    status = Column(String(16), nullable=False, index=True)
    rejection_reason = Column(String(500))
    updated_at = Column(DateTime, nullable=False)
    reviewed_by = Column(String(128))
    exit_requested_at = Column(DateTime)
    recruiting_started_at = Column(DateTime)
    recruiting_until = Column(DateTime, index=True)


class HostAgreement(Base):
    __tablename__ = 'host_agreements'

    version = Column(String(32), primary_key=True)
    body = Column(Text, nullable=False)
    sha256 = Column(String(64), nullable=False)
    published_at = Column(DateTime, nullable=False)


class HostAgreementAcceptance(Base):
    __tablename__ = 'host_agreement_acceptances'

    account_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, primary_key=True, autoincrement=False)
    version = Column(String(32), primary_key=True)
    sha256 = Column(String(64), nullable=False)
    accepted_at = Column(DateTime, nullable=False)


class HostEarning(Base):
    __tablename__ = 'host_earnings'

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, nullable=False, index=True)
    # NULL means the existing direct personal settlement path.
    guild_membership_id = Column(Integer)
    source_key = Column(String(100), nullable=False, unique=True)
    kind = Column(String(16), nullable=False)
    diamonds = Column(BigInteger, nullable=False)
    gift_quantity = Column(Integer)
    gift_unit_diamonds = Column(Integer)
    diamonds_per_usd = Column(Integer, nullable=False)
    share_bps = Column(Integer, CheckConstraint('share_bps BETWEEN 0 AND 10000'),
                       nullable=False, server_default='5000')
    net_revenue_bps = Column(Integer, CheckConstraint('net_revenue_bps BETWEEN 0 AND 10000'),
                             nullable=False, server_default='10000')
    usd_micros = Column(BigInteger, nullable=False)
    # An RTC segment only becomes an earning after payer acknowledgement.
    recognized_at = Column(DateTime, index=True)
    reversal_of = Column(Integer, unique=True)
    refund_reference = Column(String(128))


class HostPayout(Base):
    __tablename__ = 'host_payouts'
    __table_args__ = (
        UniqueConstraint('account_id', 'month'),
        Index('uq_host_final_payout', 'account_id', unique=True,
              postgresql_where=text('is_final = TRUE'), sqlite_where=text('is_final = TRUE')),
    )

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, nullable=False, index=True)
    month = Column(String(7), nullable=False, index=True)
    gross_cents = Column(BigInteger, nullable=False)
    paypal_email = Column(String(254), nullable=False)
    due_on = Column(String(10), nullable=False)
    status = Column(String(16), nullable=False)
    fee_cents = Column(BigInteger)
    paypal_reference = Column(String(64), unique=True)
    paid_at = Column(DateTime)
    recorded_by = Column(String(128))
    is_final = Column(Boolean, nullable=False, server_default=false())
