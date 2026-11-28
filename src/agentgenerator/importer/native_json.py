"""上游原生流程图 JSON 导入器（主路径）：宽进严出，绝不回写上游文件。"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import deque
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agentgenerator.compiler.runtime_lib.expr import ExprError, compile_expr
from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import (
    EdgeKind,
    ExecutionSuggestion,
    ExecutionType,
    IREdge,
    IRNode,
    OntologyLink,
    OntologyStatus,
    Position,
    RawEdge,
    RawNode,
    RawWorkflow,
    StructuralRole,
    WorkflowIR,
)

__all__ = [
    "WorkflowImportError",
    "import_workflow_json",
    "classify_selected_object",
    "canonical_source_hash",
    "suggest_spec_node_id",
    "OUTCOME_VOCAB",
]

CUSTOM_OBJECT_MARKERS = {"自定义", "custom"}
ENTRY_KINDS = {"start", "entry", "begin", "开始"}
ENTRY_ROLES = {"entry", "start", "initial", "source", "开始"}
TERMINAL_KINDS = {"end", "terminal", "结束"}
DECISION_KINDS = {"decision", "gateway", "condition", "branch", "judge", "rule", "判断", "分支"}

OUTCOME_VOCAB: dict[str, set[str]] = {
    "success": {"success", "ok", "成功", "查到", "查询成功", "200"},
    "not_found": {"not_found", "notfound", "查无此单", "查无", "未找到", "不存在", "无记录", "查无记录", "404"},
    "auth_error": {"auth_error", "鉴权失败", "未授权", "认证失败", "401", "403"},
    "error": {"error", "fail", "failed", "failure", "失败", "接口报错", "报错", "异常", "超时", "timeout"},
}
DEFAULT_EDGE_VOCAB = {"否则", "其他", "其它", "默认", "else", "default", "otherwise"}

EXECUTION_HINT_KEYS = ("执行方式", "execution_type", "节点类型")
EXECUTION_HINT_VALUES: dict[str, ExecutionType] = {
    "rule": ExecutionType.rule, "规则": ExecutionType.rule, "条件": ExecutionType.rule,
    "api": ExecutionType.api, "接口": ExecutionType.api,
    "agent": ExecutionType.agent, "大模型": ExecutionType.agent, "智能体": ExecutionType.agent,
    "human": ExecutionType.human, "人工": ExecutionType.human, "人工确认": ExecutionType.human,
}
API_HINT_KEYS = ("接口名称", "operation_id", "operationId", "api", "接口")
HUMAN_NAME_HINTS = ("人工", "审批", "复核", "确认")
RULE_NAME_HINTS = ("判断", "校验规则", "是否", "分流", "测算", "计算")

_TRUNCATION_TAIL = set("的、，,和与及或在对于被将把从向")
_CLAUSE_START = ("若", "如", "凡", "在", "被保险人", "投保人", "本合同")


class WorkflowImportError(ValueError):
    """无法导入（不是 JSON 对象 / 缺少 nodes 等致命问题）。携带结构化诊断。"""

    def __init__(self, message: str, diagnostics: list[Diagnostic] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or [Diagnostic(level="error", code="import_failed", message=message)]


def classify_selected_object(value: Any) -> OntologyStatus:
    if value is None or (isinstance(value, str) and not value.strip()):
        return OntologyStatus.unbound
    if isinstance(value, str) and value.strip() in CUSTOM_OBJECT_MARKERS:
        return OntologyStatus.custom
    return OntologyStatus.bound


def _looks_truncated(label: str | None) -> bool:
    if not label:
        return False
    text = label.strip()
    return len(text) >= 12 and (text[-1] in _TRUNCATION_TAIL or text.startswith(_CLAUSE_START))


def _condition_hint(label: str) -> str | None:
    """标签是可执行的条件表达式（含比较/逻辑运算）时才作为条件候选；裸词如“进度查询”只是业务描述。"""
    try:
        tree = compile_expr(label)
    except ExprError:
        return None
    return label if isinstance(tree.body, (ast.Compare, ast.BoolOp, ast.UnaryOp, ast.Call)) else None


def _norm(text: str | None) -> str:
    return (text or "").strip().lower()


def _suggest_execution(node: RawNode, name: str) -> ExecutionSuggestion:
    props = node.properties.model_dump()
    extras = node.properties.model_extra or {}
    for key in EXECUTION_HINT_KEYS:
        value = extras.get(key) or props.get(key)
        if isinstance(value, str) and value.strip().lower() in EXECUTION_HINT_VALUES:
            return ExecutionSuggestion(type=EXECUTION_HINT_VALUES[value.strip().lower()], confidence="high",
                                       reason=f"上游属性「{key}」= {value}")
    for key in API_HINT_KEYS:
        value = extras.get(key)
        if isinstance(value, str) and value.strip():
            return ExecutionSuggestion(type=ExecutionType.api, confidence="high",
                                       reason=f"上游属性「{key}」= {value}，可匹配 OpenAPI operationId")
    if any(h in name for h in HUMAN_NAME_HINTS) and "人工" in name:
        return ExecutionSuggestion(type=ExecutionType.human, confidence="medium", reason=f"节点名「{name}」含人工确认语义")
    kind = _norm(node.properties.kind)
    role = _norm(node.properties.role)
    if kind in DECISION_KINDS or role in DECISION_KINDS:
        return ExecutionSuggestion(type=ExecutionType.rule, confidence="medium",
                                   reason=f"结构角色 kind={node.properties.kind} role={node.properties.role} 为判断/分支")
    if any(h in name for h in RULE_NAME_HINTS):
        return ExecutionSuggestion(type=ExecutionType.rule, confidence="low", reason=f"节点名「{name}」含判断/计算语义")
    if any(h in name for h in HUMAN_NAME_HINTS):
        return ExecutionSuggestion(type=ExecutionType.human, confidence="low", reason=f"节点名「{name}」含确认/审批语义")
    return ExecutionSuggestion(type=ExecutionType.agent, confidence="low",
                               reason="无明确规则/接口/人工线索，默认作为受控 Agent 节点，待人确认")


def _outcome_of(text: str | None) -> str | None:
    t = _norm(text)
    if not t:
        return None
    for outcome, vocab in OUTCOME_VOCAB.items():
        if t in vocab:
            return outcome
    return None


def canonical_source_hash(data: Any) -> str:
    """源 JSON 的规范化 SHA-256：键排序、紧凑分隔符、UTF-8（不转义中文）。

    无论经文件、JSON 文本、bytes 还是 API dict 导入同一份 JSON，哈希都一致（不受缩进 / 键顺序 / BOM 影响）。
    """
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load(source: Any) -> tuple[Any, str, str | None]:
    """返回 (解析后的数据, 规范化 SHA-256, 源路径)。"""
    path: str | None = None
    if isinstance(source, dict):
        data: Any = source
    else:
        if isinstance(source, Path) or (isinstance(source, str) and not source.lstrip().startswith(("{", "["))):
            path = str(source)
            try:
                raw = Path(source).read_bytes()
            except OSError as exc:
                raise WorkflowImportError(f"无法读取文件: {exc}") from None
        elif isinstance(source, str):
            raw = source.encode("utf-8")
        elif isinstance(source, (bytes, bytearray)):
            raw = bytes(source)
        else:
            raise WorkflowImportError(f"不支持的输入类型: {type(source).__name__}")
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowImportError(f"不是合法的 JSON: {exc}") from None
    try:
        digest = canonical_source_hash(data)
    except (TypeError, ValueError) as exc:
        raise WorkflowImportError(f"无法规范化 JSON（含不可序列化的值）: {exc}") from None
    return data, digest, path


def import_workflow_json(source: str | Path | bytes | dict) -> WorkflowIR:
    """导入上游原生 JSON（文件路径 / JSON 文本 / bytes / dict），返回 Workflow IR 及结构化诊断。"""
    data, digest, path = _load(source)
    if not isinstance(data, dict):
        raise WorkflowImportError("顶层必须是 JSON 对象")
    if "nodes" not in data or not isinstance(data.get("nodes"), list):
        raise WorkflowImportError("缺少必填字段 nodes（必须是数组）")
    try:
        wf = RawWorkflow.model_validate(data)
    except ValidationError as exc:
        raise WorkflowImportError(f"顶层字段格式错误: {exc.errors()[0]['msg']}") from None

    diags: list[Diagnostic] = []

    def diag(level: str, code: str, message: str, node: str | None = None, edge: str | None = None) -> None:
        diags.append(Diagnostic(level=level, code=code, message=message, node_id=node, edge_id=edge))  # type: ignore[arg-type]

    # ---- 节点 -------------------------------------------------------------
    nodes: list[IRNode] = []
    seen: set[str] = set()
    step_keys: dict[str, str] = {}
    for index, raw_node in enumerate(wf.nodes):
        if not isinstance(raw_node, dict):
            diag("error", "node_invalid", f"第 {index} 个节点不是对象，已跳过")
            continue
        try:
            rn = RawNode.model_validate(raw_node)
        except ValidationError as exc:
            diag("error", "node_invalid", f"第 {index} 个节点格式错误（{exc.errors()[0]['loc']}: {exc.errors()[0]['msg']}），已跳过")
            continue
        if rn.id in seen:
            diag("error", "node_id_duplicate", f"节点 ID 重复，保留第一个: {rn.id}", node=rn.id)
            continue
        seen.add(rn.id)
        p = rn.properties
        name = (p.name or rn.label or p.ins_name or p.step_key or rn.id).strip()
        ontology = OntologyLink(status=classify_selected_object(p.selectedObjectId),
                                selected_object_id=p.selectedObjectId or None,
                                class_id=p.classId, class_label=p.classLabel)
        truncated = _looks_truncated(rn.label)
        reasons: list[str] = []
        if p.accepted is False:
            reasons.append("上游 accepted=false：节点尚未被采纳，需人工确认")
        if ontology.status is OntologyStatus.unbound:
            reasons.append("selectedObjectId 为空：待关联本体")
        if truncated:
            reasons.append("label 疑似被截断的条款原文：已保留出处，需确认规范步骤名")
        if p.step_key:
            if p.step_key in step_keys:
                diag("warning", "step_key_duplicate", f"step_key 重复: {p.step_key}", node=rn.id)
            step_keys.setdefault(p.step_key, rn.id)
        else:
            diag("warning", "step_key_missing", "节点缺少 step_key", node=rn.id)
        if rn.x is None or rn.y is None:
            diag("info", "position_missing", "节点缺少坐标，画布将自动排版", node=rn.id)
        execution = _suggest_execution(rn, name)
        if execution.confidence == "low":
            reasons.append(f"执行方式初判把握较低（{execution.type.value}）：{execution.reason}")
        nodes.append(IRNode(
            id=rn.id,
            step_key=p.step_key,
            name=name,
            raw_label=rn.label,
            ins_name=p.ins_name,
            label_truncated=truncated,
            business_type=rn.type,
            structural_role=StructuralRole(kind=p.kind, role=p.role),
            execution=execution,
            ontology=ontology,
            accepted=p.accepted,
            needs_review=bool(reasons),
            review_reasons=reasons,
            position=Position(x=rn.x, y=rn.y) if rn.x is not None and rn.y is not None else None,
            color=rn.color,
            extension_id=rn.extension_id,
            properties=p.model_dump(exclude_unset=True) | dict(p.model_extra or {}),
            raw=raw_node,
        ))
    if not nodes:
        diag("error", "workflow_empty", "流程中没有可用节点")
    node_ids = {n.id for n in nodes}
    exec_type = {n.id: n.execution.type for n in nodes}

    # ---- 边 ---------------------------------------------------------------
    parsed_edges: list[tuple[str, RawEdge, dict]] = []
    seen_edges: set[str] = set()
    for index, raw_edge in enumerate(wf.edges or []):
        if not isinstance(raw_edge, dict):
            diag("error", "edge_invalid", f"第 {index} 条边不是对象，已跳过")
            continue
        try:
            re_ = RawEdge.model_validate(raw_edge)
        except ValidationError as exc:
            diag("error", "edge_invalid", f"第 {index} 条边格式错误（{exc.errors()[0]['loc']}），已跳过")
            continue
        edge_id = re_.id or f"edge-{index}"
        if edge_id in seen_edges:
            diag("warning", "edge_id_duplicate", f"边 ID 重复: {edge_id}，已重命名", edge=edge_id)
            edge_id = f"{edge_id}#{index}"
        seen_edges.add(edge_id)
        src, dst = re_.source_cell(), re_.target_cell()
        dangling = [x for x in (src, dst) if x not in node_ids]
        if dangling:
            diag("error", "edge_dangling", f"悬空边：端点 {dangling} 不存在，已排除", edge=edge_id)
            continue
        if src == dst:
            diag("warning", "edge_self_loop", "自环边", edge=edge_id, node=src)
        parsed_edges.append((edge_id, re_, raw_edge))

    out_count: dict[str, int] = {}
    for _, re_, _ in parsed_edges:
        out_count[re_.source_cell()] = out_count.get(re_.source_cell(), 0) + 1

    edges: list[IREdge] = []
    for edge_id, re_, raw_edge in parsed_edges:
        src = re_.source_cell()
        label = (re_.label or "").strip() or None
        port = re_.source_port()
        outcome = condition = None
        is_default = False
        if exec_type[src] is ExecutionType.api:
            outcome = _outcome_of(port) or _outcome_of(label)
            if outcome:
                kind = EdgeKind.outcome
            elif label:
                kind = EdgeKind.decision
                condition = _condition_hint(label)
                diag("warning", "api_edge_condition",
                     f"接口节点出边带业务条件「{label}」：结果边应只区分成功/查无/报错，建议在其后插入规则节点",
                     edge=edge_id, node=src)
            elif out_count[src] == 1:
                kind, outcome = EdgeKind.outcome, "success"
                diag("info", "api_edge_assumed_success", "接口节点唯一出边无标签，默认视为成功出口", edge=edge_id, node=src)
            else:
                kind = EdgeKind.outcome
                diag("warning", "api_edge_outcome_unknown", "接口节点出边无法识别结果类型", edge=edge_id, node=src)
        else:
            if label and _norm(label) in DEFAULT_EDGE_VOCAB:
                kind, is_default = EdgeKind.decision, True
            elif label:
                kind = EdgeKind.decision
                condition = _condition_hint(label)
            elif out_count[src] == 1:
                kind = EdgeKind.sequence
            else:
                kind = EdgeKind.decision
                diag("warning", "decision_edge_unlabeled", "多出边节点存在无标签的边，需确认分流条件", edge=edge_id, node=src)
        edges.append(IREdge(
            id=edge_id, source=src, target=re_.target_cell(),
            source_port=port, target_port=re_.target_port(), label=label,
            kind_hint=kind, outcome_hint=outcome, condition_hint=condition, is_default_hint=is_default,
            raw=raw_edge,
        ))

    # ---- 入口推断与可达性 ---------------------------------------------------
    explicit = [n.id for n in nodes
                if _norm(n.structural_role.kind) in ENTRY_KINDS or _norm(n.structural_role.role) in ENTRY_ROLES]
    inferred = False
    if explicit:
        entries = explicit
    else:
        indegree = {n.id: 0 for n in nodes}
        for e in edges:
            if e.source != e.target:
                indegree[e.target] += 1
        entries = [n.id for n in nodes if indegree[n.id] == 0]
        inferred = True
        if entries:
            diag("info", "entry_inferred", f"无显式入口，按 0 入度推断入口: {entries}")
    if nodes and not entries:
        diag("error", "entry_missing", "无法确定入口节点（所有节点都有入边，可能成环）")
    if len(entries) > 1:
        diag("warning", "entry_multiple", f"存在多个入口候选，需人工确认: {entries}")

    if entries:
        adjacency: dict[str, list[str]] = {}
        for e in edges:
            adjacency.setdefault(e.source, []).append(e.target)
        reached, queue = set(entries), deque(entries)
        while queue:
            for nxt in adjacency.get(queue.popleft(), []):
                if nxt not in reached:
                    reached.add(nxt)
                    queue.append(nxt)
        for n in nodes:
            if n.id not in reached:
                diag("warning", "node_unreachable", f"节点「{n.name}」从入口不可达", node=n.id)

    for n in nodes:
        if _norm(n.structural_role.kind) in TERMINAL_KINDS and out_count.get(n.id):
            diag("info", "terminal_has_out_edges", f"终点节点「{n.name}」仍有出边", node=n.id)
        if n.accepted is False:
            diag("warning", "node_not_accepted", f"节点「{n.name}」上游未采纳（accepted=false），已导入并标记待审核", node=n.id)

    known_top = set(RawWorkflow.model_fields)
    return WorkflowIR(
        workflow_id=wf.workflow_id or None,
        name=wf.name,
        description=wf.description,
        created_at=wf.created_at or None,
        last_updated=wf.last_updated or None,
        canvas_revision=wf.canvas_revision,
        source_hash=digest,
        source_path=path,
        nodes=nodes,
        edges=edges,
        entry_node_ids=entries,
        entry_inferred=inferred,
        diagnostics=diags,
        extra={k: v for k, v in data.items() if k not in known_top},
    )


_ASCII_STEP_KEY = re.compile(r"^[A-Za-z0-9_]+$")


def _short_hash(text: str, length: int = 8) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def suggest_spec_node_id(step_key: str | None, node_id: str) -> str:
    """确定性的 Spec 节点 ID（只取决于该节点自身，不依赖导入顺序）。

    - step_key 是纯 ASCII 标识符字符（如 ``cpic_s1``）：``n_<step_key 小写>``；
    - step_key 为空或含中文等非 ASCII 字符：``n_[ASCII 片段_]<节点 UUID 的 8 位短哈希>``，
      不再生成 ``n_____`` 这类不可读且易冲突的 ID。
    """
    key = (step_key or "").strip()
    if key and _ASCII_STEP_KEY.match(key):
        return "n_" + key.lower()
    slug = re.sub(r"_+", "_", re.sub(r"[^0-9a-z_]", "_", key.lower())).strip("_")
    return "n_" + (f"{slug}_" if slug else "") + _short_hash(node_id)
