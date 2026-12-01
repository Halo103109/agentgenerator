"""M2 装配工作台的领域模型：会话、逐字段出处、缺口、开发待办、试调验证记录、AI 预填建议。

这些模型由持久化层（SQLite）存取，由缺口引擎 / 补丁引擎 / Builder Agent 共用。
凭证明文永远不出现在这些模型里（只有 ``secret_ref``）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .spec import AgentSpec

Confidence = Literal["high", "medium", "low"]
FieldStatus = Literal["unconfirmed", "confirmed"]
GapSeverity = Literal["blocking", "warning"]
OwnerRole = Literal["business", "dev"]
TicketStatus = Literal["open", "in_progress", "resolved"]
VerificationStatus = Literal["verified", "mock_verified", "failed", "invalidated"]
ProposalStatus = Literal["pending", "applied", "dismissed"]

CONFIDENCE_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}

_LEGACY_FIELD_STATUS: dict[str, FieldStatus] = {
    "imported": "unconfirmed",
    "auto_draft": "unconfirmed",
    "ai_prefilled": "unconfirmed",
    "user_confirmed": "confirmed",
    "chat_applied": "confirmed",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 逐字段出处 / 置信度
# ---------------------------------------------------------------------------
class FieldMeta(BaseModel):
    """Spec 中某个字段（如 ``nodes.n_cpic_s4.api.timeout_s``）的来源与确认状态。"""

    provenance: str                       # 出处：upstream / openapi / history_assembly / llm / user / chat ...
    confidence: Confidence | None = None
    status: FieldStatus = "unconfirmed"
    detail: str = ""                      # 人话说明（如“上游属性「接口名称」= getPolicy”）
    updated_at: str = Field(default_factory=utcnow)
    revision: int = 0

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_legacy_status(cls, value: Any) -> Any:
        if isinstance(value, str) and value in _LEGACY_FIELD_STATUS:
            return _LEGACY_FIELD_STATUS[value]
        return value


# ---------------------------------------------------------------------------
# 对话消息
# ---------------------------------------------------------------------------
class ChatMessage(BaseModel):
    id: str
    role: Literal["user", "assistant", "system"]
    content: str
    created_at: str = Field(default_factory=utcnow)
    revision: int | None = None               # 该消息对应（应用补丁后）的会话版本
    patch_labels: list[str] = Field(default_factory=list)     # 已应用补丁的人话标签
    proposed_ops: list[dict[str, Any]] = Field(default_factory=list)  # 待确认的补丁（未应用）
    proposed_labels: list[str] = Field(default_factory=list)
    ticket_ids: list[str] = Field(default_factory=list)
    intent: str | None = None


# ---------------------------------------------------------------------------
# 缺口
# ---------------------------------------------------------------------------
class Gap(BaseModel):
    gap_id: str                               # 稳定 ID：``<code>:<目标>``
    code: str
    severity: GapSeverity
    owner_role: OwnerRole
    title: str
    message: str                              # 通俗中文说明
    suggested_action: str = ""
    node_id: str | None = None
    edge_id: str | None = None
    field: str | None = None
    ticket_id: str | None = None
    ticket_status: TicketStatus | None = None


class GapReport(BaseModel):
    gaps: list[Gap]
    blocking: int = 0
    warning: int = 0
    business: int = 0
    dev: int = 0

    @property
    def has_blocking(self) -> bool:
        return self.blocking > 0


# ---------------------------------------------------------------------------
# 开发待办 / 试调验证
# ---------------------------------------------------------------------------
class DevTicket(BaseModel):
    ticket_id: str
    session_id: str
    gap_id: str | None = None
    node_id: str | None = None
    title: str
    context: dict[str, Any] = Field(default_factory=dict)
    status: TicketStatus = "open"
    assignee: str | None = None
    resolution_note: str = ""
    verified: bool = False
    spec_revision: int = 0                    # 生成待办时绑定的会话（图纸）版本
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)


class VerificationRecord(BaseModel):
    verification_id: str
    session_id: str
    node_id: str
    capability_id: str
    operation_id: str
    contract_hash: str
    mapping_hash: str
    status: VerificationStatus
    outcome: str | None = None                # success / not_found / auth_error / client_error / error
    status_code: int | None = None
    elapsed_ms: float = 0.0
    request_summary: dict[str, Any] = Field(default_factory=dict)   # 已脱敏
    response_summary: dict[str, Any] = Field(default_factory=dict)  # 已脱敏、已截断
    note: str = ""
    created_at: str = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# AI 预填建议
# ---------------------------------------------------------------------------
class PrefillProposal(BaseModel):
    proposal_id: str
    slot: str                                 # 目标槽位，如 ``nodes.n_cpic_s4.api.binding``
    title: str                                # 人话标题：“绑定接口 cpic_core.getPolicy”
    summary: str = ""                         # 预填值的人话摘要
    node_id: str | None = None
    edge_id: str | None = None
    ops: list[dict[str, Any]] = Field(default_factory=list)  # 类型化补丁（PatchOp 的 JSON）
    confidence: Confidence
    provenance: list[str] = Field(default_factory=list)      # 出处：history_assembly / openapi / upstream / edge_label / llm
    reason: str = ""
    conflict: bool = False
    alternatives: list[dict[str, Any]] = Field(default_factory=list)
    status: ProposalStatus = "pending"


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
class OpenAPISource(BaseModel):
    capability_id: str
    url: str
    raw: dict[str, Any]
    loaded_at: str = Field(default_factory=utcnow)


class CompiledInfo(BaseModel):
    bot_name: str
    spec_revision: int                        # SpecStore 版本号
    spec_hash: str
    session_revision: int
    compiled_at: str = Field(default_factory=utcnow)


class WorkbenchSession(BaseModel):
    session_id: str
    workflow_id: str
    title: str = ""
    sample: str | None = None
    spec: AgentSpec
    revision: int = 0
    row_version: int = 0                      # 数据库行级乐观锁（非 Spec 保存也单调递增，防并发静默互盖）
    baseline_spec: AgentSpec                  # 原始导入基线（用于 Diff）
    messages: list[ChatMessage] = Field(default_factory=list)
    field_meta: dict[str, FieldMeta] = Field(default_factory=dict)
    history_assembly: dict[str, Any] | None = None   # 历史装配单（AI 预填的高把握来源之一）
    openapi_url: str | None = None
    openapi: dict[str, OpenAPISource] = Field(default_factory=dict)
    prefill: list[PrefillProposal] = Field(default_factory=list)
    layout_overrides: dict[str, dict[str, float]] = Field(default_factory=dict)  # 画布拖拽坐标覆盖（独立于 Spec revision）
    compiled: CompiledInfo | None = None
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)
