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
