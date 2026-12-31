"""Shared avatar moderation schema; mirror in chatstar_admin."""
from sqlalchemy import BigInteger, Column, ForeignKey, Index, Integer, String

from app.database import Base


class AvatarModerationEvent(Base):
    __tablename__ = 'avatar_moderation_events'
    __table_args__ = (Index('ix_avatar_moderation_account_event', 'account_id', 'id'),)

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False)
    action = Column(String(12), nullable=False)
    created_at = Column(BigInteger, nullable=False)
    fingerprint = Column(String(64))
    candidate_key = Column(String(255))
    candidate_etag = Column(String(128))
    operator = Column(String(50))
    reason = Column(String(32))
    report_id = Column(Integer)
    blocked_until = Column(BigInteger)


class AvatarReportSnapshot(Base):
    __tablename__ = 'avatar_report_snapshots'

    report_id = Column(Integer, ForeignKey('app_user_reports.id', ondelete='CASCADE'), primary_key=True)
    fingerprint = Column(String(64), nullable=False)
