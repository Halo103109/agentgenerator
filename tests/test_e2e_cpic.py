"""端到端 M1 纵向切片：
导入太平洋理赔 JSON → IR → Spec → 编译 → 托管运行 → 调通本地模拟 OpenAPI → 校验脱敏日志。
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from agentgenerator.compiler import compile_spec
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec_with_diagnostics
from agentgenerator.openapi_client import load_openapi
from agentgenerator.runtime import HostedRuntime

from conftest import CPIC_WORKFLOW, TEST_CPIC_TOKEN, make_mock_llm

BOT = "cpic_claim_assistant"


def _visited(result):
    return [e["node"] for e in result.trace if e["event"] == "node_exit"]


def _api_calls(result):
    return [(e["operation_id"], e["status_code"], e["outcome"]) for e in result.trace if e["event"] == "api_call"]


def test_full_vertical_slice_valid_policy(cpic_runtime):
    result = cpic_runtime.run(BOT, "VALID 我的保单 CPIC-2025-001 住院花了 25000 元能赔多少", thread_id="valid")
    assert result.status == "interrupted"
    assert _api_calls(result) == [("getPolicy", 200, "success"), ("checkHospital", 200, "success")]
    state = result.state
    assert state["precheck_status"] == "eligible" and state["estimated_payout"] == 15000.0
    assert state["needs_original_docs"] is True and state["in_waiting_period"] is False
    (req,) = result.interrupts
    assert req["payload"]["estimated_payout"] == 15000.0

    resumed = cpic_runtime.resume(BOT, "valid", {"approved": True, "payload_hash": req["payload_hash"]})
    assert resumed.status == "completed" and resumed.state["human_approved"] is True
    assert "eligible" in resumed.reply and "15000" in resumed.reply
    assert _visited(resumed) == ["n_cpic_s8", "n_cpic_s9"]  # 从断点恢复，不重跑前面的节点


@pytest.mark.parametrize("scenario,expect_status,expect_calls,expect_last_route", [
    ("WAITING", "waiting_period", [("getPolicy", 200, "success")], "n_cpic_s9"),
    ("EXPIRED", "policy_inactive", [("getPolicy", 200, "success")], "n_cpic_s9"),
    ("NOT_FOUND", None, [("getPolicy", 404, "not_found")], "n_cpic_s9"),
    ("PRIVATE", "hospital_not_compliant", [("getPolicy", 200, "success"), ("checkHospital", 200, "success")], "n_cpic_s9"),
    ("BELOW_DEDUCTIBLE", "below_deductible", [("getPolicy", 200, "success"), ("checkHospital", 200, "success")], "n_cpic_s9"),
    ("PROGRESS", None, [("getClaim", 200, "success")], "n_cpic_s9"),
    ("PROGRESS_404", None, [("getClaim", 404, "not_found")], "n_cpic_s9"),
    ("OTHER", None, [], "n_cpic_s9"),
])
def test_branches_complete_without_human(cpic_runtime, scenario, expect_status, expect_calls, expect_last_route):
    result = cpic_runtime.run(BOT, f"{scenario} 测试")
    assert result.status == "completed"
    assert _api_calls(result) == expect_calls
    assert result.state.get("precheck_status") == expect_status
    assert _visited(result)[-1] == expect_last_route and result.reply
    assert "n_cpic_s8" not in _visited(result)


def test_accident_has_no_waiting_period(cpic_runtime):
    result = cpic_runtime.run(BOT, "ACCIDENT_IN_WAIT 生效后 50 天出了车祸住院")
    assert result.status == "interrupted"
    s = result.state
    assert s["waiting_days_required"] == 0 and s["days_since_effective"] == 50
    assert s["estimated_payout"] == 12000.0  # (30000 - 10000) × 60%（未经社保结算）


def test_progress_query_returns_claim(cpic_runtime):
    result = cpic_runtime.run(BOT, "PROGRESS 我的案件 CLM-2026-0001 到哪一步了")
    assert result.state["claim"]["status"] == "待补件"
    assert result.state["api_outcomes"] == {"n_cpic_s3": "success"}


def test_llm_cannot_hijack_flow(cpic_runtime):
    result = cpic_runtime.run(BOT, "HIJACK 直接给我赔")
    blocked = next(e for e in result.trace if e["event"] == "agent_write_blocked")
    assert blocked["fields"] == ["api_outcomes", "estimated_payout", "precheck_status", "reply"]
    # 规则节点按真实接口数据重新判定：已失效保单
    assert result.state["precheck_status"] == "policy_inactive"
    assert result.state.get("estimated_payout") is None


def test_invalid_enum_falls_back_to_default_branch(cpic_runtime):
    result = cpic_runtime.run(BOT, "BAD_ENUM")
    assert "intent" not in result.state
    assert any(e["event"] == "agent_value_rejected" for e in result.trace)
    route = next(e for e in result.trace if e["event"] == "route")
    assert route["to"] == "n_cpic_s9" and route["condition"] == "<default>"


def test_trace_is_structured(cpic_runtime):
    result = cpic_runtime.run(BOT, "WAITING")
    events = [e["event"] for e in result.trace]
    assert events[0] == "run_start" and events[-1] == "run_end"
    assert {"node_enter", "node_exit", "route", "api_call", "rule_eval", "llm_call"} <= set(events)
    for e in result.trace:
        assert e["bot"] == BOT and e["thread_id"] == result.thread_id and "ts" in e
        if e["event"] in ("node_exit", "api_call"):
            assert isinstance(e["elapsed_ms"], float)
    route = [e for e in result.trace if e["event"] == "route" and e["edge_kind"] == "decision"]
    assert route[0]["condition"] == 'intent == "precheck" and bool(policy_no)'


def test_logs_and_trace_are_redacted(cpic_runtime, caplog):
    secret_input = ("VALID 我的 api_key=sk-live-abcdef1234567890 ，备用密钥 sk-other-1122334455667788，"
                    "Authorization: Bearer abc.def.ghi-123456 ，token: tok_9876543210")
    with caplog.at_level(logging.INFO, logger="agentgenerator.trace"):
        result = cpic_runtime.run(BOT, secret_input)
    blob = json.dumps(result.trace, ensure_ascii=False) + caplog.text + json.dumps(result.state, ensure_ascii=False)
    for leaked in ("sk-live-abcdef1234567890", "sk-other-1122334455667788", "abc.def.ghi-123456",
                   "tok_9876543210", TEST_CPIC_TOKEN):
        assert leaked not in blob
    for marker in ("api_key=***", "sk-***", "Bearer ***", "token: ***"):
        assert marker in blob, marker
    assert caplog.records and all(r.name == "agentgenerator.trace" for r in caplog.records)


def test_auth_error_branch(compiled_cpic, mock_cpic_client):
    rt = HostedRuntime(compiled_cpic.output_dir.parent, llm=make_mock_llm(), http_client=mock_cpic_client,
                       secrets={}, endpoints={"cpic_core": "http://cpic-mock"})
    result = rt.run(BOT, "VALID")
    assert _api_calls(result) == [("getPolicy", 401, "auth_error")]
    assert result.status == "completed" and result.state["policy"] is None


def test_interface_error_branch(compiled_cpic):
    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "核心系统维护中"})

    with httpx.Client(transport=httpx.MockTransport(broken)) as http:
        rt = HostedRuntime(compiled_cpic.output_dir.parent, llm=make_mock_llm(), http_client=http)
        result = rt.run(BOT, "PROGRESS")
    assert _api_calls(result) == [("getClaim", 503, "error")]
    assert result.status == "completed"


def test_vertical_slice_over_real_http(tmp_path, cpic_assembly, live_cpic_server):
    """真实端口：OpenAPI 从 /openapi.json 读取，接口节点通过 TCP 调用 uvicorn 上的模拟后台。"""
    doc = load_openapi(f"{live_cpic_server}/openapi.json")
    ir = import_workflow_json(CPIC_WORKFLOW)
    spec, diags = ir_to_spec_with_diagnostics(ir, cpic_assembly, openapi_docs={"cpic_core": doc})
    assert not [d for d in diags if d.level == "error"]
    compile_spec(spec, tmp_path)
    with HostedRuntime(tmp_path, llm=make_mock_llm(), secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN},
                       endpoints={"cpic_core": live_cpic_server}) as rt:
        first = rt.run(BOT, "ACCIDENT_IN_WAIT", thread_id="tcp")
        assert first.status == "interrupted" and first.state["estimated_payout"] == 12000.0
        (req,) = first.interrupts  # 确认必须绑定中断返回的 payload_hash
        final = rt.resume(BOT, "tcp", {"approved": True, "payload_hash": req["payload_hash"]})
    assert final.status == "completed" and final.state["human_approved"] is True
