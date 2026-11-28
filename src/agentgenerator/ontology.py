"""本体接入点（M1.5 预留，M2 接 rdflib / SHACL）。

上游暂未交付 OWL / TTL 本体文件，但原生 JSON 节点已带 ``classId`` / ``classLabel``，且这两个字段已经透传进
Spec 的 ``NodeSource``。M2 拿到本体文件后，只需实现 :class:`OntologyProvider`（例如基于 rdflib 加载、
用 SHACL 校验结构），即可在不改动导入器 / 编译器的前提下接入：

- 校验节点引用的本体类是否真实存在；
- 为 State 字段提供类型与 ``ontology_ref`` 语义锚点（按需投影，只取工作流实际读写的类与属性）。

在此之前，:class:`IRClassHintsProvider` 用上游 JSON 中的 classId / classLabel 充当最小替身。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Protocol, runtime_checkable

from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import WorkflowIR

__all__ = ["OntologyClass", "OntologyProperty", "OntologyProvider", "IRClassHintsProvider", "check_ontology_refs"]


@dataclass(frozen=True)
class OntologyProperty:
    id: str
    label: str = ""
    datatype: str = "any"   # 对应 Spec FieldType：str / int / float / bool / date / dict / list / any


@dataclass(frozen=True)
class OntologyClass:
    id: str
    label: str = ""
    properties: tuple[OntologyProperty, ...] = field(default_factory=tuple)


@runtime_checkable
class OntologyProvider(Protocol):
    """本体只读查询接口。实现方负责加载（rdflib）与结构校验（SHACL）；调用方只依赖这 3 个方法。"""

    def get_class(self, class_id: str) -> OntologyClass | None:
        """按 ID 查找本体类；不存在返回 None。"""
        ...

    def find_classes(self, label: str) -> list[OntologyClass]:
        """按标签（如“保单”）模糊查找候选类，供 AI 预填“待关联本体”的节点。"""
        ...

    def validate(self, ir: WorkflowIR) -> list[Diagnostic]:
        """结构校验（如 SHACL）：节点引用的类存在、流程有入口且连通等。"""
        ...


class IRClassHintsProvider:
    """最小替身：只认识上游 JSON 里出现过的 classId / classLabel（没有属性信息）。"""

    def __init__(self, classes: Iterable[OntologyClass]):
        self._classes = {c.id: c for c in classes}

    @classmethod
    def from_ir(cls, ir: WorkflowIR) -> "IRClassHintsProvider":
        seen: dict[str, OntologyClass] = {}
        for node in ir.nodes:
            class_id = node.ontology.class_id
            if class_id and class_id not in seen:
                seen[class_id] = OntologyClass(id=class_id, label=node.ontology.class_label or "")
        return cls(seen.values())

    def get_class(self, class_id: str) -> OntologyClass | None:
        return self._classes.get(class_id)

    def find_classes(self, label: str) -> list[OntologyClass]:
        needle = label.strip()
        return [c for c in self._classes.values() if needle and needle in c.label]

    def validate(self, ir: WorkflowIR) -> list[Diagnostic]:
        return check_ontology_refs(ir, self)


def check_ontology_refs(ir: WorkflowIR, provider: OntologyProvider) -> list[Diagnostic]:
    """节点声明了 classId 但本体中不存在时给出 warning（M2 由真实本体驱动）。"""
    return [
        Diagnostic(level="warning", code="ontology_class_unknown",
                   message=f"节点「{n.name}」引用的本体类 {n.ontology.class_id} 在本体中不存在", node_id=n.id)
        for n in ir.nodes
        if n.ontology.class_id and provider.get_class(n.ontology.class_id) is None
    ]
