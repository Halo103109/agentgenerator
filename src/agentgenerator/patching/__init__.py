"""带乐观锁的 Typed Patch 引擎：建造对话、右侧表单与 AI 预填共用的唯一 Spec 修改通道。"""
from .analysis import (
    api_hashes,
    changed_paths,
    contract_hash,
    mapping_hash,
    node_io,
    prune_state_fields,
    referenced_fields,
)
from .engine import (
    PatchError,
    PatchResult,
    TypeChangePreview,
    apply_patch,
    draft_agent_instruction,
    ir_node_for,
    op_label,
    parse_ops,
    preview_type_change,
    upstream_operation_id,
)
from .ops import (
    PATCH_OP_ADAPTER,
    PATCH_OPS_ADAPTER,
    AddEdge,
    AddNode,
    AgentPatch,
    ApiPatch,
    DeleteEdge,
    DeleteNode,
    HumanPatch,
    PatchOp,
    RulePatch,
    SetEntry,
    SetNodeExecutionType,
    UpdateBotProfile,
    UpdateEdge,
    UpdateNodeConfig,
    UpsertCapability,
    UpsertStateField,
)

__all__ = [
    "PatchOp", "PATCH_OP_ADAPTER", "PATCH_OPS_ADAPTER",
    "UpdateBotProfile", "SetNodeExecutionType", "UpdateNodeConfig", "RulePatch", "ApiPatch", "AgentPatch",
    "HumanPatch", "UpdateEdge", "AddNode", "DeleteNode", "AddEdge", "DeleteEdge",
    "UpsertCapability", "UpsertStateField", "SetEntry",
    "PatchError", "PatchResult", "TypeChangePreview", "apply_patch", "parse_ops", "op_label",
    "preview_type_change", "draft_agent_instruction", "ir_node_for", "upstream_operation_id",
    "api_hashes", "changed_paths", "contract_hash", "mapping_hash", "node_io", "prune_state_fields",
    "referenced_fields",
]
