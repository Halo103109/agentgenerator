"""工作台 AI 预填（OpenAPI 加载、建议生成与采纳）与建造对话。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Collection

from pydantic import ValidationError

from agentgenerator.builder import (
    PROVENANCE_LABELS,
    PrefillContext,
    generate_prefill,
    ordered,
    plan_chat,
    suggest_capability_id,
)
from agentgenerator.compiler.runtime_lib.redact import redact_text
from agentgenerator.models.spec import is_module_name
from agentgenerator.models.workbench import ChatMessage, FieldMeta, OpenAPISource, WorkbenchSession
from agentgenerator.netpolicy import OutboundPolicyError, check_url_allowed, host_of
from agentgenerator.openapi_client import parse_openapi
from agentgenerator.patching import PatchError, apply_patch, op_label, parse_ops
from agentgenerator.persistence import RevisionConflictError, new_id

from .errors import ServiceError
from .tickets_secrets import tickets_for_dev_gaps

if TYPE_CHECKING:
    from .service import WorkbenchService

__all__ = [
    "MAX_OPENAPI_BYTES",
    "fetch_openapi_raw",
    "load_openapi_into_session",
    "group_proposals",
    "run_prefill",
    "apply_prefill_proposals",
    "run_chat",
]

MAX_OPENAPI_BYTES = 2 * 1024 * 1024


def fetch_openapi_raw(url: str, *, trusted_hosts: Collection[str], http_client: Any = None) -> dict[str, Any]:
    """与 load_openapi 相同的出站策略（只允许白名单主机的 http(s)、不跟随重定向），但保留原始 JSON 以便持久化。"""
    if host_of(url) is None:
        raise OutboundPolicyError(f"只允许从 http(s) 地址读取 OpenAPI 文档，拒绝本地路径 / 其他协议: {url!r}")
    check_url_allowed(url, trusted_hosts)
    http = http_client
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


def load_openapi_into_session(
    session: WorkbenchSession,
    url: str,
    capability_id: str | None,
    *,
    trusted_hosts: Collection[str],
    http_client: Any = None,
) -> str:
    if capability_id is not None and not is_module_name(capability_id):
        raise ServiceError(422, f"capability_id 必须是合法的模块标识符：{capability_id!r}")
    try:
        raw_doc = fetch_openapi_raw(url, trusted_hosts=trusted_hosts, http_client=http_client)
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


def group_proposals(proposals: list[Any]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {"high": [], "medium": [], "low": [], "conflict": []}
    for p in proposals:
        if p.status != "pending":
            continue
        groups["conflict" if p.conflict else p.confidence].append(p.proposal_id)
    return groups


def _apply_proposals(
    svc: WorkbenchService,
    session: WorkbenchSession,
    ids: list[str],
    dismiss: list[str],
) -> tuple[list[str], list[dict[str, str]]]:
    wanted = set(ids)
    ir = svc._ir(session)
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
        meta.update(svc._meta_for(
            result, provenance=provenance, confidence=p.confidence, status="unconfirmed",
            detail=f"AI 预填（{'、'.join(PROVENANCE_LABELS.get(x, x) for x in p.provenance)}）：{p.reason}"[:500]))
        reviewed += result.reviewed_nodes
        spec = result.spec
        p.status = "applied"
        applied.append(p.proposal_id)
    for p in session.prefill:
        if p.proposal_id in set(dismiss) and p.status == "pending":
            p.status = "dismissed"
    if applied:
        svc._commit(session, spec, base_revision=session.revision, meta_updates=meta, reviewed_nodes=reviewed)
    else:
        try:
            svc.sessions.save(session, expected_revision=session.revision,
                              expected_row_version=session.row_version)
        except RevisionConflictError as exc:
            raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
    return applied, failed


def run_prefill(
    svc: WorkbenchService,
    session_id: str,
    *,
    openapi_url: str | None = None,
    capability_id: str | None = None,
    use_llm: bool = True,
    apply_high_confidence: bool = False,
    base_revision: int | None = None,
) -> dict[str, Any]:
    with svc._lock(session_id):
        session = svc._session(session_id)
        svc._check_revision(session, base_revision)
        loaded = None
        if openapi_url:
            loaded = load_openapi_into_session(
                session, openapi_url.strip(), capability_id,
                trusted_hosts=svc.trusted_hosts, http_client=svc.http_client)
        docs = svc._docs(session)
        proposals = generate_prefill(PrefillContext(
            spec=session.spec, ir=svc._ir(session), docs=docs,
            doc_urls={k: v.url for k, v in session.openapi.items()}, history=session.history_assembly,
            field_meta=session.field_meta, llm=svc.builder_llm if use_llm else None, previous=session.prefill))
        session.prefill = proposals
        applied: list[str] = []
        failed: list[dict[str, str]] = []
        with svc.db.transaction():
            if apply_high_confidence:
                ids = [p.proposal_id for p in proposals if p.status == "pending" and p.confidence == "high"
                       and not p.conflict]
                applied, failed = _apply_proposals(svc, session, ids, [])
            else:
                try:
                    svc.sessions.save(session, expected_revision=session.revision,
                                      expected_row_version=session.row_version)
                except RevisionConflictError as exc:
                    raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
        return {"loaded_capability": loaded, "proposals": [p.model_dump() for p in session.prefill],
                "groups": group_proposals(session.prefill), "applied": applied, "failed": failed,
                "llm_used": any("llm" in p.provenance for p in session.prefill),
                "llm_available": bool(use_llm and svc.builder_llm is not None), "session": svc.view(session)}


def apply_prefill_proposals(
    svc: WorkbenchService,
    session_id: str,
    *,
    base_revision: int | None,
    proposal_ids: list[str] | None = None,
    dismiss_ids: list[str] | None = None,
    min_confidence: str | None = None,
) -> dict[str, Any]:
    with svc._lock(session_id):
        session = svc._session(session_id)
        svc._check_revision(session, base_revision)
        ids = list(proposal_ids or [])
        if min_confidence == "high":
            ids += [p.proposal_id for p in session.prefill
                    if p.status == "pending" and p.confidence == "high" and not p.conflict]
        known = {p.proposal_id for p in session.prefill}
        unknown = sorted(set(ids) - known)
        if unknown:
            raise ServiceError(404, f"预填建议不存在（可能已过期，请重新预填）：{unknown}")
        applied, failed = _apply_proposals(svc, session, ids, dismiss_ids or [])
        return {"applied": applied, "failed": failed, "revision": session.revision,
                "groups": group_proposals(session.prefill), "session": svc.view(session)}


def run_chat(
    svc: WorkbenchService,
    session_id: str,
    message: str,
    *,
    base_revision: int | None = None,
    node_id: str | None = None,
    mode: str = "apply",
) -> dict[str, Any]:
    message = (message or "").strip()
    if not message:
        raise ServiceError(422, "消息不能为空")
    if len(message) > 8000:
        raise ServiceError(422, "消息过长（最多 8000 字）")
    with svc._lock(session_id):
        session = svc._session(session_id)
        svc._check_revision(session, base_revision)
        report = svc._report(session)
        plan = plan_chat(message, session.spec, report, focus=node_id, llm=svc.builder_llm)
        user_msg = ChatMessage(id=new_id("m"), role="user", content=plan.redacted_message or message,
                               revision=session.revision)
        reply = ChatMessage(id=new_id("m"), role="assistant", content=plan.reply, intent=plan.intent)
        with svc.db.transaction():
            if plan.ops:
                try:
                    result = apply_patch(session.spec, plan.ops, ir=svc._ir(session))
                except PatchError as exc:
                    reply.content = f"这次修改没通过校验：{exc.reason}"
                    result = None
                if result is not None and mode == "preview":
                    reply.proposed_ops = [o.model_dump(mode="json", exclude_unset=True) | {"op": o.op} for o in plan.ops]
                    reply.proposed_labels = result.labels
                    reply.content += "\n（预览模式：尚未应用，点“应用”后生效）"
                elif result is not None:
                    svc._commit(session, result.spec, base_revision=session.revision,
                                meta_updates=svc._meta_for(result, provenance="chat", confidence="high",
                                                           status="confirmed", detail=f"建造对话：{message[:120]}"),
                                reviewed_nodes=result.reviewed_nodes)
                    reply.patch_labels = result.labels
            if plan.proposed_ops:
                reply.proposed_ops = [o.model_dump(mode="json", exclude_unset=True) | {"op": o.op}
                                      for o in plan.proposed_ops]
                reply.proposed_labels = [op_label(session.spec, o) for o in plan.proposed_ops]
            if plan.create_tickets:
                created = tickets_for_dev_gaps(svc, session, plan.ticket_node_id)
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
                    spec=session.spec, ir=svc._ir(session), docs=svc._docs(session),
                    doc_urls={k: v.url for k, v in session.openapi.items()}, history=session.history_assembly,
                    field_meta=session.field_meta, llm=svc.builder_llm, previous=session.prefill))
                session.prefill = proposals
                g = group_proposals(proposals)
                reply.content = (f"已生成 {sum(len(v) for v in g.values())} 条预填建议：高把握 {len(g['high'])} 条、"
                                 f"中把握 {len(g['medium'])} 条、低把握 {len(g['low'])} 条、冲突 {len(g['conflict'])} 条。"
                                 "高把握项可在右侧“一键确认高把握项”，标红的请逐条审核。"
                                 + ("" if session.openapi else "\n（还没有加载 OpenAPI 文档：在顶部填写地址再预填，可自动绑定接口。）"))
            reply.revision = session.revision
            session.messages.extend([user_msg, reply])
            try:
                svc.sessions.save(session, expected_revision=session.revision,
                                  expected_row_version=session.row_version)
            except RevisionConflictError as exc:
                raise ServiceError(409, {"message": str(exc), "current_revision": exc.actual}) from None
        return {"reply": reply.model_dump(), "applied": reply.patch_labels, "proposed_ops": reply.proposed_ops,
                "session": svc.view(session)}
