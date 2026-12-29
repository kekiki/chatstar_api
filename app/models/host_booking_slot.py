"""Availability only; publishing a slot does not create an appointment."""
from sqlalchemy import BigInteger, CheckConstraint, Column, ForeignKey, Index, Integer, String

from app.database import Base


class HostBookingSlot(Base):
    __tablename__ = 'host_booking_slots'
    __table_args__ = (
        CheckConstraint('minutes IN (3, 5, 10)', name='ck_host_booking_slot_minutes'),
        CheckConstraint("status IN ('open', 'closed', 'reserved')", name='ck_host_booking_slot_status'),
        Index('ix_host_booking_slots_owner_start', 'host_id', 'starts_at'),
        Index('ix_host_booking_slots_status_start', 'status', 'starts_at'),
    )

    id = Column(String(32), primary_key=True)
    host_id = Column(Integer, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False)
    starts_at = Column(BigInteger, nullable=False)  # UTC epoch seconds
    minutes = Column(Integer, nullable=False)
    status = Column(String(8), nullable=False)
    source = Column(String(5), nullable=False)  # host or admin
