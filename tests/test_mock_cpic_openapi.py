"""本地模拟太平洋后台 + OpenAPI 解析器（含 ASGITransport 与真实 HTTP 端口）。"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from agentgenerator.mock_cpic.app import create_app
from agentgenerator.openapi_client import OpenAPIClient, aload_openapi_from_asgi, load_openapi, parse_openapi

from conftest import TEST_CPIC_TOKEN

AUTH = {"Authorization": f"Bearer {TEST_CPIC_TOKEN}"}


@pytest.mark.parametrize("policy_no,status,waiting", [
    ("CPIC-2025-001", "有效", 90), ("CPIC-2026-WAIT", "有效", 90), ("CPIC-2020-EXP", "已失效", 90)])
def test_policies(mock_cpic_client, policy_no, status, waiting):
    body = mock_cpic_client.get(f"/policies/{policy_no}", headers=AUTH).json()
    assert body["status"] == status and body["waiting_period_days"] == waiting
    assert body["annual_deductible"] == 10000 and body["hospital_requirement"] == "二级及以上公立医院普通部"
    assert body["payout_ratio_with_social"] == 1.0 and body["payout_ratio_without_social"] == 0.6


def test_policy_not_found_and_auth(mock_cpic_client):
    assert mock_cpic_client.get("/policies/CPIC-NOPE", headers=AUTH).status_code == 404
    assert mock_cpic_client.get("/policies/CPIC-2025-001").status_code == 401
    assert mock_cpic_client.get("/policies/CPIC-2025-001",
                                headers={"Authorization": "Bearer wrong"}).status_code == 401


@pytest.mark.parametrize("name,department,compliant", [
    ("北京协和医院", "普通部", True), ("上海瑞金医院", "普通部", True), ("杭州市西溪医院", "普通部", True),
    ("北京协和医院", "特需部", False), ("美好私立诊所", "普通部", False), ("社区卫生服务站", "普通部", False),
    ("某某私立诊所", "普通部", False),
])
def test_hospital_check(mock_cpic_client, name, department, compliant):
    body = mock_cpic_client.get("/hospitals/check", params={"name": name, "department": department},
                                headers=AUTH).json()
    assert body["compliant"] is compliant and body["reason"]


def test_claims(mock_cpic_client):
    body = mock_cpic_client.get("/claims/CLM-2026-0001", headers=AUTH).json()
    assert body["status"] == "待补件" and body["pending_documents"] == ["出院小结", "住院费用汇总明细清单"]
    assert "3–5 个工作日" in body["expected_days"]
    assert mock_cpic_client.get("/claims/CLM-2026-0002", headers=AUTH).json()["paid_amount"] == 15000
    assert mock_cpic_client.get("/claims/CLM-0000", headers=AUTH).status_code == 404


def test_openapi_parsing(cpic_openapi):
    assert set(cpic_openapi.operations) == {"getPolicy", "checkHospital", "getClaim"}
    op = cpic_openapi.operation("getPolicy")
    assert (op.method, op.path, op.path_params) == ("GET", "/policies/{policy_no}", ["policy_no"])
    assert {"status", "waiting_period_days", "annual_deductible"} <= set(op.responses["200"]["fields"])
    assert "404" in op.responses
    hospital = cpic_openapi.operation("checkHospital")
    assert [(p.name, p.required) for p in hospital.parameters] == [("name", True), ("department", False)]
    assert cpic_openapi.security_schemes  # HTTPBearer
    with pytest.raises(KeyError):
        cpic_openapi.operation("postClaim")


def test_openapi_via_asgi_transport():
    doc = asyncio.run(aload_openapi_from_asgi(create_app()))
    assert set(doc.operations) == {"getPolicy", "checkHospital", "getClaim"}


def test_openapi_and_calls_over_real_http(live_cpic_server, tmp_path):
    doc = load_openapi(f"{live_cpic_server}/openapi.json")  # 真实端口读取 /openapi.json
    with OpenAPIClient(doc, live_cpic_server, token=TEST_CPIC_TOKEN) as client:
        assert client.call("getPolicy", policy_no="CPIC-2025-001").json()["status"] == "有效"
        assert client.call("getClaim", claim_id="CLM-NONE").status_code == 404
        assert client.call("checkHospital", name="北京协和医院").json()["compliant"] is True
        with pytest.raises(ValueError):
            client.call("getPolicy")
    # 本地 schema 文件同样可解析
    path = tmp_path / "cpic_openapi.json"
    path.write_text(httpx.get(f"{live_cpic_server}/openapi.json").text, encoding="utf-8")
    assert set(load_openapi(path).operations) == set(doc.operations)


def test_parse_rejects_non_openapi():
    with pytest.raises(ValueError):
        parse_openapi({"info": {}})
