"""真实大模型连通性验证（默认跳过；`pytest --live-llm -m live_llm -v` 运行）。

读取 .env 中的 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL（DeepSeek deepseek-flash 或本地 Qwen），不打印密钥。
"""
from __future__ import annotations

import json
import logging

import pytest

from agentgenerator.config import Settings
from agentgenerator.llm import check_connectivity, get_llm
from agentgenerator.runtime import HostedRuntime

pytestmark = pytest.mark.live_llm


@pytest.fixture(scope="module")
def live_settings() -> Settings:
    settings = Settings()
    if not settings.llm_configured():
        pytest.skip("未配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL")
    return settings


def test_llm_connectivity(live_settings, capsys):
    result = check_connectivity(live_settings)
    print(f"\n[live-llm] model={result['model']} base_url={result['base_url']} "
          f"elapsed_ms={result['elapsed_ms']} reply={result['reply']!r}")
    assert result["reply"], "模型返回为空"
    assert "OK" in result["reply"].upper()
    assert live_settings.llm_api_key.get_secret_value() not in json.dumps(result, ensure_ascii=False)


def test_live_llm_drives_cpic_bot(live_settings, compiled_cpic, mock_cpic_client, caplog):
    """真实模型担任接待/答复 Agent，跑一条理赔进度查询链路（接口仍为本地模拟后台）。"""
    from conftest import TEST_CPIC_TOKEN

    rt = HostedRuntime(compiled_cpic.output_dir.parent, llm=get_llm(live_settings), http_client=mock_cpic_client,
                       secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN}, endpoints={"cpic_core": "http://cpic-mock"})
    with caplog.at_level(logging.INFO, logger="agentgenerator.trace"):
        result = rt.run("cpic_claim_assistant", "你好，我想查一下理赔案件 CLM-2026-0001 现在到哪一步了？")
    print(f"\n[live-llm] intent={result.state.get('intent')} claim_id={result.state.get('claim_id')}")
    print(f"[live-llm] reply={result.reply}")
    assert result.status == "completed"
    assert result.state.get("intent") == "progress_query"
    assert result.state.get("claim_id") == "CLM-2026-0001"
    assert result.state["api_outcomes"] == {"n_cpic_s3": "success"}
    assert result.reply and ("补" in result.reply or "出院小结" in result.reply)
    key = live_settings.llm_api_key.get_secret_value()
    assert key not in caplog.text and key not in json.dumps(result.to_dict(), ensure_ascii=False)


def test_live_builder_prefill_and_chat_are_controlled(live_settings, cpic_openapi):
    """真实模型担任 AI 预填助手与建造助手：输出必须经过服务端 PatchOp 校验，大模型建议最高只给 medium、只提议不落盘。"""
    from agentgenerator.builder import PrefillContext, generate_prefill, plan_chat
    from agentgenerator.gaps import compute_gaps
    from agentgenerator.importer import import_workflow_json
    from agentgenerator.ir_to_spec import ir_to_spec
    from agentgenerator.patching import apply_patch, parse_ops

    from conftest import SAMPLE2

    llm = get_llm(live_settings)
    ir = import_workflow_json(SAMPLE2)
    spec = ir_to_spec(ir)
    proposals = generate_prefill(PrefillContext(spec=spec, ir=ir, docs={"cpic_core": cpic_openapi}, llm=llm))
    llm_props = [p for p in proposals if "llm" in p.provenance]
    print(f"\n[live-llm] prefill proposals={len(proposals)} llm={len(llm_props)}")
    for p in llm_props:
        print(f"[live-llm]   {p.confidence:<6} {p.slot}: {p.summary[:60]}")
        assert p.confidence in ("medium", "low")
    assert llm_props, "大模型应至少为 Agent 提示词 / 接口绑定给出一条建议"
    current = spec
    for p in proposals:  # 每条建议都能通过类型化补丁校验并应用
        current = apply_patch(current, parse_ops(p.ops), ir=ir).spec

    report = compute_gaps(spec, ir=ir)
    plan = plan_chat("给这个 Bot 加一条边界：不提供任何医疗诊断建议，并把显示名改成“水情值班助手”", spec, report, llm=llm)
    print(f"[live-llm] chat intent={plan.intent} reply={plan.reply[:120]!r}")
    assert plan.intent in ("llm_proposal", "llm_reply") and not plan.ops
    if plan.proposed_ops:
        apply_patch(spec, plan.proposed_ops)
