"""Confirmed booking records, separate from the old open-slot preview."""
from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, ForeignKey, Index, Integer, String, UniqueConstraint, false, true

from app.database import Base


class HostAppointment(Base):
    __tablename__ = 'host_appointments'
    __table_args__ = (
        UniqueConstraint('guest_id', 'request_key', name='uq_host_appointments_request'),
        CheckConstraint('minutes IN (3, 5, 10)', name='ck_host_appointments_minutes'),
        CheckConstraint("status IN ('reserved','cancelled','released')", name='ck_host_appointments_status'),
        CheckConstraint('minute_price > 0', name='ck_host_appointments_price'),
        Index('ix_host_appointments_host_start', 'host_id', 'starts_at'),
        Index('ix_host_appointments_status_start', 'status', 'starts_at'),
        Index('ix_host_appointments_guest_start', 'guest_id', 'starts_at'),
        Index('ix_host_appointments_rtc_session', 'rtc_session_id', unique=True),
    )

    id = Column(String(32), primary_key=True)
    # Keep financial history without retaining or pinning the deleted user row.
    host_id = Column(Integer, nullable=False)
    guest_id = Column(Integer, nullable=False)
    request_key = Column(String(36), nullable=False)
    starts_at = Column(BigInteger, nullable=False)
    minutes = Column(Integer, nullable=False)
    minute_price = Column(Integer, nullable=False)
    host_name = Column(String(180), nullable=False)
    guest_name = Column(String(180), nullable=False)
    status = Column(String(12), nullable=False)
    resolution = Column(String(24))
    hold_transaction_id = Column(Integer, ForeignKey('app_transactions.id'), nullable=False, unique=True)
    refund_transaction_id = Column(Integer, ForeignKey('app_transactions.id'), unique=True)
    # Existing appointments were all sandbox orders. Never upgrade them to real earnings.
    sandbox = Column(Boolean, nullable=False, server_default=true())
    automatic_attendance = Column(Boolean, nullable=False, server_default=false())
    guest_history_hidden = Column(Boolean, nullable=False, server_default=false())
    host_reminder_claimed_at = Column(BigInteger)
    guest_wait_since = Column(BigInteger)
    guest_seen_at = Column(BigInteger)
    guest_presence_key = Column(String(128))
    host_wait_since = Column(BigInteger)
    host_seen_at = Column(BigInteger)
    host_presence_key = Column(String(128))
    rtc_session_id = Column(String(32))
    charged_diamonds = Column(Integer)
    settled_at = Column(BigInteger)
