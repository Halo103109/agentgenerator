"""类型化补丁（Typed Patch）：建造对话、右侧表单、AI 预填共用的唯一 Spec 修改通道。

每个操作都是 Pydantic 判别联合 :data:`PatchOp` 的一个成员（按 ``op`` 字段区分），
大模型只能产出这些操作的 JSON，由服务端校验后应用——绝不允许重写整份 YAML。

“未提供”与“显式置空”严格区分：只有调用方显式给出的字段（``model_fields_set``）才会被修改。
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agentgenerator.models.ir import EdgeKind, ExecutionType
from agentgenerator.models.spec import Assignment, Capability, RuleErrorPolicy, StateField

__all__ = [
    "PatchOp",
    "PATCH_OP_ADAPTER",
    "PATCH_OPS_ADAPTER",
    "UpdateBotProfile",
    "SetNodeExecutionType",
    "UpdateNodeConfig",
    "RulePatch",
    "ApiPatch",
    "AgentPatch",
    "HumanPatch",
    "UpdateEdge",
    "AddNode",
    "DeleteNode",
    "AddEdge",
    "DeleteEdge",
    "UpsertCapability",
    "UpsertStateField",
    "SetEntry",
    "EXECUTION_TYPE_LABELS",
    "MAX_OPS_PER_PATCH",
]

MAX_OPS_PER_PATCH = 200
_TEXT = 20_000

EXECUTION_TYPE_LABELS = {
    ExecutionType.rule: "规则", ExecutionType.api: "接口", ExecutionType.agent: "Agent", ExecutionType.human: "人工",
    "rule": "规则", "api": "接口", "agent": "Agent", "human": "人工",
}


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
class UpdateBotProfile(_Op):
    """修改 Bot 人设与边界。"""
    op: Literal["update_bot_profile"] = "update_bot_profile"
    name: str | None = Field(default=None, max_length=64)
    display_name: str | None = Field(default=None, max_length=200)
    profile: str | None = Field(default=None, max_length=_TEXT)
    boundaries: list[Annotated[str, Field(max_length=2000)]] | None = Field(default=None, max_length=50)


class SetNodeExecutionType(_Op):
    """切换节点执行类型（规则 / 接口 / Agent / 人工）。旧配置会被清空，并按上游线索生成新类型的默认配置。"""
    op: Literal["set_node_execution_type"] = "set_node_execution_type"
    node_id: str
    execution_type: ExecutionType


class RulePatch(_Part):
    """``assignments`` 中每条可带 ``nullable`` / ``on_error``；``on_error`` 为节点级缺省策略（halt / set_null）。"""
    assignments: list[Assignment] | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=_TEXT)
    on_error: RuleErrorPolicy | None = None


class ApiPatch(_Part):
    capability: str | None = Field(default=None, max_length=128)
    operation_id: str | None = Field(default=None, max_length=128)
    path_params: dict[str, str] | None = None
    query_params: dict[str, str] | None = None
    result_field: str | None = Field(default=None, max_length=128)
    timeout_s: float | None = Field(default=None, gt=0, le=300)


class AgentPatch(_Part):
    instruction: str | None = Field(default=None, max_length=_TEXT)
    reads: list[str] | None = Field(default=None, max_length=100)
    writes: list[str] | None = Field(default=None, max_length=100)
    max_attempts: int | None = Field(default=None, ge=1, le=5)


class HumanPatch(_Part):
    title: str | None = Field(default=None, max_length=500)
    show_fields: list[str] | None = Field(default=None, max_length=100)
    decision_field: str | None = Field(default=None, max_length=128)


class UpdateNodeConfig(_Op):
    """修改节点名称、审核标记与当前执行类型对应的配置（只改显式给出的字段）。"""
    op: Literal["update_node_config"] = "update_node_config"
    node_id: str
    name: str | None = Field(default=None, min_length=1, max_length=200)
    reviewed: bool | None = None
    rule: RulePatch | None = None
    api: ApiPatch | None = None
    agent: AgentPatch | None = None
    human: HumanPatch | None = None


class UpdateEdge(_Op):
    """修改边类型、端点重连、决策条件、兜底标记、结果映射（接口结果）与标签。"""
    op: Literal["update_edge"] = "update_edge"
    edge_id: str
    source: str | None = None
    target: str | None = None
    kind: EdgeKind | None = None
    condition: str | None = Field(default=None, max_length=1000)
    is_default: bool | None = None
    outcome: str | None = None
    label: str | None = Field(default=None, max_length=500)


class AddNode(_Op):
    """在画布上新增一个流程节点（可携带本体类型与初始坐标）。"""
    op: Literal["add_node"] = "add_node"
    node_id: str | None = Field(default=None, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    execution_type: ExecutionType = ExecutionType.rule
    x: float | None = None
    y: float | None = None
    class_id: str | None = Field(default=None, max_length=200)
    class_label: str | None = Field(default=None, max_length=200)
    business_type: str | None = Field(default=None, max_length=200)
    color: str | None = Field(default=None, max_length=32)


class DeleteNode(_Op):
    """删除节点并级联删除关联连线；若删除入口节点，必须同时指定 new_entry。"""
    op: Literal["delete_node"] = "delete_node"
    node_id: str
    new_entry: str | None = None


class AddEdge(_Op):
    """在两个已有节点之间新增连线（按源节点类型自动推断边类型）。"""
    op: Literal["add_edge"] = "add_edge"
    edge_id: str | None = Field(default=None, max_length=128)
    source: str
    target: str
    kind: EdgeKind | None = None
    condition: str | None = Field(default=None, max_length=1000)
    is_default: bool = False
    outcome: str | None = None
    label: str | None = Field(default=None, max_length=500)


class DeleteEdge(_Op):
    """删除一条连线。"""
    op: Literal["delete_edge"] = "delete_edge"
    edge_id: str


class UpsertCapability(_Op):
    """新增或整体替换一个 OpenAPI 能力绑定（只允许 secret_ref，不允许明文凭证）。"""
    op: Literal["upsert_capability"] = "upsert_capability"
    capability: Capability


class UpsertStateField(_Op):
    """新增或替换一个 State 字段声明。"""
    op: Literal["upsert_state_field"] = "upsert_state_field"
    state_field: StateField


class SetEntry(_Op):
    """设置流程入口节点。"""
    op: Literal["set_entry"] = "set_entry"
    node_id: str


PatchOp = Annotated[
    Union[UpdateBotProfile, SetNodeExecutionType, UpdateNodeConfig, UpdateEdge, AddNode, DeleteNode, AddEdge, DeleteEdge,
          UpsertCapability, UpsertStateField, SetEntry],
    Field(discriminator="op"),
]
PATCH_OP_ADAPTER: TypeAdapter[Any] = TypeAdapter(PatchOp)
PATCH_OPS_ADAPTER: TypeAdapter[list[Any]] = TypeAdapter(list[PatchOp])
