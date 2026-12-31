from pydantic import BaseModel, Field
from typing import Optional


class SendGiftRequest(BaseModel):
    user_id: int = Field(..., description="接收者用户ID")
    gift_id: int = Field(..., description="礼物ID")
    num: int = Field(default=1, ge=1, le=100, description="赠送数量")
    request_message_id: Optional[str] = Field(default=None, max_length=64, description="索要礼物消息ID")
    call_ref: Optional[str] = Field(default=None, max_length=40)
