"""
Call database model.
"""
from sqlalchemy import Column, Integer, String, Boolean, DateTime, false
from app.database import Base
import datetime
from app.media_playback import playback_url, protected_video_key


class Call(Base):
    """Media model for SQLAlchemy ORM."""
    __tablename__ = "app_calls"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True)
    anchor_id = Column(Integer, index=True)
    url = Column(String, default="")
    object_key = Column(String, nullable=True)
    private_storage = Column(Boolean, nullable=False, default=False, server_default=false())
    # Snapshot the media identity even if the admin subsequently deletes the row.
    media_id = Column(Integer, nullable=True)
    call_type = Column(Integer, index=True, default=0) # 0: Call, 1: AIV, 2: AIB, 3: Match
    is_ended = Column(Boolean, default=False)
    is_paid = Column(Boolean, default=False)
    # A legacy create has no playback billing record. Keep its exact first debit
    # for refunds, without introducing the new start/renew wire protocol.
    legacy_first_diamond_charge = Column(Integer)
    legacy_call_price = Column(Integer)
    legacy_paid_until = Column(DateTime)
    legacy_income_credited = Column(Integer, nullable=False, default=0, server_default="0")
    # Snapshot at first charge; existing calls can still reverse credits already made.
    host_wallet_income_disabled = Column(Boolean, nullable=False, server_default=false())
    created_time = Column(DateTime, default=lambda: datetime.datetime.now())
    updated_time = Column(DateTime, default=lambda: datetime.datetime.now(), onupdate=lambda: datetime.datetime.now())

    @property
    def protected_object_key(self):
        return protected_video_key(self.object_key, self.url, private_storage=self.private_storage)

    def to_dict(self):
        
        return {
            "call_id": self.id,
            "peer_id": self.anchor_id,
            "url": "" if (self.private_storage or self.protected_object_key) else playback_url(
                self.object_key, self.url, allow_legacy_rewrite=True,
            ),
            "media_id": self.media_id,
            "call_type": self.call_type,
            "is_ended": self.is_ended,
            "is_paid": self.is_paid,
        }
