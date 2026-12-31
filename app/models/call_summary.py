"""Explicit links for post-call activity; never infer gifts from timestamps."""
from sqlalchemy import Column, DateTime, ForeignKey, Integer

from app.database import Base


class CallGift(Base):
    __tablename__ = 'call_gifts'
    gift_record_id = Column(ForeignKey('app_gift_records.id', ondelete='CASCADE'), primary_key=True)
    audit_id = Column(ForeignKey('call_audits.id', ondelete='CASCADE'), nullable=False, index=True)
    wallet_income = Column(Integer, nullable=False)


class CallReport(Base):
    __tablename__ = 'call_reports'
    report_id = Column(ForeignKey('app_user_reports.id', ondelete='CASCADE'), primary_key=True)
    audit_id = Column(ForeignKey('call_audits.id', ondelete='CASCADE'), nullable=False, index=True)


class CallFeedback(Base):
    __tablename__ = 'call_feedback'
    audit_id = Column(ForeignKey('call_audits.id', ondelete='CASCADE'), primary_key=True)
    stars = Column(Integer, nullable=False)


class CallReviewInvitation(Base):
    __tablename__ = 'call_review_invitations'
    user_id = Column(Integer, primary_key=True)
    claimed_at = Column(DateTime)
