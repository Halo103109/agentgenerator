"""M2 装配工作台服务协调壳：会话生命周期、补丁提交（乐观锁）、排版与编译发布。

各子域职责已拆分到同包模块：
- ``views.py``：会话视图、dry-run 预览与 Diff 拼装
- ``prefill_chat.py``：OpenAPI 加载、AI 预填与建造对话
- ``verification.py``：真实只读试调与模拟验证
- ``tickets_secrets.py``：开发待办闭环与托管凭证

API 层只做 HTTP 映射；可预期的错误统一抛 :class:`ServiceError`。
并发：每个会话一把进程内锁串行化“读-改-写”，数据库层再用 ``WHERE revision = ?`` 做乐观锁兜底。
"""
from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from typing import Any, Callable, Collection, Iterable, Mapping

from pydantic import ValidationError

from agentgenerator.gaps import compute_gaps
from agentgenerator.importer import WorkflowImportError, import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec_with_diagnostics
from agentgenerator.models.ir import ExecutionType, WorkflowIR
from agentgenerator.models.spec import AgentSpec, validate_spec
from agentgenerator.models.workbench import (
    ChatMessage,
    CompiledInfo,
    DevTicket,
    FieldMeta,
    GapReport,
    VerificationRecord,
    WorkbenchSession,
)
from agentgenerator.openapi_client import OpenAPIDoc, parse_openapi
from agentgenerator.patching import (
    PatchError,
    PatchResult,
    api_hashes,
    apply_patch,
    ir_node_for,
    parse_ops,
    preview_type_change,
    prune_state_fields,
)
from agentgenerator.patching.analysis import flatten_spec
from agentgenerator.persistence import (
    RevisionConflictError,
    SecretVault,
    SessionRepo,
    TicketRepo,
    VerificationRepo,
    WorkflowRepo,
    WorkspaceDB,
    new_id,
)
from agentgenerator.samples import SAMPLES, load_sample_history, load_sample_workflow
from agentgenerator.spec_store import SpecStore

from . import prefill_chat, tickets_secrets, verification, views
from .errors import ServiceError

__all__ = ["WorkbenchService", "ServiceError"]

MAX_DOCS_CACHE = 128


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
    _SOURCES = {
        "user": ("user", "high", "confirmed", "在审稿面板中人工修改"),
        "chat": ("chat", "high", "confirmed", "通过建造对话修改"),
        "chat_ai": ("llm+user", "high", "confirmed", "采纳建造助手（大模型）提议的修改"),
    }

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
            digest = hashlib.sha256(
                json.dumps(src.raw, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:16]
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
            allow_write_methods=self.allow_write)

    def _check_revision(self, session: WorkbenchSession, base_revision: int | None) -> None:
        if base_revision is not None and base_revision != session.revision:
            raise ServiceError(409, {"message": f"图纸已被更新：你基于 v{base_revision} 修改，当前为 v{session.revision}，"
                                                "请刷新后再提交", "current_revision": session.revision})

    # ------------------------------------------------------------------ 工作流与会话
    def import_workflow(self, payload: Any) -> tuple[str, WorkflowIR]:
        ir = import_workflow_json(payload if isinstance(payload, (dict, bytes, str)) else {"_invalid": payload})
        key = ir.workflow_id or ir.source_hash[:16]
        self.workflows.save(key, ir)
        return key, ir

    @staticmethod
    def _initial_meta(spec: AgentSpec, ir: WorkflowIR | None) -> dict[str, FieldMeta]:
        meta: dict[str, FieldMeta] = {}
        for node in spec.graph.nodes:
            ir_node = ir_node_for(ir, node)
            if ir_node is not None:
                meta[f"nodes.{node.id}.execution_type"] = FieldMeta(
                    provenance="upstream", confidence=ir_node.execution.confidence, status="unconfirmed",
                    detail=f"导入时初判：{ir_node.execution.reason}")
                meta[f"nodes.{node.id}.name"] = FieldMeta(
                    provenance="upstream", confidence="low" if ir_node.label_truncated else "high", status="unconfirmed",
                    detail="上游 properties.name / label" + ("（疑似截断的条款原文）" if ir_node.label_truncated else ""))
            if node.agent is not None:
                meta[f"nodes.{node.id}.agent.instruction"] = FieldMeta(
                    provenance="auto_default", confidence="low", status="unconfirmed", detail="按节点名与上游说明自动生成的草稿")
        for edge in spec.graph.edges:
            if edge.condition:
                meta[f"edges.{edge.id}.condition"] = FieldMeta(
                    provenance="upstream", confidence="medium", status="unconfirmed", detail=f"取自上游边标签「{edge.label}」")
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

    def view(self, session: WorkbenchSession, report: GapReport | None = None) -> dict[str, Any]:
        ir = self._ir(session)
        verifs = self.verifications.list(session.session_id)
        tickets = self.tickets.list(session.session_id)
        report = report or self._report(session, ir, verifs, tickets)
        return views.build_session_view(
            session, ir=ir, report=report, verifications=verifs, tickets=tickets,
            docs=self._docs(session), secrets=self.list_secrets(session_id=None, session=session))

    # ------------------------------------------------------------------ 补丁与排版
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
                    meta[key] = m.model_copy(update={"status": "confirmed", "revision": revision})
            meta.setdefault(f"nodes.{node_id}.execution_type", FieldMeta(
                provenance="user", confidence="high", status="confirmed", detail="人工审核确认", revision=revision))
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
                out[path] = FieldMeta(provenance="auto_default", confidence="low", status="unconfirmed",
                                      detail="切换节点类型时按上游线索自动生成的默认配置，需审核")
            else:
                out[path] = FieldMeta(provenance=provenance, confidence=confidence, status=status,  # type: ignore[arg-type]
                                      detail=detail)
        return out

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
                trial = session.model_copy(update={"spec": result.spec})
                return views.build_dry_run_view(session, result, parsed, ir=ir, report=self._report(trial, ir))
            invalidated = self._commit(session, result.spec, base_revision=session.revision,
                                       meta_updates=self._meta_for(result, provenance=provenance, confidence=confidence,
                                                                   status=status, detail=detail),
                                       reviewed_nodes=result.reviewed_nodes)
            return {"revision": session.revision, "labels": result.labels, "changed": result.changed,
                    "invalidated_nodes": invalidated, "session": self.view(session)}

    def save_layout(self, session_id: str, *, positions: Mapping[str, Mapping[str, Any]] | None = None,
                    reset: bool = False, include_session: bool = True) -> dict[str, Any]:
        """保存或重置画布拖拽坐标（独立于 Spec revision，不触发待重编译，不影响试调）。"""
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

    # ------------------------------------------------------------------ 预填 / 对话 / 试调 / 待办 / 凭证（委托子模块）
    def prefill(self, session_id: str, *, openapi_url: str | None = None, capability_id: str | None = None,
                use_llm: bool = True, apply_high_confidence: bool = False,
                base_revision: int | None = None) -> dict[str, Any]:
        return prefill_chat.run_prefill(
            self, session_id, openapi_url=openapi_url, capability_id=capability_id,
            use_llm=use_llm, apply_high_confidence=apply_high_confidence, base_revision=base_revision)

    def apply_prefill(self, session_id: str, *, base_revision: int | None, proposal_ids: list[str] | None = None,
                      dismiss_ids: list[str] | None = None, min_confidence: str | None = None) -> dict[str, Any]:
        return prefill_chat.apply_prefill_proposals(
            self, session_id, base_revision=base_revision, proposal_ids=proposal_ids,
            dismiss_ids=dismiss_ids, min_confidence=min_confidence)

    def chat(self, session_id: str, message: str, *, base_revision: int | None = None, node_id: str | None = None,
             mode: str = "apply") -> dict[str, Any]:
        return prefill_chat.run_chat(self, session_id, message, base_revision=base_revision, node_id=node_id, mode=mode)

    def test_call(self, session_id: str, node_id: str, *, params: Mapping[str, Any] | None = None,
                  inputs: Mapping[str, Any] | None = None,
                  mock_response: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return verification.run_test_call(
            self, session_id, node_id, params=params, inputs=inputs, mock_response=mock_response)

    def _refresh_tickets(self, session: WorkbenchSession) -> None:
        tickets_secrets.refresh_tickets(self, session)

    def list_tickets(self, session_id: str) -> list[dict[str, Any]]:
        return tickets_secrets.list_tickets(self, session_id)

    def create_ticket(self, session_id: str, *, gap_id: str | None = None, node_id: str | None = None,
                      title: str | None = None, assignee: str | None = None, note: str = "") -> dict[str, Any]:
        return tickets_secrets.create_ticket(
            self, session_id, gap_id=gap_id, node_id=node_id, title=title, assignee=assignee, note=note)

    def update_ticket(self, session_id: str, ticket_id: str, *, status: str | None = None,
                      assignee: str | None = None, resolution_note: str | None = None) -> dict[str, Any]:
        return tickets_secrets.update_ticket(
            self, session_id, ticket_id, status=status, assignee=assignee, resolution_note=resolution_note)

    def list_secrets(self, session_id: str | None = None, session: WorkbenchSession | None = None) -> list[dict[str, Any]]:
        return tickets_secrets.list_secrets(self, session_id=session_id, session=session)

    def put_secret(self, secret_ref: str, value: str, *, origins: list[str] | None = None,
                   session_id: str | None = None) -> dict[str, Any]:
        return tickets_secrets.put_secret(self, secret_ref, value, origins=origins, session_id=session_id)

    def delete_secret(self, secret_ref: str) -> None:
        tickets_secrets.delete_secret(self, secret_ref)

    # ------------------------------------------------------------------ 编译 / Diff
    def compile(self, session_id: str, *, publish: Callable[..., dict[str, Any]], force: bool = False,
                message: str = "", base_revision: int | None = None) -> dict[str, Any]:
        with self._lock(session_id):
            session = self._session(session_id)
            self._check_revision(session, base_revision)
            report = self._report(session)
            if report.blocking:
                blocking = [g.model_dump() for g in report.gaps if g.severity == "blocking"]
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
        return views.build_diff_view(self._session(session_id), against=against, store=self.store)
