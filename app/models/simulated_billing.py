"""Playback billing state for calls created via /call/prepare, not legacy calls."""
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, false

from app.database import Base


class SimulatedBilling(Base):
    __tablename__ = "simulated_call_billing"

    call_id = Column(Integer, ForeignKey("app_calls.id", ondelete="CASCADE"), primary_key=True)
    call_price = Column(Integer, nullable=False)
    start_expires_at = Column(DateTime, nullable=False)
    paid_until = Column(DateTime, nullable=True)
    billing_period = Column(Integer, nullable=False, default=0)
    used_card = Column(Boolean, nullable=False, default=False)
    free_seconds = Column(Integer, nullable=False, default=0)
    first_income_credited = Column(Boolean, nullable=False, default=False, server_default=false())
