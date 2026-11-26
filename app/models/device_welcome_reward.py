"""Durable, account-independent claims for the first-connection reward."""
from sqlalchemy import Column, String

from app.database import Base


class DeviceWelcomeReward(Base):
    __tablename__ = "device_welcome_rewards"

    # Keep only the device ID digest; deleting an account must not remove it.
    device_key = Column(String(64), primary_key=True)
