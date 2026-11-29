"""对话式 Builder Agent：把左栏自然语言变成类型化补丁 / 缺口解答 / 开发待办 / 预填动作。

处理顺序：
1. 凭证防护：消息里疑似包含密钥 → 不处理、不入库明文，引导去“安全凭证”表单；
2. 确定性规则解析常见意图（改超时、切换节点类型、改名、改提示词、改条件、标记已审核、
   问“还缺什么”、提开发待办、AI 预填）——规则命中的补丁直接应用（mode=apply）；
3. 规则解析不了时交给受控大模型：只能输出 ``{"reply", "ops"}``，``ops`` 必须通过 PatchOp 校验与试应用，
   而且**只作为“待确认补丁”返回，绝不自动落盘**；没有大模型时给出能听懂的说法示例与缺口摘要。

本模块是纯函数：只产出 :class:`ChatPlan`，由工作台服务负责执行与持久化。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from agentgenerator.compiler.runtime_lib.redact import redact_text
from agentgenerator.models.ir import EdgeKind, ExecutionType
from agentgenerator.models.spec import AgentSpec, SpecEdge, SpecNode
from agentgenerator.models.workbench import GapReport
from agentgenerator.patching.engine import PatchError, apply_patch, op_label, parse_ops
from agentgenerator.patching.ops import (
    AgentPatch,
    ApiPatch,
    SetNodeExecutionType,
    UpdateBotProfile,
    UpdateEdge,
    UpdateNodeConfig,
    UpsertStateField,
)

from .llm_json import invoke_json

__all__ = ["ChatPlan", "plan_chat", "resolve_node", "summarize_gaps", "contains_secret", "HELP_TEXT"]

HELP_TEXT = (
    "我可以直接帮你改图纸，例如：\n"
    "· 「把保单查询超时改成 10 秒」\n"
    "· 「把节点 cpic_s5 改成规则节点」/「把它改成人工确认」\n"
    "· 「把查询保单改名为 保单状态查询」\n"
    "· 「把生成答复的提示词改为：……」\n"
    "· 「把按诉求类型分流到查询保单的条件改为 intent == \"precheck\"」\n"
    "· 「确认节点 人工确认预审结论」（标记已审核）\n"
    "· 「现在还缺什么？」/「帮我给开发提个待办」/「帮我 AI 预填」"
)

_TYPE_WORDS: dict[str, ExecutionType] = {
    "规则": ExecutionType.rule, "条件": ExecutionType.rule, "rule": ExecutionType.rule,
    "接口": ExecutionType.api, "api": ExecutionType.api,
    "agent": ExecutionType.agent, "大模型": ExecutionType.agent, "智能体": ExecutionType.agent,
    "人工确认": ExecutionType.human, "人工": ExecutionType.human, "human": ExecutionType.human,
}
_TYPE_LABEL = {"rule": "规则", "api": "接口", "agent": "Agent", "human": "人工"}
_PRONOUNS = ("它", "这个节点", "该节点", "这个", "当前节点", "选中的节点")
_SET = r"(?:改成|改为|设为|设置为|设成|调到|调成|调整为|换成|变成|切换为|切换成)"

_RE_TIMEOUT = re.compile(rf"^(?:请)?(?:把|将)?(?P<target>.*?)(?:接口|节点)?的?超时(?:时间)?\s*{_SET}?\s*"
                         r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>毫秒|ms|秒钟|秒|s|分钟|min)?", re.IGNORECASE)
_RE_RENAME = re.compile(r"^(?:请)?(?:把|将)(?P<target>.+?)(?:改名为|改名成|重命名为|名称改为|名称改成|名字改为|名字改成)"
                        r"\s*[「“\"']?(?P<name>[^」”\"']+)")
_RE_PROMPT = re.compile(rf"^(?:请)?(?:把|将)(?P<target>.+?)的?(?:提示词|指令|prompt){_SET}[:：]?\s*(?P<text>.+)$",
                        re.IGNORECASE | re.DOTALL)
_RE_COND = re.compile(rf"^(?:请)?(?:把|将)?(?P<a>.+?)(?:到|→|->)(?P<b>.+?)的?(?:条件|分流条件){_SET}[:：]?\s*(?P<expr>.+)$",
                      re.DOTALL)
_RE_DEFAULT = re.compile(rf"^(?:请)?(?:把|将)?(?P<a>.+?)(?:到|→|->)(?P<b>.+?)(?:的边)?{_SET}兜底")
_RE_TYPE = re.compile(rf"^(?:请)?(?:把|将)?\s*(?:节点)?\s*(?P<target>.+?)\s*{_SET}\s*"
                      r"(?P<type>人工确认|人工|规则|条件|接口|api|agent|大模型|智能体|human|rule)\s*(?:节点|类型)?\s*[。.!！]?$",
                      re.IGNORECASE)
_RE_QUESTION = re.compile(r"[?？]|什么|怎么|为何|为什么|哪里|哪个|哪些|是否|是不是|吗$|呢$")
_RE_REVIEW = re.compile(
    r"^(?:请)?(?:"
    r"(?:确认|审核通过|通过|标记)\s*节点\s*(?P<t1>.+?)(?:\s*(?:没问题|无误|已审核|为已审核|已审|通过))?"
    r"|(?:确认|审核通过|标记)(?:一下)?\s*(?:节点)?\s*(?P<t2>.*?)\s*(?:没问题|无误|已审核|为已审核|已审|通过)"
    r"|(?:把|将)\s*(?:节点)?\s*(?P<t3>.+?)\s*(?:标记|标)(?:为)?(?:已审核|已审|通过|无误)"
    r")\s*[。.!！]?$"
)
_RE_GAPS = re.compile(r"还缺|缺什么|缺啥|还差|缺口|什么问题|哪些问题|能不能编译|能编译吗|可以编译|能发布|可以发布|下一步|该做什么|检查一下")
_RE_TICKET = re.compile(r"(?:提|建|创建|开|生成|新建)(?:一?个|几个)?(?:开发)?待办|转(?:给)?开发|交给开发|派给开发")
_RE_PREFILL = re.compile(r"预填|自动填|帮我填|自动补全|AI\s*填", re.IGNORECASE)


@dataclass
class ChatPlan:
    intent: str
    reply: str
    ops: list[Any] = field(default_factory=list)         # 确定性补丁：直接应用
    proposed_ops: list[Any] = field(default_factory=list)  # 大模型补丁：只提议，待用户确认
    ticket_node_id: str | None = None
    create_tickets: bool = False
    run_prefill: bool = False
    redacted_message: str | None = None                   # 含密钥时入库的脱敏文本


_CN_SECRET = re.compile(
    r"(密钥|令牌|口令|密码|凭证|[A-Za-z0-9_.\-]*(?:api[_-]?key|apikey|token|secret|password|passwd))"
    r"\s*(?:[:=：]|是|为)\s*[\"'“]?([^\s\"'”，,。]{6,})",
    re.IGNORECASE,
)


def _redact_chat(text: str) -> str:
    text = redact_text(text)
    return _CN_SECRET.sub(lambda m: m.group(0).replace(m.group(2), "***") if m.group(2) != "***" else m.group(0), text)


def contains_secret(text: str) -> bool:
    return _redact_chat(text) != text


# ---------------------------------------------------------------------------
# 节点 / 边定位
# ---------------------------------------------------------------------------
def _clean(text: str) -> str:
    text = re.sub(r"^(?:节点|步骤)\s*", "", (text or "").strip())
    text = re.sub(r"(?:这个)?(?:节点|步骤)$", "", text)
    return text.strip(" \t「」“”\"'《》:：，,。")


def _chars_sim(a: str, b: str) -> float:
    x, y = set(a), set(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def resolve_node(spec: AgentSpec, text: str, *, focus: str | None = None,
                 prefer: ExecutionType | None = None) -> SpecNode | None:
    """按 ID / step_key / 名称 / 模糊匹配定位节点；“它 / 这个节点”指当前选中节点。"""
    t = _clean(text)
    nodes = spec.graph.nodes
    if (not t or t in _PRONOUNS) and focus:
        return next((n for n in nodes if n.id == focus), None)
    low = t.lower()
    for n in nodes:
        if low in (n.id.lower(), (n.source.step_key or "").lower(), (n.source.node_id or "").lower()):
            return n
    for n in nodes:
        if t == n.name:
            return n
    contained = [n for n in nodes if n.name and (n.name in t or t in n.name)]
    if contained:
        if prefer is not None and any(n.execution_type is prefer for n in contained):
            contained = [n for n in contained if n.execution_type is prefer]
        return max(contained, key=lambda n: len(n.name))
    scored = sorted(((_chars_sim(t, n.name) + (0.1 if prefer and n.execution_type is prefer else 0), n)
                     for n in nodes), key=lambda x: -x[0])
    if scored and scored[0][0] >= 0.6:
        return scored[0][1]
    return None


def _resolve_edge(spec: AgentSpec, a: str, b: str, focus: str | None) -> SpecEdge | None:
    na, nb = resolve_node(spec, a, focus=focus), resolve_node(spec, b, focus=focus)
    if na is None or nb is None:
        return None
    return next((e for e in spec.graph.edges if e.source == na.id and e.target == nb.id), None)


# ---------------------------------------------------------------------------
# 缺口摘要（由粗到细）
# ---------------------------------------------------------------------------
def summarize_gaps(report: GapReport, *, limit: int = 8, node_id: str | None = None) -> str:
    gaps = [g for g in report.gaps if node_id is None or g.node_id == node_id]
    if not gaps:
        tail = "可以点右上角“一键编译发布”，然后在左侧“在线试跑”里验证。" if report.blocking == 0 else ""
        scope = "这个节点" if node_id else "图纸"
        return f"{scope}目前没有缺口 🎉 {tail}".strip()
    blocking = [g for g in gaps if g.severity == "blocking"]
    warnings = [g for g in gaps if g.severity == "warning"]
    lines = [f"现在还有 {len(blocking)} 个阻断缺口、{len(warnings)} 个提醒"
             + ("（阻断缺口解决前不能编译发布）：" if blocking else "（不阻断编译，但上线前建议处理）：")]
    shown = 0
    for role, title in (("business", "业务需要确认"), ("dev", "开发需要补全")):
        group = [g for g in gaps if g.owner_role == role]
        if not group:
            continue
        lines.append(f"【{title}】{len(group)} 项")
        for g in group:
            if shown >= limit:
                break
            mark = "⛔" if g.severity == "blocking" else "⚠️"
            ticket = f"（已建待办 {g.ticket_id}）" if g.ticket_id else ""
            lines.append(f"{mark} {g.title}：{g.message}{ticket}")
            if g.suggested_action:
                lines.append(f"   → {g.suggested_action}")
            shown += 1
    if len(gaps) > shown:
        lines.append(f"……还有 {len(gaps) - shown} 项，见右侧“缺口清单”。")
    corr = report.correction
    if corr.degraded:
        lines.append(f"📉 {corr.message}")
    dev_open = [g for g in gaps if g.owner_role == "dev" and not g.ticket_id]
    if any(g.code == "api_binding_missing" for g in gaps):
        lines.append("建议下一步：在顶部填好 OpenAPI 地址，点“一键 AI 预填”自动绑定接口与参数。")
    elif dev_open:
        lines.append("建议下一步：技术缺口可以说“帮我给开发提个待办”，我会附上节点上下文。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 意图解析
# ---------------------------------------------------------------------------
def _not_found(target: str) -> str:
    return f"没找到名为「{_clean(target)}」的节点。可以用节点名、step_key（如 cpic_s5）或先在画布上点选节点后说“它”。"


def _rule_based(message: str, spec: AgentSpec, report: GapReport, focus: str | None) -> ChatPlan | None:
    text = message.strip()

    m = _RE_TIMEOUT.search(text)
    if m:
        node = resolve_node(spec, m.group("target"), focus=focus, prefer=ExecutionType.api)
        if node is None:
            return ChatPlan("update_timeout", _not_found(m.group("target")))
        if node.execution_type is not ExecutionType.api or node.api is None:
            return ChatPlan("update_timeout", f"「{node.name}」不是已绑定接口的接口节点，没有超时设置。")
        value = float(m.group("num"))
        unit = (m.group("unit") or "秒").lower()
        if unit in ("毫秒", "ms"):
            value /= 1000
        elif unit in ("分钟", "min"):
            value *= 60
        if not 0 < value <= 300:
            return ChatPlan("update_timeout", "超时需要在 0–300 秒之间。")
        op = UpdateNodeConfig(node_id=node.id, api=ApiPatch(timeout_s=value))
        return ChatPlan("update_timeout", f"好的，已把「{node.name}」的接口超时改为 {value:g} 秒（超时调整不影响已有试调结论）。",
                        ops=[op])

    m = _RE_RENAME.search(text)
    if m:
        node = resolve_node(spec, m.group("target"), focus=focus)
        if node is None:
            return ChatPlan("rename", _not_found(m.group("target")))
        name = m.group("name").strip().rstrip("。.!！")
        return ChatPlan("rename", f"已把「{node.name}」改名为「{name}」。",
                        ops=[UpdateNodeConfig(node_id=node.id, name=name)])

    m = _RE_PROMPT.search(text)
    if m:
        node = resolve_node(spec, m.group("target"), focus=focus, prefer=ExecutionType.agent)
        if node is None:
            return ChatPlan("update_prompt", _not_found(m.group("target")))
        if node.execution_type is not ExecutionType.agent:
            return ChatPlan("update_prompt", f"「{node.name}」是{_TYPE_LABEL[node.execution_type.value]}节点，没有提示词。")
        instruction = m.group("text").strip()
        return ChatPlan("update_prompt", f"已更新「{node.name}」的提示词（{len(instruction)} 字），并视为人工确认。",
                        ops=[UpdateNodeConfig(node_id=node.id, agent=AgentPatch(instruction=instruction))])

    m = _RE_DEFAULT.search(text)
    if m:
        edge = _resolve_edge(spec, m.group("a"), m.group("b"), focus)
        if edge is None:
            return ChatPlan("update_edge", "没找到这条边，请用“A 到 B”的节点名描述。")
        return ChatPlan("update_edge", "已把这条边设为兜底边（其他条件都不满足时走它）。",
                        ops=[UpdateEdge(edge_id=edge.id, kind=EdgeKind.decision, is_default=True)])

    m = _RE_COND.search(text)
    if m:
        edge = _resolve_edge(spec, m.group("a"), m.group("b"), focus)
        if edge is None:
            return ChatPlan("update_edge", "没找到这条边，请用“A 到 B 的条件改为 …”描述。")
        expr = m.group("expr").strip().strip("`").rstrip("。")
        kind = EdgeKind.decision if edge.kind is not EdgeKind.decision else None
        return ChatPlan("update_edge", f"已把这条边的分流条件改为 `{expr}`。",
                        ops=[UpdateEdge(edge_id=edge.id, condition=expr, **({"kind": kind} if kind else {}))])

    m = _RE_TYPE.search(text)
    if m and not _RE_TIMEOUT.search(text):
        et = _TYPE_WORDS[m.group("type").lower()]
        node = resolve_node(spec, m.group("target"), focus=focus)
        if node is None:
            return ChatPlan("set_type", _not_found(m.group("target")))
        if node.execution_type is et:
            return ChatPlan("set_type", f"「{node.name}」已经是{_TYPE_LABEL[et.value]}节点了。")
        return ChatPlan("set_type", f"已把「{node.name}」从{_TYPE_LABEL[node.execution_type.value]}节点切换为"
                        f"{_TYPE_LABEL[et.value]}节点。旧配置已清空、按上游线索生成了新类型的默认配置，"
                        "受影响的出边和字段请在右侧核对。",
                        ops=[SetNodeExecutionType(node_id=node.id, execution_type=et)])

    if _RE_TICKET.search(text):
        node = None
        remainder = _RE_TICKET.sub("", text)
        for chunk in re.split(r"[，,。\s]|给|帮我|请|把|的", remainder):
            if len(chunk) >= 2:
                node = resolve_node(spec, chunk, focus=None)
                if node:
                    break
        if node is None and re.search(r"它|这个节点|该节点", text):
            node = next((n for n in spec.graph.nodes if n.id == focus), None)
        return ChatPlan("create_ticket", "", create_tickets=True, ticket_node_id=node.id if node else None)

    if _RE_PREFILL.search(text):
        return ChatPlan("prefill", "", run_prefill=True)

    if _RE_GAPS.search(text):
        node = None
        if re.search(r"它|这个节点|该节点", text):
            node = focus
        return ChatPlan("gaps", summarize_gaps(report, node_id=node))

    if not _RE_QUESTION.search(text):
        m = _RE_REVIEW.search(text)
        if m:
            target = next((g for g in (m.group("t1"), m.group("t2"), m.group("t3")) if g is not None), "")
            node = resolve_node(spec, target, focus=focus)
            if node is not None:
                return ChatPlan("review", f"已把「{node.name}」标记为已审核（逐字段出处升级为“人工确认”）。",
                                ops=[UpdateNodeConfig(node_id=node.id, reviewed=True)])
    return None


def _spec_digest(spec: AgentSpec) -> dict[str, Any]:
    nodes = []
    for n in spec.graph.nodes:
        item: dict[str, Any] = {"id": n.id, "name": n.name, "type": n.execution_type.value}
        if n.api:
            item["api"] = {"capability": n.api.capability, "operation_id": n.api.operation_id,
                           "timeout_s": n.api.timeout_s}
        if n.agent:
            item["agent_writes"] = n.agent.writes
        nodes.append(item)
    edges = [{"id": e.id, "from": e.source, "to": e.target, "kind": e.kind.value, "condition": e.condition,
              "default": e.is_default, "label": e.label} for e in spec.graph.edges]
    bot = {"name": spec.bot.name, "display_name": spec.bot.display_name, "profile": spec.bot.profile,
           "boundaries": spec.bot.boundaries}
    return {"bot": bot, "nodes": nodes, "edges": edges, "fields": [f.name for f in spec.state_fields]}


_LLM_ALLOWED_OPS = (SetNodeExecutionType, UpdateNodeConfig, UpdateEdge, UpdateBotProfile, UpsertStateField)

_LLM_SYSTEM = (
    "你是 agentgenerator 的“建造助手”（Builder Agent），帮业务人员用对话修改 Agent 施工图纸。\n"
    "你不能重写整份图纸，只能输出类型化补丁。只输出一个 JSON 对象：{\"reply\": \"给用户的中文回复\", \"ops\": [...]}。\n"
    "可用补丁（op 字段区分）：\n"
    "- {\"op\": \"set_node_execution_type\", \"node_id\": ..., \"execution_type\": \"rule|api|agent|human\"}\n"
    "- {\"op\": \"update_node_config\", \"node_id\": ..., \"name\"?: ..., \"reviewed\"?: true, "
    "\"api\"?: {\"timeout_s\"?, \"path_params\"?, \"query_params\"?, \"result_field\"?}, "
    "\"agent\"?: {\"instruction\"?, \"reads\"?, \"writes\"?}, \"human\"?: {\"title\"?, \"show_fields\"?}, "
    "\"rule\"?: {\"assignments\"?: [{\"field\", \"expr\"}], \"description\"?}}\n"
    "- {\"op\": \"update_edge\", \"edge_id\": ..., \"condition\"?: \"安全表达式\", \"is_default\"?: bool}\n"
    "- {\"op\": \"update_bot_profile\", \"display_name\"?, \"profile\"?, \"boundaries\"?: [..]}\n"
    "- {\"op\": \"upsert_state_field\", \"state_field\": {\"name\": ..., \"type\": \"str|int|float|bool|date|dict|list|any\", \"description\"?: ...}}\n"
    "要求：node_id / edge_id 必须来自给出的图纸；表达式只用字段名、字面量与 == != > >= < <= and or not in；"
    "boundaries 是整体替换，追加边界时要带上图纸里已有的边界；"
    "你给出的 ops 只是提议，需要用户点击确认后才会生效，reply 里用“建议 / 待你确认”的口吻，不要说已经改好；"
    "用户只是提问或信息不足时 ops 为空并在 reply 里追问；绝不索要或复述任何密钥。"
)


def plan_chat(message: str, spec: AgentSpec, report: GapReport, *, focus: str | None = None,
              llm: Any = None) -> ChatPlan:
    if contains_secret(message):
        return ChatPlan("secret_blocked",
                        "⚠️ 检测到消息里可能包含密钥 / 令牌，我没有处理也不会把明文写进聊天记录。"
                        "请在右侧“安全凭证”里录入（密码框输入，只需填一次，所有节点自动复用）。",
                        redacted_message=_redact_chat(message))
    plan = _rule_based(message, spec, report, focus)
    if plan is not None:
        return plan
    if llm is None:
        return ChatPlan("help", "这句话我还没法确定要怎么改图纸。\n" + HELP_TEXT + "\n\n" + summarize_gaps(report, limit=4))
    gaps = [{"gap_id": g.gap_id, "title": g.title, "message": g.message, "node_id": g.node_id, "edge_id": g.edge_id}
            for g in report.gaps[:12]]
    data = invoke_json(llm, _LLM_SYSTEM, {"message": message, "focus_node": focus, "spec": _spec_digest(spec),
                                          "gaps": gaps}, expect_key="reply")
    if not isinstance(data, dict):
        return ChatPlan("help", "大模型暂时不可用，我先按规则理解不了这句话。\n" + HELP_TEXT)
    reply = str(data.get("reply") or "").strip()[:4000] or "我理解了你的意思。"
    raw_ops = data.get("ops") or []
    if not raw_ops:
        return ChatPlan("llm_reply", reply)
    try:
        ops = parse_ops(raw_ops if isinstance(raw_ops, list) else [raw_ops])
        for op in ops:
            if not isinstance(op, _LLM_ALLOWED_OPS):
                raise PatchError(f"对话助手不允许直接提议 {op.op} 操作")
        apply_patch(spec, ops)  # 服务端试应用校验
    except (ValidationError, PatchError, TypeError, ValueError) as exc:
        detail = exc.reason if isinstance(exc, PatchError) else "补丁格式不合法"
        return ChatPlan("llm_reply", reply + f"\n（AI 生成的修改未通过服务端校验，已丢弃：{detail}）")
    labels = "、".join(op_label(spec, op) for op in ops)
    return ChatPlan("llm_proposal", reply + f"\n\n建议的修改（需你确认后才会应用）：{labels}", proposed_ops=ops)
