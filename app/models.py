"""请求/响应模型。"""
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ShiftIn(BaseModel):
    segment_count: int = Field(ge=1, le=100000, description="布景墙分格数")
    wait_minutes: int = Field(ge=0, le=1_000_000, description="底涂刷完后需等候的分钟数")


class ShiftOut(ShiftIn):
    created_at: str


class ShiftResult(BaseModel):
    outcome: Literal["created", "duplicate_ignored"]
    shift: ShiftOut
    message: str


class OrderIn(BaseModel):
    order_no: str = Field(min_length=1, max_length=64, description="施工单号")
    segments: list[int] = Field(min_length=1, description="覆盖格号（从 1 开始）")

    @field_validator("segments")
    @classmethod
    def _check_segments(cls, v: list[int]) -> list[int]:
        if any(s < 1 for s in v):
            raise ValueError("格号必须 >= 1")
        if len(set(v)) != len(v):
            raise ValueError("同一单内格号重复")
        return v


class BaseOrderIn(OrderIn):
    finished_minute: int = Field(ge=0, description="底涂刷完时间（从开工起算的分钟）")


class TopOrderIn(OrderIn):
    started_minute: int = Field(ge=0, description="面涂开刷时间（从开工起算的分钟）")


class OrderOut(BaseModel):
    order_no: str
    kind: Literal["base", "top"]
    segments: list[int]
    minute: int
    recorded_at: str


class OrderResult(BaseModel):
    outcome: Literal["accepted", "duplicate_ignored"]
    order: OrderOut
    message: str


class OrderRef(BaseModel):
    order_no: str
    minute: int


class SegmentState(BaseModel):
    segment: int
    status: Literal["待刷底涂", "待刷面涂", "合规", "待返工"]
    pending_base: bool = Field(description="是否仍待刷底涂")
    base: OrderRef | None = Field(description="最近一次底涂依据（单号+刷完分钟）")
    earliest_top_minute: int | None = Field(description="最早可刷面涂的分钟（无底涂时为 null）")
    top: OrderRef | None = Field(description="最近底涂之后最后一次面涂依据（单号+开刷分钟）")
    waited_minutes: int | None = Field(description="该次面涂开刷时实际已等候分钟数")
    required_wait_minutes: int
    detail: str = Field(description="判定依据说明")


class HandoverSheet(BaseModel):
    as_of_minute: int
    segment_count: int
    wait_minutes: int
    summary: dict[str, int]
    segments: list[SegmentState]
