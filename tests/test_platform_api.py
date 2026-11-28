"""平台 FastAPI 接口：导入 → 生成 Spec → 编译 → 运行 / 恢复（返回结果与脱敏轨迹）。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agentgenerator.api.app import create_app
from agentgenerator.config import Settings

from conftest import CPIC_WORKFLOW, SAMPLE2, TEST_CPIC_TOKEN, make_mock_llm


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


def test_platform_end_to_end(platform, cpic_assembly, tmp_path):
    assert platform.get("/api/health").json()["status"] == "ok"

    imported = platform.post("/api/workflows/import", json=json.loads(CPIC_WORKFLOW.read_text(encoding="utf-8")))
    assert imported.status_code == 200
    body = imported.json()
    wf_id = body["workflow_id"]
    assert wf_id == "7c3e1f0a9b2d4e6f8a1b2c3d4e5f6a7b" and len(body["ir"]["nodes"]) == 9
    assert any(d["code"] == "node_not_accepted" for d in body["diagnostics"])

    built = platform.post("/api/specs/build", json={"workflow_id": wf_id, "assembly": cpic_assembly}).json()
    assert built["spec"]["bot"]["name"] == "cpic_claim_assistant"
    assert not [d for d in built["diagnostics"] if d["level"] == "error"]

    compiled = platform.post("/api/bots/compile", json={"workflow_id": wf_id, "assembly": cpic_assembly,
                                                        "message": "M1 首版"})
    assert compiled.status_code == 200, compiled.text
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

    # 修改装配单再编译 -> 新版本 + 可对比
    cpic_assembly["nodes"]["cpic_s4"]["api"]["timeout_s"] = 5.0
    second = platform.post("/api/bots/compile", json={"workflow_id": wf_id, "assembly": cpic_assembly}).json()
    assert second["revision"] == 2
    assert [v["revision"] for v in platform.get("/api/bots/cpic_claim_assistant/versions").json()] == [1, 2]
    diff = platform.get("/api/bots/cpic_claim_assistant/diff", params={"from_rev": 1, "to_rev": 2}).json()
    assert diff["changed_nodes"] == ["n_cpic_s4"]


def test_platform_errors(platform, cpic_assembly, tmp_path):
    assert platform.post("/api/workflows/import", json={"edges": []}).status_code == 422
    assert platform.post("/api/workflows/import", json=[1, 2]).status_code == 422
    assert platform.post("/api/specs/build", json={"workflow_id": "nope"}).status_code == 404
    assert platform.post("/api/bots/ghost/runs", json={"user_input": "hi"}).status_code == 404

    # 样例 2 存在阻断性缺口 -> 422 + 结构化诊断
    wf = platform.post("/api/workflows/import", json=json.loads(SAMPLE2.read_text(encoding="utf-8"))).json()
    blocked = platform.post("/api/bots/compile", json={"workflow_id": wf["workflow_id"]})
    assert blocked.status_code == 422
    assert {"api_operation_unresolved"} <= {d["code"] for d in blocked.json()["detail"]["diagnostics"]}

    # 受管文件被手改 -> 409
    wf = platform.post("/api/workflows/import", json=json.loads(CPIC_WORKFLOW.read_text(encoding="utf-8"))).json()
    req = {"workflow_id": wf["workflow_id"], "assembly": cpic_assembly}
    assert platform.post("/api/bots/compile", json=req).status_code == 200
    graph_py = tmp_path / "generated/cpic_claim_assistant/agent/graph.py"
    graph_py.write_text(graph_py.read_text(encoding="utf-8") + "\n# hack\n", encoding="utf-8")
    conflict = platform.post("/api/bots/compile", json=req)
    assert conflict.status_code == 409 and conflict.json()["detail"]["modified_files"] == ["agent/graph.py"]
    assert platform.post("/api/bots/compile", json={**req, "force": True}).status_code == 200
