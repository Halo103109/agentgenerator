"""AI 自动预填：“让人审稿，而不是填表”。

预填建议（:class:`PrefillProposal`）按“槽位”组织（如 ``nodes.n_cpic_s4.api.binding``），每条都携带
类型化补丁、置信度（high / medium / low）与出处。来源按可信度从高到低：

1. **历史装配单**（人工确认过的装配决策，high）；
2. **OpenAPI 文档**（上游属性“接口名称”精确匹配 operationId → high；参数按同名字段映射 → high，
   语义近似（如 ``name`` ↔ ``hospital_name``）→ medium；结果字段按资源路径命名 → medium）；
3. **上游流程图**（规范步骤名取 ins_name、人工确认展示上游产出字段等，medium / low）；
4. **受控大模型**（提示词初稿、分流条件、规则草稿等，最高 medium；引用未声明字段时 low）。

同一槽位多个来源结论一致时合并出处并取最高置信度；不一致时标记 ``conflict`` 并降级（标红待审）；
与人工已确认（``user_confirmed``）的值不同的建议同样标为冲突，绝不静默覆盖人的决定。
所有建议都在当前 Spec 上按槽位顺序试应用一遍，无效或无变化的建议直接丢弃。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from pydantic import ValidationError

from agentgenerator.compiler.runtime_lib.expr import ExprError, compile_expr
from agentgenerator.models.ir import EdgeKind, ExecutionType, WorkflowIR
from agentgenerator.models.spec import SYSTEM_FIELDS, AgentSpec, Capability, SpecNode, StateField, is_module_name
from agentgenerator.models.workbench import CONFIDENCE_RANK, FieldMeta, PrefillProposal
from agentgenerator.netpolicy import origin_of
from agentgenerator.openapi_client import OpenAPIDoc, Operation
from agentgenerator.patching.analysis import expr_fields
from agentgenerator.patching.engine import PatchError, apply_patch, ir_node_for, upstream_operation_id
from agentgenerator.patching.ops import (
    AgentPatch,
    ApiPatch,
    HumanPatch,
    RulePatch,
    SetEntry,
    SetNodeExecutionType,
    UpdateBotProfile,
    UpdateEdge,
    UpdateNodeConfig,
    UpsertCapability,
    UpsertStateField,
)

from .llm_json import invoke_json

__all__ = ["PrefillContext", "generate_prefill", "ordered", "slot_rank", "capability_base_url",
           "PROVENANCE_LABELS", "suggest_capability_id"]

PROVENANCE_LABELS = {
    "history_assembly": "历史装配单",
    "openapi": "OpenAPI 文档",
    "upstream": "上游流程图",
    "catalog": "字段目录",
    "naming": "命名规则",
    "llm": "大模型",
}
_PRECEDENCE = {"history_assembly": 0, "openapi": 1, "catalog": 2, "upstream": 3, "naming": 4, "llm": 5}
_SLOT_ORDER = ("bot", "entry", "capabilities", "execution_type", "name", "api.binding", "api.params",
               "api.result_field", "api.timeout_s", "rule", "agent", "human", "edges")
_SCHEMA_TYPES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "object": "dict",
                 "array": "list"}
_TYPE_WORDS = {"rule": "规则", "api": "接口", "agent": "Agent", "human": "人工"}


def slot_rank(slot: str) -> int:
    if slot == "bot":
        return 0
    if slot == "entry":
        return 1
    if slot.startswith("capabilities."):
        return 2
    if slot.startswith("edges."):
        return len(_SLOT_ORDER)
    tail = slot.split(".", 2)[2] if slot.count(".") >= 2 else slot
    for i, key in enumerate(_SLOT_ORDER):
        if tail == key:
            return i
    return len(_SLOT_ORDER) - 1


def ordered(proposals: list[PrefillProposal]) -> list[PrefillProposal]:
    return sorted(proposals, key=lambda p: (slot_rank(p.slot), p.slot))


def capability_base_url(doc: OpenAPIDoc, url: str | None) -> str:
    """能力服务地址：OpenAPI ``servers`` 里的绝对地址优先，否则取文档所在 origin。"""
    for server in doc.servers:
        if origin_of(server):
            return server.rstrip("/")
    origin = origin_of(url or "")
    if origin is None:
        return ""
    scheme, _, hostport = origin.partition("://")
    host, _, port = hostport.rpartition(":")
    default = {"http": "80", "https": "443"}[scheme]
    return f"{scheme}://{host}" + ("" if port == default else f":{port}")


def suggest_capability_id(doc: OpenAPIDoc, url: str | None, history: Mapping[str, Any] | None) -> str:
    """为新加载的 OpenAPI 文档挑一个能力 ID：历史装配单里同地址（或唯一）的能力 → 标题英文片段 → 主机名。"""
    caps = [c for c in (history or {}).get("capabilities") or [] if isinstance(c, Mapping) and c.get("id")]
    for cap in caps:
        if url and cap.get("openapi_url") == url:
            return str(cap["id"])
    for cap in caps:
        if url and origin_of(str(cap.get("openapi_url") or cap.get("base_url") or "")) == origin_of(url):
            return str(cap["id"])
    if len(caps) == 1:
        return str(caps[0]["id"])
    words = re.findall(r"[A-Za-z][A-Za-z0-9]*", doc.title or "")
    if words:
        slug = "_".join(w.lower() for w in words[:3])
        cand = slug if slug[0].isalpha() else f"api_{slug}"
        return cand if is_module_name(cand) else f"api_{cand}"[:60]
    host = re.sub(r"[^0-9a-z]+", "_", (origin_of(url or "") or "service").split("://")[-1].lower()).strip("_")
    cand = f"api_{host}"[:60]
    return cand if is_module_name(cand) else "api_service"


# ---------------------------------------------------------------------------
@dataclass
class PrefillContext:
    spec: AgentSpec
    ir: WorkflowIR | None = None
    docs: Mapping[str, OpenAPIDoc] = field(default_factory=dict)       # 能力 ID -> OpenAPI 文档
    doc_urls: Mapping[str, str] = field(default_factory=dict)          # 能力 ID -> 文档地址
    history: Mapping[str, Any] | None = None                           # 历史装配单
    field_meta: Mapping[str, FieldMeta] = field(default_factory=dict)
    llm: Any = None
    previous: list[PrefillProposal] = field(default_factory=list)      # 上一轮建议（保留忽略 / 已应用状态）


@dataclass
class _Cand:
    slot: str
    title: str
    summary: str
    ops: list[Any]
    confidence: str
    source: str
    reason: str
    value_key: str
    node_id: str | None = None
    edge_id: str | None = None


def _key(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _bigrams(text: str) -> set[str]:
    t = re.sub(r"\s+", "", text or "")
    return {t[i:i + 2] for i in range(len(t) - 1)} or ({t} if t else set())


def _similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / min(len(x), len(y)) if x and y else 0.0


def _min_conf(*levels: str) -> str:
    return min(levels, key=lambda c: CONFIDENCE_RANK[c])


class _Builder:
    def __init__(self, ctx: PrefillContext):
        self.ctx = ctx
        self.spec = ctx.spec
        self.cands: list[_Cand] = []
        history = ctx.history or {}
        self.catalog: dict[str, StateField] = {}
        for raw in history.get("state_fields") or []:
            try:
                f = StateField.model_validate(raw)
            except ValidationError:
                continue
            self.catalog[f.name] = f
        for f in self.spec.state_fields:
            self.catalog.setdefault(f.name, f)

    # ---- 工具 -----------------------------------------------------------
    def add(self, **kwargs: Any) -> None:
        self.cands.append(_Cand(**kwargs))

    def node_by_key(self, key: str) -> SpecNode | None:
        return next((n for n in self.spec.graph.nodes
                     if key in (n.source.step_key, n.source.node_id, n.id)), None)

    def field_ops(self, names: list[str], *, schema_types: Mapping[str, str] | None = None,
                  default_type: str = "any") -> tuple[list[Any], list[str]]:
        """为引用到但 Spec 尚未声明的字段生成 UpsertStateField；返回 (ops, 字段目录里也没有的新字段)。"""
        declared = {f.name for f in self.spec.state_fields}
        ops: list[Any] = []
        unknown: list[str] = []
        for name in dict.fromkeys(names):
            if not name or name in SYSTEM_FIELDS or name in declared:
                continue
            if name in self.catalog:
                ops.append(UpsertStateField(state_field=self.catalog[name]))
            else:
                ftype = (schema_types or {}).get(name, default_type)
                ops.append(UpsertStateField(state_field=StateField(
                    name=name, type=ftype, description="AI 预填新增字段（待确认类型与本体映射）")))  # type: ignore[arg-type]
                unknown.append(name)
        return ops, unknown

    def ensure_type(self, node: SpecNode, et: ExecutionType) -> list[Any]:
        return [] if node.execution_type is et else [SetNodeExecutionType(node_id=node.id, execution_type=et)]

    # ---- 1. 历史装配单 ----------------------------------------------------
    def from_history(self) -> None:
        history = self.ctx.history
        if not history:
            return
        src, why = "history_assembly", "来自历史装配单（此前人工确认过的装配决策）"
        bot = history.get("bot")
        if isinstance(bot, Mapping) and bot:
            try:
                patch = UpdateBotProfile(**{k: bot[k] for k in ("name", "display_name", "profile", "boundaries")
                                            if bot.get(k) is not None})
                self.add(slot="bot", title="Bot 人设与边界", summary=f"{bot.get('display_name') or bot.get('name')}"
                         f"（{len(bot.get('boundaries') or [])} 条边界）", ops=[patch], confidence="high", source=src,
                         reason=why, value_key=_key(bot))
            except (ValidationError, ValueError, TypeError):
                pass
        entry = history.get("entry")
        if entry:
            node = self.node_by_key(str(entry))
            if node is not None:
                self.add(slot="entry", title="流程入口", summary=f"入口：{node.name}", ops=[SetEntry(node_id=node.id)],
                         confidence="high", source=src, reason=why, value_key=node.id, node_id=node.id)

        raw_nodes = history.get("nodes")
        for key, over in (raw_nodes.items() if isinstance(raw_nodes, Mapping) else ()):
            node = self.node_by_key(str(key))
            if node is None or not isinstance(over, Mapping):
                continue
            try:
                et = ExecutionType(over.get("execution_type") or node.execution_type)
                if et is not node.execution_type:
                    self.add(slot=f"nodes.{node.id}.execution_type", title=f"「{node.name}」执行类型",
                             summary=f"{_TYPE_WORDS[node.execution_type.value]} → {_TYPE_WORDS[et.value]}",
                             ops=[SetNodeExecutionType(node_id=node.id, execution_type=et)], confidence="high",
                             source=src, reason=why, value_key=et.value, node_id=node.id)
                if over.get("name") and over["name"] != node.name:
                    self.add(slot=f"nodes.{node.id}.name", title=f"「{node.name}」规范步骤名", summary=str(over["name"]),
                             ops=[UpdateNodeConfig(node_id=node.id, name=str(over["name"]))], confidence="high",
                             source=src, reason=why, value_key=str(over["name"]), node_id=node.id)
                cfg = over.get(et.value)
                if not isinstance(cfg, Mapping):
                    continue
                self._history_config(node, et, dict(cfg), src, why)
            except (ValidationError, ValueError, TypeError, KeyError, AttributeError):
                continue

        raw_edges = history.get("edges")
        for key, over in (raw_edges.items() if isinstance(raw_edges, Mapping) else ()):
            if not isinstance(over, Mapping):
                continue
            for edge in self._edges_by_key(str(key)):
                try:
                    self._edge_cand(edge.id, over, src, "high", why)
                except (ValidationError, ValueError, TypeError, KeyError, AttributeError):
                    continue

    def _edges_by_key(self, key: str) -> list[Any]:
        if "->" in key:
            a, b = (x.strip() for x in key.split("->", 1))
            na, nb = self.node_by_key(a), self.node_by_key(b)
            if na is None or nb is None:
                return []
            return [e for e in self.spec.graph.edges if e.source == na.id and e.target == nb.id]
        return [e for e in self.spec.graph.edges if key in (e.id, e.source_edge_id)]

    def _edge_cand(self, edge_id: str, over: Mapping[str, Any], src: str, confidence: str, reason: str) -> None:
        edge = next(e for e in self.spec.graph.edges if e.id == edge_id)
        kwargs: dict[str, Any] = {}
        if over.get("kind"):
            kwargs["kind"] = over["kind"]
        if over.get("condition"):
            kwargs["condition"] = str(over["condition"])
        if "default" in over:
            kwargs["is_default"] = bool(over["default"])
        if over.get("outcome"):
            kwargs["outcome"] = over["outcome"]
        if not kwargs:
            return
        names = sorted(expr_fields(kwargs.get("condition")))
        fops, unknown = self.field_ops(names)
        src_name = self.spec.graph.node(edge.source).name
        dst_name = self.spec.graph.node(edge.target).name
        summary = (f"条件 {kwargs['condition']}" if kwargs.get("condition") else
                   "兜底边" if kwargs.get("is_default") else f"结果 {kwargs.get('outcome', '')}")
        self.add(slot=f"edges.{edge.id}", title=f"边「{src_name} → {dst_name}」", summary=summary,
                 ops=[*fops, UpdateEdge(edge_id=edge.id, **kwargs)],
                 confidence=_min_conf(confidence, "medium") if unknown else confidence, source=src,
                 reason=reason + (f"；引用了字段目录中没有的字段 {unknown}" if unknown else ""),
                 value_key=_key(kwargs), edge_id=edge.id, node_id=edge.source)

    def _history_config(self, node: SpecNode, et: ExecutionType, cfg: dict[str, Any], src: str, why: str) -> None:
        ensure = self.ensure_type(node, et)
        if et is ExecutionType.api:
            cap, op_id = cfg.get("capability"), cfg.get("operation_id")
            if cap and op_id:
                self.add(slot=f"nodes.{node.id}.api.binding", title=f"「{node.name}」接口绑定",
                         summary=f"{cap}.{op_id}", ops=[*ensure, UpdateNodeConfig(
                             node_id=node.id, api=ApiPatch(capability=cap, operation_id=op_id))],
                         confidence="high", source=src, reason=why, value_key=f"{cap}.{op_id}", node_id=node.id)
            pp, qp = dict(cfg.get("path_params") or {}), dict(cfg.get("query_params") or {})
            if pp or qp:
                names = sorted({n for e in [*pp.values(), *qp.values()] for n in expr_fields(e)})
                fops, _ = self.field_ops(names)
                self.add(slot=f"nodes.{node.id}.api.params", title=f"「{node.name}」参数映射",
                         summary="、".join(f"{p} ← {e}" for p, e in {**pp, **qp}.items()),
                         ops=[*fops, UpdateNodeConfig(node_id=node.id, api=ApiPatch(path_params=pp, query_params=qp))],
                         confidence="high", source=src, reason=why, value_key=_key({"path": pp, "query": qp}),
                         node_id=node.id)
            if cfg.get("result_field"):
                rf = str(cfg["result_field"])
                fops, _ = self.field_ops([rf], default_type="dict")
                self.add(slot=f"nodes.{node.id}.api.result_field", title=f"「{node.name}」结果字段",
                         summary=f"接口返回写入 {rf}", ops=[*fops, UpdateNodeConfig(node_id=node.id,
                                                                                api=ApiPatch(result_field=rf))],
                         confidence="high", source=src, reason=why, value_key=rf, node_id=node.id)
            if cfg.get("timeout_s"):
                t = float(cfg["timeout_s"])
                self.add(slot=f"nodes.{node.id}.api.timeout_s", title=f"「{node.name}」超时",
                         summary=f"{t:g} 秒", ops=[UpdateNodeConfig(node_id=node.id, api=ApiPatch(timeout_s=t))],
                         confidence="high", source=src, reason=why, value_key=str(t), node_id=node.id)
            return
        if et is ExecutionType.rule:
            assignments = cfg.get("assignments") or []
            names = [a.get("field", "") for a in assignments] + sorted(
                {n for a in assignments for n in expr_fields(a.get("expr"))})
            fops, _ = self.field_ops(names)
            patch = RulePatch(**{k: cfg[k] for k in ("assignments", "description") if k in cfg})
            self.add(slot=f"nodes.{node.id}.rule", title=f"「{node.name}」规则",
                     summary=(f"{len(assignments)} 条赋值规则" if assignments else "仅分流（无赋值）")
                     + (f"：{cfg.get('description')}" if cfg.get("description") else ""),
                     ops=[*ensure, *fops, UpdateNodeConfig(node_id=node.id, rule=patch)], confidence="high",
                     source=src, reason=why, value_key=_key(cfg), node_id=node.id)
        elif et is ExecutionType.agent:
            fops, _ = self.field_ops([*(cfg.get("reads") or []), *(cfg.get("writes") or [])])
            patch = AgentPatch(**{k: cfg[k] for k in ("instruction", "reads", "writes", "max_attempts") if k in cfg})
            self.add(slot=f"nodes.{node.id}.agent", title=f"「{node.name}」Agent 提示词与读写字段",
                     summary=f"提示词 {len(str(cfg.get('instruction', '')))} 字；写入 {cfg.get('writes') or []}",
                     ops=[*ensure, *fops, UpdateNodeConfig(node_id=node.id, agent=patch)], confidence="high",
                     source=src, reason=why, value_key=_key(cfg), node_id=node.id)
        elif et is ExecutionType.human:
            fops, _ = self.field_ops([*(cfg.get("show_fields") or []), cfg.get("decision_field") or ""])
            patch = HumanPatch(**{k: cfg[k] for k in ("title", "show_fields", "decision_field") if k in cfg})
            self.add(slot=f"nodes.{node.id}.human", title=f"「{node.name}」人工确认",
                     summary=f"展示 {len(cfg.get('show_fields') or [])} 个字段：{cfg.get('title', '')}",
                     ops=[*ensure, *fops, UpdateNodeConfig(node_id=node.id, human=patch)], confidence="high",
                     source=src, reason=why, value_key=_key(cfg), node_id=node.id)

    # ---- 2. OpenAPI ------------------------------------------------------
    def capabilities(self) -> None:
        """为已加载的 OpenAPI 文档生成能力绑定建议（历史装配单里的元数据优先）。"""
        hist_caps = {c.get("id"): c for c in (self.ctx.history or {}).get("capabilities") or []
                     if isinstance(c, Mapping)}
        for cap_id, doc in self.ctx.docs.items():
            hist = hist_caps.get(cap_id) or {}
            url = self.ctx.doc_urls.get(cap_id) or hist.get("openapi_url")
            base = capability_base_url(doc, self.ctx.doc_urls.get(cap_id)) or str(hist.get("base_url") or "")
            wanted = [o for o in hist.get("operation_ids") or [] if o in doc.operations] or None
            secret_ref = hist.get("secret_ref") or (f"{cap_id.upper()}_API_TOKEN" if doc.security_schemes else None)
            try:
                cap = doc.to_capability(cap_id, base_url=base, title=hist.get("title") or "", auth=hist.get("auth"),
                                        secret_ref=secret_ref, openapi_url=url, operation_ids=wanted)
            except (ValidationError, ValueError):
                continue
            existing = self.spec.capability(cap_id)
            note = ""
            if hist.get("base_url") and hist["base_url"].rstrip("/") != base.rstrip("/"):
                note = f"；历史装配单地址为 {hist['base_url']}，以当前 OpenAPI 文档所在地址 {base} 为准"
            sources = ["openapi"] + (["history_assembly"] if hist else [])
            self.add(slot=f"capabilities.{cap_id}", title=f"能力 {cap_id}（{cap.title or doc.title}）",
                     summary=f"{base} · {len(cap.operations)} 个操作 · 鉴权 {cap.auth}"
                     + (f"（凭证引用 {cap.secret_ref}）" if cap.secret_ref else ""),
                     ops=[UpsertCapability(capability=cap)], confidence="high", source="+".join(sources),
                     reason=("按 OpenAPI 文档解析接口契约" + ("，元数据取自历史装配单" if hist else "") + note
                             + ("（将替换现有同名能力）" if existing else "")),
                     value_key=_key(cap.model_dump(mode="json")))

    def _find_operation(self, op_id: str | None, node: SpecNode) -> tuple[str, Operation, str, str] | None:
        if op_id:
            for cap_id, doc in self.ctx.docs.items():
                if op_id in doc.operations:
                    return cap_id, doc.operations[op_id], "high", f"上游属性「接口名称」= {op_id}，与 OpenAPI operationId 精确匹配"
            for cap_id, doc in self.ctx.docs.items():
                for oid, op in doc.operations.items():
                    if oid.lower() == op_id.lower():
                        return cap_id, op, "medium", f"上游接口名称 {op_id} 与 operationId {oid} 仅大小写不同"
        best: tuple[float, str, Operation] | None = None
        for cap_id, doc in self.ctx.docs.items():
            for op in doc.operations.values():
                score = _similarity(node.name, op.summary or op.operation_id)
                if best is None or score > best[0]:
                    best = (score, cap_id, op)
        if best and best[0] >= 0.5 and node.execution_type is ExecutionType.api:
            return best[1], best[2], "low", f"节点名「{node.name}」与接口说明「{best[2].summary}」语义相近（相似度 {best[0]:.0%}）"
        return None

    def openapi_bindings(self) -> None:
        if not self.ctx.docs:
            return
        for node in self.spec.graph.nodes:
            op_id = upstream_operation_id(ir_node_for(self.ctx.ir, node))
            if node.execution_type is not ExecutionType.api and not op_id:
                continue
            found = self._find_operation(op_id, node)
            if found is None:
                continue
            cap_id, op, conf, why = found
            ensure = self.ensure_type(node, ExecutionType.api)
            self.add(slot=f"nodes.{node.id}.api.binding", title=f"「{node.name}」接口绑定",
                     summary=f"{cap_id}.{op.operation_id}（{op.method} {op.path}）",
                     ops=[*ensure, UpdateNodeConfig(node_id=node.id, api=ApiPatch(capability=cap_id,
                                                                                    operation_id=op.operation_id))],
                     confidence=conf, source="openapi", reason=why, value_key=f"{cap_id}.{op.operation_id}",
                     node_id=node.id)
            self._param_mapping(node, op)
            self._result_field(node, op)

    def _match_field(self, param: str) -> tuple[str, str, str] | None:
        """(字段名, 置信度, 依据)：同名 → high；``xxx_<param>`` / ``<param>_xxx`` 唯一近似 → medium。"""
        if param in self.catalog:
            return param, "high", "同名字段"
        norm = param.lower().replace("-", "_")
        near = [n for n in self.catalog if n.lower().endswith("_" + norm) or n.lower().startswith(norm + "_")]
        if len(near) == 1:
            return near[0], "medium", f"语义近似（{param} ↔ {near[0]}）"
        if len(near) > 1:
            return near[0], "low", f"多个候选字段 {near}，取第一个"
        return None

    def _param_mapping(self, node: SpecNode, op: Operation) -> None:
        pp: dict[str, str] = {}
        qp: dict[str, str] = {}
        confs: list[str] = []
        notes: list[str] = []
        schema_types: dict[str, str] = {}
        for p in op.parameters:
            if p.location not in ("path", "query"):
                continue
            match = self._match_field(p.name)
            if match is None:
                if not p.required:
                    continue
                match = (p.name, "low", "字段目录中没有对应字段，建议新增同名字段")
                schema_types[p.name] = _SCHEMA_TYPES.get(p.schema_type or "", "str")
            name, conf, why = match
            (pp if p.location == "path" else qp)[p.name] = name
            confs.append(conf)
            notes.append(f"{p.name} ← {name}（{why}）")
        if not pp and not qp:
            return
        fops, _ = self.field_ops(list({**pp, **qp}.values()), schema_types=schema_types)
        self.add(slot=f"nodes.{node.id}.api.params", title=f"「{node.name}」参数映射",
                 summary="、".join(f"{p} ← {e}" for p, e in {**pp, **qp}.items()),
                 ops=[*fops, UpdateNodeConfig(node_id=node.id, api=ApiPatch(path_params=pp, query_params=qp))],
                 confidence=_min_conf(*confs), source="openapi", reason="按 OpenAPI 参数表匹配字段：" + "；".join(notes),
                 value_key=_key({"path": pp, "query": qp}), node_id=node.id)

    @staticmethod
    def _resource_name(path: str) -> str:
        parts = [p for p in path.strip("/").split("/") if p and not p.startswith("{")]
        words = []
        for p in parts:
            w = re.sub(r"[^0-9a-zA-Z]+", "_", p).strip("_").lower()
            if w.endswith("ies"):
                w = w[:-3] + "y"
            elif w.endswith("s") and not w.endswith("ss"):
                w = w[:-1]
            if w:
                words.append(w)
        name = "_".join(words) or "api_result"
        return name if name[0].isalpha() else f"r_{name}"

    def _result_field(self, node: SpecNode, op: Operation) -> None:
        if node.api is not None and node.api.result_field:
            return
        name = self._resource_name(op.path)
        fops, _ = self.field_ops([name], default_type="dict")
        self.add(slot=f"nodes.{node.id}.api.result_field", title=f"「{node.name}」结果字段",
                 summary=f"接口返回写入 {name}", ops=[*fops, UpdateNodeConfig(node_id=node.id,
                                                                             api=ApiPatch(result_field=name))],
                 confidence="medium", source="naming", reason=f"按资源路径 {op.path} 命名结果字段",
                 value_key=name, node_id=node.id)

    # ---- 3. 上游流程图 -----------------------------------------------------
    def from_upstream(self) -> None:
        ir = self.ctx.ir
        if ir is not None and not (self.ctx.history or {}).get("bot"):
            current = self.spec.bot
            data = {"display_name": ir.name or current.display_name, "profile": ir.description or current.profile}
            if any(data[k] and data[k] != getattr(current, k) for k in data):
                self.add(slot="bot", title="Bot 人设", summary=data["display_name"] or "",
                         ops=[UpdateBotProfile(**{k: v for k, v in data.items() if v})], confidence="medium",
                         source="upstream", reason="取上游流程图的名称与描述", value_key=_key(data))
        for node in self.spec.graph.nodes:
            ir_node = ir_node_for(ir, node)
            if ir_node is not None and ir_node.label_truncated and node.name == ir_node.name:
                alt = (ir_node.ins_name or "").strip()
                if alt and alt != node.name and len(alt) < len(node.name):
                    self.add(slot=f"nodes.{node.id}.name", title=f"「{node.name}」规范步骤名", summary=alt,
                             ops=[UpdateNodeConfig(node_id=node.id, name=alt)], confidence="medium",
                             source="upstream", reason="label 疑似截断的条款原文，取上游 ins_name 作为规范步骤名",
                             value_key=alt, node_id=node.id)
            if node.execution_type is ExecutionType.human and node.human is not None and not node.human.show_fields:
                shown = [f for f in self._upstream_writes(node.id) if f != node.human.decision_field][:8]
                if shown:
                    fops, _ = self.field_ops(shown)
                    self.add(slot=f"nodes.{node.id}.human", title=f"「{node.name}」人工确认展示字段",
                             summary="、".join(shown),
                             ops=[*fops, UpdateNodeConfig(node_id=node.id, human=HumanPatch(show_fields=shown))],
                             confidence="low", source="upstream", reason="取上游节点产出的业务字段，需人工挑选",
                             value_key=_key({"show_fields": shown}), node_id=node.id)

    def _upstream_writes(self, node_id: str) -> list[str]:
        from agentgenerator.patching.analysis import node_io

        parents: dict[str, list[str]] = {}
        for e in self.spec.graph.edges:
            parents.setdefault(e.target, []).append(e.source)
        seen, stack, out = {node_id}, list(parents.get(node_id, [])), []
        while stack:
            nid = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            try:
                for name in node_io(self.spec.graph.node(nid))[1]:
                    if name not in out:
                        out.append(name)
            except KeyError:
                pass
            stack.extend(parents.get(nid, []))
        return out

    # ---- 4. 受控大模型 -----------------------------------------------------
    def from_llm(self) -> None:
        llm = self.ctx.llm
        if llm is None:
            return
        covered = {c.slot for c in self.cands}
        tasks: list[dict[str, Any]] = []
        names = {n.id: n.name for n in self.spec.graph.nodes}
        for node in self.spec.graph.nodes:
            ir_node = ir_node_for(self.ctx.ir, node)
            if node.execution_type is ExecutionType.agent and node.agent and node.needs_review \
                    and f"nodes.{node.id}.agent" not in covered:
                tasks.append({"slot": f"nodes.{node.id}.agent", "kind": "agent", "node": node.name,
                              "upstream": (ir_node.properties if ir_node else {}),
                              "value_format": {"instruction": "中文提示词", "reads": ["字段名"], "writes": ["字段名"]}})
            if node.execution_type is ExecutionType.rule and node.rule and not node.rule.assignments \
                    and node.rule.description and f"nodes.{node.id}.rule" not in covered:
                tasks.append({"slot": f"nodes.{node.id}.rule", "kind": "rule", "node": node.name,
                              "rule_description": node.rule.description,
                              "value_format": {"assignments": [{"field": "字段名", "expr": "安全表达式"}]}})
            if ir_node and ir_node.label_truncated and node.name == ir_node.name \
                    and f"nodes.{node.id}.name" not in covered:
                tasks.append({"slot": f"nodes.{node.id}.name", "kind": "name", "raw_label": node.source.raw_label,
                              "value_format": {"name": "不超过 12 字的规范步骤名"}})
            if node.execution_type is ExecutionType.api and node.api is None and self.ctx.docs \
                    and f"nodes.{node.id}.api.binding" not in covered:
                ops = [{"operation_id": o.operation_id, "summary": o.summary} for d in self.ctx.docs.values()
                       for o in d.operations.values()]
                tasks.append({"slot": f"nodes.{node.id}.api.binding", "kind": "binding", "node": node.name,
                              "operations": ops, "value_format": {"operation_id": "从 operations 中选择"}})
        declared = {f.name for f in self.spec.state_fields}
        for e in self.spec.graph.edges:
            if e.kind is not EdgeKind.decision or e.is_default or f"edges.{e.id}" in covered:
                continue
            if e.condition and expr_fields(e.condition) <= (declared | set(SYSTEM_FIELDS)):
                continue
            tasks.append({"slot": f"edges.{e.id}", "kind": "condition", "from": names.get(e.source),
                          "to": names.get(e.target), "label": e.label, "current": e.condition,
                          "value_format": {"condition": "安全表达式，如 intent == \"precheck\""}})
        if not tasks:
            return
        fields = [{"name": f.name, "type": f.type, "enum": f.enum, "description": f.description}
                  for f in self.catalog.values()]
        system = (
            "你是 agentgenerator 的“AI 预填助手”，为业务流程图里待补全的配置给出建议，供人审稿。\n"
            "只输出一个 JSON 对象：{\"suggestions\": [{\"slot\": <任务里的 slot 原样>, \"value\": <按 value_format 的结构>,"
            " \"reason\": <一句话依据>}]}。\n"
            "规则：不要编造接口；表达式只能使用字段名、字面量与 == != > >= < <= and or not in，字符串用双引号；"
            "尽量只用已有字段；拿不准的任务直接省略。"
        )
        payload = {"workflow": self.ctx.ir.name if self.ctx.ir else self.spec.bot.display_name,
                   "nodes": [{"id": n.id, "name": n.name, "type": n.execution_type.value} for n in self.spec.graph.nodes],
                   "fields": fields, "tasks": tasks}
        data = invoke_json(llm, system, payload, expect_key="suggestions")
        suggestions = (data or {}).get("suggestions") if isinstance(data, Mapping) else None
        if not isinstance(suggestions, list):
            return
        by_slot = {t["slot"]: t for t in tasks}
        for s in suggestions[:100]:
            if not isinstance(s, Mapping) or s.get("slot") not in by_slot:
                continue
            try:
                self._llm_cand(by_slot[s["slot"]], s.get("value"), str(s.get("reason") or "大模型建议"))
            except (ValidationError, ValueError, TypeError, KeyError, PatchError):
                continue  # 不合规的建议直接丢弃（服务端校验）

    def _llm_cand(self, task: Mapping[str, Any], value: Any, reason: str) -> None:
        slot, kind = task["slot"], task["kind"]
        if not isinstance(value, Mapping):
            return
        reason = f"大模型建议：{reason[:300]}"
        if kind == "condition":
            cond = str(value.get("condition") or "").strip()
            compile_expr(cond)
            names = sorted(expr_fields(cond))
            fops, unknown = self.field_ops(names)
            edge_id = slot.split(".", 1)[1]
            edge = next(e for e in self.spec.graph.edges if e.id == edge_id)
            self.add(slot=slot, title=f"边「{self.spec.graph.node(edge.source).name} → "
                     f"{self.spec.graph.node(edge.target).name}」分流条件", summary=cond,
                     ops=[*fops, UpdateEdge(edge_id=edge_id, condition=cond)],
                     confidence="low" if unknown else "medium", source="llm",
                     reason=reason + (f"（引用了未声明字段 {unknown}）" if unknown else ""),
                     value_key=_key({"condition": cond}), edge_id=edge_id, node_id=edge.source)
            return
        node_id = slot.split(".")[1]
        node = self.spec.graph.node(node_id)
        if kind == "agent":
            reads = [str(x) for x in value.get("reads") or []]
            writes = [str(x) for x in value.get("writes") or []] or ["reply"]
            instruction = str(value.get("instruction") or "").strip()
            if not instruction:
                return
            fops, unknown = self.field_ops([*reads, *writes])
            self.add(slot=slot, title=f"「{node.name}」Agent 提示词初稿", summary=instruction[:80],
                     ops=[*fops, UpdateNodeConfig(node_id=node_id, agent=AgentPatch(instruction=instruction,
                                                                                    reads=reads, writes=writes))],
                     confidence="low" if unknown else "medium", source="llm", reason=reason,
                     value_key=_key({"instruction": instruction, "reads": reads, "writes": writes}), node_id=node_id)
        elif kind == "rule":
            raw = value.get("assignments") or []
            assignments = [{"field": str(a["field"]), "expr": str(a["expr"])} for a in raw if isinstance(a, Mapping)]
            if not assignments:
                return
            for a in assignments:
                compile_expr(a["expr"])
            names = [a["field"] for a in assignments] + sorted({n for a in assignments for n in expr_fields(a["expr"])})
            fops, _ = self.field_ops(names)
            self.add(slot=slot, title=f"「{node.name}」规则草稿", summary=f"{len(assignments)} 条赋值规则",
                     ops=[*fops, UpdateNodeConfig(node_id=node_id, rule=RulePatch(assignments=assignments))],
                     confidence="low", source="llm", reason=reason + "（规则影响业务结论，请逐条核对）",
                     value_key=_key(assignments), node_id=node_id)
        elif kind == "name":
            name = str(value.get("name") or "").strip()[:40]
            if name:
                self.add(slot=slot, title=f"「{node.name}」规范步骤名", summary=name,
                         ops=[UpdateNodeConfig(node_id=node_id, name=name)], confidence="medium", source="llm",
                         reason=reason, value_key=name, node_id=node_id)
        elif kind == "binding":
            op_id = str(value.get("operation_id") or "")
            for cap_id, doc in self.ctx.docs.items():
                if op_id in doc.operations:
                    self.add(slot=slot, title=f"「{node.name}」接口绑定", summary=f"{cap_id}.{op_id}",
                             ops=[UpdateNodeConfig(node_id=node_id, api=ApiPatch(capability=cap_id, operation_id=op_id))],
                             confidence="medium", source="llm", reason=reason, value_key=f"{cap_id}.{op_id}",
                             node_id=node_id)
                    break


# ---------------------------------------------------------------------------
def _merge(cands: list[_Cand]) -> list[PrefillProposal]:
    groups: dict[str, list[_Cand]] = {}
    for c in cands:
        groups.setdefault(c.slot, []).append(c)
    out: list[PrefillProposal] = []
    for slot, group in groups.items():
        group.sort(key=lambda c: min(_PRECEDENCE.get(s, 9) for s in c.source.split("+")))
        best = group[0]
        agree = [c for c in group if c.value_key == best.value_key]
        disagree = [c for c in group if c.value_key != best.value_key]
        # 低把握的启发式与高把握结论不一致时不算冲突（只作为备选），避免弱信号把人确认过的历史决策标红
        weak = [c for c in disagree if c.confidence == "low" and best.confidence == "high"]
        disagree = [c for c in disagree if c not in weak]
        sources = list(dict.fromkeys(s for c in agree for s in c.source.split("+")))
        confidence = max((c.confidence for c in agree), key=lambda x: CONFIDENCE_RANK[x])
        if len(agree) > 1 and confidence == "medium" and len({c.source for c in agree}) > 1:
            confidence = "high"  # 两个独立来源结论一致
        reason = "；".join(dict.fromkeys(c.reason for c in agree))
        conflict = bool(disagree)
        if conflict:
            confidence = _min_conf(confidence, "medium")
            reason += "；与其他来源的建议不一致：" + "；".join(
                f"{PROVENANCE_LABELS.get(c.source.split('+')[0], c.source)} 建议 {c.summary}" for c in disagree)
        pid = "p_" + hashlib.sha256(f"{slot}|{best.value_key}".encode("utf-8")).hexdigest()[:10]
        out.append(PrefillProposal(
            proposal_id=pid, slot=slot, title=best.title, summary=best.summary, node_id=best.node_id,
            edge_id=best.edge_id, ops=[op.model_dump(mode="json", exclude_unset=True) | {"op": op.op}
                                       for op in best.ops],
            confidence=confidence, provenance=sources, reason=reason, conflict=conflict,  # type: ignore[arg-type]
            alternatives=[{"summary": c.summary, "provenance": c.source.split("+"), "confidence": c.confidence,
                           "ops": [op.model_dump(mode="json", exclude_unset=True) | {"op": op.op} for op in c.ops]}
                          for c in [*disagree, *weak]]))
    return out


def generate_prefill(ctx: PrefillContext) -> list[PrefillProposal]:
    """生成预填建议（不修改 Spec）。"""
    from agentgenerator.patching.engine import parse_ops

    b = _Builder(ctx)
    b.from_history()
    b.capabilities()
    b.openapi_bindings()
    b.from_upstream()
    b.from_llm()
    proposals = ordered(_merge(b.cands))

    # 按槽位顺序在当前 Spec 上累积试应用：丢弃无效 / 无变化的建议；与人工已确认的值不同 → 冲突
    previous = {p.proposal_id: p for p in ctx.previous}
    current = ctx.spec
    kept: list[PrefillProposal] = []
    for p in proposals:
        try:
            result = apply_patch(current, parse_ops(p.ops), ir=ctx.ir)
        except (PatchError, ValidationError):
            continue
        changed = [c for c in result.changed if not c.endswith(".needs_review")]
        if not changed:
            continue
        confirmed = [c for c in changed if (m := ctx.field_meta.get(c)) is not None and m.status == "user_confirmed"]
        if confirmed:
            p.conflict = True
            p.confidence = _min_conf(p.confidence, "medium")  # type: ignore[assignment]
            p.reason += f"；会覆盖人工已确认的值（{', '.join(confirmed[:3])}）"
        prev = previous.get(p.proposal_id)
        if prev is not None and prev.status == "dismissed":
            p.status = "dismissed"
        if p.status == "pending" and not p.conflict:
            current = result.spec
        kept.append(p)
    return kept
