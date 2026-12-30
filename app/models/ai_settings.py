"""Global AI settings shared with the admin service."""
from sqlalchemy import Boolean, CheckConstraint, Column, Float, Integer

from app.database import Base


class AISettings(Base):
    __tablename__ = 'ai_settings'
    __table_args__ = (CheckConstraint('id = 1', name='ck_ai_settings_singleton'),)

    id = Column(Integer, primary_key=True, autoincrement=False)
    anchors_online = Column(Boolean, nullable=False)
    auto_reply_enabled = Column(Boolean, nullable=False)
    greetings_enabled = Column(Boolean, nullable=False)
    greeting_first_min_seconds = Column(Integer, nullable=False)
    greeting_first_max_seconds = Column(Integer, nullable=False)
    greeting_initial_min_seconds = Column(Integer, nullable=False)
    greeting_initial_max_seconds = Column(Integer, nullable=False)
    greeting_growth = Column(Float, nullable=False)
    greeting_max_interval_seconds = Column(Integer, nullable=False)
    greeting_daily_limit = Column(Integer, nullable=False)


def default_ai_settings() -> AISettings:
    return AISettings(
        id=1, anchors_online=True, auto_reply_enabled=True, greetings_enabled=True,
        greeting_first_min_seconds=8, greeting_first_max_seconds=15,
        greeting_initial_min_seconds=60, greeting_initial_max_seconds=120,
        greeting_growth=2.0, greeting_max_interval_seconds=600, greeting_daily_limit=20,
    )
