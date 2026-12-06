"""FastAPI 展期核准接口。

端点
====
POST   /licenses              登记一张照片在一个馆的许可
GET    /licenses              查看许可（含已作废）
POST   /licenses/{id}/void   作废误录许可
POST   /approvals             提交展期核准申请并自动排期
GET    /approvals             列出全部核准单
GET    /approvals/{order_id}  凭原单号查原排期与当前状态
GET    /health                健康检查

月度结算端点见 app/settlement_api.py（前缀 /settlements）。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import (
    NoScheduleError,
    NotFoundError,
    Repository,
    SettlementError,
)
from .models import (
    ApprovalCreate,
    ApprovalResponse,
    ApprovalStatusResponse,
    GapIssue,
    LicenseCreate,
    LicenseOut,
    SlotChoiceOut,
    VoidedLicenseOut,
)
from .settlement_api import router as settlement_router
from .scheduling import SlotChoice, find_gaps_for_plan, find_schedule


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.repo = Repository(os.environ.get("APP_DB_PATH"))
    yield


app = FastAPI(
    title="多馆巡展图录展期核准与月度结算接口",
    description=(
        "几家分馆共用同一版线上图录连续展出。登记照片许可（首尾都算），"
        "提交参展馆、版位首选/备图与展期要求后自动择优排期，"
        "许可作废后可凭原单号复核原单是否仍然有效。\n\n"
        "月度结算：馆员按馆、月、原单登记实展图号与日期段；同馆同图同日"
        "只收一笔，按当天实展该图的不同单号均摊（余数按单号升序各补一分）；"
        "首结锁定整数分/图/天单价，补报或撤回后重算，可开差额单或冲账重开；"
        "凭账单号可查原账与更正账，各核准单累计入账与更正后实展一致。"
    ),
    version="1.1.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": "许可管理", "description": "照片在各馆的许可登记、列表与作废"},
        {"name": "展期核准", "description": "提交核准申请、自动择优排期、凭单号复核"},
        {
            "name": "月度结算",
            "description": (
                "实展登记（馆+月+原单，整份替换）、共摊出账、差额单 / "
                "冲账重开、账单链与核准单累计台账"
            ),
        },
        {"name": "系统", "description": "健康检查"},
    ],
)

app.include_router(settlement_router)


def get_repo(request: Request) -> Repository:
    return request.app.state.repo


# ---------------------------------------------------------------------------
# 统一错误处理
# ---------------------------------------------------------------------------

@app.exception_handler(NoScheduleError)
async def no_schedule_handler(_: Request, exc: NoScheduleError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc), "code": "NO_AVAILABLE_SCHEDULE"},
    )


@app.exception_handler(NotFoundError)
async def not_found_handler(_: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"detail": str(exc), "code": "NOT_FOUND"},
    )


@app.exception_handler(SettlementError)
async def settlement_error_handler(
    _: Request, exc: SettlementError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": str(exc), "code": exc.code},
    )


# ---------------------------------------------------------------------------
# 许可管理
# ---------------------------------------------------------------------------

@app.post("/licenses", response_model=LicenseOut, status_code=201, tags=["许可管理"])
def register_license(payload: LicenseCreate, request: Request) -> LicenseOut:
    """登记一张照片在一个馆的一段许可日期（闭区间，首尾都算）。"""
    record = get_repo(request).create_license(
        gallery_id=payload.gallery_id,
        image_id=payload.image_id,
        start=payload.start_date,
        end=payload.end_date,
    )
    return LicenseOut.model_validate(record)


@app.get("/licenses", response_model=list[LicenseOut], tags=["许可管理"])
def list_licenses(request: Request, include_voided: bool = True) -> list[LicenseOut]:
    records = get_repo(request).list_licenses(include_voided=include_voided)
    return [LicenseOut.model_validate(r) for r in records]


@app.post(
    "/licenses/{license_id}/void",
    response_model=VoidedLicenseOut,
    tags=["许可管理"],
)
def void_license(license_id: int, request: Request) -> VoidedLicenseOut:
    """作废误录许可。返回受影响（需要复核）的核准单号。"""
    result = get_repo(request).void_license(license_id)
    return VoidedLicenseOut(**result)


# ---------------------------------------------------------------------------
# 展期核准
# ---------------------------------------------------------------------------

def _serialize_choices(choices) -> list[dict[str, Any]]:
    return [
        {
            "slot_id": choice.slot_id,
            "image_id": choice.image_id,
            "used_backup": choice.used_backup,
        }
        for choice in choices
    ]


@app.post(
    "/approvals",
    response_model=ApprovalResponse,
    status_code=201,
    tags=["展期核准"],
    responses={409: {"description": "无可用展期"}},
)
def create_approval(payload: ApprovalCreate, request: Request) -> ApprovalResponse:
    """提交参展馆 / 版位选图 / 展期要求，按入账时有效的许可择优排期。

    排序规则：先取换图版位最少的方案，再取最早开幕日；排不开返回 409。
    """
    repo = get_repo(request)
    # 核准按“入账时有效的许可”办理：先取快照，整个排期与落库基于同一批数据。
    active_licenses = repo.active_licenses()
    snapshot = [
        lic.model_dump(mode="json") for lic in active_licenses
    ]

    slots = [
        (s.slot_id, s.preferred_image_id, s.backup_image_id) for s in payload.slots
    ]
    result = find_schedule(
        gallery_ids=payload.gallery_ids,
        slots=slots,
        duration_days=payload.duration_days,
        licenses=active_licenses,
        opening_range_start=payload.opening_range_start,
        opening_range_end=payload.opening_range_end,
    )
    if not result.feasible or result.plan is None:
        raise NoScheduleError(result.reason or "无可用展期")

    plan = result.plan
    plan_payload = {
        "opening_date": plan.opening_date.isoformat(),
        "closing_date": plan.closing_date.isoformat(),
        "duration_days": plan.duration_days,
        "swap_count": plan.swap_count,
        "choices": _serialize_choices(plan.choices),
    }
    record = repo.create_approval(
        request_payload=payload.model_dump(mode="json"),
        plan=plan_payload,
        license_snapshot=snapshot,
        swap_count=plan.swap_count,
    )

    return ApprovalResponse(
        order_id=record["order_id"],
        status=record["status"],
        opening_date=plan.opening_date,
        closing_date=plan.closing_date,
        duration_days=plan.duration_days,
        swap_count=plan.swap_count,
        galleries=list(payload.gallery_ids),
        choices=[SlotChoiceOut(**c) for c in plan_payload["choices"]],
        scheduled_at=record["scheduled_at"],
    )


@app.get("/approvals", response_model=list[ApprovalStatusResponse], tags=["展期核准"])
def list_approvals(request: Request) -> list[ApprovalStatusResponse]:
    repo = get_repo(request)
    return [_build_status(repo, order) for order in repo.list_approvals()]


@app.get(
    "/approvals/{order_id}",
    response_model=ApprovalStatusResponse,
    tags=["展期核准"],
    responses={404: {"description": "单号不存在"}},
)
def get_approval(order_id: str, request: Request) -> ApprovalStatusResponse:
    """凭原单号查原排期，并按当前许可复核状态。

    覆盖齐全时原单有效（status=valid）；缺许可则列出馆、图和缺失日期
    （status=invalid）。
    """
    repo = get_repo(request)
    record = repo.get_approval(order_id)
    if record is None:
        raise NotFoundError(f"核准单 {order_id} 不存在")
    return _build_status(repo, record)


def _build_status(repo: Repository, record: dict[str, Any]) -> ApprovalStatusResponse:
    plan = record["plan"]
    choices = [
        SlotChoice(
            slot_id=c["slot_id"],
            image_id=c["image_id"],
            used_backup=c["used_backup"],
        )
        for c in plan["choices"]
    ]
    opening = date.fromisoformat(plan["opening_date"])
    closing = date.fromisoformat(plan["closing_date"])

    # 始终基于“当前有效许可”复核；许可快照只用于留痕。
    issues_raw = find_gaps_for_plan(
        gallery_ids=record["request"]["gallery_ids"],
        choices=choices,
        opening_date=opening,
        closing_date=closing,
        licenses=repo.active_licenses(),
    )
    issues = [
        GapIssue(
            gallery_id=item["gallery_id"],
            slot_id=item["slot_id"],
            image_id=item["image_id"],
            missing_dates=[date.fromisoformat(d) for d in item["missing_dates"]],
        )
        for item in issues_raw
    ]
    current_status = "valid" if not issues else "invalid"
    if current_status != record["status"]:
        checked_at = repo.update_approval_status(
            order_id=record["order_id"], status=current_status
        )
    else:
        checked_at = record["last_checked_at"]

    return ApprovalStatusResponse(
        order_id=record["order_id"],
        status=current_status,
        opening_date=opening,
        closing_date=closing,
        duration_days=plan["duration_days"],
        swap_count=plan["swap_count"],
        galleries=list(record["request"]["gallery_ids"]),
        choices=[
            SlotChoiceOut(
                slot_id=c.slot_id, image_id=c.image_id, used_backup=c.used_backup
            )
            for c in choices
        ],
        scheduled_at=record["scheduled_at"],
        last_checked_at=checked_at,
        issues=issues,
    )


@app.get("/health", tags=["系统"])
def health() -> dict[str, str]:
    return {"status": "ok"}
