from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint

from app.database import Base


class UserFeedback(Base):
    """App feedback, separate from reports about other users and call ratings."""

    __tablename__ = 'app_user_feedback'
    __table_args__ = (
        UniqueConstraint('account_id', 'submission_id', name='uq_user_feedback_submission'),
        Index('ix_user_feedback_account_created', 'account_id', 'created_at'),
        Index('ix_user_feedback_status_created', 'resolved_at', 'created_at'),
    )

    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(Integer, nullable=False, index=True)
    submission_id = Column(String(32), nullable=False)
    category = Column(String(24), nullable=False)
    content = Column(Text, nullable=False)
    package_name = Column(String(100))
    app_version = Column(String(64))
    is_anchor = Column(Boolean, nullable=False)
    created_at = Column(DateTime, nullable=False)
    resolved_at = Column(DateTime)
    resolved_by = Column(String(50))
