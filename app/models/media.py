"""
Media database model.
"""
from sqlalchemy import Column, Integer, String, Boolean, DateTime, false
from app.database import Base
import datetime
from app.media_playback import playback_url, protected_video_key, public_asset_url


class Media(Base):
    """Media model for SQLAlchemy ORM."""
    __tablename__ = "app_medias"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True)
    cover = Column(String, default="")
    url = Column(String, default="")
    object_key = Column(String, nullable=True)
    private_storage = Column(Boolean, nullable=False, default=False, server_default=false())
    is_vip = Column(Boolean, default=False)
    is_video = Column(Boolean, default=False)
    video_type = Column(Integer, index=True, default=0) # 0: 普通视频, 1: 通话视频, 2: 直播视频
    album_position = Column(Integer, nullable=True)  # NULL: append after explicitly sorted items
    created_time = Column(DateTime, default=lambda: datetime.datetime.now())

    @property
    def uses_managed_playback(self):
        return self.is_video and self.video_type in (1, 2)

    @property
    def resolved_url(self):
        if self.private_storage or self.protected_object_key:
            return ""  # Public media/profile responses must not issue playback capabilities.
        if self.object_key or self.uses_managed_playback:
            return playback_url(self.object_key, self.url, allow_legacy_rewrite=True)
        return public_asset_url(self.url) or ''

    @property
    def resolved_cover(self):
        return public_asset_url(self.cover)

    @property
    def protected_object_key(self):
        return protected_video_key(self.object_key, self.url, private_storage=self.private_storage)

    def to_dict(self):
        return {
            "id": self.id,
            "user_id": self.user_id,
            "cover": self.resolved_cover,
            "url": self.resolved_url,
            "is_vip": self.is_vip,
            "is_video": self.is_video,
        }
