"""Private signature invitations and immutable guild agreement versions."""
from sqlalchemy import Column, DateTime, Index, Integer, String, Text

from app.database import Base


class GuildSigningAgreement(Base):
    __tablename__ = 'guild_signing_agreements'

    id = Column(Integer, primary_key=True)
    version = Column(String(32), unique=True, nullable=False)
    body = Column(Text, nullable=False)
    sha256 = Column(String(64), nullable=False)
    published_at = Column(DateTime, nullable=False)
    published_by = Column(String(128), nullable=False)


class HostSigningInvitation(Base):
    __tablename__ = 'host_signing_invitations'
    __table_args__ = (Index('ix_host_signing_subject', 'kind', 'subject_id', 'expires_at'),)

    id = Column(String(32), primary_key=True)
    token_digest = Column(String(64), unique=True, nullable=False)
    kind = Column(String(16), nullable=False)
    # Internal account ID for personal signing; guild ID for a guild agreement.
    subject_id = Column(Integer, nullable=False)
    user_id = Column(Integer)
    party = Column(String(120), nullable=False)
    signer_name = Column(String(120), nullable=False)
    email = Column(String(254), nullable=False)
    agreement_version = Column(String(32), nullable=False)
    agreement_body = Column(Text, nullable=False)
    agreement_sha256 = Column(String(64), nullable=False)
    created_at = Column(DateTime, nullable=False)
    created_by = Column(String(128), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime)
    revoked_by = Column(String(128))
    otp_digest = Column(String(64))
    otp_sent_at = Column(DateTime)
    otp_sends = Column(Integer, nullable=False, server_default='0')
    otp_attempts = Column(Integer, nullable=False, server_default='0')
    verified_at = Column(DateTime)
    proof_digest = Column(String(64))
    signed_at = Column(DateTime)
    signed_name = Column(String(120))
    signed_paypal_email = Column(String(254))
    consent_version = Column(String(16))
    consent_text = Column(Text)
