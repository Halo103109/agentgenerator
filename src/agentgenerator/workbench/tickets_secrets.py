"""工作台开发待办闭环与托管凭证管理。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

from agentgenerator.gaps import verification_state
from agentgenerator.models.ir import ExecutionType
from agentgenerator.models.workbench import DevTicket, Gap, WorkbenchSession
from agentgenerator.netpolicy import host_of, normalize_origins
from agentgenerator.patching import ir_node_for, node_io, upstream_operation_id
from agentgenerator.persistence import SecretVaultError, is_secret_ref, new_id
from agentgenerator.samples import SAMPLES

from .errors import ServiceError

if TYPE_CHECKING:
    from .service import WorkbenchService

__all__ = [
    "create_ticket",
    "tickets_for_dev_gaps",
    "list_tickets",
    "update_ticket",
    "refresh_tickets",
    "list_secrets",
    "put_secret",
    "delete_secret",
]


# ---------------------------------------------------------------------------
# 开发待办
# ---------------------------------------------------------------------------
def _ticket_context(svc: WorkbenchService, session: WorkbenchSession, gap: Gap | None,
                    node_id: str | None) -> dict[str, Any]:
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
    ir_node = ir_node_for(svc._ir(session), node)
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
        last = list(svc.verifications.list(session.session_id, node.id))[-1:]
        if last:
            ctx.setdefault("sample", {})["last_verification"] = {
                "status": last[0].status, "status_code": last[0].status_code, "outcome": last[0].outcome,
                "response": last[0].response_summary}
    ctx["expected"] = expected
    return ctx


def _create_ticket_record(
    svc: WorkbenchService,
    session: WorkbenchSession,
    gap: Gap | None,
    node_id: str | None,
    title: str | None,
    assignee: str | None,
    note: str,
) -> tuple[DevTicket, bool]:
    if gap is not None:
        for t in svc.tickets.list(session.session_id):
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
                       context=_ticket_context(svc, session, gap, node_id), assignee=assignee,
                       resolution_note=note[:4000], spec_revision=session.revision)
    return svc.tickets.create(ticket), True


def create_ticket(
    svc: WorkbenchService,
    session_id: str,
    *,
    gap_id: str | None = None,
    node_id: str | None = None,
    title: str | None = None,
    assignee: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    with svc._lock(session_id):
        session = svc._session(session_id)
        report = svc._report(session)
        gap = None
        if gap_id:
            gap = next((g for g in report.gaps if g.gap_id == gap_id), None)
            if gap is None:
                raise ServiceError(404, f"缺口不存在或已解决：{gap_id}")
            node_id = node_id or gap.node_id
        if gap is None and not (node_id or title):
            raise ServiceError(422, "需要 gap_id、node_id 或 title 之一")
        ticket, created = _create_ticket_record(svc, session, gap, node_id, title, assignee, note)
        return {"ticket": ticket.model_dump(), "created": created, "session": svc.view(session)}


def tickets_for_dev_gaps(svc: WorkbenchService, session: WorkbenchSession,
                         node_id: str | None) -> list[tuple[DevTicket, bool]]:
    report = svc._report(session)
    out = []
    for g in report.gaps:
        if g.owner_role != "dev" or (node_id and g.node_id != node_id):
            continue
        out.append(_create_ticket_record(svc, session, g, g.node_id, None, None, ""))
    return out


def list_tickets(svc: WorkbenchService, session_id: str) -> list[dict[str, Any]]:
    svc._session(session_id)
    return [t.model_dump() for t in svc.tickets.list(session_id)]


def update_ticket(
    svc: WorkbenchService,
    session_id: str,
    ticket_id: str,
    *,
    status: str | None = None,
    assignee: str | None = None,
    resolution_note: str | None = None,
) -> dict[str, Any]:
    with svc._lock(session_id):
        session = svc._session(session_id)
        ticket = svc.tickets.get(session_id, ticket_id)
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
            vstate = verification_state(session.spec, svc.verifications.list(session_id))
            ticket.verified = vstate.get(ticket.node_id, {}).get("status") in ("verified",)
        svc.tickets.update(ticket)
        return {"ticket": ticket.model_dump(), "session": svc.view(session)}


def refresh_tickets(svc: WorkbenchService, session: WorkbenchSession) -> None:
    """缺口消失 → 待办自动关闭；接口节点要等所有开发缺口消失且试调通过，才标为“已验证解决”。"""
    tickets = [t for t in svc.tickets.list(session.session_id) if t.status != "resolved"]
    if not tickets:
        return
    report = svc._report(session, tickets=[])
    gap_ids = {g.gap_id for g in report.gaps}
    dev_nodes = {g.node_id for g in report.gaps if g.owner_role == "dev" and g.node_id}
    vstate = verification_state(session.spec, svc.verifications.list(session.session_id))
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
        svc.tickets.update(t)


# ---------------------------------------------------------------------------
# 托管凭证
# ---------------------------------------------------------------------------
def _session_refs(session: WorkbenchSession, endpoints: Mapping[str, str] | None) -> dict[str, list[str]]:
    refs: dict[str, list[str]] = {}
    for cap in session.spec.capabilities:
        if cap.secret_ref:
            url = (endpoints or {}).get(cap.id) or cap.base_url
            refs.setdefault(cap.secret_ref, []).append(url)
    return refs


def list_secrets(
    svc: WorkbenchService,
    session_id: str | None = None,
    session: WorkbenchSession | None = None,
) -> list[dict[str, Any]]:
    if session is None and session_id:
        session = svc._session(session_id)
    try:
        with svc.runtime._secrets_lock:
            secrets_snap, origins_snap = svc.runtime.secrets_snapshot()
            vault = {d["secret_ref"]: d for d in svc.vault.list()}
    except SecretVaultError as exc:
        raise ServiceError(500, str(exc)) from None
    out: dict[str, dict[str, Any]] = {}
    # 以运行期真实生效来源为准：部署注入优先于 vault
    for ref in secrets_snap:
        if svc.runtime.is_deployment_secret(ref):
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
    sessions = [session] if session is not None else ([] if session_id else svc.sessions.all())
    for s in sessions:
        for ref, urls in _session_refs(s, svc.runtime.endpoints).items():
            item = out.setdefault(ref, {"secret_ref": ref, "configured": False, "source": None, "origins": [],
                                        "updated_at": None})
            item.setdefault("used_by", [])
            item["used_by"] = sorted(set(item["used_by"]) | {s.session_id})
            item["suggested_origins"] = sorted(set(item.get("suggested_origins") or []) | normalize_origins(urls))
    if session is not None:
        used = set(_session_refs(session, svc.runtime.endpoints))
        return [v for k, v in sorted(out.items()) if k in used]
    return [v for _, v in sorted(out.items())]


def put_secret(
    svc: WorkbenchService,
    secret_ref: str,
    value: str,
    *,
    origins: list[str] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    if not is_secret_ref(secret_ref):
        raise ServiceError(422, f"secret_ref 必须是环境变量风格的名字：{secret_ref!r}")
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(422, "凭证值不能为空")
    if svc.runtime.is_deployment_secret(secret_ref):
        raise ServiceError(409, f"凭证 {secret_ref} 由部署环境注入，不能通过工作台接口覆写")
    policy_urls = svc.settings_secret_origins.get(secret_ref)
    policy_ceiling = normalize_origins(policy_urls) if policy_urls else None
    if origins:
        urls = list(origins)
    elif policy_urls:
        urls = list(policy_urls)
    else:
        sessions = [svc._session(session_id)] if session_id else svc.sessions.all()
        urls = [u for s in sessions for u in _session_refs(s, svc.runtime.endpoints).get(secret_ref, [])]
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
        if host_of(origin) not in svc.trusted_hosts:
            raise ServiceError(422, f"凭证只能绑定出站白名单内的地址：{origin}")
    try:
        with svc.runtime._secrets_lock:
            desc = svc.vault.put(secret_ref, value, sorted(bound))
            svc.runtime.set_managed_secret(secret_ref, value.strip(), bound)
    except ValueError as exc:
        raise ServiceError(422, str(exc)) from None
    except SecretVaultError as exc:
        raise ServiceError(500, str(exc)) from None
    except PermissionError as exc:
        raise ServiceError(409, str(exc)) from None
    if session_id:
        s = svc.sessions.get(session_id)
        if s is not None:
            refresh_tickets(svc, s)
    return desc


def delete_secret(svc: WorkbenchService, secret_ref: str) -> None:
    if svc.runtime.is_deployment_secret(secret_ref):
        raise ServiceError(409, f"凭证 {secret_ref} 由部署环境注入，不能通过工作台接口删除")
    try:
        with svc.runtime._secrets_lock:
            if not svc.vault.delete(secret_ref):
                raise ServiceError(404, f"凭证不存在：{secret_ref}")
            svc.runtime.remove_managed_secret(secret_ref)
    except SecretVaultError as exc:
        raise ServiceError(500, str(exc)) from None
    except PermissionError as exc:
        raise ServiceError(409, str(exc)) from None
