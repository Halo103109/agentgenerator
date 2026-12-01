"""离线纠错率审计：对比“导入初始 Spec 快照”与“发布版 spec.yaml”的节点 / 边结构变更比例。

不在主链路做运行期阻断，只作为评估上游抽取质量、触发人工止损的客观依据（docs/项目目标.md §4.2）。

口径：
- 节点 / 边按 Spec ID 对齐（导入时由上游 step_key / UUID 稳定推导，补丁不会改 ID）；
- 节点：新增 / 删除 / 语义修改（``execution_type`` 变更、节点配置 ``rule/api/agent/human`` 变更、名称变更、
  上游出处元数据变更）；**仅** ``source.x / source.y / source.color`` 变化记为“仅布局变化”，不计入变更率；
  ``needs_review`` 审核标记属于装配进度而非结构，不计入；规则 ``description`` 纯说明文字不计入；
  初始快照中缺失的配置被补齐（接口绑定 / 人工确认配置为空、规则无赋值 → 有赋值）记为 ``config_filled``
  单独统计——这是装配补全（缺口），不是上游原图错误，不计入变更率；人工确认未配置展示字段视同未配置；
- 边：新增 / 删除 / 语义修改（端点重连、``kind`` 变更、条件 / 兜底 / ``outcome`` 变更）；仅 ``label`` 变化不计入；
  上游只有自然语言标签、没有条件的决策边被补上条件记为 ``condition_filled``（同属缺口补全，不计入变更率），
  上游给了条件但被改写（如不可执行的“预估赔付 > 0”→ ``estimated_payout > 0``）才计入条件变更；
- 变更率分母 = 初始与发布两版 ID 并集大小（保证 0–100%）；综合结构变更率 = (节点变更 + 边变更) / (节点并集 + 边并集)；
- 人工抽查标注（可选）把每项变更归为 ``upstream_error`` / ``business_change`` / ``unreviewed``：
  净上游纠错率 = 剔除 ``business_change`` 后的变更 / 分母（未抽查按上游问题保守计入）；
  另给出“已确认上游错误率”（只计 ``upstream_error``）。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from agentgenerator.models.spec import AgentSpec, SpecEdge, SpecNode

__all__ = [
    "LAYOUT_KEYS",
    "REVIEW_LABELS",
    "Change",
    "AuditReport",
    "audit_specs",
    "load_spec_file",
    "load_annotations",
    "render_markdown",
    "changes_of",
]

LAYOUT_KEYS = ("x", "y", "color")
REVIEW_LABELS = ("upstream_error", "business_change", "unreviewed")
_CONFIG_KEYS = ("rule", "api", "agent", "human")
_EDGE_SEMANTIC = (("source", "endpoint"), ("target", "endpoint"), ("kind", "kind"), ("condition", "condition"),
                  ("is_default", "default"), ("outcome", "outcome"))


@dataclass
class Change:
    kind: str            # node / edge
    id: str
    change: str          # added / removed / modified / layout_only / filled（缺口补齐，不计入变更率）
    aspects: list[str] = field(default_factory=list)
    detail: str = ""
    review: str = "unreviewed"


@dataclass
class AuditReport:
    nodes: dict[str, Any]
    edges: dict[str, Any]
    overall: dict[str, Any]
    review: dict[str, Any]
    changes: list[Change]

    def to_dict(self) -> dict[str, Any]:
        return {"nodes": self.nodes, "edges": self.edges, "overall": self.overall, "review": self.review,
                "changes": [asdict(c) for c in self.changes]}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
def load_spec_file(path: str | Path) -> AgentSpec:
    """读取 spec.yaml / spec.json（生成包里带注释头的 spec.yaml 也可直接读）。"""
    text = Path(path).read_text(encoding="utf-8")
    data = json.loads(text) if str(path).endswith(".json") else yaml.safe_load(text)
    return AgentSpec.model_validate(data)


def load_annotations(path: str | Path) -> dict[str, dict[str, str]]:
    """抽查标注文件（YAML / JSON）::

        nodes: {n_cpic_s5: business_change}
        edges: {e_cpic_s2__cpic_s3: upstream_error}
    """
    text = Path(path).read_text(encoding="utf-8")
    data = (json.loads(text) if str(path).endswith(".json") else yaml.safe_load(text)) or {}
    out: dict[str, dict[str, str]] = {"nodes": {}, "edges": {}}
    for group in ("nodes", "edges"):
        for item_id, label in (data.get(group) or {}).items():
            if label not in REVIEW_LABELS:
                raise ValueError(f"标注 {group}.{item_id} 的取值必须是 {list(REVIEW_LABELS)}: {label!r}")
            out[group][str(item_id)] = label
    return out


# ---------------------------------------------------------------------------
def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json", exclude_none=True) if model is not None else None


def _config_view(key: str, config: Any) -> Any:
    data = _dump(config)
    if key == "rule" and data is not None:
        data.pop("description", None)           # 纯说明文字
        if not data.get("assignments"):
            data.pop("assignments", None)
        data = data or None                     # 无赋值的规则 = 未配置（仅分流）
    if key == "human" and data is not None and not data.get("show_fields"):
        data = None                             # 未配置展示字段的人工确认 = 导入草稿
    return data


def _node_aspects(old: SpecNode, new: SpecNode) -> tuple[list[str], bool, bool]:
    """(语义变更方面, 是否存在仅布局变化, 是否为配置补齐)。"""
    aspects: list[str] = []
    filled = False
    if old.execution_type != new.execution_type:
        aspects.append("execution_type")
    else:
        key = new.execution_type.value
        before, after = _config_view(key, getattr(old, key)), _config_view(key, getattr(new, key))
        if before is None and after is not None:
            filled = True
        elif before != after:
            aspects.append(f"config:{key}")
    if old.name != new.name:
        aspects.append("name")
    old_src, new_src = _dump(old.source) or {}, _dump(new.source) or {}
    layout = any(old_src.get(k) != new_src.get(k) for k in LAYOUT_KEYS)
    meta_keys = (set(old_src) | set(new_src)) - set(LAYOUT_KEYS)
    if any(old_src.get(k) != new_src.get(k) for k in meta_keys):
        aspects.append("source_meta")
    return aspects, layout, filled


def _edge_aspects(old: SpecEdge, new: SpecEdge) -> tuple[list[str], bool]:
    """(语义变更方面, 是否为条件补齐)。"""
    aspects: list[str] = []
    filled = False
    for attr, label in _EDGE_SEMANTIC:
        if getattr(old, attr) == getattr(new, attr) or label in aspects:
            continue
        if attr == "condition" and old.condition is None and old.kind == new.kind:
            filled = True
            continue
        aspects.append(label)
    return aspects, filled


def _diff(kind: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> tuple[list[Change], dict[str, Any]]:
    changes: list[Change] = []
    counters: dict[str, Any] = {"initial": len(old), "published": len(new), "added": 0, "removed": 0, "modified": 0}
    if kind == "node":
        counters.update({"execution_type_changed": 0, "config_changed": {k: 0 for k in _CONFIG_KEYS},
                         "name_changed": 0, "source_meta_changed": 0, "layout_only_changed_nodes": 0,
                         "config_filled_nodes": 0})
    else:
        counters.update({"endpoint_changed": 0, "kind_changed": 0, "condition_changed": 0, "default_changed": 0,
                         "outcome_changed": 0, "condition_filled_edges": 0})
    for item_id in [*old, *(k for k in new if k not in old)]:
        if item_id not in old:
            counters["added"] += 1
            changes.append(Change(kind, item_id, "added", detail=_describe(new[item_id])))
        elif item_id not in new:
            counters["removed"] += 1
            changes.append(Change(kind, item_id, "removed", detail=_describe(old[item_id])))
        elif kind == "node":
            aspects, layout, filled = _node_aspects(old[item_id], new[item_id])
            if filled:
                counters["config_filled_nodes"] += 1
            if aspects:
                counters["modified"] += 1
                for a in aspects:
                    if a.startswith("config:"):
                        counters["config_changed"][a.split(":", 1)[1]] += 1
                    else:
                        counters[f"{a}_changed"] += 1
                changes.append(Change(kind, item_id, "modified", aspects, _describe(new[item_id])))
            elif layout:
                counters["layout_only_changed_nodes"] += 1
                changes.append(Change(kind, item_id, "layout_only", ["layout"], _describe(new[item_id])))
            elif filled:
                changes.append(Change(kind, item_id, "filled", ["config"], _describe(new[item_id])))
        else:
            aspects, filled = _edge_aspects(old[item_id], new[item_id])
            if filled:
                counters["condition_filled_edges"] += 1
            if aspects:
                counters["modified"] += 1
                for a in aspects:
                    counters[f"{a}_changed"] += 1
                changes.append(Change(kind, item_id, "modified", aspects, _describe(new[item_id])))
            elif filled:
                changes.append(Change(kind, item_id, "filled", ["condition"], _describe(new[item_id])))
    counters["union"] = len(set(old) | set(new))
    counters["changed"] = counters["added"] + counters["removed"] + counters["modified"]
    counters["change_rate"] = _rate(counters["changed"], counters["union"])
    return changes, counters


def _describe(item: Any) -> str:
    if isinstance(item, SpecNode):
        return f"{item.name}（{item.execution_type.value}）"
    cond = f" if {item.condition}" if item.condition else (" [兜底]" if item.is_default else "")
    out = f" [{item.outcome}]" if item.outcome else ""
    return f"{item.source} → {item.target}（{item.kind.value}{cond}{out}）"


def audit_specs(initial: AgentSpec, published: AgentSpec,
                annotations: Mapping[str, Mapping[str, str]] | None = None) -> AuditReport:
    node_changes, nodes = _diff("node", {n.id: n for n in initial.graph.nodes}, {n.id: n for n in published.graph.nodes})
    edge_changes, edges = _diff("edge", {e.id: e for e in initial.graph.edges}, {e.id: e for e in published.graph.edges})
    annotations = annotations or {}
    counted = [c for c in [*node_changes, *edge_changes] if c.change not in ("layout_only", "filled")]
    for c in counted:
        c.review = (annotations.get(f"{c.kind}s") or {}).get(c.id, "unreviewed")
    denominator = nodes["union"] + edges["union"]
    total = nodes["changed"] + edges["changed"]
    by_label = {label: sum(1 for c in counted if c.review == label) for label in REVIEW_LABELS}
    unknown = sorted(f"{group}.{item_id}" for group, items in annotations.items() for item_id in items
                     if not any(c.id == item_id and f"{c.kind}s" == group for c in counted))
    overall = {"denominator": denominator, "changed": total,
               "structure_change_rate": _rate(total, denominator)}
    review = {
        "counts": by_label,
        "total_change_rate": overall["structure_change_rate"],
        "net_upstream_correction_rate": _rate(total - by_label["business_change"], denominator),
        "confirmed_upstream_error_rate": _rate(by_label["upstream_error"], denominator),
        "unmatched_annotations": unknown,
    }
    changes = [*node_changes, *edge_changes]
    return AuditReport(nodes=nodes, edges=edges, overall=overall, review=review, changes=changes)


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(report: AuditReport, *, title: str = "离线纠错率审计") -> str:
    n, e, o, r = report.nodes, report.edges, report.overall, report.review
    cfg = n["config_changed"]
    lines = [
        f"# {title}", "",
        "## 汇总指标", "",
        "| 维度 | 初始 | 发布 | 新增 | 删除 | 语义修改 | 变更率 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| 节点 | {n['initial']} | {n['published']} | {n['added']} | {n['removed']} | {n['modified']} | {_pct(n['change_rate'])} |",
        f"| 边 | {e['initial']} | {e['published']} | {e['added']} | {e['removed']} | {e['modified']} | {_pct(e['change_rate'])} |",
        f"| 综合（节点+边） | {n['initial'] + e['initial']} | {n['published'] + e['published']} | "
        f"{n['added'] + e['added']} | {n['removed'] + e['removed']} | {n['modified'] + e['modified']} | "
        f"{_pct(o['structure_change_rate'])} |",
        "",
        f"- 节点语义修改细分：execution_type {n['execution_type_changed']}；配置 "
        + "、".join(f"{k} {v}" for k, v in cfg.items())
        + f"；名称 {n['name_changed']}；出处元数据 {n['source_meta_changed']}",
        f"- 仅布局变化（x / y / color，已剔除）：{n['layout_only_changed_nodes']} 个节点",
        f"- 配置补齐（初始快照缺失 → 装配补全，属缺口而非上游错误，已剔除）：{n['config_filled_nodes']} 个节点",
        f"- 边语义修改细分：端点重连 {e['endpoint_changed']}；kind {e['kind_changed']}；条件 {e['condition_changed']}；"
        f"兜底 {e['default_changed']}；outcome {e['outcome_changed']}；条件补齐（已剔除）{e['condition_filled_edges']}",
        "",
        "## 人工抽查",
        "",
        f"- 标注分布：upstream_error {r['counts']['upstream_error']} / business_change {r['counts']['business_change']}"
        f" / unreviewed {r['counts']['unreviewed']}",
        f"- 总变更率：{_pct(r['total_change_rate'])}",
        f"- 剔除业务改版后的净上游纠错率：{_pct(r['net_upstream_correction_rate'])}（未抽查项保守计入）",
        f"- 已确认上游错误率：{_pct(r['confirmed_upstream_error_rate'])}",
    ]
    if r["unmatched_annotations"]:
        lines.append(f"- ⚠ 标注了但未发生变更的条目：{', '.join(r['unmatched_annotations'])}")
    lines += ["", "## 变更明细", "", "| 类型 | ID | 变更 | 方面 | 抽查 | 说明 |", "| --- | --- | --- | --- | --- | --- |"]
    for c in report.changes:
        detail = c.detail.replace("|", "\\|")
        review = "—" if c.change in ("layout_only", "filled") else c.review
        lines.append(f"| {c.kind} | `{c.id}` | {c.change} | {', '.join(c.aspects) or '—'} | {review} | {detail} |")
    if not report.changes:
        lines.append("| — | — | 无变更 | — | — | — |")
    return "\n".join(lines) + "\n"


def changes_of(report: AuditReport, *, kind: str | None = None, change: str | None = None) -> Iterable[Change]:
    return (c for c in report.changes if (kind is None or c.kind == kind) and (change is None or c.change == change))
