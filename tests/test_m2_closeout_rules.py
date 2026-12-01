"""M2 收尾 ①：spec_version 1.1 + Rule 节点四态语义（ok / null_allowed / missing_input / eval_error）Fail-Closed，
以及只读业务时钟 business_now / business_tz。"""
from __future__ import annotations

import copy
import json
import logging
from datetime import date, datetime, timezone

import pytest
import yaml
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from agentgenerator.compiler import compile_spec
from agentgenerator.compiler.codegen import render_package
from agentgenerator.compiler.runtime_lib.expr import (
    ExprError,
    MissingInputError,
    business_today,
    evaluate,
)
from agentgenerator.compiler.runtime_lib.nodes import (
    RuleEvaluationError,
    evaluate_assignment,
    make_decision_router,
    make_rule_node,
)
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec
from agentgenerator.models.spec import SPEC_FORMAT_VERSION, AgentSpec, Assignment, RuleConfig, validate_spec
from agentgenerator.patching import PATCH_OPS_ADAPTER, apply_patch
from agentgenerator.runtime import AgentRunError, HostedRuntime

from conftest import CPIC_WORKFLOW, TEST_CPIC_TOKEN, make_mock_llm
from test_m15_hardening import _create_ready_cpic_session, platform  # noqa: F401 - 复用平台夹具

BOT = "cpic_claim_assistant"


class _Deps:
    def __init__(self, **kw):
        self.events: list[dict] = []
        self.tracer = self.events.append
        self.__dict__.update(kw)


# =============================================================================
# 四态分类
# =============================================================================
@pytest.mark.parametrize("expr,scope,nullable,status", [
    ("amount * 2", {"amount": 3}, False, "ok"),
    ("coalesce(a, 5)", {}, False, "ok"),                       # coalesce 正常产出：ok
    ("a is None", {}, False, "ok"),                            # 显式判空产出布尔：ok
    ("bool(a) and a['k']", {}, False, "ok"),                   # 短路：False 是有效值
    ("get(policy, 'x')", {"policy": {}}, True, "null_allowed"),
    ("a", {}, True, "null_allowed"),
    ("a", {}, False, "missing_input"),                         # 未声明 nullable 却得到空值
    ("a > 0", {}, False, "missing_input"),
    ("a > 0", {}, True, "missing_input"),                      # nullable 只管“结果为空”，不豁免求值失败
    ("policy['k']", {}, False, "missing_input"),
    ("days_between(start, '2026-01-01')", {}, False, "missing_input"),
    ("-a", {}, False, "missing_input"),
    ("len(a)", {}, False, "missing_input"),
    ("a + 1", {"a": None}, False, "missing_input"),
    ("x / y", {"x": 1, "y": 0}, False, "eval_error"),          # 除零
    ("x > 1", {"x": "多"}, False, "eval_error"),               # 类型不匹配
    ("policy['k']", {"policy": {}}, False, "eval_error"),      # 缺键
    ("days_between('2026-13-01', '2026-01-01')", {}, False, "eval_error"),  # 非法日期
    ("items[5]", {"items": [1]}, False, "eval_error"),         # 越界
    ("int(x)", {"x": "abc"}, False, "eval_error"),
])
def test_four_state_classification(expr, scope, nullable, status):
    got, value, reason = evaluate_assignment(expr, scope, nullable=nullable)
    assert got == status, (expr, got, reason)
    if status in ("ok",):
        assert reason is None
    if status in ("missing_input", "eval_error"):
        assert value is None and reason


def test_expr_error_types_and_safe_messages():
    with pytest.raises(MissingInputError) as exc:
        evaluate("policy['limit'] > 1", {"policy": None})
    assert exc.value.status == "missing_input"
    with pytest.raises(ExprError) as exc:
        evaluate("days_between(d, '2026-01-01')", {"d": "2026-99-99 张三"})
    assert exc.value.status == "eval_error" and not isinstance(exc.value, MissingInputError)
    assert "张三" not in exc.value.safe_message and "2026-99-99" not in exc.value.safe_message
    with pytest.raises(ExprError) as exc:
        evaluate("p['secret_key_name'] + 1", {"p": {"secret_key_name": "身份证110101"}})
    assert "110101" not in exc.value.safe_message


# =============================================================================
# 规则节点：halt 默认阻断，绝不滑入兜底边
# =============================================================================
def test_rule_node_halts_by_default_with_redacted_event():
    deps = _Deps()
    node = make_rule_node("n_rule", [("ratio", "amount / count"), ("flag", "ratio > 1")], deps)
    with pytest.raises(RuleEvaluationError) as exc:
        node({"amount": 99999.5, "count": 0, "user_input": "张三 13800001111"})
    d = exc.value.details
    assert d == {"error": "rule_evaluation_failed", "node_id": "n_rule", "field": "ratio", "expr": "amount / count",
                 "status": "eval_error", "reason": d["reason"]}
    assert "ZeroDivisionError" in d["reason"]
    blob = json.dumps(deps.events, ensure_ascii=False) + json.dumps(d, ensure_ascii=False)
    for leaked in ("99999.5", "张三", "13800001111"):
        assert leaked not in blob
    names = [e["event"] for e in deps.events]
    assert "rule_error" in names and "node_exit" not in names
    err = next(e for e in deps.events if e["event"] == "rule_error")
    assert (err["node"], err["field"], err["status"], err["on_error"]) == ("n_rule", "ratio", "eval_error", "halt")


def test_missing_input_halts_instead_of_sliding_into_default_branch():
    """复现修复前的绕过：规则吞掉错误置 None → 下游 `status == "pending"` 求值为 False → 走兜底。现在必须中断。"""
    deps = _Deps()
    graph = StateGraph(dict)
    graph.add_node("check", make_rule_node("check", [("status", '"pending" if policy["active"] else "inactive"')], deps))
    graph.add_node("review", lambda s: {"routed": "review"})
    graph.add_node("auto_pass", lambda s: {"routed": "auto_pass"})
    graph.add_edge(START, "check")
    graph.add_conditional_edges("check", make_decision_router(
        "check", [("e1", 'status == "pending"', "review")], "auto_pass", deps), ["review", "auto_pass"])
    graph.add_edge("review", END)
    graph.add_edge("auto_pass", END)
    app = graph.compile(checkpointer=MemorySaver())
    cfg = {"configurable": {"thread_id": "t"}}
    with pytest.raises(RuleEvaluationError) as exc:
        app.invoke({"policy": None}, cfg)
    assert exc.value.status == "missing_input"
    assert "routed" not in app.get_state(cfg).values
    assert not any(e["event"] == "route" for e in deps.events)  # 没有任何路由（更没有 <default>）
    assert app.invoke({"policy": {"active": True}}, {"configurable": {"thread_id": "ok"}})["routed"] == "review"


def test_null_result_without_nullable_halts_and_nullable_allows():
    deps = _Deps()
    with pytest.raises(RuleEvaluationError) as exc:
        make_rule_node("n", [("x", 'get(p, "missing")')], deps)({"p": {}})
    assert exc.value.status == "missing_input"
    out = make_rule_node("n", [("x", 'get(p, "missing")', {"nullable": True}), ("y", "x is None")], deps)({"p": {}})
    assert out == {"x": None, "y": True}
    rule_eval = [e for e in deps.events if e["event"] == "rule_eval"][-1]
    assert rule_eval["statuses"] == {"x": "null_allowed", "y": "ok"} and rule_eval["failed_fields"] == []


def test_set_null_policy_degrades_explicitly():
    deps = _Deps()
    node = make_rule_node("n", [{"field": "r", "expr": "a / b", "on_error": "set_null"}, ("ok", "1 + 1")], deps)
    out = node({"a": 1, "b": 0})
    assert out["r"] is None and out["ok"] == 2
    assert out["errors"] == [{"node": "n", "field": "r", "status": "eval_error", "error": out["errors"][0]["error"]}]
    assert [e["event"] for e in deps.events if e["event"].startswith("rule")] == ["rule_error", "rule_eval"]
    with pytest.raises(ValueError):
        make_rule_node("n", [("r", "1", {"on_error": "ignore"})], deps)


# =============================================================================
# 只读业务时钟
# =============================================================================
def test_business_today_sources():
    assert business_today("2026-01-15") == "2026-01-15"
    assert business_today(date(2025, 3, 1)) == "2025-03-01"
    assert business_today(lambda: datetime(2026, 2, 3, 12)) == "2026-02-03"
    # 带时区：UTC 2026-06-30 20:00 = 上海 2026-07-01 04:00
    utc = datetime(2026, 6, 30, 20, tzinfo=timezone.utc)
    assert business_today(utc) == "2026-06-30" and business_today(utc, "Asia/Shanghai") == "2026-07-01"
    assert business_today("2026-06-30T20:00:00+00:00", "Asia/Shanghai") == "2026-07-01"
    assert business_today() == date.today().isoformat()  # 未注入：回退系统日期，既有调用零破坏
    assert evaluate("today()") == date.today().isoformat()


def test_rule_node_reads_business_clock_deterministically():
    expr = [("days", 'days_between("2026-10-01", coalesce(incident_date, today()))')]
    for now, expected in (("2026-11-30", 60), ("2026-12-30", 90)):
        assert make_rule_node("n", expr, _Deps(business_now=now))({})["days"] == expected
    with pytest.raises(RuleEvaluationError) as exc:  # 时区配置非法：eval_error 阻断
        make_rule_node("n", expr, _Deps(business_tz="Mars/Olympus"))({})
    assert exc.value.status == "eval_error"
    route = make_decision_router("n", [("e", 'today() >= "2027-01-01"', "late")], "early", _Deps(business_now="2027-02-01"))
    assert route({}) == "late"


def test_hosted_runtime_injects_business_clock(compiled_cpic, mock_cpic_client):
    """CPIC 未给出险日期时 coalesce(incident_date, today()) 走业务时钟：结果确定。"""
    from conftest import INTAKE_SCRIPT
    INTAKE_SCRIPT["CLOCK"] = {k: v for k, v in INTAKE_SCRIPT["WAITING"].items() if k != "incident_date"}
    try:
        for now, days in (("2026-11-30", 60), ("2027-01-15", 106)):
            rt = HostedRuntime(compiled_cpic.output_dir.parent, llm=make_mock_llm(), http_client=mock_cpic_client,
                               secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN}, endpoints={"cpic_core": "http://cpic-mock"},
                               business_now=now, business_tz="Asia/Shanghai")
            assert rt.run(BOT, "CLOCK").state["days_since_effective"] == days
    finally:
        INTAKE_SCRIPT.pop("CLOCK")


# =============================================================================
# Spec 1.1 模型、补丁与代码生成透传
# =============================================================================
def test_spec_version_and_backward_compat(cpic_spec):
    assert SPEC_FORMAT_VERSION == "1.1" and cpic_spec.spec_version == "1.1"
    legacy = cpic_spec.to_dict()
    legacy["spec_version"] = "1.0"
    old = AgentSpec.model_validate(legacy)
    assert old.spec_version == "1.0" and not [d for d in validate_spec(old) if d.level == "error"]
    assert all(a.nullable is False and a.on_error is None for n in old.graph.nodes if n.rule
               for a in n.rule.assignments)
    legacy["spec_version"] = "2.0"
    assert any(d.code == "spec_version_unsupported" for d in validate_spec(AgentSpec.model_validate(legacy)))


def test_defaults_are_omitted_from_yaml_and_hash_is_stable(cpic_spec):
    text = cpic_spec.to_yaml()
    assert "nullable" not in text and "on_error" not in text
    assert AgentSpec.from_yaml(text).content_hash() == cpic_spec.content_hash()
    rule = RuleConfig(on_error="set_null", assignments=[Assignment(field="x", expr="1", nullable=True)])
    assert rule.model_dump(mode="json", exclude_none=True) == {
        "assignments": [{"field": "x", "expr": "1", "nullable": True}], "description": "", "on_error": "set_null"}
    assert rule.effective_on_error(rule.assignments[0]) == "set_null"
    with pytest.raises(ValueError):
        Assignment(field="x", expr="1", on_error="ignore")


def test_patch_ops_pass_through_rule_semantics(cpic_spec):
    patched = apply_patch(cpic_spec, PATCH_OPS_ADAPTER.validate_python([
        {"op": "update_node_config", "node_id": "n_cpic_s7", "rule": {
            "on_error": "set_null",
            "assignments": [{"field": "hospital_ok", "expr": "bool(hospital_check)", "nullable": True},
                            {"field": "covered_base", "expr": "1", "on_error": "halt"}]}}]))
    spec = patched.spec
    rule = spec.graph.node("n_cpic_s7").rule
    assert rule.on_error == "set_null" and rule.assignments[0].nullable is True
    assert rule.assignments[1].on_error == "halt" and rule.assignments[1].nullable is False
    with pytest.raises(ValueError):
        PATCH_OPS_ADAPTER.validate_python([{"op": "update_node_config", "node_id": "n_cpic_s7",
                                            "rule": {"assignments": [{"field": "x", "expr": "1", "on_error": "explode"}]}}])
    node_py = render_package(spec)["agent/nodes/n_cpic_s7.py"]
    assert "('hospital_ok', 'bool(hospital_check)', {'nullable': True, 'on_error': 'set_null'})" in node_py
    assert "('covered_base', '1')," in node_py  # 显式 halt = 缺省，生成紧凑二元组


def test_generated_deps_expose_business_clock(compiled_cpic):
    deps = (compiled_cpic.agent_dir / "deps.py").read_text(encoding="utf-8")
    assert "    business_now: Any = None" in deps and "    business_tz: str | None = None" in deps


# =============================================================================
# 端到端：CPIC 正向 / 异常路径与新语义自洽；halt 经托管运行时与 HTTP API 结构化透出
# =============================================================================
@pytest.mark.parametrize("scenario", ["VALID", "WAITING", "ACCIDENT_IN_WAIT", "NOT_FOUND", "EXPIRED", "PRIVATE",
                                      "BELOW_DEDUCTIBLE", "PROGRESS", "PROGRESS_404", "OTHER", "HIJACK", "BAD_ENUM"])
def test_cpic_paths_never_hit_rule_errors(cpic_runtime, scenario):
    result = cpic_runtime.run(BOT, scenario)
    assert not [e for e in result.trace if e["event"] == "rule_error"]
    for e in result.trace:
        if e["event"] == "rule_eval":
            assert set(e["statuses"].values()) <= {"ok", "null_allowed"}, e


def _broken_policy_runtime(compiled_cpic, mock_cpic_client):
    import httpx

    def handler(request):
        resp = mock_cpic_client.get(request.url.path, params=dict(request.url.params),
                                    headers={"Authorization": f"Bearer {TEST_CPIC_TOKEN}"})
        body = resp.json()
        if request.url.path.startswith("/policies/"):
            body.pop("waiting_period_days")  # 上游接口少返回一个字段：规则求值缺键
        return httpx.Response(resp.status_code, json=body)

    return HostedRuntime(compiled_cpic.output_dir.parent, llm=make_mock_llm(),
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                         secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN}, endpoints={"cpic_core": "http://cpic-mock"})


def test_hosted_runtime_wraps_rule_error_with_details(compiled_cpic, mock_cpic_client, caplog):
    rt = _broken_policy_runtime(compiled_cpic, mock_cpic_client)
    with caplog.at_level(logging.INFO, logger="agentgenerator.trace"), pytest.raises(AgentRunError) as exc:
        rt.run(BOT, "VALID", thread_id="halt")
    d = exc.value.details
    assert (d["error"], d["node_id"], d["field"], d["status"]) == (
        "rule_evaluation_failed", "n_cpic_s5", "waiting_days_required", "eval_error")
    assert d["error_type"] == "RuleEvaluationError" and "KeyError" in d["reason"]
    state = rt.get_state(BOT, "halt")
    assert "precheck_status" not in state and "reply" not in state and "human_approved" not in state
    for leaked in ("CPIC-2025-001", "北京协和医院", "25,000"):
        assert leaked not in caplog.text


def test_assembly_set_null_restores_degraded_behavior(tmp_path, cpic_assembly, cpic_openapi, compiled_cpic,
                                                      mock_cpic_client):
    assembly = copy.deepcopy(cpic_assembly)
    assembly["nodes"]["cpic_s5"]["rule"]["on_error"] = "set_null"
    spec = ir_to_spec(import_workflow_json(CPIC_WORKFLOW), assembly, openapi_docs={"cpic_core": cpic_openapi})
    assert "on_error: set_null" in spec.to_yaml()
    result = compile_spec(spec, tmp_path / "gen")
    rt = _broken_policy_runtime(result, mock_cpic_client)
    run = rt.run(BOT, "VALID")
    # 显式降级（旧行为）：不中断、置空并记录 errors —— 空的等待期使下游判断“未在等待期”继续流转到人工确认，
    # 这正是默认 halt 要阻断的滑入风险，因此只能由装配者显式选择
    assert run.status == "interrupted" and run.state["waiting_days_required"] is None
    assert {(e.get("field"), e.get("status")) for e in run.state["errors"]} >= {
        ("waiting_days_required", "eval_error"), ("in_waiting_period", "missing_input")}


def test_api_returns_structured_500_for_rule_halt(platform):  # noqa: F811
    sid, rev = _create_ready_cpic_session(platform)
    resp = platform.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev, "ops": [
        {"op": "update_node_config", "node_id": "n_cpic_s7",
         "rule": {"assignments": [{"field": "covered_base", "expr": 'policy["annual_deductible"] / 0'}]}}]})
    assert resp.status_code == 200, resp.text
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    resp = platform.post(f"/api/bots/{BOT}/runs", json={"user_input": "VALID"})
    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert (detail["error"], detail["node_id"], detail["field"], detail["status"]) == (
        "rule_evaluation_failed", "n_cpic_s7", "covered_base", "eval_error")
    assert detail["error_type"] == "RuleEvaluationError" and "10000" not in json.dumps(detail)


def test_spec_yaml_written_with_new_version(compiled_cpic):
    data = yaml.safe_load((compiled_cpic.output_dir / "spec.yaml").read_text(encoding="utf-8"))
    assert data["spec_version"] == "1.1"
