"""Spec 静态分析工具：节点读写字段、按需投影、接口契约 / 映射哈希、逐字段差异路径。

缺口引擎、补丁引擎、AI 预填共用这些纯函数（无副作用、确定性）。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from agentgenerator.compiler.runtime_lib.expr import ExprError, referenced_names
from agentgenerator.models.ir import ExecutionType
from agentgenerator.models.spec import SYSTEM_FIELDS, AgentSpec, ApiConfig, Capability, CapabilityOperation, SpecNode

__all__ = [
    "expr_fields",
    "node_io",
    "referenced_fields",
    "prune_state_fields",
    "contract_hash",
    "mapping_hash",
    "api_hashes",
    "flatten_spec",
    "changed_paths",
]


def expr_fields(expr: str | None) -> set[str]:
    if not expr:
        return set()
    try:
        return set(referenced_names(expr))
    except ExprError:
        return set()


def node_io(node: SpecNode) -> tuple[list[str], list[str]]:
    """(读取字段, 写入字段)，按出现顺序去重，不含系统字段。"""
    reads: list[str] = []
    writes: list[str] = []

    def add(target: list[str], *names: str) -> None:
        for n in names:
            if n and n not in SYSTEM_FIELDS and n not in target:
                target.append(n)

    et = node.execution_type
    if et is ExecutionType.rule and node.rule:
        for a in node.rule.assignments:
            add(reads, *sorted(expr_fields(a.expr) - set(writes)))
            add(writes, a.field)
    elif et is ExecutionType.api and node.api:
        for expr in [*node.api.path_params.values(), *node.api.query_params.values()]:
            add(reads, *sorted(expr_fields(expr)))
        add(writes, node.api.result_field or "")
    elif et is ExecutionType.agent and node.agent:
        add(reads, *node.agent.reads)
        add(writes, *node.agent.writes)
    elif et is ExecutionType.human and node.human:
        add(reads, *node.human.show_fields)
        add(writes, node.human.decision_field)
    return reads, writes


def referenced_fields(spec: AgentSpec) -> list[str]:
    """工作流实际读写的业务字段（节点配置 + 决策条件），按首次出现顺序。"""
    out: list[str] = []
    for n in spec.graph.nodes:
        reads, writes = node_io(n)
        for name in [*writes, *reads]:
            if name not in out:
                out.append(name)
    for e in spec.graph.edges:
        for name in sorted(expr_fields(e.condition)):
            if name not in out and name not in SYSTEM_FIELDS:
                out.append(name)
    return out


def prune_state_fields(spec: AgentSpec) -> AgentSpec:
    """按需投影：只保留工作流实际读写的 State 字段（编译前调用）。"""
    used = set(referenced_fields(spec))
    return spec.model_copy(update={"state_fields": [f for f in spec.state_fields if f.name in used]})


# ---------------------------------------------------------------------------
# 契约 / 映射哈希（变更自动重验的依据）
# ---------------------------------------------------------------------------
def _digest(data: Any) -> str:
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def contract_hash(cap: Capability, op: CapabilityOperation) -> str:
    """接口契约：服务地址、鉴权方式、凭证引用、方法、路径与参数表。任一变化都会令旧试调失效。"""
    return _digest({"base_url": cap.base_url.rstrip("/"), "auth": cap.auth, "secret_ref": cap.secret_ref,
                    "method": op.method.upper(), "path": op.path, "path_params": sorted(op.path_params),
                    "query_params": sorted(op.query_params)})


def mapping_hash(api: ApiConfig) -> str:
    """参数 / 结果映射（不含超时：超时调整不改变接口语义，不需要重新试调）。"""
    return _digest({"capability": api.capability, "operation_id": api.operation_id,
                    "path_params": api.path_params, "query_params": api.query_params,
                    "result_field": api.result_field})


def api_hashes(spec: AgentSpec) -> dict[str, tuple[str | None, str]]:
    """{接口节点 ID: (契约哈希 | None（能力或操作不存在）, 映射哈希)}。"""
    out: dict[str, tuple[str | None, str]] = {}
    for n in spec.graph.nodes:
        if n.execution_type is not ExecutionType.api or n.api is None:
            continue
        cap = spec.capability(n.api.capability)
        op = cap.operation(n.api.operation_id) if cap else None
        out[n.id] = (contract_hash(cap, op) if cap and op else None, mapping_hash(n.api))
    return out


# ---------------------------------------------------------------------------
# 逐字段差异路径（逐字段出处 / 置信度的键）
# ---------------------------------------------------------------------------
def flatten_spec(spec: AgentSpec) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in spec.bot.model_dump().items():
        out[f"bot.{key}"] = value
    out["entry"] = spec.graph.entry
    for n in spec.graph.nodes:
        base = f"nodes.{n.id}"
        out[f"{base}.name"] = n.name
        out[f"{base}.execution_type"] = n.execution_type.value
        out[f"{base}.needs_review"] = n.needs_review
        for cfg in ("rule", "api", "agent", "human"):
            config = getattr(n, cfg)
            if config is None:
                continue
            for key, value in config.model_dump(mode="json").items():
                out[f"{base}.{cfg}.{key}"] = value
    for e in spec.graph.edges:
        for key in ("source", "target", "kind", "condition", "is_default", "outcome", "label"):
            value = getattr(e, key)
            out[f"edges.{e.id}.{key}"] = value.value if hasattr(value, "value") else value
    for c in spec.capabilities:
        out[f"capabilities.{c.id}"] = c.model_dump(mode="json")
    for f in spec.state_fields:
        out[f"state_fields.{f.name}"] = f.model_dump(mode="json")
    return out


def changed_paths(old: AgentSpec, new: AgentSpec) -> list[str]:
    a, b = flatten_spec(old), flatten_spec(new)
    return sorted(k for k in set(a) | set(b) if a.get(k, _MISSING) != b.get(k, _MISSING))


_MISSING = object()
