"""
Call database model.
"""
from sqlalchemy import Column, Integer, String, Boolean, DateTime
from app.database import Base
import datetime
from app.media_playback import playback_url


class Call(Base):
    """Media model for SQLAlchemy ORM."""
    __tablename__ = "app_calls"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True)
    anchor_id = Column(Integer, index=True)
    url = Column(String, default="")
    object_key = Column(String, nullable=True)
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
    created_time = Column(DateTime, default=lambda: datetime.datetime.now())
    updated_time = Column(DateTime, default=lambda: datetime.datetime.now(), onupdate=lambda: datetime.datetime.now())

    def to_dict(self):
        
        return {
            "call_id": self.id,
            "peer_id": self.anchor_id,
            "url": playback_url(self.object_key, self.url, allow_legacy_rewrite=True),
            "media_id": self.media_id,
            "call_type": self.call_type,
            "is_ended": self.is_ended,
            "is_paid": self.is_paid,
        }
