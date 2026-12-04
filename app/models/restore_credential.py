"""Android Restore Credentials (not user-facing passkeys)."""
from sqlalchemy import BigInteger, Column, ForeignKey, Integer, LargeBinary, String

from app.database import Base


class AndroidRestoreCredential(Base):
    __tablename__ = "android_restore_credentials"

    # ChatStar permits one active session per account. Keep one active key for it.
    # The public user_id lacks a unique constraint on legacy databases.
    account_id = Column(Integer, ForeignKey("app_users.id", ondelete="CASCADE"), primary_key=True)
    credential_id = Column(String(1400), nullable=False, unique=True)
    public_key = Column(LargeBinary, nullable=False)
    sign_count = Column(BigInteger, nullable=False)


class AndroidRestoreChallengeUse(Base):
    __tablename__ = "android_restore_challenge_uses"

    digest = Column(String(64), primary_key=True)
    expires_at = Column(BigInteger, nullable=False, index=True)
