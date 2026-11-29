"""M2.5 联合代码审视加固回归测试：覆盖全部 P0 / P1 / P2 修复点。"""
from __future__ import annotations

import json
import os
import threading

import httpx
import pytest

from agentgenerator.builder import PrefillContext, generate_prefill, plan_chat
from agentgenerator.builder.chat import contains_secret
from agentgenerator.compiler.runtime_lib.nodes import coerce_value, make_agent_node
from agentgenerator.compiler.runtime_lib.redact import redact_text
from agentgenerator.gaps import compute_gaps
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec
from agentgenerator.llm import MockChatModel
from agentgenerator.models.workbench import DevTicket, PrefillProposal, VerificationRecord, WorkbenchSession
from agentgenerator.patching import PatchError, api_hashes, apply_patch, parse_ops
from agentgenerator.persistence import (
    RevisionConflictError,
    SecretVault,
    SecretVaultError,
    SessionRepo,
    WorkspaceDB,
)
from agentgenerator.runtime.host import HostedRuntime

from conftest import CPIC_OPENAPI_URL, CPIC_WORKFLOW, TEST_CPIC_TOKEN, make_mock_llm, new_cpic_session


@pytest.fixture()
def cpic_ir():
    return import_workflow_json(CPIC_WORKFLOW)


# =============================================================================
# P0-1: Windows 无 os.fchmod 兼容
# =============================================================================
def test_secret_vault_works_without_os_fchmod(tmp_path, monkeypatch):
    monkeypatch.delattr(os, "fchmod", raising=False)
    vault = SecretVault(tmp_path / "secrets.json")
    desc = vault.put("CPIC_API_TOKEN", "demo-token-123456", ["http://127.0.0.1:8900"])
    assert desc["configured"] is True
    assert vault.get_value("CPIC_API_TOKEN") == "demo-token-123456"


# =============================================================================
# P0-2: 下划线环境变量密钥脱敏 + 聊天防泄露 + 字面量回显脱敏
# =============================================================================
@pytest.mark.parametrize("raw,leaked", [
    ("CPIC_API_TOKEN=cpic-demo-token", "cpic-demo-token"),
    ("CPIC_API_SECRET=mysecret123456", "mysecret123456"),
    ("DB_PASSWORD=superpass999", "superpass999"),
    ("accessToken: tok_abc123456", "tok_abc123456"),
])
def test_redact_and_chat_block_underscore_env_secrets(raw, leaked, cpic_spec):
    masked = redact_text(raw)
    assert leaked not in masked and "***" in masked
    assert contains_secret(raw) is True
    plan = plan_chat(f"帮我配置 {raw}", cpic_spec, compute_gaps(cpic_spec))
    assert plan.intent == "secret_blocked" and leaked not in (plan.redacted_message or "")


def test_redact_does_not_false_positive_on_secret_ref_or_max_tokens():
    assert redact_text("secret_ref=CPIC_API_TOKEN") == "secret_ref=CPIC_API_TOKEN"
    assert redact_text("max_tokens=2048") == "max_tokens=2048"
    assert contains_secret("请使用 secret_ref=CPIC_API_TOKEN") is False


def test_test_call_redacts_unprefixed_secret_echo(make_workbench, mock_cpic_client):
    secret_val = "plain-unprefixed-secret-987654"
    real_openapi = mock_cpic_client.get("/openapi.json").json()

    def echo_secret(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openapi.json"):
            return httpx.Response(200, json=real_openapi)
        return httpx.Response(500, json={"detail": f"bad auth: {secret_val}"})

    with httpx.Client(transport=httpx.MockTransport(echo_secret)) as http:
        c = make_workbench(http_client=http)
        view = new_cpic_session(c)
        sid = view["session"]["session_id"]
        assert c.put("/api/secrets/CPIC_API_TOKEN", json={"value": secret_val, "session_id": sid}).status_code == 200
        resp = c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={"params": {"policy_no": "P1"}})
        assert resp.status_code == 200
        assert secret_val not in json.dumps(resp.json(), ensure_ascii=False)


# =============================================================================
# P0-3: 损坏 secrets.json 拒绝清空 + HostedRuntime 原子快照
# =============================================================================
def test_corrupted_secret_vault_refuses_to_wipe(tmp_path):
    path = tmp_path / "secrets.json"
    path.write_text("{corrupted-json", encoding="utf-8")
    vault = SecretVault(path)
    with pytest.raises(SecretVaultError):
        vault.put("NEW_TOKEN", "value-123456", ["http://127.0.0.1:8900"])
    assert path.read_text(encoding="utf-8") == "{corrupted-json"


def test_runtime_secrets_snapshot_atomic_under_concurrency(tmp_path):
    rt = HostedRuntime(tmp_path / "gen", endpoints={"svc": "http://127.0.0.1:8900"})
    errors: list[str] = []

    def writer() -> None:
        for i in range(60):
            origin = f"http://127.0.0.1:{8900 + (i % 2)}"
            rt.set_managed_secret("TOK", f"val-{i % 2}", [origin])

    def reader() -> None:
        for _ in range(120):
            secs, origs = rt.secrets_snapshot()
            if "TOK" in secs:
                expected = f"http://127.0.0.1:{8900 + int(secs['TOK'][-1])}"
                if origs.get("TOK") != frozenset({expected}):
                    errors.append(f"mismatch: {secs['TOK']} vs {origs.get('TOK')}")

    t1, t2 = threading.Thread(target=writer), threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors


# =============================================================================
# P0-4: 部署凭证保护、SECRET_ORIGINS 上限不可绕过、list_secrets 来源与并集
# =============================================================================
def test_deployment_secret_protected_and_precedence_honored(make_workbench, tmp_path):
    vault_path = tmp_path / "secrets.json"
    SecretVault(vault_path).put("CPIC_API_TOKEN", "vault-old-val", ["http://localhost:8900"])
    c = make_workbench(
        secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN},
        secret_origins={"CPIC_API_TOKEN": ["http://cpic-mock:80"]},
        secret_vault_path=vault_path,
    )
    assert c.put("/api/secrets/CPIC_API_TOKEN", json={"value": "override", "origins": ["http://cpic-mock:80"]}).status_code == 409
    assert c.delete("/api/secrets/CPIC_API_TOKEN").status_code == 409
    listing = {s["secret_ref"]: s for s in c.get("/api/secrets").json()}
    assert listing["CPIC_API_TOKEN"]["source"] == "deployment"
    assert listing["CPIC_API_TOKEN"]["origins"] == ["http://cpic-mock:80"]


def test_secret_origins_policy_ceiling_cannot_be_expanded(make_workbench, tmp_path):
    vault_path = tmp_path / "secrets.json"
    # 模拟磁盘里已存了一个被篡改/越界的 origin，重启加载时必须被策略裁剪
    SecretVault(vault_path).put("CPIC_API_TOKEN", TEST_CPIC_TOKEN, ["http://cpic-mock:80", "https://evil.example.com"])
    c = make_workbench(
        secret_origins={"CPIC_API_TOKEN": ["http://cpic-mock:80"]},
        secret_vault_path=vault_path,
    )
    listing = {s["secret_ref"]: s for s in c.get("/api/secrets").json()}
    assert listing["CPIC_API_TOKEN"]["origins"] == ["http://cpic-mock:80"]
    # API 显式传扩展 origin 必须被 422 拒绝
    r = c.put("/api/secrets/CPIC_API_TOKEN", json={
        "value": TEST_CPIC_TOKEN, "origins": ["http://cpic-mock:80", "http://127.0.0.1:8900"]})
    assert r.status_code == 422


def test_list_secrets_unions_suggested_origins_across_sessions(make_workbench):
    c = make_workbench()
    v1 = new_cpic_session(c)
    v2 = new_cpic_session(c)
    # 修改第二个会话的能力地址为另一白名单 origin，验证 suggested_origins 取并集而不是互相覆盖
    cap = next(x for x in v2["spec"]["capabilities"] if x["id"] == "cpic_core")
    cap["base_url"] = "http://127.0.0.1:8901"
    c.app.state.runtime.endpoints.pop("cpic_core", None)
    assert c.post(f"/api/sessions/{v2['session']['session_id']}/patches", json={
        "base_revision": v2["session"]["revision"],
        "ops": [{"op": "upsert_capability", "capability": cap}],
    }).status_code == 200
    all_sec = {s["secret_ref"]: s for s in c.get("/api/secrets").json()}
    assert set(all_sec["CPIC_API_TOKEN"]["suggested_origins"]) == {"http://cpic-mock:80", "http://127.0.0.1:8901"}
    assert set(all_sec["CPIC_API_TOKEN"]["used_by"]) == {v1["session"]["session_id"], v2["session"]["session_id"]}


# =============================================================================
# P1-1: mock_verified 缺口提醒 + 无参 GET 试调 + mock_response={} + op.path 校验
# =============================================================================
def test_mock_verified_produces_warning_gap(cpic_spec, cpic_ir):
    contract, mapping = api_hashes(cpic_spec)["n_cpic_s4"]
    mock_rec = VerificationRecord(
        verification_id="vm1", session_id="s", node_id="n_cpic_s4", capability_id="cpic_core",
        operation_id="getPolicy", contract_hash=contract, mapping_hash=mapping, status="mock_verified",
        outcome="success", status_code=200,
    )
    report = compute_gaps(cpic_spec, ir=cpic_ir, verifications=[mock_rec])
    codes = {g.code for g in report.gaps if g.node_id == "n_cpic_s4"}
    assert codes == {"api_mock_only"}


def test_test_call_zero_arg_get_empty_mock_and_bad_path(make_workbench, mock_cpic_client):
    calls: list[str] = []
    real_openapi = mock_cpic_client.get("/openapi.json").json()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openapi.json"):
            return httpx.Response(200, json=real_openapi)
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        c = make_workbench(http_client=http, endpoints={}, allowed_hosts=["127.0.0.1", "localhost", "cpic-mock"])
        view = new_cpic_session(c)
        sid, rev = view["session"]["session_id"], view["session"]["revision"]
        # 新增一个无参数 GET 接口并绑定到 n_cpic_s4
        cap = next(x for x in view["spec"]["capabilities"] if x["id"] == "cpic_core")
        cap["base_url"] = "http://127.0.0.1:8900"
        cap["auth"] = "none"
        cap["secret_ref"] = None
        cap["operations"].append({"operation_id": "healthPing", "method": "GET", "path": "/health",
                                  "path_params": [], "query_params": []})
        cap["operations"].append({"operation_id": "badPath", "method": "GET", "path": ":8800/api/sessions",
                                  "path_params": [], "query_params": []})
        r = c.post(f"/api/sessions/{sid}/patches", json={
            "base_revision": rev,
            "ops": [
                {"op": "upsert_capability", "capability": cap},
                {"op": "update_node_config", "node_id": "n_cpic_s4",
                 "api": {"capability": "cpic_core", "operation_id": "healthPing", "path_params": {}, "query_params": {}}},
            ],
        })
        assert r.status_code == 200, r.text
        rev = r.json()["revision"]

        # 1) mock_response={} 绝不能发出真实 HTTP 请求
        m = c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={"params": {}, "mock_response": {}})
        assert m.status_code == 200 and m.json()["verification"]["status"] == "mock_verified"
        assert calls == []
        assert "api_mock_only" in {g["code"] for g in m.json()["session"]["gaps"] if g["node_id"] == "n_cpic_s4"}

        # 2) 非法 status_code 返回 422（不 500）
        bad_mock = c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call",
                          json={"params": {}, "mock_response": {"status_code": "bad"}})
        assert bad_mock.status_code == 422

        # 3) 无参 GET 接口传 params={} 或空对象 {} 均可正常真实试调
        ok1 = c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={"params": {}})
        assert ok1.status_code == 200 and ok1.json()["verification"]["status"] == "verified"
        ok2 = c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={})
        assert ok2.status_code == 200 and len(calls) == 2

        # 4) 不以 / 开头的 op.path 必须被 422 拦截，防止端口偏移
        r2 = c.post(f"/api/sessions/{sid}/patches", json={
            "base_revision": rev,
            "ops": [{"op": "update_node_config", "node_id": "n_cpic_s4",
                     "api": {"capability": "cpic_core", "operation_id": "badPath", "path_params": {}, "query_params": {}}}],
        })
        assert r2.status_code == 200
        bad_path = c.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={"params": {}})
        assert bad_path.status_code == 422 and "必须以 / 开头" in bad_path.json()["detail"]


# =============================================================================
# P1-2 / P1-3: 复发缺口不被已解决旧待办遮挡 + dismissed 提案不产生悬空依赖
# =============================================================================
def test_resolved_ticket_does_not_hide_recurring_gap(cpic_spec, cpic_ir):
    t = DevTicket(ticket_id="t_old", session_id="s", gap_id="api_not_verified:n_cpic_s4",
                  node_id="n_cpic_s4", title="old", status="resolved", verified=True)
    report = compute_gaps(cpic_spec, ir=cpic_ir, tickets=[t])
    gap = next(g for g in report.gaps if g.gap_id == "api_not_verified:n_cpic_s4")
    assert gap.ticket_id is None


def test_prefill_dismissed_prerequisite_does_not_emit_dangling_dependents(cpic_openapi, cpic_assembly):
    ir = import_workflow_json(CPIC_WORKFLOW)
    spec = ir_to_spec(ir)
    first = generate_prefill(PrefillContext(spec=spec, ir=ir, docs={"cpic_core": cpic_openapi}, history=cpic_assembly))
    binding = next(p for p in first if p.slot == "nodes.n_cpic_s4.api.binding")
    dismissed = PrefillProposal.model_validate({**binding.model_dump(), "status": "dismissed"})
    second = generate_prefill(PrefillContext(
        spec=spec, ir=ir, docs={"cpic_core": cpic_openapi}, history=cpic_assembly, previous=[dismissed]))
    slots = {p.slot for p in second if p.status == "pending"}
    assert "nodes.n_cpic_s4.api.params" not in slots


# =============================================================================
# P1-4: 乐观锁（compile / chat / row_version）+ 编译失败原子回滚
# =============================================================================
def test_compile_and_chat_check_base_revision_and_row_version(workbench, tmp_path):
    c = workbench
    view = new_cpic_session(c)
    sid, rev = view["session"]["session_id"], view["session"]["revision"]
    # 1) chat 非 patch 分支也校验 base_revision
    assert c.post(f"/api/sessions/{sid}/chat", json={"message": "现在还缺什么？", "base_revision": rev - 1}).status_code == 409
    # 2) compile 校验 base_revision
    c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev, "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8", "reviewed": True}]})
    assert c.post(f"/api/sessions/{sid}/compile", json={"base_revision": rev}).status_code == 409
    # 3) SessionRepo row_version 防止同 revision 静默互盖
    db = WorkspaceDB(tmp_path / "rv.db")
    repo = SessionRepo(db)
    ir = import_workflow_json(CPIC_WORKFLOW)
    spec = ir_to_spec(ir)
    s = repo.create(WorkbenchSession(session_id="s_rv", workflow_id="wf", spec=spec, baseline_spec=spec, revision=1))
    s1, s2 = repo.get("s_rv"), repo.get("s_rv")
    assert s1 is not None and s2 is not None
    repo.save(s1, expected_revision=1, expected_row_version=s1.row_version)
    with pytest.raises(RevisionConflictError):
        repo.save(s2, expected_revision=1, expected_row_version=s2.row_version)
    db.close()


def test_compile_rolls_back_spec_store_when_session_save_fails(workbench, monkeypatch):
    c = workbench
    view = new_cpic_session(c)
    sid, rev = view["session"]["session_id"], view["session"]["revision"]
    r = c.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev, "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8", "reviewed": True}]})
    rev = r.json()["revision"]
    svc = c.app.state.workbench

    def boom(*args, **kwargs):
        raise RevisionConflictError(sid, rev, rev + 1)

    monkeypatch.setattr(svc.sessions, "save", boom)
    failed = c.post(f"/api/sessions/{sid}/compile", json={"base_revision": rev})
    assert failed.status_code == 409
    assert svc.store.list_versions("cpic_claim_assistant") == []
    assert not (c.app.state.runtime.generated_root / "cpic_claim_assistant").exists()


# =============================================================================
# P1-5: 同 workflow_id 重导入不污染历史会话纠错率与出处
# =============================================================================
def test_reimporting_same_workflow_id_does_not_pollute_old_session(workbench):
    c = workbench
    wf1 = {
        "workflow_id": "wf_shared",
        "name": "旧版流程",
        "nodes": [
            {"id": "n1", "label": "步骤A", "properties": {"kind": "start", "业务类型": "接口"}},
            {"id": "n2", "label": "步骤B", "properties": {"kind": "end"}},
        ],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
    }
    s1 = c.post("/api/sessions", json={"workflow": wf1}).json()
    sid1 = s1["session"]["session_id"]
    assert s1["correction"]["rate"] == 0.0 and s1["workflow"]["name"] == "旧版流程"

    # 同 workflow_id 导入一个结构完全不同的新版
    wf2 = {
        "workflow_id": "wf_shared",
        "name": "新版流程",
        "nodes": [{"id": "n99", "label": "全新步骤", "properties": {"kind": "start"}}],
        "edges": [],
    }
    assert c.post("/api/workflows/import", json=wf2).status_code == 200
    again = c.get(f"/api/sessions/{sid1}").json()
    assert again["workflow"]["name"] == "旧版流程"
    assert again["correction"]["rate"] == 0.0
    assert "n_n1" in again["upstream"] or len(again["upstream"]) == 2


# =============================================================================
# P2: _RE_REVIEW 收紧 + LLM op 白名单 + SYSTEM_FIELDS 即时拦截 + coerce_value NaN/Inf/Overflow + 静态安全 + 畸形历史装配单
# =============================================================================
def test_chat_review_regex_does_not_trigger_on_questions_and_llm_ops_allowlist(cpic_spec):
    report = compute_gaps(cpic_spec)
    q = plan_chat("确认一下保单查询是什么接口", cpic_spec, report, focus="n_cpic_s4")
    assert q.intent != "review" and not q.ops
    vague = plan_chat("确认一下", cpic_spec, report, focus="n_cpic_s4")
    assert vague.intent != "review" and not vague.ops

    llm_bad = MockChatModel(handler=lambda _: json.dumps({
        "reply": "帮你改能力",
        "ops": [{"op": "set_entry", "node_id": "n_cpic_s4"}],
    }, ensure_ascii=False))
    blocked = plan_chat("随便调整一下", cpic_spec, report, llm=llm_bad)
    assert blocked.intent == "llm_reply" and not blocked.proposed_ops and "不允许直接提议" in blocked.reply

    llm_ok = MockChatModel(handler=lambda _: json.dumps({
        "reply": "建议声明新字段",
        "ops": [{"op": "upsert_state_field", "state_field": {"name": "vip_flag", "type": "bool"}}],
    }, ensure_ascii=False))
    allowed = plan_chat("加个 vip_flag 字段", cpic_spec, report, llm=llm_ok)
    assert allowed.intent == "llm_proposal" and len(allowed.proposed_ops) == 1


@pytest.mark.parametrize("ops", [
    [{"op": "update_node_config", "node_id": "n_cpic_s5", "rule": {"assignments": [{"field": "errors", "expr": "1"}]}}],
    [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"result_field": "user_input"}}],
    [{"op": "update_node_config", "node_id": "n_cpic_s1", "agent": {"writes": ["api_outcomes"]}}],
    [{"op": "update_node_config", "node_id": "n_cpic_s8", "human": {"decision_field": "errors"}}],
])
def test_apply_patch_rejects_writing_system_fields_immediately(cpic_spec, ops):
    with pytest.raises(PatchError) as exc:
        apply_patch(cpic_spec, parse_ops(ops))
    assert "系统字段" in str(exc.value)


def test_coerce_value_rejects_nan_inf_and_agent_retries_overflow():
    for bad in ("nan", "inf", "-inf", "1e309"):
        with pytest.raises(ValueError):
            coerce_value(bad, {"type": "int"})
        with pytest.raises(ValueError):
            coerce_value(bad, {"type": "float"})

    calls = 0

    def handler(messages):
        nonlocal calls
        calls += 1
        return json.dumps({"count": "1e309" if calls == 1 else "42"})

    class _Deps:
        def __init__(self):
            self.llm = MockChatModel(handler=handler)
            self.events: list[dict] = []

        def tracer(self, ev):
            self.events.append(ev)

    node = make_agent_node("n", system_prompt="s", instruction="i", reads=[], writes=["count"],
                           field_specs={"count": {"type": "int"}}, deps=_Deps(), max_attempts=2)
    assert node({"user_input": "go"}) == {"count": 42} and calls == 2


def test_malformed_history_oversized_openapi_custom_ticket_and_dynamic_assets(make_workbench, tmp_path):
    # 1) 畸形 history_assembly 不导致 /prefill 500
    ir = import_workflow_json(CPIC_WORKFLOW)
    proposals = generate_prefill(PrefillContext(
        spec=ir_to_spec(ir), ir=ir,
        history={"bot": "not-a-dict", "nodes": {"cpic_s4": {"execution_type": "bogus"}}, "edges": "bad"},
    ))
    assert isinstance(proposals, list)

    # 2) 超大 OpenAPI 文档返回 422
    huge = ("{" + '"x":"' + "a" * (2 * 1024 * 1024 + 100) + '"}').encode()
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=huge))) as http:
        c = make_workbench(http_client=http)
        s = c.post("/api/sessions", json={"sample": "cpic"}).json()
        r = c.post(f"/api/sessions/{s['session']['session_id']}/prefill",
                   json={"openapi_url": "http://127.0.0.1:8900/openapi.json"})
        assert r.status_code == 422 and "大小上限" in r.json()["detail"]

    # 3) 自定义待办（gap_id=None）不会因节点试调通过而被自动关闭
    c2 = make_workbench()
    v = new_cpic_session(c2)
    sid = v["session"]["session_id"]
    t = c2.post(f"/api/sessions/{sid}/tickets", json={"node_id": "n_cpic_s4", "title": "补充接口监控"}).json()["ticket"]
    c2.put("/api/secrets/CPIC_API_TOKEN", json={"value": TEST_CPIC_TOKEN, "session_id": sid})
    after = c2.post(f"/api/sessions/{sid}/nodes/n_cpic_s4/test-call", json={"params": {"policy_no": "CPIC-2025-001"}}).json()
    tk = next(x for x in after["session"]["tickets"] if x["ticket_id"] == t["ticket_id"])
    assert tk["status"] == "open"

    # 4) 静态托管：服务启动后再生成 assets 也能立即加载，且 NUL 路径不 500
    dist = tmp_path / "late_dist"
    c3 = make_workbench(web_dist_dir=dist)
    assert "npm run build" in c3.get("/").text
    assert c3.get("/%00bad").status_code in (200, 404)
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<div id=root>ready</div>", encoding="utf-8")
    (dist / "assets" / "bundle.js").write_text("console.log('ok')", encoding="utf-8")
    assert "ready" in c3.get("/").text
    assert c3.get("/assets/bundle.js").text == "console.log('ok')"
