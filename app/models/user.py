"""
User database model.
"""
from sqlalchemy import BigInteger, Column, Integer, JSON, String, Boolean, ForeignKey, false
from app.database import Base
import datetime
from app.media_playback import public_asset_url

class User(Base):
    """User model for SQLAlchemy ORM."""
    __tablename__ = "app_users"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, unique=True)
    device_id = Column(String(64), index=True)
    # Default sign-in association; device_id remains the registration device.
    login_device_id = Column(String(64), unique=True, index=True)
    login_device_credential_digest = Column(String(64))
    package_name = Column(String(100), ForeignKey("app_list.package_name"), index=True)
    created_time = Column(Integer, default=lambda: int(datetime.datetime.now().timestamp()))
    country = Column(String(64), default="US")
    ip = Column(String(64))
    nickname = Column(String(64))
    avatar = Column(String)
    email = Column(String(128), index=True)
    google_id = Column(String(128), index=True)
    # Verified login identities are unique; historical Google IDs may be ambiguous.
    google_login_subject = Column(String(128), index=True, unique=True)
    balance = Column(Integer, default=0)
    vip_expire_time = Column(Integer)
    language_name = Column(String(64), default="English")
    language_code = Column(String(16), default="en")
    is_review = Column(Boolean, default=False)
    agent = Column(String(255), default="")
    last_app_version = Column(String(64))
    last_app_build_number = Column(String(64))
    last_app_version_reported_at = Column(BigInteger)
    # Successful login time, independent from the version report endpoint.
    last_login_time = Column(BigInteger)
    birthday = Column(Integer, default=lambda: int(datetime.datetime.now().timestamp() - 86400 * 365 * 25))
    password = Column(String(255))
    login_session_id = Column(String(32))
    total = Column(Integer, default=0)
    firebase_token = Column(String(255))
    is_reward_received = Column(Boolean, default=False)
    welcome_reward_notice = Column(JSON(none_as_null=True))

    gender = Column(Integer, default=0)
    call_card_num = Column(Integer, default=0)
    match_card_num = Column(Integer, default=0)
    chat_card_num = Column(Integer, default=0)
    is_anchor = Column(Boolean, default=False, index=True)
    age = Column(Integer, default=20)
    follow_count = Column(Integer, default=0)
    fans_count = Column(Integer, default=0)
    like_count = Column(Integer, default=0)
    call_price = Column(Integer, default=2400)
    is_real = Column(Boolean, nullable=False, default=False, server_default=false())
    host_task_timezone = Column(String(64))
    host_task_timezone_set_at_ms = Column(BigInteger)
    do_not_disturb_until = Column(Integer, nullable=False, default=0, server_default="0")
    tags = Column(String)
    info = Column(String)

    install_referrer = Column(String(255))
    referrer_click_timestamp_seconds = Column(Integer)
    install_begin_timestamp_seconds = Column(Integer)
    referrer_click_timestamp_server_seconds = Column(Integer)
    install_begin_timestamp_server_seconds = Column(Integer)
    install_version = Column(String(64))
    google_play_instant = Column(Boolean, default=False)

    @property
    def is_vip(self):
        now_ts = int(datetime.datetime.now().timestamp())
        return self.vip_expire_time is not None and self.vip_expire_time > now_ts

    def to_dict(self):
        return {
            "user_id": self.user_id,
            "country": self.country,
            "nickname": self.nickname,
            "avatar": self.resolved_avatar,
            "email": self.email,
            "balance": self.balance,
            "is_vip": self.is_vip,
            "vip_expire_time": self.vip_expire_time,
            "language_name": self.language_name,
            "language_code": self.language_code,
            "birthday": self.birthday,
            "has_password": self.password is not None,
            "r_flag": self.is_review,
            "total": self.total,
            "gender": self.gender,
            "call_card_num": self.call_card_num,
            "match_card_num": self.match_card_num,
            "chat_card_num": self.chat_card_num,
            "is_anchor": bool(self.is_anchor),
            "age": self.age,
            "follow_count": self.follow_count,
            "fans_count": self.fans_count,
            "like_count": self.like_count,
            "call_price": self.call_price,
            "is_real": bool(self.is_real),
            "tags": self.tags,
            "info": self.info,
            }

    @property
    def resolved_avatar(self):
        return public_asset_url(self.avatar)
