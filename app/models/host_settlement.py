"""Private host recruitment and USD settlement. The API owns these shared tables."""
from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, String, UniqueConstraint, false

from app.database import Base


class HostSettlementConfig(Base):
    __tablename__ = 'host_settlement_config'

    id = Column(Integer, primary_key=True)
    recruiting = Column(Boolean, nullable=False, server_default=false())
    diamonds_per_usd = Column(Integer)
    last_closed_month = Column(String(7))


class HostApplication(Base):
    __tablename__ = 'host_applications'

    account_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, nullable=False, index=True)
    country = Column(String(80), nullable=False)
    languages = Column(String(120), nullable=False)
    contact_email = Column(String(254))
    paypal_email = Column(String(254))
    status = Column(String(16), nullable=False, index=True)
    updated_at = Column(DateTime, nullable=False)
    reviewed_by = Column(String(128))


class HostEarning(Base):
    __tablename__ = 'host_earnings'

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, nullable=False, index=True)
    source_key = Column(String(100), nullable=False, unique=True)
    kind = Column(String(16), nullable=False)
    diamonds = Column(BigInteger, nullable=False)
    gift_quantity = Column(Integer)
    gift_unit_diamonds = Column(Integer)
    diamonds_per_usd = Column(Integer, nullable=False)
    usd_micros = Column(BigInteger, nullable=False)
    # An RTC segment only becomes an earning after payer acknowledgement.
    recognized_at = Column(DateTime, index=True)
    reversal_of = Column(Integer, unique=True)
    refund_reference = Column(String(128))


class HostPayout(Base):
    __tablename__ = 'host_payouts'
    __table_args__ = (UniqueConstraint('account_id', 'month'),)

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
