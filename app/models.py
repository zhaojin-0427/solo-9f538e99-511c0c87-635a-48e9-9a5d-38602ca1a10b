"""Pydantic 请求 / 响应模型与持久化记录结构。"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal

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


# ---------------------------------------------------------------------------
# 月度结算：实展登记 / 共摊 / 账单
# ---------------------------------------------------------------------------

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
BillKind = Literal["original", "difference", "reversal", "reissue"]
IssueMode = Literal["difference", "reissue"]


class SegmentInput(BaseModel):
    """一段实展日期（闭区间，首尾都算）。"""

    start_date: date = Field(..., examples=["2026-12-10"])
    end_date: date = Field(..., examples=["2026-12-12"])

    @model_validator(mode="after")
    def _check_dates(self) -> "SegmentInput":
        if self.end_date < self.start_date:
            raise ValueError("日期段 end_date 不能早于 start_date（首尾都算）")
        return self


class ReportItemInput(BaseModel):
    """一张实展图及其在该月的若干日期段。"""

    image_id: str = Field(..., min_length=1, max_length=64, examples=["photo-a"])
    segments: list[SegmentInput] = Field(..., min_length=1)


class ReportUpsert(BaseModel):
    """馆员按「馆 + 月 + 原单」提交的整份实展登记。

    同 ``(gallery_id, month, order_id)`` 再次提交时整份替换；
    ``items`` 为空表示该单本月不再登记任何实展图（也可改用 DELETE 撤回）。
    """

    gallery_id: str = Field(..., min_length=1, max_length=64, examples=["branch-sh"])
    month: str = Field(..., pattern=MONTH_PATTERN, examples=["2026-12"])
    order_id: str = Field(..., min_length=1, max_length=64, examples=["ORD-20261206-A1B2C3"])
    items: list[ReportItemInput] = Field(default_factory=list)


class SegmentOut(BaseModel):
    start_date: date
    end_date: date


class ReportItemOut(BaseModel):
    image_id: str
    segments: list[SegmentOut]


class ReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    gallery_id: str
    month: str
    order_id: str
    items: list[ReportItemOut]
    created_at: str
    updated_at: str
    replaced: bool = False


class ReportDeleteOut(BaseModel):
    gallery_id: str
    month: str
    order_id: str
    deleted: bool


class ReportRef(BaseModel):
    """定位一份实展登记的三元组（用于撤回等动作接口）。"""

    gallery_id: str = Field(..., min_length=1, max_length=64, examples=["branch-sh"])
    month: str = Field(..., pattern=MONTH_PATTERN, examples=["2026-12"])
    order_id: str = Field(..., min_length=1, max_length=64, examples=["ORD-20261206-A1B2C3"])


class BillLineOut(BaseModel):
    """账单上一个核准单的入账行；更正/冲账行金额带符号。"""

    order_id: str
    amount_fen: int


class AllocationCellOut(BaseModel):
    """一个 ``(馆, 图, 日)`` 共摊格的分摊明细。"""

    image_id: str
    date: date
    unit_price_fen: int
    order_ids: list[str]
    shares_fen: dict[str, int]


class BillOut(BaseModel):
    bill_id: str
    chain_id: str
    gallery_id: str
    month: str
    seq: int
    kind: BillKind
    state_hash: str
    unit_price_fen: int
    total_amount_fen: int
    lines: list[BillLineOut]
    cells: list[AllocationCellOut] = Field(default_factory=list)
    snapshot: dict[str, Any] = Field(default_factory=dict)
    paired_bill_id: str | None = None
    note: str | None = None
    created_at: str


class BillIssueRequest(BaseModel):
    """出账请求。

    * 该馆本月**首次结**必须给 ``unit_price_fen``（每张图每天多少分，整数）；
    * 之后更正沿用首结价：不传即可，传了且与锁定价不一致会返回 409；
    * ``mode=difference``（默认）开差额更正单；``mode=reissue`` 先冲掉本月
      已结余额（红冲单）再按更正后的实展全额重开。
    """

    gallery_id: str = Field(..., min_length=1, max_length=64, examples=["branch-sh"])
    month: str = Field(..., pattern=MONTH_PATTERN, examples=["2026-12"])
    unit_price_fen: int | None = Field(None, ge=0, le=100_000_000, examples=[100])
    mode: IssueMode = "difference"
    note: str | None = Field(None, max_length=500)


class AccountOrderOut(BaseModel):
    order_id: str
    target_amount_fen: int   # 按当前更正后实展重算的应摊金额
    posted_amount_fen: int   # 全部账单行累计入账
    delta_fen: int           # target - posted


class AccountSummaryOut(BaseModel):
    gallery_id: str
    month: str
    unit_price_fen: int | None
    report_count: int
    cell_count: int
    total_charged_fen: int
    target_total_fen: int
    posted_total_fen: int
    consistent: bool
    orders: list[AccountOrderOut]
    bill_ids: list[str]


class BillIssueResult(BaseModel):
    replayed: bool
    action: Literal[
        "issued_original", "issued_difference", "issued_reissue", "replayed"
    ]
    bill: BillOut
    reversal_bill: BillOut | None = None
    account: AccountSummaryOut


class BillDetailOut(BaseModel):
    """凭账单号查到的账单本身 + 同馆同月的原账与全部更正账链。"""

    bill: BillOut
    chain: list[BillOut]
    account: AccountSummaryOut


class LedgerEntryOut(BaseModel):
    bill_id: str
    gallery_id: str
    month: str
    kind: BillKind
    amount_fen: int
    created_at: str


class OrderAllocationOut(BaseModel):
    gallery_id: str
    month: str
    unit_price_fen: int | None
    amount_fen: int | None
    cell_count: int


class OrderLedgerOut(BaseModel):
    """单个核准单在所有馆、所有月的累计入账 vs 更正后实展应摊。"""

    order_id: str
    current_allocation_fen: int | None
    posted_total_fen: int
    consistent: bool
    entries: list[LedgerEntryOut]
    allocations: list[OrderAllocationOut]
