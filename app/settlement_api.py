"""月度结算 API：实展登记、共摊出账、差额单 / 冲账重开、账单与核准单台账。

端点
====
PUT    /settlements/reports                         按馆+月+原单整份登记/替换实展
GET    /settlements/reports                         实展登记列表（可按馆/月/单过滤）
DELETE /settlements/reports                         撤回一份实展登记
POST   /settlements/bills                           首结 / 更正出账（幂等）
GET    /settlements/bills                           账单列表（可按馆/月/核准单过滤）
GET    /settlements/bills/{bill_id}                凭账单号查原账与更正账链
GET    /settlements/accounts/{gallery_id}/{month}   馆月账：目标应摊 vs 已入账
GET    /settlements/orders/{order_id}/ledger        核准单累计入账 vs 更正后实展
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from .database import NotFoundError, Repository
from .models import (
    AccountSummaryOut,
    BillDetailOut,
    BillIssueRequest,
    BillIssueResult,
    BillOut,
    OrderLedgerOut,
    ReportDeleteOut,
    ReportOut,
    ReportRef,
    ReportUpsert,
)

router = APIRouter(prefix="/settlements", tags=["月度结算"])

_REPORT_SCOPE_RESPONSES = {
    404: {"description": "原核准单不存在"},
    409: {"description": "超出原单参展馆 / 入选图 / 展期 / 月份范围"},
    422: {"description": "请求体或日期段格式不合法"},
}


def get_repo(request: Request) -> Repository:
    return request.app.state.repo


def _bill_out(record: dict[str, Any]) -> BillOut:
    return BillOut.model_validate(record)


def _report_out(record: dict[str, Any]) -> ReportOut:
    return ReportOut.model_validate(record)


# ---------------------------------------------------------------------------
# 实展登记
# ---------------------------------------------------------------------------

@router.put(
    "/reports",
    response_model=ReportOut,
    summary="登记（或整份替换）某馆某月某原单的实展图号与日期段（PUT）",
    responses=_REPORT_SCOPE_RESPONSES,
)
@router.post(
    "/reports",
    response_model=ReportOut,
    summary="登记（或整份替换）某馆某月某原单的实展图号与日期段（POST，与 PUT 等价）",
    responses=_REPORT_SCOPE_RESPONSES,
)
def upsert_report(payload: ReportUpsert, request: Request) -> ReportOut:
    """馆员按「馆 + 月 + 原单」登记该月实展（PUT / POST 等价）。

    * 馆必须是原单的参展馆；图号必须是原单的入选图；日期段必须落在原单
      展期 ``[opening_date, closing_date]`` 与登记月份内。
    * 同馆、同单、同月重复提交时，**整份替换**为本次 ``items``。
    * ``items=[]`` 等价于把该单本月实展清空（要彻底删除登记用
      ``DELETE /settlements/reports`` 或 ``POST /settlements/reports/withdraw``）。
    """
    repo = get_repo(request)
    record = repo.upsert_exhibition_report(
        gallery_id=payload.gallery_id,
        month=payload.month,
        order_id=payload.order_id,
        items=[item.model_dump(mode="json") for item in payload.items],
    )
    return _report_out(record)


@router.get(
    "/reports",
    response_model=list[ReportOut],
    summary="查询实展登记（可按馆、月、原单过滤）",
)
def list_reports(
    request: Request,
    gallery_id: str | None = Query(None, description="分馆 ID"),
    month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    order_id: str | None = Query(None, description="原核准单号"),
) -> list[ReportOut]:
    repo = get_repo(request)
    records = repo.list_reports(
        gallery_id=gallery_id, month=month, order_id=order_id
    )
    return [_report_out(record) for record in records]


@router.delete(
    "/reports",
    response_model=ReportDeleteOut,
    summary="撤回（删除）一份馆月原单实展登记",
    responses={404: {"description": "登记不存在"}},
)
def delete_report(
    request: Request,
    gallery_id: str = Query(..., min_length=1),
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    order_id: str = Query(..., min_length=1),
) -> ReportDeleteOut:
    """撤回后重算出账：共摊格与各单金额会随剩余实展重新分配。"""
    repo = get_repo(request)
    deleted = repo.delete_exhibition_report(
        gallery_id=gallery_id, month=month, order_id=order_id
    )
    if not deleted:
        raise NotFoundError(
            f"实展登记不存在：{gallery_id} / {month} / {order_id}"
        )
    return ReportDeleteOut(
        gallery_id=gallery_id, month=month, order_id=order_id, deleted=True
    )


@router.post(
    "/reports/withdraw",
    response_model=ReportDeleteOut,
    summary="撤回（删除）一份馆月原单实展登记（POST 动作式）",
    responses={404: {"description": "登记不存在"}},
)
def withdraw_report(payload: ReportRef, request: Request) -> ReportDeleteOut:
    """与 ``DELETE /settlements/reports`` 等价的动作式撤回，便于表单 / 脚本调用。

    撤回后重算出账：共摊格与各单金额会随剩余实展重新分配。
    """
    repo = get_repo(request)
    deleted = repo.delete_exhibition_report(
        gallery_id=payload.gallery_id,
        month=payload.month,
        order_id=payload.order_id,
    )
    if not deleted:
        raise NotFoundError(
            f"实展登记不存在：{payload.gallery_id} / {payload.month} / {payload.order_id}"
        )
    return ReportDeleteOut(
        gallery_id=payload.gallery_id,
        month=payload.month,
        order_id=payload.order_id,
        deleted=True,
    )


# ---------------------------------------------------------------------------
# 出账与账单查询
# ---------------------------------------------------------------------------

@router.post(
    "/bills",
    response_model=BillIssueResult,
    status_code=201,
    summary="首结 / 按最新实展出账（差额单或冲账重开，重复出账幂等）",
    responses={
        409: {"description": "首结未填单价 / 单价与锁定价不一致 / 业务冲突"},
        422: {"description": "请求体不合法"},
    },
)
def issue_bill(payload: BillIssueRequest, request: Request) -> BillIssueResult:
    """按当前全部实展登记重算 ``(馆, 月)`` 共摊并出账。

    分摊：同一 ``(馆, 图, 日)`` 只收一份单价，按当天实展该图的不同单号
    均分，余数按单号升序每单补一分。

    * 首次出账（首结）必须带 ``unit_price_fen``（整数分/图/天），随即锁定；
    * 实展状态未变时重复调用，返回上一次账单（``replayed=true``），不新增账；
    * 实展有补报 / 撤回后：``mode=difference`` 开带符号差额单；
      ``mode=reissue`` 在同一事务内开红冲单冲掉本月已结余额并全额重开。
    """
    repo = get_repo(request)
    result = repo.issue_monthly_bill(
        gallery_id=payload.gallery_id,
        month=payload.month,
        unit_price_fen=payload.unit_price_fen,
        mode=payload.mode,
        note=payload.note,
    )
    return BillIssueResult(
        replayed=result["replayed"],
        action=result["action"],
        bill=_bill_out(result["bill"]),
        reversal_bill=(
            _bill_out(result["reversal_bill"])
            if result["reversal_bill"] is not None
            else None
        ),
        account=AccountSummaryOut.model_validate(result["account"]),
    )


@router.get(
    "/bills",
    response_model=list[BillOut],
    summary="账单列表（可按馆、月或核准单号过滤）",
)
def list_bills(
    request: Request,
    gallery_id: str | None = Query(None),
    month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    order_id: str | None = Query(None, description="只看含该核准单行的账单"),
) -> list[BillOut]:
    repo = get_repo(request)
    records = repo.list_bills(
        gallery_id=gallery_id, month=month, order_id=order_id
    )
    return [_bill_out(record) for record in records]


@router.get(
    "/bills/{bill_id}",
    response_model=BillDetailOut,
    summary="凭账单号查本账、原账与全部更正账（账链）及馆月对账",
    responses={404: {"description": "账单号不存在"}},
)
def get_bill(bill_id: str, request: Request) -> BillDetailOut:
    repo = get_repo(request)
    bill = repo.get_bill(bill_id)
    if bill is None:
        raise NotFoundError(f"账单 {bill_id} 不存在")
    chain = repo.list_account_bills(bill["gallery_id"], bill["month"])
    account = repo.account_summary(bill["gallery_id"], bill["month"])
    return BillDetailOut(
        bill=_bill_out(bill),
        chain=[_bill_out(item) for item in chain],
        account=AccountSummaryOut.model_validate(account),
    )


@router.get(
    "/accounts/{gallery_id}/{month}",
    response_model=AccountSummaryOut,
    summary="馆月结算账：锁定单价、重算应摊与累计入账、一致性",
)
def get_account(gallery_id: str, month: str, request: Request) -> AccountSummaryOut:
    repo = get_repo(request)
    return AccountSummaryOut.model_validate(
        repo.account_summary(gallery_id, month)
    )


@router.get(
    "/orders/{order_id}/ledger",
    response_model=OrderLedgerOut,
    summary="核准单台账：跨馆跨月累计入账须等于更正后实展应摊",
    responses={404: {"description": "核准单不存在"}},
)
def get_order_ledger(order_id: str, request: Request) -> OrderLedgerOut:
    repo = get_repo(request)
    if repo.get_approval(order_id) is None:
        raise NotFoundError(f"核准单 {order_id} 不存在")
    return OrderLedgerOut.model_validate(repo.order_ledger(order_id))
