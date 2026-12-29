"""Delivery checkpoints for the opted-in Android acquisition cohort."""

from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AndroidAcquisition(Base):
    __tablename__ = 'android_acquisition'

    account_id: Mapped[int] = mapped_column(ForeignKey('app_users.id', ondelete='CASCADE'), primary_key=True)
    signup_method: Mapped[str] = mapped_column(String(8))
    signup_sent: Mapped[bool] = mapped_column(default=False)
    real_call_sent: Mapped[bool] = mapped_column(default=False)
    recharge_sent: Mapped[bool] = mapped_column(default=False)
