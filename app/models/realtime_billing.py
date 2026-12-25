"""Persistent metering and room cleanup state (signaling remains process-local)."""
from sqlalchemy import Boolean, Column, DateTime, Integer, String, false

from app.database import Base


class RealtimeBilling(Base):
    __tablename__ = 'realtime_call_billing'

    session_id = Column(String(32), primary_key=True)
    caller_id = Column(Integer, nullable=False)
    callee_id = Column(Integer, nullable=False)
    payer_id = Column(Integer)  # NULL only for the older caller-pays protocol
    is_match = Column(Boolean, nullable=False)
    price = Column(Integer, nullable=False)
    call_id = Column(Integer, unique=True)
    paid_until = Column(DateTime)
    last_renewed_at = Column(DateTime)
    previous_paid_until = Column(DateTime)
    # NULL period denotes a pre-acknowledgement protocol row. For new calls the
    # wallet commit and the payer device's receipt are separate durable states.
    billing_period = Column(Integer)
    applied_period = Column(Integer)
    first_seconds = Column(Integer)
    first_asset = Column(Integer)
    first_amount = Column(Integer)
    host_usd_managed = Column(Boolean, nullable=False, server_default=false())
    # Snapshot at first charge; existing calls can still reverse credits already made.
    host_wallet_income_disabled = Column(Boolean, nullable=False, server_default=false())
    guild_membership_id = Column(Integer)  # Frozen at the first successful charge.
    # Snapshot the settlement switch and client capability at first charge.
    # Existing calls must not change behavior when the admin flips the switch.
    card_income_supported = Column(Boolean, nullable=False, server_default=false())
    card_income_enabled = Column(Boolean, nullable=False, server_default=false())
    opened = Column(Boolean, nullable=False, default=False)
    finished = Column(Boolean, nullable=False, default=False)
    room_closed = Column(Boolean, nullable=False, default=False, index=True)

    @property
    def credits_host_wallet(self):
        return not self.host_usd_managed and not self.host_wallet_income_disabled
