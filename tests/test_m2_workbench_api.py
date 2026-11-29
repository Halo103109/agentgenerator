"""M2 装配工作台 REST API 集成测试：太平洋理赔完整只读链路（正常 / 查无记录 / 鉴权失败 / 接口 503）、
AI 预填、Typed Patch 乐观锁、变更自动令验证失效、开发待办闭环、托管凭证、重启不丢、静态前端路由。"""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import CPIC_OPENAPI_URL, SAMPLE2, TEST_CPIC_TOKEN, make_mock_llm, new_cpic_session

BOT = "cpic_claim_assistant"


def sid_rev(view):
    return view["session"]["session_id"], view["session"]["revision"]


def gap_ids(view, severity=None):
    return {g["gap_id"] for g in view["gaps"] if severity is None or g["severity"] == severity}


def put_token(client, sid, value=TEST_CPIC_TOKEN):
    resp = client.put("/api/secrets/CPIC_API_TOKEN", json={"value": value, "session_id": sid})
    assert resp.status_code == 200, resp.text
    return resp.json()


def do_test_call(client, sid, node_id, **body):
    resp = client.post(f"/api/sessions/{sid}/nodes/{node_id}/test-call", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def review_s8(client, sid, rev):
    resp = client.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev, "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8", "reviewed": True}]})
    assert resp.status_code == 200, resp.text
    return resp.json()["session"]


# =============================================================================
# 太平洋理赔完整只读全链路
# =============================================================================
def test_cpic_full_readonly_chain(workbench):
    c = workbench
    assert {s["key"] for s in c.get("/api/samples").json()} == {"cpic", "water"}
    created = c.post("/api/sessions", json={"sample": "cpic", "openapi_url": CPIC_OPENAPI_URL}).json()
    sid, rev = sid_rev(created)
    assert rev == 1 and created["gap_summary"]["blocking"] == 8
    assert created["canvas"]["nodes"][0]["x"] == -520 and created["canvas"]["nodes"][0]["color"] == "#BBDEFB"
    assert created["messages"][0]["intent"] == "welcome" and "一键 AI 预填" in created["messages"][0]["content"]
    assert created["upstream"]["n_cpic_s4"]["operation_hint"] == "getPolicy"
    assert created["test_hints"]["getPolicy"] == {"policy_no": "CPIC-2025-001"}

    # 1) 一键 AI 预填：OpenAPI + 历史装配单，按置信度分组，一键应用高把握项
    pre = c.post(f"/api/sessions/{sid}/prefill", json={"openapi_url": CPIC_OPENAPI_URL, "base_revision": rev}).json()
    assert pre["loaded_capability"] == "cpic_core" and len(pre["groups"]["high"]) == 21 and not pre["applied"]
    applied = c.post(f"/api/sessions/{sid}/prefill/apply",
                     json={"base_revision": rev, "min_confidence": "high"}).json()
    assert len(applied["applied"]) == 21 and applied["revision"] == 2 and not applied["failed"]
    view = applied["session"]
    meta = view["field_meta"]["nodes.n_cpic_s4.api.operation_id"]
    assert meta["status"] == "ai_prefilled" and meta["confidence"] == "high"
    assert meta["provenance"] == "history_assembly+openapi"
    assert gap_ids(view, "blocking") == {"node_not_accepted:n_cpic_s8"}
    assert {"secret_not_configured:n_cpic_s4", "api_not_verified:n_cpic_s4"} <= gap_ids(view)
    assert view["capabilities"][0]["capability_id"] == "cpic_core"

    # 2) 编译门禁：仍有阻断缺口 → 422 + 缺口清单
    blocked = c.post(f"/api/sessions/{sid}/compile", json={})
    assert blocked.status_code == 422 and blocked.json()["detail"]["gaps"][0]["code"] == "node_not_accepted"

    # 3) 鉴权失败分支：未录凭证时试调 → 401 / auth_error，记录为 failed
    failed = do_test_call(c, sid, "n_cpic_s4", params={"policy_no": "CPIC-2025-001"})
    v = failed["verification"]
    assert (v["status"], v["status_code"], v["outcome"]) == ("failed", 401, "auth_error")
    assert "api_verification_failed:n_cpic_s4" in gap_ids(failed["session"])

    # 4) 托管凭证：只返回引用名与已配置标记，绝不回显明文
    desc = put_token(c, sid)
    assert desc["configured"] and desc["origins"] == ["http://cpic-mock:80"] and "value" not in desc
    listing = c.get("/api/secrets").json()
    assert TEST_CPIC_TOKEN not in json.dumps(listing) and listing[0]["configured"] is True

    # 5) 真实试调：正常查到 / 查无记录 / 医院校验
    ok = do_test_call(c, sid, "n_cpic_s4", params={"policy_no": "CPIC-2025-001"})["verification"]
    assert (ok["status"], ok["status_code"]) == ("verified", 200)
    assert ok["response_summary"]["body"]["policy_no"] == "CPIC-2025-001"
    assert ok["request_summary"]["headers"] == {"Authorization": "***"}
    nf = do_test_call(c, sid, "n_cpic_s3", params={"claim_id": "CLM-404"})["verification"]
    assert (nf["status"], nf["outcome"]) == ("failed", "not_found") and "查无此单" in nf["note"]
    do_test_call(c, sid, "n_cpic_s3", inputs={"claim_id": "CLM-2026-0001"})  # 走参数映射求值
    view = do_test_call(c, sid, "n_cpic_s6", params={"name": "北京协和医院"})["session"]
    assert {nid: view["verifications"][nid]["status"] for nid in ("n_cpic_s3", "n_cpic_s4", "n_cpic_s6")} == \
        {"n_cpic_s3": "verified", "n_cpic_s4": "verified", "n_cpic_s6": "verified"}
    assert not [g for g in view["gaps"] if g["owner_role"] == "dev"]
    assert all(n["verification"] == "verified" for n in view["canvas"]["nodes"] if n["execution_type"] == "api")
    assert TEST_CPIC_TOKEN not in json.dumps(view)

    # 6) 业务确认 → 编译发布 → 在线试跑（含人工确认暂停与恢复）
    view = review_s8(c, sid, view["session"]["revision"])
    assert gap_ids(view, "blocking") == set()
    compiled = c.post(f"/api/sessions/{sid}/compile", json={"message": "M2 工作台首发"})
    assert compiled.status_code == 200, compiled.text
    assert compiled.json()["bot_name"] == BOT and compiled.json()["revision"] == 1
    assert compiled.json()["session"]["session"]["compiled"]["bot_name"] == BOT
    run = c.post(f"/api/bots/{BOT}/runs", json={"user_input": "VALID 帮我预审", "thread_id": "wb-1"}).json()
    assert run["status"] == "interrupted" and run["interrupts"][0]["node_id"] == "n_cpic_s8"
    assert [e["outcome"] for e in run["trace"] if e["event"] == "api_call"] == ["success", "success"]
    resumed = c.post(f"/api/bots/{BOT}/runs/wb-1/resume",
                     json={"value": {"approved": True, "payload_hash": run["interrupts"][0]["payload_hash"]}}).json()
    assert resumed["status"] == "completed" and "15000" in resumed["reply"]
    not_found = c.post(f"/api/bots/{BOT}/runs", json={"user_input": "NOT_FOUND"}).json()
    assert [(e["status_code"], e["outcome"]) for e in not_found["trace"] if e["event"] == "api_call"] == \
        [(404, "not_found")]
    assert not_found["status"] == "completed"
    progress = c.post(f"/api/bots/{BOT}/runs", json={"user_input": "PROGRESS"}).json()
    assert progress["state"]["claim"]["status"] == "待补件"

    # 7) 编译后的 Diff：与基线对比有变化；与已发布版本对比无差异
    diff = c.get(f"/api/sessions/{sid}/diff").json()
    assert "n_cpic_s4" in diff["changed_nodes"] and "policy_no" in diff["added_fields"]
    assert c.get(f"/api/sessions/{sid}/diff", params={"against": "compiled"}).json()["text_diff"] == ""


def test_auth_failure_and_503_branches_at_runtime(make_workbench):
    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openapi.json"):
            return httpx.Response(404)
        return httpx.Response(503, json={"detail": "核心系统维护中"})

    # 鉴权失败：会话编译后不录凭证直接试跑 → 401 走 auth_error / error 出口
    c = make_workbench()
    view = new_cpic_session(c)
    sid, rev = sid_rev(view)
    review_s8(c, sid, rev)
    assert c.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    run = c.post(f"/api/bots/{BOT}/runs", json={"user_input": "VALID"}).json()
    assert [(e["status_code"], e["outcome"]) for e in run["trace"] if e["event"] == "api_call"] == [(401, "auth_error")]
    assert run["status"] == "completed" and run["state"]["policy"] is None

    # 接口 503：试调记录 failed / error；运行走 error 出口
    with httpx.Client(transport=httpx.MockTransport(broken)) as http:
        c503 = make_workbench(http_client=http, db_path=c.app.state.db.path)
        put_token(c503, sid)
        v = do_test_call(c503, sid, "n_cpic_s3", params={"claim_id": "CLM-2026-0001"})["verification"]
        assert (v["status"], v["status_code"], v["outcome"]) == ("failed", 503, "error")
        run = c503.post(f"/api/bots/{BOT}/runs", json={"user_input": "PROGRESS"}).json()
        assert [(e["status_code"], e["outcome"]) for e in run["trace"] if e["event"] == "api_call"] == [(503, "error")]
        assert run["status"] == "completed"


# =============================================================================
# Typed Patch：乐观锁、dry_run、变更自动令验证失效
# =============================================================================
def test_optimistic_lock_dry_run_and_invalidation(workbench):
    c = workbench
    view = new_cpic_session(c)
    sid, rev = sid_rev(view)
    put_token(c, sid)
    do_test_call(c, sid, "n_cpic_s6", params={"name": "北京协和医院"})
    do_test_call(c, sid, "n_cpic_s4", params={"policy_no": "CPIC-2025-001"})

    # dry_run：返回 Diff、新缺口、类型切换影响，且不落盘
    preview = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev, "dry_run": True, "ops": [
        {"op": "set_node_execution_type", "node_id": "n_cpic_s6", "execution_type": "rule"}]}).json()
    assert preview["dry_run"] and preview["invalidates"] == ["n_cpic_s6"]
    assert preview["previews"][0]["cleared"][0] == "接口绑定 cpic_core.checkHospital"
    assert "-  execution_type: api" in preview["diff"] or "execution_type: rule" in preview["diff"]
    assert c.get(f"/api/sessions/{sid}").json()["session"]["revision"] == rev
    tp = c.get(f"/api/sessions/{sid}/nodes/n_cpic_s6/type-preview", params={"to": "agent"}).json()
    assert tp["to_type"] == "agent" and tp["warnings"]

    # 超时调整不令试调失效
    r = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev, "ops": [
        {"op": "update_node_config", "node_id": "n_cpic_s6", "api": {"timeout_s": 3}}]}).json()
    assert r["invalidated_nodes"] == [] and r["session"]["verifications"]["n_cpic_s6"]["status"] == "verified"
    assert r["session"]["field_meta"]["nodes.n_cpic_s6.api.timeout_s"]["status"] == "user_confirmed"

    # 过期的 base_revision → 409
    stale = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev, "ops": [
        {"op": "update_node_config", "node_id": "n_cpic_s6", "api": {"timeout_s": 4}}]})
    assert stale.status_code == 409 and stale.json()["detail"]["current_revision"] == rev + 1

    # 参数映射变更 → 旧试调自动失效、缺口提示重新试调
    r = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev + 1, "ops": [
        {"op": "update_node_config", "node_id": "n_cpic_s6", "api": {"query_params": {"name": "hospital_name",
                                                                                     "department": "visit_type"}}}]})
    body = r.json()
    assert body["invalidated_nodes"] == ["n_cpic_s6"]
    assert body["session"]["verifications"]["n_cpic_s6"]["status"] == "invalidated"
    assert body["session"]["verifications"]["n_cpic_s4"]["status"] == "verified"
    assert "api_verification_stale:n_cpic_s6" in gap_ids(body["session"])
    records = c.get(f"/api/sessions/{sid}/verifications", params={"node_id": "n_cpic_s6"}).json()
    assert records[-1]["status"] == "invalidated" and "自动失效" in records[-1]["note"]

    # 契约变更（服务地址）→ 所有绑定该能力的接口节点都失效
    view = body["session"]
    cap = next(x for x in view["spec"]["capabilities"] if x["id"] == "cpic_core")
    cap["base_url"] = "http://localhost:8901"
    r = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": view["session"]["revision"], "ops": [
        {"op": "upsert_capability", "capability": cap}]}).json()
    assert r["invalidated_nodes"] == ["n_cpic_s3", "n_cpic_s4", "n_cpic_s6"]
    assert r["session"]["verifications"]["n_cpic_s4"]["status"] == "invalidated"

    # 非法补丁 → 422（带出错操作序号），会话版本不变
    bad = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": r["revision"], "ops": [
        {"op": "set_entry", "node_id": "n_cpic_s1"}, {"op": "update_edge", "edge_id": "nope", "is_default": True}]})
    assert bad.status_code == 422 and bad.json()["detail"]["op_index"] == 1
    assert c.post(f"/api/sessions/{sid}/patches", json={"base_revision": r["revision"],
                                                        "ops": [{"op": "drop_table"}]}).status_code == 422


# =============================================================================
# 开发待办闭环
# =============================================================================
def test_dev_ticket_closes_after_fix_and_successful_test_call(workbench):
    c = workbench
    view = new_cpic_session(c, prefill=False)
    sid, rev = sid_rev(view)
    t = c.post(f"/api/sessions/{sid}/tickets", json={"gap_id": "api_binding_missing:n_cpic_s4",
                                                      "assignee": "dev-zhang"}).json()
    ticket = t["ticket"]
    assert t["created"] and ticket["status"] == "open" and ticket["title"] == "[查询保单] 接口未绑定"
    ctx = ticket["context"]
    assert ctx["node"]["upstream_properties"]["接口名称"] == "getPolicy"
    assert ctx["expected"]["upstream_operation"] == "getPolicy" and ctx["sample"]["test_params"]
    again = c.post(f"/api/sessions/{sid}/tickets", json={"gap_id": "api_binding_missing:n_cpic_s4"}).json()
    assert not again["created"] and again["ticket"]["ticket_id"] == ticket["ticket_id"]
    gap = next(g for g in t["session"]["gaps"] if g["gap_id"] == "api_binding_missing:n_cpic_s4")
    assert gap["ticket_id"] == ticket["ticket_id"]

    c.patch(f"/api/sessions/{sid}/tickets/{ticket['ticket_id']}",
            json={"status": "in_progress", "resolution_note": "已对接保单核心 getPolicy"})
    # 开发补全接口绑定：缺口变成“尚未试调”，待办继续挂着
    view = c.post(f"/api/sessions/{sid}/prefill", json={"openapi_url": CPIC_OPENAPI_URL,
                                                        "apply_high_confidence": True}).json()["session"]
    tk = next(x for x in view["tickets"] if x["ticket_id"] == ticket["ticket_id"])
    assert tk["status"] == "in_progress" and not tk["verified"]
    assert next(g for g in view["gaps"] if g["gap_id"] == "api_not_verified:n_cpic_s4")["ticket_id"] == tk["ticket_id"]
    # 试调通过 → 自动标为已验证解决
    put_token(c, sid)
    view = do_test_call(c, sid, "n_cpic_s4", params={"policy_no": "CPIC-2025-001"})["session"]
    tk = next(x for x in view["tickets"] if x["ticket_id"] == ticket["ticket_id"])
    assert tk["status"] == "resolved" and tk["verified"] is True
    assert "已对接保单核心" in tk["resolution_note"] and "自动标为已验证解决" in tk["resolution_note"]
    assert c.patch(f"/api/sessions/{sid}/tickets/nope", json={"status": "open"}).status_code == 404
    assert c.patch(f"/api/sessions/{sid}/tickets/{tk['ticket_id']}", json={"status": "bogus"}).status_code == 422


def test_water_sample_dev_tickets_via_chat(workbench):
    c = workbench
    view = c.post("/api/sessions", json={"sample": "water"}).json()
    sid, rev = sid_rev(view)
    assert {"api_binding_missing:n_step_1", "node_not_accepted:n_step_2"} <= gap_ids(view, "blocking")
    resp = c.post(f"/api/sessions/{sid}/chat", json={"message": "帮我给开发提个待办"}).json()
    assert resp["reply"]["intent"] == "create_ticket" and resp["reply"]["ticket_ids"]
    tickets = resp["session"]["tickets"]
    assert {t["gap_id"] for t in tickets} == {g["gap_id"] for g in view["gaps"] if g["owner_role"] == "dev"}
    assert "queryWaterLevel" in json.dumps(tickets, ensure_ascii=False)


# =============================================================================
# 建造对话
# =============================================================================
def test_chat_applies_patches_and_keeps_secrets_out(workbench):
    c = workbench
    view = new_cpic_session(c)
    sid, rev = sid_rev(view)
    r = c.post(f"/api/sessions/{sid}/chat", json={"message": "把保单查询超时改成 8 秒", "base_revision": rev}).json()
    assert r["applied"] == ["「查询保单」：超时 → 8 秒"] and r["session"]["session"]["revision"] == rev + 1
    assert r["session"]["spec"]["graph"]["nodes"][3]["api"]["timeout_s"] == 8.0
    assert r["session"]["field_meta"]["nodes.n_cpic_s4.api.timeout_s"]["provenance"] == "chat"

    # 预览模式：只返回待确认补丁，不改版本
    p = c.post(f"/api/sessions/{sid}/chat", json={"message": "把它改成规则节点", "node_id": "n_cpic_s6",
                                                  "mode": "preview"}).json()
    assert p["proposed_ops"] == [{"op": "set_node_execution_type", "node_id": "n_cpic_s6", "execution_type": "rule"}]
    assert p["session"]["session"]["revision"] == rev + 1
    # 采纳待确认补丁走统一的补丁通道
    applied = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev + 1, "ops": p["proposed_ops"],
                                                           "source": "chat_ai"}).json()
    assert applied["session"]["canvas"]["nodes"][5]["execution_type"] == "rule"

    # 过期版本的对话修改 → 409
    assert c.post(f"/api/sessions/{sid}/chat", json={"message": "把查询保单超时改成 3 秒",
                                                     "base_revision": rev}).status_code == 409

    # 密钥绝不进聊天记录
    s = c.post(f"/api/sessions/{sid}/chat", json={"message": "我的token=abcdef1234567890 帮我配上"}).json()
    assert s["reply"]["intent"] == "secret_blocked"
    stored = json.dumps(c.get(f"/api/sessions/{sid}").json()["messages"], ensure_ascii=False)
    assert "abcdef1234567890" not in stored and "token=***" in stored

    gaps = c.post(f"/api/sessions/{sid}/chat", json={"message": "现在还缺什么？"}).json()
    assert "阻断缺口" in gaps["reply"]["content"]


def test_chat_prefill_intent(workbench):
    c = workbench
    view = c.post("/api/sessions", json={"sample": "cpic", "openapi_url": CPIC_OPENAPI_URL}).json()
    sid, _ = sid_rev(view)
    c.post(f"/api/sessions/{sid}/prefill", json={"openapi_url": CPIC_OPENAPI_URL})
    r = c.post(f"/api/sessions/{sid}/chat", json={"message": "帮我 AI 预填一下"}).json()
    assert r["reply"]["intent"] == "prefill" and "高把握 21 条" in r["reply"]["content"]


# =============================================================================
# 托管凭证与试调安全边界
# =============================================================================
def test_secret_origin_binding_and_test_call_guards(workbench):
    c = workbench
    view = new_cpic_session(c)
    sid, rev = sid_rev(view)
    # 无法推导 origin / origin 不在白名单 → 422
    assert c.put("/api/secrets/UNUSED_TOKEN", json={"value": "x"}).status_code == 422
    assert c.put("/api/secrets/CPIC_API_TOKEN", json={"value": "x", "origins": ["https://evil.example.com"]}
                 ).status_code == 422
    assert c.put("/api/secrets/bad-name", json={"value": "x"}).status_code == 422
    # 凭证绑定到别的 origin → 试调时拒绝携带凭证发出
    put_token(c, sid)
    c.put("/api/secrets/CPIC_API_TOKEN", json={"value": TEST_CPIC_TOKEN, "origins": ["http://localhost:8900"]})
    v = do_test_call(c, sid, "n_cpic_s4", params={"policy_no": "CPIC-2025-001"})["verification"]
    assert v["status"] == "failed" and v["status_code"] is None and "凭证只允许发往" in v["note"]
    put_token(c, sid)

    assert c.post(f"/api/sessions/{sid}/nodes/n_cpic_s5/test-call", json={"params": {}}).status_code == 422
    assert c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={}).status_code == 422
    assert c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call",
                  json={"params": {"policy_no": "x", "evil": "1"}}).status_code == 422
    assert c.post(f"/api/sessions/{sid}/nodes/ghost/test-call", json={"params": {}}).status_code == 404
    mock = do_test_call(c, sid, "n_cpic_s4", params={"policy_no": "X"}, mock_response={"status_code": 200, "body": {"policy_no": "X"}})
    assert mock["verification"]["status"] == "mock_verified"

    # 能力地址改到白名单外 → 补丁本身允许（草稿），但缺口阻断且试调直接拒绝
    cap = next(x for x in view["spec"]["capabilities"] if x["id"] == "cpic_core")
    cap["base_url"] = "https://evil.example.com"
    r = c.post(f"/api/sessions/{sid}/patches", json={"base_revision": rev, "ops": [
        {"op": "upsert_capability", "capability": cap}]}).json()
    assert "capability_host_not_allowed" in {g["code"] for g in r["session"]["gaps"] if g["severity"] == "blocking"}
    # 测试环境注入了 endpoints 覆盖（部署方可信配置），所以把它去掉再验证试调拒绝
    c2 = TestClient(c.app)
    c2.app.state.runtime.endpoints.pop("cpic_core")
    denied = c2.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={"params": {"policy_no": "x"}})
    assert denied.status_code == 422 and "不在出站白名单" in denied.json()["detail"]


def test_vault_secrets_survive_restart_and_reach_runtime(make_workbench, tmp_path):
    c = make_workbench()
    view = new_cpic_session(c)
    sid, rev = sid_rev(view)
    put_token(c, sid)
    review_s8(c, sid, rev)
    # 模拟重启：同一数据库 / 凭证文件
    c2 = make_workbench()
    again = c2.get(f"/api/sessions/{sid}").json()
    assert again["session"]["revision"] == rev + 1 and again["messages"][0]["intent"] == "welcome"
    assert again["secrets"] == [{"secret_ref": "CPIC_API_TOKEN", "configured": True, "source": "vault",
                                 "origins": ["http://cpic-mock:80"], "updated_at": again["secrets"][0]["updated_at"],
                                 "used_by": [sid], "suggested_origins": ["http://cpic-mock:80"]}]
    assert c2.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    run = c2.post(f"/api/bots/{BOT}/runs", json={"user_input": "PROGRESS"}).json()
    assert [e["status_code"] for e in run["trace"] if e["event"] == "api_call"] == [200]
    assert c2.get("/api/sessions").json()[0]["bot_name"] == BOT
    assert c2.delete(f"/api/sessions/{sid}").status_code == 200
    assert c2.get(f"/api/sessions/{sid}").status_code == 404


def test_workflow_import_is_persisted_for_m1_endpoints(make_workbench):
    c = make_workbench()
    wf = c.post("/api/workflows/import", json=json.loads(SAMPLE2.read_text(encoding="utf-8"))).json()["workflow_id"]
    c2 = make_workbench()  # 重启后 M1 接口仍能用已导入的工作流
    assert c2.post("/api/specs/build", json={"workflow_id": wf}).status_code == 200
    assert c2.get("/api/workflows").json()[0]["workflow_id"] == wf
    s = c2.post("/api/sessions", json={"workflow_id": wf}).json()
    assert s["session"]["workflow_id"] == wf and s["session"]["title"] == "值班水情处置流程"
    assert c2.post("/api/sessions", json={"workflow_id": "nope"}).status_code == 404
    assert c2.post("/api/sessions", json={"sample": "nope"}).status_code == 422
    assert c2.post("/api/sessions", json={"workflow": {"edges": []}}).status_code == 422


def test_prefill_openapi_url_policy(workbench):
    c = workbench
    view = c.post("/api/sessions", json={"sample": "cpic"}).json()
    sid, _ = sid_rev(view)
    for url in ("file:///etc/passwd", "/etc/passwd", "http://evil.example.com/openapi.json"):
        r = c.post(f"/api/sessions/{sid}/prefill", json={"openapi_url": url})
        assert r.status_code == 422, url


# =============================================================================
# 单端口静态前端 + 鉴权边界
# =============================================================================
def test_static_frontend_routes_and_token(make_workbench, tmp_path):
    dist = tmp_path / "web"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root>工作台</div>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top", encoding="utf-8")
    c = make_workbench(web_dist_dir=dist, api_token="tok-123")
    assert "工作台" in c.get("/").text
    assert c.get("/assets/app.js").text == "console.log(1)"
    assert c.get("/favicon.svg").text == "<svg/>"
    assert "工作台" in c.get("/sessions/abc").text  # 前端路由回落
    assert c.get("/..%2Fsecret.txt").text != "top"
    assert c.get("/docs").status_code == 200 and c.get("/openapi.json").status_code == 200
    assert c.get("/api/sessions").status_code == 401  # 页面免令牌，数据接口仍要令牌
    assert c.get("/api/health").status_code == 200
    auth = {"Authorization": "Bearer tok-123"}
    assert c.get("/api/sessions", headers=auth).status_code == 200
    missing = c.get("/api/nope", headers=auth)
    assert missing.status_code == 404 and missing.json() == {"detail": "Not Found"}
    assert c.post("/api/bots/a.b/runs", headers=auth, json={}).status_code == 422
    # 没有构建产物时给出构建指引
    bare = make_workbench()
    assert "npm run build" in bare.get("/").text


def test_real_web_dist_is_served_when_built(make_workbench):
    from agentgenerator.api.app import WEB_DIST

    if not (WEB_DIST / "index.html").exists():
        pytest.skip("前端尚未构建（cd frontend && npm run build）")
    c = make_workbench(web_dist_dir=None)
    page = c.get("/")
    assert page.status_code == 200 and '<div id="root">' in page.text
    asset = next((WEB_DIST / "assets").glob("*.js"))
    assert c.get(f"/assets/{asset.name}").status_code == 200


def test_builder_llm_proposals_through_api(make_workbench):
    from agentgenerator.llm import MockChatModel

    def handler(messages):
        return json.dumps({"reply": "建议把 Bot 显示名改得更直白。",
                           "ops": [{"op": "update_bot_profile", "display_name": "理赔小助手"}]}, ensure_ascii=False)

    c = make_workbench(builder_llm=MockChatModel(handler=handler), llm=make_mock_llm())
    view = new_cpic_session(c)
    sid, rev = sid_rev(view)
    r = c.post(f"/api/sessions/{sid}/chat", json={"message": "名字起得亲切点"}).json()
    assert r["reply"]["intent"] == "llm_proposal" and r["applied"] == []
    assert r["proposed_ops"] == [{"op": "update_bot_profile", "display_name": "理赔小助手"}]
    assert r["session"]["session"]["revision"] == rev  # 大模型的补丁只提议不落盘
    assert c.get("/api/health").json()["builder_llm"] is True
