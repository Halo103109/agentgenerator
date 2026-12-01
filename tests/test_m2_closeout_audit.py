"""M2 收尾 ④：离线纠错率审计（agentgenerator/correction_audit.py + scripts/audit_correction_rate.py）。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentgenerator.correction_audit import audit_specs, load_annotations, load_spec_file, render_markdown
from agentgenerator.patching import PATCH_OPS_ADAPTER, apply_patch
from agentgenerator.samples import SAMPLES_DIR, build_sample_spec
from agentgenerator.spec_store import SpecStore

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "audit_correction_rate.py"


def _patch(spec, ops):
    return apply_patch(spec, PATCH_OPS_ADAPTER.validate_python(ops)).spec


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=120, cwd=REPO)


@pytest.fixture()
def assembled():
    return build_sample_spec("cpic")


def test_identical_specs_have_zero_change(assembled):
    report = audit_specs(assembled, assembled)
    assert report.overall == {"denominator": 26, "changed": 0, "structure_change_rate": 0.0}
    assert report.nodes["change_rate"] == 0.0 and report.edges["change_rate"] == 0.0 and report.changes == []
    assert "无变更" in render_markdown(report)


def test_layout_only_changes_are_excluded(assembled):
    nodes = []
    for i, n in enumerate(assembled.graph.nodes):
        src = n.source.model_copy(update={"x": (n.source.x or 0) + 100 * i, "y": 7.5, "color": "#ff0000"})
        nodes.append(n.model_copy(update={"source": src}))
    moved = assembled.model_copy(update={"graph": assembled.graph.model_copy(update={"nodes": nodes})})
    report = audit_specs(assembled, moved)
    assert report.overall["structure_change_rate"] == 0.0 and report.review["net_upstream_correction_rate"] == 0.0
    assert report.nodes["layout_only_changed_nodes"] == 9 and report.nodes["modified"] == 0
    assert {c.change for c in report.changes} == {"layout_only"}


def test_node_and_edge_changes_are_counted_precisely(assembled):
    published = _patch(assembled, [
        {"op": "update_node_config", "node_id": "n_cpic_s9", "name": "生成答复"},                    # 名称
        {"op": "update_node_config", "node_id": "n_cpic_s5", "rule": {"assignments": [               # 规则配置
            {"field": "in_coverage", "expr": "True"}]}},
        {"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 3.0}},             # 接口配置
        {"op": "set_node_execution_type", "node_id": "n_cpic_s8", "execution_type": "rule"},         # 执行类型
        {"op": "update_node_config", "node_id": "n_cpic_s7", "rule": {"description": "只改说明文字"}},  # 不计入
        {"op": "add_node", "node_id": "n_extra", "name": "新增节点", "execution_type": "rule"},        # 新增节点
        {"op": "add_edge", "source": "n_cpic_s9", "target": "n_extra"},                              # 新增边
        {"op": "update_edge", "edge_id": "e_cpic_s7__cpic_s8", "condition": "estimated_payout > 100"},  # 条件
        {"op": "update_edge", "edge_id": "e_cpic_s2__cpic_s3", "label": "仅改标签"},                    # 不计入
    ])
    published = _patch(published, [{"op": "delete_node", "node_id": "n_cpic_s3"}])                   # 删除节点（级联删边）
    report = audit_specs(assembled, published)
    n, e = report.nodes, report.edges
    assert (n["initial"], n["published"], n["added"], n["removed"], n["modified"]) == (9, 9, 1, 1, 4)
    assert n["execution_type_changed"] == 1 and n["name_changed"] == 1
    assert n["config_changed"] == {"rule": 1, "api": 1, "agent": 0, "human": 0}
    assert n["union"] == 10 and n["change_rate"] == 0.6
    removed_edges = sum(1 for x in assembled.graph.edges if "n_cpic_s3" in (x.source, x.target))
    assert (e["added"], e["removed"], e["modified"], e["condition_changed"]) == (1, removed_edges, 1, 1)
    assert e["union"] == 18 and e["change_rate"] == round((1 + removed_edges + 1) / 18, 4)
    total = 6 + 2 + removed_edges
    assert report.overall == {"denominator": 28, "changed": total, "structure_change_rate": round(total / 28, 4)}


def test_edge_endpoint_kind_default_changes(assembled):
    published = _patch(assembled, [
        {"op": "update_edge", "edge_id": "e_cpic_s2__cpic_s3", "target": "n_cpic_s9"},
        {"op": "update_edge", "edge_id": "e_cpic_s7__cpic_s8", "condition": None, "is_default": True},
    ])
    e = audit_specs(assembled, published).edges
    assert e["endpoint_changed"] == 1 and e["default_changed"] == 1 and e["condition_changed"] == 1 and e["modified"] == 2


def test_annotations_exclude_business_changes(assembled, tmp_path):
    published = _patch(assembled, [
        {"op": "update_node_config", "node_id": "n_cpic_s9", "name": "生成答复"},
        {"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 3.0}},
        {"op": "update_edge", "edge_id": "e_cpic_s7__cpic_s8", "condition": "estimated_payout > 100"},
        {"op": "update_edge", "edge_id": "e_cpic_s5__cpic_s6", "condition": "precheck_status != 'eligible'"},
    ])
    ann = tmp_path / "review.yaml"
    ann.write_text(yaml.safe_dump({"nodes": {"n_cpic_s9": "business_change", "n_cpic_s4": "upstream_error",
                                             "n_cpic_s1": "upstream_error"},
                                   "edges": {"e_cpic_s7__cpic_s8": "business_change"}}), encoding="utf-8")
    report = audit_specs(assembled, published, load_annotations(ann))
    r = report.review
    assert r["counts"] == {"upstream_error": 1, "business_change": 2, "unreviewed": 1}
    assert r["total_change_rate"] == round(4 / 26, 4)
    assert r["net_upstream_correction_rate"] == round(2 / 26, 4)          # 剔除 2 项业务改版（未抽查保守计入）
    assert r["confirmed_upstream_error_rate"] == round(1 / 26, 4)
    assert r["unmatched_annotations"] == ["nodes.n_cpic_s1"]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nodes": {"n_cpic_s9": "maybe"}}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_annotations(bad)


def test_cpic_upstream_import_vs_assembled_spec():
    """实测：上游 JSON 初始导入 vs 完整装配 Spec。补齐空配置 / 只有标签的条件属于缺口补全，不计入纠错率。"""
    report = audit_specs(build_sample_spec("cpic", assembled=False), build_sample_spec("cpic"))
    n, e = report.nodes, report.edges
    assert (n["initial"], n["published"], n["added"], n["removed"]) == (9, 9, 0, 0)
    assert n["config_filled_nodes"] == 6 and n["modified"] == 2 and n["config_changed"]["agent"] == 2
    assert (e["initial"], e["published"], e["condition_filled_edges"], e["modified"]) == (17, 17, 3, 1)
    # 唯一的条件纠错：上游给的“预估赔付 > 0”不可执行 → estimated_payout > 0
    (edge_fix,) = [c for c in report.changes if c.kind == "edge" and c.change == "modified"]
    assert edge_fix.id == "e_cpic_s7__cpic_s8" and edge_fix.aspects == ["condition"]
    assert report.overall["structure_change_rate"] == round(3 / 26, 4)


def test_load_spec_file_accepts_generated_yaml_and_json(compiled_cpic, tmp_path):
    from_yaml = load_spec_file(compiled_cpic.output_dir / "spec.yaml")
    path = tmp_path / "spec.json"
    path.write_text(from_yaml.to_json(), encoding="utf-8")
    assert load_spec_file(path).content_hash() == from_yaml.content_hash()


# =============================================================================
# CLI
# =============================================================================
def test_cli_sample_markdown_and_json():
    md = _cli("--sample", "cpic")
    assert md.returncode == 0, md.stderr
    assert "## 汇总指标" in md.stdout and "净上游纠错率" in md.stdout and "`e_cpic_s7__cpic_s8`" in md.stdout
    js = _cli("--sample", "cpic", "--format", "json")
    data = json.loads(js.stdout)
    assert data["overall"]["structure_change_rate"] == round(3 / 26, 4) and data["nodes"]["config_filled_nodes"] == 6


def test_cli_workflow_vs_published_spec(compiled_cpic):
    proc = _cli("--workflow", str(SAMPLES_DIR / "cpic_medical_claim_workflow.json"),
                "--published", str(compiled_cpic.output_dir / "spec.yaml"), "--format", "json")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["overall"]["changed"] == 3


def test_cli_initial_vs_published_and_spec_store(tmp_path, assembled):
    initial = tmp_path / "initial.yaml"
    initial.write_text(assembled.to_yaml(), encoding="utf-8")
    published = _patch(assembled, [{"op": "update_node_config", "node_id": "n_cpic_s9", "name": "生成答复"}])
    pub = tmp_path / "published.json"
    pub.write_text(published.to_json(), encoding="utf-8")
    out = json.loads(_cli("--initial", str(initial), "--published", str(pub), "--format", "json").stdout)
    assert out["nodes"]["name_changed"] == 1 and out["overall"]["changed"] == 1

    store = SpecStore(tmp_path / "specs")
    store.save(assembled, "v1")
    store.save(published, "v2")
    store.save(_patch(published, [{"op": "update_node_config", "node_id": "n_cpic_s4", "api": {"timeout_s": 3.0}}]), "v3")
    bot = assembled.bot.name
    latest = json.loads(_cli("--spec-store", str(tmp_path / "specs"), "--bot", bot, "--format", "json").stdout)
    assert latest["overall"]["changed"] == 2
    pinned = json.loads(_cli("--spec-store", str(tmp_path / "specs"), "--bot", bot, "--from-rev", "2",
                             "--to-rev", "3", "--format", "json").stdout)
    assert pinned["overall"]["changed"] == 1 and pinned["nodes"]["config_changed"]["api"] == 1
    assert _cli("--spec-store", str(tmp_path / "specs")).returncode != 0      # 缺 --bot
