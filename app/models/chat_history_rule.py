"""Account-local visibility, independent of the shared message ledger."""
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Integer

from app.database import Base


class ChatHistoryRule(Base):
    __tablename__ = 'chat_history_rules'

    account_id = Column(Integer, ForeignKey('app_users.id', ondelete='CASCADE'), primary_key=True)
    peer_id = Column(Integer, primary_key=True)  # 0 applies to all conversations.
    through_id = Column(Integer, nullable=False)
    revision = Column(BigInteger, nullable=False)
    cleared_at = Column(BigInteger, nullable=False)  # Epoch seconds for legacy client cache rows.
    keep_conversation = Column(Boolean, nullable=False)
