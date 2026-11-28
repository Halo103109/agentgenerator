"""上游原生流程图 JSON 的数据模型（宽进）与 Workflow IR（中间表示）。

三个维度严格分开：
- ``business_type``：上游 ``type``（业务概念，如“保单”“业务操作”）
- ``structural_role``：上游 ``properties.kind`` / ``properties.role``（图中的结构角色）
- ``execution``：我们的四类执行方式（rule / api / agent / human），导入时只给“初判建议”
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .diagnostics import Diagnostic

IR_VERSION = "1.0"


# ---------------------------------------------------------------------------
# 上游原生 JSON（宽进：未知字段全部保留）
# ---------------------------------------------------------------------------
def _num_to_str(value: Any) -> Any:
    """上游偶尔用数字作 ID / 端口：统一转成字符串（bool 不算数字）。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return value


class RawEndpoint(BaseModel):
    model_config = ConfigDict(extra="allow")
    cell: str
    port: str | None = None

    @field_validator("cell", "port", mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        return _num_to_str(value)


class RawEdge(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str | None = None
    source: RawEndpoint | str
    target: RawEndpoint | str
    label: str | None = None

    @field_validator("id", "source", "target", mode="before")
    @classmethod
    def _endpoint(cls, value: Any) -> Any:
        return _num_to_str(value)

    def source_cell(self) -> str:
        return self.source if isinstance(self.source, str) else self.source.cell

    def target_cell(self) -> str:
        return self.target if isinstance(self.target, str) else self.target.cell

    def source_port(self) -> str | None:
        return None if isinstance(self.source, str) else self.source.port

    def target_port(self) -> str | None:
        return None if isinstance(self.target, str) else self.target.port


class RawNodeProperties(BaseModel):
    """properties 中的已知字段；动态业务属性（如“接口名称”“关联设备”）通过 extra=allow 完整保留。"""

    model_config = ConfigDict(extra="allow")
    name: str | None = None
    kind: str | None = None
    role: str | None = None
    custom: bool | None = None
    reason: str | None = None
    accepted: bool | None = None
    ins_name: str | None = None
    step_key: str | None = None
    selectedObjectId: str | None = None
    classId: str | None = None
    classLabel: str | None = None


class RawNode(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    label: str | None = None
    type: str | None = None
    x: float | None = None
    y: float | None = None
    color: str | None = None
    extension_id: str | None = None
    properties: RawNodeProperties = Field(default_factory=RawNodeProperties)

    @field_validator("id", mode="before")
    @classmethod
    def _id(cls, value: Any) -> Any:
        return _num_to_str(value)

    @field_validator("properties", mode="before")
    @classmethod
    def _props(cls, value: Any) -> Any:
        return {} if value is None else value


class RawWorkflow(BaseModel):
    """除 nodes 外全部可选。"""

    model_config = ConfigDict(extra="allow")
    workflow_id: str | None = None
    name: str | None = None
    description: str | None = None
    created_at: str | None = None
    last_updated: str | None = None
    canvas_revision: int | None = None
    nodes: list[Any]
    edges: list[Any] | None = None

    @field_validator("workflow_id", mode="before")
    @classmethod
    def _workflow_id(cls, value: Any) -> Any:
        return _num_to_str(value)

    @field_validator("edges", mode="before")
    @classmethod
    def _edges(cls, value: Any) -> Any:
        return [] if value is None else value


# ---------------------------------------------------------------------------
# Workflow IR
# ---------------------------------------------------------------------------
class ExecutionType(str, Enum):
    rule = "rule"
    api = "api"
    agent = "agent"
    human = "human"


class OntologyStatus(str, Enum):
    bound = "bound"      # selectedObjectId 为真实对象 ID
    custom = "custom"    # selectedObjectId == "自定义"
    unbound = "unbound"  # 为空 / 缺失：待关联本体


class EdgeKind(str, Enum):
    decision = "decision"  # 按业务条件 / 意图分流
    outcome = "outcome"    # 按接口结果（成功 / 查无此单 / 报错）分叉
    sequence = "sequence"  # 无条件顺序


class Position(BaseModel):
    x: float
    y: float


class StructuralRole(BaseModel):
    kind: str | None = None
    role: str | None = None


class OntologyLink(BaseModel):
    status: OntologyStatus
    selected_object_id: str | None = None
    class_id: str | None = None
    class_label: str | None = None


class ExecutionSuggestion(BaseModel):
    type: ExecutionType
    confidence: Literal["high", "medium", "low"]
    reason: str


class IRNode(BaseModel):
    id: str                                   # 上游节点 UUID（原样）
    step_key: str | None = None
    name: str                                 # 展示名（properties.name > label > ins_name）
    raw_label: str | None = None              # 原始 label（出处，可能是截断条款）
    ins_name: str | None = None
    label_truncated: bool = False
    business_type: str | None = None          # 上游 type
    structural_role: StructuralRole
    execution: ExecutionSuggestion            # 我们的执行方式初判（不覆盖前两者）
    ontology: OntologyLink
    accepted: bool | None = None
    needs_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)
    position: Position | None = None
    color: str | None = None
    extension_id: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)  # 完整保留（含动态业务属性）
    raw: dict[str, Any] = Field(default_factory=dict)          # 节点原文（含未知顶层字段）

    def custom_properties(self) -> dict[str, Any]:
        known = set(RawNodeProperties.model_fields)
        return {k: v for k, v in self.properties.items() if k not in known}


class IREdge(BaseModel):
    id: str
    source: str
    target: str
    source_port: str | None = None
    target_port: str | None = None
    label: str | None = None
    kind_hint: EdgeKind
    outcome_hint: str | None = None
    condition_hint: str | None = None
    is_default_hint: bool = False
    raw: dict[str, Any] = Field(default_factory=dict)


class WorkflowIR(BaseModel):
    ir_version: str = IR_VERSION
    workflow_id: str | None = None
    name: str | None = None
    description: str | None = None
    created_at: str | None = None
    last_updated: str | None = None
    canvas_revision: int | None = None
    source_hash: str                    # 源文件 SHA-256
    source_path: str | None = None
    nodes: list[IRNode]
    edges: list[IREdge]
    entry_node_ids: list[str] = Field(default_factory=list)
    entry_inferred: bool = False
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)  # 未知顶层字段

    def node(self, node_id: str) -> IRNode:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(node_id)

    def by_step_key(self, step_key: str) -> IRNode | None:
        return next((n for n in self.nodes if n.step_key == step_key), None)

    def out_edges(self, node_id: str) -> list[IREdge]:
        return [e for e in self.edges if e.source == node_id]

    def in_edges(self, node_id: str) -> list[IREdge]:
        return [e for e in self.edges if e.target == node_id]
