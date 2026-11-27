"""
Task request schemas.
"""
from pydantic import BaseModel, Field


class TaskReportRequest(BaseModel):
    type: str = Field(..., description="客户端可上报的事件类型 rate_app")
    num: int = Field(default=1, ge=1, description="单次评分提示，固定为 1")


class TaskReceiveRequest(BaseModel):
    task_id: int = Field(..., description="任务ID")
