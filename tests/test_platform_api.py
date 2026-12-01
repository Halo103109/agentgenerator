"""平台 FastAPI 接口：工作台会话导入 → 预填 → 编译 → 运行 / 恢复 → 版本对比（返回结果与脱敏轨迹）。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agentgenerator.api.app import create_app
from agentgenerator.config import Settings

from conftest import CPIC_OPENAPI_URL, SAMPLE2, TEST_CPIC_TOKEN, make_mock_llm


@pytest.fixture()
def platform(tmp_path, mock_cpic_client, cpic_openapi):
    app = create_app(
        settings=Settings(_env_file=None, llm_api_key="unused-in-tests"),
        llm=make_mock_llm(),
        http_client=mock_cpic_client,
        secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN},
        endpoints={"cpic_core": "http://cpic-mock"},
        generated_dir=tmp_path / "generated",
        spec_store_dir=tmp_path / "specs",
        openapi_docs={"cpic_core": cpic_openapi},
    )
    return TestClient(app)


def _create_ready_cpic_session(platform: TestClient) -> tuple[str, int]:
    created = platform.post("/api/sessions", json={"sample": "cpic", "openapi_url": CPIC_OPENAPI_URL})
    assert created.status_code == 200, created.text
    view = created.json()
    sid, rev = view["session"]["session_id"], view["session"]["revision"]
    pre = platform.post(f"/api/sessions/{sid}/prefill", json={
        "openapi_url": CPIC_OPENAPI_URL, "apply_high_confidence": True, "base_revision": rev})
    assert pre.status_code == 200, pre.text
    rev = pre.json()["session"]["session"]["revision"]
    reviewed = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev, "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8", "reviewed": True}]})
    assert reviewed.status_code == 200, reviewed.text
    return sid, reviewed.json()["revision"]


def test_platform_end_to_end(platform, tmp_path):
    assert platform.get("/api/health").json()["status"] == "ok"

    sid, rev = _create_ready_cpic_session(platform)
    compiled = platform.post(f"/api/sessions/{sid}/compile", json={"message": "M2 首版"})
    assert compiled.status_code == 200, compiled.text
    assert compiled.json()["bot_name"] == "cpic_claim_assistant"
    assert compiled.json()["revision"] == 1 and "agent/graph.py" in compiled.json()["files"]
    assert (tmp_path / "generated/cpic_claim_assistant/agent/__init__.py").exists()

    run = platform.post("/api/bots/cpic_claim_assistant/runs",
                        json={"user_input": "VALID 帮我预审，我的 token=abc123secret", "thread_id": "api-1"}).json()
    assert run["status"] == "interrupted" and run["interrupts"][0]["node_id"] == "n_cpic_s8"
    assert run["state"]["estimated_payout"] == 15000.0
    assert "abc123secret" not in json.dumps(run, ensure_ascii=False)

    resumed = platform.post("/api/bots/cpic_claim_assistant/runs/api-1/resume",
                            json={"value": {"approved": True, "payload_hash": run["interrupts"][0]["payload_hash"]}})
    assert resumed.json()["status"] == "completed" and resumed.json()["reply"]
    assert [e["event"] for e in resumed.json()["trace"]][0] == "run_resume"

    # 通过工作台补丁修改超时再编译 -> 新版本 + 可对比
    patched = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 5.0}}],
    })
    assert patched.status_code == 200, patched.text
    second = platform.post(f"/api/sessions/{sid}/compile", json={}).json()
    assert second["revision"] == 2
    assert [v["revision"] for v in platform.get("/api/bots/cpic_claim_assistant/versions").json()] == [1, 2]
    diff = platform.get("/api/bots/cpic_claim_assistant/diff", params={"from_rev": 1, "to_rev": 2}).json()
    assert diff["changed_nodes"] == ["n_cpic_s4"]


def test_platform_errors(platform, tmp_path):
    # M1 历史裸接口已移除
    assert platform.post("/api/workflows/import", json={}).status_code == 404
    assert platform.post("/api/specs/build", json={"workflow_id": "x"}).status_code == 404
    assert platform.post("/api/bots/compile", json={"workflow_id": "x"}).status_code == 404

    assert platform.post("/api/sessions", json={"workflow": {"edges": []}}).status_code == 422
    assert platform.post("/api/sessions", json={"workflow_id": "nope"}).status_code == 404
    assert platform.post("/api/bots/ghost/runs", json={"user_input": "hi"}).status_code == 404

    # 样例 2 存在阻断性缺口 -> 422 + 结构化缺口
    sess2 = platform.post("/api/sessions", json={"workflow": json.loads(SAMPLE2.read_text(encoding="utf-8"))}).json()
    blocked = platform.post(f"/api/sessions/{sess2['session']['session_id']}/compile", json={})
    assert blocked.status_code == 422
    assert {"api_binding_missing", "node_not_accepted"} <= {g["code"] for g in blocked.json()["detail"]["gaps"]}

    # 受管文件被手改 -> 409，force=True 可覆盖
    sid, _ = _create_ready_cpic_session(platform)
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    graph_py = tmp_path / "generated/cpic_claim_assistant/agent/graph.py"
    graph_py.write_text(graph_py.read_text(encoding="utf-8") + "\n# hack\n", encoding="utf-8")
    conflict = platform.post(f"/api/sessions/{sid}/compile", json={})
    assert conflict.status_code == 409 and conflict.json()["detail"]["modified_files"] == ["agent/graph.py"]
    assert platform.post(f"/api/sessions/{sid}/compile", json={"force": True}).status_code == 200
