"""Pydantic 请求 / 响应模型与持久化记录结构。"""
from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# 持久化记录（dataclass，供引擎使用）
# ---------------------------------------------------------------------------

class LicenseRecord(BaseModel):
    """一张照片在一个馆的一段许可（首尾日期都算有效）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    gallery_id: str
    image_id: str
    start_date: date
    end_date: date
    voided: bool = False
    created_at: str


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class LicenseCreate(BaseModel):
    gallery_id: str = Field(..., min_length=1, max_length=64, examples=["branch-sh"])
    image_id: str = Field(..., min_length=1, max_length=64, examples=["photo-001"])
    start_date: date = Field(..., examples=["2026-12-01"])
    end_date: date = Field(..., examples=["2026-12-31"])

    @model_validator(mode="after")
    def _check_dates(self) -> "LicenseCreate":
        if self.end_date < self.start_date:
            raise ValueError("end_date 不能早于 start_date（许可首尾都算，至少一天）")
        return self


class SlotSubmission(BaseModel):
    """一个版位的首选图与备图（二选一，全馆全期共用）。"""

    slot_id: str = Field(..., min_length=1, max_length=64, examples=["wall-a"])
    preferred_image_id: str = Field(..., min_length=1, max_length=64)
    backup_image_id: str = Field(..., min_length=1, max_length=64)

    @model_validator(mode="after")
    def _check_distinct(self) -> "SlotSubmission":
        if self.preferred_image_id == self.backup_image_id:
            raise ValueError("首选图与备图不能是同一张")
        return self


class ApprovalCreate(BaseModel):
    gallery_ids: list[str] = Field(..., min_length=1, examples=[["branch-sh", "branch-bj"]])
    slots: list[SlotSubmission] = Field(..., min_length=1)
    duration_days: int = Field(..., gt=0, le=3660, examples=[7])
    opening_range_start: date | None = Field(None, examples=["2026-12-10"])
    opening_range_end: date | None = Field(None, examples=["2026-12-20"])

    @field_validator("gallery_ids")
    @classmethod
    def _unique_galleries(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("参展馆不能重复")
        return value

    @model_validator(mode="after")
    def _check_request(self) -> "ApprovalCreate":
        slot_ids = [slot.slot_id for slot in self.slots]
        if len(slot_ids) != len(set(slot_ids)):
            raise ValueError("版位 ID 不能重复")
        if (
            self.opening_range_start is not None
            and self.opening_range_end is not None
            and self.opening_range_end < self.opening_range_start
        ):
            raise ValueError("opening_range_end 不能早于 opening_range_start")
        return self


# ---------------------------------------------------------------------------
# 响应模型
# ---------------------------------------------------------------------------

class SlotChoiceOut(BaseModel):
    slot_id: str
    image_id: str
    used_backup: bool


class ApprovalResponse(BaseModel):
    order_id: str
    status: str
    opening_date: date
    closing_date: date
    duration_days: int
    swap_count: int
    galleries: list[str]
    choices: list[SlotChoiceOut]
    scheduled_at: str


class GapIssue(BaseModel):
    gallery_id: str
    slot_id: str
    image_id: str
    missing_dates: list[date]


class ApprovalStatusResponse(BaseModel):
    order_id: str
    status: str
    opening_date: date
    closing_date: date
    duration_days: int
    swap_count: int
    galleries: list[str]
    choices: list[SlotChoiceOut]
    scheduled_at: str
    last_checked_at: str
    issues: list[GapIssue] = Field(default_factory=list)


class LicenseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    gallery_id: str
    image_id: str
    start_date: date
    end_date: date
    voided: bool
    created_at: str


class VoidedLicenseOut(BaseModel):
    id: int
    voided: bool
    affected_order_ids: list[str]


class ErrorBody(BaseModel):
    detail: str
    code: str | None = None
    extra: dict[str, Any] | None = None
