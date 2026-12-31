from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.match_filters import MatchFilters

class CreateCallRequest(BaseModel):
    call_type: int
    peer_id: Optional[int] = None        # int 通话类型
    media_id: Optional[int] = None       # Party 预录视频指定素材
    match_filters: MatchFilters | None = None

class RenewCallRequest(BaseModel):
    call_id: int # int 通话ID
    billing_period: Optional[int] = Field(default=None, ge=1)

class HangupCallRequest(BaseModel):
    call_id: int # int 通话ID
    user_hangup: bool #是否用户主动挂断
    end_reason: Literal[
        'manual', 'playback_completed', 'playback_failed', 'insufficient_balance', 'renew_failed',
        'client_error', 'client_abandoned', 'client_timeout',
    ] | None = None
