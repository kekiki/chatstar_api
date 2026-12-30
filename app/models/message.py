"""
Chat message database model.
"""
import datetime
import json

from sqlalchemy import Boolean, Column, Integer, String, Text, false

from app.database import Base
from app.media_playback import public_asset_url

APPOINTMENT_MESSAGE = "appointment"  # Server-generated only.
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

    def appointment_preview(self):
        content = self.content_data()
        if not isinstance(content, dict) or not isinstance(content.get('starts_at'), str):
            return 'Video call booked'
        start = content['starts_at'][:16].replace('T', ' ')
        return f"Video call booked · {start} UTC · {content.get('minutes', 0)} min"

    def to_dict(self):
        content = self.content_data()
        if isinstance(content, dict):
            fields = ('media_url', 'media_cover') if self.msg_type in ('image', 'video') else (
                ('gift_icon', 'gift_animation') if self.msg_type in ('gift', 'gift_request') else ()
            )
            for field in fields:
                if isinstance(content.get(field), str):
                    content[field] = public_asset_url(content[field])
        # Old apps render a text fallback. Updated apps recognize the
        # server-only typed payload, including in replay and chat history.
        appointment = self.msg_type == APPOINTMENT_MESSAGE
        return {
            **({'appointment': content} if appointment and isinstance(content, dict) else {}),
            "id": self.msg_no,
            "sequence": self.id,
            "type": "text" if appointment else self.msg_type,
            "content": self.appointment_preview() if appointment else content,
            "timestamp": self.created_time,
        }
