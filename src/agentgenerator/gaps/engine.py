"""确定性缺口检查引擎：扫描 AgentSpec + WorkflowIR + 试调记录 + 开发待办，输出结构化缺口清单。

缺口由规则程序算出来（同样的输入永远得到同样的输出），AI 只负责解释、排序与追问。
每个缺口有稳定的 ``gap_id``（``<code>:<目标>``），开发待办据此与缺口关联、自动闭环。

严重程度：
- ``blocking``：编译发布前必须解决（含全部 Spec 校验错误）；
- ``warning``：可以编译试跑，但上线前应处理（如接口未试调、提示词仍是草稿）。

另外计算**上游纠错率**（阶段 2 被修改的节点 + 边 ÷ 导入总节点 + 边），超过阈值时给出降级止损提醒。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Collection, Iterable, Mapping

from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import EdgeKind, ExecutionType, OntologyStatus, WorkflowIR
from agentgenerator.models.spec import AgentSpec, SpecNode, validate_spec
from agentgenerator.models.workbench import (
    CorrectionRate,
    DevTicket,
    FieldMeta,
    Gap,
    GapReport,
    VerificationRecord,
)
from agentgenerator.openapi_client import OpenAPIDoc
from agentgenerator.patching.analysis import api_hashes, node_io
from agentgenerator.patching.engine import ir_node_for, upstream_operation_id

__all__ = ["compute_gaps", "correction_rate", "latest_verification", "verification_state",
           "DEFAULT_CORRECTION_THRESHOLD", "DRAFT_PROMPT_MARK"]

DEFAULT_CORRECTION_THRESHOLD = 0.35
DRAFT_PROMPT_MARK = "请根据用户输入与上下文给出简洁、准确的答复。"
_TYPE_LABEL = {"rule": "规则", "api": "接口", "agent": "Agent", "human": "人工"}

# Spec 校验诊断 → (缺口 code, 负责人, 标题, 建议动作)。负责人为 None 时按所在节点类型推断。
_DIAG_MAP: dict[str, tuple[str, str | None, str, str]] = {
    "source_import_error": ("source_import_error", "business", "上游流程图存在结构错误",
                            "联系上游修正流程图 JSON（如悬空边）后重新导入"),
    "bot_name_invalid": ("bot_name_invalid", "business", "Bot 标识不合法", "在顶部 Bot 设置里改成英文字母开头的标识"),
    "entry_missing": ("entry_missing", "business", "流程入口不存在", "在画布中选择入口节点并设为入口"),
    "node_unreachable": ("node_unreachable", "business", "节点从入口不可达", "确认连线是否缺失，或把该节点从流程中移除"),
    "decision_condition_missing": ("decision_condition_missing", "business", "分流条件缺失",
                                   "为这条决策边填写条件表达式，或设为兜底边"),
    "decision_default_multiple": ("decision_default_multiple", "business", "兜底边重复", "只保留一条兜底边"),
    "sequence_ambiguous": ("sequence_ambiguous", "business", "多条出边却是无条件顺序边", "把这些边改成决策边并填写条件"),
    "api_decision_edge": ("api_decision_edge", "business", "接口节点出边带业务条件",
                          "接口节点只按“成功 / 查无 / 报错”分叉，业务条件放到其后的规则节点"),
    "outcome_invalid": ("outcome_unmapped", "business", "接口结果边未对应结果类型",
                        "为这条结果边选择 success / not_found / auth_error / client_error / error"),
    "outcome_duplicate": ("outcome_duplicate", "business", "接口结果边重复", "同一种接口结果只能有一条出边"),
    "outcome_edge_on_non_api": ("outcome_edge_on_non_api", "business", "非接口节点带结果边",
                                "把出边改成决策边 / 顺序边，或把节点切换为接口节点"),
    "node_config_missing": ("node_config_missing", None, "节点缺少配置", "补齐该类型节点的配置"),
    "capability_missing": ("api_binding_missing", "dev", "接口未绑定", "导入 OpenAPI 后绑定接口，或转开发待办"),
    "operation_missing": ("api_binding_missing", "dev", "接口操作不存在", "重新选择 OpenAPI 中存在的操作"),
    "path_param_unmapped": ("api_param_unmapped", "dev", "接口必填参数未映射", "为必填路径参数指定来源字段"),
    "param_unknown": ("api_param_unknown", "dev", "映射了接口不存在的参数", "删除多余的参数映射"),
    "api_method_not_allowed": ("api_method_not_allowed", "dev", "当前阶段只允许只读接口",
                               "M2 只能绑定 GET / HEAD 接口；写操作在 M3 加人工确认后开放"),
    "capability_host_not_allowed": ("capability_host_not_allowed", "dev", "接口地址不在出站白名单",
                                    "改用白名单内的地址，或由管理员在 OUTBOUND_ALLOWED_HOSTS 中放行"),
    "capability_url_invalid": ("capability_url_invalid", "dev", "接口地址不合法", "填写 http(s) 绝对地址"),
    "secret_ref_missing": ("secret_ref_missing", "dev", "Bearer 鉴权缺少凭证引用", "为该能力设置 secret_ref"),
    "secret_ref_invalid": ("secret_ref_invalid", "dev", "凭证引用名不合法", "使用环境变量风格的名字，如 CPIC_API_TOKEN"),
    "expr_invalid": ("expr_invalid", None, "表达式不合法", "修正表达式语法"),
    "expr_unknown_field": ("expr_unknown_field", None, "表达式引用了未声明字段", "先声明字段，或改用已有字段"),
    "field_undeclared": ("field_undeclared", None, "引用了未声明字段", "在字段目录中声明该字段，或改用已有字段"),
}


def _owner_for_node(spec: AgentSpec, node_id: str | None) -> str:
    if not node_id:
        return "business"
    try:
        return "dev" if spec.graph.node(node_id).execution_type is ExecutionType.api else "business"
    except KeyError:
        return "dev"


# ---------------------------------------------------------------------------
# 试调记录
# ---------------------------------------------------------------------------
def latest_verification(records: Iterable[VerificationRecord], node_id: str) -> VerificationRecord | None:
    latest = None
    for r in records:
        if r.node_id == node_id:
            latest = r  # 记录按时间顺序传入
    return latest


def verification_state(spec: AgentSpec, records: Iterable[VerificationRecord]) -> dict[str, dict[str, Any]]:
    """{接口节点: {status, current, record}}：status 为 verified / mock_verified / failed / invalidated / none。

    记录的契约 / 映射哈希与当前 Spec 不一致时视为 invalidated（即使数据库里还没来得及标记）。
    """
    records = list(records)
    hashes = api_hashes(spec)
    out: dict[str, dict[str, Any]] = {}
    for node_id, (contract, mapping) in hashes.items():
        rec = latest_verification(records, node_id)
        if rec is None:
            out[node_id] = {"status": "none", "current": False, "record": None}
            continue
        current = rec.contract_hash == contract and rec.mapping_hash == mapping
        out[node_id] = {"status": rec.status if current else "invalidated", "current": current, "record": rec}
    return out


# ---------------------------------------------------------------------------
# 上游纠错率
# ---------------------------------------------------------------------------
def correction_rate(spec: AgentSpec, ir: WorkflowIR | None,
                    threshold: float = DEFAULT_CORRECTION_THRESHOLD) -> CorrectionRate:
    if ir is None or not (ir.nodes or ir.edges):
        return CorrectionRate(rate=0.0, threshold=threshold, message="没有上游流程图基线，无法计算上游纠错率")
    by_source = {n.source.node_id: n for n in spec.graph.nodes if n.source.node_id}
    id_of = {ir_id: n.id for ir_id, n in by_source.items()}
    changed_nodes: list[str] = []
    for n in ir.nodes:
        s = by_source.get(n.id)
        if s is None or s.execution_type is not n.execution.type or s.name != n.name:
            changed_nodes.append(s.id if s else n.id)
    changed_nodes += [n.id for n in spec.graph.nodes if not n.source.node_id]

    by_edge = {e.source_edge_id: e for e in spec.graph.edges if e.source_edge_id}
    changed_edges: list[str] = []
    for e in ir.edges:
        s = by_edge.get(e.id)
        if s is None:
            changed_edges.append(e.id)
            continue
        modified = (
            s.kind is not e.kind_hint
            or s.source != id_of.get(e.source) or s.target != id_of.get(e.target)
            or (e.outcome_hint is not None and s.outcome != e.outcome_hint)
            or (e.kind_hint is EdgeKind.decision and s.is_default != e.is_default_hint)
            or (e.condition_hint is not None and s.condition != e.condition_hint)
        )
        if modified:
            changed_edges.append(s.id)
    changed_edges += [e.id for e in spec.graph.edges if not e.source_edge_id]

    total = len(ir.nodes) + len(ir.edges)
    rate = round((len(changed_nodes) + len(changed_edges)) / total, 4) if total else 0.0
    degraded = rate > threshold
    pct, limit = f"{rate * 100:.1f}%", f"{threshold * 100:.0f}%"
    if degraded:
        message = (f"上游纠错率 {pct}，已超过 {limit} 止损阈值：建议降级为“上游仅作参考”——只保留节点清单、本体引用与"
                   "接口契约，由人工快速确认连线，并把这些噪声样例回馈给上游抽取改进。")
    elif rate > 0:
        message = f"上游纠错率 {pct}（阈值 {limit}），上游流程图质量可用，可继续以它为骨架。"
    else:
        message = f"上游纠错率 0%（阈值 {limit}），目前没有修改上游流程结构。"
    return CorrectionRate(rate=rate, changed_nodes=changed_nodes, changed_edges=changed_edges, total=total,
                          threshold=threshold, degraded=degraded, message=message)


# ---------------------------------------------------------------------------
# 缺口
# ---------------------------------------------------------------------------
class _Collector:
    def __init__(self) -> None:
        self.gaps: list[Gap] = []
        self._ids: Counter[str] = Counter()

    def add(self, code: str, severity: str, owner: str, title: str, message: str, action: str = "", *,
            node_id: str | None = None, edge_id: str | None = None, field: str | None = None) -> None:
        base = f"{code}:{edge_id or node_id or field or 'spec'}"
        self._ids[base] += 1
        gap_id = base if self._ids[base] == 1 else f"{base}#{self._ids[base]}"
        self.gaps.append(Gap(gap_id=gap_id, code=code, severity=severity, owner_role=owner,  # type: ignore[arg-type]
                             title=title, message=message, suggested_action=action,
                             node_id=node_id, edge_id=edge_id, field=field))


def _where(spec: AgentSpec, d: Diagnostic) -> str:
    names = {n.id: n.name for n in spec.graph.nodes}
    if d.edge_id:
        e = next((x for x in spec.graph.edges if x.id == d.edge_id), None)
        if e is not None:
            return f"「{names.get(e.source, e.source)} → {names.get(e.target, e.target)}」"
    if d.node_id:
        return f"「{names.get(d.node_id, d.node_id)}」"
    return ""


def _diag_gaps(spec: AgentSpec, diags: list[Diagnostic], out: _Collector, ir: WorkflowIR | None) -> set[str]:
    """把 Spec 校验诊断转成缺口；返回存在接口绑定类错误的节点（这些节点暂不提示“未试调”）。"""
    broken_api: set[str] = set()
    for d in diags:
        if d.level not in ("error", "warning"):
            continue
        code, owner, title, action = _DIAG_MAP.get(d.code, (d.code, "dev", "图纸校验错误", "按提示修正"))
        node_type = None
        if d.node_id:
            try:
                node_type = spec.graph.node(d.node_id).execution_type
            except KeyError:
                node_type = None
        message = f"{_where(spec, d)}{d.message}"
        if d.code == "node_config_missing" and node_type is ExecutionType.api:
            code, owner, title, action = ("api_binding_missing", "dev", "接口未绑定",
                                          "导入 OpenAPI 后用“AI 预填”自动绑定，或转开发待办由开发补全")
            node = spec.graph.node(d.node_id)  # type: ignore[arg-type]
            hint = upstream_operation_id(ir_node_for(ir, node))
            message = (f"接口节点「{node.name}」还没有绑定 OpenAPI 操作"
                       + (f"（上游标注的接口名称：{hint}）" if hint else "（上游没有标注接口名称）") + "。")
        if owner is None:
            owner = "dev" if d.edge_id is None and node_type is ExecutionType.api else _owner_for_node(spec, d.node_id)
            if d.edge_id:
                owner = "business"
        if d.node_id and node_type is ExecutionType.api and owner == "dev":
            broken_api.add(d.node_id)
        severity = "blocking" if d.level == "error" else "warning"
        out.add(code, severity, owner, title, message, action, node_id=d.node_id, edge_id=d.edge_id)
    return broken_api


def _is_draft_prompt(node: SpecNode, meta: Mapping[str, FieldMeta]) -> bool:
    if node.agent is None:
        return False
    m = meta.get(f"nodes.{node.id}.agent.instruction")
    if m is not None:
        if m.status == "user_confirmed" or m.status == "chat_applied":
            return False
        if m.status == "auto_draft" or (m.status == "ai_prefilled" and m.confidence == "low"):
            return True
    return node.needs_review and DRAFT_PROMPT_MARK in node.agent.instruction


def compute_gaps(
    spec: AgentSpec,
    *,
    ir: WorkflowIR | None = None,
    verifications: Iterable[VerificationRecord] = (),
    tickets: Iterable[DevTicket] = (),
    field_meta: Mapping[str, FieldMeta] | None = None,
    openapi_docs: Mapping[str, OpenAPIDoc] | None = None,
    configured_secrets: Collection[str] | None = None,
    allowed_hosts: Collection[str] | None = None,
    allow_write_methods: bool = False,
    correction_threshold: float = DEFAULT_CORRECTION_THRESHOLD,
) -> GapReport:
    meta = field_meta or {}
    docs = openapi_docs or {}
    out = _Collector()

    # ---- 1. 结构 / 安全校验（全部 error 均阻断）--------------------------------
    diags = validate_spec(spec, allow_write_methods=allow_write_methods, allowed_hosts=allowed_hosts)
    broken_api = _diag_gaps(spec, diags, out, ir)

    # ---- 2. 节点待审 --------------------------------------------------------
    for node in spec.graph.nodes:
        ir_node = ir_node_for(ir, node)
        if ir_node is None or not node.needs_review:
            continue
        if ir_node.accepted is False:
            out.add("node_not_accepted", "blocking", "business", "上游未采纳的节点",
                    f"节点「{node.name}」在上游标记为 accepted=false（尚未被采纳），需要业务确认是否保留以及如何执行。",
                    "确认该节点后点击“标记已审核”，或在对话里说“确认节点 xx”", node_id=node.id)
        if ir_node.label_truncated and node.name == ir_node.name:
            out.add("label_truncated", "warning", "business", "节点名疑似截断的条款原文",
                    f"节点名「{node.name}」像是被截断的条款原文，原文已保留为出处。",
                    "改成规范的步骤名（可用 AI 预填建议），或确认无误后标记已审核", node_id=node.id)
        if ir_node.execution.confidence == "low" and node.execution_type is ir_node.execution.type:
            m = meta.get(f"nodes.{node.id}.execution_type")
            if m is None or m.status != "user_confirmed":
                out.add("execution_type_unconfirmed", "warning", "business", "执行类型待确认",
                        f"系统把「{node.name}」初判为{_TYPE_LABEL[node.execution_type.value]}节点，但把握较低："
                        f"{ir_node.execution.reason}", "在右侧确认或切换节点类型（规则 / 接口 / Agent / 人工）",
                        node_id=node.id)
        if ir_node.ontology.status is OntologyStatus.unbound:
            out.add("ontology_unbound", "warning", "business", "待关联本体",
                    f"节点「{node.name}」的 selectedObjectId 为空，尚未关联本体概念。",
                    "确认业务概念后标记已审核（M2 不阻断编译）", node_id=node.id)

    # ---- 3. 按节点类型的配置完整性 ----------------------------------------------
    hashes = api_hashes(spec)
    vstate = verification_state(spec, verifications)
    configured = set(configured_secrets) if configured_secrets is not None else None
    for node in spec.graph.nodes:
        et = node.execution_type
        if et is ExecutionType.rule and node.rule is not None:
            decision_outs = [e for e in spec.graph.out_edges(node.id) if e.kind is EdgeKind.decision]
            if not node.rule.assignments and not decision_outs:
                out.add("rule_empty", "warning", "business", "规则节点没有任何规则",
                        f"规则节点「{node.name}」既没有赋值规则，也没有分流条件，运行时什么都不做。"
                        + (f"上游规则说明：{node.rule.description}" if node.rule.description else ""),
                        "补充规则赋值（如 in_coverage = …），或在对话里描述规则让 AI 起草", node_id=node.id)
        elif et is ExecutionType.agent and node.agent is not None:
            if _is_draft_prompt(node, meta):
                out.add("agent_prompt_draft", "warning", "business", "Agent 提示词仍是草稿",
                        f"Agent 节点「{node.name}」的提示词是自动生成的草稿，尚未经人审核。",
                        "审阅并修改提示词，确认后标记已审核", node_id=node.id)
            if not node.agent.writes:
                out.add("agent_writes_empty", "warning", "business", "Agent 节点没有输出字段",
                        f"Agent 节点「{node.name}」没有声明可写字段，它的输出会被全部丢弃。",
                        "声明它负责写入的字段（如 reply）", node_id=node.id)
        elif et is ExecutionType.human and node.human is not None:
            if not node.human.show_fields:
                out.add("human_show_fields_missing", "blocking", "business", "人工确认缺少展示字段",
                        f"人工确认节点「{node.name}」没有配置要给审核人看的字段，审核人无从核对。",
                        "选择需要人工核对的字段（如保单号、预估金额）", node_id=node.id)
        elif et is ExecutionType.api and node.api is not None and node.id not in broken_api:
            cap = spec.capability(node.api.capability)
            op_doc = docs.get(node.api.capability)
            if op_doc is not None and node.api.operation_id in op_doc.operations:
                op = op_doc.operation(node.api.operation_id)
                missing = [p.name for p in op.parameters
                           if p.location == "query" and p.required and p.name not in node.api.query_params]
                if missing:
                    out.add("api_param_unmapped", "blocking", "dev", "接口必填参数未映射",
                            f"接口 {op.operation_id} 的必填查询参数 {missing} 还没有指定来源字段。",
                            "为必填参数选择来源字段（AI 预填可按同名 / 语义自动匹配）", node_id=node.id)
                    broken_api.add(node.id)
            if cap is not None and cap.auth == "bearer" and cap.secret_ref and configured is not None \
                    and cap.secret_ref not in configured:
                out.add("secret_not_configured", "warning", "dev", "接口凭证未配置",
                        f"能力 {cap.id} 使用 Bearer 鉴权，凭证 {cap.secret_ref} 还没有在安全凭证中录入，"
                        "试调与试跑会走“鉴权失败”分支。",
                        f"在右侧“安全凭证”中录入 {cap.secret_ref}（只需填一次，绝不进聊天记录）",
                        node_id=node.id, field=cap.secret_ref)
            if node.id in broken_api or hashes.get(node.id, (None, ""))[0] is None:
                continue
            state = vstate.get(node.id, {"status": "none"})
            status = state["status"]
            if status == "none":
                out.add("api_not_verified", "warning", "dev", "接口尚未试调",
                        f"接口节点「{node.name}」（{node.api.capability}.{node.api.operation_id}）还没有用测试数据真实试调过。",
                        "在右侧“真实试调”卡片填写测试参数并点击“立即试调”", node_id=node.id)
            elif status == "failed":
                rec = state["record"]
                out.add("api_verification_failed", "warning", "dev", "接口试调未通过",
                        f"接口节点「{node.name}」最近一次试调结果为 {rec.outcome}（HTTP {rec.status_code}）：{rec.note}",
                        "检查测试参数、凭证与接口地址后重新试调；或转开发待办", node_id=node.id)
            elif status == "invalidated":
                out.add("api_verification_stale", "warning", "dev", "接口契约 / 映射已变更，需要重新试调",
                        f"接口节点「{node.name}」的接口契约或参数映射在上次试调后发生了变化，旧的验证结果已自动失效。",
                        "用新配置重新试调", node_id=node.id)
            elif status == "mock_verified":
                out.add("api_mock_only", "warning", "dev", "接口仅通过模拟验证（尚未真实试调）",
                        f"接口节点「{node.name}」（{node.api.capability}.{node.api.operation_id}）只跑过模拟返回，"
                        "模拟验证不等同于已验证，发布前仍需连接真实服务试调。",
                        "配置好真实服务与凭证后，在右侧“真实试调”卡片用真实数据再试调一次", node_id=node.id)

    # ---- 4. 关联开发待办 ----------------------------------------------------
    by_gap: dict[str, DevTicket] = {}
    open_by_node: dict[str, DevTicket] = {}
    for t in tickets:
        if t.status == "resolved":
            continue  # 已解决的历史待办不再覆盖复发的活跃缺口，允许重新转开发待办
        if t.gap_id and t.gap_id not in by_gap:
            by_gap[t.gap_id] = t
        if t.node_id:
            open_by_node.setdefault(t.node_id, t)
    for gap in out.gaps:
        t = by_gap.get(gap.gap_id)
        if t is None and gap.owner_role == "dev" and gap.node_id:
            t = open_by_node.get(gap.node_id)  # 同一节点的技术缺口演进（未绑定 → 未试调）沿用同一个待办
        if t is not None:
            gap.ticket_id, gap.ticket_status = t.ticket_id, t.status

    order = {"blocking": 0, "warning": 1}
    gaps = sorted(out.gaps, key=lambda g: (order[g.severity], g.owner_role != "business", g.node_id or "~",
                                           g.edge_id or "", g.code))
    return GapReport(
        gaps=gaps,
        correction=correction_rate(spec, ir, correction_threshold),
        blocking=sum(g.severity == "blocking" for g in gaps),
        warning=sum(g.severity == "warning" for g in gaps),
        business=sum(g.owner_role == "business" for g in gaps),
        dev=sum(g.owner_role == "dev" for g in gaps),
    )
