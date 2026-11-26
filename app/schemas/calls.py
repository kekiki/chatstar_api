from typing import Optional

from pydantic import BaseModel, Field

class CreateCallRequest(BaseModel):
    call_type: int
    peer_id: Optional[int] = None        # int 通话类型

class RenewCallRequest(BaseModel):
    call_id: int # int 通话ID
    billing_period: Optional[int] = Field(default=None, ge=1)

class HangupCallRequest(BaseModel):
    call_id: int # int 通话ID
    user_hangup: bool #是否用户主动挂断