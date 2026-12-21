from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, false
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class PackagePaymentChannels(Base):
    __tablename__ = 'package_payment_channels'

    package_name: Mapped[str] = mapped_column(String(100), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16))
    channels: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))


class PaymentChannelLogo(Base):
    __tablename__ = 'payment_channel_logos'

    channel: Mapped[str] = mapped_column(String(64), primary_key=True)
    icon_url: Mapped[str] = mapped_column(String(2048))


class PayPalCheckout(Base):
    __tablename__ = 'paypal_checkouts'

    order_id: Mapped[int] = mapped_column(ForeignKey('pay_orders.id'), primary_key=True)
    paypal_order_id: Mapped[str] = mapped_column(String(64), unique=True)
    capture_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    environment: Mapped[str] = mapped_column(String(8), server_default='sandbox')
    amount_cents: Mapped[int] = mapped_column(Integer)
    diamonds: Mapped[int] = mapped_column(Integer)
    benefits: Mapped[dict[str, int] | None] = mapped_column(JSON(none_as_null=True))
    vip_granted_until: Mapped[int | None] = mapped_column(Integer)
    first_capture_started: Mapped[bool] = mapped_column(Boolean, server_default=false())
