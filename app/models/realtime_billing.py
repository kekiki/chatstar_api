"""Persistent metering and room cleanup state (signaling remains process-local)."""
from sqlalchemy import Boolean, Column, DateTime, Integer, String

from app.database import Base


class RealtimeBilling(Base):
    __tablename__ = 'realtime_call_billing'

    session_id = Column(String(32), primary_key=True)
    caller_id = Column(Integer, nullable=False)
    callee_id = Column(Integer, nullable=False)
    is_match = Column(Boolean, nullable=False)
    price = Column(Integer, nullable=False)
    call_id = Column(Integer, unique=True)
    paid_until = Column(DateTime)
    first_seconds = Column(Integer)
    first_asset = Column(Integer)
    first_amount = Column(Integer)
    opened = Column(Boolean, nullable=False, default=False)
    finished = Column(Boolean, nullable=False, default=False)
    room_closed = Column(Boolean, nullable=False, default=False, index=True)
