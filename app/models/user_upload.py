"""Ownership of R2 uploads and durable deletion work after an account is removed."""
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Index, Integer, String

from app.database import Base


class UserUpload(Base):
    __tablename__ = 'user_uploads'
    __table_args__ = (Index('ix_user_uploads_owner_due', 'owner_account_id', 'delete_after'),)

    bucket = Column(String(63), primary_key=True)
    object_key = Column(String(255), primary_key=True)
    private_storage = Column(Boolean, nullable=False)
    # A null owner means pending removal. There is no account ID left in the queue.
    owner_account_id = Column(Integer, ForeignKey('app_users.id', ondelete='SET NULL'))
    delete_after = Column(BigInteger, nullable=False, default=0)
    attempts = Column(Integer, nullable=False, default=0)
