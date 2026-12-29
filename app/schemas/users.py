from typing import Annotated, Optional

from pydantic import BaseModel, Field

class DeleteAccountWithAccountPasswordRequest(BaseModel):
    username: int
    password: str

class SetPasswordRequest(BaseModel):
    password: str

class UpdateFirebaseTokenRequest(BaseModel):
    firebase_token: str = Field(max_length=255, pattern=r"^[A-Za-z0-9_:.-]*$")

class GoogleTranslateRequest(BaseModel):
    """
    Google translate request schema
    """
    text: str
    target_language: str

class UpdateUserInfoRequest(BaseModel):
    avatar: Optional[str] = None        # 头像
    nickname: Optional[str] = None      # 昵称
    birthday: Optional[int] = None      # 生日（Unix时间戳）
    gender: Optional[Annotated[int, Field(strict=True, ge=0, le=2)]] = None  # 0 未设置、1 男、2 女
    country_code: Optional[Annotated[str, Field(pattern=r"^[A-Za-z]{2}$")]] = None
    language_code: Optional[Annotated[str, Field(min_length=2, max_length=16)]] = None
    add_tag: Optional[Annotated[str, Field(max_length=32)]] = None
    remove_tag: Optional[Annotated[str, Field(min_length=1)]] = None
    call_price: Optional[Annotated[int, Field(strict=True, ge=1000, le=100_000)]] = None
    do_not_disturb: Optional[bool] = None  # 开启后 24 小时自动关闭
