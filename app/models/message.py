"""
Chat message database model.
"""
import datetime
import json

from sqlalchemy import Boolean, Column, Integer, String, Text, false

from app.database import Base
from app.media_playback import public_asset_url

MSG_TYPES = ("text", "image", "video", "gift", "gift_request")


class ChatMessage(Base):
    """One-to-one chat message between user and anchor."""
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    msg_no = Column(String(64), unique=True, index=True)
    sender_id = Column(Integer, index=True)
    receiver_id = Column(Integer, index=True)
    msg_type = Column(String(16), default="text", index=True)  # text/image/video/gift
    content = Column(Text, default="")  # text 为纯文本, 其余类型为 JSON 字符串
    is_delivered = Column(Boolean, default=False, index=True)
    replay_on_reconnect = Column(Boolean, nullable=False, server_default=false())
    refresh_assets_on_delivery = Column(Boolean, nullable=False, server_default=false())
    is_read = Column(Boolean, default=False, index=True)
    created_time = Column(Integer, default=lambda: int(datetime.datetime.now().timestamp()), index=True)

    def content_data(self):
        if self.msg_type == "text":
            return self.content
        try:
            return json.loads(self.content)
        except (TypeError, ValueError):
            return self.content

    def to_dict(self):
        content = self.content_data()
        if isinstance(content, dict):
            fields = ('media_url', 'media_cover') if self.msg_type in ('image', 'video') else (
                ('gift_icon', 'gift_animation') if self.msg_type in ('gift', 'gift_request') else ()
            )
            for field in fields:
                if isinstance(content.get(field), str):
                    content[field] = public_asset_url(content[field])
        return {
            "id": self.msg_no,
            "sequence": self.id,
            "type": self.msg_type,
            "content": content,
            "timestamp": self.created_time,
        }


class ChatIntroduction(Base):
    """A free first-contact allowance consumed once for an ordered user pair."""
    __tablename__ = 'chat_introductions'
    sender_id = Column(Integer, primary_key=True)
    receiver_id = Column(Integer, primary_key=True)
    created_time = Column(Integer, nullable=False, index=True)
