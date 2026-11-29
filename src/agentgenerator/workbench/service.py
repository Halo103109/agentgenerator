"""M2 装配工作台服务层：会话、补丁（乐观锁）、缺口、AI 预填、建造对话、真实试调、开发待办、托管凭证、编译。

API 层只做 HTTP 映射；所有业务规则都在这里，便于直接单元测试。可预期的错误统一抛 :class:`ServiceError`。

并发：每个会话一把进程内锁串行化“读-改-写”，数据库层再用 ``WHERE revision = ?`` 做乐观锁兜底。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import threading
from collections import OrderedDict
from typing import Any, Callable, Collection, Iterable, Mapping

from pydantic import ValidationError

from agentgenerator.builder import (
    PROVENANCE_LABELS,
    PrefillContext,
    generate_prefill,
    ordered,
    plan_chat,
    suggest_capability_id,
    summarize_gaps,
)
from agentgenerator.compiler.runtime_lib.expr import ExprError, evaluate
from agentgenerator.compiler.runtime_lib.http import call_operation, classify_status
from agentgenerator.compiler.runtime_lib.redact import redact, redact_text
from agentgenerator.gaps import compute_gaps, verification_state
from agentgenerator.importer import WorkflowImportError, import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec_with_diagnostics
from agentgenerator.models.ir import ExecutionType, WorkflowIR
from agentgenerator.models.spec import AgentSpec, is_module_name, validate_spec
from agentgenerator.models.workbench import (
    ChatMessage,
    CompiledInfo,
    DevTicket,
    FieldMeta,
    Gap,
    GapReport,
    OpenAPISource,
    VerificationRecord,
    WorkbenchSession,
    utcnow,
)
from agentgenerator.netpolicy import OutboundPolicyError, check_url_allowed, host_of, normalize_origins
from agentgenerator.openapi_client import OpenAPIDoc, parse_openapi
from agentgenerator.patching import (
    PatchError,
    PatchResult,
    SetNodeExecutionType,
    api_hashes,
    apply_patch,
    ir_node_for,
    node_io,
    parse_ops,
    preview_type_change,
    prune_state_fields,
    upstream_operation_id,
)
from agentgenerator.patching.analysis import flatten_spec
from agentgenerator.persistence import (
    RevisionConflictError,
    SecretVault,
    SecretVaultError,
    SessionRepo,
    TicketRepo,
    VerificationRepo,
    WorkflowRepo,
    WorkspaceDB,
    is_secret_ref,
    new_id,
)
from agentgenerator.samples import SAMPLES, load_sample_history, load_sample_workflow
from agentgenerator.spec_store import SpecStore, diff_specs

__all__ = ["WorkbenchService", "ServiceError"]

MAX_BODY_PREVIEW = 4000
MAX_OPENAPI_BYTES = 2 * 1024 * 1024
MAX_DOCS_CACHE = 128
_OUTCOME_NOTES = {
    "success": "试调通过：接口按预期返回",
    "not_found": "接口返回“查无此单”（404）：绑定可用，但测试数据未命中，请换一个存在的测试参数",
    "auth_error": "鉴权失败（401/403）：请在“安全凭证”中录入正确的凭证",
    "client_error": "请求被接口拒绝（4xx）：检查参数映射与测试参数",
    "error": "接口报错或不可达：检查服务地址、网络与接口状态",
}


class ServiceError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, default=str))
        self.status, self.detail = status, detail


def _parse_ops_or_422(raw: Any) -> list[Any]:
    if not isinstance(raw, list):
        raise ServiceError(422, "ops 必须是补丁操作数组")
    try:
        return parse_ops(raw)
    except ValidationError as exc:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()[:5]]
        raise ServiceError(422, {"message": "补丁格式不合法", "errors": errors}) from None
    except PatchError as exc:
        raise ServiceError(422, str(exc)) from None


class WorkbenchService:
    def __init__(
        self,
        *,
        db: WorkspaceDB,
        vault: SecretVault,
        runtime: Any,
        store: SpecStore,
        trusted_hosts: Collection[str],
        allow_write_methods: bool = False,
        http_client: Any = None,
        openapi_docs: Mapping[str, OpenAPIDoc] | None = None,
        builder_llm: Any = None,
        builder_llm_factory: Callable[[], Any] | None = None,
        settings_secret_origins: Mapping[str, Collection[str]] | None = None,
        correction_threshold: float = 0.35,
        default_openapi_url: str = "http://127.0.0.1:8900/openapi.json",
    ):
        self.db = db
        self.vault = vault
        self.runtime = runtime
        self.store = store
        self.trusted_hosts = frozenset(trusted_hosts)
        self.allow_write = allow_write_methods
        self.http_client = http_client
        self.preloaded_docs = dict(openapi_docs or {})
        self._builder_llm = builder_llm
        self._builder_llm_factory = builder_llm_factory
        self.settings_secret_origins = dict(settings_secret_origins or {})
        self.correction_threshold = correction_threshold
        self.default_openapi_url = default_openapi_url
        self.workflows = WorkflowRepo(db)
        self.sessions = SessionRepo(db)
        self.tickets = TicketRepo(db)
        self.verifications = VerificationRepo(db)
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()
        self._llm_lock = threading.Lock()
        self._docs_lock = threading.Lock()
        self._docs_cache: OrderedDict[tuple[str, str], OpenAPIDoc] = OrderedDict()

    # ------------------------------------------------------------------ 基础
    @property
    def builder_llm(self) -> Any:
        if self._builder_llm is None and self._builder_llm_factory is not None:
            with self._llm_lock:
                if self._builder_llm is None:
                    try:
                        self._builder_llm = self._builder_llm_factory()
                    except Exception:  # noqa: BLE001 - 大模型不可用时只用确定性规则
                        self._builder_llm_factory = None
        return self._builder_llm

    def _lock(self, session_id: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(session_id, threading.RLock())

    def _session(self, session_id: str) -> WorkbenchSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise ServiceError(404, f"会话不存在：{session_id}")
        return session

    def _ir(self, session: WorkbenchSession) -> WorkflowIR | None:
        source_hash = session.spec.source_snapshot.source_hash or ""
        if source_hash:
            snap = self.workflows.get_by_hash(source_hash)
            if snap is not None:
                return snap
        return self.workflows.get(session.workflow_id)

    def _docs(self, session: WorkbenchSession) -> dict[str, OpenAPIDoc]:
        docs = {k: v for k, v in self.preloaded_docs.items()}
        for cap_id, src in session.openapi.items():
            digest = hashlib.sha256(json.dumps(src.raw, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
            key = (cap_id, digest)
            with self._docs_lock:
                cached = self._docs_cache.get(key)
                if cached is not None:
                    self._docs_cache.move_to_end(key)
            if cached is None:
                try:
                    cached = parse_openapi(src.raw)
                except Exception:  # noqa: BLE001
                    continue
                with self._docs_lock:
                    self._docs_cache[key] = cached
                    self._docs_cache.move_to_end(key)
                    while len(self._docs_cache) > MAX_DOCS_CACHE:
                        self._docs_cache.popitem(last=False)
            docs[cap_id] = cached
        return docs

    def configured_secrets(self) -> set[str]:
        snap, _ = self.runtime.secrets_snapshot()
        return {k for k, v in snap.items() if v}

    def _report(self, session: WorkbenchSession, ir: WorkflowIR | None = None,
                verifications: list[VerificationRecord] | None = None,
                tickets: list[DevTicket] | None = None) -> GapReport:
        return compute_gaps(
            session.spec, ir=ir if ir is not None else self._ir(session),
            verifications=verifications if verifications is not None else self.verifications.list(session.session_id),
            tickets=tickets if tickets is not None else self.tickets.list(session.session_id),
            field_meta=session.field_meta, openapi_docs=self._docs(session),
            configured_secrets=self.configured_secrets(), allowed_hosts=self.trusted_hosts,
            allow_write_methods=self.allow_write, correction_threshold=self.correction_threshold)

    def _check_revision(self, session: WorkbenchSession, base_revision: int | None) -> None:
        if base_revision is not None and base_revision != session.revision:
            raise ServiceError(409, {"message": f"图纸已被更新：你基于 v{base_revision} 修改，当前为 v{session.revision}，"
                                                "请刷新后再提交", "current_revision": session.revision})

    # ------------------------------------------------------------------ 工作流
    def import_workflow(self, payload: Any) -> tuple[str, WorkflowIR]:
        ir = import_workflow_json(payload if isinstance(payload, (dict, bytes, str)) else {"_invalid": payload})
        key = ir.workflow_id or ir.source_hash[:16]
        self.workflows.save(key, ir)
        return key, ir

    # ------------------------------------------------------------------ 会话
    def _initial_meta(self, spec: AgentSpec, ir: WorkflowIR | None) -> dict[str, FieldMeta]:
        meta: dict[str, FieldMeta] = {}
        for node in spec.graph.nodes:
            ir_node = ir_node_for(ir, node)
            if ir_node is not None:
                meta[f"nodes.{node.id}.execution_type"] = FieldMeta(
                    provenance="upstream", confidence=ir_node.execution.confidence, status="imported",
                    detail=f"导入时初判：{ir_node.execution.reason}")
                meta[f"nodes.{node.id}.name"] = FieldMeta(
                    provenance="upstream", confidence="low" if ir_node.label_truncated else "high", status="imported",
                    detail="上游 properties.name / label" + ("（疑似截断的条款原文）" if ir_node.label_truncated else ""))
            if node.agent is not None:
                meta[f"nodes.{node.id}.agent.instruction"] = FieldMeta(
                    provenance="auto_default", confidence="low", status="auto_draft", detail="按节点名与上游说明自动生成的草稿")
        for edge in spec.graph.edges:
            if edge.condition:
                meta[f"edges.{edge.id}.condition"] = FieldMeta(provenance="upstream", confidence="medium",
                                                               status="imported", detail=f"取自上游边标签「{edge.label}」")
        return meta

    def create_session(self, *, workflow_id: str | None = None, workflow: Any = None, sample: str | None = None,
                       title: str | None = None, history_assembly: Mapping[str, Any] | None = None,
                       openapi_url: str | None = None) -> dict[str, Any]:
        history = dict(history_assembly) if history_assembly else None
        try:
            if sample is not None:
                if sample not in SAMPLES:
                    raise ServiceError(422, f"未知样例：{sample}（可选 {sorted(SAMPLES)}）")
                key, ir = self.import_workflow(load_sample_workflow(sample))
                history = history or load_sample_history(sample)
                title = title or SAMPLES[sample].title
                openapi_url = openapi_url or self.default_openapi_url
            elif workflow is not None:
                key, ir = self.import_workflow(workflow)
            elif workflow_id:
                ir = self.workflows.get(workflow_id)  # type: ignore[assignment]
                if ir is None:
                    raise ServiceError(404, f"未导入的工作流：{workflow_id}")
                key = workflow_id
            else:
                raise ServiceError(422, "需要 workflow_id、workflow（原生 JSON）或 sample 之一")
        except WorkflowImportError as exc:
            raise ServiceError(422, {"message": str(exc),
                                     "diagnostics": [d.model_dump() for d in exc.diagnostics]}) from None
        spec, _ = ir_to_spec_with_diagnostics(ir, {}, allow_write_methods=self.allow_write,
                                              allowed_hosts=self.trusted_hosts)
        session = WorkbenchSession(
            session_id=new_id("s"), workflow_id=key, title=(title or ir.name or key)[:200], sample=sample,
            spec=spec, revision=1, baseline_spec=spec, field_meta=self._initial_meta(spec, ir),
            history_assembly=history, openapi_url=openapi_url or self.default_openapi_url)
        report = self._report(session, ir, [], [])
        welcome = (f"已载入「{ir.name or key}」（{len(ir.nodes)} 个节点、{len(ir.edges)} 条边）。\n"
                   + (f"当前还有 {report.blocking} 个阻断项待处理；" if report.blocking else "当前无阻断缺口，可直接编译发布；")
                   + ("这份流程带历史装配单，点顶部“一键 AI 预填”可快速补齐高把握配置。"
                      if history else "你可以点顶部进度条按步骤推进，或直接在这里让我帮你改图纸。"))
        session.messages.append(ChatMessage(id=new_id("m"), role="assistant", content=welcome, revision=1,
                                            intent="welcome"))
        self.sessions.create(session)
        return self.view(session, report)

    def list_sessions(self) -> list[dict[str, Any]]:
        return self.sessions.list()

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self.view(self._session(session_id))

    def delete_session(self, session_id: str) -> None:
        with self._lock(session_id):
            if not self.sessions.delete(session_id):
                raise ServiceError(404, f"会话不存在：{session_id}")
        with self._guard:
            self._locks.pop(session_id, None)

    # ------------------------------------------------------------------ 视图
    def view(self, session: WorkbenchSession, report: GapReport | None = None) -> dict[str, Any]:
        ir = self._ir(session)
        verifs = self.verifications.list(session.session_id)
        tickets = self.tickets.list(session.session_id)
        report = report or self._report(session, ir, verifs, tickets)
        vstate = verification_state(session.spec, verifs)
        spec = session.spec

        node_gaps: dict[str, dict[str, int]] = {}
        edge_gaps: dict[str, dict[str, int]] = {}
        for g in report.gaps:
            target = edge_gaps.setdefault(g.edge_id, {"blocking": 0, "warning": 0}) if g.edge_id else (
                node_gaps.setdefault(g.node_id, {"blocking": 0, "warning": 0}) if g.node_id else None)
            if target is not None:
                target[g.severity] += 1
        canvas_nodes = []
        upstream: dict[str, Any] = {}
        for n in spec.graph.nodes:
            reads, writes = node_io(n)
            v = vstate.get(n.id)
            pos = session.layout_overrides.get(n.id)
            canvas_nodes.append({
                "id": n.id, "name": n.name, "execution_type": n.execution_type.value,
                "x": pos["x"] if pos and "x" in pos else n.source.x,
                "y": pos["y"] if pos and "y" in pos else n.source.y,
                "color": n.source.color, "step_key": n.source.step_key,
                "business_type": n.source.business_type, "class_id": n.source.class_id,
                "class_label": n.source.class_label, "kind": n.source.kind, "role": n.source.role,
                "needs_review": n.needs_review, "is_entry": n.id == spec.graph.entry,
                "gaps": node_gaps.get(n.id, {"blocking": 0, "warning": 0}),
                "verification": v["status"] if v else None, "reads": reads, "writes": writes,
            })
            ir_node = ir_node_for(ir, n)
            if ir_node is not None:
                upstream[n.id] = {
                    "node_uuid": ir_node.id, "raw_label": ir_node.raw_label, "ins_name": ir_node.ins_name,
                    "label_truncated": ir_node.label_truncated, "business_type": ir_node.business_type,
                    "structural_role": ir_node.structural_role.model_dump(),
                    "ontology": ir_node.ontology.model_dump(mode="json"), "accepted": ir_node.accepted,
                    "suggestion": ir_node.execution.model_dump(mode="json"), "review_reasons": ir_node.review_reasons,
                    "properties": ir_node.custom_properties(), "operation_hint": upstream_operation_id(ir_node),
                }
        canvas_edges = [{
            "id": e.id, "source": e.source, "target": e.target, "kind": e.kind.value, "label": e.label,
            "condition": e.condition, "is_default": e.is_default, "outcome": e.outcome,
            "gaps": edge_gaps.get(e.id, {"blocking": 0, "warning": 0}),
        } for e in spec.graph.edges]

        docs = self._docs(session)
        capabilities = []
        for cap_id, doc in docs.items():
            src = session.openapi.get(cap_id)
            if src is None and spec.capability(cap_id) is None:
                continue
            capabilities.append({
                "capability_id": cap_id, "title": doc.title, "url": src.url if src else None,
                "loaded_at": src.loaded_at if src else None,
                "operations": [{"operation_id": o.operation_id, "method": o.method, "path": o.path,
                                "summary": o.summary,
                                "parameters": [{"name": p.name, "in": p.location, "required": p.required,
                                                "type": p.schema_type, "description": p.description}
                                               for p in o.parameters if p.location in ("path", "query")],
                                "responses": {k: v.get("description", "") for k, v in o.responses.items()}}
                               for o in doc.operations.values()]})
        sample = SAMPLES.get(session.sample or "")
        return {
            "session": {"session_id": session.session_id, "workflow_id": session.workflow_id, "title": session.title,
                        "sample": session.sample, "revision": session.revision, "created_at": session.created_at,
                        "updated_at": session.updated_at, "openapi_url": session.openapi_url,
                        "compiled": session.compiled.model_dump() if session.compiled else None,
                        "has_history": session.history_assembly is not None,
                        "has_custom_layout": bool(session.layout_overrides)},
            "spec": spec.to_dict(),
            "canvas": {"nodes": canvas_nodes, "edges": canvas_edges, "entry": spec.graph.entry},
            "upstream": upstream,
            "workflow": {"name": ir.name if ir else None, "description": ir.description if ir else None,
                         "source_hash": ir.source_hash if ir else None,
                         "diagnostics": [d.model_dump() for d in ir.diagnostics] if ir else []},
            "gaps": [g.model_dump() for g in report.gaps],
            "gap_summary": {"total": len(report.gaps), "blocking": report.blocking, "warning": report.warning,
                            "business": report.business, "dev": report.dev},
            "correction": report.correction.model_dump(),
            "field_meta": {k: v.model_dump() for k, v in session.field_meta.items()},
            "verifications": {nid: {"status": s["status"], "current": s["current"],
                                    "record": s["record"].model_dump() if s["record"] else None}
                              for nid, s in vstate.items()},
            "tickets": [t.model_dump() for t in tickets],
            "messages": [m.model_dump() for m in session.messages[-200:]],
            "prefill": [p.model_dump() for p in session.prefill],
            "secrets": self.list_secrets(session_id=None, session=session),
            "capabilities": capabilities,
            "test_hints": dict(sample.test_params) if sample else {},
            "sample_info": sample.to_dict() if sample else None,
            "provenance_labels": PROVENANCE_LABELS,
        }

    # ------------------------------------------------------------------ 提交（补丁落盘）
    def _commit(self, session: WorkbenchSession, new_spec: AgentSpec, *, base_revision: int,
                meta_updates: Mapping[str, FieldMeta], reviewed_nodes: Iterable[str] = ()) -> list[str]:
        """写入新版本：更新逐字段出处、令受影响接口的旧试调失效、刷新待办。返回被失效的节点。"""
        before, after = api_hashes(session.spec), api_hashes(new_spec)
        invalidated = sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))
        revision = session.revision + 1
        meta = dict(session.field_meta)
        meta.update({k: v.model_copy(update={"revision": revision}) for k, v in meta_updates.items()})
        for node_id in reviewed_nodes:
            prefix = f"nodes.{node_id}."
            for key, m in list(meta.items()):
                if key.startswith(prefix):
                    meta[key] = m.model_copy(update={"status": "user_confirmed", "revision": revision})
            meta.setdefault(f"nodes.{node_id}.execution_type", FieldMeta(
                provenance="user", confidence="high", status="user_confirmed", detail="人工审核确认", revision=revision))
        flat = flatten_spec(new_spec)
        session.field_meta = {k: v for k, v in meta.items() if k in flat}
        live_node_ids = {n.id for n in new_spec.graph.nodes}
        if session.layout_overrides:
            session.layout_overrides = {k: v for k, v in session.layout_overrides.items() if k in live_node_ids}
        session.spec = new_spec
        session.revision = revision
        with self.db.transaction():
            try:
                self.sessions.save(session, expected_revision=base_revision, expected_row_version=session.row_version)
            except RevisionConflictError as exc:
                raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
            if invalidated:
                self.verifications.invalidate(session.session_id, invalidated,
                                              f"接口契约 / 参数映射在 v{revision} 发生变更，旧试调结果自动失效")
            self._refresh_tickets(session)
        return invalidated

    @staticmethod
    def _meta_for(result: PatchResult, *, provenance: str, confidence: str | None, status: str,
                  detail: str = "") -> dict[str, FieldMeta]:
        out: dict[str, FieldMeta] = {}
        for path in result.changed:
            if path.endswith(".needs_review"):
                continue
            if any(path.startswith(prefix) for prefix in result.auto_drafted):
                out[path] = FieldMeta(provenance="auto_default", confidence="low", status="auto_draft",
                                      detail="切换节点类型时按上游线索自动生成的默认配置，需审核")
            else:
                out[path] = FieldMeta(provenance=provenance, confidence=confidence, status=status,  # type: ignore[arg-type]
                                      detail=detail)
        return out

    _SOURCES = {
        "user": ("user", "high", "user_confirmed", "在审稿面板中人工修改"),
        "chat": ("chat", "high", "user_confirmed", "通过建造对话修改"),
        "chat_ai": ("llm+user", "high", "user_confirmed", "采纳建造助手（大模型）提议的修改"),
    }

    def patch(self, session_id: str, *, base_revision: int | None, ops: Any, dry_run: bool = False,
              source: str = "user") -> dict[str, Any]:
        parsed = _parse_ops_or_422(ops)
        if not parsed:
            raise ServiceError(422, "补丁为空")
        provenance, confidence, status, detail = self._SOURCES.get(source, self._SOURCES["user"])
        with self._lock(session_id):
            session = self._session(session_id)
            self._check_revision(session, base_revision)
            ir = self._ir(session)
            try:
                result = apply_patch(session.spec, parsed, ir=ir)
            except PatchError as exc:
                raise ServiceError(422, {"message": str(exc), "op_index": exc.index}) from None
            if dry_run:
                return self._dry_run_view(session, result, parsed, ir)
            invalidated = self._commit(session, result.spec, base_revision=session.revision,
                                       meta_updates=self._meta_for(result, provenance=provenance, confidence=confidence,
                                                                   status=status, detail=detail),
                                       reviewed_nodes=result.reviewed_nodes)
            return {"revision": session.revision, "labels": result.labels, "changed": result.changed,
                    "invalidated_nodes": invalidated, "session": self.view(session)}

    def _dry_run_view(self, session: WorkbenchSession, result: PatchResult, ops: list[Any],
                      ir: WorkflowIR | None) -> dict[str, Any]:
        before, after = api_hashes(session.spec), api_hashes(result.spec)
        trial = session.model_copy(update={"spec": result.spec})
        report = self._report(trial, ir)
        previews = [preview_type_change(session.spec, op.node_id, op.execution_type, ir=ir).to_dict()
                    for op in ops if isinstance(op, SetNodeExecutionType)]
        old_text = session.spec.to_yaml().splitlines(keepends=True)
        new_text = result.spec.to_yaml().splitlines(keepends=True)
        return {
            "dry_run": True, "base_revision": session.revision, "labels": result.labels, "changed": result.changed,
            "diff": "".join(difflib.unified_diff(old_text, new_text, f"v{session.revision}", "预览")),
            "previews": previews,
            "invalidates": sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n)),
            "gaps_after": {"blocking": report.blocking, "warning": report.warning,
                           "gaps": [g.model_dump() for g in report.gaps]},
        }

    def save_layout(self, session_id: str, *, positions: Mapping[str, Mapping[str, Any]] | None = None,
                    reset: bool = False, include_session: bool = True) -> dict[str, Any]:
        """保存或重置画布拖拽坐标（独立于 Spec revision，不触发待重编译，不影响纠错率与试调）。"""
        with self._lock(session_id):
            session = self._session(session_id)
            if reset:
                session.layout_overrides = {}
            elif positions:
                valid_ids = {n.id for n in session.spec.graph.nodes}
                updated = dict(session.layout_overrides)
                for nid, pt in positions.items():
                    if nid not in valid_ids or not isinstance(pt, Mapping):
                        continue
                    try:
                        x, y = float(pt["x"]), float(pt["y"])
                    except (KeyError, TypeError, ValueError):
                        raise ServiceError(422, f"节点 {nid} 坐标不合法") from None
                    if x != x or y != y or x in (float("inf"), float("-inf")) or y in (float("inf"), float("-inf")):
                        raise ServiceError(422, f"节点 {nid} 坐标必须为有限数值")
                    updated[nid] = {"x": round(x, 2), "y": round(y, 2)}
                session.layout_overrides = updated
            try:
                self.sessions.save(session, expected_revision=session.revision, expected_row_version=session.row_version)
            except RevisionConflictError as exc:
                raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
            out: dict[str, Any] = {"has_custom_layout": bool(session.layout_overrides),
                                   "positions": dict(session.layout_overrides)}
            if include_session or reset:
                out["session"] = self.view(session)
            return out

    def type_preview(self, session_id: str, node_id: str, to: str) -> dict[str, Any]:
        session = self._session(session_id)
        try:
            et = ExecutionType(to)
            return preview_type_change(session.spec, node_id, et, ir=self._ir(session)).to_dict()
        except ValueError:
            raise ServiceError(422, f"未知节点类型：{to}（rule / api / agent / human）") from None
        except KeyError:
            raise ServiceError(404, f"节点不存在：{node_id}") from None

    # ------------------------------------------------------------------ AI 预填
    def _load_openapi(self, session: WorkbenchSession, url: str, capability_id: str | None) -> str:
        if capability_id is not None and not is_module_name(capability_id):
            raise ServiceError(422, f"capability_id 必须是合法的模块标识符：{capability_id!r}")
        try:
            raw_doc = self._fetch_openapi_raw(url)
            doc = parse_openapi(raw_doc)
        except OutboundPolicyError as exc:
            raise ServiceError(422, f"OpenAPI 地址不被允许：{exc}") from None
        except ServiceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ServiceError(502, f"读取 OpenAPI 失败：{type(exc).__name__}: {redact_text(str(exc))[:200]}") from None
        cap_id = capability_id or suggest_capability_id(doc, url, session.history_assembly)
        session.openapi[cap_id] = OpenAPISource(capability_id=cap_id, url=url, raw=raw_doc)
        session.openapi_url = url
        return cap_id

    def _fetch_openapi_raw(self, url: str) -> dict[str, Any]:
        """与 load_openapi 相同的出站策略（只允许白名单主机的 http(s)、不跟随重定向），但保留原始 JSON 以便持久化。"""
        if host_of(url) is None:
            raise OutboundPolicyError(f"只允许从 http(s) 地址读取 OpenAPI 文档，拒绝本地路径 / 其他协议: {url!r}")
        check_url_allowed(url, self.trusted_hosts)
        http = self.http_client
        own = http is None
        if own:
            import httpx
            http = httpx.Client(timeout=10.0)
        try:
            response = http.get(url, follow_redirects=False)
            response.raise_for_status()
            content_length = response.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > MAX_OPENAPI_BYTES:
                raise ServiceError(422, f"OpenAPI 文档超过大小上限（{MAX_OPENAPI_BYTES // 1024 // 1024} MiB）")
            if len(response.content) > MAX_OPENAPI_BYTES:
                raise ServiceError(422, f"OpenAPI 文档超过大小上限（{MAX_OPENAPI_BYTES // 1024 // 1024} MiB）")
            data = response.json()
        finally:
            if own:
                http.close()
        if not isinstance(data, dict):
            raise ValueError("OpenAPI 文档必须是 JSON 对象")
        return data

    def prefill(self, session_id: str, *, openapi_url: str | None = None, capability_id: str | None = None,
                use_llm: bool = True, apply_high_confidence: bool = False,
                base_revision: int | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            self._check_revision(session, base_revision)
            loaded = None
            if openapi_url:
                loaded = self._load_openapi(session, openapi_url.strip(), capability_id)
            docs = self._docs(session)
            proposals = generate_prefill(PrefillContext(
                spec=session.spec, ir=self._ir(session), docs=docs,
                doc_urls={k: v.url for k, v in session.openapi.items()}, history=session.history_assembly,
                field_meta=session.field_meta, llm=self.builder_llm if use_llm else None, previous=session.prefill))
            session.prefill = proposals
            applied: list[str] = []
            failed: list[dict[str, str]] = []
            with self.db.transaction():
                if apply_high_confidence:
                    ids = [p.proposal_id for p in proposals if p.status == "pending" and p.confidence == "high"
                           and not p.conflict]
                    applied, failed = self._apply_proposals(session, ids, [])
                else:
                    try:
                        self.sessions.save(session, expected_revision=session.revision,
                                           expected_row_version=session.row_version)
                    except RevisionConflictError as exc:
                        raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
            return {"loaded_capability": loaded, "proposals": [p.model_dump() for p in session.prefill],
                    "groups": self._groups(session.prefill), "applied": applied, "failed": failed,
                    "llm_used": any("llm" in p.provenance for p in session.prefill),
                    "llm_available": bool(use_llm and self.builder_llm is not None), "session": self.view(session)}

    @staticmethod
    def _groups(proposals: list[Any]) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {"high": [], "medium": [], "low": [], "conflict": []}
        for p in proposals:
            if p.status != "pending":
                continue
            groups["conflict" if p.conflict else p.confidence].append(p.proposal_id)
        return groups

    def apply_prefill(self, session_id: str, *, base_revision: int | None, proposal_ids: list[str] | None = None,
                      dismiss_ids: list[str] | None = None, min_confidence: str | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            self._check_revision(session, base_revision)
            ids = list(proposal_ids or [])
            if min_confidence == "high":
                ids += [p.proposal_id for p in session.prefill
                        if p.status == "pending" and p.confidence == "high" and not p.conflict]
            known = {p.proposal_id for p in session.prefill}
            unknown = sorted(set(ids) - known)
            if unknown:
                raise ServiceError(404, f"预填建议不存在（可能已过期，请重新预填）：{unknown}")
            applied, failed = self._apply_proposals(session, ids, dismiss_ids or [])
            return {"applied": applied, "failed": failed, "revision": session.revision,
                    "groups": self._groups(session.prefill), "session": self.view(session)}

    def _apply_proposals(self, session: WorkbenchSession, ids: list[str],
                         dismiss: list[str]) -> tuple[list[str], list[dict[str, str]]]:
        wanted = set(ids)
        ir = self._ir(session)
        spec = session.spec
        meta: dict[str, FieldMeta] = {}
        applied: list[str] = []
        failed: list[dict[str, str]] = []
        reviewed: list[str] = []
        for p in ordered([p for p in session.prefill if p.proposal_id in wanted and p.status == "pending"]):
            try:
                result = apply_patch(spec, parse_ops(p.ops), ir=ir)
            except (PatchError, ValidationError) as exc:
                failed.append({"proposal_id": p.proposal_id, "error": str(exc)})
                continue
            provenance = "+".join(p.provenance) or "ai"
            meta.update(self._meta_for(result, provenance=provenance, confidence=p.confidence, status="ai_prefilled",
                                       detail=f"AI 预填（{'、'.join(PROVENANCE_LABELS.get(x, x) for x in p.provenance)}）：{p.reason}"[:500]))
            reviewed += result.reviewed_nodes
            spec = result.spec
            p.status = "applied"
            applied.append(p.proposal_id)
        for p in session.prefill:
            if p.proposal_id in set(dismiss) and p.status == "pending":
                p.status = "dismissed"
        if applied:
            self._commit(session, spec, base_revision=session.revision, meta_updates=meta, reviewed_nodes=reviewed)
        else:
            try:
                self.sessions.save(session, expected_revision=session.revision,
                                   expected_row_version=session.row_version)
            except RevisionConflictError as exc:
                raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
        return applied, failed

    # ------------------------------------------------------------------ 建造对话
    def chat(self, session_id: str, message: str, *, base_revision: int | None = None, node_id: str | None = None,
             mode: str = "apply") -> dict[str, Any]:
        message = (message or "").strip()
        if not message:
            raise ServiceError(422, "消息不能为空")
        if len(message) > 8000:
            raise ServiceError(422, "消息过长（最多 8000 字）")
        with self._lock(session_id):
            session = self._session(session_id)
            self._check_revision(session, base_revision)
            report = self._report(session)
            plan = plan_chat(message, session.spec, report, focus=node_id, llm=self.builder_llm)
            user_msg = ChatMessage(id=new_id("m"), role="user", content=plan.redacted_message or message,
                                   revision=session.revision)
            reply = ChatMessage(id=new_id("m"), role="assistant", content=plan.reply, intent=plan.intent)
            with self.db.transaction():
                if plan.ops:
                    try:
                        result = apply_patch(session.spec, plan.ops, ir=self._ir(session))
                    except PatchError as exc:
                        reply.content = f"这次修改没通过校验：{exc.reason}"
                        result = None
                    if result is not None and mode == "preview":
                        reply.proposed_ops = [o.model_dump(mode="json", exclude_unset=True) | {"op": o.op} for o in plan.ops]
                        reply.proposed_labels = result.labels
                        reply.content += "\n（预览模式：尚未应用，点“应用”后生效）"
                    elif result is not None:
                        self._commit(session, result.spec, base_revision=session.revision,
                                     meta_updates=self._meta_for(result, provenance="chat", confidence="high",
                                                                 status="user_confirmed", detail=f"建造对话：{message[:120]}"),
                                     reviewed_nodes=result.reviewed_nodes)
                        reply.patch_labels = result.labels
                if plan.proposed_ops:
                    reply.proposed_ops = [o.model_dump(mode="json", exclude_unset=True) | {"op": o.op}
                                          for o in plan.proposed_ops]
                    from agentgenerator.patching import op_label
                    reply.proposed_labels = [op_label(session.spec, o) for o in plan.proposed_ops]
                if plan.create_tickets:
                    created = self._tickets_for_dev_gaps(session, plan.ticket_node_id)
                    reply.ticket_ids = [t.ticket_id for t, _ in created]
                    if created:
                        lines = [f"已为开发生成 {sum(1 for _, new in created if new)} 个待办（附节点上下文、期望输入输出与样例）："]
                        lines += [f"· {t.ticket_id} {t.title}" + ("" if new else "（已存在）") for t, new in created]
                        reply.content = "\n".join(lines) + "\n开发补全并试调通过后，对应待办会自动标为已验证解决。"
                    else:
                        scope = "这个节点" if plan.ticket_node_id else "当前图纸"
                        reply.content = f"{scope}没有需要开发处理的技术缺口，不用建待办 👍"
                if plan.run_prefill:
                    proposals = generate_prefill(PrefillContext(
                        spec=session.spec, ir=self._ir(session), docs=self._docs(session),
                        doc_urls={k: v.url for k, v in session.openapi.items()}, history=session.history_assembly,
                        field_meta=session.field_meta, llm=self.builder_llm, previous=session.prefill))
                    session.prefill = proposals
                    g = self._groups(proposals)
                    reply.content = (f"已生成 {sum(len(v) for v in g.values())} 条预填建议：高把握 {len(g['high'])} 条、"
                                     f"中把握 {len(g['medium'])} 条、低把握 {len(g['low'])} 条、冲突 {len(g['conflict'])} 条。"
                                     "高把握项可在右侧“一键确认高把握项”，标红的请逐条审核。"
                                     + ("" if session.openapi else "\n（还没有加载 OpenAPI 文档：在顶部填写地址再预填，可自动绑定接口。）"))
                reply.revision = session.revision
                session.messages.extend([user_msg, reply])
                try:
                    self.sessions.save(session, expected_revision=session.revision,
                                       expected_row_version=session.row_version)
                except RevisionConflictError as exc:
                    raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
            return {"reply": reply.model_dump(), "applied": reply.patch_labels, "proposed_ops": reply.proposed_ops,
                    "session": self.view(session)}

    # ------------------------------------------------------------------ 真实试调
    def test_call(self, session_id: str, node_id: str, *, params: Mapping[str, Any] | None = None,
                  inputs: Mapping[str, Any] | None = None,
                  mock_response: Mapping[str, Any] | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            try:
                node = session.spec.graph.node(node_id)
            except KeyError:
                raise ServiceError(404, f"节点不存在：{node_id}") from None
            if node.execution_type is not ExecutionType.api or node.api is None:
                raise ServiceError(422, f"「{node.name}」不是已绑定接口的接口节点，无法试调")
            api = node.api
            cap = session.spec.capability(api.capability)
            op = cap.operation(api.operation_id) if cap else None
            if cap is None or op is None:
                raise ServiceError(422, f"接口未绑定：{api.capability}.{api.operation_id} 不存在（先导入 OpenAPI / AI 预填）")
            if op.method.upper() not in ("GET", "HEAD") and not self.allow_write:
                raise ServiceError(422, f"当前阶段只允许试调只读接口（GET / HEAD），{op.operation_id} 为 {op.method}")
            if not op.path.startswith("/") or "://" in op.path or not op.path.isprintable():
                raise ServiceError(422, f"接口路径不合法（必须以 / 开头且不含协议）：{op.path!r}")
            pp, qp = self._test_params(op, api, params, inputs)
            base_url = (self.runtime.endpoints or {}).get(cap.id) or cap.base_url
            is_mock = mock_response is not None
            if not is_mock:
                try:
                    check_url_allowed(base_url, self.trusted_hosts)
                except OutboundPolicyError as exc:
                    raise ServiceError(422, f"接口地址不允许访问：{exc}") from None
            headers: dict[str, str] = {}
            origins: frozenset[str] | None = None
            secrets_snap, origins_snap = self.runtime.secrets_snapshot()
            secret_literals = tuple(secrets_snap.values())
            if cap.auth == "bearer" and cap.secret_ref:
                token = secrets_snap.get(cap.secret_ref)
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    origins = frozenset(origins_snap.get(cap.secret_ref, frozenset()))
            contract, mapping = api_hashes(session.spec)[node.id]
            if is_mock:
                if not isinstance(mock_response, Mapping):
                    raise ServiceError(422, "mock_response 必须是对象，如 {\"status_code\": 200, \"body\": {...}}")
                raw_code = mock_response.get("status_code", 200)
                if isinstance(raw_code, bool) or not isinstance(raw_code, int) or not (100 <= raw_code <= 599):
                    raise ServiceError(422, f"mock_response.status_code 必须是 100–599 的整数：{raw_code!r}")
                status_code = raw_code
                outcome, body, elapsed, error = classify_status(status_code), mock_response.get("body"), 0.0, None
                status = "mock_verified" if outcome == "success" else "failed"
            else:
                result = call_operation(self.runtime.http_client, method=op.method, base_url=base_url, path=op.path,
                                        path_params=pp, query_params=qp, headers=headers, timeout=api.timeout_s,
                                        allowed_hosts=self.trusted_hosts, allow_write=self.allow_write,
                                        credential_origins=origins)
                status_code, outcome, body, elapsed, error = (result.status_code, result.outcome, result.body,
                                                              result.elapsed_ms, result.error)
                status = "verified" if outcome == "success" else "failed"
            note = _OUTCOME_NOTES.get(outcome, "")
            if error and status_code is None:
                note = f"请求未发出或失败：{redact_text(str(error), secrets=secret_literals)[:300]}"
            if is_mock:
                note = ("模拟验证通过（未真实调用，发布前仍需真实试调）" if status == "mock_verified" else note)
            record = VerificationRecord(
                verification_id=new_id("v"), session_id=session_id, node_id=node.id, capability_id=cap.id,
                operation_id=op.operation_id, contract_hash=contract or "", mapping_hash=mapping, status=status,  # type: ignore[arg-type]
                outcome=outcome, status_code=status_code, elapsed_ms=elapsed,
                request_summary=redact({"method": op.method.upper(), "base_url": base_url, "path": op.path,
                                        "path_params": pp, "query_params": qp, "auth": bool(headers),
                                        "headers": {"Authorization": "Bearer ***"} if headers else {},
                                        "mode": "mock" if is_mock else "live"}, secrets=secret_literals),
                response_summary=self._response_summary(status_code, outcome, body, elapsed, error, api.result_field,
                                                        secrets=secret_literals),
                note=note)
            self.verifications.add(record)
            self._refresh_tickets(session)
            return {"verification": record.model_dump(), "session": self.view(session)}

    @staticmethod
    def _test_params(op: Any, api: Any, params: Mapping[str, Any] | None,
                     inputs: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
        allowed = set(op.path_params) | set(op.query_params)
        if params is not None:
            unknown = sorted(set(params) - allowed)
            if unknown:
                raise ServiceError(422, f"接口 {op.operation_id} 没有这些参数：{unknown}（可用：{sorted(allowed)}）")
            values = {k: v for k, v in params.items() if v not in (None, "")}
        elif inputs is not None:
            values = {}
            for name, expr in {**api.path_params, **api.query_params}.items():
                try:
                    values[name] = evaluate(expr, dict(inputs))
                except ExprError as exc:
                    raise ServiceError(422, f"参数 {name} 的映射 `{expr}` 求值失败：{exc}") from None
        elif not allowed:
            values = {}
        else:
            raise ServiceError(422, "请提供测试参数 params（按接口参数名）或 inputs（按 State 字段名）")
        pp = {k: values[k] for k in op.path_params if values.get(k) not in (None, "")}
        missing = [k for k in op.path_params if k not in pp]
        if missing:
            raise ServiceError(422, f"缺少必填路径参数：{missing}")
        qp = {k: values[k] for k in op.query_params if values.get(k) not in (None, "")}
        return pp, qp

    @staticmethod
    def _response_summary(status_code: int | None, outcome: str, body: Any, elapsed: float, error: Any,
                          result_field: str | None, *, secrets: Iterable[str] = ()) -> dict[str, Any]:
        safe = redact(body, secrets=secrets)
        text = json.dumps(safe, ensure_ascii=False, default=str)
        summary: dict[str, Any] = {"status_code": status_code, "outcome": outcome, "elapsed_ms": elapsed,
                                   "result_field": result_field}
        if len(text) <= MAX_BODY_PREVIEW:
            summary["body"] = safe
        else:
            summary["body_preview"] = text[:MAX_BODY_PREVIEW] + "…（已截断）"
        if error:
            summary["error"] = redact_text(str(error), secrets=secrets)[:500]
        return summary

    # ------------------------------------------------------------------ 开发待办
    def _ticket_context(self, session: WorkbenchSession, gap: Gap | None, node_id: str | None) -> dict[str, Any]:
        spec = session.spec
        ctx: dict[str, Any] = {"spec_revision": session.revision, "openapi_url": session.openapi_url}
        if gap is not None:
            ctx["gap"] = {"gap_id": gap.gap_id, "code": gap.code, "title": gap.title, "message": gap.message,
                          "severity": gap.severity, "suggested_action": gap.suggested_action}
        node = None
        if node_id:
            try:
                node = spec.graph.node(node_id)
            except KeyError:
                node = None
        if node is None:
            return ctx
        ir_node = ir_node_for(self._ir(session), node)
        reads, writes = node_io(node)
        ctx["node"] = {"id": node.id, "name": node.name, "execution_type": node.execution_type.value,
                       "step_key": node.source.step_key, "upstream_label": node.source.raw_label,
                       "business_type": node.source.business_type, "class_label": node.source.class_label,
                       "upstream_properties": ir_node.custom_properties() if ir_node else {}}
        outs = [{"to": spec.graph.node(e.target).name, "kind": e.kind.value, "outcome": e.outcome,
                 "condition": e.condition} for e in spec.graph.out_edges(node.id)]
        expected: dict[str, Any] = {"reads": reads, "writes": writes, "out_edges": outs}
        if node.execution_type is ExecutionType.api:
            hint = upstream_operation_id(ir_node)
            expected["upstream_operation"] = hint
            if node.api is not None:
                cap = spec.capability(node.api.capability)
                op = cap.operation(node.api.operation_id) if cap else None
                expected["binding"] = f"{node.api.capability}.{node.api.operation_id}"
                if op is not None:
                    expected["request"] = f"{op.method} {op.path}"
                expected["param_mapping"] = {**node.api.path_params, **node.api.query_params}
                expected["result_field"] = node.api.result_field
            expected["outcomes"] = sorted({e["outcome"] for e in outs if e["outcome"]}) or ["success", "not_found", "error"]
            sample = SAMPLES.get(session.sample or "")
            op_id = node.api.operation_id if node.api else hint
            if sample and op_id in sample.test_params:
                ctx["sample"] = {"test_params": sample.test_params[op_id]}
            last = [v for v in self.verifications.list(session.session_id, node.id)][-1:]
            if last:
                ctx.setdefault("sample", {})["last_verification"] = {
                    "status": last[0].status, "status_code": last[0].status_code, "outcome": last[0].outcome,
                    "response": last[0].response_summary}
        ctx["expected"] = expected
        return ctx

    def create_ticket(self, session_id: str, *, gap_id: str | None = None, node_id: str | None = None,
                      title: str | None = None, assignee: str | None = None, note: str = "") -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            report = self._report(session)
            gap = None
            if gap_id:
                gap = next((g for g in report.gaps if g.gap_id == gap_id), None)
                if gap is None:
                    raise ServiceError(404, f"缺口不存在或已解决：{gap_id}")
                node_id = node_id or gap.node_id
            if gap is None and not (node_id or title):
                raise ServiceError(422, "需要 gap_id、node_id 或 title 之一")
            ticket, created = self._create_ticket(session, gap, node_id, title, assignee, note)
            return {"ticket": ticket.model_dump(), "created": created, "session": self.view(session)}

    def _create_ticket(self, session: WorkbenchSession, gap: Gap | None, node_id: str | None, title: str | None,
                       assignee: str | None, note: str) -> tuple[DevTicket, bool]:
        if gap is not None:
            for t in self.tickets.list(session.session_id):
                if t.gap_id == gap.gap_id and t.status != "resolved":
                    return t, False
        node_name = None
        if node_id:
            try:
                node_name = session.spec.graph.node(node_id).name
            except KeyError:
                raise ServiceError(404, f"节点不存在：{node_id}") from None
        default_title = (f"[{node_name}] " if node_name else "") + (gap.title if gap else "开发支持")
        ticket = DevTicket(ticket_id=new_id("t"), session_id=session.session_id, gap_id=gap.gap_id if gap else None,
                           node_id=node_id, title=(title or default_title)[:300],
                           context=self._ticket_context(session, gap, node_id), assignee=assignee,
                           resolution_note=note[:4000], spec_revision=session.revision)
        return self.tickets.create(ticket), True

    def _tickets_for_dev_gaps(self, session: WorkbenchSession, node_id: str | None) -> list[tuple[DevTicket, bool]]:
        report = self._report(session)
        out = []
        for g in report.gaps:
            if g.owner_role != "dev" or (node_id and g.node_id != node_id):
                continue
            out.append(self._create_ticket(session, g, g.node_id, None, None, ""))
        return out

    def list_tickets(self, session_id: str) -> list[dict[str, Any]]:
        self._session(session_id)
        return [t.model_dump() for t in self.tickets.list(session_id)]

    def update_ticket(self, session_id: str, ticket_id: str, *, status: str | None = None,
                      assignee: str | None = None, resolution_note: str | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            ticket = self.tickets.get(session_id, ticket_id)
            if ticket is None:
                raise ServiceError(404, f"待办不存在：{ticket_id}")
            if status is not None:
                if status not in ("open", "in_progress", "resolved"):
                    raise ServiceError(422, f"待办状态只能是 open / in_progress / resolved：{status!r}")
                ticket.status = status  # type: ignore[assignment]
                if status != "resolved":
                    ticket.verified = False
            if assignee is not None:
                ticket.assignee = assignee[:100] or None
            if resolution_note is not None:
                ticket.resolution_note = resolution_note[:4000]
            if ticket.status == "resolved" and ticket.node_id:  # 人工标记解决时也核对一次试调结论
                vstate = verification_state(session.spec, self.verifications.list(session_id))
                ticket.verified = vstate.get(ticket.node_id, {}).get("status") in ("verified",)
            self.tickets.update(ticket)
            return {"ticket": ticket.model_dump(), "session": self.view(session)}

    def _refresh_tickets(self, session: WorkbenchSession) -> None:
        """缺口消失 → 待办自动关闭；接口节点要等所有开发缺口消失且试调通过，才标为“已验证解决”。"""
        tickets = [t for t in self.tickets.list(session.session_id) if t.status != "resolved"]
        if not tickets:
            return
        report = self._report(session, tickets=[])
        gap_ids = {g.gap_id for g in report.gaps}
        dev_nodes = {g.node_id for g in report.gaps if g.owner_role == "dev" and g.node_id}
        vstate = verification_state(session.spec, self.verifications.list(session.session_id))
        for t in tickets:
            if not t.gap_id:
                continue  # 手动创建的自定义待办不自动关闭
            if t.gap_id in gap_ids:
                continue
            node_type = None
            if t.node_id:
                try:
                    node_type = session.spec.graph.node(t.node_id).execution_type
                except KeyError:
                    node_type = None
            if node_type is ExecutionType.api:
                if t.node_id in dev_nodes or vstate.get(t.node_id, {}).get("status") != "verified":
                    continue  # 绑定补好了但还没试调通过：继续挂着
                t.status, t.verified = "resolved", True
                t.resolution_note = (t.resolution_note + "\n" if t.resolution_note else "") + \
                    f"开发补全并试调通过（图纸 v{session.revision}），系统自动标为已验证解决。"
            else:
                t.status = "resolved"
                t.resolution_note = (t.resolution_note + "\n" if t.resolution_note else "") + \
                    f"对应缺口已在图纸 v{session.revision} 消除，系统自动关闭。"
            self.tickets.update(t)

    # ------------------------------------------------------------------ 托管凭证
    def _session_refs(self, session: WorkbenchSession) -> dict[str, list[str]]:
        refs: dict[str, list[str]] = {}
        for cap in session.spec.capabilities:
            if cap.secret_ref:
                url = (self.runtime.endpoints or {}).get(cap.id) or cap.base_url
                refs.setdefault(cap.secret_ref, []).append(url)
        return refs

    def list_secrets(self, session_id: str | None = None, session: WorkbenchSession | None = None) -> list[dict[str, Any]]:
        if session is None and session_id:
            session = self._session(session_id)
        try:
            with self.runtime._secrets_lock:
                secrets_snap, origins_snap = self.runtime.secrets_snapshot()
                vault = {d["secret_ref"]: d for d in self.vault.list()}
        except SecretVaultError as exc:
            raise ServiceError(500, str(exc)) from None
        out: dict[str, dict[str, Any]] = {}
        # 以运行期真实生效来源为准：部署注入优先于 vault
        for ref in secrets_snap:
            if self.runtime.is_deployment_secret(ref):
                out[ref] = {"secret_ref": ref, "configured": True, "source": "deployment",
                            "origins": sorted(origins_snap.get(ref, ())), "updated_at": None}
            elif ref in vault:
                desc = dict(vault[ref])
                desc["origins"] = sorted(origins_snap.get(ref, ()))
                out[ref] = desc
            else:
                out[ref] = {"secret_ref": ref, "configured": True, "source": "deployment",
                            "origins": sorted(origins_snap.get(ref, ())), "updated_at": None}
        for ref, desc in vault.items():
            if ref not in out:
                out[ref] = dict(desc)
        sessions = [session] if session is not None else ([] if session_id else self.sessions.all())
        for s in sessions:
            for ref, urls in self._session_refs(s).items():
                item = out.setdefault(ref, {"secret_ref": ref, "configured": False, "source": None, "origins": [],
                                            "updated_at": None})
                item.setdefault("used_by", [])
                item["used_by"] = sorted(set(item["used_by"]) | {s.session_id})
                item["suggested_origins"] = sorted(set(item.get("suggested_origins") or []) | normalize_origins(urls))
        if session is not None:
            used = set(self._session_refs(session))
            return [v for k, v in sorted(out.items()) if k in used]
        return [v for _, v in sorted(out.items())]

    def put_secret(self, secret_ref: str, value: str, *, origins: list[str] | None = None,
                   session_id: str | None = None) -> dict[str, Any]:
        if not is_secret_ref(secret_ref):
            raise ServiceError(422, f"secret_ref 必须是环境变量风格的名字：{secret_ref!r}")
        if not isinstance(value, str) or not value.strip():
            raise ServiceError(422, "凭证值不能为空")
        if self.runtime.is_deployment_secret(secret_ref):
            raise ServiceError(409, f"凭证 {secret_ref} 由部署环境注入，不能通过工作台接口覆写")
        policy_urls = self.settings_secret_origins.get(secret_ref)
        policy_ceiling = normalize_origins(policy_urls) if policy_urls else None
        if origins:
            urls = list(origins)
        elif policy_urls:
            urls = list(policy_urls)
        else:
            sessions = [self._session(session_id)] if session_id else self.sessions.all()
            urls = [u for s in sessions for u in self._session_refs(s).get(secret_ref, [])]
        bound = normalize_origins(urls)
        if not bound:
            raise ServiceError(422, f"无法确定凭证 {secret_ref} 要发往哪个服务：请先绑定使用它的接口能力，或显式提供 origins")
        if len(bound) > 1 and not origins and policy_ceiling is None:
            raise ServiceError(422, {"message": f"凭证 {secret_ref} 被多个服务地址使用，请显式选择 origins 防止凭证被发错服务",
                                     "candidates": sorted(bound)})
        if policy_ceiling is not None and not (bound <= policy_ceiling):
            extra = sorted(bound - policy_ceiling)
            raise ServiceError(422, f"凭证 {secret_ref} 的允许地址已被部署策略限定为 {sorted(policy_ceiling)}，拒绝扩展到 {extra}")
        for origin in bound:
            if host_of(origin) not in self.trusted_hosts:
                raise ServiceError(422, f"凭证只能绑定出站白名单内的地址：{origin}")
        try:
            with self.runtime._secrets_lock:
                desc = self.vault.put(secret_ref, value, sorted(bound))
                self.runtime.set_managed_secret(secret_ref, value.strip(), bound)
        except ValueError as exc:
            raise ServiceError(422, str(exc)) from None
        except SecretVaultError as exc:
            raise ServiceError(500, str(exc)) from None
        except PermissionError as exc:
            raise ServiceError(409, str(exc)) from None
        if session_id:
            s = self.sessions.get(session_id)
            if s is not None:
                self._refresh_tickets(s)
        return desc

    def delete_secret(self, secret_ref: str) -> None:
        if self.runtime.is_deployment_secret(secret_ref):
            raise ServiceError(409, f"凭证 {secret_ref} 由部署环境注入，不能通过工作台接口删除")
        try:
            with self.runtime._secrets_lock:
                if not self.vault.delete(secret_ref):
                    raise ServiceError(404, f"凭证不存在：{secret_ref}")
                self.runtime.remove_managed_secret(secret_ref)
        except SecretVaultError as exc:
            raise ServiceError(500, str(exc)) from None
        except PermissionError as exc:
            raise ServiceError(409, str(exc)) from None

    # ------------------------------------------------------------------ 编译 / Diff
    def compile(self, session_id: str, *, publish: Callable[..., dict[str, Any]], force: bool = False,
                message: str = "", base_revision: int | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            self._check_revision(session, base_revision)
            report = self._report(session)
            tainted = self.workflows.tainted(session.spec.source_snapshot.source_hash or "")
            if report.blocking or tainted:
                blocking = [g.model_dump() for g in report.gaps if g.severity == "blocking"]
                blocking += [{"gap_id": f"tainted:{d.code}", "code": d.code, "severity": "blocking",
                              "owner_role": "business", "title": "上游导入存在结构错误", "message": d.message}
                             for d in tainted]
                raise ServiceError(422, {"message": f"还有 {len(blocking)} 个阻断缺口，暂不能编译发布", "gaps": blocking})
            spec = prune_state_fields(session.spec)
            diags = validate_spec(spec, allow_write_methods=self.allow_write, allowed_hosts=self.trusted_hosts)
            prev_compiled = session.compiled
            prev_msg_count = len(session.messages)
            prev_row_version = session.row_version

            def _save_compiled(compile_res: Any, saved_spec: Any) -> None:
                session.compiled = CompiledInfo(bot_name=compile_res.bot_name, spec_revision=saved_spec.revision,
                                                spec_hash=compile_res.spec_hash, session_revision=session.revision)
                session.messages.append(ChatMessage(
                    id=new_id("m"), role="assistant", intent="compiled", revision=session.revision,
                    content=f"✅ 已编译发布 {compile_res.bot_name}（Spec 版本 v{saved_spec.revision}），"
                            "可以在左侧“在线试跑”里直接运行；警告项上线前建议处理。"))
                try:
                    self.sessions.save(session, expected_revision=session.revision,
                                       expected_row_version=prev_row_version)
                except RevisionConflictError as exc:
                    raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None

            with self.db.transaction():
                try:
                    result = publish(spec, force=force, message=message or f"工作台会话 {session_id} v{session.revision}",
                                     diags=diags, before_switch=_save_compiled)
                except BaseException:
                    session.compiled = prev_compiled
                    del session.messages[prev_msg_count:]
                    session.row_version = prev_row_version
                    raise
            return {**result, "session": self.view(session)}

    def diff(self, session_id: str, against: str = "baseline") -> dict[str, Any]:
        session = self._session(session_id)
        current = session.spec.model_copy(update={"revision": session.revision})
        if against == "compiled":
            if session.compiled is None:
                raise ServiceError(404, "该会话还没有编译过")
            try:
                base = self.store.load(session.compiled.bot_name, session.compiled.spec_revision)
            except FileNotFoundError as exc:
                raise ServiceError(404, str(exc)) from None
            current = prune_state_fields(current)
        elif against == "baseline":
            base = session.baseline_spec.model_copy(update={"revision": 1})
        else:
            raise ServiceError(422, "against 只能是 baseline 或 compiled")
        d = diff_specs(base, current)
        return {"against": against, **d.__dict__, "spec_yaml": session.spec.to_yaml()}
