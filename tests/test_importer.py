"""原生 JSON 导入器：两份用户真实样例 + 太平洋理赔多节点样例 + 边界容错。"""
from __future__ import annotations

import json

import pytest

from agentgenerator.importer import (
    WorkflowImportError,
    canonical_source_hash,
    classify_selected_object,
    import_workflow_json,
)
from agentgenerator.models.ir import EdgeKind, ExecutionType, OntologyStatus

from conftest import CPIC_WORKFLOW, SAMPLE1, SAMPLE2


def codes(ir, level=None):
    return [d.code for d in ir.diagnostics if level is None or d.level == level]


# ---------------------------------------------------------------------------
# 样例 1：太平洋保单单节点
# ---------------------------------------------------------------------------
def test_sample1_single_node_policy():
    ir = import_workflow_json(SAMPLE1)
    assert ir.workflow_id == "cd2797526de1458bab26079732b109c8"
    assert ir.name == "太平洋终身健康险医疗保险保单（1）"
    assert ir.source_hash == canonical_source_hash(json.loads(SAMPLE1.read_text(encoding="utf-8")))
    assert ir.canvas_revision is None and ir.created_at is None  # 空字符串 / 缺失均容错
    assert ir.edges == []
    (node,) = ir.nodes
    assert node.id == "5fc597a3-c4aa-5c31-b4dd-c877014fb4be"
    assert node.step_key == "d1_s1"
    assert (node.position.x, node.position.y) == (-260, -160)  # 负坐标原样保留
    assert node.color == "#4a8ae8"
    # 三个维度分开
    assert node.business_type == "保单"
    assert (node.structural_role.kind, node.structural_role.role) == ("end", "terminal")
    assert node.execution.type is ExecutionType.agent and node.execution.confidence == "low"
    # selectedObjectId 为空 -> unbound；截断条款 label 保留出处
    assert node.ontology.status is OntologyStatus.unbound
    assert node.raw_label == "若被保险人在保险期间内发生本合同约定的"
    assert node.label_truncated is True
    assert node.needs_review is True
    assert any("截断" in r for r in node.review_reasons)
    assert node.properties["custom"] is True and node.properties["reason"] == ""
    # 无显式入口（kind=end）-> 按 0 入度推断
    assert ir.entry_node_ids == [node.id] and ir.entry_inferred
    assert "error" not in [d.level for d in ir.diagnostics]


# ---------------------------------------------------------------------------
# 样例 2：值班水情两节点
# ---------------------------------------------------------------------------
def test_sample2_water_regime_two_nodes():
    ir = import_workflow_json(SAMPLE2)
    assert ir.workflow_id == "a1b2c3d4e5f64789a0b1c2d3e4f5a6b7"
    assert ir.canvas_revision == 3
    assert ir.created_at.startswith("2026-11-28T03:00")
    n1, n2 = ir.nodes
    # 动态业务属性完整保留（extra=allow）
    assert n1.properties["接口名称"] == "queryWaterLevel"
    assert n1.properties["关联设备"] == "一号水文监测站"
    assert n1.custom_properties() == {"接口名称": "queryWaterLevel", "关联设备": "一号水文监测站"}
    assert n1.properties["classId"] == "class-uuid-..." and n1.ontology.class_label == "业务操作"
    # selectedObjectId：真实 ID -> bound；"自定义" -> custom
    assert n1.ontology.status is OntologyStatus.bound and n1.ontology.selected_object_id == "c9f8e7d6-..."
    assert n2.ontology.status is OntologyStatus.custom
    assert n2.ontology.class_id is None and n2.ontology.class_label == "预警动作"
    # 执行方式初判：接口名称 -> api（高把握），不覆盖业务类型 / 结构角色
    assert n1.execution.type is ExecutionType.api and n1.execution.confidence == "high"
    assert n1.business_type == "业务操作" and n1.structural_role.kind == "operation"
    # accepted=false 照常导入并标记待审核
    assert n2.accepted is False and n2.needs_review
    assert "node_not_accepted" in codes(ir, "warning")
    # 边端点 {cell, port}
    (edge,) = ir.edges
    assert edge.id == "660e8400-e29b-41d4-a716-446655440010"
    assert (edge.source, edge.source_port) == (n1.id, "out")
    assert (edge.target, edge.target_port) == (n2.id, "in")
    assert edge.label == "水位 >= 警戒水位"
    # 接口节点出边带业务条件：识别为条件候选（中文标识符可解析），并提示应插入规则节点
    assert edge.kind_hint is EdgeKind.decision and edge.condition_hint == "水位 >= 警戒水位"
    assert "api_edge_condition" in codes(ir, "warning")
    assert ir.entry_node_ids == [n1.id] and ir.entry_inferred


# ---------------------------------------------------------------------------
# 太平洋医疗险理赔多节点样例
# ---------------------------------------------------------------------------
def test_cpic_claim_workflow_structure():
    ir = import_workflow_json(CPIC_WORKFLOW)
    assert ir.canvas_revision == 5 and len(ir.nodes) == 9 and len(ir.edges) == 17
    by_key = {n.step_key: n for n in ir.nodes}
    expected = {"cpic_s1": "agent", "cpic_s2": "rule", "cpic_s3": "api", "cpic_s4": "api", "cpic_s5": "rule",
                "cpic_s6": "api", "cpic_s7": "rule", "cpic_s8": "human", "cpic_s9": "agent"}
    assert {k: n.execution.type.value for k, n in by_key.items()} == expected
    assert by_key["cpic_s7"].execution.confidence == "high"  # 上游 “执行方式: 规则”
    assert by_key["cpic_s8"].accepted is False and by_key["cpic_s8"].needs_review
    # 显式入口（kind=start, role=entry）
    assert ir.entry_node_ids == [by_key["cpic_s1"].id] and not ir.entry_inferred
    assert not [d for d in ir.diagnostics if d.level == "error"]
    assert "node_unreachable" not in codes(ir)

    def edges_from(key):
        return [e for e in ir.edges if e.source == by_key[key].id]

    # 决策边 vs 结果边：不是“多出边就当路由”
    assert {e.kind_hint for e in edges_from("cpic_s2")} == {EdgeKind.decision}
    assert [e.is_default_hint for e in edges_from("cpic_s2")] == [False, False, True]
    assert [e.condition_hint for e in edges_from("cpic_s2")] == [None, None, None]  # 裸词标签不是条件
    assert {(e.kind_hint, e.outcome_hint) for e in edges_from("cpic_s3")} == {
        (EdgeKind.outcome, "success"), (EdgeKind.outcome, "not_found"), (EdgeKind.outcome, "error")}
    # cpic_s4 的端口都是 "out"，靠标签识别结果
    assert [e.outcome_hint for e in edges_from("cpic_s4")] == ["success", "not_found", "error"]
    # “预估赔付 > 0” 含比较运算 -> 作为条件候选（真实条件由装配单映射到 State 字段）
    assert edges_from("cpic_s7")[0].condition_hint == "预估赔付 > 0"
    assert edges_from("cpic_s7")[1].is_default_hint
    assert [e.kind_hint for e in edges_from("cpic_s1")] == [EdgeKind.sequence]


# ---------------------------------------------------------------------------
# 边界容错
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    ("", OntologyStatus.unbound), (None, OntologyStatus.unbound), ("  ", OntologyStatus.unbound),
    ("自定义", OntologyStatus.custom), ("550e8400-e29b-41d4-a716-446655440001", OntologyStatus.bound),
])
def test_selected_object_classification(value, expected):
    assert classify_selected_object(value) is expected


def test_tolerates_missing_fields_and_string_endpoints():
    data = {
        "nodes": [
            {"id": "a", "label": "开始"},                      # 无 properties / 坐标
            {"id": "b", "properties": None, "x": 1, "y": 2},  # properties 为 null
            {"id": "c", "label": "c", "properties": {"step_key": "s_c", "自定义字段": [1, 2]}},
        ],
        "edges": [
            {"source": "a", "target": "b"},                    # 纯字符串端点、无 id
            {"id": "e2", "source": {"cell": "b"}, "target": "c"},
        ],
        "未知顶层字段": {"x": 1},
    }
    ir = import_workflow_json(data)
    assert [n.id for n in ir.nodes] == ["a", "b", "c"]
    assert ir.nodes[0].position is None and ir.nodes[1].position.x == 1
    assert ir.nodes[2].properties["自定义字段"] == [1, 2]
    assert ir.edges[0].id == "edge-0" and ir.edges[0].source_port is None
    assert ir.edges[1].source == "b" and ir.edges[1].target == "c"
    assert ir.extra == {"未知顶层字段": {"x": 1}}
    assert ir.entry_node_ids == ["a"]
    assert "position_missing" in codes(ir, "info") and "step_key_missing" in codes(ir, "warning")


def test_dangling_duplicate_cycle_unreachable_diagnostics():
    data = {
        "edges": [
            {"id": "e1", "source": "a", "target": "b"},
            {"id": "e2", "source": "b", "target": "a"},
            {"id": "e3", "source": "a", "target": "ghost"},
            {"id": "e1", "source": "c", "target": "c"},
        ],
        "nodes": [{"id": "a"}, {"id": "b"}, {"id": "a", "label": "dup"}, {"id": "c"}, "not-a-node"],
    }
    ir = import_workflow_json(data)  # 不崩，输出结构化诊断
    all_codes = codes(ir)
    assert {"node_id_duplicate", "edge_dangling", "edge_id_duplicate", "edge_self_loop", "node_invalid"} <= set(all_codes)
    assert len(ir.nodes) == 3 and len(ir.edges) == 3
    # 自环不计入入度 -> c 为入口；a<->b 成环且从入口不可达
    assert ir.entry_node_ids == ["c"]
    assert sorted(d.node_id for d in ir.diagnostics if d.code == "node_unreachable") == ["a", "b"]


def test_pure_cycle_has_no_entry():
    ir = import_workflow_json({"nodes": [{"id": "a"}, {"id": "b"}],
                               "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}]})
    assert ir.entry_node_ids == [] and "entry_missing" in codes(ir, "error")


def test_multiple_entries_and_unreachable():
    data = {"nodes": [{"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "d", "properties": {"kind": "start"}}],
            "edges": [{"source": "a", "target": "b"}]}
    ir = import_workflow_json(data)
    assert ir.entry_node_ids == ["d"] and not ir.entry_inferred
    assert sorted(d.node_id for d in ir.diagnostics if d.code == "node_unreachable") == ["a", "b", "c"]
    data["nodes"][3]["properties"] = {}
    ir = import_workflow_json(data)
    assert ir.entry_node_ids == ["a", "c", "d"] and "entry_multiple" in codes(ir, "warning")


@pytest.mark.parametrize("payload", [
    "not json at all {", "[1, 2, 3]", json.dumps({"edges": []}), json.dumps({"nodes": "oops"}),
])
def test_fatal_inputs_raise_structured_error(payload):
    with pytest.raises(WorkflowImportError) as exc:
        import_workflow_json(payload if payload.startswith(("{", "[")) else payload.encode())
    assert exc.value.diagnostics and exc.value.diagnostics[0].level == "error"


def test_import_from_text_bytes_and_dict_are_consistent():
    text = SAMPLE2.read_text(encoding="utf-8")
    a, b = import_workflow_json(text), import_workflow_json(text.encode("utf-8"))
    c, d = import_workflow_json(json.loads(text)), import_workflow_json(SAMPLE2)
    # 文件 / 文本 / bytes / API dict 四种入口：同一份 JSON 得到同一个规范化哈希
    assert a.source_hash == b.source_hash == c.source_hash == d.source_hash
    assert a.source_hash == canonical_source_hash(json.loads(text))
    assert [n.id for n in c.nodes] == [n.id for n in a.nodes]


def test_source_hash_ignores_formatting_but_not_content():
    data = json.loads(SAMPLE2.read_text(encoding="utf-8"))
    base = import_workflow_json(data).source_hash
    reformatted = json.dumps(dict(reversed(list(data.items()))), ensure_ascii=True, indent=4)
    assert import_workflow_json(reformatted).source_hash == base                    # 缩进 / 键顺序 / 转义
    assert import_workflow_json(("\ufeff" + json.dumps(data)).encode("utf-8")).source_hash == base  # BOM
    data["nodes"][0]["label"] += "!"
    assert import_workflow_json(data).source_hash != base


def test_importer_never_writes_upstream_file():
    before = CPIC_WORKFLOW.read_bytes()
    import_workflow_json(CPIC_WORKFLOW)
    assert CPIC_WORKFLOW.read_bytes() == before
