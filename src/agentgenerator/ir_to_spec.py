"""Workflow IR + 装配单（assembly，人/AI 预填确认后的装配决策）→ AgentSpec。

装配单结构（YAML/dict，全部可选）::

    bot: {name, display_name, profile, boundaries}
    entry: <step_key>                          # 不填则用 IR 推断的入口
    capabilities:                              # OpenAPI 能力绑定（凭证只写 secret_ref）
      - {id, title, base_url, auth, secret_ref, openapi_url, operations?}
    state_fields: [{name, type, description, enum, ontology_ref}]   # 字段目录（本体投影候选）
    nodes:                                     # 按上游 step_key（或节点 UUID）索引
      <step_key>: {execution_type, name, rule|api|agent|human: {...}}
    edges:                                     # 按 "源step_key->目标step_key" 或边 UUID 索引
      <key>: {kind, condition, default, outcome}

没有装配单时，仍会按 IR 的初判建议生成草稿 Spec，并输出缺口诊断。
最终 Spec 的 state_fields 只包含工作流实际读写的字段（按需投影）。
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any, Mapping

from agentgenerator.compiler.runtime_lib.expr import ExprError, referenced_names
from agentgenerator.importer.native_json import suggest_spec_node_id
from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import EdgeKind, ExecutionType, IRNode, WorkflowIR
from agentgenerator.models.spec import (
    SYSTEM_FIELDS,
    AgentConfig,
    AgentSpec,
    ApiConfig,
    BotProfile,
    Capability,
    GraphSpec,
    HumanConfig,
    NodeSource,
    RuleConfig,
    SourceSnapshot,
    SpecEdge,
    SpecNode,
    StateField,
    validate_spec,
)
from agentgenerator.openapi_client import OpenAPIDoc

__all__ = ["ir_to_spec", "ir_to_spec_with_diagnostics", "import_error_summaries"]


def import_error_summaries(ir: WorkflowIR) -> list[str]:
    """IR 中 error 级诊断的稳定文字摘要（写入 Spec.source_snapshot.import_errors）。"""
    out = []
    for d in ir.diagnostics:
        if d.level == "error":
            where = d.node_id or d.edge_id
            out.append(f"{d.code}" + (f"@{where}" if where else "") + f": {d.message}")
    return out

API_PROPERTY_KEYS = ("接口名称", "operation_id", "operationId")


def ir_to_spec(ir: WorkflowIR, assembly: Mapping[str, Any] | None = None, *,
               openapi_docs: Mapping[str, OpenAPIDoc] | None = None) -> AgentSpec:
    return ir_to_spec_with_diagnostics(ir, assembly, openapi_docs=openapi_docs)[0]


def _bot_profile(ir: WorkflowIR, assembly: Mapping[str, Any]) -> BotProfile:
    data = dict(assembly.get("bot") or {})
    if not data.get("name"):
        base = re.sub(r"[^0-9a-zA-Z_]", "_", (ir.workflow_id or "workflow"))[:12].lower()
        data["name"] = f"bot_{base}"
    data.setdefault("display_name", ir.name or data["name"])
    return BotProfile.model_validate(data)


def _capabilities(assembly: Mapping[str, Any], docs: Mapping[str, OpenAPIDoc]) -> list[Capability]:
    caps: list[Capability] = []
    for raw in assembly.get("capabilities") or []:
        raw = dict(raw)
        doc = docs.get(raw["id"])
        if doc is not None and not raw.get("operations"):
            cap = doc.to_capability(raw["id"], base_url=raw.get("base_url", ""), title=raw.get("title", ""),
                                    auth=raw.get("auth"), secret_ref=raw.get("secret_ref"),
                                    openapi_url=raw.get("openapi_url"), operation_ids=raw.get("operation_ids"))
        else:
            raw.pop("operation_ids", None)
            cap = Capability.model_validate(raw)
        caps.append(cap)
    return caps


def _find_operation(caps: list[Capability], operation_id: str) -> Capability | None:
    return next((c for c in caps if c.operation(operation_id)), None)


def _default_config(node: IRNode, spec_id: str, et: ExecutionType, caps: list[Capability],
                    diag: Any) -> dict[str, Any]:
    if et is ExecutionType.rule:
        return {"rule": RuleConfig(description=str(node.properties.get("规则说明", "")))}
    if et is ExecutionType.human:
        return {"human": HumanConfig(title=node.name)}
    if et is ExecutionType.agent:
        origin = f"\n上游原文（出处）：{node.raw_label}" if node.raw_label and node.raw_label != node.name else ""
        note = node.properties.get("业务说明")
        instruction = f"你负责流程步骤「{node.name}」。" + (f"\n{note}" if note else "") + origin + \
            "\n请根据用户输入与上下文给出简洁、准确的答复。"
        diag("warning", "agent_prompt_draft", "Agent 节点提示词为自动草稿，需确认", spec_id)
        return {"agent": AgentConfig(instruction=instruction, writes=["reply"])}
    # api
    op_id = next((node.properties[k] for k in API_PROPERTY_KEYS if node.properties.get(k)), None)
    if not op_id:
        diag("error", "api_binding_missing", "接口节点没有绑定 OpenAPI 操作", spec_id)
        return {}
    cap = _find_operation(caps, op_id)
    if cap is None:
        diag("error", "api_operation_unresolved", f"上游接口名称「{op_id}」未在任何 OpenAPI 能力中找到", spec_id)
        return {}
    op = cap.operation(op_id)
    assert op is not None
    diag("info", "api_binding_prefilled", f"按上游接口名称自动绑定 {cap.id}.{op_id}（参数按同名字段映射）", spec_id)
    return {"api": ApiConfig(capability=cap.id, operation_id=op_id,
                             path_params={p: p for p in op.path_params},
                             query_params={p: p for p in op.query_params},
                             result_field=f"{spec_id}_result")}


def _short_hash(text: str, length: int = 6) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _spec_node_ids(ir: WorkflowIR) -> dict[str, str]:
    """IR 节点 UUID → Spec 节点 ID。确定性：同一节点永远得到同一个 ID，与节点在文件中的顺序无关。

    多个节点的建议 ID 相同（如 step_key 重复或仅大小写不同）时，所有冲突节点统一追加自身 UUID 的短哈希。
    """
    base = {n.id: suggest_spec_node_id(n.step_key, n.id) for n in ir.nodes}
    counts = Counter(base.values())
    return {nid: (b if counts[b] == 1 else f"{b}_{_short_hash(nid)}") for nid, b in base.items()}


def _spec_edge_ids(ir: WorkflowIR, id_map: Mapping[str, str]) -> dict[str, str]:
    """IR 边 → Spec 边 ID：``e_<源>__<目标>``；同一对节点间有多条边时按结果类型 / 兜底 / 上游边 ID 短哈希区分。"""
    base = {e.id: f"e_{id_map[e.source][2:]}__{id_map[e.target][2:]}" for e in ir.edges}
    counts = Counter(base.values())
    out: dict[str, str] = {}
    for e in ir.edges:
        b = base[e.id]
        if counts[b] == 1:
            out[e.id] = b
            continue
        group = [x for x in ir.edges if base[x.id] == b]
        outcomes = [x.outcome_hint for x in group]
        if e.outcome_hint and outcomes.count(e.outcome_hint) == 1:
            out[e.id] = f"{b}_{e.outcome_hint}"
        else:
            out[e.id] = f"{b}_{_short_hash(e.id)}"
    return out


def ir_to_spec_with_diagnostics(ir: WorkflowIR, assembly: Mapping[str, Any] | None = None, *,
                                openapi_docs: Mapping[str, OpenAPIDoc] | None = None,
                                allow_write_methods: bool = False, allowed_hosts: Any = None,
                                ) -> tuple[AgentSpec, list[Diagnostic]]:
    """返回 (Spec, 诊断)。诊断 = 上游导入的 error 级诊断（结构错误不能被静默吞掉）+ 转换诊断 + Spec 校验。"""
    assembly = assembly or {}
    diags: list[Diagnostic] = [d.model_copy() for d in ir.diagnostics if d.level == "error"]
    import_errors = import_error_summaries(ir)

    def diag(level: str, code: str, message: str, node: str | None = None, edge: str | None = None) -> None:
        diags.append(Diagnostic(level=level, code=code, message=message, node_id=node, edge_id=edge))  # type: ignore[arg-type]

    caps = _capabilities(assembly, openapi_docs or {})
    node_over: Mapping[str, Any] = assembly.get("nodes") or {}
    edge_over: Mapping[str, Any] = assembly.get("edges") or {}

    # ---- 节点 -------------------------------------------------------------
    id_map = _spec_node_ids(ir)
    nodes: list[SpecNode] = []
    for node in ir.nodes:
        spec_id = id_map[node.id]
        over = dict(node_over.get(node.step_key or "") or node_over.get(node.id) or {})
        et = ExecutionType(over.get("execution_type") or node.execution.type)
        configs: dict[str, Any] = {}
        if et.value in over:
            configs[et.value] = over[et.value]
        else:
            configs = _default_config(node, spec_id, et, caps, diag)
        nodes.append(SpecNode.model_validate({
            "id": spec_id,
            "name": over.get("name") or node.name,
            "execution_type": et,
            "needs_review": node.needs_review and not over.get("reviewed", False),
            "source": NodeSource(node_id=node.id, step_key=node.step_key, raw_label=node.raw_label,
                                 business_type=node.business_type, kind=node.structural_role.kind,
                                 role=node.structural_role.role, ontology_status=node.ontology.status.value,
                                 x=node.position.x if node.position else None,
                                 y=node.position.y if node.position else None, color=node.color,
                                 class_id=node.ontology.class_id, class_label=node.ontology.class_label),
            **configs,
        }))

    # ---- 边 ---------------------------------------------------------------
    step_of = {n.id: (n.step_key or n.id) for n in ir.nodes}
    edges: list[SpecEdge] = []
    edge_ids = _spec_edge_ids(ir, id_map)
    for e in ir.edges:
        edge_id = edge_ids[e.id]
        over = dict(edge_over.get(e.id) or edge_over.get(f"{step_of[e.source]}->{step_of[e.target]}") or {})
        kind = EdgeKind(over.get("kind") or e.kind_hint)
        edge = SpecEdge(
            id=edge_id,
            source=id_map[e.source], target=id_map[e.target], kind=kind, label=e.label, source_edge_id=e.id,
            condition=(over.get("condition") or e.condition_hint) if kind is EdgeKind.decision else None,
            is_default=bool(over.get("default", e.is_default_hint)) if kind is EdgeKind.decision else False,
            outcome=(over.get("outcome") or e.outcome_hint) if kind is EdgeKind.outcome else None,
        )
        edges.append(edge)

    entry_key = assembly.get("entry")
    entry_ir: str | None = None
    if entry_key:
        entry_ir = next((n.id for n in ir.nodes if entry_key in (n.step_key, n.id, id_map[n.id])), None)
        if entry_ir is None:
            diag("error", "entry_not_found", f"装配单指定的入口「{entry_key}」不是任何节点的 step_key / UUID / Spec ID")
    if entry_ir is None and not entry_key:
        entry_ir = ir.entry_node_ids[0] if ir.entry_node_ids else (ir.nodes[0].id if ir.nodes else None)
    graph = GraphSpec(entry=id_map.get(entry_ir or "", ""), nodes=nodes, edges=edges)

    # ---- 按需投影 State 字段 -----------------------------------------------
    referenced: list[str] = []

    def use(*names: str) -> None:
        for name in names:
            if name and name not in referenced:
                referenced.append(name)

    def use_expr(expr: str) -> None:
        try:
            use(*sorted(referenced_names(expr)))
        except ExprError:
            pass  # 由 validate_spec 报告

    for n in nodes:
        if n.rule:
            for a in n.rule.assignments:
                use(a.field)
                use_expr(a.expr)
        if n.api:
            for expr in [*n.api.path_params.values(), *n.api.query_params.values()]:
                use_expr(expr)
            use(n.api.result_field or "")
        if n.agent:
            use(*n.agent.reads, *n.agent.writes)
        if n.human:
            use(*n.human.show_fields, n.human.decision_field)
    for e in edges:
        if e.condition:
            use_expr(e.condition)

    catalog = {f["name"]: f for f in (assembly.get("state_fields") or [])}
    state_fields: list[StateField] = []
    for name in [*catalog, *referenced]:
        if name in SYSTEM_FIELDS or name not in referenced or any(f.name == name for f in state_fields):
            continue
        if name in catalog:
            state_fields.append(StateField.model_validate(catalog[name]))
        else:
            state_fields.append(StateField(name=name, type="any", description="未在字段目录中声明（待确认类型与本体映射）"))
            diag("warning", "field_not_in_catalog", f"字段 {name} 未在字段目录中声明，暂按 any 处理")
    skipped = sorted(set(catalog) - set(referenced))
    if skipped:
        diag("info", "fields_not_projected", f"字段目录中未被工作流读写的字段不进入 State: {skipped}")

    spec = AgentSpec(
        bot=_bot_profile(ir, assembly),
        source_snapshot=SourceSnapshot(workflow_id=ir.workflow_id, workflow_name=ir.name,
                                       canvas_revision=ir.canvas_revision, source_hash=ir.source_hash,
                                       ir_version=ir.ir_version, import_errors=import_errors),
        state_fields=state_fields,
        graph=graph,
        capabilities=caps,
    )
    # import_errors 已逐条出现在 diags 开头（保留原始 code / 位置），这里去掉 validate_spec 的重复项
    checks = [d for d in validate_spec(spec, allow_write_methods=allow_write_methods, allowed_hosts=allowed_hosts)
              if d.code != "source_import_error"]
    return spec, diags + checks
