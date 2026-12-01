"""单一编译器：代码包结构、零私有依赖、四类节点执行、interrupt/resume、受管文件哈希防覆盖。"""
from __future__ import annotations

import ast
import json
import sys

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agentgenerator.compiler import ManagedFilesModifiedError, SpecValidationError, compile_spec
from agentgenerator.compiler.codegen import MANIFEST_NAME
from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec
from agentgenerator.runtime import load_agent_package

from conftest import SAMPLE1, SAMPLE2, TEST_CPIC_TOKEN, make_mock_llm


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module or ""


def test_generated_package_layout(compiled_cpic):
    out = compiled_cpic.output_dir
    for rel in ("agent/__init__.py", "agent/deps.py", "agent/state.py", "agent/graph.py",
                "agent/prompts/__init__.py", "agent/tools/cpic_core.py", "agent/custom/__init__.py",
                "agent/runtime_lib/expr.py", "agent/runtime_lib/http.py", "agent/runtime_lib/redact.py",
                "agent/runtime_lib/nodes.py", "agent/runtime_lib/trace.py",
                "tests/test_generated_smoke.py", "spec.yaml", "README.md", MANIFEST_NAME):
        assert (out / rel).exists(), rel
    assert sorted(p.stem for p in (out / "agent/nodes").glob("n_*.py")) == [f"n_cpic_s{i}" for i in range(1, 10)]
    # 节点文件标注 Spec 节点 ID 与上游出处
    s4 = (out / "agent/nodes/n_cpic_s4.py").read_text(encoding="utf-8")
    assert "Spec 节点 ID : n_cpic_s4" in s4 and "b0a1c2d3-0004-4c5e-9f00-c91c00000004" in s4
    assert "GET /policies/{policy_no}" in s4
    deps = (out / "agent/deps.py").read_text(encoding="utf-8")
    for slot in ("llm", "checkpointer", "store", "http_client", "secrets", "retriever", "confirm_hook"):
        assert f"    {slot}:" in deps
    state = (out / "agent/state.py").read_text(encoding="utf-8")
    assert "intent: Literal['progress_query', 'precheck', 'other'] | None" in state
    assert "insured_id_number" not in state
    manifest = json.loads((out / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert "agent/graph.py" in manifest["files"] and "agent/custom/__init__.py" not in manifest["files"]
    assert manifest["spec_hash"] == compiled_cpic.spec_hash


def test_agent_dir_has_zero_private_dependencies(compiled_cpic):
    """与生成包自带烟雾测试 / CI 门禁同一套严格白名单（compiler/import_guard.py）。"""
    from agentgenerator.compiler.import_guard import CORE_THIRD_PARTY, check_package, format_violations

    assert check_package(compiled_cpic.output_dir) == [], format_violations(check_package(compiled_cpic.output_dir))
    third_party = set()
    for path in compiled_cpic.agent_dir.rglob("*.py"):
        roots = {name.split(".")[0] for name in _imports(path)}
        assert "agentgenerator" not in roots and "importlib" not in roots, path
        third_party |= roots - set(sys.stdlib_module_names) - {"agent"}
    assert third_party <= CORE_THIRD_PARTY, third_party
    # 生成包自带的门禁与平台门禁是同一份源码
    vendored = (compiled_cpic.output_dir / "tests" / "_import_guard.py").read_text(encoding="utf-8")
    from agentgenerator.compiler import import_guard
    assert vendored.endswith(open(import_guard.__file__, encoding="utf-8").read())


def test_no_secret_values_in_generated_code(compiled_cpic):
    for path in compiled_cpic.output_dir.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert TEST_CPIC_TOKEN not in text
            assert "sk-" not in text.replace('"sk-" + MASK', "").replace("\\bsk-", "").replace("sk-...", "")


# ---------------------------------------------------------------------------
# 四类节点：直接用生成包 + MemorySaver 执行（不经平台运行时）
# ---------------------------------------------------------------------------
def _deps(pkg, mock_cpic_client, events=None, **kw):
    return pkg.AgentDeps(llm=make_mock_llm(), checkpointer=MemorySaver(), http_client=mock_cpic_client,
                         secrets={"CPIC_API_TOKEN": TEST_CPIC_TOKEN}, endpoints={"cpic_core": "http://cpic-mock"},
                         tracer=(events.append if events is not None else None), **kw)


def test_four_node_types_and_human_interrupt_resume(compiled_cpic, mock_cpic_client):
    pkg = load_agent_package(compiled_cpic.output_dir)
    events: list[dict] = []
    deps = _deps(pkg, mock_cpic_client, events)
    graph = pkg.build_graph(deps)
    assert isinstance(graph, StateGraph)  # 返回未编译的 StateGraph
    app = graph.compile(checkpointer=deps.checkpointer)
    config = {"configurable": {"thread_id": "t-valid"}}

    first = app.invoke({"user_input": "VALID 我要预审"}, config)
    # agent 节点：抽取并校正（"25,000元" -> 25000.0，"是" -> True）
    assert first["total_amount"] == 25000.0 and first["social_insurance_settled"] is True
    # api 节点：真实 HTTP（ASGI）调用并写入结果
    assert first["policy"]["policy_no"] == "CPIC-2025-001" and first["hospital_check"]["compliant"] is True
    # rule 节点：确定性计算
    assert first["in_waiting_period"] is False and first["estimated_payout"] == 15000.0
    # human 节点：interrupt 暂停
    (intr,) = first["__interrupt__"]
    assert intr.value["node_id"] == "n_cpic_s8" and intr.value["payload"]["estimated_payout"] == 15000.0
    snapshot = app.get_state(config)
    assert snapshot.next == ("n_cpic_s8",)
    assert "reply" not in snapshot.values

    final = app.invoke(Command(resume={"approved": True, "payload_hash": intr.value["payload_hash"]}), config)
    assert final["human_approved"] is True and final["reply"].startswith("答复")
    assert app.get_state(config).next == ()

    kinds = {e["execution_type"] for e in events if e["event"] == "node_exit"}
    assert kinds == {"agent", "rule", "api", "human"}
    statuses = [(e["operation_id"], e["status_code"]) for e in events if e["event"] == "api_call"]
    assert statuses == [("getPolicy", 200), ("checkHospital", 200)]


def test_human_resume_rejects_changed_payload(compiled_cpic, mock_cpic_client):
    pkg = load_agent_package(compiled_cpic.output_dir)
    deps = _deps(pkg, mock_cpic_client)
    app = pkg.compile_graph(deps)
    config = {"configurable": {"thread_id": "t-tamper"}}
    app.invoke({"user_input": "VALID"}, config)
    final = app.invoke(Command(resume={"approved": True, "payload_hash": "0" * 64}), config)
    assert final["human_approved"] is False
    assert any("不一致" in e["error"] for e in final["errors"])


def test_confirm_hook_replaces_interrupt(compiled_cpic, mock_cpic_client):
    pkg = load_agent_package(compiled_cpic.output_dir)
    seen = []
    deps = _deps(pkg, mock_cpic_client, confirm_hook=lambda req: seen.append(req) or "reject")
    final = pkg.compile_graph(deps).invoke({"user_input": "VALID"}, {"configurable": {"thread_id": "hook"}})
    assert "__interrupt__" not in final and final["human_approved"] is False
    assert seen[0]["title"].startswith("请核对")


def test_api_outcome_routing_and_auth_error(compiled_cpic, mock_cpic_client):
    pkg = load_agent_package(compiled_cpic.output_dir)
    events: list[dict] = []
    deps = _deps(pkg, mock_cpic_client, events)
    deps.secrets = {"CPIC_API_TOKEN": "sk-wrong-token-xyz123"}
    final = pkg.compile_graph(deps).invoke({"user_input": "VALID"}, {"configurable": {"thread_id": "auth"}})
    assert final["api_outcomes"] == {"n_cpic_s4": "auth_error"} and final["policy"] is None
    route = next(e for e in events if e["event"] == "route" and e["from_node"] == "n_cpic_s4")
    assert route["to"] == "n_cpic_s9" and route["outcome"] == "auth_error"  # 未声明的 auth_error 退到 error 边
    api = next(e for e in events if e["event"] == "api_call")
    assert api["status_code"] == 401


def test_generated_tools_are_callable(compiled_cpic, mock_cpic_client):
    pkg = load_agent_package(compiled_cpic.output_dir)
    import importlib
    tools = importlib.import_module(pkg.__name__ + ".tools.cpic_core")
    deps = _deps(pkg, mock_cpic_client)
    assert tools.get_claim(deps, claim_id="CLM-2026-0002").body["status"] == "已结案"
    assert tools.check_hospital(deps, name="北京协和医院", department="特需部").body["compliant"] is False
    assert tools.get_policy(deps, policy_no="NOPE").outcome == "not_found"


def test_sample1_single_agent_bot_compiles_and_runs(tmp_path):
    spec = ir_to_spec(import_workflow_json(SAMPLE1))
    result = compile_spec(spec, tmp_path)
    pkg = load_agent_package(result.output_dir)
    app = pkg.compile_graph(pkg.AgentDeps(llm=make_mock_llm(), checkpointer=MemorySaver()))
    out = app.invoke({"user_input": "保险期间内发生约定事故怎么办？"}, {"configurable": {"thread_id": "s1"}})
    assert out["reply"].startswith("答复")


def test_compile_refuses_spec_with_blocking_gaps(tmp_path):
    spec = ir_to_spec(import_workflow_json(SAMPLE2))
    with pytest.raises(SpecValidationError) as exc:
        compile_spec(spec, tmp_path)
    assert {"api_operation_unresolved", "node_config_missing", "api_decision_edge"} & {
        d.code for d in exc.value.diagnostics}
    assert not (tmp_path / spec.bot.name).exists()


def test_generated_graph_embeds_as_subgraph(compiled_cpic, mock_cpic_client):
    pkg = load_agent_package(compiled_cpic.output_dir)
    deps = _deps(pkg, mock_cpic_client)
    inner = pkg.build_graph(deps).compile()
    outer = StateGraph(pkg.AgentState)
    outer.add_node("claim_bot", inner)
    outer.add_edge(START, "claim_bot")
    outer.add_edge("claim_bot", END)
    result = outer.compile(checkpointer=MemorySaver()).invoke(
        {"user_input": "PROGRESS 查进度"}, {"configurable": {"thread_id": "sub"}})
    assert result["claim"]["pending_documents"] == ["出院小结", "住院费用汇总明细清单"]


# ---------------------------------------------------------------------------
# 受管文件哈希防覆盖 + custom/ 保护
# ---------------------------------------------------------------------------
def test_managed_file_protection(tmp_path, cpic_spec):
    root = tmp_path / "generated"
    result = compile_spec(cpic_spec, root)
    out = result.output_dir
    # 用户在受保护目录写扩展，重新生成不被覆盖
    custom = out / "agent/custom/__init__.py"
    custom.write_text("def extend_graph(graph, deps):\n    graph.custom_marker = True\n", encoding="utf-8")
    (out / "agent/custom/my_tool.py").write_text("VALUE = 42\n", encoding="utf-8")
    again = compile_spec(cpic_spec, root)
    assert "agent/custom/__init__.py" in again.protected_kept
    assert "custom_marker" in custom.read_text(encoding="utf-8") and (out / "agent/custom/my_tool.py").exists()
    # custom 钩子被生成的 graph.py 调用
    pkg = load_agent_package(out)
    assert getattr(pkg.build_graph(pkg.AgentDeps()), "custom_marker", False) is True

    # 手改受管文件 -> 拒绝覆盖并报出差异文件
    graph_py = out / "agent/graph.py"
    graph_py.write_text(graph_py.read_text(encoding="utf-8") + "\n# 手工修改\n", encoding="utf-8")
    (out / "agent/nodes/n_cpic_s5.py").unlink()
    with pytest.raises(ManagedFilesModifiedError) as exc:
        compile_spec(cpic_spec, root)
    assert exc.value.files == ["agent/graph.py", "agent/nodes/n_cpic_s5.py (已删除)"]
    assert "# 手工修改" in graph_py.read_text(encoding="utf-8")  # 未被覆盖

    # 显式 force=True 才覆盖
    forced = compile_spec(cpic_spec, root, force=True)
    assert forced.forced_overwrites == exc.value.files
    assert "# 手工修改" not in graph_py.read_text(encoding="utf-8")
    assert (out / "agent/nodes/n_cpic_s5.py").exists()
    assert "custom_marker" in custom.read_text(encoding="utf-8")  # force 也不动 custom/


def test_recompile_removes_stale_managed_files(tmp_path, cpic_spec, cpic_assembly, cpic_openapi):
    import copy

    from conftest import CPIC_WORKFLOW
    root = tmp_path / "generated"
    compile_spec(cpic_spec, root)
    data = json.loads(CPIC_WORKFLOW.read_text(encoding="utf-8"))
    # 删掉人工确认节点（s7 的决策边直接连到答复节点）
    data["nodes"] = [n for n in data["nodes"] if n["properties"]["step_key"] != "cpic_s8"]
    for e in data["edges"]:
        if e["target"]["cell"].endswith("08"):
            e["target"]["cell"] = "b0a1c2d3-0009-4c5e-9f00-c91c00000009"
    data["edges"] = [e for e in data["edges"] if not e["source"]["cell"].endswith("08")]
    assembly = copy.deepcopy(cpic_assembly)
    assembly["nodes"].pop("cpic_s8")
    assembly["edges"]["cpic_s7->cpic_s9"] = {"condition": "estimated_payout > 0"}
    assembly["edges"].pop("cpic_s7->cpic_s8")
    spec2 = ir_to_spec(import_workflow_json(data), assembly, openapi_docs={"cpic_core": cpic_openapi})
    result = compile_spec(spec2, root)
    assert result.removed_stale == ["agent/nodes/n_cpic_s8.py"]
    assert not (result.output_dir / "agent/nodes/n_cpic_s8.py").exists()


def test_existing_unmanaged_directory_is_protected(tmp_path, cpic_spec):
    (tmp_path / cpic_spec.bot.name / "agent").mkdir(parents=True)
    with pytest.raises(ManagedFilesModifiedError):
        compile_spec(cpic_spec, tmp_path)
