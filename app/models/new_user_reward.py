from sqlalchemy import Boolean, CheckConstraint, Column, ForeignKey, Integer, String, false

from app.database import Base


class AppNewUserReward(Base):
    __tablename__ = 'app_new_user_rewards'
    __table_args__ = (
        CheckConstraint('diamonds >= 0 AND call_cards >= 0 AND match_cards >= 0 AND chat_cards >= 0',
                        name='ck_app_new_user_rewards_nonnegative'),
    )

    package_name = Column(String(100), ForeignKey('app_list.package_name', onupdate='CASCADE', ondelete='CASCADE'),
                          primary_key=True)
    enabled = Column(Boolean, nullable=False, server_default=false())
    diamonds = Column(Integer, nullable=False, server_default='0')
    call_cards = Column(Integer, nullable=False, server_default='0')
    match_cards = Column(Integer, nullable=False, server_default='0')
    chat_cards = Column(Integer, nullable=False, server_default='0')
