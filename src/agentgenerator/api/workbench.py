"""M2 装配工作台 REST API（只做 HTTP 映射，业务规则在 :mod:`agentgenerator.workbench.service`）。

- 会话：``POST/GET /api/sessions``、``GET/DELETE /api/sessions/{sid}``（含一键载入内置样例 ``sample``）
- 补丁：``POST /api/sessions/{sid}/patches``（``base_revision`` 乐观锁，``dry_run`` 预览影响）、
  ``GET /api/sessions/{sid}/nodes/{nid}/type-preview``（切换类型影响预览）
- 预填：``POST /api/sessions/{sid}/prefill``、``POST /api/sessions/{sid}/prefill/apply``
- 对话：``POST /api/sessions/{sid}/chat``
- 试调：``POST /api/sessions/{sid}/nodes/{nid}/test-call``、``GET /api/sessions/{sid}/verifications``
- 待办：``GET/POST /api/sessions/{sid}/tickets``、``PATCH /api/sessions/{sid}/tickets/{tid}``
- 凭证：``GET /api/secrets``（只返回引用名与已配置标记）、``PUT/DELETE /api/secrets/{secret_ref}``
- 编译：``POST /api/sessions/{sid}/compile``（无阻断缺口才发布；试跑复用 ``/api/bots/{bot}/runs`` 与 ``/resume``）
- Diff：``GET /api/sessions/{sid}/diff?against=baseline|compiled``
"""
from __future__ import annotations

import re
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from agentgenerator.persistence.secrets import SECRET_REF_PATTERN
from agentgenerator.samples import SAMPLES
from agentgenerator.workbench import ServiceError, WorkbenchService

__all__ = ["register_workbench_routes"]

_ID = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


class CreateSessionRequest(BaseModel):
    workflow_id: str | None = None
    workflow: dict[str, Any] | None = Field(default=None, description="上游原生 JSON（直接导入并建会话）")
    sample: str | None = Field(default=None, description="内置样例：cpic（太平洋理赔试点）/ water（值班水情）")
    title: str | None = Field(default=None, max_length=200)
    history_assembly: dict[str, Any] | None = Field(default=None, description="历史装配单（AI 预填的高把握来源）")
    openapi_url: str | None = Field(default=None, max_length=2000)


class PatchRequest(BaseModel):
    base_revision: int = Field(description="提交所基于的会话版本号（乐观锁）")
    ops: list[dict[str, Any]] = Field(description="类型化补丁 PatchOp 列表")
    dry_run: bool = Field(default=False, description="只预览影响（Diff / 新缺口 / 类型切换影响），不落盘")
    source: Literal["user", "chat_ai"] = "user"


class LayoutUpdateRequest(BaseModel):
    positions: dict[str, dict[str, float]] | None = Field(default=None, description="拖拽后的节点坐标 {node_id: {x, y}}")
    reset: bool = Field(default=False, description="true 时清空拖拽偏移、恢复上游原始排版")
    include_session: bool = Field(default=True, description="false 时只返回轻量排版结果，避免拖拽落盘重算整份视图")


class PrefillRequest(BaseModel):
    openapi_url: str | None = Field(default=None, max_length=2000)
    capability_id: str | None = Field(default=None, max_length=64)
    use_llm: bool = True
    apply_high_confidence: bool = False
    base_revision: int | None = None


class PrefillApplyRequest(BaseModel):
    base_revision: int
    proposal_ids: list[str] = Field(default_factory=list)
    dismiss_ids: list[str] = Field(default_factory=list)
    min_confidence: Literal["high"] | None = Field(default=None, description="high：一键确认全部高把握且无冲突的建议")


class ChatRequest(BaseModel):
    message: str = Field(max_length=8000)
    base_revision: int | None = None
    node_id: str | None = Field(default=None, description="当前在画布上选中的节点（“它 / 这个节点”）")
    mode: Literal["apply", "preview"] = "apply"


class TestCallRequest(BaseModel):
    params: dict[str, Any] | None = Field(default=None, description="按接口参数名给出的测试参数")
    inputs: dict[str, Any] | None = Field(default=None, description="按 State 字段名给出的输入（走参数映射求值）")
    mock_response: dict[str, Any] | None = Field(default=None, description="契约 Mock 验证：{status_code, body}")


class TicketCreateRequest(BaseModel):
    gap_id: str | None = None
    node_id: str | None = None
    title: str | None = Field(default=None, max_length=300)
    assignee: str | None = Field(default=None, max_length=100)
    note: str = Field(default="", max_length=4000)


class TicketUpdateRequest(BaseModel):
    status: Literal["open", "in_progress", "resolved"] | None = None
    assignee: str | None = Field(default=None, max_length=100)
    resolution_note: str | None = Field(default=None, max_length=4000)


class SecretPutRequest(BaseModel):
    value: str = Field(min_length=1, max_length=8192, description="凭证明文（只写入本地受控文件，任何接口都不会回传）")
    origins: list[str] | None = Field(default=None, description="允许携带该凭证的服务地址；不填则按使用它的能力推导")
    session_id: str | None = None


class CompileSessionRequest(BaseModel):
    force: bool = False
    message: str = Field(default="", max_length=500)
    base_revision: int | None = None


def register_workbench_routes(app: FastAPI, svc: WorkbenchService, *, publish: Callable[..., dict[str, Any]]) -> None:
    def call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    def check_id(value: str, what: str) -> str:
        if not _ID.match(value or ""):
            raise HTTPException(status_code=422, detail=f"{what} 不合法：{value!r}")
        return value

    @app.get("/api/samples")
    def samples() -> list[dict[str, Any]]:
        return [s.to_dict() for s in SAMPLES.values()]

    @app.get("/api/workflows")
    def workflows() -> list[dict[str, Any]]:
        return svc.workflows.list()

    # ---- 会话 -------------------------------------------------------------
    @app.post("/api/sessions")
    def create_session(req: CreateSessionRequest) -> dict[str, Any]:
        return call(svc.create_session, workflow_id=req.workflow_id, workflow=req.workflow, sample=req.sample,
                    title=req.title, history_assembly=req.history_assembly, openapi_url=req.openapi_url)

    @app.get("/api/sessions")
    def list_sessions() -> list[dict[str, Any]]:
        return svc.list_sessions()

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: str) -> dict[str, Any]:
        return call(svc.get_session, check_id(session_id, "session_id"))

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: str) -> dict[str, Any]:
        call(svc.delete_session, check_id(session_id, "session_id"))
        return {"deleted": session_id}

    # ---- 补丁与画布排版 ---------------------------------------------------
    @app.patch("/api/sessions/{session_id}/layout")
    def save_layout(session_id: str, req: LayoutUpdateRequest) -> dict[str, Any]:
        return call(svc.save_layout, check_id(session_id, "session_id"), positions=req.positions, reset=req.reset,
                    include_session=req.include_session)

    @app.post("/api/sessions/{session_id}/patches")
    def patch(session_id: str, req: PatchRequest) -> dict[str, Any]:
        return call(svc.patch, check_id(session_id, "session_id"), base_revision=req.base_revision, ops=req.ops,
                    dry_run=req.dry_run, source=req.source)

    @app.get("/api/sessions/{session_id}/nodes/{node_id}/type-preview")
    def type_preview(session_id: str, node_id: str, to: str = Query(...)) -> dict[str, Any]:
        return call(svc.type_preview, check_id(session_id, "session_id"), check_id(node_id, "node_id"), to)

    # ---- 预填 -------------------------------------------------------------
    @app.post("/api/sessions/{session_id}/prefill")
    def prefill(session_id: str, req: PrefillRequest) -> dict[str, Any]:
        return call(svc.prefill, check_id(session_id, "session_id"), openapi_url=req.openapi_url,
                    capability_id=req.capability_id, use_llm=req.use_llm,
                    apply_high_confidence=req.apply_high_confidence, base_revision=req.base_revision)

    @app.post("/api/sessions/{session_id}/prefill/apply")
    def prefill_apply(session_id: str, req: PrefillApplyRequest) -> dict[str, Any]:
        return call(svc.apply_prefill, check_id(session_id, "session_id"), base_revision=req.base_revision,
                    proposal_ids=req.proposal_ids, dismiss_ids=req.dismiss_ids, min_confidence=req.min_confidence)

    # ---- 建造对话 ---------------------------------------------------------
    @app.post("/api/sessions/{session_id}/chat")
    def chat(session_id: str, req: ChatRequest) -> dict[str, Any]:
        return call(svc.chat, check_id(session_id, "session_id"), req.message, base_revision=req.base_revision,
                    node_id=req.node_id, mode=req.mode)

    # ---- 真实试调 ---------------------------------------------------------
    @app.post("/api/sessions/{session_id}/nodes/{node_id}/test-call")
    def test_call(session_id: str, node_id: str, req: TestCallRequest) -> dict[str, Any]:
        return call(svc.test_call, check_id(session_id, "session_id"), check_id(node_id, "node_id"),
                    params=req.params, inputs=req.inputs, mock_response=req.mock_response)

    @app.get("/api/sessions/{session_id}/verifications")
    def verifications(session_id: str, node_id: str | None = None) -> list[dict[str, Any]]:
        call(svc._session, check_id(session_id, "session_id"))
        return [v.model_dump() for v in svc.verifications.list(session_id, node_id)]

    # ---- 开发待办 ---------------------------------------------------------
    @app.get("/api/sessions/{session_id}/tickets")
    def list_tickets(session_id: str) -> list[dict[str, Any]]:
        return call(svc.list_tickets, check_id(session_id, "session_id"))

    @app.post("/api/sessions/{session_id}/tickets")
    def create_ticket(session_id: str, req: TicketCreateRequest) -> dict[str, Any]:
        return call(svc.create_ticket, check_id(session_id, "session_id"), gap_id=req.gap_id, node_id=req.node_id,
                    title=req.title, assignee=req.assignee, note=req.note)

    @app.patch("/api/sessions/{session_id}/tickets/{ticket_id}")
    def update_ticket(session_id: str, ticket_id: str, req: TicketUpdateRequest) -> dict[str, Any]:
        return call(svc.update_ticket, check_id(session_id, "session_id"), check_id(ticket_id, "ticket_id"),
                    status=req.status, assignee=req.assignee, resolution_note=req.resolution_note)

    # ---- 托管凭证（绝不回传明文）-------------------------------------------
    @app.get("/api/secrets")
    def list_secrets(session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id:
            check_id(session_id, "session_id")
        return call(svc.list_secrets, session_id)

    @app.put("/api/secrets/{secret_ref}")
    def put_secret(secret_ref: str, req: SecretPutRequest) -> dict[str, Any]:
        if not re.match(SECRET_REF_PATTERN, secret_ref):
            raise HTTPException(status_code=422, detail=f"secret_ref 必须是环境变量风格的名字：{secret_ref!r}")
        if req.session_id:
            check_id(req.session_id, "session_id")
        return call(svc.put_secret, secret_ref, req.value, origins=req.origins, session_id=req.session_id)

    @app.delete("/api/secrets/{secret_ref}")
    def delete_secret(secret_ref: str) -> dict[str, Any]:
        if not re.match(SECRET_REF_PATTERN, secret_ref):
            raise HTTPException(status_code=422, detail="secret_ref 不合法")
        call(svc.delete_secret, secret_ref)
        return {"deleted": secret_ref}

    # ---- 编译 / Diff ------------------------------------------------------
    @app.post("/api/sessions/{session_id}/compile")
    def compile_session(session_id: str, req: CompileSessionRequest) -> dict[str, Any]:
        return call(svc.compile, check_id(session_id, "session_id"), publish=publish, force=req.force,
                    message=req.message, base_revision=req.base_revision)

    @app.get("/api/sessions/{session_id}/diff")
    def diff(session_id: str, against: Literal["baseline", "compiled"] = "baseline") -> dict[str, Any]:
        return call(svc.diff, check_id(session_id, "session_id"), against)
