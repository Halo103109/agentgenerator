"""本地模拟的太平洋保单 / 理赔只读后台（FastAPI，自动暴露 /openapi.json）。

业务数据依据 docs/samples/cpic_medical_claim_guide.md：90 天疾病等待期（意外 0 天）、1 万元年度免赔额、
二级及以上公立医院普通部、社保结算 100% / 未结算 60%、线上免原件阈值 3000 元等。

启动：``uvicorn agentgenerator.mock_cpic.app:app --port 8900``
"""
from __future__ import annotations

from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field


class Policy(BaseModel):
    policy_no: str = Field(description="保单号")
    product_name: str
    insured_name: str = Field(description="被保险人（已脱敏）")
    status: Literal["有效", "已失效", "已退保"]
    effective_date: str = Field(description="生效日 YYYY-MM-DD")
    coverage_start: str
    coverage_end: str
    waiting_period_days: int = Field(description="非意外疾病等待期（天）；意外伤害无等待期")
    annual_deductible: float = Field(description="年度免赔额（元）")
    hospital_requirement: str
    payout_ratio_with_social: float = Field(description="已经社保结算的赔付比例")
    payout_ratio_without_social: float = Field(description="未经社保结算的赔付比例")
    paperless_threshold: float = Field(description="线上免原件金额阈值（元）")


class HospitalCheck(BaseModel):
    name: str
    found: bool
    level: str | None = None
    ownership: str | None = None
    department: str = "普通部"
    compliant: bool
    reason: str


class ClaimProgress(BaseModel):
    claim_id: str
    policy_no: str
    status: Literal["受理中", "待补件", "审核中", "已结案", "已拒赔"]
    stage: str
    pending_documents: list[str] = Field(default_factory=list)
    expected_days: str = Field(description="预计时效")
    paid_amount: float | None = None
    updated_at: str


class ErrorBody(BaseModel):
    detail: str


_COMMON = dict(
    hospital_requirement="二级及以上公立医院普通部",
    annual_deductible=10000.0,
    waiting_period_days=90,
    payout_ratio_with_social=1.0,
    payout_ratio_without_social=0.6,
    paperless_threshold=3000.0,
)

POLICIES: dict[str, Policy] = {
    "CPIC-2025-001": Policy(policy_no="CPIC-2025-001", product_name="太平洋百万医疗险（示例）", insured_name="张*",
                            status="有效", effective_date="2025-01-01", coverage_start="2025-01-01",
                            coverage_end="2026-12-31", **_COMMON),
    "CPIC-2026-WAIT": Policy(policy_no="CPIC-2026-WAIT", product_name="太平洋百万医疗险（示例）", insured_name="李*",
                             status="有效", effective_date="2026-10-01", coverage_start="2026-10-01",
                             coverage_end="2027-09-30", **_COMMON),
    "CPIC-2020-EXP": Policy(policy_no="CPIC-2020-EXP", product_name="太平洋住院医疗险（示例）", insured_name="王*",
                            status="已失效", effective_date="2020-03-01", coverage_start="2020-03-01",
                            coverage_end="2021-02-28", **_COMMON),
}

HOSPITALS: dict[str, dict[str, str]] = {
    "北京协和医院": {"level": "三级甲等", "ownership": "公立"},
    "上海瑞金医院": {"level": "三级甲等", "ownership": "公立"},
    "上海交通大学医学院附属瑞金医院": {"level": "三级甲等", "ownership": "公立"},
    "复旦大学附属华山医院": {"level": "三级甲等", "ownership": "公立"},
    "杭州市西溪医院": {"level": "二级甲等", "ownership": "公立"},
    "社区卫生服务站": {"level": "一级", "ownership": "公立"},
    "美好私立诊所": {"level": "未定级", "ownership": "私立"},
}

CLAIMS: dict[str, ClaimProgress] = {
    "CLM-2026-0001": ClaimProgress(claim_id="CLM-2026-0001", policy_no="CPIC-2025-001", status="待补件",
                                   stage="受理与初审", pending_documents=["出院小结", "住院费用汇总明细清单"],
                                   expected_days="补齐材料后 3–5 个工作日", updated_at="2026-11-25T10:00:00+08:00"),
    "CLM-2026-0002": ClaimProgress(claim_id="CLM-2026-0002", policy_no="CPIC-2025-001", status="已结案",
                                   stage="结案打款", expected_days="已完成", paid_amount=15000.0,
                                   updated_at="2026-11-20T16:30:00+08:00"),
}

LEVEL_OK = ("二级", "三级")


def create_app(api_token: str | None = None) -> FastAPI:
    """api_token 不为空时要求 ``Authorization: Bearer <token>``（用于验证鉴权失败分支与凭证注入）。"""
    app = FastAPI(title="CPIC Mock 保单/理赔只读服务", version="0.1.0",
                  description="agentgenerator M1 试点用本地模拟后台（只读）")
    bearer = HTTPBearer(auto_error=False)

    def auth(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
        if api_token and (credentials is None or credentials.credentials != api_token):
            raise HTTPException(status_code=401, detail="未授权：缺少或错误的访问令牌")

    errors = {404: {"model": ErrorBody}, 401: {"model": ErrorBody}}

    @app.get("/policies/{policy_no}", response_model=Policy, operation_id="getPolicy",
             summary="查询保单状态、保险期间、等待期、免赔额与赔付比例", responses=errors, dependencies=[Depends(auth)])
    def get_policy(policy_no: str) -> Policy:
        policy = POLICIES.get(policy_no.strip().upper())
        if policy is None:
            raise HTTPException(status_code=404, detail=f"查无此保单: {policy_no}")
        return policy

    @app.get("/hospitals/check", response_model=HospitalCheck, operation_id="checkHospital",
             summary="校验医院是否为二级及以上公立医院普通部", responses=errors, dependencies=[Depends(auth)])
    def check_hospital(name: str = Query(..., description="医院全称"),
                       department: str = Query("普通部", description="就诊科室类别：普通部 / 特需部 / 国际部")) -> HospitalCheck:
        info = HOSPITALS.get(name.strip())
        if info is None:
            private = any(k in name for k in ("私立", "诊所"))
            return HospitalCheck(name=name, found=False, ownership="私立" if private else None, department=department,
                                 compliant=False, reason="未在定点医院名录中查到，需人工核实医院资质")
        if info["ownership"] != "公立":
            return HospitalCheck(name=name, found=True, department=department, compliant=False,
                                 reason="非公立医院，标准医疗险原则上不予赔付", **info)
        if not info["level"].startswith(LEVEL_OK):
            return HospitalCheck(name=name, found=True, department=department, compliant=False,
                                 reason="医院等级低于二级", **info)
        if department != "普通部":
            return HospitalCheck(name=name, found=True, department=department, compliant=False,
                                 reason=f"{department}不在标准医疗险保障范围（中高端医疗险除外）", **info)
        return HospitalCheck(name=name, found=True, department=department, compliant=True,
                             reason="二级及以上公立医院普通部，符合要求", **info)

    @app.get("/claims/{claim_id}", response_model=ClaimProgress, operation_id="getClaim",
             summary="查询理赔案件进度、当前阶段、待补件清单与预计时效", responses=errors, dependencies=[Depends(auth)])
    def get_claim(claim_id: str) -> ClaimProgress:
        claim = CLAIMS.get(claim_id.strip().upper())
        if claim is None:
            raise HTTPException(status_code=404, detail=f"查无此理赔案件: {claim_id}")
        return claim

    return app


app = create_app()
