"""补丁引擎：把一组 :data:`PatchOp` 原子地应用到 AgentSpec 上（纯函数，不落盘）。

- 任一操作非法即整体失败（:class:`PatchError`，附带出错操作序号），原 Spec 不受影响；
- 结果 Spec 会重新经过 Pydantic 全量校验（字段约束、明文凭证拦截等）；
- 表达式在补丁阶段只做语法 / 安全校验，引用的字段是否已声明交给缺口引擎（允许分步补齐）；
- 返回人话标签（对话气泡里的“补丁变更标签”）与逐字段变更路径（用于更新出处与置信度）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from pydantic import ValidationError

from agentgenerator.compiler.runtime_lib.expr import ExprError, compile_expr
from agentgenerator.importer.native_json import OUTCOME_VOCAB
from agentgenerator.models.ir import EdgeKind, ExecutionType, IRNode, WorkflowIR
from agentgenerator.models.spec import (
    API_OUTCOMES,
    SYSTEM_FIELDS,
    AgentConfig,
    AgentSpec,
    ApiConfig,
    HumanConfig,
    NodeSource,
    RuleConfig,
    SpecEdge,
    SpecNode,
    is_field_name,
    is_identifier,
    is_module_name,
    is_param_name,
)

from .analysis import changed_paths, node_io
from .ops import (
    EXECUTION_TYPE_LABELS,
    MAX_OPS_PER_PATCH,
    PATCH_OPS_ADAPTER,
    AddEdge,
    AddNode,
    DeleteEdge,
    DeleteNode,
    SetEntry,
    SetNodeExecutionType,
    UpdateBotProfile,
    UpdateEdge,
    UpdateNodeConfig,
    UpsertCapability,
    UpsertStateField,
)

__all__ = [
    "PatchError",
    "PatchResult",
    "apply_patch",
    "parse_ops",
    "op_label",
    "preview_type_change",
    "TypeChangePreview",
    "draft_agent_instruction",
    "upstream_operation_id",
    "ir_node_for",
]

API_PROPERTY_KEYS = ("接口名称", "operation_id", "operationId")


class PatchError(ValueError):
    def __init__(self, message: str, index: int | None = None):
        super().__init__(message if index is None else f"第 {index + 1} 个补丁操作：{message}")
        self.index = index
        self.reason = message


@dataclass
class PatchResult:
    spec: AgentSpec
    labels: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    auto_drafted: list[str] = field(default_factory=list)   # 由类型切换自动生成的默认配置路径
    reviewed_nodes: list[str] = field(default_factory=list)


def parse_ops(raw: Iterable[Any]) -> list[Any]:
    """把 JSON 列表解析成类型化补丁（非法即 ValidationError）。"""
    ops = PATCH_OPS_ADAPTER.validate_python(list(raw))
    if len(ops) > MAX_OPS_PER_PATCH:
        raise PatchError(f"单次补丁最多 {MAX_OPS_PER_PATCH} 个操作")
    return ops


# ---------------------------------------------------------------------------
# 上游线索
# ---------------------------------------------------------------------------
def ir_node_for(ir: WorkflowIR | None, node: SpecNode) -> IRNode | None:
    if ir is None or not node.source.node_id:
        return None
    return next((n for n in ir.nodes if n.id == node.source.node_id), None)


def upstream_operation_id(ir_node: IRNode | None) -> str | None:
    if ir_node is None:
        return None
    value = next((ir_node.properties[k] for k in API_PROPERTY_KEYS if ir_node.properties.get(k)), None)
    return str(value).strip() if value else None


def draft_agent_instruction(node: SpecNode, ir_node: IRNode | None) -> str:
    note = ir_node.properties.get("业务说明") if ir_node else None
    raw = node.source.raw_label
    origin = f"\n上游原文（出处）：{raw}" if raw and raw != node.name else ""
    return (f"你负责流程步骤「{node.name}」。" + (f"\n{note}" if note else "") + origin
            + "\n请根据用户输入与上下文给出简洁、准确的答复。")


def _outcome_from_text(text: str | None) -> str | None:
    t = (text or "").strip().lower()
    for outcome, vocab in OUTCOME_VOCAB.items():
        if t and t in vocab:
            return outcome
    return None


# ---------------------------------------------------------------------------
# 人话标签
# ---------------------------------------------------------------------------
def _node_name(spec: AgentSpec, node_id: str) -> str:
    try:
        return spec.graph.node(node_id).name
    except KeyError:
        return node_id


def _edge_name(spec: AgentSpec, edge_id: str) -> str:
    e = next((x for x in spec.graph.edges if x.id == edge_id), None)
    if e is None:
        return edge_id
    return f"{_node_name(spec, e.source)} → {_node_name(spec, e.target)}"


def op_label(spec: AgentSpec, op: Any) -> str:
    """一个补丁操作的中文摘要（基于应用前的 Spec 取节点名）。"""
    if isinstance(op, UpdateBotProfile):
        names = {"name": "标识", "display_name": "显示名", "profile": "人设", "boundaries": "边界"}
        return "Bot 人设：更新" + "、".join(label for key, label in names.items() if key in op.model_fields_set)
    if isinstance(op, SetNodeExecutionType):
        node = next((n for n in spec.graph.nodes if n.id == op.node_id), None)
        before = EXECUTION_TYPE_LABELS.get(node.execution_type, "?") if node else "?"
        return f"「{_node_name(spec, op.node_id)}」类型：{before} → {EXECUTION_TYPE_LABELS[op.execution_type]}"
    if isinstance(op, UpdateNodeConfig):
        name = _node_name(spec, op.node_id)
        bits: list[str] = []
        if "name" in op.model_fields_set and op.name:
            bits.append(f"改名为「{op.name}」")
        if op.api is not None:
            a = op.api
            if "timeout_s" in a.model_fields_set and a.timeout_s is not None:
                bits.append(f"超时 → {a.timeout_s:g} 秒")
            if {"capability", "operation_id"} & a.model_fields_set:
                bits.append(f"绑定接口 {a.capability or ''}{'.' if a.capability and a.operation_id else ''}"
                            f"{a.operation_id or ''}")
            for key, label in (("path_params", "路径参数"), ("query_params", "查询参数")):
                mapping = getattr(a, key)
                if key in a.model_fields_set and mapping is not None:
                    bits.append(f"{label} " + ("、".join(f"{p} ← {e}" for p, e in mapping.items()) or "清空"))
            if "result_field" in a.model_fields_set:
                bits.append(f"结果写入 {a.result_field or '（不保存）'}")
        if op.rule is not None:
            if op.rule.assignments is not None:
                bits.append(f"规则赋值 {len(op.rule.assignments)} 条")
            if op.rule.description is not None:
                bits.append("规则说明")
            if op.rule.on_error is not None:
                bits.append(f"规则异常策略 {op.rule.on_error}")
        if op.agent is not None:
            for key, label in (("instruction", "提示词"), ("reads", "读取字段"), ("writes", "写入字段"),
                               ("max_attempts", "最大尝试次数")):
                if key in op.agent.model_fields_set:
                    bits.append(label)
        if op.human is not None:
            for key, label in (("title", "确认标题"), ("show_fields", "展示字段"), ("decision_field", "结果字段")):
                if key in op.human.model_fields_set:
                    bits.append(label)
        if op.reviewed is True:
            bits.append("标记为已审核")
        elif op.reviewed is False:
            bits.append("退回待审")
        return f"「{name}」" + ("：" + "，".join(bits) if bits else "配置更新")
    if isinstance(op, UpdateEdge):
        bits = []
        if op.source is not None or op.target is not None:
            bits.append("调整连线端点")
        if op.kind is not None:
            bits.append({"decision": "决策边", "outcome": "结果边", "sequence": "顺序边"}[op.kind.value])
        if "condition" in op.model_fields_set:
            bits.append(f"条件 `{op.condition}`" if op.condition else "清空条件")
        if op.is_default is True:
            bits.append("设为兜底")
        if op.outcome:
            bits.append(f"接口结果 {op.outcome}")
        if "label" in op.model_fields_set:
            bits.append("标签")
        return f"边「{_edge_name(spec, op.edge_id)}」：" + ("，".join(bits) or "更新")
    if isinstance(op, AddNode):
        return f"新增{EXECUTION_TYPE_LABELS[op.execution_type]}节点「{op.name}」"
    if isinstance(op, DeleteNode):
        return f"删除节点「{_node_name(spec, op.node_id)}」"
    if isinstance(op, AddEdge):
        return f"新增连线「{_node_name(spec, op.source)} → {_node_name(spec, op.target)}」"
    if isinstance(op, DeleteEdge):
        return f"删除连线「{_edge_name(spec, op.edge_id)}」"
    if isinstance(op, UpsertCapability):
        return f"能力 {op.capability.id}（{len(op.capability.operations)} 个操作）"
    if isinstance(op, UpsertStateField):
        return f"字段 {op.state_field.name}（{op.state_field.type}）"
    if isinstance(op, SetEntry):
        return f"入口 → 「{_node_name(spec, op.node_id)}」"
    return str(getattr(op, "op", "patch"))


# ---------------------------------------------------------------------------
# 校验小工具
# ---------------------------------------------------------------------------
def _check_expr(expr: str, what: str) -> None:
    try:
        compile_expr(expr)
    except ExprError as exc:
        raise PatchError(f"{what}表达式不合法 `{expr}`：{exc}") from None


def _check_field_name(name: str, what: str) -> None:
    if not is_field_name(name):
        raise PatchError(f"{what}字段名不合法：{name!r}")


def _check_writable_field_name(name: str, what: str) -> None:
    _check_field_name(name, what)
    if name in SYSTEM_FIELDS:
        raise PatchError(f"{what}不能写入系统字段：{name!r}")


def _check_mapping(mapping: dict[str, str], what: str) -> None:
    for param, expr in mapping.items():
        if not is_param_name(param):
            raise PatchError(f"{what}参数名不合法：{param!r}")
        _check_expr(expr, f"{what} {param} 的映射")


def _find_node(nodes: list[SpecNode], node_id: str) -> int:
    for i, n in enumerate(nodes):
        if n.id == node_id:
            return i
    raise PatchError(f"节点不存在：{node_id}")


def _find_edge(edges: list[SpecEdge], edge_id: str) -> int:
    for i, e in enumerate(edges):
        if e.id == edge_id:
            return i
    raise PatchError(f"边不存在：{edge_id}")


# ---------------------------------------------------------------------------
# 类型切换
# ---------------------------------------------------------------------------
def _default_config(spec: AgentSpec, node: SpecNode, to: ExecutionType, ir: WorkflowIR | None,
                    reads: list[str], writes: list[str]) -> dict[str, Any]:
    ir_node = ir_node_for(ir, node)
    if to is ExecutionType.rule:
        desc = str(ir_node.properties.get("规则说明", "")) if ir_node else ""
        return {"rule": RuleConfig(description=desc)}
    if to is ExecutionType.human:
        shown = [f for f in [*reads, *writes] if f != "human_approved"][:12]
        return {"human": HumanConfig(title=f"请确认：{node.name}", show_fields=shown)}
    if to is ExecutionType.agent:
        return {"agent": AgentConfig(instruction=draft_agent_instruction(node, ir_node), reads=reads,
                                     writes=writes or ["reply"])}
    # api：按上游“接口名称”在已有能力中查找操作
    op_id = upstream_operation_id(ir_node)
    for cap in spec.capabilities:
        op = cap.operation(op_id) if op_id else None
        if op is not None:
            declared = {f.name for f in spec.state_fields}
            return {"api": ApiConfig(
                capability=cap.id, operation_id=op.operation_id,
                path_params={p: p for p in op.path_params if p in declared},
                query_params={p: p for p in op.query_params if p in declared},
                result_field=writes[0] if writes else None)}
    return {}


def _convert_edges(edges: list[SpecEdge], node_id: str, before: ExecutionType, after: ExecutionType) -> list[SpecEdge]:
    outs = [e for e in edges if e.source == node_id]
    if (before is ExecutionType.api) == (after is ExecutionType.api):
        return edges
    converted: dict[str, SpecEdge] = {}
    if after is ExecutionType.api:  # 业务分流边 → 接口结果边
        for e in outs:
            outcome = _outcome_from_text(e.label) or ("success" if len(outs) == 1 else None)
            converted[e.id] = e.model_copy(update={"kind": EdgeKind.outcome, "outcome": outcome,
                                                   "condition": None, "is_default": False})
    else:  # 接口结果边 → 规则分流边：唯一出边变顺序边；多出边时原“成功”出口作兜底，其余需要补条件
        for e in outs:
            if len(outs) == 1:
                converted[e.id] = e.model_copy(update={"kind": EdgeKind.sequence, "outcome": None,
                                                       "condition": None, "is_default": False})
            else:
                converted[e.id] = e.model_copy(update={"kind": EdgeKind.decision, "outcome": None, "condition": None,
                                                       "is_default": e.outcome == "success"})
    return [converted.get(e.id, e) for e in edges]


# ---------------------------------------------------------------------------
# 应用
# ---------------------------------------------------------------------------
def _apply_one(spec: AgentSpec, op: Any, ir: WorkflowIR | None, result: PatchResult) -> AgentSpec:
    nodes = list(spec.graph.nodes)
    edges = list(spec.graph.edges)

    if isinstance(op, UpdateBotProfile):
        data = spec.bot.model_dump()
        data.update({k: getattr(op, k) for k in op.model_fields_set if k != "op"})
        if not is_identifier(data.get("name") or ""):
            raise PatchError(f"Bot 标识必须是合法 Python 标识符：{data.get('name')!r}")
        return spec.model_copy(update={"bot": type(spec.bot).model_validate(data)})

    if isinstance(op, SetEntry):
        _find_node(nodes, op.node_id)
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"entry": op.node_id})})

    if isinstance(op, UpsertCapability):
        cap = op.capability
        if not is_module_name(cap.id):
            raise PatchError(f"能力 ID 必须是不以下划线开头的 ASCII 标识符：{cap.id!r}")
        caps = [c for c in spec.capabilities if c.id != cap.id]
        index = next((i for i, c in enumerate(spec.capabilities) if c.id == cap.id), len(caps))
        caps.insert(index, cap)
        return spec.model_copy(update={"capabilities": caps})

    if isinstance(op, UpsertStateField):
        f = op.state_field
        _check_field_name(f.name, "State ")
        if f.name in SYSTEM_FIELDS:
            raise PatchError(f"不能声明系统字段：{f.name}")
        fields = list(spec.state_fields)
        index = next((i for i, x in enumerate(fields) if x.name == f.name), None)
        if index is None:
            fields.append(f)
        else:
            fields[index] = f
        return spec.model_copy(update={"state_fields": fields})

    if isinstance(op, SetNodeExecutionType):
        i = _find_node(nodes, op.node_id)
        node = nodes[i]
        if node.execution_type is op.execution_type:
            return spec
        reads, writes = node_io(node)
        configs = _default_config(spec, node, op.execution_type, ir, reads, writes)
        nodes[i] = SpecNode.model_validate({
            **node.model_dump(exclude={"rule", "api", "agent", "human", "execution_type"}),
            "execution_type": op.execution_type, **{k: v.model_dump() for k, v in configs.items()}})
        for key in configs:
            result.auto_drafted.append(f"nodes.{node.id}.{key}.")
        edges = _convert_edges(edges, node.id, node.execution_type, op.execution_type)
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"nodes": nodes, "edges": edges})})

    if isinstance(op, UpdateNodeConfig):
        i = _find_node(nodes, op.node_id)
        node = nodes[i]
        data = node.model_dump(mode="json")
        if "name" in op.model_fields_set and op.name is not None:
            data["name"] = op.name.strip()
            if not data["name"]:
                raise PatchError("节点名称不能为空")
        if op.reviewed is not None:
            data["needs_review"] = not op.reviewed
            if op.reviewed:
                result.reviewed_nodes.append(node.id)
        et = node.execution_type.value
        for cfg in ("rule", "api", "agent", "human"):
            part = getattr(op, cfg)
            if part is None:
                continue
            if cfg != et:
                raise PatchError(f"节点「{node.name}」当前为{EXECUTION_TYPE_LABELS[et]}节点，不能修改"
                                 f"{EXECUTION_TYPE_LABELS[cfg]}配置；请先切换节点类型")
            changes = {k: getattr(part, k) for k in part.model_fields_set}
            data[cfg] = _merge_config(cfg, data.get(cfg), changes, spec, node)
        try:
            nodes[i] = SpecNode.model_validate(data)
        except ValidationError as exc:
            raise PatchError(f"节点配置不合法：{exc.errors()[0]['loc']} {exc.errors()[0]['msg']}") from None
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"nodes": nodes})})

    if isinstance(op, AddNode):
        name = op.name.strip()
        if not name:
            raise PatchError("节点名称不能为空")
        existing_ids = {n.id for n in nodes}
        if op.node_id is not None:
            if not is_identifier(op.node_id):
                raise PatchError(f"节点 ID 必须是合法标识符：{op.node_id!r}")
            if op.node_id in existing_ids:
                raise PatchError(f"节点 ID 已存在：{op.node_id}")
            nid = op.node_id
        else:
            seq = 1
            while f"n_node_{seq}" in existing_ids:
                seq += 1
            nid = f"n_node_{seq}"
        source = NodeSource(
            x=op.x, y=op.y, color=op.color,
            class_id=op.class_id, class_label=op.class_label,
            business_type=op.business_type or op.class_label,
            ontology_status="bound" if op.class_id else ("custom" if op.class_label else "unbound"),
        )
        et = op.execution_type
        cfg: dict[str, Any] = {}
        if et is ExecutionType.rule:
            cfg["rule"] = RuleConfig(description="")
        elif et is ExecutionType.agent:
            cfg["agent"] = AgentConfig(instruction=f"你负责流程步骤「{name}」。\n请根据用户输入与上下文给出简洁、准确的答复。",
                                       reads=[], writes=["reply"])
        elif et is ExecutionType.human:
            cfg["human"] = HumanConfig(title=f"请确认：{name}", show_fields=[])
        node = SpecNode(id=nid, name=name, execution_type=et, source=source, needs_review=True, **cfg)
        nodes.append(node)
        for key in cfg:
            result.auto_drafted.append(f"nodes.{nid}.{key}.")
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"nodes": nodes})})

    if isinstance(op, DeleteNode):
        i = _find_node(nodes, op.node_id)
        if len(nodes) <= 1:
            raise PatchError("流程至少需要保留 1 个节点，不能删除最后一个节点")
        remaining_ids = {n.id for n in nodes if n.id != op.node_id}
        new_entry = spec.graph.entry
        if spec.graph.entry == op.node_id:
            if not op.new_entry or op.new_entry not in remaining_ids:
                raise PatchError("正在删除当前入口节点，请同时指定一个有效的替代入口节点（new_entry）")
            new_entry = op.new_entry
        nodes.pop(i)
        edges = [e for e in edges if e.source != op.node_id and e.target != op.node_id]
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"entry": new_entry, "nodes": nodes, "edges": edges})})

    if isinstance(op, AddEdge):
        src_idx = _find_node(nodes, op.source)
        _find_node(nodes, op.target)
        if op.source == op.target:
            raise PatchError("不允许节点连接到自身")
        src_node = nodes[src_idx]
        existing_outs = [e for e in edges if e.source == op.source]
        existing_ids = {e.id for e in edges}
        if op.edge_id is not None:
            if not is_identifier(op.edge_id):
                raise PatchError(f"边 ID 必须是合法标识符：{op.edge_id!r}")
            if op.edge_id in existing_ids:
                raise PatchError(f"边 ID 已存在：{op.edge_id}")
            eid = op.edge_id
        else:
            base_id = f"e_{op.source}__{op.target}"
            eid = base_id if base_id not in existing_ids else ""
            if not eid:
                seq = 2
                while f"{base_id}_{seq}" in existing_ids:
                    seq += 1
                eid = f"{base_id}_{seq}"
        if op.kind is not None:
            kind = op.kind
        elif src_node.execution_type is ExecutionType.api:
            kind = EdgeKind.outcome
        elif existing_outs:
            kind = EdgeKind.decision
        else:
            kind = EdgeKind.sequence
        condition: str | None = None
        is_default = bool(op.is_default)
        outcome: str | None = None
        if kind is EdgeKind.decision:
            if op.condition:
                _check_expr(op.condition, "决策条件")
                condition = op.condition.strip()
                is_default = False
            # 若源节点原本只有 1 条顺序边，新增分支时自动将旧顺序边升级为兜底决策边，保持出边类型一致
            if existing_outs and all(e.kind is EdgeKind.sequence for e in existing_outs):
                edges = [
                    e.model_copy(update={"kind": EdgeKind.decision, "is_default": True, "condition": None})
                    if e.source == op.source and e.kind is EdgeKind.sequence else e
                    for e in edges
                ]
        elif kind is EdgeKind.outcome:
            if op.outcome is not None:
                if op.outcome not in API_OUTCOMES:
                    raise PatchError(f"接口结果只能是 {list(API_OUTCOMES)}：{op.outcome!r}")
                outcome = op.outcome
            else:
                used_outcomes = {e.outcome for e in existing_outs if e.outcome}
                outcome = next((o for o in ("success", "not_found", "error", "auth_error", "client_error")
                                if o not in used_outcomes), None)
            is_default = False
        else:
            is_default = False
        edge = SpecEdge(id=eid, source=op.source, target=op.target, kind=kind,
                        condition=condition, is_default=is_default, outcome=outcome, label=op.label)
        edges.append(edge)
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"edges": edges})})

    if isinstance(op, DeleteEdge):
        i = _find_edge(edges, op.edge_id)
        edges.pop(i)
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"edges": edges})})

    if isinstance(op, UpdateEdge):
        i = _find_edge(edges, op.edge_id)
        data = edges[i].model_dump(mode="json")
        fields_set = op.model_fields_set
        if op.source is not None:
            _find_node(nodes, op.source)
            data["source"] = op.source
        if op.target is not None:
            _find_node(nodes, op.target)
            data["target"] = op.target
        if data["source"] == data["target"]:
            raise PatchError("不允许节点连接到自身")
        if op.kind is not None:
            data["kind"] = op.kind.value
            if op.kind is EdgeKind.outcome:
                data.update(condition=None, is_default=False)
            elif op.kind is EdgeKind.decision:
                data["outcome"] = None
            else:
                data.update(condition=None, is_default=False, outcome=None)
        kind = EdgeKind(data["kind"])
        if "condition" in fields_set:
            if op.condition:
                if kind is not EdgeKind.decision:
                    raise PatchError("只有决策边可以设置条件")
                _check_expr(op.condition, "决策条件")
                data["condition"] = op.condition.strip()
                data["is_default"] = False if "is_default" not in fields_set else data["is_default"]
            else:
                data["condition"] = None
        if op.is_default is not None:
            if op.is_default and kind is not EdgeKind.decision:
                raise PatchError("只有决策边可以设为兜底")
            data["is_default"] = op.is_default
            if op.is_default:
                data["condition"] = None
        if "outcome" in fields_set:
            if op.outcome is not None and kind is not EdgeKind.outcome:
                raise PatchError("只有结果边可以设置接口结果")
            if op.outcome is not None and op.outcome not in API_OUTCOMES:
                raise PatchError(f"接口结果只能是 {list(API_OUTCOMES)}：{op.outcome!r}")
            data["outcome"] = op.outcome
        if "label" in fields_set:
            data["label"] = op.label
        edges[i] = SpecEdge.model_validate(data)
        return spec.model_copy(update={"graph": spec.graph.model_copy(update={"edges": edges})})

    raise PatchError(f"不支持的补丁操作：{type(op).__name__}")


def _merge_config(cfg: str, current: dict[str, Any] | None, changes: dict[str, Any], spec: AgentSpec,
                  node: SpecNode) -> dict[str, Any]:
    data = dict(current or {})
    if cfg == "rule":
        if "assignments" in changes and changes["assignments"] is not None:
            for a in changes["assignments"]:
                _check_writable_field_name(a.field, "规则赋值")
                _check_expr(a.expr, f"规则 {a.field} 的")
            data["assignments"] = [a.model_dump(exclude_none=True) for a in changes["assignments"]]
        if changes.get("description") is not None:
            data["description"] = changes["description"]
        if changes.get("on_error") is not None:
            data["on_error"] = changes["on_error"]
        return data
    if cfg == "api":
        if not data and not (changes.get("capability") and changes.get("operation_id")):
            raise PatchError(f"节点「{node.name}」还没有接口绑定：请同时给出 capability 与 operation_id")
        old_target = (data.get("capability"), data.get("operation_id"))
        for key in ("capability", "operation_id"):
            if changes.get(key):
                data[key] = changes[key]
        for key in ("path_params", "query_params"):
            if key in changes:
                mapping = dict(changes[key] or {})
                _check_mapping(mapping, "路径" if key == "path_params" else "查询")
                data[key] = mapping
        if (data.get("capability"), data.get("operation_id")) != old_target:
            _remap_for_new_operation(data, changes, spec)
        if "result_field" in changes:
            value = changes["result_field"] or None
            if value is not None:
                _check_writable_field_name(value, "接口结果")
            data["result_field"] = value
        if changes.get("timeout_s") is not None:
            data["timeout_s"] = changes["timeout_s"]
        return data
    if cfg == "agent":
        if not data and not changes.get("instruction"):
            raise PatchError(f"节点「{node.name}」还没有 Agent 配置：请给出 instruction")
        for key in ("reads", "writes"):
            if changes.get(key) is not None:
                checker = _check_writable_field_name if key == "writes" else _check_field_name
                for name in changes[key]:
                    checker(name, "Agent 写入" if key == "writes" else "Agent 读取")
                data[key] = list(dict.fromkeys(changes[key]))
        for key in ("instruction", "max_attempts"):
            if changes.get(key) is not None:
                data[key] = changes[key]
        data.setdefault("writes", ["reply"])
        return data
    # human
    data.setdefault("title", f"请确认：{node.name}")
    if changes.get("show_fields") is not None:
        for name in changes["show_fields"]:
            _check_field_name(name, "人工确认展示")
        data["show_fields"] = list(dict.fromkeys(changes["show_fields"]))
    if changes.get("title"):
        data["title"] = changes["title"]
    if changes.get("decision_field"):
        _check_writable_field_name(changes["decision_field"], "人工确认结果")
        data["decision_field"] = changes["decision_field"]
    return data


def _remap_for_new_operation(data: dict[str, Any], changes: dict[str, Any], spec: AgentSpec) -> None:
    """换绑接口操作且未显式给出参数映射时：保留新操作仍有的参数映射，必填路径参数按同名已声明字段补齐。"""
    cap = spec.capability(data.get("capability") or "")
    op = cap.operation(data.get("operation_id") or "") if cap else None
    if op is None:
        return  # 能力 / 操作尚不存在（可能同一补丁稍后才 upsert），交给缺口引擎提示
    declared = {f.name for f in spec.state_fields}
    if "path_params" not in changes:
        old = data.get("path_params") or {}
        data["path_params"] = {p: old.get(p, p) for p in op.path_params if p in old or p in declared}
    if "query_params" not in changes:
        old = data.get("query_params") or {}
        data["query_params"] = {p: old[p] for p in op.query_params if p in old}


def apply_patch(spec: AgentSpec, ops: list[Any], *, ir: WorkflowIR | None = None) -> PatchResult:
    """原子应用一组补丁，返回新 Spec 与变更摘要；任一操作失败抛 :class:`PatchError`。"""
    if len(ops) > MAX_OPS_PER_PATCH:
        raise PatchError(f"单次补丁最多 {MAX_OPS_PER_PATCH} 个操作")
    result = PatchResult(spec=spec)
    current = spec
    for index, op in enumerate(ops):
        label = op_label(current, op)
        try:
            current = _apply_one(current, op, ir, result)
        except PatchError as exc:
            raise PatchError(exc.reason, index) from None
        except ValidationError as exc:
            err = exc.errors()[0]
            raise PatchError(f"字段不合法：{err['loc']} {err['msg']}", index) from None
        result.labels.append(label)
    try:  # 全量复核（字段约束、明文凭证拦截等）
        current = AgentSpec.model_validate(current.model_dump(mode="json"))
    except ValidationError as exc:
        err = exc.errors()[0]
        raise PatchError(f"补丁后的 Spec 不合法：{err['loc']} {err['msg']}") from None
    except ValueError as exc:
        raise PatchError(f"补丁后的 Spec 不合法：{exc}") from None
    result.spec = current
    result.changed = changed_paths(spec, current)
    return result


# ---------------------------------------------------------------------------
# 类型切换影响预览
# ---------------------------------------------------------------------------
@dataclass
class TypeChangePreview:
    node_id: str
    node_name: str
    from_type: str
    to_type: str
    cleared: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    inputs_before: list[str] = field(default_factory=list)
    inputs_after: list[str] = field(default_factory=list)
    outputs_before: list[str] = field(default_factory=list)
    outputs_after: list[str] = field(default_factory=list)
    affected_edges: list[dict[str, str]] = field(default_factory=list)
    downstream_readers: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _describe_config(node: SpecNode) -> list[str]:
    et = node.execution_type
    if et is ExecutionType.api and node.api:
        a = node.api
        items = [f"接口绑定 {a.capability}.{a.operation_id}"]
        items += [f"参数映射 {p} ← {e}" for p, e in {**a.path_params, **a.query_params}.items()]
        if a.result_field:
            items.append(f"结果字段 {a.result_field}")
        items.append(f"超时 {a.timeout_s:g} 秒")
        return items
    if et is ExecutionType.rule and node.rule:
        rule = node.rule
        return [f"规则赋值 {x.field} = {x.expr}" + ("（可空）" if x.nullable else "")
                + (f"（异常策略 {rule.effective_on_error(x)}）" if rule.effective_on_error(x) != "halt" else "")
                for x in rule.assignments] or ["规则（无赋值，仅分流）"]
    if et is ExecutionType.agent and node.agent:
        return ["Agent 提示词", f"读取 {node.agent.reads or '—'}", f"写入 {node.agent.writes or '—'}"]
    if et is ExecutionType.human and node.human:
        return [f"人工确认「{node.human.title}」", f"展示字段 {node.human.show_fields or '—'}"]
    return []


def _edge_desc(e: SpecEdge) -> str:
    if e.kind is EdgeKind.outcome:
        return f"结果边（{e.outcome or '未识别结果'}）"
    if e.kind is EdgeKind.decision:
        return "兜底边" if e.is_default else (f"决策边（{e.condition}）" if e.condition else "决策边（缺条件）")
    return "顺序边"


def preview_type_change(spec: AgentSpec, node_id: str, to: ExecutionType | str, *,
                        ir: WorkflowIR | None = None) -> TypeChangePreview:
    to = ExecutionType(to)
    before = spec.graph.node(node_id)
    after_spec = apply_patch(spec, [SetNodeExecutionType(node_id=node_id, execution_type=to)], ir=ir).spec
    after = after_spec.graph.node(node_id)
    rb, wb = node_io(before)
    ra, wa = node_io(after)
    preview = TypeChangePreview(
        node_id=node_id, node_name=before.name, from_type=before.execution_type.value, to_type=to.value,
        cleared=_describe_config(before) if before.execution_type is not to else [],
        added=_describe_config(after) if before.execution_type is not to else [],
        inputs_before=rb, inputs_after=ra, outputs_before=wb, outputs_after=wa)
    old_edges = {e.id: e for e in spec.graph.out_edges(node_id)}
    for e in after_spec.graph.out_edges(node_id):
        o = old_edges[e.id]
        if _edge_desc(o) != _edge_desc(e):
            preview.affected_edges.append({"edge_id": e.id, "target": _node_name(spec, e.target),
                                           "before": _edge_desc(o), "after": _edge_desc(e)})
    lost = set(wb) - set(wa)
    for n in spec.graph.nodes:
        if n.id == node_id:
            continue
        needed = sorted(set(node_io(n)[0]) & lost)
        if needed:
            preview.downstream_readers.append({"node_id": n.id, "node_name": n.name, "fields": needed})
    if to is ExecutionType.api and after.api is None:
        preview.warnings.append("没有在已绑定的 OpenAPI 能力里找到上游“接口名称”对应的操作：切换后需要补接口绑定（可转开发待办）")
    if to is ExecutionType.agent:
        preview.warnings.append("Agent 节点会调用大模型：提示词为自动草稿，需要审核；能用规则解决的判断建议保持规则节点")
    if preview.downstream_readers:
        preview.warnings.append("切换后不再写入 " + "、".join(sorted(lost)) + "，下游节点读取这些字段时将拿到空值")
    if any(x["after"] == "决策边（缺条件）" for x in preview.affected_edges):
        preview.warnings.append("部分出边变为决策边，需要补充分流条件")
    return preview
