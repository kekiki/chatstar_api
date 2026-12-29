"""
Product database model.
"""
from sqlalchemy import BigInteger, Boolean, Column, Float, Integer, JSON, String, true
from app.database import Base


class Product(Base):
    """Product model for SQLAlchemy ORM."""
    __tablename__ = "app_products"
    
    id = Column(Integer, primary_key=True, index=True)
    package_name = Column(String(100), index=True)
    sku = Column(String, index=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    start_version = Column(String(32), nullable=False, default="0", server_default="0")
    end_version = Column(String(32), nullable=False, default="0", server_default="0")
    # NULL for products that predate versioned SKU revisions.
    catalog_created_at = Column(BigInteger, nullable=True)
    diamonds = Column(Integer, default=0)
    vip_days = Column(Integer, default=0)
    reward_diamonds = Column(Integer, default=0)
    channel_rewards = Column(JSON(none_as_null=True))
    type = Column(Integer, default=0) # 0:普通商品，1:首充商品，2:VIP商品
    discount = Column(Integer, default=100) # 折扣, 如75代表七五折
    currency_code = Column(String, default="USD")
    currency_price = Column(Float, default=0)
    call_card_num = Column(Integer, default=0)
    match_card_num = Column(Integer, default=0)
    chat_card_num = Column(Integer, default=0)

    def to_dict(self):
        return {
            "sku": self.sku,
            "type": self.type,
            "discount": self.discount,
            "currency_code": self.currency_code,
            "currency_price": self.currency_price,
            "vip_days": self.vip_days,
            "diamonds": self.diamonds,
            "reward_diamonds": self.reward_diamonds,
            "channel_rewards": self.channel_rewards or {},
            "call_card_num": self.call_card_num,
            "match_card_num": self.match_card_num,
            "chat_card_num": self.chat_card_num,
        }
