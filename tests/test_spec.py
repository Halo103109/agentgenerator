"""Agent Spec：IR→Spec 转换、YAML/JSON 双向序列化、按需投影、凭证防护、版本管理。"""
from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from agentgenerator.importer import import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec, ir_to_spec_with_diagnostics
from agentgenerator.models.ir import EdgeKind, ExecutionType
from agentgenerator.models.spec import AgentSpec, validate_spec
from agentgenerator.spec_store import SpecStore

from conftest import CPIC_WORKFLOW, SAMPLE1, SAMPLE2


def test_cpic_spec_contents(cpic_spec):
    assert cpic_spec.spec_version == "1.1"
    assert cpic_spec.bot.name == "cpic_claim_assistant" and len(cpic_spec.bot.boundaries) == 4
    snap = cpic_spec.source_snapshot
    assert snap.workflow_id == "7c3e1f0a9b2d4e6f8a1b2c3d4e5f6a7b" and snap.canvas_revision == 5
    assert snap.source_hash == import_workflow_json(CPIC_WORKFLOW).source_hash
    assert cpic_spec.graph.entry == "n_cpic_s1"
    types = {n.id: n.execution_type for n in cpic_spec.graph.nodes}
    assert {t.value for t in types.values()} == {"rule", "api", "agent", "human"}
    # 上游出处保留在 Spec 节点上（画布按上游坐标还原）
    s1 = cpic_spec.graph.node("n_cpic_s1")
    assert (s1.source.x, s1.source.y, s1.source.color) == (-520, 0, "#BBDEFB")
    assert s1.source.node_id == "b0a1c2d3-0001-4c5e-9f00-c91c00000001"
    assert validate_spec(cpic_spec) == []


def test_state_fields_are_projected_on_demand(cpic_spec):
    names = [f.name for f in cpic_spec.state_fields]
    assert "insured_id_number" not in names and "bank_account" not in names  # 目录里有但流程不读写
    for expected in ("policy_no", "claim_id", "policy", "estimated_payout", "human_approved", "reply"):
        assert expected in names
    assert cpic_spec.field("intent").enum == ["progress_query", "precheck", "other"]
    assert not {"user_input", "api_outcomes", "errors"} & set(names)  # 系统字段不重复声明


def test_decision_vs_outcome_edges(cpic_spec):
    g = cpic_spec.graph
    kinds = {n.id: {e.kind for e in g.out_edges(n.id)} for n in g.nodes}
    assert kinds["n_cpic_s2"] == {EdgeKind.decision}
    assert kinds["n_cpic_s3"] == kinds["n_cpic_s4"] == kinds["n_cpic_s6"] == {EdgeKind.outcome}
    assert kinds["n_cpic_s5"] == kinds["n_cpic_s7"] == {EdgeKind.decision}
    assert kinds["n_cpic_s1"] == kinds["n_cpic_s8"] == {EdgeKind.sequence}
    s2 = g.out_edges("n_cpic_s2")
    assert s2[0].condition == 'intent == "progress_query" and bool(claim_id)'
    assert s2[2].is_default and s2[2].condition is None
    assert {e.outcome for e in g.out_edges("n_cpic_s3")} == {"success", "not_found", "error"}
    assert len({e.id for e in g.edges}) == len(g.edges)  # 边 ID 唯一且可读
    assert "e_cpic_s3__cpic_s9_not_found" in {e.id for e in g.edges}


def test_capability_from_openapi_has_only_secret_ref(cpic_spec):
    (cap,) = cpic_spec.capabilities
    assert cap.secret_ref == "CPIC_API_TOKEN" and cap.auth == "bearer"
    assert {o.operation_id: (o.method, o.path) for o in cap.operations} == {
        "getPolicy": ("GET", "/policies/{policy_no}"),
        "checkHospital": ("GET", "/hospitals/check"),
        "getClaim": ("GET", "/claims/{claim_id}"),
    }
    assert cap.operation("checkHospital").query_params == ["name", "department"]


def test_plaintext_credentials_are_rejected(cpic_spec):
    data = cpic_spec.to_dict()
    bad = copy.deepcopy(data)
    bad["capabilities"][0]["api_key"] = "whatever"  # 不允许出现任何明文凭证字段
    with pytest.raises(ValidationError):
        AgentSpec.model_validate(bad)
    bad = copy.deepcopy(data)
    bad["capabilities"][0]["base_url"] = "https://x.example.com/?k=sk-abcdefghijklmnop"
    with pytest.raises(ValidationError):
        AgentSpec.model_validate(bad)


def test_yaml_and_json_roundtrip(cpic_spec):
    from_yaml = AgentSpec.from_yaml(cpic_spec.to_yaml())
    from_json = AgentSpec.from_json(cpic_spec.to_json())
    assert from_yaml == cpic_spec == from_json
    assert from_yaml.content_hash() == cpic_spec.content_hash()
    assert "太平洋医疗险理赔预审助手" in cpic_spec.to_yaml()  # allow_unicode，可读


def test_sample1_converts_to_compilable_draft():
    spec, diags = ir_to_spec_with_diagnostics(import_workflow_json(SAMPLE1))
    assert not [d for d in diags if d.level == "error"]
    (node,) = spec.graph.nodes
    assert node.id == "n_d1_s1" and node.execution_type is ExecutionType.agent and node.needs_review
    assert "若被保险人在保险期间内发生本合同约定的" in node.agent.instruction  # 截断原文作为出处
    assert spec.bot.name == "bot_cd2797526de1"


def test_sample2_reports_blocking_gaps():
    spec, diags = ir_to_spec_with_diagnostics(import_workflow_json(SAMPLE2))
    error_codes = {d.code for d in diags if d.level == "error"}
    assert "api_operation_unresolved" in error_codes  # queryWaterLevel 尚无 OpenAPI 绑定
    assert "api_decision_edge" in error_codes          # 接口节点上挂业务条件 -> 需插入规则节点
    # 中文条件字段被识别为待确认字段
    assert {"水位", "警戒水位"} <= {f.name for f in spec.state_fields}


def test_assembly_can_switch_execution_type(cpic_assembly, cpic_openapi):
    assembly = copy.deepcopy(cpic_assembly)
    assembly["nodes"]["cpic_s8"] = {"execution_type": "rule", "rule": {"assignments": [
        {"field": "human_approved", "expr": "estimated_payout < 50000"}]}}
    spec = ir_to_spec(import_workflow_json(CPIC_WORKFLOW), assembly, openapi_docs={"cpic_core": cpic_openapi})
    assert spec.graph.node("n_cpic_s8").execution_type is ExecutionType.rule
    assert validate_spec(spec) == []


def test_validation_catches_bad_specs(cpic_spec):
    data = cpic_spec.to_dict()
    data["graph"]["nodes"][1]["rule"] = {"assignments": [{"field": "reply", "expr": "__import__('os')"}]}
    data["graph"]["nodes"][0]["agent"]["writes"].append("api_outcomes")
    data["graph"]["edges"][1]["condition"] = "unknown_field > 1"
    codes = {d.code for d in validate_spec(AgentSpec.model_validate(data))}
    assert {"expr_invalid", "agent_write_forbidden", "expr_unknown_field"} <= codes


def test_spec_store_versions_and_diff(tmp_path, cpic_spec):
    store = SpecStore(tmp_path / "specs")
    v1 = store.save(cpic_spec, "初版")
    assert v1.revision == 1
    assert store.save(cpic_spec, "无变化").revision == 1  # 内容未变不产生新版本
    changed = cpic_spec.model_copy(deep=True)
    changed.graph.node("n_cpic_s4").api.timeout_s = 5.0
    changed.bot.boundaries.append("新增一条边界")
    v2 = store.save(changed, "超时改为 5 秒")
    assert v2.revision == 2
    assert [v.revision for v in store.list_versions("cpic_claim_assistant")] == [1, 2]
    assert store.list_versions("cpic_claim_assistant")[1].parent == 1
    assert store.load("cpic_claim_assistant", 1).graph.node("n_cpic_s4").api.timeout_s == 10.0
    assert store.load("cpic_claim_assistant").revision == 2
    diff = store.diff("cpic_claim_assistant", 1, 2)
    assert diff.changed_nodes == ["n_cpic_s4"] and "bot" in diff.other_changes
    assert "timeout_s: 5.0" in diff.text_diff and not diff.added_nodes
    assert (tmp_path / "specs" / "cpic_claim_assistant" / "v0002.yaml").exists()
    with pytest.raises(FileNotFoundError):
        store.load("cpic_claim_assistant", 9)
