from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

from app.database import Base
from app.media_playback import public_asset_url

class Gift(Base):
    __tablename__ = "app_gifts"
    id = Column(Integer, primary_key=True)
    gift_name = Column(String(100))
    gift_icon = Column(String(255))
    gift_price = Column(Integer)
    gift_animation = Column(String(255))

    def to_dict(self):
        return {
            "id": self.id,
            "gift_name": self.gift_name,
            "gift_icon": public_asset_url(self.gift_icon),
            "gift_price": self.gift_price,
            "gift_animation": public_asset_url(self.gift_animation),
        }

class GiftRecord(Base):
    __tablename__ = "app_gift_records"
    id = Column(Integer, primary_key=True)
    gift_id = Column(Integer, index=True)
    sender_id = Column(Integer, index=True)
    receiver_id = Column(Integer, index=True)
    created_time = Column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)


class GiftCharge(Base):
    """Purchase-time snapshot; only records with a linked debit can be refunded."""
    __tablename__ = 'app_gift_record_charges'

    gift_record_id = Column(ForeignKey('app_gift_records.id'), primary_key=True)
    debit_transaction_id = Column(ForeignKey('app_transactions.id'), nullable=False, unique=True)
    gift_name = Column(String(100))
    quantity = Column(Integer, nullable=False)
    unit_diamonds = Column(Integer, nullable=False)


class GiftRefund(Base):
    __tablename__ = 'app_gift_record_refunds'

    transaction_id = Column(ForeignKey('app_transactions.id'), primary_key=True)
    gift_record_id = Column(ForeignKey('app_gift_record_charges.gift_record_id'), nullable=False, index=True)
    refunded_by = Column(String(128), nullable=False)
