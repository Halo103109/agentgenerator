from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from agentgenerator.compiler import compile_spec
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec
from agentgenerator.llm import MockChatModel
from agentgenerator.mock_cpic.app import create_app as create_mock_cpic
from agentgenerator.openapi_client import parse_openapi
from agentgenerator.runtime import HostedRuntime

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE1 = FIXTURES / "sample1_cpic_policy_single_node.json"
SAMPLE2 = FIXTURES / "sample2_water_regime_two_nodes.json"
CPIC_WORKFLOW = FIXTURES / "cpic_medical_claim_workflow.json"
CPIC_ASSEMBLY = FIXTURES / "cpic_claim_assembly.yaml"

# 假凭证（形如 sk-...，用于验证注入与脱敏；不是任何真实密钥）
TEST_CPIC_TOKEN = "sk-test-cpic-0123456789abcdef"

# 用户输入 -> 接待 Agent（Mock LLM）应抽取出的字段。故意混入 "25,000元"、"是" 等需要校正的值。
INTAKE_SCRIPT: dict[str, dict[str, Any]] = {
    "VALID": {"intent": "precheck", "policy_no": "CPIC-2025-001", "incident_type": "illness",
              "visit_type": "inpatient", "incident_date": "2026-06-10", "hospital_name": "北京协和医院",
              "total_amount": "25,000元", "social_insurance_settled": "是"},
    "WAITING": {"intent": "precheck", "policy_no": "CPIC-2026-WAIT", "incident_type": "illness",
                "visit_type": "outpatient", "incident_date": "2026-11-20", "hospital_name": "北京协和医院",
                "total_amount": 8000, "social_insurance_settled": True},
    "ACCIDENT_IN_WAIT": {"intent": "precheck", "policy_no": "CPIC-2026-WAIT", "incident_type": "accident",
                         "visit_type": "inpatient", "incident_date": "2026-11-20", "hospital_name": "上海瑞金医院",
                         "total_amount": 30000, "social_insurance_settled": False},
    "NOT_FOUND": {"intent": "precheck", "policy_no": "CPIC-404-NONE", "incident_type": "illness",
                  "incident_date": "2026-06-10", "hospital_name": "北京协和医院", "total_amount": 20000},
    "EXPIRED": {"intent": "precheck", "policy_no": "CPIC-2020-EXP", "incident_type": "illness",
                "incident_date": "2026-05-01", "hospital_name": "北京协和医院", "total_amount": 20000},
    "PRIVATE": {"intent": "precheck", "policy_no": "CPIC-2025-001", "incident_type": "illness",
                "incident_date": "2026-06-10", "hospital_name": "美好私立诊所", "total_amount": 50000,
                "social_insurance_settled": True},
    "BELOW_DEDUCTIBLE": {"intent": "precheck", "policy_no": "CPIC-2025-001", "incident_type": "illness",
                         "incident_date": "2026-06-10", "hospital_name": "北京协和医院", "total_amount": 6000,
                         "social_insurance_settled": True},
    "PROGRESS": {"intent": "progress_query", "claim_id": "CLM-2026-0001"},
    "PROGRESS_404": {"intent": "progress_query", "claim_id": "CLM-9999-0000"},
    "OTHER": {"intent": "other", "visit_type": "outpatient"},
    # 大模型“越权”：试图直接写预审结论、接口结果等未授权字段，且给出非法枚举
    "HIJACK": {"intent": "precheck", "policy_no": "CPIC-2020-EXP", "incident_type": "illness",
               "incident_date": "2026-05-01", "precheck_status": "eligible", "estimated_payout": 999999,
               "api_outcomes": {"n_cpic_s4": "success"}, "reply": "全额赔付！"},
    "BAD_ENUM": {"intent": "please_pay_me", "policy_no": "CPIC-2025-001"},
}


def _system_and_human(messages: list) -> tuple[str, dict]:
    system = next((m.content for m in messages if m.type == "system"), "")
    human_msgs = [m.content for m in messages if m.type == "human"]
    try:
        human = json.loads(human_msgs[0]) if human_msgs else {}
    except ValueError:
        human = {}
    return str(system), human


def scripted_llm_handler(messages: list) -> str:
    system, human = _system_and_human(messages)
    user_input = str(human.get("用户输入", ""))
    if "理赔接待员" in system:
        key = next((k for k in sorted(INTAKE_SCRIPT, key=len, reverse=True) if user_input.startswith(k)), "OTHER")
        return "<think>先识别意图</think>\n```json\n" + json.dumps(INTAKE_SCRIPT[key], ensure_ascii=False) + "\n```"
    context = human.get("上下文", {})
    summary = {k: context.get(k) for k in ("precheck_status", "estimated_payout", "human_approved") if k in context}
    return json.dumps({"reply": f"答复：{json.dumps(summary, ensure_ascii=False)}"}, ensure_ascii=False)


def make_mock_llm() -> MockChatModel:
    return MockChatModel(handler=scripted_llm_handler)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--live-llm", action="store_true", default=False,
                     help="运行需要真实大模型（.env 中 LLM_* 配置）的连通性测试")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--live-llm"):
        return
    skip = pytest.mark.skip(reason="真实大模型测试默认跳过；使用 `pytest --live-llm -m live_llm` 运行")
    for item in items:
        if "live_llm" in item.keywords:
            item.add_marker(skip)


# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_workspace_db(tmp_path_factory, monkeypatch):
    """M2：每个测试使用独立的 SQLite 工作区数据库与凭证文件，绝不触碰仓库里的 .agentgenerator/。"""
    ws = tmp_path_factory.mktemp("workspace")
    monkeypatch.setenv("WORKSPACE_DB", str(ws / "workspace.db"))
    monkeypatch.setenv("SECRET_VAULT_FILE", str(ws / "secrets.json"))
    yield ws


@pytest.fixture(scope="session")
def mock_cpic_app():
    return create_mock_cpic(api_token=TEST_CPIC_TOKEN)


@pytest.fixture(scope="session")
def mock_cpic_client(mock_cpic_app) -> TestClient:
    return TestClient(mock_cpic_app, base_url="http://cpic-mock")


@pytest.fixture(scope="session")
def cpic_openapi(mock_cpic_client):
    return parse_openapi(mock_cpic_client.get("/openapi.json").json())


@pytest.fixture()
def cpic_assembly() -> dict[str, Any]:
    return yaml.safe_load(CPIC_ASSEMBLY.read_text(encoding="utf-8"))  # 每个测试独立副本，可放心修改


@pytest.fixture()
def cpic_spec(cpic_openapi, cpic_assembly):
    return ir_to_spec(import_workflow_json(CPIC_WORKFLOW), cpic_assembly, openapi_docs={"cpic_core": cpic_openapi})


@pytest.fixture()
def compiled_cpic(tmp_path, cpic_spec):
    return compile_spec(cpic_spec, tmp_path / "generated")


@pytest.fixture()
def cpic_runtime(compiled_cpic, mock_cpic_client) -> HostedRuntime:
    return HostedRuntime(
        compiled_cpic.output_dir.parent,
        llm=make_mock_llm(),
        http_client=mock_cpic_client,
        secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN},
        endpoints={"cpic_core": "http://cpic-mock"},
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def live_cpic_server():
    """在后台线程里用 uvicorn 真实监听端口，供真实 HTTP / 独立剥离测试调用。"""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_mock_cpic(api_token=TEST_CPIC_TOKEN), host="127.0.0.1",
                                           port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base_url + "/openapi.json", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:  # pragma: no cover
        raise RuntimeError("mock CPIC server failed to start")
    yield base_url
    server.should_exit = True
    thread.join(timeout=5)


# ---------------------------------------------------------------------------
# M2 装配工作台
# ---------------------------------------------------------------------------
CPIC_OPENAPI_URL = "http://cpic-mock/openapi.json"


@pytest.fixture()
def make_workbench(tmp_path, mock_cpic_client):
    """创建 M2 平台应用（独立 SQLite / 凭证文件 / 产物目录）。默认不注入凭证，用于验证托管凭证流程。"""
    from agentgenerator.api.app import create_app
    from agentgenerator.config import Settings

    def factory(**overrides: Any) -> TestClient:
        kwargs: dict[str, Any] = dict(
            settings=Settings(_env_file=None, llm_api_key="unused-in-tests"),
            llm=make_mock_llm(),
            http_client=mock_cpic_client,
            endpoints={"cpic_core": "http://cpic-mock"},
            generated_dir=tmp_path / "generated",
            spec_store_dir=tmp_path / "specs",
            db_path=tmp_path / "workspace.db",
            secret_vault_path=tmp_path / "secrets.json",
            builder_llm=None,
            web_dist_dir=tmp_path / "no_web_dist",
        )
        kwargs.update(overrides)
        return TestClient(create_app(**kwargs))

    return factory


@pytest.fixture()
def workbench(make_workbench) -> TestClient:
    return make_workbench()


def new_cpic_session(client: TestClient, *, prefill: bool = True) -> dict[str, Any]:
    """一键载入太平洋试点 → （可选）加载 OpenAPI 并一键应用高把握预填，返回会话视图。"""
    view = client.post("/api/sessions", json={"sample": "cpic", "openapi_url": CPIC_OPENAPI_URL}).json()
    if not prefill:
        return view
    sid = view["session"]["session_id"]
    resp = client.post(f"/api/sessions/{sid}/prefill", json={
        "openapi_url": CPIC_OPENAPI_URL, "apply_high_confidence": True, "base_revision": view["session"]["revision"]})
    assert resp.status_code == 200, resp.text
    return resp.json()["session"]
