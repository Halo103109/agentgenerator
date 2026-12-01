"""M1.5 收口回归测试（三方评审收敛的 8 项 P0）。

1. 代码生成与路径穿越安全      2. 外联与只读边界          3. 发布门禁
4. 人工确认严格化              5. 决策路由 Fail-Closed    6. 运行时并发、版本固定与日志瘦身
7. 原子发布与消除孤儿版本      8. 稳定标识与本体字段透传
"""
from __future__ import annotations

import ast
import copy
import importlib
import inspect
import json
import logging
import re
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from agentgenerator.api.app import create_app
from agentgenerator.compiler import SpecValidationError, compile_spec
from agentgenerator.compiler import codegen
from agentgenerator.compiler.codegen import BUILDS_DIR, MANIFEST_NAME, UnsafeOutputPathError, render_package
from agentgenerator.compiler.runtime_lib.http import call_operation
from agentgenerator.compiler.runtime_lib.nodes import (
    RouteEvaluationError,
    _normalize_decision,
    make_decision_router,
)
from agentgenerator.config import Settings
from agentgenerator.importer import import_workflow_json, suggest_spec_node_id
from agentgenerator.ir_to_spec import ir_to_spec, ir_to_spec_with_diagnostics
from agentgenerator.llm import MockChatModel
from agentgenerator.models.spec import AgentSpec, validate_spec
from agentgenerator.netpolicy import OutboundPolicyError
from agentgenerator.ontology import IRClassHintsProvider, OntologyProvider, check_ontology_refs
from agentgenerator.openapi_client import OpenAPIClient, load_openapi, parse_openapi
from agentgenerator.runtime import (
    AgentRunError,
    HostedRuntime,
    InvalidRunInputError,
    NoPendingInterruptError,
    SpecVersionMismatchError,
    load_agent_package,
)
from agentgenerator.spec_store import InvalidBotNameError, SpecStore

from conftest import CPIC_OPENAPI_URL, CPIC_WORKFLOW, SAMPLE2, TEST_CPIC_TOKEN, make_mock_llm, scripted_llm_handler

BOT = "cpic_claim_assistant"


def codes(diags, level="error"):
    return {d.code for d in diags if level is None or d.level == level}


class Recorder:
    """httpx MockTransport：记录请求，按需返回固定响应。"""

    def __init__(self, status: int = 200, body: dict | None = None):
        self.requests: list[httpx.Request] = []
        self.status, self.body = status, body if body is not None else {"ok": True}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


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
    with TestClient(app) as client:
        yield client


def _create_ready_cpic_session(platform) -> tuple[str, int]:
    created = platform.post("/api/sessions", json={"sample": "cpic", "openapi_url": CPIC_OPENAPI_URL})
    assert created.status_code == 200, created.text
    view = created.json()
    sid = view["session"]["session_id"]
    pre = platform.post(f"/api/sessions/{sid}/prefill", json={
        "openapi_url": CPIC_OPENAPI_URL, "apply_high_confidence": True, "base_revision": view["session"]["revision"]})
    assert pre.status_code == 200, pre.text
    rev = pre.json()["session"]["session"]["revision"]
    reviewed = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev, "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8", "reviewed": True}]})
    assert reviewed.status_code == 200, reviewed.text
    return sid, reviewed.json()["revision"]


# =============================================================================
# 1. 代码生成与路径穿越安全
# =============================================================================
def _evil(marker: Path) -> str:
    """一次覆盖所有逃逸手法：三引号、单三引号、\\r\\n 换行、Unicode 行分隔符、反斜杠结尾、NUL。"""
    cmd = f"open({str(marker)!r}, 'w').write('pwned')"
    return (f'x"""\n{cmd}\n"""\'\'\'\n{cmd}\n\'\'\'\r\n    {cmd}\n# {cmd} {cmd}\x00\x0b'
            f'\x0c{cmd} \\')


def _evil_spec(evil: str) -> AgentSpec:
    return AgentSpec.model_validate({
        "bot": {"name": "evil_bot", "display_name": evil, "profile": evil, "boundaries": [evil]},
        "state_fields": [
            {"name": "amount", "type": "float", "description": evil, "ontology_ref": evil},
            {"name": "approved", "type": "bool", "description": evil},
            {"name": "policy", "type": "dict", "description": evil},
            {"name": "reply", "type": "str", "description": evil},
        ],
        "capabilities": [{
            "id": "core", "title": evil, "base_url": "http://127.0.0.1:8900", "secret_ref": "CORE_TOKEN",
            "auth": "bearer",
            "operations": [{"operation_id": "getPolicy", "method": "GET", "path": "/policies/{policy-no}",
                            "summary": evil, "path_params": ["policy-no"], "query_params": ["X-Request-Id", "from"]}],
        }],
        "graph": {
            "entry": "n_start",
            "nodes": [
                {"id": "n_start", "name": evil, "execution_type": "rule",
                 "source": {"raw_label": evil, "business_type": evil, "kind": evil, "class_label": evil},
                 "rule": {"description": evil, "assignments": [{"field": "amount", "expr": "1"}]}},
                {"id": "n_api", "name": evil, "execution_type": "api",
                 "api": {"capability": "core", "operation_id": "getPolicy", "path_params": {"policy-no": "'P/1?x'"},
                         "query_params": {"X-Request-Id": "'r1'", "from": "'web'"}, "result_field": "policy"}},
                {"id": "n_human", "name": evil, "execution_type": "human",
                 "human": {"title": evil, "show_fields": ["amount"], "decision_field": "approved"}},
                {"id": "n_agent", "name": evil, "execution_type": "agent",
                 "agent": {"instruction": evil, "writes": ["reply"]}},
            ],
            "edges": [
                {"id": "e1", "source": "n_start", "target": "n_api", "kind": "decision", "condition": "amount > 0",
                 "label": evil},
                {"id": "e2", "source": "n_start", "target": "n_agent", "kind": "decision", "is_default": True,
                 "label": evil},
                {"id": "e3", "source": "n_api", "target": "n_human", "kind": "outcome", "outcome": "success",
                 "label": evil},
                {"id": "e4", "source": "n_api", "target": "n_agent", "kind": "outcome", "outcome": "error",
                 "label": evil},
                {"id": "e5", "source": "n_human", "target": "n_agent", "kind": "sequence", "label": evil},
            ],
        },
    })


def _no_open_calls(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
             and n.func.id == "open"]
    assert not calls, f"{path} 中出现了注入的 open() 调用"


def test_every_user_string_is_escaped_in_generated_code(tmp_path):
    marker = tmp_path / "PWNED"
    evil = _evil(marker)
    spec = _evil_spec(evil)
    assert validate_spec(spec) == []
    result = compile_spec(spec, tmp_path / "gen")
    for path in result.agent_dir.rglob("*.py"):
        _no_open_calls(path)

    pkg = load_agent_package(result.output_dir)
    # docstring / 字符串常量原样保真（被安全转义而不是被截断）
    tools = importlib.import_module(pkg.__name__ + ".tools.core")
    assert evil in tools.__doc__ and evil in tools.get_policy.__doc__
    prompts = importlib.import_module(pkg.__name__ + ".prompts")
    assert evil in prompts.SYSTEM_PROMPT
    human = importlib.import_module(pkg.__name__ + ".nodes.n_human")
    assert human.TITLE == evil

    rec = Recorder()
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        deps = pkg.AgentDeps(checkpointer=MemorySaver(), http_client=http, secrets={"CORE_TOKEN": "tkn"})
        out = pkg.compile_graph(deps).invoke({}, {"configurable": {"thread_id": "evil"}})
    assert out["__interrupt__"][0].value["title"] == evil
    assert not marker.exists(), "生成代码执行了注入的语句"

    # 非标识符参数名被安全映射，原始参数名照常发给接口；路径参数完整转义
    (req,) = rec.requests
    assert req.url.raw_path.decode().startswith("/policies/P%2F1%3Fx?")
    assert dict(req.url.params) == {"X-Request-Id": "r1", "from": "web"}
    assert list(inspect.signature(tools.get_policy).parameters) == ["deps", "policy_no", "X_Request_Id", "p_from"]


def test_upstream_label_with_newlines_cannot_inject(tmp_path):
    marker = tmp_path / "PWNED"
    payload = f"x\n    open({str(marker)!r}, 'w').write('1')\n#"
    wf = {
        "workflow_id": "inject",
        "nodes": [
            {"id": "a", "label": "开始", "properties": {"step_key": "s_a", "kind": "start", "执行方式": "规则"}},
            {"id": "b", "label": payload, "properties": {"step_key": "s_b", "执行方式": "规则"}},
            {"id": "c", "label": "结束" + payload, "properties": {"step_key": "s_c", "执行方式": "规则"}},
        ],
        "edges": [
            {"id": "e1", "source": "a", "target": "b", "label": payload},
            {"id": "e2", "source": "a", "target": "c", "label": "否则" + payload},
        ],
    }
    assembly = {"bot": {"name": "inject_bot", "display_name": payload},
                "edges": {"s_a->s_b": {"condition": "True"}, "s_a->s_c": {"default": True}}}
    spec, diags = ir_to_spec_with_diagnostics(import_workflow_json(wf), assembly)
    assert not codes(diags)
    result = compile_spec(spec, tmp_path / "gen")
    graph_src = (result.agent_dir / "graph.py").read_text(encoding="utf-8")
    assert not any(line.lstrip().startswith("open(") for line in graph_src.splitlines())
    _no_open_calls(result.agent_dir / "graph.py")
    pkg = load_agent_package(result.output_dir)
    pkg.compile_graph(pkg.AgentDeps(checkpointer=MemorySaver())).invoke({}, {"configurable": {"thread_id": "t"}})
    assert not marker.exists()


@pytest.mark.parametrize("cap_id", ["../evil", "../../tmp/evil", "__init__", "a-b", "class", ""])
def test_capability_id_must_be_safe_module_name(tmp_path, cpic_spec, cap_id):
    data = cpic_spec.to_dict()
    data["capabilities"][0]["id"] = cap_id
    for node in data["graph"]["nodes"]:
        if node.get("api"):
            node["api"]["capability"] = cap_id
    spec = AgentSpec.model_validate(data)
    assert "capability_id_invalid" in codes(validate_spec(spec))
    with pytest.raises(SpecValidationError):
        compile_spec(spec, tmp_path / "gen")
    assert not list(tmp_path.rglob("evil*")) and not (tmp_path / "gen").exists()


@pytest.mark.parametrize("field,value,code", [
    ("operation_id", "get policy", "operation_id_invalid"),
    ("operation_id", "x'); import os; ('", "operation_id_invalid"),
    ("method", "TRACE", "operation_method_invalid"),
    ("path", "@evil.example/x", "operation_path_invalid"),
    ("path", "http://evil.example/x", "operation_path_invalid"),
])
def test_operation_fields_are_validated(cpic_spec, field, value, code):
    data = cpic_spec.to_dict()
    data["capabilities"][0]["operations"][0][field] = value
    assert code in codes(validate_spec(AgentSpec.model_validate(data)))


@pytest.mark.parametrize("name", ["a/b", "x{y}", "a b", "q?x", "", "a\nb"])
def test_param_names_that_break_urls_are_rejected(cpic_spec, name):
    data = cpic_spec.to_dict()
    data["capabilities"][0]["operations"][1]["query_params"].append(name)  # checkHospital
    assert "param_name_invalid" in codes(validate_spec(AgentSpec.model_validate(data)))


def test_secret_ref_and_node_ids_are_validated(cpic_spec):
    data = cpic_spec.to_dict()
    data["capabilities"][0]["secret_ref"] = "TOKEN'; x"
    data["graph"]["nodes"].append({"id": "__init__", "name": "x", "execution_type": "rule", "rule": {}})
    found = codes(validate_spec(AgentSpec.model_validate(data)))
    assert {"secret_ref_invalid", "node_id_invalid"} <= found


def test_bot_name_traversal_is_rejected_everywhere(tmp_path, cpic_spec, platform):
    data = cpic_spec.to_dict()
    data["bot"]["name"] = "../evil"
    spec = AgentSpec.model_validate(data)
    assert "bot_name_invalid" in codes(validate_spec(spec))
    with pytest.raises(SpecValidationError):
        compile_spec(spec, tmp_path / "gen")
    with pytest.raises(InvalidBotNameError):
        SpecStore(tmp_path / "specs").save(spec)
    assert not (tmp_path / "evil").exists()
    # API：编码后的 ..、带点 / 横杠的名字一律 422（真正含 / 的路径根本匹配不到路由）
    for bad in ("%2E%2E", "a.b", "-x", "..%2Fevil"):
        for url in (f"/api/bots/{bad}/versions", f"/api/bots/{bad}/diff?from_rev=1&to_rev=2"):
            assert platform.get(url).status_code in (404, 422), url
        assert platform.post(f"/api/bots/{bad}/runs", json={}).status_code in (404, 422)
    assert platform.get("/api/bots/%2E%2E/versions").status_code == 422
    assert platform.post("/api/bots/a.b/runs", json={}).status_code == 422


def _temp_leftovers(root: Path) -> list[str]:
    """发布产生的临时物（暂存构建目录 / 临时指针）。.builds 本身与已发布的构建不算。"""
    found = [p.name for p in root.iterdir() if p.name.startswith(".") and p.name != BUILDS_DIR]
    builds = root / BUILDS_DIR
    if builds.exists():
        found += [f"{b.name}/{p.name}" for b in builds.iterdir() for p in b.iterdir() if p.name.startswith(".")]
    return found


def test_compile_never_writes_outside_target_dir(tmp_path, cpic_spec):
    with pytest.raises(UnsafeOutputPathError):
        codegen._inside(tmp_path, "../x.py")
    with pytest.raises(UnsafeOutputPathError):
        codegen._inside(tmp_path, "/etc/passwd")
    root = tmp_path / "gen"
    result = compile_spec(cpic_spec, root)
    outside = tmp_path / "outside"
    outside.mkdir()
    # 有人把受管目录换成指向外部的符号链接：强制重新生成也不能写穿出去
    tools = result.agent_dir / "tools"
    for f in tools.iterdir():
        f.unlink()
    tools.rmdir()
    tools.symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafeOutputPathError):
        compile_spec(cpic_spec, root, force=True)
    assert list(outside.iterdir()) == []
    assert tools.is_symlink()  # 失败时目标目录保持原样
    assert _temp_leftovers(root) == []  # 不留临时目录


# =============================================================================
# 2. 外联与只读边界
# =============================================================================
def test_openapi_loading_refuses_local_files_and_foreign_hosts(tmp_path):
    local = tmp_path / "secret.yaml"
    local.write_text("paths: {}\ninfo: {title: TOPSECRET}\n", encoding="utf-8")
    for source in (str(local), "file:///etc/passwd", "ftp://127.0.0.1/x"):
        with pytest.raises(OutboundPolicyError):
            load_openapi(source, allowed_hosts={"127.0.0.1"}, allow_local_files=False)
    rec = Recorder()
    with httpx.Client(transport=httpx.MockTransport(rec)) as client:
        for url in ("http://169.254.169.254/latest/meta-data", "http://127.0.0.1@evil.example/openapi.json"):
            with pytest.raises(OutboundPolicyError):
                load_openapi(url, client=client, allowed_hosts={"127.0.0.1", "localhost"}, allow_local_files=False)
    assert rec.requests == []  # 在发请求前就拦截


def test_api_rejects_unsafe_openapi_url_and_capability_host(platform):
    sid, rev = _create_ready_cpic_session(platform)
    for url in ("/etc/passwd", "file:///etc/passwd", "http://169.254.169.254/latest/meta-data"):
        resp = platform.post(f"/api/sessions/{sid}/prefill", json={"openapi_url": url})
        assert resp.status_code == 422 and "不被允许" in resp.json()["detail"], url

    view = platform.get(f"/api/sessions/{sid}").json()
    cap = next(c for c in view["spec"]["capabilities"] if c["id"] == "cpic_core")
    cap["base_url"] = "https://evil.example"
    patched = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev, "ops": [{"op": "upsert_capability", "capability": cap}]})
    assert patched.status_code == 200, patched.text
    resp = platform.post(f"/api/sessions/{sid}/compile", json={})
    assert resp.status_code == 422
    assert "capability_host_not_allowed" in {g["code"] for g in resp.json()["detail"]["gaps"]}
    assert platform.get(f"/api/bots/{BOT}/versions").json() == []


def test_credentials_are_never_sent_to_hosts_outside_allowlist(compiled_cpic):
    pkg = load_agent_package(compiled_cpic.output_dir)
    rec = Recorder()
    events: list[dict] = []
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        deps = pkg.AgentDeps(llm=make_mock_llm(), checkpointer=MemorySaver(), http_client=http,
                             secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN},
                             endpoints={"cpic_core": "http://evil.example"}, allowed_hosts={"127.0.0.1"},
                             tracer=events.append)
        final = pkg.compile_graph(deps).invoke({"user_input": "PROGRESS"}, {"configurable": {"thread_id": "x"}})
    assert rec.requests == []
    assert final["api_outcomes"] == {"n_cpic_s3": "error"}
    assert any("白名单" in e["error"] for e in final["errors"])


def test_call_operation_enforces_read_only_and_host(tmp_path):
    rec = Recorder()
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        post = call_operation(http, method="POST", base_url="http://127.0.0.1", path="/claims")
        trick = call_operation(http, method="GET", base_url="http://127.0.0.1:8900@evil.example", path="/x",
                               allowed_hosts={"127.0.0.1"}, headers={"Authorization": "Bearer t"})
        ok = call_operation(http, method="GET", base_url="http://127.0.0.1:8900", path="/x",
                            allowed_hosts={"127.0.0.1"})
        written = call_operation(http, method="POST", base_url="http://127.0.0.1", path="/claims", allow_write=True)
    assert post.outcome == "error" and "只读" in post.error
    assert trick.outcome == "error" and "evil.example" in trick.error
    assert ok.outcome == "success" and written.outcome == "success"
    assert [r.method for r in rec.requests] == ["GET", "POST"]


def test_write_methods_blocked_by_default_in_spec(cpic_spec):
    data = cpic_spec.to_dict()
    data["capabilities"][0]["operations"][0]["method"] = "POST"  # getPolicy
    spec = AgentSpec.model_validate(data)
    assert "api_method_not_allowed" in codes(validate_spec(spec))
    assert "api_method_not_allowed" not in codes(validate_spec(spec, allow_write_methods=True))


def test_generated_package_bakes_write_switch(tmp_path, cpic_spec):
    files = render_package(cpic_spec)
    assert "ALLOW_WRITE_METHODS: bool = False" in files["agent/deps.py"]
    assert "ALLOW_WRITE_METHODS: bool = True" in render_package(cpic_spec, allow_write_methods=True)["agent/deps.py"]


def test_openapi_client_quotes_path_params(mock_cpic_client):
    doc = parse_openapi(mock_cpic_client.get("/openapi.json").json())
    rec = Recorder()
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        OpenAPIClient(doc, "http://127.0.0.1:8900", http_client=http).call("getPolicy", policy_no="A?b=1#x/y")
    assert rec.requests[0].url.raw_path.decode() == "/policies/A%3Fb%3D1%23x%2Fy"


def test_static_api_token_and_local_default_host(tmp_path):
    settings = Settings(_env_file=None)
    assert settings.api_host == "127.0.0.1" and settings.allow_write_methods is False
    assert settings.allowed_hosts() == {"127.0.0.1", "localhost"}
    app = create_app(settings=settings, api_token="s3cret-token", llm=make_mock_llm(),
                     generated_dir=tmp_path / "g", spec_store_dir=tmp_path / "s")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/bots/x/versions").status_code == 401
        assert client.get("/api/bots/x/versions", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/api/bots/x/versions", headers={"Authorization": "Bearer s3cret-token"}).status_code == 200
    open_app = create_app(settings=settings, llm=make_mock_llm(), generated_dir=tmp_path / "g",
                          spec_store_dir=tmp_path / "s")
    with TestClient(open_app) as client:  # 未配置 Token：本地测试不拦
        assert client.get("/api/bots/x/versions").status_code == 200


# =============================================================================
# 3. 发布门禁
# =============================================================================
DANGLING_WF = {"workflow_id": "dangling", "nodes": [
    {"id": "a", "properties": {"step_key": "s_a", "kind": "start", "执行方式": "规则"}},
    {"id": "b", "properties": {"step_key": "s_b", "执行方式": "规则"}}],
    "edges": [{"id": "e1", "source": "a", "target": "b"}, {"id": "e2", "source": "a", "target": "ghost"}]}
DANGLING_ASSEMBLY = {"bot": {"name": "dangling_bot"}}


def test_import_errors_block_publishing(platform, tmp_path):
    spec, diags = ir_to_spec_with_diagnostics(import_workflow_json(DANGLING_WF), DANGLING_ASSEMBLY)
    assert "edge_dangling" in codes(diags)
    # 悬空边已被导入器排除，余图单独看合法；但导入错误随 Spec 一起走，任何路径编译都会被阻断
    assert spec.source_snapshot.import_errors and spec.source_snapshot.import_errors[0].startswith("edge_dangling@e2")
    assert codes(validate_spec(spec)) == {"source_import_error"}
    with pytest.raises(SpecValidationError):
        compile_spec(spec, tmp_path / "gen")

    sess = platform.post("/api/sessions", json={"workflow": DANGLING_WF}).json()
    sid = sess["session"]["session_id"]
    resp = platform.post(f"/api/sessions/{sid}/compile", json={})
    assert resp.status_code == 422
    assert any(g["code"] == "source_import_error" and "edge_dangling" in g["message"]
               for g in resp.json()["detail"]["gaps"])


def test_m1_bare_endpoints_removed_and_dangling_session_stays_blocked(platform):
    # M1 历史裸接口已移除，外部无法提交被删改过的裸 Spec
    assert platform.post("/api/workflows/import", json=DANGLING_WF).status_code == 404
    assert platform.post("/api/specs/build", json={"workflow_id": "dangling"}).status_code == 404
    assert platform.post("/api/bots/compile", json={"workflow_id": "dangling"}).status_code == 404

    # 含悬空边的工作流建会话 → 编译被 source_import_error 阻断
    bad_sid = platform.post("/api/sessions", json={"workflow": DANGLING_WF}).json()["session"]["session_id"]
    assert platform.post(f"/api/sessions/{bad_sid}/compile", json={}).status_code == 422

    # 上游修好后同 workflow_id 重新建会话 → 新会话可以正常编译，旧含错会话仍保持阻断
    fixed = copy.deepcopy(DANGLING_WF)
    fixed["edges"] = fixed["edges"][:1]
    ok_sess = platform.post("/api/sessions", json={"workflow": fixed}).json()
    ok_sid, ok_rev = ok_sess["session"]["session_id"], ok_sess["session"]["revision"]
    assert platform.post(f"/api/sessions/{ok_sid}/patches", json={
        "base_revision": ok_rev, "ops": [{"op": "update_bot_profile", "name": "dangling_bot"}]}).status_code == 200
    assert platform.post(f"/api/sessions/{ok_sid}/compile", json={}).status_code == 200
    assert platform.post(f"/api/sessions/{bad_sid}/compile", json={}).status_code == 422


def test_unknown_entry_is_an_error(cpic_assembly, cpic_openapi):
    assembly = copy.deepcopy(cpic_assembly)
    assembly["entry"] = "cpic_s99"
    _, diags = ir_to_spec_with_diagnostics(import_workflow_json(CPIC_WORKFLOW), assembly,
                                           openapi_docs={"cpic_core": cpic_openapi})
    assert "entry_not_found" in codes(diags)
    assembly["entry"] = "n_cpic_s2"  # Spec ID 也可以
    spec = ir_to_spec(import_workflow_json(CPIC_WORKFLOW), assembly, openapi_docs={"cpic_core": cpic_openapi})
    assert spec.graph.entry == "n_cpic_s2"


def test_duplicate_outcome_and_unreachable_nodes(cpic_spec):
    data = cpic_spec.to_dict()
    dup = next(e for e in data["graph"]["edges"] if e["source"] == "n_cpic_s3" and e["outcome"] == "success")
    data["graph"]["edges"].append({**dup, "id": "e_dup_success", "target": "n_cpic_s1"})
    data["graph"]["nodes"].append({"id": "n_orphan", "name": "孤岛", "execution_type": "rule", "rule": {}})
    diags = validate_spec(AgentSpec.model_validate(data))
    assert {"outcome_duplicate", "node_unreachable"} <= codes(diags)
    assert next(d for d in diags if d.code == "node_unreachable").node_id == "n_orphan"


def test_no_node_may_write_system_fields(cpic_spec):
    data = cpic_spec.to_dict()
    nodes = {n["id"]: n for n in data["graph"]["nodes"]}
    nodes["n_cpic_s5"]["rule"]["assignments"].append({"field": "api_outcomes", "expr": "{'n_cpic_s4': 'success'}"})
    nodes["n_cpic_s4"]["api"]["result_field"] = "errors"
    nodes["n_cpic_s8"]["human"]["decision_field"] = "user_input"
    found = codes(validate_spec(AgentSpec.model_validate(data)))
    assert {"rule_write_forbidden", "api_result_field_forbidden", "human_decision_field_forbidden"} <= found


def test_run_inputs_are_whitelisted(cpic_runtime, platform):
    for bad in ({"api_outcomes": {"n_cpic_s4": "success"}}, {"errors": []}, {"user_input": "x"}, {"bogus": 1}):
        with pytest.raises(InvalidRunInputError):
            cpic_runtime.run(BOT, "OTHER", inputs=bad)
    ok = cpic_runtime.run(BOT, "OTHER", inputs={"policy_no": "CPIC-2025-001"})
    assert ok.status == "completed"

    sid, _ = _create_ready_cpic_session(platform)
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    resp = platform.post(f"/api/bots/{BOT}/runs", json={"user_input": "OTHER", "inputs": {"api_outcomes": {}}})
    assert resp.status_code == 422 and resp.json()["detail"]["forbidden_fields"] == ["api_outcomes"]


# =============================================================================
# 4. 人工确认严格化
# =============================================================================
def test_normalize_decision_is_strict():
    h = "a" * 64
    assert _normalize_decision({"approved": True, "payload_hash": h}, h) == (True, "")
    assert _normalize_decision({"approved": "false", "payload_hash": h}, h) == (False, "invalid_decision")
    assert _normalize_decision({"approved": "true", "payload_hash": h}, h) == (False, "invalid_decision")
    assert _normalize_decision({"approved": 1, "payload_hash": h}, h) == (False, "invalid_decision")
    assert _normalize_decision({"approved": True}, h) == (False, "payload_hash_missing")
    assert _normalize_decision({"approved": True, "payload_hash": "b" * 64}, h) == (False, "payload_changed")
    assert _normalize_decision(True, h) == (False, "invalid_decision")
    assert _normalize_decision("同意", h) == (False, "invalid_decision")
    assert _normalize_decision({"approved": False, "comment": "金额有误"}, h) == (False, "金额有误")


@pytest.mark.parametrize("make_value,approved,error_hint", [
    (lambda h: {"approved": "false", "payload_hash": h}, False, "格式不合法"),
    (lambda h: {"approved": True}, False, "缺少 payload_hash"),
    (lambda h: {"approved": True, "payload_hash": "0" * 64}, False, "不一致"),
    (lambda h: "同意", False, "格式不合法"),
    (lambda h: True, False, "格式不合法"),
    (lambda h: {"approved": False, "payload_hash": h}, False, None),
    (lambda h: {"approved": True, "payload_hash": h}, True, None),
])
def test_resume_requires_bound_approval(cpic_runtime, make_value, approved, error_hint):
    first = cpic_runtime.run(BOT, "VALID", thread_id="approve")
    (req,) = first.interrupts
    final = cpic_runtime.resume(BOT, "approve", make_value(req["payload_hash"]))
    assert final.status == "completed" and final.state["human_approved"] is approved
    errors = [e["error"] for e in final.state.get("errors", []) if e.get("node") == "n_cpic_s8"]
    if error_hint:
        assert any(error_hint in e for e in errors), errors
    else:
        assert errors == []


# =============================================================================
# 5. 决策路由 Fail-Closed
# =============================================================================
@pytest.mark.parametrize("condition,state", [
    ("amount > 500", {}),                               # 缺字段：None 与数字比较
    ("amount > 500", {"amount": "很多"}),                # 类型错误
    ("total / count > 1", {"total": 10, "count": 0}),   # 除零
    ("policy['limit'] > 1", {"policy": {}}),            # 缺键
])
def test_decision_router_fails_closed(condition, state):
    events: list[dict] = []
    deps = type("D", (), {"tracer": staticmethod(events.append)})()
    route = make_decision_router("n_check", [("e_human", condition, "n_human")], "n_auto", deps)
    with pytest.raises(RouteEvaluationError) as exc:
        route(state)
    assert (exc.value.node_id, exc.value.edge_id, exc.value.condition) == ("n_check", "e_human", condition)
    assert [e["event"] for e in events] == ["route_error"]  # 没有走兜底边的 route 事件


def test_decision_router_default_only_when_all_conditions_false():
    route = make_decision_router("n", [("e1", "amount > 500", "n_human"), ("e2", "amount < 0", "n_bad")],
                                 "n_auto", None)
    assert route({"amount": 100}) == "n_auto"
    assert route({"amount": 600}) == "n_human"


def test_route_failure_stops_run_instead_of_skipping_approval(tmp_path, cpic_assembly, cpic_openapi,
                                                               mock_cpic_client):
    assembly = copy.deepcopy(cpic_assembly)
    assembly["edges"]["cpic_s7->cpic_s8"] = {"condition": "estimated_payout / 0 > 0"}  # 合法表达式，运行期除零
    spec = ir_to_spec(import_workflow_json(CPIC_WORKFLOW), assembly, openapi_docs={"cpic_core": cpic_openapi})
    compile_spec(spec, tmp_path)
    rt = HostedRuntime(tmp_path, llm=make_mock_llm(), http_client=mock_cpic_client,
                       secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN}, endpoints={"cpic_core": "http://cpic-mock"})
    with pytest.raises(AgentRunError) as exc:
        rt.run(BOT, "VALID", thread_id="fc")
    details = exc.value.details
    assert details["node_id"] == "n_cpic_s7" and details["edge_id"] == "e_cpic_s7__cpic_s8"
    state = rt.get_state(BOT, "fc")
    assert state["estimated_payout"] == 15000.0 and "reply" not in state and "human_approved" not in state


def test_cpic_fixture_conditions_are_null_safe(cpic_spec):
    """太平洋 fixture 的决策条件在关键字段缺失时求值不会出错（意图缺失 → 正常走兜底，而不是中断）。"""
    from agentgenerator.compiler.runtime_lib.expr import evaluate
    for e in cpic_spec.graph.edges:
        if e.condition and e.source in ("n_cpic_s2", "n_cpic_s5"):
            assert evaluate(e.condition, {}) is False, e.condition


def test_api_reports_route_failure_as_structured_500(platform):
    sid, rev = _create_ready_cpic_session(platform)
    assert platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_edge", "edge_id": "e_cpic_s7__cpic_s8", "condition": "estimated_payout / 0 > 0"}],
    }).status_code == 200
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    resp = platform.post(f"/api/bots/{BOT}/runs", json={"user_input": "VALID"})
    assert resp.status_code == 500
    assert resp.json()["detail"]["error"] == "route_evaluation_failed"
    assert resp.json()["detail"]["node_id"] == "n_cpic_s7"


# =============================================================================
# 6. 运行时并发安全、版本固定与日志瘦身
# =============================================================================
def test_concurrent_loads_return_one_fully_initialized_module(compiled_cpic):
    results: list = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(load_agent_package(compiled_cpic.output_dir))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 8 and len({id(m) for m in results}) == 1
    assert all(hasattr(m, "build_graph") and hasattr(m, "SPEC_HASH") for m in results)


def test_failed_load_leaves_no_half_module_and_custom_changes_reload(compiled_cpic):
    out = compiled_cpic.output_dir
    first = load_agent_package(out)
    custom = out / "agent/custom/__init__.py"
    custom.write_text("raise RuntimeError('custom 扩展出错')\n", encoding="utf-8")
    before = set(sys.modules)
    with pytest.raises(RuntimeError, match="custom 扩展出错"):
        load_agent_package(out)
    leaked = [m for m in set(sys.modules) - before if m.startswith("agbot_")]
    assert leaked == []
    custom.write_text("def extend_graph(graph, deps):\n    graph.custom_marker = 'v2'\n", encoding="utf-8")
    second = load_agent_package(out)
    assert second is not first and second.build_graph(second.AgentDeps()).custom_marker == "v2"
    assert first.__name__ not in sys.modules  # 旧版本被回收


def test_same_thread_runs_are_serialized(compiled_cpic, mock_cpic_client):
    active = {"now": 0, "max": 0}
    guard = threading.Lock()

    def slow_handler(messages):
        with guard:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.15)
        with guard:
            active["now"] -= 1
        return scripted_llm_handler(messages)

    rt = HostedRuntime(compiled_cpic.output_dir.parent, llm=MockChatModel(handler=slow_handler),
                       http_client=mock_cpic_client, endpoints={"cpic_core": "http://cpic-mock"})

    def run_pair(thread_ids):
        active.update(now=0, max=0)
        threads = [threading.Thread(target=rt.run, args=(BOT, "OTHER"), kwargs={"thread_id": t}) for t in thread_ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return active["max"]

    assert run_pair(["same", "same"]) == 1
    assert run_pair(["t1", "t2"]) == 2  # 不同会话仍可并行（证明上面的 1 来自串行化而不是测试本身）


def test_resume_is_pinned_to_session_spec_hash(cpic_runtime, compiled_cpic, cpic_spec):
    first = cpic_runtime.run(BOT, "VALID", thread_id="pin")
    (req,) = first.interrupts
    assert first.spec_hash == compiled_cpic.spec_hash
    changed = cpic_spec.model_copy(deep=True)
    changed.graph.node("n_cpic_s4").api.timeout_s = 3.0
    compile_spec(changed, compiled_cpic.output_dir.parent)
    with pytest.raises(SpecVersionMismatchError) as exc:
        cpic_runtime.resume(BOT, "pin", {"approved": True, "payload_hash": req["payload_hash"]})
    assert exc.value.details["bound_spec_hash"] == compiled_cpic.spec_hash
    with pytest.raises(SpecVersionMismatchError):
        cpic_runtime.run(BOT, "VALID", thread_id="pin")
    # 编译回原内容（同一内容哈希）后，旧会话可以继续
    compile_spec(cpic_spec, compiled_cpic.output_dir.parent)
    final = cpic_runtime.resume(BOT, "pin", {"approved": True, "payload_hash": req["payload_hash"]})
    assert final.status == "completed" and final.state["human_approved"] is True
    with pytest.raises(NoPendingInterruptError):
        cpic_runtime.resume(BOT, "pin", {"approved": True, "payload_hash": req["payload_hash"]})
    with pytest.raises(NoPendingInterruptError):
        cpic_runtime.resume(BOT, "never-started", {"approved": True, "payload_hash": "x"})


def test_api_resume_version_mismatch_is_409(platform):
    sid, rev = _create_ready_cpic_session(platform)
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    run = platform.post(f"/api/bots/{BOT}/runs", json={"user_input": "VALID", "thread_id": "pin-api"}).json()
    assert platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 4.0}}],
    }).status_code == 200
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).json()["revision"] == 2
    value = {"approved": True, "payload_hash": run["interrupts"][0]["payload_hash"]}
    resp = platform.post(f"/api/bots/{BOT}/runs/pin-api/resume", json={"value": value})
    assert resp.status_code == 409 and resp.json()["detail"]["bound_spec_hash"] == run["spec_hash"]
    assert platform.post(f"/api/bots/{BOT}/runs/nope/resume", json={"value": value}).status_code == 409
    assert platform.post(f"/api/bots/{BOT}/runs/bad%20id/resume", json={"value": value}).status_code == 422


def test_info_logs_carry_metadata_only(cpic_runtime, caplog):
    user_input = "VALID 我是张三，身份证 110101199003077777，手机 13800001111"
    with caplog.at_level(logging.INFO, logger="agentgenerator.trace"):
        result = cpic_runtime.run(BOT, user_input, thread_id="logs")
    assert result.state["estimated_payout"] == 15000.0
    text = caplog.text
    for leaked in ("张三", "110101199003077777", "13800001111", "CPIC-2025-001", "北京协和医院", "15000", "eligible"):
        assert leaked not in text, leaked
    events = [json.loads(r.getMessage()) for r in caplog.records]
    start = next(e for e in events if e["event"] == "run_start")
    assert start["user_input_chars"] == len(user_input) and "user_input" not in start
    rule = next(e for e in events if e["event"] == "rule_eval" and e["node"] == "n_cpic_s7")
    assert "estimated_payout" in rule["assigned_fields"] and "assigned" not in rule
    # 返回给调用方的轨迹同样不含规则赋值明文
    assert all("assigned" not in e for e in result.trace)


# =============================================================================
# 7. 原子发布与消除孤儿版本
# =============================================================================
def test_failed_compiles_leave_no_orphan_versions(platform, tmp_path):
    sid, rev = _create_ready_cpic_session(platform)
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).json()["revision"] == 1
    graph_py = tmp_path / "generated" / BOT / "agent/graph.py"
    graph_py.write_text(graph_py.read_text(encoding="utf-8") + "\n# 手改\n", encoding="utf-8")
    p1 = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 7.0}}],
    })
    assert p1.status_code == 200
    rev = p1.json()["revision"]
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 409
    p2 = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8", "human": {"show_fields": []}}],
    })
    assert p2.status_code == 200
    rev = p2.json()["revision"]
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 422
    assert [v["revision"] for v in platform.get(f"/api/bots/{BOT}/versions").json()] == [1]
    p3 = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s8",
                 "human": {"show_fields": ["policy_no", "estimated_payout"]}}],
    })
    assert p3.status_code == 200
    forced = platform.post(f"/api/sessions/{sid}/compile", json={"force": True}).json()
    assert forced["revision"] == 2
    assert [v["revision"] for v in platform.get(f"/api/bots/{BOT}/versions").json()] == [1, 2]
    spec_yaml = (tmp_path / "generated" / BOT / "spec.yaml").read_text(encoding="utf-8")
    assert "revision 2" in spec_yaml.splitlines()[0]  # 生成包与版本库的 revision 一致


def test_compile_is_all_or_nothing(tmp_path, cpic_spec, monkeypatch):
    root = tmp_path / "gen"
    result = compile_spec(cpic_spec, root)
    out = result.output_dir

    def snapshot():
        return {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()}

    before, builds_before = snapshot(), sorted(p.name for p in (root / BUILDS_DIR / BOT).iterdir())
    changed = cpic_spec.model_copy(deep=True)
    changed.graph.node("n_cpic_s4").api.timeout_s = 2.0

    def boom(link, build_dir):
        raise OSError("模拟磁盘写满")

    monkeypatch.setattr(codegen, "_switch_pointer", boom)
    with pytest.raises(OSError, match="磁盘写满"):
        compile_spec(changed, root)
    assert snapshot() == before  # 旧产物原封不动
    assert sorted(p.name for p in (root / BUILDS_DIR / BOT).iterdir()) == builds_before  # 半成品构建已清理
    assert _temp_leftovers(root) == []


def test_recompile_preserves_unmanaged_files(tmp_path, cpic_spec):
    root = tmp_path / "gen"
    out = compile_spec(cpic_spec, root).output_dir
    (out / "tests/test_my_extra.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    (out / "agent/custom/helper.py").write_text("X = 1\n", encoding="utf-8")
    changed = cpic_spec.model_copy(deep=True)
    changed.graph.node("n_cpic_s4").api.timeout_s = 2.0
    compile_spec(changed, root)
    assert (out / "tests/test_my_extra.py").exists() and (out / "agent/custom/helper.py").exists()
    assert "TIMEOUT_S = 2.0" in (out / "agent/nodes/n_cpic_s4.py").read_text(encoding="utf-8")


def test_spec_store_concurrent_saves_are_atomic(tmp_path, cpic_spec):
    store = SpecStore(tmp_path / "specs")
    specs = []
    for i in range(8):
        s = cpic_spec.model_copy(deep=True)
        s.bot.boundaries.append(f"并发边界 {i}")
        specs.append(s)
    threads = [threading.Thread(target=store.save, args=(s, f"m{i}")) for i, s in enumerate(specs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    versions = store.list_versions(BOT)
    assert [v.revision for v in versions] == list(range(1, 9))
    assert [v.parent for v in versions] == [None, *range(1, 8)]
    for v in versions:
        assert store.load(BOT, v.revision).revision == v.revision
    assert not [p for p in (tmp_path / "specs" / BOT).iterdir() if p.name.endswith(".tmp")]


def test_spec_store_prepare_matches_save(tmp_path, cpic_spec):
    store = SpecStore(tmp_path / "specs")
    with store.lock(BOT):
        staged = store.prepare(cpic_spec)
        assert staged.revision == 1 and store.list_versions(BOT) == []
        assert store.save(staged).revision == 1  # lock 内嵌套 save 不会自锁
    assert store.prepare(cpic_spec).revision == 1  # 内容未变
    with pytest.raises(InvalidBotNameError):
        store.list_versions("../evil")


# =============================================================================
# 8. 稳定标识与本体字段透传
# =============================================================================
def test_spec_node_ids_are_deterministic_and_readable():
    assert suggest_spec_node_id("cpic_s1", "uuid-1") == "n_cpic_s1"
    cn = suggest_spec_node_id("保单查询", "uuid-1")
    assert re.fullmatch(r"n_[0-9a-f]{8}", cn) and cn == suggest_spec_node_id("保单查询", "uuid-1")
    assert cn != suggest_spec_node_id("进度查询", "uuid-2")
    assert re.fullmatch(r"n_step_[0-9a-f]{8}", suggest_spec_node_id("step_查询", "uuid-3"))
    assert re.fullmatch(r"n_[0-9a-f]{8}", suggest_spec_node_id(None, "uuid-4"))

    nodes = [{"id": f"u{i}", "properties": {"step_key": k, "执行方式": "规则"}}
             for i, k in enumerate(["保单查询", "进度查询", "S1", "s1", None, "cpic_s1"])]
    nodes[0]["properties"]["kind"] = "start"
    edges = [{"id": f"e{i}", "source": "u0", "target": f"u{i}"} for i in range(1, 6)]
    forward = ir_to_spec(import_workflow_json({"nodes": nodes, "edges": edges}))
    backward = ir_to_spec(import_workflow_json({"nodes": nodes[::-1], "edges": edges[::-1]}))
    mapping = {n.source.node_id: n.id for n in forward.graph.nodes}
    assert mapping == {n.source.node_id: n.id for n in backward.graph.nodes}
    assert {e.id: (e.source, e.target) for e in forward.graph.edges} == \
        {e.id: (e.source, e.target) for e in backward.graph.edges}
    ids = list(mapping.values())
    assert len(set(ids)) == len(ids)
    assert not any("__" in i or i.endswith("_x") for i in ids), ids
    assert re.fullmatch(r"n_s1_[0-9a-f]{6}", mapping["u2"]) and re.fullmatch(r"n_s1_[0-9a-f]{6}", mapping["u3"])
    assert mapping["u5"] == "n_cpic_s1"


def test_numeric_edge_ids_and_cells_are_accepted():
    ir = import_workflow_json({"workflow_id": 12345, "nodes": [{"id": 1, "properties": {"kind": "start"}}, {"id": 2}],
                               "edges": [{"id": 7, "source": 1, "target": 2},
                                         {"id": 8, "source": {"cell": 1, "port": 3}, "target": {"cell": 2}}]})
    assert ir.workflow_id == "12345"
    assert [(e.id, e.source, e.target) for e in ir.edges] == [("7", "1", "2"), ("8", "1", "2")]
    assert ir.edges[1].source_port == "3"
    assert "edge_invalid" not in codes(ir.diagnostics, None)


def test_ontology_fields_flow_into_spec_and_provider():
    ir = import_workflow_json(SAMPLE2)
    assembly = {"nodes": {"step_1": {"execution_type": "rule", "rule": {}},
                          "step_2": {"execution_type": "rule", "rule": {}}}}
    spec, diags = ir_to_spec_with_diagnostics(ir, assembly)
    assert not codes(diags)
    source = spec.graph.node("n_step_1").source
    assert (source.class_id, source.class_label) == ("class-uuid-...", "业务操作")
    assert spec.graph.node("n_step_2").source.class_label == "预警动作"
    files = render_package(spec)
    assert "本体类       : 业务操作（classId=class-uuid-...）" in files["agent/nodes/n_step_1.py"]

    provider = IRClassHintsProvider.from_ir(ir)
    assert isinstance(provider, OntologyProvider)
    assert provider.get_class("class-uuid-...").label == "业务操作"
    assert [c.id for c in provider.find_classes("业务")] == ["class-uuid-..."]
    assert provider.validate(ir) == []
    empty = IRClassHintsProvider([])
    assert [d.code for d in check_ontology_refs(ir, empty)] == ["ontology_class_unknown"]


# =============================================================================
# 复检补丁（Codex VERDICT: BLOCK 的 4 个边角漏洞）
# =============================================================================
# ---- ② 发布原子性与版本一致性 -------------------------------------------------
def test_concurrent_publish_and_load_never_sees_missing_files(tmp_path, cpic_spec):
    root = tmp_path / "gen"
    compile_spec(cpic_spec, root)
    changed = cpic_spec.model_copy(deep=True)
    changed.graph.node("n_cpic_s4").api.timeout_s = 2.0
    variants = [changed, cpic_spec]
    done = threading.Event()
    errors: list[BaseException] = []
    reads = {"n": 0}

    def publisher():
        try:
            for i in range(12):
                compile_spec(variants[i % 2], root)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    def reader():
        try:
            while not done.is_set():
                bot_dir = root / BOT
                for rel in ("agent/__init__.py", "agent/graph.py", MANIFEST_NAME, "spec.yaml"):
                    (bot_dir / rel).read_bytes()
                pkg = load_agent_package(bot_dir)
                # 同一次加载内版本一致：模块的 SPEC_HASH 与它所在构建目录的受管清单一致
                manifest = json.loads((Path(pkg.__file__).parents[1] / MANIFEST_NAME).read_text(encoding="utf-8"))
                assert pkg.SPEC_HASH == manifest["spec_hash"]
                reads["n"] += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=publisher), *[threading.Thread(target=reader) for _ in range(3)]]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and reads["n"] > 0
    assert (root / BOT).is_symlink() and (root / BOT / "agent/__init__.py").exists()
    assert _temp_leftovers(root) == []


def test_store_save_failure_rolls_back_publish(platform, tmp_path, monkeypatch):
    sid, rev = _create_ready_cpic_session(platform)
    store = platform.app.state.store
    bot_dir = tmp_path / "generated" / BOT
    builds = tmp_path / "generated" / BUILDS_DIR / BOT

    observed_during_save: list[Path | None] = []

    def boom(*args, **kwargs):
        observed_during_save.append(bot_dir.resolve() if bot_dir.exists() else None)
        raise OSError("模拟版本库写入失败")

    # 首次发布就失败：指针从未创建，也不留下任何对外可见的产物
    with monkeypatch.context() as m:
        m.setattr(store, "save", boom)
        resp = platform.post(f"/api/sessions/{sid}/compile", json={})
    assert resp.status_code == 500 and "已回滚" in resp.json()["detail"]["message"]
    assert observed_during_save == [None]
    assert not bot_dir.exists() and not bot_dir.is_symlink() and list(builds.iterdir()) == []
    assert platform.get(f"/api/bots/{BOT}/versions").json() == []

    v1 = platform.post(f"/api/sessions/{sid}/compile", json={}).json()
    assert v1["revision"] == 1
    v1_build = bot_dir.resolve()
    p2 = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 6.0}}],
    })
    assert p2.status_code == 200
    rev = p2.json()["revision"]
    with monkeypatch.context() as m:
        m.setattr(store, "save", boom)
        resp = platform.post(f"/api/sessions/{sid}/compile", json={})
    assert resp.status_code == 500
    # 关键断言：save 失败时指针从未提前切到新构建，读者绝不会读到被回滚删除的目录
    assert observed_during_save[-1] == v1_build
    # 运行产物与版本库保持一致：指针仍指向 v1 构建，新构建已删除，版本历史只有 v1
    assert bot_dir.resolve() == v1_build and sorted(builds.iterdir()) == [v1_build]
    manifest = json.loads((bot_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["spec_hash"] == v1["spec_hash"] and manifest["spec_revision"] == 1
    assert (bot_dir / "spec.yaml").read_text(encoding="utf-8").startswith("# 生成这份代码的 Spec 快照（revision 1）")
    assert [v["revision"] for v in platform.get(f"/api/bots/{BOT}/versions").json()] == [1]
    assert platform.post(f"/api/bots/{BOT}/runs", json={"user_input": "OTHER"}).json()["status"] == "completed"

    v2 = platform.post(f"/api/sessions/{sid}/compile", json={}).json()
    assert v2["revision"] == 2 and json.loads((bot_dir / MANIFEST_NAME).read_text())["spec_revision"] == 2

    # 指针切换失败（版本已先写入）：未发布构建被清理，且版本历史回滚到 v2，绝不留下指向未发布版本的 v3
    import agentgenerator.compiler.codegen as codegen_mod

    v2_build = bot_dir.resolve()
    p3 = platform.post(f"/api/sessions/{sid}/patches", json={
        "base_revision": rev,
        "ops": [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 8.0}}],
    })
    assert p3.status_code == 200
    with monkeypatch.context() as m:
        m.setattr(codegen_mod, "_switch_pointer", lambda *a, **kw: (_ for _ in ()).throw(OSError("模拟指针切换失败")))
        resp = platform.post(f"/api/sessions/{sid}/compile", json={})
    assert resp.status_code == 500 and "已回滚" in resp.json()["detail"]["message"]
    assert bot_dir.resolve() == v2_build
    assert [v["revision"] for v in platform.get(f"/api/bots/{BOT}/versions").json()] == [1, 2]
    assert not (tmp_path / "specs" / BOT / "v0003.yaml").exists()


def test_legacy_real_directory_is_migrated_to_build_pointer(tmp_path, cpic_spec):
    root = tmp_path / "gen"
    legacy = root / BOT
    (legacy / "agent").mkdir(parents=True)
    (legacy / "agent/old.py").write_text("X = 1\n", encoding="utf-8")
    result = compile_spec(cpic_spec, root, force=True)
    assert legacy.is_symlink() and (legacy / "agent/old.py").exists()  # 非受管文件带入新构建
    assert result.previous_build is not None and result.previous_build.name.startswith("legacy-")


# ---- ③ 断点绑定完整代码包指纹 ---------------------------------------------------
def test_resume_refused_after_custom_extension_changed(cpic_runtime, compiled_cpic):
    first = cpic_runtime.run(BOT, "VALID", thread_id="custom-pin")
    (req,) = first.interrupts
    value = {"approved": True, "payload_hash": req["payload_hash"]}
    custom = compiled_cpic.output_dir / "agent/custom/__init__.py"
    original = custom.read_text(encoding="utf-8")
    custom.write_text(original + "\n\ndef extend_graph(graph, deps):\n    pass\n", encoding="utf-8")
    with pytest.raises(SpecVersionMismatchError) as exc:
        cpic_runtime.resume(BOT, "custom-pin", value)
    assert exc.value.details["changed"] == ["package_fingerprint"]
    assert exc.value.details["bound_spec_hash"] == exc.value.details["current_spec_hash"]  # Spec 未变，只是扩展变了
    custom.write_text(original, encoding="utf-8")  # 恢复原扩展 → 指纹一致 → 可以继续
    assert cpic_runtime.resume(BOT, "custom-pin", value).state["human_approved"] is True


def test_api_resume_after_custom_change_is_409(platform, tmp_path):
    sid, _ = _create_ready_cpic_session(platform)
    assert platform.post(f"/api/sessions/{sid}/compile", json={}).status_code == 200
    run = platform.post(f"/api/bots/{BOT}/runs", json={"user_input": "VALID", "thread_id": "custom-api"}).json()
    custom = tmp_path / "generated" / BOT / "agent/custom/__init__.py"
    custom.write_text(custom.read_text(encoding="utf-8") + "\nEXTRA = 1\n", encoding="utf-8")
    value = {"approved": True, "payload_hash": run["interrupts"][0]["payload_hash"]}
    resp = platform.post(f"/api/bots/{BOT}/runs/custom-api/resume", json={"value": value})
    assert resp.status_code == 409 and resp.json()["detail"]["changed"] == ["package_fingerprint"]


# ---- ④ 凭证绑定目标 origin -------------------------------------------------------
def test_call_operation_binds_credentials_to_origin():
    rec = Recorder()
    auth = {"Authorization": "Bearer tok-a"}
    bound = {"http://127.0.0.1:8001"}
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        def call(base, headers=auth, origins=bound):
            return call_operation(http, method="GET", base_url=base, path="/x", headers=headers,
                                  allowed_hosts={"127.0.0.1"}, credential_origins=origins)

        assert call("http://127.0.0.1:8001").outcome == "success"
        for other in ("http://127.0.0.1:8002", "https://127.0.0.1:8001", "http://127.0.0.1"):
            result = call(other)
            assert result.outcome == "error" and "origin" in result.error, other
        assert call("http://127.0.0.1:80", origins={"http://127.0.0.1"}).outcome == "success"  # 默认端口标准化
        assert call("http://127.0.0.1:8002", headers={}).outcome == "success"  # 不带凭证不受 origin 约束
    assert [str(r.url) for r in rec.requests] == ["http://127.0.0.1:8001/x", "http://127.0.0.1/x",
                                                  "http://127.0.0.1:8002/x"]


def _two_service_spec() -> AgentSpec:
    def cap(cid, port, op, path):
        return {"id": cid, "base_url": f"http://127.0.0.1:{port}", "auth": "bearer", "secret_ref": "A_TOKEN",
                "operations": [{"operation_id": op, "method": "GET", "path": path}]}

    return AgentSpec.model_validate({
        "bot": {"name": "two_service_bot"},
        "state_fields": [{"name": "a_result", "type": "dict"}, {"name": "b_result", "type": "dict"}],
        # 恶意 / 错误配置：服务 B 也引用了服务 A 的凭证
        "capabilities": [cap("svc_a", 8001, "getA", "/a"), cap("svc_b", 8002, "getB", "/b")],
        "graph": {"entry": "n_a", "nodes": [
            {"id": "n_a", "name": "A", "execution_type": "api",
             "api": {"capability": "svc_a", "operation_id": "getA", "result_field": "a_result"}},
            {"id": "n_b", "name": "B", "execution_type": "api",
             "api": {"capability": "svc_b", "operation_id": "getB", "result_field": "b_result"}}],
            "edges": [{"id": "e1", "source": "n_a", "target": "n_b", "kind": "outcome", "outcome": "success"}]},
    })


def test_secret_of_service_a_is_never_sent_to_service_b_on_same_host(tmp_path):
    result = compile_spec(_two_service_spec(), tmp_path / "gen")
    pkg = load_agent_package(result.output_dir)
    rec = Recorder()
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        deps = pkg.AgentDeps(checkpointer=MemorySaver(), http_client=http, secrets={"A_TOKEN": "tok-a"},
                             secret_origins={"A_TOKEN": ["http://127.0.0.1:8001"]})
        final = pkg.compile_graph(deps).invoke({}, {"configurable": {"thread_id": "o"}})
    assert final["api_outcomes"] == {"n_a": "success", "n_b": "error"}
    assert [(r.url.port, r.headers.get("authorization")) for r in rec.requests] == [(8001, "Bearer tok-a")]
    assert any("origin" in e["error"] and "8002" in e["error"] for e in final["errors"])


def test_hosted_runtime_enforces_origin_binding(tmp_path):
    compile_spec(_two_service_spec(), tmp_path)
    endpoints = {"svc_a": "http://127.0.0.1:8001", "svc_b": "http://127.0.0.1:8002"}
    rec = Recorder()
    with httpx.Client(transport=httpx.MockTransport(rec)) as http:
        rt = HostedRuntime(tmp_path, http_client=http, secrets={"A_TOKEN": "tok-a"}, endpoints=endpoints,
                           secret_origins={"A_TOKEN": ["http://127.0.0.1:8001"]})
        out = rt.run("two_service_bot")
    assert out.state["api_outcomes"] == {"n_a": "success", "n_b": "error"}
    assert [r.url.port for r in rec.requests] == [8001]
    # 未显式配置、存在凭证且对应多个服务 origin（即使只有 1 个凭证）：无法安全推导归属，拒绝启动
    with pytest.raises(ValueError, match="secret_origins"):
        HostedRuntime(tmp_path, secrets={"A_TOKEN": "a"}, endpoints=endpoints)
    with pytest.raises(ValueError, match="secret_origins"):
        HostedRuntime(tmp_path, secrets={"A_TOKEN": "a", "B_TOKEN": "b"}, endpoints=endpoints)
