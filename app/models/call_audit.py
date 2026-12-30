"""Admin call history, independent of billable calls (including unanswered attempts)."""
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, false
from sqlalchemy.orm import relationship

from app.database import Base


class CallAudit(Base):
    __tablename__ = 'call_audits'

    id = Column(Integer, primary_key=True)
    call_id = Column(Integer, unique=True)  # Optional until an RTC attempt opens a billable call.
    rtc_session_id = Column(String(32), unique=True)
    user_id = Column(Integer, nullable=False, index=True)
    anchor_id = Column(Integer, nullable=False, index=True)
    call_type = Column(String(4), nullable=False)
    is_match = Column(Boolean)
    tracks_assets = Column(Boolean, nullable=False, default=False, server_default=false())
    dialed_by = Column(String(6), nullable=False)
    dialed_at = Column(DateTime, nullable=False, index=True)  # UTC, like the RTC billing timestamps.
    ended_by = Column(String(6))
    end_reason = Column(String(64), index=True)
    ended_at = Column(DateTime)
    duration_seconds = Column(Integer)
    connection_ms = Column(Integer)  # Caller request to first visible remote video frame.

    def finish(self, *, reason, ended_at, duration_seconds, ended_by=None):
        self.end_reason = reason
        self.ended_by = ended_by
        self.ended_at = max(self.dialed_at, ended_at) if ended_at is not None else None
        self.duration_seconds = max(0, int(duration_seconds)) if duration_seconds is not None else None


class CallAuditTransaction(Base):
    """Link the payer's actual asset ledger entries to the call, not the anchor's income."""
    __tablename__ = 'call_audit_transactions'

    transaction_id = Column(Integer, ForeignKey('app_transactions.id'), primary_key=True)
    call_audit_id = Column(Integer, ForeignKey('call_audits.id'), nullable=False, index=True)
    refunded_by = Column(String(50))  # Set only for admin-initiated refunds.

    transaction = relationship('Transaction')
    audit = relationship(CallAudit)
