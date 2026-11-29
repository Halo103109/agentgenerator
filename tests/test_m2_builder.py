"""M2 Builder：AI 自动预填（确定性规则 + 受控 LLM）、对话式 Builder Agent、runtime_lib 的 P1 质量改进。"""
from __future__ import annotations

import json

import pytest
import yaml

from agentgenerator.builder import PrefillContext, generate_prefill, plan_chat, suggest_capability_id
from agentgenerator.compiler.runtime_lib.nodes import extract_json_object, make_agent_node
from agentgenerator.gaps import compute_gaps
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec
from agentgenerator.llm import MockChatModel
from agentgenerator.models.workbench import FieldMeta
from agentgenerator.patching import apply_patch, parse_ops

from conftest import CPIC_ASSEMBLY, CPIC_OPENAPI_URL, CPIC_WORKFLOW, SAMPLE2


@pytest.fixture()
def cpic_ir():
    return import_workflow_json(CPIC_WORKFLOW)


@pytest.fixture()
def history():
    return yaml.safe_load(CPIC_ASSEMBLY.read_text(encoding="utf-8"))


def _apply(spec, proposals, ir):
    ops = [op for p in proposals for op in parse_ops(p.ops)]
    return apply_patch(spec, ops, ir=ir).spec


# =============================================================================
# AI 预填
# =============================================================================
def test_prefill_from_history_and_openapi_reaches_zero_blocking(cpic_ir, cpic_openapi, history):
    spec = ir_to_spec(cpic_ir)
    cap_id = suggest_capability_id(cpic_openapi, CPIC_OPENAPI_URL, history)
    assert cap_id == "cpic_core"
    proposals = generate_prefill(PrefillContext(spec=spec, ir=cpic_ir, docs={cap_id: cpic_openapi},
                                                doc_urls={cap_id: CPIC_OPENAPI_URL}, history=history))
    by_slot = {p.slot: p for p in proposals}
    binding = by_slot["nodes.n_cpic_s4.api.binding"]
    assert binding.confidence == "high" and binding.provenance == ["history_assembly", "openapi"]
    assert "精确匹配" in binding.reason
    assert by_slot["nodes.n_cpic_s6.api.params"].summary == "name ← hospital_name"
    cap = by_slot["capabilities.cpic_core"]
    assert cap.ops[0]["capability"]["base_url"] == "http://cpic-mock"  # 以当前 OpenAPI 所在地址为准
    assert cap.ops[0]["capability"]["secret_ref"] == "CPIC_API_TOKEN"  # 元数据取自历史装配单
    high = [p for p in proposals if p.confidence == "high" and not p.conflict]
    assert len(high) == len(proposals) == 21
    filled = _apply(spec, high, cpic_ir)
    report = compute_gaps(filled, ir=cpic_ir, openapi_docs={cap_id: cpic_openapi})
    assert [g.gap_id for g in report.gaps if g.severity == "blocking"] == ["node_not_accepted:n_cpic_s8"]
    # 同一输入重复预填，建议 ID 稳定；已应用的建议不再出现
    again = generate_prefill(PrefillContext(spec=spec, ir=cpic_ir, docs={cap_id: cpic_openapi},
                                            doc_urls={cap_id: CPIC_OPENAPI_URL}, history=history))
    assert [p.proposal_id for p in again] == [p.proposal_id for p in proposals]
    assert generate_prefill(PrefillContext(spec=filled, ir=cpic_ir, docs={cap_id: cpic_openapi},
                                           doc_urls={cap_id: CPIC_OPENAPI_URL}, history=history)) == []


def test_prefill_without_history_marks_guesses_low(cpic_ir, cpic_openapi):
    proposals = generate_prefill(PrefillContext(spec=ir_to_spec(cpic_ir), ir=cpic_ir,
                                                docs={"cpic_core": cpic_openapi}))
    by_slot = {p.slot: p for p in proposals}
    assert by_slot["nodes.n_cpic_s3.api.binding"].confidence == "high"
    assert by_slot["nodes.n_cpic_s3.api.result_field"].summary == "接口返回写入 claim"
    assert by_slot["nodes.n_cpic_s3.api.result_field"].confidence == "medium"
    params = by_slot["nodes.n_cpic_s6.api.params"]
    assert params.confidence == "low" and "建议新增同名字段" in params.reason  # 字段目录里没有，标红待审
    assert by_slot["capabilities.cpic_core"].ops[0]["capability"]["secret_ref"] == "CPIC_CORE_API_TOKEN"


def test_prefill_never_silently_overrides_user_confirmed(cpic_ir, cpic_openapi, history):
    spec = _apply(ir_to_spec(cpic_ir), generate_prefill(PrefillContext(
        spec=ir_to_spec(cpic_ir), ir=cpic_ir, docs={"cpic_core": cpic_openapi}, history=history)), cpic_ir)
    spec = apply_patch(spec, parse_ops([{"op": "update_edge", "edge_id": "e_cpic_s7__cpic_s8",
                                          "condition": "estimated_payout > 100"}])).spec
    meta = {"edges.e_cpic_s7__cpic_s8.condition": FieldMeta(provenance="user", status="user_confirmed")}
    proposals = generate_prefill(PrefillContext(spec=spec, ir=cpic_ir, docs={"cpic_core": cpic_openapi},
                                                history=history, field_meta=meta))
    (p,) = proposals
    assert p.slot == "edges.e_cpic_s7__cpic_s8" and p.conflict and p.confidence == "medium"
    assert "人工已确认" in p.reason


def _llm_prefill_handler(messages):
    system = str(messages[0].content)
    assert "AI 预填助手" in system
    payload = json.loads(messages[1].content)
    slots = {t["slot"]: t for t in payload["tasks"]}
    suggestions = []
    for slot, task in slots.items():
        if task["kind"] == "agent":
            suggestions.append({"slot": slot, "value": {"instruction": "你负责发布防洪预警。", "reads": ["water_level"],
                                                         "writes": ["reply"]}, "reason": "按节点名起草"})
        if task["kind"] == "binding":
            suggestions.append({"slot": slot, "value": {"operation_id": "getPolicy"}, "reason": "瞎猜"})
    suggestions.append({"slot": "nodes.ghost.agent", "value": {"instruction": "x"}})        # 不存在的任务 → 丢弃
    suggestions.append({"slot": "edges.whatever", "value": {"condition": "__import__('os')"}})  # 非法 → 丢弃
    return "<think>先看任务</think>说明文字 {\"note\": 1} 之后才是结果：" + json.dumps(
        {"suggestions": suggestions}, ensure_ascii=False)


def test_llm_prefill_is_controlled_and_capped(cpic_openapi):
    ir = import_workflow_json(SAMPLE2)
    llm = MockChatModel(handler=_llm_prefill_handler)
    proposals = generate_prefill(PrefillContext(spec=ir_to_spec(ir), ir=ir, docs={"cpic_core": cpic_openapi},
                                                llm=llm))
    llm_props = [p for p in proposals if "llm" in p.provenance]
    by_slot = {p.slot: p for p in llm_props}
    agent = by_slot["nodes.n_step_2.agent"]
    assert agent.confidence == "low"  # 引用了字段目录里没有的 water_level
    binding = by_slot["nodes.n_step_1.api.binding"]
    assert binding.confidence == "medium" and binding.reason.startswith("大模型建议")
    assert all(p.confidence != "high" for p in llm_props)
    assert not any(p.slot in ("nodes.ghost.agent", "edges.whatever") for p in proposals)


# =============================================================================
# 对话式 Builder Agent
# =============================================================================
@pytest.fixture()
def report_for():
    def make(spec, ir=None):
        return compute_gaps(spec, ir=ir)
    return make


@pytest.mark.parametrize("message,focus,intent,label", [
    ("把保单查询超时改成 10 秒", None, "update_timeout", "「查询保单」：超时 → 10 秒"),
    ("把查询保单的超时时间调到 1500 毫秒", None, "update_timeout", "「查询保单」：超时 → 1.5 秒"),
    ("把节点 cpic_s7 改成 Agent 节点", None, "set_type", "「免赔额与赔付比例测算」类型：规则 → Agent"),
    ("把它改成人工确认", "n_cpic_s6", "set_type", "「校验就诊医院」类型：接口 → 人工"),
    ("把查询保单改名为 保单状态查询", None, "rename", "「查询保单」：改名为「保单状态查询」"),
    ("把按诉求类型分流到查询保单的条件改为 intent == \"precheck\"", None, "update_edge",
     "边「按诉求类型分流 → 查询保单」：条件 `intent == \"precheck\"`"),
    ("确认节点 人工确认预审结论", None, "review", "「人工确认预审结论」：标记为已审核"),
    ("把生成答复的提示词改为：请用一句话答复客户。", None, "update_prompt", "「生成答复与材料指引」：提示词"),
])
def test_chat_rules_produce_typed_patches(cpic_spec, cpic_ir, report_for, message, focus, intent, label):
    plan = plan_chat(message, cpic_spec, report_for(cpic_spec, cpic_ir), focus=focus)
    assert plan.intent == intent and not plan.proposed_ops
    result = apply_patch(cpic_spec, plan.ops, ir=cpic_ir)
    assert result.labels == [label]


def test_chat_gaps_tickets_prefill_and_help(cpic_ir, report_for):
    spec = ir_to_spec(cpic_ir)
    report = report_for(spec, cpic_ir)
    gaps = plan_chat("现在还缺什么？", spec, report)
    assert gaps.intent == "gaps" and "8 个阻断缺口" in gaps.reply and "【开发需要补全】" in gaps.reply
    assert "一键 AI 预填" in gaps.reply
    ticket = plan_chat("给查询保单提个开发待办", spec, report)
    assert ticket.create_tickets and ticket.ticket_node_id == "n_cpic_s4"
    assert plan_chat("帮我给开发提个待办", spec, report).ticket_node_id is None
    assert plan_chat("帮我 AI 预填一下", spec, report).run_prefill
    unknown = plan_chat("今天天气怎么样", spec, report)
    assert unknown.intent == "help" and not unknown.ops and "把保单查询超时改成 10 秒" in unknown.reply
    missing = plan_chat("把不存在的节点超时改成 3 秒", spec, report)
    assert missing.intent == "update_timeout" and not missing.ops and "没找到" in missing.reply


@pytest.mark.parametrize("message", ["我的token=abcdef123456", "密钥是 sk-live-0123456789abcdef",
                                     "CPIC 的令牌：Abc123xyz789", "Authorization: Bearer abc.def.ghi"])
def test_chat_refuses_secrets(cpic_spec, report_for, message):
    plan = plan_chat(message, cpic_spec, report_for(cpic_spec))
    assert plan.intent == "secret_blocked" and not plan.ops and "安全凭证" in plan.reply
    assert "***" in plan.redacted_message
    for leaked in ("abcdef123456", "0123456789abcdef", "Abc123xyz789", "abc.def.ghi"):
        assert leaked not in plan.redacted_message


def test_chat_llm_fallback_only_proposes_validated_ops(cpic_spec, report_for):
    def handler(messages):
        assert "建造助手" in str(messages[0].content)
        text = json.loads(messages[1].content)["message"]
        if "边界" in text:
            return json.dumps({"reply": "好的，我建议加一条边界。",
                               "ops": [{"op": "update_bot_profile", "boundaries": ["不提供医疗诊断建议"]}]},
                              ensure_ascii=False)
        if "删库" in text:
            return json.dumps({"reply": "试试", "ops": [{"op": "drop_everything"}]})
        return json.dumps({"reply": "请问你想调整哪个节点？", "ops": []}, ensure_ascii=False)

    llm = MockChatModel(handler=handler)
    report = report_for(cpic_spec)
    plan = plan_chat("加一条不做医疗诊断的边界吧", cpic_spec, report, llm=llm)
    assert plan.intent == "llm_proposal" and not plan.ops and len(plan.proposed_ops) == 1
    assert "需你确认后才会应用" in plan.reply
    bad = plan_chat("帮我删库", cpic_spec, report, llm=llm)
    assert bad.intent == "llm_reply" and not bad.proposed_ops and "未通过服务端校验" in bad.reply
    ask = plan_chat("优化一下", cpic_spec, report, llm=llm)
    assert ask.intent == "llm_reply" and ask.reply == "请问你想调整哪个节点？"


# =============================================================================
# runtime_lib P1：raw_decode 解析 + 字段校验被拒时反馈重试
# =============================================================================
@pytest.mark.parametrize("text,expected", [
    ('前言 {"a": 1} 中间 {"b": 2} 结尾}', {"a": 1}),           # 旧实现会贪婪截取成非法 JSON
    ('<think>{"x": 0}</think>```json\n{"a": {"b": [1, 2]}}\n```', {"a": {"b": [1, 2]}}),
    ('[1, 2] 然后 {"ok": true}', {"ok": True}),
    ('{不是 json} {"ok": "后一个"}', {"ok": "后一个"}),
    ('```\n{"fenced": 1}\n``` {"plain": 2}', {"fenced": 1}),
    ("没有 JSON", None),
])
def test_extract_json_object_uses_raw_decode(text, expected):
    assert extract_json_object(text) == expected


class _Deps:
    def __init__(self, llm):
        self.llm, self.events = llm, []

    def tracer(self, event):
        self.events.append(event)


def test_agent_node_feeds_back_rejected_fields_and_retries():
    seen: list[list[str]] = []

    def handler(messages):
        seen.append([m.type for m in messages])
        if len(seen) == 1:
            return json.dumps({"intent": "please_pay_me", "policy_no": "CPIC-1", "amount": "很多"})
        assert "以下字段取值不合法" in messages[-1].content and "intent" in messages[-1].content
        return json.dumps({"intent": "precheck", "amount": "1,200元"})

    deps = _Deps(MockChatModel(handler=handler))
    node = make_agent_node("n", system_prompt="s", instruction="i", reads=[], writes=["intent", "policy_no", "amount"],
                           field_specs={"intent": {"type": "str", "enum": ["precheck", "other"]},
                                        "policy_no": {"type": "str"}, "amount": {"type": "float"}},
                           deps=deps, max_attempts=2)
    out = node({"user_input": "hi"})
    assert out == {"intent": "precheck", "policy_no": "CPIC-1", "amount": 1200.0}  # 第一次的合法字段保留
    assert seen == [["system", "human"], ["system", "human", "ai", "human"]]
    retry = next(e for e in deps.events if e["event"] == "agent_retry")
    assert retry["fields"] == ["amount", "intent"]


def test_agent_node_gives_up_after_max_attempts():
    deps = _Deps(MockChatModel(handler=lambda m: json.dumps({"intent": "bogus"})))
    node = make_agent_node("n", system_prompt="s", instruction="i", reads=[], writes=["intent"],
                           field_specs={"intent": {"type": "str", "enum": ["precheck"]}}, deps=deps, max_attempts=3)
    out = node({"user_input": "hi"})
    assert "intent" not in out and out["errors"][0]["field"] == "intent"
    assert sum(e["event"] == "llm_call" for e in deps.events) == 3
